"""Background jobs (import, glossary bootstrap, QA, build) with progress messages."""
from __future__ import annotations

import threading
import time
import traceback
import uuid
from typing import Callable

from ..core import db

_JOBS: dict[str, dict] = {}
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
