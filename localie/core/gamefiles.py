"""The game's own files, used where they are: the original is kept as a backup next to the game's
file, the project reads its source from that backup, and exports go straight into the game."""
from __future__ import annotations

import hashlib
import os
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from . import db, pathguard
from .atomic import atomic_copy_file, staged_file
from .build import ExportBlockedError, collect_texts, hard_qa_error_counts, verify_entries
from .project import Project, normalize_game_dir

_LOCKS_LOCK = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}
_LANG_CACHE: dict[tuple, str] = {}


class GameLocked(Exception):
    """The game holds the file open (it is running)."""


class GameBusy(Exception):
    """Another game file operation (export, restore, or rescan) is already running for this project."""


def atomic_copy(src: Path, dst: Path, locked_msg: str | None = None) -> None:
    """Copy ``src`` to ``dst`` atomically via an exclusive sibling temp file and ``os.replace``."""
    atomic_copy_file(
        src,
        dst,
        on_permission_error=GameLocked,
        locked_msg=locked_msg or f"{dst.name} is in use — close the game first.",
    )


def _lock_key(project: Project) -> str:
    """Return the mutex key for ``project``: normalized ``game_dir`` when set, else ``project.slug``."""
    norm = normalize_game_dir(project.settings.get("game_dir") or project.config.get("game_dir") or "")
    return f"dir:{norm}" if norm else f"slug:{project.slug}"


def _lock(project: Project) -> threading.Lock:
    key = _lock_key(project)
    with _LOCKS_LOCK:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


@contextmanager
def _acquire_lock(project: Project, *, blocking: bool = False, action: str = "operation") -> Iterator[None]:
    """Acquire the per-project game-file lock in non-blocking (fail-fast) or blocking mode."""
    lock = _lock(project)
    if not lock.acquire(blocking=blocking):
        raise GameBusy(f"Cannot run {action}: another game file operation is already running for this project.")
    try:
        yield
    finally:
        lock.release()


def _allowed_work_roots(project: Project, game_dir: str | Path | None) -> list[Path]:
    """Canonical allowed roots for ``work_dir``: project folder, game_dir, and default sibling Localie-work."""
    roots: list[Path] = [project.folder.resolve()]
    if game_dir:
        roots.append(Path(game_dir).resolve())
        if hasattr(project.adapter, "default_work_dir"):
            default_work = Path(project.adapter.default_work_dir(game_dir))
            # Keep the final component unresolved so a symlink at Localie-work pointing outside is rejected.
            roots.append(default_work.parent.resolve() / default_work.name)
    return roots


def validate_settings(project: Project, settings: dict) -> dict:
    """Validate single-file game path settings against their allowed containment boundaries."""
    game_dir = settings.get("game_dir") or ""
    source_override = settings.get("game_source_file") or ""
    context_override = settings.get("game_context_files") or ""
    work_override = settings.get("work_dir") or ""

    if (source_override or context_override) and not game_dir:
        raise ValueError("set the game folder first")

    if source_override:
        pathguard.resolve_contained_path(
            game_dir,
            source_override,
            base_root=game_dir,
            allow_root=False,
            label="game source file",
        )

    if context_override:
        for entry in [x.strip() for x in context_override.split(";") if x.strip()]:
            pathguard.resolve_contained_path(
                game_dir,
                entry,
                base_root=game_dir,
                allow_root=False,
                label="game context file",
            )

    if work_override:
        work_roots = _allowed_work_roots(project, game_dir or None)
        pathguard.resolve_contained_path(
            work_roots,
            work_override,
            base_root=game_dir or project.folder,
            allow_root=True,
            resolve_roots=False,
            label="work directory",
        )

    return settings


def _contained_in_game(game_dir: str | Path, candidate: str | Path, label: str) -> Path:
    return pathguard.resolve_contained_path(
        game_dir,
        candidate,
        base_root=game_dir,
        allow_root=False,
        label=label,
    )


