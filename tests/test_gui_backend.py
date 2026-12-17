"""Tests for GUI backend endpoints: default model, live models, project delete/restore, and SSE events."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from localie.core import gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner


def _call(method: str, path: str, query: str = "", headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": (path + (f"?{query}" if query else "")).encode(),
        "query_string": query.encode(),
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
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def _make_generic_project(tmp_path: Path, monkeypatch, name: str = "Test Game", model: str = "gemini-3.8-flash-low"):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    loc_file = game_dir / "strings.json"
    loc_file.write_text('{"hello": "Hello world"}', encoding="utf-8")

    resources = [{
        "path": "strings.json",
        "format": "json",
        "language": "en",
        "install": "replace",
        "strings": 1,
    }]
    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=resources,
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        p.update_settings({"antigravity_model": model})
    return slug, projects_dir / slug, game_dir, loc_file


def test_default_antigravity_model():
    assert proj_mod.DEFAULT_SETTINGS["antigravity_model"] == "gemini-4-hydrogen-low"
    assert "gemini-3.8-flash-low" in proj_mod.LEGACY_ANTIGRAVITY_MODELS
    assert "gemini-hydrogen-low" in proj_mod.LEGACY_ANTIGRAVITY_MODELS


def test_antigravity_models_parsing_and_cache(monkeypatch):
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
                "claude-sonnet-5-5-low\tClaude Sonnet 5.5 (Low)\n"
                "\n"
                "invalid line without tab\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    models = runner.antigravity_models()
    assert models == [
        {"id": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
        {"id": "claude-sonnet-5-5-low", "name": "Claude Sonnet 5.5 (Low)"},
    ]
    assert len(calls) == 1

    # Cached on second call without force=True
    assert runner.antigravity_models() == models
    assert len(calls) == 1

    # Refreshed when force=True
    assert runner.antigravity_models(force=True) == models
    assert len(calls) == 2

    # Missing CLI returns []
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    assert runner.antigravity_models(force=True) == []


def test_projects_detail_and_migrate_model(tmp_path: Path, monkeypatch):
    slug, folder, game_dir, _ = _make_generic_project(tmp_path, monkeypatch, model="gemini-3.8-flash-low")
    try:
        status, body = _call("GET", "/api/projects", headers=AUTH)
        assert status == 200
        items = json.loads(body)
        assert len(items) == 1
        item = items[0]
        assert item["slug"] == slug
        assert item["total"] == 1
        assert "by_status" in item
        assert item["game_dir"] == str(game_dir)
        assert item["antigravity_model"] == "gemini-3.8-flash-low"
        assert item["runner"]["running"] is False

        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert status == 200
        detail = json.loads(body)
        assert detail["legacy_model"] == "gemini-3.8-flash-low"
        assert detail["default_models"]["antigravity"] == "gemini-4-hydrogen-low"
        assert detail["pipeline"]["context_ready"] is True
        assert detail["pipeline"]["exported"] is False

        # Migrate model
        status, body = _call(
            "POST",
            f"/api/p/{slug}/migrate-model",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({}).encode("utf-8"),
        )
        assert status == 200
        updated = json.loads(body)
        assert updated["antigravity_model"] == "gemini-4-hydrogen-low"

        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert status == 200
        assert json.loads(body)["legacy_model"] is None
    finally:
        runner.drop(slug)


def test_delete_project_plain_and_restore(tmp_path: Path, monkeypatch):
    # Plain delete
    slug1, folder1, _, _ = _make_generic_project(tmp_path / "p1", monkeypatch, name="Plain Del")
    status, body = _call("DELETE", f"/api/p/{slug1}", headers=AUTH)
    assert status == 200
    data = json.loads(body)
    assert data == {"ok": True, "deleted": slug1, "restored": None}
    assert not folder1.exists()

    # Delete with restore=True restores .localie-original
    slug2, folder2, _, loc_file = _make_generic_project(tmp_path / "p2", monkeypatch, name="Restore Del")
    backup = loc_file.with_name(loc_file.name + ".localie-original")
    backup.write_text('{"hello": "Original English"}', encoding="utf-8")
    loc_file.write_text('{"hello": "Translated Greek"}', encoding="utf-8")

    status, body = _call("DELETE", f"/api/p/{slug2}", query="restore=true", headers=AUTH)
    assert status == 200
    data = json.loads(body)
    assert data["ok"] is True
    assert data["deleted"] == slug2
    assert data["restored"] is not None
    assert not folder2.exists()
    assert loc_file.read_text(encoding="utf-8") == '{"hello": "Original English"}'


def test_sse_events_stream(tmp_path: Path, monkeypatch):
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, name="SSE Game")
    try:
        status, body = _call("GET", "/api/events", query=f"slug={slug}&limit=1", headers=AUTH)
        assert status == 200
        text = body.decode("utf-8")
        assert "event: state\n" in text
        data_line = next(line for line in text.splitlines() if line.startswith("data: "))
        payload = json.loads(data_line[6:])
        assert payload["slug"] == slug
        assert "runner" in payload
        assert "stats" in payload
        assert "active_runners" in payload
    finally:
        runner.drop(slug)


def test_adapter_capabilities_and_langs_rtl():
    from localie.adapters import bg3, generic
    from localie.core import langs

    assert bg3.capabilities["gendered_variants"] is True
    assert bg3.capabilities["tooltip_terms"] is True
    assert bg3.capabilities["stage_notes"] is True
    assert "lstag" in bg3.capabilities["placeholder_syntax"]

    assert generic.capabilities["gendered_variants"] is False
    assert generic.capabilities["tooltip_terms"] is False
    assert generic.capabilities["stage_notes"] is False
    assert generic.GenericAdapter.capabilities == generic.capabilities
    for syn in ("braces", "printf", "color"):
        assert syn in generic.capabilities["placeholder_syntax"]

    assert langs.get("ar").rtl is True
    assert langs.get("he").rtl is True
    assert langs.get("ar-EG").rtl is True
    assert langs.get("he-IL").rtl is True
    assert langs.get("el").rtl is False
    assert langs.get("es").rtl is False


def test_project_info_exposes_capabilities_and_rtl(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text('{"hp": "Health: {0}/{1}"}', encoding="utf-8")

    # Generic Arabic project (RTL)
    res_ar = gamefolder.create_project(
        name="Arabic Game",
        target_lang="Arabic",
        target_code="ar",
        game_dir=str(game_dir),
        resources=[{"path": "strings.json", "format": "json", "language": "en", "install": "replace", "strings": 1}],
        title="Arabic Game",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug_ar = res_ar["slug"]

    # BG3 Greek project (LTR + BG3 capabilities)
    xml_src = tmp_path / "english.xml"
    xml_src.write_text('<?xml version="1.0"?><contentList><content contentuid="h1" version="1">Hello</content></contentList>', encoding="utf-8")
    p_bg3 = proj_mod.Project.create("BG3 Greek", "bg3", "Greek", "el", source_path=str(xml_src))
    slug_bg3 = p_bg3.slug
    p_bg3.close()

    try:
        status, body = _call("GET", f"/api/p/{slug_ar}", headers=AUTH)
        assert status == 200
        info_ar = json.loads(body)
        assert info_ar["target_rtl"] is True
        assert info_ar["capabilities"]["gendered_variants"] is False
        assert info_ar["capabilities"]["stage_notes"] is False
        assert "braces" in info_ar["capabilities"]["placeholder_syntax"]
        assert "printf" in info_ar["capabilities"]["placeholder_syntax"]

        status, body = _call("GET", f"/api/p/{slug_bg3}", headers=AUTH)
        assert status == 200
        info_bg3 = json.loads(body)
        assert info_bg3["target_rtl"] is False
        assert info_bg3["capabilities"]["gendered_variants"] is True
        assert info_bg3["capabilities"]["stage_notes"] is True
        assert "lstag" in info_bg3["capabilities"]["placeholder_syntax"]
    finally:
        runner.drop(slug_ar)
        runner.drop(slug_bg3)

