"""Localie GUI: a local web app (FastAPI + a static single-page front end)."""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hmac
import io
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
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__, adapters, paths
from ..adapters.bg3 import lslib
from ..core import build as builder
from ..core import context, db, estimate, gamefiles, glossary, interchange, langs, markup, qa, retention, sections, tasks
from ..formats.base import FormatError
from ..core.project import (
    DEFAULT_SETTINGS,
    LEGACY_ANTIGRAVITY_MODELS,
    STUCK_AFTER,
    TRANSLATED,
    Project,
    ProjectLoadError,
    classify_project_error,
    delete_project,
    slugify,
)
from ..engines import api as api_engine
from ..paths import LSLIB_DIVINE, PROJECTS_DIR, STATIC_DIR
from . import jobs, runner


@asynccontextmanager
async def lifespan(_app):
    resumed = runner.autostart()  # continuous runners that were on when Localie last closed
    if resumed:
        print(f"Resumed continuous translation for: {', '.join(resumed)}")
    yield
    runner.stop_all()
    db.close_all_pools()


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

TARGET_LANGUAGES = langs.target_languages()
USER_ERRORS = (ValueError, LookupError, FileNotFoundError, FileExistsError, tasks.TaskError, KeyError, db.SchemaError, FormatError)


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
    """``with opened(slug) as p:`` — a project borrowing a pooled connection, returned afterwards."""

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


_DOCTOR_GROUP_BY_NAME = {
    "Python": "runtime",
    "projects_dir": "storage",
    "antigravity": "agents",
    "claude": "agents",
    "gemini": "agents",
}


def _doctor_payload() -> dict:
    from ..cli import doctor_report

    raw = doctor_report()
    eng = runner.engine_status()
    groups: dict[str, list[dict]] = {
        "runtime": [],
        "agents": [],
        "extractors": [],
        "storage": [],
    }
    checks: list[dict] = []
    for item in raw:
        entry = {
            "name": item["name"],
            "ok": bool(item["ok"]),
            "detail": item["detail"],
            "fix": item["fix"],
        }
        group = _DOCTOR_GROUP_BY_NAME.get(entry["name"], "extractors")
        if group == "agents" and not entry["ok"] and eng.get(entry["name"]):
            entry["ok"] = True
            entry["detail"] = eng[entry["name"]]
            entry["fix"] = ""
        groups[group].append(entry)
        checks.append(entry)

    agents_ready = any(c["ok"] for c in groups["agents"])
    runtime_missing = sum(1 for c in groups["runtime"] if not c["ok"])
    storage_missing = sum(1 for c in groups["storage"] if not c["ok"])
    missing_required = runtime_missing + storage_missing + (0 if agents_ready else 1)
    missing_optional = sum(1 for c in groups["extractors"] if not c["ok"])
    required_ok = missing_required == 0

    return {
        "runtime": groups["runtime"],
        "agents": groups["agents"],
        "extractors": groups["extractors"],
        "storage": groups["storage"],
        "checks": checks,
        "agents_ready": agents_ready,
        "required_ok": required_ok,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
    }


def _default_antigravity_model(models: list[dict] | None = None) -> str:
    configured = DEFAULT_SETTINGS.get("antigravity_model", "")
    if configured:
        return configured
    live = runner.antigravity_models() if models is None else models
    return live[0]["id"] if live else ""


# ---- meta / projects -----------------------------------------------------------------------
@app.get("/api/meta")
def meta():
    eng = runner.engine_status()
    agents_ready = any(bool(eng.get(k)) for k in ("antigravity", "claude", "gemini"))
    from .. import paths
    from ..archives import base as abase, oodle
    eng["zstd"] = "installed" if abase.has_zstd() else None
    eng["oodle"] = oodle.backend()      # "pyooz", "dll" or None
    agy_models = runner.antigravity_models()
    return {"version": __version__, "games": adapters.available(),
            "languages": [{"code": c, "name": n} for c, n in TARGET_LANGUAGES],
            "models": {
                "antigravity": agy_models,
                "default_antigravity": _default_antigravity_model(agy_models),
            },
            "agents_ready": agents_ready,
            "tools": {
                "lslib": str(LSLIB_DIVINE) if lslib.available() else None,
                "aesdumpster": paths.aesdumpster_exe(),
                "retoc": paths.retoc_exe(),
                **eng,
            },
            "projects_dir": str(PROJECTS_DIR)}


@app.get("/api/doctor")
def doctor():
    return _doctor_payload()


@app.get("/api/models")
def list_models(refresh: bool = False):
    agy_models = runner.antigravity_models(force=refresh)
    return {
        "antigravity": agy_models,
        "default_antigravity": _default_antigravity_model(agy_models),
    }


# ---- providers & credentials ---------------------------------------------------------------
_PROVIDER_CACHE_LOCK = threading.Lock()
_PROVIDER_TEST_CACHE: dict[tuple[str, str], dict] = {}


def _provider_payload() -> dict:
    api_rows = []
    with _PROVIDER_CACHE_LOCK:
        cache_snap = dict(_PROVIDER_TEST_CACHE)
    for info in api_engine.all_provider_info():
        last = cache_snap.get(("api", info["id"]))
        api_rows.append({**info, "last_test": last})
    cli_rows = []
    for info in runner.cli_status():
        last = cache_snap.get(("cli", info["id"]))
        row = dict(info)
        if last and info["installed"]:
            row["status"] = last.get("status") or row["status"]
            row["message"] = last.get("message") or row["message"]
            row["ok"] = bool(last.get("ok"))
            row["last_test"] = last
        else:
            row["ok"] = False
            row["last_test"] = None
        cli_rows.append(row)
    return {"api": api_rows, "cli": cli_rows}


@app.get("/api/providers")
def get_providers():
    return _provider_payload()


@app.put("/api/providers/{provider}")
def save_provider(provider: str, body: dict = Body(...)):
    p = (provider or "").strip().lower()
    if p not in api_engine.PROVIDERS:
        raise HTTPException(400, f"unknown provider '{provider}' (expected one of {', '.join(api_engine.PROVIDERS)})")
    if not isinstance(body, dict):
        raise HTTPException(400, "invalid request body")

    cfg = paths.load_config()
    keys = dict(cfg.get("keys") or {}) if isinstance(cfg.get("keys"), dict) else {}
    changed = False

    if "api_key" in body and body["api_key"] is not None:
        raw_key = str(body["api_key"]).strip()
        if raw_key:
            keys[f"{p}_api_key"] = raw_key
            changed = True

    if "base_url" in body and body["base_url"] is not None:
        raw_url = str(body["base_url"]).strip()
        if raw_url:
            if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
                raise HTTPException(400, "Base URL must start with http:// or https://")
            keys[f"{p}_base_url"] = raw_url.rstrip("/")
        else:
            keys.pop(f"{p}_base_url", None)
        changed = True

    if not changed:
        raise HTTPException(400, "enter an API key or base URL to save")

    paths.save_config(keys=keys)
    with _PROVIDER_CACHE_LOCK:
        _PROVIDER_TEST_CACHE.pop(("api", p), None)
    return api_engine.provider_info(p)


