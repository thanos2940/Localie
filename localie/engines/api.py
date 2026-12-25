"""Direct API calls (Gemini, Anthropic, OpenAI-compatible) used as a fallback from CLI agents."""
from __future__ import annotations

import base64
import email.utils
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .. import paths
from ..core.prompts import PromptParts

PRICES_PATH = Path(__file__).with_name("prices.json")
_PRICES_CACHE: dict | None = None

PREFIX = "api:"
PROVIDERS = ("gemini", "anthropic", "openai")
MAX_OUTPUT_TOKENS = int(os.environ.get("LOCALIE_API_MAX_TOKENS") or "16000")
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB


def _max_response_bytes() -> int:
    raw = (os.environ.get("LOCALIE_API_MAX_RESPONSE_BYTES") or "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return MAX_RESPONSE_BYTES

_DEFAULT_URLS = {
    "gemini": "https://generativelanguage.googleapis.com",
    "anthropic": "https://api.anthropic.com",
    "openai": "https://api.openai.com/v1",
}
_PROVIDER_LABELS = {
    "gemini": "Gemini API",
    "anthropic": "Anthropic API",
    "openai": "OpenAI-compatible API",
}
_KEY_VARS = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
}
_URL_VARS = {
    "gemini": "GEMINI_BASE_URL",
    "anthropic": "ANTHROPIC_BASE_URL",
    "openai": "OPENAI_BASE_URL",
}
_AUTH_ERROR_TERMS = ("api key", "api_key_invalid", "invalid_api_key", "unauthenticated", "authentication", "unauthorized")
_SAFETY_CATEGORIES = (
    "HARM_CATEGORY_HARASSMENT",
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
)
SHARED_BLOCK_TERMS = (
    "content safety",
    "safety filter",
    "prohibited use",
    "prohibited_content",
    "content_filter",
    "content policy",
    "policy violation",
    "blocked by",
    "harm_category",
    "harm category",
    "finish_reason: safety",
    "finishreason.safety",
    "recitation",
    "violate google",
)
_BLOCK_TERMS = SHARED_BLOCK_TERMS + ("safety", "blocked", "prohibited")
_QUOTA_TERMS = ("quota", "exhausted", "billing", "credit", "insufficient")
_RATE_STATUSES = (500, 502, 503, 504, 529)
_GEMINI_BLOCK_REASONS = {"SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"}


def is_api(model: str | None) -> bool:
    """Return True when ``model`` starts with the ``api:`` prefix (case-insensitive)."""
    return bool(model) and model.lower().startswith(PREFIX)


def parse(model: str) -> tuple[str, str]:
    """Split ``api:<provider>:<model>`` into ``(provider, model_name)`` or raise ``ValueError``."""
    parts = (model or "").split(":", 2)
    provider = parts[1].lower() if len(parts) == 3 else ""
    name = parts[2].strip() if len(parts) == 3 else ""
    if len(parts) != 3 or parts[0].lower() != "api" or provider not in PROVIDERS or not name:
        raise ValueError(f"not an API model name: {model!r} (expected api:<gemini|anthropic|openai>:<model>)")
    return provider, name


def _read_config_setting(name: str, keys_cfg: dict | None = None) -> tuple[str, str | None]:
    """Read a setting from ``localie.json`` ``keys``, decrypting Windows DPAPI secrets safely."""
    keys = keys_cfg if keys_cfg is not None else paths.load_config().get("keys")
    if isinstance(keys, dict):
        key_name = name.lower()
        val = keys.get(key_name)
        if val is not None:
            cleaned = str(val).strip()
            if not cleaned:
                return "", None
            if key_name in paths.SECRET_KEY_FIELDS:
                try:
                    return paths.unprotect_secret(cleaned), None
                except paths.SecretDecryptError:
                    return "", "Stored API key could not be decrypted; please re-save it."
            return cleaned, None
    return "", None


def setting(name: str) -> str:
    """Read a setting from the environment first, then ``localie.json`` under ``keys``."""
    env_val = (os.environ.get(name) or "").strip()
    if env_val:
        return env_val
    val, _ = _read_config_setting(name)
    return val


def _provider_key_error(provider: str, keys_cfg: dict | None = None) -> str | None:
    """Return a safe decrypt error when ``provider`` has no env/readable key but has an undecryptable stored key."""
    p = provider.lower()
    if p not in _KEY_VARS:
        return None
    err_msg: str | None = None
    for var in _KEY_VARS[p]:
        if (os.environ.get(var) or "").strip():
            return None
        val, err = _read_config_setting(var, keys_cfg)
        if val:
            return None
        if err and not err_msg:
            err_msg = err
    return err_msg


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return False


