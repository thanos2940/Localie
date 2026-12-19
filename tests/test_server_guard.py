"""Host, Origin and session-token checks on the local HTTP server."""
from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from localie.server import app as server


def call_full(
    method: str,
    path: str,
    headers: dict | None = None,
    body: bytes = b"",
    *,
    scheme: str = "http",
    server_addr: tuple[str, int] | None = ("127.0.0.1", 8765),
) -> tuple[int, dict[str, str], bytes]:
    """One request straight into the ASGI app: (status, lower-cased headers, response body)."""
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": hdrs, "scheme": scheme, "client": ("127.0.0.1", 50000),
             "http_version": "1.1", "asgi": {"version": "3.0"}, "root_path": ""}
    if server_addr is not None:
        scope["server"] = server_addr
    sent: list[dict] = []

    async def _run():
        done = False
        finished = asyncio.Event()

        async def receive():
            nonlocal done
            if done:
                await finished.wait()
                return {"type": "http.disconnect"}
            done = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                finished.set()

        await server.app(scope, receive, send)

    asyncio.run(_run())
    start = next(m for m in sent if m["type"] == "http.response.start")
    resp_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in start.get("headers", [])}
    return start["status"], resp_headers, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def call(method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    """One request straight into the ASGI app: (status, response body)."""
    status, _, resp_body = call_full(method, path, headers, body)
    return status, resp_body


GOOD = {"Host": "127.0.0.1:8765"}
TOKEN = {"X-Localie-Token": server.API_TOKEN}


def test_page_carries_the_token():
    status, body = call("GET", "/", GOOD)
    text = body.decode("utf-8")
    assert status == 200
    assert 'name="localie-token"' in text
    assert server.API_TOKEN in text


def test_api_needs_the_token():
    status, _ = call("GET", "/api/meta", GOOD)
    assert status == 403

    status, body = call("GET", "/api/meta", {**GOOD, **TOKEN})
    assert status == 200
    assert "version" in json.loads(body)

    status, _ = call("GET", "/api/meta", {**GOOD, "X-Localie-Token": "wrong-token"})
    assert status == 403


def test_foreign_host_is_refused():
    status, _ = call("GET", "/api/meta", {"Host": "evil.example", **TOKEN})
    assert status == 400

    status, _ = call("GET", "/", {"Host": "evil.example"})
    assert status == 400


def test_foreign_origin_is_refused():
    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "https://evil.example"})
    assert status == 403

    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "null"})
    assert status == 403


def test_own_origin_is_accepted():
    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "http://127.0.0.1:8765"})
    assert status == 200

    status, _ = call("GET", "/api/meta", {"Host": "localhost:8765", **TOKEN, "Origin": "http://localhost:8765"})
    assert status == 200

    status, _ = call("GET", "/api/meta", {"Host": "[::1]:8765", **TOKEN, "Origin": "http://[::1]:8765"})
    assert status == 200


def test_bodyless_post_without_token_does_nothing():
    status, _ = call("POST", "/api/pick-file", GOOD)
    assert status == 403


def test_host_name():
    assert server._host_name("127.0.0.1:8765") == "127.0.0.1"
    assert server._host_name("[::1]:8765") == "[::1]"
    assert server._host_name("LOCALHOST") == "localhost"
    assert server._host_name("") == ""
    assert server._host_name("example.com:80") == "example.com"


def test_static_needs_only_a_local_host():
    status, body = call("GET", "/static/app.js", GOOD)
    assert status == 200
    assert b"X-Localie-Token" in body


def test_cross_port_and_mismatched_scheme_origin_refused():
    # Cross-port local origin is rejected
    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "http://127.0.0.1:3000"})
    assert status == 403

    status, _ = call("GET", "/api/meta", {"Host": "localhost:8765", **TOKEN, "Origin": "http://localhost:3000"})
    assert status == 403

    # Missing port on HTTP origin defaults to 80 != 8765
    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "http://127.0.0.1"})
    assert status == 403

    # Mismatched scheme against HTTP server is rejected
    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "https://127.0.0.1:8765"})
    assert status == 403

    # Malformed port or extra path in Origin is rejected
    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "http://127.0.0.1:notaport"})
    assert status == 403

    status, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "http://127.0.0.1:8765/extra"})
    assert status == 403


def test_mismatched_host_port_is_refused():
    status, _ = call("GET", "/api/meta", {"Host": "127.0.0.1:3000", **TOKEN})
    assert status == 400

    status, _ = call("GET", "/", {"Host": "127.0.0.1:3000"})
    assert status == 400

    status, _ = call("GET", "/api/meta", {"Host": "127.0.0.1", **TOKEN})
    assert status == 400

    status, _ = call("GET", "/api/meta", {"Host": "[::1]:3000", **TOKEN})
    assert status == 400

    status, _ = call("GET", "/api/meta", {"Host": "[::1]:abc", **TOKEN})
    assert status == 400


