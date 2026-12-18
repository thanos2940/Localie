"""Background jobs (import, glossary bootstrap, QA, build) with progress messages."""
from __future__ import annotations

import threading
import time
import traceback
import uuid
from typing import Callable, Iterable

from ..core import db

_JOBS: dict[str, dict] = {}
_COALESCED: dict[str, dict] = {}
_LOCK = threading.Lock()
KEEP_SECONDS = 600        # a finished job's result stays this long
MAX_MESSAGES = 200        # progress lines kept per job (the newest)
# jobs that leave nothing half-written when they stop between two progress messages
CANCELLABLE = {"scan", "qa", "build", "clean"}


class Cancelled(Exception):
    """Raised inside a job (from its progress callback) after someone asked it to stop."""


def _forget_old() -> None:
    limit = time.monotonic() - KEEP_SECONDS
    with _LOCK:
        for job_id in [k for k, j in _JOBS.items() if j["_done"] and j["_done"] < limit]:
            del _JOBS[job_id]


def start(label: str, fn: Callable[[Callable[[str], None]], object]) -> str:
    _forget_old()
    job_id = uuid.uuid4().hex[:10]
    job = {"id": job_id, "label": label, "status": "running", "messages": [], "result": None, "error": None,
           "started_at": db.now(), "finished_at": None, "can_cancel": label in CANCELLABLE,
           "_stop": False, "_done": 0.0}
    with _LOCK:
        _JOBS[job_id] = job

    def progress(msg: str) -> None:
        if job["_stop"]:
            raise Cancelled()
        job["messages"].append(msg)
        del job["messages"][:-MAX_MESSAGES]

    def runner():
        try:
            job["result"] = fn(progress)
            job["status"] = "done"
        except Cancelled:
            job["status"] = "cancelled"
            job["messages"].append("Stopped.")
        except Exception as exc:  # reported to the GUI
            job["status"] = "error"
            job["error"] = str(exc)
            job["trace"] = traceback.format_exc()[-3000:]
        finally:
            job["finished_at"] = db.now()
            job["_done"] = time.monotonic()

    threading.Thread(target=runner, name=f"job-{label}", daemon=True).start()
    return job_id


def get(job_id: str) -> dict | None:
    """The job as the GUI sees it (without the internal fields)."""
    job = _JOBS.get(job_id)
    return {k: v for k, v in job.items() if not k.startswith("_")} if job else None


def cancel(job_id: str) -> bool:
    """Ask a running job to stop at its next progress message. False: unknown, finished, or not stoppable."""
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
    fn: Callable[[list, Callable[[str], None]], object],
) -> str:
    """Queue ``items`` onto a single background worker per ``key``.

    If a worker is already running for ``key``, ``items`` are merged into its pending queue and the
    running job's ID is returned without starting a second concurrent thread. The worker drains
    queued items in batches until empty so overlapping requests never contend on SQLite writes."""
    _forget_old()
    batch_items = [x for x in items if x is not None]
    with _LOCK:
        slot = _COALESCED.setdefault(key, {"running": False, "pending": set(), "job_id": None})
        slot["pending"].update(batch_items)
        if slot["running"] and slot["job_id"]:
            return slot["job_id"]
        job_id = uuid.uuid4().hex[:10]
        job = {"id": job_id, "label": label, "status": "running", "messages": [], "result": None, "error": None,
               "started_at": db.now(), "finished_at": None, "can_cancel": label in CANCELLABLE,
               "_stop": False, "_done": 0.0}
        _JOBS[job_id] = job
        slot["running"] = True
        slot["job_id"] = job_id

    def progress(msg: str) -> None:
        if job["_stop"]:
            raise Cancelled()
        job["messages"].append(msg)
        del job["messages"][:-MAX_MESSAGES]

    def runner():
        acc = None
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
            job["result"] = acc
            job["status"] = "done"
        except Cancelled:
            job["status"] = "cancelled"
            job["messages"].append("Stopped.")
        except Exception as exc:
            job["status"] = "error"
            job["error"] = str(exc)
            job["trace"] = traceback.format_exc()[-3000:]
        finally:
            with _LOCK:
                if slot.get("job_id") == job_id:
                    slot["running"] = False
            job["finished_at"] = db.now()
            job["_done"] = time.monotonic()

    threading.Thread(target=runner, name=f"job-{label}", daemon=True).start()
    return job_id
