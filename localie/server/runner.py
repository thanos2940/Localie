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

import json
import logging
import math
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from ..core import align, db, estimate, fontfix, guides, prompts, risk, tasks
from ..core.project import STUCK_AFTER as MAX_ATTEMPTS  # failed batches before a string is left to a person
from ..core.project import Project
from ..engines import api as api_engine
from ..paths import PROJECTS_DIR, antigravity_cli, claude_cli, gemini_cli

log = logging.getLogger(__name__)

ENGINES = {"antigravity": "Antigravity", "claude": "Claude Code", "gemini": "Gemini CLI"}
LOCATORS = {"antigravity": antigravity_cli, "claude": claude_cli, "gemini": gemini_cli}
PHASES = ("glossary", "translate", "review")
CALL_TIMEOUT = 30 * 60
SMALL_BLOCK = 20   # refused chunks this small skip the retry and may go to a fallback of another family
# Lines that most often make Google's output filter refuse a whole answer: children together with harm.
SENSITIVE = re.compile(r"\b(child|children|kids?|bab(?:y|ies)|infants?|toddlers?|boys?|girls?|sons?|daughters?|"
                       r"grand(?:daughter|son|child)s?|youngl(?:ing)?s?|orphans?|little ones?|lads?|lass(?:es)?|"
                       r"whelps?|brats?|younglings?|offspring|pregnan\w*|womb|unborn)\b", re.I)


def _family(model: str) -> str:
    m = (model or "").lower()
    return next((f for f in _FAMILIES if m.startswith(f)), m)
QUOTA_MARGIN = 30  # seconds added to a reported reset time
FIX_MIN = 12       # fewer failed lines than this (or 5% of a batch) go back to the queue instead of a fix round
BATCH_MIN = 40     # a model's batch size is not cut below this many lines
BATCH_CLEAN = 2    # full batches without a slip before a cut size grows again
CLAUDE_SYSTEM = "You are an expert video-game localizer. Follow the user's instructions exactly. Answer in plain text."
# Stay safely under Windows CreateProcess 32,767-char command-line limit when passing --system-prompt.
CLAUDE_SYSTEM_PROMPT_MAX_CHARS = 24_000

# Optional minimal-harness flags probed once per (engine, exe) via `<cli> --help`.
# Within each group, the first advertised flag is used.
ANTIGRAVITY_FLAG_GROUPS: tuple[tuple[tuple[str, tuple[str, ...]], ...], ...] = (
    (("--no-tools", ("--no-tools",)), ("--disable-tools", ("--disable-tools",)), ("--tools", ("--tools", ""))),
    (("--no-mcp", ("--no-mcp",)), ("--disable-mcp", ("--disable-mcp",)), ("--strict-mcp-config", ("--strict-mcp-config",))),
    (("--no-workspace", ("--no-workspace",)), ("--no-context", ("--no-context",))),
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


def engine_command(engine: str) -> list[str] | None:
    """The CLI to run for an engine: LOCALIE_<ENGINE>_CMD (e.g. a custom install path) or the detected one."""
    custom = os.environ.get(f"LOCALIE_{engine.upper()}_CMD")
    if custom:
        return shlex.split(custom, posix=False)
    exe = LOCATORS[engine]()
    return [exe] if exe else None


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
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    started = time.monotonic()

    if eng == "antigravity":
        cmd = [*exe, "-p", "/quota", "--output-format", "json"]
    elif eng == "claude":
        cmd = [*exe, "auth", "status"]
    else:
        cmd = [*exe, "--version"]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=limit,
            creationflags=flags,
        )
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


_MODELS_LOCK = threading.Lock()
_MODELS_CACHE: tuple[float, list[dict]] | None = None
_MODELS_TTL = 300.0


def antigravity_models(force: bool = False) -> list[dict]:
    """Available Antigravity models from `agy models`, cached for 5 minutes."""
    global _MODELS_CACHE
    with _MODELS_LOCK:
        if not force and _MODELS_CACHE is not None and (time.monotonic() - _MODELS_CACHE[0]) < _MODELS_TTL:
            return list(_MODELS_CACHE[1])
    exe = engine_command("antigravity")
    if not exe:
        return []
    try:
        proc = subprocess.run(
            [*exe, "models"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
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
    if out:
        with _MODELS_LOCK:
            _MODELS_CACHE = (time.monotonic(), out)
    return list(out)


# ---- reading quota / rate-limit errors ---------------------------------------------------------
QUOTA_WORDS = ("quota", "exhausted", "usage limit", "limit reached", "limit will reset", "out of credits",
               "capacity on this model", "resource_exhausted", "credit balance", "credits balance", "ai credits", "billing")
RATE_WORDS = ("rate limit", "rate-limit", "ratelimit", "too many requests", "overloaded", "unavailable",
              "try again later", "temporarily")
AUTH_WORDS = ("not logged in", "please run /login", "/login", "authenticat", "oauth", "unauthorized",
              "not authenticated", "invalid api key", "api key not valid", "unsupported client", "no longer supported")
BLOCK_WORDS = ("content safety", "safety filter", "prohibited use", "blocked by", "harm_category", "harm category",
               "finish_reason: safety", "finishreason.safety", "recitation", "violate google")
# an HTTP status only counts when it is written as one ("code 429", "error_code":401), never inside an id
_HTTP_CODE = re.compile(r'(?:\b(?:http|code|status|error)[ _]?(?:code)?["\']?\s*[:=( ]\s*["\']?|\()(\d{3})\b', re.I)


def classify_failure(text: str) -> str:
    raw = text or ""
    t = raw.lower()
    if any(w in t for w in BLOCK_WORDS):
        return "blocked"
    for m in re.finditer(r"AGY_ERROR:\s*(\{.*\})", raw):  # Antigravity's structured error is the best signal
        try:
            err = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        status, code = str(err.get("status", "")).upper(), err.get("error_code")
        if status in ("UNAUTHENTICATED", "PERMISSION_DENIED") or code in (401, 403):
            return "auth"
        if status == "RESOURCE_EXHAUSTED" or code == 429:
            return "quota" if any(w in t for w in QUOTA_WORDS) else "rate"
    codes = {int(c) for c in _HTTP_CODE.findall(raw)}
    if any(w in t for w in AUTH_WORDS) or 401 in codes:
        return "auth"
    if any(w in t for w in QUOTA_WORDS):
        return "quota"
    if any(w in t for w in RATE_WORDS) or codes & {429, 503, 529}:
        return "rate"
    return "error"


_DUR = re.compile(r"(?:(\d+)\s*h(?:ours?|rs?)?)?[\s,]*(?:(\d+)\s*m(?:in(?:ute)?s?)?)?[\s,]*(?:(\d+(?:\.\d+)?)\s*s(?:ec(?:ond)?s?)?)?\b", re.I)
_CUE = re.compile(r"(reset|retry|try again|available|wait|in about|after|resets)", re.I)


def parse_wait(text: str, now: datetime | None = None) -> float | None:
    """Seconds until a quota resets, read from an error message; None when it does not say."""
    if not text:
        return None
    now = now or datetime.now()
    m = re.search(r"\|(\d{10})\b", text)                       # Claude: "usage limit reached|1760000000"
    if m:
        return max(0.0, int(m.group(1)) - time.time())
    m = re.search(r"retry[- ]after[\"':\s]+(\d+(?:\.\d+)?)", text, re.I)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)", text)
    if m and _CUE.search(text):
        try:
            ts = datetime.fromisoformat(m.group(1).replace("Z", "+00:00"))
            return max(0.0, ts.timestamp() - time.time())
        except ValueError:
            pass
    for cue in _CUE.finditer(text):                             # "reset after 4h3m12s", "retry in 37.5s"
        tail = text[cue.end(): cue.end() + 60]
        for d in _DUR.finditer(tail):
            h, mi, s = d.groups()
            if h or mi or s:
                return int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)
    m = re.search(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text, re.I)  # "resets 5pm"
    if m:
        hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
        if ampm == "pm" and hour < 12:
            hour += 12
        if ampm == "am" and hour == 12:
            hour = 0
        if hour < 24:
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            return (target - now).total_seconds()
    return None