def validate_base_url(url: str) -> str:
    """Validate an API base/request URL.

    Allows ``https://`` for any valid host and ``http://`` only for loopback hosts
    (``localhost``, ``127.0.0.1``, ``::1``, and loopback IP literals). Rejects
    non-HTTP(S) schemes, missing hostnames, invalid ports, and embedded userinfo.
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Base URL must not be empty")
    if any(ord(ch) < 0x20 or ch.isspace() for ch in raw):
        raise ValueError("Base URL must not contain whitespace or control characters")
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("Base URL must use https:// (or http:// for localhost/loopback)")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Base URL must not include embedded credentials (user:pass@host)")
    host = parsed.hostname
    if not host:
        raise ValueError("Base URL must include a hostname")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Base URL contains an invalid port") from exc
    if scheme == "http" and not _is_loopback_host(host):
        raise ValueError(
            "Cleartext http:// base URLs are only allowed for loopback hosts "
            "(localhost, 127.0.0.1, ::1); use https:// for remote hosts"
        )
    return raw.rstrip("/")


def key_for(provider: str) -> str:
    """Return the API key for ``provider``, or ``""`` when unset."""
    p = provider.lower()
    if p == "gemini":
        return setting("GEMINI_API_KEY") or setting("GOOGLE_API_KEY")
    if p == "anthropic":
        return setting("ANTHROPIC_API_KEY")
    if p == "openai":
        return setting("OPENAI_API_KEY")
    return ""


def _configured_base_url(provider: str) -> str:
    """Return the configured base URL for ``provider`` without a trailing slash."""
    p = provider.lower()
    var = _URL_VARS.get(p)
    raw = (setting(var) if var else "") or _DEFAULT_URLS.get(p, "")
    return raw.rstrip("/")


def base_url(provider: str) -> str:
    """Return the configured base URL for ``provider`` without a trailing slash."""
    return _configured_base_url(provider)


def available(model: str) -> bool:
    """Return True when ``model`` is well-formed and its provider can be called."""
    try:
        provider, _ = parse(model)
    except ValueError:
        return False
    if key_for(provider):
        return True
    return provider == "openai" and bool(setting("OPENAI_BASE_URL"))


def mask_key(key: str) -> str:
    """Return a masked preview showing at most the last 4 characters, never the full key."""
    s = (key or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "••••"
    return f"••••••••••••{s[-4:]}"


def _setting_with_source(name: str, keys_cfg: dict | None = None) -> tuple[str, str | None, str | None]:
    """Return ``(value, source, env_var)`` matching ``setting()`` precedence."""
    env_val = (os.environ.get(name) or "").strip()
    if env_val:
        return env_val, "env", name
    cleaned, _ = _read_config_setting(name, keys_cfg)
    if cleaned:
        return cleaned, "localie.json", None
    return "", None, None


def provider_info(provider: str) -> dict:
    """Return sanitized provider credential metadata (never includes raw secrets)."""
    p = (provider or "").strip().lower()
    if p not in PROVIDERS:
        raise ValueError(f"unknown provider: {provider!r} (expected one of {', '.join(PROVIDERS)})")

    cfg = paths.load_config()
    keys_cfg = cfg.get("keys") if isinstance(cfg.get("keys"), dict) else {}

    active_key = ""
    key_source: str | None = None
    key_env_var: str | None = None
    for var in _KEY_VARS[p]:
        val, src, evar = _setting_with_source(var, keys_cfg)
        if val:
            active_key, key_source, key_env_var = val, src, evar
            break

    has_stored_key = any(bool(str(keys_cfg.get(v.lower()) or "").strip()) for v in _KEY_VARS[p])

    url_var = _URL_VARS[p]
    custom_url, url_source, url_env_var = _setting_with_source(url_var, keys_cfg)
    has_stored_url = bool(str(keys_cfg.get(url_var.lower()) or "").strip())

    configured = bool(active_key) or (p == "openai" and bool(custom_url))
    key_error = _provider_key_error(p, keys_cfg)
    info = {
        "id": p,
        "name": _PROVIDER_LABELS[p],
        "configured": configured,
        "masked_key": mask_key(active_key),
        "source": key_source or (url_source if configured else None),
        "env_var": key_env_var,
        "has_stored_key": has_stored_key,
        "base_url": custom_url,
        "default_base_url": _DEFAULT_URLS[p],
        "base_url_source": url_source,
        "base_url_env_var": url_env_var,
        "has_stored_url": has_stored_url,
    }
    if key_error:
        info["key_error"] = key_error
    return info


def all_provider_info() -> list[dict]:
    """Return sanitized credential metadata for all direct API providers."""
    return [provider_info(p) for p in PROVIDERS]


def _extract_error_detail(body: str) -> str:
    text = (body or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("status") or err.get("type")
                if msg:
                    return str(msg).strip()
            elif isinstance(err, str) and err.strip():
                return err.strip()
            msg = parsed.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()
    except json.JSONDecodeError:
        pass
    return text


def _url_origin(url: str) -> tuple[str, str, int] | None:
    """Normalize an HTTP(S) URL to ``(scheme, lowercase_host, effective_port)``."""
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _has_stored_key(provider: str) -> bool:
    """Return True when ``localie.json`` contains a non-empty stored API key for ``provider``."""
    p = provider.lower()
    if p not in _KEY_VARS:
        return False
    cfg = paths.load_config()
    keys_cfg = cfg.get("keys") if isinstance(cfg.get("keys"), dict) else {}
    return any(bool(str(keys_cfg.get(v.lower()) or "").strip()) for v in _KEY_VARS[p])


def _is_unsaved_draft_origin(provider: str, draft_url: str) -> bool:
    """Return True when ``draft_url`` differs in origin from both configured and default URLs."""
    draft_origin = _url_origin(draft_url)
    if draft_origin is None:
        return True
    allowed = {
        origin
        for candidate in (_configured_base_url(provider), _DEFAULT_URLS.get(provider, ""))
        if (origin := _url_origin(candidate)) is not None
    }
    return draft_origin not in allowed


def test_connection(
    provider: str,
    timeout: float = 8.0,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict:
    """Execute a lightweight, zero-token live check against ``provider`` (timeout <= 10s).

    Optional ``api_key`` and ``base_url`` overrides are evaluated strictly in memory without
    persisting to ``localie.json``. Environment-variable-controlled credentials and base URLs
    always take precedence and cannot be overridden by draft values. Stored or environment
    API keys are never sent to unsaved draft URL origins.
    """
    p = (provider or "").strip().lower()
    if p not in PROVIDERS:
        raise ValueError(f"unknown provider: {provider!r} (expected one of {', '.join(PROVIDERS)})")
    limit = max(1.0, min(float(timeout), 10.0))

    env_key_controlled = any(bool((os.environ.get(v) or "").strip()) for v in _KEY_VARS[p])
    env_url_controlled = bool((os.environ.get(_URL_VARS[p]) or "").strip())

    has_key_override = isinstance(api_key, str) and bool(api_key.strip()) and not env_key_controlled
    has_url_override = isinstance(base_url, str) and not env_url_controlled
    is_draft = has_key_override or has_url_override

    def _result(status: str, ok: bool, message: str, latency_ms: int | None = None) -> dict:
        out: dict = {
            "provider": p,
            "kind": "api",
            "status": status,
            "ok": ok,
            "message": message,
        }
        if latency_ms is not None:
            out["latency_ms"] = latency_ms
        if is_draft:
            out["draft"] = True
        return out

    is_unsaved_origin = False
    if has_url_override:
        cleaned_url = base_url.strip()
        if cleaned_url:
            try:
                validated = validate_base_url(cleaned_url)
            except ValueError as exc:
                scrub_key = api_key.strip() if has_key_override else ""
                return _result("unreachable", False, _scrub(str(exc), scrub_key)[:260] or "Invalid base URL", 0)
            custom_url = validated
            base = validated
            is_unsaved_origin = _is_unsaved_draft_origin(p, validated)
        else:
            custom_url = ""
            base = _DEFAULT_URLS[p].rstrip("/")
    else:
        custom_url = setting(_URL_VARS[p])
        base = _configured_base_url(p)

    if is_unsaved_origin:
        if env_key_controlled:
            return _result(
                "blocked",
                False,
                "Save the custom base URL before testing with the environment API key.",
                0,
            )
        if has_key_override:
            key = api_key.strip()
        else:
            if _has_stored_key(p):
                return _result(
                    "blocked",
                    False,
                    "Enter a draft API key or save the custom base URL before testing.",
                    0,
                )
            key = ""
    else:
        key = api_key.strip() if has_key_override else key_for(p)

    if not key and not (p == "openai" and custom_url):
        key_err = None if (has_key_override or is_unsaved_origin) else _provider_key_error(p)
        if key_err:
            return _result("auth_error", False, key_err)
        return _result("not_configured", False, "Not configured")

    headers: dict[str, str] = {"Accept": "application/json"}
    if p == "gemini":
        url = f"{base}/v1beta/models?pageSize=1"
        headers["x-goog-api-key"] = key
    elif p == "anthropic":
        url = f"{base}/v1/models?limit=1"
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
    else:
        url = f"{base}/models"
        if key:
            headers["Authorization"] = f"Bearer {key}"

    started = time.monotonic()
    conn: http.client.HTTPConnection | None = None
    try:
        validate_base_url(base)
        conn, target, extra_headers = _open_connection(url, limit)
        req_headers = dict(headers)
        req_headers.update(extra_headers)
        conn.request("GET", target, headers=req_headers)
        resp = conn.getresponse()
        latency_ms = int((time.monotonic() - started) * 1000)
        if 200 <= resp.status < 300:
            resp.read(4096)
            return _result("ok", True, "Connected", latency_ms)
        try:
            body = resp.read(4096).decode("utf-8", errors="replace")
        except OSError:
            body = ""
        if 300 <= resp.status < 400:
            return _result("unreachable", False, f"HTTP {resp.status}: Redirects are not allowed", latency_ms)
        detail = _scrub(_extract_error_detail(body), key)[:220]
        is_auth = _is_auth_error(resp.status, body)
        status = "auth_error" if is_auth else "unreachable"
        prefix = f"Authentication failed (HTTP {resp.status})" if is_auth else f"HTTP {resp.status}"
        msg = _scrub(f"{prefix}: {detail}" if detail else prefix, key)[:260]
        return _result(status, False, msg, latency_ms)
    except (ValueError, urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return _result("unreachable", False, _scrub(str(exc), key)[:260] or "Connection failed", latency_ms)
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


@dataclass
class ApiReply:
    """Outcome of a single API call, shaped to match the runner's Reply fields."""

    text: str = ""
    tokens_in: int = 0
    cached_tokens: int = 0
    tokens_out: int = 0
    cached_in: int = 0
    cache_write_in: int = 0
    cost_usd: float | None = None
    cost_unknown: bool = False
    seconds: float = 0.0
    failure: str = ""        # "", "quota", "rate", "auth", "blocked", "error", "stopped"
    message: str = ""
    wait: float | None = None
    truncated: bool = False
    finish_reason: str = ""

    def __post_init__(self) -> None:
        if self.cached_in and not self.cached_tokens:
            self.cached_tokens = self.cached_in
        elif self.cached_tokens and not self.cached_in:
            self.cached_in = self.cached_tokens


