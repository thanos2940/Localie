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


def list_builds(project: Project) -> list[dict]:
    root = project.path("build")
    out = []
    if root.is_dir():
        for d in sorted(root.iterdir(), reverse=True):
            for f in [*d.glob("*.pak"), *d.glob("manifest.json")]:
                out.append({"name": d.name, "path": str(f), "size": f.stat().st_size,
                            "at": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds")})
    return out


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
