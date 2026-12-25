"""Tests for localie.engines.api against a local fake HTTP server."""
from __future__ import annotations

import email.utils
import http.server
import json
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import pytest

from localie.core.prompts import PromptParts
from localie.engines import api
from localie.engines.api import available, call, is_api, parse

_ENV_VARS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
    "LOCALIE_API_THINKING_BUDGET",
    "LOCALIE_API_REASONING_EFFORT",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.setattr("localie.paths.load_config", lambda: {})
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def fake_server(clean_env, monkeypatch):
    recorded: list[tuple[str, dict[str, str], dict]] = []
    queue: deque[tuple[int, dict[str, str], dict]] = deque()
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw.decode("utf-8")) if raw else {}
            headers = {k.lower(): v for k, v in self.headers.items()}
            with lock:
                recorded.append((self.path, headers, body))
                status, resp_headers, resp_body = queue.popleft() if queue else (500, {}, {"error": "empty queue"})
            payload = json.dumps(resp_body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for k, v in resp_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    monkeypatch.setenv("GEMINI_BASE_URL", base)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", base)
    monkeypatch.setenv("OPENAI_BASE_URL", base)
    monkeypatch.setenv("GEMINI_API_KEY", "k-gem")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k-ant")
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")

    try:
        yield base, recorded, queue
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_parse_and_is_api():
    assert parse("api:gemini:gemini-3.8-flash") == ("gemini", "gemini-3.8-flash")
    assert parse("API:OpenAI:meta/llama-3:free") == ("openai", "meta/llama-3:free")
    for bad in ("gemini-3.8-flash", "api:foo:x", "api:gemini:"):
        with pytest.raises(ValueError):
            parse(bad)
    assert is_api("api:gemini:x") is True
    assert is_api("gemini-3.8-flash") is False
    assert is_api(None) is False


def test_available(monkeypatch):
    assert available("api:gemini:x") is False
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert available("api:gemini:x") is True
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "k")
    assert available("api:gemini:x") is True

    assert available("api:openai:x") is False
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:11434/v1")
    assert available("api:openai:x") is True

    assert available("api:anthropic:x") is False
    monkeypatch.setattr("localie.paths.load_config", lambda: {"keys": {"anthropic_api_key": "k-cfg"}})
    assert available("api:anthropic:x") is True