def paths(project: Project) -> dict:
    s = project.settings
    game_dir = s.get("game_dir")
    if not game_dir or not hasattr(project.adapter, "game_paths"):
        return {}
    p = project.adapter.game_paths(game_dir)
    source_cand = s.get("game_source_file") or p["source"]
    p["source"] = _contained_in_game(game_dir, source_cand, "game source file")
    if s.get("game_context_files"):
        ctx_raw = [x.strip() for x in s["game_context_files"].split(";") if x.strip()]
    else:
        ctx_raw = list(p.get("context") or [])
    p["context"] = [_contained_in_game(game_dir, c, "game context file") for c in ctx_raw]
    suffix = getattr(project.adapter, "BACKUP_SUFFIX", ".localie-original")
    p["backup"] = _contained_in_game(game_dir, p["source"].with_name(p["source"].name + suffix), "game backup file")
    work_cand = s.get("work_dir") or project.adapter.default_work_dir(game_dir)
    p["work"] = pathguard.resolve_contained_path(
        _allowed_work_roots(project, game_dir),
        work_cand,
        base_root=game_dir,
        allow_root=True,
        resolve_roots=False,
        label="work directory",
    )
    return p


def _hash(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def file_language(project: Project, path: Path) -> str | None:
    """'source' (the original text), 'translated' (target-language text), 'other', or None if missing.
    Judged by comparing a sample with the project's own strings, so it also works for Latin targets."""
    path = Path(path)
    if not path.is_file():
        return None
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime)
    if key in _LANG_CACHE:
        return _LANG_CACHE[key]
    try:
        entries = [e for e in project.adapter.extract(path) if e.text.strip()]
    except Exception:
        return "other"
    sample = entries[:: max(1, len(entries) // 3000)]
    known = {r["uid"]: (r["source"], r["target"], r["ref"]) for r in project.conn.execute(
        f"SELECT uid, source, target, ref FROM units WHERE uid IN ({','.join('?' * len(sample))})", [e.uid for e in sample])}
    same_source = sum(1 for e in sample if e.uid in known and known[e.uid][0] == e.text)
    translated = sum(1 for e in sample if e.uid in known and e.text in (known[e.uid][1], known[e.uid][2]))
    script = project.lang.script
    in_target = sum(1 for e in sample if script and script.search(e.text))
    n = max(1, len(sample))
    if same_source / n >= 0.6:
        verdict = "source"
    elif translated / n >= 0.3 or (script and in_target / n >= 0.2):
        verdict = "translated"
    else:
        verdict = "other"
    _LANG_CACHE[key] = verdict
    return verdict


def _file_info(project: Project, path: Path | None) -> dict | None:
    if path is None:
        return None
    path = Path(path)
    if not path.is_file():
        return {"path": str(path), "exists": False}
    st = path.stat()
    return {"path": str(path), "exists": True, "size": st.st_size,
            "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")}


def _generic(project: Project) -> bool:
    return project.config.get("game") == "generic"


def status(project: Project) -> dict:
    if _generic(project):
        from . import gamefolder
        return gamefolder.status(project)
    s = project.settings
    detected = project.adapter.detect_game_dirs() if hasattr(project.adapter, "detect_game_dirs") else []
    problem = ""
    try:
        p = paths(project)
    except ValueError as exc:        # e.g. a work folder saved before its place was restricted: still show the page
        p, problem = {}, str(exc)
    out = {"game_dir": s.get("game_dir", ""), "detected": detected, "configured": bool(p),
           "export_mode": s.get("export_mode"), "export_min_gap": s.get("export_min_gap"),
           "export_interval": s.get("export_interval"),
           "export_min_status": s.get("export_min_status", "translated"),
           "export_qa_gate": s.get("export_qa_gate", "off"),
           "qa_hard_errors": hard_qa_error_counts(project),
           "project_source": project.config.get("source_path", ""),
           "last_export": db.get_meta(project.conn, "last_export"), "context": db.get_meta(project.conn, "context_mined")}
    if problem:
        out["problem"] = f"{problem}. Correct or clear it under “Other files and work folder”, then save."
    if not p:
        return out
    src, backup = _file_info(project, p["source"]), _file_info(project, p["backup"])
    if src.get("exists"):
        src["language"] = file_language(project, p["source"])
    if backup.get("exists"):
        backup["language"] = file_language(project, p["backup"])
    out.update(source=src, backup=backup, work_dir=str(p["work"]),
               context_files=[_file_info(project, c) for c in p["context"]],
               using_backup=Path(project.config.get("source_path") or "-").resolve() == p["backup"].resolve())
    return out


def ensure_original(project: Project, candidate: str | None = None) -> dict:
    """Keep a copy of the original-language file next to the game's file and read the source from it.
    The original is taken from the game's file if it is still the original, else from ``candidate``
    or the project's current source file — never from a translated file."""
    p = paths(project)
    if not p:
        raise ValueError("set the game folder first")
    backup = p["backup"]
    made = None
    if not (backup.is_file() and file_language(project, backup) == "source"):
        for c in [p["source"], candidate, project.config.get("source_path")]:
            if c and Path(c).is_file() and Path(c).resolve() != backup.resolve() and file_language(project, Path(c)) == "source":
                atomic_copy(Path(c), backup)
                made = str(c)
                break
        else:
            raise ValueError(f"No original {p['source'].name} found: the game's file is not the original and no other copy "
                             f"was given. Restore it (Steam/GOG 'verify game files'), or pick an original copy.")
    project.update_config({"source_path": str(backup)})
    return {"backup": str(backup), "copied_from": made}


def export_status(written_files: list[str], problems: list[str], fonts_applied: int = 0) -> str:
    """Compute normalized export outcome status: 'ok', 'partial', or 'failed'."""
    if not problems:
        return "ok"
    if written_files or fonts_applied > 0:
        return "partial"
    return "failed"


def export_destination(written_files: list[str], fallback: str) -> str:
    """Human-readable destination summary for an export run."""
    if len(written_files) == 1:
        return written_files[0]
    if 1 < len(written_files) <= 3:
        return ", ".join(written_files)
    if len(written_files) > 3:
        return f"{len(written_files)} files in {fallback}"
    return str(fallback)


def export_to_game(project: Project, fallback: str | None = None, reason: str = "manual",
                   progress: Callable[[str], None] = lambda m: None,
                   min_status: str | None = None, qa_gate: str | None = None) -> dict:
    """Build the translated file and put it in the game's place (atomic replace on the game's disk)."""
    with _acquire_lock(project, blocking=False, action="export"):
        if _generic(project):
            from . import gamefolder
            return gamefolder.export(project, fallback, reason, progress, min_status=min_status, qa_gate=qa_gate)
        p = paths(project)
        if not p:
            raise ValueError("set the game folder first")
        game_dir = project.settings["game_dir"]
        live, backup = p["source"], p["backup"]
        if not backup.is_file():
            ensure_original(project)
        result: dict = {"reason": reason}
        last = db.get_meta(project.conn, "last_export") or {}
        if live.is_file():
            st = live.stat()
            ours = (last.get("size"), last.get("mtime")) == (st.st_size, st.st_mtime)
            if not ours and file_language(project, live) == "source" and _hash(live) != _hash(backup):
                # the game put a new original in place (a patch, or "verify game files")
                progress("The game's file was replaced by a new original — refreshing the backup and re-importing…")
                prev = _contained_in_game(game_dir, backup.with_name(backup.name + ".prev"), "game backup file")
                atomic_copy(backup, prev)
                atomic_copy(live, backup)
                result["game_updated"] = project.import_source(str(backup), progress=progress)
        progress("Collecting translations…")
        texts, counts = collect_texts(project, fallback, min_status=min_status, qa_gate=qa_gate)
        with staged_file(live) as tmp:
            progress(f"Writing {live.name} ({counts['translated']:,} translated strings)…")
            report = project.adapter.build(backup, tmp, texts, fast=True)
            bad = verify_entries(project.adapter.extract(backup), project.adapter.extract(tmp), texts)
            if bad:
                raise RuntimeError(f"the new file did not verify ({bad} strings differ); the game's file was not touched")
            try:
                os.replace(tmp, live)
            except PermissionError:
                raise GameLocked(f"{live.name} is in use — is the game running? The export will be retried later.") from None
        st = live.stat()
        written_files = [str(live)]
        problems: list[str] = []
        info = {
            "at": db.now(),
            "path": str(live),
            "size": st.st_size,
            "mtime": st.st_mtime,
            "counts": counts,
            "reason": reason,
            "entries": report["entries"],
            "status": export_status(written_files, problems),
            "written_files": written_files,
            "destination": export_destination(written_files, str(live)),
            "problems": problems,
        }
        db.set_meta(project.conn, "last_export", info)
        result.update(info)
        return result


def restore_original(project: Project, *, wait: bool = False) -> dict:
    with _acquire_lock(project, blocking=wait, action="restore"):
        if _generic(project):
            from . import gamefolder
            return gamefolder.restore(project)
        p = paths(project)
        if not p or not p["backup"].is_file():
            raise FileNotFoundError("no backup of the original next to the game's file")
        atomic_copy(p["backup"], p["source"], f"{p['source'].name} is in use — close the game first.")
        db.set_meta(project.conn, "last_export", None)
        return {"restored": str(p["source"])}