def price_table() -> dict:
    """Return the bundled token price table (cached)."""
    global _PRICES_CACHE
    if _PRICES_CACHE is None:
        try:
            _PRICES_CACHE = json.loads(PRICES_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            _PRICES_CACHE = {"updated": "", "providers": {}}
    return _PRICES_CACHE


def price_updated() -> str:
    """Return the ISO date string when the bundled price table was last updated."""
    return str(price_table().get("updated") or "")


def priced_models() -> dict[str, list[str]]:
    """Return bundled priced model IDs grouped by direct API provider."""
    providers = price_table().get("providers") or {}
    return {
        p: list((providers.get(p) or {}).keys())
        for p in PROVIDERS
    }


_MODEL_PREFIXES = ("models/", "openai/", "anthropic/", "google/", "gemini/")


def _normalize_model_name(model_name: str, provider: str = "") -> str:
    """Strip common resource/vendor prefixes (e.g. ``models/``, ``openai/``) for price lookups."""
    target = (model_name or "").strip().lower().lstrip("/")
    prefixes = _MODEL_PREFIXES
    prov = (provider or "").strip().lower()
    if prov and f"{prov}/" not in prefixes:
        prefixes = (*prefixes, f"{prov}/")
    changed = True
    while changed and target:
        changed = False
        for prefix in prefixes:
            if target.startswith(prefix):
                target = target[len(prefix):].lstrip("/")
                changed = True
                break
    return target


CHARS_PER_TOKEN_IN = 4.0
DEFAULT_ANTHROPIC_CACHE_MIN_TOKENS = 1024


_SNAPSHOT_SUFFIX_RE = re.compile(
    r"(?:"
    r"\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"  # ISO date YYYY-MM-DD
    r"|\d{4}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"  # compact date YYYYMMDD
    r"|(?!000)\d{3}"                                   # three-digit revision 001..999
    r"|latest"                                         # rolling latest alias
    r")"
)


def _is_snapshot_suffix(suffix: str) -> bool:
    """Return True when ``suffix`` is a recognized dated snapshot, revision, or ``latest`` alias."""
    return bool(_SNAPSHOT_SUFFIX_RE.fullmatch(suffix))


def _price_entry(provider: str, model_name: str) -> dict | None:
    """Look up a bundled model entry by case-insensitive exact match then snapshot-suffixed prefix."""
    providers = price_table().get("providers") or {}
    models = providers.get((provider or "").lower())
    if not isinstance(models, dict):
        return None
    target = _normalize_model_name(model_name, provider)
    if not target:
        return None
    # Exact match first (case-insensitive)
    for k, entry in models.items():
        if k.lower() == target and isinstance(entry, dict):
            return entry
    # Longest hyphen-delimited prefix match with a recognized snapshot/revision suffix
    # (e.g. "claude-sonnet-4-5-20250929" -> "claude-sonnet-4-5", "gemini-2.5-flash-001" -> "gemini-2.5-flash")
    best_key = ""
    best_entry = None
    for k, entry in models.items():
        kl = k.lower()
        if not isinstance(entry, dict) or not target.startswith(kl + "-"):
            continue
        suffix = target[len(kl) + 1 :]
        if _is_snapshot_suffix(suffix) and len(kl) > len(best_key):
            best_key = kl
            best_entry = entry
    return best_entry


def price_for(provider: str, model_name: str) -> dict[str, float] | None:
    """Look up per-million token rates (``in``, ``out``, ``cached_in``) for a provider/model, or None."""
    entry = _price_entry(provider, model_name)
    if entry is None:
        return None
    return {
        "in": float(entry.get("in", 0.0)),
        "out": float(entry.get("out", 0.0)),
        "cached_in": float(entry.get("cached_in", entry.get("in", 0.0))),
    }


def cache_min_tokens(provider: str, model_name: str) -> int | None:
    """Return the minimum cacheable prefix length in tokens for a provider/model, or None if unlisted."""
    entry = _price_entry(provider, model_name)
    if entry is None or entry.get("cache_min_tokens") is None:
        return None
    try:
        val = int(entry["cache_min_tokens"])
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


_OPENAI_COMPLETION_TOKEN_PREFIXES = ("o1", "o3", "o4", "gpt-5")


def _openai_token_param(model_name: str) -> str:
    """Return the OpenAI chat-completions output token parameter name for ``model_name``."""
    target = _normalize_model_name(model_name, "openai")
    for prefix in _OPENAI_COMPLETION_TOKEN_PREFIXES:
        if target == prefix or target.startswith((prefix + "-", prefix + ".")):
            return "max_completion_tokens"
    return "max_tokens"


def _output_token_limit(provider: str, model_name: str) -> int:
    """Return the effective output token cap for ``provider``/``model_name``."""
    cap: int | None = None
    entry = _price_entry(provider, model_name)
    if entry is not None:
        raw_cap = entry.get("max_output_tokens")
        if isinstance(raw_cap, int) and not isinstance(raw_cap, bool) and raw_cap > 0:
            cap = raw_cap
    if cap is None and (provider or "").strip().lower() == "anthropic":
        if _normalize_model_name(model_name, provider).startswith("claude-3-5-"):
            cap = 8192
    return min(MAX_OUTPUT_TOKENS, cap) if cap is not None else MAX_OUTPUT_TOKENS


_REASONING_HEADROOM_TOKENS = 4096


def _capped_output(limit: int, max_tokens: int | None, thinking: int = 0) -> int:
    """``limit`` lowered to a caller's ``max_tokens``. Reasoning counts as output too, so ``thinking``
    tokens are added on top: a small cap must never eat the answer itself."""
    if max_tokens is None or max_tokens <= 0:
        return limit
    return min(limit, int(max_tokens) + max(0, thinking))


def calculate_cost(
    provider: str,
    model_name: str,
    tokens_in: int,
    tokens_out: int,
    cached_in: int = 0,
    cache_write_in: int = 0,
) -> float | None:
    """Compute USD cost for one call from the bundled price table, or None when unlisted."""
    rates = price_for(provider, model_name)
    if rates is None:
        return None
    billable_in = max(0, int(tokens_in))
    cached = max(0, int(cached_in))
    cache_write = max(0, int(cache_write_in))
    out = max(0, int(tokens_out))
    cache_write_rate = rates["in"] * (1.25 if (provider or "").lower() == "anthropic" else 1.0)
    return (
        billable_in * rates["in"]
        + cached * rates["cached_in"]
        + cache_write * cache_write_rate
        + out * rates["out"]
    ) / 1_000_000.0


def _scrub(text: str, key: str) -> str:
    return text.replace(key, "***") if key else text


def _is_auth_error(status: int, body: str) -> bool:
    if status in (401, 403):
        return True
    if status == 400:
        low = (body or "").lower()
        return any(term in low for term in _AUTH_ERROR_TERMS)
    return False


def _classify(status: int, body: str) -> str:
    if _is_auth_error(status, body):
        return "auth"
    if status == 402:
        return "quota"
    low = (body or "").lower()
    if status == 400:
        if any(term in low for term in _QUOTA_TERMS):
            return "quota"
        if any(term in low for term in _BLOCK_TERMS):
            return "blocked"
        return "error"
    if status == 429:
        return "quota" if any(term in low for term in _QUOTA_TERMS) else "rate"
    if status in _RATE_STATUSES:
        return "rate"
    return "error"


_DURATION_RE = re.compile(r"(?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)\s*)+", re.I)
_DURATION_PART_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", re.I)
_DURATION_SCALE = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
_RETRY_KEYS = ("retryDelay", "retry_delay", "retryAfter", "retry_after")


def _parse_duration(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        val = float(value)
        return val if math.isfinite(val) and val >= 0 else None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        val = float(raw)
        return val if math.isfinite(val) and val >= 0 else None
    except ValueError:
        pass
    if not _DURATION_RE.fullmatch(raw):
        return None
    total = 0.0
    for num, unit in _DURATION_PART_RE.findall(raw):
        total += float(num) * _DURATION_SCALE[unit.lower()]
    return total if math.isfinite(total) and total >= 0 else None


def _retry_from_body(body: str) -> float | None:
    if not body:
        return None
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if not isinstance(data, dict):
        return None
    containers: list[dict] = [data]
    err = data.get("error")
    if isinstance(err, dict):
        containers.append(err)
        details = err.get("details")
        if isinstance(details, list):
            containers.extend(item for item in details if isinstance(item, dict))
    for obj in containers:
        for key in _RETRY_KEYS:
            if key in obj:
                parsed = _parse_duration(obj.get(key))
                if parsed is not None:
                    return parsed
    return None


def _retry_after(headers, body: str = "") -> float | None:
    raw = None
    if headers:
        raw = headers.get("Retry-After")
        if raw is None and isinstance(headers, dict):
            for k, v in headers.items():
                if str(k).lower() == "retry-after":
                    raw = v
                    break
    if raw is not None:
        text = str(raw).strip()
        if text:
            try:
                val = float(text)
                if math.isfinite(val) and val >= 0:
                    return val
            except ValueError:
                try:
                    dt = email.utils.parsedate_to_datetime(text)
                except (TypeError, ValueError, IndexError, OverflowError):
                    dt = None
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    return _retry_from_body(body)


_GEMINI_VERSION_RE = re.compile(r"^gemini-(\d+)(?:\.(\d+))?(?:-|$)")
_GEMINI_PRO_RE = re.compile(r"^gemini-\d+(?:\.\d+)?-pro(?:-|$)")
_GEMINI_PRO_MIN_THINKING_BUDGET = 128
_GEMINI_REVIEW_DEFAULT_THINKING_BUDGET = 128
_OPENAI_REASONING_PREFIXES = ("gpt-5", "o1", "o3", "o4")
_OPENAI_REASONING_EFFORT_PREFIXES = ("gpt-5", "o3", "o4")
_OPENAI_KNOWN_PREFIXES = ("gpt-5", "gpt-4.1", "gpt-4o", "o1", "o3", "o4")
_OPENAI_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high"})


def _matches_model_prefix(target: str, prefixes: tuple[str, ...]) -> bool:
    return any(target == p or target.startswith((p + "-", p + ".")) for p in prefixes)


def _is_gemini_thinking_model(model_name: str) -> bool:
    """Return True for Gemini 2.5+ models that support ``thinkingConfig``."""
    target = _normalize_model_name(model_name, "gemini")
    m = _GEMINI_VERSION_RE.match(target)
    if not m:
        return False
    major = int(m.group(1))
    minor = int(m.group(2) or 0)
    return (major, minor) >= (2, 5)


def _is_gemini_pro_model(model_name: str) -> bool:
    """Return True for Gemini Pro models that reject ``thinkingBudget: 0``."""
    target = _normalize_model_name(model_name, "gemini")
    return bool(_GEMINI_PRO_RE.match(target))


def _is_openai_reasoning_model(model_name: str) -> bool:
    """Return True for OpenAI reasoning models (``gpt-5*``, ``o1*``, ``o3*``, ``o4*``)."""
    target = _normalize_model_name(model_name, "openai")
    return _matches_model_prefix(target, _OPENAI_REASONING_PREFIXES)


def _supports_openai_reasoning_effort(model_name: str) -> bool:
    """Return True for OpenAI models that accept the ``reasoning_effort`` parameter."""
    target = _normalize_model_name(model_name, "openai")
    return _matches_model_prefix(target, _OPENAI_REASONING_EFFORT_PREFIXES)


def _is_openai_cache_key_model(model_name: str) -> bool:
    """Return True for recognized OpenAI models that accept ``prompt_cache_key``."""
    target = _normalize_model_name(model_name, "openai")
    if not target:
        return False
    return _matches_model_prefix(target, _OPENAI_KNOWN_PREFIXES) or price_for("openai", model_name) is not None


def _is_openai_api_base_url(url: str) -> bool:
    """Return True when ``url`` targets the official ``https://api.openai.com`` endpoint."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    return parsed.scheme.lower() == "https" and host == "api.openai.com"


def _parse_nonneg_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = int(text)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _resolve_thinking_budget(
    model_name: str,
    phase: str = "",
    thinking_budget: int | str | None = None,
) -> int | None:
    """Resolve Gemini 2.5+ ``thinkingBudget`` from caller override, env var, or model/phase defaults."""
    if not _is_gemini_thinking_model(model_name):
        return None
    is_pro = _is_gemini_pro_model(model_name)
    budget = _parse_nonneg_int(thinking_budget)
    if budget is None:
        budget = _parse_nonneg_int(os.environ.get("LOCALIE_API_THINKING_BUDGET"))
    if budget is None:
        if is_pro:
            budget = _GEMINI_PRO_MIN_THINKING_BUDGET
        elif (phase or "").strip().lower() == "review":
            budget = _GEMINI_REVIEW_DEFAULT_THINKING_BUDGET
        else:
            budget = 0
    if is_pro and budget < _GEMINI_PRO_MIN_THINKING_BUDGET:
        budget = _GEMINI_PRO_MIN_THINKING_BUDGET
    return budget


def _resolve_reasoning_effort(
    model_name: str,
    reasoning_effort: str | None = None,
) -> str | None:
    """Resolve OpenAI ``reasoning_effort`` from caller override, env var, or default ``"low"``."""
    if not _supports_openai_reasoning_effort(model_name):
        return None
    for raw in (reasoning_effort, os.environ.get("LOCALIE_API_REASONING_EFFORT")):
        if raw is None:
            continue
        cleaned = str(raw).strip().lower()
        if cleaned in _OPENAI_REASONING_EFFORTS:
            return cleaned
    return "low"


def _openai_prompt_cache_key(prefix: str, phase: str = "") -> str:
    """Return a deterministic OpenAI ``prompt_cache_key`` (<= 64 chars) from system prefix and phase."""
    norm_phase = re.sub(r"[^a-z0-9_-]+", "", (phase or "").strip().lower())[:16] or "default"
    digest = hashlib.sha256(f"{norm_phase}\0{prefix}".encode("utf-8")).hexdigest()[:32]
    return f"localie:{norm_phase}:{digest}"


def _build_request(
    provider: str,
    model_name: str,
    prompt: str | PromptParts,
    key: str,
    max_tokens: int | None = None,
    cache_static: bool = True,
    *,
    phase: str = "",
    thinking_budget: int | str | None = None,
    reasoning_effort: str | None = None,
) -> urllib.request.Request:
    base = base_url(provider)
    headers = {"Content-Type": "application/json"}
    if isinstance(prompt, PromptParts):
        static = prompt.static if prompt.static and prompt.static.strip() else ""
        shared = prompt.shared if prompt.shared and prompt.shared.strip() else ""
        dynamic = prompt.dynamic
    else:
        static = ""
        shared = ""
        dynamic = prompt
    prefix_blocks = [p for p in (static, shared) if p]
    if provider == "gemini":
        encoded_model = urllib.parse.quote(model_name, safe="")
        url = f"{base}/v1beta/models/{encoded_model}:generateContent"
        headers["x-goog-api-key"] = key
        payload: dict = {}
        if prefix_blocks:
            payload["systemInstruction"] = {"parts": [{"text": p} for p in prefix_blocks]}
        payload["contents"] = [{"role": "user", "parts": [{"text": dynamic}]}]
        payload["safetySettings"] = [{"category": c, "threshold": "BLOCK_NONE"} for c in _SAFETY_CATEGORIES]
        limit = _output_token_limit("gemini", model_name)
        budget = _resolve_thinking_budget(model_name, phase=phase, thinking_budget=thinking_budget)
        max_out = _capped_output(limit, max_tokens, budget or 0)
        if budget is not None:
            max_budget = max(0, max_out - 1)
            if budget > max_budget:
                budget = max_budget
            if _is_gemini_pro_model(model_name) and max_budget >= _GEMINI_PRO_MIN_THINKING_BUDGET:
                budget = max(budget, _GEMINI_PRO_MIN_THINKING_BUDGET)
        gen_cfg: dict = {"maxOutputTokens": max_out}
        if budget is not None:
            gen_cfg["thinkingConfig"] = {"thinkingBudget": budget}
        payload["generationConfig"] = gen_cfg
    elif provider == "anthropic":
        url = f"{base}/v1/messages"
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        payload = {
            "model": model_name,
            "max_tokens": _capped_output(_output_token_limit("anthropic", model_name), max_tokens),
        }
        if prefix_blocks:
            threshold = cache_min_tokens("anthropic", model_name) or DEFAULT_ANTHROPIC_CACHE_MIN_TOKENS
            system_blocks: list[dict] = []
            cum_chars = 0
            for text in prefix_blocks:
                cum_chars += len(text)
                block: dict = {"type": "text", "text": text}
                if cache_static and round(cum_chars / CHARS_PER_TOKEN_IN) >= threshold:
                    block["cache_control"] = {"type": "ephemeral"}
                system_blocks.append(block)
            payload["system"] = system_blocks
        payload["messages"] = [{"role": "user", "content": dynamic}]
    else:
        url = f"{base}/chat/completions"
        if key:
            headers["Authorization"] = f"Bearer {key}"
        messages: list[dict] = []
        system_prefix = "\n\n".join(prefix_blocks)
        if system_prefix:
            messages.append({"role": "system", "content": system_prefix})
        messages.append({"role": "user", "content": dynamic})
        payload = {
            "model": model_name,
            "messages": messages,
            _openai_token_param(model_name): _capped_output(
                _output_token_limit("openai", model_name), max_tokens,
                _REASONING_HEADROOM_TOKENS if _is_openai_reasoning_model(model_name) else 0),
        }
        effort = _resolve_reasoning_effort(model_name, reasoning_effort=reasoning_effort)
        if effort is not None:
            payload["reasoning_effort"] = effort
        if (
            cache_static
            and system_prefix
            and _is_openai_cache_key_model(model_name)
            and _is_openai_api_base_url(base)
        ):
            payload["prompt_cache_key"] = _openai_prompt_cache_key(system_prefix, phase)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(url, data=body, headers=headers, method="POST")


def _parse_gemini(data: dict) -> ApiReply:
    usage = data.get("usageMetadata") or {}
    cached_in = int(usage.get("cachedContentTokenCount") or 0)
    prompt_tokens = int(usage.get("promptTokenCount") or 0)
    tokens_in = max(0, prompt_tokens - cached_in)
    tokens_out = int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
    block_reason = (data.get("promptFeedback") or {}).get("blockReason")
    if block_reason:
        return ApiReply(tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
                        failure="blocked", message=str(block_reason))
    candidates = data.get("candidates") or []
    if not candidates:
        return ApiReply(tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
                        failure="blocked", message="no candidates")
    cand = candidates[0]
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text") or "" for p in parts if isinstance(p, dict) and not p.get("thought"))
    finish = str(cand.get("finishReason") or "")
    if finish in _GEMINI_BLOCK_REASONS:
        return ApiReply(tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
                        failure="blocked", message=finish, finish_reason=finish)
    return ApiReply(text=text, tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
                    truncated=(finish == "MAX_TOKENS"), finish_reason=finish)


def _parse_anthropic(data: dict) -> ApiReply:
    blocks = data.get("content") or []
    text = "".join(b.get("text") or "" for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    usage = data.get("usage") or {}
    cached_in = int(usage.get("cache_read_input_tokens") or 0)
    cache_write_in = int(usage.get("cache_creation_input_tokens") or 0)
    tokens_in = int(usage.get("input_tokens") or 0)
    tokens_out = int(usage.get("output_tokens") or 0)
    stop_reason = str(data.get("stop_reason") or "")
    if stop_reason == "refusal":
        return ApiReply(
            text=text, tokens_in=tokens_in, tokens_out=tokens_out,
            cached_in=cached_in, cache_write_in=cache_write_in,
            failure="blocked", message="refusal", finish_reason=stop_reason,
        )
    return ApiReply(
        text=text, tokens_in=tokens_in, tokens_out=tokens_out,
        cached_in=cached_in, cache_write_in=cache_write_in,
        truncated=(stop_reason == "max_tokens"), finish_reason=stop_reason,
    )


def _parse_openai(data: dict) -> ApiReply:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    details = usage.get("prompt_tokens_details") or {}
    cached_in = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    tokens_in = max(0, prompt_tokens - cached_in)
    tokens_out = int(usage.get("completion_tokens") or 0)
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ApiReply(
            tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
            failure="error", message="no choices",
        )
    choice = choices[0]
    msg = choice.get("message")
    if not isinstance(msg, dict):
        msg = {}
    content = msg.get("content")
    text = "" if content is None else str(content)
    refusal = msg.get("refusal")
    refusal_text = str(refusal).strip() if refusal is not None else ""
    finish_reason = str(choice.get("finish_reason") or "")
    if finish_reason == "content_filter":
        return ApiReply(
            text=text, tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
            failure="blocked", message="content_filter", finish_reason=finish_reason,
        )
    if refusal_text:
        return ApiReply(
            tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
            failure="blocked", message=refusal_text, finish_reason=finish_reason,
        )
    return ApiReply(
        text=text, tokens_in=tokens_in, tokens_out=tokens_out, cached_in=cached_in,
        truncated=(finish_reason == "length"), finish_reason=finish_reason,
    )


def _parse_response(provider: str, data: object) -> ApiReply:
    if not isinstance(data, dict):
        raise TypeError(f"expected JSON object, got {type(data).__name__}")
    if provider == "gemini":
        return _parse_gemini(data)
    if provider == "anthropic":
        return _parse_anthropic(data)
    return _parse_openai(data)


def _open_connection(url: str, timeout: float) -> tuple[http.client.HTTPConnection, str, dict[str, str]]:
    validate_base_url(url)
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    assert host is not None
    port = parsed.port
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"

    extra_headers: dict[str, str] = {}
    proxies = urllib.request.getproxies()
    proxy_raw = proxies.get(scheme) if not urllib.request.proxy_bypass(host) else None
    if proxy_raw:
        proxy_url = urllib.parse.urlsplit(proxy_raw if "://" in proxy_raw else f"{scheme}://{proxy_raw}")
        proxy_host = proxy_url.hostname
        if not proxy_host:
            raise ValueError(f"invalid proxy URL: {proxy_raw!r}")
        proxy_port = proxy_url.port or (443 if proxy_url.scheme.lower() == "https" else 80)
        proxy_headers: dict[str, str] = {}
        if proxy_url.username is not None:
            user = urllib.parse.unquote(proxy_url.username)
            pwd = urllib.parse.unquote(proxy_url.password or "")
            token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
            proxy_headers["Proxy-Authorization"] = f"Basic {token}"
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                proxy_host, proxy_port, timeout=timeout, context=ssl.create_default_context()
            )
            conn.set_tunnel(host, port or 443, headers=proxy_headers or None)
            return conn, target, extra_headers
        conn = http.client.HTTPConnection(proxy_host, proxy_port, timeout=timeout)
        extra_headers.update(proxy_headers)
        return conn, url, extra_headers

    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    return conn, target, extra_headers


def _abort_connection(conn: http.client.HTTPConnection) -> None:
    sock = conn.sock
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            # On Windows, sock.close() only decrements _io_refs while HTTPResponse's
            # makefile() holds a reference, leaving Winsock recv() blocked.
            super(socket.socket, sock).close()
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    try:
        conn.close()
    except OSError:
        pass


def call(
    model: str,
    prompt: str | PromptParts,
    stop: threading.Event | None = None,
    timeout: float = 600.0,
    max_tokens: int | None = None,
    cache_static: bool = True,
    *,
    phase: str = "",
    thinking_budget: int | str | None = None,
    reasoning_effort: str | None = None,
) -> ApiReply:
    """Call an API model once and return an ``ApiReply``; never raises."""
    try:
        provider, model_name = parse(model)
    except ValueError as exc:
        return ApiReply(failure="error", message=str(exc))

    if not available(model):
        key_err = _provider_key_error(provider)
        if key_err:
            return ApiReply(failure="auth", message=key_err)
        return ApiReply(
            failure="auth",
            message=f'no API key for {provider}: set {provider.upper()}_API_KEY or add it to localie.json under "keys"',
        )

    if stop is not None and stop.is_set():
        return ApiReply(failure="stopped")

    key = key_for(provider)
    started = time.monotonic()
    conn: http.client.HTTPConnection | None = None
    done = threading.Event()
    try:
        req = _build_request(
            provider,
            model_name,
            prompt,
            key,
            max_tokens=max_tokens,
            cache_static=cache_static,
            phase=phase,
            thinking_budget=thinking_budget,
            reasoning_effort=reasoning_effort,
        )
        conn, target, extra_headers = _open_connection(req.full_url, timeout)
        if stop is not None:
            active_conn = conn

            def _watch() -> None:
                while not done.is_set():
                    if stop.wait(0.05):
                        while not done.is_set():
                            _abort_connection(active_conn)
                            done.wait(0.05)
                        return

            threading.Thread(target=_watch, name="api-stop-watcher", daemon=True).start()

        headers = dict(req.header_items())
        headers.update(extra_headers)
        conn.request(req.get_method(), target, body=req.data, headers=headers)
        resp = conn.getresponse()
        if resp.status < 200 or resp.status >= 300:
            try:
                body = resp.read(65536).decode("utf-8", errors="replace")
            except OSError:
                body = ""
            if stop is not None and stop.is_set():
                return ApiReply(seconds=time.monotonic() - started, failure="stopped")
            safe_body = _scrub(body, key)
            return ApiReply(
                seconds=time.monotonic() - started,
                failure=_classify(resp.status, body),
                message=f"HTTP {resp.status}: {safe_body[:300]}",
                wait=_retry_after(resp.headers, body),
            )
        max_bytes = _max_response_bytes()
        raw_bytes = resp.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            return ApiReply(
                seconds=time.monotonic() - started,
                failure="error",
                message=f"API response exceeded maximum size limit ({max_bytes} bytes)",
            )
        raw = raw_bytes.decode("utf-8", errors="replace")
        if stop is not None and stop.is_set() and not raw:
            return ApiReply(seconds=time.monotonic() - started, failure="stopped")
        reply = _parse_response(provider, json.loads(raw))
    except Exception as exc:
        if stop is not None and stop.is_set():
            return ApiReply(seconds=time.monotonic() - started, failure="stopped")
        if not isinstance(
            exc,
            (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
                json.JSONDecodeError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
            ),
        ):
            raise
        return ApiReply(
            seconds=time.monotonic() - started,
            failure="error",
            message=_scrub(str(exc), key)[:300],
        )
    finally:
        done.set()
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    reply.seconds = time.monotonic() - started
    cost = calculate_cost(
        provider, model_name, reply.tokens_in, reply.tokens_out, reply.cached_in, reply.cache_write_in
    )
    if cost is None:
        reply.cost_usd = None
        reply.cost_unknown = True
    else:
        reply.cost_usd = cost
        reply.cost_unknown = False
    if reply.message:
        reply.message = _scrub(reply.message, key)[:300]
    if stop is not None and stop.is_set() and not reply.text:
        reply.failure = "stopped"
    return reply
