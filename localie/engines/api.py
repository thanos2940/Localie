"""Direct API calls (Gemini, Anthropic, OpenAI-compatible) used as a fallback from CLI agents."""
from __future__ import annotations

import http.client
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .. import paths

PREFIX = "api:"
PROVIDERS = ("gemini", "anthropic", "openai")
MAX_OUTPUT_TOKENS = int(os.environ.get("LOCALIE_API_MAX_TOKENS") or "16000")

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
_BLOCK_TERMS = ("safety", "content_filter", "content policy", "blocked", "prohibited")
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


def setting(name: str) -> str:
    """Read a setting from the environment first, then ``localie.json`` under ``keys``."""
    env_val = (os.environ.get(name) or "").strip()
    if env_val:
        return env_val
    keys = paths.load_config().get("keys")
    if isinstance(keys, dict):
        val = keys.get(name.lower())
        if val is not None:
            return str(val).strip()
    return ""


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


def base_url(provider: str) -> str:
    """Return the configured base URL for ``provider`` without a trailing slash."""
    p = provider.lower()
    var = _URL_VARS.get(p)
    raw = (setting(var) if var else "") or _DEFAULT_URLS.get(p, "")
    return raw.rstrip("/")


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
    keys = keys_cfg if keys_cfg is not None else paths.load_config().get("keys")
    if isinstance(keys, dict):
        val = keys.get(name.lower())
        if val is not None:
            cleaned = str(val).strip()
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
    return {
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


def test_connection(provider: str, timeout: float = 8.0) -> dict:
    """Execute a lightweight, zero-token live check against ``provider`` (timeout <= 10s)."""
    p = (provider or "").strip().lower()
    if p not in PROVIDERS:
        raise ValueError(f"unknown provider: {provider!r} (expected one of {', '.join(PROVIDERS)})")
    limit = max(1.0, min(float(timeout), 10.0))

    key = key_for(p)
    custom_url = setting(_URL_VARS[p])
    if not key and not (p == "openai" and custom_url):
        return {
            "provider": p,
            "kind": "api",
            "status": "not_configured",
            "ok": False,
            "message": f"Not configured",
        }

    base = base_url(p)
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

    req = urllib.request.Request(url, headers=headers, method="GET")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=limit) as resp:
            resp.read(4096)
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "provider": p,
            "kind": "api",
            "status": "ok",
            "ok": True,
            "message": "Connected",
            "latency_ms": latency_ms,
        }
    except urllib.error.HTTPError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        try:
            body = exc.read(16384).decode("utf-8", errors="replace")[:4000]
        except OSError:
            body = ""
        detail = _scrub(_extract_error_detail(body), key)[:220]
        low = body.lower()
        is_auth = exc.code in (401, 403) or (
            exc.code == 400 and any(term in low for term in _AUTH_ERROR_TERMS)
        )
        status = "auth_error" if is_auth else "unreachable"
        prefix = f"Authentication failed (HTTP {exc.code})" if is_auth else f"HTTP {exc.code}"
        msg = _scrub(f"{prefix}: {detail}" if detail else prefix, key)[:260]
        return {
            "provider": p,
            "kind": "api",
            "status": status,
            "ok": False,
            "message": msg,
            "latency_ms": latency_ms,
        }
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return {
            "provider": p,
            "kind": "api",
            "status": "unreachable",
            "ok": False,
            "message": _scrub(str(exc), key)[:260] or "Connection failed",
            "latency_ms": latency_ms,
        }


@dataclass
class ApiReply:
    """Outcome of a single API call, shaped to match the runner's Reply fields."""

    text: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
    failure: str = ""        # "", "quota", "rate", "auth", "blocked", "error", "stopped"
    message: str = ""
    wait: float | None = None


def _scrub(text: str, key: str) -> str:
    return text.replace(key, "***") if key else text


def _classify(status: int, body: str) -> str:
    low = (body or "").lower()
    if status == 400 and any(term in low for term in _BLOCK_TERMS):
        return "blocked"
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "quota" if any(term in low for term in _QUOTA_TERMS) else "rate"
    if status in _RATE_STATUSES:
        return "rate"
    return "error"


def _retry_after(headers) -> float | None:
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        val = float(str(raw).strip())
    except ValueError:
        return None
    return val if math.isfinite(val) and val >= 0 else None


