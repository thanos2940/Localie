"""Background jobs (import, glossary bootstrap, QA, build) with progress messages."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Iterable

from ..core import build as builder, db, gamefiles, glossary, tasks
from ..formats.base import FormatError

log = logging.getLogger(__name__)
_USER_ERRORS = (
    ValueError,
    LookupError,
    FileNotFoundError,
    FileExistsError,
    tasks.TaskError,
    db.SchemaError,
    FormatError,
    gamefiles.GameBusy,
    gamefiles.GameLocked,
    builder.ExportBlockedError,
)


def _safe_error_message(exc: Exception) -> str:
    if isinstance(exc, _USER_ERRORS) and not isinstance(exc, KeyError):
        return str(exc) or exc.__class__.__name__
    return "Internal server error"

_JOBS: dict[str, dict] = {}
_COALESCED: dict[str, dict] = {}
_LOCK = threading.Lock()
KEEP_SECONDS = 600        # a finished job's result stays this long
MAX_MESSAGES = 200        # progress lines kept per job (the newest)
# jobs that leave nothing half-written when they stop between two progress messages
CANCELLABLE = {
    "scan", "qa", "build", "clean", "context", "fonts", "rescan",
    "group-rescan", "glossary", "glossary-propagate",
}


class Cancelled(Exception):
    """Raised inside a job (from its progress callback) after someone asked it to stop."""


def _forget_old_locked() -> None:
    now = time.monotonic()
    limit = now - KEEP_SECONDS
    unseen_limit = now - max(KEEP_SECONDS, 0.5) if KEEP_SECONDS >= 0 else limit
    for job_id in [
        k for k, j in _JOBS.items()
        if j["_done"] and j["_done"] < (limit if j.get("_seen") else unseen_limit)
    ]:
        del _JOBS[job_id]


def _forget_old() -> None:
    with _LOCK:
        _forget_old_locked()


def _project_set(project: str | None, projects: Iterable[str] | None) -> set[str]:
    tracked: set[str] = set()
    if project:
        tracked.add(project)
    if projects:
        for slug in projects:
            if slug:
                tracked.add(slug)
    return tracked


def start(
    label: str,
    fn: Callable[[Callable[[str], None]], object],
    *,
    project: str | None,
    projects: Iterable[str] | None = None,
) -> str:
    job_id = uuid.uuid4().hex[:10]
    tracked_projects = _project_set(project, projects)
    job = {"id": job_id, "label": label, "status": "running", "messages": [], "result": None, "error": None,
           "started_at": db.now(), "finished_at": None, "can_cancel": label in CANCELLABLE,
           "_stop": False, "_done": 0.0, "_project": project, "_projects": tracked_projects, "_thread": None}
    with _LOCK:
        _forget_old_locked()
        _JOBS[job_id] = job

    def progress(msg: str) -> None:
        with _LOCK:
            if job["_stop"]:
                raise Cancelled()
            job["messages"].append(msg)
            del job["messages"][:-MAX_MESSAGES]

    def runner():
        try:
            res = fn(progress)
            with _LOCK:
                job["result"] = res
                job["status"] = "done"
        except Cancelled:
            with _LOCK:
                job["status"] = "cancelled"
                job["messages"].append("Stopped.")
                del job["messages"][:-MAX_MESSAGES]
        except Exception as exc:  # reported to the GUI
            log.exception("Background job %s (label=%s, project=%s) failed", job_id, label, project)
            err = _safe_error_message(exc)
            with _LOCK:
                job["status"] = "error"
                job["error"] = err
        finally:
            finished_at = db.now()
            done_mono = time.monotonic()
            with _LOCK:
                job["finished_at"] = finished_at
                job["_done"] = done_mono

    thread = threading.Thread(target=runner, name=f"job-{label}", daemon=True)
    job["_thread"] = thread
    with _LOCK:
        _JOBS[job_id] = job
        thread.start()
    return job_id


def get(job_id: str) -> dict | None:
    """The job as the GUI sees it (without the internal fields)."""
    with _LOCK:
        _forget_old_locked()
        job = _JOBS.get(job_id)
        if not job:
            return None
        if job["_done"]:
            job["_seen"] = True
        snap = {k: v for k, v in job.items() if not k.startswith("_")}
        snap["messages"] = list(job["messages"])
        return snap


def cancel(job_id: str) -> bool:
    """Ask a running job to stop at its next progress message. False: unknown, finished, or not stoppable."""
    with _LOCK:
        job = _JOBS.get(job_id)
        if not job or job["status"] != "running" or not job["can_cancel"]:
            return False
        job["_stop"] = True
        return True


def cancel_and_wait(slug: str, timeout: float = 5.0) -> bool:
    """Cancel cancellable jobs for ``slug``, clear pending coalesced items, and wait for workers to exit.

    Non-cancellable jobs (e.g. ``import``, ``export``) are not interrupted mid-transaction; their
    worker threads are still awaited up to ``timeout`` seconds. Returns ``True`` when all matching
    worker threads have finished, or ``False`` if any remain alive after ``timeout``.
    """
    threads: list[threading.Thread] = []
    with _LOCK:
        for slot in _COALESCED.values():
            slot_projects = slot.get("projects") or set()
            if slot.get("project") == slug or slug in slot_projects:
                slot["pending"].clear()
        for job in _JOBS.values():
            job_projects = job.get("_projects") or set()
            if job.get("_project") != slug and slug not in job_projects:
                continue
            if job["status"] == "running" and job["can_cancel"]:
                job["_stop"] = True
            t = job.get("_thread")
            if t is not None and t.is_alive():
                threads.append(t)

    deadline = time.monotonic() + max(0.0, timeout)
    current = threading.current_thread()
    for t in threads:
        if t is current:
            continue
        remaining = max(0.0, deadline - time.monotonic())
        try:
            t.join(timeout=remaining)
        except RuntimeError:
            pass

    return not any(t.is_alive() for t in threads)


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
    project: str | None = None,
    projects: Iterable[str] | None = None,
) -> str:
    """Queue ``items`` onto a single background worker per ``key``.

    If a worker is already running for ``key``, ``items`` are merged into its pending queue and the
    running job's ID is returned without starting a second concurrent thread. The worker drains
    queued items in batches until empty so overlapping requests never contend on SQLite writes."""
    batch_items = [x for x in items if x is not None]
    tracked_projects = _project_set(project, projects)
    with _LOCK:
        _forget_old_locked()
        slot = _COALESCED.setdefault(
            key,
            {"running": False, "pending": set(), "job_id": None, "project": project, "projects": set()},
        )
        if project is not None:
            slot["project"] = project
        slot_projects = slot.setdefault("projects", set())
        if tracked_projects:
            slot_projects.update(tracked_projects)
        slot["pending"].update(batch_items)
        if slot["running"] and slot["job_id"]:
            running_job = _JOBS.get(slot["job_id"])
            if running_job is not None and tracked_projects:
                running_job.setdefault("_projects", set()).update(tracked_projects)
            return slot["job_id"]
        job_id = uuid.uuid4().hex[:10]
        job = {"id": job_id, "label": label, "status": "running", "messages": [], "result": None, "error": None,
               "started_at": db.now(), "finished_at": None, "can_cancel": label in CANCELLABLE,
               "_stop": False, "_done": 0.0, "_project": project, "_projects": set(slot_projects), "_thread": None}

        def progress(msg: str) -> None:
            with _LOCK:
                if job["_stop"]:
                    raise Cancelled()
                job["messages"].append(msg)
                del job["messages"][:-MAX_MESSAGES]

        def runner():
            acc = None
            try:
                while True:
                    with _LOCK:
                        if job["_stop"]:
                            raise Cancelled()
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
                with _LOCK:
                    job["result"] = acc
                    job["status"] = "done"
            except Cancelled:
                with _LOCK:
                    job["status"] = "cancelled"
                    job["messages"].append("Stopped.")
                    del job["messages"][:-MAX_MESSAGES]
            except Exception as exc:
                log.exception("Background job %s (label=%s, project=%s) failed", job_id, label, project)
                err = _safe_error_message(exc)
                with _LOCK:
                    job["status"] = "error"
                    job["error"] = err
            finally:
                finished_at = db.now()
                done_mono = time.monotonic()
                with _LOCK:
                    if slot.get("job_id") == job_id:
                        slot["running"] = False
                    job["finished_at"] = finished_at
                    job["_done"] = done_mono

        thread = threading.Thread(target=runner, name=f"job-{label}", daemon=True)
        job["_thread"] = thread
        _JOBS[job_id] = job
        slot["running"] = True
        slot["job_id"] = job_id
        thread.start()
    return job_id


def schedule_glossary_propagation(
    folder: Path,
    slug: str,
    terms: Iterable[str],
    *,
    persist: bool = True,
    is_deleting: Callable[[], bool] | None = None,
) -> str | None:
    """Persist pending glossary terms (when ``persist`` is True) and coalesce propagation onto one worker per project.

    Completed terms are removed from ``meta`` only after ``glossary.propagate`` commits and only when
    not already re-queued in the coalesced slot's pending set."""
    clean = glossary._dedupe_terms(terms)
    if not clean:
        return None
    if (is_deleting and is_deleting()) or not (folder / "project.json").is_file():
        return None

    from ..core.project import Project

    if persist:
        p = Project(folder)
        try:
            with db.Tx(p.conn):
                glossary.add_pending_propagation(p.conn, clean)
        finally:
            p.close()

    key = f"glossary_propagate:{slug}"

    def work(batch: list[str], progress):
        if (is_deleting and is_deleting()) or not (folder / "project.json").is_file():
            return {"terms": 0, "checked": 0, "updated": 0, "flagged": 0, "cleared": 0, "stale": {}}
        p = Project(folder)
        try:
            res = glossary.propagate(p.conn, p.lang, ordinary=p.vocab(), terms=batch, progress=progress, project=p)
            with _LOCK:
                slot = _COALESCED.get(key)
                still_queued = {str(t).strip().lower() for t in slot["pending"]} if slot else set()
            completed = [t for t in batch if str(t).strip().lower() not in still_queued]
            if completed:
                with db.Tx(p.conn):
                    glossary.remove_pending_propagation(p.conn, completed)
            return res
        finally:
            p.close()

    return coalesce(key, "glossary-propagate", clean, work, project=slug)


def resume_pending_glossary_propagation(
    folder: Path,
    slug: str,
    *,
    conn=None,
    is_deleting: Callable[[], bool] | None = None,
) -> str | None:
    """Re-schedule any leftover deferred glossary propagation terms persisted in ``meta``."""
    if (is_deleting and is_deleting()) or not (folder / "project.json").is_file():
        return None
    existing_job = active_job(f"glossary_propagate:{slug}")
    if existing_job:
        return existing_job
    if conn is not None:
        pending = glossary.get_pending_propagation(conn)
    else:
        from ..core.project import Project

        p = Project(folder)
        try:
            pending = glossary.get_pending_propagation(p.conn)
        finally:
            p.close()
    if not pending:
        return None
    return schedule_glossary_propagation(folder, slug, pending, persist=False, is_deleting=is_deleting)
