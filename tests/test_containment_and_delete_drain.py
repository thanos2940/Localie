"""Tests for shared project/build containment guards and coordinated job drain before delete."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import HTTPException

from localie.core import build as builder
from localie.core import db, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import jobs, runner

from .fixtures import make_english_pak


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
JSON_AUTH = {**AUTH, "Content-Type": "application/json"}


def _setup_projects_dir(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _make_generic_project(tmp_path: Path, projects_dir: Path, name: str = "Drain Game") -> tuple[str, Path, Path]:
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
    return res["slug"], projects_dir / res["slug"], game_dir


def _make_bg3_project(tmp_path: Path, projects_dir: Path, name: str = "BG3 Install") -> tuple[proj_mod.Project, Path]:
    pak = make_english_pak(tmp_path / "English.pak", [("u1", "Hello world")])
    p = proj_mod.Project.create(name, "bg3", "Greek", "el", source_path=str(pak))
    p.close()
    game_dir = tmp_path / "bg3_game"
    target_dir = game_dir / "Data" / "Localization"
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "English.pak").write_bytes(b"original-game-pak")
    return p, game_dir


def _try_symlink(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
        return True
    except (OSError, NotImplementedError):
        return False


# ---- 1. Slug containment guards (proj, API routes, /api/events) --------------------------------

def test_resolve_project_dir_and_proj_reject_traversal_and_symlinks(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    outside = tmp_path / "outside-proj"
    outside.mkdir()
    (outside / "project.json").write_text('{"name":"Outside"}', encoding="utf-8")

    bad_slugs = [
        "",
        ".",
        "..",
        "../outside-proj",
        "sub/dir",
        "sub\\dir",
        "bad\x00slug",
        "C:\\outside-proj",
        "C:outside-proj",
        "c:",
    ]
    for slug in bad_slugs:
        with pytest.raises(HTTPException) as exc:
            server.resolve_project_dir(slug)
        assert exc.value.status_code == 400, f"expected 400 for {slug!r}"

        with pytest.raises(HTTPException) as exc2:
            server.proj(slug)
        assert exc2.value.status_code == 400, f"expected 400 for {slug!r}"

    # Symlink inside PROJECTS_DIR pointing outside PROJECTS_DIR must be rejected
    sym = projects_dir / "escape-link"
    if _try_symlink(sym, outside):
        with pytest.raises(HTTPException) as exc:
            server.resolve_project_dir("escape-link")
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc2:
            server.proj("escape-link")
        assert exc2.value.status_code == 400

    # Valid non-existent slug resolves inside PROJECTS_DIR and proj() raises 404
    assert server.resolve_project_dir("valid-missing").parent == projects_dir.resolve()
    with pytest.raises(HTTPException) as exc3:
        server.proj("valid-missing")
    assert exc3.value.status_code == 404


def test_api_routes_and_events_reject_traversal_slugs(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    outside = tmp_path / "outside-proj"
    outside.mkdir()
    (outside / "project.json").write_text('{"name":"Outside"}', encoding="utf-8")

    sym = projects_dir / "escape-link"
    has_symlink = _try_symlink(sym, outside)

    traversal_slugs = [
        "..",
        "../outside-proj",
        "a\\b",
        "bad\x00slug",
        "C:outside-proj",
        "C:\\outside-proj",
    ]
    if has_symlink:
        traversal_slugs.append("escape-link")

    runners_before = set(runner._RUNNERS.keys())

    for slug in traversal_slugs:
        # GET /api/events?slug=...
        status, _ = _call("GET", "/api/events", query=f"slug={quote(slug, safe='')}&limit=1", headers=AUTH)
        assert status in (400, 404), f"/api/events allowed {slug!r} with {status}"

        # GET /api/p/{slug} and DELETE /api/p/{slug}
        encoded = quote(slug, safe="")
        status_get, _ = _call("GET", f"/api/p/{encoded}", headers=AUTH)
        assert status_get in (400, 404), f"GET /api/p/{slug!r} returned {status_get}"

        status_del, _ = _call("DELETE", f"/api/p/{encoded}", headers=AUTH)
        assert status_del in (400, 404), f"DELETE /api/p/{slug!r} returned {status_del}"

        # Async job route /api/p/{slug}/qa
        status_qa, _ = _call("POST", f"/api/p/{encoded}/qa", headers=AUTH)
        assert status_qa in (400, 404), f"POST /api/p/{slug!r}/qa returned {status_qa}"

    # External directory untouched and no runner created for invalid slugs
    assert (outside / "project.json").is_file()
    assert set(runner._RUNNERS.keys()) == runners_before

    # Empty slug on /api/events remains valid
    status_ok, body_ok = _call("GET", "/api/events", query="limit=1", headers=AUTH)
    assert status_ok == 200
    assert b"active_runners" in body_ok


# ---- 2. Build installation containment & build_name support -----------------------------------

def test_install_enforces_build_dir_containment_and_supports_build_name(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    p, game_dir = _make_bg3_project(tmp_path, projects_dir)
    slug = p.slug

    # Create a valid build artifact inside project/build/<stamp>/English.pak
    build_stamp = "20260101-120000"
    build_dir = p.path("build", build_stamp)
    build_dir.mkdir(parents=True, exist_ok=True)
    valid_artifact = build_dir / "English.pak"
    valid_artifact.write_bytes(b"translated-pak-v1")

    # Create an outside file and a symlink inside build/ pointing to it
    outside_secret = tmp_path / "secret.pak"
    outside_secret.write_bytes(b"SECRET_DATA")
    symlink_artifact = build_dir / "escape.pak"
    has_symlink = _try_symlink(symlink_artifact, outside_secret)

    dest = game_dir / "Data" / "Localization" / "English.pak"

    # Direct builder.install() rejects paths outside project.path("build")
    with pytest.raises(ValueError):
        builder.install(p, str(outside_secret), str(game_dir))
    with pytest.raises(ValueError):
        builder.install(p, str(p.path("build") / ".." / "project.json"), str(game_dir))
    with pytest.raises(ValueError):
        builder.install(p, str(p.path("build")), str(game_dir))
    with pytest.raises(ValueError):
        builder.install(p, str(build_dir), str(game_dir))
    if has_symlink:
        with pytest.raises(ValueError):
            builder.install(p, str(symlink_artifact), str(game_dir))

    # HTTP POST /api/p/{slug}/install returns 400 without modifying game files
    bad_payloads = [
        {"path": str(outside_secret), "game_dir": str(game_dir)},
        {"path": str(p.path("build") / ".." / "project.json"), "game_dir": str(game_dir)},
        {"build_name": "../outside", "game_dir": str(game_dir)},
    ]
    if has_symlink:
        bad_payloads.append({"path": str(symlink_artifact), "game_dir": str(game_dir)})

    for payload in bad_payloads:
        status, _ = _call(
            "POST",
            f"/api/p/{slug}/install",
            headers=JSON_AUTH,
            body=json.dumps(payload).encode("utf-8"),
        )
        assert status == 400, f"expected 400 for {payload}"
        assert dest.read_bytes() == b"original-game-pak"
        assert not dest.with_name(dest.name + ".localie-original").exists()

    # Valid path inside project/build succeeds and creates .localie-original backup
    status, body = _call(
        "POST",
        f"/api/p/{slug}/install",
        headers=JSON_AUTH,
        body=json.dumps({"path": str(valid_artifact), "game_dir": str(game_dir)}).encode("utf-8"),
    )
    assert status == 200, body
    data = json.loads(body)
    assert data["backup_created"] is True
    assert dest.read_bytes() == b"translated-pak-v1"
    backup = dest.with_name(dest.name + ".localie-original")
    assert backup.is_file() and backup.read_bytes() == b"original-game-pak"

    # Valid build_name also succeeds and preserves the original backup
    valid_artifact.write_bytes(b"translated-pak-v2")
    status2, body2 = _call(
        "POST",
        f"/api/p/{slug}/install",
        headers=JSON_AUTH,
        body=json.dumps({"build_name": build_stamp, "game_dir": str(game_dir)}).encode("utf-8"),
    )
    assert status2 == 200, body2
    data2 = json.loads(body2)
    assert data2["backup_created"] is False
    assert dest.read_bytes() == b"translated-pak-v2"
    assert backup.read_bytes() == b"original-game-pak"


def test_generic_adapter_install_still_works(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    slug, _, game_dir = _make_generic_project(tmp_path, projects_dir, name="Generic Install")
    try:
        with server.opened(slug) as p:
            with db.Tx(p.conn):
                p.conn.execute("UPDATE units SET target='Γεια σου κόσμε', status='translated' WHERE source='Hello world'")

        status, body = _call(
            "POST",
            f"/api/p/{slug}/install",
            headers=JSON_AUTH,
            body=json.dumps({"game_dir": str(game_dir)}).encode("utf-8"),
        )
        assert status == 200, body
        assert "Γεια σου κόσμε" in (game_dir / "strings.json").read_text(encoding="utf-8")
    finally:
        runner.drop(slug)
        db.close_all_pools()


# ---- 3. Coordinated job drain & safe delete ---------------------------------------------------

def test_delete_cancels_and_joins_cancellable_and_coalesced_jobs(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    slug, folder, _ = _make_generic_project(tmp_path, projects_dir, name="Cancel Drain")

    qa_started = threading.Event()
    qa_release = threading.Event()
    qa_after_progress = []

    def qa_work(progress):
        with server.opened(slug) as p:
            p.conn.execute("SELECT count(*) FROM units").fetchone()
            qa_started.set()
            qa_release.wait(5)
            progress("after release")
            qa_after_progress.append("ran")
        return {"ok": True}

    coal_started = threading.Event()
    coal_release = threading.Event()
    coal_batches: list[list[str]] = []

    def coal_work(batch, progress):
        coal_batches.append(list(batch))
        coal_started.set()
        coal_release.wait(5)
        progress("batch done")
        return {"count": len(batch)}

    qa_job_id = jobs.start("qa", qa_work, project=slug)
    coal_job_id = jobs.coalesce(f"glossary_propagate:{slug}", "glossary-propagate", ["t1"], coal_work, project=slug)
    assert qa_started.wait(3)
    assert coal_started.wait(3)
    # Queue a second pending batch that should be cleared on delete
    jobs.coalesce(f"glossary_propagate:{slug}", "glossary-propagate", ["t2", "t3"], coal_work, project=slug)

    # Release gates shortly after delete starts so cancel_and_wait sets _stop first
    def _release_soon():
        time.sleep(0.05)
        qa_release.set()
        coal_release.set()

    releaser = threading.Thread(target=_release_soon, daemon=True)
    releaser.start()

    status, body = _call("DELETE", f"/api/p/{slug}", headers=AUTH)
    releaser.join(timeout=2)

    assert status == 200, body
    assert json.loads(body) == {"ok": True, "deleted": slug, "restored": None}
    assert not folder.exists()
    assert jobs.get(qa_job_id)["status"] == "cancelled"
    assert qa_after_progress == []
    assert jobs.get(coal_job_id)["status"] == "cancelled"
    # Second pending batch (t2, t3) must never have executed
    assert coal_batches == [["t1"]]
    assert str((folder / "localie.db").resolve()) not in db._POOLS
    assert slug not in server._DELETING_SLUGS


def test_delete_waits_for_non_cancellable_job_and_returns_409_on_timeout(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    slug, folder, _ = _make_generic_project(tmp_path, projects_dir, name="Busy Import")
    monkeypatch.setattr(server, "DELETE_JOB_TIMEOUT", 0.15)

    started = threading.Event()
    release = threading.Event()

    def import_work(progress):
        started.set()
        release.wait(5)
        progress("still running")  # non-cancellable job must not be interrupted
        return {"ok": True}

    job_id = jobs.start("import", import_work, project=slug)
    assert started.wait(3)

    try:
        # Delete times out waiting for non-cancellable import -> HTTP 409, project.json intact
        status, body = _call("DELETE", f"/api/p/{slug}", headers=AUTH)
        assert status == 409
        assert json.loads(body)["code"] == "jobs_running"
        assert (folder / "project.json").is_file()
        assert slug not in server._DELETING_SLUGS

        # Project remains visible and accessible
        list_status, list_body = _call("GET", "/api/projects", headers=AUTH)
        assert list_status == 200
        assert any(item["slug"] == slug for item in json.loads(list_body))

        # Let the import job finish, then retry deletion -> succeeds cleanly
        release.set()
        end = time.time() + 5
        while time.time() < end and jobs.get(job_id)["status"] == "running":
            time.sleep(0.01)
        assert jobs.get(job_id)["status"] == "done"

        status2, body2 = _call("DELETE", f"/api/p/{slug}", headers=AUTH)
        assert status2 == 200, body2
        assert json.loads(body2) == {"ok": True, "deleted": slug, "restored": None}
        assert not folder.exists()
    finally:
        release.set()
        db.close_all_pools()


def test_delete_permission_error_returns_409_and_preserves_project_json(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    slug, folder, _ = _make_generic_project(tmp_path, projects_dir, name="Locked Folder")

    real_rmtree = shutil.rmtree

    def failing_rmtree(path, *args, **kwargs):
        # Simulate Windows partial rmtree that removed project.json before hitting PermissionError on localie.db
        cfg = Path(path) / "project.json"
        if cfg.exists():
            cfg.unlink()
        raise PermissionError("localie.db is locked by another process")

    monkeypatch.setattr(proj_mod.shutil, "rmtree", failing_rmtree)
    monkeypatch.setattr(proj_mod.time, "sleep", lambda _: None)

    status, body = _call("DELETE", f"/api/p/{slug}", headers=AUTH)
    assert status == 409
    assert json.loads(body)["code"] == "file_in_use"
    assert (folder / "project.json").is_file()
    assert slug not in server._DELETING_SLUGS

    # Project remains listed and retryable once the lock clears
    list_status, list_body = _call("GET", "/api/projects", headers=AUTH)
    assert list_status == 200
    assert any(item["slug"] == slug for item in json.loads(list_body))

    monkeypatch.setattr(proj_mod.shutil, "rmtree", real_rmtree)
    status2, body2 = _call("DELETE", f"/api/p/{slug}", headers=AUTH)
    assert status2 == 200, body2
    assert json.loads(body2) == {"ok": True, "deleted": slug, "restored": None}
    assert not folder.exists()


def test_deleting_slugs_gates_concurrent_readers(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    slug, folder, _ = _make_generic_project(tmp_path, projects_dir, name="Gated Read")
    runner.drop(slug)
    db.close_all_pools()

    with server._DELETING_LOCK:
        server._DELETING_SLUGS.add(slug)
    try:
        # proj() rejects with 404 while project.json is still on disk
        assert (folder / "project.json").is_file()
        with pytest.raises(HTTPException) as exc:
            server.proj(slug)
        assert exc.value.status_code == 404

        # GET /api/projects omits the deleting project without opening its DB
        status_list, body_list = _call("GET", "/api/projects", headers=AUTH)
        assert status_list == 200
        assert all(item["slug"] != slug for item in json.loads(body_list))

        # GET /api/events?slug=... omits project data and does not create a runner or open localie.db
        status_ev, body_ev = _call("GET", "/api/events", query=f"slug={slug}&limit=1", headers=AUTH)
        assert status_ev == 200
        data_line = next(line for line in body_ev.decode("utf-8").splitlines() if line.startswith("data: "))
        payload = json.loads(data_line[6:])
        assert "slug" not in payload
        assert slug not in runner._RUNNERS
        assert str((folder / "localie.db").resolve()) not in db._POOLS
    finally:
        with server._DELETING_LOCK:
            server._DELETING_SLUGS.discard(slug)

    # Once removed from _DELETING_SLUGS, the project is accessible again
    status_get, body_get = _call("GET", f"/api/p/{slug}", headers=AUTH)
    assert status_get == 200
    assert json.loads(body_get)["slug"] == slug
    runner.drop(slug)
    db.close_all_pools()


def test_delete_concurrent_returns_409_delete_in_progress(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    slug, folder, _ = _make_generic_project(tmp_path, projects_dir, name="Concurrent Delete")
    runner.drop(slug)
    db.close_all_pools()

    with server._DELETING_LOCK:
        server._DELETING_SLUGS.add(slug)
    try:
        # Both restore=0 and restore=1 must report delete_in_progress (never restore_failed)
        for query in ("", "restore=1"):
            status, body = _call("DELETE", f"/api/p/{slug}", query=query, headers=AUTH)
            assert status == 409
            payload = json.loads(body)
            assert payload["code"] == "delete_in_progress"
            assert "can_force_delete" not in payload
            assert slug in server._DELETING_SLUGS
            assert (folder / "project.json").is_file()
    finally:
        with server._DELETING_LOCK:
            server._DELETING_SLUGS.discard(slug)
        db.close_all_pools()


def test_delete_cancels_and_joins_active_rescan_job_before_deleting(tmp_path: Path, monkeypatch):
    projects_dir = _setup_projects_dir(tmp_path, monkeypatch)
    slug, folder, _ = _make_generic_project(tmp_path, projects_dir, name="Rescan Drain")

    rescan_started = threading.Event()
    rescan_release = threading.Event()
    rescan_exited = threading.Event()
    events: list[str] = []

    def fake_refresh(_p, progress, **_kw):
        rescan_started.set()
        rescan_release.wait(5)
        try:
            progress("still rescanning")
            events.append("rescan_not_cancelled")
            return {"ok": True}
        finally:
            events.append("rescan_exited")
            rescan_exited.set()

    real_delete_project = server.delete_project

    def tracked_delete_project(target_folder: Path):
        assert rescan_exited.is_set(), "rescan worker must exit before delete_project runs"
        events.append("delete_project")
        return real_delete_project(target_folder)

    monkeypatch.setattr(gamefolder, "refresh", fake_refresh)
    monkeypatch.setattr(server, "delete_project", tracked_delete_project)

    status, body = _call(
        "POST",
        f"/api/p/{slug}/game/rescan",
        headers=JSON_AUTH,
        body=json.dumps({}).encode("utf-8"),
    )
    assert status == 200, body
    job_id = json.loads(body)["job"]
    assert rescan_started.wait(3)

    # Confirm the rescan job is tracked under project=slug
    with jobs._LOCK:
        assert jobs._JOBS[job_id]["_project"] == slug

    def _release_soon():
        time.sleep(0.05)
        rescan_release.set()

    releaser = threading.Thread(target=_release_soon, daemon=True)
    releaser.start()

    del_status, del_body = _call("DELETE", f"/api/p/{slug}", headers=AUTH)
    releaser.join(timeout=2)

    assert del_status == 200, del_body
    assert json.loads(del_body) == {"ok": True, "deleted": slug, "restored": None}
    assert not folder.exists()
    assert jobs.get(job_id)["status"] == "cancelled"
    assert events == ["rescan_exited", "delete_project"]
    assert slug not in server._DELETING_SLUGS
