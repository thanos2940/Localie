"""Command line used by translation agents (Claude Code, Antigravity, Gemini CLI) and the GUI launcher.

    .venv\\Scripts\\python.exe -m localie auto <folder>   scan, create project and translate automatically
    .venv\\Scripts\\python.exe -m localie doctor          check Python, optional packages, and tools
    .venv\\Scripts\\python.exe -m localie next            claim the next batch and build its workspace
    .venv\\Scripts\\python.exe -m localie check [task]    report what is missing or wrong (changes nothing)
    .venv\\Scripts\\python.exe -m localie submit [task]   validate and save the batch
    .venv\\Scripts\\python.exe -m localie gui             open the Localie GUI
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
from pathlib import Path

from .core import tasks
from .core.project import Project


def _p(args) -> Project:
    return Project.find(getattr(args, "project", None))


def _print_task(info: dict) -> None:
    folder = info["path"]
    print(f"Task {info['id']} ({info['kind']}, {info['unit_count']} items) claimed.")
    print(f"Workspace: {folder}")
    print(f"  1. Read {folder}\\BRIEF.md")
    work = "glossary.txt" if info["kind"] == "glossary" else "translation.txt"
    print(f"  2. Edit {folder}\\{work}")
    if info["kind"] != "glossary":
        print(f"  3. New recurring terms -> {folder}\\new_terms.json")
    print(f"  Then: check {info['id']}  /  submit {info['id']}")


def _print_report(r: dict, limit: int = 60) -> None:
    print(f"Task {r['task_id']}: {r['done']}/{r['total']} lines OK, {len(r['remaining'])} not done, "
          f"{len(r['errors'])} with errors, {len(r['warnings'])} with warnings.")
    for p in r["problems"]:
        print(f"  ! {p}")
    if r["remaining"]:
        nums = r["remaining"]
        print(f"  Not translated yet: {', '.join(map(str, nums[:40]))}{' …' if len(nums) > 40 else ''}")
    shown = 0
    for n, issues in sorted(r["errors"].items()):
        for i in issues:
            if shown < limit:
                print(f"  ERROR {n}: {i['msg']}")
            shown += 1
    for n, issues in sorted(r["warnings"].items()):
        for i in issues:
            if shown < limit:
                print(f"  warn  {n}: {i['msg']}")
            shown += 1
    if shown > limit:
        print(f"  … {shown - limit} more")


def cmd_projects(args):
    for p in Project.all():
        s = p.stats()
        print(f"{p.slug:30} {p.name:40} {s['done']:>8,}/{s['active']:,} ({s['percent']}%)")


def cmd_status(args):
    p = _p(args)
    s = p.stats()
    print(f"{p.name}: {s['done']:,}/{s['active']:,} strings translated ({s['percent']}%), "
          f"{s['unique_left']:,} unique texts left.")
    for kind, k in sorted(s["by_kind"].items()):
        print(f"  {kind:12} total {k['total']:>7,}  new {k.get('new', 0):>7,}  done "
              f"{k.get('translated', 0) + k.get('checked', 0) + k.get('reviewed', 0):>7,}")
    g = s["glossary"]
    print(f"  glossary: {g.get('approved', 0)} approved, {g.get('proposed', 0)} proposed, {g.get('candidate', 0)} candidates")


def cmd_next(args):
    p = _p(args)
    kind = "glossary" if args.glossary else "review" if args.review else "translate"
    info = tasks.claim(p, kind=kind, unit_kind=args.kind, agent=args.agent, max_units=args.units)
    if info is None:
        print("No pending items." if kind != "glossary" else "No glossary candidates left.")
        return
    _print_task(info)


def cmd_active(args):
    p = _p(args)
    rows = tasks.list_tasks(p, status="open")
    if not rows:
        print("No open tasks.")
    for t in rows:
        pr = t.get("progress", {})
        done = pr.get("done")
        print(f"{t['id']:28} {t['kind']:9} agent={t['agent'] or '-':10} "
              f"{(str(done) + '/' + str(pr.get('total'))) if done is not None else str(pr.get('changed', 0)) + ' changed'}  {t['path']}")


def cmd_check(args):
    _print_report(tasks.check(_p(args), args.task))


def cmd_submit(args):
    p = _p(args)
    r = tasks.submit(p, args.task, partial=args.partial, agent=args.agent)
    if not r.get("ok"):
        _print_report(r)
        print("Not submitted. Fix the lines above in the work file and run submit again"
              " (or --partial to save the valid lines and return the rest to the queue).")
        sys.exit(1)
    t = r.get("terms") or {}
    print(f"Submitted {r['task_id']}: {r['saved']} saved, {r['released']} returned to the queue, "
          f"{t.get('added', 0)} new glossary terms, {t.get('conflicts', 0)} glossary conflicts noted.")
    if r["warnings"]:
        print(f"  {len(r['warnings'])} lines have warnings kept for review in the GUI (QA).")
    sync_warning = r.get("sync_warning")
    if sync_warning:
        warn_msg = sync_warning.get("message") if isinstance(sync_warning, dict) else str(sync_warning)
        print(f"  Warning: {warn_msg}")


def cmd_release(args):
    r = tasks.release(_p(args), args.task)
    print(f"Released {r['task_id']} ({r['released']} items back in the queue).")


def cmd_scan(args):
    import json

    from .scan import scanner
    rep = scanner.scan(args.folder, args.source, args.lang,
                       progress=(lambda m: print(m, file=sys.stderr)) if not args.json else (lambda m: None))
    if args.json:
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=1))
    else:
        scanner.print_report(rep)


def cmd_auto(args):
    """Scan a game folder, create a project, and start continuous translation."""
    from .formats import language
    from .scan import scanner

    folder = Path(args.folder).resolve()
    target_code = (args.lang or "el").strip().lower()
    source_code = (args.source or "en").strip().lower()
    target_lang_name = args.language or language.name(target_code)

    # 1. Scan
    print(f"Scanning {folder}…")
    rep = scanner.scan(folder, source_lang=source_code, target_lang=target_code,
                       progress=lambda m: print(m, file=sys.stderr))
    scanner.print_report(rep)

    # 2. Resources / BG3
    is_bg3 = rep.adapter == "bg3"
    if not is_bg3:
        if args.all:
            chosen = [r for r in rep.resources
                      if r.format and not r.engine_text and (r.language in (source_code, None, "", "unknown")
                                       or source_code in (r.languages or []))]
        else:
            chosen = [r for r in rep.resources if r.selected]
        if not chosen:
            print("Nothing Localie can read was found in this folder.")
            sys.exit(4)

    # 3. Check existing project for this game folder and target code
    existing = None
    for cand in Project.all():
        cand_gdir = cand.settings.get("game_dir") or cand.config.get("game_dir")
        cand_code = (cand.config.get("target_code") or "").strip().lower()
        if cand_gdir and cand_code == target_code:
            try:
                if Path(cand_gdir).resolve() == folder:
                    existing = cand
                    break
            except Exception:
                pass
        cand.close()

    if existing is not None:
        print(f"Project '{existing.name}' already exists for this game folder; continuing with that project.")
        p = existing
    else:
        # 4. Create project
        if args.name:
            proj_name = args.name
        elif rep.suggested.get("name") and rep.title:
            proj_name = rep.suggested["name"]
        else:
            proj_name = f"{folder.name} — {target_lang_name}"

        if is_bg3:
            print(f"Creating Baldur's Gate 3 project '{proj_name}'…")
            source_path = rep.suggested.get("source_path") or str(folder / "Data" / "Localization" / "English.pak")
            p = Project.create(proj_name, "bg3", target_lang_name, target_code, source_path=source_path)
            p.update_settings({"game_dir": str(folder)})
            res = p.import_source(progress=lambda m: print(m, file=sys.stderr))
            print(f"Imported {res.get('total', 0):,} strings.")
        else:
            print(f"Creating project '{proj_name}'…")
            from .core import gamefolder
            res = gamefolder.create_project(
                name=proj_name,
                target_lang=target_lang_name,
                target_code=target_code,
                game_dir=str(folder),
                resources=[r.__dict__ | {"id": r.id} for r in chosen],
                title=rep.title or folder.name,
                engine=rep.engine or {},
                source_lang=source_code,
                progress=lambda m: print(m, file=sys.stderr),
            )
            print(f"Imported {res.get('total', 0):,} strings.")
            p = Project.find(res["slug"])

    # 5. Font warning
    if (rep.fonts or {}).get("verdict") == "missing":
        script = (rep.fonts or {}).get("script") or target_lang_name
        print(f"Warning: The game's fonts lack {script} letters; text may show as boxes unless a font is replaced.")

    # 6. Unless --no-run: start the runner
    if not args.no_run:
        from .server import runner
        eng_status = runner.engine_status()
        if not any(eng_status.values()):
            print("No agent CLI is installed. Localie looks for: Antigravity (agy), Claude Code (claude), Gemini CLI (gemini).")
            sys.exit(5)
        if args.engine and not eng_status.get(args.engine):
            print(f"Agent CLI for '{args.engine}' is not installed. "
                  f"Localie looks for: Antigravity (agy), Claude Code (claude), Gemini CLI (gemini).")
            sys.exit(5)
        print("Starting continuous translation…")
        r = runner.get(p.folder)
        cfg = {k: v for k, v in {
            "engine": args.engine, "model": args.model, "lanes": args.lanes, "unit_kind": getattr(args, "kind", None),
            "phases": args.work.split(",") if args.work else None, "max_batches": args.batches,
            "fallback_models": [m.strip() for m in args.fallback.split(",")] if args.fallback else None,
        }.items() if v is not None}
        r.start({**r.config, **cfg})
        _follow(r)

    # 7. With --export: after the run, export like cmd_export
    if args.export:
        print("Exporting translations to the game…")
        from .core import gamefiles
        try:
            exp = gamefiles.export_to_game(p, progress=print)
        except gamefiles.GameLocked as exc:
            print(f"Not exported: {exc}", file=sys.stderr)
            p.close()
            sys.exit(3)
        except gamefiles.ExportBlockedError as exc:
            print(f"Not exported: {exc}", file=sys.stderr)
            p.close()
            sys.exit(4)
        rc = _report_export(exp, fallback_dest=str(folder))
        if rc:
            p.close()
            sys.exit(rc)

    print(f"Project: {p.name}")
    print("Open the GUI with: localie gui")
    p.close()


def _follow(r) -> None:
    import time
    seen = 0
    try:
        while r.running():
            for e in r.info(log_since=seen)["log"]:
                seen = e["seq"]
                print(f"{e['t']} {e['level']:5} {e['text']}")
            time.sleep(1)
    except KeyboardInterrupt:
        r.stop(reason="Stopping after the current batches (press Ctrl+C again to stop now).")
        try:
            while r.running():
                for e in r.info(log_since=seen)["log"]:
                    seen = e["seq"]
                    print(f"{e['t']} {e['level']:5} {e['text']}")
                time.sleep(0.5)
        except KeyboardInterrupt:
            r.stop(now=True)
            while r.running():
                time.sleep(0.5)
    for e in r.info(log_since=seen)["log"]:
        print(f"{e['t']} {e['level']:5} {e['text']}")
    print(f"Runner {r.status}: {r.message}")


def cmd_run(args):
    """Continuous translation without the GUI (same runner, same saved state). Ctrl+C stops it."""
    from .server import runner

    p = _p(args)
    r = runner.get(p.folder)
    cfg = {k: v for k, v in {
        "engine": args.engine, "model": args.model, "lanes": args.lanes, "unit_kind": getattr(args, "kind", None),
        "phases": args.work.split(",") if args.work else None, "max_batches": args.batches,
        "fallback_models": [m.strip() for m in args.fallback.split(",")] if args.fallback else None,
    }.items() if v is not None}
    r.start({**r.config, **cfg})
    _follow(r)


def cmd_context(args):
    from .core import context
    r = context.mine(_p(args), progress=print)
    print(f"Linked {r['lines']:,} strings to {r['dialogs']:,} conversations; speakers named for {r['named_pct']}%.")


def _report_export(res: dict, fallback_dest: str = "") -> int:
    problems = list(res.get("problems") or [])
    written = list(res.get("written_files") or [])
    fonts_applied = int(res.get("fonts_applied") or 0)
    status = res.get("status") or ("ok" if not problems else ("partial" if written or fonts_applied > 0 else "failed"))
    dest = res.get("destination") or res.get("path") or ", ".join(written) or fallback_dest
    translated = (res.get("counts") or {}).get("translated", 0)
    for prob in problems:
        print(f"Export problem: {prob}", file=sys.stderr)
    if status == "failed":
        print(f"Export failed: no files were written ({len(problems)} problem(s)).", file=sys.stderr)
        return 1
    if status == "partial":
        print(
            f"Partially exported {translated:,} translated strings to {dest} ({len(problems)} problem(s)).",
            file=sys.stderr,
        )
        return 1
    print(f"Exported {translated:,} translated strings to {dest}.")
    return 0


def cmd_export(args):
    from .core import gamefiles
    p = _p(args)
    try:
        r = gamefiles.export_to_game(
            p,
            fallback=args.fallback,
            progress=print,
            min_status=getattr(args, "min_status", None),
            qa_gate=getattr(args, "qa_gate", None),
        )
    except gamefiles.GameLocked as exc:
        print(f"Not exported: {exc}", file=sys.stderr)
        sys.exit(3)
    except gamefiles.ExportBlockedError as exc:
        print(f"Not exported: {exc}", file=sys.stderr)
        sys.exit(4)
    finally:
        p.close()
    rc = _report_export(r)
    if rc:
        sys.exit(rc)


def _rewrite_moved_source_path(orig_proj: Path, dest_proj: Path) -> None:
    """Rewrite legacy absolute source_path entries inside moved project.json to project-relative paths."""
    import json

    cfg_path = dest_proj / "project.json"
    if not cfg_path.is_file():
        return
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(cfg, dict):
        return
    raw_src = cfg.get("source_path")
    if not isinstance(raw_src, str) or not raw_src:
        return
    src_path = Path(raw_src)
    if not src_path.is_absolute():
        return
    orig_resolved = orig_proj.resolve()
    rel: str | None = None
    try:
        rel = src_path.resolve().relative_to(orig_resolved).as_posix()
    except ValueError:
        try:
            rel = src_path.relative_to(orig_proj).as_posix()
        except ValueError:
            rel = None
    if rel is not None:
        from .core.project import update_project_config

        update_project_config(dest_proj, {"source_path": rel})


def _sqlite_sidecars(db_file: Path) -> tuple[Path, Path]:
    """Return the SQLite WAL and SHM sidecar paths for a database file."""
    return (
        db_file.with_name(f"{db_file.name}-wal"),
        db_file.with_name(f"{db_file.name}-shm"),
    )


def _checkpoint_sqlite_db(db_file: Path, label: str) -> None:
    """Drain pooled connections and fold WAL into a SQLite database before moving."""
    import sqlite3

    from .core import db

    if not db_file.is_file():
        return
    db.close_pool(db_file)
    conn = sqlite3.connect(db_file)
    try:
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    if row is not None and row[0] != 0:
        raise RuntimeError(
            f"Cannot move '{label}': {db_file.name} is busy (WAL checkpoint busy={row[0]}). "
            f"Close Localie or any tool using this database and try again."
        )


def cmd_move_data(args):
    """Move every project to another folder (e.g. a bigger disk) and remember it in localie.json."""
    import shutil

    from .core import tm, workspace_glossary
    from .paths import ConfigCorruptError, PROJECTS_DIR, inspect_config, save_config

    new = Path(args.folder).resolve()
    old = PROJECTS_DIR.resolve()
    if new == old:
        print(f"Projects are already in {new}.")
        return
    if new.is_relative_to(old) or old.is_relative_to(new):
        raise ValueError(
            f"Destination folder '{new}' and current projects folder '{old}' cannot be nested inside each other."
        )

    cfg_status = inspect_config()
    if cfg_status.state == "corrupt":
        raise ConfigCorruptError(
            f"Refusing to overwrite corrupt {cfg_status.path.name}: {cfg_status.error}. "
            f"Run 'localie doctor --repair-config' to back it up and reset it."
        )

    projects = [
        proj for proj in (sorted(old.iterdir()) if old.is_dir() else [])
        if (proj / "project.json").is_file()
    ]
    workspace_dbs: list[tuple[Path, Path, str]] = [
        (src_db, dst_db, label)
        for src_db, dst_db, label in (
            (tm.tm_db_path(projects_dir=old), tm.tm_db_path(projects_dir=new), "shared translation memory (tm.db)"),
            (
                workspace_glossary.glossary_db_path(projects_dir=old),
                workspace_glossary.glossary_db_path(projects_dir=new),
                "shared workspace glossary (glossary.db)",
            ),
        )
        if src_db.is_file()
    ]

    # Pre-flight validation: verify destinations and SQLite WAL checkpoints before copying or deleting anything.
    for proj in projects:
        dest = new / proj.name
        if dest.exists():
            raise FileExistsError(f"{dest} already exists — move or delete it first")
        _checkpoint_sqlite_db(proj / "localie.db", proj.name)

    for src_db, dst_db, _ in workspace_dbs:
        for dest_db_file in (dst_db, *_sqlite_sidecars(dst_db)):
            if dest_db_file.exists():
                raise FileExistsError(f"{dest_db_file} already exists — move or delete it first")
        _checkpoint_sqlite_db(src_db, src_db.name)

    new.mkdir(parents=True, exist_ok=True)
    moved: list[tuple[Path, Path]] = []
    moved_files: list[tuple[Path, Path]] = []
    try:
        for proj in projects:
            dest = new / proj.name
            print(f"Copying {proj.name} → {dest} …")
            shutil.copytree(proj, dest)
            src_files = {p.relative_to(proj): p.stat().st_size for p in proj.rglob("*") if p.is_file()}
            dst_files = {p.relative_to(dest): p.stat().st_size for p in dest.rglob("*") if p.is_file()}
            if src_files != dst_files:
                shutil.rmtree(dest)
                raise RuntimeError(f"copy of {proj.name} does not match the original; nothing was removed")
            _rewrite_moved_source_path(proj, dest)
            moved.append((proj, dest))

        for src_db, dst_db, _ in workspace_dbs:
            print(f"Copying {src_db.name} → {dst_db} …")
            for src_file in (src_db, *_sqlite_sidecars(src_db)):
                if not src_file.is_file():
                    continue
                dst_file = new / src_file.name
                try:
                    shutil.copy2(src_file, dst_file)
                    if dst_file.stat().st_size != src_file.stat().st_size:
                        raise RuntimeError(
                            f"copy of {src_file.name} does not match the original; nothing was removed"
                        )
                except Exception:
                    dst_file.unlink(missing_ok=True)
                    raise
                moved_files.append((src_file, dst_file))
        save_config(projects_dir=str(new))
    except Exception:
        for _, dest in moved:
            shutil.rmtree(dest, ignore_errors=True)
        for _, dest_file in moved_files:
            dest_file.unlink(missing_ok=True)
        raise

    for proj, _ in moved:
        shutil.rmtree(proj)
    for src_db, _, _ in workspace_dbs:
        for old_file in (src_db, *_sqlite_sidecars(src_db)):
            old_file.unlink(missing_ok=True)
    db_labels = [label for _, _, label in workspace_dbs]
    if not db_labels:
        db_note = ""
    elif len(db_labels) == 1:
        db_note = f" and {db_labels[0]}"
    else:
        db_note = f", {', '.join(db_labels[:-1])}, and {db_labels[-1]}"
    print(f"Moved {len(moved)} project(s){db_note} to {new}. Localie now uses that folder (saved in localie.json).")


def cmd_gui(args):
    from .server.app import serve
    serve(port=args.port, open_browser=not args.no_browser)


def doctor_report() -> list[dict]:
    """Check Python, optional packages, tools, and project storage. Returns a list of check dicts."""
    from . import paths

    report = []

    # Python version (3.11+)
    py_ok = sys.version_info >= (3, 11)
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    report.append({
        "name": "Python",
        "ok": py_ok,
        "detail": py_ver,
        "fix": "" if py_ok else "Install Python 3.11 or newer",
        "fix_command": None,
        "fix_instruction": None if py_ok else "Install Python 3.11 or newer",
    })

    # Optional packages
    # UnityPy + TypeTreeGeneratorAPI (Unity games)
    has_unitypy = importlib.util.find_spec("UnityPy") is not None
    has_typetree = importlib.util.find_spec("TypeTreeGeneratorAPI") is not None
    unity_ok = has_unitypy and has_typetree
    if unity_ok:
        unity_detail = "installed (Unity games)"
        unity_fix = ""
    elif not has_unitypy and not has_typetree:
        unity_detail = "Unity games"
        unity_fix = "pip install UnityPy TypeTreeGeneratorAPI"
    elif not has_unitypy:
        unity_detail = "UnityPy missing (Unity games)"
        unity_fix = "pip install UnityPy"
    else:
        unity_detail = "TypeTreeGeneratorAPI missing (Unity games)"
        unity_fix = "pip install TypeTreeGeneratorAPI"
    report.append({
        "name": "UnityPy + TypeTreeGeneratorAPI",
        "ok": unity_ok,
        "detail": unity_detail,
        "fix": unity_fix,
        "fix_command": None if unity_ok else unity_fix,
        "fix_instruction": None,
    })

    # ooz — pip name pyooz (Oodle-compressed Unreal text)
    has_ooz = importlib.util.find_spec("ooz") is not None
    report.append({
        "name": "ooz (pyooz)",
        "ok": has_ooz,
        "detail": "installed (Oodle-compressed Unreal text)" if has_ooz else "Oodle-compressed Unreal text",
        "fix": "" if has_ooz else "pip install pyooz",
        "fix_command": None if has_ooz else "pip install pyooz",
        "fix_instruction": None,
    })

    # zstandard (Total War packs)
    has_zstd = importlib.util.find_spec("zstandard") is not None
    report.append({
        "name": "zstandard",
        "ok": has_zstd,
        "detail": "installed (Total War packs)" if has_zstd else "Total War packs",
        "fix": "" if has_zstd else "pip install zstandard",
        "fix_command": None if has_zstd else "pip install zstandard",
        "fix_instruction": None,
    })

    # cryptography (encrypted Unreal paks)
    has_crypto = importlib.util.find_spec("cryptography") is not None
    report.append({
        "name": "cryptography",
        "ok": has_crypto,
        "detail": "installed (encrypted Unreal paks)" if has_crypto else "encrypted Unreal paks",
        "fix": "" if has_crypto else "pip install cryptography",
        "fix_command": None if has_crypto else "pip install cryptography",
        "fix_instruction": None,
    })

    # lz4 (Baldur's Gate 3 paks)
    has_lz4 = importlib.util.find_spec("lz4") is not None
    report.append({
        "name": "lz4",
        "ok": has_lz4,
        "detail": "installed (Baldur's Gate 3 paks)" if has_lz4 else "Baldur's Gate 3 paks",
        "fix": "" if has_lz4 else "pip install lz4",
        "fix_command": None if has_lz4 else "pip install lz4",
        "fix_instruction": None,
    })

    # Agent CLIs (from localie.paths: antigravity_cli, claude_cli, gemini_cli)
    for name, locator, install_hint, fix_cmd, fix_instr in (
        (
            "antigravity",
            paths.antigravity_cli,
            "install Antigravity CLI (agy)",
            None,
            "Manual setup: install Antigravity CLI (agy) and ensure it is on your PATH.",
        ),
        (
            "claude",
            paths.claude_cli,
            "install Claude Code (npm i -g @anthropic-ai/claude-code)",
            "npm i -g @anthropic-ai/claude-code",
            None,
        ),
        (
            "gemini",
            paths.gemini_cli,
            "install Gemini CLI (npm i -g @google/gemini-cli)",
            "npm i -g @google/gemini-cli",
            None,
        ),
    ):
        cli_path = locator()
        cli_ok = bool(cli_path)
        cli_detail = " ".join(cli_path) if isinstance(cli_path, (list, tuple)) else cli_path
        report.append({
            "name": name,
            "ok": cli_ok,
            "detail": cli_detail if cli_ok else "not installed",
            "fix": "" if cli_ok else install_hint,
            "fix_command": None if cli_ok else fix_cmd,
            "fix_instruction": None if cli_ok else fix_instr,
        })

    # Projects folder (localie.paths.PROJECTS_DIR): exists/writable
    pdir = Path(paths.PROJECTS_DIR)
    pdir_writable = False
    try:
        if pdir.is_dir():
            pdir_writable = os.access(pdir, os.W_OK)
        elif not pdir.exists():
            pdir_writable = pdir.parent.is_dir() and os.access(pdir.parent, os.W_OK)
    except OSError:
        pdir_writable = False
    report.append({
        "name": "projects_dir",
        "ok": pdir_writable,
        "detail": str(pdir) if pdir_writable else f"{pdir} (not writable)",
        "fix": "" if pdir_writable else f"create or make writable: {pdir}",
        "fix_command": None,
        "fix_instruction": None if pdir_writable else f"Create or make writable: {pdir}",
    })

    # Localie config file (localie.json): missing or valid JSON object
    cfg_status = paths.inspect_config()
    cfg_ok = cfg_status.state != "corrupt"
    if cfg_status.state == "valid":
        cfg_detail = f"{cfg_status.path} (valid)"
    elif cfg_status.state == "missing":
        cfg_detail = f"{cfg_status.path} (not created yet)"
    else:
        cfg_detail = f"{cfg_status.path} ({cfg_status.error})"
    cfg_repair_cmd = "localie doctor --repair-config"
    report.append({
        "name": "localie_config",
        "ok": cfg_ok,
        "detail": cfg_detail,
        "fix": "" if cfg_ok else cfg_repair_cmd,
        "fix_command": None if cfg_ok else cfg_repair_cmd,
        "fix_instruction": None,
    })

    # LSLib (localie.paths.LSLIB_DIVINE) for BG3
    lslib = Path(paths.LSLIB_DIVINE)
    lslib_ok = lslib.is_file()
    report.append({
        "name": "lslib",
        "ok": lslib_ok,
        "detail": str(lslib) if lslib_ok else "not installed (BG3)",
        "fix": "" if lslib_ok else f"place Divine.exe in {lslib}",
        "fix_command": None,
        "fix_instruction": None if lslib_ok else f"Place Divine.exe in {lslib}",
    })

    # AESDumpster (Unreal Engine 4/5 AES key extractor)
    aes_exe = paths.aesdumpster_exe()
    aes_ok = bool(aes_exe)
    report.append({
        "name": "aesdumpster",
        "ok": aes_ok,
        "detail": aes_exe if aes_ok else "not installed (Unreal AES key finder)",
        "fix": "" if aes_ok else f"place AESDumpster-Win64.exe in {paths.AESDUMPSTER}",
        "fix_command": None,
        "fix_instruction": None if aes_ok else f"Place AESDumpster-Win64.exe in {paths.AESDUMPSTER}",
    })

    # retoc (Unreal Engine 5 IoStore .utoc/.ucas tool)
    retoc_path = paths.retoc_exe()
    retoc_ok = bool(retoc_path)
    report.append({
        "name": "retoc",
        "ok": retoc_ok,
        "detail": retoc_path if retoc_ok else "not installed (UE5 IoStore containers)",
        "fix": "" if retoc_ok else f"place retoc.exe in {paths.RETOC}",
        "fix_command": None,
        "fix_instruction": None if retoc_ok else f"Place retoc.exe in {paths.RETOC}",
    })

    return report


def _mb(n: int) -> str:
    return f"{n / 1048576:,.1f} MB"


def cmd_clean(args):
    """Trim and pack finished batch folders, drop old history rows and old builds."""
    from .core import retention
    from .server import runner

    p = _p(args)
    if runner.get(p.folder).running():
        raise ValueError("translation is running for this project; stop it first")
    r = retention.clean(p, vacuum=not args.no_compact, progress=print)
    b, a = r["before"], r["after"]
    print(f"{p.name}: {_mb(b['total'])} -> {_mb(a['total'])} ({_mb(r['freed'])} freed)")
    print(f"  batch folders: {_mb(b['work']['bytes'])} -> {_mb(a['work']['bytes'])} "
          f"({r['trimmed']['folders']} trimmed, {r['archived']['folders']} packed into "
          f"{len(r['archived']['archives'])} zip file(s))")
    print(f"  database:      {_mb(b['database'])} -> {_mb(a['database'])} ({r['history_rows']:,} old history rows removed)")
    print(f"  builds:        {r['builds']['removed']} removed, {a['builds']['count']} kept")


def cmd_doctor(args):
    """Check Python version, optional packages, and external tools."""
    from . import paths

    if getattr(args, "repair_config", False):
        result = paths.repair_config()
        if result.repaired:
            print(f"Backed up corrupt {result.config_path.name} to {result.backup_path}")
            print(f"Reset {result.config_path} to an empty configuration ({{}}).")
        else:
            print(f"{result.config_path} is {result.state}; no repair needed.")
        return

    for c in doctor_report():
        if c["ok"]:
            status = "ok"
        elif c["name"] == "localie_config":
            status = "error"
        else:
            status = "missing"
        fix = f" — {c['fix']}" if (not c["ok"] and c.get("fix")) else ""
        print(f"{status:7}  {c['name']:30} {c['detail']}{fix}")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except AttributeError:
            pass
    ap = argparse.ArgumentParser(prog="localie", description="Localie agent commands")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-p", "--project", help="project name (fuzzy); optional when there is only one")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("projects", help="list projects").set_defaults(fn=cmd_projects)
    sub.add_parser("status", parents=[common], help="project progress").set_defaults(fn=cmd_status)
    n = sub.add_parser("next", parents=[common], help="claim the next batch")
    n.add_argument("--kind", choices=tasks.KIND_ORDER, help="only this kind of text")
    n.add_argument("--review", action="store_true", help="claim translated strings for a review pass")
    n.add_argument("--glossary", action="store_true", help="claim glossary candidates")
    n.add_argument("--units", type=int, help="batch size")
    n.add_argument("--agent", default="agent", help="who is working (claude, gemini, antigravity, …)")
    n.set_defaults(fn=cmd_next)
    sub.add_parser("active", parents=[common], help="open tasks").set_defaults(fn=cmd_active)
    for name, fn in (("check", cmd_check), ("submit", cmd_submit), ("release", cmd_release)):
        c = sub.add_parser(name, parents=[common])
        c.add_argument("task", nargs="?")
        if name == "submit":
            c.add_argument("--partial", action="store_true", help="save valid lines, return the rest to the queue")
            c.add_argument("--agent", default=None)
        c.set_defaults(fn=fn)
    r = sub.add_parser("run", parents=[common], help="translate continuously (quota-aware) until done or Ctrl+C")
    r.add_argument("--engine", choices=["antigravity", "claude", "gemini"])
    r.add_argument("--model")
    r.add_argument("--fallback", help="comma-separated fallback models used while the main one is out of quota")
    r.add_argument("--lanes", type=int, help="batches in parallel")
    r.add_argument("--work", help="comma-separated: glossary,translate,review")
    r.add_argument("--kind", choices=tasks.KIND_ORDER)
    r.add_argument("--batches", type=int, help="stop after this many batches")
    r.set_defaults(fn=cmd_run)
    sub.add_parser("context", parents=[common], help="read conversations from the game's data (in place)").set_defaults(fn=cmd_context)
    ex = sub.add_parser("export", parents=[common], help="write the translation into the game's own file")
    ex.add_argument("--fallback", choices=["reference", "source"])
    ex.add_argument("--min-status", choices=["translated", "checked", "reviewed"],
                    help="minimum approval status to export (default: project setting)")
    ex.add_argument("--qa-gate", choices=["off", "skip", "block"],
                    help="how to handle strings with hard QA errors (default: project setting)")
    ex.set_defaults(fn=cmd_export)
    sc = sub.add_parser("scan", help="find a game's localization files (read-only)")
    sc.add_argument("folder")
    sc.add_argument("--source", default="en", help="source language code (default en)")
    sc.add_argument("--lang", default="el", help="target language code, for the font check (default el)")
    sc.add_argument("--json", action="store_true")
    sc.set_defaults(fn=cmd_scan)
    a = sub.add_parser("auto", help="scan a game folder, create a project and translate automatically")
    a.add_argument("folder", help="game folder to scan and translate")
    a.add_argument("--lang", default="el", help="target language code (default el)")
    a.add_argument("--language", help="target language name (default from code)")
    a.add_argument("--source", default="en", help="source language code (default en)")
    a.add_argument("--name", help="project name (default: scan's suggested name)")
    a.add_argument("--all", action="store_true", help="take every readable resource in source language")
    a.add_argument("--no-run", action="store_true", help="stop after the project is made")
    a.add_argument("--export", action="store_true", help="write translation into game when run ends")
    a.add_argument("--engine", choices=["antigravity", "claude", "gemini"])
    a.add_argument("--model")
    a.add_argument("--fallback", help="comma-separated fallback models used while the main one is out of quota")
    a.add_argument("--lanes", type=int, help="batches in parallel")
    a.add_argument("--work", help="comma-separated: glossary,translate,review")
    a.add_argument("--kind", choices=tasks.KIND_ORDER)
    a.add_argument("--batches", type=int, help="stop after this many batches")
    a.set_defaults(fn=cmd_auto)
    cl = sub.add_parser("clean", parents=[common], help="free disk space: pack old batch folders, drop old history and builds")
    cl.add_argument("--no-compact", action="store_true", help="skip compacting the database (faster)")
    cl.set_defaults(fn=cmd_clean)
    d = sub.add_parser("doctor", help="check Python, optional packages, and tools")
    d.add_argument(
        "--repair-config",
        action="store_true",
        help="back up a corrupt localie.json and reset it to an empty configuration",
    )
    d.set_defaults(fn=cmd_doctor)
    mv = sub.add_parser("move-data", help="move all projects to another folder (e.g. a bigger disk)")
    mv.add_argument("folder")
    mv.set_defaults(fn=cmd_move_data)
    g = sub.add_parser("gui", help="start the Localie GUI")
    g.add_argument("--port", type=int, default=8765)
    g.add_argument("--no-browser", action="store_true")
    g.set_defaults(fn=cmd_gui)
    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except (LookupError, tasks.TaskError, FileNotFoundError, FileExistsError, ValueError, OSError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
