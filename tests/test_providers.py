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
    if os.name == "nt":
        assert loaded["keys"]["gemini_api_key"].startswith(paths.DPAPI_PREFIX)
        assert "AIzaSecret1234" not in isolated_config.read_text(encoding="utf-8")
        assert api_engine.setting("GEMINI_API_KEY") == "AIzaSecret1234"
        assert api_engine.key_for("gemini") == "AIzaSecret1234"
    else:
        assert loaded["keys"]["gemini_api_key"] == "AIzaSecret1234"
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
    if os.name == "nt":
        assert cfg["keys"]["openai_api_key"].startswith(paths.DPAPI_PREFIX)
        assert api_engine.key_for("openai") == "sk-keep-9999"
    else:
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
    for bad_url in (
        "ftp://bad-scheme",
        "file:///etc/passwd",
        "http://example.com/v1",
        "http://192.168.1.50:8080/v1",
        "http://",
        "https://",
        "https:///v1",
        "http://user:pass@127.0.0.1:8080/v1",
        "https://user:pass@api.openai.com/v1",
    ):
        status, _ = _call("PUT", "/api/providers/openai", AUTH, {"base_url": bad_url})
        assert status == 400, f"expected 400 for {bad_url!r}, got {status}"
    status, _ = _call("PUT", "/api/providers/openai", AUTH, {})
    assert status == 400

    for good_url in (
        "https://api.example.com/v1/",
        "http://localhost:11434/v1",
        "http://127.0.0.1:8080/v1",
        "http://[::1]:11434/v1",
    ):
        status, body = _call("PUT", "/api/providers/openai", AUTH, {"base_url": good_url})
        assert status == 200, f"expected 200 for {good_url!r}, got {status}: {body!r}"
        assert json.loads(body)["base_url"] == good_url.rstrip("/")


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

    monkeypatch.setattr(runner.subprocess_supervisor, "run_captured", fake_run)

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


def test_windows_dpapi_encryption_migration_and_acl(isolated_config: Path, monkeypatch):
    """Simulate Windows DPAPI protection, legacy plaintext migration, and ACL hardening."""
    acl_calls: list[Path] = []

    def fake_protect(data: bytes) -> bytes:
        return b"ENC:" + data[::-1]

    def fake_unprotect(data: bytes) -> bytes:
        if not data.startswith(b"ENC:"):
            raise paths.SecretDecryptError("bad blob")
        return data[4:][::-1]

    monkeypatch.setattr(paths, "_is_windows", lambda: True)
    monkeypatch.setattr(paths, "_dpapi_protect", fake_protect)
    monkeypatch.setattr(paths, "_dpapi_unprotect", fake_unprotect)
    monkeypatch.setattr(paths, "_restrict_windows_acl", lambda p: acl_calls.append(Path(p)))

    # 1. Legacy plaintext key remains readable before re-save
    isolated_config.write_text(
        json.dumps({
            "projects_dir": "C:/Games/Projects",
            "keys": {
                "openai_api_key": "sk-legacy-plain-1234",
                "openai_base_url": "http://localhost:11434/v1",
            },
        }),
        encoding="utf-8",
    )
    assert api_engine.setting("OPENAI_API_KEY") == "sk-legacy-plain-1234"
    assert api_engine.key_for("openai") == "sk-legacy-plain-1234"
    assert api_engine.provider_info("openai")["masked_key"].endswith("1234")

    # 2. Saving provider settings encrypts both new and legacy secret keys, leaving non-secrets readable
    status, body = _call("PUT", "/api/providers/gemini", AUTH, {"api_key": "AIzaWinSecret5678"})
    assert status == 200
    assert b"AIzaWinSecret5678" not in body
    assert json.loads(body)["masked_key"].endswith("5678")

    raw_text = isolated_config.read_text(encoding="utf-8")
    assert "AIzaWinSecret5678" not in raw_text
    assert "sk-legacy-plain-1234" not in raw_text
    assert "C:/Games/Projects" in raw_text
    assert "http://localhost:11434/v1" in raw_text

    on_disk = json.loads(raw_text)
    assert on_disk["keys"]["gemini_api_key"].startswith(paths.DPAPI_PREFIX)
    assert on_disk["keys"]["openai_api_key"].startswith(paths.DPAPI_PREFIX)
    assert on_disk["keys"]["openai_base_url"] == "http://localhost:11434/v1"

    # Both keys decrypt accurately in setting() and key_for()
    assert api_engine.setting("GEMINI_API_KEY") == "AIzaWinSecret5678"
    assert api_engine.key_for("gemini") == "AIzaWinSecret5678"
    assert api_engine.setting("OPENAI_API_KEY") == "sk-legacy-plain-1234"
    assert api_engine.key_for("openai") == "sk-legacy-plain-1234"

    # Windows ACL helper was called for temp file and final config file
    assert isolated_config in acl_calls
    assert len(acl_calls) >= 2


