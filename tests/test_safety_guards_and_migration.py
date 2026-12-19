"""Tests for fail-closed project deletion, decoupled storage cleanup, relative source_path, and safe move-data."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie import cli, paths as paths_mod
from localie.adapters.generic import GenericAdapter
from localie.core import build as build_mod, db, gamefiles, gamefolder, project as proj_mod
from localie.server import app as app_mod

AUTH = {"host": "127.0.0.1:8765", "x-localie-token": app_mod.API_TOKEN}


def _call(method: str, path: str, query: str = "", headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin-1"),
        "query_string": query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8765),
    }
    sent = False
    status = 500
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    asyncio.run(app_mod.app(scope, receive, send))
    return status, b"".join(chunks)


def _setup_projects_dir(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(app_mod, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _make_generic_game(tmp_path: Path) -> tuple[Path, list[dict]]:
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(
        json.dumps({"hello": "Hello, world!", "bye": "Farewell, traveler."}, indent=2),
        encoding="utf-8",
    )
    resources = [
        {
            "path": "strings.json",
            "format": "json",
            "install": "replace",
            "strings": 2,
            "options": {},
        }
    ]
    return game_dir, resources


# ---- Fail-closed DELETE /api/p/{slug} -----------------------------------------------------------

@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: FileNotFoundError("no backup of the original next to the game's file"),
        lambda: ValueError("game folder is not configured"),
        lambda: gamefiles.GameLocked("English.pak is in use — close the game first."),
    ],
)
def test_delete_project_aborts_with_409_when_restore_fails(tmp_path: Path, monkeypatch, exc_factory):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Guard Game", "Greek", "el", str(game_dir), resources, "Guard Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug
    assert (proj_dir / "project.json").is_file()

    def _boom(_p, **_kw):
        raise exc_factory()

    monkeypatch.setattr(gamefiles, "restore_original", _boom)

    status, raw = _call("DELETE", f"/api/p/{slug}", query="restore=1", headers=AUTH)
    assert status == 409
    payload = json.loads(raw)
    assert payload["code"] == "restore_failed"
    assert payload["can_force_delete"] is True
    assert (proj_dir / "project.json").is_file()
    assert proj_dir.is_dir()


def test_delete_project_force_delete_without_restore_override(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Force Delete Game", "Greek", "el", str(game_dir), resources, "Force Delete Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    monkeypatch.setattr(
        gamefiles,
        "restore_original",
        lambda _p, **_kw: (_ for _ in ()).throw(gamefiles.GameLocked("locked by game")),
    )

    # First attempt without override -> 409, intact
    status, _ = _call("DELETE", f"/api/p/{slug}", query="restore=1", headers=AUTH)
    assert status == 409
    assert (proj_dir / "project.json").is_file()

    # Explicit override -> 200, deleted
    body = json.dumps({"restore": True, "force_delete_without_restore": True}).encode("utf-8")
    status, raw = _call(
        "DELETE",
        f"/api/p/{slug}",
        query="restore=1&force_delete_without_restore=1",
        headers={**AUTH, "content-type": "application/json"},
        body=body,
    )
    assert status == 200
    assert json.loads(raw) == {"ok": True, "deleted": slug, "restored": None}
    assert not proj_dir.exists()


# ---- Decoupled storage cleanup overrides --------------------------------------------------------

def test_storage_clean_uses_overrides_without_saving_settings(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Clean Override", "Greek", "el", str(game_dir), resources, "Clean Override", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    # Create 4 fake build folders while project setting keep_builds defaults to 3
    for i in range(4):
        d = proj_dir / "build" / f"2026010{i}-000000"
        d.mkdir(parents=True)
        (d / "dummy.txt").write_text("data", encoding="utf-8")

    # Request clean with keep_builds=1 override; should NOT modify project.json
    body = json.dumps({"keep_work_days": 30, "keep_history": 3, "keep_builds": 1}).encode("utf-8")
    status, raw = _call(
        "POST",
        f"/api/p/{slug}/storage/clean",
        headers={**AUTH, "content-type": "application/json"},
        body=body,
    )
    assert status == 200
    job_id = json.loads(raw)["job"]

    # Wait for background job to finish
    for _ in range(100):
        st, jraw = _call("GET", f"/api/jobs/{job_id}", headers=AUTH)
        assert st == 200
        j = json.loads(jraw)
        if j["status"] in ("done", "error"):
            break
        time.sleep(0.05)
    assert j["status"] == "done"
    assert j["result"]["builds"]["removed"] == 3

    # Verify stored settings in project.json were NOT mutated
    cfg = json.loads((proj_dir / "project.json").read_text(encoding="utf-8"))
    assert cfg["settings"]["keep_builds"] == 3


# ---- Project-relative source_path & GenericAdapter backward compatibility -----------------------

def test_generic_project_stores_relative_source_path_and_builds(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Relative Path Game", "Greek", "el", str(game_dir), resources, "Relative Path Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    cfg = json.loads((proj_dir / "project.json").read_text(encoding="utf-8"))
    assert cfg["source_path"] == "source/manifest.json"
    assert not Path(cfg["source_path"]).is_absolute()

    p = proj_mod.Project(proj_dir)
    try:
        assert len(p.adapter.manifest["resources"]) == 1
        assert p.resolve_source_path() == proj_dir / "source" / "manifest.json"
        # Re-importing preserves relative source_path
        p.import_source()
        assert p.config["source_path"] == "source/manifest.json"
        # Standalone build resolves relative source_path cleanly
        rep = build_mod.build(p, fallback="source")
        assert rep["verified"] is True
    finally:
        p.close()


def test_generic_adapter_backward_compat_absolute_source_path(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Legacy Abs Game", "Greek", "el", str(game_dir), resources, "Legacy Abs Game", {"id": "custom", "name": "Custom"}
    )
    proj_dir = projects_dir / created["slug"]
    cfg_path = proj_dir / "project.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["source_path"] = str((proj_dir / "source" / "manifest.json").resolve())
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    adapter = GenericAdapter(cfg, proj_dir)
    assert len(adapter.manifest["resources"]) == 1


# ---- Safe cmd_move_data -------------------------------------------------------------------------

def test_move_data_rejects_nested_paths_without_deleting(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Nested Test", "Greek", "el", str(game_dir), resources, "Nested Test", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug

    # Target inside source
    with pytest.raises(ValueError, match="nested"):
        cli.cmd_move_data(SimpleNamespace(folder=str(projects_dir / "nested-target")))
    assert (proj_dir / "project.json").is_file()

    # Source inside target (parent directory)
    with pytest.raises(ValueError, match="nested"):
        cli.cmd_move_data(SimpleNamespace(folder=str(tmp_path)))
    assert (proj_dir / "project.json").is_file()


def test_move_data_aborts_when_sqlite_wal_is_busy(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Locked DB Game", "Greek", "el", str(game_dir), resources, "Locked DB Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    proj_dir = projects_dir / slug
    db_file = proj_dir / "localie.db"
    db.close_pool(db_file)

    # Hold an active read transaction while a write occurs on another connection so WAL checkpoint reports busy != 0
    reader = sqlite3.connect(db_file)
    writer = sqlite3.connect(db_file)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM units").fetchone()
        writer.execute("UPDATE meta SET value = 'busy' WHERE key = '__wal_test__'")
        writer.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('__wal_test__', '1')")
        writer.commit()

        target = tmp_path / "moved-projects"
        with pytest.raises(RuntimeError, match="busy"):
            cli.cmd_move_data(SimpleNamespace(folder=str(target)))

        # Nothing deleted, nothing left in target
        assert (proj_dir / "project.json").is_file()
        assert not (target / slug).exists()
    finally:
        reader.rollback()
        reader.close()
        writer.close()


def test_move_data_rewrites_legacy_source_path_and_preserves_generic_project(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    game_dir, resources = _make_generic_game(tmp_path)
    created = gamefolder.create_project(
        "Legacy Move Game", "Greek", "el", str(game_dir), resources, "Legacy Move Game", {"id": "custom", "name": "Custom"}
    )
    slug = created["slug"]
    orig_dir = projects_dir / slug

    # Simulate legacy project.json with absolute source_path pointing into orig_dir
    cfg_path = orig_dir / "project.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["source_path"] = str((orig_dir / "source" / "manifest.json").resolve())
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    saved_cfg: dict = {}
    monkeypatch.setattr(paths_mod, "save_config", lambda **kw: saved_cfg.update(kw))

    new_projects_dir = tmp_path / "new-disk-projects"
    cli.cmd_move_data(SimpleNamespace(folder=str(new_projects_dir)))

    assert saved_cfg.get("projects_dir") == str(new_projects_dir.resolve())
    assert not orig_dir.exists()
    moved_dir = new_projects_dir / slug
    assert (moved_dir / "project.json").is_file()

    moved_cfg = json.loads((moved_dir / "project.json").read_text(encoding="utf-8"))
    assert moved_cfg["source_path"] == "source/manifest.json"

    # Opening the moved generic project must load all resources (not empty list)
    p = proj_mod.Project(moved_dir)
    try:
        assert len(p.adapter.manifest["resources"]) == 1
        assert p.adapter.manifest["resources"][0]["path"] == "strings.json"
        entries = p.adapter.extract(p.resolve_source_path())
        assert len(entries) == 2
    finally:
        p.close()
