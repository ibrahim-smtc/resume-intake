"""Append-only MongoDB audit log storing upload decisions without candidate PII.

MongoDB also holds the step traces (tracing.py) and the Perfox token usage. All of it is configured by MONGODB_URI (see
settings.py), so a bigger deployment (replica set, Atlas, credentials, TLS, pool size, timeouts) is a change of that string."""
import hashlib
import json
import os
import queue
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from bson.errors import BSONError
from pymongo import ASCENDING, MongoClient
from pymongo.errors import ConfigurationError, ConnectionFailure, OperationFailure, PyMongoError

from app import settings

CHANNEL = "manual upload"

# Times are stored in Indian Standard Time as ISO 8601 strings with the offset (2026-11-16T17:42:10+05:30), so they read the same in
# Compass as on the pages. IST has no daylight saving, so a fixed offset is exact and needs no timezone database.
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


# What a failed write can raise: the server is unreachable or rejects it, the document can't be encoded, or a setting is wrong.
STORE_ERRORS = (PyMongoError, BSONError, OSError)

RETRY_AFTER_S = 60
AUTHENTICATION_FAILED, UNAUTHORIZED = 18, 13   # MongoDB error codes: a refused login, a user without the right
DEFAULT_TIMEOUTS_MS = {"serverSelectionTimeoutMS": 5000, "connectTimeoutMS": 5000}

_lock = threading.Lock()
_clients: dict = {}   # one pooled, thread-safe MongoClient per connection string
_ready: set = set()   # (connection string, database) pairs whose collections and indexes exist
_down: dict = {}      # connection string -> time.monotonic() before which it is not tried again


def _uri() -> str:
    return os.getenv("MONGODB_URI") or settings.MONGODB_URI


def target() -> tuple[str, str]:
    """Where writes go right now: (connection string, database name, empty for the one in the URI). A write takes this when it
    is handed over, so it lands where it was meant to even if the settings change before the writer gets to it."""
    return _uri(), (os.getenv("MONGODB_DB") or settings.MONGODB_DB).strip()


def _timeouts(uri: str) -> dict:
    lowered = uri.lower()
    return {name: ms for name, ms in DEFAULT_TIMEOUTS_MS.items() if name.lower() not in lowered}


def refused(exc: Exception) -> bool:
    """A failure that will repeat on every call until someone changes something: MongoDB is unreachable, or it refuses the credentials."""
    return isinstance(exc, ConnectionFailure) or (isinstance(exc, OperationFailure) and exc.code in (UNAUTHORIZED, AUTHENTICATION_FAILED))


def store_failed(exc: Exception, uri: str | None = None) -> None:
    """After a failure that will repeat, MongoDB is not tried again for RETRY_AFTER_S, so intake isn't slowed by every audit write."""
    uri, now = uri or _uri(), time.monotonic()
    if refused(exc) and _down.get(uri, 0) <= now:
        _down[uri] = now + RETRY_AFTER_S


def short(exc: Exception) -> str:
    """An error for a log line: cut short, and never the connection string (it can hold a password)."""
    return f"{type(exc).__name__}: {str(exc)[:200]}"


def db(where: tuple[str, str] | None = None):
    """The database, with its collections and indexes created on first use. MONGODB_URI and MONGODB_DB are read on each call
    (or given as `where`, see target()), so a test or a deployment can switch them. Raises when MongoDB can't be reached:
    callers that must not fail catch STORE_ERRORS."""
    uri, name = where or target()
    if _down.get(uri, 0) > time.monotonic():
        raise ConnectionFailure("MongoDB was unreachable or refused the credentials a moment ago, so it is not tried again yet")
    with _lock:
        client = _clients.get(uri)
        if client is None:
            try:
                client = _clients[uri] = MongoClient(uri, appname="questlight-resume-intake", **_timeouts(uri))  # connects lazily, on the first operation
            except ValueError:  # some malformed strings (a bad port, say) come out of the driver as a plain ValueError
                raise ConfigurationError("MONGODB_URI is not a valid connection string") from None  # its text may hold a password
    database = client[name] if name else client.get_default_database(default=settings.DEFAULT_MONGODB_DB)
    key = (uri, database.name)
    if key not in _ready:
        try:
            _create_indexes(database)
        except PyMongoError as exc:
            if isinstance(exc, ConnectionFailure) or (isinstance(exc, OperationFailure) and exc.code == AUTHENTICATION_FAILED):
                store_failed(exc, uri)  # unreachable, or the credentials are wrong: nothing can be written either
                raise
            # Anything else (a user who may write but not create indexes, say) must not stop the audit log: say so once and carry on.
            print(f"[audit] WARNING: couldn't create the indexes ({short(exc)}). Logging goes on without them; the README lists the indexes to create by hand")
        _ready.add(key)  # only after it worked (or was refused for a reason that won't change), so a MongoDB that was down is tried again
    return database


