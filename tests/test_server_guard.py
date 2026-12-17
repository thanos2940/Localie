"""Host, Origin and session-token checks on the local HTTP server."""
from __future__ import annotations

import asyncio
import json

from localie.server import app as server


def call(method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    """One request straight into the ASGI app: (status, response body)."""
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": hdrs, "scheme": "http", "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 50000),
             "http_version": "1.1", "asgi": {"version": "3.0"}, "root_path": ""}
    async def run() -> list[dict]:
        sent: list[dict] = []
        req_sent = False
        resp_done = asyncio.Event()

        async def receive():
            nonlocal req_sent
            if not req_sent:
                req_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await resp_done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                resp_done.set()

        await server.app(scope, receive, send)
        return sent

    sent = asyncio.run(run())
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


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