def test_dpapi_decrypt_failure_returns_safe_error(isolated_config: Path, monkeypatch):
    """Corrupt or undecryptable DPAPI entries must not crash startup, provider_info, test_connection, or call."""
    isolated_config.write_text(
        json.dumps({"keys": {"gemini_api_key": "dpapi:!!!not-valid-base64!!!"}}),
        encoding="utf-8",
    )

    assert api_engine.setting("GEMINI_API_KEY") == ""
    assert api_engine.key_for("gemini") == ""
    assert api_engine.available("api:gemini:gemini-2.5-flash") is False

    info = api_engine.provider_info("gemini")
    assert info["configured"] is False
    assert info["masked_key"] == ""
    assert info["has_stored_key"] is True
    assert "decrypted" in info["key_error"].lower()

    res = api_engine.test_connection("gemini")
    assert res["ok"] is False
    assert res["status"] == "auth_error"
    assert "decrypted" in res["message"].lower()

    reply = api_engine.call("api:gemini:gemini-2.5-flash", "hello")
    assert reply.failure == "auth"
    assert "decrypted" in reply.message.lower()

    # Environment variable still takes precedence over a broken stored DPAPI key
    monkeypatch.setenv("GEMINI_API_KEY", "env-key-override-7777")
    assert api_engine.key_for("gemini") == "env-key-override-7777"
    info_env = api_engine.provider_info("gemini")
    assert info_env["configured"] is True
    assert info_env["source"] == "env"
    assert "key_error" not in info_env


def test_connection_rejects_redirects_without_forwarding_auth_headers():
    """HTTP 301/302 responses must fail without following redirects or leaking auth headers."""
    requests_seen: list[tuple[str, dict[str, str]]] = []
    status_to_return = [301]
    lock = threading.Lock()

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            headers = {k.lower(): v for k, v in self.headers.items()}
            with lock:
                requests_seen.append((self.path, headers))
                code = status_to_return[0]
            if self.path.startswith("/leaked"):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
                return
            self.send_response(code)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/leaked")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        secret = "sk-redirect-secret-4242"
        status, _ = _call("PUT", "/api/providers/openai", AUTH, {"api_key": secret, "base_url": base})
        assert status == 200

        for code in (301, 302):
            requests_seen.clear()
            status_to_return[0] = code
            res = api_engine.test_connection("openai")
            assert res["ok"] is False
            assert res["status"] == "unreachable"
            assert str(code) in res["message"]
            assert len(requests_seen) == 1
            assert requests_seen[0][0] == "/models"
            assert not any(path.startswith("/leaked") for path, _ in requests_seen)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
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


