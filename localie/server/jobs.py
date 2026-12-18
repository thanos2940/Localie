"""Background jobs (import, glossary bootstrap, QA, build, etc.) with SQLite persistence and structured progress."""
from __future__ import annotations

import atexit
import json
import os
import sqlite3
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from .. import paths
from ..core import db

_JOBS: dict[str, dict] = {}
_COALESCED: dict[str, dict] = {}
_LOCK = threading.Lock()
_CONN: sqlite3.Connection | None = None
_CONN_PATH: Path | None = None
KEEP_SECONDS = int(os.environ.get("LOCALIE_JOB_RETENTION_SECONDS", str(7 * 24 * 3600)))
MAX_MESSAGES = 200        # progress lines kept per job (the newest)
DB_PATH: Path | None = None

CANCELLABLE = {
    "scan",
    "qa",
    "build",
    "clean",
    "import",
    "export",
    "context",
    "rescan",
    "glossary",
    "fonts",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    status      TEXT NOT NULL,
    messages    TEXT NOT NULL DEFAULT '[]',
    result      TEXT,
    error       TEXT,
    trace       TEXT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    finished_ts REAL,
    updated_at  TEXT NOT NULL,
    can_cancel  INTEGER NOT NULL DEFAULT 0,
    percent     REAL,
    current     INTEGER,
    total       INTEGER,
    stage       TEXT
);
CREATE INDEX IF NOT EXISTS ix_jobs_started ON jobs(started_at DESC);
CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status);
"""


class Cancelled(Exception):
    """Raised inside a job (from its progress callback) after someone asked it to stop."""


def report(
    progress: Callable | None,
    msg: str,
    *,
    percent: float | None = None,
    current: int | None = None,
    total: int | None = None,
    stage: str | None = None,
) -> None:
    """Emit structured progress when the callback supports it, otherwise fall back to plain ``progress(msg)``."""
    if progress is None:
        return
    if getattr(progress, "_structured", False):
        progress(msg, percent=percent, current=current, total=total, stage=stage)
    else:
        progress(msg)


def _db_path() -> Path:
    if DB_PATH is not None:
        return Path(DB_PATH)
    return Path(paths.PROJECTS_DIR) / "jobs.db"


def _close_conn() -> None:
    global _CONN, _CONN_PATH
    if _CONN is not None:
        try:
            _CONN.close()
        except sqlite3.Error:
            pass
        _CONN = None
        _CONN_PATH = None


def close() -> None:
    """Close the cached SQLite connection (used on shutdown or when switching directories)."""
    with _LOCK:
        _close_conn()


atexit.register(close)


def _conn() -> sqlite3.Connection:
    """Return the persistent SQLite connection for the current DB path. Caller must hold ``_LOCK``."""
    global _CONN, _CONN_PATH
    path = _db_path()
    if _CONN is not None and _CONN_PATH == path and path.exists():
        return _CONN
    _close_conn()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(_SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "finished_ts" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN finished_ts REAL")
    except Exception:
        conn.close()
        raise
    _CONN = conn
    _CONN_PATH = path
    return conn


def _json_dumps(value) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _json_loads(raw: str | None, default=None):
    if not raw:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def _row_to_dict(row: sqlite3.Row) -> dict:
    d = {
        "id": row["id"],
        "label": row["label"],
        "status": row["status"],
        "messages": _json_loads(row["messages"], []),
        "result": _json_loads(row["result"], None),
        "error": row["error"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "can_cancel": bool(row["can_cancel"]),
        "percent": row["percent"],
        "current": row["current"],
        "total": row["total"],
        "stage": row["stage"],
    }
    if row["trace"]:
        d["trace"] = row["trace"]
    return d


def _public(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith("_")}


def _insert_job(job: dict) -> None:
    _conn().execute(
        "INSERT INTO jobs (id, label, status, messages, result, error, trace, started_at, finished_at, finished_ts, "
        "updated_at, can_cancel, percent, current, total, stage) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            job["id"],
            job["label"],
            job["status"],
            _json_dumps(job["messages"]),
            _json_dumps(job["result"]),
            job["error"],
            job.get("trace"),
            job["started_at"],
            job["finished_at"],
            job.get("_finished_ts"),
            db.now(),
            int(bool(job["can_cancel"])),
            job["percent"],
            job["current"],
            job["total"],
            job["stage"],
        ),
    )


def _update_job(job: dict) -> None:
    _conn().execute(
        "UPDATE jobs SET status=?, messages=?, result=?, error=?, trace=?, finished_at=?, finished_ts=?, updated_at=?, "
        "percent=?, current=?, total=?, stage=? WHERE id=?",
        (
            job["status"],
            _json_dumps(job["messages"]),
            _json_dumps(job["result"]),
            job["error"],
            job.get("trace"),
            job["finished_at"],
            job.get("_finished_ts"),
            db.now(),
            job["percent"],
            job["current"],
            job["total"],
            job["stage"],
            job["id"],
        ),
    )


def mark_interrupted() -> int:
    """Mark any previously ``running`` jobs in SQLite as ``interrupted`` (called on server startup)."""
    now = db.now()
    now_ts = time.time()
    with _LOCK:
        conn = _conn()
        rows = conn.execute("SELECT id, messages FROM jobs WHERE status = 'running'").fetchall()
        if not rows:
            return 0
        for row in rows:
            msgs = _json_loads(row["messages"], [])
            msgs.append("Interrupted by server restart.")
            msgs = msgs[-MAX_MESSAGES:]
            conn.execute(
                "UPDATE jobs SET status='interrupted', error=?, messages=?, finished_at=?, finished_ts=?, updated_at=? "
                "WHERE id=?",
                ("Interrupted by server restart.", _json_dumps(msgs), now, now_ts, now, row["id"]),
            )
        return len(rows)


def prune(max_age_seconds: float | None = None) -> int:
    """Remove finished persisted job rows older than ``max_age_seconds`` (defaults to ``KEEP_SECONDS``)."""
    window = KEEP_SECONDS if max_age_seconds is None else max_age_seconds
    if window is None or window < 0:
        return 0
    cutoff_ts = time.time() - window
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(seconds=window)).isoformat(timespec="seconds")
    with _LOCK:
        cur = _conn().execute(
            "DELETE FROM jobs WHERE status != 'running' AND ("
            "(finished_ts IS NOT NULL AND finished_ts <= ?) OR "
            "(finished_ts IS NULL AND coalesce(finished_at, started_at) < ?))",
            (cutoff_ts, cutoff_iso),
        )
        return cur.rowcount


def init() -> dict:
    """Initialize job persistence on server startup: mark unfinished jobs interrupted and prune old rows."""
    with _LOCK:
        _JOBS.clear()
        _COALESCED.clear()
        _close_conn()
    interrupted = mark_interrupted()
    pruned = prune()
    return {"interrupted": interrupted, "pruned": pruned}


def _forget_old() -> None:
    limit = time.monotonic() - KEEP_SECONDS
    with _LOCK:
        for job_id in [k for k, j in _JOBS.items() if j["_done"] and j["_done"] <= limit]:
            del _JOBS[job_id]


def start(label: str, fn: Callable[[Callable[..., None]], object]) -> str:
    _forget_old()
    prune()
    job_id = uuid.uuid4().hex[:10]
    job = {
        "id": job_id,
        "label": label,
        "status": "running",
        "messages": [],
        "result": None,
        "error": None,
        "started_at": db.now(),
        "finished_at": None,
        "can_cancel": label in CANCELLABLE,
        "percent": None,
        "current": None,
        "total": None,
        "stage": None,
        "_stop": False,
        "_done": 0.0,
        "_finished_ts": None,
    }
    with _LOCK:
        _JOBS[job_id] = job
        _insert_job(job)

    def progress(
        msg: str | None = None,
        *,
        percent: float | None = None,
        current: int | None = None,
        total: int | None = None,
        stage: str | None = None,
    ) -> None:
        if job["_stop"]:
            raise Cancelled()
        with _LOCK:
            if msg is not None:
                job["messages"].append(str(msg))
                del job["messages"][:-MAX_MESSAGES]
            if current is not None:
                job["current"] = int(current)
            if total is not None:
                job["total"] = int(total)
            if percent is not None:
                job["percent"] = max(0.0, min(100.0, round(float(percent), 1)))
            elif current is not None and total is not None and total > 0:
                job["percent"] = max(0.0, min(100.0, round(100.0 * current / total, 1)))
            if stage is not None:
                job["stage"] = str(stage)
            _update_job(job)

    progress._structured = True

    def runner():
        status = "done"
        res = None
        err = None
        trace = None
        try:
            res = fn(progress)
        except Cancelled:
            status = "cancelled"
        except Exception as exc:  # reported to the GUI
            status = "error"
            err = str(exc)
            trace = traceback.format_exc()[-3000:]
        with _LOCK:
            job["status"] = status
            if status == "done":
                job["result"] = res
                if job["percent"] is not None:
                    job["percent"] = 100.0
            elif status == "cancelled":
                job["messages"].append("Stopped.")
                del job["messages"][:-MAX_MESSAGES]
            elif status == "error":
                job["error"] = err
                job["trace"] = trace
            job["finished_at"] = db.now()
            job["_finished_ts"] = time.time()
            job["_done"] = time.monotonic()
            _update_job(job)

    threading.Thread(target=runner, name=f"job-{label}", daemon=True).start()
    return job_id


def get(job_id: str) -> dict | None:
    """The job as the GUI sees it (without the internal fields)."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            return _public(job)
        row = _conn().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _row_to_dict(row) if row else None


