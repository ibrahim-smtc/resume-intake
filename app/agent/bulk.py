"""Bulk resumes by email: a recruiter sends several resumes in one email, the agent hands them all to queue_resumes, and this
module takes it from there. The files are downloaded at once (Perfox's links expire), kept in MongoDB, read one at a time by a
worker in the background (the shared parser struggles with overlapping requests), and when the last one is done the recruiter
gets one summary email. A resume with missing details gets a link to the fill-in form in that email (it works for 30 minutes,
like every form link).

MongoDB keeps the batch, so a restart does not lose it: a file that was being read goes back in the queue (at most MAX_TRIES
reads), and a batch whose summary was never sent gets it sent. A file's bytes are removed as soon as it is done, and the rows
themselves after KEEP_DAYS."""
import asyncio
import hashlib
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from urllib.parse import urlparse

from bson import Binary
from pymongo import ASCENDING, ReturnDocument

from app import settings
from app.agent import downloads, intakes, notify
from app.observability import audit

MAX_TRIES = 2         # a file that was being read when the app stopped is read again once, then given up
KEEP_DAYS = 14        # batch rows (never the files: they go as soon as they are read) are removed after this
REPEAT_S = 30 * 60    # the same files from the same sender again within this time: the batch already queued is answered
FILE_TIMEOUT_S = 300  # one file never holds up the queue for longer than this
IDLE_S = 60           # the worker looks for work at least this often, even when nothing woke it
# Pictures in an email are signature logos (image001.png), never resumes: they are left out of the batch and the summary.
IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".svg")

_wake = asyncio.Event()
_worker: asyncio.Task | None = None
_downloads: set = set()  # the download tasks running now, so they aren't garbage collected half way


def max_files() -> int:
    return int(os.getenv("BULK_MAX_FILES") or 20)


def _batches():
    return audit.db()[settings.BULK_BATCH_COLLECTION]


def _files():
    return audit.db()[settings.BULK_FILE_COLLECTION]


def create_indexes(database) -> None:
    """Called with the other indexes (audit._create_indexes)."""
    keep = KEEP_DAYS * 24 * 3600
    database[settings.BULK_FILE_COLLECTION].create_index([("status", ASCENDING), ("created", ASCENDING), ("seq", ASCENDING)])
    database[settings.BULK_FILE_COLLECTION].create_index("batch_id")
    database[settings.BULK_FILE_COLLECTION].create_index("created", expireAfterSeconds=keep)
    database[settings.BULK_BATCH_COLLECTION].create_index("status")
    database[settings.BULK_BATCH_COLLECTION].create_index("created", expireAfterSeconds=keep)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- queueing (called by the queue_resumes tool) ----------

def _is_image(f: dict) -> bool:
    """By the file name, or by the link's path when there is no name."""
    name = str(f.get("file_name") or "").strip() or PurePosixPath(urlparse(str(f.get("file_url") or "")).path).name
    return name.lower().endswith(IMAGES)


def _repeat_key(sender: str, files: list[dict]) -> str:
    links = sorted(intakes.file_key(f.get("file_url")) for f in files)
    return hashlib.sha256("\n".join([sender.lower(), *links]).encode()).hexdigest()


async def queue(files: list[dict], sender: str) -> dict:
    """Takes the batch in and answers at once; the files are downloaded in the background right away."""
    files = [f for f in files if isinstance(f, dict) and str(f.get("file_url") or "").strip() and not _is_image(f)]
    if not files:
        return {"ok": False, "error": "no files: pass files=[{file_url, file_name}, ...]"}
    key = _repeat_key(sender, files)
    earlier = await asyncio.to_thread(_batches().find_one, {"key": key, "created": {"$gt": _now() - timedelta(seconds=REPEAT_S)}})
    if earlier:
        return {"ok": True, "batch_id": earlier["_id"], "queued": earlier["files"], "already_queued": True,
                "message": "these files were already queued; the summary email will follow"}
    over = files[max_files():]
    files = files[:max_files()]
    batch_id = secrets.token_urlsafe(12)
    now = _now()
    rows = [{"_id": f"{batch_id}-{n}", "batch_id": batch_id, "seq": n, "name": str(f.get("file_name") or "").strip() or f"file {n + 1}",
             "status": "downloading", "tries": 0, "created": now} for n, f in enumerate(files)]
    rows += [{"_id": f"{batch_id}-{len(files) + n}", "batch_id": batch_id, "seq": len(files) + n,
              "name": str(f.get("file_name") or "").strip() or f"file {len(files) + n + 1}", "status": "done", "tries": 0,
              "created": now, "result": {"outcome": "skipped", "reason": f"more than {max_files()} files in one email"}}
             for n, f in enumerate(over)]
    batch = {"_id": batch_id, "key": key, "sender": sender, "status": "open", "files": len(rows), "created": now}

    def save():
        _batches().insert_one(batch)
        _files().insert_many(rows)
    await asyncio.to_thread(save)
    task = asyncio.ensure_future(_download_all(batch_id, files))
    _downloads.add(task)
    task.add_done_callback(_downloads.discard)
    out = {"ok": True, "batch_id": batch_id, "queued": len(files),
           "message": f"{len(files)} file(s) queued; a summary email goes to the sender when all are done"}
    if over:
        out["skipped"] = f"{len(over)} file(s) over the limit of {max_files()} were not taken"
    return out