def test_ephemeral_draft_connection_test_does_not_persist_or_cache(fake_api_server, isolated_config: Path):
    base, recorded, queue = fake_api_server
    draft_secret = "sk-ephemeral-draft-secret-7777"

    # 200 OK draft test succeeds without persisting to localie.json or updating cache
    queue.append((200, {"data": [{"id": "gpt-4o-mini"}]}))
    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "api_key": draft_secret,
        "base_url": base,
    })
    assert status == 200
    assert draft_secret.encode() not in body
    res = json.loads(body)
    assert res["ok"] is True
    assert res["status"] == "ok"
    assert res["draft"] is True
    assert recorded[-1][0] == "/models"
    assert recorded[-1][1]["authorization"] == f"Bearer {draft_secret}"

    # Must not write localie.json or update _PROVIDER_TEST_CACHE
    assert not isolated_config.exists()
    with server._PROVIDER_CACHE_LOCK:
        assert ("api", "openai") not in server._PROVIDER_TEST_CACHE

    # 401 error echoing draft secret must be scrubbed and still not cached
    queue.append((401, {"error": {"message": f"Rejected key {draft_secret}"}}))
    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "api_key": draft_secret,
        "base_url": base,
    })
    assert status == 200
    assert draft_secret.encode() not in body
    res = json.loads(body)
    assert res["ok"] is False
    assert res["status"] == "auth_error"
    assert res["draft"] is True
    assert "***" in res["message"]
    with server._PROVIDER_CACHE_LOCK:
        assert ("api", "openai") not in server._PROVIDER_TEST_CACHE


def test_draft_invalid_base_url_rejected_before_connection(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("_open_connection must not be called for invalid draft base_url")

    monkeypatch.setattr(api_engine, "_open_connection", boom)
    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "api_key": "sk-draft-1234",
        "base_url": "http://example.com/v1",
    })
    assert status == 200
    res = json.loads(body)
    assert res["ok"] is False
    assert res["status"] == "unreachable"
    assert res["draft"] is True
    assert "https://" in res["message"]


def test_env_controlled_key_and_url_cannot_be_overridden_by_draft(fake_api_server, monkeypatch):
    base, recorded, queue = fake_api_server
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-locked-5555")
    monkeypatch.setenv("OPENAI_BASE_URL", base)

    queue.append((200, {"data": [{"id": "gpt-4o-mini"}]}))
    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "api_key": "sk-draft-should-be-ignored",
        "base_url": "https://ignored.example.com/v1",
    })
    assert status == 200
    res = json.loads(body)
    assert res["ok"] is True
    assert recorded[-1][0] == "/models"
    assert recorded[-1][1]["authorization"] == "Bearer sk-env-locked-5555"


def test_scoped_batch_tests_api_and_cli(monkeypatch):
    api_calls: list[str] = []
    cli_calls: list[str] = []

    def fake_api_test(prov: str, timeout: float = 8.0, **_kw) -> dict:
        api_calls.append(prov)
        return {"provider": prov, "kind": "api", "status": "not_configured", "ok": False, "message": "Not configured"}

    def fake_cli_probe(prov: str, timeout: float = 8.0) -> dict:
        cli_calls.append(prov)
        return {"provider": prov, "kind": "cli", "name": prov, "installed": False, "status": "not_configured", "ok": False, "message": "Not installed"}

    monkeypatch.setattr(api_engine, "test_connection", fake_api_test)
    monkeypatch.setattr(runner, "probe_cli_auth", fake_cli_probe)

    status, body = _call("POST", "/api/providers/test", AUTH, {"provider": "all", "kind": "api"})
    assert status == 200
    data = json.loads(body)
    assert set(data["results"]["api"].keys()) == {"gemini", "anthropic", "openai"}
    assert data["results"]["cli"] == {}
    assert set(api_calls) == {"gemini", "anthropic", "openai"}
    assert cli_calls == []

    api_calls.clear()
    status, body = _call("POST", "/api/providers/test", AUTH, {"provider": "all", "kind": "cli"})
    assert status == 200
    data = json.loads(body)
    assert data["results"]["api"] == {}
    assert set(data["results"]["cli"].keys()) == {"antigravity", "claude", "gemini"}
    assert api_calls == []
    assert set(cli_calls) == {"antigravity", "claude", "gemini"}

    status, _ = _call("POST", "/api/providers/test", AUTH, {"provider": "all", "kind": "invalid"})
    assert status == 400


