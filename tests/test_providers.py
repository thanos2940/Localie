"""Tests for provider credential management, connection tests, CLI auth probes, and expanded languages."""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import stat
import subprocess
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie import paths
from localie.engines import api as api_engine
from localie.server import app as server
from localie.server import runner

_ENV_VARS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
)


def _call(method: str, path: str, headers: dict | None = None, body: object | None = None) -> tuple[int, bytes]:
    raw_body = b""
    hdrs = dict(headers or {})
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs.items()],
        "scheme": "http",
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 50000),
        "http_version": "1.1",
        "asgi": {"version": "3.0"},
        "root_path": "",
    }
    sent: list[dict] = []
    done = False

    async def receive():
        nonlocal done
        if done:
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    with server._PROVIDER_CACHE_LOCK:
        server._PROVIDER_TEST_CACHE.clear()
    return cfg_file


@pytest.fixture()
def fake_api_server():
    recorded: list[tuple[str, dict[str, str]]] = []
    queue: deque[tuple[int, dict]] = deque()
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            headers = {k.lower(): v for k, v in self.headers.items()}
            with lock:
                recorded.append((self.path, headers))
                status, resp_body = queue.popleft() if queue else (200, {"data": []})
            payload = json.dumps(resp_body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        yield base, recorded, queue
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_save_config_atomic_and_permissions(isolated_config: Path):
    paths.save_config(projects_dir="/tmp/my-projects")
    paths.save_config(keys={"gemini_api_key": "AIzaSecret1234"})
    loaded = paths.load_config()
    assert loaded["projects_dir"] == "/tmp/my-projects"
    assert loaded["keys"]["gemini_api_key"] == "AIzaSecret1234"
    if os.name != "nt":
        mode = stat.S_IMODE(isolated_config.stat().st_mode)
        assert mode == 0o600


def test_providers_endpoints_protected_by_guard():
    for method, path in (
        ("GET", "/api/providers"),
        ("PUT", "/api/providers/gemini"),
        ("DELETE", "/api/providers/gemini"),
        ("POST", "/api/providers/test"),
    ):
        status, _ = _call(method, path, {"Host": "127.0.0.1:8765"})
        assert status == 403
        status, _ = _call(method, path, {"Host": "evil.example", "X-Localie-Token": server.API_TOKEN})
        assert status == 400
        status, _ = _call(method, path, {**AUTH, "Origin": "https://evil.example"})
        assert status == 403


def test_save_mask_get_and_delete_provider_preserves_other_config(isolated_config: Path):
    paths.save_config(projects_dir="/custom/projects", keys={"openai_api_key": "sk-keep-9999"})
    secret = "AIzaSySuperSecretKey4f9a"

    # Save Gemini key
    status, body = _call("PUT", "/api/providers/gemini", AUTH, {"api_key": secret})
    assert status == 200
    assert secret.encode() not in body
    data = json.loads(body)
    assert data["id"] == "gemini"
    assert data["configured"] is True
    assert data["source"] == "localie.json"
    assert data["masked_key"].endswith("4f9a")
    assert data["has_stored_key"] is True

    # GET /api/providers never leaks plaintext key
    status, body = _call("GET", "/api/providers", AUTH)
    assert status == 200
    assert secret.encode() not in body
    assert b"sk-keep-9999" not in body
    payload = json.loads(body)
    gem = next(p for p in payload["api"] if p["id"] == "gemini")
    assert gem["configured"] is True
    assert gem["masked_key"].endswith("4f9a")
    assert gem["source"] == "localie.json"

    # GET /api/meta never leaks plaintext key
    status, meta_body = _call("GET", "/api/meta", AUTH)
    assert status == 200
    assert secret.encode() not in meta_body

    # DELETE /api/providers/gemini removes only Gemini and preserves projects_dir + OpenAI
    status, body = _call("DELETE", "/api/providers/gemini", AUTH)
    assert status == 200
    data = json.loads(body)
    assert data["configured"] is False
    assert data["masked_key"] == ""
    assert data["has_stored_key"] is False

    cfg = paths.load_config()
    assert cfg["projects_dir"] == "/custom/projects"
    assert "gemini_api_key" not in cfg["keys"]
    assert cfg["keys"]["openai_api_key"] == "sk-keep-9999"


def test_env_var_precedence_over_localie_json(monkeypatch):
    paths.save_config(keys={"anthropic_api_key": "sk-ant-stored-1111"})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env-9876")

    status, body = _call("GET", "/api/providers", AUTH)
    assert status == 200
    assert b"sk-ant-env-9876" not in body
    assert b"sk-ant-stored-1111" not in body
    ant = next(p for p in json.loads(body)["api"] if p["id"] == "anthropic")
    assert ant["configured"] is True
    assert ant["source"] == "env"
    assert ant["env_var"] == "ANTHROPIC_API_KEY"
    assert ant["masked_key"].endswith("9876")
    assert ant["has_stored_key"] is True


def test_provider_validation_errors():
    status, _ = _call("PUT", "/api/providers/unknown", AUTH, {"api_key": "abc"})
    assert status == 400
    status, _ = _call("DELETE", "/api/providers/unknown", AUTH)
    assert status == 400
    status, _ = _call("PUT", "/api/providers/openai", AUTH, {"base_url": "ftp://bad-scheme"})
    assert status == 400
    status, _ = _call("PUT", "/api/providers/openai", AUTH, {})
    assert status == 400


def test_api_connection_tests_and_scrubbing(fake_api_server):
    base, recorded, queue = fake_api_server

    # Not configured
    status, body = _call("POST", "/api/providers/test", AUTH, {"provider": "gemini"})
    assert status == 200
    assert json.loads(body)["status"] == "not_configured"

    # Configure Gemini with fake server + secret
    secret = "AIzaSecretLeakCheck9999"
    _call("PUT", "/api/providers/gemini", AUTH, {"api_key": secret, "base_url": base})

    # 200 OK
    queue.append((200, {"models": [{"name": "models/gemini-2.5-flash"}]}))
    status, body = _call("POST", "/api/providers/test", AUTH, {"provider": "gemini"})
    assert status == 200
    res = json.loads(body)
    assert res["status"] == "ok"
    assert res["ok"] is True
    assert recorded[-1][0] == "/v1beta/models?pageSize=1"
    assert recorded[-1][1]["x-goog-api-key"] == secret

    # 401 auth error that echoes the secret in the error body -> must be scrubbed!
    queue.append((401, {"error": {"message": f"Invalid key {secret} provided"}}))
    status, body = _call("POST", "/api/providers/test", AUTH, {"provider": "gemini"})
    assert status == 200
    assert secret.encode() not in body
    res = json.loads(body)
    assert res["status"] == "auth_error"
    assert res["ok"] is False
    assert "***" in res["message"]

    # 503 unreachable
    queue.append((503, {"error": {"message": "Service unavailable"}}))
    status, body = _call("POST", "/api/providers/test", AUTH, {"provider": "gemini"})
    assert status == 200
    res = json.loads(body)
    assert res["status"] == "unreachable"
    assert res["ok"] is False

    # OpenAI custom base URL without key works for local servers
    _call("PUT", "/api/providers/openai", AUTH, {"base_url": base})
    queue.append((200, {"data": [{"id": "llama3"}]}))
    status, body = _call("POST", "/api/providers/test", AUTH, {"provider": "openai"})
    assert status == 200
    res = json.loads(body)
    assert res["status"] == "ok"
    assert recorded[-1][0] == "/models"


def test_cli_auth_probes(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(runner, "engine_command", lambda eng: {
        "antigravity": ["/usr/local/bin/agy"],
        "claude": ["/usr/local/bin/claude"],
        "gemini": None,
    }.get(eng))

    def fake_run(cmd, **kwargs):
        assert kwargs.get("timeout", 99) <= 10.0
        if cmd[0].endswith("agy"):
            return SimpleNamespace(returncode=0, stdout='{"command":{"data":{"groups":[]}}}', stderr="")
        if cmd[0].endswith("claude"):
            return SimpleNamespace(returncode=1, stdout="", stderr="Not logged in. Please run /login.")
        return SimpleNamespace(returncode=1, stdout="", stderr="unexpected")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Test individual CLI probes via API
    s1, b1 = _call("POST", "/api/providers/test", AUTH, {"provider": "antigravity", "kind": "cli"})
    assert s1 == 200
    r1 = json.loads(b1)
    assert r1["status"] == "ok"
    assert r1["ok"] is True
    assert r1["installed"] is True
    assert r1["path"] == "/usr/local/bin/agy"

    s2, b2 = _call("POST", "/api/providers/test", AUTH, {"provider": "claude", "kind": "cli"})
    assert s2 == 200
    r2 = json.loads(b2)
    assert r2["status"] == "auth_error"
    assert r2["ok"] is False
    assert "claude login" in r2["message"].lower()

    s3, b3 = _call("POST", "/api/providers/test", AUTH, {"provider": "gemini_cli"})
    assert s3 == 200
    r3 = json.loads(b3)
    assert r3["status"] == "not_configured"
    assert r3["installed"] is False

    # Test "all"
    sa, ba = _call("POST", "/api/providers/test", AUTH, {"provider": "all"})
    assert sa == 200
    all_res = json.loads(ba)
    assert set(all_res["results"]["api"].keys()) == {"gemini", "anthropic", "openai"}
    assert set(all_res["results"]["cli"].keys()) == {"antigravity", "claude", "gemini"}
    assert "providers" in all_res


def test_target_languages_expanded_and_sorted():
    langs = server.TARGET_LANGUAGES
    assert len(langs) >= 25
    codes = {code for code, _ in langs}
    for required in ("fr", "de", "es", "it", "pt", "pl", "ar", "el", "ja", "ko", "zh-hans", "zh-hant"):
        assert required in codes
    # Greek is listed first as default; remaining entries are sorted alphabetically
    names = [name for _, name in langs[1:]]
    assert names == sorted(names, key=str.lower)


def test_scan_requires_target_code_instead_of_defaulting_to_el(tmp_path: Path):
    status, body = _call("POST", "/api/scan", AUTH, {"folder": str(tmp_path)})
    assert status == 400
    assert b"target language" in body.lower()


def test_mask_key_edge_cases():
    assert api_engine.mask_key("") == ""
    assert api_engine.mask_key("abc") == "••••"
    assert api_engine.mask_key("1234") == "••••"
    assert api_engine.mask_key("sk-1234567890abcd") == "••••••••••••abcd"


def test_env_key_allows_saving_custom_base_url(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-only-1234")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env-5678")

    status, body = _call("PUT", "/api/providers/openai", AUTH, {"base_url": "https://proxy.example.com/v1/"})
    assert status == 200
    data = json.loads(body)
    assert data["source"] == "env"
    assert data["env_var"] == "OPENAI_API_KEY"
    assert data["base_url"] == "https://proxy.example.com/v1"
    assert data["base_url_source"] == "localie.json"
    assert data["has_stored_url"] is True

    status_a, body_a = _call("PUT", "/api/providers/anthropic", AUTH, {"base_url": "https://ant-proxy.example.com"})
    assert status_a == 200
    data_a = json.loads(body_a)
    assert data_a["source"] == "env"
    assert data_a["base_url"] == "https://ant-proxy.example.com"
    assert data_a["has_stored_url"] is True

    cfg = paths.load_config()
    assert cfg["keys"]["openai_base_url"] == "https://proxy.example.com/v1"
    assert cfg["keys"]["anthropic_base_url"] == "https://ant-proxy.example.com"
    assert "openai_api_key" not in cfg["keys"]
    assert "anthropic_api_key" not in cfg["keys"]


def test_static_providers_module_served():
    status, body = _call("GET", "/static/js/providers.js", {"Host": "127.0.0.1:8765"})
    assert status == 200
    assert b"export async function providersPage" in body
    assert b"export function createProvidersSummaryCard" in body