# ---- provider quota ---------------------------------------------------------------------------------
QUOTA_CACHE_SECONDS = 120
_FAMILIES = ("gemini", "claude", "gpt")


def antigravity_quota(exe: list[str]) -> list[dict] | None:
    """Antigravity's quota groups — `agy -p /quota --output-format json` — without spending quota.
    Each group: {name, description, buckets: [{window, remaining_fraction, reset_time}]}."""
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    try:
        proc = subprocess.run([*exe, "-p", "/quota", "--output-format", "json"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=60, stdin=subprocess.DEVNULL, creationflags=flags)
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("{"):
            try:
                data = json.loads(line)
                return ((data.get("command") or {}).get("data") or {}).get("groups") or None
            except json.JSONDecodeError:
                return None
    return None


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
    tokens_in: int = 0
    cached_tokens: int = 0
    tokens_out: int = 0
    cached_in: int = 0
    cost_usd: float | None = None
    cost_unknown: bool = False
    seconds: float = 0.0
    failure: str = ""        # "", quota, rate, auth, blocked, budget, error, stopped
    message: str = ""
    wait: float | None = None
    tools_used: list = field(default_factory=list)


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
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    help_text = ""
    try:
        proc = subprocess.run(
            [*exe, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=10,
            creationflags=flags,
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
        batch = prompt.batch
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


def _extract_token_counts(tokens: dict) -> tuple[int, int]:
    """Extract ``(tokens_in, tokens_out)`` from a Gemini CLI token counter dict."""
    if not isinstance(tokens, dict):
        return 0, 0
    if tokens.get("input") is not None:
        base_in = int(tokens["input"] or 0)
    elif tokens.get("input_tokens") is not None:
        base_in = int(tokens["input_tokens"] or 0)
    elif tokens.get("prompt") is not None:
        base_in = int(tokens["prompt"] or 0)
    else:
        base_in = 0
    tokens_in = base_in + int(tokens.get("cached") or 0)

    if tokens.get("output") is not None:
        base_out = int(tokens["output"] or 0)
    elif tokens.get("output_tokens") is not None:
        base_out = int(tokens["output_tokens"] or 0)
    elif tokens.get("candidates") is not None:
        base_out = int(tokens["candidates"] or 0)
    else:
        base_out = 0
    tokens_out = base_out + int(tokens.get("thoughts") or 0)
    return tokens_in, tokens_out


def _extract_usage(ev: dict) -> tuple[int, int]:
    """Extract ``(tokens_in, tokens_out)`` from Claude Code flat ``usage`` or Gemini CLI nested ``stats.models``."""
    u = ev.get("usage")
    if isinstance(u, dict) and u:
        tokens_in = (int(u.get("input_tokens") or 0)
                     + int(u.get("cache_read_input_tokens") or 0)
                     + int(u.get("cache_creation_input_tokens") or 0))
        tokens_out = int(u.get("output_tokens") or 0)
        return tokens_in, tokens_out
    stats = ev.get("stats")
    if not isinstance(stats, dict):
        return 0, 0
    models = stats.get("models")
    if isinstance(models, dict) and models:
        total_in = 0
        total_out = 0
        for model_data in models.values():
            if not isinstance(model_data, dict):
                continue
            tok = model_data.get("tokens")
            if isinstance(tok, dict):
                ti, to = _extract_token_counts(tok)
                total_in += ti
                total_out += to
            else:
                ti, to = _extract_token_counts(model_data)
                total_in += ti
                total_out += to
        if total_in or total_out:
            return total_in, total_out
    return _extract_token_counts(stats)


def _seconds_until_midnight(now: datetime | None = None) -> float:
    now = now or datetime.now()
    next_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1.0, (next_day - now).total_seconds())


def _is_unpriced_api_model(model: str | None) -> bool:
    """Return True when ``model`` is an ``api:`` model without a bundled price entry."""
    m = (model or "").strip()
    if not api_engine.is_api(m):
        return False
    try:
        provider, model_name = api_engine.parse(m)
    except ValueError:
        return True
    return api_engine.price_for(provider, model_name) is None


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


def _estimate_api_call(model: str, prompt: str | prompts.PromptParts) -> tuple[int, float | None]:
    """Estimate worst-case ``(total_tokens, cost_usd)`` for one API call using ``estimate.py`` ratios."""
    static, batch, _ = _split_prompt(prompt)
    est_in = max(1, math.ceil((len(static) + len(batch)) / estimate.CHARS_PER_TOKEN_IN))
    est_out = max(1, math.ceil(len(batch) / estimate.CHARS_PER_TOKEN_OUT))
    est_tokens = est_in + est_out
    try:
        provider, model_name = api_engine.parse(model)
    except ValueError:
        return est_tokens, None
    est_cost = api_engine.calculate_cost(provider, model_name, est_in, est_out, cached_in=0)
    return est_tokens, est_cost


def api_spend(conn) -> dict:
    """Daily and cumulative project spend recorded for ``engine = 'api'``."""
    rows = conn.execute(
        "SELECT model, "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN tokens_in + tokens_out + cached_in ELSE 0 END), 0), "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN cost_usd ELSE 0.0 END), 0.0), "
        "COALESCE(SUM(tokens_in + tokens_out + cached_in), 0), "
        "COALESCE(SUM(cost_usd), 0.0), "
        "COALESCE(SUM(CASE WHEN day=date('now','localtime') THEN calls ELSE 0 END), 0), "
        "COALESCE(SUM(calls), 0) "
        "FROM usage WHERE engine='api' GROUP BY model"
    ).fetchall()
    today_tokens = 0
    today_cost = 0.0
    project_tokens = 0
    project_cost = 0.0
    has_unknown_cost = False
    unknown_cost_tokens = 0
    today_has_unknown_cost = False
    today_unknown_cost_tokens = 0
    for row in rows:
        model = str(row[0] or "")
        t_tok = int(row[1] or 0)
        t_cost = float(row[2] or 0.0)
        p_tok = int(row[3] or 0)
        p_cost = float(row[4] or 0.0)
        t_calls = int(row[5] or 0)
        p_calls = int(row[6] or 0)
        today_tokens += t_tok
        today_cost += t_cost
        project_tokens += p_tok
        project_cost += p_cost
        unpriced = (not api_engine.is_api(model)) or _is_unpriced_api_model(model)
        if unpriced:
            if p_tok > 0 or p_calls > 0:
                has_unknown_cost = True
                unknown_cost_tokens += p_tok
            if t_tok > 0 or t_calls > 0:
                today_has_unknown_cost = True
                today_unknown_cost_tokens += t_tok
    return {
        "today_tokens": today_tokens,
        "today_cost": today_cost,
        "project_tokens": project_tokens,
        "project_cost": project_cost,
        "has_unknown_cost": has_unknown_cost,
        "unknown_cost_tokens": unknown_cost_tokens,
        "today_has_unknown_cost": today_has_unknown_cost,
        "today_unknown_cost_tokens": today_unknown_cost_tokens,
    }