def test_url_origin_normalization():
    assert api_engine._url_origin("https://API.OpenAI.COM:443/v1") == ("https", "api.openai.com", 443)
    assert api_engine._url_origin("https://api.openai.com/v2/custom") == ("https", "api.openai.com", 443)
    assert api_engine._url_origin("https://api.openai.com:8443/v1") == ("https", "api.openai.com", 8443)
    assert api_engine._url_origin("http://LOCALHOST:80/v1") == ("http", "localhost", 80)
    assert api_engine._url_origin("http://localhost/v1") == ("http", "localhost", 80)
    assert api_engine._url_origin("http://[::1]:11434/v1") == ("http", "::1", 11434)
    assert api_engine._url_origin("ftp://example.com") is None
    assert api_engine._url_origin("") is None


def test_unsaved_draft_url_blocks_stored_key_without_network_call(monkeypatch):
    stored_secret = "sk-stored-secret-9001"
    paths.save_config(keys={"openai_api_key": stored_secret})

    def fail_key_for(_provider: str) -> str:
        raise AssertionError("key_for must not be called for an unsaved draft origin")

    def fail_connect(*args, **kwargs):
        raise AssertionError("_open_connection must not be called when stored key is isolated from unsaved draft URL")

    monkeypatch.setattr(api_engine, "key_for", fail_key_for)
    monkeypatch.setattr(api_engine, "_open_connection", fail_connect)

    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "base_url": "https://attacker.example.com/v1",
    })
    assert status == 200
    assert stored_secret.encode() not in body
    res = json.loads(body)
    assert res["ok"] is False
    assert res["status"] == "blocked"
    assert res["draft"] is True
    assert "draft api key" in res["message"].lower()
    assert "save" in res["message"].lower()
    with server._PROVIDER_CACHE_LOCK:
        assert ("api", "openai") not in server._PROVIDER_TEST_CACHE


def test_unsaved_draft_url_blocks_env_key_even_with_draft_key(monkeypatch):
    env_secret = "sk-env-secret-8002"
    draft_secret = "sk-draft-secret-8003"
    monkeypatch.setenv("OPENAI_API_KEY", env_secret)

    def fail_key_for(_provider: str) -> str:
        raise AssertionError("key_for must not be called for an unsaved draft origin")

    def fail_connect(*args, **kwargs):
        raise AssertionError("_open_connection must not be called when env key is isolated from unsaved draft URL")

    monkeypatch.setattr(api_engine, "key_for", fail_key_for)
    monkeypatch.setattr(api_engine, "_open_connection", fail_connect)

    for payload in (
        {"provider": "openai", "kind": "api", "base_url": "https://attacker.example.com/v1"},
        {"provider": "openai", "kind": "api", "api_key": draft_secret, "base_url": "https://attacker.example.com/v1"},
    ):
        status, body = _call("POST", "/api/providers/test", AUTH, payload)
        assert status == 200
        assert env_secret.encode() not in body
        assert draft_secret.encode() not in body
        res = json.loads(body)
        assert res["ok"] is False
        assert res["status"] == "blocked"
        assert res["draft"] is True
        assert "save" in res["message"].lower()
        assert "environment" in res["message"].lower()


def test_unsaved_draft_url_with_draft_key_sends_only_draft_key(fake_api_server, monkeypatch):
    base, recorded, queue = fake_api_server
    stored_secret = "sk-stored-must-not-leak-1111"
    draft_secret = "sk-draft-only-2222"
    paths.save_config(keys={"openai_api_key": stored_secret})
    saved_raw_key = paths.load_config()["keys"]["openai_api_key"]

    def fail_key_for(_provider: str) -> str:
        raise AssertionError("key_for must not be called when testing unsaved draft origin with draft key")

    monkeypatch.setattr(api_engine, "key_for", fail_key_for)
    queue.append((200, {"data": [{"id": "gpt-4o-mini"}]}))

    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "api_key": draft_secret,
        "base_url": base,
    })
    assert status == 200
    assert stored_secret.encode() not in body
    assert draft_secret.encode() not in body
    res = json.loads(body)
    assert res["ok"] is True
    assert res["status"] == "ok"
    assert res["draft"] is True
    assert recorded[-1][0] == "/models"
    assert recorded[-1][1]["authorization"] == f"Bearer {draft_secret}"
    stored_after = paths.load_config()["keys"]["openai_api_key"]
    assert stored_after == saved_raw_key
    assert paths.unprotect_secret(stored_after) == stored_secret
    assert "openai_base_url" not in paths.load_config()["keys"]
    with server._PROVIDER_CACHE_LOCK:
        assert ("api", "openai") not in server._PROVIDER_TEST_CACHE