def _create_indexes(database) -> None:
    database[settings.AUDIT_COLLECTION].create_index("run_id")
    database[settings.AUDIT_COLLECTION].create_index("ts")
    database[settings.TRACE_COLLECTION].create_index([("trace_id", ASCENDING), ("seq", ASCENDING)])
    database[settings.TRACE_COLLECTION].create_index("parent_id")
    database[settings.USAGE_EVENTS_COLLECTION].create_index([("trace_id", ASCENDING), ("span_id", ASCENDING)], unique=True)
    database[settings.USAGE_EVENTS_COLLECTION].create_index("ts")
    database[settings.USAGE_DAILY_COLLECTION].create_index([("day", ASCENDING), ("provider", ASCENDING), ("model", ASCENDING)], unique=True)
    from app.agent import bulk  # here, not at the top: bulk imports this module
    bulk.create_indexes(database)


def ensure_schema() -> None:
    """Creates the collections and indexes now (at startup), so they exist before the first upload."""
    db()


def plain(value):
    """A copy of a dict of facts that MongoDB can store: JSON types only (anything else becomes its text), None when empty."""
    return json.loads(json.dumps(value, default=str)) if value else None


# ---------- the background writer ----------
# The app answers every request on one thread. A MongoDB call made there holds up every other request until MongoDB answers,
# which is up to 5 s when it is slow or down. So the audit rows and the traces are handed to this one background thread
# instead: the caller carries on at once, and only this thread waits for MongoDB. Writes run one at a time, in order.

QUEUE_MAX = 10000   # writes waiting at most; beyond this they are dropped, with a warning
FLUSH_WAIT_S = 10   # how long flush() waits at most

_writer_lock = threading.Lock()
_jobs: queue.Queue = queue.Queue()
_writer = None
_writer_pid = None
_dropped = 0


def submit(write) -> None:
    """Hands write() (a MongoDB write that deals with its own errors) to the writer thread and returns at once."""
    global _dropped
    _start_writer()
    if _jobs.qsize() >= QUEUE_MAX:
        _dropped += 1
        if _dropped == 1 or _dropped % 1000 == 0:
            print(f"[audit] WARNING: too many MongoDB writes are waiting; {_dropped} dropped so far", flush=True)
        return
    _jobs.put(write)


def flush(timeout_s: float = FLUSH_WAIT_S) -> None:
    """Waits until every write handed over so far is done (at most timeout_s). The pages call it before they read, so they show
    the run that just finished. Never call it on the request thread itself: it waits."""
    if _writer is None or not _writer.is_alive() or _writer_pid != os.getpid():
        return
    done = threading.Event()
    _jobs.put(done)
    done.wait(timeout_s)


def _start_writer() -> None:
    global _writer, _writer_pid, _jobs
    with _writer_lock:
        if _writer_pid != os.getpid():  # a new process (a forked worker) starts with an empty queue of its own
            _writer_pid, _jobs, _writer = os.getpid(), queue.Queue(), None
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(target=_write_forever, name="mongo-writer", daemon=True)
            _writer.start()


def _write_forever() -> None:
    while True:
        job = _jobs.get()
        if isinstance(job, threading.Event):
            job.set()
            continue
        try:
            job()
        except Exception as exc:  # a write that failed in a way it didn't expect must not stop the writer
            print(f"[audit] WARNING: a MongoDB write failed ({short(exc)})", flush=True)


class Run:
    """One uploaded file going through the pipeline. Call .log() at each step."""

    def __init__(self, file: str, data: bytes, channel: str = CHANNEL):
        self.run_id = uuid.uuid4().hex[:12]
        self.file = file
        self.file_hash = hashlib.sha256(data).hexdigest() if data else None
        self.channel = channel

    def log(self, step: str, decision: str, reason: str = "", record_id: str | None = None, **details) -> None:
        # The row is made now (so its time is the step's time) and written by the background writer, so intake never waits
        # for MongoDB. A broken log must not stop intake, but it must be loud: a silent gap would make the reports wrong.
        row = {
            "ts": now_ist().isoformat(timespec="seconds"),  # IST, ISO 8601 with the +05:30 offset
            "run_id": self.run_id,      # ties together the steps of one upload
            "channel": self.channel,
            "file": self.file,
            "file_hash": self.file_hash,  # sha256 of the file
            "step": step,               # intake | junk_check | parse | load_questlight ...
            "decision": decision,
            "reason": reason,
            "record_id": record_id,     # Questlight applicant ID (CAN-...), once there is one
            "details": plain(details)}  # small facts: rule signals, missing field names. Never candidate data
        where = target()

        def write() -> None:
            try:
                db(where)[settings.AUDIT_COLLECTION].insert_one(row)
            except STORE_ERRORS as exc:
                store_failed(exc, where[0])
                print(f"[audit] WARNING: couldn't write to the audit log ({short(exc)})", flush=True)

        submit(write)


