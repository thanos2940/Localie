"""Localie GUI: a local web app (FastAPI + a static single-page front end)."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__, adapters
from ..adapters.bg3 import lslib
from ..core import build as builder
from ..core import context, db, gamefiles, glossary, langs, markup, qa, retention, sections, tasks
from ..core.project import (
    DEFAULT_SETTINGS,
    LEGACY_ANTIGRAVITY_MODELS,
    STUCK_AFTER,
    TRANSLATED,
    Project,
    delete_project,
    slugify,
)
from ..paths import LSLIB_DIVINE, PROJECTS_DIR, STATIC_DIR
from . import jobs, runner


@asynccontextmanager
async def lifespan(_app):
    resumed = runner.autostart()  # continuous runners that were on when Localie last closed
    if resumed:
        print(f"Resumed continuous translation for: {', '.join(resumed)}")
    yield
    runner.stop_all()


app = FastAPI(title="Localie", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

API_TOKEN = secrets.token_urlsafe(24)                 # new on every start; the page carries it to the API
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
LOCAL_HOSTS |= {h.strip().lower() for h in os.environ.get("LOCALIE_ALLOWED_HOSTS", "").split(",") if h.strip()}


def _host_name(value: str) -> str:
    """'127.0.0.1:8765' -> '127.0.0.1'; '[::1]:8765' -> '[::1]'; lower case."""
    s = (value or "").strip().lower()
    if not s:
        return ""
    if s.startswith("["):
        end = s.find("]")
        return s[: end + 1] if end != -1 else s
    host, sep, port = s.rpartition(":")
    if sep and port.isdigit():
        return host
    return s

TARGET_LANGUAGES = [
    ("el", "Greek"), ("bg", "Bulgarian"), ("cs", "Czech"), ("da", "Danish"), ("nl", "Dutch"), ("fi", "Finnish"),
    ("hu", "Hungarian"), ("no", "Norwegian"), ("ro", "Romanian"), ("ru", "Russian"), ("sr", "Serbian"),
    ("sv", "Swedish"), ("tr", "Turkish"), ("uk", "Ukrainian"), ("ja", "Japanese"), ("ko", "Korean"),
    ("zh", "Chinese"),
]
USER_ERRORS = (ValueError, LookupError, FileNotFoundError, FileExistsError, tasks.TaskError, KeyError, db.SchemaError)


@app.exception_handler(Exception)
async def _errors(request: Request, exc: Exception):
    status = 400 if isinstance(exc, USER_ERRORS) else 500
    return JSONResponse({"error": str(exc) or exc.__class__.__name__}, status_code=status)


@app.middleware("http")
async def _guard(request: Request, call_next):
    """Serve only this computer's own page: a local Host, and for the API the page's token and origin."""
    host = _host_name(request.headers.get("host", ""))
    if host not in LOCAL_HOSTS:
        return JSONResponse({"error": "Localie only answers requests made to this computer."}, status_code=400)
    if request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        if origin is not None:
            raw_host = (urlsplit(origin).hostname or "").lower()
            orig_host = f"[{raw_host}]" if ":" in raw_host and not raw_host.startswith("[") else raw_host
            if origin == "null" or (orig_host not in LOCAL_HOSTS and raw_host not in LOCAL_HOSTS):
                return JSONResponse({"error": "This request did not come from the Localie page."}, status_code=403)
        token = request.headers.get("x-localie-token", "")
        if not hmac.compare_digest(token.encode(), API_TOKEN.encode()):
            return JSONResponse(
                {"error": "Reload the Localie page (its session token is missing or out of date)."},
                status_code=403,
            )
    return await call_next(request)


def proj(slug: str) -> Project:
    folder = PROJECTS_DIR / slug
    if not (folder / "project.json").is_file():
        raise HTTPException(404, f"no project '{slug}'")
    return Project(folder)


class opened:
    """``with opened(slug) as p:`` — a project with its own connection, closed afterwards."""

    def __init__(self, slug: str):
        self.p = proj(slug)

    def __enter__(self) -> Project:
        return self.p

    def __exit__(self, *_):
        self.p.close()


@app.get("/")
def index():
    """index.html with asset URLs stamped by modification time, so browsers never run stale code."""
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for name in ("style.css", "app.js"):
        stamp = int((STATIC_DIR / name).stat().st_mtime)
        html = html.replace(f"/static/{name}", f"/static/{name}?v={stamp}")
    html = html.replace("</head>", f'  <meta name="localie-token" content="{API_TOKEN}">\n</head>', 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


# ---- meta / projects -----------------------------------------------------------------------
@app.get("/api/meta")
def meta():
    eng = runner.engine_status()
    from .. import paths
    from ..archives import base as abase, oodle
    eng["zstd"] = "installed" if abase.has_zstd() else None
    eng["oodle"] = oodle.backend()      # "pyooz", "dll" or None
    return {"version": __version__, "games": adapters.available(),
            "languages": [{"code": c, "name": n} for c, n in TARGET_LANGUAGES],
            "models": {
                "antigravity": runner.antigravity_models(),
                "default_antigravity": DEFAULT_SETTINGS["antigravity_model"],
            },
            "tools": {
                "lslib": str(LSLIB_DIVINE) if lslib.available() else None,
                "aesdumpster": paths.aesdumpster_exe(),
                "retoc": paths.retoc_exe(),
                **eng,
            },
            "projects_dir": str(PROJECTS_DIR)}


@app.get("/api/models")
def list_models(refresh: bool = False):
    return {
        "antigravity": runner.antigravity_models(force=refresh),
        "default_antigravity": DEFAULT_SETTINGS["antigravity_model"],
    }


@app.get("/api/projects")
def list_projects():
    out = []
    for p in Project.all():
        try:
            s = p.stats(max_age=30)
            r = runner.get(p.folder)
            out.append({
                **p.summary(),
                "percent": s["percent"],
                "done": s["done"],
                "active": s["active"],
                "total": s["total"],
                "by_status": s["by_status"],
                "game_dir": p.settings.get("game_dir", ""),
                "antigravity_model": p.settings.get("antigravity_model", ""),
                "runner": {
                    "running": r.running(),
                    "status": r.status,
                    "lanes_active": sum(1 for l in r.lanes.values() if l.get("state") == "working"),
                    "lanes_total": len(r.lanes),
                },
            })
        finally:
            p.close()
    return out


@app.post("/api/projects")
def create_project(body: dict = Body(...)):
    name = (body.get("name") or "").strip()
    if not name:
        raise ValueError("give the project a name")
    code = (body.get("target_code") or "").strip().lower()
    lang = body.get("target_lang") or dict(TARGET_LANGUAGES).get(code) or code
    source = (body.get("source_path") or "").strip().strip('"')
    reference = (body.get("reference_path") or "").strip().strip('"')
    if not source or not Path(source).is_file():
        raise FileNotFoundError(f"source file not found: {source or '(empty)'}")
    if reference and not Path(reference).is_file():
        raise FileNotFoundError(f"reference file not found: {reference}")
    adapter = adapters.get(body.get("game") or "bg3")
    # Check the source before creating anything, so a wrong file leaves no half-made project behind.
    entries = adapter.extract(source)
    target = langs.get(code, lang)
    if target.script is not None:
        sample = [e.text for e in entries[:: max(1, len(entries) // 2000)] if e.text.strip()]
        hits = sum(1 for t in sample if target.script.search(t))
        if sample and hits / len(sample) > 0.2:
            raise ValueError(f"{hits}/{len(sample)} sampled strings in {Path(source).name} are already in {target.name}: "
                             f"this is a translation, not the original. Use it as the reference file and pick the "
                             f"original-language file as the source.")
    p = Project.create(name, adapter.GAME_ID, lang, code, source_path=source, reference_path=reference)
    slug = p.slug
    p.close()

    def work(progress):
        with opened(slug) as pp:
            res = pp.import_source(progress=progress)
            if reference:
                res["reference"] = pp.import_reference(progress=progress)
            return res
    return {"slug": slug, "job": jobs.start("import", work)}


@app.post("/api/scan")
def scan_game(body: dict = Body(...)):
    """Find a game's localization files (a job: big folders take a minute)."""
    folder = (body.get("folder") or "").strip().strip('"')
    file = (body.get("file") or "").strip().strip('"')
    source = (body.get("source_lang") or "en").strip().lower()
    target = (body.get("target_code") or "el").strip().lower()
    if not folder and not file:
        raise ValueError("choose the game's folder")
    if folder and not Path(folder).is_dir():
        raise FileNotFoundError(f"folder not found: {folder}")
    from ..scan import scanner

    def work(progress):
        rep = scanner.scan_file(file, source, target) if file else scanner.scan(folder, source, target, progress=progress)
        return rep.to_dict()
    return {"job": jobs.start("scan", work)}