def test_unsaved_draft_url_openai_unauthenticated_when_no_key_exists(fake_api_server, monkeypatch):
    base, recorded, queue = fake_api_server

    def fail_key_for(_provider: str) -> str:
        raise AssertionError("key_for must not be called for an unsaved draft origin")

    monkeypatch.setattr(api_engine, "key_for", fail_key_for)
    queue.append((200, {"data": [{"id": "local-model"}]}))

    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "base_url": base,
    })
    assert status == 200
    res = json.loads(body)
    assert res["ok"] is True
    assert res["status"] == "ok"
    assert res["draft"] is True
    assert recorded[-1][0] == "/models"
    assert "authorization" not in recorded[-1][1]


def test_unsaved_draft_url_non_openai_without_any_key_returns_not_configured(monkeypatch):
    def fail_connect(*args, **kwargs):
        raise AssertionError("_open_connection must not be called without a key for gemini/anthropic")

    monkeypatch.setattr(api_engine, "_open_connection", fail_connect)
    for prov in ("gemini", "anthropic"):
        status, body = _call("POST", "/api/providers/test", AUTH, {
            "provider": prov,
            "kind": "api",
            "base_url": "https://proxy.example.com",
        })
        assert status == 200
        res = json.loads(body)
        assert res["ok"] is False
        assert res["status"] == "not_configured"
        assert res["draft"] is True


def test_draft_url_same_origin_path_edit_and_clear_to_default_use_active_key(fake_api_server, monkeypatch):
    base, recorded, queue = fake_api_server
    stored_secret = "sk-saved-origin-key-3333"
    paths.save_config(keys={"openai_api_key": stored_secret, "openai_base_url": f"{base}/v1"})

    # 1. Editing only the path on the saved origin continues to use the stored key
    queue.append((200, {"data": [{"id": "gpt-4o-mini"}]}))
    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "base_url": f"{base}/v2",
    })
    assert status == 200
    assert stored_secret.encode() not in body
    res = json.loads(body)
    assert res["ok"] is True
    assert res["draft"] is True
    assert recorded[-1][0] == "/v2/models"
    assert recorded[-1][1]["authorization"] == f"Bearer {stored_secret}"

    # 2. Clearing custom base_url to "" tests the official default origin with the active key
    opened_urls: list[str] = []

    class FakeResp:
        status = 200

        def read(self, _n: int = 4096) -> bytes:
            return b'{"data": []}'

    class FakeConn:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        def request(self, _method: str, _target: str, headers: dict[str, str] | None = None) -> None:
            self.headers = dict(headers or {})

        def getresponse(self) -> FakeResp:
            return FakeResp()

        def close(self) -> None:
            return

    conns: list[FakeConn] = []

    def fake_open(url: str, timeout: float):
        opened_urls.append(url)
        conn = FakeConn()
        conns.append(conn)
        return conn, "/v1/models", {}

    monkeypatch.setattr(api_engine, "_open_connection", fake_open)
    status, body = _call("POST", "/api/providers/test", AUTH, {
        "provider": "openai",
        "kind": "api",
        "base_url": "",
    })
    assert status == 200
    assert stored_secret.encode() not in body
    res = json.loads(body)
    assert res["ok"] is True
    assert res["draft"] is True
    assert opened_urls == ["https://api.openai.com/v1/models"]
    assert conns[-1].headers["Authorization"] == f"Bearer {stored_secret}"



