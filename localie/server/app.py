"""Localie GUI: a local web app (FastAPI + a static single-page front end)."""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hmac
import ipaddress
import json
import logging
import ntpath
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from collections import OrderedDict
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypeVar
from urllib.parse import quote, urlsplit

import regex as _regex
from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from starlette.concurrency import iterate_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.background import BackgroundTask

from .. import __version__, adapters, paths
from ..adapters.bg3 import lslib
from ..core import build as builder
from ..core import context, db, estimate, gamefiles, glossary, interchange, langs, markup, plurals, prompts, qa, retention, risk, sections, tasks, tm, workspace_glossary
from ..formats.base import FormatError
from ..core.atomic import atomic_write_text
from ..core.project import (
    DEFAULT_SETTINGS,
    EXPORT_MIN_STATUSES,
    EXPORT_QA_GATES,
    LEGACY_ANTIGRAVITY_MODELS,
    STUCK_AFTER,
    TRANSLATED,
    Project,
    ProjectLoadError,
    classify_project_error,
    clone_project_language,
    compute_game_group,
    delete_project,
    read_project_config,
    slugify,
)
from ..engines import api as api_engine
from ..paths import LSLIB_DIVINE, PROJECTS_DIR, STATIC_DIR
from . import file_picker, jobs, runner, schemas, subprocess_supervisor


@asynccontextmanager
async def lifespan(_app):
    resumed = runner.autostart()  # continuous runners that were on when Localie last closed
    if resumed:
        print(f"Resumed continuous translation for: {', '.join(resumed)}")
    yield
    runner.stop_all()
    try:
        from ..archives import unity
        unity.close_all_generators()
    except Exception:
        pass
    db.close_all_pools()


app = FastAPI(title="Localie", version=__version__, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
log = logging.getLogger(__name__)
_SYNC_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/][^\s'\":,;]+|(?<![\w.])/(?:[^\s'\":,;]+/)+[^\s'\":,;]+)")


def _safe_sync_error(exc: Exception) -> str:
    if isinstance(exc, OSError) and getattr(exc, "strerror", None):
        msg = str(exc.strerror).strip()
    else:
        msg = (str(exc) or exc.__class__.__name__).splitlines()[0].strip()
    return _SYNC_PATH_RE.sub("<path>", msg) or exc.__class__.__name__


def _sync_failure(target: str, operation: str, slug: str, exc: Exception) -> dict:
    log.warning(
        "Shared %s %s failed for project '%s': %s",
        target,
        operation,
        slug,
        exc,
        exc_info=True,
    )
    label = "TM" if target == "tm" else "glossary"
    return {
        "target": target,
        "operation": operation,
        "message": f"Shared {label} {operation} failed: {_safe_sync_error(exc)}",
    }

API_TOKEN = secrets.token_urlsafe(24)                 # new on every start; the page carries it to the API
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
LOCAL_HOSTS |= {h.strip().lower() for h in os.environ.get("LOCALIE_ALLOWED_HOSTS", "").split(",") if h.strip()}
BOUND_PORT: int | None = None

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "connect-src 'self'; "
        "img-src 'self' data:; "
        "frame-ancestors 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _host_and_port(value: str) -> tuple[str, int | None]:
    """'127.0.0.1:8765' -> ('127.0.0.1', 8765); '[::1]:8765' -> ('[::1]', 8765); lower case."""
    s = (value or "").strip().lower()
    if not s:
        return "", None
    if s.startswith("["):
        end = s.find("]")
        if end == -1:
            return s, None
        host = s[: end + 1]
        rest = s[end + 1 :]
        if not rest:
            return host, None
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
            if 1 <= port <= 65535:
                return host, port
        return s, None
    host, sep, port_str = s.rpartition(":")
    if sep and port_str.isdigit():
        port = int(port_str)
        if 1 <= port <= 65535:
            return host, port
    return s, None


def _host_name(value: str) -> str:
    """'127.0.0.1:8765' -> '127.0.0.1'; '[::1]:8765' -> '[::1]'; lower case."""
    return _host_and_port(value)[0]


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _expected_port(request: Request) -> int | None:
    if BOUND_PORT is not None:
        return BOUND_PORT
    server_info = request.scope.get("server")
    if isinstance(server_info, (tuple, list)) and len(server_info) >= 2 and isinstance(server_info[1], int):
        return server_info[1]
    return None


def _is_loopback_host(host: str) -> bool:
    clean = (host or "").strip().lower()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    if clean == "localhost":
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _with_security_headers(response: Response) -> Response:
    for key, value in SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response