async def queue_uploads(files: list[tuple[str, bytes | None, str]]) -> dict:
    """The web page's batch: files already in hand, as (name, bytes or None, problem). A file with a problem, a repeat, or one over
    the limit is listed with its reason. There is no sender, so no summary email: the page asks GET /api/bulk/{id} and shows
    each outcome itself (and the fill-in form of a resume with missing details)."""
    batch_id = secrets.token_urlsafe(12)
    now, seen, rows = _now(), set(), []
    for n, (name, data, problem) in enumerate(files):
        row = {"_id": f"{batch_id}-{n}", "batch_id": batch_id, "seq": n, "name": name or f"file {n + 1}", "status": "done",
               "tries": 0, "created": now}
        if n >= max_files():
            row["result"] = {"outcome": "skipped", "reason": f"more than {max_files()} files at once"}
        elif problem or not data:
            row["result"] = {"outcome": "error", "error": problem or "the file is empty"}
        elif hashlib.sha256(data).hexdigest() in seen:
            row["result"] = {"outcome": "skipped", "reason": "the same file is attached twice"}
        else:
            seen.add(hashlib.sha256(data).hexdigest())
            row.update(status="queued", data=Binary(data))
        rows.append(row)
    batch = {"_id": batch_id, "key": batch_id, "sender": "", "source": "web", "status": "open", "files": len(rows), "created": now}

    def save():
        _batches().insert_one(batch)
        _files().insert_many(rows)
    await asyncio.to_thread(save)
    _wake.set()
    return {"ok": True, "batch_id": batch_id, "queued": sum(r["status"] == "queued" for r in rows), "files": len(rows)}


async def _download_all(batch_id: str, files: list[dict]) -> None:
    got = await asyncio.gather(*(downloads.download(f["file_url"], str(f.get("file_name") or "")) for f in files),
                               return_exceptions=True)
    seen: set = set()
    for n, item in enumerate(got):
        if isinstance(item, BaseException):
            item = (None, None, f"the file could not be downloaded ({type(item).__name__})")
        data, name, err = item
        change: dict = {"status": "done", "result": {"outcome": "error", "error": err or "the file could not be downloaded"}}
        if not err and data is not None:
            digest = hashlib.sha256(data).hexdigest()
            if digest in seen:
                change["result"] = {"outcome": "skipped", "reason": "the same file is attached twice"}
            else:
                seen.add(digest)
                change = {"status": "queued", "name": name, "data": Binary(data)}
        try:
            await asyncio.to_thread(_files().update_one, {"_id": f"{batch_id}-{n}"}, {"$set": change})
        except audit.STORE_ERRORS as exc:
            print(f"[bulk] WARNING: couldn't save a downloaded file ({audit.short(exc)})", flush=True)
    _wake.set()


# ---------- the worker ----------

def start() -> None:
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_run())


async def stop() -> None:
    for task in [_worker, *_downloads]:
        if task and not task.done():
            task.cancel()
    for task in [_worker, *_downloads]:
        if task:
            try:
                await task
            except BaseException:  # cancelled, or it had already failed: either way it is over
                pass


def _recover() -> None:
    """After a restart: files being read go back in the queue (or give up after MAX_TRIES); files whose download never
    finished are lost (their links were only in memory)."""
    _files().update_many({"status": "running", "tries": {"$lt": MAX_TRIES}}, {"$set": {"status": "queued"}})
    _files().update_many({"status": "running"}, {"$set": {"status": "done", "result": {
        "outcome": "error", "error": "the app restarted while reading this file, more than once"}}, "$unset": {"data": ""}})
    _files().update_many({"status": "downloading"}, {"$set": {"status": "done", "result": {
        "outcome": "error", "error": "the app restarted before this file was downloaded: please send it again"}}})


