"""Tests for GET /api/doctor and agents_ready in GET /api/meta."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys

import pytest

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


@pytest.fixture(autouse=True)
def _clear_provider_cache():
    with server._PROVIDER_CACHE_LOCK:
        server._PROVIDER_TEST_CACHE.clear()
    yield
    with server._PROVIDER_CACHE_LOCK:
        server._PROVIDER_TEST_CACHE.clear()


def test_doctor_requires_auth_token():
    status, _ = _call("GET", "/api/doctor", GOOD)
    assert status == 403

    status, _ = _call("GET", "/api/doctor", {**GOOD, "X-Localie-Token": "bad-token"})
    assert status == 403


def test_doctor_returns_all_14_grouped_checks(monkeypatch, tmp_path):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(paths, "CONFIG_FILE", tmp_path / "localie.json")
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
    assert len(all_items) == 14
    assert len(data["checks"]) == 14

    assert [c["name"] for c in data["runtime"]] == ["Python"]
    assert [c["name"] for c in data["storage"]] == ["projects_dir", "localie_config"]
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

    base_keys = {"name", "ok", "detail", "fix", "fix_command", "fix_instruction"}
    agent_keys = base_keys | {"auth_status", "login_command"}
    for item in data["runtime"] + data["extractors"] + data["storage"]:
        assert set(item.keys()) == base_keys
        assert isinstance(item["ok"], bool)
    for item in data["agents"]:
        assert set(item.keys()) == agent_keys
        assert isinstance(item["ok"], bool)
        assert item["auth_status"] == "not_installed"

    by_agent = {c["name"]: c for c in data["agents"]}
    assert by_agent["antigravity"]["login_command"] == "agy login"
    assert by_agent["claude"]["login_command"] == "claude login"
    assert by_agent["gemini"]["login_command"] == "gemini"

    assert data["agents_ready"] is False
    assert data["agents_verified"] is False
    assert data["required_ok"] is False
    assert data["missing_required"] == 1
    assert data["missing_optional"] == sum(1 for c in data["extractors"] if not c["ok"])


def test_doctor_separates_fix_command_and_fix_instruction(monkeypatch, tmp_path):
    # Force every check to fail so we can assert fix_command vs fix_instruction on all 14 entries.
    unwritable_dir = tmp_path / "missing_parent" / "projects"
    corrupt_cfg = tmp_path / "localie.json"
    corrupt_cfg.write_text("{broken", encoding="utf-8")
    monkeypatch.setattr(paths, "PROJECTS_DIR", unwritable_dir)
    monkeypatch.setattr(paths, "CONFIG_FILE", corrupt_cfg)
    monkeypatch.setattr(paths, "LSLIB_DIVINE", tmp_path / "missing_divine.exe")
    monkeypatch.setattr(paths, "aesdumpster_exe", lambda: None)
    monkeypatch.setattr(paths, "retoc_exe", lambda: None)
    monkeypatch.setattr(paths, "antigravity_cli", lambda: None)
    monkeypatch.setattr(paths, "claude_cli", lambda: None)
    monkeypatch.setattr(paths, "gemini_cli", lambda: None)
    monkeypatch.setattr(runner, "engine_status", lambda: {"antigravity": None, "claude": None, "gemini": None})
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)

    class _OldPy(tuple):
        major, minor, micro = 3, 10, 9

    monkeypatch.setattr(sys, "version_info", _OldPy((3, 10, 9)))

    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    data = json.loads(body)
    by_name = {c["name"]: c for c in data["checks"]}

    manual_only = ("Python", "antigravity", "projects_dir", "lslib", "aesdumpster", "retoc")
    for name in manual_only:
        item = by_name[name]
        assert item["ok"] is False
        assert item["fix_command"] is None, f"{name} should not have fix_command"
        assert isinstance(item["fix_instruction"], str) and item["fix_instruction"].strip(), f"{name} needs fix_instruction"
        assert item["fix"], f"{name} should preserve backward-compatible fix"

    command_only = {
        "localie_config": "localie doctor --repair-config",
        "claude": "npm i -g @anthropic-ai/claude-code",
        "gemini": "npm i -g @google/gemini-cli",
        "UnityPy + TypeTreeGeneratorAPI": "pip install UnityPy TypeTreeGeneratorAPI",
        "ooz (pyooz)": "pip install pyooz",
        "zstandard": "pip install zstandard",
        "cryptography": "pip install cryptography",
        "lz4": "pip install lz4",
    }
    for name, expected_cmd in command_only.items():
        item = by_name[name]
        assert item["ok"] is False
        assert item["fix_command"] == expected_cmd
        assert item["fix_instruction"] is None
        assert item["fix"]


def test_doctor_and_meta_when_one_agent_installed_unverified(monkeypatch, tmp_path):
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
    # Ensure no blocking subprocess probe is invoked by GET /api/doctor or GET /api/meta
    monkeypatch.setattr(runner, "probe_cli_auth", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probe called")))

    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    assert doc["agents_ready"] is True
    assert doc["agents_verified"] is False
    assert doc["required_ok"] is True
    assert doc["missing_required"] == 0
    claude_item = next(c for c in doc["agents"] if c["name"] == "claude")
    assert claude_item["ok"] is True
    assert claude_item["auth_status"] == "unverified"
    assert claude_item["login_command"] == "claude login"
    assert claude_item["fix"] == ""
    assert claude_item["fix_command"] is None
    assert claude_item["fix_instruction"] is None

    status_m, body_m = _call("GET", "/api/meta", AUTH)
    assert status_m == 200
    meta = json.loads(body_m)
    assert meta["agents_ready"] is True
    assert meta["agents_verified"] is False
    assert meta["tools"]["claude"] == "/usr/local/bin/claude"
    assert "version" in meta and "languages" in meta and "games" in meta


@pytest.mark.parametrize("cached_status", ["auth_error", "unreachable"])
def test_doctor_and_meta_auth_error_or_unreachable_not_ready(monkeypatch, tmp_path, cached_status):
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
    with server._PROVIDER_CACHE_LOCK:
        server._PROVIDER_TEST_CACHE[("cli", "claude")] = {
            "provider": "claude",
            "kind": "cli",
            "installed": True,
            "status": cached_status,
            "ok": False,
            "message": "Not logged in — run claude login",
        }

    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    assert doc["agents_ready"] is False
    assert doc["agents_verified"] is False
    assert doc["required_ok"] is False
    assert doc["missing_required"] == 1
    claude_item = next(c for c in doc["agents"] if c["name"] == "claude")
    assert claude_item["ok"] is False
    assert claude_item["auth_status"] == cached_status
    assert claude_item["login_command"] == "claude login"

    status_m, body_m = _call("GET", "/api/meta", AUTH)
    assert status_m == 200
    meta = json.loads(body_m)
    assert meta["agents_ready"] is False
    assert meta["agents_verified"] is False


def test_doctor_and_meta_ready_when_cached_ok(monkeypatch, tmp_path):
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
    with server._PROVIDER_CACHE_LOCK:
        server._PROVIDER_TEST_CACHE[("cli", "claude")] = {
            "provider": "claude",
            "kind": "cli",
            "installed": True,
            "status": "ok",
            "ok": True,
            "message": "Logged in",
        }

    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    assert doc["agents_ready"] is True
    assert doc["agents_verified"] is True
    assert doc["required_ok"] is True
    claude_item = next(c for c in doc["agents"] if c["name"] == "claude")
    assert claude_item["ok"] is True
    assert claude_item["auth_status"] == "ready"

    status_m, body_m = _call("GET", "/api/meta", AUTH)
    assert status_m == 200
    meta = json.loads(body_m)
    assert meta["agents_ready"] is True
    assert meta["agents_verified"] is True


def test_meta_agents_ready_false_when_none_installed(monkeypatch):
    monkeypatch.setattr(runner, "engine_status", lambda: {"antigravity": None, "claude": None, "gemini": None})
    status, body = _call("GET", "/api/meta", AUTH)
    assert status == 200
    meta = json.loads(body)
    assert meta["agents_ready"] is False
    assert meta["agents_verified"] is False


def test_doctor_reports_configured_api_providers(monkeypatch, tmp_path):
    cfg_file = tmp_path / "localie.json"
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)

    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    assert doc["api_providers_configured"] == 0
    assert doc["configured_api_providers"] == []

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-doctor-1234")
    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    assert doc["api_providers_configured"] == 1
    assert doc["configured_api_providers"] == ["OpenAI-compatible API"]


def test_doctor_reports_localie_config_states(monkeypatch, tmp_path):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    cfg_file = tmp_path / "localie.json"
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "antigravity_cli", lambda: None)
    monkeypatch.setattr(paths, "claude_cli", lambda: "/usr/local/bin/claude")
    monkeypatch.setattr(paths, "gemini_cli", lambda: None)
    monkeypatch.setattr(
        runner,
        "engine_status",
        lambda: {"antigravity": None, "claude": "/usr/local/bin/claude", "gemini": None},
    )

    # 1. Missing config -> ok: True
    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    cfg_check = next(c for c in doc["storage"] if c["name"] == "localie_config")
    assert cfg_check["ok"] is True
    assert cfg_check["fix"] == ""
    assert cfg_check["fix_command"] is None
    assert doc["required_ok"] is True

    # 2. Valid config -> ok: True
    cfg_file.write_text(json.dumps({"projects_dir": str(projects_dir)}), encoding="utf-8")
    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    cfg_check = next(c for c in doc["storage"] if c["name"] == "localie_config")
    assert cfg_check["ok"] is True
    assert doc["required_ok"] is True

    # 3. Corrupt config -> ok: False with repair command and required_ok: False
    cfg_file.write_bytes(b"\xff\xfe")
    status, body = _call("GET", "/api/doctor", AUTH)
    assert status == 200
    doc = json.loads(body)
    cfg_check = next(c for c in doc["storage"] if c["name"] == "localie_config")
    assert cfg_check["ok"] is False
    assert "utf-8" in cfg_check["detail"].lower()
    assert cfg_check["fix"] == "localie doctor --repair-config"
    assert cfg_check["fix_command"] == "localie doctor --repair-config"
    assert cfg_check["fix_instruction"] is None
    assert doc["required_ok"] is False
    assert doc["missing_required"] == 1


