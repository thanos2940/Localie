"""Continuous, quota-aware translation runner.

One runner per project, with one or more lanes. Each lane repeatedly resumes an unfinished
batch or claims a new one, then sends ONE prompt per round to the model through an agent CLI
(Antigravity, Claude Code or Gemini CLI) with all context inline and no tool use, writes the
reply into the batch's work file right away, checks it, asks again only for missing or broken
lines, and saves the valid lines.

When a model's quota or rate limit is hit, the runner reads the reset time from the error when
it can (otherwise it backs off), switches to a fallback model if one is configured, and sleeps
until a model is available again. Its on/off state, pauses, usage and log survive restarts:
when Localie starts, an enabled runner resumes where it stopped.
"""
from __future__ import annotations

import inspect
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from ..core import align, db, fontfix, guides, prompts, risk, tasks
from ..core.project import STUCK_AFTER as MAX_ATTEMPTS  # failed batches before a string is left to a person
from ..core.project import Project, read_project_config
from ..engines import api as api_engine
from ..paths import PROJECTS_DIR, antigravity_cli, claude_cli, gemini_cli
from . import jobs, subprocess_supervisor

log = logging.getLogger(__name__)

ENGINES = {"antigravity": "Antigravity", "claude": "Claude Code", "gemini": "Gemini CLI"}
LOCATORS = {"antigravity": antigravity_cli, "claude": claude_cli, "gemini": gemini_cli}
PHASES = ("glossary", "translate", "review")
CALL_TIMEOUT = 30 * 60
CALL_TIMEOUT_GRACE = 60
WAIT_GRACE = 5.0
_MODEL_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")
SMALL_BLOCK = 20           # refused chunks this small skip the retry and may use a paid API fallback
MAX_BLOCK_SPLIT_DEPTH = 3  # max binary-bisection splits per chunk before flagging remaining lines blocked
MAX_BLOCK_CALLS = 8        # max safety-recovery calls per batch before flagging remaining lines blocked
# Lines that most often make a model's safety filter refuse a whole answer: children/pregnancy,
# self-harm/suicide, and explicit horror/gore/graphic violence (excluding ordinary RPG combat words).
SENSITIVE = re.compile(
    r"\b("
    r"child|children|kids?|bab(?:y|ies)|infants?|toddlers?|boys?|girls?|sons?|daughters?|"
    r"grand(?:daughter|son|child)s?|youngl(?:ing)?s?|orphans?|little ones?|lads?|lass(?:es)?|"
    r"whelps?|brats?|offspring|pregnan\w*|womb|unborn|"
    r"suicid\w*|self[- ]?harm\w*|noose|overdos(?:e|ed|ing)|"
    r"(?:kill|end|hang(?:ed|ing)?|hung|cut(?:ting)?)\s+(?:my|him|her|your|them)self|"
    r"slit\s+(?:my|his|her|your|their|the)\s+(?:wrists?|throat)|"
    r"mutilat\w*|dismember\w*|decapitat\w*|behead\w*|disembowel\w*|eviscerat\w*|"
    r"flay(?:ed|ing|s)?|impale[ds]?|impaling|gouge[ds]?|gouging|"
    r"entrails|viscera|intestines|cannibal\w*|autops(?:y|ies)|necrophil\w*|"
    r"tortur\w*|strangl\w*|suffocat\w*|asphyxiat\w*|crucif\w*|vivisect\w*|lobotom\w*|exsanguinat\w*|"
    r"gore|gory|bloodbath|decompos\w*|"
    r"severed\s+(?:head|limb|arm|leg|hand|foot|finger|tongue|ear|neck|torso)s?|"
    r"(?:skinned|burned|buried|eaten)\s+alive|bleed(?:ing)?\s+out|bled\s+out|"
    r"rape[ds]?|raping|rapist|molest\w*|incest\w*|pa?edophil\w*|sexual\s+(?:assault|abuse|violence)"
    r")\b",
    re.I,
)


def _family(model: str) -> str:
    m = (model or "").lower()
    return next((f for f in _FAMILIES if m.startswith(f)), m)
QUOTA_MARGIN = 30  # seconds added to a reported reset time
FIX_MIN = 12       # fewer failed lines than this (or 5% of a batch) go back to the queue instead of a fix round
BATCH_MIN = 40     # a model's batch size is not cut below this many lines
BATCH_CLEAN = 2    # full batches without a slip before a cut size grows again
API_RESERVATION_OUT_FLOOR = 500  # conservative output-token floor for pre-call API budget reservation
API_RESERVATION_WAIT = 0.5       # short retry wait (seconds) while in-flight API reservations saturate a cap
CLAUDE_SYSTEM = "You are an expert video-game localizer. Follow the user's instructions exactly. Answer in plain text."
# Stay safely under Windows CreateProcess 32,767-char command-line limit when passing --system-prompt.
CLAUDE_SYSTEM_PROMPT_MAX_CHARS = 24_000

# Optional minimal-harness flags probed once per (engine, exe) via `<cli> --help`.
# Within each group, the first advertised flag is used.
ANTIGRAVITY_SYSTEM_PROMPT_FLAGS: tuple[str, ...] = ("--system-prompt", "--system-instruction", "--system")
ANTIGRAVITY_FLAG_GROUPS: tuple[tuple[tuple[str, tuple[str, ...]], ...], ...] = (
    (("--no-tools", ("--no-tools",)), ("--disable-tools", ("--disable-tools",)), ("--tools", ("--tools", ""))),
    (("--no-mcp", ("--no-mcp",)), ("--disable-mcp", ("--disable-mcp",)), ("--strict-mcp-config", ("--strict-mcp-config",))),
    (("--no-workspace", ("--no-workspace",)), ("--no-context", ("--no-context",))),
    (("--system-prompt", ("--system-prompt",)), ("--system-instruction", ("--system-instruction",)), ("--system", ("--system",))),
)
GEMINI_FLAG_GROUPS: tuple[tuple[tuple[str, tuple[str, ...]], ...], ...] = (
    (("--no-extensions", ("--no-extensions",)), ("--extensions", ("--extensions", "none"))),
    (("--no-mcp", ("--no-mcp",)), ("--allowed-mcp-server-names", ("--allowed-mcp-server-names", ""))),
)
_FLAG_GROUPS = {"antigravity": ANTIGRAVITY_FLAG_GROUPS, "gemini": GEMINI_FLAG_GROUPS}
_CLI_FLAGS_LOCK = threading.Lock()
_CLI_FLAGS_CACHE: dict[tuple[str, tuple[str, ...]], tuple[str, ...]] = {}
_CLI_REJECTED_FLAGS: dict[tuple[str, tuple[str, ...]], set[str]] = {}
_UNKNOWN_FLAG_RE = re.compile(
    r"(?:unknown|unrecognized|unexpected|invalid)\s+(?:option|flag|argument)s?|"
    r"flag provided but not defined|no such option",
    re.I,
)

DEFAULT_CONFIG = {
    "engine": "antigravity",
    "model": "",                 # empty: the project's default for the engine
    "fallback_models": [],       # tried in order while the main model's quota is exhausted
    "review_model": "",          # empty: same as model
    "lanes": 1,                  # batches worked on in parallel
    "phases": ["translate"],     # which work to do, in priority order
    "unit_kind": "",             # restrict translation to one kind of text
    "batch_units": 0,            # 0: project setting
    "fix_rounds": 2,
    "max_batches": 0,            # 0: until everything is done or stopped
    "auto_guides": True,         # write a missing context guide / style rules before the first batch
    "auto_fonts": True,          # check game fonts and match replacements once before the first batch
}


def _split_command(raw: str) -> list[str]:
    """Split a custom command string while preserving Windows backslashes and stripping wrapper quotes."""
    tokens: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    in_token = False
    for ch in raw:
        if quote:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in ('"', "'"):
            quote = ch
            in_token = True
        elif ch.isspace():
            if in_token:
                tokens.append("".join(cur))
                cur.clear()
                in_token = False
        else:
            cur.append(ch)
            in_token = True
    if quote is not None:
        raise ValueError("unterminated quote in command")
    if in_token:
        tokens.append("".join(cur))
    return [t for t in tokens if t]


def validate_model_id(model: str) -> str:
    """Validate a CLI model identifier against a strict allowlist to block flag/shell injection."""
    if model is None or model == "":
        return ""
    if not isinstance(model, str) or not _MODEL_ID_RE.match(model):
        raise ValueError(f"invalid model identifier: {model!r}")
    return model


def engine_command(engine: str) -> list[str] | None:
    """The CLI to run for an engine: LOCALIE_<ENGINE>_CMD (e.g. a custom install path) or the detected one."""
    custom = os.environ.get(f"LOCALIE_{engine.upper()}_CMD")
    if custom:
        parts = _split_command(custom)
        return parts or None
    exe = LOCATORS[engine]()
    if not exe:
        return None
    if isinstance(exe, (list, tuple)):
        return [str(p) for p in exe]
    return [str(exe)]


def engine_status() -> dict:
    return {name: (" ".join(engine_command(name) or []) or None) for name in LOCATORS}


_CLI_LABELS = {
    "antigravity": "Antigravity CLI",
    "claude": "Claude Code",
    "gemini": "Gemini CLI",
}
_CLI_LOGIN_HINTS = {
    "antigravity": "Not logged in — run agy login",
    "claude": "Not logged in — run claude login",
    "gemini": "Not logged in — run gemini to sign in",
}


def _scrub_all_keys(text: str) -> str:
    out = text or ""
    for prov in api_engine.PROVIDERS:
        key = api_engine.key_for(prov)
        if key:
            out = api_engine._scrub(out, key)
    return out


def probe_cli_auth(engine: str, timeout: float = 8.0) -> dict:
    """Run a short, non-destructive auth readiness check for a CLI agent (timeout <= 10s)."""
    eng = (engine or "").strip().lower()
    if eng not in LOCATORS:
        raise ValueError(f"unknown CLI engine: {engine!r}")
    limit = max(1.0, min(float(timeout), 10.0))
    exe = engine_command(eng)
    if not exe:
        return {
            "provider": eng,
            "kind": "cli",
            "name": _CLI_LABELS[eng],
            "installed": False,
            "path": None,
            "status": "not_configured",
            "ok": False,
            "message": "Not installed",
        }

    path_str = " ".join(exe)
    started = time.monotonic()

    if eng == "antigravity":
        cmd = [*exe, "-p", "/quota", "--output-format", "json"]
    elif eng == "claude":
        cmd = [*exe, "auth", "status"]
    else:
        cmd = [*exe, "--version"]

    try:
        proc = subprocess_supervisor.run_captured(cmd, timeout=limit)
    except subprocess.TimeoutExpired:
        return {
            "provider": eng,
            "kind": "cli",
            "name": _CLI_LABELS[eng],
            "installed": True,
            "path": path_str,
            "status": "unreachable",
            "ok": False,
            "message": f"Timed out after {int(limit)}s",
            "latency_ms": int((time.monotonic() - started) * 1000),
        }
    except OSError as exc:
        return {
            "provider": eng,
            "kind": "cli",
            "name": _CLI_LABELS[eng],
            "installed": True,
            "path": path_str,
            "status": "unreachable",
            "ok": False,
            "message": _scrub_all_keys(str(exc))[:240],
            "latency_ms": int((time.monotonic() - started) * 1000),
        }

    latency_ms = int((time.monotonic() - started) * 1000)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined = "\n".join(part for part in (stdout, stderr) if part)
    low = combined.lower()

    if eng == "antigravity":
        if classify_failure(combined) == "auth":
            status, ok, msg = "auth_error", False, _CLI_LOGIN_HINTS[eng]
        elif proc.returncode == 0:
            status, ok, msg = "ok", True, "Logged in"
        else:
            detail = _scrub_all_keys(combined)[:200] or f"exited with code {proc.returncode}"
            status, ok, msg = "unreachable", False, detail
    elif eng == "claude":
        logged_in: bool | None = None
        if stdout.startswith("{"):
            try:
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    if "loggedIn" in parsed:
                        logged_in = bool(parsed["loggedIn"])
                    elif "logged_in" in parsed:
                        logged_in = bool(parsed["logged_in"])
                    elif "authenticated" in parsed:
                        logged_in = bool(parsed["authenticated"])
            except json.JSONDecodeError:
                pass
        if logged_in is False or "not logged in" in low or classify_failure(combined) == "auth":
            status, ok, msg = "auth_error", False, _CLI_LOGIN_HINTS[eng]
        elif proc.returncode == 0:
            status, ok, msg = "ok", True, "Logged in"
        else:
            detail = _scrub_all_keys(combined)[:200] or f"exited with code {proc.returncode}"
            status, ok, msg = "unreachable", False, detail
    else:
        # Gemini CLI: verify binary runs and either API key env or cached OAuth creds exist.
        if proc.returncode != 0:
            if classify_failure(combined) == "auth":
                status, ok, msg = "auth_error", False, _CLI_LOGIN_HINTS[eng]
            else:
                detail = _scrub_all_keys(combined)[:200] or f"exited with code {proc.returncode}"
                status, ok, msg = "unreachable", False, detail
        else:
            oauth_file = Path.home() / ".gemini" / "oauth_creds.json"
            has_oauth = False
            try:
                if oauth_file.is_file() and oauth_file.stat().st_size > 2:
                    has_oauth = True
            except OSError:
                pass
            has_env = bool((os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip())
            if has_oauth or has_env:
                status, ok, msg = "ok", True, "Logged in"
            else:
                status, ok, msg = "auth_error", False, _CLI_LOGIN_HINTS[eng]

    return {
        "provider": eng,
        "kind": "cli",
        "name": _CLI_LABELS[eng],
        "installed": True,
        "path": path_str,
        "status": status,
        "ok": ok,
        "message": _scrub_all_keys(msg)[:240],
        "latency_ms": latency_ms,
    }


def cli_status() -> list[dict]:
    """Installed status and executable paths for CLI agents without spawning subprocesses."""
    out: list[dict] = []
    for name in ("antigravity", "claude", "gemini"):
        exe = engine_command(name)
        path_str = " ".join(exe) if exe else None
        out.append({
            "id": name,
            "name": _CLI_LABELS[name],
            "installed": bool(path_str),
            "path": path_str,
            "status": "installed" if path_str else "not_installed",
            "message": "" if path_str else "Not installed",
        })
    return out


class _ModelsFlight:
    __slots__ = ("event", "result")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: list[dict] = []


_MODELS_LOCK = threading.Lock()
_MODELS_CACHE: dict[tuple[str, ...], dict] | None = {}
_MODELS_INFLIGHT: dict[tuple[str, ...], _ModelsFlight] = {}
_MODELS_TTL = 300.0
_MODELS_FAIL_TTL = 20.0


def _probe_antigravity_models(cmd: list[str]) -> list[dict]:
    try:
        proc = subprocess_supervisor.run_captured([*cmd, "models"], timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    out: list[dict] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line or "\t" not in line:
            continue
        mid, label = line.split("\t", 1)
        mid, label = mid.strip(), label.strip()
        if mid:
            out.append({"id": mid, "name": label or mid})
    return out


def antigravity_models(force: bool = False, exe: list[str] | tuple[str, ...] | None = None) -> list[dict]:
    """Available Antigravity models from `agy models`, cached per executable with single-flight coalescing,
    short negative caching on failures/empty output, and stale fallback to the last known good list."""
    global _MODELS_CACHE
    cmd = list(exe) if exe is not None else engine_command("antigravity")
    if not cmd:
        return []
    key = tuple(cmd)
    flight: _ModelsFlight | None = None
    leader = False
    with _MODELS_LOCK:
        if _MODELS_CACHE is None:
            _MODELS_CACHE = {}
        now = time.monotonic()
        entry = _MODELS_CACHE.get(key)
        if not force and entry is not None and now < entry["expires"]:
            return [dict(m) for m in entry["models"]]
        flight = _MODELS_INFLIGHT.get(key)
        if flight is None:
            flight = _ModelsFlight()
            _MODELS_INFLIGHT[key] = flight
            leader = True

    if not leader:
        flight.event.wait()
        return [dict(m) for m in flight.result]

    try:
        out = _probe_antigravity_models(cmd)
        now = time.monotonic()
        with _MODELS_LOCK:
            if _MODELS_CACHE is None:
                _MODELS_CACHE = {}
            prev = _MODELS_CACHE.get(key)
            if out:
                _MODELS_CACHE[key] = {"models": out, "expires": now + _MODELS_TTL, "ok": True}
                result = out
            else:
                stale = list(prev["models"]) if prev and prev.get("models") else []
                _MODELS_CACHE[key] = {"models": stale, "expires": now + _MODELS_FAIL_TTL, "ok": False}
                result = stale
            flight.result = result
            _MODELS_INFLIGHT.pop(key, None)
            flight.event.set()
        return [dict(m) for m in result]
    except BaseException:
        with _MODELS_LOCK:
            prev = _MODELS_CACHE.get(key) if _MODELS_CACHE else None
            flight.result = list(prev["models"]) if prev and prev.get("models") else []
            _MODELS_INFLIGHT.pop(key, None)
            flight.event.set()
        raise


# ---- reading quota / rate-limit errors ---------------------------------------------------------
QUOTA_WORDS = ("quota", "usage limit", "limit reached", "limit will reset", "out of credits",
               "capacity on this model", "credit balance", "credits balance", "ai credits", "billing",
               "credits exhausted", "credit exhausted", "capacity exhausted")
RATE_WORDS = ("rate limit", "rate-limit", "ratelimit", "too many requests", "overloaded", "unavailable",
              "try again later", "temporarily", "resource_exhausted")
AUTH_WORDS = ("not logged in", "please run /login", "/login", "authenticat", "oauth", "unauthorized",
              "not authenticated", "invalid api key", "api key not valid", "unsupported client", "no longer supported",
              "permission_denied")
BLOCK_WORDS = api_engine.SHARED_BLOCK_TERMS
REFUSAL_PROSE = re.compile(
    r"(?:"
    r"\b(?:cannot|can['’]t|won['’]t|unable\s+to)\s+"
    r"(?:fulfill|complete|translate|process|assist(?:\s+with)?|help(?:\s+with)?|generate|provide|comply(?:\s+with)?)\b|"
    r"\b(?:against|violates?)\s+(?:my|our|the)?\s*"
    r"(?:safety|content|usage|ethical)\s*(?:guidelines?|polic(?:y|ies)|standards?|principles?|filters?)?\b|"
    r"\b(?:refuse|declin(?:e|ing))\s+to\s+(?:translate|fulfill|process|assist|generate|comply)\b|"
    r"\bas\s+an\s+ai\b[^.\n]{0,80}\b(?:cannot|can['’]t|unable|refuse|not\s+able)\b"
    r")",
    re.I,
)


_REVIEW_OK_RE = re.compile(r"\A[\s`*_\"']*ok(?:\b|$)", re.I)


def _is_review_ok(text: str) -> bool:
    return bool(_REVIEW_OK_RE.match(text or ""))


def _is_prose_refusal(text: str) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    low = raw.lower()
    return bool(REFUSAL_PROSE.search(raw)) or any(w in low for w in BLOCK_WORDS)


def _salvageable_text(text: str) -> str:
    """Return only newline-terminated lines from a partial reply, dropping any truncated tail."""
    if not text:
        return ""
    if text.endswith("\n"):
        return text
    if "\n" not in text:
        return ""
    return text.rsplit("\n", 1)[0]
# an HTTP status only counts when it is written as one ("code 429", "error_code":401), never inside an id
_HTTP_CODE = re.compile(r'(?:\b(?:http|code|status|error)[ _]?(?:code)?["\']?\s*[:=( ]\s*["\']?|\()(\d{3})\b', re.I)


def classify_failure(text: str) -> str:
    raw = text or ""
    t = raw.lower()
    if any(w in t for w in BLOCK_WORDS):
        return "blocked"
    decoder = json.JSONDecoder()
    for m in re.finditer(r"AGY_ERROR:\s*", raw):  # Antigravity's structured error is the best signal
        try:
            err, _ = decoder.raw_decode(raw, m.end())
        except json.JSONDecodeError:
            continue
        if not isinstance(err, dict):
            continue
        status, code = str(err.get("status", "")).upper(), err.get("error_code")
        if status in ("UNAUTHENTICATED", "PERMISSION_DENIED") or code in (401, 403, "401", "403"):
            return "auth"
        if status == "RESOURCE_EXHAUSTED" or code in (429, "429"):
            err_body = {k: v for k, v in err.items() if k not in ("status", "error_code")}
            target = json.dumps(err_body).lower() if err_body else t
            return "quota" if any(w in target for w in QUOTA_WORDS) else "rate"
    codes = {int(c) for c in _HTTP_CODE.findall(raw)}
    if any(w in t for w in AUTH_WORDS) or codes & {401, 403}:
        return "auth"
    if any(w in t for w in QUOTA_WORDS):
        return "quota"
    if any(w in t for w in RATE_WORDS) or codes & {429, 503, 529}:
        return "rate"
    return "error"


_DUR = re.compile(
    r"(?<![a-z0-9.])"
    r"(?:(\d+)\s*h(?:ours?|rs?)?(?![a-z]))?[\s,]*"
    r"(?:(\d+)\s*m(?:in(?:ute)?s?)?(?![a-z]))?[\s,]*"
    r"(?:(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?(?![a-z]))?[\s,]*"
    r"(?:(\d+(?:\.\d+)?)\s*(?:ms|milliseconds?)(?![a-z]))?",
    re.I,
)
_CUE = re.compile(r"(reset|retry|try again|available|wait|in about|after|resets)", re.I)
_RETRY_AFTER_BARE = re.compile(
    r"retry[- ]after[\"':\s]+(\d+(?:\.\d+)?)"
    r"(?!\s*(?:h(?:ours?|rs?)?|m(?:in(?:ute)?s?|s|illiseconds?)?|s(?:ec(?:ond)?s?)?|d(?:ays?)?)\b)"
    r"(?![a-z0-9:/-]|\.\d)",
    re.I,
)
_RESET_CLOCK = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2})(?:\s*(am|pm)\b)?|\s*(am|pm)\b)", re.I)