async def _run() -> None:
    recovered = False
    while True:
        try:
            if not recovered:
                await asyncio.to_thread(_recover)
                recovered = True
            job = await asyncio.to_thread(_files().find_one_and_update, {"status": "queued"},
                                          {"$set": {"status": "running"}, "$inc": {"tries": 1}},
                                          sort=[("created", ASCENDING), ("seq", ASCENDING)], return_document=ReturnDocument.AFTER)
            if job:
                result = await _read(job)
                await asyncio.to_thread(_files().update_one, {"_id": job["_id"]},
                                        {"$set": {"status": "done", "result": result}, "$unset": {"data": ""}})
                continue
            await _send_summaries()
        except asyncio.CancelledError:
            raise
        except audit.STORE_ERRORS as exc:
            print(f"[bulk] WARNING: MongoDB problem, trying again in a minute ({audit.short(exc)})", flush=True)
        except Exception as exc:  # never let one bad file stop the worker for good
            print(f"[bulk] WARNING: the worker hit {audit.short(exc)}", flush=True)
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), IDLE_S)
        except TimeoutError:
            pass


async def _read(job: dict) -> dict:
    """One file through the same intake as process_resume. Returns the short outcome kept for the summary."""
    from app.agent import tools  # here, not at the top: tools imports this module
    sender = await asyncio.to_thread(lambda: (_batches().find_one({"_id": job["batch_id"]}, {"sender": 1}) or {}).get("sender", ""))
    try:
        out = await asyncio.wait_for(tools._take_resume(job["name"], bytes(job["data"]), None), FILE_TIMEOUT_S)
    except TimeoutError:
        return {"outcome": "error", "error": f"reading it took longer than {FILE_TIMEOUT_S // 60} minutes"}
    except Exception as exc:
        return {"outcome": "error", "error": f"it could not be read ({type(exc).__name__})"}
    intake = intakes.find(out.get("file_id") or out.get("jd_id") or "")
    if intake:
        intake.notify_email = sender  # a submitted form's "done" email goes to the recruiter (the worker has no request context)
    return outcome(out)


def outcome(out: dict) -> dict:
    """The few facts the summary needs from a process_resume answer."""
    if not out.get("ok"):
        return {"outcome": "error", "error": out.get("error") or "it could not be read"}
    if out.get("kind") == "job_description":
        return {"outcome": "job", "job_status": out.get("job_status"), "job_id": out.get("job_id"),
                "missing": [i.get("what") for i in out.get("missing_items") or []]}
    if out.get("kind") or out.get("decision") in ("junk", "needs_review"):
        return {"outcome": out.get("decision") or out.get("kind"), "reason": out.get("reason")}
    profile = out.get("profile") or {}
    existing = profile.get("existing") or {}  # a duplicate: often not even read, so its name is the one Questlight has
    row = {"outcome": profile.get("status") or "failed", "candidate": (out.get("candidate") or {}).get("name") or existing.get("name"),
           "candidate_id": profile.get("candidate_id") or existing.get("code"),
           "missing": missing_words(out), "form_url": out.get("form_url"), "message": profile.get("message")}
    if out.get("top_roles"):
        top = out["top_roles"][0]
        row["top_role"] = f"{top.get('title')} ({round(top.get('score') or 0)}/100)"
    return row


def missing_words(out: dict) -> list[str]:
    """What a resume lacks, in plain words, from missing_items ("email", "a job title for the job at Acme"): missing_required
    is only "see note" when the parser stopped on the contact details, which is when the form is needed most."""
    words = [i["what"] if i.get("for") in (None, "", "the candidate") else f"{i['what']} for {i['for']}"
             for i in out.get("missing_items") or [] if isinstance(i, dict) and i.get("what")]
    return words or [m for m in out.get("missing_required") or [] if m != "see note"]


# ---------- the summary ----------