@app.post("/api/projects/from-scan")
def create_from_scan(body: dict = Body(...)):
    """A project from a scan: the chosen resources are copied out of the game and imported."""
    from ..core import gamefolder
    name = (body.get("name") or "").strip()
    if not name:
        raise ValueError("give the project a name")
    code = (body.get("target_code") or "").strip().lower()
    lang = body.get("target_lang") or dict(TARGET_LANGUAGES).get(code) or code
    game_dir = (body.get("game_dir") or "").strip()
    if not Path(game_dir).is_dir():
        raise FileNotFoundError(f"folder not found: {game_dir}")
    # the engine's own tables are never part of a project, whatever the page sent
    resources = [r for r in body.get("resources") or [] if r.get("format") and not r.get("engine_text")]
    if not resources:
        raise ValueError("choose at least one file to translate")
    if (PROJECTS_DIR / slugify(name)).exists():
        raise FileExistsError(f"a project named '{name}' already exists")

    def work(progress):
        res = gamefolder.create_project(name, lang, code, game_dir, resources, body.get("title") or name,
                                        body.get("engine") or {}, body.get("source_lang") or "en",
                                        reference=body.get("reference") or None, progress=progress)
        with opened(res["slug"]) as p:      # labels no player sees are switched off before any quota is spent
            res["switched_off"] = sections.skip_suggested(p)
        if body.get("start"):
            res["started"] = start_translating(res["slug"], progress)
        return res
    return {"job": jobs.start("import", work)}


@app.get("/api/p/{slug}/sections")
def section_list(slug: str):
    with opened(slug) as p:
        return {"sections": sections.listing(p)}


@app.post("/api/p/{slug}/sections")
def section_switch(slug: str, body: dict = Body(...)):
    """Switch sections off (``skip: true``) or on again."""
    with opened(slug) as p:
        return {"changed": sections.set_skipped(p, list(body.get("ids") or []), bool(body.get("skip")))}


def start_translating(slug: str, progress=lambda m: None) -> dict:
    """The whole pipeline for a new project in one step: collect glossary candidates, then run glossary and
    translation continuously (the runner first writes the context guide and style rules it lacks)."""
    progress("Collecting names and game terms for the glossary…")
    with opened(slug) as p:
        found = glossary.bootstrap(p.conn, progress, seeds=getattr(p.adapter, "GLOSSARY_SEEDS", None))
        folder = p.folder
    try:
        r = runner.get(folder)
        r.start({**r.config, "phases": ["glossary", "translate"]})
        return {"ok": True, "glossary": found}
    except (FileNotFoundError, ValueError) as exc:
        return {"ok": False, "why": str(exc), "glossary": found}


@app.get("/api/jobs/{job_id}")
def job(job_id: str):
    j = jobs.get(job_id)
    if not j:
        raise HTTPException(404, "unknown job")
    return j


@app.post("/api/jobs/{job_id}/cancel")
def job_cancel(job_id: str):
    return {"ok": jobs.cancel(job_id)}