def test_security_headers_and_no_store_on_index():
    status, headers, _ = call_full("GET", "/", GOOD)
    assert status == 200
    assert headers.get("cache-control") == "no-store"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("referrer-policy") == "no-referrer"
    csp = headers.get("content-security-policy", "")
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "connect-src 'self'" in csp
    assert "img-src 'self' data:" in csp
    assert "frame-ancestors 'none'" in csp

    status_api, api_headers, _ = call_full("GET", "/api/meta", {**GOOD, **TOKEN})
    assert status_api == 200
    assert api_headers.get("content-security-policy") == csp
    assert api_headers.get("x-frame-options") == "DENY"
    assert api_headers.get("x-content-type-options") == "nosniff"
    assert api_headers.get("referrer-policy") == "no-referrer"

    # Guard error responses also carry security headers
    status_err, err_headers, _ = call_full("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "http://127.0.0.1:3000"})
    assert status_err == 403
    assert err_headers.get("x-frame-options") == "DENY"
    assert err_headers.get("content-security-policy") == csp


def test_bound_port_overrides_scope_server(monkeypatch):
    monkeypatch.setattr(server, "BOUND_PORT", 9123)
    status_bad, _ = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "http://127.0.0.1:8765"})
    assert status_bad == 400

    status_ok, _ = call(
        "GET",
        "/api/meta",
        {"Host": "127.0.0.1:9123", **TOKEN, "Origin": "http://127.0.0.1:9123"},
    )
    assert status_ok == 200


def test_serve_rejects_non_loopback_by_default(monkeypatch):
    original_hosts = set(server.LOCAL_HOSTS)
    original_port = server.BOUND_PORT
    try:
        with pytest.raises(ValueError, match="non-loopback"):
            server.serve(host="0.0.0.0", open_browser=False)
        assert server.LOCAL_HOSTS == original_hosts
        assert server.BOUND_PORT == original_port

        with pytest.raises(ValueError, match="non-loopback"):
            server.serve(host="192.168.1.50", open_browser=False)
        assert server.LOCAL_HOSTS == original_hosts
        assert server.BOUND_PORT == original_port
    finally:
        server.LOCAL_HOSTS.clear()
        server.LOCAL_HOSTS.update(original_hosts)
        server.BOUND_PORT = original_port


def test_serve_allows_non_loopback_with_opt_in_and_records_port(monkeypatch):
    original_hosts = set(server.LOCAL_HOSTS)
    original_port = server.BOUND_PORT
    calls: list[tuple] = []
    class FakeServer:
        def __init__(self, cfg):
            self.cfg = cfg

        def run(self, sockets=None):
            calls.append((self.cfg.host, self.cfg.port, self.cfg.log_level))

    fake_uvicorn = SimpleNamespace(
        Config=lambda app, host, port, log_level: SimpleNamespace(app=app, host=host, port=port, log_level=log_level),
        Server=FakeServer,
    )
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    try:
        server.serve(host="0.0.0.0", port=9123, open_browser=False, allow_non_loopback=True)
        assert "0.0.0.0" in server.LOCAL_HOSTS
        assert server.BOUND_PORT == 9123
        assert calls == [("0.0.0.0", 9123, "warning")]
    finally:
        server.LOCAL_HOSTS.clear()
        server.LOCAL_HOSTS.update(original_hosts)
        server.BOUND_PORT = original_port


def test_serve_allows_loopback_hosts(monkeypatch):
    original_hosts = set(server.LOCAL_HOSTS)
    original_port = server.BOUND_PORT
    calls: list[tuple] = []
    class FakeServer:
        def __init__(self, cfg):
            self.cfg = cfg

        def run(self, sockets=None):
            calls.append((self.cfg.host, self.cfg.port))

    fake_uvicorn = SimpleNamespace(
        Config=lambda app, host, port, log_level: SimpleNamespace(app=app, host=host, port=port, log_level=log_level),
        Server=FakeServer,
    )
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    try:
        for host in ("127.0.0.1", "localhost", "::1"):
            server.serve(host=host, port=8765, open_browser=False)
        assert calls == [("127.0.0.1", 8765), ("localhost", 8765), ("::1", 8765)]
        assert server.BOUND_PORT == 8765
    finally:
        server.LOCAL_HOSTS.clear()
        server.LOCAL_HOSTS.update(original_hosts)
        server.BOUND_PORT = original_port