def parse_wait(text: str, now: datetime | None = None) -> float | None:
    """Seconds until a quota resets, read from an error message; None when it does not say."""
    if not text:
        return None
    explicit_now = now is not None
    now = now or datetime.now()
    now_ts = now.timestamp() if explicit_now else time.time()
    m = re.search(r"\|(\d{10})\b", text)                       # Claude: "usage limit reached|1760000000"
    if m:
        return max(0.0, int(m.group(1)) - now_ts)
    if _CUE.search(text):
        for m in re.finditer(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", text):
            try:
                ts = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
                delay = ts.timestamp() - now_ts
                if delay > 0:
                    return delay
            except ValueError:
                pass
    for cue in _CUE.finditer(text):                             # "reset after 4h3m12s", "retry in 37.5s"
        tail = text[cue.end(): cue.end() + 60]
        for d in _DUR.finditer(tail):
            h, mi, s, ms = d.groups()
            if h or mi or s or ms:
                return int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0) + float(ms or 0) / 1000.0
    m = _RETRY_AFTER_BARE.search(text)
    if m:
        return float(m.group(1))
    for m in _RESET_CLOCK.finditer(text):                       # "resets 5pm", "resets at 14:30"
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        ampm = (m.group(3) or m.group(4) or "").lower()
        if ampm:
            if not (1 <= hour <= 12):
                continue
            if ampm == "pm" and hour < 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
        if 0 <= hour < 24 and 0 <= minute < 60:
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            return (target - now).total_seconds()
    return None


# ---- provider quota ---------------------------------------------------------------------------------
QUOTA_CACHE_SECONDS = 120
QUOTA_FAIL_TTL = 20
_FAMILIES = ("gemini", "claude", "gpt")


def _extract_quota_groups(data: object) -> list[dict] | None:
    if not isinstance(data, dict):
        return None
    command = data.get("command")
    if not isinstance(command, dict):
        return None
    inner = command.get("data")
    if not isinstance(inner, dict):
        return None
    groups = inner.get("groups")
    if isinstance(groups, list) and groups:
        return groups
    return None


def antigravity_quota(exe: list[str]) -> list[dict] | None:
    """Antigravity's quota groups — `agy -p /quota --output-format json` — without spending quota.
    Each group: {name, description, buckets: [{window, remaining_fraction, reset_time}]}."""
    try:
        proc = subprocess_supervisor.run_captured([*exe, "-p", "/quota", "--output-format", "json"], timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    stdout = (proc.stdout or "").strip()
    if not stdout:
        return None
    for raw_line in reversed(stdout.splitlines()):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        groups = _extract_quota_groups(data)
        if groups:
            return groups
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    return _extract_quota_groups(data)


def group_of(model: str, groups: list[dict]) -> dict | None:
    """The quota group a model belongs to ('Gemini Models': Gemini Flash, Gemini Pro; 'Claude and GPT models'…)."""
    m = (model or "").lower()
    family = next((f for f in _FAMILIES if m.startswith(f)), None)
    if not family:
        return None
    for g in groups or []:
        if family in f"{g.get('name', '')} {g.get('description', '')}".lower():
            return g
    return None


def exhausted_until(group: dict | None, limit: float = 0.001) -> float | None:
    """When a used-up quota group is usable again (the latest reset among its buckets at or below
    ``limit``), else None. After a real quota error a small ``limit`` (e.g. 10%) is used: the
    provider rounds, and the nearly empty bucket is the one that stopped the request."""
    if not group:
        return None
    resets = []
    for b in group.get("buckets") or []:
        if (b.get("remaining_fraction") or 0) <= limit and b.get("reset_time"):
            try:
                resets.append(datetime.fromisoformat(b["reset_time"].replace("Z", "+00:00")).timestamp())
            except ValueError:
                continue
    return max(resets) if resets else None


# ---- one model call --------------------------------------------------------------------------------
@dataclass
class Reply:
    text: str = ""
    tokens_in: int = 0       # includes cache_write_in (all non-cache-read input tokens)
    cached_tokens: int = 0
    tokens_out: int = 0
    cached_in: int = 0
    cache_write_in: int = 0  # subset of tokens_in written to prompt cache (metadata; do not add to tokens_in)
    cost_usd: float | None = None
    cost_unknown: bool = False
    seconds: float = 0.0
    failure: str = ""        # "", quota, rate, auth, blocked, budget, error, stopped
    message: str = ""
    wait: float | None = None
    tools_used: list = field(default_factory=list)
    truncated: bool = False
    finish_reason: str = ""


def _reply_from_api(r: api_engine.ApiReply) -> Reply:
    cached = r.cached_in or r.cached_tokens
    cache_write = max(0, int(getattr(r, "cache_write_in", 0) or 0))
    return Reply(
        text=r.text,
        tokens_in=r.tokens_in + cache_write,
        tokens_out=r.tokens_out,
        cached_tokens=cached,
        cached_in=cached,
        cache_write_in=cache_write,
        cost_usd=r.cost_usd,
        cost_unknown=r.cost_unknown,
        seconds=r.seconds,
        failure=r.failure,
        message=r.message,
        wait=r.wait,
        truncated=bool(getattr(r, "truncated", False)),
        finish_reason=str(getattr(r, "finish_reason", "") or ""),
    )


@dataclass(frozen=True)
class ModelEligibility:
    """Result of checking whether a model may currently be scheduled."""
    eligible: bool
    reason: str = ""
    wait: float = 0.0

    def __bool__(self) -> bool:
        return self.eligible


@dataclass(frozen=True)
class BlockRecovery:
    """Typed outcome of ``Runner._after_block()``: next chunks, permanent refusal, or deferred."""
    action: Literal["chunks", "blocked", "deferred"]
    chunks: list[dict] = field(default_factory=list)
    reason: str = ""

    @property
    def deferred(self) -> bool:
        return self.action == "deferred"

    @property
    def blocked(self) -> bool:
        return self.action == "blocked"

    def __bool__(self) -> bool:
        return bool(self.chunks)

    def __len__(self) -> int:
        return len(self.chunks)

    def __iter__(self):
        return iter(self.chunks)

    def __getitem__(self, index):
        return self.chunks[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, BlockRecovery):
            return (self.action, self.chunks, self.reason) == (other.action, other.chunks, other.reason)
        if isinstance(other, list):
            return self.action != "deferred" and self.chunks == other
        return NotImplemented


def _probe_cli_flags(engine: str, exe: list[str]) -> tuple[str, ...]:
    """Return supported minimal-harness CLI flags for ``engine``/``exe``, probed once via ``--help``."""
    groups = _FLAG_GROUPS.get(engine)
    if not groups or not exe:
        return ()
    key = (engine, tuple(exe))
    with _CLI_FLAGS_LOCK:
        if key in _CLI_FLAGS_CACHE:
            rejected = _CLI_REJECTED_FLAGS.get(key, set())
            return () if rejected and any(f in rejected for f in _CLI_FLAGS_CACHE[key]) else _CLI_FLAGS_CACHE[key]
    help_text = ""
    try:
        proc = subprocess_supervisor.run_captured(
            [*exe, "--help"],
            timeout=10,
        )
        if proc.returncode == 0:
            help_text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    except (OSError, subprocess.SubprocessError):
        help_text = ""
    found: list[str] = []
    if help_text:
        for group in groups:
            for flag_name, flag_args in group:
                if re.search(rf"(?:^|[\s,/=]){re.escape(flag_name)}(?=$|[\s,/=])", help_text, re.M):
                    found.extend(flag_args)
                    break
    result = tuple(found)
    with _CLI_FLAGS_LOCK:
        _CLI_FLAGS_CACHE[key] = result
        rejected = _CLI_REJECTED_FLAGS.get(key, set())
        return () if rejected and any(f in rejected for f in result) else result


def _reject_cli_flags(engine: str, exe: list[str], flags: tuple[str, ...] | list[str]) -> None:
    if not flags:
        return
    key = (engine, tuple(exe))
    with _CLI_FLAGS_LOCK:
        _CLI_REJECTED_FLAGS.setdefault(key, set()).update(flags)


def _is_unknown_flag_error(text: str) -> bool:
    return bool(text and _UNKNOWN_FLAG_RE.search(text))


def _split_prompt(prompt: str | prompts.PromptParts, system_prompt: str = "") -> tuple[str, str, str]:
    """Return ``(static, batch, combined)`` from either a plain string or ``PromptParts``."""
    if isinstance(prompt, prompts.PromptParts):
        static = prompt.static
        batch = "\n\n".join(p for p in (prompt.shared, prompt.batch) if p)
        combined = prompt.combined
    else:
        static = system_prompt or ""
        batch = prompt
        if static:
            combined = "\n\n".join(p for p in (static, batch) if p)
            if not combined.endswith("\n"):
                combined += "\n"
        else:
            combined = batch
    return static, batch, combined


def _extract_token_counts(tokens: dict) -> tuple[int, int, int]:
    """Extract ``(uncached_in, cached_in, tokens_out)`` from a Gemini CLI token counter dict."""
    if not isinstance(tokens, dict):
        return 0, 0, 0
    if tokens.get("input") is not None:
        uncached_in = int(tokens["input"] or 0)
    elif tokens.get("input_tokens") is not None:
        uncached_in = int(tokens["input_tokens"] or 0)
    elif tokens.get("prompt") is not None:
        uncached_in = int(tokens["prompt"] or 0)
    else:
        uncached_in = 0
    cached_in = int(tokens.get("cached") or 0)

    if tokens.get("output") is not None:
        base_out = int(tokens["output"] or 0)
    elif tokens.get("output_tokens") is not None:
        base_out = int(tokens["output_tokens"] or 0)
    elif tokens.get("candidates") is not None:
        base_out = int(tokens["candidates"] or 0)
    else:
        base_out = 0
    tokens_out = base_out + int(tokens.get("thoughts") or 0)
    return uncached_in, cached_in, tokens_out


def _extract_antigravity_usage(u: dict) -> tuple[int, int, int]:
    """Extract ``(uncached_in, cached_in, tokens_out)`` from an Antigravity ``result.usage`` dict."""
    if not isinstance(u, dict) or not u:
        return 0, 0, 0
    raw_in = int(u.get("input_tokens") or 0)
    cache_create = int(u.get("cache_creation_input_tokens") or 0)
    cache_read = int(u.get("cache_read_input_tokens") or 0)
    if cache_read > 0:
        # Anthropic-style usage: input_tokens excludes cache_read_input_tokens and cache_creation_input_tokens.
        cached_in = cache_read
        uncached_in = raw_in + cache_create
    else:
        cached_in = int(u.get("cached_input_tokens") or u.get("cached_tokens") or 0)
        # Subtract cached_in only when raw_in includes it (OpenAI/Gemini-style total input counter).
        uncached_in = (raw_in - cached_in) if (cached_in and raw_in >= cached_in) else raw_in
        uncached_in += cache_create
    tokens_out = int(u.get("output_tokens") or 0) + int(u.get("thinking_tokens") or 0)
    return uncached_in, cached_in, tokens_out


def _extract_usage(ev: dict) -> tuple[int, int, int]:
    """Extract ``(uncached_in, cached_in, tokens_out)`` from Claude Code flat ``usage`` or Gemini CLI nested ``stats.models``."""
    u = ev.get("usage")
    if isinstance(u, dict) and u:
        cached_in = int(u.get("cache_read_input_tokens") or 0)
        uncached_in = (int(u.get("input_tokens") or 0)
                       + int(u.get("cache_creation_input_tokens") or 0))
        tokens_out = int(u.get("output_tokens") or 0)
        return uncached_in, cached_in, tokens_out
    stats = ev.get("stats")
    if not isinstance(stats, dict):
        return 0, 0, 0
    models = stats.get("models")
    if isinstance(models, dict) and models:
        total_in = 0
        total_cached = 0
        total_out = 0
        for model_data in models.values():
            if not isinstance(model_data, dict):
                continue
            tok = model_data.get("tokens")
            if isinstance(tok, dict):
                ti, ci, to = _extract_token_counts(tok)
                total_in += ti
                total_cached += ci
                total_out += to
            else:
                ti, ci, to = _extract_token_counts(model_data)
                total_in += ti
                total_cached += ci
                total_out += to
        if total_in or total_cached or total_out:
            return total_in, total_cached, total_out
    return _extract_token_counts(stats)


def _seconds_until_midnight(now: datetime | None = None) -> float:
    now = now or datetime.now()
    next_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1.0, (next_day - now).total_seconds())


def _is_priced_api_model(model: str) -> bool:
    """Return True when ``model`` is a valid ``api:<provider>:<name>`` with known per-token rates."""
    try:
        provider, model_name = api_engine.parse(model)
    except ValueError:
        return False
    return api_engine.price_for(provider, model_name) is not None


def _is_unpriced_api_model(model: str | None) -> bool:
    """Return True when ``model`` is an ``api:`` model without a bundled price entry."""
    m = (model or "").strip()
    if not api_engine.is_api(m):
        return False
    return not _is_priced_api_model(m)


def _parse_api_models_setting(raw: str | list[str] | None) -> list[str]:
    if raw is None:
        return []
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out: list[str] = []
    for item in items:
        m = str(item or "").strip()
        if api_engine.is_api(m) and m not in out:
            out.append(m)
    return out


def _unpriced_api_models(models: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for m in models:
        if _is_unpriced_api_model(m) and m not in out:
            out.append(m)
    return out


def _unpriced_budget_reason(models: list[str], lim_proj_cost: float) -> str:
    label = ", ".join(models)
    verb = "is" if len(models) == 1 else "are"
    return (
        f"Unpriced API model ({label}) {verb} not in prices.json and cannot run with a project USD budget "
        f"(${lim_proj_cost:.2f}). Pick a priced model or switch to a token cap in Settings."
    )


def _unpriced_cap_message(model: str, lim_proj_cost: float) -> str:
    return (
        f"Blocked unpriced API model {model} while project USD cap (${lim_proj_cost:.2f}) is active — "
        f"pick a priced model, set a token cap, or clear the USD cap in Settings"
    )


def api_spend(conn) -> dict:
    """Daily and cumulative project spend recorded for ``engine = 'api'``."""
    rows = conn.execute(
        "SELECT model, "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN tokens_in + tokens_out + cached_in ELSE 0 END), 0), "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN cost_usd ELSE 0.0 END), 0.0), "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN unpriced_tokens ELSE 0 END), 0), "
        "COALESCE(SUM(tokens_in + tokens_out + cached_in), 0), "
        "COALESCE(SUM(cost_usd), 0.0), "
        "COALESCE(SUM(unpriced_tokens), 0), "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN calls ELSE 0 END), 0), "
        "COALESCE(SUM(calls), 0), "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN failures ELSE 0 END), 0), "
        "COALESCE(SUM(failures), 0) "
        "FROM usage WHERE engine='api' GROUP BY model"
    ).fetchall()
    today_tokens = 0
    today_cost = 0.0
    today_unpriced = 0
    project_tokens = 0
    project_cost = 0.0
    project_unpriced = 0
    has_unknown_cost = False
    today_has_unknown_cost = False
    for row in rows:
        model = str(row[0] or "")
        t_tok = int(row[1] or 0)
        t_cost = float(row[2] or 0.0)
        t_unp = int(row[3] or 0)
        p_tok = int(row[4] or 0)
        p_cost = float(row[5] or 0.0)
        p_unp = int(row[6] or 0)
        t_calls = int(row[7] or 0)
        p_calls = int(row[8] or 0)
        t_failures = int(row[9] or 0)
        p_failures = int(row[10] or 0)
        today_tokens += t_tok
        today_cost += t_cost
        project_tokens += p_tok
        project_cost += p_cost
        model_unpriced = (not api_engine.is_api(model)) or _is_unpriced_api_model(model)
        eff_p_unp = max(p_unp, p_tok) if model_unpriced else p_unp
        eff_t_unp = max(t_unp, t_tok) if model_unpriced else t_unp
        project_unpriced += eff_p_unp
        today_unpriced += eff_t_unp
        if eff_p_unp > 0 or (model_unpriced and (p_tok > 0 or p_calls > p_failures)):
            has_unknown_cost = True
        if eff_t_unp > 0 or (model_unpriced and (t_tok > 0 or t_calls > t_failures)):
            today_has_unknown_cost = True
    return {
        "today_tokens": today_tokens,
        "today_cost": today_cost,
        "today_unpriced_tokens": today_unpriced,
        "project_tokens": project_tokens,
        "project_cost": project_cost,
        "project_unpriced_tokens": project_unpriced,
        "has_unknown_cost": has_unknown_cost,
        "unknown_cost_tokens": project_unpriced,
        "today_has_unknown_cost": today_has_unknown_cost,
        "today_unknown_cost_tokens": today_unpriced,
    }