@app.post("/api/pick-file")
def pick_file(body: dict = Body(default={})):
    """Native file dialog on this computer (Localie runs locally)."""
    kinds = body.get("types") or [["Localization files", "*.pak *.loca *.xml *.csv *.tsv *.txt *.json *.yml *.po *.mo *.ini *.int "
                                   "*.lang *.properties *.locres *.loc *.strings *.dlstrings *.ilstrings *.rpy *.resx *.xlf"],
                                  ["All files", "*.*"]]
    code = (
        "import tkinter as t, tkinter.filedialog as f, json, sys\n"
        "r = t.Tk(); r.withdraw(); r.attributes('-topmost', 1)\n"
        f"p = f.askopenfilename(title={json.dumps(body.get('title') or 'Choose a file')}, filetypes={json.dumps(kinds)})\n"
        "sys.stdout.write(p or '')\n"
    )
    if body.get("folder"):
        code = ("import tkinter as t, tkinter.filedialog as f, sys\n"
                "r = t.Tk(); r.withdraw(); r.attributes('-topmost', 1)\n"
                "sys.stdout.write(f.askdirectory(title='Choose a folder') or '')\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=600)
    return {"path": str(Path(out.stdout.strip())) if out.stdout.strip() else ""}


# ---- one project ----------------------------------------------------------------------------
@app.get("/api/p/{slug}")
def project_info(slug: str):
    with opened(slug) as p:
        s = p.stats()
        qa_last = qa.last(p)
        r = runner.get(p.folder)
        model = p.settings.get("antigravity_model", "")
        legacy_model = model if model in LEGACY_ANTIGRAVITY_MODELS else None
        gloss = s.get("glossary") or {}
        pipeline = {
            "context_ready": bool((p.read_text("context_guide.md") or "").strip()),
            "style_ready": bool((p.read_text("style_rules.md") or "").strip()),
            "glossary_approved": gloss.get("approved", 0),
            "glossary_proposed": gloss.get("proposed", 0),
            "glossary_candidates": gloss.get("candidate", 0),
            "translated_pct": s["percent"],
            "qa_run": qa_last is not None,
            "qa_flagged": s.get("flagged", 0),
            "exported": bool(db.get_meta(p.conn, "game_export") or db.get_meta(p.conn, "last_export")),
        }
        return {
            **p.summary(),
            "settings": p.settings,
            "stats": s,
            "qa": qa_last,
            "kinds": tasks.KIND_ORDER,
            "kind_labels": tasks.KIND_LABEL,
            "default_models": {"antigravity": DEFAULT_SETTINGS["antigravity_model"]},
            "legacy_model": legacy_model,
            "runner": {"running": r.running(), "status": r.status, "message": r.message},
            "pipeline": pipeline,
        }


@app.put("/api/p/{slug}/settings")
def save_settings(slug: str, body: dict = Body(...)):
    with opened(slug) as p:
        return p.update_settings(body)


@app.post("/api/p/{slug}/migrate-model")
def migrate_model(slug: str, body: dict = Body(default={})):
    model = (body or {}).get("model") or DEFAULT_SETTINGS["antigravity_model"]
    with opened(slug) as p:
        updated = p.update_settings({"antigravity_model": model})
    r = runner._RUNNERS.get(slug)
    if r is not None:
        r._settings_cache = None
    return updated


@app.delete("/api/p/{slug}")
def delete_one_project(slug: str, restore: bool = False, body: dict | None = Body(default=None)):
    folder = PROJECTS_DIR / slug
    if not (folder / "project.json").is_file():
        raise HTTPException(404, f"no project '{slug}'")
    do_restore = bool(restore or (body or {}).get("restore"))
    restored = None
    if do_restore:
        with opened(slug) as p:
            try:
                restored = gamefiles.restore_original(p)
            except (FileNotFoundError, ValueError):
                restored = None
    # Remove project.json first so /api/events and /api/projects stop re-opening localie.db.
    try:
        (folder / "project.json").unlink(missing_ok=True)
    except OSError:
        pass
    runner.drop(slug)
    delete_project(folder)
    return {"ok": True, "deleted": slug, "restored": restored}


@app.get("/api/events")
async def events(request: Request, slug: str = "", since: int = 0, limit: int = 0):
    """Server-Sent Events stream for live runner, lane, and project stats updates."""
    def _snapshot() -> str:
        active_runners = [
            {
                "slug": s,
                "status": r.status,
                "lanes_active": sum(1 for l in r.lanes.values() if l.get("state") == "working"),
            }
            for s, r in list(runner._RUNNERS.items())
            if r.running()
        ]
        payload: dict = {"active_runners": active_runners}
        if slug and (PROJECTS_DIR / slug / "project.json").is_file():
            try:
                r = runner.get(PROJECTS_DIR / slug)
                info = r.info()
                if since > 0 and "log" in info:
                    info = {**info, "log": info["log"]}
                with opened(slug) as p:
                    stats = p.stats(max_age=2)
                payload["slug"] = slug
                payload["runner"] = info
                payload["stats"] = stats
            except (HTTPException, FileNotFoundError, OSError):
                pass
        return json.dumps(payload, ensure_ascii=False, default=str)

    async def stream():
        last_sent = ""
        sent_count = 0
        last_keepalive = time.monotonic()
        while True:
            if await request.is_disconnected():
                break
            data = _snapshot()
            if data != last_sent:
                last_sent = data
                sent_count += 1
                last_keepalive = time.monotonic()
                yield f"event: state\ndata: {data}\n\n"
                if limit and sent_count >= limit:
                    break
            elif time.monotonic() - last_keepalive >= 15.0:
                last_keepalive = time.monotonic()
                yield ": keepalive\n\n"
            await asyncio.sleep(1.0)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/p/{slug}/import")
def reimport(slug: str, body: dict = Body(default={})):
    source = (body.get("source_path") or "").strip().strip('"') or None
    reference = (body.get("reference_path") or "").strip().strip('"') or None

    def work(progress):
        with opened(slug) as p:
            res = p.import_source(source, progress=progress)
            if reference or p.config.get("reference_path"):
                res["reference"] = p.import_reference(reference, progress=progress)
            return res
    return {"job": jobs.start("import", work)}


@app.get("/api/p/{slug}/docs/{name}")
def get_doc(slug: str, name: str):
    if name not in ("context_guide", "style_rules"):
        raise HTTPException(404)
    with opened(slug) as p:
        return {"name": name, "text": p.read_text(f"{name}.md")}


@app.put("/api/p/{slug}/docs/{name}")
def put_doc(slug: str, name: str, body: dict = Body(...)):
    if name not in ("context_guide", "style_rules"):
        raise HTTPException(404)
    with opened(slug) as p:
        p.write_text(f"{name}.md", body.get("text", ""))
        return {"ok": True}


# ---- strings ----------------------------------------------------------------------------------
STATUS_GROUPS = {"todo": ("new", "claimed"), "done": TRANSLATED}


def _units_filter_sql(status: str = "", kind: str = "", q: str = "", field: str = "both", flagged: bool = False,
                      code: str = "", sort: str = "") -> tuple[str, list]:
    where, params = ["status != 'obsolete'"], []
    if sort == "risk":       # the review queue for people: what a model translated, most doubtful first
        where.append("status IN ('translated','checked') AND risk > 0")
    if status == "stuck":
        where.append(f"status='new' AND attempts >= {STUCK_AFTER}")
    elif status in STATUS_GROUPS:
        where.append(f"status IN ({','.join('?' * len(STATUS_GROUPS[status]))})")
        params += STATUS_GROUPS[status]
    elif status:
        where.append("status = ?")
        params.append(status)
    if kind:
        where.append("kind = ?")
        params.append(kind)
    if flagged:
        where.append("flags IS NOT NULL AND flags != '[]'")
    if code:
        where.append("flags LIKE ?")
        params.append(f'%"code": "{code}"%')
    q = (q or "").strip()
    if q:
        if field == "uid":
            where.append("uid LIKE ?")
            params.append(q + "%")
        else:
            like = f"%{langs.fold(q)}%"
            parts = []
            if field in ("both", "source"):
                parts.append("source LIKE ?")
                params.append(f"%{q}%")
            if field in ("both", "target"):
                parts.append("fold(coalesce(target, '')) LIKE ?")
                params.append(like)
            if field in ("both", "ref"):
                parts.append("fold(coalesce(ref, '')) LIKE ?")
                params.append(like)
            if parts:
                where.append("(" + " OR ".join(parts) + ")")
    return " AND ".join(where), params


@app.get("/api/p/{slug}/units")
def units(slug: str, status: str = "", kind: str = "", q: str = "", field: str = "both", flagged: bool = False,
          code: str = "", offset: int = 0, limit: int = 50, sort: str = ""):
    sql_where, params = _units_filter_sql(status=status, kind=kind, q=q, field=field, flagged=flagged, code=code, sort=sort)
    with opened(slug) as p:
        total = p.conn.execute(f"SELECT count(*) FROM units WHERE {sql_where}", params).fetchone()[0]
        rows = p.conn.execute(
            f"SELECT id, uid, kind, status, source, target, ref, flags, origin, task_id, risk FROM units WHERE {sql_where} "
            f"ORDER BY {'risk DESC, id' if sort == 'risk' else 'id'} LIMIT ? OFFSET ?", (*params, min(limit, 500), offset)).fetchall()
        return {"total": total, "rows": [_row(r) for r in rows]}


def _iter_scoped_units(conn, columns: str, body: dict, extra_where: str = ""):
    """Yield unit rows matching explicit `ids` or active `filter`, minus `exclude_ids`, excluding obsolete."""
    exclude = {int(x) for x in (body.get("exclude_ids") or [])}
    ids = body.get("ids")
    flt = body.get("filter")
    if ids is not None and not flt:
        id_list = [int(x) for x in ids if int(x) not in exclude]
        if not id_list:
            return
        extra = f" AND ({extra_where})" if extra_where else ""
        for start in range(0, len(id_list), 500):
            chunk = id_list[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            cur = conn.execute(
                f"SELECT {columns} FROM units WHERE status != 'obsolete' AND id IN ({placeholders}){extra} ORDER BY id",
                chunk,
            )
            for r in cur:
                yield r
    elif flt is not None:
        sql_where, params = _units_filter_sql(
            status=flt.get("status", ""),
            kind=flt.get("kind", ""),
            q=flt.get("q", ""),
            field=flt.get("field", "both"),
            flagged=bool(flt.get("flagged", False)),
            code=flt.get("code", ""),
            sort=flt.get("sort", ""),
        )
        if extra_where:
            sql_where = f"({sql_where}) AND ({extra_where})"
        order = "risk DESC, id" if flt.get("sort") == "risk" else "id"
        cur = conn.execute(f"SELECT {columns} FROM units WHERE {sql_where} ORDER BY {order}", params)
        for r in cur:
            if r["id"] not in exclude:
                yield r


@app.post("/api/p/{slug}/units/bulk")
def units_bulk(slug: str, body: dict = Body(...)):
    action = body.get("action")
    if action not in ("approve", "skip", "unskip", "reset"):
        raise HTTPException(400, f"unknown bulk action: {action}")
    if body.get("ids") is None and body.get("filter") is None:
        raise HTTPException(400, "provide either 'ids' or 'filter'")
    stamp = db.now()
    updated = 0
    skipped_locked = 0
    skipped_other = 0
    with opened(slug) as p:
        with db.Tx(p.conn):
            candidates = list(_iter_scoped_units(p.conn, "id, status, target, task_id", body))
            for r in candidates:
                if r["task_id"]:
                    skipped_locked += 1
                    continue
                if action == "approve":
                    if not (r["target"] or "").strip():
                        skipped_other += 1
                        continue
                    p.conn.execute(
                        "UPDATE units SET status='reviewed', risk=0, updated_at=? WHERE id=?",
                        (stamp, r["id"]),
                    )
                    updated += 1
                elif action == "skip":
                    p.conn.execute(
                        "UPDATE units SET status='skip', flags=NULL, risk=0, updated_at=? WHERE id=?",
                        (stamp, r["id"]),
                    )
                    updated += 1
                elif action == "unskip":
                    if r["status"] != "skip":
                        skipped_other += 1
                        continue
                    p.conn.execute(
                        "UPDATE units SET status='new', flags=NULL, risk=0, updated_at=? WHERE id=?",
                        (stamp, r["id"]),
                    )
                    updated += 1
                elif action == "reset":
                    p.conn.execute(
                        "UPDATE units SET status='new', target=NULL, target_f=NULL, flags=NULL, risk=0, updated_at=? WHERE id=?",
                        (stamp, r["id"]),
                    )
                    updated += 1
    return {
        "ok": True,
        "action": action,
        "updated": updated,
        "skipped_locked": skipped_locked,
        "skipped_other": skipped_other,
        "skipped": skipped_locked + skipped_other,
    }


def _compile_replace_pattern(find: str, case_sensitive: bool, whole_word: bool, is_regex: bool) -> re.Pattern:
    if not find:
        raise HTTPException(400, "find text is empty")
    flags = 0 if case_sensitive else re.IGNORECASE
    if is_regex:
        expr = rf"(?<!\w)(?:{find})(?!\w)" if whole_word else find
    else:
        escaped = re.escape(find)
        expr = rf"(?<!\w){escaped}(?!\w)" if whole_word else escaped
    try:
        return re.compile(expr, flags)
    except re.error as e:
        raise HTTPException(400, f"invalid regular expression: {e}") from e


def _apply_replace(pattern: re.Pattern, replacement: str, text: str, is_regex: bool) -> tuple[str, int]:
    if is_regex:
        try:
            return pattern.subn(replacement, text)
        except re.error as e:
            raise HTTPException(400, f"invalid replacement pattern: {e}") from e
    return pattern.subn(lambda _m: replacement, text)


def _validate_fast(p: Project, source: str, target: str, kind: str, uid: str | None,
                   keep: set[str], gm, target_f: str | None = None) -> list[dict]:
    """Validate a translation (and optional feminine variant) using pre-loaded glossary matcher & allow-list."""
    free = getattr(p.adapter, "free_line_breaks", None)
    issues = []
    if target:
        issues = markup.validate(source, target, p.adapter, p.lang, kind, allow_latin=keep, vocab=p.vocab(),
                                 strict_breaks=not (uid and free and free(uid)))
        stored_as = getattr(p.adapter, "stored_as", None)
        if uid and stored_as and target.strip() and target.strip() != source.strip():
            issues += [markup.format_issue(stored) for stored in stored_as({uid: target}).values()]
        issues += glossary.check_terms(target, gm.find(source), p.lang)
    if target_f:
        issues += [dict(i, msg="feminine: " + i["msg"]) for i in
                   markup.validate(source, target_f, p.adapter, p.lang, kind, allow_latin=keep, vocab=p.vocab())
                   if i["level"] == "error"]
    return issues


@app.post("/api/p/{slug}/units/replace")
def units_replace(slug: str, body: dict = Body(...)):
    find = body.get("find", "")
    replacement = body.get("replace", "")
    if replacement is None:
        replacement = ""
    case_sensitive = bool(body.get("case_sensitive", False))
    whole_word = bool(body.get("whole_word", False))
    is_regex = bool(body.get("regex", False))
    target_field = body.get("target_field", "target")
    if target_field not in ("target", "target_f"):
        raise HTTPException(400, f"unknown target_field: {target_field}")
    if body.get("ids") is None and body.get("filter") is None:
        raise HTTPException(400, "provide either 'ids' or 'filter'")
    dry_run = bool(body.get("dry_run", True))
    force = bool(body.get("force", False))
    offset = max(0, int(body.get("offset", 0)))
    limit = max(1, min(200, int(body.get("limit", 200))))

    pattern = _compile_replace_pattern(find, case_sensitive, whole_word, is_regex)
    extra_where = f"{target_field} IS NOT NULL AND {target_field} != ''"

    with opened(slug) as p:
        keep = {g["term"] for g in glossary.usable_rows(p.conn) if g["keep_original"]}
        gm = glossary.matcher(p.conn, p.vocab())

        if dry_run:
            preview_rows = []
            total_matches = 0
            skipped_locked = 0
            error_rows = 0
            warning_rows = 0
            for r in _iter_scoped_units(p.conn, "id, uid, kind, status, source, target, target_f, task_id", body, extra_where):
                before = r[target_field] or ""
                if not pattern.search(before):
                    continue
                after_raw, count = _apply_replace(pattern, replacement, before, is_regex)
                after = _trim_breaks(after_raw, r["source"])
                if count == 0 or after == before:
                    continue
                if r["task_id"]:
                    skipped_locked += 1
                    continue
                idx = total_matches
                total_matches += 1
                if offset <= idx < offset + limit:
                    if target_field == "target":
                        issues = _validate_fast(p, r["source"], after, r["kind"], r["uid"], keep, gm)
                    else:
                        issues = _validate_fast(p, r["source"], r["target"] or "", r["kind"], r["uid"], keep, gm, target_f=after)
                    has_err = markup.has_errors(issues)
                    if has_err:
                        error_rows += 1
                    elif issues:
                        warning_rows += 1
                    preview_rows.append({
                        "id": r["id"],
                        "uid": r["uid"],
                        "kind": r["kind"],
                        "status": r["status"],
                        "source": r["source"],
                        "before": before,
                        "after": after,
                        "matches": count,
                        "issues": issues,
                        "has_errors": has_err,
                    })
            return {
                "ok": True,
                "dry_run": True,
                "total_matches": total_matches,
                "skipped_locked": skipped_locked,
                "offset": offset,
                "limit": limit,
                "has_more": offset + len(preview_rows) < total_matches,
                "error_rows": error_rows,
                "warning_rows": warning_rows,
                "rows": preview_rows,
            }

        # Apply replacements inside a single SQLite transaction
        stamp = db.now()
        to_update = []
        skipped_locked = 0
        error_count = 0
        for r in _iter_scoped_units(p.conn, "id, uid, kind, status, source, target, target_f, task_id", body, extra_where):
            before = r[target_field] or ""
            if not pattern.search(before):
                continue
            after_raw, count = _apply_replace(pattern, replacement, before, is_regex)
            after = _trim_breaks(after_raw, r["source"])
            if count == 0 or after == before:
                continue
            if r["task_id"]:
                skipped_locked += 1
                continue
            if target_field == "target":
                issues = _validate_fast(p, r["source"], after, r["kind"], r["uid"], keep, gm)
            else:
                issues = _validate_fast(p, r["source"], r["target"] or "", r["kind"], r["uid"], keep, gm, target_f=after)
            has_err = markup.has_errors(issues)
            if has_err:
                error_count += 1
            to_update.append((r, after, issues, has_err))

        if error_count > 0 and not force:
            return {
                "ok": False,
                "dry_run": False,
                "updated": 0,
                "skipped_locked": skipped_locked,
                "error_count": error_count,
            }

        with db.Tx(p.conn):
            for r, after, issues, has_err in to_update:
                stored_flags = issues if has_err else ([i for i in issues if i["level"] != "error"] or None)
                flags_json = json.dumps(stored_flags, ensure_ascii=False) if stored_flags else None
                new_status = "translated" if r["status"] not in TRANSLATED else r["status"]
                if target_field == "target":
                    p.conn.execute(
                        "UPDATE units SET target=?, status=?, origin='human', flags=?, updated_at=?, attempts=0, risk=0 WHERE id=?",
                        (after, new_status, flags_json, stamp, r["id"]),
                    )
                    p.conn.execute(
                        "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                        (r["id"], after, "human", stamp),
                    )
                else:
                    p.conn.execute(
                        "UPDATE units SET target_f=?, origin='human', flags=?, updated_at=?, attempts=0, risk=0 WHERE id=?",
                        (after, flags_json, stamp, r["id"]),
                    )
                    p.conn.execute(
                        "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                        (r["id"], r["target"] or after, "human", stamp),
                    )
        return {
            "ok": True,
            "dry_run": False,
            "updated": len(to_update),
            "skipped_locked": skipped_locked,
            "error_count": error_count,
        }


def _row(r) -> dict:
    d = dict(r)
    if "flags" in d:
        d["flags"] = json.loads(d["flags"]) if d["flags"] else []
    return d


@app.get("/api/p/{slug}/units/{uid}")
def unit_detail(slug: str, uid: int):
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        m = glossary.matcher(p.conn, p.vocab()).find(r["source"])
        hist = p.conn.execute("SELECT target, origin, at FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 20",
                              (uid,)).fetchall()
        twins = p.conn.execute("SELECT count(*) FROM units WHERE source_hash=?", (r["source_hash"],)).fetchone()[0]
        similar = [s for s in tasks.similar_examples(p, [r], 6) if s["id"] != uid] if r["kind"] != "name" else []
        issues = _validate(p, r["source"], r["target"], r["kind"], m, uid=r["uid"]) if r["target"] else []
        conversation = None
        if r["grp"]:
            d = p.conn.execute("SELECT synopsis, trigger FROM dialogs WHERE grp=?", (r["grp"],)).fetchone()
            around = p.conn.execute(
                "SELECT id, ord, speaker, source, target, status FROM units WHERE grp=? ORDER BY abs(ord - ?), id LIMIT 13",
                (r["grp"], r["ord"] or 0)).fetchall()
            conversation = {"group": r["grp"], "synopsis": d["synopsis"] if d else None, "trigger": d["trigger"] if d else None,
                            "lines": sorted((dict(x) for x in around), key=lambda x: (x["ord"] or 0, x["id"]))}
        return {**_row(r), "glossary": m, "history": [dict(h) for h in hist], "twins": twins,
                "similar": similar, "issues": issues, "conversation": conversation}


def _trim_breaks(text: str, source: str) -> str:
    """Drop line breaks added at the start/end of an edit (pressing Enter in the box), unless the original has them."""
    text = (text or "").replace("\r\n", "\n")
    if not source.endswith("\n"):
        text = text.rstrip("\n")
    if not source.startswith("\n"):
        text = text.lstrip("\n")
    return text


def _validate(p: Project, source: str, target: str, kind: str, matches=None, uid: str | None = None) -> list[dict]:
    """Issues for one translation; with ``uid`` also what depends on the string's file: whether its line
    breaks are free (subtitles) and whether the file format can hold the text as written."""
    keep = {g["term"] for g in glossary.usable_rows(p.conn) if g["keep_original"]}
    free = getattr(p.adapter, "free_line_breaks", None)
    issues = markup.validate(source, target, p.adapter, p.lang, kind, allow_latin=keep, vocab=p.vocab(),
                             strict_breaks=not (uid and free and free(uid)))
    stored_as = getattr(p.adapter, "stored_as", None)
    if uid and stored_as and target.strip() and target.strip() != source.strip():
        issues += [markup.format_issue(stored) for stored in stored_as({uid: target}).values()]
    if matches is None:
        matches = glossary.matcher(p.conn, p.vocab()).find(source)
    return issues + glossary.check_terms(target, matches, p.lang)


@app.post("/api/p/{slug}/units/{uid}/validate")
def validate_unit(slug: str, uid: int, body: dict = Body(...)):
    with opened(slug) as p:
        r = p.conn.execute("SELECT uid, source, kind FROM units WHERE id=?", (uid,)).fetchone()
        issues = _validate(p, r["source"], body.get("target", ""), r["kind"], uid=r["uid"])
        if body.get("target_f"):
            issues += [dict(i, msg="feminine: " + i["msg"]) for i in
                       markup.validate(r["source"], body["target_f"], p.adapter, p.lang, r["kind"]) if i["level"] == "error"]
        return {"issues": issues}


@app.put("/api/p/{slug}/units/{uid}")
def save_unit(slug: str, uid: int, body: dict = Body(...)):
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        action = body.get("action", "save")
        stamp = db.now()
        if action in ("skip", "unskip", "reset"):
            status = {"skip": "skip", "unskip": "new", "reset": "new"}[action]
            if r["task_id"]:
                raise ValueError(f"this string is part of open task {r['task_id']}; release the task first")
            p.conn.execute("UPDATE units SET status=?, target=CASE WHEN ?='reset' THEN NULL ELSE target END, "
                           "target_f=CASE WHEN ?='reset' THEN NULL ELSE target_f END, flags=NULL, risk=0, updated_at=? WHERE id=?",
                           (status, action, action, stamp, uid))
            return {"ok": True, "status": status}
        target = _trim_breaks(body.get("target", ""), r["source"])
        if body.get("target_f"):
            body["target_f"] = _trim_breaks(body["target_f"], r["source"])
        target_f = body.get("target_f") or None
        issues = _validate(p, r["source"], target, r["kind"], uid=r["uid"])
        if markup.has_errors(issues) and not body.get("force"):
            return {"ok": False, "issues": issues}
        status = "reviewed" if body.get("approve") else ("translated" if r["status"] not in TRANSLATED else r["status"])
        if body.get("approve") is False and r["status"] == "reviewed":
            status = "translated"
        warns = [i for i in issues if i["level"] != "error"] or None
        with db.Tx(p.conn):
            if r["task_id"]:
                raise ValueError(f"this string is part of open task {r['task_id']}; edit it there or release the task")
            p.conn.execute("UPDATE units SET target=?, target_f=?, status=?, origin='human', flags=?, note=?, updated_at=?, "
                           "attempts=0, risk=0 WHERE id=?", (target, target_f, status, json.dumps(warns, ensure_ascii=False) if warns else None,
                                         body.get("note", r["note"]), stamp, uid))
            p.conn.execute("INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)", (uid, target, "human", stamp))
            propagated = 0
            if body.get("propagate", True):
                propagated = p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, status=CASE WHEN status='new' THEN 'translated' ELSE status END, "
                    "origin='propagated', updated_at=? WHERE source_hash=? AND id != ? AND task_id IS NULL "
                    "AND (status='new' OR origin='propagated')",
                    (target, target_f, stamp, r["source_hash"], uid)).rowcount
        return {"ok": True, "status": status, "issues": issues, "propagated": propagated}


# ---- glossary -----------------------------------------------------------------------------
@app.get("/api/p/{slug}/glossary")
def glossary_list(slug: str, status: str = "", q: str = "", type: str = "", offset: int = 0, limit: int = 100,
                  sort: str = "freq"):
    where, params = ["1=1"], []
    if status:
        where.append("status=?")
        params.append(status)
    if type:
        where.append("type=?")
        params.append(type)
    if q:
        where.append("(term LIKE ? OR fold(coalesce(translation,'')) LIKE ? OR note LIKE ?)")
        params += [f"%{q}%", f"%{langs.fold(q)}%", f"%{q}%"]
    order = {"freq": "freq DESC, term", "term": "term COLLATE NOCASE", "updated": "updated_at DESC"}.get(sort, "freq DESC")
    with opened(slug) as p:
        w = " AND ".join(where)
        total = p.conn.execute(f"SELECT count(*) FROM glossary WHERE {w}", params).fetchone()[0]
        rows = p.conn.execute(f"SELECT * FROM glossary WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?",
                              (*params, min(limit, 500), offset)).fetchall()
        counts = {r[0]: r[1] for r in p.conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
        out = []
        for r in rows:
            d = dict(r)
            d["examples"] = json.loads(d["examples"] or "[]")
            out.append(d)
        return {"total": total, "rows": out, "counts": counts, "types": glossary.TYPES, "genders": glossary.GENDERS}


@app.post("/api/p/{slug}/glossary")
def glossary_add(slug: str, body: dict = Body(...)):
    term = (body.get("term") or "").strip()
    if not term:
        raise ValueError("term is empty")
    ctype = body.get("type") or ""
    with opened(slug) as p:
        p.conn.execute(
            "INSERT INTO glossary(term, translation, type, gender, note, sense, status, case_sensitive, keep_original, origin, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (term, body.get("translation") or "", ctype, body.get("gender") or "", body.get("note") or "", body.get("sense") or "",
             body.get("status") or "approved", int(body.get("case_sensitive", ctype in glossary.CASE_SENSITIVE_TYPES)),
             int(bool(body.get("keep_original"))), "human", db.now()))
        return {"ok": True}


@app.put("/api/p/{slug}/glossary/{gid}")
def glossary_edit(slug: str, gid: int, body: dict = Body(...)):
    allowed = ("term", "translation", "type", "gender", "note", "sense", "status", "case_sensitive", "keep_original")
    sets = {k: body[k] for k in allowed if k in body}
    if not sets:
        return {"ok": True}
    for k in ("case_sensitive", "keep_original"):
        if k in sets:
            sets[k] = int(bool(sets[k]))
    with opened(slug) as p:
        p.conn.execute(f"UPDATE glossary SET {', '.join(k + '=?' for k in sets)}, origin='human', updated_at=? WHERE id=?",
                       (*sets.values(), db.now(), gid))
        return dict(p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone())


@app.post("/api/p/{slug}/glossary/bulk")
def glossary_bulk(slug: str, body: dict = Body(...)):
    ids = [int(i) for i in body.get("ids", [])]
    action = body.get("action")
    with opened(slug) as p:
        if action == "delete":
            p.conn.executemany("DELETE FROM glossary WHERE id=?", [(i,) for i in ids])
        elif action in ("approved", "rejected", "candidate", "proposed"):
            p.conn.executemany("UPDATE glossary SET status=?, updated_at=? WHERE id=?",
                               [(action, db.now(), i) for i in ids])
        elif action == "approve_all_proposed":
            n = p.conn.execute("UPDATE glossary SET status='approved', updated_at=? WHERE status='proposed'",
                               (db.now(),)).rowcount
            return {"ok": True, "count": n}
        else:
            raise ValueError(f"unknown action {action}")
        return {"ok": True, "count": len(ids)}


@app.post("/api/p/{slug}/glossary/bootstrap")
def glossary_bootstrap(slug: str, body: dict = Body(default={})):
    min_freq = int(body.get("min_freq", 3))
    limit = int(body.get("limit", 4000))

    def work(progress):
        with opened(slug) as p:
            return glossary.bootstrap(p.conn, progress, min_freq=min_freq, limit=limit,
                                      seeds=getattr(p.adapter, "GLOSSARY_SEEDS", None))
    return {"job": jobs.start("glossary", work)}


@app.post("/api/p/{slug}/glossary/{gid}/requeue")
def glossary_requeue(slug: str, gid: int):
    """Lines whose translation does not use the term's rendering go back to the translation queue."""
    with opened(slug) as p:
        row = _glossary_row(p, gid)
        ids = [r["id"] for r, used in _term_usage(p, row) if used is False]
        with db.Tx(p.conn):
            return {"count": qa.requeue(p.conn, ids)}


def _glossary_row(p: Project, gid: int) -> dict:
    g = p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone()
    if g is None:
        raise HTTPException(404)
    return dict(g)


def _term_usage(p: Project, row: dict):
    """Every string whose original has this term, with how its translation treats it: True (uses the
    rendering), False (does not), 'context' (an everyday word there: the translator decides), None (not
    translated yet). The search index narrows the strings by all the term's words; the glossary matcher decides."""
    pieces = [x for w in glossary._TOKEN.findall(row["term"]) for x in re.findall(r"\w+", w) if len(x) >= 2]
    if not pieces:
        return
    # the matcher also accepts plurals ("ladies" for "Lady"), so search by each word's beginning
    stems = [re.sub(r"(ies|es|s|y)$", "", x.lower()) if len(x) > 3 else x for x in pieces]
    query = "source : (" + " AND ".join(f'"{x}" *' for x in stems if len(x) >= 2) + ")"
    m = glossary.Matcher([row], p.vocab())
    try:
        candidates = p.conn.execute(
            "SELECT u.id, u.uid, u.source, u.target, u.status FROM units_fts f JOIN units u ON u.id=f.rowid "
            "WHERE units_fts MATCH ? AND u.status != 'obsolete' ORDER BY u.id", (query,)).fetchall()
    except sqlite3.OperationalError:
        return
    for r in candidates:
        hits = m.find(r["source"])
        if not hits:
            continue
        used = None
        if r["target"]:
            if hits[0]["ambiguous"] and not hits[0]["in_tag"]:
                used = "context"
            else:
                used = not glossary.check_terms(r["target"], hits, p.lang)
        yield r, used


@app.get("/api/p/{slug}/glossary/{gid}/usage")
def glossary_usage(slug: str, gid: int, limit: int = 200):
    """All uses are counted; the rows shown are the first ``limit``, those that miss the rendering first."""
    with opened(slug) as p:
        row = _glossary_row(p, gid)
        counts = {"used": 0, "missing": 0, "context": 0, "untranslated": 0}
        missing, others = [], []
        for r, used in _term_usage(p, row):
            counts["missing" if used is False else "context" if used == "context" else "used" if used else "untranslated"] += 1
            bucket = missing if used is False else others
            if len(bucket) < limit:
                bucket.append({**dict(r), "uses_term": used})
        return {"term": row, "rows": (missing + others)[:limit], "total": sum(counts.values()), "counts": counts}


# ---- tasks & agents -----------------------------------------------------------------------
@app.get("/api/p/{slug}/tasks")
def task_list(slug: str, status: str = ""):
    with opened(slug) as p:
        return tasks.list_tasks(p, status or None)


@app.post("/api/p/{slug}/tasks")
def task_create(slug: str, body: dict = Body(...)):
    with opened(slug) as p:
        info = tasks.claim(p, kind=body.get("kind", "translate"), unit_kind=body.get("unit_kind") or None,
                           agent=body.get("agent") or "manual", max_units=body.get("max_units") or None,
                           commands=True)
        if info is None:
            raise ValueError("nothing to claim for this task type")
        return info


@app.get("/api/p/{slug}/tasks/{task_id}")
def task_files(slug: str, task_id: str):
    with opened(slug) as p:
        info = tasks.task_info(p, task_id)
        folder = Path(info["path"])
        files = {}
        for name in (tasks.BRIEF, tasks.WORK, tasks.GLOSSARY_WORK, tasks.TERMS):
            f = folder / name
            if f.is_file():
                files[name] = f.read_text(encoding="utf-8")
        return {**info, "files": files}


@app.put("/api/p/{slug}/tasks/{task_id}/file")
def task_save_file(slug: str, task_id: str, body: dict = Body(...)):
    name = body.get("name")
    if name not in (tasks.WORK, tasks.GLOSSARY_WORK, tasks.TERMS):
        raise ValueError("only the work file and new_terms.json can be edited")
    with opened(slug) as p:
        info = tasks.task_info(p, task_id)
        if info["status"] != "open":
            raise ValueError("task is not open")
        (Path(info["path"]) / name).write_text(body.get("text", ""), encoding="utf-8")
        return {"ok": True}


@app.post("/api/p/{slug}/tasks/{task_id}/{action}")
def task_action(slug: str, task_id: str, action: str, body: dict = Body(default={})):
    with opened(slug) as p:
        if action == "check":
            return tasks.check(p, task_id)
        if action == "submit":
            return tasks.submit(p, task_id, partial=bool(body.get("partial")), agent=body.get("agent") or None)
        if action == "release":
            return tasks.release(p, task_id)
        raise HTTPException(404)


@app.get("/api/p/{slug}/runner")
def runner_info(slug: str, since: int = 0, quota: bool = False):
    r = runner.get(proj(slug).folder)
    if quota:
        r.quota_status()  # cached for two minutes; asks Antigravity without spending quota
    info = r.info(log_since=since)
    with opened(slug) as p:
        use = runner.usage_summary(p)
        s = p.stats(max_age=15)     # polled every few seconds by the Agents page
        rate = use["lines_per_hour"]
        lanes = max(1, int(r.config.get("lanes") or 1))
        left = s["unique_left"]
        info.update(usage=use, unique_left=left, stuck=s["stuck"],
                    eta_hours=round(left / (rate * lanes), 1) if rate else None,
                    default_models={e: p.settings.get(f"{e}_model", "") for e in runner.ENGINES})
    return info


@app.post("/api/p/{slug}/runner/{action}")
def runner_action(slug: str, action: str, body: dict = Body(default={})):
    r = runner.get(proj(slug).folder)
    if action == "start":
        cfg = dict(body or {})
        if isinstance(cfg.get("fallback_models"), str):
            cfg["fallback_models"] = [m.strip() for m in cfg["fallback_models"].split(",") if m.strip()]
        return r.start(cfg)
    if action == "stop":
        return r.stop()
    if action == "stop-now":
        return r.stop(now=True)
    if action == "resume-now":  # forget quota pauses and try again immediately
        with r.lock:
            r.pauses.clear()
        r._save()
        r.log("Pauses cleared by you; trying again now.", "warn")
        return r.info()
    raise HTTPException(404)


# ---- the game's own files -------------------------------------------------------------------
GAME_SETTINGS = ("game_dir", "game_source_file", "game_context_files", "work_dir", "export_mode", "export_min_gap",
                 "export_interval", "build_fallback")


@app.get("/api/p/{slug}/game")
def game_status(slug: str):
    with opened(slug) as p:
        return gamefiles.status(p)


@app.put("/api/p/{slug}/game")
def game_settings(slug: str, body: dict = Body(...)):
    changes = {k: (v.strip().strip('"') if isinstance(v, str) else v) for k, v in body.items() if k in GAME_SETTINGS}
    if changes.get("game_dir") and not Path(changes["game_dir"]).is_dir():
        raise FileNotFoundError(f"folder not found: {changes['game_dir']}")
    if changes.get("export_mode") not in (None, "manual", "batch", "interval"):
        raise ValueError("export mode must be manual, batch or interval")
    with opened(slug) as p:
        p.update_settings(changes)
        return gamefiles.status(p)


@app.post("/api/p/{slug}/game/{action}")
def game_action(slug: str, action: str, body: dict = Body(default={})):
    if action == "original":
        with opened(slug) as p:
            res = gamefiles.ensure_original(p, (body.get("candidate") or "").strip().strip('"') or None)
            return {**res, "status": gamefiles.status(p)}
    if action == "export":
        fallback = body.get("fallback") or None

        def work(progress):
            with opened(slug) as p:
                res = gamefiles.export_to_game(p, fallback=fallback, reason="manual", progress=progress)
            runner.get(proj(slug).folder).unexported = 0
            return res
        return {"job": jobs.start("export", work)}
    if action == "restore":
        with opened(slug) as p:
            return gamefiles.restore_original(p)
    if action == "context":
        def work(progress):
            with opened(slug) as p:
                return context.mine(p, progress)
        return {"job": jobs.start("context", work)}
    if action == "rescan":   # generic projects, after a game patch
        from ..core import gamefolder

        def work(progress):
            with opened(slug) as p:
                return gamefolder.refresh(p, progress)
        return {"job": jobs.start("rescan", work)}
    raise HTTPException(404)


# ---- font compatibility repair ---------------------------------------------------------------
@app.get("/api/p/{slug}/fonts")
def project_fonts(slug: str):
    from ..core import fontfix
    from ..scan import fonts as fontscan
    with opened(slug) as p:
        script = fontscan.script_for(p.config.get("target_code") or "el")
        return {
            "script": script,
            "fonts": fontfix.scan_project_fonts(p),
            "library": fontfix.library(script),
            "replacements": fontfix.saved_replacements(p),
        }


@app.put("/api/p/{slug}/fonts")
def save_project_fonts(slug: str, body: dict = Body(...)):
    from ..core import fontfix
    with opened(slug) as p:
        saved = fontfix.save_replacements(p, body.get("replacements") or {})
        return {"ok": True, "replacements": saved}


@app.post("/api/p/{slug}/fonts/match")
def match_project_fonts(slug: str):
    from ..core import fontfix

    def work(progress):
        with opened(slug) as p:
            return fontfix.match_with_ai(p, progress=progress)
    return {"job": jobs.start("fonts", work)}


# ---- QA & build ---------------------------------------------------------------------------
@app.post("/api/p/{slug}/qa")
def qa_run(slug: str):
    def work(progress):
        with opened(slug) as p:
            return qa.run(p, progress)
    return {"job": jobs.start("qa", work)}


@app.get("/api/p/{slug}/storage")
def storage(slug: str):
    with opened(slug) as p:
        return retention.sizes(p)


@app.post("/api/p/{slug}/storage/clean")
def storage_clean(slug: str, body: dict = Body(default={})):
    """Trim and pack finished batch folders, drop old history rows and builds (per the project's settings)."""
    def work(progress):
        with opened(slug) as p:
            busy = runner.get(p.folder).running()      # compacting needs the database to itself
            if busy:
                progress("Translation is running: the database is compacted next time.")
            return retention.clean(p, vacuum=bool(body.get("vacuum", True)) and not busy, progress=progress)
    return {"job": jobs.start("clean", work)}


@app.get("/api/p/{slug}/qa")
def qa_info(slug: str):
    with opened(slug) as p:
        return {"last": qa.last(p), "codes": qa.CODES, "retranslate": qa.RETRANSLATE}


@app.post("/api/p/{slug}/qa/send-back")
def qa_send_back(slug: str, body: dict = Body(...)):
    with opened(slug) as p:
        return qa.send_back(p, body.get("codes") or [])


@app.get("/api/p/{slug}/builds")
def builds(slug: str):
    with opened(slug) as p:
        return builder.list_builds(p)


@app.post("/api/p/{slug}/build")
def build_run(slug: str, body: dict = Body(default={})):
    fallback = body.get("fallback") or None

    def work(progress):
        with opened(slug) as p:
            return builder.build(p, fallback=fallback, progress=progress)
    return {"job": jobs.start("build", work)}


@app.post("/api/p/{slug}/install")
def install(slug: str, body: dict = Body(...)):
    with opened(slug) as p:
        game_dir = body.get("game_dir") or p.settings.get("game_dir")
        if not game_dir:
            raise ValueError("set the game folder first")
        if body.get("game_dir"):
            p.update_settings({"game_dir": game_dir})
        if body.get("restore"):
            return builder.restore(p, game_dir, Path(p.config["source_path"]).name)
        return builder.install(p, body["path"], game_dir)


# ---- run --------------------------------------------------------------------------------------
def serve(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    import uvicorn

    LOCAL_HOSTS.add(host.lower())
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    url = f"http://{host}:{port}/"
    if open_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print(f"Localie GUI running at {url}  (Ctrl+C to stop)")
    uvicorn.run(app, host=host, port=port, log_level="warning")
