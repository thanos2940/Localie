"""What a project keeps on disk, and cleaning it: finished batch folders, old history rows, old builds."""
from __future__ import annotations

import os
import shutil
import sqlite3
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from . import db

if TYPE_CHECKING:
    from .project import Project

REBUILDABLE = ("BRIEF.md", "context.json", "source.txt")   # never read again once a batch is finished


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.is_file() else 0
    except OSError:
        return 0


def folder_size(path: Path) -> tuple[int, int]:
    """Return ``(bytes, files)`` of everything under ``path``, or ``(0, 0)`` if it does not exist."""
    root = Path(path)
    try:
        if not root.is_dir():
            return 0, 0
    except OSError:
        return 0, 0
    total_bytes = 0
    total_files = 0
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            # not entry.stat(): Windows lists an old size for a file that is open (the database)
                            total_bytes += os.lstat(entry.path).st_size
                            total_files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total_bytes, total_files


def sizes(project: Project) -> dict:
    """Measure the disk usage of each part of a project and the history row count."""
    work_dir = project.path("work")
    work_bytes, work_files = folder_size(work_dir)
    work_folders = 0
    work_archives = 0
    try:
        if work_dir.is_dir():
            with os.scandir(work_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            work_folders += 1
                        elif (
                            entry.is_file(follow_symlinks=False)
                            and entry.name.startswith("archive-")
                            and entry.name.endswith(".zip")
                        ):
                            work_archives += 1
                    except OSError:
                        continue
    except OSError:
        pass

    build_dir = project.path("build")
    build_bytes, _ = folder_size(build_dir)
    build_count = 0
    try:
        if build_dir.is_dir():
            with os.scandir(build_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            build_count += 1
                    except OSError:
                        continue
    except OSError:
        pass

    db_bytes = _file_size(project.path("localie.db")) + _file_size(project.path("localie.db-wal"))
    history_rows = project.conn.execute("SELECT count(*) FROM history").fetchone()[0]
    total_bytes, _ = folder_size(project.folder)

    return {
        "database": db_bytes,
        "work": {
            "bytes": work_bytes,
            "files": work_files,
            "folders": work_folders,
            "archives": work_archives,
        },
        "builds": {"bytes": build_bytes, "count": build_count},
        "backups": folder_size(project.path("backups"))[0],
        "logs": folder_size(project.path("logs"))[0],
        "source": folder_size(project.path("source"))[0],
        "history": history_rows,
        "total": total_bytes,
    }


def trim_task(folder: Path) -> int:
    """Delete rebuildable files in one batch folder; return the bytes freed."""
    root = Path(folder)
    try:
        if not root.is_dir():
            return 0
    except OSError:
        return 0
    freed = 0
    for name in REBUILDABLE:
        p = root / name
        try:
            if not p.is_file():
                continue
            size = p.stat().st_size
            p.unlink()
            freed += size
        except OSError:
            continue
    return freed


def trim_finished(project: Project) -> dict:
    """Delete rebuildable files from every finished (non-open) batch folder."""
    folders = 0
    freed = 0
    for (task_id,) in project.conn.execute("SELECT id FROM tasks WHERE status != 'open'"):
        bytes_freed = trim_task(project.path("work", task_id))
        if bytes_freed > 0:
            folders += 1
            freed += bytes_freed
    return {"folders": folders, "bytes": freed}


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def archive_finished(project: Project, days: int, now: datetime | None = None) -> dict:
    """Pack finished batch folders older than ``days`` days into monthly zip archives and delete them."""
    if days <= 0:
        return {"folders": 0, "bytes": 0, "archives": []}

    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    cutoff = ref_now - timedelta(days=days)

    by_month: dict[str, list[tuple[str, Path]]] = {}
    rows = project.conn.execute(
        "SELECT id, finished_at FROM tasks WHERE status != 'open' AND finished_at IS NOT NULL"
    ).fetchall()
    for task_id, finished_at in rows:
        dt = _parse_utc(finished_at)
        if dt is None or dt >= cutoff:
            continue
        folder = project.path("work", task_id)
        if not folder.is_dir():
            continue
        zip_name = f"archive-{dt.year:04d}-{dt.month:02d}.zip"
        by_month.setdefault(zip_name, []).append((task_id, folder))

    if not by_month:
        return {"folders": 0, "bytes": 0, "archives": []}

    work_dir = project.path("work")
    packed_folders = 0
    packed_bytes = 0
    archives: list[str] = []

    for zip_name in sorted(by_month):
        group = by_month[zip_name]
        to_remove: list[tuple[Path, int]] = []
        zip_path = work_dir / zip_name
        with zipfile.ZipFile(zip_path, "a", zipfile.ZIP_DEFLATED) as zf:
            existing = set(zf.namelist())
            for task_id, folder in group:
                folder_bytes, _ = folder_size(folder)
                trim_task(folder)
                files = sorted((p for p in folder.iterdir() if p.is_file()), key=lambda p: p.name)
                for f in files:
                    arcname = f"{task_id}/{f.name}"
                    if arcname not in existing:
                        zf.write(f, arcname)
                        existing.add(arcname)
                to_remove.append((folder, folder_bytes))

        for folder, folder_bytes in to_remove:
            shutil.rmtree(folder, ignore_errors=True)
            packed_folders += 1
            packed_bytes += folder_bytes
        archives.append(zip_name)

    return {"folders": packed_folders, "bytes": packed_bytes, "archives": archives}


def prune_history(conn: sqlite3.Connection, keep: int) -> int:
    """Delete old model rows from ``history``, keeping ``keep`` newest per unit and all human edits."""
    if keep <= 0:
        return 0
    cur = conn.execute(
        "DELETE FROM history WHERE id IN ("
        "  SELECT id FROM ("
        "    SELECT id, row_number() OVER (PARTITION BY unit_id ORDER BY id DESC) AS rn"
        "    FROM history WHERE coalesce(origin, '') != 'human')"
        "  WHERE rn > ?)",
        (keep,),
    )
    return cur.rowcount


def prune_builds(project: Project, keep: int) -> dict:
    """Remove all but the newest ``keep`` build folders under ``build/``."""
    if keep <= 0:
        return {"removed": 0, "bytes": 0}
    root = project.path("build")
    if not root.is_dir():
        return {"removed": 0, "bytes": 0}
    dirs = sorted((d for d in root.iterdir() if d.is_dir() and not d.is_symlink()), key=lambda d: d.name)
    if len(dirs) <= keep:
        return {"removed": 0, "bytes": 0}
    removed = 0
    freed = 0
    for d in dirs[:-keep]:
        size_before, _ = folder_size(d)
        shutil.rmtree(d, ignore_errors=True)
        size_after, _ = folder_size(d)
        freed += max(0, size_before - size_after)
        if not d.exists():
            removed += 1
    return {"removed": removed, "bytes": freed}


def clean(
    project: Project,
    vacuum: bool = False,
    progress: Callable[[str], None] = lambda m: None,
    now: datetime | None = None,
    keep_work_days: int | None = None,
    keep_history: int | None = None,
    keep_builds: int | None = None,
) -> dict:
    """Run all retention steps according to the project's settings (or explicit overrides)."""
    s = project.settings
    days = int(s.get("keep_work_days", 30) if keep_work_days is None else keep_work_days)
    keep_hist = int(s.get("keep_history", 3) if keep_history is None else keep_history)
    keep_blds = int(s.get("keep_builds", 3) if keep_builds is None else keep_builds)

    before = sizes(project)

    progress("Trimming finished batch folders…")
    trimmed = trim_finished(project)

    progress("Packing old batch folders…")
    archived = archive_finished(project, days, now=now)

    progress("Removing old history…")
    with db.Tx(project.conn):
        history_rows = prune_history(project.conn, keep_hist)

    progress("Removing old builds…")
    builds = prune_builds(project, keep_blds)

    if vacuum:
        progress("Compacting the database…")
        project.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        project.conn.execute("VACUUM")
        # the compacted copy is written through the write-ahead file: fold it back or the disk holds both
        project.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    after = sizes(project)
    return {
        "before": before,
        "after": after,
        "freed": before["total"] - after["total"],
        "trimmed": trimmed,
        "archived": archived,
        "history_rows": history_rows,
        "builds": builds,
    }