def budget_status(conn, settings: dict, api_models: list[str] | None = None) -> dict:
    """Evaluate API-only daily/project token and USD caps against recorded usage."""
    lim_day = max(0, int(settings.get("budget_tokens_day") or 0))
    lim_proj_tok = max(0, int(settings.get("budget_tokens_project") or 0))
    lim_proj_cost = max(0.0, float(settings.get("budget_cost_project") or 0.0))
    spend = api_spend(conn)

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
        "has_unknown_cost": spend["has_unknown_cost"],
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
                  extra_flags: tuple[str, ...] | list[str] | None = None) -> tuple[list[str], str, dict]:
    env = dict(os.environ)
    static, batch, combined = _split_prompt(prompt, system_prompt)
    if engine == "antigravity":
        opt = _probe_cli_flags("antigravity", exe) if extra_flags is None else tuple(extra_flags)
        cmd = [*exe, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
               *opt, "--print-timeout", f"{CALL_TIMEOUT // 60}m"]
        if model:
            cmd += ["--model", model]
        stdin = json.dumps({"event": "user", "message": {"content": combined}}, ensure_ascii=False) + "\n"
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
        stdin = combined
    return cmd, stdin, env


def _run_cli_once(engine: str, exe: list[str], model: str, prompt: str | prompts.PromptParts, cwd: Path,
                  stop: threading.Event, on_proc, system_prompt: str,
                  extra_flags: tuple[str, ...] | list[str] | None) -> tuple[Reply, str]:
    cmd, stdin, env = build_command(engine, exe, model, prompt, system_prompt=system_prompt, extra_flags=extra_flags)
    started = time.time()
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    temp_dir = tempfile.TemporaryDirectory(prefix="localie-gemini-") if engine == "gemini" else None
    run_cwd = temp_dir.name if temp_dir is not None else str(cwd)
    try:
        try:
            proc = subprocess.Popen(cmd, cwd=run_cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace", creationflags=flags, env=env)
        except OSError as exc:
            return Reply(failure="error", message=f"could not start {ENGINES[engine]}: {exc}"), ""
        on_proc(proc)
        timer = threading.Timer(CALL_TIMEOUT + 60, lambda: _kill(proc))
        timer.start()
        reply = Reply()
        deltas: list[str] = []
        raw: list[str] = []
        status_error = ""
        try:
            try:
                proc.stdin.write(stdin)
                proc.stdin.close()
            except OSError:
                pass
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    raw.append(line[:500])
                    continue
                if ev.get("event") == "step_update":                      # Antigravity
                    su = ev.get("step_update") or {}
                    if su.get("step_type") == "agent_response" and su.get("text_delta"):
                        deltas.append(su["text_delta"])
                    if su.get("step_type") == "tool" and su.get("state") == "ACTIVE":
                        reply.tools_used.append(su.get("tool_name"))
                    if su.get("state") == "ERROR":
                        raw.append(json.dumps(su)[:500])
                elif ev.get("event") == "result":
                    r = ev.get("result") or {}
                    reply.text = r.get("response") or "".join(deltas)
                    u = r.get("usage") or {}
                    reply.tokens_in += u.get("input_tokens") or 0
                    reply.tokens_out += (u.get("output_tokens") or 0) + (u.get("thinking_tokens") or 0)
                    if str(r.get("status", "")).upper() not in ("SUCCESS", ""):
                        status_error = str(r.get("error") or r.get("status"))
                elif ev.get("event") == "error":
                    status_error = json.dumps(ev)[:800]
                elif ev.get("type") == "assistant":                        # Claude Code
                    for c in (ev.get("message") or {}).get("content", []):
                        if c.get("type") == "text":
                            deltas.append(c.get("text", ""))
                        elif c.get("type") == "tool_use":
                            reply.tools_used.append(c.get("name") or "tool")
                elif ev.get("type") == "result":
                    if "result" in ev and isinstance(ev["result"], str):
                        reply.text = ev["result"]
                    elif not reply.text:
                        reply.text = "".join(deltas)
                    tok_in, tok_out = _extract_usage(ev)
                    reply.tokens_in += tok_in
                    reply.tokens_out += tok_out
                    if ev.get("is_error") or ev.get("status") == "error":
                        status_error = str(ev.get("result") or ev.get("error") or "error")
                elif ev.get("type") == "message" and ev.get("role") == "assistant":   # Gemini CLI
                    deltas.append(ev.get("content") or "")
                elif ev.get("type") == "tool_use":                                   # Gemini CLI
                    reply.tools_used.append(ev.get("tool_name") or ev.get("name") or "tool")
                elif ev.get("type") == "error":
                    status_error = json.dumps(ev)[:800]
        finally:
            timer.cancel()
            proc.wait()
        if not reply.text:
            reply.text = "".join(deltas)
        reply.seconds = time.time() - started
        if stop.is_set() and (proc.returncode != 0 or not reply.text.strip()):
            reply.failure = "stopped"  # cut off; an answer that did arrive is kept and used
            return reply, ""
        blob = " ".join([status_error, *raw[-20:]])
        if proc.returncode != 0 or status_error:
            reply.failure = classify_failure(blob)
            reply.message = (status_error or " ".join(raw[-5:]) or f"exit code {proc.returncode}")[:600]
            reply.wait = parse_wait(blob)
        return reply, blob
    finally:
        if temp_dir is not None:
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
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=20)
    except Exception:
        proc.kill()