def list_jobs(status: str | None = None, limit: int = 50) -> list[dict]:
    """Return active and recent jobs sorted newest first, optionally filtered by status."""
    lim = min(max(int(limit or 50), 1), 200)
    statuses = [s.strip() for s in (status or "").split(",") if s.strip()]
    with _LOCK:
        conn = _conn()
        if statuses:
            placeholders = ",".join("?" * len(statuses))
            rows = conn.execute(
                f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (*statuses, lim),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (lim,),
            ).fetchall()
        out = []
        for row in rows:
            live = _JOBS.get(row["id"])
            out.append(_public(live) if live is not None else _row_to_dict(row))
        return out


def cancel(job_id: str) -> bool:
    """Ask a running job to stop at its next progress message. False: unknown, finished, or not stoppable."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job or job["status"] != "running" or not job["can_cancel"]:
            return False
        job["_stop"] = True
        return True


def active_job(key: str) -> str | None:
    """Job ID of an active coalesced job for ``key``, or None if idle."""
    with _LOCK:
        slot = _COALESCED.get(key)
        if slot and slot["running"]:
            return slot["job_id"]
    return None


def coalesce(
    key: str,
    label: str,
    items: Iterable,
    fn: Callable[[list, Callable[..., None]], object],
) -> str:
    """Queue ``items`` onto a single background worker per ``key``.

    If a worker is already running for ``key``, ``items`` are merged into its pending queue and the
    running job's ID is returned without starting a second concurrent thread. The worker drains
    queued items in batches until empty so overlapping requests never contend on SQLite writes."""
    _forget_old()
    prune()
    batch_items = [x for x in items if x is not None]
    with _LOCK:
        slot = _COALESCED.setdefault(key, {"running": False, "pending": set(), "job_id": None})
        slot["pending"].update(batch_items)
        if slot["running"] and slot["job_id"]:
            return slot["job_id"]
        job_id = uuid.uuid4().hex[:10]
        job = {
            "id": job_id,
            "label": label,
            "status": "running",
            "messages": [],
            "result": None,
            "error": None,
            "started_at": db.now(),
            "finished_at": None,
            "can_cancel": label in CANCELLABLE,
            "percent": None,
            "current": None,
            "total": None,
            "stage": None,
            "_stop": False,
            "_done": 0.0,
            "_finished_ts": None,
        }
        _JOBS[job_id] = job
        _insert_job(job)
        slot["running"] = True
        slot["job_id"] = job_id

    def progress(
        msg: str | None = None,
        *,
        percent: float | None = None,
        current: int | None = None,
        total: int | None = None,
        stage: str | None = None,
    ) -> None:
        if job["_stop"]:
            raise Cancelled()
        with _LOCK:
            if msg is not None:
                job["messages"].append(str(msg))
                del job["messages"][:-MAX_MESSAGES]
            if current is not None:
                job["current"] = int(current)
            if total is not None:
                job["total"] = int(total)
            if percent is not None:
                job["percent"] = max(0.0, min(100.0, round(float(percent), 1)))
            elif current is not None and total is not None and total > 0:
                job["percent"] = max(0.0, min(100.0, round(100.0 * current / total, 1)))
            if stage is not None:
                job["stage"] = str(stage)
            _update_job(job)

    progress._structured = True

    def runner():
        acc = None
        status = "done"
        err = None
        trace = None
        try:
            while True:
                with _LOCK:
                    if not slot["pending"]:
                        slot["running"] = False
                        break
                    batch = list(slot["pending"])
                    slot["pending"].clear()
                res = fn(batch, progress)
                if isinstance(acc, dict) and isinstance(res, dict):
                    merged = dict(acc)
                    for k, v in res.items():
                        if isinstance(v, int) and isinstance(merged.get(k), int):
                            merged[k] += v
                        elif isinstance(v, dict) and isinstance(merged.get(k), dict):
                            merged[k] = {**merged[k], **v}
                        else:
                            merged[k] = v
                    acc = merged
                else:
                    acc = res
        except Cancelled:
            status = "cancelled"
        except Exception as exc:
            status = "error"
            err = str(exc)
            trace = traceback.format_exc()[-3000:]
        finally:
            with _LOCK:
                if slot.get("job_id") == job_id:
                    slot["running"] = False
                job["status"] = status
                if status == "done":
                    job["result"] = acc
                    if job["percent"] is not None:
                        job["percent"] = 100.0
                elif status == "cancelled":
                    job["messages"].append("Stopped.")
                    del job["messages"][:-MAX_MESSAGES]
                elif status == "error":
                    job["error"] = err
                    job["trace"] = trace
                job["finished_at"] = db.now()
                job["_finished_ts"] = time.time()
                job["_done"] = time.monotonic()
                _update_job(job)

    threading.Thread(target=runner, name=f"job-{label}", daemon=True).start()
    return job_id
