"""Bulk resumes by email: a recruiter sends several resumes in one email, the agent hands them all to queue_resumes, and this
module takes it from there. The files are downloaded at once (Perfox's links expire), kept in MongoDB, read one at a time by a
worker in the background (the shared parser struggles with overlapping requests), and when the last one is done the recruiter
gets one summary email. A resume with missing details gets a link to the fill-in form in that email (it works for 30 minutes,
like every form link), and no link is ever left out: a line is made shorter, or a big batch goes out as numbered emails, because
Perfox takes at most 2,000 characters per email. A summary that Perfox could not take is tried again (SEND_TRIES), and what is
written and delivered is kept on the batch, so a restart never loses it or sends an email twice.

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
SEND_TRIES = 5        # a summary email that could not be sent is tried this many times in all...
RETRY_AFTER_S = (60, 120, 300, 600)  # ...waiting this long (seconds) after the 1st, 2nd, 3rd and 4th failure
SEND_TIMEOUT_S = 20   # how long Perfox gets to take the email (the usual 8 s can fail an email that was in fact sent)
STUCK_S = 10 * 60     # a batch that has been "sending" for longer than this was dropped half way by an error: it is picked up again
# The longest a file name, a candidate's name and a list of missing details may be in the summary, so one line can never be
# longer than an email and every line fits in one.
NAME_MAX, CANDIDATE_MAX, MISSING_MAX, NOTE_MAX = 60, 40, 120, 200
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
    finished are lost (their links were only in memory). A batch whose summary was being sent goes back to being sent: what was
    already delivered is kept in `parts_sent`, so it carries on from there."""
    _batches().update_many({"status": "sending"}, {"$set": {"status": "open"}})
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

def _fit(text, limit: int) -> str:
    """One line of text, cut to `limit` characters with "..." when it is longer."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def _missing_list(words: list, limit: int | None = None) -> str:
    """What a resume lacks, as one phrase. With a limit: the first details that fit, then "and N more" (the form lists them all)."""
    words = [w for w in words if w]
    if not words:
        return "some details"
    if limit is None:
        return ", ".join(words)
    shown: list = []
    for word in words:
        if shown and len(", ".join(shown + [word])) > limit:
            break
        shown.append(word)
    more = len(words) - len(shown)
    return _fit(", ".join(shown), limit) + (f" and {more} more" if more else "")


def _line(n: int, row: dict, level: int = 0) -> str:
    """One file's line. Level 0 is the full wording; level 1 shortens the list of what is missing and leaves out the top role;
    level 2 keeps only the file name and the link. Whatever the level, a form link is never left out."""
    r = row.get("result") or {}
    who = _fit(row["name"], NAME_MAX) + (f" - {_fit(r['candidate'], CANDIDATE_MAX)}" if r.get("candidate") and level < 2 else "")
    kind = r.get("outcome")
    missing = "" if level >= 2 else f", missing: {_missing_list(r.get('missing') or [], None if level == 0 else MISSING_MAX)}"
    if kind == "created":
        text = f"profile created (ID {r.get('candidate_id') or '?'})"
        if level == 0 and r.get("top_role"):
            text += f". Top role: {r['top_role']}"
    elif kind == "duplicate":
        text = "already in Questlight" + (f" ({r['candidate_id']})" if r.get("candidate_id") else "") + ", nothing changed"
    elif kind in ("not_created", "skipped") and r.get("form_url"):
        text = f"not created yet{missing}. Fill it in here: {r['form_url']}"
    elif kind in ("not_created", "skipped") and r.get("link_expired"):
        text = f"not created yet{missing}. Its fill-in link has expired: please send this resume again"
    elif kind == "skipped":
        text = f"skipped: {_fit(r.get('reason') or r.get('message') or 'no profile was created', NOTE_MAX)}"
    elif kind == "job":
        text = (f"a job description: job created ({r.get('job_id')})" if r.get("job_status") == "created" else
                "a job description: no job created yet" + (f", missing: {_missing_list(r['missing'], MISSING_MAX)}" if r.get("missing") else ""))
    elif kind == "junk":
        text = "not a resume, skipped"
    elif kind == "needs_review":
        text = "unclear whether it is a resume: please check it by hand"
    elif kind == "error":
        text = f"could not be processed: {_fit(r.get('error'), NOTE_MAX)}"
    else:
        text = f"not created: {_fit(r.get('message') or 'please try it again', NOTE_MAX)}"
    return f"{n}. {who}: {text}"


def _head(total: int, number: int = 1, of: int = 1) -> str:
    more = f" This is email {number} of {of}: the list is too long for one." if of > 1 else ""
    return f"Hi,\n\nThe {total} file(s) you sent have been processed.{more}\n\n"


def _tail(links: bool) -> str:
    return ("\n\nThe fill-in links work for 30 minutes. After that, send those resumes again." if links else "") + \
           "\n\nRegards,\nRecruitment Team"


def _email(head: str, lines: list[str], urls: list[str]) -> str:
    return head + "\n".join(lines) + _tail(any(u in line for line in lines for u in urls))


def _build(rows: list[dict], level: int, urls: list[str]) -> list[str] | None:
    """The summary with every line at this level: one email when it fits, else as few emails as it takes, split BETWEEN lines.
    None when an email would be over Perfox's limit (only level 2 is always returned: its lines are short by construction)."""
    lines = [_line(n, row, level) for n, row in enumerate(rows, 1)]
    one = _email(_head(len(rows)), lines, urls)
    if len(one) <= notify.EMAIL_MAX:
        return [one]
    room = notify.EMAIL_MAX - len(_head(len(rows), 99, 99)) - len(_tail(True))  # worst case for the words around the lines
    groups: list[list[str]] = [[]]
    size = 0
    for line in lines:
        if groups[-1] and size + len(line) + 1 > room:
            groups.append([])
            size = 0
        groups[-1].append(line)
        size += len(line) + 1
    emails = [_email(_head(len(rows), number, len(groups)), group, urls) for number, group in enumerate(groups, 1)]
    return emails if level == 2 or all(len(e) <= notify.EMAIL_MAX for e in emails) else None


