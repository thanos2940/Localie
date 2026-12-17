"""Write translations back into the game's file format."""
from __future__ import annotations

import shutil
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


def build(project: Project, fallback: str | None = None, verify_lslib: bool = True,
          progress: Callable[[str], None] = lambda m: None) -> dict:
    source = project.config.get("source_path")
    if not source or not Path(source).is_file():
        raise FileNotFoundError(f"source file not found: {source}")
    texts, counts = collect_texts(project, fallback)
    fallback = counts["fallback"]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = project.path("build", stamp)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / Path(source).name
    progress(f"Writing {out.name} ({counts['translated']:,} translated strings)…")
    report = project.adapter.build(source, out, texts)
    progress("Verifying the new file…")
    back = {e.uid: e.text for e in project.adapter.extract(out)}
    mismatches = sum(1 for uid, t in texts.items() if back.get(uid) != t)
    report.update(counts=counts, path=str(out), size=out.stat().st_size, verified=mismatches == 0,
                  mismatches=mismatches, fallback=fallback, at=db.now())
    if verify_lslib:
        try:
            from ..adapters.bg3 import lslib
            if project.config["game"] == "bg3" and lslib.available():
                report["lslib_files"] = len(lslib.list_package(out))
        except Exception as exc:  # LSLib is a cross-check only
            report["lslib_error"] = str(exc)[:300]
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
    if project.config.get("game") == "generic":   # many files, each with its own way back: export them
        from . import gamefiles
        project.update_settings({"game_dir": game_dir})
        return gamefiles.export_to_game(project, reason="install")
    built_path = Path(built)
    if not built_path.is_file():
        raise FileNotFoundError(built)
    dest = project.adapter.install_target(Path(game_dir), built_path.name)
    if not dest.parent.is_dir():
        raise FileNotFoundError(f"{dest.parent} does not exist — is the game folder right?")
    backup = dest.with_name(dest.name + ".localie-original")
    made_backup = False
    if dest.is_file() and not backup.exists():
        shutil.copy2(dest, backup)
        made_backup = True
    shutil.copy2(built_path, dest)
    return {"installed": str(dest), "backup": str(backup) if backup.exists() else None, "backup_created": made_backup}


def restore(project: Project, game_dir: str, name: str) -> dict:
    if project.config.get("game") == "generic":
        from . import gamefiles
        return gamefiles.restore_original(project)
    dest = project.adapter.install_target(Path(game_dir), name)
    backup = dest.with_name(dest.name + ".localie-original")
    if not backup.is_file():
        raise FileNotFoundError(f"no backup at {backup}")
    shutil.copy2(backup, dest)
    return {"restored": str(dest)}