@app.delete("/api/providers/{provider}")
def delete_provider(provider: str):
    p = (provider or "").strip().lower()
    if p not in api_engine.PROVIDERS:
        raise HTTPException(400, f"unknown provider '{provider}' (expected one of {', '.join(api_engine.PROVIDERS)})")

    cfg = paths.load_config()
    keys = dict(cfg.get("keys") or {}) if isinstance(cfg.get("keys"), dict) else {}
    keys.pop(f"{p}_api_key", None)
    keys.pop(f"{p}_base_url", None)
    if p == "gemini":
        keys.pop("google_api_key", None)
    paths.save_config(keys=keys)
    with _PROVIDER_CACHE_LOCK:
        _PROVIDER_TEST_CACHE.pop(("api", p), None)
    return api_engine.provider_info(p)


def _run_one_provider_test(kind: str, prov: str, timeout: float = 8.0) -> dict:
    if kind == "api":
        res = api_engine.test_connection(prov, timeout=timeout)
    else:
        res = runner.probe_cli_auth(prov, timeout=timeout)
    with _PROVIDER_CACHE_LOCK:
        _PROVIDER_TEST_CACHE[(kind, prov)] = dict(res)
    return res


@app.post("/api/providers/test")
def test_provider(body: dict = Body(default={})):
    if not isinstance(body, dict):
        raise HTTPException(400, "invalid request body")
    raw_provider = (body.get("provider") or "all").strip().lower()
    raw_kind = (body.get("kind") or "").strip().lower()
    timeout = min(float(body.get("timeout") or 8.0), 10.0)

    if raw_provider == "all":
        targets = [("api", p) for p in api_engine.PROVIDERS] + [("cli", c) for c in ("antigravity", "claude", "gemini")]
        results: dict[str, dict] = {"api": {}, "cli": {}}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futs = {pool.submit(_run_one_provider_test, k, p, timeout): (k, p) for k, p in targets}
            for fut, (k, p) in futs.items():
                results[k][p] = fut.result()
        return {"results": results, "providers": _provider_payload()}

    if raw_provider.startswith("cli:"):
        kind, prov = "cli", raw_provider.split(":", 1)[1]
    elif raw_provider == "gemini_cli":
        kind, prov = "cli", "gemini"
    elif raw_kind in ("api", "cli"):
        kind, prov = raw_kind, raw_provider
    elif raw_provider in api_engine.PROVIDERS:
        kind, prov = "api", raw_provider
    elif raw_provider in runner.LOCATORS:
        kind, prov = "cli", raw_provider
    else:
        raise HTTPException(400, f"unknown provider '{raw_provider}'")

    if kind == "api" and prov not in api_engine.PROVIDERS:
        raise HTTPException(400, f"unknown API provider '{prov}'")
    if kind == "cli" and prov not in runner.LOCATORS:
        raise HTTPException(400, f"unknown CLI provider '{prov}'")

    return _run_one_provider_test(kind, prov, timeout=timeout)


@app.get("/api/projects")
def list_projects():
    out = []
    for item in Project.all_safe():
        if isinstance(item, ProjectLoadError):
            out.append(item.to_dict())
            continue
        p = item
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
        except Exception as exc:
            out.append(classify_project_error(p.folder, exc, p.config).to_dict())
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

    as_editable = bool(body.get("import_reference_as_editable"))

    def work(progress):
        with opened(slug) as pp:
            res = pp.import_source(progress=progress)
            if reference:
                res["reference"] = pp.import_reference(progress=progress, as_editable=as_editable)
            return res
    return {"slug": slug, "job": jobs.start("import", work)}


@app.post("/api/scan")
def scan_game(body: dict = Body(...)):
    """Find a game's localization files (a job: big folders take a minute)."""
    folder = (body.get("folder") or "").strip().strip('"')
    file = (body.get("file") or "").strip().strip('"')
    source = (body.get("source_lang") or "en").strip().lower()
    target = (body.get("target_code") or "").strip().lower()
    if not target:
        raise HTTPException(400, "choose a target language")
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

    reference_path = (body.get("reference_path") or "").strip().strip('"') or None
    if reference_path and not Path(reference_path).is_file():
        raise FileNotFoundError(f"reference file not found: {reference_path}")
    as_editable = bool(body.get("import_reference_as_editable"))

    def work(progress):
        res = gamefolder.create_project(name, lang, code, game_dir, resources, body.get("title") or name,
                                        body.get("engine") or {}, body.get("source_lang") or "en",
                                        reference=body.get("reference") or None,
                                        reference_path=reference_path,
                                        import_reference_as_editable=as_editable,
                                        progress=progress)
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
            "highlight": getattr(p.adapter, "HIGHLIGHT", None) or getattr(getattr(p.adapter, "PROTECTED", None), "pattern", ""),
            "default_models": {"antigravity": _default_antigravity_model()},
            "legacy_model": legacy_model,
            "runner": {"running": r.running(), "status": r.status, "message": r.message},
            "pipeline": pipeline,
        }


