"""Tests for localie.engines.api against a local fake HTTP server."""
from __future__ import annotations

import http.server
import json
import threading
from collections import deque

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
    assert r1.tokens_in == 150
    assert r1.tokens_out == 20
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


def test_http_errors(fake_server):
    _, _, queue = fake_server
    cases = [
        (429, {"Retry-After": "37"}, {"error": {"message": "Quota exceeded for this project"}}, "quota", 37.0),
        (429, {}, {"error": "slow down"}, "rate", None),
        (401, {}, {"error": "unauthorized"}, "auth", None),
        (503, {}, {"error": "unavailable"}, "rate", None),
        (400, {}, {"error": "blocked by safety filter"}, "blocked", None),
        (404, {}, {"error": "not found"}, "error", None),
    ]
    for status, hdrs, body, expected_failure, expected_wait in cases:
        queue.append((status, hdrs, body))
        reply = call("api:gemini:x", "hi")
        assert reply.failure == expected_failure
        assert reply.wait == expected_wait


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
    parts = PromptParts(static="Static instructions", dynamic="1| Hello\n")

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
    assert r_ant.tokens_in == 100
    assert r_ant.cached_tokens == 80
    _, _, ant_body = recorded[0]
    assert ant_body["system"] == [
        {"type": "text", "text": "Static instructions", "cache_control": {"type": "ephemeral"}}
    ]
    assert ant_body["messages"] == [{"role": "user", "content": "1| Hello\n"}]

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
    assert r_gem.tokens_in == 120
    assert r_gem.cached_tokens == 75
    _, _, gem_body = recorded[1]
    assert gem_body["systemInstruction"] == {"parts": [{"text": "Static instructions"}]}
    assert gem_body["contents"] == [{"role": "user", "parts": [{"text": "1| Hello\n"}]}]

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
    assert r_oai.tokens_in == 110
    assert r_oai.cached_tokens == 64
    _, _, oai_body = recorded[2]
    assert oai_body["messages"] == [
        {"role": "system", "content": "Static instructions"},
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