def budget_status(conn, settings: dict, api_models: list[str] | None = None) -> dict:
    """Evaluate API-only daily/project token and USD caps against recorded usage."""
    lim_day = max(0, int(settings.get("budget_tokens_day") or 0))
    lim_proj_tok = max(0, int(settings.get("budget_tokens_project") or 0))
    lim_proj_cost = max(0.0, float(settings.get("budget_cost_project") or 0.0))
    spend = api_spend(conn)
    has_unknown_cost = bool(spend["has_unknown_cost"])

    configured_api = (
        _parse_api_models_setting(settings.get("api_fallbacks", ""))
        if api_models is None
        else list(api_models)
    )
    unpriced_models = _unpriced_api_models(configured_api)
    unpriced_blocked = bool(lim_proj_cost > 0 and unpriced_models)
    unpriced_reason = _unpriced_budget_reason(unpriced_models, lim_proj_cost) if unpriced_blocked else ""

    reasons: list[str] = []
    project_hit = False
    day_hit = False
    if lim_proj_cost > 0 and spend["project_cost"] >= lim_proj_cost:
        project_hit = True
        reasons.append(
            f"Project API cost budget reached (${spend['project_cost']:.4f} / ${lim_proj_cost:.2f})"
        )
    elif lim_proj_cost > 0 and has_unknown_cost:
        project_hit = True
        reasons.append(
            f"Project API cost budget (${lim_proj_cost:.2f}) cannot be verified because "
            f"{spend['project_unpriced_tokens']:,} unpriced API tokens were recorded — "
            f"pick a priced model, set a token cap, or clear the USD cap in Settings"
        )
    if lim_proj_tok > 0 and spend["project_tokens"] >= lim_proj_tok:
        project_hit = True
        reasons.append(
            f"Project API token budget reached ({spend['project_tokens']:,} / {lim_proj_tok:,} tokens)"
        )
    if lim_day > 0 and spend["today_tokens"] >= lim_day:
        day_hit = True
        reasons.append(
            f"Daily API token budget reached ({spend['today_tokens']:,} / {lim_day:,} tokens)"
        )

    scope = "project" if project_hit else ("day" if day_hit else None)
    return {
        "blocked": bool(reasons),
        "scope": scope,
        "reason": reasons[0] if reasons else "",
        "reasons": reasons,
        "has_unknown_cost": has_unknown_cost,
        "unknown_cost_tokens": spend["unknown_cost_tokens"],
        "unpriced_models": unpriced_models,
        "unpriced_blocked": unpriced_blocked,
        "unpriced_reason": unpriced_reason,
        "limits": {
            "tokens_day": lim_day,
            "tokens_project": lim_proj_tok,
            "cost_project": lim_proj_cost,
        },
        "spend": spend,
    }