def _line(n: int, row: dict, roles: bool = True) -> str:
    r = row.get("result") or {}
    who = row["name"] + (f" - {r['candidate']}" if r.get("candidate") else "")
    kind = r.get("outcome")
    if kind == "created":
        text = f"profile created (ID {r.get('candidate_id') or '?'})"
        if roles and r.get("top_role"):
            text += f". Top role: {r['top_role']}"
    elif kind == "duplicate":
        text = "already in Questlight" + (f" ({r['candidate_id']})" if r.get("candidate_id") else "") + ", nothing changed"
    elif kind in ("not_created", "skipped") and r.get("form_url"):
        text = f"not created yet, missing: {', '.join(r.get('missing') or []) or 'some details'}. Fill it in here: {r['form_url']}"
    elif kind == "skipped":
        text = f"skipped: {r.get('reason') or r.get('message') or 'no profile was created'}"
    elif kind == "job":
        text = (f"a job description: job created ({r.get('job_id')})" if r.get("job_status") == "created" else
                "a job description: no job created yet" + (f", missing: {', '.join(r['missing'])}" if r.get("missing") else ""))
    elif kind == "junk":
        text = "not a resume, skipped"
    elif kind == "needs_review":
        text = "unclear whether it is a resume: please check it by hand"
    elif kind == "error":
        text = f"could not be processed: {r.get('error')}"
    else:
        text = f"not created: {r.get('message') or 'please try it again'}"
    return f"{n}. {who}: {text}"


def summary_text(rows: list[dict]) -> str:
    """Plain text in the agent's email style, at most notify.EMAIL_MAX characters (Perfox's limit)."""
    links = any((r.get("result") or {}).get("form_url") for r in rows)
    head = f"Hi,\n\nThe {len(rows)} file(s) you sent have been processed.\n\n"
    tail = ("\n\nThe fill-in links work for 30 minutes. After that, send those resumes again." if links else "") + \
           "\n\nRegards,\nRecruitment Team"
    for roles in (True, False):
        lines = [_line(n, row, roles) for n, row in enumerate(rows, 1)]
        if len(head + "\n".join(lines) + tail) <= notify.EMAIL_MAX:
            return head + "\n".join(lines) + tail
    kept: list[str] = []
    for line in lines:
        more = f"\n...and {len(rows) - len(kept) - 1} more file(s)"
        if len(head + "\n".join(kept + [line]) + more + tail) > notify.EMAIL_MAX:
            break
        kept.append(line)
    return head + "\n".join(kept) + f"\n...and {len(rows) - len(kept)} more file(s)" + tail


async def _send_summaries() -> None:
    """Every open batch whose files are all done gets its summary, once."""
    for batch in await asyncio.to_thread(lambda: list(_batches().find({"status": "open"}))):
        rows = await asyncio.to_thread(lambda b=batch: list(_files().find({"batch_id": b["_id"]}, {"data": 0}).sort("seq", ASCENDING)))
        if any(r["status"] != "done" for r in rows):
            continue
        claimed = await asyncio.to_thread(_batches().find_one_and_update, {"_id": batch["_id"], "status": "open"},
                                          {"$set": {"status": "sending"}})
        if not claimed:
            continue
        if batch.get("sender"):
            result = await send_summary(batch["sender"], summary_text(rows))
        else:  # uploaded on the web page: the page shows the outcomes itself
            result = {"status": "skipped", "message": "uploaded on the web page: nothing to email"}
        await asyncio.to_thread(_batches().update_one, {"_id": batch["_id"]},
                                {"$set": {"status": "done", "summary": result, "finished": _now()}})
        audit.Run(f"bulk batch {batch['_id']}", b"", "bulk email").log("bulk_summary", result["status"], result["message"],
                                                                       files=len(rows))  # never the address


def can_email() -> bool:
    """Whether a summary email can be sent at all: Perfox's POST /outbound needs the agent, a key and the base URL."""
    return bool(notify._key() and settings.PERFOX_AGENT_ID and settings.PERFOX_BASE_URL)


async def send_summary(address: str, text: str) -> dict:
    if not can_email():
        return {"status": "skipped", "message": "PERFOX_AGENT_ID, a Perfox key or PERFOX_BASE_URL is not set"}
    failed, got = await notify._send("/outbound", {"agent_id": settings.PERFOX_AGENT_ID, "channel": "email", "to": address,
                                                   "opening_message": text}, "summary email")
    if failed:
        return failed
    if got.get("send_authorized") is False:
        return {"status": "failed", "message": "Perfox did not send the email: the agent has no Email Sender (send_authorized false)"}
    return {"status": "sent", "message": "the batch summary was emailed to the sender"}


# ---------- status (GET /api/bulk/{id}) ----------

def status(batch_id: str) -> dict | None:
    batch = _batches().find_one({"_id": batch_id}, {"key": 0, "sender": 0})
    if not batch:
        return None
    rows = list(_files().find({"batch_id": batch_id}, {"data": 0, "batch_id": 0}).sort("seq", ASCENDING))
    if batch.get("source") != "web":  # an emailed batch: the link is the form's only key, and it went to the sender
        for row in rows:
            (row.get("result") or {}).pop("form_url", None)
    return {**batch, "file_rows": rows}