TARGET_LANGUAGES = langs.target_languages()
USER_ERRORS = (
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


@app.exception_handler(tasks.TaskNotFoundError)
async def _task_not_found(request: Request, exc: tasks.TaskNotFoundError):
    return JSONResponse({"error": str(exc) or "task not found"}, status_code=404)


DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_UPLOAD_CHUNK_SIZE = 1024 * 1024
_CD_UNSAFE = re.compile(r'[\x00-\x1f\x7f"\\/;]+')


def _max_upload_bytes() -> int:
    raw = os.environ.get("LOCALIE_MAX_UPLOAD_BYTES", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_UPLOAD_BYTES


async def _read_upload_bounded(file: UploadFile, max_bytes: int | None = None) -> bytes:
    """Read an uploaded file in chunks up to ``max_bytes``, raising HTTP 413 as soon as exceeded."""
    limit = _max_upload_bytes() if max_bytes is None else max_bytes
    buf = bytearray()
    try:
        while True:
            remaining = limit - len(buf)
            chunk = await file.read(min(_UPLOAD_CHUNK_SIZE, remaining + 1))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"Uploaded file exceeds maximum allowed size of {limit} bytes.",
                )
    finally:
        await file.close()
    return bytes(buf)


def _safe_download_filename(filename: str, fallback: str = "download") -> str:
    clean = _CD_UNSAFE.sub("", filename or "").strip(". ")
    return clean or fallback


def _content_disposition(filename: str) -> str:
    safe = _safe_download_filename(filename)
    try:
        safe.encode("ascii")
        return f'attachment; filename="{safe}"'
    except UnicodeEncodeError:
        ascii_fallback = _safe_download_filename(safe.encode("ascii", "ignore").decode("ascii"))
        encoded = quote(safe, safe="")
        return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _format_validation_error(errors: Sequence[dict]) -> str:
    parts: list[str] = []
    for err in errors:
        loc = [str(x) for x in (err.get("loc") or ()) if x != "body"]
        msg = str(err.get("msg") or "invalid value")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        parts.append(f"{'.'.join(loc)}: {msg}" if loc else msg)
    return "; ".join(parts) or "invalid request"


@app.exception_handler(RequestValidationError)
async def _request_validation_errors(request: Request, exc: RequestValidationError):
    return JSONResponse({"error": _format_validation_error(exc.errors())}, status_code=400)


@app.exception_handler(ValidationError)
async def _pydantic_validation_errors(request: Request, exc: ValidationError):
    return JSONResponse({"error": _format_validation_error(exc.errors())}, status_code=400)


@app.exception_handler(Exception)
async def _errors(request: Request, exc: Exception):
    if isinstance(exc, USER_ERRORS) and not isinstance(exc, KeyError):
        return JSONResponse({"error": str(exc) or exc.__class__.__name__}, status_code=400)
    return JSONResponse({"error": "Internal server error"}, status_code=500)


@app.middleware("http")
async def _guard(request: Request, call_next):
    """Serve only this computer's own page: a local Host, and for the API the page's token and origin."""
    expected_scheme = (request.scope.get("scheme") or "http").lower()
    expected_port = _expected_port(request)
    host, host_port = _host_and_port(request.headers.get("host", ""))
    effective_host_port = host_port if host_port is not None else _default_port(expected_scheme)
    if host not in LOCAL_HOSTS or (expected_port is not None and effective_host_port != expected_port):
        return _with_security_headers(
            JSONResponse({"error": "Localie only answers requests made to this computer."}, status_code=400)
        )
    if request.url.path.startswith("/api/"):
        origin = request.headers.get("origin")
        if origin is not None:
            origin_valid = False
            if origin != "null" and origin.strip():
                parsed = urlsplit(origin)
                orig_scheme = (parsed.scheme or "").lower()
                raw_host = (parsed.hostname or "").lower()
                orig_host = f"[{raw_host}]" if ":" in raw_host and not raw_host.startswith("[") else raw_host
                try:
                    orig_port = parsed.port if parsed.port is not None else _default_port(orig_scheme)
                except ValueError:
                    orig_port = None
                no_extra = (
                    parsed.username is None
                    and parsed.password is None
                    and not parsed.path
                    and not parsed.query
                    and not parsed.fragment
                )
                host_ok = bool(raw_host) and (orig_host in LOCAL_HOSTS or raw_host in LOCAL_HOSTS)
                scheme_ok = orig_scheme in ("http", "https") and orig_scheme == expected_scheme
                port_ok = orig_port is not None and (expected_port is None or orig_port == expected_port)
                origin_valid = no_extra and host_ok and scheme_ok and port_ok
            if not origin_valid:
                return _with_security_headers(
                    JSONResponse({"error": "This request did not come from the Localie page."}, status_code=403)
                )
        token = request.headers.get("x-localie-token", "")
        if not hmac.compare_digest(token.encode(), API_TOKEN.encode()):
            return _with_security_headers(
                JSONResponse(
                    {
                        "error": "Reload the Localie page (its session token is missing or out of date).",
                        "code": "session_expired",
                    },
                    status_code=403,
                )
            )
    response = await call_next(request)
    return _with_security_headers(response)


_DELETING_SLUGS: set[str] = set()
_DELETING_LOCK = threading.Lock()
DELETE_JOB_TIMEOUT = 10.0


def _is_deleting(slug: str) -> bool:
    with _DELETING_LOCK:
        return slug in _DELETING_SLUGS


def resolve_project_dir(slug: str) -> Path:
    """Validate a project slug and return its resolved folder strictly inside PROJECTS_DIR."""
    if (
        not isinstance(slug, str)
        or not slug
        or "\x00" in slug
        or "/" in slug
        or "\\" in slug
        or ":" in slug
        or ntpath.splitdrive(slug)[0]
        or slug in (".", "..")
    ):
        raise HTTPException(400, f"invalid project name '{slug}'")
    projects_root = PROJECTS_DIR.resolve()
    try:
        folder = (PROJECTS_DIR / slug).resolve()
    except OSError:
        raise HTTPException(400, f"invalid project name '{slug}'")
    if folder.parent != projects_root:
        raise HTTPException(400, f"invalid project name '{slug}'")
    return folder


def _require_project_dir(slug: str) -> Path:
    folder = resolve_project_dir(slug)
    if _is_deleting(slug) or not (folder / "project.json").is_file():
        raise HTTPException(404, f"no project '{slug}'")
    return folder


def proj(slug: str) -> Project:
    return Project(_require_project_dir(slug))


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
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


_DOCTOR_GROUP_BY_NAME = {
    "Python": "runtime",
    "projects_dir": "storage",
    "localie_config": "storage",
    "antigravity": "agents",
    "claude": "agents",
    "gemini": "agents",
}

_CLI_LOGIN_COMMANDS = {
    "antigravity": "agy login",
    "claude": "claude login",
    "gemini": "gemini",
}


def _provider_cache_snapshot() -> dict[tuple[str, str], dict]:
    with _PROVIDER_CACHE_LOCK:
        return dict(_PROVIDER_TEST_CACHE)


def _cli_auth_status(name: str, installed: bool, cache_snap: dict[tuple[str, str], dict]) -> str:
    if not installed:
        return "not_installed"
    last = cache_snap.get(("cli", name))
    if not last:
        return "unverified"
    status = last.get("status")
    if status == "ok" or last.get("ok") is True:
        return "ready"
    if status == "auth_error":
        return "auth_error"
    if status == "unreachable":
        return "unreachable"
    return "unverified"


def _doctor_payload() -> dict:
    from ..cli import doctor_report

    raw = doctor_report()
    eng = runner.engine_status()
    cache_snap = _provider_cache_snapshot()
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
            "fix_command": item.get("fix_command"),
            "fix_instruction": item.get("fix_instruction"),
        }
        group = _DOCTOR_GROUP_BY_NAME.get(entry["name"], "extractors")
        if group == "agents":
            if not entry["ok"] and eng.get(entry["name"]):
                entry["ok"] = True
                entry["detail"] = eng[entry["name"]]
                entry["fix"] = ""
                entry["fix_command"] = None
                entry["fix_instruction"] = None
            auth_status = _cli_auth_status(entry["name"], entry["ok"], cache_snap)
            entry["auth_status"] = auth_status
            entry["login_command"] = _CLI_LOGIN_COMMANDS.get(entry["name"])
            if auth_status in ("auth_error", "unreachable"):
                entry["ok"] = False
        groups[group].append(entry)
        checks.append(entry)

    agents_ready = any(c["auth_status"] in ("ready", "unverified") for c in groups["agents"])
    agents_verified = any(c["auth_status"] == "ready" for c in groups["agents"])
    runtime_missing = sum(1 for c in groups["runtime"] if not c["ok"])
    storage_missing = sum(1 for c in groups["storage"] if not c["ok"])
    missing_required = runtime_missing + storage_missing + (0 if agents_ready else 1)
    missing_optional = sum(1 for c in groups["extractors"] if not c["ok"])
    required_ok = missing_required == 0

    api_info = api_engine.all_provider_info()
    configured_api_providers = [p["name"] for p in api_info if p.get("configured")]

    return {
        "runtime": groups["runtime"],
        "agents": groups["agents"],
        "extractors": groups["extractors"],
        "storage": groups["storage"],
        "checks": checks,
        "agents_ready": agents_ready,
        "agents_verified": agents_verified,
        "required_ok": required_ok,
        "missing_required": missing_required,
        "missing_optional": missing_optional,
        "api_providers_configured": len(configured_api_providers),
        "configured_api_providers": configured_api_providers,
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
    cache_snap = _provider_cache_snapshot()
    cli_auth_states = [
        _cli_auth_status(k, bool(eng.get(k)), cache_snap)
        for k in ("antigravity", "claude", "gemini")
    ]
    agents_ready = any(st in ("ready", "unverified") for st in cli_auth_states)
    agents_verified = any(st == "ready" for st in cli_auth_states)
    from .. import paths
    from ..archives import base as abase, oodle
    eng["zstd"] = "installed" if abase.has_zstd() else None
    eng["oodle"] = oodle.backend()      # "pyooz", "dll" or None
    agy_models = runner.antigravity_models()
    return {"version": __version__, "games": adapters.available(),
            "languages": [{"code": c, "name": n} for c, n in TARGET_LANGUAGES],
            "workspace_glossary_count": workspace_glossary.total_workspace_count(PROJECTS_DIR),
            "models": {
                "antigravity": agy_models,
                "default_antigravity": _default_antigravity_model(agy_models),
                "api": api_engine.priced_models(),
            },
            "agents_ready": agents_ready,
            "agents_verified": agents_verified,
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
    priced_by_provider = api_engine.priced_models()
    with _PROVIDER_CACHE_LOCK:
        cache_snap = dict(_PROVIDER_TEST_CACHE)
    for info in api_engine.all_provider_info():
        last = cache_snap.get(("api", info["id"]))
        api_rows.append({
            **info,
            "models": list(priced_by_provider.get(info["id"], [])),
            "last_test": last,
        })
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
def save_provider(provider: str, body: schemas.ProviderSaveRequest):
    p = (provider or "").strip().lower()
    if p not in api_engine.PROVIDERS:
        raise HTTPException(400, f"unknown provider '{provider}' (expected one of {', '.join(api_engine.PROVIDERS)})")

    cfg = paths.load_config()
    keys = dict(cfg.get("keys") or {}) if isinstance(cfg.get("keys"), dict) else {}
    changed = False

    if body.api_key is not None:
        raw_key = body.api_key.strip()
        if raw_key:
            keys[f"{p}_api_key"] = raw_key
            changed = True

    if body.base_url is not None:
        raw_url = body.base_url.strip()
        if raw_url:
            try:
                keys[f"{p}_base_url"] = api_engine.validate_base_url(raw_url)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
        else:
            keys.pop(f"{p}_base_url", None)
        changed = True

    if not changed:
        raise HTTPException(400, "enter an API key or base URL to save")

    try:
        paths.save_config(keys=keys)
    except paths.ConfigCorruptError as exc:
        raise HTTPException(400, str(exc))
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
    try:
        paths.save_config(keys=keys)
    except paths.ConfigCorruptError as exc:
        raise HTTPException(400, str(exc))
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
def test_provider(body: schemas.ProviderTestRequest = Body(default_factory=schemas.ProviderTestRequest)):
    raw_provider = body.normalized_provider
    raw_kind = body.normalized_kind
    timeout = body.effective_timeout

    if raw_provider == "all":
        if raw_kind == "api":
            targets = [("api", p) for p in api_engine.PROVIDERS]
        elif raw_kind == "cli":
            targets = [("cli", c) for c in ("antigravity", "claude", "gemini")]
        elif raw_kind == "":
            targets = [("api", p) for p in api_engine.PROVIDERS] + [("cli", c) for c in ("antigravity", "claude", "gemini")]
        else:
            raise HTTPException(400, f"unknown kind '{raw_kind}'")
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

    has_draft_key = bool((body.api_key or "").strip())
    if kind == "api" and (has_draft_key or body.base_url is not None):
        # A test of what is typed in the form: nothing is saved and the result is not remembered.
        return api_engine.test_connection(
            prov,
            timeout=timeout,
            api_key=body.api_key if has_draft_key else None,
            base_url=body.base_url,
        )

    return _run_one_provider_test(kind, prov, timeout=timeout)


@app.get("/api/projects")
def list_projects():
    out = []
    for item in Project.all_safe():
        if _is_deleting(item.slug):
            if isinstance(item, Project):
                item.close()
            continue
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
def create_project(body: schemas.ProjectCreateRequest):
    name = body.name
    code = body.target_code
    lang = (body.target_lang or "").strip() or dict(TARGET_LANGUAGES).get(code) or code
    source = body.source_path
    reference = body.reference_path or ""
    game_dir = body.game_dir or ""
    try:
        if not source or "\x00" in source or not Path(source).is_file():
            raise FileNotFoundError(f"source file not found: {source or '(empty)'}")
        if reference and ("\x00" in reference or not Path(reference).is_file()):
            raise FileNotFoundError(f"reference file not found: {reference}")
        if game_dir and ("\x00" in game_dir or not Path(game_dir).is_dir()):
            raise ValueError(f"folder not found: {game_dir}")
        adapter = adapters.get((body.game or "").strip() or "bg3")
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
    except (ValueError, LookupError, FileNotFoundError, FileExistsError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    slug = p.slug
    p.close()

    as_editable = body.import_reference_as_editable
    start = body.start

    def work(progress):
        with opened(slug) as pp:
            if game_dir:
                pp.update_settings({"game_dir": game_dir})
            res = pp.import_source(progress=progress)
            if reference:
                res["reference"] = pp.import_reference(progress=progress, as_editable=as_editable)
        if start:
            res["started"] = start_translating(slug, progress)
        return res
    return {"slug": slug, "job": jobs.start("import", work, project=slug)}


@app.post("/api/scan")
def scan_game(body: schemas.ScanRequest):
    """Find a game's localization files (a job: big folders take a minute)."""
    folder = (body.folder or "").strip().strip('"')
    file = (body.file or "").strip().strip('"')
    source = (body.source_lang or "en").strip().lower()
    target = (body.target_code or "").strip().lower()
    if not target:
        raise HTTPException(400, "choose a target language")
    if not folder and not file:
        if "file" in body.model_fields_set and "folder" not in body.model_fields_set:
            raise ValueError("choose a localization file")
        raise ValueError("choose the game's folder")
    if folder and not Path(folder).is_dir():
        raise FileNotFoundError(f"folder not found: {folder}")
    if file and not Path(file).is_file():
        raise FileNotFoundError(f"file not found: {file}")
    from ..scan import scanner

    def work(progress):
        rep = scanner.scan_file(file, source, target) if file else scanner.scan(folder, source, target, progress=progress)
        return rep.to_dict()
    return {"job": jobs.start("scan", work, project=None)}


@app.post("/api/projects/from-scan")
def create_from_scan(body: schemas.ProjectFromScanRequest):
    """A project from a scan: the chosen resources are copied out of the game and imported."""
    from ..core import gamefolder, pathguard
    name = body.name.strip()
    if not name:
        raise ValueError("give the project a name")
    code = pathguard.validate_target_code((body.target_code or "").strip().lower())
    lang = body.target_lang or dict(TARGET_LANGUAGES).get(code) or code
    game_dir = (body.game_dir or "").strip()
    if not Path(game_dir).is_dir():
        raise FileNotFoundError(f"folder not found: {game_dir}")
    # the engine's own tables are never part of a project, whatever the page sent
    resources = [
        r.model_dump(exclude_none=True)
        for r in body.resources
        if r.format and not r.engine_text
    ]
    if not resources:
        raise ValueError("choose at least one file to translate")
    for i, r in enumerate(resources, 1):
        pathguard.resolve_contained_relative(game_dir, r.get("path"), label="game resource path")
        if r.get("id") is not None and r.get("id") != "":
            pathguard.validate_resource_id(r["id"])
    references = [ref.model_dump(exclude_none=True) for ref in (body.reference or [])]
    for ref in references:
        pathguard.resolve_contained_relative(game_dir, ref.get("path"), label="reference resource path")
    slug = slugify(name)
    if (PROJECTS_DIR / slug).exists():
        raise FileExistsError(f"a project named '{name}' already exists")

    reference_path = (body.reference_path or "").strip().strip('"') or None
    if reference_path and not Path(reference_path).is_file():
        raise FileNotFoundError(f"reference file not found: {reference_path}")
    as_editable = body.import_reference_as_editable
    title = body.title or name
    engine = body.engine or {}
    source_lang = body.source_lang or "en"
    start = body.start

    def work(progress):
        res = gamefolder.create_project(name, lang, code, game_dir, resources, title,
                                        engine, source_lang,
                                        reference=references or None,
                                        reference_path=reference_path,
                                        import_reference_as_editable=as_editable,
                                        progress=progress)
        with opened(res["slug"]) as p:      # labels no player sees are switched off before any quota is spent
            res["switched_off"] = sections.skip_suggested(p)
        if start:
            res["started"] = start_translating(res["slug"], progress)
        return res
    return {"job": jobs.start("import", work, project=slug)}


@app.post("/api/p/{slug}/add-language")
def add_target_language(slug: str, body: schemas.AddTargetLanguageRequest):
    """Create a sibling project for another target language by cloning source data from ``slug``."""
    _require_project_dir(slug)
    code = body.target_code
    lang = (body.target_lang or "").strip() or dict(TARGET_LANGUAGES).get(code) or code
    name = (body.name or "").strip() or None
    copy_context_guide = body.copy_context_guide
    copy_glossary = body.copy_glossary
    with opened(slug) as p:
        try:
            return clone_project_language(
                p,
                lang,
                code,
                name=name,
                copy_context_guide=body.copy_context_guide,
                copy_glossary=body.copy_glossary,
            )
        except FileExistsError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/api/game-groups/{group_id}/rescan")
def rescan_game_group(
    group_id: str,
    body: schemas.GroupRescanRequest = Body(default_factory=schemas.GroupRescanRequest),
):
    """Sync a game patch across all healthy sibling projects in ``group_id`` by reading source files once."""
    from ..core import gamefolder

    slugs: list[str] = []
    initial_errors: list[dict] = []
    for item in Project.all_safe():
        if isinstance(item, Project):
            try:
                if not _is_deleting(item.slug) and item.game_group == group_id:
                    slugs.append(item.slug)
            finally:
                item.close()
        else:
            if _is_deleting(item.slug):
                continue
            try:
                _, cfg = read_project_config(item.folder)
            except Exception:
                continue
            if isinstance(cfg, dict) and compute_game_group(cfg, item.folder) == group_id:
                initial_errors.append({
                    "slug": item.slug,
                    "name": item.name,
                    "target_code": str(cfg.get("target_code") or ""),
                    "target_lang": str(cfg.get("target_lang") or ""),
                    "error": item.error,
                })

    if not slugs and not initial_errors:
        raise HTTPException(404, f"no game group '{group_id}'")

    dry_run = body.dry_run
    diff_offset = max(0, int(body.diff_offset or 0))
    diff_limit = max(1, min(int(body.diff_limit or 200), 500))
    active_slug = (body.active_slug or "").strip() or None
    keep_uids = body.keep_uids
    keep_all = body.keep_all
    exclude_uids = body.exclude_uids
    keep_approvals = body.keep_approvals
    tracked_slugs = list(dict.fromkeys([*slugs, *(e["slug"] for e in initial_errors)]))

    def work(progress):
        opened_projects: list[Project] = []
        open_errors: list[dict] = list(initial_errors)
        try:
            for s in slugs:
                progress(f"Opening {s}…")
                if _is_deleting(s):
                    continue
                p_open: Project | None = None
                try:
                    p_open = proj(s)
                    _ = p_open.conn
                    opened_projects.append(p_open)
                except jobs.Cancelled:
                    if p_open is not None:
                        p_open.close()
                    raise
                except Exception as exc:
                    err_entry = {
                        "slug": s,
                        "name": p_open.name if p_open is not None else s,
                        "target_code": p_open.config.get("target_code", "") if p_open is not None else "",
                        "target_lang": p_open.config.get("target_lang", "") if p_open is not None else "",
                        "error": str(exc),
                    }
                    if p_open is not None:
                        p_open.close()
                    open_errors.append(err_entry)
            if not opened_projects:
                if dry_run and open_errors:
                    return {
                        "dry_run": True,
                        "group_id": group_id,
                        "changed": [],
                        "changed_files": [],
                        "projects": [],
                        "errors": open_errors,
                        "diffs": [],
                        "diff_offset": diff_offset,
                        "diff_limit": diff_limit,
                        "diff_total": 0,
                        "has_more_diffs": False,
                        "qa_error_count": 0,
                        "qa_error_uids": [],
                        "preview_lang": "",
                    }
                raise ValueError(f"no healthy projects available in game group '{group_id}'")

            generic_projects = [p for p in opened_projects if p.config.get("game") == "generic"]
            other_projects = [p for p in opened_projects if p.config.get("game") != "generic"]

            all_changed: list[str] = []
            seen_changed: set[str] = set()
            per_project: list[dict] = []
            errors: list[dict] = list(open_errors)
            dry_run_payload: dict | None = None

            if generic_projects:
                res = gamefolder.refresh_group(
                    generic_projects,
                    progress=progress,
                    dry_run=dry_run,
                    diff_offset=diff_offset,
                    diff_limit=diff_limit,
                    active_slug=active_slug,
                    keep_uids=keep_uids,
                    keep_all=keep_all,
                    exclude_uids=exclude_uids,
                    keep_approvals=keep_approvals,
                    unreadable_siblings=bool(open_errors),
                )
                for f in res.get("changed_files") or []:
                    if f not in seen_changed:
                        seen_changed.add(f)
                        all_changed.append(f)
                per_project.extend(res.get("projects") or [])
                errors.extend(res.get("errors") or [])
                if dry_run:
                    dry_run_payload = {
                        "diffs": res.get("diffs") or [],
                        "diff_offset": res.get("diff_offset", diff_offset),
                        "diff_limit": res.get("diff_limit", diff_limit),
                        "diff_total": res.get("diff_total", 0),
                        "has_more_diffs": bool(res.get("has_more_diffs", False)),
                        "qa_error_count": res.get("qa_error_count", 0),
                        "qa_error_uids": list(res.get("qa_error_uids") or []),
                        "preview_lang": res.get("preview_lang", ""),
                    }

            if other_projects:
                extracted_by_path: dict[str, list] = {}
                other_dry_pairs: list[tuple[Project, dict]] = []
                for p in other_projects:
                    progress(f"Updating {p.config['target_lang']} ({p.slug})…")
                    try:
                        src_path = p.resolve_source_path()
                        if src_path is None or not src_path.is_file():
                            raise FileNotFoundError(f"source file not found for '{p.slug}'")
                        key = str(src_path.resolve())
                        entries = extracted_by_path.get(key)
                        if entries is None:
                            progress(f"Reading {src_path.name}…")
                            entries = p.adapter.extract(str(src_path))
                            extracted_by_path[key] = entries
                        progress(f"{'Previewing' if dry_run else 'Updating'} {p.config['target_lang']} ({p.slug})…")
                        imp = p.import_source(
                            progress=progress,
                            dry_run=dry_run,
                            diff_offset=diff_offset,
                            diff_limit=diff_limit,
                            keep_uids=keep_uids,
                            keep_all=keep_all,
                            exclude_uids=exclude_uids,
                            keep_approvals=keep_approvals,
                            entries_override=entries,
                        )
                        changed_files = [src_path.name] if (imp.get("added") or imp.get("changed") or imp.get("obsolete")) else []
                        for f in changed_files:
                            if f not in seen_changed:
                                seen_changed.add(f)
                                all_changed.append(f)
                        row = {
                            "slug": p.slug,
                            "name": p.name,
                            "target_code": p.config["target_code"],
                            "target_lang": p.config["target_lang"],
                            "changed_files": changed_files,
                            "added": imp.get("added", 0),
                            "changed": imp.get("changed", 0),
                            "kept": imp.get("kept", 0),
                            "demoted": imp.get("demoted", 0),
                            "obsolete": imp.get("obsolete", 0),
                            "total": imp.get("total", 0),
                        }
                        if dry_run:
                            row["qa_error_count"] = imp.get("qa_error_count", 0)
                            row["qa_error_uids"] = imp.get("qa_error_uids", [])
                            other_dry_pairs.append((p, imp))
                        per_project.append(row)
                    except jobs.Cancelled:
                        raise
                    except Exception as exc:
                        errors.append({
                            "slug": p.slug,
                            "name": p.name,
                            "target_code": p.config.get("target_code", ""),
                            "target_lang": p.config.get("target_lang", ""),
                            "error": str(exc),
                        })
                if dry_run and (dry_run_payload is None or (dry_run_payload.get("diff_total") or 0) == 0):
                    merged_other = gamefolder._merge_group_dry_run_diffs(
                        other_dry_pairs,
                        diff_offset=diff_offset,
                        diff_limit=diff_limit,
                        active_slug=active_slug,
                    )
                    if dry_run_payload is None:
                        dry_run_payload = merged_other
                    else:
                        qa_uids = list(dict.fromkeys(
                            list(dry_run_payload.get("qa_error_uids") or []) + list(merged_other.get("qa_error_uids") or [])
                        ))
                        dry_run_payload = {
                            **merged_other,
                            "qa_error_uids": qa_uids,
                            "qa_error_count": len(qa_uids),
                        }

            out = {
                "dry_run": dry_run,
                "group_id": group_id,
                "changed": all_changed,
                "changed_files": all_changed,
                "projects": per_project,
                "qa_error_count": sum(row.get("qa_error_count", 0) for row in per_project),
                "errors": errors,
            }
            if dry_run:
                out.update(dry_run_payload or {
                    "diffs": [],
                    "diff_offset": diff_offset,
                    "diff_limit": diff_limit,
                    "diff_total": 0,
                    "has_more_diffs": False,
                    "qa_error_count": 0,
                    "qa_error_uids": [],
                    "preview_lang": "",
                })
            return out
        finally:
            for p in opened_projects:
                p.close()

    return {"job": jobs.start("group-rescan", work, project=None, projects=tracked_slugs), "group_id": group_id}


@app.get("/api/p/{slug}/sections")
def section_list(slug: str):
    with opened(slug) as p:
        return {"sections": sections.listing(p)}


@app.post("/api/p/{slug}/sections")
def section_switch(slug: str, body: schemas.SectionSwitchRequest):
    """Switch sections off (``skip: true``) or on again."""
    with opened(slug) as p:
        return {"changed": sections.set_skipped(p, list(body.ids), body.skip)}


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


_PICK_FILE_LOCK = threading.Lock()
PICK_FILE_TIMEOUT = 120


@app.post("/api/pick-file")
def pick_file(body: schemas.PickFileRequest = Body(default_factory=schemas.PickFileRequest)):
    """Native file dialog on this computer (Localie runs locally)."""
    try:
        params = file_picker.validate_request(body.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    if not _PICK_FILE_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A file picker dialog is already open.")

    payload = {
        "folder": params["folder"],
        "title": params["title"],
        "types": [list(pair) for pair in params["filetypes"]],
    }
    try:
        out = subprocess_supervisor.run_captured(
            [sys.executable, "-m", "localie.server.file_picker"],
            stdin_text=json.dumps(payload, ensure_ascii=False),
            timeout=PICK_FILE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "File picker timed out before a selection was made.")
    except OSError as exc:
        raise HTTPException(500, f"Could not launch file picker: {exc}") from exc
    finally:
        _PICK_FILE_LOCK.release()

    if out.returncode != 0:
        err = (out.stderr or out.stdout or "").strip()[:400] or f"File picker exited with code {out.returncode}"
        return JSONResponse(
            status_code=500,
            content={"error": err, "detail": err, "returncode": out.returncode},
        )

    raw_out = (out.stdout or "").strip()
    chosen = ""
    if raw_out:
        try:
            parsed = json.loads(raw_out)
            if isinstance(parsed, dict) and isinstance(parsed.get("path"), str):
                chosen = parsed["path"].strip()
            else:
                chosen = raw_out
        except json.JSONDecodeError:
            chosen = raw_out
    return {"path": str(Path(chosen)) if chosen else ""}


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
        jobs.resume_pending_glossary_propagation(
            p.folder, slug, conn=p.conn, is_deleting=lambda: _is_deleting(slug)
        )
        return {
            **p.summary(),
            "settings": p.settings,
            "stats": s,
            "qa": qa_last,
            "kinds": tasks.KIND_ORDER,
            "kind_labels": tasks.KIND_LABEL,
            "highlight": getattr(p.adapter, "HIGHLIGHT", None) or getattr(getattr(p.adapter, "PROTECTED", None), "pattern", ""),
            "length_expansion": max(0.25, p.lang.expansion or 1.0),
            "default_models": {"antigravity": _default_antigravity_model()},
            "legacy_model": legacy_model,
            "runner": {"running": r.running(), "status": r.status, "message": r.message},
            "pipeline": pipeline,
        }


@app.put("/api/p/{slug}/settings")
def save_settings(slug: str, body: schemas.ProjectSettingsUpdateRequest):
    changes = body.model_dump(exclude_unset=True)
    with opened(slug) as p:
        try:
            updated = p.update_settings(changes)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
    r = runner._RUNNERS.get(slug)
    if r is not None:
        r.refresh_budget()
    return updated


@app.get("/api/p/{slug}/estimate")
def project_estimate(slug: str, api_fallbacks: str | None = None):
    with opened(slug) as p:
        return estimate.estimate_project(p, models=api_fallbacks)


@app.post("/api/p/{slug}/migrate-model")
def migrate_model(
    slug: str,
    body: schemas.MigrateModelRequest = Body(default_factory=schemas.MigrateModelRequest),
):
    model = body.model or _default_antigravity_model()
    with opened(slug) as p:
        updated = p.update_settings({"antigravity_model": model})
    r = runner._RUNNERS.get(slug)
    if r is not None:
        r._settings_cache = None
    return updated


def _delete_conflict(code: str, msg: str, *, can_force_delete: bool = False) -> JSONResponse:
    content: dict[str, object] = {"error": msg, "detail": msg, "code": code}
    if can_force_delete:
        content["can_force_delete"] = True
    return JSONResponse(status_code=409, content=content)


@app.delete("/api/p/{slug}")
def delete_one_project(
    slug: str,
    restore: bool = False,
    force_delete_without_restore: bool = False,
    body: schemas.ProjectDeleteRequest | None = Body(default=None),
):
    folder = resolve_project_dir(slug)
    if not folder.is_dir():
        raise HTTPException(404, f"no project '{slug}'")
    do_restore = bool(restore or (body.restore if isinstance(body, schemas.ProjectDeleteRequest) else False))
    force_delete = bool(
        force_delete_without_restore
        or (body.force_delete_without_restore if isinstance(body, schemas.ProjectDeleteRequest) else False)
    )
    runner.drop(slug)
    restored = None
    if do_restore and (folder / "project.json").is_file():
        if _is_deleting(slug):
            return _delete_conflict("delete_in_progress", f"project '{slug}' is already being deleted")
        try:
            with opened(slug) as p:
                _ = p.conn  # fail fast on corrupt/future-schema projects before restore
                restored = gamefiles.restore_original(p, wait=True)
        except HTTPException:
            if _is_deleting(slug):
                return _delete_conflict("delete_in_progress", f"project '{slug}' is already being deleted")
            raise
        except Exception as exc:
            log.exception("Failed to restore original game files before deleting project '%s'", slug)
            if not force_delete:
                msg = (str(exc) or "").strip() or "Could not restore original game files before deleting the project."
                return _delete_conflict("restore_failed", msg, can_force_delete=True)
            restored = None
    with _DELETING_LOCK:
        if slug in _DELETING_SLUGS:
            return _delete_conflict("delete_in_progress", f"project '{slug}' is already being deleted")
        _DELETING_SLUGS.add(slug)
    try:
        runner.drop(slug)
        if not jobs.cancel_and_wait(slug, timeout=DELETE_JOB_TIMEOUT):
            return _delete_conflict(
                "jobs_running",
                f"project '{slug}' has active background jobs still running; retry deletion once they finish",
            )
        try:
            delete_project(folder)
        except PermissionError as exc:
            return _delete_conflict(
                "file_in_use",
                f"project '{slug}' could not be deleted because a file is still in use ({exc}); retry later",
            )
    finally:
        with _DELETING_LOCK:
            _DELETING_SLUGS.discard(slug)
    return {"ok": True, "deleted": slug, "restored": restored}


@app.get("/api/events")
async def events(request: Request, slug: str = "", since: int = 0, limit: int = 0):
    """Server-Sent Events stream for live runner, lane, and project stats updates."""
    folder = resolve_project_dir(slug) if slug else None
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
            if r.running() and not _is_deleting(s)
        ]
        has_project = False
        info: dict | None = None
        stats: dict | None = None
        new_logs: list[dict] = []
        runner_state: dict | None = None

        if folder is not None and not _is_deleting(slug) and (folder / "project.json").is_file():
            try:
                r = runner.get(folder)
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
def reimport(
    slug: str,
    body: schemas.ProjectReimportRequest = Body(default_factory=schemas.ProjectReimportRequest),
):
    _require_project_dir(slug)
    source = (body.source_path or "").strip().strip('"') or None
    reference = (body.reference_path or "").strip().strip('"') or None
    as_editable = body.import_reference_as_editable
    dry_run = body.dry_run
    keep_uids = body.keep_uids
    keep_all = body.keep_all
    exclude_uids = body.exclude_uids
    keep_approvals = body.keep_approvals
    diff_offset = body.diff_offset
    diff_limit = body.diff_limit

    def work(progress):
        with opened(slug) as p:
            res = p.import_source(
                source,
                progress=progress,
                dry_run=dry_run,
                keep_uids=keep_uids,
                keep_all=keep_all,
                exclude_uids=exclude_uids,
                keep_approvals=keep_approvals,
                diff_offset=diff_offset,
                diff_limit=diff_limit,
            )
            if not dry_run and (reference or p.config.get("reference_path")):
                res["reference"] = p.import_reference(reference, progress=progress, as_editable=as_editable)
            return res
    return {"job": jobs.start("rescan" if dry_run else "import", work, project=slug)}


@app.get("/api/p/{slug}/docs/{name}")
def get_doc(slug: str, name: str):
    if name not in ("context_guide", "style_rules"):
        raise HTTPException(404)
    with opened(slug) as p:
        return {"name": name, "text": p.read_text(f"{name}.md")}


@app.put("/api/p/{slug}/docs/{name}")
def put_doc(slug: str, name: str, body: schemas.DocPutRequest):
    if name not in ("context_guide", "style_rules"):
        raise HTTPException(404)
    with opened(slug) as p:
        p.write_text(f"{name}.md", body.text)
        return {"ok": True}


# ---- strings ----------------------------------------------------------------------------------
STATUS_GROUPS = {"todo": ("new", "claimed"), "done": TRANSLATED}
_UNIT_FTS_COLS = {
    "both": ("source", "source_plural", "target", "ref"),
    "source": ("source", "source_plural"),
    "target": ("target",),
    "ref": ("ref",),
}
_CONCORDANCE_FTS_COLS = {
    "both": ("source", "source_plural", "target"),
    "source": ("source", "source_plural"),
    "target": ("target",),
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


_VALID_UNIT_SORTS = {"", "default", "risk", "updated_desc", "updated_asc", "grp_ord"}
_SAVED_FILTER_KEYS = (
    "q", "field", "status", "kind", "flagged", "code",
    "grp", "speaker", "origin", "label", "has_note", "include_obsolete", "sort",
)


def _as_bool(raw) -> bool:
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes")
    return bool(raw)


def _units_query(status: str = "", kind: str = "", q: str = "", field: str = "both",
                 flagged: bool = False, ignored: bool = False, code: str = "", sort: str = "",
                 grp: str = "", speaker: str = "", origin: str = "", label: str = "",
                 has_note: bool = False, include_obsolete: bool = False) -> tuple[str, list[str], list]:
    where: list[str] = []
    params: list = []
    if not include_obsolete and status != "obsolete":
        where.append("u.status != 'obsolete'")
    from_sql = "units u"
    if sort == "risk":       # the review queue for people: what a model translated, most doubtful first
        where.append("u.status IN ('translated','checked') AND u.risk > 0")
    if status == "stuck":
        where.append(f"u.status='new' AND u.attempts >= {STUCK_AFTER}")
    elif status == "source_changed":
        where.append("u.previous_source IS NOT NULL")
    elif status in STATUS_GROUPS:
        where.append(f"u.status IN ({','.join('?' * len(STATUS_GROUPS[status]))})")
        params += STATUS_GROUPS[status]
    elif status:
        where.append("u.status = ?")
        params.append(status)
    if kind:
        where.append("u.kind = ?")
        params.append(kind)
    if grp:
        where.append("u.grp = ?")
        params.append(grp)
    if speaker:
        where.append("u.speaker = ?")
        params.append(speaker)
    if origin:
        where.append("u.origin = ?")
        params.append(origin)
    if label:
        where.append("u.id IN (SELECT unit_id FROM unit_labels WHERE label = ?)")
        params.append(label)
    if has_note:
        where.append("u.note IS NOT NULL AND u.note != ''")
    if ignored:
        where.append("u.status IN ('translated','checked','reviewed') AND u.target IS NOT NULL")
        if code:
            where.append(
                "EXISTS (SELECT 1 FROM dismissed_flags df "
                "WHERE df.unit_id = u.id AND df.code = ? "
                "AND df.target_hash = target_hash(u.target, u.plural_forms, u.target_f))"
            )
            params.append(code)
        else:
            where.append(
                "EXISTS (SELECT 1 FROM dismissed_flags df "
                "WHERE df.unit_id = u.id "
                "AND df.target_hash = target_hash(u.target, u.plural_forms, u.target_f))"
            )
    elif code:
        where.append("u.id IN (SELECT unit_id FROM unit_flags WHERE code = ?)")
        params.append(code)
    elif flagged:
        where.append("u.id IN (SELECT unit_id FROM unit_flags)")
    q = (q or "").strip()
    if q:
        if field == "uid":
            where.append("u.uid LIKE ?")
            params.append(q + "%")
        elif field == "note":
            where.append("fold(coalesce(u.note, '')) LIKE ?")
            params.append(f"%{langs.fold(q)}%")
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
                    parts.append("(fold(u.source) LIKE ? OR fold(coalesce(u.source_plural, '')) LIKE ?)")
                    params.extend([like, like])
                if "target" in cols:
                    parts.append("fold(coalesce(u.target, '')) LIKE ?")
                    params.append(like)
                if "ref" in cols:
                    parts.append("fold(coalesce(u.ref, '')) LIKE ?")
                    params.append(like)
                where.append("(" + " OR ".join(parts) + ")")
    return from_sql, where, params


_GRP_ORD_EXPRS = (
    "(u.grp IS NULL OR u.grp = '')",
    "coalesce(u.grp, '')",
    "(u.ord IS NULL)",
    "coalesce(u.ord, 0)",
    "u.id",
)


def _build_unit_seek_branches(
    norm_sort: str,
    cur_vals: list | None,
    direction: str,
) -> list[tuple[list[str], list, str, str | None]]:
    """Build ordered, disjoint prefix-equality seek branches aligned with units sort indexes."""
    empty_pred = "(u.updated_at IS NULL OR u.updated_at = '')"
    if norm_sort == "updated_desc":
        if cur_vals is None:
            return [
                (["u.updated_at > ''"], [], "u.updated_at DESC, u.id ASC", None),
                ([empty_pred], [], "u.id ASC", "ix_units_updated_empty"),
            ]
        c_upd, c_id = cur_vals
        if direction == "prev":
            if not c_upd:
                return [
                    ([empty_pred, "u.id < ?"], [c_id], "u.id DESC", "ix_units_updated_empty"),
                    (["u.updated_at > ''"], [], "u.updated_at ASC, u.id DESC", None),
                ]
            return [
                (["u.updated_at = ?", "u.id < ?"], [c_upd, c_id], "u.id DESC", None),
                (["u.updated_at > ?"], [c_upd], "u.updated_at ASC, u.id DESC", None),
            ]
        if c_upd:
            return [
                (["u.updated_at = ?", "u.id > ?"], [c_upd, c_id], "u.id ASC", None),
                (["u.updated_at < ?", "u.updated_at > ''"], [c_upd], "u.updated_at DESC, u.id ASC", None),
                ([empty_pred], [], "u.id ASC", "ix_units_updated_empty"),
            ]
        return [
            ([empty_pred, "u.id > ?"], [c_id], "u.id ASC", "ix_units_updated_empty"),
        ]

    if norm_sort == "updated_asc":
        if cur_vals is None:
            return [
                (["u.updated_at > ''"], [], "u.updated_at ASC, u.id ASC", None),
                ([empty_pred], [], "u.id ASC", "ix_units_updated_empty"),
            ]
        c_null, c_upd, c_id = cur_vals
        c_null_int = 1 if c_null else 0
        if direction == "prev":
            if c_null_int:
                return [
                    ([empty_pred, "u.id < ?"], [c_id], "u.id DESC", "ix_units_updated_empty"),
                    (["u.updated_at > ''"], [], "u.updated_at DESC, u.id DESC", None),
                ]
            return [
                (["u.updated_at = ?", "u.id < ?"], [c_upd, c_id], "u.id DESC", None),
                (["u.updated_at < ?", "u.updated_at > ''"], [c_upd], "u.updated_at DESC, u.id DESC", None),
            ]
        if not c_null_int:
            return [
                (["u.updated_at = ?", "u.id > ?"], [c_upd, c_id], "u.id ASC", None),
                (["u.updated_at > ?"], [c_upd], "u.updated_at ASC, u.id ASC", None),
                ([empty_pred], [], "u.id ASC", "ix_units_updated_empty"),
            ]
        return [
            ([empty_pred, "u.id > ?"], [c_id], "u.id ASC", "ix_units_updated_empty"),
        ]

    if norm_sort == "grp_ord":
        if cur_vals is None:
            return [([], [], ", ".join(f"{e} ASC" for e in _GRP_ORD_EXPRS), None)]
        c_gnull, c_grp, c_onull, c_ord, c_id = cur_vals
        c_gnull_int = 1 if c_gnull else 0
        c_onull_int = 1 if c_onull else 0
        vals = (c_gnull_int, c_grp, c_onull_int, c_ord, c_id)
        op = "<" if direction == "prev" else ">"
        dir_sql = "DESC" if direction == "prev" else "ASC"
        branches: list[tuple[list[str], list, str, str | None]] = []
        for k in range(4, -1, -1):
            if k == 3 and c_onull_int:
                continue
            if k == 2 and ((direction == "next" and c_onull_int) or (direction == "prev" and not c_onull_int)):
                continue
            if k == 1 and c_gnull_int:
                continue
            if k == 0 and ((direction == "next" and c_gnull_int) or (direction == "prev" and not c_gnull_int)):
                continue
            extra_where = [f"{_GRP_ORD_EXPRS[i]} = ?" for i in range(k)] + [f"{_GRP_ORD_EXPRS[k]} {op} ?"]
            extra_params = list(vals[: k + 1])
            order_sql = ", ".join(f"{e} {dir_sql}" for e in _GRP_ORD_EXPRS[k:])
            branches.append((extra_where, extra_params, order_sql, None))
        return branches

    return []


def _fetch_unit_seek_rows(
    conn: sqlite3.Connection,
    from_sql: str,
    select_cols: str,
    base_where_parts: list[str],
    base_params: list,
    branches: list[tuple[list[str], list, str, str | None]],
    need: int,
) -> list[sqlite3.Row]:
    can_hint_empty = (
        from_sql == "units u"
        and (not base_where_parts or base_where_parts == ["u.status != 'obsolete'"])
    )
    fetched: list[sqlite3.Row] = []
    for extra_where, extra_params, order_sql, force_index in branches:
        remaining = need - len(fetched)
        if remaining <= 0:
            break
        branch_from = f"units u INDEXED BY {force_index}" if (force_index and can_hint_empty) else from_sql
        where_sql = " AND ".join([*base_where_parts, *extra_where]) or "1=1"
        rows = conn.execute(
            f"SELECT {select_cols} FROM {branch_from} WHERE {where_sql} ORDER BY {order_sql} LIMIT ?",
            (*base_params, *extra_params, remaining),
        ).fetchall()
        fetched.extend(rows)
    return fetched


@app.get("/api/p/{slug}/units")
def units(slug: str, status: str = "", kind: str = "", q: str = "", field: str = "both", flagged: bool = False,
          ignored: bool = False,
          code: str = "", grp: str = "", speaker: str = "", origin: str = "", label: str = "",
          has_note: bool = False, include_obsolete: bool = False,
          offset: int = 0, limit: int = 50, sort: str = "",
          cursor: str = "", direction: str = "next", include_total: bool = True):
    if direction not in ("next", "prev"):
        raise HTTPException(400, "invalid direction")
    if sort not in _VALID_UNIT_SORTS:
        raise HTTPException(400, "invalid sort")
    norm_sort = "" if sort == "default" else sort
    from_sql, where, params = _units_query(
        status=status, kind=kind, q=q, field=field, flagged=flagged, ignored=ignored, code=code, sort=norm_sort,
        grp=grp, speaker=speaker, origin=origin, label=label, has_note=has_note, include_obsolete=include_obsolete,
    )
    page_limit = max(1, min(limit, 500))
    base_where = " AND ".join(where) or "1=1"
    page_where = list(where)
    page_params = list(params)
    seek_branches: list[tuple[list[str], list, str, str | None]] | None = None

    if norm_sort == "risk":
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
    elif norm_sort == "updated_desc":
        cur_vals = _decode_cursor(cursor, 2)
        key_fn = lambda r: [r["updated_at"] or "", r["id"]]
        if cur_vals is not None or offset <= 0:
            seek_branches = _build_unit_seek_branches(norm_sort, cur_vals, direction)
            order_sql = ""
        else:
            order_sql = "coalesce(u.updated_at, '') DESC, u.id ASC"
    elif norm_sort == "updated_asc":
        cur_vals = _decode_cursor(cursor, 3)
        key_fn = lambda r: [1 if not r["updated_at"] else 0, r["updated_at"] or "", r["id"]]
        if cur_vals is not None or offset <= 0:
            seek_branches = _build_unit_seek_branches(norm_sort, cur_vals, direction)
            order_sql = ""
        else:
            order_sql = "(u.updated_at IS NULL OR u.updated_at = '') ASC, coalesce(u.updated_at, '') ASC, u.id ASC"
    elif norm_sort == "grp_ord":
        cur_vals = _decode_cursor(cursor, 5)
        key_fn = lambda r: [
            1 if not r["grp"] else 0,
            r["grp"] or "",
            1 if r["ord"] is None else 0,
            r["ord"] if r["ord"] is not None else 0,
            r["id"],
        ]
        if cur_vals is not None or offset <= 0:
            seek_branches = _build_unit_seek_branches(norm_sort, cur_vals, direction)
            order_sql = ""
        else:
            order_sql = "(u.grp IS NULL OR u.grp = '') ASC, coalesce(u.grp, '') ASC, (u.ord IS NULL) ASC, coalesce(u.ord, 0) ASC, u.id ASC"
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

    sql_page_where = " AND ".join(page_where) or "1=1"
    select_cols = (
        "u.id, u.uid, u.kind, u.status, u.source, u.source_plural, u.target, u.plural_forms, u.ref, u.flags, "
        "u.origin, u.task_id, u.risk, u.grp, u.ord, u.speaker, u.note, u.updated_at, "
        "u.previous_source, u.source_changed_at"
    )
    with opened(slug) as p:
        total = (p.conn.execute(f"SELECT count(*) FROM {from_sql} WHERE {base_where}", params).fetchone()[0]
                 if include_total else None)
        if seek_branches is not None:
            fetched = _fetch_unit_seek_rows(
                p.conn, from_sql, select_cols, where, params, seek_branches, page_limit + 1,
            )
        elif cur_vals is not None:
            fetched = p.conn.execute(
                f"SELECT {select_cols} "
                f"FROM {from_sql} WHERE {sql_page_where} ORDER BY {order_sql} LIMIT ?",
                (*page_params, page_limit + 1)).fetchall()
        else:
            fetched = p.conn.execute(
                f"SELECT {select_cols} "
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
        labels_by_id = db.load_unit_labels(p.conn, [r["id"] for r in rows])
        return {
            "total": total,
            "rows": [{**_row(r), "labels": labels_by_id.get(r["id"], [])} for r in rows],
            "next_cursor": next_cursor,
            "prev_cursor": prev_cursor,
            "has_more": has_more,
        }


_FACETS_CACHE_MAX = 64
_FACETS_CACHE_LOCK = threading.Lock()
_FACETS_CACHE: OrderedDict[tuple[str, bool], tuple[int | tuple[int, int], dict[str, list[dict]]]] = OrderedDict()


def _copy_facets(payload: dict[str, list[dict]]) -> dict[str, list[dict]]:
    return {k: [dict(item) for item in v] for k, v in payload.items()}


def _evict_facets_cache(db_key: str | None = None) -> None:
    with _FACETS_CACHE_LOCK:
        if db_key is None:
            _FACETS_CACHE.clear()
        else:
            for k in [k for k in _FACETS_CACHE if k[0] == db_key]:
                _FACETS_CACHE.pop(k, None)


db.register_pool_close_hook(_evict_facets_cache)


@app.get("/api/p/{slug}/units/facets")
def unit_facets(slug: str, include_obsolete: bool = False):
    obs_sql = "" if include_obsolete else "status != 'obsolete' AND "
    label_obs_sql = "" if include_obsolete else "WHERE u.status != 'obsolete' "
    with opened(slug) as p:
        path_key = db.pool_key(p.folder / "localie.db")
        token = db.change_token(p.conn)
        cache_key = (path_key, bool(include_obsolete)) if path_key is not None else None
        if cache_key is not None:
            with _FACETS_CACHE_LOCK:
                cached = _FACETS_CACHE.get(cache_key)
                if cached is not None and cached[0] == token:
                    _FACETS_CACHE.move_to_end(cache_key)
                    return _copy_facets(cached[1])

        def _facet(col: str) -> list[dict]:
            rows = p.conn.execute(
                f"SELECT {col} AS value, count(*) AS count FROM units "
                f"WHERE {obs_sql}{col} IS NOT NULL AND {col} != '' "
                f"GROUP BY {col} ORDER BY count DESC, {col} ASC LIMIT 500"
            ).fetchall()
            return [{"value": r["value"], "count": r["count"]} for r in rows]

        label_rows = p.conn.execute(
            f"SELECT ul.label AS value, count(*) AS count "
            f"FROM unit_labels ul JOIN units u ON u.id = ul.unit_id "
            f"{label_obs_sql}"
            f"GROUP BY ul.label ORDER BY count DESC, ul.label ASC LIMIT 500"
        ).fetchall()

        result = {
            "grp": _facet("grp"),
            "speaker": _facet("speaker"),
            "origin": _facet("origin"),
            "label": [{"value": r["value"], "count": r["count"]} for r in label_rows],
        }
        if cache_key is not None:
            with _FACETS_CACHE_LOCK:
                _FACETS_CACHE[cache_key] = (token, result)
                _FACETS_CACHE.move_to_end(cache_key)
                while len(_FACETS_CACHE) > _FACETS_CACHE_MAX:
                    _FACETS_CACHE.popitem(last=False)
        return _copy_facets(result)


def _sanitize_saved_filters(raw: dict) -> dict:
    out: dict = {}
    for key in _SAVED_FILTER_KEYS:
        if key not in raw:
            continue
        val = raw[key]
        if key in ("flagged", "has_note", "include_obsolete"):
            if _as_bool(val):
                out[key] = True
        elif isinstance(val, str):
            v = val.strip() if key != "q" else val
            if key == "field" and v == "both":
                continue
            if key == "sort" and v == "default":
                continue
            if v:
                out[key] = v
    return out


def _saved_filter_row(r: sqlite3.Row) -> dict:
    try:
        flt = json.loads(r["filters"]) if r["filters"] else {}
    except Exception:
        flt = {}
    return {"id": r["id"], "name": r["name"], "filters": flt, "created_at": r["created_at"]}


@app.get("/api/p/{slug}/saved-filters")
def list_saved_filters(slug: str):
    with opened(slug) as p:
        rows = p.conn.execute(
            "SELECT id, name, filters, created_at FROM saved_filters ORDER BY name COLLATE NOCASE ASC, id ASC"
        ).fetchall()
        return {"views": [_saved_filter_row(r) for r in rows]}


@app.post("/api/p/{slug}/saved-filters")
def create_saved_filter(slug: str, body: schemas.SavedFilterCreateRequest):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "view name is required")
    if len(name) > 120:
        raise HTTPException(400, "view name is too long")
    raw_filters = body.filters.model_dump(exclude_none=True)
    sort = raw_filters.get("sort") or ""
    if not isinstance(sort, str) or sort not in _VALID_UNIT_SORTS:
        raise HTTPException(400, "invalid sort")
    cleaned = _sanitize_saved_filters(raw_filters)
    stamp = db.now()
    with opened(slug) as p:
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT INTO saved_filters(name, filters, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET filters=excluded.filters, created_at=excluded.created_at",
                (name, json.dumps(cleaned, ensure_ascii=False), stamp),
            )
        row = p.conn.execute(
            "SELECT id, name, filters, created_at FROM saved_filters WHERE name = ?",
            (name,),
        ).fetchone()
        return _saved_filter_row(row)


@app.delete("/api/p/{slug}/saved-filters/{view_id}")
def delete_saved_filter(slug: str, view_id: int):
    with opened(slug) as p:
        with db.Tx(p.conn):
            cur = p.conn.execute("DELETE FROM saved_filters WHERE id = ?", (view_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "saved view not found")
        return {"ok": True, "id": view_id}


def _row(r) -> dict:
    d = dict(r)
    if "flags" in d:
        d["flags"] = json.loads(d["flags"]) if d["flags"] else []
    if "plural_forms" in d:
        d["plural_forms"] = plurals.parse(d["plural_forms"]) or None
    return d


def _unit_raw_issues(
    p: Project, r, matches=None, *, keep: set[str] | frozenset[str] | None = None, matcher=None,
    vocab: set[str] | None = None, val_ctx: markup.ValidationContext | None = None, check_stored: bool = True,
) -> list[dict]:
    """Compute raw QA issues for a saved unit row, including plural forms, target_f, kept-unchanged conversion, and stored QA-only flags."""
    target = r["target"] or ""
    if not target:
        return []
    issues = qa.validate_unit(
        r,
        p,
        matches=matches,
        keep=keep,
        matcher=matcher,
        vocab=vocab,
        val_ctx=val_ctx,
        include_glossary=True,
        include_kept=True,
        check_stored=check_stored,
    )
    stored = risk._parse_flags(r["flags"]) or []
    have_codes = {i["code"] for i in issues}
    for s in stored:
        if isinstance(s, dict) and s.get("code") in ("inconsistent", "shifted") and s["code"] not in have_codes:
            issues.append(s)
            have_codes.add(s["code"])
    return issues


def _partition_unit_issues(
    conn,
    unit_id: int,
    target: str | None,
    raw_issues: list[dict],
    *,
    plural_forms: str | dict[str, str] | None = None,
    target_f: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Split raw_issues into (active, dismissed) and include any hash-matching dismissed QA-only codes."""
    dismissed_codes = qa.active_dismissed_codes(conn, unit_id, target, plural_forms, target_f)
    active, dismissed = qa.partition_issues(raw_issues, dismissed_codes)
    present_dismissed = {i["code"] for i in dismissed}
    active_error_codes = {i["code"] for i in active if i.get("level") == markup.ERROR}
    for code in sorted(dismissed_codes):
        if code not in present_dismissed and code not in active_error_codes and code not in qa.ERROR_CODES:
            dismissed.append(markup.issue(markup.WARNING, code, qa.CODES.get(code, code)))
    return active, dismissed


@app.get("/api/p/{slug}/units/{uid}")
def unit_detail(slug: str, uid: int):
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        vocab = p.vocab()
        g_matcher, keep = glossary.matcher_bundle(p.conn, vocab, project=p)
        m = g_matcher.find(plurals.source_line(r))
        hist = p.conn.execute(
            "SELECT id, target, target_f, plural_forms, status, origin, at, batch_id FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 20",
            (uid,),
        ).fetchall()
        hist_list = []
        for h_row in hist:
            item = dict(h_row)
            item["plural_forms"] = plurals.parse(item.get("plural_forms")) or None
            hist_list.append(item)
        batch_ids = list({h["batch_id"] for h in hist_list if h["batch_id"]})
        twin_counts: dict[str, int] = {}
        if batch_ids:
            placeholders = ",".join("?" * len(batch_ids))
            for trow in p.conn.execute(
                f"SELECT batch_id, COUNT(DISTINCT unit_id) AS cnt FROM history "
                f"WHERE batch_id IN ({placeholders}) AND unit_id != ? GROUP BY batch_id",
                (*batch_ids, uid),
            ):
                twin_counts[trow["batch_id"]] = trow["cnt"]
        for h_item in hist_list:
            h_item["batch_twins"] = twin_counts.get(h_item["batch_id"], 0) if h_item["batch_id"] else 0
        twins = p.conn.execute("SELECT count(*) FROM units WHERE source_hash=?", (r["source_hash"],)).fetchone()[0]
        similar = [s for s in tasks.similar_examples(p, [r], 6) if s["id"] != uid] if r["kind"] != "name" else []
        raw_issues = _unit_raw_issues(p, r, m, keep=keep, matcher=g_matcher, vocab=vocab) if r["target"] else []
        issues, dismissed_issues = _partition_unit_issues(
            p.conn, uid, r["target"], raw_issues,
            plural_forms=r["plural_forms"], target_f=r["target_f"],
        )
        conversation = None
        if r["grp"]:
            d = p.conn.execute("SELECT synopsis, trigger FROM dialogs WHERE grp=?", (r["grp"],)).fetchone()
            around = p.conn.execute(
                "SELECT id, ord, speaker, source, target, status FROM units WHERE grp=? ORDER BY abs(ord - ?), id LIMIT 13",
                (r["grp"], r["ord"] or 0)).fetchall()
            conversation = {"group": r["grp"], "synopsis": d["synopsis"] if d else None, "trigger": d["trigger"] if d else None,
                            "lines": sorted((dict(x) for x in around), key=lambda x: (x["ord"] or 0, x["id"]))}
        unit_labels = db.load_unit_labels(p.conn, [uid]).get(uid, [])
        return {**_row(r), "plural_categories": p.lang.plural_defs(), "labels": unit_labels, "glossary": m, "history": hist_list, "twins": twins,
                "similar": similar, "issues": issues, "dismissed_issues": dismissed_issues, "conversation": conversation}


def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


CONCORDANCE_FTS_CANDIDATE_LIMIT = 200
CONCORDANCE_FALLBACK_SCAN_LIMIT = 5000
_CONCORDANCE_STATUS_RANK = {"reviewed": 0, "checked": 1, "translated": 2}
_CONCORDANCE_FALLBACK_BUCKETS = (
    "u.status = 'reviewed'",
    "u.status = 'checked'",
    "u.status = 'translated'",
    "u.status NOT IN ('reviewed', 'checked', 'translated', 'obsolete')",
)


@app.get("/api/p/{slug}/concordance")
def concordance(slug: str, q: str = "", field: str = "both",
                exclude_id: int | None = None, translated_only: bool = True,
                limit: int = 20):
    q = (q or "").strip()
    page_limit = max(1, min(limit, 50))
    cols = _CONCORDANCE_FTS_COLS.get(field, ("source", "target"))
    with opened(slug) as p:
        if not q:
            return {"rows": [], "has_more": False}
        match_expr = db.fts_query(q, cols)
        if match_expr is not None:
            where: list[str] = ["units_fts MATCH ?", "u.status != 'obsolete'"]
            params: list = [match_expr]
            if exclude_id is not None:
                where.append("u.id != ?")
                params.append(exclude_id)
            if translated_only:
                where.append("u.target IS NOT NULL AND trim(u.target) != ''")
            candidate_limit = max(int(CONCORDANCE_FTS_CANDIDATE_LIMIT), page_limit + 1)
            sql = (
                "SELECT u.id, u.uid, u.kind, u.status, u.source, u.target, u.speaker, f.rank AS score "
                "FROM units_fts f JOIN units u ON u.id = f.rowid "
                f"WHERE {' AND '.join(where)} "
                "ORDER BY f.rank LIMIT ?"
            )
            candidates = p.conn.execute(sql, (*params, candidate_limit)).fetchall()
            candidates.sort(key=lambda r: (_CONCORDANCE_STATUS_RANK.get(r["status"], 3), r["score"], r["id"]))
            has_more = len(candidates) > page_limit
            fetched = candidates[:page_limit]
        else:
            folded_q = langs.fold(q)
            if not folded_q:
                return {"rows": [], "has_more": False}
            check_source = "source" in cols
            check_target = "target" in cols
            scan_limit = max(1, int(CONCORDANCE_FALLBACK_SCAN_LIMIT))
            scanned = 0
            capped = False
            matched: list[sqlite3.Row] = []
            for bucket_cond in _CONCORDANCE_FALLBACK_BUCKETS:
                remaining = scan_limit - scanned
                where_parts = [bucket_cond]
                params = []
                if exclude_id is not None:
                    where_parts.append("u.id != ?")
                    params.append(exclude_id)
                sql = (
                    "SELECT u.id, u.uid, u.kind, u.status, u.source, u.source_plural, u.target, u.speaker "
                    f"FROM units u WHERE {' AND '.join(where_parts)} LIMIT ?"
                )
                cur = p.conn.execute(sql, (*params, remaining + 1))
                try:
                    for r in cur:
                        if scanned >= scan_limit:
                            capped = True
                            break
                        scanned += 1
                        tgt = r["target"]
                        if translated_only and not (tgt and tgt.strip()):
                            continue
                        hit = (
                            check_source and (
                                folded_q in langs.fold(r["source"] or "")
                                or folded_q in langs.fold(r["source_plural"] or "")
                            )
                        ) or (
                            check_target and folded_q in langs.fold(tgt or "")
                        )
                        if hit:
                            matched.append(r)
                            if len(matched) > page_limit:
                                break
                finally:
                    cur.close()
                if capped or len(matched) > page_limit:
                    break
            matched.sort(key=lambda r: (_CONCORDANCE_STATUS_RANK.get(r["status"], 3), r["id"]))
            has_more = capped or len(matched) > page_limit
            fetched = matched[:page_limit]
        rows = [
            {
                "id": r["id"],
                "uid": r["uid"],
                "kind": r["kind"],
                "status": r["status"],
                "source": r["source"],
                "target": r["target"],
                "speaker": r["speaker"],
            }
            for r in fetched
        ]
        return {"rows": rows, "has_more": has_more}


def _trim_breaks(text: str, source: str) -> str:
    """Drop line breaks added at the start/end of an edit (pressing Enter in the box), unless the original has them."""
    text = (text or "").replace("\r\n", "\n")
    if not source.endswith("\n"):
        text = text.rstrip("\n")
    if not source.startswith("\n"):
        text = text.lstrip("\n")
    return text


def _validate(p: Project, source: str, target: str, kind: str, matches=None, uid: str | None = None,
              *, keep: set[str] | frozenset[str] | None = None, matcher=None, vocab: set[str] | None = None,
              val_ctx: markup.ValidationContext | None = None,
              check_stored: bool = True, include_kept: bool = False) -> list[dict]:
    """Issues for one translation; with ``uid`` also what depends on the string's file: whether its line
    breaks are free (subtitles) and whether the file format can hold the text as written."""
    return qa.validate_unit(
        {"uid": uid, "source": source, "kind": kind},
        p,
        target=target,
        matches=matches,
        keep=keep,
        matcher=matcher,
        vocab=vocab,
        val_ctx=val_ctx,
        include_glossary=True,
        include_kept=include_kept,
        check_stored=check_stored,
    )


def _validate_unit_text(
    p: Project,
    unit,
    target: str,
    forms: dict[str, str] | None = None,
    matches=None,
    *,
    target_f: str | None = None,
    keep: set[str] | frozenset[str] | None = None,
    vocab: set[str] | None = None,
    val_ctx: markup.ValidationContext | None = None,
    matcher=None,
    check_stored: bool = True,
) -> list[dict]:
    """Issues of a new translation of ``unit``; with plural ``forms`` and optional ``target_f``."""
    if not forms and not unit["source_plural"] and not (target_f and target_f.strip()):
        return _validate(
            p, unit["source"], target, unit["kind"], matches, uid=unit["uid"],
            keep=keep, vocab=vocab, val_ctx=val_ctx, matcher=matcher,
            check_stored=check_stored, include_kept=True,
        )
    return qa.validate_unit(
        unit,
        p,
        target=target,
        plural_forms=forms,
        target_f=target_f,
        matches=matches,
        keep=keep,
        vocab=vocab,
        val_ctx=val_ctx,
        matcher=matcher,
        include_glossary=True,
        include_kept=True,
        check_stored=check_stored,
    )


@app.post("/api/p/{slug}/units/{uid}/validate")
def validate_unit(slug: str, uid: int, body: schemas.UnitValidateRequest):
    with opened(slug) as p:
        r = p.conn.execute("SELECT uid, source, source_plural, kind FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404, f"unit {uid} not found")
        target = body.target
        raw_pf = body.plural_forms
        cleaned_pf: dict[str, str] | None = None
        if r["source_plural"] and isinstance(raw_pf, dict):
            cleaned_pf = {str(k): str(v) for k, v in raw_pf.items() if isinstance(v, str) and v.strip()}
            if not target and cleaned_pf:
                target = langs.primary_plural_text(cleaned_pf, p.lang.plural_categories)
        target_f = body.target_f or None
        raw_issues = _validate_unit_text(p, r, target, cleaned_pf, target_f=target_f)
        issues, dismissed_issues = _partition_unit_issues(
            p.conn, uid, target, raw_issues,
            plural_forms=cleaned_pf, target_f=target_f,
        )
        return {"issues": issues, "dismissed_issues": dismissed_issues}


@app.post("/api/p/{slug}/units/{uid}/dismissals")
def dismiss_unit_warning(slug: str, uid: int, body: schemas.UnitDismissalCreateRequest):
    code = body.code.strip()
    if not code or code not in qa.CODES:
        raise HTTPException(400, f"unknown warning code '{code}'")
    if code in qa.ERROR_CODES:
        raise HTTPException(400, f"cannot dismiss error-level issue '{code}'")
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        if r["task_id"]:
            raise HTTPException(400, f"this string is part of open task {r['task_id']}; release the task first")
        target = r["target"] or ""
        if not target.strip():
            raise HTTPException(400, "cannot dismiss warnings on an untranslated string")
        raw_issues = _unit_raw_issues(p, r)
        if any(i["code"] == code and i["level"] == markup.ERROR for i in raw_issues):
            raise HTTPException(400, f"cannot dismiss error-level issue '{code}'")
        th = db.target_hash(target, r["plural_forms"], r["target_f"])
        stamp = db.now()
        with db.Tx(p.conn):
            p.conn.execute(
                "INSERT OR IGNORE INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                (uid, code, th, stamp),
            )
            active_issues, dismissed_issues = _partition_unit_issues(
                p.conn, uid, target, raw_issues,
                plural_forms=r["plural_forms"], target_f=r["target_f"],
            )
            p.conn.execute(
                "UPDATE units SET flags=? WHERE id=?",
                (qa._dump_flags(active_issues), uid),
            )
            risk.rescore(p.conn, [uid], expansion=p.lang.expansion)
            new_risk = int(p.conn.execute("SELECT risk FROM units WHERE id=?", (uid,)).fetchone()[0])
        return {
            "ok": True,
            "code": code,
            "issues": active_issues,
            "dismissed_issues": dismissed_issues,
            "flags": active_issues,
            "risk": new_risk,
        }


@app.delete("/api/p/{slug}/units/{uid}/dismissals")
def restore_unit_warning(
    slug: str,
    uid: int,
    code: str = "",
    body: schemas.UnitDismissalDeleteRequest | None = Body(default=None),
):
    target_code = (code or (body.code if isinstance(body, schemas.UnitDismissalDeleteRequest) else "") or "").strip()
    if not target_code:
        raise HTTPException(400, "warning code is required")
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        if r["task_id"]:
            raise HTTPException(400, f"this string is part of open task {r['task_id']}; release the task first")
        raw_issues = _unit_raw_issues(p, r) if r["target"] else []
        with db.Tx(p.conn):
            p.conn.execute(
                "DELETE FROM dismissed_flags WHERE unit_id=? AND code=?",
                (uid, target_code),
            )
            active_issues, dismissed_issues = _partition_unit_issues(
                p.conn, uid, r["target"], raw_issues,
                plural_forms=r["plural_forms"], target_f=r["target_f"],
            )
            p.conn.execute(
                "UPDATE units SET flags=? WHERE id=?",
                (qa._dump_flags(active_issues), uid),
            )
            risk.rescore(p.conn, [uid], expansion=p.lang.expansion)
            new_risk = int(p.conn.execute("SELECT risk FROM units WHERE id=?", (uid,)).fetchone()[0])
        return {
            "ok": True,
            "code": target_code,
            "issues": active_issues,
            "dismissed_issues": dismissed_issues,
            "flags": active_issues,
            "risk": new_risk,
        }


def _extract_suggestion(reply_text: str, source: str) -> tuple[str, str | None]:
    """Parse a single-unit translation from a model reply without mutating the database."""
    updates, _ = tasks.parse_reply(reply_text, allowed={1})
    entry = updates.get(1) or {}
    raw = entry.get("text")
    if raw is None:
        cleaned = [
            line.strip()
            for line in (reply_text or "").splitlines()
            if line.strip() and not line.strip().startswith("```") and not line.strip().startswith("#")
        ]
        if not cleaned:
            raise HTTPException(400, "The model returned an empty suggestion.")
        raw = cleaned[0]
    if raw.strip() == "=":
        raw = source
    suggestion = _trim_breaks(raw, source)
    if not suggestion.strip():
        raise HTTPException(400, "The model returned an empty suggestion.")
    raw_f = entry.get("f")
    suggestion_f = _trim_breaks(raw_f, source) if raw_f else None
    return suggestion, suggestion_f


def _suggest_max_tokens(source: str) -> int:
    """Output token cap for one suggested string (a Greek letter can cost a whole token)."""
    return max(256, min(4096, 2 * len(source or "")))


def _suggest_from_tm(
    p: Project, r, matches: list[dict], *, keep: set[str] | frozenset[str] | None = None,
    matcher=None, vocab: set[str] | None = None,
) -> dict | None:
    """Return a validated exact TM suggestion from the current project or tm.db, skipping the current target."""
    source_hash = r["source_hash"]
    if not source_hash:
        return None
    source = r["source"]
    kind = r["kind"]
    unit_uid = r["uid"]
    current_target = (r["target"] or "").strip()

    candidates: list[tuple[str, str | None]] = []
    local_rows = p.conn.execute(
        "SELECT target, target_f FROM units "
        "WHERE source_hash=? AND id != ? "
        "AND status IN ('translated', 'checked', 'reviewed') "
        "AND target IS NOT NULL AND trim(target) != '' "
        "ORDER BY CASE status WHEN 'reviewed' THEN 0 WHEN 'checked' THEN 1 ELSE 2 END, "
        "updated_at DESC, id DESC",
        (source_hash, r["id"]),
    ).fetchall()
    for row in local_rows:
        candidates.append((row["target"], row["target_f"]))

    tm_hits = tm.lookup_exact(p, [source_hash]).get(source_hash) or []
    for entry in tm_hits:
        candidates.append((entry.get("target") or "", None))

    for raw_target, raw_target_f in candidates:
        cand = _trim_breaks(raw_target, source)
        if not cand.strip():
            continue
        if current_target and cand.strip() == current_target:
            continue
        cand_f = _trim_breaks(raw_target_f, source) if raw_target_f else None
        issues = _validate(p, source, cand, kind, matches, uid=unit_uid, keep=keep, matcher=matcher, vocab=vocab)
        if cand_f:
            issues += [
                dict(i, msg="feminine: " + i["msg"])
                for i in markup.validate(source, cand_f, p.adapter, p.lang, kind, uid=unit_uid, source_lang=p.source_lang)
                if i["level"] == "error"
            ]
        out = {"suggestion": cand, "model": "tm", "issues": issues}
        if cand_f:
            out["suggestion_f"] = cand_f
        return out
    return None


@app.post("/api/p/{slug}/units/{uid}/suggest")
def suggest_unit(slug: str, uid: int):
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        vocab = p.vocab()
        g_matcher, keep = glossary.matcher_bundle(p.conn, vocab, project=p)
        matches = g_matcher.find(r["source"])
        tm_suggestion = (
            _suggest_from_tm(p, r, matches, keep=keep, matcher=g_matcher, vocab=vocab)
            if not r["source_plural"]
            else None
        )
        if tm_suggestion is not None:
            return tm_suggestion
        around_ids: set[int] = set()
        around = tasks._around(p, [r], seen_ids=around_ids)
        similar = (
            [s for s in tasks.similar_examples(p, [r], 3, max_chars=1200, exclude_ids=around_ids) if s.get("id") != uid]
            if r["kind"] != "name"
            else []
        )
        ctx = {
            "glossary": matches,
            "examples": [{"source": e["source"], "target": e["target"]} for e in similar],
            "kinds": [r["kind"]],
            "speakers": [r["speaker"]],
            "groups": [r["grp"]],
            "notes": [r["context"]] if p.settings.get("stage_notes", True) else [],
            "plurals": [plurals.note(r, p.lang)],
            "note_label": getattr(p.adapter, "PROMPT_NOTE_LABEL", None) or getattr(p.adapter, "NOTE_LABEL", "context"),
            "dialogs": tasks._dialog_info(p, [r]),
            "group_label": tasks.group_label(p),
            "group_titles": {r["grp"]: tasks.group_title(p, r["grp"])} if r["grp"] else {},
            "genders": tasks._speaker_genders(p, [r]),
            "refs": [r["ref"]] if p.settings.get("include_reference") else [],
            "around": around,
        }
        unit = dict(r)
        prompt = prompts.suggest_prompt_parts(p, ctx, plurals.source_line(unit), r["kind"])
        folder = p.folder
        settings = dict(p.settings)
        source = r["source"]
        kind = r["kind"]

    rn = runner.get(folder)
    reply, model = rn.call_single(
        prompt,
        phase="translate",
        settings=settings,
        timeout=45.0,
        cwd=folder,
        max_tokens=_suggest_max_tokens(plurals.source_line(unit)),
        cache_static=False,
    )
    if reply.failure:
        raise HTTPException(400, reply.message or f"AI suggestion failed ({reply.failure}).")
    reply_text = reply.text

    suggestion, suggestion_f = _extract_suggestion(reply_text, plurals.source_line(unit))
    forms: dict[str, str] | None = None
    with opened(slug) as p:
        if unit["source_plural"]:
            forms = plurals.split(suggestion, p.lang) or plurals.complete({"other": suggestion}, p.lang)
            suggestion = langs.primary_plural_text(forms, p.lang.plural_categories)
        issues = _validate_unit_text(p, unit, suggestion, forms, matches)
        if suggestion_f:
            issues += [
                dict(i, msg="feminine: " + i["msg"])
                for i in markup.validate(source, suggestion_f, p.adapter, p.lang, kind, uid=unit["uid"], source_lang=p.source_lang)
                if i["level"] == "error"
            ]
    out = {"suggestion": suggestion, "model": model or "default", "issues": issues}
    if forms:
        out["plural_forms"] = forms
    if suggestion_f:
        out["suggestion_f"] = suggestion_f
    return out


def _parse_labels_payload(body: dict | None, *, allow_empty: bool = False) -> list[str]:
    if not isinstance(body, dict):
        raise HTTPException(400, "request body must be an object")
    if "labels" in body:
        raw = body["labels"]
    elif "label" in body:
        raw = [body["label"]]
    else:
        raise HTTPException(400, "label or labels is required")
    try:
        norm = db.normalize_labels(raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if not norm and not allow_empty:
        raise HTTPException(400, "at least one label is required")
    return norm


@app.post("/api/p/{slug}/units/{uid}/labels")
def add_unit_label_endpoint(slug: str, uid: int, body: schemas.UnitLabelsRequest):
    labels = _parse_labels_payload(body.model_dump(exclude_unset=True))
    with opened(slug) as p:
        r = p.conn.execute("SELECT id FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        with db.Tx(p.conn):
            db.add_unit_labels(p.conn, [uid], labels, stamp=db.now())
        current = db.load_unit_labels(p.conn, [uid]).get(uid, [])
        return {"ok": True, "labels": current}


@app.delete("/api/p/{slug}/units/{uid}/labels")
def remove_unit_label_endpoint(
    slug: str,
    uid: int,
    label: str = "",
    body: schemas.UnitLabelsRequest | None = Body(default=None),
):
    if label:
        try:
            labels = [db.normalize_label(label)]
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
    else:
        labels = _parse_labels_payload(
            body.model_dump(exclude_unset=True) if isinstance(body, schemas.UnitLabelsRequest) else None
        )
    with opened(slug) as p:
        r = p.conn.execute("SELECT id FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        with db.Tx(p.conn):
            db.remove_unit_labels(p.conn, [uid], labels)
        current = db.load_unit_labels(p.conn, [uid]).get(uid, [])
        return {"ok": True, "labels": current}


@app.put("/api/p/{slug}/units/{uid}")
def save_unit(slug: str, uid: int, body: schemas.UnitSaveRequest):
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        action = body.action
        stamp = db.now()
        if action in ("set_labels", "labels"):
            labels = _parse_labels_payload(body.model_dump(exclude_unset=True), allow_empty=True)
            with db.Tx(p.conn):
                updated_labels = db.set_unit_labels(p.conn, uid, labels, stamp=stamp)
            return {"ok": True, "status": r["status"], "labels": updated_labels}
        if action == "dismiss_diff":
            with db.Tx(p.conn):
                p.conn.execute(
                    "UPDATE units SET previous_source=NULL, source_changed_at=NULL, updated_at=? WHERE id=?",
                    (stamp, uid),
                )
            return {"ok": True, "status": r["status"]}
        if action in ("skip", "unskip", "reset"):
            status = {"skip": "skip", "unskip": "new", "reset": "new"}[action]
            if r["task_id"]:
                raise ValueError(f"this string is part of open task {r['task_id']}; release the task first")
            with db.Tx(p.conn):
                p.conn.execute("UPDATE units SET status=?, target=CASE WHEN ?='reset' THEN NULL ELSE target END, "
                               "target_f=CASE WHEN ?='reset' THEN NULL ELSE target_f END, "
                               "plural_forms=CASE WHEN ?='reset' THEN NULL ELSE plural_forms END, "
                               "flags=NULL, risk=0, updated_at=? WHERE id=?",
                               (status, action, action, action, stamp, uid))
                p.conn.execute("DELETE FROM dismissed_flags WHERE unit_id=?", (uid,))
            return {"ok": True, "status": status}
        raw_labels = body.labels if "labels" in body.model_fields_set else None
        norm_labels: list[str] | None = None
        if raw_labels is not None:
            try:
                norm_labels = db.normalize_labels(raw_labels)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        cleaned_plurals: dict[str, str] | None = None
        plural_forms_json: str | None = None
        if r["source_plural"] and isinstance(body.plural_forms, dict):
            trimmed: dict[str, str] = {}
            for cat, raw_val in body.plural_forms.items():
                if not isinstance(raw_val, str):
                    continue
                ref_src = r["source"] if cat == "one" else (r["source_plural"] or r["source"])
                val = _trim_breaks(raw_val, ref_src)
                if val.strip():
                    trimmed[str(cat)] = val
            if trimmed:
                cleaned_plurals = trimmed
                plural_forms_json = json.dumps(cleaned_plurals, ensure_ascii=False)
                target = langs.primary_plural_text(cleaned_plurals, p.lang.plural_categories)
            else:
                target = _trim_breaks(body.target, r["source"])
        else:
            target = _trim_breaks(body.target, r["source"])
        target_f = _trim_breaks(body.target_f, r["source"]) if body.target_f else None
        issues = _validate_unit_text(p, r, target, cleaned_plurals, target_f=target_f)
        if markup.has_errors(issues) and not body.force:
            return {"ok": False, "issues": issues}
        approved = bool(body.approve)
        status = "reviewed" if approved else ("translated" if r["status"] not in TRANSLATED else r["status"])
        if body.approve is False and r["status"] == "reviewed":
            status = "translated"
        issues, dismissed_issues = _partition_unit_issues(
            p.conn, uid, target, issues,
            plural_forms=plural_forms_json, target_f=target_f,
        )
        warns = [i for i in issues if i["level"] != "error"] or None
        th = db.target_hash(target, plural_forms_json, target_f)
        with db.Tx(p.conn):
            if r["task_id"]:
                raise ValueError(f"this string is part of open task {r['task_id']}; edit it there or release the task")
            twin_rows = []
            if body.propagate:
                twin_rows = p.conn.execute(
                    "SELECT id, target, target_f, plural_forms, status, origin, updated_at FROM units "
                    "WHERE source_hash=? AND coalesce(source_plural, '') = coalesce(?, '') AND id != ? AND task_id IS NULL "
                    "AND (status='new' OR origin='propagated')",
                    (r["source_hash"], r["source_plural"], uid),
                ).fetchall()
            batch_id = secrets.token_hex(8)
            prev_history_id = None
            has_prev_target = bool(r["target"] and r["target"].strip())
            changed = (
                (r["target"] != target)
                or ((r["target_f"] or None) != target_f)
                or ((r["plural_forms"] or None) != plural_forms_json)
                or (r["status"] != status)
                or bool(twin_rows)
            )
            if (has_prev_target and changed) or (not has_prev_target and twin_rows):
                prev_row = p.conn.execute(
                    "SELECT id, target, target_f, plural_forms, status, batch_id FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 1",
                    (uid,),
                ).fetchone()
                if (
                    has_prev_target
                    and prev_row
                    and prev_row["target"] == r["target"]
                    and (prev_row["target_f"] or None) == (r["target_f"] or None)
                    and (prev_row["plural_forms"] or None) == (r["plural_forms"] or None)
                    and prev_row["batch_id"] is None
                    and (prev_row["status"] is None or prev_row["status"] == r["status"])
                ):
                    prev_history_id = prev_row["id"]
                    p.conn.execute(
                        "UPDATE history SET status=?, batch_id=? WHERE id=?",
                        (r["status"], batch_id, prev_history_id),
                    )
                else:
                    cur = p.conn.execute(
                        "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at, batch_id) VALUES (?,?,?,?,?,?,?,?)",
                        (
                            uid,
                            r["target"],
                            r["target_f"],
                            r["plural_forms"],
                            r["status"],
                            r["origin"] or ("human" if has_prev_target else None),
                            r["updated_at"] or stamp,
                            batch_id,
                        ),
                    )
                    prev_history_id = cur.lastrowid
            p.conn.execute("DELETE FROM dismissed_flags WHERE unit_id=? AND target_hash != ?", (uid, th))
            note_val = body.note if "note" in body.model_fields_set else r["note"]
            if approved:
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, plural_forms=?, status=?, origin='human', flags=?, note=?, updated_at=?, "
                    "attempts=0, risk=0, previous_source=NULL, source_changed_at=NULL WHERE id=?",
                    (target, target_f, plural_forms_json, status, json.dumps(warns, ensure_ascii=False) if warns else None,
                     note_val, stamp, uid),
                )
            else:
                p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, plural_forms=?, status=?, origin='human', flags=?, note=?, updated_at=?, "
                    "attempts=0, risk=0 WHERE id=?",
                    (target, target_f, plural_forms_json, status, json.dumps(warns, ensure_ascii=False) if warns else None,
                     note_val, stamp, uid),
                )
            p.conn.execute(
                "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at) VALUES (?,?,?,?,?,?,?)",
                (uid, target, target_f, plural_forms_json, status, "human", stamp),
            )
            if norm_labels is not None:
                db.set_unit_labels(p.conn, uid, norm_labels, stamp=stamp)
            propagated = 0
            if twin_rows:
                p.conn.executemany(
                    "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at, batch_id) VALUES (?,?,?,?,?,?,?,?)",
                    [
                        (t["id"], t["target"], t["target_f"], t["plural_forms"], t["status"], t["origin"], t["updated_at"] or stamp, batch_id)
                        for t in twin_rows
                    ],
                )
                propagated = p.conn.execute(
                    "UPDATE units SET target=?, target_f=?, plural_forms=?, status=CASE WHEN status='new' THEN 'translated' ELSE status END, "
                    "origin='propagated', updated_at=? WHERE source_hash=? AND coalesce(source_plural, '') = coalesce(?, '') "
                    "AND id != ? AND task_id IS NULL AND (status='new' OR origin='propagated')",
                    (target, target_f, plural_forms_json, stamp, r["source_hash"], r["source_plural"], uid)).rowcount
        sync_warning = None
        if status == "reviewed" and target.strip() and p.settings.get("share_tm", True):
            try:
                tm.sync_units(p, [{
                    "source": r["source"],
                    "source_hash": r["source_hash"],
                    "target": target,
                    "status": "reviewed",
                    "origin": "human",
                    "flags": issues,
                    "updated_at": stamp,
                }])
            except Exception as exc:
                sync_warning = _sync_failure("tm", "sync_units", slug, exc)
        res = {"ok": True, "status": status, "issues": issues, "dismissed_issues": dismissed_issues,
               "propagated": propagated, "history_id": prev_history_id, "plural_forms": cleaned_plurals}
        if norm_labels is not None:
            res["labels"] = sorted(norm_labels)
        if sync_warning is not None:
            res["sync_warning"] = sync_warning
        return res


@app.post("/api/p/{slug}/units/{uid}/history/{hid}/restore")
def restore_unit_history(
    slug: str,
    uid: int,
    hid: int,
    body: schemas.UnitHistoryRestoreRequest | None = Body(default=None),
):
    with opened(slug) as p:
        r = p.conn.execute("SELECT * FROM units WHERE id=?", (uid,)).fetchone()
        if r is None:
            raise HTTPException(404)
        hist = p.conn.execute(
            "SELECT id, target, target_f, plural_forms, status, origin, at, batch_id FROM history WHERE id=? AND unit_id=?",
            (hid, uid),
        ).fetchone()
        if hist is None:
            raise HTTPException(404, "history entry not found")
        if r["task_id"]:
            raise HTTPException(
                400, f"this string is part of open task {r['task_id']}; edit it there or release the task"
            )
        restored_status = hist["status"] or "translated"
        if hist["target"] is None and restored_status == "new":
            restored_target = None
            restored_str = ""
        else:
            restored_target = hist["target"] or ""
            restored_str = restored_target
        restored_f = hist["target_f"] or None
        restored_plurals = hist["plural_forms"] or None
        restored_origin = hist["origin"] if (restored_target is None and restored_status == "new") else "human"
        restored_forms = plurals.parse(restored_plurals) if r["source_plural"] else None
        raw_issues = (
            _validate_unit_text(p, r, restored_str, restored_forms, target_f=restored_f)
            if restored_str
            else []
        )
        issues, dismissed_issues = _partition_unit_issues(
            p.conn, uid, restored_str, raw_issues,
            plural_forms=restored_plurals, target_f=restored_f,
        )
        th = db.target_hash(restored_str, restored_plurals, restored_f)
        revert_batch = body.revert_batch if isinstance(body, schemas.UnitHistoryRestoreRequest) else False
        stamp = db.now()
        undo_history_id = None
        reverted_twins = 0
        skipped_locked_twins = 0
        with db.Tx(p.conn):
            has_curr_target = bool(r["target"] and r["target"].strip())
            state_changed = (
                (r["target"] != restored_target)
                or ((r["target_f"] or None) != restored_f)
                or ((r["plural_forms"] or None) != restored_plurals)
                or (r["status"] != restored_status)
            )
            if has_curr_target and state_changed:
                latest = p.conn.execute(
                    "SELECT id, target, target_f, plural_forms, status, batch_id FROM history WHERE unit_id=? ORDER BY id DESC LIMIT 1",
                    (uid,),
                ).fetchone()
                if (
                    latest
                    and latest["target"] == r["target"]
                    and (latest["target_f"] or None) == (r["target_f"] or None)
                    and (latest["plural_forms"] or None) == (r["plural_forms"] or None)
                    and latest["batch_id"] is None
                    and (latest["status"] is None or latest["status"] == r["status"])
                ):
                    undo_history_id = latest["id"]
                    if latest["status"] is None:
                        p.conn.execute("UPDATE history SET status=? WHERE id=?", (r["status"], undo_history_id))
                else:
                    snap_cur = p.conn.execute(
                        "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at) VALUES (?,?,?,?,?,?,?)",
                        (uid, r["target"], r["target_f"], r["plural_forms"], r["status"], r["origin"] or "human", r["updated_at"] or stamp),
                    )
                    undo_history_id = snap_cur.lastrowid
            p.conn.execute("DELETE FROM dismissed_flags WHERE unit_id=? AND target_hash != ?", (uid, th))
            p.conn.execute(
                "UPDATE units SET target=?, target_f=?, plural_forms=?, status=?, origin=?, flags=?, updated_at=?, attempts=0, risk=0 WHERE id=?",
                (
                    restored_target,
                    restored_f,
                    restored_plurals,
                    restored_status,
                    restored_origin,
                    json.dumps(issues, ensure_ascii=False) if issues else None,
                    stamp,
                    uid,
                ),
            )
            cur = p.conn.execute(
                "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at) VALUES (?,?,?,?,?,?,?)",
                (uid, restored_target, restored_f, restored_plurals, restored_status, restored_origin, stamp),
            )
            if revert_batch and hist["batch_id"]:
                twin_hist_rows = p.conn.execute(
                    "SELECT id, unit_id, target, target_f, plural_forms, status, origin FROM history "
                    "WHERE batch_id=? AND unit_id != ? ORDER BY id ASC",
                    (hist["batch_id"], uid),
                ).fetchall()
                undo_batch_id = secrets.token_hex(8) if undo_history_id is not None else None
                seen_twins: set[int] = set()
                for th in twin_hist_rows:
                    tid = th["unit_id"]
                    if tid in seen_twins:
                        continue
                    seen_twins.add(tid)
                    twin = p.conn.execute("SELECT * FROM units WHERE id=?", (tid,)).fetchone()
                    if twin is None:
                        continue
                    if twin["task_id"]:
                        skipped_locked_twins += 1
                        continue
                    t_target = th["target"]
                    t_target_f = th["target_f"] or None
                    t_plurals = th["plural_forms"] or None
                    t_status = th["status"] or ("new" if not t_target else "translated")
                    t_origin = th["origin"]
                    t_issues = _validate(p, twin["source"], t_target, twin["kind"], uid=twin["uid"]) if t_target else []
                    if undo_batch_id is not None:
                        p.conn.execute(
                            "INSERT INTO history(unit_id, target, target_f, plural_forms, status, origin, at, batch_id) VALUES (?,?,?,?,?,?,?,?)",
                            (tid, twin["target"], twin["target_f"], twin["plural_forms"], twin["status"], twin["origin"], twin["updated_at"] or stamp, undo_batch_id),
                        )
                    p.conn.execute(
                        "UPDATE units SET target=?, target_f=?, plural_forms=?, status=?, origin=?, flags=?, updated_at=?, attempts=0, risk=0 WHERE id=?",
                        (
                            t_target,
                            t_target_f,
                            t_plurals,
                            t_status,
                            t_origin,
                            json.dumps(t_issues, ensure_ascii=False) if t_issues else None,
                            stamp,
                            tid,
                        ),
                    )
                    reverted_twins += 1
                if reverted_twins > 0 and undo_history_id is not None and undo_batch_id is not None:
                    p.conn.execute(
                        "UPDATE history SET batch_id=? WHERE id=?",
                        (undo_batch_id, undo_history_id),
                    )
        return {
            "ok": True,
            "target": restored_str,
            "target_f": restored_f,
            "plural_forms": plurals.parse(restored_plurals) or None,
            "status": restored_status,
            "issues": issues,
            "history_id": cur.lastrowid,
            "undo_history_id": undo_history_id,
            "reverted_twins": reverted_twins,
            "skipped_locked_twins": skipped_locked_twins,
        }


BULK_REGEX_MAX_LEN = 500
BULK_REGEX_ROW_TIMEOUT = 0.1
BULK_REPLACE_DEADLINE = 5.0
BULK_REPLACE_MAX_ROWS = 50_000


def _parse_int_id_list(raw, field_name: str) -> list[int]:
    """Validate that ``raw`` is a list of non-boolean integers."""
    if not isinstance(raw, list):
        raise HTTPException(400, f"{field_name} must be a list of integers")
    out: list[int] = []
    for item in raw:
        if not isinstance(item, int) or isinstance(item, bool):
            raise HTTPException(400, f"{field_name} must contain only integers")
        out.append(item)
    return out


def _parse_bulk_filter(flt) -> dict:
    """Validate and normalize a bulk ``filter`` object before passing it to ``_units_query``."""
    if not isinstance(flt, dict):
        raise HTTPException(400, "filter must be an object")
    parsed: dict = {}
    for key in ("status", "kind", "q", "field", "code", "sort", "label"):
        val = flt.get(key)
        if val is not None and not isinstance(val, str):
            raise HTTPException(400, f"filter.{key} must be a string")
        parsed[key] = val or ("both" if key == "field" else "")
    raw_flagged = flt.get("flagged", False)
    if raw_flagged is None:
        parsed["flagged"] = False
    elif isinstance(raw_flagged, bool):
        parsed["flagged"] = raw_flagged
    elif isinstance(raw_flagged, str):
        parsed["flagged"] = raw_flagged.lower() in ("1", "true", "yes")
    else:
        raise HTTPException(400, "filter.flagged must be a boolean or string")
    return parsed


BULK_PAGE_SIZE = 2000
BULK_WRITE_CHUNK = 500
_BULK_COLUMNS = {
    "approve": ("id", "task_id", "target", "source", "source_hash", "origin", "source_plural", "flags"),
    "reset": ("id", "task_id", "target"),
    "skip": ("id", "task_id"),
    "unskip": ("id", "task_id"),
    "replace": ("id", "uid", "kind", "source", "source_plural", "target", "target_f", "plural_forms", "task_id"),
    "dismiss_warnings": ("id", "task_id", "target", "target_f", "plural_forms", "flags"),
    "restore_warnings": ("id", "task_id", "uid", "kind", "source", "source_plural", "target", "target_f", "plural_forms", "flags"),
    "pretranslate": ("id", "task_id", "uid", "kind", "status", "source", "source_hash", "target"),
}

_T = TypeVar("_T")


def _iter_chunks(items: Sequence[_T], size: int = BULK_WRITE_CHUNK) -> Iterator[Sequence[_T]]:
    """Yield slices of ``items`` of at most ``size`` elements (safe for SQLite IN clauses)."""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _too_many_to_replace() -> HTTPException:
    return HTTPException(400, f"bulk replace exceeds maximum of {BULK_REPLACE_MAX_ROWS} rows; narrow your filter")


def _select_bulk_units(
    p: Project,
    body: dict,
    *,
    action: str = "replace",
    dry_run: bool = False,
) -> Iterator[list[sqlite3.Row]]:
    """Stream units targeted by explicit ``ids`` or a ``filter`` object matching GET /units."""
    ids = body.get("ids")
    flt = body.get("filter")
    cols = _BULK_COLUMNS.get(action, _BULK_COLUMNS["replace"])

    if ids is not None:
        clean_ids = list(dict.fromkeys(_parse_int_id_list(ids, "ids")))
        if not clean_ids:
            return iter(())
        if action == "replace" and len(clean_ids) > BULK_REPLACE_MAX_ROWS:
            unlocked = 0
            for chunk in _iter_chunks(clean_ids, BULK_WRITE_CHUNK):
                unlocked += p.conn.execute(
                    "SELECT count(*) FROM units WHERE status != 'obsolete' AND task_id IS NULL "
                    f"AND id IN ({','.join('?' * len(chunk))})", chunk).fetchone()[0]
            if unlocked > BULK_REPLACE_MAX_ROWS:
                raise _too_many_to_replace()
        select_cols = ", ".join(cols)

        def _iter_ids() -> Iterator[list[sqlite3.Row]]:
            for chunk in _iter_chunks(clean_ids, BULK_WRITE_CHUNK):
                page = p.conn.execute(
                    f"SELECT {select_cols} FROM units "
                    f"WHERE status != 'obsolete' AND id IN ({','.join('?' * len(chunk))}) ORDER BY id",
                    chunk,
                ).fetchall()
                if page:
                    yield page

        return _iter_ids()
    if flt is not None:
        pf = _parse_bulk_filter(flt)
        flagged = pf["flagged"]
        has_note = _as_bool(flt.get("has_note", False))
        include_obsolete = _as_bool(flt.get("include_obsolete", False))
        sort = pf["sort"]
        if sort and sort not in _VALID_UNIT_SORTS:
            raise HTTPException(400, "invalid sort")
        norm_sort = "" if sort == "default" else sort
        from_sql, where, params = _units_query(
            status=pf["status"],
            kind=pf["kind"],
            q=pf["q"],
            field=pf["field"],
            flagged=flagged,
            ignored=_as_bool(flt.get("ignored", False)),
            code=pf["code"],
            sort=norm_sort,
            grp=flt.get("grp") or "",
            speaker=flt.get("speaker") or "",
            origin=flt.get("origin") or "",
            label=pf["label"],
            has_note=has_note,
            include_obsolete=include_obsolete,
        )
        if action == "replace" and p.conn.execute(
            f"SELECT 1 FROM {from_sql} WHERE {' AND '.join(where) or '1=1'} AND u.task_id IS NULL LIMIT 1 OFFSET ?",
            (*params, BULK_REPLACE_MAX_ROWS),
        ).fetchone() is not None:
            raise _too_many_to_replace()
        # Writes page by id, so that changing status, risk or date never skips or repeats a row; a preview
        # keeps the order of the list.
        keyset_sort = norm_sort if dry_run else ""
        select_list = list(cols)
        if keyset_sort == "risk":
            if "risk" not in select_list:
                select_list.append("risk")
            order_sql = "u.risk DESC, u.id ASC"
        elif keyset_sort == "updated_desc":
            if "updated_at" not in select_list:
                select_list.append("updated_at")
            order_sql = "coalesce(u.updated_at, '') DESC, u.id ASC"
        elif keyset_sort == "updated_asc":
            if "updated_at" not in select_list:
                select_list.append("updated_at")
            order_sql = "(u.updated_at IS NULL OR u.updated_at = '') ASC, coalesce(u.updated_at, '') ASC, u.id ASC"
        elif keyset_sort == "grp_ord":
            for extra in ("grp", "ord"):
                if extra not in select_list:
                    select_list.append(extra)
            order_sql = (
                "(u.grp IS NULL OR u.grp = '') ASC, coalesce(u.grp, '') ASC, "
                "(u.ord IS NULL) ASC, coalesce(u.ord, 0) ASC, u.id ASC"
            )
        else:
            order_sql = "u.id ASC"
        select_cols = ", ".join(f"u.{c}" for c in select_list)

        def _iter_filter() -> Iterator[list[sqlite3.Row]]:
            page_size = BULK_PAGE_SIZE
            last_key = None
            while True:
                page_where = list(where)
                page_params = list(params)
                if last_key is not None:
                    if keyset_sort == "risk":
                        c_risk, c_id = last_key
                        page_where.append("(u.risk < ? OR (u.risk = ? AND u.id > ?))")
                        page_params += [c_risk, c_risk, c_id]
                    elif keyset_sort == "updated_desc":
                        c_upd, c_id = last_key
                        page_where.append("(coalesce(u.updated_at, '') < ? OR (coalesce(u.updated_at, '') = ? AND u.id > ?))")
                        page_params += [c_upd, c_upd, c_id]
                    elif keyset_sort == "updated_asc":
                        c_null, c_upd, c_id = last_key
                        page_where.append("((u.updated_at IS NULL OR u.updated_at = ''), coalesce(u.updated_at, ''), u.id) > (?, ?, ?)")
                        page_params += [c_null, c_upd, c_id]
                    elif keyset_sort == "grp_ord":
                        c_gnull, c_grp, c_onull, c_ord, c_id = last_key
                        page_where.append(
                            "((u.grp IS NULL OR u.grp = ''), coalesce(u.grp, ''), (u.ord IS NULL), coalesce(u.ord, 0), u.id) > (?, ?, ?, ?, ?)"
                        )
                        page_params += [c_gnull, c_grp, c_onull, c_ord, c_id]
                    else:
                        page_where.append("u.id > ?")
                        page_params.append(last_key)
                sql_where = " AND ".join(page_where) or "1=1"
                page = p.conn.execute(
                    f"SELECT {select_cols} FROM {from_sql} WHERE {sql_where} ORDER BY {order_sql} LIMIT ?",
                    (*page_params, page_size),
                ).fetchall()
                if not page:
                    break
                yield page
                if len(page) < page_size:
                    break
                last = page[-1]
                if keyset_sort == "risk":
                    last_key = (last["risk"], last["id"])
                elif keyset_sort == "updated_desc":
                    last_key = (last["updated_at"] or "", last["id"])
                elif keyset_sort == "updated_asc":
                    last_key = (1 if not last["updated_at"] else 0, last["updated_at"] or "", last["id"])
                elif keyset_sort == "grp_ord":
                    last_key = (
                        1 if not last["grp"] else 0,
                        last["grp"] or "",
                        1 if last["ord"] is None else 0,
                        last["ord"] if last["ord"] is not None else 0,
                        last["id"],
                    )
                else:
                    last_key = last["id"]

        return _iter_filter()
    raise HTTPException(400, "either ids or filter is required")


def _commit_replace_chunk(
    conn: sqlite3.Connection,
    chunk: list[tuple[int, str, list[dict]]],
    stamp: str,
    new_plurals: dict[int, str] | None = None,
) -> tuple[int, int]:
    """Commit one chunk of bulk replace updates, dismissed_flags cleanup, and history rows atomically.

    Returns ``(updated, skipped_locked)`` based on actual SQLite lock state inside the transaction so
    concurrent task claims that set ``task_id`` between chunks never modify locked units or write
    orphan history rows.
    """
    if not chunk:
        return 0, 0
    with db.Tx(conn):
        chunk_ids = [uid for uid, _t, _issues in chunk]
        placeholders = ",".join("?" * len(chunk_ids))
        unlocked_rows = conn.execute(
            f"SELECT id, target_f, plural_forms FROM units WHERE task_id IS NULL AND id IN ({placeholders})",
            chunk_ids,
        ).fetchall()
        unlocked_ids = {row[0] for row in unlocked_rows}
        existing_tf = {row[0]: row[1] for row in unlocked_rows}
        existing_pf = {row[0]: row[2] for row in unlocked_rows}
        active_chunk = [(uid, new_t, issues) for uid, new_t, issues in chunk if uid in unlocked_ids]
        skipped_locked = len(chunk) - len(active_chunk)
        if not active_chunk:
            return 0, skipped_locked

        forms = {uid: (new_plurals or {}).get(uid) for uid, _t, _issues in active_chunk}
        effective_pf = {uid: (forms[uid] if forms[uid] is not None else existing_pf.get(uid)) for uid, _t, _issues in active_chunk}
        conn.executemany(
            "DELETE FROM dismissed_flags WHERE unit_id=? AND target_hash != ?",
            [(uid, db.target_hash(new_t, effective_pf[uid], existing_tf.get(uid))) for uid, new_t, _issues in active_chunk],
        )
        active_ids = [uid for uid, _t, _issues in active_chunk]
        active_ph = ",".join("?" * len(active_ids))
        units_with_dismissals = {
            row[0] for row in conn.execute(
                f"SELECT DISTINCT unit_id FROM dismissed_flags WHERE unit_id IN ({active_ph})",
                active_ids,
            )
        }

        update_params: list[tuple[str, str | None, str, int]] = []
        for uid, new_t, issues in active_chunk:
            if uid in units_with_dismissals:
                active_issues, _ = _partition_unit_issues(
                    conn, uid, new_t, issues,
                    plural_forms=effective_pf[uid], target_f=existing_tf.get(uid),
                )
            else:
                active_issues = issues
            flags_json = json.dumps(active_issues, ensure_ascii=False) if active_issues else None
            update_params.append((new_t, flags_json, stamp, uid))

        cur = conn.executemany(
            "UPDATE units SET target=?, origin='human', flags=?, risk=0, updated_at=? "
            "WHERE id=? AND task_id IS NULL",
            update_params,
        )
        conn.executemany("UPDATE units SET plural_forms=? WHERE id=?", [(f, uid) for uid, f in forms.items() if f])
        conn.executemany(
            "INSERT INTO history(unit_id, target, plural_forms, origin, at) VALUES (?,?,?,?,?)",
            [(uid, new_t, forms[uid], "human", stamp) for uid, new_t, _issues in active_chunk],
        )
        updated = cur.rowcount
    return updated, skipped_locked


def _make_replacer(find: str, replace: str, *, case_sensitive: bool = True, regex: bool = False,
                   row_timeout: float = BULK_REGEX_ROW_TIMEOUT):
    if not find:
        raise HTTPException(400, "find text is empty")
    if regex:
        if len(find) > BULK_REGEX_MAX_LEN:
            raise HTTPException(
                400, f"regular expression exceeds maximum length of {BULK_REGEX_MAX_LEN} characters"
            )
        flags = _regex.VERSION0 | (0 if case_sensitive else _regex.IGNORECASE)
        try:
            pat = _regex.compile(find, flags)
        except _regex.error as e:
            raise HTTPException(400, f"invalid regular expression: {e}") from e
        return lambda text: pat.sub(replace, text, timeout=row_timeout)
    if case_sensitive:
        return lambda text: text.replace(find, replace)
    pat = _regex.compile(_regex.escape(find), _regex.VERSION0 | _regex.IGNORECASE)
    return lambda text: pat.sub(lambda _: replace, text, timeout=row_timeout)


@app.post("/api/p/{slug}/units/bulk")
def units_bulk(slug: str, body: schemas.UnitsBulkRequest):
    action = body.action
    selector = {
        "ids": body.ids,
        "filter": body.filter.model_dump() if body.filter is not None else None,
    }

    with opened(slug) as p:
        # One read page at a time, writes in small transactions: a run over a large game neither holds all
        # rows in memory nor blocks the translation lanes.
        dry_run = body.dry_run if action in ("replace", "pretranslate") else False
        stamp = db.now()
        write_chunk = BULK_WRITE_CHUNK

        if action == "replace":
            exclude_ids = set(body.exclude_ids or ())
            replacer = _make_replacer(
                body.find or "",
                body.replace or "",
                case_sensitive=body.case_sensitive,
                regex=body.regex,
                row_timeout=BULK_REGEX_ROW_TIMEOUT,
            )
            force = body.force
            skip_errors = body.skip_errors

            pages = _select_bulk_units(p, selector, action="replace", dry_run=dry_run)
            vocab = p.vocab()
            matcher, keep = glossary.matcher_bundle(p.conn, vocab, project=p)
            val_ctx = markup.context(p.adapter, p.lang, allow_latin=keep, vocab=vocab, source_lang=p.source_lang)
            stored_as = getattr(p.adapter, "stored_as", None)

            deadline = time.monotonic() + BULK_REPLACE_DEADLINE
            unlocked_seen = 0
            skipped_locked = 0
            matched = 0
            error_count = 0
            warning_count = 0
            skipped_errors = 0
            updated = 0
            preview_limit = 200
            preview: list[dict] = []
            errors_sample: list[dict] = []
            atomic_gate = not dry_run and not force and not skip_errors
            pending_commits: list[tuple[int, str, list[dict]]] = []
            new_plurals: dict[int, str] = {}      # all plural forms of the strings that have them

            for page in pages:
                page_candidates: list[tuple[sqlite3.Row, str, str, list[dict]]] = []
                stored_texts: dict[str, str | dict[str, str]] = {}
                for r in page:
                    if r["task_id"] is not None:
                        skipped_locked += 1
                        continue
                    unlocked_seen += 1
                    if unlocked_seen > BULK_REPLACE_MAX_ROWS:
                        raise _too_many_to_replace()
                    if r["id"] in exclude_ids:
                        continue
                    old_target = r["target"]
                    if not old_target:
                        continue
                    if time.monotonic() > deadline:
                        raise HTTPException(408, "bulk replace timed out; narrow your selection or simplify the pattern")
                    old_forms = plurals.parse(r["plural_forms"]) if r["source_plural"] else {}
                    try:
                        replaced = replacer(old_target)
                        new_forms = {c: _trim_breaks(replacer(t), r["source"]) for c, t in old_forms.items()}
                    except TimeoutError as e:
                        raise HTTPException(408, "regular expression timed out; simplify the pattern") from e
                    except (_regex.error, re.error, IndexError) as e:
                        raise HTTPException(400, f"invalid replacement template: {e}") from e
                    new_target = (langs.primary_plural_text(new_forms, p.lang.plural_categories) if new_forms
                                  else _trim_breaks(replaced, r["source"]))
                    if new_target == old_target and new_forms == old_forms:
                        continue

                    if new_forms:
                        new_plurals[r["id"]] = plurals.dump(new_forms)
                    issues = _validate_unit_text(
                        p,
                        r,
                        new_target,
                        new_forms or None,
                        target_f=r["target_f"],
                        val_ctx=val_ctx,
                        matcher=matcher,
                        check_stored=False,
                    )
                    page_candidates.append((r, old_target, new_target, issues))
                    if stored_as is not None and r["uid"] and new_target.strip() and new_target.strip() != r["source"].strip():
                        stored_texts[r["uid"]] = plurals.complete(new_forms, p.lang) if new_forms else new_target

                if stored_texts and stored_as is not None:
                    differ = stored_as(stored_texts)
                    if differ:
                        for r, _old_t, _new_t, issues in page_candidates:
                            uid = r["uid"]
                            if uid in stored_texts and uid in differ:
                                issues.append(markup.format_issue(differ[uid]))

                page_commits: list[tuple[int, str, list[dict]]] = []
                for r, old_t, new_t, issues in page_candidates:
                    has_err = markup.has_errors(issues)
                    matched += 1
                    if has_err:
                        error_count += 1
                    elif issues:
                        warning_count += 1

                    if dry_run:
                        if len(preview) < preview_limit:
                            preview.append({
                                "id": r["id"],
                                "uid": r["uid"],
                                "source": r["source"],
                                "before": plurals.target_line(r, p.lang),
                                "after": plurals.join(plurals.parse(new_plurals.get(r["id"])), p.lang) or new_t,
                                "issues": issues,
                                "has_error": has_err,
                            })
                    elif atomic_gate:
                        if has_err:
                            pending_commits.clear()
                            if len(errors_sample) < 50:
                                errors_sample.append({"id": r["id"], "uid": r["uid"], "issues": issues})
                        elif error_count == 0:
                            pending_commits.append((r["id"], new_t, issues))
                    else:
                        if has_err and skip_errors and not force:
                            skipped_errors += 1
                            continue
                        page_commits.append((r["id"], new_t, issues))

                if not dry_run and not atomic_gate and page_commits:
                    for i in range(0, len(page_commits), write_chunk):
                        u_cnt, l_cnt = _commit_replace_chunk(p.conn, page_commits[i:i + write_chunk], stamp, new_plurals)
                        updated += u_cnt
                        skipped_locked += l_cnt

            if dry_run:
                return {
                    "ok": True,
                    "action": "replace",
                    "dry_run": True,
                    "matched": matched,
                    "skipped_locked": skipped_locked,
                    "error_count": error_count,
                    "warning_count": warning_count,
                    "preview_truncated": matched > preview_limit,
                    "rows": preview,
                }

            if atomic_gate:
                if error_count > 0:
                    return {
                        "ok": False,
                        "action": "replace",
                        "updated": 0,
                        "skipped_locked": skipped_locked,
                        "error_count": error_count,
                        "errors": errors_sample,
                    }
                for i in range(0, len(pending_commits), write_chunk):
                    u_cnt, l_cnt = _commit_replace_chunk(p.conn, pending_commits[i:i + write_chunk], stamp, new_plurals)
                    updated += u_cnt
                    skipped_locked += l_cnt

            return {
                "ok": True,
                "action": "replace",
                "updated": updated,
                "skipped_locked": skipped_locked,
                "skipped_errors": skipped_errors,
                "error_count": error_count,
            }

        pages = _select_bulk_units(p, selector, action=action, dry_run=dry_run)

        if action in ("add_labels", "remove_labels"):
            norm_labels = _parse_labels_payload(body.model_dump(include=body.model_fields_set & {"label", "labels"}))
            matched = 0
            updated = 0
            total_ops = 0
            for page in pages:
                page_ids = [r["id"] for r in page]
                matched += len(page_ids)
                for i in range(0, len(page_ids), write_chunk):
                    chunk_ids = page_ids[i:i + write_chunk]
                    with db.Tx(p.conn):
                        if action == "add_labels":
                            u_cnt, op_cnt = db.add_unit_labels(p.conn, chunk_ids, norm_labels, stamp=stamp)
                        else:
                            u_cnt, op_cnt = db.remove_unit_labels(p.conn, chunk_ids, norm_labels)
                    updated += u_cnt
                    total_ops += op_cnt
            return {
                "ok": True,
                "action": action,
                "labels": norm_labels,
                "matched": matched,
                "updated": updated,
                ("added" if action == "add_labels" else "removed"): total_ops,
                "skipped_locked": 0,
            }

        if action == "pretranslate":
            return tm.pretranslate_units(
                p,
                pages,
                conflict_mode=body.conflict_mode or "fill_empty",
                dry_run=dry_run,
                exclude_ids=set(body.exclude_ids or ()),
            )

        if action == "dismiss_warnings":
            raw_code = (body.code or "").strip()
            raw_codes = body.codes
            target_codes: set[str] | None = None
            if raw_codes is not None:
                target_codes = {str(c).strip() for c in raw_codes if str(c).strip()}
            elif raw_code and raw_code != "all":
                target_codes = {raw_code}
            if target_codes is not None:
                if not target_codes:
                    raise HTTPException(400, "no warning codes specified")
                for c in target_codes:
                    if c not in qa.CODES:
                        raise HTTPException(400, f"unknown warning code '{c}'")
                    if c in qa.ERROR_CODES:
                        raise HTTPException(400, f"cannot dismiss error-level issue '{c}'")
            updated_total = 0
            dismissed_total = 0
            skipped_locked = 0
            for page in pages:
                page_ops: list[tuple[int, str, set[str], str | None]] = []
                for r in page:
                    if r["task_id"] is not None:
                        skipped_locked += 1
                        continue
                    tgt = r["target"] or ""
                    if not tgt.strip():
                        continue
                    stored_flags = risk._parse_flags(r["flags"]) or []
                    if not stored_flags:
                        continue
                    error_codes_here = {
                        i.get("code") for i in stored_flags if isinstance(i, dict) and i.get("level") == markup.ERROR
                    }
                    warn_codes_here = {
                        i.get("code") for i in stored_flags
                        if isinstance(i, dict)
                        and i.get("level") == markup.WARNING
                        and i.get("code")
                        and i.get("code") not in qa.ERROR_CODES
                        and i.get("code") not in error_codes_here
                    }
                    to_dismiss = (
                        warn_codes_here & target_codes if target_codes is not None else warn_codes_here
                    )
                    if not to_dismiss:
                        continue
                    th = db.target_hash(tgt, r["plural_forms"], r["target_f"])
                    remaining = [
                        i for i in stored_flags
                        if not (isinstance(i, dict) and i.get("level") == markup.WARNING and i.get("code") in to_dismiss)
                    ]
                    page_ops.append((r["id"], th, to_dismiss, qa._dump_flags(remaining)))

                for i in range(0, len(page_ops), write_chunk):
                    chunk = page_ops[i:i + write_chunk]
                    chunk_ids = [uid for uid, _th, _codes, _rem in chunk]
                    placeholders = ",".join("?" * len(chunk_ids))
                    with db.Tx(p.conn):
                        unlocked_ids = {
                            row[0] for row in p.conn.execute(
                                f"SELECT id FROM units WHERE task_id IS NULL AND id IN ({placeholders})",
                                chunk_ids,
                            )
                        }
                        active_ops = [op for op in chunk if op[0] in unlocked_ids]
                        skipped_locked += len(chunk) - len(active_ops)
                        if not active_ops:
                            continue
                        dismiss_params = [
                            (uid, c, th, stamp)
                            for uid, th, codes, _rem in active_ops
                            for c in codes
                        ]
                        p.conn.executemany(
                            "INSERT OR IGNORE INTO dismissed_flags(unit_id, code, target_hash, created_at) VALUES (?,?,?,?)",
                            dismiss_params,
                        )
                        p.conn.executemany(
                            "UPDATE units SET flags=? WHERE id=? AND task_id IS NULL",
                            [(rem, uid) for uid, _th, _codes, rem in active_ops],
                        )
                        chunk_updated_ids = [uid for uid, _th, _codes, _rem in active_ops]
                        risk.rescore(p.conn, chunk_updated_ids, expansion=p.lang.expansion)
                        updated_total += len(chunk_updated_ids)
                        dismissed_total += len(dismiss_params)
            return {
                "ok": True,
                "action": "dismiss_warnings",
                "updated": updated_total,
                "dismissed": dismissed_total,
                "skipped_locked": skipped_locked,
            }

        if action == "restore_warnings":
            raw_code = (body.code or "").strip()
            raw_codes = body.codes
            target_codes_r: list[str] | None = None
            if raw_codes is not None:
                target_codes_r = [str(c).strip() for c in raw_codes if str(c).strip()]
            elif raw_code and raw_code != "all":
                target_codes_r = [raw_code]
            vocab = p.vocab()
            matcher, keep = glossary.matcher_bundle(p.conn, vocab, project=p)
            val_ctx = markup.context(p.adapter, p.lang, allow_latin=keep, vocab=vocab, source_lang=p.source_lang)
            stored_as = getattr(p.adapter, "stored_as", None)
            updated_total_r = 0
            restored_total = 0
            skipped_locked = 0
            code_ph = ",".join("?" * len(target_codes_r)) if target_codes_r else ""

            for page in pages:
                unlocked_page: list[sqlite3.Row] = []
                for r in page:
                    if r["task_id"] is not None:
                        skipped_locked += 1
                    else:
                        unlocked_page.append(r)
                if not unlocked_page:
                    continue

                has_dismissed: set[int] = set()
                unlocked_ids = [r["id"] for r in unlocked_page]
                for i in range(0, len(unlocked_ids), write_chunk):
                    id_chunk = unlocked_ids[i:i + write_chunk]
                    placeholders = ",".join("?" * len(id_chunk))
                    if target_codes_r:
                        q_rows = p.conn.execute(
                            f"SELECT DISTINCT unit_id FROM dismissed_flags "
                            f"WHERE unit_id IN ({placeholders}) AND code IN ({code_ph})",
                            (*id_chunk, *target_codes_r),
                        ).fetchall()
                    else:
                        q_rows = p.conn.execute(
                            f"SELECT DISTINCT unit_id FROM dismissed_flags WHERE unit_id IN ({placeholders})",
                            id_chunk,
                        ).fetchall()
                    has_dismissed.update(row[0] for row in q_rows)

                if not has_dismissed:
                    continue

                page_candidates: list[tuple[sqlite3.Row, list[dict]]] = []
                stored_texts: dict[str, str | dict[str, str]] = {}
                for r in unlocked_page:
                    if r["id"] not in has_dismissed:
                        continue
                    raw_issues = (
                        _unit_raw_issues(p, r, matcher=matcher, val_ctx=val_ctx, check_stored=False)
                        if r["target"]
                        else []
                    )
                    page_candidates.append((r, raw_issues))
                    if stored_as is not None and r["uid"]:
                        payload = qa.stored_payload(r, p.lang)
                        if payload is not None:
                            stored_texts[r["uid"]] = payload

                if stored_texts and stored_as is not None:
                    differ = stored_as(stored_texts)
                    if differ:
                        for r, raw_issues in page_candidates:
                            uid = r["uid"]
                            if uid in stored_texts and uid in differ:
                                raw_issues.append(markup.format_issue(differ[uid]))

                for i in range(0, len(page_candidates), write_chunk):
                    chunk = page_candidates[i:i + write_chunk]
                    chunk_ids = [r["id"] for r, _issues in chunk]
                    placeholders = ",".join("?" * len(chunk_ids))
                    with db.Tx(p.conn):
                        still_unlocked = {
                            row[0] for row in p.conn.execute(
                                f"SELECT id FROM units WHERE task_id IS NULL AND id IN ({placeholders})",
                                chunk_ids,
                            )
                        }
                        active_chunk = [(r, raw_issues) for r, raw_issues in chunk if r["id"] in still_unlocked]
                        skipped_locked += len(chunk) - len(active_chunk)
                        if not active_chunk:
                            continue
                        chunk_updated_ids: list[int] = []
                        for r, raw_issues in active_chunk:
                            if target_codes_r:
                                cur = p.conn.execute(
                                    f"DELETE FROM dismissed_flags WHERE unit_id=? AND code IN ({code_ph})",
                                    (r["id"], *target_codes_r),
                                )
                            else:
                                cur = p.conn.execute(
                                    "DELETE FROM dismissed_flags WHERE unit_id=?",
                                    (r["id"],),
                                )
                            if cur.rowcount <= 0:
                                continue
                            restored_total += cur.rowcount
                            active_issues, _ = _partition_unit_issues(
                                p.conn, r["id"], r["target"], raw_issues,
                                plural_forms=r["plural_forms"], target_f=r["target_f"],
                            )
                            p.conn.execute(
                                "UPDATE units SET flags=? WHERE id=? AND task_id IS NULL",
                                (qa._dump_flags(active_issues), r["id"]),
                            )
                            chunk_updated_ids.append(r["id"])
                        if chunk_updated_ids:
                            risk.rescore(p.conn, chunk_updated_ids, expansion=p.lang.expansion)
                            updated_total_r += len(chunk_updated_ids)
            return {
                "ok": True,
                "action": "restore_warnings",
                "updated": updated_total_r,
                "restored": restored_total,
                "skipped_locked": skipped_locked,
            }

        # Status actions: approve, reset, skip, unskip
        skipped_locked = 0
        skipped_untranslated = 0
        updated = 0
        share_tm = bool(p.settings.get("share_tm", True)) if action == "approve" else False
        tm_sync_failed_chunks = 0
        tm_sync_first_exc: Exception | None = None
        for page in pages:
            unlocked = []
            for r in page:
                if r["task_id"] is not None:
                    skipped_locked += 1
                else:
                    unlocked.append(r)
            if not unlocked:
                continue

            if action == "approve":
                eligible = [r for r in unlocked if r["target"] and r["target"].strip()]
                skipped_untranslated += len(unlocked) - len(eligible)
                for i in range(0, len(eligible), write_chunk):
                    chunk = eligible[i:i + write_chunk]
                    with db.Tx(p.conn):
                        cur = p.conn.executemany(
                            "UPDATE units SET status='reviewed', risk=0, previous_source=NULL, source_changed_at=NULL, "
                            "updated_at=? WHERE id=? AND task_id IS NULL",
                            [(stamp, r["id"]) for r in chunk],
                        )
                        chunk_updated = cur.rowcount
                        updated += chunk_updated
                        skipped_locked += len(chunk) - chunk_updated
                        if share_tm and chunk_updated > 0:
                            if chunk_updated == len(chunk):
                                synced_chunk = chunk
                            else:
                                chunk_ids = [r["id"] for r in chunk]
                                unlocked_ids = {
                                    row[0] for row in p.conn.execute(
                                        f"SELECT id FROM units WHERE task_id IS NULL AND id IN ({','.join('?' * len(chunk_ids))})",
                                        chunk_ids,
                                    )
                                }
                                synced_chunk = [r for r in chunk if r["id"] in unlocked_ids]
                        else:
                            synced_chunk = []
                    synced_chunk = [r for r in synced_chunk if not r["source_plural"]]    # the TM holds one text per string
                    if synced_chunk:
                        try:
                            tm.sync_units(
                                p,
                                [
                                    {
                                        "source": r["source"],
                                        "source_hash": r["source_hash"],
                                        "target": r["target"],
                                        "status": "reviewed",
                                        "origin": r["origin"] or "human",
                                        "flags": r["flags"],
                                        "updated_at": stamp,
                                    }
                                    for r in synced_chunk
                                ],
                            )
                        except Exception as exc:
                            tm_sync_failed_chunks += 1
                            if tm_sync_first_exc is None:
                                tm_sync_first_exc = exc
            elif action == "reset":
                for i in range(0, len(unlocked), write_chunk):
                    chunk = unlocked[i:i + write_chunk]
                    hist_params = [(stamp, r["id"]) for r in chunk if r["target"]]
                    with db.Tx(p.conn):
                        if hist_params:
                            p.conn.executemany(
                                "INSERT INTO history(unit_id, target, plural_forms, origin, at) "
                                "SELECT id, target, plural_forms, origin, ? FROM units "
                                "WHERE id=? AND task_id IS NULL AND target IS NOT NULL AND target != ''",
                                hist_params,
                            )
                        cur = p.conn.executemany(
                            "UPDATE units SET status='new', target=NULL, target_f=NULL, origin=NULL, flags=NULL, "
                            "attempts=0, risk=0, updated_at=? WHERE id=? AND task_id IS NULL",
                            [(stamp, r["id"]) for r in chunk],
                        )
                        updated += cur.rowcount
                        skipped_locked += len(chunk) - cur.rowcount
            elif action in ("skip", "unskip"):
                new_status = "skip" if action == "skip" else "new"
                for i in range(0, len(unlocked), write_chunk):
                    chunk = unlocked[i:i + write_chunk]
                    with db.Tx(p.conn):
                        cur = p.conn.executemany(
                            "UPDATE units SET status=?, flags=NULL, risk=0, updated_at=? WHERE id=? AND task_id IS NULL",
                            [(new_status, stamp, r["id"]) for r in chunk],
                        )
                        updated += cur.rowcount
                        skipped_locked += len(chunk) - cur.rowcount

        res = {"ok": True, "action": action, "updated": updated, "skipped_locked": skipped_locked}
        if action == "approve":
            res["skipped_untranslated"] = skipped_untranslated
            if tm_sync_failed_chunks > 0 and tm_sync_first_exc is not None:
                log.warning(
                    "Shared tm sync_units failed for project '%s' (%d chunk(s)): %s",
                    slug,
                    tm_sync_failed_chunks,
                    tm_sync_first_exc,
                    exc_info=tm_sync_first_exc,
                )
                res["sync_warning"] = {
                    "target": "tm",
                    "operation": "sync_units",
                    "failed_chunks": tm_sync_failed_chunks,
                    "message": (
                        f"Shared TM sync_units failed for {tm_sync_failed_chunks} chunk(s): "
                        f"{_safe_sync_error(tm_sync_first_exc)}"
                    ),
                }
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
        ws_stats = workspace_glossary.workspace_stats(p)
        counts["workspace"] = ws_stats["total_terms"]
        stale_counts = glossary.get_stale_counts(p.conn)
        out = []
        for r in rows:
            d = dict(r)
            d["examples"] = json.loads(d["examples"] or "[]")
            d["flags"] = _parse_glossary_flags(d.get("flags"))
            d["stale_count"] = stale_counts.get(str(d["id"]), 0)
            out.append(d)
        prop_job = jobs.resume_pending_glossary_propagation(
            p.folder, slug, conn=p.conn, is_deleting=lambda: _is_deleting(slug)
        )
        return {
            "total": total,
            "rows": out,
            "counts": counts,
            "workspace": ws_stats,
            "types": glossary.TYPES,
            "genders": glossary.GENDERS,
            "next_cursor": next_cursor,
            "prev_cursor": prev_cursor,
            "has_more": has_more,
            "propagation_job": prop_job or jobs.active_job(f"glossary_propagate:{slug}"),
        }


_PROPAGATE_FIELDS = glossary.PROPAGATE_FIELDS


def _parse_glossary_flags(flags_json: str | None) -> list[dict]:
    if not flags_json:
        return []
    try:
        parsed = json.loads(flags_json)
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _strip_blocked_flag(flags_json: str | None) -> str | None:
    if not flags_json:
        return None
    try:
        parsed = json.loads(flags_json)
    except (TypeError, ValueError):
        return flags_json
    if not isinstance(parsed, list):
        return flags_json
    kept = [f for f in parsed if not (isinstance(f, dict) and f.get("code") == "blocked")]
    return json.dumps(kept, ensure_ascii=False) if kept else None


def _schedule_glossary_propagation(slug: str, terms, *, persist: bool = True) -> str | None:
    folder = resolve_project_dir(slug)
    return jobs.schedule_glossary_propagation(
        folder, slug, terms, persist=persist, is_deleting=lambda: _is_deleting(slug)
    )


def _fanout_workspace_glossary_propagation(
    source_lang: str,
    target_code: str,
    terms,
    *,
    projects_dir: Path | None = None,
    exclude_slugs: set[str] | frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Schedule coalesced glossary propagation for inheriting projects matching ``(source_lang, target_code)``."""
    clean = list(dict.fromkeys(str(t or "").strip() for t in terms if str(t or "").strip()))
    if not clean:
        return {}
    src_norm = tm.normalize_source_lang(source_lang)
    tgt_norm = tm.normalize_target_code(target_code)
    base = Path(projects_dir) if projects_dir is not None else PROJECTS_DIR
    if not base.is_dir():
        return {}
    scheduled: dict[str, str] = {}
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        slug = d.name
        if slug in exclude_slugs or _is_deleting(slug):
            continue
        cfg_path = d / "project.json"
        if not cfg_path.is_file():
            continue
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(cfg, dict):
            continue
        p_src = tm.normalize_source_lang(cfg.get("source_lang", "English"))
        p_tgt = tm.normalize_target_code(cfg.get("target_code", "el"))
        if (p_src, p_tgt) != (src_norm, tgt_norm):
            continue
        settings = cfg.get("settings")
        if isinstance(settings, dict) and not settings.get("use_workspace_glossary", True):
            continue
        job_id = _schedule_glossary_propagation(slug, clean)
        if job_id:
            scheduled[slug] = job_id
    return scheduled


@app.get("/api/p/{slug}/glossary/workspace")
def glossary_workspace_list(
    slug: str,
    q: str = "",
    type: str = "",
    origin: str = "",
    sort: str = "term",
    offset: int = 0,
    limit: int = 100,
):
    with opened(slug) as p:
        src_lang, tgt_code = tm.project_lang_pair(p)
        stats = workspace_glossary.workspace_stats(p)
        data = workspace_glossary.list_workspace_terms(
            projects_dir=p.folder.parent,
            source_lang=src_lang,
            target_code=tgt_code,
            origin_project=origin,
            ctype=type,
            q=q,
            sort=sort,
            offset=offset,
            limit=limit,
        )
        local_by_key: dict[str, dict] = {}
        for r in p.conn.execute(
            "SELECT id, term, translation, type, gender, note, sense, status, case_sensitive, keep_original, origin "
            "FROM glossary WHERE status IN ('approved', 'proposed', 'rejected')"
        ):
            local_by_key[(r["term"] or "").strip().lower()] = dict(r)

        stale_counts = glossary.get_stale_counts(p.conn)
        use_ws = bool(stats.get("use_workspace_glossary", True))
        enriched = []
        for w in data["rows"]:
            local = local_by_key.get(w["term_key"])
            if local is not None:
                own = (w["origin_project"] == p.slug and local["status"] == "approved"
                       and local["origin"] != "local_override")     # the term comes from this project
                override_state = "rejected" if local["status"] == "rejected" else "own" if own else "overridden"
            else:
                override_state = "inherited"
            stale_count = stale_counts.get(str(-int(w["id"])), 0) if use_ws else 0
            if not stale_count and local is not None and local["status"] != "rejected":
                stale_count = stale_counts.get(str(local["id"]), 0)
            enriched.append({
                **w,
                "override_state": override_state,
                "local_row": local,
                "stale_count": stale_count,
            })
        counts = {r[0]: r[1] for r in p.conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
        counts["workspace"] = stats["total_terms"]
        return {
            "total": data["total"],
            "rows": enriched,
            "counts": counts,
            "workspace": stats,
            "origins": data["origins"],
            "types": glossary.TYPES,
            "genders": glossary.GENDERS,
        }


@app.put("/api/p/{slug}/glossary/workspace/settings")
def glossary_workspace_settings(slug: str, body: schemas.GlossaryWorkspaceSettingsRequest):
    changes = {
        k: v
        for k, v in body.model_dump(exclude_unset=True).items()
        if v is not None
    }
    synced_share = 0
    with opened(slug) as p:
        prev_share = bool(p.settings.get("share_glossary", True))
        prev_use = bool(p.settings.get("use_workspace_glossary", True))
        src_lang, tgt_code = tm.project_lang_pair(p)
        projects_dir = p.folder.parent
        if changes:
            p.update_settings(changes)
        new_use = bool(p.settings.get("use_workspace_glossary", True))
        sync_warning = None
        if changes.get("share_glossary") and not prev_share:
            try:
                synced_share = workspace_glossary.sync_project(p)
            except Exception as exc:
                synced_share = 0
                sync_warning = _sync_failure("glossary", "sync_project", slug, exc)
        stats = workspace_glossary.workspace_stats(p)
        if sync_warning is not None:
            stats["sync_warning"] = sync_warning
    use_changed = new_use != prev_use
    ws_terms: list[str] = []
    if use_changed or synced_share > 0:
        by_pair = workspace_glossary.terms_by_language_pair(
            projects_dir, source_lang=src_lang, target_code=tgt_code,
        )
        ws_terms = by_pair.get((src_lang, tgt_code), [])
    job_id = _schedule_glossary_propagation(slug, ws_terms) if (use_changed and ws_terms) else None
    jobs_map = (
        _fanout_workspace_glossary_propagation(
            src_lang, tgt_code, ws_terms, projects_dir=projects_dir, exclude_slugs={slug},
        )
        if (synced_share > 0 and ws_terms)
        else {}
    )
    if job_id:
        stats["propagation_job"] = job_id
    if jobs_map:
        stats["propagation_jobs"] = jobs_map
    return stats


@app.post("/api/p/{slug}/glossary/workspace/sync")
def glossary_workspace_sync(
    slug: str,
    body: schemas.GlossaryWorkspaceSyncRequest = Body(default_factory=schemas.GlossaryWorkspaceSyncRequest),
):
    all_projects = body.all_projects
    with opened(slug) as p:
        src_lang, tgt_code = tm.project_lang_pair(p)
        projects_dir = p.folder.parent
        if all_projects:
            rebuilt = workspace_glossary.rebuild_workspace_glossary(projects_dir)
            synced = rebuilt["entries"]
            projects_synced = rebuilt["projects"]
        else:
            synced = workspace_glossary.sync_project(p, force=body.force)
            projects_synced = 1 if synced > 0 else 0
        stats = workspace_glossary.workspace_stats(p)
    jobs_map: dict[str, str] = {}
    if all_projects:
        for (pair_src, pair_tgt), pair_terms in workspace_glossary.terms_by_language_pair(projects_dir).items():
            jobs_map.update(
                _fanout_workspace_glossary_propagation(pair_src, pair_tgt, pair_terms, projects_dir=projects_dir)
            )
    elif synced > 0:
        pair_terms = workspace_glossary.terms_by_language_pair(
            projects_dir, source_lang=src_lang, target_code=tgt_code,
        ).get((src_lang, tgt_code), [])
        jobs_map.update(
            _fanout_workspace_glossary_propagation(src_lang, tgt_code, pair_terms, projects_dir=projects_dir)
        )
    return {
        "ok": True,
        "synced": synced,
        "projects_synced": projects_synced,
        **stats,
        **({"propagation_jobs": jobs_map} if jobs_map else {}),
    }


@app.post("/api/p/{slug}/glossary/workspace/override")
def glossary_workspace_override(slug: str, body: schemas.GlossaryWorkspaceOverrideRequest):
    term = body.term
    status = body.status
    translation = (body.translation or "").strip()
    ctype = (body.type or "").strip()
    gender = (body.gender or "").strip()
    note = (body.note or "").strip()
    sense = (body.sense or "").strip()
    keep_original = int(body.keep_original)
    case_sensitive = int(
        body.case_sensitive if body.case_sensitive is not None else (ctype in glossary.CASE_SENSITIVE_TYPES)
    )
    stamp = db.now()

    with opened(slug) as p:
        existing = p.conn.execute(
            "SELECT * FROM glossary WHERE lower(term)=lower(?) LIMIT 1",
            (term,),
        ).fetchone()
        with db.Tx(p.conn):
            if existing is not None:
                gid = int(existing["id"])
                p.conn.execute(
                    "UPDATE glossary SET translation=?, type=?, gender=?, note=?, sense=?, status=?, "
                    "case_sensitive=?, keep_original=?, origin='local_override', updated_at=? WHERE id=?",
                    (translation, ctype, gender, note, sense, status, case_sensitive, keep_original, stamp, gid),
                )
            else:
                cur = p.conn.execute(
                    "INSERT INTO glossary(term, translation, type, gender, note, sense, status, "
                    "case_sensitive, keep_original, origin, updated_at) VALUES (?,?,?,?,?,?,?,?,?,'local_override',?)",
                    (term, translation, ctype, gender, note, sense, status, case_sensitive, keep_original, stamp),
                )
                gid = int(cur.lastrowid)
        row = dict(p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone())
    job_id = _schedule_glossary_propagation(slug, [row["term"]])
    return {"ok": True, "row": row, **({"propagation_job": job_id} if job_id else {})}


@app.delete("/api/p/{slug}/glossary/workspace/override/{gid}")
def glossary_workspace_override_reset(slug: str, gid: int):
    with opened(slug) as p:
        row = _glossary_row(p, gid)
        with db.Tx(p.conn):
            p.conn.execute("DELETE FROM glossary WHERE id=?", (gid,))
            glossary.clear_stale_counts(p.conn, [gid])
    job_id = _schedule_glossary_propagation(slug, [row["term"]])
    return {"ok": True, "term": row["term"], **({"propagation_job": job_id} if job_id else {})}


@app.post("/api/p/{slug}/glossary")
def glossary_add(slug: str, body: schemas.GlossaryAddRequest):
    term = body.term
    ctype = body.type or ""
    translation = body.translation or ""
    status = body.status
    keep_original = int(body.keep_original)
    case_sensitive = int(
        body.case_sensitive if body.case_sensitive is not None else (ctype in glossary.CASE_SENSITIVE_TYPES)
    )
    sync_warning = None
    with opened(slug) as p:
        try:
            cur = p.conn.execute(
                "INSERT INTO glossary(term, translation, type, gender, note, sense, status, case_sensitive, keep_original, origin, "
                "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (term, translation, ctype, body.gender or "", body.note or "", body.sense or "",
                 status, case_sensitive, keep_original, "human", db.now()))
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"glossary term '{term}' already exists")
        if status == "approved" and (translation.strip() or keep_original):
            try:
                workspace_glossary.sync_term_ids(p, [int(cur.lastrowid)])
            except Exception as exc:
                sync_warning = _sync_failure("glossary", "sync_term_ids", slug, exc)
    job_id = None
    if status in glossary.USABLE and (translation.strip() or keep_original):
        job_id = _schedule_glossary_propagation(slug, [term])
    return {
        "ok": True,
        **({"propagation_job": job_id} if job_id else {}),
        **({"sync_warning": sync_warning} if sync_warning else {}),
    }


@app.put("/api/p/{slug}/glossary/{gid}")
def glossary_edit(slug: str, gid: int, body: schemas.GlossaryEditRequest):
    sets = body.model_dump(include=body.model_fields_set)
    for k in ("case_sensitive", "keep_original"):
        if k in sets:
            sets[k] = int(bool(sets[k]))
    affected: list[str] = []
    with opened(slug) as p:
        before = _glossary_row(p, gid)
        if not sets:
            return {"ok": True}
        cleared_flags = _strip_blocked_flag(before.get("flags"))
        new_origin = "local_override" if before.get("origin") == "local_override" else "human"
        try:
            p.conn.execute(
                f"UPDATE glossary SET {', '.join(k + '=?' for k in sets)}, attempts=0, flags=?, origin=?, updated_at=? WHERE id=?",
                (*sets.values(), cleared_flags, new_origin, db.now(), gid),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"glossary term '{sets.get('term', before['term'])}' already exists")
        after = dict(p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone())
        after["flags"] = _parse_glossary_flags(after.get("flags"))
        if after.get("status") == "approved" and ((after.get("translation") or "").strip() or after.get("keep_original")):
            try:
                workspace_glossary.sync_terms(p, [after])
            except Exception as exc:
                after["sync_warning"] = _sync_failure("glossary", "sync_terms", slug, exc)
        if any(before.get(k) != after.get(k) for k in _PROPAGATE_FIELDS if k in sets):
            affected = [before["term"], after["term"]]
    job_id = _schedule_glossary_propagation(slug, affected) if affected else None
    if job_id:
        after["propagation_job"] = job_id
    return after


@app.post("/api/p/{slug}/glossary/bulk")
def glossary_bulk(slug: str, body: schemas.GlossaryBulkRequest):
    ids = body.ids
    unique_ids = list(dict.fromkeys(ids))
    action = body.action
    affected: list[str] = []
    count = 0
    sync_warning = None
    with opened(slug) as p:
        if action == "delete":
            if unique_ids:
                with db.Tx(p.conn):
                    for chunk in _iter_chunks(unique_ids, BULK_WRITE_CHUNK):
                        placeholders = ",".join("?" * len(chunk))
                        affected.extend(
                            r[0] for r in p.conn.execute(
                                f"SELECT term FROM glossary WHERE id IN ({placeholders})", chunk
                            )
                        )
                        p.conn.execute(f"DELETE FROM glossary WHERE id IN ({placeholders})", chunk)
                    glossary.clear_stale_counts(p.conn, unique_ids)
                try:
                    workspace_glossary.delete_origin_terms(p, affected)
                except Exception as exc:
                    sync_warning = _sync_failure("glossary", "delete_origin_terms", slug, exc)
            count = len(ids)
        elif action in glossary.STATUSES:
            if unique_ids:
                stamp = db.now()
                with db.Tx(p.conn):
                    for chunk in _iter_chunks(unique_ids, BULK_WRITE_CHUNK):
                        rows = p.conn.execute(
                            f"SELECT id, term, status, flags FROM glossary WHERE id IN ({','.join('?' * len(chunk))})",
                            chunk,
                        ).fetchall()
                        affected.extend(r["term"] for r in rows if r["status"] != action)
                        p.conn.executemany(
                            "UPDATE glossary SET status=?, attempts=0, flags=?, updated_at=? WHERE id=?",
                            [(action, _strip_blocked_flag(r["flags"]), stamp, r["id"]) for r in rows],
                        )
                if action == "approved":
                    try:
                        workspace_glossary.sync_term_ids(p, unique_ids)
                    except Exception as exc:
                        sync_warning = _sync_failure("glossary", "sync_term_ids", slug, exc)
            count = len(ids)
        elif action == "approve_all_proposed":
            approved_ids = [r[0] for r in p.conn.execute("SELECT id FROM glossary WHERE status='proposed'")]
            affected = [r[0] for r in p.conn.execute("SELECT term FROM glossary WHERE status='proposed'")]
            with db.Tx(p.conn):
                count = p.conn.execute("UPDATE glossary SET status='approved', updated_at=? WHERE status='proposed'",
                                       (db.now(),)).rowcount
            if approved_ids:
                try:
                    workspace_glossary.sync_term_ids(p, approved_ids)
                except Exception as exc:
                    sync_warning = _sync_failure("glossary", "sync_term_ids", slug, exc)
    job_id = _schedule_glossary_propagation(slug, affected) if affected else None
    return {
        "ok": True,
        "count": count,
        **({"propagation_job": job_id} if job_id else {}),
        **({"sync_warning": sync_warning} if sync_warning else {}),
    }


@app.post("/api/p/{slug}/glossary/bootstrap")
def glossary_bootstrap(
    slug: str,
    body: schemas.GlossaryBootstrapRequest = Body(default_factory=schemas.GlossaryBootstrapRequest),
):
    _require_project_dir(slug)
    min_freq = body.min_freq
    limit = body.limit

    def work(progress):
        with opened(slug) as p:
            return glossary.bootstrap(p.conn, progress, min_freq=min_freq, limit=limit,
                                      seeds=getattr(p.adapter, "GLOSSARY_SEEDS", None))
    return {"job": jobs.start("glossary", work, project=slug)}


async def _closing(chunks: Iterator[bytes]):
    """Stream ``chunks`` and close the generator at once when the download ends or is broken off."""
    try:
        async for chunk in iterate_in_threadpool(chunks):
            yield chunk
    finally:
        chunks.close()


@app.get("/api/p/{slug}/glossary/export")
def glossary_export(slug: str, format: str = "csv", status: str = ""):
    p = proj(slug)
    try:
        chunks, filename, media_type = interchange.stream_glossary(p, fmt=format, status=status)
    except ValueError as exc:
        p.close()
        raise HTTPException(400, str(exc)) from None
    except BaseException:
        p.close()
        raise

    def _body():
        try:
            yield from chunks
        finally:
            p.close()

    return StreamingResponse(
        _closing(_body()),
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@app.post("/api/p/{slug}/glossary/import")
async def glossary_import(
    slug: str,
    file: UploadFile = File(...),
    target_status: str = Form("proposed"),
    conflict_mode: str = Form("preserve_approved"),
    dry_run: bool = Form(True),
    format: str = Form(""),
):
    data = await _read_upload_bounded(file)
    filename = file.filename or ""

    def _work():
        with opened(slug) as p:
            imported = interchange.import_glossary(
                p,
                data,
                filename=filename,
                fmt=format or None,
                target_status=target_status,
                conflict_mode=conflict_mode,
                dry_run=dry_run,
                propagate=False,
            )
            if not dry_run:
                try:
                    workspace_glossary.sync_project(p)
                except Exception as exc:
                    imported["sync_warning"] = _sync_failure("glossary", "sync_project", slug, exc)
            return imported

    res = await asyncio.to_thread(_work)
    if not dry_run:
        affected = res.pop("affected_terms", [])
        job_id = _schedule_glossary_propagation(slug, affected) if affected else None
        if job_id:
            res["propagation_job"] = job_id
    return res


@app.post("/api/p/{slug}/glossary/{gid}/requeue")
def glossary_requeue(slug: str, gid: int):
    """Lines whose translation does not use the term's rendering go back to the translation queue."""
    with opened(slug) as p:
        row = _glossary_row(p, gid)
        total_stale = 0
        requeued = 0
        batch: list[int] = []
        for r, used in glossary.term_usage(p.conn, row, p.lang, p.vocab()):
            if used is not False:
                continue
            total_stale += 1
            batch.append(r["id"])
            if len(batch) >= BULK_WRITE_CHUNK:
                with db.Tx(p.conn):
                    requeued += qa.requeue(p.conn, batch)
                batch.clear()
        if batch:
            with db.Tx(p.conn):
                requeued += qa.requeue(p.conn, batch)
            batch.clear()
        with db.Tx(p.conn):
            glossary.set_stale_count(p.conn, gid, max(0, total_stale - requeued))
        return {"count": requeued}


def _glossary_row(p: Project, gid: int) -> dict:
    g = p.conn.execute("SELECT * FROM glossary WHERE id=?", (gid,)).fetchone()
    if g is None:
        raise HTTPException(404, f"glossary term {gid} not found")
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
        return {"term": row, "rows": (missing + others)[:limit], "total": sum(counts.values()), "counts": counts}


# ---- workspace shared glossary ------------------------------------------------------------
@app.get("/api/workspace/glossary")
def workspace_glossary_list(
    source_lang: str = "",
    target_code: str = "",
    origin: str = "",
    type: str = "",
    q: str = "",
    sort: str = "term",
    offset: int = 0,
    limit: int = 100,
):
    data = workspace_glossary.list_workspace_terms(
        projects_dir=PROJECTS_DIR,
        source_lang=source_lang,
        target_code=target_code,
        origin_project=origin,
        ctype=type,
        q=q,
        sort=sort,
        offset=offset,
        limit=limit,
    )
    return {
        **data,
        "types": glossary.TYPES,
        "genders": glossary.GENDERS,
    }


@app.post("/api/workspace/glossary")
def workspace_glossary_add(body: schemas.WorkspaceGlossaryAddRequest):
    try:
        row = workspace_glossary.add_entry(body.model_dump(), projects_dir=PROJECTS_DIR)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    jobs_map = _fanout_workspace_glossary_propagation(
        row["source_lang"], row["target_code"], [row["term"]], projects_dir=PROJECTS_DIR,
    )
    return {
        "ok": True,
        "row": row,
        "total_all": workspace_glossary.total_workspace_count(PROJECTS_DIR),
        **({"propagation_jobs": jobs_map} if jobs_map else {}),
    }


@app.post("/api/workspace/glossary/sync")
def workspace_glossary_sync():
    rebuilt = workspace_glossary.rebuild_workspace_glossary(PROJECTS_DIR)
    jobs_map: dict[str, str] = {}
    for (pair_src, pair_tgt), pair_terms in workspace_glossary.terms_by_language_pair(PROJECTS_DIR).items():
        jobs_map.update(
            _fanout_workspace_glossary_propagation(pair_src, pair_tgt, pair_terms, projects_dir=PROJECTS_DIR)
        )
    return {
        "ok": True,
        "projects": rebuilt["projects"],
        "entries": rebuilt["entries"],
        "total_all": workspace_glossary.total_workspace_count(PROJECTS_DIR),
        **({"propagation_jobs": jobs_map} if jobs_map else {}),
    }


@app.get("/api/workspace/glossary/export")
def workspace_glossary_export(source_lang: str = "", target_code: str = "", format: str = "csv"):
    try:
        data, filename, media_type, _ = interchange.export_workspace_glossary(
            source_lang, target_code, fmt=format, projects_dir=PROJECTS_DIR,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@app.put("/api/workspace/glossary/{entry_id}")
def workspace_glossary_edit(entry_id: int, body: schemas.WorkspaceGlossaryEditRequest):
    before = workspace_glossary.get_entry(entry_id, projects_dir=PROJECTS_DIR)
    payload = body.model_dump(exclude_unset=True)
    try:
        updated = workspace_glossary.update_entry(
            entry_id,
            payload,
            projects_dir=PROJECTS_DIR,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except sqlite3.IntegrityError:
        raise HTTPException(409, "a workspace glossary entry for that term already exists in this language pair") from None
    if updated is None:
        raise HTTPException(404, f"workspace glossary entry {entry_id} not found")
    if before is not None and any(before.get(k) != updated.get(k) for k in _PROPAGATE_FIELDS if k in payload):
        jobs_map = _fanout_workspace_glossary_propagation(
            updated["source_lang"],
            updated["target_code"],
            [before["term"], updated["term"]],
            projects_dir=PROJECTS_DIR,
        )
        if jobs_map:
            updated["propagation_jobs"] = jobs_map
    return updated


@app.delete("/api/workspace/glossary/{entry_id}")
def workspace_glossary_delete(entry_id: int):
    before = workspace_glossary.get_entry(entry_id, projects_dir=PROJECTS_DIR)
    deleted = workspace_glossary.delete_entry(entry_id, projects_dir=PROJECTS_DIR)
    if not deleted:
        raise HTTPException(404, f"workspace glossary entry {entry_id} not found")
    jobs_map: dict[str, str] = {}
    if before is not None:
        jobs_map = _fanout_workspace_glossary_propagation(
            before["source_lang"], before["target_code"], [before["term"]], projects_dir=PROJECTS_DIR,
        )
    return {
        "ok": True,
        "total_all": workspace_glossary.total_workspace_count(PROJECTS_DIR),
        **({"propagation_jobs": jobs_map} if jobs_map else {}),
    }


# ---- tasks & agents -----------------------------------------------------------------------
@app.get("/api/p/{slug}/tasks")
def task_list(slug: str, status: str = ""):
    with opened(slug) as p:
        return tasks.list_tasks(p, status or None)


@app.post("/api/p/{slug}/tasks")
def task_create(slug: str, body: schemas.TaskCreateRequest):
    with opened(slug) as p:
        info = tasks.claim(p, kind=body.kind, unit_kind=body.unit_kind or None,
                           agent=body.agent or "manual", max_units=body.max_units or None,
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
def task_save_file(slug: str, task_id: str, body: schemas.TaskSaveFileRequest):
    with opened(slug) as p:
        info = tasks.task_info(p, task_id)
        if info["status"] != "open":
            raise ValueError("task is not open")
        atomic_write_text(Path(info["path"]) / body.name, body.text)
        return {"ok": True}


@app.post("/api/p/{slug}/tasks/{task_id}/{action}")
def task_action(
    slug: str,
    task_id: str,
    action: str,
    body: schemas.TaskActionRequest = Body(default_factory=schemas.TaskActionRequest),
):
    if action == "submit":
        with opened(slug) as p:
            res = tasks.submit(
                p,
                task_id,
                partial=body.partial,
                agent=body.agent or None,
                defer_propagation=True,
            )
        affected = res.get("affected_terms") or []
        if affected:
            job_id = _schedule_glossary_propagation(slug, affected, persist=False)
            if job_id:
                res["propagation_job"] = job_id
        return res
    with opened(slug) as p:
        if action == "check":
            return tasks.check(p, task_id)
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
        use = runner.usage_summary(p, api_models=r._all_api_models(p.settings))
        s = p.stats(max_age=15)     # polled every few seconds by the Agents page
        rate = use["lines_per_hour"]
        lanes = max(1, int(r.config.get("lanes") or 1))
        left = s["unique_left"]
        default_models = {e: p.settings.get(f"{e}_model", "") for e in runner.ENGINES}
        if not default_models.get("antigravity"):
            default_models["antigravity"] = _default_antigravity_model()
        info.update(usage=use, budget=use["budget"],
                    unique_left=left, stuck=s["stuck"],
                    eta_hours=round(left / (rate * lanes), 1) if rate else None,
                    default_models=default_models)
    return info


@app.post("/api/p/{slug}/runner/{action}")
def runner_action(
    slug: str,
    action: str,
    body: schemas.RunnerActionRequest = Body(default_factory=schemas.RunnerActionRequest),
):
    r = runner.get(proj(slug).folder)
    if action == "start":
        cfg = body.model_dump(exclude_unset=True, exclude_none=True)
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
                 "export_interval", "build_fallback", "export_min_status", "export_qa_gate")


@app.get("/api/p/{slug}/game")
def game_status(slug: str):
    with opened(slug) as p:
        return gamefiles.status(p)


@app.put("/api/p/{slug}/game")
def game_settings(slug: str, body: schemas.ProjectSettingsUpdateRequest):
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if k in GAME_SETTINGS}
    with opened(slug) as p:
        try:
            p.update_settings(changes)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return gamefiles.status(p)


@app.post("/api/p/{slug}/game/{action}")
def game_action(
    slug: str,
    action: str,
    body: schemas.GameActionRequest = Body(default_factory=schemas.GameActionRequest),
):
    _require_project_dir(slug)
    if action == "original":
        with opened(slug) as p:
            res = gamefiles.ensure_original(p, (body.candidate or "").strip().strip('"') or None)
            return {**res, "status": gamefiles.status(p)}
    if action == "export":
        fallback = body.fallback
        min_status = body.min_status
        qa_gate = body.qa_gate

        def work(progress):
            with opened(slug) as p:
                res = gamefiles.export_to_game(
                    p, fallback=fallback, reason="manual", progress=progress,
                    min_status=min_status, qa_gate=qa_gate,
                )
            if res.get("status") != "failed":
                r = runner.get(proj(slug).folder)
                with r.lock:
                    r.unexported = 0
            return res
        return {"job": jobs.start("export", work, project=slug)}
    if action == "restore":
        with opened(slug) as p:
            return gamefiles.restore_original(p)
    if action == "context":
        def work(progress):
            with opened(slug) as p:
                return context.mine(p, progress)
        return {"job": jobs.start("context", work, project=slug)}
    if action == "rescan":   # generic projects, after a game patch
        from ..core import gamefolder
        req = schemas.GameRescanRequest.model_validate(body.model_dump(exclude_unset=True))

        def work(progress):
            with opened(slug) as p:
                return gamefolder.refresh(
                    p,
                    progress,
                    dry_run=req.dry_run,
                    keep_uids=req.keep_uids,
                    keep_all=req.keep_all,
                    exclude_uids=req.exclude_uids,
                    keep_approvals=req.keep_approvals,
                    diff_offset=req.diff_offset,
                    diff_limit=req.diff_limit,
                )
        return {"job": jobs.start("rescan", work, project=slug)}
    raise HTTPException(404)


# ---- font compatibility repair ---------------------------------------------------------------
@app.get("/api/p/{slug}/fonts")
def project_fonts(slug: str):
    from ..core import fontfix
    from ..scan import fonts as fontscan
    with opened(slug) as p:
        script = fontscan.script_for(p.config.get("target_code") or "el")
        diagnostics: list[dict] = []
        fonts = fontfix.scan_project_fonts(p, diagnostics=diagnostics)
        scan_status = fontfix.scan_status(fonts, diagnostics)
        return {
            "script": script,
            "fonts": fonts,
            "library": fontfix.library(script),
            "replacements": fontfix.saved_replacements(p),
            "diagnostics": diagnostics,
            "scan_status": scan_status,
        }


@app.put("/api/p/{slug}/fonts")
def save_project_fonts(slug: str, body: schemas.ProjectFontsSaveRequest):
    from ..core import fontfix
    replacements = {k: v.model_dump(exclude_none=True) for k, v in body.replacements.items()}
    with opened(slug) as p:
        try:
            saved = fontfix.save_replacements(p, replacements)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True, "replacements": saved}


@app.post("/api/p/{slug}/fonts/match")
def match_project_fonts(slug: str):
    _require_project_dir(slug)
    from ..core import fontfix

    def work(progress):
        with opened(slug) as p:
            plan = fontfix.prepare_ai_match(p, progress=progress)
        if plan["done"]:
            return plan["result"]
        reply_text = ""
        model_used = ""
        if plan["replaceable"]:
            reply_text, model_used = fontfix.call_ai_match(
                plan["folder"],
                plan["settings"],
                plan["prompt"],
                len(plan["replaceable"]),
                progress=progress,
            )
        with opened(slug) as p:
            return fontfix.apply_ai_match(p, plan, reply_text, model_used, progress=progress)
    return {"job": jobs.start("fonts", work, project=slug)}


# ---- QA & build ---------------------------------------------------------------------------
@app.post("/api/p/{slug}/qa")
def qa_run(slug: str):
    _require_project_dir(slug)

    def work(progress):
        with opened(slug) as p:
            return qa.run(p, progress)
    return {"job": jobs.start("qa", work, project=slug)}


@app.get("/api/p/{slug}/storage")
def storage(slug: str):
    with opened(slug) as p:
        return retention.sizes(p)


@app.post("/api/p/{slug}/storage/clean")
def storage_clean(
    slug: str,
    body: schemas.StorageCleanRequest = Body(default_factory=schemas.StorageCleanRequest),
):
    """Trim and pack finished batch folders, drop old history rows and builds (per the project's settings)."""
    _require_project_dir(slug)
    overrides: dict[str, int] = {}
    for key in ("keep_work_days", "keep_history", "keep_builds"):
        val = getattr(body, key)
        if val is not None:
            overrides[key] = val
    want_vacuum = body.vacuum

    def work(progress):
        with opened(slug) as p:
            busy = runner.get(p.folder).running()      # compacting needs the database to itself
            if busy:
                progress("Translation is running: the database is compacted next time.")
            return retention.clean(
                p,
                vacuum=want_vacuum and not busy,
                progress=progress,
                **overrides,
            )
    return {"job": jobs.start("clean", work, project=slug)}


@app.get("/api/p/{slug}/qa")
def qa_info(slug: str):
    with opened(slug) as p:
        return {
            "last": qa.last(p),
            "codes": qa.CODES,
            "error_codes": sorted(qa.ERROR_CODES),
            "retranslate": qa.RETRANSLATE,
            "ignored_by_code": qa.dismissed_counts(p.conn),
        }


@app.post("/api/p/{slug}/qa/send-back")
def qa_send_back(slug: str, body: schemas.QaSendBackRequest):
    with opened(slug) as p:
        return qa.send_back(p, body.codes)


@app.get("/api/p/{slug}/interchange/export")
def interchange_export(slug: str, format: str = "csv", scope: str = "active"):
    p = proj(slug)
    try:
        chunks, filename, media_type = interchange.stream_strings(p, fmt=format, scope=scope)
    except ValueError as exc:
        p.close()
        raise HTTPException(400, str(exc)) from None
    except BaseException:
        p.close()
        raise

    def _body():
        try:
            yield from chunks
        finally:
            p.close()

    return StreamingResponse(
        _closing(_body()),
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@app.post("/api/p/{slug}/interchange/import")
async def interchange_import(
    slug: str,
    file: UploadFile = File(...),
    conflict_mode: str = Form("overwrite_unapproved"),
    dry_run: bool = Form(True),
    format: str = Form(""),
):
    data = await _read_upload_bounded(file)
    filename = file.filename or ""

    def _work():
        with opened(slug) as p:
            return interchange.import_strings(
                p,
                data,
                filename=filename,
                fmt=format or None,
                conflict_mode=conflict_mode,
                dry_run=dry_run,
            )

    try:
        return await asyncio.to_thread(_work)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/api/p/{slug}/tm")
def tm_info(slug: str):
    with opened(slug) as p:
        return tm.workspace_stats(p)


@app.put("/api/p/{slug}/tm/settings")
def tm_settings(slug: str, body: schemas.TMSettingsRequest):
    changes = {
        k: v
        for k, v in body.model_dump(exclude_unset=True).items()
        if v is not None
    }
    with opened(slug) as p:
        prev_share = bool(p.settings.get("share_tm", True))
        if changes:
            p.update_settings(changes)
        sync_warning = None
        if changes.get("share_tm") and not prev_share:
            try:
                tm.sync_project(p)
            except Exception as exc:
                sync_warning = _sync_failure("tm", "sync_project", slug, exc)
        stats = tm.workspace_stats(p)
        if sync_warning is not None:
            stats["sync_warning"] = sync_warning
        return stats


@app.post("/api/p/{slug}/tm/sync")
def tm_sync(
    slug: str,
    body: schemas.TMSyncRequest = Body(default_factory=schemas.TMSyncRequest),
):
    all_projects = body.all_projects
    with opened(slug) as p:
        if all_projects:
            rebuilt = tm.rebuild_workspace_tm(p.folder.parent)
            synced = rebuilt["entries"]
        else:
            synced = tm.sync_project(p, force=body.force)
        stats = tm.workspace_stats(p)
        return {"ok": True, "synced": synced, **stats}


@app.get("/api/p/{slug}/tm/export")
def tm_export(slug: str):
    p = proj(slug)
    try:
        chunks, filename, media_type = interchange.stream_workspace_tm_tmx(p)
    except ValueError as exc:
        p.close()
        raise HTTPException(400, str(exc)) from None
    except BaseException:
        p.close()
        raise

    def _body():
        try:
            yield from chunks
        finally:
            p.close()

    return StreamingResponse(
        _closing(_body()),
        media_type=media_type,
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@app.post("/api/p/{slug}/tm/import")
async def tm_import(
    slug: str,
    file: UploadFile = File(...),
    dry_run: bool = Form(True),
):
    data = await _read_upload_bounded(file)
    filename = file.filename or ""

    def _work():
        with opened(slug) as p:
            result = interchange.import_workspace_tm_tmx(
                p,
                data,
                filename=filename,
                dry_run=dry_run,
            )
            pretranslated = 0
            tm_invalid = 0
            if not dry_run and result.get("imported", 0) > 0 and p.settings.get("auto_pretranslate_tm", True):
                pre = tm.pretranslate_project(p, conflict_mode="fill_empty", dry_run=False)
                pretranslated = pre["updated"]
                tm_invalid = pre["invalid"]
            result["pretranslated"] = pretranslated
            result["tm_invalid"] = tm_invalid
            return result

    try:
        return await asyncio.to_thread(_work)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/api/p/{slug}/tm/pretranslate")
def tm_pretranslate(slug: str, body: schemas.TMPretranslateRequest = Body(default_factory=schemas.TMPretranslateRequest)):
    exclude_ids = set(body.exclude_ids or ())
    with opened(slug) as p:
        return tm.pretranslate_project(
            p,
            conflict_mode=body.conflict_mode,
            dry_run=body.dry_run,
            exclude_ids=exclude_ids,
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
            tmp_zip = builder.build_manifest_archive(artifact)
            try:
                return FileResponse(
                    path=str(tmp_zip),
                    media_type="application/zip",
                    headers={"Content-Disposition": _content_disposition(filename)},
                    background=BackgroundTask(_unlink_quietly, tmp_zip),
                )
            except Exception:
                _unlink_quietly(tmp_zip)
                raise
        return FileResponse(
            path=str(artifact),
            media_type="application/octet-stream",
            headers={"Content-Disposition": _content_disposition(filename)},
        )


@app.post("/api/p/{slug}/build")
def build_run(
    slug: str,
    body: schemas.BuildRunRequest = Body(default_factory=schemas.BuildRunRequest),
):
    _require_project_dir(slug)
    fallback = body.fallback
    min_status = body.min_status
    qa_gate = body.qa_gate

    def work(progress):
        with opened(slug) as p:
            return builder.build(p, fallback=fallback, progress=progress, min_status=min_status, qa_gate=qa_gate)
    return {"job": jobs.start("build", work, project=slug)}


@app.post("/api/p/{slug}/install")
def install(slug: str, body: schemas.InstallRequest):
    with opened(slug) as p:
        try:
            supplied_game_dir = body.game_dir or ""
            saved_game_dir = (p.settings.get("game_dir") or "").strip().strip('"').strip()
            game_dir = supplied_game_dir or saved_game_dir
            if not game_dir:
                raise ValueError("set the game folder first")
            if "\x00" in game_dir or not Path(game_dir).is_dir():
                raise ValueError(f"folder not found: {game_dir}")
            built = ""
            if not body.restore:
                build_name = (body.build_name or "").strip()
                if build_name:
                    artifact, _, _ = builder.resolve_build_artifact(p, build_name)
                    built = str(artifact)
                else:
                    built = (body.path or "").strip()
                    if not built and not callable(getattr(p.adapter, "install", None)):
                        raise ValueError("missing required field: path")
            if supplied_game_dir:
                p.update_settings({"game_dir": supplied_game_dir})
            if body.restore:
                return builder.restore(p, game_dir, Path(p.config["source_path"]).name)
            return builder.install(p, built, game_dir)
        except (ValueError, FileNotFoundError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)


# ---- run --------------------------------------------------------------------------------------
def _bind_socket(host: str, port: int) -> socket.socket:
    """Bind and listen on (host, port), raising OSError if the port is unavailable."""
    bind_host = host.strip("[]")
    infos = socket.getaddrinfo(bind_host, port, type=socket.SOCK_STREAM)
    last_err: OSError | None = None
    for family, socktype, proto, _, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(sockaddr)
            sock.listen(128)
            return sock
        except OSError as exc:
            sock.close()
            last_err = exc
    raise last_err or OSError(f"Could not bind to {host}:{port}")


def serve(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    allow_non_loopback: bool = False,
) -> None:
    global BOUND_PORT
    if not _is_loopback_host(host) and not allow_non_loopback:
        raise ValueError(
            f"Refusing to bind Localie to non-loopback host '{host}'. "
            "Pass allow_non_loopback=True to override."
        )
    import uvicorn

    clean_host = host.strip().lower()
    if clean_host.startswith("[") and clean_host.endswith("]"):
        LOCAL_HOSTS.add(clean_host)
        LOCAL_HOSTS.add(clean_host[1:-1])
    elif ":" in clean_host:
        LOCAL_HOSTS.add(clean_host)
        LOCAL_HOSTS.add(f"[{clean_host}]")
    else:
        LOCAL_HOSTS.add(clean_host)
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        sock = _bind_socket(host, port)
    except OSError as exc:
        print(
            f"Error: Could not start Localie on {host}:{port} ({exc}).\n"
            f"Port {port} may already be in use. Try another port, e.g.: localie gui --port {port + 1}",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    BOUND_PORT = port

    display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    url = f"http://{display_host}:{port}/"
    timer = None
    if open_browser:
        timer = threading.Timer(1.2, lambda: webbrowser.open(url))
        timer.daemon = True
        timer.start()
    print(f"Localie GUI running at {url}  (Ctrl+C to stop)")
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    try:
        server.run(sockets=[sock])
    finally:
        if timer is not None:
            timer.cancel()
        sock.close()