def _build_request(provider: str, model_name: str, prompt: str, key: str) -> urllib.request.Request:
    base = base_url(provider)
    headers = {"Content-Type": "application/json"}
    if provider == "gemini":
        url = f"{base}/v1beta/models/{model_name}:generateContent"
        headers["x-goog-api-key"] = key
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "safetySettings": [{"category": c, "threshold": "BLOCK_NONE"} for c in _SAFETY_CATEGORIES],
            "generationConfig": {"maxOutputTokens": MAX_OUTPUT_TOKENS},
        }
    elif provider == "anthropic":
        url = f"{base}/v1/messages"
        headers["x-api-key"] = key
        headers["anthropic-version"] = "2023-06-01"
        payload = {
            "model": model_name,
            "max_tokens": MAX_OUTPUT_TOKENS,
            "messages": [{"role": "user", "content": prompt}],
        }
    else:
        url = f"{base}/chat/completions"
        if key:
            headers["Authorization"] = f"Bearer {key}"
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": MAX_OUTPUT_TOKENS,
        }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(url, data=body, headers=headers, method="POST")


def _parse_gemini(data: dict) -> ApiReply:
    usage = data.get("usageMetadata") or {}
    tokens_in = int(usage.get("promptTokenCount") or 0)
    tokens_out = int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
    block_reason = (data.get("promptFeedback") or {}).get("blockReason")
    if block_reason:
        return ApiReply(tokens_in=tokens_in, tokens_out=tokens_out, failure="blocked", message=str(block_reason))
    candidates = data.get("candidates") or []
    if not candidates:
        return ApiReply(tokens_in=tokens_in, tokens_out=tokens_out, failure="blocked", message="no candidates")
    cand = candidates[0]
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text") or "" for p in parts if isinstance(p, dict))
    finish = str(cand.get("finishReason") or "")
    if finish in _GEMINI_BLOCK_REASONS and not text:
        return ApiReply(tokens_in=tokens_in, tokens_out=tokens_out, failure="blocked", message=finish)
    return ApiReply(text=text, tokens_in=tokens_in, tokens_out=tokens_out)


def _parse_anthropic(data: dict) -> ApiReply:
    blocks = data.get("content") or []
    text = "".join(b.get("text") or "" for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    usage = data.get("usage") or {}
    tokens_in = (
        int(usage.get("input_tokens") or 0)
        + int(usage.get("cache_read_input_tokens") or 0)
        + int(usage.get("cache_creation_input_tokens") or 0)
    )
    tokens_out = int(usage.get("output_tokens") or 0)
    if str(data.get("stop_reason") or "") == "refusal":
        return ApiReply(text=text, tokens_in=tokens_in, tokens_out=tokens_out, failure="blocked", message="refusal")
    return ApiReply(text=text, tokens_in=tokens_in, tokens_out=tokens_out)


def _parse_openai(data: dict) -> ApiReply:
    choice = data["choices"][0]
    content = (choice.get("message") or {}).get("content")
    text = "" if content is None else str(content)
    usage = data.get("usage") or {}
    tokens_in = int(usage.get("prompt_tokens") or 0)
    tokens_out = int(usage.get("completion_tokens") or 0)
    if str(choice.get("finish_reason") or "") == "content_filter":
        return ApiReply(
            text=text, tokens_in=tokens_in, tokens_out=tokens_out, failure="blocked", message="content_filter"
        )
    return ApiReply(text=text, tokens_in=tokens_in, tokens_out=tokens_out)


def _parse_response(provider: str, data: object) -> ApiReply:
    if not isinstance(data, dict):
        raise TypeError(f"expected JSON object, got {type(data).__name__}")
    if provider == "gemini":
        return _parse_gemini(data)
    if provider == "anthropic":
        return _parse_anthropic(data)
    return _parse_openai(data)


def call(model: str, prompt: str, stop: threading.Event | None = None, timeout: float = 600.0) -> ApiReply:
    """Call an API model once and return an ``ApiReply``; never raises."""
    try:
        provider, model_name = parse(model)
    except ValueError as exc:
        return ApiReply(failure="error", message=str(exc))

    if not available(model):
        return ApiReply(
            failure="auth",
            message=f'no API key for {provider}: set {provider.upper()}_API_KEY or add it to localie.json under "keys"',
        )

    if stop is not None and stop.is_set():
        return ApiReply(failure="stopped")

    key = key_for(provider)
    req = _build_request(provider, model_name, prompt, key)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        reply = _parse_response(provider, json.loads(raw))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(16384).decode("utf-8", errors="replace")[:4000]
        except OSError:
            body = ""
        safe_body = _scrub(body, key)
        return ApiReply(
            seconds=time.monotonic() - started,
            failure=_classify(exc.code, body),
            message=f"HTTP {exc.code}: {safe_body[:300]}",
            wait=_retry_after(exc.headers),
        )
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        json.JSONDecodeError,
        KeyError,
        IndexError,
        TypeError,
    ) as exc:
        return ApiReply(
            seconds=time.monotonic() - started,
            failure="error",
            message=_scrub(str(exc), key)[:300],
        )

    reply.seconds = time.monotonic() - started
    if reply.message:
        reply.message = _scrub(reply.message, key)[:300]
    if stop is not None and stop.is_set() and not reply.text:
        reply.failure = "stopped"
    return reply