# ---- the runner -----------------------------------------------------------------------------------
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
        self._settings_cache: tuple[float, dict] | None = None
        self._model_warnings: set[tuple] = set()
        self.started = 0                    # batches taken this session (for "stop after N batches")
        self.threads: list[threading.Thread] = []
        self.procs: dict[int, subprocess.Popen] = {}
        self.lanes: dict[int, dict] = {}
        self.held: set[str] = set()
        self.log_lines: deque = deque(maxlen=1500)
        self.seq = 0
        self.session = {"batches": 0, "saved": 0, "tokens_in": 0, "tokens_out": 0,
                        "cached_in": 0, "cost_usd": 0.0, "calls": 0, "quota_hits": 0}
        self._budget_paused: set[str] = set()
        self._budget_logged: str | None = None
        self._unpriced_logged: set[tuple[str, float]] = set()
        self._in_flight_reservations: dict[int, dict] = {}
        self._reservation_seq: int = 0
        self.consecutive_errors = 0
        state = self._load()
        self.enabled = bool(state.get("enabled"))
        self.config = {**DEFAULT_CONFIG, **state.get("config", {})}
        self.pauses: dict[str, float] = {m: float(t) for m, t in state.get("pauses", {}).items() if float(t) > time.time()}
        # model -> {"size": lines per translation batch that this model handles, "clean": clean batches in a row}
        self.review_done_said = False
        self.batch_sizes: dict[str, dict] ={m: dict(v) for m, v in (state.get("batch_sizes") or {}).items()}
        self.quota_streak: dict[str, int] = {}
        self.recovering: dict[str, int | None] = {k: None for k in self.pauses}  # model -> lane testing it after a pause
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

    def start(self, config: dict | None = None, resumed: bool = False) -> dict:
        with self.lock:
            if self.running():
                updated = False
                if config:
                    self.config.update({k: v for k, v in config.items() if k in DEFAULT_CONFIG})
                    self._model_warnings.clear()
                    updated = True
                if not updated:
                    return self.info()
            else:
                updated = None
        if updated:
            self._save()
            return self.info()
        with self.lock:
            if self.running():
                return self.info()
            if config:
                self.config = {**DEFAULT_CONFIG, **{k: v for k, v in config.items() if k in DEFAULT_CONFIG}}
            self._model_warnings.clear()
            cfg = self.config
            if cfg["engine"] not in ENGINES:
                raise ValueError(f"unknown engine {cfg['engine']}")
            if not (self.exe_override.get(cfg["engine"]) or engine_command(cfg["engine"])):
                raise FileNotFoundError(f"{ENGINES[cfg['engine']]} is not installed")
            cfg["phases"] = [p for p in cfg["phases"] if p in PHASES] or ["translate"]
            cfg["lanes"] = max(1, min(6, int(cfg["lanes"] or 1)))
            self._settings_cache = None         # settings saved just before Start apply at once
            phase_models = {p: self._models(p) for p in cfg["phases"]}
            if not any(phase_models.values()):
                self.threads = []
                self.lanes = {}
                self._finish("error", self._no_models_message(), "error")
                return self.info()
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
            self._in_flight_reservations.clear()
            self._reservation_seq = 0
            self.started = 0
            self.consecutive_errors = 0
            self.held = set()
            self.lanes = {}
            self.threads = [threading.Thread(target=self._lane, args=(i,), name=f"runner-{self.slug}-{i}", daemon=True)
                            for i in range(cfg["lanes"])]
            shown = self._models("translate") or next((ms for ms in phase_models.values() if ms), [])
            models = ", ".join(m or "default" for m in shown)
            limit = int(cfg.get("max_batches") or 0)
            self.log(f"{'Resumed after restart' if resumed else 'Started'}: {ENGINES[cfg['engine']]} ({models}), "
                     f"{cfg['lanes']} lane(s), work: {', '.join(cfg['phases'])}"
                     f"{f', stop after {limit} batch(es)' if limit else ''}.", "ok")
            for t in self.threads:  # started under the lock: a second click cannot start a second set of lanes
                t.start()
        self._save()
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
        with self.lock:
            self.pauses.clear()
            self.recovering.clear()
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
        has changed (its modification time); a setting saved in the GUI applies at the next question."""
        path = self.folder / "project.json"
        cached = self._settings_cache
        try:
            stamp = path.stat().st_mtime_ns
            if cached is None or cached[0] != stamp:
                if cached is not None:
                    with self.lock:
                        self._model_warnings.clear()
                cached = self._settings_cache = (stamp, json.loads(path.read_text(encoding="utf-8")).get("settings", {}))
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

    def _models(self, phase: str, settings: dict | None = None) -> list[str]:
        """Models for ``phase`` in the order they are tried: the main model, its CLI fallbacks, then the
        API fallbacks. With "CLI only", API models are left out even when the user typed one."""
        s = self._settings() if settings is None else settings
        cli_only = bool(s.get("cli_only"))
        main = (
            ((self.config.get("review_model") or "").strip() if phase == "review" else "")
            or (self.config.get("model") or "").strip()
            or self._default_model(s).strip()
        )
        live_ids: list[str] = []
        if self.config.get("engine") == "antigravity":
            live_ids = [m["id"] for m in antigravity_models() if m.get("id")]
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

    def _all_api_models(self, settings: dict | None = None) -> list[str]:
        seen: list[str] = []
        for p in PHASES:
            for m in self._models(p, settings):
                if api_engine.is_api(m) and m not in seen:
                    seen.append(m)
        return seen

    def _log_unpriced_block(self, model: str, lim_proj_cost: float) -> str:
        msg = _unpriced_budget_reason([model], lim_proj_cost)
        key = (model, round(lim_proj_cost, 6))
        log_it = False
        with self.lock:
            if key not in self._unpriced_logged:
                self._unpriced_logged.add(key)
                log_it = True
        if log_it:
            self.log(msg, "warn")
        return msg

    def _reserved_totals(self) -> tuple[int, float, int]:
        """Sum in-flight reserved tokens, reserved USD cost, and active call count (caller holds ``self.lock``)."""
        tokens = sum(int(r["tokens"]) for r in self._in_flight_reservations.values())
        cost = sum(float(r["cost"]) for r in self._in_flight_reservations.values())
        return tokens, cost, len(self._in_flight_reservations)

    def _in_flight_saturated(self, budget: dict) -> bool:
        """True when active in-flight reservations already consume all remaining headroom (caller holds ``self.lock``)."""
        reserved_tok, reserved_cost, in_flight = self._reserved_totals()
        if in_flight <= 0:
            return False
        lim = budget["limits"]
        spend = budget["spend"]
        if lim["tokens_day"] > 0 and spend["today_tokens"] + reserved_tok >= lim["tokens_day"]:
            return True
        if lim["tokens_project"] > 0 and spend["project_tokens"] + reserved_tok >= lim["tokens_project"]:
            return True
        if lim["cost_project"] > 0 and spend["project_cost"] + reserved_cost >= lim["cost_project"]:
            return True
        return False

    def _reserve_api_budget(
        self,
        lane: int,
        model: str,
        prompt: str | prompts.PromptParts,
        settings: dict | None = None,
    ) -> tuple[int | None, str, str | None]:
        """Atomically verify budgets and reserve worst-case in-flight API spend for one call.

        Returns ``(reservation_id, "", None)`` on success, or ``(None, reason, scope)`` when blocked.
        """
        s = self._settings() if settings is None else settings
        lim_proj_cost = max(0.0, float(s.get("budget_cost_project") or 0.0))
        if lim_proj_cost > 0 and _is_unpriced_api_model(model):
            msg = self._log_unpriced_block(model, lim_proj_cost)
            return None, msg, "project"

        est_tokens, est_cost = _estimate_api_call(model, prompt)
        if lim_proj_cost > 0 and est_cost is None:
            msg = self._log_unpriced_block(model, lim_proj_cost)
            return None, msg, "project"
        est_cost_val = float(est_cost or 0.0)

        api_models = self._all_api_models(s)
        with self.lock:
            with self._conn() as conn:
                status = budget_status(conn, s, api_models=api_models)
            if status["blocked"]:
                return None, status["reason"], status["scope"]

            lim = status["limits"]
            spend = status["spend"]
            lim_day = lim["tokens_day"]
            lim_proj_tok = lim["tokens_project"]
            lim_cost = lim["cost_project"]
            reserved_tok, reserved_cost, in_flight = self._reserved_totals()

            fits_day = (lim_day <= 0) or (spend["today_tokens"] + reserved_tok + est_tokens <= lim_day)
            fits_proj_tok = (lim_proj_tok <= 0) or (spend["project_tokens"] + reserved_tok + est_tokens <= lim_proj_tok)
            fits_cost = (lim_cost <= 0) or (spend["project_cost"] + reserved_cost + est_cost_val <= lim_cost)

            if fits_day and fits_proj_tok and fits_cost:
                res_tok = est_tokens
                res_cost = est_cost_val
            elif in_flight == 0:
                # Committed spend is strictly below all caps and no other API call is in flight:
                # allow one probe lane to reserve the remaining headroom so a final small batch can finish.
                res_tok = est_tokens
                if lim_day > 0:
                    res_tok = min(res_tok, max(0, lim_day - spend["today_tokens"]))
                if lim_proj_tok > 0:
                    res_tok = min(res_tok, max(0, lim_proj_tok - spend["project_tokens"]))
                res_cost = est_cost_val
                if lim_cost > 0:
                    res_cost = min(res_cost, max(0.0, lim_cost - spend["project_cost"]))
            else:
                if not fits_cost:
                    reason = (
                        f"Project API cost budget reserved by in-flight lane(s) "
                        f"(${spend['project_cost'] + reserved_cost:.4f} / ${lim_cost:.2f})"
                    )
                elif not fits_proj_tok:
                    reason = (
                        f"Project API token budget reserved by in-flight lane(s) "
                        f"({spend['project_tokens'] + reserved_tok:,} / {lim_proj_tok:,} tokens)"
                    )
                else:
                    reason = (
                        f"Daily API token budget reserved by in-flight lane(s) "
                        f"({spend['today_tokens'] + reserved_tok:,} / {lim_day:,} tokens)"
                    )
                return None, reason, "in_flight"

            self._reservation_seq += 1
            res_id = self._reservation_seq
            self._in_flight_reservations[res_id] = {
                "lane": lane,
                "model": model,
                "tokens": res_tok,
                "cost": res_cost,
            }
            return res_id, "", None

    def _release_reservation(self, res_id: int | None) -> None:
        if res_id is None:
            return
        removed = False
        with self.lock:
            removed = self._in_flight_reservations.pop(res_id, None) is not None
        if removed:
            self._wake()

    def _check_budget(self, settings: dict | None = None) -> dict:
        """Check API-only budget caps and pause/unpause configured ``api:`` models accordingly."""
        s = self._settings() if settings is None else settings
        api_models = self._all_api_models(s)
        with self._conn() as conn:
            status = budget_status(conn, s, api_models=api_models)
        save_needed = False
        log_msg = ""
        with self.lock:
            if status["blocked"]:
                if status["scope"] == "day":
                    until_ts = time.time() + _seconds_until_midnight()
                    for m in api_models:
                        if self.pauses.get(m, 0) < until_ts - 60:
                            save_needed = True
                        self.pauses[m] = max(self.pauses.get(m, 0), until_ts)
                        self.recovering[m] = None
                        self._budget_paused.add(m)
                else:
                    for m in api_models:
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
                    self._budget_paused.clear()
                self._budget_logged = None
        if save_needed:
            self._save()
        if log_msg:
            self.log(log_msg, "warn")
        return status

    def refresh_budget(self) -> dict:
        """Reload settings from disk and re-evaluate budget caps immediately."""
        self._settings_cache = None
        with self.lock:
            self._unpriced_logged.clear()
        return self._check_budget()

    def _pick(self, phase: str, lane: int | None = None, settings: dict | None = None) -> tuple[str | None, float]:
        """The first usable model for ``phase``. With ``lane`` (about to start a batch): after a pause,
        only one lane may test a model until that test succeeds, and the provider's quota is checked first."""
        s = self._settings() if settings is None else settings
        if lane is not None:
            self._check_quota(phase, settings=s)
        budget = self._check_budget(s)
        lim_proj_cost = budget["limits"]["cost_project"]
        now = time.time()
        unpriced_skipped: list[str] = []
        with self.lock:
            models = self._models(phase, s)
            if not models:
                return None, 0.0
            waits = []
            for m in models:
                if api_engine.is_api(m):
                    if budget["blocked"]:
                        if budget["scope"] == "day":
                            waits.append(_seconds_until_midnight())
                        continue
                    if lim_proj_cost > 0 and _is_unpriced_api_model(m):
                        unpriced_skipped.append(m)
                        continue
                    if self._in_flight_saturated(budget):
                        waits.append(2.0)
                        continue
                key = m or "default"
                until = self.pauses.get(key, 0)
                if until > now:
                    waits.append(until - now)
                    continue
                if key in self.recovering:
                    owner = self.recovering[key]
                    if lane is not None and owner not in (None, lane):
                        waits.append(5.0)  # another lane is testing whether the quota is back
                        continue
                    if lane is not None:
                        self.recovering[key] = lane
                return m, 0.0
        for m in unpriced_skipped:
            self._log_unpriced_block(m, lim_proj_cost)
        if waits:
            return None, min(waits)
        if (budget["blocked"] and budget["scope"] == "project") or unpriced_skipped:
            return None, 0.0
        return None, 60.0

    def _pause(self, model: str, seconds: float, why: str, group: list[str] | None = None) -> None:
        """Pause ``model`` (and the other models of its quota ``group``). Several lanes reporting the
        same quota stop count once."""
        until_ts = time.time() + seconds
        keys = sorted({(m or "default") for m in (group or [model])})
        with self.lock:
            fresh = [k for k in keys if self.pauses.get(k, 0) < until_ts - 60]
            for k in keys:
                self.pauses[k] = max(self.pauses.get(k, 0), until_ts)
                self.recovering[k] = None
        if not fresh:
            return
        self._save()
        until = datetime.now() + timedelta(seconds=seconds)
        self.log(f"{why} — {', '.join(keys)} paused until {until:%H:%M} ({_human(seconds)}).", "warn")

    def _recovered(self, model: str) -> None:
        with self.lock:
            self.recovering.pop(model or "default", None)
            self.quota_streak[model or "default"] = 0

    # ---- provider quota (Antigravity reports it exactly) ------------------------------------------
    def quota_status(self, force: bool = False) -> dict | None:
        if self.config.get("engine") != "antigravity":
            return None
        with self.quota_lock:
            fresh = self.quota and time.time() - self.quota["fetched"] < QUOTA_CACHE_SECONDS
            if force or not fresh:
                exe = self.exe_override.get("antigravity") or engine_command("antigravity")
                groups = antigravity_quota(exe) if exe else None
                self.quota = {"groups": groups or [], "fetched": time.time()}  # failures are cached too
            return self.quota if self.quota and self.quota["groups"] else None

    def _configured_models(self, settings: dict | None = None) -> set[str]:
        s = self._settings() if settings is None else settings
        return {m for p in PHASES for m in self._models(p, s)}

    def _quota_group(self, model: str, configured: set[str] | None = None,
                     settings: dict | None = None) -> tuple[dict | None, list[str]]:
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
            configured = self._configured_models(settings)
        configured = {m for m in configured if not api_engine.is_api(m)}
        return group, sorted(m for m in configured if group_of(m, q["groups"]) is group) or [model]

    def _check_quota(self, phase: str, settings: dict | None = None) -> None:
        """Pause models whose quota group the provider reports as used up (no request is spent)."""
        s = self._settings() if settings is None else settings
        configured: set[str] | None = None
        for m in self._models(phase, s):
            if api_engine.is_api(m):
                continue
            if self.pauses.get(m or "default", 0) > time.time():
                continue
            if configured is None:
                configured = self._configured_models(s)
            group, members = self._quota_group(m, configured=configured, settings=s)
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

    def _adapt_batch_size(self, model: str | None, sent: int, back: int, slipped: bool) -> None:
        """After a translation batch's first answer: ``sent`` lines asked, ``back`` answered, ``slipped`` when
        the answers had to be moved back to their lines. Halve the size immediately after a slip or severe
        shortfall (< 80%); for minor shortfalls (80%–95%) shrink by 0.75x after two consecutive misses (not
        below ``BATCH_MIN``); after ``BATCH_CLEAN`` full batches without any, grow a quarter towards the setting."""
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
            elif sent >= 0.8 * size:      # a short last batch says nothing about the size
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
        if risk.ensure(project.conn):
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
    def _next(self, project: Project, lane: int, settings: dict | None = None) -> tuple:
        """(task_row, phase, wait, model) — unfinished batches of this runner first, then new work by phase.
        ``wait`` > 0 means there may be work but its models are paused."""
        wait = 0.0
        with self.lock:
            if self._no_new_work():
                return None, None, 0.0, None
        s = self._settings() if settings is None else settings
        pending_workspace: tuple[str, str, list, set[str], str | None] | None = None
        with self.claim_lock:
            with self.lock:
                if self._no_new_work():
                    return None, None, 0.0, None
            for t in tasks.open_runner_tasks(project):
                with self.lock:
                    if t["id"] in self.held:
                        continue
                model, w = self._pick(t["kind"], lane, settings=s)
                if model is None:
                    wait = max(wait, w)
                    continue
                with self.lock:
                    if t["id"] in self.held or self._no_new_work():
                        self._release_probe(model, lane)
                        continue
                    self.held.add(t["id"])
                    self.started += 1
                return t, t["kind"], 0.0, model
            for phase in self.config["phases"]:
                model, w = self._pick(phase, lane, settings=s)
                if model is None:
                    wait = max(wait, w)
                    continue
                size = self._batch_size(model, settings=s) if phase == "translate" else (int(self.config.get("batch_units") or 0) or None)
                with self.lock:
                    if self._no_new_work():
                        self._release_probe(model, lane)
                        return None, None, 0.0, None
                agent_name = f"runner:{self.config['engine']}/{model or 'default'}"
                if phase == "glossary":
                    info = tasks.claim_glossary(project, agent=agent_name, max_units=size, commands=False)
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
                self._release_probe(model, lane)
                raise
            return project.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone(), phase, 0.0, model
        return None, None, wait, None

    def _release_probe(self, model: str | None, lane: int) -> None:
        with self.lock:
            key = model or "default"
            if self.recovering.get(key) == lane:
                self.recovering[key] = None

    # ---- lane loop -----------------------------------------------------------------------------
    def _lane(self, lane: int) -> None:
        project = Project(self.folder)
        self.lanes[lane] = {"state": "starting", "task": None, "model": None, "since": db.now()}
        try:
            if lane == 0:
                self._prepare(project)
            else:
                while not (self.ready.is_set() or self.stop_event.is_set()):
                    self.ready.wait(1)
            while not self.stop_event.is_set():
                settings = self._settings()
                if lane == 0:
                    self.maybe_export(settings=settings)  # 'interval' mode exports on a timer
                if self._no_new_work():
                    break  # stopping gracefully or batch limit reached; running batches finish in other lanes
                if not any(self._models(p, settings) for p in self.config["phases"]):
                    self._finish("error", self._no_models_message(settings), "error")
                    break
                phase_models = [self._pick(p, settings=settings) for p in self.config["phases"]]
                if all(m is None for m, _ in phase_models):
                    wait = min(w for _, w in phase_models)
                    if wait <= 0:
                        budget = self._check_budget(settings)
                        msg = (budget["reason"] or budget.get("unpriced_reason")
                               or "API budget reached and no usable models remain.")
                        self._finish("stopped", msg, "warn")
                        break
                    with self.lock:
                        self.status = "waiting"
                        self.message = f"All models are paused (see the log). Resuming at {datetime.now() + timedelta(seconds=wait):%H:%M}."
                    self.lanes[lane].update(state="waiting", task=None)
                    self._sleep(min(wait + 1, 60))
                    continue
                task, phase, wait, model = self._next(project, lane, settings=settings)
                if task is None:
                    if self._no_new_work():
                        break
                    if wait > 0:  # work exists, but its models are paused
                        self.lanes[lane].update(state="waiting", task=None)
                        self._sleep(min(wait + 1, 60))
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
                    self._batch(project, lane, task, phase, model)
                finally:
                    with self.lock:
                        self.held.discard(task["id"])
                    self.lanes[lane].update(task=None)
        except Exception as exc:  # keep the runner honest about crashes
            self.log(f"Lane {lane + 1} crashed: {exc!r}", "error")
            self._finish("error", f"Stopped after an unexpected error: {exc}", "error")
        finally:
            self.lanes[lane].update(state="stopped", task=None)
            project.close()
            others = [t for t in self.threads if t is not threading.current_thread() and t.is_alive()]
            if not others:  # last lane out: final status, and export what is new if exports are automatic
                self._wrap_up()
                self.maybe_export(final=True)

    def _prepare(self, project: Project) -> None:
        """Before the first batch of a new project: have the model write the context guide (from a sample of
        the game's text) and the style rules for the target language when the project has none. Every batch
        prompt starts with both, so this is paid once and used by every later request."""
        try:
            todo = guides.missing(project) if self.config.get("auto_guides", True) else []
            if todo and project.conn.execute("SELECT 1 FROM units LIMIT 1").fetchone():
                engine = self.config["engine"]
                exe = self.exe_override.get(engine) or engine_command(engine)
                for what in todo:
                    model, _ = self._pick("translate")
                    if not model or self.stop_event.is_set() or self.draining.is_set():
                        return
                    label = guides.LABEL[what]
                    self.lanes[0].update(state=f"writing the {label}", model=model)
                    self.log(f"Writing the {label} for this project (once, with {model})…")
                    reply = self._call(0, engine, exe, model, guides.prompt(project, what), self.folder)
                    if not reply.failure and guides.save(project, what, reply.text):
                        self.log(f"The {label} is written: read and edit it on the Context & style page.", "ok")
                    else:
                        self.log(f"The {label} could not be written ({reply.failure or 'no usable answer'}); "
                                 f"translating without it.", "warn")
        except Exception as exc:
            self.log(f"Preparing the guides failed: {exc!r}; translating without them.", "warn")
        try:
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
            missing = fontfix.scan_project_fonts(project)
            if not missing:
                db.set_meta(project.conn, fontfix.PREPARED_META_KEY,
                            {"at": db.now(), "used_ai": False, "model": "", "count": 0})
                self.log("Font check: all detected game fonts support the target script.")
                return
            engine = self.config["engine"]
            exe = self.exe_override.get(engine) or engine_command(engine)

            def _call_ai(prompt: str) -> tuple[str, str]:
                now = time.time()
                candidates: list[str] = []
                first, _ = self._pick("translate")
                if first is not None:
                    candidates.append(first)
                for m in self._models("translate"):
                    if m not in candidates and self.pauses.get(m or "default", 0) <= now:
                        candidates.append(m)
                for model in candidates:
                    if self.stop_event.is_set() or self.draining.is_set():
                        break
                    if not api_engine.is_api(model) and not exe:
                        continue
                    self.lanes[0].update(state="matching game fonts", model=model)
                    reply = self._call(0, engine, exe, model, prompt, self.folder)
                    if not reply.failure and reply.text:
                        return reply.text, model or ""
                return "", ""

            res = fontfix.match_with_ai(project, missing_fonts=missing, call_fn=_call_ai)
            how = f"AI ({res['model'] or 'default'})" if res.get("used_ai") else "style matching"
            self.log(f"Font check: prepared {res.get('count', 0)} font repair(s) via {how} "
                     f"(inspect on Game files).", "ok")
        except Exception as exc:
            self.log(f"Font check failed: {exc!r}; translating without automatic font repair.", "warn")

    def _prompt(self, project: Project, phase: str, round_no: int, chunk: list[int], ctx: dict, sources: dict,
                report: dict, manifest: dict, folder: Path) -> prompts.PromptParts:
        sub = {"remaining": [n for n in report["remaining"] if n in chunk],
               "errors": {n: e for n, e in report["errors"].items() if n in chunk}}
        current = {n: line.get("text") for n, line in report["lines"].items()} if phase != "glossary" else {}
        if phase == "translate":
            if all(n in report["remaining"] for n in chunk):
                return prompts.translate_prompt_parts(project, ctx, chunk, sources)
            return prompts.fix_prompt_parts(project, "translate", ctx, sub, sources, current)
        if phase == "review":
            if round_no == 0:
                flags = {n: json.loads(r["flags"] or "[]") for n, r in self._unit_rows(project, manifest).items()}
                return prompts.review_prompt_parts(project, ctx, chunk, sources, self._current_targets(folder), flags)
            return prompts.fix_prompt_parts(project, "translate", ctx, sub, sources, current)
        if all(n in report["remaining"] for n in chunk):
            return prompts.glossary_prompt_parts(project, self._glossary_rows(project, manifest), chunk)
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

    def _call(self, lane: int, engine: str, exe: list[str], model: str, prompt: str | prompts.PromptParts,
              folder: Path) -> Reply:
        model = (model or "").strip()
        res_id: int | None = None
        if api_engine.is_api(model):       # a fallback model reached over HTTP, not through the agent CLI
            s = self._settings()
            if bool(s.get("cli_only")):
                msg = f"Blocked API model {model} because 'CLI only' is enabled."
                self.log(f"Lane {lane + 1}: {msg}", "warn")
                return Reply(failure="error", message=msg)
            res_id, block_msg, block_scope = self._reserve_api_budget(lane, model, prompt, settings=s)
            if res_id is None:
                if block_scope in ("day", "project"):
                    self._check_budget(s)
                return Reply(failure="budget", message=block_msg)
            engine = "api"
            try:
                r = api_engine.call(model, prompt, self.stop_event)
                cached = r.cached_in or r.cached_tokens
                reply = Reply(text=r.text, tokens_in=r.tokens_in, tokens_out=r.tokens_out,
                              cached_tokens=cached, cached_in=cached,
                              cost_usd=r.cost_usd, cost_unknown=r.cost_unknown, seconds=r.seconds,
                              failure=r.failure, message=r.message, wait=r.wait)
                cost = float(reply.cost_usd or 0.0)
                cached_val = reply.cached_in or reply.cached_tokens
                with self.lock:
                    self.session["calls"] += 1
                    self.session["tokens_in"] += reply.tokens_in
                    self.session["cached_in"] += cached_val
                    self.session["tokens_out"] += reply.tokens_out
                    self.session["cost_usd"] += cost
                self._usage(engine, model, calls=1, tokens_in=reply.tokens_in, tokens_out=reply.tokens_out,
                            cached_in=cached_val, cost_usd=cost, seconds=reply.seconds,
                            failures=int(bool(reply.failure) and reply.failure not in ("stopped", "blocked")),
                            quota_hits=int(reply.failure == "quota"))
            finally:
                self._release_reservation(res_id)
            self._check_budget()
        else:
            reply = call_model(engine, exe, model, prompt, folder, self.stop_event,
                               on_proc=lambda p: self.procs.__setitem__(lane, p))
            self.procs.pop(lane, None)
            cost = float(reply.cost_usd or 0.0)
            cached_val = reply.cached_in or reply.cached_tokens
            with self.lock:
                self.session["calls"] += 1
                self.session["tokens_in"] += reply.tokens_in
                self.session["cached_in"] += cached_val
                self.session["tokens_out"] += reply.tokens_out
                self.session["cost_usd"] += cost
            self._usage(engine, model, calls=1, tokens_in=reply.tokens_in, tokens_out=reply.tokens_out,
                        cached_in=cached_val, cost_usd=cost, seconds=reply.seconds,
                        failures=int(bool(reply.failure) and reply.failure not in ("stopped", "blocked")),
                        quota_hits=int(reply.failure == "quota"))
        if reply.tools_used:
            self.log(f"Lane {lane + 1}: the model used tools ({', '.join(map(str, reply.tools_used[:5]))}) — answers are "
                     f"still read from its reply.", "warn")
        return reply

    def _batch(self, project: Project, lane: int, task, phase: str, model: str) -> None:
        cfg = self.config
        engine = cfg["engine"]
        exe = self.exe_override.get(engine) or engine_command(engine)
        models = self._models(phase)
        task_id = task["id"]
        folder = Path(task["path"])
        manifest = json.loads((folder / tasks.MANIFEST).read_text(encoding="utf-8"))
        sources = {int(k): v for k, v in manifest["sources"].items()}
        items_all = sorted(sources)
        ctx = tasks.batch_context(task)
        self.lanes[lane].update(state="working", task=task_id, phase=phase, model=model, items=len(items_all),
                                since=db.now(), slipped=False)
        self.log(f"Lane {lane + 1}: {task_id} — {len(items_all)} {phase} items with {model or 'default model'}.")
        tokens = [0, 0]
        blocked: set[int] = set()
        producers: dict[int, tuple[str, str]] = {}
        interrupted = False
        first = {"sent": 0, "back": 0, "plain": True}   # the first answer of a translation batch, for the batch size
        for round_no in range(1 + int(cfg.get("fix_rounds", 2))):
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
            chunks = [{"items": todo, "model": model, "tries": 0}]
            while chunks and not self.stop_event.is_set():
                ch = chunks.pop(0)
                prompt = self._prompt(project, phase, round_no, ch["items"], ch.get("ctx") or ctx, sources, report, manifest, folder)
                self.lanes[lane].update(state=f"round {round_no + 1}: {len(ch['items'])} lines", model=ch["model"])
                reply = self._call(lane, engine, exe, ch["model"], prompt, folder)
                tokens[0] += reply.tokens_in
                tokens[1] += reply.tokens_out
                if reply.failure == "stopped":
                    interrupted = True
                    break
                if reply.failure == "blocked":
                    first["plain"] = False      # a refused answer says nothing about how long a batch may be
                    nxt = self._after_block(ch, models, lane, sources, project=project, ctx=ctx)
                    if nxt:
                        chunks[:0] = nxt
                    else:
                        blocked.add(ch["items"][0])
                        self.log(f"Lane {lane + 1}: line {ch['items'][0]} is refused by the model's safety filter; "
                                 f"leaving it for later or for you.", "warn")
                    continue
                if reply.failure:
                    self._failure(reply, ch["model"], lane, task_id)
                    self._release_probe(ch["model"], lane)
                    if self.stop_event.is_set():
                        interrupted = True
                        break
                    return  # the batch stays open and resumes later with only its missing lines
                self.consecutive_errors = 0
                self._recovered(ch["model"])
                updates, terms = tasks.parse_reply(reply.text, allowed=set(ch["items"]))
                if phase == "translate" or (phase == "review" and round_no > 0):
                    updates = self._realign(project, lane, ch["items"], updates, reply.text, sources, manifest)
                if phase == "translate" and round_no == 0 and ch["model"] == model:
                    first["sent"] += len(ch["items"])
                    first["back"] += len(updates)
                if phase != "glossary":
                    tasks.mark_kept(updates, sources, project.adapter, project.vocab())
                chunk_engine = "api" if api_engine.is_api(ch["model"]) else engine
                if phase == "review" and round_no == 0:
                    manifest["reviewed_round"] = True
                    (folder / tasks.MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
                    for n in ch["items"]:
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
            if interrupted:
                break
        stopped = interrupted or self.stop_event.is_set()
        res = tasks.submit(project, task_id, partial=True, agent=f"{engine}/{model or 'default'}",
                           count_untranslated=not stopped)
        saved_lines = [n for n in items_all if n in res["lines"] and (phase == "glossary" or n not in res["errors"])]
        default_producer = ("api" if api_engine.is_api(model) else engine, model)
        saved_by: dict[tuple[str, str], int] = {}
        for n in saved_lines:
            key = producers.get(n, default_producer)
            saved_by[key] = saved_by.get(key, 0) + 1
        for (eng, mod), count in saved_by.items():
            self._usage(eng, mod, saved=count)
        with self.lock:
            self.unexported += res["saved"] if phase != "glossary" else 0
        if blocked:
            ids = [manifest["items"][str(n)] for n in blocked]
            note = json.dumps([{"level": "warning", "code": "blocked",
                                "msg": "the model refused this line (safety filter); try another model or translate it yourself"}])
            project.conn.executemany("UPDATE units SET flags=?, attempts=? WHERE id=? AND status='new'",
                                     [(note, MAX_ATTEMPTS, i) for i in ids])
        if stopped:
            self.log(f"Lane {lane + 1}: kept {res['saved']} finished lines of {task_id}.", "ok")
            return
        if phase == "translate" and first["plain"] and first["sent"]:
            self._adapt_batch_size(model, first["sent"], first["back"], bool(self.lanes[lane].get("slipped")))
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

        p = Project(self.folder)
        try:
            res = gamefiles.export_to_game(p, reason="final" if final else "automatic")
            with self.lock:
                self.unexported = max(0, self.unexported - pending)
                self.last_export = time.time()
            c = res["counts"]
            where = res.get("path") or f"{len(res.get('files') or {})} file(s)"
            if res.get("problems"):
                self.log("Export: " + "; ".join(res["problems"][:3]), "warn")
            self.log(f"Exported to the game: {c['translated']:,} translated strings → {where}"
                     f"{' (the game had been updated; source re-imported)' if res.get('game_updated') else ''}.", "ok")
        except gamefiles.GameLocked as exc:
            self.log(f"Export postponed: {exc}", "warn")
        except Exception as exc:
            self.log(f"Export failed: {exc}", "error")
        finally:
            p.close()

    @staticmethod
    def _filter_examples(examples: list[dict], items: list[int], sources: dict[int, str]) -> list[dict]:
        """Keep only translation-memory examples that overlap with at least one line in ``items``."""
        if not examples or not items:
            return []
        line_words = [w for n in items if (w := tasks._plain_words(sources.get(n, "")))]
        if not line_words:
            return []
        kept = []
        for ex in examples:
            theirs = tasks._plain_words(ex.get("source", ""))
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

    def _after_block(self, ch: dict, models: list[str], lane: int, sources: dict[int, str],
                     project: Project | None = None, ctx: dict | None = None) -> list[dict]:
        """A provider's safety filter refused a whole answer because of one or a few lines.
        1. big request: retry once (passes about a third of the time — answers vary);
        2. pull the lines that usually trigger it (children + harm) into their own small request,
           so the rest goes through in one call;
        3. a small refused chunk goes to a CLI fallback of another family (no such filter there),
           or to an available API fallback if no CLI fallback can take it;
        4. otherwise split it in half on the CLI model; a single refused line is left for a person."""
        items = ch["items"]
        if ch["tries"] == 0 and len(items) > SMALL_BLOCK:
            self.log(f"Lane {lane + 1}: the safety filter refused {len(items)} lines; retrying once.", "warn")
            return [{**ch, "tries": 1}]
        base_ctx = ch.get("ctx") if ch.get("ctx") is not None else ctx
        budget = self._check_budget()
        if len(items) > 1 and not ch.get("isolated"):
            plain = {n: re.sub(r"<[^>]+>", " ", sources.get(n, "")) for n in items}
            risky = [n for n in items if SENSITIVE.search(plain[n])]
            rest = [n for n in items if n not in risky]
            if risky and rest:
                self.log(f"Lane {lane + 1}: setting aside {len(risky)} line(s) that usually trip the filter; "
                         f"sending the other {len(rest)} on their own.", "warn")
                out = [{"items": rest, "model": ch["model"], "tries": 1, "isolated": True},
                       {"items": risky, "model": ch["model"], "tries": 1, "isolated": True}]
                if project is not None and base_ctx is not None:
                    for sub in out:
                        sub["ctx"] = self._chunk_ctx(project, base_ctx, sub["items"], sources)
                return out
        if len(items) <= SMALL_BLOCK:
            family = _family(ch["model"])
            for alt in models:
                if (not api_engine.is_api(alt) and alt != ch["model"] and _family(alt) != family
                        and self._available(alt) and alt not in ch.get("tried", ())):
                    self.log(f"Lane {lane + 1}: trying {alt} for {len(items)} refused line(s).", "warn")
                    nxt = {"items": items, "model": alt, "tries": 1, "isolated": True,
                           "tried": (*ch.get("tried", ()), ch["model"])}
                    if "ctx" in ch:
                        nxt["ctx"] = ch["ctx"]
                    return [nxt]
            if not budget["blocked"]:
                lim_proj_cost = budget["limits"]["cost_project"]
                for alt in models:
                    if (api_engine.is_api(alt) and alt != ch["model"] and api_engine.available(alt)
                            and self._available(alt) and alt not in ch.get("tried", ())):
                        if lim_proj_cost > 0 and _is_unpriced_api_model(alt):
                            self._log_unpriced_block(alt, lim_proj_cost)
                            continue
                        self.log(f"Lane {lane + 1}: sending the {len(items)} refused line(s) to {alt}.", "warn")
                        nxt = {"items": items, "model": alt, "tries": 1, "isolated": True,
                               "tried": (*ch.get("tried", ()), ch["model"], alt)}
                        if "ctx" in ch:
                            nxt["ctx"] = ch["ctx"]
                        return [nxt]
        if len(items) > 1:
            mid = len(items) // 2
            self.log(f"Lane {lane + 1}: splitting {len(items)} refused lines to find the one the filter objects to.", "warn")
            first = models[0] if models else ch["model"]
            tried = tuple(m for m in (*ch.get("tried", ()), ch["model"]) if m != first)  # don't ask a refuser twice
            out = [{"items": items[:mid], "model": first, "tries": 1, "isolated": True, "tried": tried},
                   {"items": items[mid:], "model": first, "tries": 1, "isolated": True, "tried": tried}]
            if project is not None and base_ctx is not None:
                for sub in out:
                    sub["ctx"] = self._chunk_ctx(project, base_ctx, sub["items"], sources)
            return out
        return []

    def _available(self, model: str) -> bool:
        with self.lock:
            return self.pauses.get(model or "default", 0) <= time.time()

    def _failure(self, reply: Reply, model: str, lane: int, task_id: str) -> None:
        kind = reply.failure
        if kind in ("stopped", "budget"):
            return
        key = model or "default"
        if kind == "auth" and api_engine.is_api(model):
            # a missing or rejected API key takes this one fallback out, not the whole run
            self._pause(model, 24 * 3600, f"{model} cannot be used ({reply.message[:160]})")
            return
        if kind == "auth":
            self._finish("error", f"{ENGINES[self.config['engine']]} is not signed in or not allowed: {reply.message[:200]} "
                                  f"Sign in (run the CLI once in a terminal), then start again.", "error")
            return
        if kind == "quota":
            with self.lock:
                if self.pauses.get(key, 0) > time.time():
                    return  # another lane already reported this quota stop
                self.session["quota_hits"] += 1
                streak = self.quota_streak.get(key, 0) + 1
                self.quota_streak[key] = streak
            members = [model]
            if self.config.get("engine") == "antigravity" and not api_engine.is_api(model):  # ask when it refills, for the whole quota group
                self.quota_status(force=True)
                group, members = self._quota_group(model)
                until = (exhausted_until(group) or exhausted_until(group, 0.10)) if group else None
                if until and until > time.time():
                    self._pause(model, until - time.time() + QUOTA_MARGIN,
                                f"Quota reached — {group['name']} refills at the time Antigravity reports", group=members)
                    return
            wait = reply.wait + QUOTA_MARGIN if reply.wait is not None else min(3600, 600 * 2 ** (streak - 1))
            how = "reset time from the error" if reply.wait is not None else "no reset time given; backing off"
            self._pause(model, wait, f"Quota reached ({how}): {reply.message[:160]}", group=members)
            return
        if kind == "rate":
            wait = reply.wait + 5 if reply.wait is not None else 90
            self._pause(model, wait, f"Rate limited: {reply.message[:160]}")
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
        now = time.time()
        with self.lock:
            pauses = {m: datetime.fromtimestamp(t).isoformat(timespec="seconds") for m, t in self.pauses.items() if t > now}
            out = {"enabled": self.enabled, "running": self.running(), "status": self.status, "message": self.message,
                   "config": dict(self.config), "lanes": [{"lane": i + 1, **v} for i, v in sorted(self.lanes.items())],
                   "pauses": pauses, "session": dict(self.session), "models": self._models("translate"),
                   "unexported": self.unexported,
                   "quota": [{"name": g.get("name"), "buckets": [
                       {"window": b.get("window"), "name": b.get("name"), "remaining": b.get("remaining_fraction"),
                        "reset": b.get("reset_time")} for b in g.get("buckets") or []]}
                       for g in (self.quota or {}).get("groups", [])] if self.quota else None,
                   "quota_fetched": datetime.fromtimestamp(self.quota["fetched"]).isoformat(timespec="seconds") if self.quota else None,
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
        r.stop_event.set()
        r._wake()
        for p in list(r.procs.values()):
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
