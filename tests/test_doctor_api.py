"""Tests for GET /api/doctor and agents_ready in GET /api/meta."""
from __future__ import annotations

import asyncio
import json

from localie import paths
from localie.server import app as server
from localie.server import runner


def _call(method: str, path: str, headers: dict | None = None) -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": hdrs,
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
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


GOOD = {"Host": "127.0.0.1:8765"}
AUTH = {**GOOD, "X-Localie-Token": server.API_TOKEN}


def test_doctor_requires_auth_token():
    status, _ = _call("GET", "/api/doctor", GOOD)
    assert status == 403

    status, _ = _call("GET", "/api/doctor", {**GOOD, "X-Localie-Token": "bad-token"})
    assert status == 403


def test_doctor_returns_all_13_grouped_checks(monkeypatch, tmp_path):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(paths, "antigravity_cli", lambda: None)
    monkeypatch.setattr(paths, "claude_cli", lambda: None)
    monkeypatch.setattr(paths, "gemini_cli", lambda: None)
    monkeypatch.setattr(runner, "engine_status", lambda: {"antigravity": None, "claude": None, "gemini": None})

    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    data = json.loads(body)

    for key in ("runtime", "agents", "extractors", "storage"):
        assert isinstance(data[key], list)

    all_items = data["runtime"] + data["agents"] + data["extractors"] + data["storage"]
    assert len(all_items) == 13
    assert len(data["checks"]) == 13

    assert [c["name"] for c in data["runtime"]] == ["Python"]
    assert [c["name"] for c in data["storage"]] == ["projects_dir"]
    assert [c["name"] for c in data["agents"]] == ["antigravity", "claude", "gemini"]
    assert {c["name"] for c in data["extractors"]} == {
        "UnityPy + TypeTreeGeneratorAPI",
        "ooz (pyooz)",
        "zstandard",
        "cryptography",
        "lz4",
        "lslib",
        "aesdumpster",
        "retoc",
    }

    for item in all_items:
        assert set(item.keys()) == {"name", "ok", "detail", "fix"}
        assert isinstance(item["ok"], bool)

    assert data["agents_ready"] is False
    assert data["required_ok"] is False
    assert data["missing_required"] == 1
    assert data["missing_optional"] == sum(1 for c in data["extractors"] if not c["ok"])


def test_doctor_and_meta_when_one_agent_installed(monkeypatch, tmp_path):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(paths, "antigravity_cli", lambda: None)
    monkeypatch.setattr(paths, "claude_cli", lambda: "/usr/local/bin/claude")
    monkeypatch.setattr(paths, "gemini_cli", lambda: None)
    monkeypatch.setattr(
        runner,
        "engine_status",
        lambda: {"antigravity": None, "claude": "/usr/local/bin/claude", "gemini": None},
    )

    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    assert doc["agents_ready"] is True
    assert doc["required_ok"] is True
    assert doc["missing_required"] == 0
    claude_item = next(c for c in doc["agents"] if c["name"] == "claude")
    assert claude_item["ok"] is True
    assert claude_item["fix"] == ""

    status_m, body_m = _call("GET", "/api/meta", AUTH)
    assert status_m == 200
    meta = json.loads(body_m)
    assert meta["agents_ready"] is True
    assert meta["tools"]["claude"] == "/usr/local/bin/claude"
    assert "version" in meta and "languages" in meta and "games" in meta


def test_meta_agents_ready_false_when_none_installed(monkeypatch):
    monkeypatch.setattr(runner, "engine_status", lambda: {"antigravity": None, "claude": None, "gemini": None})
    status, body = _call("GET", "/api/meta", AUTH)
    assert status == 200
    meta = json.loads(body)
    assert meta["agents_ready"] is False