def test_gemini_success(fake_server):
    _, recorded, queue = fake_server
    queue.append((
        200,
        {},
        {
            "candidates": [
                {
                    "content": {"parts": [{"text": "1| Γειά"}, {"text": "\n2| Κόσμε"}]},
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30, "thoughtsTokenCount": 5},
        },
    ))
    reply = call("api:gemini:gemini-3.8-flash", "Translate")
    assert reply.text == "1| Γειά\n2| Κόσμε"
    assert reply.tokens_in == 120
    assert reply.tokens_out == 35
    assert reply.failure == ""

    path, headers, body = recorded[0]
    assert path == "/v1beta/models/gemini-3.8-flash:generateContent"
    assert "k-gem" not in path
    assert headers["x-goog-api-key"] == "k-gem"
    assert len(body["safetySettings"]) == 4
    assert all(s["threshold"] == "BLOCK_NONE" for s in body["safetySettings"])
    assert body["contents"][0]["parts"][0]["text"] == "Translate"
    assert body["generationConfig"]["maxOutputTokens"] == api.MAX_OUTPUT_TOKENS


def test_gemini_blocked(fake_server):
    _, _, queue = fake_server
    queue.append((200, {}, {"promptFeedback": {"blockReason": "SAFETY"}}))
    r1 = call("api:gemini:gemini-3.8-flash", "hi")
    assert r1.failure == "blocked"

    queue.append((200, {}, {"candidates": [{"finishReason": "SAFETY"}]}))
    r2 = call("api:gemini:gemini-3.8-flash", "hi")
    assert r2.failure == "blocked"


def test_anthropic_success_and_refusal(fake_server):
    _, recorded, queue = fake_server
    queue.append((
        200,
        {},
        {
            "content": [{"type": "text", "text": "1| Γειά"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 50},
        },
    ))
    r1 = call("api:anthropic:claude-sonnet-5-5", "Translate")
    assert r1.text == "1| Γειά"
    assert r1.tokens_in == 100
    assert r1.cached_in == 50
    assert r1.tokens_out == 20
    assert r1.cost_unknown is False
    assert r1.cost_usd == pytest.approx((100 * 3.0 + 50 * 0.30 + 20 * 15.0) / 1_000_000)
    assert r1.failure == ""

    path, headers, body = recorded[0]
    assert path == "/v1/messages"
    assert headers["x-api-key"] == "k-ant"
    assert headers["anthropic-version"] == "2023-06-01"
    assert body["max_tokens"] == 16000

    queue.append((200, {}, {"content": [], "stop_reason": "refusal", "usage": {"input_tokens": 10, "output_tokens": 0}}))
    r2 = call("api:anthropic:claude-sonnet-5-5", "Translate")
    assert r2.failure == "blocked"


def test_openai_success_filter_and_no_key(fake_server, monkeypatch):
    _, recorded, queue = fake_server
    queue.append((
        200,
        {},
        {
            "choices": [{"message": {"content": "1| Γειά"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 10},
        },
    ))
    r1 = call("api:openai:gpt-oss-120b", "Translate")
    assert r1.text == "1| Γειά"
    assert r1.tokens_in == 90
    assert r1.tokens_out == 10
    assert r1.failure == ""

    path, headers, _ = recorded[0]
    assert path == "/chat/completions"
    assert headers["authorization"] == "Bearer k-oai"

    queue.append((
        200,
        {},
        {
            "choices": [{"message": {"content": None}, "finish_reason": "content_filter"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 0},
        },
    ))
    r2 = call("api:openai:gpt-oss-120b", "Translate")
    assert r2.failure == "blocked"
    assert r2.text == ""

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    queue.append((200, {}, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}))
    r3 = call("api:openai:local-model", "hi")
    assert r3.failure == ""
    assert r3.text == "ok"
    assert "authorization" not in recorded[2][1]


def _request_payload(provider: str, model_name: str) -> dict:
    req = api._build_request(provider, model_name, "Translate", "test-key")
    assert req.data is not None
    return json.loads(req.data.decode("utf-8"))


def test_build_request_model_matrix_for_priced_models():
    providers = api.price_table()["providers"]

    expected_openai_completion = {"gpt-5", "gpt-5-mini", "gpt-5-nano", "o4-mini", "o3-mini"}
    for model_name in providers["openai"]:
        payload = _request_payload("openai", model_name)
        if model_name in expected_openai_completion:
            assert payload["max_completion_tokens"] == api.MAX_OUTPUT_TOKENS
            assert "max_tokens" not in payload
        else:
            assert payload["max_tokens"] == api.MAX_OUTPUT_TOKENS
            assert "max_completion_tokens" not in payload

    expected_anthropic_8192 = {"claude-3-5-sonnet", "claude-3-5-haiku"}
    for model_name in providers["anthropic"]:
        payload = _request_payload("anthropic", model_name)
        expected_cap = min(api.MAX_OUTPUT_TOKENS, 8192) if model_name in expected_anthropic_8192 else api.MAX_OUTPUT_TOKENS
        assert payload["max_tokens"] == expected_cap
        assert "max_completion_tokens" not in payload


def test_build_request_snapshots_reasoning_models_and_unlisted():
    # Dated snapshots, uppercase, and vendor prefixes
    for model_name in (
        "claude-3-5-sonnet-20241022",
        "CLAUDE-3-5-HAIKU-20241022",
        "anthropic/claude-3-5-sonnet-20241022",
    ):
        payload = _request_payload("anthropic", model_name)
        assert payload["max_tokens"] == min(api.MAX_OUTPUT_TOKENS, 8192)

    for model_name in (
        "gpt-5-2025-08-07",
        "GPT-5-MINI-2025-08-07",
        "openai/gpt-5-nano-2025-08-07",
        "o1",
        "o1-mini",
        "o1-preview",
        "o3",
        "o3-mini-2025-01-31",
        "O4-MINI",
    ):
        payload = _request_payload("openai", model_name)
        assert payload["max_completion_tokens"] == api.MAX_OUTPUT_TOKENS
        assert "max_tokens" not in payload

    # Unlisted OpenAI-compatible models and non-matching prefixes keep max_tokens
    for model_name in ("gpt-oss-120b", "local-model", "meta/llama-3:free", "gpt-50", "o10"):
        payload = _request_payload("openai", model_name)
        assert payload["max_tokens"] == api.MAX_OUTPUT_TOKENS
        assert "max_completion_tokens" not in payload

    # price_for still returns only rate keys for Claude 3.5 models
    rates = api.price_for("anthropic", "claude-3-5-sonnet")
    assert rates == {"in": 3.0, "out": 15.0, "cached_in": 0.30}


def test_build_request_lower_max_output_tokens_and_price_table_fallback(monkeypatch):
    monkeypatch.setattr(api, "MAX_OUTPUT_TOKENS", 4096)
    assert _request_payload("anthropic", "claude-3-5-sonnet")["max_tokens"] == 4096
    assert _request_payload("anthropic", "claude-sonnet-4-5")["max_tokens"] == 4096
    oai_gpt5 = _request_payload("openai", "gpt-5")
    assert oai_gpt5["max_completion_tokens"] == 4096
    assert "max_tokens" not in oai_gpt5
    assert _request_payload("openai", "gpt-4o")["max_tokens"] == 4096

    # Fallback when price table cannot load
    monkeypatch.setattr(api, "MAX_OUTPUT_TOKENS", 16000)
    monkeypatch.setattr(api, "_PRICES_CACHE", {"updated": "", "providers": {}})
    assert _request_payload("anthropic", "claude-3-5-sonnet")["max_tokens"] == 8192
    assert _request_payload("anthropic", "CLAUDE-3-5-HAIKU-20241022")["max_tokens"] == 8192
    assert _request_payload("anthropic", "claude-sonnet-4-5")["max_tokens"] == 16000


def test_http_errors(fake_server):
    _, _, queue = fake_server
    cases = [
        ("api:gemini:x", 429, {"Retry-After": "37"}, {"error": {"message": "Quota exceeded for this project"}}, "quota", 37.0),
        ("api:gemini:x", 429, {}, {"error": "slow down"}, "rate", None),
        ("api:gemini:x", 401, {}, {"error": "unauthorized"}, "auth", None),
        ("api:gemini:x", 503, {}, {"error": "unavailable"}, "rate", None),
        ("api:gemini:x", 400, {}, {"error": "blocked by safety filter"}, "blocked", None),
        (
            "api:gemini:x",
            400,
            {},
            {
                "error": {
                    "code": 400,
                    "message": "API key not valid. Please pass a valid API key.",
                    "status": "INVALID_ARGUMENT",
                    "details": [{"reason": "API_KEY_INVALID"}],
                }
            },
            "auth",
            None,
        ),
        (
            "api:anthropic:claude-sonnet-5-5",
            400,
            {},
            {
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low to access the Anthropic API.",
                },
            },
            "quota",
            None,
        ),
        ("api:openai:gpt-4o-mini", 402, {}, {"error": {"message": "Insufficient credits"}}, "quota", None),
        ("api:openai:gpt-4o-mini", 402, {}, {}, "quota", None),
        ("api:gemini:x", 400, {}, {"error": {"message": "API key is blocked"}}, "auth", None),
        (
            "api:anthropic:claude-sonnet-5-5",
            400,
            {},
            {"error": {"message": "Billing account blocked due to insufficient credit"}},
            "quota",
            None,
        ),
        ("api:gemini:x", 400, {}, {"error": {"message": "Invalid JSON payload"}}, "error", None),
        ("api:gemini:x", 404, {}, {"error": "not found"}, "error", None),
        ("api:gemini:x", 429, {"Retry-After": "37"}, {"error": {"message": "Quota exceeded for this project"}}, "quota", 37.0),
        ("api:gemini:x", 429, {}, {"error": "slow down"}, "rate", None),
        ("api:gemini:x", 401, {}, {"error": "unauthorized"}, "auth", None),
        ("api:gemini:x", 503, {}, {"error": "unavailable"}, "rate", None),
        ("api:gemini:x", 400, {}, {"error": "blocked by safety filter"}, "blocked", None),
        ("api:gemini:x", 400, {}, {"error": "PROHIBITED_CONTENT"}, "blocked", None),
        ("api:gemini:x", 400, {}, {"error": "content_filter triggered"}, "blocked", None),
        ("api:gemini:x", 400, {}, {"error": "policy violation"}, "blocked", None),
        ("api:gemini:x", 400, {}, {"error": "violates content policy"}, "blocked", None),
        ("api:gemini:x", 404, {}, {"error": "not found"}, "error", None),
    ]
    for model, status, hdrs, body, expected_failure, expected_wait in cases:
        queue.append((status, hdrs, body))
        reply = call(model, "hi")
        assert reply.failure == expected_failure
        assert reply.wait == expected_wait

    assert api._classify(402, "") == "quota"
    assert api._classify(402, "payment required") == "quota"


def test_no_key_makes_no_request(fake_server, monkeypatch):
    _, recorded, _ = fake_server
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    reply = call("api:gemini:x", "hi")
    assert reply.failure == "auth"
    assert "GEMINI_API_KEY" in reply.message
    assert recorded == []


def test_key_never_in_message(fake_server):
    _, _, queue = fake_server
    queue.append((400, {}, {"error": "bad key k-gem"}))
    reply = call("api:gemini:x", "hi")
    assert reply.failure == "error"
    assert "k-gem" not in reply.message


def test_stop_and_network_error(fake_server, monkeypatch):
    _, recorded, _ = fake_server
    ev = threading.Event()
    ev.set()
    r1 = call("api:gemini:x", "hi", stop=ev)
    assert r1.failure == "stopped"
    assert recorded == []

    monkeypatch.setenv("GEMINI_BASE_URL", "http://127.0.0.1:9")
    r2 = call("api:gemini:x", "hi", timeout=2)
    assert r2.failure == "error"
    assert "k-gem" not in r2.message


def test_malformed_name():
    assert call("gemini-3.8-flash", "hi").failure == "error"


def test_prompt_parts_native_caching_payloads(fake_server):
    _, recorded, queue = fake_server
    long_static = "Static instructions " + ("x" * 4100)
    parts = PromptParts(static=long_static, dynamic="1| Hello\n")

    queue.append((
        200,
        {},
        {
            "content": [{"type": "text", "text": "1| Γειά"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 20, "cache_read_input_tokens": 80, "output_tokens": 10},
        },
    ))
    r_ant = call("api:anthropic:claude-sonnet-5-5", parts)
    assert r_ant.failure == ""
    assert r_ant.tokens_in == 20
    assert r_ant.cached_tokens == 80
    _, _, ant_body = recorded[0]
    assert ant_body["system"] == [
        {"type": "text", "text": long_static, "cache_control": {"type": "ephemeral"}}
    ]
    assert ant_body["messages"] == [{"role": "user", "content": "1| Hello\n"}]

    # Gemini with cachedContentTokenCount
    queue.append((
        200,
        {},
        {
            "candidates": [{"content": {"parts": [{"text": "1| Γειά"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 120, "cachedContentTokenCount": 75, "candidatesTokenCount": 15},
        },
    ))
    r_gem = call("api:gemini:gemini-3.8-flash", parts)
    assert r_gem.failure == ""
    assert r_gem.tokens_in == 45
    assert r_gem.cached_tokens == 75
    _, _, gem_body = recorded[1]
    assert gem_body["systemInstruction"] == {"parts": [{"text": long_static}]}
    assert gem_body["contents"] == [{"role": "user", "parts": [{"text": "1| Hello\n"}]}]

    # OpenAI with prompt_tokens_details.cached_tokens
    queue.append((
        200,
        {},
        {
            "choices": [{"message": {"content": "1| Γειά"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 110,
                "completion_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 64},
            },
        },
    ))
    r_oai = call("api:openai:gpt-oss-120b", parts)
    assert r_oai.failure == ""
    assert r_oai.tokens_in == 46
    assert r_oai.cached_tokens == 64
    _, _, oai_body = recorded[2]
    assert oai_body["messages"] == [
        {"role": "system", "content": long_static},
        {"role": "user", "content": "1| Hello\n"},
    ]


def test_plain_str_and_empty_static_omit_system_fields(fake_server):
    _, recorded, queue = fake_server
    for prompt in ("Plain user prompt", PromptParts(static="", dynamic="Plain user prompt")):
        queue.append((
            200,
            {},
            {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 2}},
        ))
        r_ant = call("api:anthropic:claude-sonnet-5-5", prompt)
        assert r_ant.cached_tokens == 0
        _, _, ant_body = recorded[-1]
        assert "system" not in ant_body
        assert ant_body["messages"] == [{"role": "user", "content": "Plain user prompt"}]

        queue.append((
            200,
            {},
            {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2}},
        ))
        r_gem = call("api:gemini:gemini-3.8-flash", prompt)
        assert r_gem.cached_tokens == 0
        _, _, gem_body = recorded[-1]
        assert "systemInstruction" not in gem_body
        assert gem_body["contents"] == [{"role": "user", "parts": [{"text": "Plain user prompt"}]}]

        queue.append((
            200,
            {},
            {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
        ))
        r_oai = call("api:openai:gpt-oss-120b", prompt)
        assert r_oai.cached_tokens == 0
        _, _, oai_body = recorded[-1]
        assert oai_body["messages"] == [{"role": "user", "content": "Plain user prompt"}]
def test_retry_after_numeric_http_date_and_gemini_json(fake_server):
    _, _, queue = fake_server

    # Direct _retry_after unit checks
    assert api._retry_after({"Retry-After": "42"}) == 42.0
    assert api._retry_after({"retry-after": "1.5"}) == 1.5
    assert api._retry_after({"Retry-After": "-5"}) is None

    future_dt = datetime.now(timezone.utc) + timedelta(seconds=120)
    future_hdr = email.utils.format_datetime(future_dt, usegmt=True)
    assert api._retry_after({"Retry-After": future_hdr}) == pytest.approx(120.0, abs=3.0)

    past_dt = datetime.now(timezone.utc) - timedelta(seconds=60)
    past_hdr = email.utils.format_datetime(past_dt, usegmt=True)
    assert api._retry_after({"Retry-After": past_hdr}) == 0.0

    gemini_body = json.dumps({
        "error": {
            "code": 429,
            "message": "Resource has been exhausted",
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "42s"},
            ],
        }
    })
    assert api._retry_after({}, gemini_body) == 42.0
    assert api._retry_after({"Retry-After": "not-a-date"}, gemini_body) == 42.0
    assert api._retry_after({}, json.dumps({"error": {"details": [{"retryDelay": "37.5s"}]}})) == 37.5
    assert api._retry_after({}, json.dumps({"error": {"details": [{"retryDelay": "1m30s"}]}})) == 90.0
    assert api._retry_after({}, json.dumps({"error": {"details": [{"retryDelay": "500ms"}]}})) == 0.5

    # End-to-end HTTP 429 with HTTP-date Retry-After
    queue.append((429, {"Retry-After": future_hdr}, {"error": {"message": "Quota exceeded"}}))
    r_date = call("api:gemini:x", "hi")
    assert r_date.failure == "quota"
    assert r_date.wait == pytest.approx(120.0, abs=3.0)

    # End-to-end HTTP 429 with Gemini JSON retryDelay and no Retry-After header
    queue.append((
        429,
        {},
        {
            "error": {
                "code": 429,
                "message": "Quota exceeded",
                "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "53s"}],
            }
        },
    ))
    r_json = call("api:gemini:x", "hi")
    assert r_json.failure == "quota"
    assert r_json.wait == 53.0


def test_stop_interrupts_stalled_http_request(clean_env, monkeypatch):
    received = threading.Event()
    release = threading.Event()

    class StalledHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            received.set()
            release.wait(timeout=30.0)

        def log_message(self, format: str, *args) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StalledHandler)
    server.daemon_threads = True
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    monkeypatch.setenv("GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("GEMINI_API_KEY", "k-gem")

    stop_ev = threading.Event()
    result: list[api.ApiReply] = []

    def _run() -> None:
        result.append(call("api:gemini:x", "hi", stop=stop_ev, timeout=60.0))

    worker = threading.Thread(target=_run, daemon=True)
    try:
        worker.start()
        assert received.wait(timeout=2.0), "server never received request"
        t0 = time.monotonic()
        stop_ev.set()
        worker.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert not worker.is_alive(), "api.call did not abort within 2 seconds"
        assert elapsed < 2.0
        assert len(result) == 1
        assert result[0].failure == "stopped"
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=2.0)


def test_price_table_cached_tokens_and_unlisted_models(fake_server):
    _, _, queue = fake_server
    assert api.price_updated()

    queue.append((
        200,
        {},
        {
            "candidates": [{"content": {"parts": [{"text": "1| Γειά"}]}, "finishReason": "STOP"}],
            "usageMetadata": {
                "promptTokenCount": 1000,
                "cachedContentTokenCount": 600,
                "candidatesTokenCount": 200,
            },
        },
    ))
    rg = call("api:gemini:gemini-2.5-flash", "Translate")
    assert rg.tokens_in == 400
    assert rg.cached_in == 600
    assert rg.tokens_out == 200
    assert rg.cost_unknown is False
    assert rg.cost_usd == pytest.approx((400 * 0.15 + 600 * 0.0375 + 200 * 0.60) / 1_000_000)

    queue.append((
        200,
        {},
        {
            "choices": [{"message": {"content": "1| Γειά"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 2000,
                "completion_tokens": 500,
                "prompt_tokens_details": {"cached_tokens": 1200},
            },
        },
    ))
    ro = call("api:openai:gpt-4o-mini", "Translate")
    assert ro.tokens_in == 800
    assert ro.cached_in == 1200
    assert ro.tokens_out == 500
    assert ro.cost_unknown is False
    assert ro.cost_usd == pytest.approx((800 * 0.15 + 1200 * 0.075 + 500 * 0.60) / 1_000_000)

    # Unlisted custom model: records tokens cleanly and marks cost as unknown
    queue.append((
        200,
        {},
        {
            "choices": [{"message": {"content": "1| Γειά"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": 100},
            },
        },
    ))
    ru = call("api:openai:my-custom-local-llm", "Translate")
    assert ru.failure == ""
    assert ru.tokens_in == 400
    assert ru.cached_in == 100
    assert ru.tokens_out == 100
    assert ru.cost_usd is None
    assert ru.cost_unknown is True


def test_anthropic_cache_write_pricing_at_1_25x(fake_server):
    _, _, queue = fake_server
    # Direct _parse_anthropic check
    parsed = api._parse_anthropic({
        "content": [{"type": "text", "text": "1| Γειά"}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 1000,
            "cache_creation_input_tokens": 4000,
            "cache_read_input_tokens": 0,
            "output_tokens": 500,
        },
    })
    assert parsed.tokens_in == 1000
    assert parsed.cache_write_in == 4000
    assert parsed.cached_in == 0
    assert parsed.tokens_out == 500

    # Direct calculate_cost check: $0.025500 (1000*3.0 + 4000*3.75 + 500*15.0) / 1M, not $0.022500
    cost = api.calculate_cost(
        "anthropic", "claude-sonnet-4-5",
        parsed.tokens_in, parsed.tokens_out, parsed.cached_in, parsed.cache_write_in,
    )
    assert cost == pytest.approx(0.025500)
    # Backward-compatible call without cache_write_in
    assert api.calculate_cost("anthropic", "claude-sonnet-4-5", 1000, 500) == pytest.approx(0.010500)

    # End-to-end api.call check
def test_validate_base_url_and_rejection_in_call_and_test_connection(monkeypatch):
    for good in (
        "https://api.openai.com/v1",
        "https://api.openai.com/v1/",
        "http://localhost:11434/v1",
        "http://127.0.0.1:8080/v1",
        "http://127.0.0.2:8080/v1",
        "http://[::1]:11434/v1",
    ):
        assert api.validate_base_url(good) == good.rstrip("/")

    bad_urls = (
        "file:///etc/passwd",
        "http://api.openai.com/v1",
        "http://192.168.1.10:8080/v1",
        "http://",
        "https://",
        "https:///v1",
        "http://user:pass@127.0.0.1:8080/v1",
        "https://user:pass@api.openai.com/v1",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    for bad in bad_urls:
        with pytest.raises(ValueError):
            api.validate_base_url(bad)
        monkeypatch.setenv("OPENAI_BASE_URL", bad)
        reply = call("api:openai:gpt-4o-mini", "hi")
        assert reply.failure == "error", f"call() should reject {bad!r}"
        res = api.test_connection("openai")
        assert res["ok"] is False, f"test_connection() should reject {bad!r}"
        assert res["status"] == "unreachable"


def test_gemini_model_name_is_url_encoded(fake_server):
    _, recorded, queue = fake_server
    queue.append((
        200,
        {},
        {
            "content": [{"type": "text", "text": "1| Γειά"}],
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 1000,
                "cache_creation_input_tokens": 4000,
                "output_tokens": 500,
            },
        },
    ))
    reply = call("api:anthropic:claude-sonnet-4-5", "Translate")
    assert reply.failure == ""
    assert reply.tokens_in == 1000
    assert reply.cache_write_in == 4000
    assert reply.cached_in == 0
    assert reply.tokens_out == 500
    assert reply.cost_unknown is False
    assert reply.cost_usd == pytest.approx(0.025500)
def test_price_for_canonicalizes_prefixes():
    flash = api.price_for("gemini", "gemini-2.5-flash")
    assert flash is not None
    assert api.price_for("gemini", "models/gemini-2.5-flash") == flash
    assert api.price_for("gemini", "google/gemini-2.5-flash") == flash
    assert api.price_for("gemini", "gemini/gemini-2.5-flash") == flash
    assert api.price_for("gemini", "google/models/gemini-2.5-flash-001") == flash
    assert api.calculate_cost("gemini", "models/gemini-2.5-flash", 1000, 200, 500) == pytest.approx(
        api.calculate_cost("gemini", "gemini-2.5-flash", 1000, 200, 500)
    )

    mini = api.price_for("openai", "gpt-4o-mini")
    assert mini is not None
    assert api.price_for("openai", "openai/gpt-4o-mini") == mini
    assert api.price_for("openai", "OPENAI/GPT-4O-MINI-2024-07-18") == mini

    sonnet = api.price_for("anthropic", "claude-sonnet-4-5")
    assert sonnet is not None
    assert api.price_for("anthropic", "anthropic/claude-sonnet-4-5-20250929") == sonnet

    assert api.price_for("openai", "deepseek-chat") is None
    assert api.price_for("anthropic", "claude-opus-4-7") is None
    assert api.price_for("openai", "openai/") is None


def test_price_for_restricts_prefix_fallback_to_snapshot_suffixes():
    # Higher-tier and distinct-modality variants must NOT inherit cheaper base rates
    for provider, variant in (
        ("openai", "gpt-5-pro"),
        ("openai", "openai/gpt-5-pro"),
        ("openai", "gpt-5-pro-2025-08-07"),
        ("openai", "gpt-5-codex"),
        ("openai", "gpt-4o-realtime-preview"),
        ("gemini", "gemini-2.5-pro-preview-tts"),
        ("gemini", "models/gemini-2.5-pro-preview-tts"),
        ("gemini", "gemini-2.5-flash-000"),
        ("gemini", "gemini-2.5-flash-"),
        ("anthropic", "claude-sonnet-4-5-thinking"),
    ):
        assert api.price_for(provider, variant) is None, f"Expected None for {provider}:{variant}"
        assert api.cache_min_tokens(provider, variant) is None

    # Recognized snapshot/version suffixes continue resolving to base entries
    gpt5 = api.price_for("openai", "gpt-5")
    assert gpt5 is not None
    assert api.price_for("openai", "gpt-5-2025-08-07") == gpt5
    assert api.price_for("openai", "gpt-5-20250807") == gpt5
    assert api.price_for("openai", "gpt-5-latest") == gpt5

    flash = api.price_for("gemini", "gemini-2.5-flash")
    assert flash is not None
    assert api.price_for("gemini", "google/models/gemini-2.5-flash-001") == flash
    assert api.price_for("gemini", "gemini-2.5-flash-999") == flash
    assert api.price_for("gemini", "GEMINI-2.5-FLASH-LATEST") == flash

    # OpenAI prompt cache key detection still recognizes known OpenAI prefixes without a price entry
    for variant in ("gpt-5-pro", "gpt-5-codex", "gpt-4o-realtime-preview"):
        assert api._is_openai_cache_key_model(variant) is True


def test_gemini_model_name_is_url_encoded(fake_server):
    _, recorded, queue = fake_server
    queue.append((
        200,
        {},
        {
            "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
        },
    ))
    reply = call("api:gemini:models/foo?bar=1#frag", "Translate")
    assert reply.failure == ""
    path, _, _ = recorded[0]
    assert path == "/v1beta/models/models%2Ffoo%3Fbar%3D1%23frag:generateContent"


def test_call_rejects_oversized_2xx_response_without_reading_full_stream(clean_env, monkeypatch):
    bytes_sent = 0
    total_payload_size = 512 * 1024  # 512 KiB
    cap = 1024

    class OversizedHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal bytes_sent
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(total_payload_size))
            self.end_headers()
            chunk = b"a" * 4096
            sent = 0
            try:
                while sent < total_payload_size:
                    to_send = chunk[: min(len(chunk), total_payload_size - sent)]
                    self.wfile.write(to_send)
                    self.wfile.flush()
                    sent += len(to_send)
            except OSError:
                pass
            bytes_sent = sent

        def log_message(self, format: str, *args) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), OversizedHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    monkeypatch.setenv("LOCALIE_API_MAX_RESPONSE_BYTES", str(cap))

    read_sizes: list[int | None] = []
    orig_read = api.http.client.HTTPResponse.read

    def spy_read(self, amt=None):
        read_sizes.append(amt)
        return orig_read(self, amt)

    monkeypatch.setattr(api.http.client.HTTPResponse, "read", spy_read)

    try:
        reply = call("api:openai:gpt-4o-mini", "hi")
        assert reply.failure == "error"
        assert str(cap) in reply.message
        assert "exceeded" in reply.message.lower()
        assert read_sizes == [cap + 1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_output_cap_leaves_room_for_reasoning_and_gpt5_minor_versions():
    def body(provider, model):
        return json.loads(api._build_request(provider, model, "hello", "k", max_tokens=256).data)

    # Reasoning tokens count as output: the cap must not eat the answer itself.
    assert body("openai", "gpt-5.1")["max_completion_tokens"] == 256 + api._REASONING_HEADROOM_TOKENS
    assert body("openai", "gpt-5.1")["reasoning_effort"] == "low"
    assert body("openai", "gpt-4o-mini")["max_tokens"] == 256
    pro = body("gemini", "gemini-2.5-pro")["generationConfig"]
    assert pro["maxOutputTokens"] == 256 + pro["thinkingConfig"]["thinkingBudget"]


def test_max_tokens_override_and_anthropic_cache_static_toggle(fake_server):
    _, recorded, queue = fake_server
    static = "STATIC CONTEXT " * 400          # long enough to be worth caching
    parts = PromptParts(static=static, dynamic="1| Hello")

    # Gemini with explicit max_tokens
    queue.append((200, {}, {"candidates": [{"content": {"parts": [{"text": "1| Γεια"}]}, "finishReason": "STOP"}]}))
    r_gem = call("api:gemini:gemini-2.5-flash", parts, max_tokens=320, cache_static=False)
    assert r_gem.failure == ""
    assert recorded[-1][2]["generationConfig"]["maxOutputTokens"] == 320

    # Anthropic with cache_static=False -> omits cache_control
    queue.append((200, {}, {"content": [{"type": "text", "text": "1| Γεια"}], "stop_reason": "end_turn"}))
    r_ant_no_cache = call("api:anthropic:claude-sonnet-4-5", parts, max_tokens=512, cache_static=False)
    assert r_ant_no_cache.failure == ""
    ant_body_no_cache = recorded[-1][2]
    assert ant_body_no_cache["max_tokens"] == 512
    assert ant_body_no_cache["system"] == [{"type": "text", "text": static}]
    assert "cache_control" not in ant_body_no_cache["system"][0]

    # Anthropic with default cache_static=True -> includes ephemeral cache_control
    queue.append((200, {}, {"content": [{"type": "text", "text": "1| Γεια"}], "stop_reason": "end_turn"}))
    r_ant_cached = call("api:anthropic:claude-sonnet-4-5", parts, max_tokens=512)
    assert r_ant_cached.failure == ""
    ant_body_cached = recorded[-1][2]
    assert ant_body_cached["max_tokens"] == 512
    assert ant_body_cached["system"] == [
        {"type": "text", "text": static, "cache_control": {"type": "ephemeral"}}
    ]

    # OpenAI with explicit max_tokens
    queue.append((200, {}, {"choices": [{"message": {"content": "1| Γεια"}, "finish_reason": "stop"}]}))
    r_oai = call("api:openai:gpt-4o-mini", parts, max_tokens=256, cache_static=False)
    assert r_oai.failure == ""
    assert recorded[-1][2]["max_tokens"] == 256


def test_cache_min_tokens_lookup():
    assert api.cache_min_tokens("anthropic", "claude-sonnet-4-5") == 1024
    assert api.cache_min_tokens("anthropic", "anthropic/claude-sonnet-4-5-20250929") == 1024
    assert api.cache_min_tokens("anthropic", "claude-3-5-haiku") == 2048
    assert api.cache_min_tokens("anthropic", "claude-3-5-haiku-20241022") == 2048
    assert api.cache_min_tokens("anthropic", "claude-haiku-4-5") == 4096
    assert api.cache_min_tokens("anthropic", "claude-opus-4-5") == 4096
    assert api.cache_min_tokens("anthropic", "anthropic/claude-opus-4-6-20260101") == 4096
    assert api.cache_min_tokens("anthropic", "claude-opus-4-7") is None
    assert api.cache_min_tokens("gemini", "gemini-2.5-flash") is None


def test_anthropic_threshold_gating_and_shared_prefix_across_providers():
    # Below threshold (Sonnet needs 1024 tokens = 4096 chars): omits cache_control
    short_parts = PromptParts(static="s" * 2000, dynamic="1| Hi\n")
    req_short = json.loads(api._build_request("anthropic", "claude-sonnet-4-5", short_parts, "k").data.decode("utf-8"))
    assert req_short["system"] == [{"type": "text", "text": "s" * 2000}]
    assert "cache_control" not in req_short["system"][0]

    # Static below threshold (700 tokens) + shared pushes cumulative over Sonnet threshold (700 + 800 = 1500 >= 1024)
    two_block = PromptParts(static="s" * 2800, shared="g" * 3200, dynamic="1| Hi\n")
    req_sonnet = json.loads(api._build_request("anthropic", "claude-sonnet-4-5", two_block, "k").data.decode("utf-8"))
    assert len(req_sonnet["system"]) == 2
    assert req_sonnet["system"][0] == {"type": "text", "text": "s" * 2800}
    assert req_sonnet["system"][1] == {
        "type": "text",
        "text": "g" * 3200,
        "cache_control": {"type": "ephemeral"},
    }

    # Same 1500-token cumulative prefix on Opus 4.6 (4096 threshold): omits cache_control on both blocks
    req_opus_low = json.loads(api._build_request("anthropic", "claude-opus-4-6", two_block, "k").data.decode("utf-8"))
    assert len(req_opus_low["system"]) == 2
    assert all("cache_control" not in b for b in req_opus_low["system"])

    # Both static (1200 tokens) and shared (1000 tokens) above Sonnet threshold -> both get cache_control
    both_above = PromptParts(static="s" * 4800, shared="g" * 4000, dynamic="1| Hi\n")
    req_both = json.loads(api._build_request("anthropic", "claude-sonnet-4-6", both_above, "k").data.decode("utf-8"))
    assert req_both["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert req_both["system"][1]["cache_control"] == {"type": "ephemeral"}

    # Gemini includes shared in systemInstruction.parts; OpenAI joins static + shared in system message
    req_gem = json.loads(api._build_request("gemini", "gemini-2.5-flash", two_block, "k").data.decode("utf-8"))
    assert req_gem["systemInstruction"] == {"parts": [{"text": "s" * 2800}, {"text": "g" * 3200}]}

    req_oai = json.loads(api._build_request("openai", "gpt-4o-mini", two_block, "k").data.decode("utf-8"))
    assert req_oai["messages"] == [
        {"role": "system", "content": f"{'s' * 2800}\n\n{'g' * 3200}"},
        {"role": "user", "content": "1| Hi\n"},
    ]


def _ok_gemini_resp() -> tuple[int, dict, dict]:
    return (
        200,
        {},
        {
            "candidates": [{"content": {"parts": [{"text": "1| Γειά"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 10},
        },
    )


def _ok_openai_resp() -> tuple[int, dict, dict]:
    return (
        200,
        {},
        {
            "choices": [{"message": {"content": "1| Γειά"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        },
    )


def test_gemini_thinking_budget_payloads(fake_server, monkeypatch):
    _, recorded, queue = fake_server
    static_text = "## Game context\nExact static prefix — do not mutate.\n"
    parts = PromptParts(static=static_text, dynamic="1| Hello\n")

    # gemini-2.5-flash translate -> thinkingBudget: 0
    queue.append(_ok_gemini_resp())
    r = call("api:gemini:gemini-2.5-flash", parts, phase="translate")
    assert r.failure == ""
    body = recorded[-1][2]
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert body["systemInstruction"] == {"parts": [{"text": static_text}]}

    # gemini-2.5-flash-lite translate -> thinkingBudget: 0
    queue.append(_ok_gemini_resp())
    call("api:gemini:gemini-2.5-flash-lite", parts, phase="translate")
    assert recorded[-1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}

    # gemini-2.5-flash review -> low positive default (128)
    queue.append(_ok_gemini_resp())
    call("api:gemini:gemini-2.5-flash", parts, phase="review")
    assert recorded[-1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 128}

    # gemini-2.5-pro translate & review -> clamped >= 128
    queue.append(_ok_gemini_resp())
    call("api:gemini:gemini-2.5-pro", parts, phase="translate")
    assert recorded[-1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 128}

    # gemini-2.5-pro rejects 0 -> clamp explicit 0 up to 128, but honor higher explicit budget
    queue.append(_ok_gemini_resp())
    call("api:gemini:gemini-2.5-pro", parts, phase="translate", thinking_budget=0)
    assert recorded[-1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 128}

    queue.append(_ok_gemini_resp())
    call("api:gemini:gemini-2.5-pro", parts, phase="translate", thinking_budget=512)
    assert recorded[-1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 512}

    # gemini-2.0 models omit thinkingConfig even with override
    for legacy in ("api:gemini:gemini-2.0-flash", "api:gemini:gemini-2.0-flash-lite"):
        queue.append(_ok_gemini_resp())
        call(legacy, parts, phase="translate", thinking_budget=256)
        assert "thinkingConfig" not in recorded[-1][2]["generationConfig"]

    # Env var override and caller precedence over env var
    monkeypatch.setenv("LOCALIE_API_THINKING_BUDGET", "64")
    queue.append(_ok_gemini_resp())
    call("api:gemini:gemini-2.5-flash", parts, phase="translate")
    assert recorded[-1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 64}

    queue.append(_ok_gemini_resp())
    call("api:gemini:gemini-2.5-flash", parts, phase="translate", thinking_budget="0")
    assert recorded[-1][2]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}

    # Static prefix remains byte-identical across all calls
    assert recorded[-1][2]["systemInstruction"]["parts"][0]["text"] == static_text


def test_openai_reasoning_effort_and_prompt_cache_key_payloads(fake_server, monkeypatch):
    _, recorded, queue = fake_server
    static_text = "## Game context\nExact static prefix — do not mutate.\n"
    parts = PromptParts(static=static_text, dynamic="1| Hello\n")

    # Loopback fake_server overrides OPENAI_BASE_URL, so reasoning models keep reasoning_effort="low"
    # while omitting prompt_cache_key (which is restricted to official https://api.openai.com).
    for model in ("api:openai:gpt-5", "api:openai:o4-mini", "api:openai:o3-mini"):
        queue.append(_ok_openai_resp())
        r = call(model, parts, phase="translate")
        assert r.failure == ""
        body = recorded[-1][2]
        assert body["reasoning_effort"] == "low"
        assert "prompt_cache_key" not in body
        assert body["messages"][0] == {"role": "system", "content": static_text}

    # Plain string prompt keeps reasoning_effort on reasoning models and omits prompt_cache_key
    queue.append(_ok_openai_resp())
    call("api:openai:gpt-5", "Plain user prompt", phase="translate")
    plain_body = recorded[-1][2]
    assert plain_body["reasoning_effort"] == "low"
    assert "prompt_cache_key" not in plain_body

    # Non-reasoning official OpenAI model (gpt-4o) omits reasoning_effort and omits prompt_cache_key on loopback
    queue.append(_ok_openai_resp())
    call("api:openai:gpt-4o", parts, phase="translate")
    gpt4o_body = recorded[-1][2]
    assert "reasoning_effort" not in gpt4o_body
    assert "prompt_cache_key" not in gpt4o_body

    # Unrecognized custom local models omit both reasoning_effort and prompt_cache_key
    for custom in ("api:openai:local-model", "api:openai:gpt-oss-120b", "api:openai:my-custom-local-llm"):
        queue.append(_ok_openai_resp())
        call(custom, parts, phase="translate", reasoning_effort="high")
        custom_body = recorded[-1][2]
        assert "reasoning_effort" not in custom_body
        assert "prompt_cache_key" not in custom_body

    # Env var override and caller precedence over env var
    monkeypatch.setenv("LOCALIE_API_REASONING_EFFORT", "medium")
    queue.append(_ok_openai_resp())
    call("api:openai:gpt-5", parts, phase="translate")
    assert recorded[-1][2]["reasoning_effort"] == "medium"

    queue.append(_ok_openai_resp())
    call("api:openai:o4-mini", parts, phase="translate", reasoning_effort="high")
    assert recorded[-1][2]["reasoning_effort"] == "high"


def test_openai_prompt_cache_key_gating_and_prefix_hashing(monkeypatch):
    def _build_body(model_name: str, prompt: str | PromptParts, *, cache_static: bool = True, phase: str = "translate") -> dict:
        req = api._build_request(
            "openai",
            model_name,
            prompt,
            "k-oai",
            cache_static=cache_static,
            phase=phase,
        )
        return json.loads(req.data.decode("utf-8"))

    static_text = "## Game context\nExact static prefix — do not mutate.\n"
    parts = PromptParts(static=static_text, dynamic="1| Hello\n")

    # Default official endpoint (https://api.openai.com/v1) emits deterministic prompt_cache_key
    keys_seen: list[str] = []
    for model_name in ("gpt-5", "o4-mini", "o3-mini", "gpt-4o"):
        body = _build_body(model_name, parts, phase="translate")
        assert "prompt_cache_key" in body
        assert len(body["prompt_cache_key"]) <= 64
        assert body["messages"][0] == {"role": "system", "content": static_text}
        keys_seen.append(body["prompt_cache_key"])
    assert len(set(keys_seen)) == 1
    assert keys_seen[0] == api._openai_prompt_cache_key(static_text, "translate")

    # Different phase or different static produces a different deterministic key
    assert _build_body("gpt-5", parts, phase="review")["prompt_cache_key"] != keys_seen[0]
    assert _build_body("gpt-5", PromptParts(static=static_text + " ", dynamic="1| Hello\n"))["prompt_cache_key"] != keys_seen[0]

    # cache_static=False omits prompt_cache_key while preserving reasoning_effort
    uncached = _build_body("gpt-5", parts, cache_static=False, phase="translate")
    assert uncached["reasoning_effort"] == "low"
    assert "prompt_cache_key" not in uncached

    # Distinct PromptParts.shared values produce distinct prompt_cache_key hashes
    shared_a = _build_body("gpt-5", PromptParts(static=static_text, shared="Glossary A: Sword = Σπαθί", dynamic="1| Hello\n"))
    shared_b = _build_body("gpt-5", PromptParts(static=static_text, shared="Glossary B: Shield = Ασπίδα", dynamic="1| Hello\n"))
    assert "prompt_cache_key" in shared_a and "prompt_cache_key" in shared_b
    assert shared_a["prompt_cache_key"] != shared_b["prompt_cache_key"]
    assert shared_a["prompt_cache_key"] != keys_seen[0]
    assert shared_a["prompt_cache_key"] == api._openai_prompt_cache_key(
        f"{static_text}\n\nGlossary A: Sword = Σπαθί", "translate"
    )

    # Shared-only prompts emit prompt_cache_key hashed from shared prefix
    shared_only = _build_body("gpt-5", PromptParts(static="", shared="Glossary only", dynamic="1| Hello\n"))
    assert shared_only["messages"][0] == {"role": "system", "content": "Glossary only"}
    assert shared_only["prompt_cache_key"] == api._openai_prompt_cache_key("Glossary only", "translate")

    # Plain string and whitespace-only static/shared omit prompt_cache_key
    assert "prompt_cache_key" not in _build_body("gpt-5", "Plain user prompt")
    ws_body = _build_body("gpt-5", PromptParts(static="   \n\t ", shared="  ", dynamic="1| Hello\n"))
    assert "prompt_cache_key" not in ws_body
    assert [m["role"] for m in ws_body["messages"]] == ["user"]

    # Unrecognized custom models omit prompt_cache_key even against api.openai.com
    for custom in ("local-model", "gpt-oss-120b", "my-custom-local-llm"):
        assert "prompt_cache_key" not in _build_body(custom, parts)

    # Official OpenAI URL variants (uppercase hostname and trailing dot) still emit prompt_cache_key
    for official_url in ("https://API.OPENAI.COM/v1", "https://API.OPENAI.COM./v1", "https://api.openai.com:443/v1"):
        monkeypatch.setenv("OPENAI_BASE_URL", official_url)
        assert _build_body("gpt-5", parts)["prompt_cache_key"] == keys_seen[0]

    # Non-official base URLs omit prompt_cache_key
    for custom_url in (
        "http://127.0.0.1:8000/v1",
        "http://localhost:11434/v1",
        "http://api.openai.com/v1",
        "https://gateway.example.com/v1",
        "https://api.openai.com.example.com/v1",
    ):
        monkeypatch.setenv("OPENAI_BASE_URL", custom_url)
        body = _build_body("gpt-5", parts)
        assert "prompt_cache_key" not in body
        assert body["reasoning_effort"] == "low"


def test_parse_truncation_flags():
    gem = api._parse_gemini({
        "candidates": [{"content": {"parts": [{"text": "1| Γειά\n2| Ο ιππότης τραβάει το σπα"}]}, "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 16000},
    })
    assert gem.failure == ""
    assert gem.truncated is True
    assert gem.finish_reason == "MAX_TOKENS"
    assert "2| Ο ιππότης" in gem.text

    ant = api._parse_anthropic({
        "content": [{"type": "text", "text": "1| Γειά\n2| Κομμέν"}],
        "stop_reason": "max_tokens",
        "usage": {"input_tokens": 50, "output_tokens": 16000},
    })
    assert ant.failure == ""
    assert ant.truncated is True
    assert ant.finish_reason == "max_tokens"

    oai = api._parse_openai({
        "choices": [{"message": {"content": "1| Γειά\n2| Κομμέν"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 16000},
    })
    assert oai.failure == ""
    assert oai.truncated is True
    assert oai.finish_reason == "length"

    normal = api._parse_openai({
        "choices": [{"message": {"content": "1| Γειά"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 10},
    })
    assert normal.truncated is False
    assert normal.finish_reason == "stop"


@pytest.mark.parametrize("reason", sorted(api._GEMINI_BLOCK_REASONS))
def test_parse_gemini_partial_text_block_reasons(reason):
    reply = api._parse_gemini({
        "candidates": [
            {
                "content": {"parts": [{"text": "1| Πρώτη γραμμή\n2| Κομμέν"}]},
                "finishReason": reason,
            }
        ],
        "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 12},
    })
    assert reply.failure == "blocked"
    assert reply.message == reason
    assert reply.finish_reason == reason
    assert reply.text == ""
    assert reply.truncated is False


def test_parse_openai_message_refusal():
    reply = api._parse_openai({
        "choices": [
            {
                "message": {"content": None, "refusal": "I cannot assist with that request."},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 40, "completion_tokens": 9},
    })
    assert reply.failure == "blocked"
    assert reply.message == "I cannot assist with that request."
    assert reply.finish_reason == "stop"
    assert reply.text == ""
    assert reply.truncated is False

    # Empty or whitespace-only refusal is ignored
    ok = api._parse_openai({
        "choices": [
            {
                "message": {"content": "1| Γειά", "refusal": "   "},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 40, "completion_tokens": 5},
    })
    assert ok.failure == ""
    assert ok.text == "1| Γειά"


def test_parse_gemini_excludes_thought_parts():
    reply = api._parse_gemini({
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"thought": True, "text": "Let me think..."},
                        {"text": "OK"},
                    ]
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 2, "thoughtsTokenCount": 12},
    })
    assert reply.failure == ""
    assert reply.text == "OK"
    assert reply.tokens_out == 14

    # Thought-only parts must not leak reasoning text
    thought_only = api._parse_gemini({
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"thought": True, "text": "Internal reasoning only"},
                    ]
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 0, "thoughtsTokenCount": 15},
    })
    assert thought_only.failure == ""
    assert thought_only.text == ""

    # Explicit thought=False is kept
    explicit_false = api._parse_gemini({
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"thought": True, "text": "skip me"},
                        {"thought": False, "text": "1| Γειά"},
                    ]
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 5},
    })
    assert explicit_false.text == "1| Γειά"


def test_gemini_build_request_respects_output_limit_and_clamps_thinking_budget(monkeypatch):
    monkeypatch.setattr(api, "MAX_OUTPUT_TOKENS", 16000)

    # thinking_budget above MAX_OUTPUT_TOKENS is clamped strictly below maxOutputTokens
    for model in ("gemini-2.5-flash", "gemini-2.5-pro"):
        payload = json.loads(
            api._build_request("gemini", model, "Translate", "k", thinking_budget=20000).data
        )
        gen_cfg = payload["generationConfig"]
        assert gen_cfg["maxOutputTokens"] == 16000
        assert gen_cfg["thinkingConfig"]["thinkingBudget"] < gen_cfg["maxOutputTokens"]
        if model == "gemini-2.5-pro":
            assert gen_cfg["thinkingConfig"]["thinkingBudget"] >= api._GEMINI_PRO_MIN_THINKING_BUDGET

    # Model-specific max_output_tokens from price table is respected for Gemini
    custom_prices = {
        "updated": "2026-12-24",
        "providers": {
            "gemini": {
                "gemini-2.5-pro": {"in": 1.25, "out": 10.0, "cached_in": 0.31, "max_output_tokens": 4096},
                "gemini-2.5-flash": {"in": 0.15, "out": 0.60, "cached_in": 0.0375, "max_output_tokens": 100},
            }
        },
    }
    monkeypatch.setattr(api, "_PRICES_CACHE", custom_prices)

    pro_payload = json.loads(
        api._build_request("gemini", "gemini-2.5-pro", "Translate", "k", thinking_budget=8192).data
    )
    pro_cfg = pro_payload["generationConfig"]
    assert pro_cfg["maxOutputTokens"] == 4096
    assert api._GEMINI_PRO_MIN_THINKING_BUDGET <= pro_cfg["thinkingConfig"]["thinkingBudget"] < 4096

    # Even when model cap is below _GEMINI_PRO_MIN_THINKING_BUDGET, thinkingBudget stays strictly below maxOutputTokens
    tiny_prices = {
        "updated": "2026-12-24",
        "providers": {
            "gemini": {
                "gemini-2.5-pro": {"in": 1.25, "out": 10.0, "cached_in": 0.31, "max_output_tokens": 100},
            }
        },
    }
    monkeypatch.setattr(api, "_PRICES_CACHE", tiny_prices)
    tiny_payload = json.loads(api._build_request("gemini", "gemini-2.5-pro", "Translate", "k").data)
    tiny_cfg = tiny_payload["generationConfig"]
    assert tiny_cfg["maxOutputTokens"] == 100
    assert tiny_cfg["thinkingConfig"]["thinkingBudget"] == 99


def test_openai_o1_gets_reasoning_headroom_without_reasoning_effort():
    for model in ("o1", "o1-2024-12-17", "o1-mini", "o1-preview"):
        payload = json.loads(
            api._build_request("openai", model, "Translate", "k", max_tokens=256, reasoning_effort="high").data
        )
        assert payload["max_completion_tokens"] == min(api.MAX_OUTPUT_TOKENS, 256 + api._REASONING_HEADROOM_TOKENS)
        assert "max_tokens" not in payload
        assert "reasoning_effort" not in payload

    # Non-o1 reasoning models still include reasoning_effort and headroom
    o3_payload = json.loads(
        api._build_request("openai", "o3-mini", "Translate", "k", max_tokens=256, reasoning_effort="medium").data
    )
    assert o3_payload["max_completion_tokens"] == min(api.MAX_OUTPUT_TOKENS, 256 + api._REASONING_HEADROOM_TOKENS)
    assert o3_payload["reasoning_effort"] == "medium"


def test_parse_openai_empty_or_missing_choices_preserves_usage_and_cost(fake_server):
    _, _, queue = fake_server

    # Direct _parse_openai check with empty choices
    parsed = api._parse_openai({
        "choices": [],
        "usage": {
            "prompt_tokens": 50,
            "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
    })
    assert parsed.failure == "error"
    assert parsed.text == ""
    assert parsed.tokens_in == 50
    assert parsed.tokens_out == 10
    assert parsed.cached_in == 0

    # Missing choices with cached tokens
    missing = api._parse_openai({
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 40},
        },
    })
    assert missing.failure == "error"
    assert missing.tokens_in == 60
    assert missing.cached_in == 40
    assert missing.tokens_out == 20

    # End-to-end api.call computes cost for empty choices response
    queue.append((
        200,
        {},
        {
            "choices": [],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        },
    ))
    reply = call("api:openai:gpt-4o-mini", "Translate")
    assert reply.failure == "error"
    assert reply.tokens_in == 50
    assert reply.tokens_out == 10
    assert reply.cost_unknown is False
    assert reply.cost_usd == pytest.approx((50 * 0.15 + 10 * 0.60) / 1_000_000)


