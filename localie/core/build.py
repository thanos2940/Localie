"""Write translations back into the game's file format."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Callable

from . import db
from .project import TRANSLATED, Project


def collect_texts(project: Project, fallback: str | None = None) -> tuple[dict[str, str], dict]:
    """uid -> text for a build: translations, else the reference (if chosen), else the original."""
    fallback = fallback or project.settings["build_fallback"]
    texts: dict[str, str] = {}
    counts = {"translated": 0, "reference": 0, "source": 0, "feminine_variants": 0, "fallback": fallback}
    for r in project.conn.execute("SELECT uid, status, target, target_f, ref FROM units WHERE status != 'obsolete'"):
        if r["status"] in TRANSLATED and r["target"]:
            texts[r["uid"]] = r["target"]
            counts["translated"] += 1
            if r["target_f"]:
                counts["feminine_variants"] += 1
        elif fallback == "reference" and r["ref"] and r["status"] != "skip":
            texts[r["uid"]] = r["ref"]
            counts["reference"] += 1
        else:
            counts["source"] += 1
    return texts, counts


def _norm_nl(text: str) -> str:
    return text.replace("\r\n", "\n")


def verify_entries(orig_entries, back_entries, texts: dict[str, str]) -> int:
    """Count mismatches between ``back_entries`` and ``orig_entries`` with ``texts`` applied.

    Verifies total entry count, entry order/keys, duplicate keys, translated entries, and
    untranslated entries using CRLF-normalized text comparison.
    """
    expected = [(e.uid, _norm_nl(texts[e.uid] if e.uid in texts else e.text)) for e in orig_entries]
    actual = [(e.uid, _norm_nl(e.text)) for e in back_entries]
    if actual == expected:
        exp_keys = {k for k, _ in expected}
        return sum(1 for uid in texts if uid not in exp_keys)
    mismatches = abs(len(actual) - len(expected))
    for exp_item, act_item in zip(expected, actual):
        if exp_item != act_item:
            mismatches += 1
    return max(mismatches, 1)


def build(project: Project, fallback: str | None = None, verify_lslib: bool = True,
          progress: Callable[[str], None] = lambda m: None) -> dict:
    source = project.config.get("source_path")
    if not source or not Path(source).is_file():
        raise FileNotFoundError(f"source file not found: {source}")
    texts, counts = collect_texts(project, fallback)
    fallback = counts["fallback"]
    not_stored: dict[str, str | None] = {}
    if hasattr(project.adapter, "filter_texts"):
        kept_texts, not_stored = project.adapter.filter_texts(texts)
    else:
        kept_texts = texts
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = project.path("build", stamp)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / Path(source).name
    progress(f"Writing {out.name} ({counts['translated']:,} translated strings)…")
    report = project.adapter.build(source, out, kept_texts)
    progress("Verifying the new file…")
    try:
        orig_entries = project.adapter.extract(source, written=True)
    except TypeError:
        orig_entries = project.adapter.extract(source)
    back_entries = project.adapter.extract(out)
    mismatches = verify_entries(orig_entries, back_entries, kept_texts)
    problems: list[str] = []
    if not_stored:
        from . import gamefolder
        problems.append(
            f"{len(not_stored)} strings could not be stored as written in the game's file format; "
            f"they were left in the original language (see Quality checks: “{gamefolder.FORMAT_LABEL}”)"
        )
        gamefolder._flag_not_stored(project, not_stored)
    report.update(counts=counts, path=str(out), size=out.stat().st_size, verified=mismatches == 0,
                  mismatches=mismatches, fallback=fallback, at=db.now(),
                  not_stored=sorted(not_stored)[:500], problems=problems)
    verify = getattr(project.adapter, "verify_build", None)
    if verify_lslib and callable(verify):
        try:
            extra = verify(out)
            if isinstance(extra, dict):
                report.update(extra)
        except Exception as exc:  # external verification is a cross-check only
            report["verify_error"] = str(exc)[:300]
    return report


def _find_build_artifact(build_dir: Path) -> Path | None:
    if not build_dir.is_dir():
        return None
    for pat in ("*.pak", "*.loca", "*.xml", "manifest.json"):
        matches = sorted(build_dir.glob(pat))
        if matches:
            return matches[0]
    files = sorted(f for f in build_dir.iterdir() if f.is_file())
    return files[0] if files else None


def list_builds(project: Project) -> list[dict]:
    root = project.path("build")
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            f = _find_build_artifact(d)
            if f is None:
                continue
            is_manifest = f.name == "manifest.json"
            if is_manifest:
                files_dir = d / "files"
                total_size = f.stat().st_size + sum(
                    p.stat().st_size for p in files_dir.rglob("*") if p.is_file()
                ) if files_dir.is_dir() else f.stat().st_size
                file_name = f"{project.slug}-{d.name}.zip"
            else:
                total_size = f.stat().st_size
                file_name = f.name
            out.append({
                "name": d.name,
                "file_name": file_name,
                "path": str(f),
                "size": total_size,
                "is_archive": is_manifest,
                "at": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds"),
            })
    return out


def resolve_build_artifact(project: Project, build_name: str) -> tuple[Path, str, bool]:
    """Safely resolve a standalone build directory and primary artifact for download.

    Returns ``(artifact_path, download_filename, is_manifest_bundle)``.
    Raises ``ValueError`` on invalid/unsafe names and ``FileNotFoundError`` if missing.
    """
    import re
    if not build_name or not re.fullmatch(r"[A-Za-z0-9._-]+", build_name) or build_name in (".", ".."):
        raise ValueError("invalid build name")
    root = project.path("build").resolve()
    target_dir = (root / build_name).resolve()
    if root not in target_dir.parents or not target_dir.is_dir():
        raise FileNotFoundError(f"build not found: {build_name}")
    artifact = _find_build_artifact(target_dir)
    if artifact is None:
        raise FileNotFoundError(f"no build artifact in {build_name}")
    is_manifest = artifact.name == "manifest.json"
    download_name = f"{project.slug}-{build_name}.zip" if is_manifest else artifact.name
    return artifact, download_name, is_manifest


def install(project: Project, built: str, game_dir: str) -> dict:
    """Copy a built file into the game, keeping a one-time backup of the original."""
    hook = getattr(project.adapter, "install", None)
    if callable(hook):
        return hook(project, built, game_dir)
    if not built or "\x00" in str(built):
        raise ValueError("build path is invalid")
    build_root = project.path("build").resolve()
    try:
        built_path = Path(built).resolve()
    except OSError as exc:
        raise ValueError(f"invalid build path: {built}") from exc
    if build_root not in built_path.parents:
        raise ValueError("build artifact must reside inside the project's build directory")
    if not built_path.exists():
        raise FileNotFoundError(built)
    if not built_path.is_file():
        raise ValueError(f"build artifact is not a regular file: {built}")
    dest = project.adapter.install_target(Path(game_dir), built_path.name)
    if not dest.parent.is_dir():
        raise FileNotFoundError(f"{dest.parent} does not exist — is the game folder right?")
    from .gamefiles import atomic_copy
    backup = dest.with_name(dest.name + ".localie-original")
    made_backup = False
    if dest.is_file() and not backup.exists():
        atomic_copy(dest, backup)
        made_backup = True
    atomic_copy(built_path, dest)
    return {"installed": str(dest), "backup": str(backup) if backup.exists() else None, "backup_created": made_backup}


def restore(project: Project, game_dir: str, name: str) -> dict:
    hook = getattr(project.adapter, "restore", None)
    if callable(hook):
        return hook(project, game_dir, name)
    dest = project.adapter.install_target(Path(game_dir), name)
    backup = dest.with_name(dest.name + ".localie-original")
    if not backup.is_file():
        raise FileNotFoundError(f"no backup at {backup}")
    from .gamefiles import atomic_copy
    atomic_copy(backup, dest)
    return {"restored": str(dest)}