def summary_parts(rows: list[dict]) -> list[str]:
    """The summary as plain text in the agent's email style, as a list of emails (almost always one), each at most
    notify.EMAIL_MAX characters (Perfox's limit). A resume with missing details always has its fill-in link in it: a line is
    made shorter (see _line) or moved to another email, never dropped."""
    urls = [u for u in ((r.get("result") or {}).get("form_url") for r in rows) if u]
    built = [b for b in (_build(rows, level, urls) for level in (0, 1, 2)) if b]
    fewest = min(len(b) for b in built)
    parts = next(b for b in built if len(b) == fewest)  # as few emails as possible, with the fullest wording that allows it
    lost = [u for u in urls if not any(u in part for part in parts)]
    if lost:  # can't happen (a link sits in its file's line), but a link is sent in an email of its own rather than lost
        print(f"[bulk] WARNING: {len(lost)} fill-in link(s) did not fit the summary: sending them separately", flush=True)
        for start in range(0, len(lost), 10):
            parts.append("Hi,\n\nThese fill-in links did not fit in the emails above:\n\n" + "\n".join(lost[start:start + 10]) + _tail(True))
    return parts


def _live(row: dict) -> dict:
    """A row whose fill-in form is gone (30 minutes passed, the app restarted) must not put its link in the email: that link
    would open "this form is no longer open". The line says so and asks for the resume to be sent again."""
    r = row.get("result") or {}
    url = r.get("form_url")
    if url and not intakes.find_by_form(url.rsplit("/", 1)[-1]):
        return {**row, "result": {**{k: v for k, v in r.items() if k != "form_url"}, "link_expired": True}}
    return row


def _due() -> dict:
    """The batches to send a summary for now: the open ones (not waiting for a retry), and any that has been 'sending' for so long
    that the sender must have been dropped half way."""
    now = _now()
    return {"$or": [{"status": "open", "$or": [{"retry_at": {"$exists": False}}, {"retry_at": {"$lte": now}}]},
                    {"status": "sending", "claimed_at": {"$lt": now - timedelta(seconds=STUCK_S)}}]}


async def _send_summaries() -> None:
    """Every open batch whose files are all done gets its summary, once (and again later when Perfox could not take it)."""
    for batch in await asyncio.to_thread(lambda: list(_batches().find(_due(), {"outbox": 0}))):
        rows = await asyncio.to_thread(lambda b=batch: list(_files().find({"batch_id": b["_id"]}, {"data": 0}).sort("seq", ASCENDING)))
        if any(r["status"] != "done" for r in rows):
            continue
        claimed = await asyncio.to_thread(_batches().find_one_and_update, {"_id": batch["_id"], "status": batch["status"]},
                                          {"$set": {"status": "sending", "claimed_at": _now()}})
        if not claimed:
            continue
        if claimed.get("sender"):
            summary = await _deliver(claimed, rows)
            if summary is None:  # Perfox could not take it just now: the batch is open again, to be tried later
                continue
        else:  # uploaded on the web page: the page shows the outcomes itself
            summary = {"status": "skipped", "message": "uploaded on the web page: nothing to email"}
        await asyncio.to_thread(_batches().update_one, {"_id": batch["_id"]},
                                {"$set": {"status": "done", "summary": summary, "finished": _now()}, "$unset": {"outbox": ""}})
        counts = {k: summary[k] for k in ("parts", "forms", "links", "tries") if k in summary}
        audit.Run(f"bulk batch {batch['_id']}", b"", "bulk email").log("bulk_summary", summary["status"], summary["message"],
                                                                       files=len(rows), **counts)  # never the address