def build_command(engine: str, exe: list[str], model: str, prompt: str | prompts.PromptParts,
                  system_prompt: str = "",
                  extra_flags: tuple[str, ...] | list[str] | None = None,
                  system_md_path: Path | str | None = None) -> tuple[list[str], str, dict]:
    model = validate_model_id(model)
    env = dict(os.environ)
    static, batch, combined = _split_prompt(prompt, system_prompt)
    if engine == "antigravity":
        opt = _probe_cli_flags("antigravity", exe) if extra_flags is None else tuple(extra_flags)
        sys_flag = ""
        base_opt: list[str] = []
        for f in opt:
            if not sys_flag and f in ANTIGRAVITY_SYSTEM_PROMPT_FLAGS:
                sys_flag = f
            else:
                base_opt.append(f)
        cmd = [*exe, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
               *base_opt, "--print-timeout", f"{max(1, CALL_TIMEOUT // 60)}m"]
        if sys_flag and static and len(static) <= CLAUDE_SYSTEM_PROMPT_MAX_CHARS:
            cmd += [sys_flag, static]
            user_content = batch
        else:
            user_content = combined
        if model:
            cmd += ["--model", model]
        stdin = json.dumps({"event": "user", "message": {"content": user_content}}, ensure_ascii=False) + "\n"
    elif engine == "claude":
        if static and len(static) <= CLAUDE_SYSTEM_PROMPT_MAX_CHARS:
            sys_prompt = static
            stdin = batch + ("\n" if batch and not batch.endswith("\n") else "")
        else:
            sys_prompt = CLAUDE_SYSTEM
            stdin = combined
        cmd = [*exe, "-p", "--output-format", "stream-json", "--verbose", "--tools", "", "--system-prompt", sys_prompt,
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
        if model:
            cmd += ["--model", model]
    else:
        opt = _probe_cli_flags("gemini", exe) if extra_flags is None else tuple(extra_flags)
        cmd = [*exe, "-p", "Answer the request above.", "-o", "stream-json", *opt]
        if model:
            cmd += ["-m", model]
        env.pop("GEMINI_CLI_TRUST_WORKSPACE", None)
        if static and system_md_path is not None:
            Path(system_md_path).write_text(static, encoding="utf-8")
            env["GEMINI_SYSTEM_MD"] = str(system_md_path)
            stdin = batch + ("\n" if batch and not batch.endswith("\n") else "")
        else:
            env.pop("GEMINI_SYSTEM_MD", None)
            stdin = combined
    return cmd, stdin, env


def _run_cli_once(engine: str, exe: list[str], model: str, prompt: str | prompts.PromptParts, cwd: Path,
                  stop: threading.Event, on_proc, system_prompt: str,
                  extra_flags: tuple[str, ...] | list[str] | None) -> tuple[Reply, str]:
    temp_dir = tempfile.TemporaryDirectory(prefix=f"localie-{engine}-")
    try:
        work_dir = Path(temp_dir.name) / "cwd"
        work_dir.mkdir()
        run_cwd = str(work_dir)
        system_md_path = (Path(temp_dir.name) / "system.md") if engine == "gemini" else None
        try:
            cmd, stdin, env = build_command(
                engine, exe, model, prompt,
                system_prompt=system_prompt,
                extra_flags=extra_flags,
                system_md_path=system_md_path,
            )
        except ValueError as exc:
            return Reply(failure="error", message=str(exc)), ""
        started = time.time()
        reply = Reply()
        deltas: list[str] = []
        raw: list[str] = []
        status_error = ""

        def _handle_line(line: str) -> None:
            nonlocal status_error
            line = line.strip()
            if not line:
                return
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                raw.append(line[:500])
                return
            if not isinstance(ev, dict):
                raw.append(line[:500])
                return
            if ev.get("event") == "step_update":                      # Antigravity
                su = ev.get("step_update")
                if su is None:
                    return
                if not isinstance(su, dict):
                    raw.append(line[:500])
                    return
                if su.get("step_type") == "agent_response":
                    delta = su.get("text_delta")
                    if isinstance(delta, str) and delta:
                        deltas.append(delta)
                    elif delta is not None and not isinstance(delta, str):
                        raw.append(line[:500])
                if su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
                    reply.tools_used.append(su.get("tool_name"))
                if su.get("state") == "ERROR":
                    raw.append(json.dumps(su)[:500])
            elif ev.get("event") == "result":
                r = ev.get("result")
                if r is None:
                    r = {}
                elif not isinstance(r, dict):
                    raw.append(line[:500])
                    return
                tok_in, cached_in, tok_out = _extract_antigravity_usage(r.get("usage") or {})
                reply.tokens_in += tok_in
                reply.cached_in += cached_in
                reply.cached_tokens += cached_in
                reply.tokens_out += tok_out
                if str(r.get("status") or "").upper() not in ("SUCCESS", ""):
                    status_error = str(r.get("error") or r.get("status"))
                else:
                    resp = r.get("response")
                    if isinstance(resp, str) and resp:
                        reply.text = resp
                    else:
                        if resp is not None and not isinstance(resp, str):
                            raw.append(line[:500])
                        reply.text = "".join(deltas)
            elif ev.get("event") == "error":
                status_error = json.dumps(ev)[:800]
            elif ev.get("type") == "assistant":                        # Claude Code
                msg = ev.get("message")
                if msg is None:
                    return
                if not isinstance(msg, dict):
                    raw.append(line[:500])
                    return
                content = msg.get("content")
                if content is None:
                    return
                if not isinstance(content, list):
                    raw.append(line[:500])
                    return
                for c in content:
                    if not isinstance(c, dict):
                        raw.append(line[:500])
                        continue
                    if c.get("type") == "text":
                        text = c.get("text", "")
                        if isinstance(text, str):
                            deltas.append(text)
                        else:
                            raw.append(line[:500])
                    elif c.get("type") == "tool_use":
                        reply.tools_used.append(c.get("name") or "tool")
            elif ev.get("type") == "result":
                tok_in, cached_in, tok_out = _extract_usage(ev)
                reply.tokens_in += tok_in
                reply.cached_in += cached_in
                reply.cached_tokens += cached_in
                reply.tokens_out += tok_out
                if ev.get("is_error") or ev.get("status") == "error":
                    status_error = str(ev.get("result") or ev.get("error") or "error")
                else:
                    if "result" in ev and isinstance(ev["result"], str):
                        reply.text = ev["result"]
                    elif not reply.text:
                        reply.text = "".join(deltas)
            elif ev.get("type") == "message" and ev.get("role") == "assistant":   # Gemini CLI
                content = ev.get("content")
                if isinstance(content, str):
                    deltas.append(content)
                elif content is not None:
                    raw.append(line[:500])
            elif ev.get("type") == "tool_use":                                   # Gemini CLI
                reply.tools_used.append(ev.get("tool_name") or ev.get("name") or "tool")
            elif ev.get("type") == "error":
                status_error = json.dumps(ev)[:800]

        try:
            returncode, timed_out = subprocess_supervisor.run_streaming(
                cmd,
                stdin_text=stdin,
                cwd=run_cwd,
                env=env,
                timeout=CALL_TIMEOUT + CALL_TIMEOUT_GRACE,
                stop=stop,
                on_proc=on_proc,
                on_line=_handle_line,
                wait_grace=WAIT_GRACE,
            )
        except OSError as exc:
            return Reply(failure="error", message=f"could not start {ENGINES[engine]}: {exc}"), ""

        if not reply.text and deltas:
            joined = "".join(deltas)
            if not status_error or (
                joined.strip()
                and joined.strip() not in status_error
                and not _is_unknown_flag_error(joined)
            ):
                reply.text = joined
        reply.seconds = time.time() - started
        if stop.is_set() and (returncode != 0 or not reply.text.strip()):
            reply.failure = "stopped"  # cut off; an answer that did arrive is kept and used
            return reply, ""
        if timed_out and not status_error:
            status_error = f"{ENGINES[engine]} timed out after {CALL_TIMEOUT + CALL_TIMEOUT_GRACE}s"
        blob = " ".join([status_error, *raw[-20:]])
        if returncode != 0 or status_error:
            reply.failure = classify_failure(blob)
            reply.message = (status_error or " ".join(raw[-5:]) or f"exit code {returncode}")[:600]
            reply.wait = parse_wait(blob)
        return reply, blob
    finally:
        temp_dir.cleanup()


def call_model(engine: str, exe: list[str], model: str, prompt: str | prompts.PromptParts, cwd: Path,
               stop: threading.Event, on_proc=lambda p: None, system_prompt: str = "") -> Reply:
    opt = _probe_cli_flags(engine, exe) if engine in _FLAG_GROUPS else ()
    reply, blob = _run_cli_once(engine, exe, model, prompt, cwd, stop, on_proc, system_prompt, extra_flags=opt)
    if opt and reply.failure and not reply.text.strip() and not stop.is_set() and _is_unknown_flag_error(blob):
        _reject_cli_flags(engine, exe, opt)
        reply, _ = _run_cli_once(engine, exe, model, prompt, cwd, stop, on_proc, system_prompt, extra_flags=())
    return reply


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    subprocess_supervisor.terminate_tree(proc)


# ---- the runner -----------------------------------------------------------------------------------
def _setting_text(settings: dict, key: str) -> str | None:
    raw = settings.get(key)
    return None if raw is None else (str(raw).strip() or None)


def _call_with_supported_kwargs(fn, *args, **kwargs):
    if not kwargs:
        return fn(*args)
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


class Runner:
    def __init__(self, folder: Path, exe_override: dict[str, list[str]] | None = None):
        self.folder = Path(folder)
        self.slug = self.folder.name
        self.exe_override = exe_override or {}
        self.lock = threading.RLock()
        self.claim_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.draining = threading.Event()   # graceful stop: finish running batches, take no new ones
        self.ready = threading.Event()      # the project's guides are in place: lanes may take batches
        self.wake_event = threading.Event()
        self._wake_cond = threading.Condition()
        self._wake_seq = 0
        self._settings_cache: tuple[tuple, dict] | None = None
        self._model_warnings: set[tuple] = set()
        self.started = 0                    # batches taken this session (for "stop after N batches")
        self.threads: list[threading.Thread] = []
        self._active_lanes: int = 0
        self.procs: dict[int, subprocess.Popen] = {}
        self.lanes: dict[int, dict] = {}
        self.held: set[str] = set()
        self.log_lines: deque = deque(maxlen=1500)
        self.seq = 0
        self.session = {"batches": 0, "saved": 0, "tokens_in": 0, "tokens_out": 0,
                        "cached_in": 0, "cost_usd": 0.0, "calls": 0, "quota_hits": 0}
        self._budget_logged: str | None = None
        self._unpriced_logged: dict[str, str] = {}
        self._api_reservations: dict[int, dict] = {}
        self._api_reservation_seq: int = 0
        self._api_saturation_gate: dict[str, int | float | None] = {
            "tokens_day": None,
            "tokens_project": None,
            "cost_usd": None,
        }
        self._api_recent_out: deque[int] = deque(maxlen=16)
        self._glossary_shared_prefix: str | None = None
        self.consecutive_errors = 0
        state = self._load()
        self.enabled = bool(state.get("enabled"))
        self.config = {**DEFAULT_CONFIG, **state.get("config", {})}
        self.pauses: dict[str, float] = {m: float(t) for m, t in state.get("pauses", {}).items() if float(t) > time.time()}
        raw_budget_paused = state.get("budget_paused")
        self._budget_paused: set[str] = (
            {m for m in raw_budget_paused if isinstance(m, str) and m in self.pauses}
            if isinstance(raw_budget_paused, list)
            else set()
        )
        # model -> {"size": lines per translation batch that this model handles, "clean": clean batches in a row}
        self.review_done_said = False
        self.batch_sizes: dict[str, dict] ={m: dict(v) for m, v in (state.get("batch_sizes") or {}).items()}
        self.quota_streak: dict[str, int] = {}
        self.recovering: dict[str, int | None] = {k: None for k in self.pauses}  # model -> lane testing it after a pause
        self._recovering_groups: dict[str, set[str]] = {}  # model -> quota-group sibling keys paused together
        self.quota: dict | None = None
        self.quota_lock = threading.Lock()
        self.unexported = 0
        self.last_export = time.time()
        self.export_thread: threading.Thread | None = None
        self.status = state.get("status", "stopped") if self.enabled else "stopped"
        self.message = state.get("message", "")
        self._read_log_tail()

    # ---- persistence ------------------------------------------------------------------------
    def _conn(self):
        return db.pooled(self.folder / "localie.db")

    def _load(self) -> dict:
        with self._conn() as conn:
            return db.get_meta(conn, "runner", {}) or {}

    def _save(self) -> None:
        with self.lock:
            state = {"enabled": self.enabled, "config": self.config, "pauses": self.pauses,
                     "budget_paused": sorted(self._budget_paused),
                     "batch_sizes": self.batch_sizes, "status": self.status,
                     "message": self.message, "updated_at": db.now()}
        with self._conn() as conn:
            db.set_meta(conn, "runner", state)

    def _usage(self, engine: str, model: str, **counts) -> None:
        with self._conn() as conn:
            db.add_usage(conn, engine, model, **counts)

    def log(self, text: str, level: str = "info") -> None:
        with self.lock:
            self.seq += 1
            stamp = datetime.now()
            self.log_lines.append({"seq": self.seq, "t": stamp.strftime("%H:%M:%S"), "level": level, "text": text})
        try:
            logs = self.folder / "logs"
            logs.mkdir(exist_ok=True)
            path = logs / "runner.log"
            if path.exists() and path.stat().st_size > 5_000_000:
                path.replace(logs / "runner.old.log")
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"{stamp:%Y-%m-%d %H:%M:%S}\t{level}\t{text}\n")
        except OSError:
            pass

    def _read_log_tail(self) -> None:
        path = self.folder / "logs" / "runner.log"
        if not path.is_file():
            return
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]:
                parts = line.split("\t", 2)
                if len(parts) == 3:
                    self.seq += 1
                    self.log_lines.append({"seq": self.seq, "t": parts[0][11:], "level": parts[1], "text": parts[2]})
        except OSError:
            pass

    # ---- control -------------------------------------------------------------------------------
    def running(self) -> bool:
        return any(t.is_alive() for t in self.threads)

    def _validate_config(self, base: dict, incoming: dict | None = None) -> dict:
        """Merge ``incoming`` onto a copy of ``base``, validate engine/CLI, and normalize fields.

        Must be called outside ``self.lock`` so ``engine_command`` never runs under the lock.
        """
        cfg = {**DEFAULT_CONFIG, **base}
        if incoming:
            cfg.update({k: v for k, v in incoming.items() if k in DEFAULT_CONFIG})
        engine = cfg["engine"]
        if engine not in ENGINES:
            raise ValueError(f"unknown engine {engine}")
        if not (self.exe_override.get(engine) or engine_command(engine)):
            raise FileNotFoundError(f"{ENGINES[engine]} is not installed")
        raw_phases = cfg.get("phases")
        if isinstance(raw_phases, str):
            raw_phases = [raw_phases]
        elif not isinstance(raw_phases, (list, tuple, set)):
            raw_phases = []
        cfg["phases"] = [p for p in raw_phases if p in PHASES] or ["translate"]
        cfg["lanes"] = max(1, min(6, int(cfg.get("lanes") or 1)))
        raw_fallbacks = cfg.get("fallback_models")
        if isinstance(raw_fallbacks, str):
            cfg["fallback_models"] = [m.strip() for m in raw_fallbacks.split(",") if m.strip()]
        elif isinstance(raw_fallbacks, (list, tuple)):
            cfg["fallback_models"] = list(raw_fallbacks)
        return cfg

    def start(self, config: dict | None = None, resumed: bool = False) -> dict:
        with self.lock:
            was_running = self.running()
            if was_running:
                if not config:
                    already_running = True
                    base_cfg = None
                else:
                    already_running = False
                    base_cfg = dict(self.config)
            else:
                already_running = False
                base_cfg = dict(DEFAULT_CONFIG) if config else dict(self.config)
        if already_running:
            return self.info()
        candidate = self._validate_config(base_cfg, config)
        live_models = self._live_antigravity_models(engine=candidate["engine"])
        live_updated = False
        no_models = False
        with self.lock:
            if self.running():
                if was_running:
                    self.config = candidate
                    self._model_warnings.clear()
                    self._unpriced_logged.clear()
                    self._settings_cache = None
                    live_updated = True
                else:
                    already_running = True
            else:
                self.config = candidate
                self._model_warnings.clear()
                self._unpriced_logged.clear()
                cfg = self.config
                self._settings_cache = None         # settings saved just before Start apply at once
                phase_models = {p: self._models(p, live_models=live_models) for p in cfg["phases"]}
                if not any(phase_models.values()):
                    self.threads = []
                    self.lanes = {}
                    no_models = True
                else:
                    self.enabled = True
                    self.status = "running"
                    self.message = ""
                    self.stop_event = threading.Event()
                    self.draining = threading.Event()
                    self.ready = threading.Event()      # set by lane 0 once the project's guides are in place
                    self.wake_event = threading.Event()
                    self._wake_cond = threading.Condition()
                    self._wake_seq = 0
                    self._settings_cache = None         # settings saved just before Start apply at once
                    self.session = {"batches": 0, "saved": 0, "tokens_in": 0, "tokens_out": 0,
                                    "cached_in": 0, "cost_usd": 0.0, "calls": 0, "quota_hits": 0}
                    self._budget_logged = None
                    self._unpriced_logged.clear()
                    self._api_reservations.clear()
                    self._api_reservation_seq = 0
                    self._clear_api_saturation_gate()
                    self._api_recent_out.clear()
                    self._glossary_shared_prefix = None
                    self.started = 0
                    self.consecutive_errors = 0
                    self.held = set()
                    self.lanes = {}
                    self.threads = [threading.Thread(target=self._lane, args=(i,), name=f"runner-{self.slug}-{i}", daemon=True)
                                    for i in range(cfg["lanes"])]
                    shown = self._models("translate", live_models=live_models) or next((ms for ms in phase_models.values() if ms), [])
                    models = ", ".join(m or "default" for m in shown)
                    limit = int(cfg.get("max_batches") or 0)
                    self.log(f"{'Resumed after restart' if resumed else 'Started'}: {ENGINES[cfg['engine']]} ({models}), "
                             f"{cfg['lanes']} lane(s), work: {', '.join(cfg['phases'])}"
                             f"{f', stop after {limit} batch(es)' if limit else ''}.", "ok")
                    self._active_lanes = 0
                    for t in self.threads:  # started under the lock: a second click cannot start a second set of lanes
                        self._active_lanes += 1
                        try:
                            t.start()
                        except Exception:
                            self._active_lanes = max(0, self._active_lanes - 1)
                            raise
        if already_running:
            return self.info()
        if live_updated:
            self._save()
            self._wake()
            shown = self._models("translate", live_models=live_models) or next(
                (ms for p in candidate["phases"] if (ms := self._models(p, live_models=live_models))),
                [],
            )
            models = ", ".join(m or "default" for m in shown) or "none"
            limit = int(candidate.get("max_batches") or 0)
            self.log(
                f"Updated config: {ENGINES[candidate['engine']]} ({models}), "
                f"{candidate['lanes']} lane(s), work: {', '.join(candidate['phases'])}"
                f"{f', stop after {limit} batch(es)' if limit else ''}.",
                "info",
            )
            return self.info()
        if no_models:
            self._finish("error", self._no_models_message(), "error")
            return self.info()
        self._save()
        try:
            jobs.resume_pending_glossary_propagation(self.folder, self.slug)
        except Exception:
            log.debug("Could not resume pending glossary propagation for %s", self.slug, exc_info=True)
        return self.info()

    def stop(self, now: bool = False, reason: str = "") -> dict:
        """Gracefully (default): take no new batches and stop when the current ones are saved.
        ``now``: also cut off requests in flight (their finished lines are still kept)."""
        if not now:
            with self.lock:
                self.enabled = False
                self.draining.set()
                if self.running():
                    self.status, self.message = "stopping", reason or "Finishing the current batches, then stopping."
                else:
                    self.status, self.message = "stopped", reason or "Stopped."
            self._wake()
            self._save()
            self.log(self.message, "warn")
            return self.info()
        with self.lock:
            self.enabled = False
            self.status = "stopped"
            self.message = reason or "Stopped now by you."
            self.draining.set()
            self.stop_event.set()
            procs = list(self.procs.values())
        self._wake()
        for p in procs:
            _kill(p)
        self._save()
        self.log(self.message + " Requests in flight were cut off; finished lines are kept.", "warn")
        return self.info()

    def _wake(self) -> None:
        with self._wake_cond:
            self._wake_seq += 1
            self.wake_event.set()
            self._wake_cond.notify_all()

    def resume_now(self) -> dict:
        """Forget quota pauses and wake sleeping lanes immediately."""
        with self.quota_lock:
            self.quota = None
        with self.lock:
            self.pauses.clear()
            self.recovering.clear()
            self._recovering_groups.clear()
            self._budget_paused.clear()
            self._unpriced_logged.clear()
            self._clear_api_saturation_gate()
        self._wake()
        self._save()
        self.log("Pauses cleared by you; trying again now.", "warn")
        return self.info()

    def _no_new_work(self) -> str | None:
        """Why this runner should not take another batch, if it should not."""
        if self.draining.is_set():
            return "draining"
        limit = int(self.config.get("max_batches") or 0)
        if limit and self.started >= limit:
            return "limit"
        return None

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        with self._wake_cond:
            if self.wake_event.is_set():
                self.wake_event.clear()
                return
            seq = self._wake_seq
        while not (self.stop_event.is_set() or self.draining.is_set()):
            rem = end - time.monotonic()
            if rem <= 0:
                break
            with self._wake_cond:
                if self._wake_seq != seq or self.wake_event.is_set():
                    self.wake_event.clear()
                    break
                self._wake_cond.wait(min(0.25, rem))
                if self._wake_seq != seq or self.wake_event.is_set():
                    self.wake_event.clear()
                    break

    def _wrap_up(self) -> None:
        """Called by the last lane to leave: set the final status if nothing else did."""
        with self.lock:
            if self.status in ("done", "error") or (self.stop_event.is_set() and self.status == "stopped"):
                return
            limit = int(self.config.get("max_batches") or 0)
            if self.draining.is_set():
                self.status, self.message = "stopped", "Stopped after finishing the current batches."
            elif limit and self.started >= limit:
                self.status, self.message = "stopped", f"Finished the requested {limit} batch(es)."
            else:
                return
            self.enabled = False
        self._save()
        self.log(self.message, "ok")

    def _finish(self, status: str, message: str, level: str = "ok") -> None:
        with self.lock:
            self.enabled = False
            self.status = status
            self.message = message
            self.stop_event.set()
        self._wake()
        self._save()
        self.log(message, level)

    # ---- models & pauses -------------------------------------------------------------------------
    def _settings(self) -> dict:
        """The project's settings. Lanes ask constantly, so project.json is parsed again only when the file
        has changed (modification time, size, or inode); a setting saved in the GUI applies at the next question."""
        cached = self._settings_cache
        try:
            stamp, config = read_project_config(self.folder, cached[0] if cached else None)
            if config is not None:
                data = config.get("settings", {})
                if cached is not None:
                    with self.lock:
                        self._model_warnings.clear()
                        self._unpriced_logged.clear()
                cached = self._settings_cache = (stamp, data)
        except (OSError, ValueError):
            return cached[1] if cached else {}
        return cached[1]

    def _default_model(self, settings: dict | None = None) -> str:
        s = self._settings() if settings is None else settings
        return s.get(f"{self.config['engine']}_model", "") or ""

    def _default_fallbacks(self, settings: dict | None = None) -> list[str]:
        s = self._settings() if settings is None else settings
        raw = s.get(f"{self.config['engine']}_fallbacks", "") or ""
        return [m.strip() for m in raw.split(",") if m.strip()]

    def _api_fallbacks(self, settings: dict | None = None) -> list[str]:
        """API models (``api:<provider>:<model>``) that take over when the CLI models cannot work: out of
        quota, or refused by the CLI's safety filter. None when the project is set to "CLI only"."""
        s = self._settings() if settings is None else settings
        if s.get("cli_only"):
            return []
        return [m.strip() for m in str(s.get("api_fallbacks") or "").split(",") if api_engine.is_api(m.strip())]

    def _no_models_message(self, settings: dict | None = None) -> str:
        s = self._settings() if settings is None else settings
        if s.get("cli_only"):
            return (
                "No usable CLI models are configured for the selected work because 'CLI only' is enabled. "
                "Choose a CLI model or turn off 'CLI only' in Settings."
            )
        return "No usable models are configured for the selected work."

    def _warn_model_once(self, key: tuple, message: str) -> None:
        with self.lock:
            if key in self._model_warnings:
                return
            self._model_warnings.add(key)
        self.log(message, "warn")

    def _live_antigravity_models(self, engine: str | None = None) -> list[str]:
        """Resolve live Antigravity model IDs outside ``self.lock``, honoring ``self.exe_override``."""
        eng = self.config.get("engine") if engine is None else engine
        if eng != "antigravity":
            return []
        exe = self.exe_override.get("antigravity")
        if exe:
            try:
                params = inspect.signature(antigravity_models).parameters
                accepts_exe = "exe" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
            except (TypeError, ValueError):
                accepts_exe = False
            raw = antigravity_models(exe=exe) if accepts_exe else antigravity_models()
        else:
            raw = antigravity_models()
        return [m["id"] for m in raw if isinstance(m, dict) and m.get("id")]

    def _models(self, phase: str, settings: dict | None = None, live_models: list[str] | None = None) -> list[str]:
        """Models for ``phase`` in the order they are tried: the main model, its CLI fallbacks, then the
        API fallbacks. With "CLI only", API models are left out even when the user typed one."""
        s = self._settings() if settings is None else settings
        cli_only = bool(s.get("cli_only"))
        main = (
            ((self.config.get("review_model") or "").strip() if phase == "review" else "")
            or (self.config.get("model") or "").strip()
            or self._default_model(s).strip()
        )
        if live_models is not None:
            live_ids = list(live_models)
        elif self.config.get("engine") == "antigravity":
            live_ids = self._live_antigravity_models()
        else:
            live_ids = []
        live_set = set(live_ids)
        if live_set:
            first_live = live_ids[0]
            if not main:
                self._warn_model_once(
                    (phase, "blank", first_live),
                    f"No Antigravity model configured for {phase}; using live model '{first_live}'.",
                )
                main = first_live
            elif not api_engine.is_api(main) and main not in live_set:
                retired = main
                self._warn_model_once(
                    (phase, retired, first_live),
                    f"Configured Antigravity model '{retired}' is not in the live model list; falling back to '{first_live}'.",
                )
                main = first_live
        out: list[str] = [] if (cli_only and api_engine.is_api(main)) else [main]
        for m in [*(self.config.get("fallback_models") or self._default_fallbacks(s)), *self._api_fallbacks(s)]:
            m = m.strip()
            if not m or m in out or (cli_only and api_engine.is_api(m)):
                continue
            if live_set and not api_engine.is_api(m) and m not in live_set:
                self._warn_model_once(
                    (phase, "fallback", m),
                    f"Ignoring retired Antigravity fallback model '{m}' (not in the live model list).",
                )
                continue
            out.append(m)
        return out

    def _all_api_models(self, settings: dict | None = None, live_models: list[str] | None = None) -> list[str]:
        if live_models is None:
            live_models = self._live_antigravity_models()
        seen: list[str] = []
        for p in PHASES:
            for m in self._models(p, settings, live_models=live_models):
                if api_engine.is_api(m) and m not in seen:
                    seen.append(m)
        return seen

    def _reserved_spend(self) -> dict:
        """Aggregate active in-flight API budget reservations under ``self.lock``."""
        with self.lock:
            today_tokens = sum(int(r["tokens_day"]) for r in self._api_reservations.values())
            project_tokens = sum(int(r["tokens_project"]) for r in self._api_reservations.values())
            project_cost = sum(float(r["cost_usd"]) for r in self._api_reservations.values())
            in_flight = len(self._api_reservations)
            cost_unknown = any(bool(r["cost_unknown"]) for r in self._api_reservations.values())
        return {
            "today_tokens": today_tokens,
            "project_tokens": project_tokens,
            "project_cost": project_cost,
            "in_flight": in_flight,
            "cost_unknown": cost_unknown,
        }

    @staticmethod
    def _model_cost_unknown(model: str | None) -> bool:
        if not model or not api_engine.is_api(model):
            return False
        try:
            provider, model_name = api_engine.parse(model)
        except ValueError:
            return True
        return api_engine.price_for(provider, model_name) is None

    def _estimate_api_call(
        self,
        model: str,
        prompt: str | prompts.PromptParts,
        max_tokens: int | None = None,
    ) -> dict:
        """Conservative pre-call token and USD estimate for an API request."""
        if isinstance(prompt, prompts.PromptParts):
            total_chars = len(prompt.static) + len(prompt.shared) + len(prompt.dynamic)
            dynamic_chars = len(prompt.dynamic)
        else:
            text = str(prompt or "")
            total_chars = len(text)
            dynamic_chars = total_chars
        tokens_in = max(1, math.ceil(total_chars / 4.0))
        dynamic_out = math.ceil(dynamic_chars / 3.5) if dynamic_chars else 0
        with self.lock:
            recent = list(self._api_recent_out)
        recent_out = math.ceil(sum(recent) / len(recent)) if recent else 0
        tokens_out = max(API_RESERVATION_OUT_FLOOR, recent_out, dynamic_out)
        if max_tokens is not None and max_tokens > 0:
            tokens_out = min(tokens_out, int(max_tokens))
        total_tokens = tokens_in + tokens_out

        cost_usd: float | None = None
        try:
            provider, model_name = api_engine.parse(model)
        except ValueError:
            cost_usd = None
        else:
            cost_usd = api_engine.calculate_cost(provider, model_name, tokens_in, tokens_out)
        cost_unknown = cost_usd is None
        return {
            "model": model,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "tokens_day": total_tokens,
            "tokens_project": total_tokens,
            "cost_usd": 0.0 if cost_unknown else float(cost_usd),
            "cost_unknown": cost_unknown,
        }

    def _clear_api_saturation_gate(self) -> None:
        """Reset recorded minimum rejected reservation estimates (call under ``self.lock``)."""
        self._api_saturation_gate["tokens_day"] = None
        self._api_saturation_gate["tokens_project"] = None
        self._api_saturation_gate["cost_usd"] = None

    def _is_reservation_saturated(self, budget: dict, model: str | None = None) -> bool:
        """Return True when active in-flight reservations currently saturate a configured API cap."""
        lim = budget["limits"]
        committed = budget["spend"]
        with self.lock:
            reserved = self._reserved_spend()
            gate = dict(self._api_saturation_gate)
        if reserved["in_flight"] <= 0:
            return False
        if lim["cost_project"] > 0 and (reserved["cost_unknown"] or self._model_cost_unknown(model)):
            return True
        if lim["cost_project"] > 0:
            if committed["project_cost"] + reserved["project_cost"] >= lim["cost_project"]:
                return True
            min_cost = gate["cost_usd"]
            if min_cost is not None and committed["project_cost"] + reserved["project_cost"] + min_cost > lim["cost_project"] + 1e-12:
                return True
        if lim["tokens_project"] > 0:
            if committed["project_tokens"] + reserved["project_tokens"] >= lim["tokens_project"]:
                return True
            min_proj_tok = gate["tokens_project"]
            if min_proj_tok is not None and committed["project_tokens"] + reserved["project_tokens"] + min_proj_tok > lim["tokens_project"]:
                return True
        if lim["tokens_day"] > 0:
            if committed["today_tokens"] + reserved["today_tokens"] >= lim["tokens_day"]:
                return True
            min_day_tok = gate["tokens_day"]
            if min_day_tok is not None and committed["today_tokens"] + reserved["today_tokens"] + min_day_tok > lim["tokens_day"]:
                return True
        return False

    def _apply_budget_status(self, status: dict, settings: dict, live_models: list[str] | None = None) -> None:
        """Update committed-cap pause state and logging without holding ``self.lock`` during I/O."""
        api_models = self._all_api_models(settings, live_models=live_models)
        save_needed = False
        log_msg = ""
        with self.lock:
            before_budget_paused = set(self._budget_paused)
            if status["blocked"]:
                if status["scope"] == "day":
                    until_ts = time.time() + _seconds_until_midnight()
                    for m in api_models:
                        existing = self.pauses.get(m, 0)
                        if existing >= until_ts and m not in self._budget_paused:
                            continue
                        if existing < until_ts - 60:
                            save_needed = True
                        self.pauses[m] = max(existing, until_ts)
                        self.recovering[m] = None
                        self._budget_paused.add(m)
                else:
                    now = time.time()
                    for m in api_models:
                        if self.pauses.get(m, 0) > now and m not in self._budget_paused:
                            continue
                        self._budget_paused.add(m)
                if self._budget_logged != status["reason"]:
                    self._budget_logged = status["reason"]
                    suffix = ("API models paused until local midnight."
                              if status["scope"] == "day"
                              else "API models paused until you raise the cap in Settings.")
                    log_msg = f"{status['reason']} — {suffix}"
            else:
                if self._budget_paused:
                    for m in self._budget_paused:
                        if m in self.pauses:
                            self.pauses.pop(m, None)
                            save_needed = True
                        self.recovering.pop(m, None)
                        self._recovering_groups.pop(m, None)
                    self._budget_paused.clear()
                self._budget_logged = None
            if self._budget_paused != before_budget_paused:
                save_needed = True
        if save_needed:
            self._save()
        if log_msg:
            self.log(log_msg, "warn")

    def _check_budget(self, settings: dict | None = None, live_models: list[str] | None = None) -> dict:
        """Check API-only budget caps and pause/unpause configured ``api:`` models accordingly."""
        s = self._settings() if settings is None else settings
        with self._conn() as conn:
            status = budget_status(conn, s)
        self._apply_budget_status(status, s, live_models=live_models)
        return status

    def _reserve_api_budget(
        self,
        model: str,
        prompt: str | prompts.PromptParts,
        settings: dict | None = None,
        max_tokens: int | None = None,
    ) -> tuple[int | None, str, bool]:
        """Atomically check committed + reserved API spend under ``self.lock`` and record a reservation.

        Returns ``(reservation_id, reason, saturated)``. When ``reservation_id`` is None and
        ``saturated`` is True, committed spend is still below all caps and only in-flight
        reservations saturate the remaining headroom.
        """
        s = self._settings() if settings is None else settings
        est = self._estimate_api_call(model, prompt, max_tokens=max_tokens)
        blocked_status: dict | None = None
        unpause_status: dict | None = None
        with self.lock:
            with self._conn() as conn:
                status = budget_status(conn, s)
            if status["blocked"]:
                blocked_status = status
            else:
                if self._budget_paused:
                    unpause_status = status
                reserved = self._reserved_spend()
                lim = status["limits"]
                committed = status["spend"]
                admit = False
                if reserved["in_flight"] == 0:
                    admit = True
                else:
                    cost_serial = lim["cost_project"] > 0 and (est["cost_unknown"] or reserved["cost_unknown"])
                    cost_ok = (
                        lim["cost_project"] <= 0
                        or committed["project_cost"] + reserved["project_cost"] + est["cost_usd"] <= lim["cost_project"] + 1e-12
                    )
                    proj_tok_ok = (
                        lim["tokens_project"] <= 0
                        or committed["project_tokens"] + reserved["project_tokens"] + est["tokens_project"] <= lim["tokens_project"]
                    )
                    day_tok_ok = (
                        lim["tokens_day"] <= 0
                        or committed["today_tokens"] + reserved["today_tokens"] + est["tokens_day"] <= lim["tokens_day"]
                    )
                    admit = (not cost_serial) and cost_ok and proj_tok_ok and day_tok_ok
                if admit:
                    self._api_reservation_seq += 1
                    call_id = self._api_reservation_seq
                    self._api_reservations[call_id] = {
                        "model": model,
                        "tokens_day": est["tokens_day"],
                        "tokens_project": est["tokens_project"],
                        "cost_usd": est["cost_usd"],
                        "cost_unknown": est["cost_unknown"],
                    }
                    if unpause_status is None:
                        return call_id, "", False
                    admitted_id: int | None = call_id
                else:
                    if not cost_ok:
                        prev_cost = self._api_saturation_gate["cost_usd"]
                        self._api_saturation_gate["cost_usd"] = (
                            est["cost_usd"] if prev_cost is None else min(prev_cost, est["cost_usd"])
                        )
                    if not proj_tok_ok:
                        prev_proj = self._api_saturation_gate["tokens_project"]
                        self._api_saturation_gate["tokens_project"] = (
                            est["tokens_project"] if prev_proj is None else min(prev_proj, est["tokens_project"])
                        )
                    if not day_tok_ok:
                        prev_day = self._api_saturation_gate["tokens_day"]
                        self._api_saturation_gate["tokens_day"] = (
                            est["tokens_day"] if prev_day is None else min(prev_day, est["tokens_day"])
                        )
                    admitted_id = None
        if blocked_status is not None:
            self._apply_budget_status(blocked_status, s)
            return None, blocked_status["reason"], False
        if unpause_status is not None:
            self._apply_budget_status(unpause_status, s)
        if admitted_id is not None:
            return admitted_id, "", False
        return None, "API budget headroom is currently reserved by in-flight requests.", True

    def _release_api_reservation(self, call_id: int) -> None:
        with self.lock:
            removed = self._api_reservations.pop(call_id, None) is not None
            if removed:
                self._clear_api_saturation_gate()
        if removed:
            self._wake()

    def refresh_budget(self) -> dict:
        """Reload settings from disk and re-evaluate budget caps immediately."""
        with self.lock:
            self._settings_cache = None
            self._unpriced_logged.clear()
            self._clear_api_saturation_gate()
        status = self._check_budget()
        self._wake()
        return status

    def _is_model_eligible(
        self,
        model: str,
        *,
        settings: dict | None = None,
        budget: dict | None = None,
        now: float | None = None,
    ) -> ModelEligibility:
        """Evaluate pause state, cli_only, budget caps, unpriced API caps, reservations, and API availability."""
        s = self._settings() if settings is None else settings
        if api_engine.is_api(model):
            if bool(s.get("cli_only")):
                return ModelEligibility(False, "cli_only", 0.0)
            b = self._check_budget(s) if budget is None else budget
            if b["blocked"]:
                wait = _seconds_until_midnight() if b.get("scope") == "day" else 0.0
                return ModelEligibility(False, "budget", wait)
            lim_proj_cost = max(0.0, float(s.get("budget_cost_project") or 0.0))
            if lim_proj_cost > 0 and not _is_priced_api_model(model):
                return ModelEligibility(False, "unpriced", 0.0)
            if self._is_reservation_saturated(b, model=model):
                return ModelEligibility(False, "saturated", API_RESERVATION_WAIT)
            if not api_engine.available(model):
                return ModelEligibility(False, "unavailable", 0.0)
        check_now = time.time() if now is None else now
        key = model or "default"
        with self.lock:
            until = self.pauses.get(key, 0)
        if until > check_now:
            return ModelEligibility(False, "paused", until - check_now)
        return ModelEligibility(True)

    def _select_candidates(
        self,
        phase: str,
        settings: dict,
        *,
        live_models: list[str] | None = None,
        lane: int | None = None,
        require_available: bool = False,
        exclude: set[str] | None = None,
    ) -> dict:
        """Evaluate candidate models for ``phase`` with shared budget, pricing, reservation, and pause guardrails.

        When ``lane`` is provided (batch picking), enforces and claims ``self.recovering`` probe ownership.
        When ``require_available`` is True (interactive single-call picking), checks CLI executable and API key
        availability without mutating ``self.recovering``.
        """
        if live_models is None:
            live_models = self._live_antigravity_models()
        budget = self._check_budget(settings, live_models=live_models)
        models = self._models(phase, settings, live_models=live_models)
        lim_proj_cost = max(0.0, float(settings.get("budget_cost_project") or 0.0))
        engine = self.config.get("engine") or "antigravity"
        exe = (self.exe_override.get(engine) or engine_command(engine)) if require_available else None
        api_avail: dict[str, bool] = {}
        if require_available:
            for m in models:
                if api_engine.is_api(m) and m not in api_avail:
                    api_avail[m] = bool(api_engine.available(m))
        now = time.time()
        unpriced_logs: list[str] = []
        unpriced_skipped = False
        unpriced_reason = ""
        blocked_reason = ""
        reservation_saturated = False
        paused_waits: list[tuple[str, float]] = []
        waits: list[float] = []
        selected: tuple[str, str, list[str] | None] | None = None
        cli_probing = False
        probing_group: set[str] = set()

        with self.lock:
            for m in models:
                key = m or "default"
                if exclude and key in exclude:
                    continue
                if api_engine.is_api(m):
                    if lane is not None and cli_probing:
                        continue
                    if budget["blocked"]:
                        if not blocked_reason:
                            blocked_reason = str(budget.get("reason") or "")
                        if budget.get("scope") == "day":
                            waits.append(_seconds_until_midnight())
                        continue
                    if lim_proj_cost > 0 and not _is_priced_api_model(m):
                        unpriced_skipped = True
                        msg = _unpriced_cap_message(m, lim_proj_cost)
                        if not unpriced_reason:
                            unpriced_reason = msg
                        if self._unpriced_logged.get(m) != msg:
                            self._unpriced_logged[m] = msg
                            unpriced_logs.append(msg)
                        continue
                    if self._is_reservation_saturated(budget, model=m):
                        reservation_saturated = True
                        waits.append(API_RESERVATION_WAIT)
                        continue
                    if require_available and not api_avail.get(m, False):
                        continue
                    call_engine = "api"
                    call_exe = None
                else:
                    if require_available and not exe:
                        continue
                    call_engine = engine
                    call_exe = exe
                until = self.pauses.get(key, 0)
                if until > now:
                    wait_s = until - now
                    paused_waits.append((key, wait_s))
                    waits.append(wait_s)
                    continue
                if lane is not None:
                    if not api_engine.is_api(m) and key in probing_group:
                        waits.append(5.0)
                        continue
                    if key in self.recovering:
                        owner = self.recovering[key]
                        if owner not in (None, lane):
                            if not api_engine.is_api(m):
                                cli_probing = True
                                probing_group.update(self._recovery_group_members(key, models))
                            waits.append(5.0)  # another lane is testing whether the quota is back
                            continue
                        self.recovering[key] = lane
                selected = (m, call_engine, call_exe)
                break

        for msg in unpriced_logs:
            self.log(f"{msg}.", "warn")
        return {
            "selected": selected,
            "models": models,
            "budget": budget,
            "waits": waits,
            "paused_waits": paused_waits,
            "unpriced_skipped": unpriced_skipped,
            "unpriced_reason": unpriced_reason,
            "blocked_reason": blocked_reason,
            "reservation_saturated": reservation_saturated,
        }

    def _pick(self, phase: str, lane: int | None = None, settings: dict | None = None,
              check_quota: bool = True, live_models: list[str] | None = None) -> tuple[str | None, float]:
        """The first usable model for ``phase``. With ``lane`` (about to start a batch): after a pause,
        only one lane may test a model until that test succeeds, and the provider's quota is checked first."""
        s = self._settings() if settings is None else settings
        if live_models is None:
            live_models = self._live_antigravity_models()
        if lane is not None and check_quota:
            self._check_quota(phase, settings=s, live_models=live_models)
        res = self._select_candidates(phase, s, live_models=live_models, lane=lane, require_available=False)
        if res["selected"] is not None:
            return res["selected"][0], 0.0
        if not res["models"]:
            return None, 0.0
        if res["waits"]:
            return None, min(res["waits"])
        budget = res["budget"]
        if (budget["blocked"] and budget["scope"] == "project") or res["unpriced_skipped"]:
            return None, 0.0
        return None, 60.0

    def _recovery_group_members(self, key: str, pool: list[str] | None = None) -> set[str]:
        """Resolve tracked quota-group siblings for ``key``, falling back to cached ``self.quota`` (no I/O)."""
        members: set[str] = {key}
        tracked = self._recovering_groups.get(key)
        if tracked:
            members.update(tracked)
        groups = (self.quota or {}).get("groups")
        if groups and not api_engine.is_api(key):
            grp = group_of(key, groups)
            if grp is not None:
                candidates = set(self.recovering) | set(self.quota_streak)
                if pool:
                    candidates.update((m or "default") for m in pool)
                for cand in candidates:
                    if not api_engine.is_api(cand) and group_of(cand, groups) is grp:
                        members.add(cand)
        return members

    def _pause(self, model: str, seconds: float, why: str, group: list[str] | None = None,
               touch_recovering: bool = True) -> None:
        """Pause ``model`` (and the other models of its quota ``group``). Several lanes reporting the
        same quota stop count once."""
        until_ts = time.time() + seconds
        keys = sorted({(m or "default") for m in (group or [model])})
        released_probe = False
        with self.lock:
            fresh = [k for k in keys if self.pauses.get(k, 0) < until_ts - 60]
            budget_changed = False
            group_keys = set(keys) if (touch_recovering and len(keys) > 1) else None
            for k in keys:
                existing = self.pauses.get(k, 0)
                if until_ts >= existing and k in self._budget_paused:
                    self._budget_paused.discard(k)
                    budget_changed = True
                self.pauses[k] = max(existing, until_ts)
                if touch_recovering:
                    if self.recovering.get(k) is not None:
                        released_probe = True
                    self.recovering[k] = None
                    if group_keys is not None:
                        self._recovering_groups[k] = set(group_keys)
        if released_probe:
            self._wake()
        if not fresh and not budget_changed:
            return
        self._save()
        if not fresh:
            return
        until = datetime.now() + timedelta(seconds=seconds)
        self.log(f"{why} — {', '.join(keys)} paused until {until:%H:%M} ({_human(seconds)}).", "warn")

    def _recovered(self, model: str) -> None:
        key = model or "default"
        with self.lock:
            members = self._recovery_group_members(key)
            for k in members:
                self.recovering.pop(k, None)
                self._recovering_groups.pop(k, None)
                self.quota_streak[k] = 0
        self._wake()

    # ---- provider quota (Antigravity reports it exactly) ------------------------------------------
    def quota_status(self, force: bool = False) -> dict | None:
        if self.config.get("engine") != "antigravity":
            return None
        if not self.quota_lock.acquire(blocking=force):
            q = self.quota
            return q if q and q.get("groups") else None
        try:
            q = self.quota
            now_mono = time.monotonic()
            if q is None:
                fresh = False
            elif "expires" in q:
                fresh = now_mono < q["expires"]
            else:
                fetched = q.get("fetched")
                fresh = fetched is not None and (time.time() - fetched) < QUOTA_CACHE_SECONDS
            if force or not fresh:
                exe = self.exe_override.get("antigravity") or engine_command("antigravity")
                groups = antigravity_quota(exe) if exe else None
                now_mono = time.monotonic()
                if groups:
                    self.quota = {"groups": groups, "fetched": time.time(), "expires": now_mono + QUOTA_CACHE_SECONDS}
                else:
                    prev = self.quota
                    if prev and prev.get("groups"):
                        self.quota = {
                            "groups": prev["groups"],
                            "fetched": prev.get("fetched"),
                            "expires": now_mono + QUOTA_FAIL_TTL,
                        }
                    else:
                        self.quota = {"groups": [], "fetched": None, "expires": now_mono + QUOTA_FAIL_TTL}
            return self.quota if self.quota and self.quota.get("groups") else None
        finally:
            self.quota_lock.release()

    def _configured_models(self, settings: dict | None = None, live_models: list[str] | None = None) -> set[str]:
        s = self._settings() if settings is None else settings
        if live_models is None:
            live_models = self._live_antigravity_models()
        return {m for p in PHASES for m in self._models(p, s, live_models=live_models)}

    def _quota_group(self, model: str, configured: set[str] | None = None,
                     settings: dict | None = None, live_models: list[str] | None = None) -> tuple[dict | None, list[str]]:
        """The provider's quota group for ``model`` and the configured models that share it."""
        if api_engine.is_api(model):
            return None, [model]
        q = self.quota_status()
        if not q:
            return None, [model]
        group = group_of(model, q["groups"])
        if not group:
            return None, [model]
        if configured is None:
            configured = self._configured_models(settings, live_models=live_models)
        configured = {m for m in configured if not api_engine.is_api(m)}
        return group, sorted(m for m in configured if group_of(m, q["groups"]) is group) or [model]

    def _check_quota(self, phase: str, settings: dict | None = None, live_models: list[str] | None = None) -> None:
        """Pause models whose quota group the provider reports as used up (no request is spent)."""
        s = self._settings() if settings is None else settings
        if live_models is None:
            live_models = self._live_antigravity_models()
        configured: set[str] | None = None
        for m in self._models(phase, s, live_models=live_models):
            if api_engine.is_api(m):
                continue
            if self.pauses.get(m or "default", 0) > time.time():
                continue
            if configured is None:
                configured = self._configured_models(s, live_models=live_models)
            group, members = self._quota_group(m, configured=configured, settings=s, live_models=live_models)
            until = exhausted_until(group) if group else None
            if until and until > time.time():
                self._pause(m, until - time.time() + QUOTA_MARGIN, f"{group['name']}: quota used up (reported by Antigravity)",
                            group=members)

    # ---- batch size that follows the model ----------------------------------------------------------
    def _batch_ceiling(self, settings: dict | None = None) -> int:
        s = self._settings() if settings is None else settings
        return int(self.config.get("batch_units") or 0) or int(s.get("batch_units") or 300)

    def _batch_size(self, model: str | None, settings: dict | None = None) -> int:
        """Lines per translation batch for ``model``: the configured size, or less after replies that lost
        their place or came back short (a long numbered answer is where models skip lines)."""
        ceiling = self._batch_ceiling(settings)
        with self.lock:
            rec = self.batch_sizes.get(model or "default")
        return max(1, min(ceiling, int(rec["size"]))) if rec else ceiling

    def _adapt_batch_size(self, model: str | None, sent: int, back: int, slipped: bool,
                          char_capped: bool = False, truncated: bool = False) -> None:
        """After a translation batch's first answer: ``sent`` lines asked, ``back`` answered, ``slipped`` when
        the answers had to be moved back to their lines, ``char_capped`` when the batch saturated ``batch_chars``.
        Halve the size immediately after a slip or severe shortfall (< 80%); for minor shortfalls (80%–95%) shrink
        by 0.75x after two consecutive misses (not below ``BATCH_MIN``); after ``BATCH_CLEAN`` full (or char-capped)
        batches without any, grow a quarter towards the setting."""
        key = model or "default"
        ceiling = self._batch_ceiling()
        with self.lock:
            rec = self.batch_sizes.get(key) or {"size": ceiling, "clean": 0}
            size = max(1, min(ceiling, int(rec["size"])))
            prev_strikes = int(rec.get("strikes", 0))
            new, clean, strikes = size, int(rec.get("clean", 0)), prev_strikes
            if slipped or (sent >= 20 and back < 0.80 * sent):
                new, clean, strikes = max(min(BATCH_MIN, size), size // 2), 0, 0
            elif sent >= 20 and back < 0.95 * sent:
                clean = 0
                strikes += 1
                if strikes >= 2:
                    new, strikes = max(min(BATCH_MIN, size), size * 3 // 4), 0
            elif truncated:
                clean = 0
            elif sent >= 0.8 * size or (char_capped and sent >= 20):      # a short non-capped tail says nothing
                strikes = 0
                clean += 1
                if clean >= BATCH_CLEAN and size < ceiling:
                    new, clean = min(ceiling, -(-size * 5 // 4)), 0
            if new == ceiling and clean == 0 and strikes == 0 and key not in self.batch_sizes:
                return                    # nothing learned yet: keep the record empty
            entry = {"size": new, "clean": clean}
            if strikes:
                entry["strikes"] = strikes
            self.batch_sizes[key] = entry
        if new != size:
            why = ("a reply lost its place" if slipped else f"a reply answered {back} of {sent} lines") if new < size \
                else f"{BATCH_CLEAN} clean batches in a row"
            self.log(f"Batch size for {key}: {size} → {new} lines ({why}).", "warn" if new < size else "info")
            self._save()
        elif strikes != prev_strikes:
            self._save()

    def _review_floor(self, project: Project, settings: dict | None = None) -> int:
        """The lowest risk score a review batch takes now (the "review_share" setting, riskiest first)."""
        if risk.ensure(project.conn, expansion=project.lang.expansion):
            self.log("Scored every translation by how likely it is wrong (once per project).")
        s = self._settings() if settings is None else settings
        share = int(s.get("review_share", 20) or 0)
        floor = risk.review_floor(project.conn, share)
        if floor > 100:
            with self.lock:
                should_log = not self.review_done_said
                self.review_done_said = True
            if should_log:
                self.log(f"Review: nothing more to do — the riskiest {share}% of the translations have been looked at, "
                         "or no other translation shows a warning sign. Raise “Share to review” in Settings "
                         "(100 reviews everything).")
        return floor

    # ---- work selection ---------------------------------------------------------------------------
    @staticmethod
    def _min_positive_wait(waits: Iterable[float]) -> float:
        """Return the shortest positive wait across candidate checks, or ``0.0`` when none are positive."""
        positive = [w for w in waits if w > 0]
        return min(positive) if positive else 0.0

    def _next(self, project: Project, lane: int, settings: dict | None = None,
              live_models: list[str] | None = None) -> tuple:
        """(task_row, phase, wait, model) — unfinished batches of this runner first, then new work by phase.
        ``wait`` > 0 means there may be work but its models are paused."""
        waits: list[float] = []
        with self.lock:
            if self._no_new_work():
                return None, None, 0.0, None
        s = self._settings() if settings is None else settings
        if live_models is None:
            live_models = self._live_antigravity_models()
        phases_to_check = list(self.config["phases"])
        for t in tasks.open_runner_tasks(project):
            if t["kind"] not in phases_to_check:
                phases_to_check.append(t["kind"])
        for phase in phases_to_check:
            self._check_quota(phase, settings=s, live_models=live_models)
        pending_workspace: tuple[str, str, list, set[str], str | None] | None = None
        with self.claim_lock:
            with self.lock:
                if self._no_new_work():
                    return None, None, 0.0, None
            for t in tasks.open_runner_tasks(project):
                with self.lock:
                    if t["id"] in self.held:
                        continue
                model, w = self._pick(t["kind"], lane, settings=s, check_quota=False, live_models=live_models)
                if model is None:
                    waits.append(w)
                    continue
                with self.lock:
                    if t["id"] in self.held or self._no_new_work():
                        self._release_probe(model, lane)
                        continue
                    self.held.add(t["id"])
                    self.started += 1
                return t, t["kind"], 0.0, model
            for phase in self.config["phases"]:
                model, w = self._pick(phase, lane, settings=s, check_quota=False, live_models=live_models)
                if model is None:
                    waits.append(w)
                    continue
                size = self._batch_size(model, settings=s) if phase == "translate" else (int(self.config.get("batch_units") or 0) or None)
                with self.lock:
                    if self._no_new_work():
                        self._release_probe(model, lane)
                        return None, None, 0.0, None
                agent_name = f"runner:{self.config['engine']}/{model or 'default'}"
                if phase == "glossary":
                    info = tasks.claim_glossary(
                        project, agent=agent_name, max_units=size, commands=False, max_attempts=MAX_ATTEMPTS
                    )
                    if info:
                        with self.lock:
                            self.held.add(info["id"])
                            self.started += 1
                        return project.conn.execute("SELECT * FROM tasks WHERE id=?", (info["id"],)).fetchone(), phase, 0.0, model
                else:
                    min_risk = self._review_floor(project, settings=s) if phase == "review" else 0
                    claimed = tasks._claim_db(
                        project,
                        kind=phase,
                        unit_kind=(self.config.get("unit_kind") or None) if phase == "translate" else None,
                        agent=agent_name,
                        max_units=size,
                        max_attempts=MAX_ATTEMPTS,
                        min_risk=min_risk,
                    )
                    if claimed:
                        task_id, picked, hashes = claimed
                        with self.lock:
                            self.held.add(task_id)
                            self.started += 1
                        pending_workspace = (task_id, phase, picked, hashes, model)
                        break
                self._release_probe(model, lane)
        if pending_workspace is not None:
            task_id, phase, picked, hashes, model = pending_workspace
            try:
                tasks._finalize_claim(project, task_id, phase, picked, hashes, commands=False)
            except Exception:
                with self.lock:
                    self.held.discard(task_id)
                    self.started = max(0, self.started - 1)
                self._release_probe(model, lane)
                raise
            return project.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone(), phase, 0.0, model
        return None, None, self._min_positive_wait(waits), None

    def _release_probe(self, model: str | None, lane: int) -> None:
        released = False
        with self.lock:
            key = model or "default"
            if self.recovering.get(key) == lane:
                self.recovering[key] = None
                released = True
        if released:
            self._wake()

    # ---- lane loop -----------------------------------------------------------------------------
    def _lane(self, lane: int) -> None:
        project: Project | None = None
        self.lanes[lane] = {"state": "starting", "task": None, "model": None, "since": db.now()}
        try:
            project = Project(self.folder)
            if lane == 0:
                self._prepare(project)
            else:
                while not (self.ready.is_set() or self.stop_event.is_set() or self.draining.is_set()):
                    self.ready.wait(1)
            while not self.stop_event.is_set():
                settings = self._settings()
                if lane == 0:
                    self.maybe_export(settings=settings)  # 'interval' mode exports on a timer
                if self._no_new_work():
                    break  # stopping gracefully or batch limit reached; running batches finish in other lanes
                live_models = self._live_antigravity_models()
                if not any(self._models(p, settings, live_models=live_models) for p in self.config["phases"]):
                    self._finish("error", self._no_models_message(settings), "error")
                    break
                phase_models = [self._pick(p, settings=settings, live_models=live_models) for p in self.config["phases"]]
                if all(m is None for m, _ in phase_models):
                    wait = self._min_positive_wait(w for _, w in phase_models)
                    if wait <= 0:
                        budget = self._check_budget(settings, live_models=live_models)
                        msg = budget["reason"] if budget["blocked"] else ""
                        if not msg:
                            lim_proj_cost = max(0.0, float(settings.get("budget_cost_project") or 0.0))
                            unpriced = [
                                m for p in self.config["phases"]
                                for m in self._models(p, settings, live_models=live_models)
                                if api_engine.is_api(m) and not _is_priced_api_model(m)
                            ]
                            if lim_proj_cost > 0 and unpriced:
                                msg = _unpriced_cap_message(unpriced[0], lim_proj_cost)
                        msg = msg or self._no_models_message(settings)
                        self._finish("stopped", msg, "warn")
                        break
                    with self.lock:
                        has_reserved = bool(self._api_reservations)
                        if not has_reserved:
                            self.status = "waiting"
                            self.message = f"All models are paused (see the log). Resuming at {datetime.now() + timedelta(seconds=wait):%H:%M}."
                    self.lanes[lane].update(state="waiting", task=None)
                    self._sleep(min(wait, 2.0) if has_reserved else min(wait + 1, 60))
                    continue
                task, phase, wait, model = self._next(project, lane, settings=settings, live_models=live_models)
                if task is None:
                    if self._no_new_work():
                        break
                    if wait > 0:  # work exists, but its models are paused or budget-reserved
                        with self.lock:
                            has_reserved = bool(self._api_reservations)
                        self.lanes[lane].update(state="waiting", task=None)
                        self._sleep(min(wait, 2.0) if has_reserved else min(wait + 1, 60))
                        continue
                    with self.lock:
                        busy = bool(self.held) or any(l.get("task") for i, l in self.lanes.items() if i != lane)
                    if not busy:
                        self._finish("done", "Nothing left to do for the selected work. Runner stopped.")
                        break
                    self.lanes[lane].update(state="idle", task=None)
                    self._sleep(15)
                    continue
                with self.lock:
                    if self.status != "running":
                        self.status, self.message = "running", ""
                try:
                    self._batch(project, lane, task, phase, model, live_models=live_models)
                finally:
                    with self.lock:
                        self.held.discard(task["id"])
                    self.lanes[lane].update(task=None)
        except Exception as exc:  # keep the runner honest about crashes
            self.log(f"Lane {lane + 1} crashed: {exc!r}", "error")
            self._finish("error", f"Stopped after an unexpected error: {exc}", "error")
        finally:
            if lane == 0:
                self.ready.set()
            self.lanes[lane].update(state="stopped", task=None)
            if project is not None:
                project.close()
            with self.lock:
                self._active_lanes = max(0, self._active_lanes - 1)
                last_lane = self._active_lanes == 0
            if last_lane:  # last lane out: final status, and export what is new if exports are automatic
                self._wrap_up()
                self.maybe_export(final=True)

    def _prepare(self, project: Project) -> None:
        """Before the first batch of a new project: have the model write the context guide (from a sample of
        the game's text) and the style rules for the target language when the project has none. Every batch
        prompt starts with both, so this is paid once and used by every later request."""
        try:
            try:
                todo = guides.missing(project) if self.config.get("auto_guides", True) else []
                if todo and project.conn.execute("SELECT 1 FROM units LIMIT 1").fetchone():
                    s = self._settings()
                    live_models = self._live_antigravity_models()
                    for what in todo:
                        if self.stop_event.is_set() or self.draining.is_set():
                            break
                        label = guides.LABEL[what]
                        reply, _model = self._call_with_failover(
                            "translate",
                            guides.prompt(project, what),
                            lane=0,
                            state=f"writing the {label}",
                            on_attempt=lambda m, lbl=label: self.log(
                                f"Writing the {lbl} for this project (once, with {m or 'default model'})…"
                            ),
                            settings=s,
                            live_models=live_models,
                        )
                        if reply is None:
                            break
                        if not reply.failure and guides.save(project, what, reply.text):
                            self.log(f"The {label} is written: read and edit it on the Context & style page.", "ok")
                        else:
                            self.log(f"The {label} could not be written ({reply.failure or 'no usable answer'}); "
                                     f"translating without it.", "warn")
            except Exception as exc:
                self.log(f"Preparing the guides failed: {exc!r}; translating without them.", "warn")
            self._prepare_fonts(project)
        finally:
            self.ready.set()

    def _prepare_fonts(self, project: Project) -> None:
        """Once per project before translation begins: scan the game's fonts and ask the AI agent to pick
        compatible replacements from Localie's catalog for any fonts missing target-language glyphs."""
        try:
            if not self.config.get("auto_fonts", True) or self.stop_event.is_set() or self.draining.is_set():
                return
            if project.config.get("game") != "generic":
                return
            if db.get_meta(project.conn, fontfix.PREPARED_META_KEY) or fontfix.saved_replacements(project):
                return
            game_dir = Path(project.settings.get("game_dir") or getattr(project.adapter, "manifest", {}).get("game_dir") or "")
            if not game_dir.is_dir():
                return
            self.lanes[0].update(state="checking game fonts", model=None)
            diagnostics: list[dict] = []
            missing = fontfix.scan_project_fonts(project, diagnostics=diagnostics)
            status = fontfix.scan_status(missing, diagnostics)

            def _diag_summary(items: list[dict]) -> str:
                parts = [d.get("message") or d.get("code") or "scan error" for d in items[:3]]
                if len(items) > 3:
                    parts.append(f"+{len(items) - 3} more")
                return "; ".join(parts)

            if not missing:
                if diagnostics:
                    self.log(
                        f"Font check incomplete ({status}): {_diag_summary(diagnostics)}; "
                        f"skipping cache so a later run can retry.",
                        "warn",
                    )
                    return
                db.set_meta(project.conn, fontfix.PREPARED_META_KEY,
                            {"at": db.now(), "used_ai": False, "model": "", "count": 0})
                self.log("Font check: all detected game fonts support the target script.")
                return
            def _call_ai(prompt: str) -> tuple[str, str]:
                reply, model = self._call_with_failover(
                    "translate",
                    prompt,
                    lane=0,
                    state="matching game fonts",
                    require_text=True,
                )
                if reply is not None and not reply.failure and reply.text:
                    return reply.text, model or ""
                return "", ""

            res = fontfix.match_with_ai(project, missing_fonts=missing, call_fn=_call_ai, diagnostics=diagnostics)
            how = f"AI ({res['model'] or 'default'})" if res.get("used_ai") else "style matching"
            if res.get("diagnostics"):
                self.log(
                    f"Font check ({res.get('scan_status') or status}): prepared {res.get('count', 0)} font repair(s) "
                    f"via {how}, but scan had warnings ({_diag_summary(res['diagnostics'])}); inspect on Game files.",
                    "warn",
                )
            else:
                self.log(f"Font check: prepared {res.get('count', 0)} font repair(s) via {how} "
                         f"(inspect on Game files).", "ok")
        except Exception as exc:
            self.log(f"Font check failed: {exc!r}; translating without automatic font repair.", "warn")

    def _glossary_decided_snapshot(self, project: Project) -> str:
        """Capture the decided-terms shared prefix once per run so sequential glossary chunks stay byte-identical."""
        with self.lock:
            if self._glossary_shared_prefix is not None:
                return self._glossary_shared_prefix
        snapshot = prompts.glossary_decided_section(project)
        with self.lock:
            if self._glossary_shared_prefix is None:
                self._glossary_shared_prefix = snapshot
            return self._glossary_shared_prefix

    def _prompt(self, project: Project, phase: str, round_no: int, chunk: list[int], ctx: dict, sources: dict,
                report: dict, manifest: dict, folder: Path) -> prompts.PromptParts:
        sub = {"remaining": [n for n in report["remaining"] if n in chunk],
               "errors": {n: e for n, e in report["errors"].items() if n in chunk}}
        current = {n: line.get("text") for n, line in report["lines"].items()} if phase != "glossary" else {}
        if phase == "translate":
            if all(n in report["remaining"] for n in chunk):
                chunk_ctx = self._chunk_ctx(project, ctx, chunk, sources) if len(chunk) < len(sources) else ctx
                return prompts.translate_prompt_parts(project, chunk_ctx, chunk, sources)
            return prompts.fix_prompt_parts(project, "translate", ctx, sub, sources, current)
        if phase == "review":
            if round_no == 0:
                flags = {n: json.loads(r["flags"] or "[]") for n, r in self._unit_rows(project, manifest).items()}
                return prompts.review_prompt_parts(project, ctx, chunk, sources, self._current_targets(folder), flags)
            return prompts.fix_prompt_parts(project, "review", ctx, sub, sources, current)
        if all(n in report["remaining"] for n in chunk):
            return prompts.glossary_prompt_parts(
                project,
                self._glossary_rows(project, manifest),
                chunk,
                decided_terms=self._glossary_decided_snapshot(project),
            )
        return prompts.fix_prompt_parts(project, "glossary", ctx, sub, sources, {})

    def _realign(self, project: Project, lane: int, order: list[int], updates: dict, text: str, sources: dict,
                 manifest: dict) -> dict:
        """A reply that skipped (or split) a line but kept counting: put its answers back on their lines."""
        extra = len(set(tasks.parse_reply(text)[0]) - set(order))
        fixed, slip = align.repair_reply(project, order, updates, extra, sources,
                                         {int(k): v for k, v in manifest["items"].items()})
        if slip:
            self.lanes[lane]["slipped"] = True      # read by _batch: this model's batches are too long for it
            what = f"skipped {slip['gap']}" if slip["gap"] > 0 else f"split or repeated {-slip['gap']}"
            if slip["moved"]:
                dropped = f"; {slip['dropped']} unclear ones are asked again" if slip["dropped"] else ""
                self.log(f"Lane {lane + 1}: the reply lost its place at line {slip['from']} (it {what} line(s) but kept "
                         f"counting) — moved {slip['moved']} answers back to their own lines{dropped}.", "warn")
            else:
                self.log(f"Lane {lane + 1}: the reply seems to have lost its place at line {slip['from']} (it {what} "
                         f"line(s) but kept counting) — {slip['dropped']} answers are asked again.", "warn")
        return fixed

    def _prepare_api_call(
        self,
        model: str,
        prompt: str | prompts.PromptParts,
        settings: dict,
        *,
        log_prefix: str = "",
        max_tokens: int | None = None,
    ) -> tuple[int | None, Reply | None]:
        """Enforce API-only policies (cli_only, unpriced cost cap, atomic budget reservation)."""
        if bool(settings.get("cli_only")):
            msg = f"Blocked API model {model} because 'CLI only' is enabled."
            self.log(f"{log_prefix}: {msg}" if log_prefix else msg, "warn")
            return None, Reply(failure="error", message=msg)
        lim_proj_cost = max(0.0, float(settings.get("budget_cost_project") or 0.0))
        if lim_proj_cost > 0 and not _is_priced_api_model(model):
            msg = _unpriced_cap_message(model, lim_proj_cost)
            self.log(f"{log_prefix}: {msg}." if log_prefix else f"{msg}.", "warn")
            return None, Reply(failure="budget", message=msg)
        reservation_id, reason, saturated = self._reserve_api_budget(
            model, prompt, settings=settings, max_tokens=max_tokens
        )
        if reservation_id is None:
            return None, Reply(failure="budget", message=reason, wait=API_RESERVATION_WAIT if saturated else None)
        return reservation_id, None

    def _record_call_usage(self, engine: str, model: str, reply: Reply, *, record_recent_out: bool = True) -> None:
        """Update in-memory session totals and persist per-day usage counts to SQLite."""
        cost = float(reply.cost_usd or 0.0)
        cached_val = reply.cached_in or reply.cached_tokens
        total_tokens = reply.tokens_in + reply.tokens_out + cached_val
        unpriced = total_tokens if (engine == "api" and reply.cost_unknown) else 0
        call_count = 0 if (reply.failure == "stopped" and total_tokens == 0) else 1
        with self.lock:
            self.session["calls"] += call_count
            self.session["tokens_in"] += reply.tokens_in
            self.session["cached_in"] += cached_val
            self.session["tokens_out"] += reply.tokens_out
            self.session["cost_usd"] += cost
            if engine == "api" and reply.tokens_out > 0 and record_recent_out:
                self._api_recent_out.append(int(reply.tokens_out))
        self._usage(
            engine,
            model,
            calls=call_count,
            tokens_in=reply.tokens_in,
            tokens_out=reply.tokens_out,
            cached_in=cached_val,
            cost_usd=cost,
            unpriced_tokens=unpriced,
            seconds=reply.seconds,
            failures=int(bool(reply.failure) and reply.failure not in ("stopped", "blocked")),
            quota_hits=int(reply.failure == "quota"),
        )

    def _record_failure_pause(
        self,
        reply: Reply,
        model: str,
        *,
        touch_recovering: bool = True,
        refresh_quota: bool = False,
        pause_cli_auth: bool = True,
    ) -> bool:
        """Record a pause for ``quota``, ``rate``, or ``auth`` failures consistently across batch and non-batch paths.

        Returns ``True`` when the failure was handled by recording (or observing) a pause.
        Set ``touch_recovering=False`` for interactive calls so batch-lane probe ownership is never mutated.
        """
        kind = reply.failure
        key = model or "default"
        if kind == "auth":
            if not pause_cli_auth and not api_engine.is_api(model):
                return False
            self._pause(
                model,
                24 * 3600,
                f"{key} cannot be used ({reply.message[:160]})",
                touch_recovering=touch_recovering,
            )
            return True
        if kind == "quota":
            with self.lock:
                if self.pauses.get(key, 0) > time.time():
                    return True  # another lane already reported this quota stop
                self.session["quota_hits"] += 1
                streak = self.quota_streak.get(key, 0) + 1
                self.quota_streak[key] = streak
            members = [model]
            if self.config.get("engine") == "antigravity" and not api_engine.is_api(model):
                if refresh_quota:
                    self.quota_status(force=True)
                group, members = self._quota_group(model)
                until = (exhausted_until(group) or exhausted_until(group, 0.10)) if group else None
                if until and until > time.time():
                    self._pause(
                        model,
                        until - time.time() + QUOTA_MARGIN,
                        f"Quota reached — {group['name']} refills at the time Antigravity reports",
                        group=members,
                        touch_recovering=touch_recovering,
                    )
                    return True
            wait = reply.wait + QUOTA_MARGIN if reply.wait is not None else min(3600, 600 * 2 ** (streak - 1))
            how = "reset time from the error" if reply.wait is not None else "no reset time given; backing off"
            self._pause(
                model,
                wait,
                f"Quota reached ({how}): {reply.message[:160]}",
                group=members,
                touch_recovering=touch_recovering,
            )
            return True
        if kind == "rate":
            wait = reply.wait + 5 if reply.wait is not None else 90
            self._pause(
                model,
                wait,
                f"Rate limited: {reply.message[:160]}",
                touch_recovering=touch_recovering,
            )
            return True
        return False

    def _call_with_failover(
        self,
        phase: str,
        prompt: str | prompts.PromptParts,
        *,
        lane: int = 0,
        state: str = "",
        on_attempt: Callable[[str], None] | None = None,
        settings: dict | None = None,
        live_models: list[str] | None = None,
        check_quota: bool = True,
        require_text: bool = False,
    ) -> tuple[Reply | None, str]:
        """Run a non-batch runner prompt with quota checks, candidate guardrails, pause recording, and fallback retries."""
        if self.stop_event.is_set() or self.draining.is_set():
            return None, ""
        s = self._settings() if settings is None else settings
        if live_models is None:
            live_models = self._live_antigravity_models()
        if check_quota:
            self._check_quota(phase, settings=s, live_models=live_models)
        engine = self.config["engine"]
        exe = self.exe_override.get(engine) or engine_command(engine)
        tried: set[str] = set()
        last_reply: Reply | None = None
        last_model = ""

        while not (self.stop_event.is_set() or self.draining.is_set()):
            sel = self._select_candidates(
                phase,
                s,
                live_models=live_models,
                lane=None,
                require_available=False,
                exclude=tried,
            )
            if sel["selected"] is None:
                break
            model, _call_engine, _call_exe = sel["selected"]
            model = (model or "").strip()
            key = model or "default"
            if not api_engine.is_api(model) and not exe:
                tried.add(key)
                continue
            if state and lane in self.lanes:
                self.lanes[lane].update(state=state, model=model)
            if on_attempt is not None:
                on_attempt(model)
            reply = self._call(lane, engine, exe, model, prompt, self.folder)
            last_reply = reply
            last_model = model
            if not reply.failure and (reply.text or not require_text):
                return reply, model
            if reply.failure in ("quota", "rate", "auth"):
                self._record_failure_pause(reply, model, touch_recovering=True, refresh_quota=False)
                tried.add(key)
                continue
            if reply.failure == "stopped":
                break
            tried.add(key)
        return last_reply, last_model

    def call_single(
        self,
        prompt: str | prompts.PromptParts,
        *,
        phase: str = "translate",
        settings: dict | None = None,
        timeout: float = 45.0,
        cwd: Path | None = None,
        max_tokens: int | None = None,
        cache_static: bool = True,
    ) -> tuple[Reply, str]:
        """Select an eligible model and execute a single interactive prompt with full runner guardrails.

        Uses a per-request ``threading.Event`` and timeout so interactive calls never mutate ``self.stop_event``,
        ``self.procs``, or batch-lane probe ownership in ``self.recovering``.
        """
        s = self._settings() if settings is None else settings
        cli_only = bool(s.get("cli_only"))
        lim_proj_cost = max(0.0, float(s.get("budget_cost_project") or 0.0))
        work_cwd = Path(cwd) if cwd is not None else self.folder
        req_timeout = max(0.1, float(timeout))
        deadline = time.monotonic() + req_timeout
        live_models = self._live_antigravity_models()
        tried: set[str] = set()
        last_reply: Reply | None = None
        last_model = ""
        attempt = 0

        while True:
            remaining = deadline - time.monotonic()
            if attempt > 0 and remaining <= 0:
                return Reply(
                    failure="stopped",
                    message=f"AI request timed out after {int(round(req_timeout))} seconds.",
                ), last_model

            sel = self._select_candidates(
                phase,
                s,
                live_models=live_models,
                lane=None,
                require_available=True,
                exclude=tried,
            )
            if sel["selected"] is None:
                if sel["blocked_reason"]:
                    return Reply(failure="budget", message=sel["blocked_reason"]), last_model
                if sel["unpriced_reason"]:
                    return Reply(failure="budget", message=sel["unpriced_reason"]), last_model
                if sel["reservation_saturated"]:
                    return Reply(
                        failure="budget",
                        message="API budget headroom is currently reserved by in-flight requests. Wait a moment and try again.",
                    ), last_model
                if last_reply is not None:
                    return last_reply, last_model
                if sel["paused_waits"]:
                    soonest = min(w for _, w in sel["paused_waits"])
                    return Reply(
                        failure="quota",
                        message=f"All configured AI models are currently paused (next available in {_human(soonest)}).",
                    ), ""
                if cli_only:
                    return Reply(
                        failure="error",
                        message=(
                            "No usable CLI model is available because 'CLI only' is enabled. "
                            "Configure a CLI agent (Antigravity, Claude Code, or Gemini CLI) or turn off 'CLI only' in Settings."
                        ),
                    ), ""
                return Reply(
                    failure="error",
                    message=(
                        "No AI model is available. Configure a CLI agent (Antigravity, Claude Code, or Gemini CLI) "
                        "or add an API key and API fallback model in Settings."
                    ),
                ), ""

            model, call_engine, call_exe = sel["selected"]
            model = (model or "").strip()
            call_timeout = req_timeout if attempt == 0 else max(0.1, deadline - time.monotonic())
            attempt += 1
            stop_ev = threading.Event()
            reservation_id: int | None = None

            if call_engine == "api":
                if cli_only:
                    return Reply(
                        failure="error",
                        message=f"Blocked API model {model} because 'CLI only' is enabled.",
                    ), model
                if lim_proj_cost > 0 and not _is_priced_api_model(model):
                    msg = _unpriced_cap_message(model, lim_proj_cost)
                    self.log(f"{msg}.", "warn")
                    return Reply(failure="budget", message=msg), model
                reservation_id, reason, _saturated = self._reserve_api_budget(
                    model, prompt, settings=s, max_tokens=max_tokens
                )
                if reservation_id is None:
                    return Reply(failure="budget", message=reason), model
                try:
                    r = _call_with_supported_kwargs(
                        api_engine.call,
                        model,
                        prompt,
                        stop_ev,
                        timeout=call_timeout,
                        max_tokens=max_tokens,
                        cache_static=cache_static,
                        phase=phase,
                        thinking_budget=_setting_text(s, "api_thinking_budget"),
                        reasoning_effort=_setting_text(s, "api_reasoning_effort"),
                    )
                    reply = _reply_from_api(r)
                    self._record_call_usage("api", model, reply, record_recent_out=False)
                finally:
                    if reservation_id is not None:
                        self._release_api_reservation(reservation_id)
                self._check_budget(s, live_models=live_models)
            else:
                timer = threading.Timer(call_timeout, stop_ev.set)
                timer.daemon = True
                timer.start()
                try:
                    reply = call_model(call_engine, call_exe, model, prompt, work_cwd, stop_ev)
                finally:
                    timer.cancel()
                self._record_call_usage(call_engine, model, reply)
                if stop_ev.is_set() and (reply.failure == "stopped" or not (reply.text or "").strip()):
                    return Reply(
                        failure="stopped",
                        message=f"AI request timed out after {int(round(req_timeout))} seconds.",
                    ), model

            if not reply.failure:
                return reply, model
            if reply.failure in ("quota", "rate", "auth"):
                self._record_failure_pause(reply, model, touch_recovering=False, refresh_quota=False)
                tried.add(model or "default")
                last_reply = reply
                last_model = model
                continue
            return reply, model

    def _call(self, lane: int, engine: str, exe: list[str], model: str, prompt: str | prompts.PromptParts,
              folder: Path, phase: str = "") -> Reply:
        model = (model or "").strip()
        reservation_id: int | None = None
        settings: dict = {}
        is_api = api_engine.is_api(model)
        if is_api:       # a fallback model reached over HTTP, not through the agent CLI
            settings = self._settings()
            reservation_id, blocked = self._prepare_api_call(
                model, prompt, settings, log_prefix=f"Lane {lane + 1}"
            )
            if blocked is not None:
                return blocked
        try:
            if is_api:
                r = _call_with_supported_kwargs(
                    api_engine.call,
                    model,
                    prompt,
                    self.stop_event,
                    phase=phase,
                    thinking_budget=_setting_text(settings, "api_thinking_budget"),
                    reasoning_effort=_setting_text(settings, "api_reasoning_effort"),
                )
                reply = _reply_from_api(r)
                engine = "api"
            else:
                def _on_proc(proc: subprocess.Popen) -> None:
                    kill_now = False
                    with self.lock:
                        if self.stop_event.is_set():
                            kill_now = True
                        else:
                            self.procs[lane] = proc
                    if kill_now:
                        _kill(proc)

                try:
                    reply = call_model(engine, exe, model, prompt, folder, self.stop_event, on_proc=_on_proc)
                finally:
                    with self.lock:
                        self.procs.pop(lane, None)
            self._record_call_usage(engine, model, reply, record_recent_out=True)
        finally:
            if reservation_id is not None:
                self._release_api_reservation(reservation_id)
        if engine == "api":
            self._check_budget()
        if reply.tools_used:
            self.log(f"Lane {lane + 1}: the model used tools ({', '.join(map(str, reply.tools_used[:5]))}) — answers are "
                     f"still read from its reply.", "warn")
        return reply

    def _batch(self, project: Project, lane: int, task, phase: str, model: str,
               live_models: list[str] | None = None) -> None:
        try:
            self._run_batch(project, lane, task, phase, model, live_models=live_models)
        finally:
            self._release_probe(model, lane)

    def _run_batch(self, project: Project, lane: int, task, phase: str, model: str,
                   live_models: list[str] | None = None) -> None:
        cfg = self.config
        engine = cfg["engine"]
        exe = self.exe_override.get(engine) or engine_command(engine)
        task_id = task["id"]
        folder = Path(task["path"])
        manifest_path = folder / tasks.MANIFEST
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not isinstance(manifest.get("sources"), dict):
                raise ValueError("manifest missing 'sources' mapping")
            sources = {int(k): v for k, v in manifest["sources"].items()}
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            self.log(
                f"Lane {lane + 1}: {task_id} workspace manifest is missing or corrupted ({exc}); "
                f"releasing orphaned task back to the queue.",
                "warn",
            )
            try:
                tasks.release(project, task_id)
            except Exception as rel_exc:
                self.log(f"Lane {lane + 1}: failed to release orphaned task {task_id}: {rel_exc}", "warn")
            with self.lock:
                self.started = max(0, self.started - 1)
            self._release_probe(model, lane)
            return
        items_all = sorted(sources)
        raw_items = manifest.get("items") or {}
        item_uids: dict[int, str] = {}
        if raw_items and phase != "glossary":
            n_to_id = {int(k): int(v) for k, v in raw_items.items()}
            ids_list = list(set(n_to_id.values()))
            if ids_list:
                uid_by_id = dict(project.conn.execute(
                    f"SELECT id, uid FROM units WHERE id IN ({','.join('?' * len(ids_list))})", ids_list
                ))
                item_uids = {n: uid_by_id[i] for n, i in n_to_id.items() if i in uid_by_id}
        ctx = tasks.batch_context(task)
        self.lanes[lane].update(state="working", task=task_id, phase=phase, model=model, items=len(items_all),
                                since=db.now(), slipped=False)
        self.log(f"Lane {lane + 1}: {task_id} — {len(items_all)} {phase} items with {model or 'default model'}.")
        tokens = [0, 0]
        blocked: set[int] = set()
        block_calls = 0
        reviewed_items: set[int] = set(items_all) if (phase == "review" and manifest.get("reviewed_round")) else set()
        producers: dict[int, tuple[str, str]] = {}
        interrupted = False
        first = {"sent": 0, "back": 0, "chars": 0, "plain": True, "truncated": False}   # the first answer of a translation batch, for the batch size

        def _mark_blocked(chunk_items: list[int]) -> None:
            blocked.update(chunk_items)
            if len(chunk_items) > 1:
                self.log(f"Lane {lane + 1}: {len(chunk_items)} lines are refused by the model's safety filter; "
                         f"leaving them for later or for you.", "warn")
            elif chunk_items:
                self.log(f"Lane {lane + 1}: line {chunk_items[0]} is refused by the model's safety filter; "
                         f"leaving it for later or for you.", "warn")

        total_rounds = 1 + int(cfg.get("fix_rounds", 2))
        prev_todo_len: int | None = None
        for round_no in range(total_rounds):
            if self.stop_event.is_set():
                break
            report = tasks.check(project, task_id)
            todo = sorted((set(report["remaining"]) | set(report["errors"])) - blocked)
            if phase == "review" and round_no == 0 and not manifest.get("reviewed_round"):
                todo = items_all
            if not todo:
                break
            if round_no > 0 and len(todo) < max(FIX_MIN, 0.05 * len(items_all)):
                self.log(f"Lane {lane + 1}: {len(todo)} line(s) go back to the queue for a later batch "
                         f"(cheaper than a separate fix round).")
                break
            # a round is one request; it is only split when a safety filter refuses it
            ch0: dict = {"items": todo, "model": model, "tries": 0, "split_depth": 0}
            if len(todo) < len(items_all):
                ch0["ctx"] = self._chunk_ctx(project, ctx, todo, sources)
            chunks = [ch0]
            round_updates = 0
            blocked_before = len(blocked)
            round_split_or_failover = False
            while chunks and not self.stop_event.is_set():
                ch = chunks.pop(0)
                if ch["model"] != model:
                    round_split_or_failover = True
                ch_ctx = ch["ctx"] if ch.get("ctx") is not None else ctx
                prompt = self._prompt(project, phase, round_no, ch["items"], ch_ctx, sources, report, manifest, folder)
                self.lanes[lane].update(state=f"round {round_no + 1}: {len(ch['items'])} lines", model=ch["model"])
                reply = _call_with_supported_kwargs(
                    self._call, lane, engine, exe, ch["model"], prompt, folder, phase=phase
                )
                tokens[0] += reply.tokens_in
                tokens[1] += reply.tokens_out
                if reply.failure == "stopped":
                    interrupted = True
                    break
                if reply.failure == "blocked":
                    first["plain"] = False      # a refused answer says nothing about how long a batch may be
                    salvaged = False
                    safe_text = _salvageable_text(reply.text)
                    if safe_text:
                        updates, terms = tasks.parse_reply(safe_text, allowed=set(ch["items"]))
                        if updates or terms:
                            if phase != "glossary" and updates:
                                tasks.mark_kept(updates, sources, project.adapter, project.vocab(),
                                                uids=item_uids, source_lang=project.source_lang)
                            chunk_engine = "api" if api_engine.is_api(ch["model"]) else engine
                            if updates:
                                tasks.apply_lines(folder, phase, updates)
                                round_updates += len(updates)
                                for n, upd in updates.items():
                                    if "text" in upd:
                                        producers[n] = (chunk_engine, ch["model"])
                            added = tasks.append_terms(folder, terms)
                            salvaged_ids = {n for n, upd in updates.items() if "text" in upd}
                            if salvaged_ids:
                                salvaged = True
                                if phase == "review" and round_no == 0:
                                    reviewed_items.update(salvaged_ids)
                                remaining_items = [n for n in ch["items"] if n not in salvaged_ids]
                                self.log(
                                    f"Lane {lane + 1}: salvaged {len(salvaged_ids)}/{len(ch['items'])} streamed line(s)"
                                    f"{f', {added} new terms' if added else ''} before safety filter abort."
                                )
                                if not remaining_items:
                                    continue
                                base_ctx = ch.get("ctx") if ch.get("ctx") is not None else ctx
                                ch = {**ch, "items": remaining_items}
                                if base_ctx is not None:
                                    ch["ctx"] = self._chunk_ctx(project, base_ctx, remaining_items, sources)
                    block_calls += 1
                    outcome = self._after_block({**ch, "block_calls": block_calls}, self._models(phase), lane, sources,
                                                project=project, ctx=ctx, salvaged=salvaged)
                    if outcome.deferred:
                        self.log(f"Lane {lane + 1}: deferring {task_id} recovery ({outcome.reason}); leaving batch open.", "warn")
                        self._release_probe(ch["model"], lane)
                        return
                    if outcome.chunks:
                        round_split_or_failover = True
                        chunks[:0] = outcome.chunks
                    else:
                        _mark_blocked(ch["items"])
                    continue
                if reply.failure:
                    self._failure(reply, ch["model"], lane, task_id)
                    self._release_probe(ch["model"], lane)
                    if self.stop_event.is_set():
                        interrupted = True
                        break
                    with self.lock:
                        self.started = max(0, self.started - 1)
                    return  # the batch stays open and resumes later with only its missing lines
                self.consecutive_errors = 0
                self._recovered(ch["model"])
                updates, terms = tasks.parse_reply(reply.text, allowed=set(ch["items"]), truncated=reply.truncated)
                if reply.truncated:
                    reason = f" ({reply.finish_reason})" if reply.finish_reason else ""
                    self.log(
                        f"Lane {lane + 1}: reply was truncated{reason}; dropped the trailing line "
                        f"so it is not saved cut off (remaining lines will be re-queued).",
                        "warn",
                    )
                if not updates and (phase != "review" or not _is_review_ok(reply.text)) and _is_prose_refusal(reply.text):
                    first["plain"] = False
                    self.log(f"Lane {lane + 1}: the model refused in plain text; treating as a safety block.", "warn")
                    block_calls += 1
                    outcome = self._after_block({**ch, "block_calls": block_calls}, self._models(phase), lane, sources,
                                                project=project, ctx=ctx)
                    if outcome.deferred:
                        self.log(f"Lane {lane + 1}: deferring {task_id} recovery ({outcome.reason}); leaving batch open.", "warn")
                        self._release_probe(ch["model"], lane)
                        return
                    if outcome.chunks:
                        round_split_or_failover = True
                        chunks[:0] = outcome.chunks
                    else:
                        _mark_blocked(ch["items"])
                    continue
                if phase == "translate" or (phase == "review" and round_no > 0):
                    updates = self._realign(project, lane, ch["items"], updates, reply.text, sources, manifest)
                round_updates += len(updates)
                if phase == "translate" and round_no == 0 and ch["model"] == model:
                    first["sent"] += len(ch["items"])
                    first["back"] += len(updates)
                    first["chars"] += sum(len(sources[n]) for n in ch["items"])
                    if reply.truncated:
                        first["truncated"] = True
                if phase != "glossary":
                    tasks.mark_kept(updates, sources, project.adapter, project.vocab(),
                                    uids=item_uids, source_lang=project.source_lang)
                chunk_engine = "api" if api_engine.is_api(ch["model"]) else engine
                if phase == "review" and round_no == 0:
                    seen = ch["items"]
                    if reply.truncated:      # a cut-off reply says nothing about the lines after its last one
                        seen = seen[:max((seen.index(n) + 1 for n in updates if n in seen), default=0)]
                    reviewed_items.update(seen)
                    for n in seen:
                        producers[n] = (chunk_engine, ch["model"])
                if updates:
                    tasks.apply_lines(folder, phase, updates)
                    for n in updates:
                        producers[n] = (chunk_engine, ch["model"])
                added = tasks.append_terms(folder, terms)
                what = (f"{len(updates)} of {len(ch['items'])} lines corrected" if phase == "review" and round_no == 0
                        else f"{len(updates)}/{len(ch['items'])} lines back")
                self.log(f"Lane {lane + 1}: round {round_no + 1} — {what}{f', {added} new terms' if added else ''} "
                         f"({_human(reply.seconds)}, {reply.tokens_in:,} in / {reply.tokens_out:,} out).")
                if not updates and phase != "review":
                    self.log(f"Lane {lane + 1}: the reply had no usable lines: {reply.text[:200]!r}", "warn")
            if (
                phase == "review"
                and round_no == 0
                and not manifest.get("reviewed_round")
                and reviewed_items
                and (set(items_all) - blocked) <= reviewed_items
            ):
                manifest["reviewed_round"] = True
                manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
            if interrupted or self.stop_event.is_set():
                break
            if (round_no + 1 < total_rounds
                    and not (phase == "review" and round_no == 0)
                    and round_updates == 0
                    and not round_split_or_failover
                    and len(blocked) == blocked_before
                    and (round_no == 0 or len(todo) == prev_todo_len)):
                self.log(f"Lane {lane + 1}: round {round_no + 1} made no progress; stopping fix rounds for {task_id}.",
                         "warn")
                break
            prev_todo_len = len(todo)
        stopped = interrupted or self.stop_event.is_set()
        if stopped and phase == "review" and not reviewed_items and not blocked:
            tasks.release(project, task_id)
            self.log(f"Lane {lane + 1}: released {task_id} back to the queue.", "ok")
            return
        res = tasks.submit(
            project, task_id, partial=True, agent=f"{engine}/{model or 'default'}",
            count_untranslated=not stopped, blocked=blocked or None,
            reviewed=reviewed_items if phase == "review" else None,
            defer_propagation=True,
        )
        affected_terms = res.get("affected_terms") or []
        if affected_terms:
            jobs.schedule_glossary_propagation(self.folder, self.slug, affected_terms, persist=False)
        sync_warning = res.get("sync_warning")
        if sync_warning:
            warn_msg = sync_warning.get("message") if isinstance(sync_warning, dict) else str(sync_warning)
            self.log(f"Lane {lane + 1}: {warn_msg}", "warn")
        saved_lines = res.get("saved_lines")
        if saved_lines is None:
            saved_lines = [n for n in items_all if n in res["lines"] and n not in blocked and (phase == "glossary" or n not in res["errors"])]
        default_producer = ("api" if api_engine.is_api(model) else engine, model)
        saved_by: dict[tuple[str, str], int] = {}
        for n in saved_lines:
            key = producers.get(n, default_producer)
            saved_by[key] = saved_by.get(key, 0) + 1
        for (eng, mod), count in saved_by.items():
            self._usage(eng, mod, saved=count)
        with self.lock:
            self.unexported += res["saved"] if phase != "glossary" else 0
        if stopped:
            self.log(f"Lane {lane + 1}: kept {res['saved']} finished lines of {task_id}.", "ok")
            return
        if phase == "translate" and first["plain"] and first["sent"]:
            batch_chars = int(self._settings().get("batch_chars") or 20000)
            char_capped = first["sent"] >= 20 and batch_chars > 0 and first["chars"] >= 0.8 * batch_chars
            self._adapt_batch_size(model, first["sent"], first["back"], bool(self.lanes[lane].get("slipped")),
                                   char_capped=char_capped, truncated=first["truncated"])
        with self.lock:
            self.session["batches"] += 1
            self.session["saved"] += res["saved"]
        terms = res.get("terms") or {}
        self.log(f"Lane {lane + 1}: saved {task_id} — {res['saved']} lines, {res['released']} back to the queue, "
                 f"{len(res['warnings'])} with warnings, {terms.get('added', 0)} new glossary terms "
                 f"({tokens[0]:,} tokens in / {tokens[1]:,} out).", "ok")
        self.maybe_export()

    # ---- automatic export into the game ----------------------------------------------------------
    def maybe_export(self, final: bool = False, settings: dict | None = None) -> None:
        """Export into the game when the project's export mode says it is time (never blocks a lane)."""
        s = self._settings() if settings is None else settings
        mode = s.get("export_mode", "manual")
        if mode == "manual" or not s.get("game_dir"):
            return
        with self.lock:
            if self.unexported <= 0 or (self.export_thread and self.export_thread.is_alive()):
                return
            since = time.time() - self.last_export
            gap = (s.get("export_min_gap") or 3) * 60 if mode == "batch" else (s.get("export_interval") or 15) * 60
            if not final and since < gap:
                return
            pending = self.unexported
            self.export_thread = threading.Thread(target=self._export, args=(pending, final), daemon=True,
                                                  name=f"export-{self.slug}")
            self.export_thread.start()

    def _export(self, pending: int, final: bool) -> None:
        from ..core import gamefiles

        p: Project | None = None
        try:
            p = Project(self.folder)
            res = gamefiles.export_to_game(p, reason="final" if final else "automatic")
            problems = list(res.get("problems") or [])
            written = list(res.get("written_files") or [])
            fonts_applied = int(res.get("fonts_applied") or 0)
            status = res.get("status") or (
                "ok" if not problems else ("partial" if written or fonts_applied > 0 else "failed")
            )
            c = res.get("counts") or {}
            where = res.get("destination") or res.get("path") or f"{len(written or (res.get('files') or {}))} file(s)"
            if status == "failed":
                with self.lock:
                    self.last_export = time.time()
                detail = "; ".join(problems[:3]) if problems else "no files were written"
                self.log(f"Export failed (0 files written): {detail}", "error")
                return
            with self.lock:
                self.unexported = max(0, self.unexported - pending)
                self.last_export = time.time()
            if status == "partial":
                detail = "; ".join(problems[:3])
                self.log(
                    f"Export completed with problems: {c.get('translated', 0):,} translated strings → {where}"
                    f"{f' ({detail})' if detail else ''}.",
                    "warn",
                )
                return
            self.log(
                f"Exported to the game: {c.get('translated', 0):,} translated strings → {where}"
                f"{' (the game had been updated; source re-imported)' if res.get('game_updated') else ''}.",
                "ok",
            )
        except gamefiles.ExportBlockedError as exc:
            with self.lock:
                self.last_export = time.time()
            self.log(f"Automatic export skipped: {exc}", "warn")
        except (gamefiles.GameLocked, gamefiles.GameBusy) as exc:
            self.log(f"Export postponed: {exc}", "warn")
        except Exception as exc:
            with self.lock:
                self.last_export = time.time()
            self.log(f"Export failed: {exc}", "error")
        finally:
            if p is not None:
                p.close()

    @staticmethod
    def _filter_examples(examples: list[dict], items: list[int], sources: dict[int, str]) -> list[dict]:
        """Keep only translation-memory examples that overlap with at least one line in ``items``."""
        if not examples or not items:
            return []
        line_words = [w for n in items if (w := tasks._content_words(sources.get(n, "")))]
        if not line_words:
            return []
        kept = []
        for ex in examples:
            theirs = tasks._content_words(ex.get("source", ""))
            if not theirs:
                continue
            if any(len(mine & theirs) / max(1, len(mine | theirs)) >= 0.3 for mine in line_words):
                kept.append(ex)
        return kept

    @classmethod
    def _chunk_ctx(cls, project: Project, ctx: dict, items: list[int], sources: dict[int, str]) -> dict:
        """Shallow-copy ``ctx`` with glossary entries and TM examples filtered to ``items``."""
        out = dict(ctx)
        if "glossary" in ctx:
            out["glossary"] = prompts.filter_glossary(project, ctx.get("glossary") or [], items, sources)
        if "examples" in ctx:
            out["examples"] = cls._filter_examples(ctx.get("examples") or [], items, sources)
        return out

    def _pick_block_fallback(self, current_model: str, tried: tuple[str, ...], models: list[str],
                             budget: dict, settings: dict | None = None, *,
                             allow_api: bool = True) -> tuple[str | None, tuple[str, ...] | None, bool]:
        """Return ``(model, next_tried, is_api)`` for a refused chunk, preferring cross-family CLI."""
        s = self._settings() if settings is None else settings
        now = time.time()
        family = _family(current_model)
        for alt in models:
            if (not api_engine.is_api(alt) and alt != current_model and _family(alt) != family
                    and alt not in tried and self._is_model_eligible(alt, settings=s, budget=budget, now=now)):
                return alt, tuple(dict.fromkeys((*tried, current_model))), False
        for alt in models if allow_api else ():
            if (api_engine.is_api(alt) and alt != current_model and alt not in tried
                    and self._is_model_eligible(alt, settings=s, budget=budget, now=now)):
                return alt, tuple(dict.fromkeys((*tried, current_model, alt))), True
        return None, None, False

    def _after_block(self, ch: dict, models: list[str], lane: int, sources: dict[int, str],
                     project: Project | None = None, ctx: dict | None = None,
                     salvaged: bool = False, block_calls: int | None = None) -> BlockRecovery:
        """A provider's safety filter refused a whole answer because of one or a few lines.
        1. pull lines matching SENSITIVE into their own chunk, keeping the rest on the primary
           model and routing risky chunks of any size to a cross-family CLI fallback (or small
           risky chunks to an available within-budget API fallback);
        2. route any non-SENSITIVE or isolated refused chunk to an untried cross-family CLI
           fallback (or small chunks to a within-budget API fallback) before retrying or splitting;
        3. if no fallback is available on a big zero-output chunk with no SENSITIVE matches, retry once;
        4. otherwise bisect up to MAX_BLOCK_SPLIT_DEPTH / MAX_BLOCK_CALLS without bouncing back to
           a model that already refused; remaining lines are flagged blocked for a person."""
        items = ch["items"]
        settings = self._settings()
        budget = self._check_budget(settings)
        split_depth = int(ch.get("split_depth", 0))
        calls_used = int(ch.get("block_calls", 0)) if block_calls is None else block_calls
        now = time.time()

        eligible_models: list[str] = []
        reasons: list[str] = []
        for m in models:
            elig = self._is_model_eligible(m, settings=settings, budget=budget, now=now)
            if elig:
                eligible_models.append(m)
            elif elig.reason and elig.reason not in reasons:
                reasons.append(elig.reason)

        if not eligible_models:
            if not reasons:
                ch_elig = self._is_model_eligible(ch["model"], settings=settings, budget=budget, now=now)
                if ch_elig.reason:
                    reasons.append(ch_elig.reason)
            detail = ", ".join(reasons) if reasons else "no models configured"
            return BlockRecovery(action="deferred", chunks=[], reason=f"no eligible models available ({detail})")

        first = eligible_models[0]
        active = ch["model"] if ch["model"] in eligible_models else first
        plain = {n: re.sub(r"<[^>]+>", " ", sources.get(n, "")) for n in items}
        risky = [n for n in items if SENSITIVE.search(plain[n])]
        rest = [n for n in items if n not in risky]
        base_ctx = ch.get("ctx") if ch.get("ctx") is not None else ctx
        if len(items) > 1 and not ch.get("isolated") and risky and rest:
            risky_model = active
            risky_tried = tuple(dict.fromkeys((*ch.get("tried", ()), ch["model"])))
            routed_note = ""
            alt, next_tried, alt_is_api = self._pick_block_fallback(
                ch["model"], ch.get("tried", ()), eligible_models, budget, settings, allow_api=len(risky) <= SMALL_BLOCK
            )
            if alt is not None and next_tried is not None:
                risky_model = alt
                risky_tried = next_tried
                routed_note = (f" and sending the {len(risky)} refused line(s) to {alt}" if alt_is_api
                               else f" and trying {alt} for the {len(risky)} refused line(s)")
            self.log(f"Lane {lane + 1}: setting aside {len(risky)} line(s) that usually trip the filter; "
                     f"sending the other {len(rest)} on their own{routed_note}.", "warn")
            out = [
                {"items": rest, "model": active, "tries": 1, "isolated": True, "split_depth": split_depth},
                {"items": risky, "model": risky_model, "tries": 1, "isolated": True, "tried": risky_tried,
                 "split_depth": split_depth},
            ]
            if project is not None and base_ctx is not None:
                for sub in out:
                    sub["ctx"] = self._chunk_ctx(project, base_ctx, sub["items"], sources)
            return BlockRecovery(action="chunks", chunks=out)
        alt, next_tried, alt_is_api = self._pick_block_fallback(
            ch["model"], ch.get("tried", ()), eligible_models, budget, settings, allow_api=len(items) <= SMALL_BLOCK
        )
        if alt is not None and next_tried is not None:
            if alt_is_api:
                self.log(f"Lane {lane + 1}: sending the {len(items)} refused line(s) to {alt}.", "warn")
            else:
                self.log(f"Lane {lane + 1}: trying {alt} for {len(items)} refused line(s).", "warn")
            nxt = {
                "items": items,
                "model": alt,
                "tries": 1,
                "isolated": True,
                "tried": next_tried,
                "split_depth": split_depth,
            }
            if "ctx" in ch:
                nxt["ctx"] = ch["ctx"]
            return BlockRecovery(action="chunks", chunks=[nxt])
        if (ch["tries"] == 0 and len(items) > SMALL_BLOCK and not salvaged and not ch.get("salvaged")
                and not risky and calls_used < MAX_BLOCK_CALLS):
            self.log(f"Lane {lane + 1}: the safety filter refused {len(items)} lines; retrying once.", "warn")
            retried = {k: v for k, v in ch.items() if k != "block_calls"}
            retried.update(model=active, tries=1, split_depth=split_depth)
            return BlockRecovery(action="chunks", chunks=[retried])
        if len(items) > 1 and split_depth < MAX_BLOCK_SPLIT_DEPTH and calls_used < MAX_BLOCK_CALLS:
            mid = len(items) // 2
            self.log(f"Lane {lane + 1}: splitting {len(items)} refused lines to find the one the filter objects to.", "warn")
            tried = tuple(dict.fromkeys((*ch.get("tried", ()), ch["model"])))
            split_model = next((m for m in eligible_models if not api_engine.is_api(m) and m not in tried), active)
            out = [
                {"items": items[:mid], "model": split_model, "tries": 1, "isolated": True,
                 "tried": tried, "split_depth": split_depth + 1},
                {"items": items[mid:], "model": split_model, "tries": 1, "isolated": True,
                 "tried": tried, "split_depth": split_depth + 1},
            ]
            if project is not None and base_ctx is not None:
                for sub in out:
                    sub["ctx"] = self._chunk_ctx(project, base_ctx, sub["items"], sources)
            return BlockRecovery(action="chunks", chunks=out)
        return BlockRecovery(action="blocked", chunks=[])

    def _available(self, model: str) -> bool:
        with self.lock:
            return self.pauses.get(model or "default", 0) <= time.time()

    def _failure(self, reply: Reply, model: str, lane: int, task_id: str) -> None:
        kind = reply.failure
        if kind == "stopped":
            return
        if kind == "budget":
            if reply.wait is not None and reply.wait > 0:
                if lane in self.lanes:
                    self.lanes[lane].update(state="waiting", task=None)
                self._sleep(min(reply.wait, 2.0))
            return
        if self._record_failure_pause(reply, model, touch_recovering=True, refresh_quota=True, pause_cli_auth=False):
            return
        if kind == "auth":
            self._finish("error", f"{ENGINES[self.config['engine']]} is not signed in or not allowed: {reply.message[:200]} "
                                  f"Sign in (run the CLI once in a terminal), then start again.", "error")
            return
        self.consecutive_errors += 1
        self.log(f"Lane {lane + 1}: {task_id} failed ({reply.message[:300]}).", "error")
        if self.consecutive_errors >= 8:
            self._finish("error", "Stopped after 8 failures in a row; see the log.", "error")
        elif self.consecutive_errors >= 3:
            self._pause(model, 600, "Several failures in a row")
        else:
            self.stop_event.wait(20)

    @staticmethod
    def _unit_rows(project: Project, manifest: dict) -> dict:
        items = {int(k): v for k, v in manifest["items"].items()}
        rows = {r["id"]: r for r in project.conn.execute(
            f"SELECT id, flags FROM units WHERE id IN ({','.join('?' * len(items))})", list(items.values()))}
        return {n: rows[i] for n, i in items.items() if i in rows}

    @staticmethod
    def _current_targets(folder: Path) -> dict[int, str]:
        entries, _ = tasks.parse_work((folder / tasks.WORK).read_text(encoding="utf-8"))
        return {n: e.get("text", "") for n, e in entries.items()}

    @staticmethod
    def _glossary_rows(project: Project, manifest: dict) -> list:
        ids = [manifest["items"][k] for k in sorted(manifest["items"], key=int)]
        rows = {r["id"]: r for r in project.conn.execute(
            f"SELECT * FROM glossary WHERE id IN ({','.join('?' * len(ids))})", ids)}
        return [rows[i] for i in ids if i in rows]

    # ---- reporting -----------------------------------------------------------------------------
    def info(self, log_since: int = 0) -> dict:
        live_models = self._live_antigravity_models()
        models = self._models("translate", live_models=live_models)
        now = time.time()
        quota = self.quota
        quota_groups = (quota or {}).get("groups") or []
        quota_fetched = quota.get("fetched") if quota and quota_groups else None
        with self.lock:
            pauses = {m: datetime.fromtimestamp(t).isoformat(timespec="seconds") for m, t in self.pauses.items() if t > now}
            out = {"enabled": self.enabled, "running": self.running(), "status": self.status, "message": self.message,
                   "config": dict(self.config), "lanes": [{"lane": i + 1, **v} for i, v in sorted(self.lanes.items())],
                   "pauses": pauses, "session": dict(self.session), "models": models,
                   "unexported": self.unexported,
                   "quota": [{"name": g.get("name"), "buckets": [
                       {"window": b.get("window"), "name": b.get("name"), "remaining": b.get("remaining_fraction"),
                        "reset": b.get("reset_time")} for b in g.get("buckets") or []]}
                       for g in quota_groups] if quota_groups else None,
                   "quota_fetched": datetime.fromtimestamp(quota_fetched).isoformat(timespec="seconds") if quota_fetched is not None else None,
                   "exporting": bool(self.export_thread and self.export_thread.is_alive()),
                   "log": [] if log_since >= self.seq else [e for e in self.log_lines if e["seq"] > log_since]}
        return out


def _human(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


# ---- registry ---------------------------------------------------------------------------------------
_RUNNERS: dict[str, Runner] = {}
_REG_LOCK = threading.Lock()


def get(folder: Path) -> Runner:
    with _REG_LOCK:
        r = _RUNNERS.get(folder.name)
        if r is None:
            r = _RUNNERS[folder.name] = Runner(folder)
        return r


def drop(slug: str, wait_timeout: float = 4.0) -> None:
    """Stop any active runner for ``slug``, wait for its threads, and remove it from the registry."""
    with _REG_LOCK:
        r = _RUNNERS.pop(slug, None)
    if r is None:
        return
    if r.running():
        r.stop(now=True, reason="Project deleted.")
    deadline = time.monotonic() + wait_timeout
    for t in list(r.threads):
        rem = deadline - time.monotonic()
        if rem > 0 and t.is_alive():
            t.join(timeout=rem)
    export_t = r.export_thread
    if export_t is not None and export_t.is_alive():
        rem = deadline - time.monotonic()
        if rem > 0:
            export_t.join(timeout=rem)


def autostart() -> list[str]:
    """Restart runners that were on when Localie last stopped."""
    started = []
    if not PROJECTS_DIR.is_dir():
        return started
    for d in sorted(PROJECTS_DIR.iterdir()):
        if not d.is_dir() or not (d / "localie.db").is_file():
            continue
        try:
            r = get(d)
        except Exception as exc:
            log.warning("Skipping project '%s' during autostart: %s", d.name, exc)
            continue
        if r.enabled and not r.running():
            try:
                r.start(resumed=True)
                started.append(d.name)
            except Exception as exc:
                r.log(f"Could not resume: {exc}", "error")
    return started


def stop_all() -> None:
    """Shutdown: stop the processes but leave 'enabled' set so the runner resumes next time."""
    for r in list(_RUNNERS.values()):
        with r.lock:
            r.stop_event.set()
            procs = list(r.procs.values())
        r._wake()
        for p in procs:
            _kill(p)


def usage_summary(project: Project, api_models: list[str] | None = None) -> dict:
    conn = project.conn
    today = []
    for row in conn.execute("SELECT * FROM usage WHERE day=date('now','localtime') ORDER BY tokens_in DESC"):
        r = dict(row)
        cost_unknown = False
        if r.get("engine") == "api" and api_engine.is_api(r.get("model")):
            try:
                provider, model_name = api_engine.parse(r["model"])
                cost_unknown = api_engine.price_for(provider, model_name) is None
            except ValueError:
                cost_unknown = True
        if int(r.get("unpriced_tokens") or 0) > 0:
            cost_unknown = True
        r["cost_unknown"] = cost_unknown
        today.append(r)
    week = conn.execute(
        "SELECT sum(calls), sum(tokens_in), sum(tokens_out), sum(cached_in), sum(cost_usd), "
        "sum(saved), sum(seconds), sum(quota_hits) "
        "FROM usage WHERE day >= date('now','localtime','-6 days')"
    ).fetchone()
    calls, tin, tout, cached, cost_w, saved, secs, qh = (week[i] or 0 for i in range(8))
    per_line_in = (tin + cached) / saved if saved else None
    per_line_out = tout / saved if saved else None
    rate = saved / secs * 3600 if secs else None   # strings per hour of model time (one lane)
    budget = budget_status(conn, getattr(project, "settings", {}), api_models=api_models)
    today_cost = sum(float(r.get("cost_usd") or 0.0) for r in today)
    cost_per_1000 = (float(cost_w) / saved * 1000.0) if saved and cost_w else None
    return {
        "today": today,
        "today_cost": today_cost,
        "week": {
            "calls": calls,
            "tokens_in": tin,
            "tokens_out": tout,
            "cached_in": cached,
            "cost_usd": float(cost_w),
            "saved": saved,
            "seconds": secs,
            "quota_hits": qh,
        },
        "api": budget["spend"],
        "budget": budget,
        "cost_per_1000": cost_per_1000,
        "prices_updated": api_engine.price_updated(),
        "per_line_in": per_line_in,
        "per_line_out": per_line_out,
        "lines_per_hour": rate,
    }