def _row(doc: dict) -> dict:
    row = dict(doc)
    row["id"] = str(row.pop("_id"))
    return row


def read_db():
    """The database for a page that reads it: the writes still waiting are done first, so the page shows the latest runs."""
    flush()
    return db()


def recent(limit: int = 200) -> list:
    return [_row(d) for d in read_db()[settings.AUDIT_COLLECTION].find().sort("_id", -1).limit(limit)]


ERROR_DECISIONS = ("error", "failed")


def _outcome(steps: list) -> str:
    """The one decision that sums up a run: the profile result if it got that far, else the screening result, else
    whatever happened last (an intake error, or a JD run's last step)."""
    for step in ("load_questlight", "junk_check"):
        found = [s["decision"] for s in steps if s["step"] == step]
        if found:
            return found[-1]
    return steps[-1]["decision"]


def runs_page(limit: int = 20, offset: int = 0) -> list:
    """One entry per run (a resume, or a JD), newest first by when it came in, each with all its steps oldest first, for
    the log page: one row per resume that opens to show its steps. offset skips that many runs, for paging."""
    coll = read_db()[settings.AUDIT_COLLECTION]
    ids = [g["_id"] for g in coll.aggregate([
        {"$group": {"_id": "$run_id", "first": {"$min": "$_id"}}},
        {"$sort": {"first": -1}}, {"$skip": offset}, {"$limit": limit}])]
    steps = {}
    for d in coll.find({"run_id": {"$in": ids}}).sort("_id", 1):
        steps.setdefault(d["run_id"], []).append(_row(d))
    out = []
    for run_id in ids:
        rows = steps[run_id]
        out.append({"run_id": run_id, "ts": rows[0]["ts"], "file": rows[0]["file"], "channel": rows[0]["channel"],
                    "record_id": next((r["record_id"] for r in reversed(rows) if r["record_id"]), None),
                    "outcome": _outcome(rows), "errors": sum(r["decision"] in ERROR_DECISIONS for r in rows), "steps": rows})
    return out


def run_total() -> int:
    counted = list(read_db()[settings.AUDIT_COLLECTION].aggregate([{"$group": {"_id": "$run_id"}}, {"$count": "n"}]))
    return counted[0]["n"] if counted else 0


def summary(since: str | None = None) -> dict:
    """Counts per step and decision, e.g. {"junk_check": {"junk": 3, "accepted": 10, "needs_review": 1}}.
    since: an ISO 8601 IST timestamp (with +05:30); only rows at or after it are counted."""
    out = {}
    for g in read_db()[settings.AUDIT_COLLECTION].aggregate([
            {"$match": {"ts": {"$gte": since or ""}}},
            {"$group": {"_id": {"step": "$step", "decision": "$decision"}, "n": {"$sum": 1}}},
            {"$sort": {"_id.step": 1, "_id.decision": 1}}]):
        out.setdefault(g["_id"]["step"], {})[g["_id"]["decision"]] = g["n"]
    return out


# Steps of runs that start from a job, not from a file (the agent finding candidates for a job, or adding them to it).
# Such a run is not "a file that came in", so it is left out of the file counts below.
JOB_STEPS = ("find_candidates", "add_to_screening")


def run_count(since: str | None = None) -> int:
    """How many files came in (one run per file)."""
    counted = list(read_db()[settings.AUDIT_COLLECTION].aggregate([
        {"$match": {"ts": {"$gte": since or ""}, "step": {"$nin": list(JOB_STEPS)}}},
        {"$group": {"_id": "$run_id"}},
        {"$count": "n"}]))
    return counted[0]["n"] if counted else 0


def recent_runs(limit: int = 10) -> list:
    """The latest runs, newest first, one entry per file: when, which file, and each step's decision."""
    coll = read_db()[settings.AUDIT_COLLECTION]
    latest = [g["_id"] for g in coll.aggregate([
        {"$match": {"step": {"$nin": list(JOB_STEPS)}}},
        {"$group": {"_id": "$run_id", "last": {"$max": "$_id"}}},
        {"$sort": {"last": -1}},
        {"$limit": limit}])]
    runs = {}
    for r in coll.find({"run_id": {"$in": latest}}).sort("_id", 1):
        run = runs.setdefault(r["run_id"], {"run_id": r["run_id"], "ts": r["ts"], "channel": r["channel"],
                                            "file": r["file"], "record_id": None, "steps": {}})
        run["steps"][r["step"]] = r["decision"]
        run["record_id"] = r["record_id"] or run["record_id"]
        run["last_reason"] = r["reason"]
    return list(runs.values())[::-1]  # rows came oldest first, so runs did too