async def _deliver(batch: dict, rows: list[dict]) -> dict | None:
    """Sends the batch's summary email(s) to its sender. The emails are written once and kept on the batch (`outbox`) until they
    are all delivered, and `parts_sent` counts the delivered ones, so a retry or a restart carries on where it stopped and never
    sends an email twice. Returns the final `summary` of the batch, or None when it has been put back to be tried again."""
    tries = int(batch.get("tries") or 0) + 1
    try:
        return await _send_all(batch, rows, tries)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # a bug, or MongoDB failing half way: counted like an email that Perfox would not take
        return await _later(batch, tries, f"the summary could not be written or sent ({audit.short(exc)})", {"tries": tries})


async def _send_all(batch: dict, rows: list[dict], tries: int) -> dict | None:
    outbox = batch.get("outbox")
    forms = sum(1 for r in rows if (r.get("result") or {}).get("form_url"))
    if not outbox:
        outbox = summary_parts([_live(r) for r in rows])
        await asyncio.to_thread(_batches().update_one, {"_id": batch["_id"]}, {"$set": {"outbox": outbox}})
    links = sum(1 for r in rows if (u := (r.get("result") or {}).get("form_url")) and any(u in part for part in outbox))
    if links < forms:
        print(f"[bulk] WARNING: {forms - links} fill-in link(s) had already expired when the summary was written", flush=True)
    counts = {"parts": len(outbox), "forms": forms, "links": links, "tries": tries}
    sent = int(batch.get("parts_sent") or 0)
    result = {"status": "sent", "message": "the batch summary was emailed to the sender"}
    for number in range(sent, len(outbox)):
        result = await send_summary(batch["sender"], outbox[number])
        if result["status"] != "sent":
            if len(outbox) > 1:
                result["message"] = f"email {number + 1} of {len(outbox)}: {result['message']}"
            break
        sent = number + 1
        await asyncio.to_thread(_batches().update_one, {"_id": batch["_id"]}, {"$set": {"parts_sent": sent}})
    if result["status"] == "failed" and result.get("retry"):
        return await _later(batch, tries, result["message"], counts)
    if result["status"] == "sent" and len(outbox) > 1:
        result["message"] = f"the batch summary was emailed to the sender in {len(outbox)} emails"
    return {**{k: v for k, v in result.items() if k != "retry"}, **counts}


async def _later(batch: dict, tries: int, why: str, counts: dict) -> dict | None:
    """After a failed try: the batch goes back to be tried again after a wait (None), or, when that was the last try, it ends as
    failed and says why (the final summary)."""
    if tries >= SEND_TRIES:
        return {"status": "failed", "message": why, **counts}
    wait = RETRY_AFTER_S[min(tries, len(RETRY_AFTER_S)) - 1]
    await asyncio.to_thread(_batches().update_one, {"_id": batch["_id"]},
                            {"$set": {"status": "open", "tries": tries, "retry_at": _now() + timedelta(seconds=wait)}})
    print(f"[bulk] WARNING: {why}: trying again in {wait} s", flush=True)
    return None


def can_email() -> bool:
    """Whether a summary email can be sent at all: Perfox's POST /outbound needs the agent, a key and the base URL."""
    return bool(notify._key() and settings.PERFOX_AGENT_ID and settings.PERFOX_BASE_URL)


async def send_summary(address: str, text: str) -> dict:
    """One email through Perfox. A failed one says whether it is worth trying again ("retry"): Perfox did not answer, or is busy or
    broken. A refusal (a wrong key, an agent with no Email Sender) would only repeat."""
    if not can_email():
        return {"status": "skipped", "message": "PERFOX_AGENT_ID, a Perfox key or PERFOX_BASE_URL is not set"}
    failed, got = await notify._send("/outbound", {"agent_id": settings.PERFOX_AGENT_ID, "channel": "email", "to": address,
                                                   "opening_message": text}, "summary email", SEND_TIMEOUT_S)
    if failed:
        http = failed.get("http")
        return {**failed, "retry": http is None or http in (408, 425, 429) or http >= 500}
    if got.get("send_authorized") is False:
        return {"status": "failed", "message": "Perfox did not send the email: the agent has no Email Sender (send_authorized false)",
                "retry": False}
    return {"status": "sent", "message": "the batch summary was emailed to the sender"}


# ---------- status (GET /api/bulk/{id}) ----------

def status(batch_id: str) -> dict | None:
    batch = _batches().find_one({"_id": batch_id}, {"key": 0, "sender": 0, "outbox": 0})  # the emails held for sending are not shown
    if not batch:
        return None
    rows = list(_files().find({"batch_id": batch_id}, {"data": 0, "batch_id": 0}).sort("seq", ASCENDING))
    if batch.get("source") != "web":  # an emailed batch: the link is the form's only key, and it went to the sender
        for row in rows:
            (row.get("result") or {}).pop("form_url", None)
    return {**batch, "file_rows": rows}