@app.put("/api/p/{slug}/settings")
def save_settings(slug: str, body: dict = Body(...)):
    with opened(slug) as p:
        try:
            updated = p.update_settings(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    r = runner._RUNNERS.get(slug)
    if r is not None:
        r.refresh_budget()
    return updated


@app.get("/api/p/{slug}/estimate")
def project_estimate(slug: str, api_fallbacks: str | None = None):
    with opened(slug) as p:
        return estimate.estimate_project(p, models=api_fallbacks)


@app.post("/api/p/{slug}/migrate-model")
def migrate_model(slug: str, body: dict = Body(default={})):
    model = (body or {}).get("model") or _default_antigravity_model()
    with opened(slug) as p:
        updated = p.update_settings({"antigravity_model": model})
    r = runner._RUNNERS.get(slug)
    if r is not None:
        r._settings_cache = None
    return updated


@app.delete("/api/p/{slug}")
def delete_one_project(slug: str, restore: bool = False, body: dict | None = Body(default=None)):
    if not slug or "/" in slug or "\\" in slug or slug in (".", ".."):
        raise HTTPException(400, f"invalid project name '{slug}'")
    projects_root = PROJECTS_DIR.resolve()
    folder = (PROJECTS_DIR / slug).resolve()
    if folder.parent != projects_root or not folder.is_dir():
        raise HTTPException(404, f"no project '{slug}'")
    do_restore = bool(restore or (body or {}).get("restore"))
    restored = None
    if do_restore and (folder / "project.json").is_file():
        try:
            with opened(slug) as p:
                restored = gamefiles.restore_original(p)
        except Exception:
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
    log_cursor = since
    last_state_key: tuple | None = None
    last_stats: dict | None = None

    def _snapshot() -> str | None:
        nonlocal log_cursor, last_state_key, last_stats
        active_runners = [
            {
                "slug": s,
                "status": r.status,
                "lanes_active": sum(1 for l in list(r.lanes.values()) if l.get("state") == "working"),
            }
            for s, r in list(runner._RUNNERS.items())
            if r.running()
        ]
        has_project = False
        info: dict | None = None
        stats: dict | None = None
        new_logs: list[dict] = []
        runner_state: dict | None = None

        if slug and (PROJECTS_DIR / slug / "project.json").is_file():
            try:
                r = runner.get(PROJECTS_DIR / slug)
                info = r.info(log_since=log_cursor)
                with opened(slug) as p:
                    stats = p.stats(max_age=2)
                has_project = True
                new_logs = info.get("log") or []
                runner_state = {k: v for k, v in info.items() if k != "log"}
            except (HTTPException, FileNotFoundError, OSError):
                pass

        state_key = (active_runners, has_project, runner_state)
        stats_changed = stats is not last_stats and stats != last_stats
        if last_state_key is not None and state_key == last_state_key and not new_logs and not stats_changed:
            return None

        last_state_key = state_key
        last_stats = stats
        if new_logs:
            log_cursor = max(log_cursor, new_logs[-1]["seq"])

        payload: dict = {"active_runners": active_runners}
        if has_project:
            payload["slug"] = slug
            payload["runner"] = info
            payload["stats"] = stats
        return json.dumps(payload, ensure_ascii=False, default=str)

    first_data = await asyncio.to_thread(_snapshot)

    async def stream():
        sent_count = 0
        last_keepalive = time.monotonic()
        data: str | None = first_data
        while True:
            if data is not None:
                sent_count += 1
                last_keepalive = time.monotonic()
                yield f"event: state\ndata: {data}\n\n"
                if limit and sent_count >= limit:
                    break
            elif time.monotonic() - last_keepalive >= 15.0:
                last_keepalive = time.monotonic()
                yield ": keepalive\n\n"
            await asyncio.sleep(1.0)
            if await request.is_disconnected():
                break
            data = await asyncio.to_thread(_snapshot)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/p/{slug}/import")
def reimport(slug: str, body: dict = Body(default={})):
    source = (body.get("source_path") or "").strip().strip('"') or None
    reference = (body.get("reference_path") or "").strip().strip('"') or None
    as_editable = bool(body.get("import_reference_as_editable"))

    def work(progress):
        with opened(slug) as p:
            res = p.import_source(source, progress=progress)
            if reference or p.config.get("reference_path"):
                res["reference"] = p.import_reference(reference, progress=progress, as_editable=as_editable)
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
_UNIT_FTS_COLS = {
    "both": ("source", "target", "ref"),
    "source": ("source",),
    "target": ("target",),
    "ref": ("ref",),
}


def _encode_cursor(values: list) -> str:
    raw = json.dumps(values, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str, expected_len: int) -> list | None:
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        vals = json.loads(raw.decode("utf-8"))
        if isinstance(vals, list) and len(vals) == expected_len:
            return vals
    except Exception:
        pass
    raise HTTPException(400, "invalid cursor")


def _units_query(status: str = "", kind: str = "", q: str = "", field: str = "both",
                 flagged: bool = False, code: str = "", sort: str = "") -> tuple[str, list[str], list]:
    where, params = ["u.status != 'obsolete'"], []
    from_sql = "units u"
    if sort == "risk":       # the review queue for people: what a model translated, most doubtful first
        where.append("u.status IN ('translated','checked') AND u.risk > 0")
    if status == "stuck":
        where.append(f"u.status='new' AND u.attempts >= {STUCK_AFTER}")
    elif status in STATUS_GROUPS:
        where.append(f"u.status IN ({','.join('?' * len(STATUS_GROUPS[status]))})")
        params += STATUS_GROUPS[status]
    elif status:
        where.append("u.status = ?")
        params.append(status)
    if kind:
        where.append("u.kind = ?")
        params.append(kind)
    if code:
        where.append("u.id IN (SELECT unit_id FROM unit_flags WHERE code = ?)")
        params.append(code)
    elif flagged:
        where.append("u.id IN (SELECT unit_id FROM unit_flags)")
    q = (q or "").strip()
    if q:
        if field == "uid":
            where.append("u.uid LIKE ?")
            params.append(q + "%")
        else:
            cols = _UNIT_FTS_COLS.get(field, ("source", "target", "ref"))
            match_expr = db.fts_query(q, cols)
            if match_expr is not None:
                from_sql = "units_fts f JOIN units u ON u.id = f.rowid"
                where.insert(0, "units_fts MATCH ?")
                params.insert(0, match_expr)
            else:
                like = f"%{langs.fold(q)}%"
                parts = []
                if "source" in cols:
                    parts.append("fold(u.source) LIKE ?")
                    params.append(like)
                if "target" in cols:
                    parts.append("fold(coalesce(u.target, '')) LIKE ?")
                    params.append(like)
                if "ref" in cols:
                    parts.append("fold(coalesce(u.ref, '')) LIKE ?")
                    params.append(like)
                where.append("(" + " OR ".join(parts) + ")")
    return from_sql, where, params


@app.get("/api/p/{slug}/units")
def units(slug: str, status: str = "", kind: str = "", q: str = "", field: str = "both", flagged: bool = False,
          code: str = "", offset: int = 0, limit: int = 50, sort: str = "",
          cursor: str = "", direction: str = "next", include_total: bool = True):
    if direction not in ("next", "prev"):
        raise HTTPException(400, "invalid direction")
    from_sql, where, params = _units_query(
        status=status, kind=kind, q=q, field=field, flagged=flagged, code=code, sort=sort
    )
    page_limit = max(1, min(limit, 500))
    base_where = " AND ".join(where)
    page_where = list(where)
    page_params = list(params)

    if sort == "risk":
        cur_vals = _decode_cursor(cursor, 2)
        key_fn = lambda r: [r["risk"], r["id"]]
        if cur_vals is not None:
            c_risk, c_id = cur_vals
            if direction == "prev":
                page_where.append("(u.risk > ? OR (u.risk = ? AND u.id < ?))")
                order_sql = "u.risk ASC, u.id DESC"
            else:
                page_where.append("(u.risk < ? OR (u.risk = ? AND u.id > ?))")
                order_sql = "u.risk DESC, u.id ASC"
            page_params += [c_risk, c_risk, c_id]
        else:
            order_sql = "u.risk DESC, u.id ASC"
    else:
        cur_vals = _decode_cursor(cursor, 1)
        key_fn = lambda r: [r["id"]]
        if cur_vals is not None:
            (c_id,) = cur_vals
            if direction == "prev":
                page_where.append("u.id < ?")
                order_sql = "u.id DESC"
            else:
                page_where.append("u.id > ?")
                order_sql = "u.id ASC"
            page_params.append(c_id)
        else:
            order_sql = "u.id ASC"

    sql_page_where = " AND ".join(page_where)
    with opened(slug) as p:
        total = (p.conn.execute(f"SELECT count(*) FROM {from_sql} WHERE {base_where}", params).fetchone()[0]
                 if include_total else None)
        if cur_vals is not None:
            fetched = p.conn.execute(
                f"SELECT u.id, u.uid, u.kind, u.status, u.source, u.target, u.ref, u.flags, u.origin, u.task_id, u.risk "
                f"FROM {from_sql} WHERE {sql_page_where} ORDER BY {order_sql} LIMIT ?",
                (*page_params, page_limit + 1)).fetchall()
        else:
            fetched = p.conn.execute(
                f"SELECT u.id, u.uid, u.kind, u.status, u.source, u.target, u.ref, u.flags, u.origin, u.task_id, u.risk "
                f"FROM {from_sql} WHERE {sql_page_where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (*page_params, page_limit + 1, max(0, offset))).fetchall()
        has_extra = len(fetched) > page_limit
        rows = fetched[:page_limit]
        if cur_vals is not None and direction == "prev":
            rows.reverse()
            prev_cursor = _encode_cursor(key_fn(rows[0])) if (has_extra and rows) else None
            next_cursor = _encode_cursor(key_fn(rows[-1])) if rows else None
            has_more = bool(next_cursor)
        elif cur_vals is not None:
            prev_cursor = _encode_cursor(key_fn(rows[0])) if rows else None
            next_cursor = _encode_cursor(key_fn(rows[-1])) if (has_extra and rows) else None
            has_more = has_extra
        else:
            prev_cursor = _encode_cursor(key_fn(rows[0])) if (offset > 0 and rows) else None
            next_cursor = _encode_cursor(key_fn(rows[-1])) if (has_extra and rows) else None
            has_more = has_extra
        return {
            "total": total,
            "rows": [_row(r) for r in rows],
            "next_cursor": next_cursor,
            "prev_cursor": prev_cursor,
            "has_more": has_more,
        }


def _iter_scoped_units(conn, columns: str, body: dict, extra_where: str = ""):
    """Yield unit rows matching explicit `ids` or active `filter`, minus `exclude_ids`, excluding obsolete."""
    exclude = {int(x) for x in (body.get("exclude_ids") or [])}
    ids = body.get("ids")
    flt = body.get("filter")
    qual_cols = ", ".join(f"u.{c.strip()}" for c in columns.split(","))
    if ids is not None and not flt:
        id_list = [int(x) for x in ids if int(x) not in exclude]
        if not id_list:
            return
        extra = f" AND ({extra_where})" if extra_where else ""
        for start in range(0, len(id_list), 500):
            chunk = id_list[start:start + 500]
            placeholders = ",".join("?" * len(chunk))
            cur = conn.execute(
                f"SELECT {qual_cols} FROM units u WHERE u.status != 'obsolete' AND u.id IN ({placeholders}){extra} ORDER BY u.id",
                chunk,
            )
            for r in cur:
                yield r
    elif flt is not None:
        raw_flagged = flt.get("flagged", False)
        flagged = (
            raw_flagged.lower() in ("1", "true", "yes")
            if isinstance(raw_flagged, str)
            else bool(raw_flagged)
        )
        sort = flt.get("sort") or ""
        from_sql, where, params = _units_query(
            status=flt.get("status") or "",
            kind=flt.get("kind") or "",
            q=flt.get("q") or "",
            field=flt.get("field") or "both",
            flagged=flagged,
            code=flt.get("code") or "",
            sort=sort,
        )
        if extra_where:
            where.append(f"({extra_where})")
        sql_where = " AND ".join(where)
        order = "u.risk DESC, u.id" if sort == "risk" else "u.id"
        cur = conn.execute(f"SELECT {qual_cols} FROM {from_sql} WHERE {sql_where} ORDER BY {order}", params)
        for r in cur:
            if r["id"] not in exclude:
                yield r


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
    extra_where = f"u.{target_field} IS NOT NULL AND u.{target_field} != ''"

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
        hist = p.conn.execute("SELECT id, target, origin, at FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 20",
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


def _validate(p: Project, source: str, target: str, kind: str, matches=None, uid: str | None = None,
              *, keep: set[str] | None = None, matcher=None) -> list[dict]:
    """Issues for one translation; with ``uid`` also what depends on the string's file: whether its line
    breaks are free (subtitles) and whether the file format can hold the text as written."""
    if keep is None:
        keep = {g["term"] for g in glossary.usable_rows(p.conn) if g["keep_original"]}
    free = getattr(p.adapter, "free_line_breaks", None)
    issues = markup.validate(source, target, p.adapter, p.lang, kind, allow_latin=keep, vocab=p.vocab(),
                             strict_breaks=not (uid and free and free(uid)))
    stored_as = getattr(p.adapter, "stored_as", None)
    if uid and stored_as and target.strip() and target.strip() != source.strip():
        issues += [markup.format_issue(stored) for stored in stored_as({uid: target}).values()]
    if matches is None:
        m = matcher if matcher is not None else glossary.matcher(p.conn, p.vocab())
        matches = m.find(source)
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
            prev_history_id = None
            if r["target"] and r["target"].strip() and r["target"] != target:
                prev_row = p.conn.execute(
                    "SELECT id, target FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 1", (uid,)
                ).fetchone()
                if prev_row and prev_row["target"] == r["target"]:
                    prev_history_id = prev_row["id"]
                else:
                    cur = p.conn.execute(
                        "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                        (uid, r["target"], r["origin"] or "human", r["updated_at"] or stamp),
                    )
                    prev_history_id = cur.lastrowid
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
        return {"ok": True, "status": status, "issues": issues, "propagated": propagated, "history_id": prev_history_id}


@app.post("/api/p/{slug}/units/{uid}/history/{hid}/restore")
def restore_unit_history(slug: str, uid: int, hid: int):
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        hist = p.conn.execute(
            "SELECT id, target, origin, at FROM history WHERE id=? AND unit_id=?", (hid, uid)
        ).fetchone()
        if hist is None:
            raise HTTPException(404, "history entry not found")
        if r["task_id"]:
            raise HTTPException(
                400, f"this string is part of open task {r['task_id']}; edit it there or release the task"
            )
        restored = hist["target"] or ""
        issues = _validate(p, r["source"], restored, r["kind"], uid=r["uid"]) if restored else []
        status = "translated" if r["status"] not in TRANSLATED else r["status"]
        stamp = db.now()
        with db.Tx(p.conn):
            if r["target"] and r["target"].strip() and r["target"] != restored:
                latest = p.conn.execute(
                    "SELECT target FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 1", (uid,)
                ).fetchone()
                if latest is None or latest["target"] != r["target"]:
                    p.conn.execute(
                        "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                        (uid, r["target"], r["origin"] or "human", r["updated_at"] or stamp),
                    )
            p.conn.execute(
                "UPDATE units SET target=?, status=?, origin='human', flags=?, updated_at=?, attempts=0, risk=0 WHERE id=?",
                (restored, status, json.dumps(issues, ensure_ascii=False) if issues else None, stamp, uid),
            )
            cur = p.conn.execute(
                "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                (uid, restored, "human", stamp),
            )
        return {"ok": True, "target": restored, "status": status, "issues": issues, "history_id": cur.lastrowid}


def _select_bulk_units(p: Project, body: dict) -> list[sqlite3.Row]:
    """Resolve units targeted by explicit ``ids`` or a ``filter`` object matching GET /units."""
    exclude = {int(i) for i in (body.get("exclude_ids") or [])}
    ids = body.get("ids")
    flt = body.get("filter")
    if ids is not None:
        clean_ids = [int(i) for i in ids if int(i) not in exclude]
        if not clean_ids:
            return []
        rows: list[sqlite3.Row] = []
        for i in range(0, len(clean_ids), 500):
            chunk = clean_ids[i:i + 500]
            rows += p.conn.execute(
                f"SELECT id, uid, kind, status, source, target, target_f, origin, task_id FROM units "
                f"WHERE status != 'obsolete' AND id IN ({','.join('?' * len(chunk))}) ORDER BY id",
                chunk,
            ).fetchall()
        return rows
    if isinstance(flt, dict):
        raw_flagged = flt.get("flagged", False)
        flagged = (
            raw_flagged.lower() in ("1", "true", "yes")
            if isinstance(raw_flagged, str)
            else bool(raw_flagged)
        )
        sort = flt.get("sort") or ""
        from_sql, where, params = _units_query(
            status=flt.get("status") or "",
            kind=flt.get("kind") or "",
            q=flt.get("q") or "",
            field=flt.get("field") or "both",
            flagged=flagged,
            code=flt.get("code") or "",
            sort=sort,
        )
        sql_where = " AND ".join(where)
        order = "u.risk DESC, u.id" if sort == "risk" else "u.id"
        rows = p.conn.execute(
            f"SELECT u.id, u.uid, u.kind, u.status, u.source, u.target, u.target_f, u.origin, u.task_id FROM {from_sql} "
            f"WHERE {sql_where} ORDER BY {order}",
            params,
        ).fetchall()
        return [r for r in rows if r["id"] not in exclude] if exclude else rows
    raise HTTPException(400, "either ids or filter is required")


def _make_replacer(find: str, replace: str, *, case_sensitive: bool = True, regex: bool = False):
    if not find:
        raise HTTPException(400, "find text is empty")
    if regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            pat = re.compile(find, flags)
        except re.error as e:
            raise HTTPException(400, f"invalid regular expression: {e}") from e
        return lambda text: pat.sub(replace, text)
    if case_sensitive:
        return lambda text: text.replace(find, replace)
    pat = re.compile(re.escape(find), re.IGNORECASE)
    return lambda text: pat.sub(lambda _: replace, text)


@app.post("/api/p/{slug}/units/bulk")
def units_bulk(slug: str, body: dict = Body(...)):
    action = body.get("action")
    if action not in ("approve", "reset", "skip", "unskip", "replace"):
        raise HTTPException(400, f"unknown action {action}")

    with opened(slug) as p:
        rows = _select_bulk_units(p, body)
        locked = [r for r in rows if r["task_id"] is not None]
        unlocked = [r for r in rows if r["task_id"] is None]
        stamp = db.now()

        if action == "replace":
            replacer = _make_replacer(
                str(body.get("find") or ""),
                str(body.get("replace") or ""),
                case_sensitive=bool(body.get("case_sensitive", True)),
                regex=bool(body.get("regex", False)),
            )
            dry_run = bool(body.get("dry_run", False))
            force = bool(body.get("force", False))
            skip_errors = bool(body.get("skip_errors", False))
            exclude_ids = {int(i) for i in (body.get("exclude_ids") or [])}

            keep = {g["term"] for g in glossary.usable_rows(p.conn) if g["keep_original"]}
            matcher = glossary.matcher(p.conn, p.vocab())

            candidates = []
            for r in unlocked:
                if r["id"] in exclude_ids:
                    continue
                old_target = r["target"]
                if not old_target:
                    continue
                try:
                    replaced = replacer(old_target)
                except re.error as e:
                    raise HTTPException(400, f"invalid replacement template: {e}") from e
                new_target = _trim_breaks(replaced, r["source"])
                if new_target == old_target:
                    continue
                issues = _validate(p, r["source"], new_target, r["kind"], uid=r["uid"], keep=keep, matcher=matcher)
                has_err = markup.has_errors(issues)
                candidates.append((r, old_target, new_target, issues, has_err))

            error_rows = [c for c in candidates if c[4]]
            warning_rows = [c for c in candidates if not c[4] and c[3]]

            if dry_run:
                preview_limit = 200
                preview = [
                    {
                        "id": r["id"],
                        "uid": r["uid"],
                        "source": r["source"],
                        "before": old_t,
                        "after": new_t,
                        "issues": issues,
                        "has_error": has_err,
                    }
                    for r, old_t, new_t, issues, has_err in candidates[:preview_limit]
                ]
                return {
                    "ok": True,
                    "action": "replace",
                    "dry_run": True,
                    "matched": len(candidates),
                    "skipped_locked": len(locked),
                    "error_count": len(error_rows),
                    "warning_count": len(warning_rows),
                    "preview_truncated": len(candidates) > preview_limit,
                    "rows": preview,
                }

            if error_rows and not force and not skip_errors:
                return {
                    "ok": False,
                    "action": "replace",
                    "updated": 0,
                    "skipped_locked": len(locked),
                    "error_count": len(error_rows),
                    "errors": [
                        {"id": r["id"], "uid": r["uid"], "issues": issues}
                        for r, _o, _n, issues, _e in error_rows[:50]
                    ],
                }

            to_commit = [c for c in candidates if not c[4]] if (skip_errors and not force) else candidates
            skipped_errors = len(candidates) - len(to_commit)

            with db.Tx(p.conn):
                for r, _old_t, new_t, issues, _has_err in to_commit:
                    flags_json = json.dumps(issues, ensure_ascii=False) if issues else None
                    p.conn.execute(
                        "UPDATE units SET target=?, origin='human', flags=?, risk=0, updated_at=? "
                        "WHERE id=? AND task_id IS NULL",
                        (new_t, flags_json, stamp, r["id"]),
                    )
                    p.conn.execute(
                        "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                        (r["id"], new_t, "human", stamp),
                    )
            return {
                "ok": True,
                "action": "replace",
                "updated": len(to_commit),
                "skipped_locked": len(locked),
                "skipped_errors": skipped_errors,
                "error_count": len(error_rows),
            }

        # Status actions: approve, reset, skip, unskip
        skipped_untranslated = 0
        skipped_other = 0
        updated = 0
        with db.Tx(p.conn):
            if action == "approve":
                eligible = [r for r in unlocked if r["target"] and r["target"].strip()]
                skipped_untranslated = len(unlocked) - len(eligible)
                skipped_other = skipped_untranslated
                p.conn.executemany(
                    "UPDATE units SET status='reviewed', risk=0, updated_at=? WHERE id=? AND task_id IS NULL",
                    [(stamp, r["id"]) for r in eligible],
                )
                updated = len(eligible)
            elif action == "reset":
                hist_rows = [(r["id"], r["target"], r["origin"], stamp) for r in unlocked if r["target"]]
                if hist_rows:
                    p.conn.executemany(
                        "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                        hist_rows,
                    )
                p.conn.executemany(
                    "UPDATE units SET status='new', target=NULL, target_f=NULL, origin=NULL, flags=NULL, "
                    "attempts=0, risk=0, updated_at=? WHERE id=? AND task_id IS NULL",
                    [(stamp, r["id"]) for r in unlocked],
                )
                updated = len(unlocked)
            elif action == "skip":
                p.conn.executemany(
                    "UPDATE units SET status='skip', flags=NULL, risk=0, updated_at=? WHERE id=? AND task_id IS NULL",
                    [(stamp, r["id"]) for r in unlocked],
                )
                updated = len(unlocked)
            elif action == "unskip":
                eligible = [r for r in unlocked if r["status"] == "skip"]
                skipped_other = len(unlocked) - len(eligible)
                p.conn.executemany(
                    "UPDATE units SET status='new', flags=NULL, risk=0, updated_at=? WHERE id=? AND task_id IS NULL",
                    [(stamp, r["id"]) for r in eligible],
                )
                updated = len(eligible)

        res = {
            "ok": True,
            "action": action,
            "updated": updated,
            "skipped_locked": len(locked),
            "skipped_other": skipped_other,
            "skipped": len(locked) + skipped_other,
        }
        if action == "approve":
            res["skipped_untranslated"] = skipped_untranslated
        return res


# ---- glossary -----------------------------------------------------------------------------
@app.get("/api/p/{slug}/glossary")
def glossary_list(slug: str, status: str = "", q: str = "", type: str = "", offset: int = 0, limit: int = 100,
                  sort: str = "freq", cursor: str = "", direction: str = "next", include_total: bool = True):
    if direction not in ("next", "prev"):
        raise HTTPException(400, "invalid direction")
    where, params = ["1=1"], []
    from_sql = "glossary g"
    if status:
        where.append("g.status=?")
        params.append(status)
    if type:
        where.append("g.type=?")
        params.append(type)
    q = q.strip()
    if q:
        match_expr = db.fts_query(q, ("term", "translation", "note"))
        if match_expr is not None:
            from_sql = "glossary_fts f JOIN glossary g ON g.id = f.rowid"
            where.insert(0, "glossary_fts MATCH ?")
            params.insert(0, match_expr)
        else:
            like = f"%{langs.fold(q)}%"
            where.append("(fold(g.term) LIKE ? OR fold(coalesce(g.translation,'')) LIKE ? OR fold(coalesce(g.note,'')) LIKE ?)")
            params += [like, like, like]

    page_limit = max(1, min(limit, 500))
    base_where = " AND ".join(where)
    page_where = list(where)
    page_params = list(params)

    if sort == "term":
        cur_vals = _decode_cursor(cursor, 2)
        key_fn = lambda r: [r["term"], r["id"]]
        if cur_vals is not None:
            c_term, c_id = cur_vals
            if direction == "prev":
                page_where.append("(g.term COLLATE NOCASE < ? OR (g.term COLLATE NOCASE = ? AND g.id < ?))")
                order_sql = "g.term COLLATE NOCASE DESC, g.id DESC"
            else:
                page_where.append("(g.term COLLATE NOCASE > ? OR (g.term COLLATE NOCASE = ? AND g.id > ?))")
                order_sql = "g.term COLLATE NOCASE ASC, g.id ASC"
            page_params += [c_term, c_term, c_id]
        else:
            order_sql = "g.term COLLATE NOCASE ASC, g.id ASC"
    elif sort == "updated":
        cur_vals = _decode_cursor(cursor, 2)
        key_fn = lambda r: [r["updated_at"] or "", r["id"]]
        if cur_vals is not None:
            c_upd, c_id = cur_vals
            if direction == "prev":
                page_where.append("(coalesce(g.updated_at, '') > ? OR (coalesce(g.updated_at, '') = ? AND g.id > ?))")
                order_sql = "coalesce(g.updated_at, '') ASC, g.id ASC"
            else:
                page_where.append("(coalesce(g.updated_at, '') < ? OR (coalesce(g.updated_at, '') = ? AND g.id < ?))")
                order_sql = "coalesce(g.updated_at, '') DESC, g.id DESC"
            page_params += [c_upd, c_upd, c_id]
        else:
            order_sql = "coalesce(g.updated_at, '') DESC, g.id DESC"
    else:
        cur_vals = _decode_cursor(cursor, 3)
        key_fn = lambda r: [r["freq"], r["term"], r["id"]]
        if cur_vals is not None:
            c_freq, c_term, c_id = cur_vals
            if direction == "prev":
                page_where.append("(g.freq > ? OR (g.freq = ? AND (g.term < ? OR (g.term = ? AND g.id < ?))))")
                order_sql = "g.freq ASC, g.term DESC, g.id DESC"
            else:
                page_where.append("(g.freq < ? OR (g.freq = ? AND (g.term > ? OR (g.term = ? AND g.id > ?))))")
                order_sql = "g.freq DESC, g.term ASC, g.id ASC"
            page_params += [c_freq, c_freq, c_term, c_term, c_id]
        else:
            order_sql = "g.freq DESC, g.term ASC, g.id ASC"

    sql_page_where = " AND ".join(page_where)
    with opened(slug) as p:
        total = (p.conn.execute(f"SELECT count(*) FROM {from_sql} WHERE {base_where}", params).fetchone()[0]
                 if include_total else None)
        if cur_vals is not None:
            fetched = p.conn.execute(
                f"SELECT g.* FROM {from_sql} WHERE {sql_page_where} ORDER BY {order_sql} LIMIT ?",
                (*page_params, page_limit + 1)).fetchall()
        else:
            fetched = p.conn.execute(
                f"SELECT g.* FROM {from_sql} WHERE {sql_page_where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                (*page_params, page_limit + 1, max(0, offset))).fetchall()
        has_extra = len(fetched) > page_limit
        rows = fetched[:page_limit]
        if cur_vals is not None and direction == "prev":
            rows.reverse()
            prev_cursor = _encode_cursor(key_fn(rows[0])) if (has_extra and rows) else None
            next_cursor = _encode_cursor(key_fn(rows[-1])) if rows else None
            has_more = bool(next_cursor)
        elif cur_vals is not None:
            prev_cursor = _encode_cursor(key_fn(rows[0])) if rows else None
            next_cursor = _encode_cursor(key_fn(rows[-1])) if (has_extra and rows) else None
            has_more = has_extra
        else:
            prev_cursor = _encode_cursor(key_fn(rows[0])) if (offset > 0 and rows) else None
            next_cursor = _encode_cursor(key_fn(rows[-1])) if (has_extra and rows) else None
            has_more = has_extra
        counts = {r[0]: r[1] for r in p.conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
        stale_counts = glossary.get_stale_counts(p.conn)
        out = []
        for r in rows:
            d = dict(r)
            d["examples"] = json.loads(d["examples"] or "[]")
            d["stale_count"] = stale_counts.get(str(d["id"]), 0)
            out.append(d)
        return {
            "total": total,
            "rows": out,
            "counts": counts,
            "types": glossary.TYPES,
            "genders": glossary.GENDERS,
            "next_cursor": next_cursor,
            "prev_cursor": prev_cursor,
            "has_more": has_more,
            "propagation_job": jobs.active_job(f"glossary_propagate:{slug}"),
        }


_PROPAGATE_FIELDS = ("term", "translation", "status", "keep_original", "case_sensitive", "sense")


def _schedule_glossary_propagation(slug: str, terms) -> str | None:
    clean = [str(t or "").strip() for t in terms if str(t or "").strip()]
    if not clean:
        return None

    def work(batch: list[str], progress):
        if not (PROJECTS_DIR / slug / "project.json").is_file():
            return {"terms": 0, "checked": 0, "updated": 0, "flagged": 0, "cleared": 0, "stale": {}}
        with opened(slug) as p:
            return glossary.propagate(p.conn, p.lang, ordinary=p.vocab(), terms=batch, progress=progress)

    return jobs.coalesce(f"glossary_propagate:{slug}", "glossary-propagate", clean, work)


@app.post("/api/p/{slug}/glossary")
def glossary_add(slug: str, body: dict = Body(...)):
    term = (body.get("term") or "").strip()
    if not term:
        raise ValueError("term is empty")
    ctype = body.get("type") or ""
    translation = body.get("translation") or ""
    status = body.get("status") or "approved"
    keep_original = int(bool(body.get("keep_original")))
    with opened(slug) as p:
        p.conn.execute(
            "INSERT INTO glossary(term, translation, type, gender, note, sense, status, case_sensitive, keep_original, origin, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (term, translation, ctype, body.get("gender") or "", body.get("note") or "", body.get("sense") or "",
             status, int(body.get("case_sensitive", ctype in glossary.CASE_SENSITIVE_TYPES)),
             keep_original, "human", db.now()))
    job_id = None
    if status in glossary.USABLE and (translation.strip() or keep_original):
        job_id = _schedule_glossary_propagation(slug, [term])
    return {"ok": True, **({"propagation_job": job_id} if job_id else {})}


@app.put("/api/p/{slug}/glossary/{gid}")
def glossary_edit(slug: str, gid: int, body: dict = Body(...)):
    allowed = ("term", "translation", "type", "gender", "note", "sense", "status", "case_sensitive", "keep_original")
    sets = {k: body[k] for k in allowed if k in body}
    if not sets:
        return {"ok": True}
    for k in ("case_sensitive", "keep_original"):
        if k in sets:
            sets[k] = int(bool(sets[k]))
    affected: list[str] = []
    with opened(slug) as p:
        before = _glossary_row(p, gid)
        p.conn.execute(f"UPDATE glossary SET {', '.join(k + '=?' for k in sets)}, origin='human', updated_at=? WHERE id=?",
                       (*sets.values(), db.now(), gid))
        after = dict(p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone())
        if any(before.get(k) != after.get(k) for k in _PROPAGATE_FIELDS if k in sets):
            affected = [before["term"], after["term"]]
    job_id = _schedule_glossary_propagation(slug, affected) if affected else None
    if job_id:
        after["propagation_job"] = job_id
    return after


@app.post("/api/p/{slug}/glossary/bulk")
def glossary_bulk(slug: str, body: dict = Body(...)):
    ids = [int(i) for i in body.get("ids", [])]
    action = body.get("action")
    affected: list[str] = []
    count = 0
    with opened(slug) as p:
        if action == "delete":
            if ids:
                placeholders = ",".join("?" * len(ids))
                affected = [r[0] for r in p.conn.execute(
                    f"SELECT term FROM glossary WHERE id IN ({placeholders})", ids)]
                with db.Tx(p.conn):
                    p.conn.executemany("DELETE FROM glossary WHERE id=?", [(i,) for i in ids])
                    glossary.clear_stale_counts(p.conn, ids)
            count = len(ids)
        elif action in ("approved", "rejected", "candidate", "proposed"):
            if ids:
                placeholders = ",".join("?" * len(ids))
                affected = [r[0] for r in p.conn.execute(
                    f"SELECT term FROM glossary WHERE id IN ({placeholders}) AND status != ?", (*ids, action))]
                stamp = db.now()
                with db.Tx(p.conn):
                    p.conn.executemany("UPDATE glossary SET status=?, updated_at=? WHERE id=?",
                                       [(action, stamp, i) for i in ids])
            count = len(ids)
        elif action == "approve_all_proposed":
            affected = [r[0] for r in p.conn.execute("SELECT term FROM glossary WHERE status='proposed'")]
            with db.Tx(p.conn):
                count = p.conn.execute("UPDATE glossary SET status='approved', updated_at=? WHERE status='proposed'",
                                       (db.now(),)).rowcount
        else:
            raise ValueError(f"unknown action {action}")
    job_id = _schedule_glossary_propagation(slug, affected) if affected else None
    return {"ok": True, "count": count, **({"propagation_job": job_id} if job_id else {})}


@app.post("/api/p/{slug}/glossary/bootstrap")
def glossary_bootstrap(slug: str, body: dict = Body(default={})):
    min_freq = int(body.get("min_freq", 3))
    limit = int(body.get("limit", 4000))

    def work(progress):
        with opened(slug) as p:
            return glossary.bootstrap(p.conn, progress, min_freq=min_freq, limit=limit,
                                      seeds=getattr(p.adapter, "GLOSSARY_SEEDS", None))
    return {"job": jobs.start("glossary", work)}


@app.get("/api/p/{slug}/glossary/export")
def glossary_export(slug: str, format: str = "csv", status: str = ""):
    with opened(slug) as p:
        data, filename, media_type, _ = interchange.export_glossary(p, fmt=format, status=status)
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/p/{slug}/glossary/import")
async def glossary_import(
    slug: str,
    file: UploadFile = File(...),
    target_status: str = Form("proposed"),
    format: str = Form(""),
):
    data = await file.read()
    with opened(slug) as p:
        return interchange.import_glossary(
            p,
            data,
            filename=file.filename or "",
            fmt=format or None,
            target_status=target_status,
        )


@app.post("/api/p/{slug}/glossary/{gid}/requeue")
def glossary_requeue(slug: str, gid: int):
    """Lines whose translation does not use the term's rendering go back to the translation queue."""
    with opened(slug) as p:
        row = _glossary_row(p, gid)
        ids = [r["id"] for r, used in glossary.term_usage(p.conn, row, p.lang, p.vocab()) if used is False]
        with db.Tx(p.conn):
            count = qa.requeue(p.conn, ids)
            glossary.set_stale_count(p.conn, gid, max(0, len(ids) - count))
            return {"count": count}


def _glossary_row(p: Project, gid: int) -> dict:
    g = p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone()
    if g is None:
        raise HTTPException(404)
    return dict(g)


@app.get("/api/p/{slug}/glossary/{gid}/usage")
def glossary_usage(slug: str, gid: int, limit: int = 200):
    """All uses are counted; the rows shown are the first ``limit``, those that miss the rendering first."""
    with opened(slug) as p:
        row = _glossary_row(p, gid)
        counts = {"used": 0, "missing": 0, "context": 0, "untranslated": 0}
        missing, others = [], []
        for r, used in glossary.term_usage(p.conn, row, p.lang, p.vocab()):
            counts["missing" if used is False else "context" if used == "context" else "used" if used else "untranslated"] += 1
            bucket = missing if used is False else others
            if len(bucket) < limit:
                bucket.append({**dict(r), "uses_term": used})
        if row["status"] in glossary.USABLE and ((row.get("translation") or "").strip() or row.get("keep_original")):
            glossary.set_stale_count(p.conn, gid, counts["missing"])
        else:
            glossary.set_stale_count(p.conn, gid, 0)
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
        default_models = {e: p.settings.get(f"{e}_model", "") for e in runner.ENGINES}
        if not default_models.get("antigravity"):
            default_models["antigravity"] = _default_antigravity_model()
        info.update(usage=use, budget=use["budget"], estimate=estimate.estimate_project(p),
                    unique_left=left, stuck=s["stuck"],
                    eta_hours=round(left / (rate * lanes), 1) if rate else None,
                    default_models=default_models)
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
        return r.resume_now()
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
        diagnostics: list[dict] = []
        return {
            "script": script,
            "fonts": fontfix.scan_project_fonts(p, diagnostics=diagnostics),
            "library": fontfix.library(script),
            "replacements": fontfix.saved_replacements(p),
            "diagnostics": diagnostics,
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


@app.get("/api/p/{slug}/interchange/export")
def interchange_export(slug: str, format: str = "csv", scope: str = "active"):
    with opened(slug) as p:
        data, filename, media_type, _ = interchange.export_strings(p, fmt=format, scope=scope)
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/p/{slug}/interchange/import")
async def interchange_import(
    slug: str,
    file: UploadFile = File(...),
    conflict_mode: str = Form("overwrite_unapproved"),
    dry_run: bool = Form(True),
    format: str = Form(""),
):
    data = await file.read()
    with opened(slug) as p:
        return interchange.import_strings(
            p,
            data,
            filename=file.filename or "",
            fmt=format or None,
            conflict_mode=conflict_mode,
            dry_run=dry_run,
        )


@app.get("/api/p/{slug}/builds")
def builds(slug: str):
    with opened(slug) as p:
        return builder.list_builds(p)


@app.get("/api/p/{slug}/builds/{build_name}/download")
def build_download(slug: str, build_name: str):
    with opened(slug) as p:
        try:
            artifact, filename, is_manifest = builder.resolve_build_artifact(p, build_name)
        except FileNotFoundError:
            raise HTTPException(404, f"build '{build_name}' not found")
        if is_manifest:
            buf = io.BytesIO()
            build_dir = artifact.parent
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(artifact, arcname="manifest.json")
                files_dir = build_dir / "files"
                if files_dir.is_dir():
                    for f in sorted(files_dir.rglob("*")):
                        if f.is_file():
                            zf.write(f, arcname=f.relative_to(build_dir).as_posix())
            return Response(
                content=buf.getvalue(),
                media_type="application/zip",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        return FileResponse(
            path=str(artifact),
            filename=filename,
            media_type="application/octet-stream",
        )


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
