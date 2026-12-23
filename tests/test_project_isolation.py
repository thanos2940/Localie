"""Tests for isolating failing projects during startup, enumeration, API listing, and deletion."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path

from localie.core import db, gamefolder, project as proj_mod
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
    disconnected = asyncio.Event()

    async def receive():
        nonlocal done
        if done:
            await disconnected.wait()
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            disconnected.set()

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def _setup_projects_dir(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _make_healthy_project(tmp_path: Path, projects_dir: Path, name: str = "Healthy Game") -> tuple[str, Path]:
    game_dir = tmp_path / f"game-{proj_mod.slugify(name)}"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text('{"hello": "Hello world", "bye": "Goodbye"}', encoding="utf-8")
    res = gamefolder.create_project(
        name=name,
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": 2,
        }],
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    return res["slug"], projects_dir / res["slug"]


def _make_truncated_db_project(projects_dir: Path, slug: str = "corrupt-db") -> Path:
    folder = projects_dir / slug
    folder.mkdir(parents=True, exist_ok=True)
    cfg = {
        "name": "Corrupt DB Game",
        "game": "bg3",
        "source_lang": "English",
        "target_lang": "Greek",
        "target_code": "el",
        "settings": dict(proj_mod.DEFAULT_SETTINGS),
    }
    (folder / "project.json").write_text(json.dumps(cfg), encoding="utf-8")
    (folder / "localie.db").write_bytes(b"not a valid sqlite database header")
    return folder


def _make_future_schema_project(projects_dir: Path, slug: str = "future-schema") -> Path:
    folder = projects_dir / slug
    folder.mkdir(parents=True, exist_ok=True)
    cfg = {
        "name": "Future Schema Game",
        "game": "bg3",
        "source_lang": "English",
        "target_lang": "Greek",
        "target_code": "el",
        "settings": dict(proj_mod.DEFAULT_SETTINGS),
    }
    (folder / "project.json").write_text(json.dumps(cfg), encoding="utf-8")
    conn = db.connect(folder / "localie.db")
    try:
        db.init(conn)
        db.set_meta(conn, "schema_version", db.SCHEMA_VERSION + 5)
    finally:
        conn.close()
    return folder


def _make_bad_json_project(projects_dir: Path, slug: str = "bad-json") -> Path:
    folder = projects_dir / slug
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "project.json").write_text("{broken json", encoding="utf-8")
    return folder


def _make_bad_adapter_project(projects_dir: Path, slug: str = "bad-adapter") -> Path:
    folder = projects_dir / slug
    folder.mkdir(parents=True, exist_ok=True)
    cfg = {
        "name": "Bad Adapter Game",
        "game": "nonexistent_adapter_xyz",
        "source_lang": "English",
        "target_lang": "Greek",
        "target_code": "el",
    }
    (folder / "project.json").write_text(json.dumps(cfg), encoding="utf-8")
    return folder


def test_autostart_and_lifespan_survive_broken_projects(tmp_path: Path, monkeypatch, caplog):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    healthy_slug, _ = _make_healthy_project(tmp_path, projects_dir)
    _make_truncated_db_project(projects_dir, "broken-trunc")
    _make_future_schema_project(projects_dir, "broken-future")
    _make_bad_json_project(projects_dir, "broken-json")

    try:
        with caplog.at_level(logging.WARNING, logger="localie.server.runner"):
            resumed = runner.autostart()
        assert resumed == []
        logged = "\n".join(r.message for r in caplog.records)
        assert "broken-trunc" in logged
        assert "broken-future" in logged

        async def run_lifespan():
            async with server.lifespan(server.app):
                pass

        asyncio.run(run_lifespan())
    finally:
        runner.drop(healthy_slug)


def test_project_all_safe_isolates_invalid_config_and_adapter(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    healthy_slug, _ = _make_healthy_project(tmp_path, projects_dir)
    _make_bad_json_project(projects_dir, "bad-json")
    _make_bad_adapter_project(projects_dir, "bad-adapter")

    items = proj_mod.Project.all_safe()
    projects = [x for x in items if isinstance(x, proj_mod.Project)]
    errors = {x.slug: x for x in items if isinstance(x, proj_mod.ProjectLoadError)}

    assert [p.slug for p in projects] == [healthy_slug]
    assert set(errors.keys()) == {"bad-json", "bad-adapter"}
    assert errors["bad-json"].error_type == "config_invalid"
    assert "bad-json" in errors["bad-json"].error
    assert errors["bad-adapter"].error_type == "adapter_error"
    assert "bad-adapter" in errors["bad-adapter"].error

    for p in projects:
        p.close()


def test_list_projects_returns_healthy_and_typed_errors(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    healthy_slug, _ = _make_healthy_project(tmp_path, projects_dir)
    _make_truncated_db_project(projects_dir, "corrupt-db")
    _make_future_schema_project(projects_dir, "future-schema")
    _make_bad_json_project(projects_dir, "bad-json")

    try:
        status, body = _call("GET", "/api/projects", headers=AUTH)
        assert status == 200
        items = {item["slug"]: item for item in json.loads(body)}

        assert set(items.keys()) == {healthy_slug, "corrupt-db", "future-schema", "bad-json"}

        healthy = items[healthy_slug]
        assert healthy.get("status") != "error"
        assert healthy["total"] == 2
        assert "runner" in healthy
        assert "by_status" in healthy

        corrupt = items["corrupt-db"]
        assert corrupt["status"] == "error"
        assert corrupt["error_type"] == "database_corrupt"
        assert "corrupt-db" in corrupt["error"]
        assert corrupt["error_hint"]

        future = items["future-schema"]
        assert future["status"] == "error"
        assert future["error_type"] == "schema_version"
        assert "future-schema" in future["error"]
        assert "update" in future["error_hint"].lower()

        bad_json = items["bad-json"]
        assert bad_json["status"] == "error"
        assert bad_json["error_type"] == "config_invalid"
        assert "bad-json" in bad_json["error"]

        # Healthy project detail endpoint continues working normally
        status, body = _call("GET", f"/api/p/{healthy_slug}", headers=AUTH)
        assert status == 200
        assert json.loads(body)["slug"] == healthy_slug
    finally:
        runner.drop(healthy_slug)


def test_classify_locked_database_error(tmp_path: Path):
    folder = tmp_path / "locked-proj"
    folder.mkdir()
    err = proj_mod.classify_project_error(folder, sqlite3.OperationalError("database is locked"))
    assert err.error_type == "database_locked"
    assert "locked-proj" in err.error
    assert "locked" in err.error.lower()


def test_delete_broken_projects_and_reject_invalid_slugs(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    bad_json = _make_bad_json_project(projects_dir, "bad-json")
    future = _make_future_schema_project(projects_dir, "future-schema")
    orphan = projects_dir / "orphan-db"
    orphan.mkdir()
    (orphan / "localie.db").write_bytes(b"corrupt")

    # Delete project with malformed project.json
    status, body = _call("DELETE", "/api/p/bad-json", headers=AUTH)
    assert status == 200
    assert json.loads(body) == {"ok": True, "deleted": "bad-json", "restored": None}
    assert not bad_json.exists()

    # Delete project with future schema_version:
    # restore=1 fails closed with 409 restore_failed until force_delete_without_restore=1 is passed
    status, body = _call("DELETE", "/api/p/future-schema", query="restore=1", headers=AUTH)
    assert status == 409
    payload = json.loads(body)
    assert payload["code"] == "restore_failed"
    assert payload["can_force_delete"] is True
    assert future.exists()

    status, body = _call(
        "DELETE",
        "/api/p/future-schema",
        query="restore=1&force_delete_without_restore=1",
        headers=AUTH,
    )
    assert status == 200
    assert json.loads(body) == {"ok": True, "deleted": "future-schema", "restored": None}
    assert not future.exists()

    # Delete broken folder without project.json
    status, body = _call("DELETE", "/api/p/orphan-db", headers=AUTH)
    assert status == 200
    assert json.loads(body) == {"ok": True, "deleted": "orphan-db", "restored": None}
    assert not orphan.exists()

    # Missing folder returns 404
    status, _ = _call("DELETE", "/api/p/does-not-exist", headers=AUTH)
    assert status == 404
