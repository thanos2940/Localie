"""Regression tests for typed Pydantic request schemas, SQLite query chunking, and project-scoped rescan jobs."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from localie.core import db, gamefolder, glossary, project as proj_mod, tasks
from localie.server import app as server
from localie.server import jobs, runner

AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}
JSON_HEADERS = {**AUTH, "Content-Type": "application/json"}


def _client() -> TestClient:
    return TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def _seed_generic_project(tmp_path: Path, monkeypatch, name: str = "Schema Test") -> tuple[str, Path, list[int]]:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    strings = {
        "u1": "Open the ancient door.",
        "u2": "Close the ancient door.",
        "u3": "Drink the healing potion.",
    }
    (game_dir / "strings.json").write_text(json.dumps(strings), encoding="utf-8")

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
            "strings": len(strings),
        }],
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    with server.opened(slug) as p:
        unit_ids = [r[0] for r in p.conn.execute("SELECT id FROM units ORDER BY id").fetchall()]
    return slug, projects_dir / slug, unit_ids


def _assert_validation_error(resp) -> dict:
    assert resp.status_code in (400, 422), f"expected 400/422, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert isinstance(data.get("error"), str) and data["error"].strip(), data
    return data


def test_provider_test_validation_and_timeout_capping(monkeypatch):
    recorded: list[tuple[str, str, float]] = []

    def fake_run(kind: str, prov: str, timeout: float = 8.0) -> dict:
        recorded.append((kind, prov, timeout))
        return {"ok": True, "provider": prov, "kind": kind}

    monkeypatch.setattr(server, "_run_one_provider_test", fake_run)
    client = _client()

    for bad_payload in (
        {"provider": 123},
        {"provider": True},
        {"provider": ["gemini"]},
        {"kind": 42},
        {"kind": False},
        {"timeout": "5"},
        {"timeout": "abc"},
        {"timeout": True},
        {"timeout": False},
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": -0.5},
        {"timeout": ["8"]},
    ):
        resp = client.post("/api/providers/test", headers=AUTH, json=bad_payload)
        _assert_validation_error(resp)

    for raw_bad in (b'{"timeout": NaN}', b'{"timeout": Infinity}', b'{"timeout": -Infinity}'):
        resp = client.post("/api/providers/test", headers=JSON_HEADERS, content=raw_bad)
        _assert_validation_error(resp)

    assert recorded == []

    # Timeout > 10.0 is capped to 10.0
    ok = client.post("/api/providers/test", headers=AUTH, json={"provider": "gemini", "timeout": 25.0})
    assert ok.status_code == 200, ok.text
    assert recorded[-1] == ("api", "gemini", 10.0)

    # Empty body uses defaults
    ok_default = client.post("/api/providers/test", headers=AUTH, json={})
    assert ok_default.status_code == 200, ok_default.text
    assert all(t == 8.0 for _, _, t in recorded[1:])


def test_put_doc_rejects_non_string_text_without_touching_disk(tmp_path: Path, monkeypatch):
    slug, folder, _ = _seed_generic_project(tmp_path, monkeypatch, name="Docs Validation")
    client = _client()
    doc_path = folder / "context_guide.md"
    doc_path.write_text("Original guide content", encoding="utf-8")

    try:
        for bad_text in (123, None, True, ["line1"], {"text": "nested"}):
            resp = client.put(f"/api/p/{slug}/docs/context_guide", headers=AUTH, json={"text": bad_text})
            _assert_validation_error(resp)
            assert doc_path.read_text(encoding="utf-8") == "Original guide content"

        ok = client.put(f"/api/p/{slug}/docs/context_guide", headers=AUTH, json={"text": "Updated guide"})
        assert ok.status_code == 200, ok.text
        assert doc_path.read_text(encoding="utf-8") == "Updated guide"
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_task_save_file_rejects_non_string_text_without_touching_disk(tmp_path: Path, monkeypatch):
    slug, _folder, _ = _seed_generic_project(tmp_path, monkeypatch, name="Task File Validation")
    client = _client()

    with server.opened(slug) as p:
        claim = tasks.claim(p, max_units=1)
        task_id = claim["id"]
        work_path = Path(tasks.task_info(p, task_id)["path"]) / tasks.WORK
        original = work_path.read_text(encoding="utf-8")

    try:
        for bad_text in (123, None, False, ["x"], {"k": "v"}):
            resp = client.put(
                f"/api/p/{slug}/tasks/{task_id}/file",
                headers=AUTH,
                json={"name": tasks.WORK, "text": bad_text},
            )
            _assert_validation_error(resp)
            assert work_path.read_text(encoding="utf-8") == original

        for bad_name in ("brief.md", "../escape.txt", 123, None):
            resp = client.put(
                f"/api/p/{slug}/tasks/{task_id}/file",
                headers=AUTH,
                json={"name": bad_name, "text": "ok"},
            )
            _assert_validation_error(resp)

        ok = client.put(
            f"/api/p/{slug}/tasks/{task_id}/file",
            headers=AUTH,
            json={"name": tasks.WORK, "text": original + "\n# edited\n"},
        )
        assert ok.status_code == 200, ok.text
        assert work_path.read_text(encoding="utf-8").endswith("# edited\n")
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_glossary_add_and_edit_validate_status_and_leave_db_unchanged(tmp_path: Path, monkeypatch):
    slug, _folder, _ = _seed_generic_project(tmp_path, monkeypatch, name="Glossary Status")
    client = _client()

    try:
        assert glossary.STATUSES == ("candidate", "proposed", "approved", "rejected")

        # Invalid statuses on POST /glossary
        for bad_status in ("bogus", "", "APPROVED", 123, None, True):
            resp = client.post(
                f"/api/p/{slug}/glossary",
                headers=AUTH,
                json={"term": "Aether", "translation": "Αιθέρας", "status": bad_status},
            )
            _assert_validation_error(resp)

        with server.opened(slug) as p:
            assert p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0] == 0

        # Valid POST
        ok = client.post(
            f"/api/p/{slug}/glossary",
            headers=AUTH,
            json={"term": "Aether", "translation": "Αιθέρας", "status": "proposed"},
        )
        assert ok.status_code == 200, ok.text

        with server.opened(slug) as p:
            gid = p.conn.execute("SELECT id FROM glossary WHERE term='Aether'").fetchone()[0]

        # Invalid statuses on PUT /glossary/{gid}
        for bad_status in ("invalid_status", "", "deleted", 42, None, False):
            resp = client.put(
                f"/api/p/{slug}/glossary/{gid}",
                headers=AUTH,
                json={"status": bad_status},
            )
            _assert_validation_error(resp)

        with server.opened(slug) as p:
            row = p.conn.execute("SELECT status FROM glossary WHERE id=?", (gid,)).fetchone()
            assert row["status"] == "proposed"

        # Valid status transition on PUT
        ok_edit = client.put(
            f"/api/p/{slug}/glossary/{gid}",
            headers=AUTH,
            json={"status": "approved"},
        )
        assert ok_edit.status_code == 200, ok_edit.text
        assert ok_edit.json()["status"] == "approved"
    finally:
        jobs.cancel_and_wait(slug, timeout=5.0)
        runner.drop(slug)
        db.close_all_pools()


def test_glossary_bulk_validates_ids_and_chunks_over_999_ids(tmp_path: Path, monkeypatch):
    slug, _folder, _ = _seed_generic_project(tmp_path, monkeypatch, name="Glossary Bulk Chunk")
    client = _client()

    try:
        # Malformed ids and actions return 400 with readable string error
        for bad_ids in ("123", 123, True, None, {"a": 1}, [True], [False], ["1"], [1.5], [None]):
            resp = client.post(
                f"/api/p/{slug}/glossary/bulk",
                headers=AUTH,
                json={"ids": bad_ids, "action": "approved"},
            )
            _assert_validation_error(resp)

        for bad_action in ("bogus", "", 123, None):
            resp = client.post(
                f"/api/p/{slug}/glossary/bulk",
                headers=AUTH,
                json={"ids": [1], "action": bad_action},
            )
            _assert_validation_error(resp)

        # Seed 1,500 glossary terms (> SQLite 999 bind parameter limit)
        stamp = db.now()
        with server.opened(slug) as p:
            with db.Tx(p.conn):
                p.conn.executemany(
                    "INSERT INTO glossary(term, translation, type, status, origin, updated_at) "
                    "VALUES (?, ?, 'other', 'proposed', 'human', ?)",
                    [(f"Term_{i:04d}", f"Όρος_{i:04d}", stamp) for i in range(1500)],
                )
            gids = [r[0] for r in p.conn.execute("SELECT id FROM glossary ORDER BY id").fetchall()]
        assert len(gids) == 1500

        # Bulk status update across 1,500 IDs (3 chunks of 500)
        upd = client.post(
            f"/api/p/{slug}/glossary/bulk",
            headers=AUTH,
            json={"ids": gids, "action": "approved"},
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["ok"] is True
        assert upd.json()["count"] == 1500

        with server.opened(slug) as p:
            approved_count = p.conn.execute("SELECT count(*) FROM glossary WHERE status='approved'").fetchone()[0]
            assert approved_count == 1500

        # Bulk delete across 1,500 IDs (3 chunks of 500)
        dele = client.post(
            f"/api/p/{slug}/glossary/bulk",
            headers=AUTH,
            json={"ids": gids, "action": "delete"},
        )
        assert dele.status_code == 200, dele.text
        assert dele.json()["ok"] is True
        assert dele.json()["count"] == 1500

        with server.opened(slug) as p:
            remaining = p.conn.execute("SELECT count(*) FROM glossary").fetchone()[0]
            assert remaining == 0
    finally:
        jobs.cancel_and_wait(slug, timeout=5.0)
        runner.drop(slug)
        db.close_all_pools()


def test_pretranslate_endpoints_reject_malformed_exclude_ids(tmp_path: Path, monkeypatch):
    slug, _folder, unit_ids = _seed_generic_project(tmp_path, monkeypatch, name="Pretranslate Validation")
    client = _client()

    try:
        for bad_excl in ("1", 123, True, False, {"a": 1}, [True], [False], ["1"], [1.5], [None]):
            r_units = client.post(
                f"/api/p/{slug}/units/bulk",
                headers=AUTH,
                json={"ids": unit_ids, "action": "pretranslate", "dry_run": True, "exclude_ids": bad_excl},
            )
            _assert_validation_error(r_units)

            r_tm = client.post(
                f"/api/p/{slug}/tm/pretranslate",
                headers=AUTH,
                json={"dry_run": True, "exclude_ids": bad_excl},
            )
            _assert_validation_error(r_tm)

        r_bad_mode = client.post(
            f"/api/p/{slug}/tm/pretranslate",
            headers=AUTH,
            json={"conflict_mode": "overwrite_everything"},
        )
        _assert_validation_error(r_bad_mode)

        # Valid pretranslate calls succeed
        ok_tm = client.post(
            f"/api/p/{slug}/tm/pretranslate",
            headers=AUTH,
            json={"dry_run": True, "exclude_ids": [unit_ids[0]]},
        )
        assert ok_tm.status_code == 200, ok_tm.text

        ok_units = client.post(
            f"/api/p/{slug}/units/bulk",
            headers=AUTH,
            json={"ids": unit_ids, "action": "pretranslate", "dry_run": True, "exclude_ids": [unit_ids[0]]},
        )
        assert ok_units.status_code == 200, ok_units.text
    finally:
        runner.drop(slug)
        db.close_all_pools()


def test_game_rescan_validation_and_project_delete_cancels_rescan_job(tmp_path: Path, monkeypatch):
    slug, folder, _ = _seed_generic_project(tmp_path, monkeypatch, name="Rescan Race")
    client = _client()

    try:
        # Validation errors for bad diff_offset, diff_limit, keep_uids, exclude_uids, and unexpected exclude_ids
        for bad_payload in (
            {"diff_offset": -1},
            {"diff_offset": "0"},
            {"diff_offset": True},
            {"diff_offset": 1.5},
            {"diff_limit": 0},
            {"diff_limit": -10},
            {"diff_limit": "200"},
            {"diff_limit": False},
            {"keep_uids": "r01:u1"},
            {"keep_uids": [123]},
            {"keep_uids": [True]},
            {"exclude_uids": 123},
            {"exclude_uids": [None]},
            {"exclude_ids": "bad"},
            {"ids": [True]},
        ):
            resp = client.post(f"/api/p/{slug}/game/rescan", headers=AUTH, json=bad_payload)
            _assert_validation_error(resp)

        # Start an active rescan job and verify project deletion cancels & awaits it before delete_project runs
        rescan_started = threading.Event()
        rescan_release = threading.Event()
        events_order: list[str] = []

        def fake_refresh(p, progress, **_kwargs):
            rescan_started.set()
            rescan_release.wait(5)
            progress("rescanning after release")
            events_order.append("rescan_not_cancelled")
            return {"changed": []}

        real_delete_project = server.delete_project

        def tracked_delete_project(target_folder: Path):
            events_order.append("delete_project")
            return real_delete_project(target_folder)

        real_cancel_and_wait = jobs.cancel_and_wait

        def tracked_cancel_and_wait(target_slug: str, timeout: float = 5.0) -> bool:
            events_order.append(f"cancel_and_wait:{target_slug}")
            return real_cancel_and_wait(target_slug, timeout=timeout)

        monkeypatch.setattr(gamefolder, "refresh", fake_refresh)
        monkeypatch.setattr(server, "delete_project", tracked_delete_project)
        monkeypatch.setattr(jobs, "cancel_and_wait", tracked_cancel_and_wait)

        res = client.post(f"/api/p/{slug}/game/rescan", headers=AUTH, json={"dry_run": True})
        assert res.status_code == 200, res.text
        job_id = res.json()["job"]
        assert rescan_started.wait(3.0)

        def _release_soon():
            time.sleep(0.05)
            rescan_release.set()

        releaser = threading.Thread(target=_release_soon, daemon=True)
        releaser.start()

        del_resp = client.delete(f"/api/p/{slug}", headers=AUTH)
        releaser.join(timeout=2.0)

        assert del_resp.status_code == 200, del_resp.text
        assert not folder.exists()
        assert jobs.get(job_id)["status"] == "cancelled"
        assert events_order == [f"cancel_and_wait:{slug}", "delete_project"]
    finally:
        runner.drop(slug)
        db.close_all_pools()
