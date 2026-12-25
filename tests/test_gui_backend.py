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
    assert proj_mod.DEFAULT_SETTINGS["antigravity_model"] == ""
    assert proj_mod.DEFAULT_SETTINGS["antigravity_fallbacks"] == ""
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

    monkeypatch.setattr(runner.subprocess_supervisor, "run_captured", fake_run)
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


def test_antigravity_models_does_not_cache_empty_output(monkeypatch):
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    clock = [1000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    outputs = [
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout="no tab separator here\n", stderr=""),
        SimpleNamespace(returncode=0, stdout="live-flash-1\tLive Flash 1\n", stderr=""),
    ]
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return outputs[len(calls) - 1]

    monkeypatch.setattr(runner.subprocess_supervisor, "run_captured", fake_run)

    # Empty stdout caches only for the short failure TTL (not the 300s success TTL)
    assert runner._MODELS_FAIL_TTL < runner._MODELS_TTL
    assert runner.antigravity_models() == []
    assert len(calls) == 1
    entry = runner._MODELS_CACHE[("agy",)]
    assert entry["ok"] is False
    assert entry["expires"] == clock[0] + runner._MODELS_FAIL_TTL

    # Within _MODELS_FAIL_TTL, immediate repeat does not respawn
    assert runner.antigravity_models() == []
    assert len(calls) == 1

    # Advancing past _MODELS_FAIL_TTL (still far below _MODELS_TTL) allows retry
    clock[0] += runner._MODELS_FAIL_TTL + 1.0
    assert runner.antigravity_models() == []
    assert len(calls) == 2
    assert runner._MODELS_CACHE[("agy",)]["ok"] is False

    # force=True bypasses the short failure TTL and caches valid output for full _MODELS_TTL
    models = runner.antigravity_models(force=True)
    assert models == [{"id": "live-flash-1", "name": "Live Flash 1"}]
    assert len(calls) == 3
    assert runner._MODELS_CACHE[("agy",)]["ok"] is True
    assert runner._MODELS_CACHE[("agy",)]["expires"] == clock[0] + runner._MODELS_TTL

    # Still cached after _MODELS_FAIL_TTL has elapsed (uses 300s success TTL)
    clock[0] += runner._MODELS_FAIL_TTL + 5.0
    assert runner.antigravity_models() == models
    assert len(calls) == 3


def test_antigravity_models_negative_cache_five_consecutive_failures(monkeypatch):
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    clock = [2000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr="cli error")
        raise subprocess.TimeoutExpired(cmd, 20)

    monkeypatch.setattr(runner.subprocess_supervisor, "run_captured", fake_run)

    for _ in range(5):
        assert runner.antigravity_models() == []
    assert len(calls) == 1

    # After failure TTL expires, timeout is also negatively cached
    clock[0] += runner._MODELS_FAIL_TTL + 1.0
    for _ in range(5):
        assert runner.antigravity_models() == []
    assert len(calls) == 2


def test_antigravity_models_single_flight_concurrent_callers(monkeypatch):
    import threading

    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    entered = threading.Event()
    release = threading.Event()
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        entered.set()
        release.wait(timeout=2.0)
        return SimpleNamespace(returncode=0, stdout="live-flash-1\tLive Flash 1\n", stderr="")

    monkeypatch.setattr(runner.subprocess_supervisor, "run_captured", fake_run)

    results = [None] * 4
    start_barrier = threading.Barrier(4)

    def worker(idx: int):
        start_barrier.wait()
        results[idx] = runner.antigravity_models()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    assert entered.wait(timeout=2.0)
    # Give follower threads a moment to join the in-flight probe
    import time
    time.sleep(0.05)
    release.set()
    for t in threads:
        t.join(timeout=2.0)
        assert not t.is_alive()

    assert len(calls) == 1
    expected = [{"id": "live-flash-1", "name": "Live Flash 1"}]
    assert results == [expected] * 4


def test_antigravity_models_stale_fallback_and_force_refresh(monkeypatch):
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    clock = [3000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    responses = [
        SimpleNamespace(returncode=0, stdout="m1\tModel 1\nm2\tModel 2\n", stderr=""),
        SimpleNamespace(returncode=1, stdout="", stderr="temporary outage"),
        SimpleNamespace(returncode=0, stdout="m3\tModel 3\n", stderr=""),
    ]
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return responses[len(calls) - 1]

    monkeypatch.setattr(runner.subprocess_supervisor, "run_captured", fake_run)

    initial = runner.antigravity_models()
    assert initial == [{"id": "m1", "name": "Model 1"}, {"id": "m2", "name": "Model 2"}]
    assert len(calls) == 1

    # Expire the 300s success cache; refresh fails -> returns stale fallback
    clock[0] += runner._MODELS_TTL + 1.0
    assert runner.antigravity_models() == initial
    assert len(calls) == 2

    # Subsequent calls within failure TTL return stale fallback without respawning
    assert runner.antigravity_models() == initial
    assert len(calls) == 2

    # Explicit force=True bypasses failure TTL and updates to fresh model list
    refreshed = runner.antigravity_models(force=True)
    assert refreshed == [{"id": "m3", "name": "Model 3"}]
    assert len(calls) == 3


def test_antigravity_models_cache_isolated_by_exe(monkeypatch):
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["default-agy"] if eng == "antigravity" else None)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "default-agy":
            return SimpleNamespace(returncode=0, stdout="default-m\tDefault M\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="custom-m\tCustom M\n", stderr="")

    monkeypatch.setattr(runner.subprocess_supervisor, "run_captured", fake_run)

    assert runner.antigravity_models() == [{"id": "default-m", "name": "Default M"}]
    assert runner.antigravity_models(exe=["custom-agy"]) == [{"id": "custom-m", "name": "Custom M"}]
    # Both cached independently
    assert runner.antigravity_models() == [{"id": "default-m", "name": "Default M"}]
    assert runner.antigravity_models(exe=["custom-agy"]) == [{"id": "custom-m", "name": "Custom M"}]
    assert calls == [["default-agy", "models"], ["custom-agy", "models"]]


def test_api_meta_and_models_resolve_live_default(monkeypatch):
    live = [
        {"id": "live-flash-1", "name": "Live Flash 1"},
        {"id": "live-pro-2", "name": "Live Pro 2"},
    ]
    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: list(live))

    status, body = _call("GET", "/api/meta", headers=AUTH)
    assert status == 200
    meta = json.loads(body)
    assert meta["models"]["antigravity"] == live
    assert meta["models"]["default_antigravity"] == "live-flash-1"

    status, body = _call("GET", "/api/models", query="refresh=1", headers=AUTH)
    assert status == 200
    models_resp = json.loads(body)
    assert models_resp["antigravity"] == live
    assert models_resp["default_antigravity"] == "live-flash-1"

    # When discovery returns empty, default_antigravity is ""
    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    status, body = _call("GET", "/api/models", headers=AUTH)
    assert status == 200
    assert json.loads(body)["default_antigravity"] == ""


def test_projects_detail_and_migrate_model(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        runner,
        "antigravity_models",
        lambda force=False: [{"id": "live-flash-1", "name": "Live Flash 1"}],
    )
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
        assert detail["default_models"]["antigravity"] == "live-flash-1"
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
        assert updated["antigravity_model"] == "live-flash-1"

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


def test_unit_detail_history_ids_save_undo_and_restore(tmp_path: Path, monkeypatch):
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, name="History Game")
    try:
        with server.opened(slug) as p:
            uid = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]

        # First save on an untranslated string: no previous history_id
        status, body = _call(
            "PUT",
            f"/api/p/{slug}/units/{uid}",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"target": "Γεια σου κόσμε", "approve": False}).encode("utf-8"),
        )
        assert status == 200
        first_save = json.loads(body)
        assert first_save["ok"] is True
        assert first_save["history_id"] is None

        # Second save updates text and returns previous history_id for Undo
        status, body = _call(
            "PUT",
            f"/api/p/{slug}/units/{uid}",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"target": "Καλημέρα κόσμε", "approve": True}).encode("utf-8"),
        )
        assert status == 200
        second_save = json.loads(body)
        assert second_save["ok"] is True
        prev_hid = second_save["history_id"]
        assert isinstance(prev_hid, int)

        # unit_detail returns history[].id
        status, body = _call("GET", f"/api/p/{slug}/units/{uid}", headers=AUTH)
        assert status == 200
        detail = json.loads(body)
        assert detail["target"] == "Καλημέρα κόσμε"
        assert len(detail["history"]) == 2
        assert all("id" in h and isinstance(h["id"], int) for h in detail["history"])
        assert detail["history"][1]["id"] == prev_hid
        assert detail["history"][1]["target"] == "Γεια σου κόσμε"

        # Restore previous version via endpoint
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/history/{prev_hid}/restore", headers=AUTH)
        assert status == 200
        restored = json.loads(body)
        assert restored["ok"] is True
        assert restored["target"] == "Γεια σου κόσμε"

        # Verify unit updated and new restore history row logged
        status, body = _call("GET", f"/api/p/{slug}/units/{uid}", headers=AUTH)
        assert status == 200
        after = json.loads(body)
        assert after["target"] == "Γεια σου κόσμε"
        assert after["status"] == "translated"
        assert after["origin"] == "human"
        assert len(after["history"]) == 3
        assert after["history"][0]["target"] == "Γεια σου κόσμε"
        assert after["history"][0]["status"] == "translated"
        assert after["history"][0]["origin"] == "human"
    finally:
        runner.drop(slug)


def test_save_undo_reverts_status_feminine_and_twins_skipping_locked(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    # Three identical source strings (primary + 2 twins)
    (game_dir / "strings.json").write_text(
        json.dumps(
            {
                "k1": "Ready for battle, friend?",
                "k2": "Ready for battle, friend?",
                "k3": "Ready for battle, friend?",
            }
        ),
        encoding="utf-8",
    )
    res = gamefolder.create_project(
        name="Batch Undo Game",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": 3,
        }],
        title="Batch Undo Game",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]

    try:
        with server.opened(slug) as p:
            ids = [r["id"] for r in p.conn.execute("SELECT id FROM units ORDER BY id").fetchall()]
            assert len(ids) == 3
            primary_id, twin_unlocked_id, twin_locked_id = ids

        # Initial save (unapproved) with feminine variant; propagates to both twins
        status, body = _call(
            "PUT",
            f"/api/p/{slug}/units/{primary_id}",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({
                "target": "Έτοιμος για μάχη, φίλε;",
                "target_f": "Έτοιμη για μάχη, φίλη;",
                "approve": False,
            }).encode("utf-8"),
        )
        assert status == 200
        save1 = json.loads(body)
        assert save1["ok"] is True
        assert save1["status"] == "translated"
        assert save1["propagated"] == 2

        # Second save approves and changes both target and target_f; propagates to both twins
        status, body = _call(
            "PUT",
            f"/api/p/{slug}/units/{primary_id}",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({
                "target": "Έτοιμος για τη μάχη, σύντροφε;",
                "target_f": "Έτοιμη για τη μάχη, συντρόφισσα;",
                "approve": True,
            }).encode("utf-8"),
        )
        assert status == 200
        save2 = json.loads(body)
        assert save2["ok"] is True
        assert save2["status"] == "reviewed"
        assert save2["propagated"] == 2
        prev_hid = save2["history_id"]
        assert isinstance(prev_hid, int)

        # unit_detail includes target_f, status, batch_id, and batch_twins
        status, body = _call("GET", f"/api/p/{slug}/units/{primary_id}", headers=AUTH)
        assert status == 200
        detail = json.loads(body)
        assert detail["status"] == "reviewed"
        assert detail["target_f"] == "Έτοιμη για τη μάχη, συντρόφισσα;"
        prev_entry = next(h for h in detail["history"] if h["id"] == prev_hid)
        assert prev_entry["target"] == "Έτοιμος για μάχη, φίλε;"
        assert prev_entry["target_f"] == "Έτοιμη για μάχη, φίλη;"
        assert prev_entry["status"] == "translated"
        assert prev_entry["batch_id"] is not None
        assert prev_entry["batch_twins"] == 2

        # Lock one twin under an open task before Undo
        with server.opened(slug) as p:
            p.conn.execute("UPDATE units SET task_id='task-lock-1' WHERE id=?", (twin_locked_id,))
            p.conn.commit()

        # Batch Undo reverts primary + unlocked twin, skips locked twin
        status, body = _call(
            "POST",
            f"/api/p/{slug}/units/{primary_id}/history/{prev_hid}/restore",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"revert_batch": True}).encode("utf-8"),
        )
        assert status == 200
        undo_res = json.loads(body)
        assert undo_res["ok"] is True
        assert undo_res["target"] == "Έτοιμος για μάχη, φίλε;"
        assert undo_res["target_f"] == "Έτοιμη για μάχη, φίλη;"
        assert undo_res["status"] == "translated"
        assert undo_res["reverted_twins"] == 1
        assert undo_res["skipped_locked_twins"] == 1
        assert isinstance(undo_res["undo_history_id"], int)

        with server.opened(slug) as p:
            u_primary = p.conn.execute("SELECT target, target_f, status FROM units WHERE id=?", (primary_id,)).fetchone()
            u_unlocked = p.conn.execute("SELECT target, target_f, status, origin FROM units WHERE id=?", (twin_unlocked_id,)).fetchone()
            u_locked = p.conn.execute("SELECT target, target_f, status, task_id FROM units WHERE id=?", (twin_locked_id,)).fetchone()

        assert dict(u_primary) == {
            "target": "Έτοιμος για μάχη, φίλε;",
            "target_f": "Έτοιμη για μάχη, φίλη;",
            "status": "translated",
        }
        assert dict(u_unlocked) == {
            "target": "Έτοιμος για μάχη, φίλε;",
            "target_f": "Έτοιμη για μάχη, φίλη;",
            "status": "translated",
            "origin": "propagated",
        }
        # Locked twin must remain untouched
        assert dict(u_locked) == {
            "target": "Έτοιμος για τη μάχη, σύντροφε;",
            "target_f": "Έτοιμη για τη μάχη, συντρόφισσα;",
            "status": "translated",
            "task_id": "task-lock-1",
        }

        # Undo the restore using undo_history_id -> returns primary to reviewed state & feminine variant
        status, body = _call(
            "POST",
            f"/api/p/{slug}/units/{primary_id}/history/{undo_res['undo_history_id']}/restore",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"revert_batch": False}).encode("utf-8"),
        )
        assert status == 200
        re_undo = json.loads(body)
        assert re_undo["ok"] is True
        assert re_undo["target"] == "Έτοιμος για τη μάχη, σύντροφε;"
        assert re_undo["target_f"] == "Έτοιμη για τη μάχη, συντρόφισσα;"
        assert re_undo["status"] == "reviewed"
        assert re_undo["reverted_twins"] == 0
    finally:
        runner.drop(slug)


def test_save_undo_reverts_previously_untranslated_twins_to_new(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(
        json.dumps({"a": "Open the gate", "b": "Open the gate"}),
        encoding="utf-8",
    )
    res_proj = gamefolder.create_project(
        name="New Twin Undo Game",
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
        title="New Twin Undo Game",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res_proj["slug"]

    try:
        with server.opened(slug) as p:
            primary_id, twin_id = [r["id"] for r in p.conn.execute("SELECT id FROM units ORDER BY id").fetchall()]

        # First save on untranslated primary propagates to untranslated twin
        status, body = _call(
            "PUT",
            f"/api/p/{slug}/units/{primary_id}",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"target": "Άνοιξε την πύλη", "approve": True}).encode("utf-8"),
        )
        assert status == 200
        res = json.loads(body)
        assert res["propagated"] == 1
        assert isinstance(res["history_id"], int)

        # Undo reverts both primary and twin back to untranslated 'new' state
        status, body = _call(
            "POST",
            f"/api/p/{slug}/units/{primary_id}/history/{res['history_id']}/restore",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"revert_batch": True}).encode("utf-8"),
        )
        assert status == 200
        undo_res = json.loads(body)
        assert undo_res["reverted_twins"] == 1
        assert undo_res["status"] == "new"

        with server.opened(slug) as p:
            u_primary = p.conn.execute("SELECT target, status FROM units WHERE id=?", (primary_id,)).fetchone()
            u_twin = p.conn.execute("SELECT target, status, origin FROM units WHERE id=?", (twin_id,)).fetchone()
        assert dict(u_primary) == {"target": None, "status": "new"}
        assert dict(u_twin) == {"target": None, "status": "new", "origin": None}
    finally:
        runner.drop(slug)


def test_restore_history_empty_current_skips_empty_snapshot(tmp_path: Path, monkeypatch):
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Requeue History Game")
    try:
        with server.opened(slug) as p:
            uid = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]
            # Simulate QA requeue: target is cleared, previous text is preserved in history
            cur = p.conn.execute(
                "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                (uid, "Παλιά μετάφραση", "agent:claude", "2026-12-17 18:00:00"),
            )
            hid = cur.lastrowid
            p.conn.execute("UPDATE units SET target=NULL, status='new', origin=NULL WHERE id=?", (uid,))
            p.conn.commit()

        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/history/{hid}/restore", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["ok"] is True
        assert data["target"] == "Παλιά μετάφραση"
        assert data["status"] == "translated"

        with server.opened(slug) as p:
            hist = p.conn.execute("SELECT target, origin FROM history WHERE unit_id=? ORDER BY id", (uid,)).fetchall()
            # Only the original history row + the restore row (no empty snapshot)
            assert [(h["target"], h["origin"]) for h in hist] == [
                ("Παλιά μετάφραση", "agent:claude"),
                ("Παλιά μετάφραση", "human"),
            ]
    finally:
        runner.drop(slug)


def test_restore_history_mismatched_uid_and_task_lock(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text('{"a": "First line", "b": "Second line"}', encoding="utf-8")
    res = gamefolder.create_project(
        name="Lock Game",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{"path": "strings.json", "format": "json", "language": "en", "install": "replace", "strings": 2}],
        title="Lock Game",
        engine={"id": "unknown", "name": "Unknown"},
    )
    slug = res["slug"]
    try:
        with server.opened(slug) as p:
            uids = [r["id"] for r in p.conn.execute("SELECT id FROM units ORDER BY id").fetchall()]
            uid1, uid2 = uids[0], uids[1]
            hid1 = p.conn.execute(
                "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                (uid1, "Πρώτη γραμμή", "human", "2026-12-17 18:00:00"),
            ).lastrowid
            hid2 = p.conn.execute(
                "INSERT INTO history(unit_id, target, origin, at) VALUES (?,?,?,?)",
                (uid2, "Δεύτερη γραμμή", "human", "2026-12-17 18:00:00"),
            ).lastrowid
            p.conn.execute("UPDATE units SET target='Τρέχουσα' WHERE id=?", (uid1,))
            p.conn.commit()

        # Cross-unit hid must return 404 and not overwrite uid1
        status, _ = _call("POST", f"/api/p/{slug}/units/{uid1}/history/{hid2}/restore", headers=AUTH)
        assert status == 404

        # Non-existent hid returns 404
        status, _ = _call("POST", f"/api/p/{slug}/units/{uid1}/history/999999/restore", headers=AUTH)
        assert status == 404

        # Locked by open task_id returns 400
        with server.opened(slug) as p:
            p.conn.execute("UPDATE units SET task_id='T-0001' WHERE id=?", (uid1,))
            p.conn.commit()
        status, body = _call("POST", f"/api/p/{slug}/units/{uid1}/history/{hid1}/restore", headers=AUTH)
        assert status == 400
        err_payload = json.loads(body)
        assert "T-0001" in (err_payload.get("detail") or err_payload.get("error") or "")

        with server.opened(slug) as p:
            cur = p.conn.execute("SELECT target FROM units WHERE id=?", (uid1,)).fetchone()["target"]
            assert cur == "Τρέχουσα"
    finally:
        runner.drop(slug)


def test_runner_resume_now_wakes_sleeping_lane(tmp_path: Path, monkeypatch):
    import threading
    import time

    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Resume Game")
    try:
        r = runner.get(folder)
        r.pauses["gemini-3.8-flash-low"] = time.time() + 3600
        started = threading.Event()

        def _sleeper() -> None:
            started.set()
            r._sleep(60)

        t = threading.Thread(target=_sleeper, daemon=True)
        t.start()
        assert started.wait(timeout=1.0)
        time.sleep(0.05)

        t0 = time.monotonic()
        status, body = _call("POST", f"/api/p/{slug}/runner/resume-now", headers=AUTH)
        t.join(timeout=1.0)
        elapsed = time.monotonic() - t0

        assert status == 200
        assert json.loads(body)["pauses"] == {}
        assert not t.is_alive(), "resume-now did not wake sleeping lane within 1 second"
        assert elapsed < 1.0
    finally:
        runner.drop(slug)


def test_budget_settings_validation_and_runner_estimate(tmp_path: Path, monkeypatch):
    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Budget Game")
    try:
        # Save valid budget settings
        status, body = _call(
            "PUT",
            f"/api/p/{slug}/settings",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({
                "api_fallbacks": "api:gemini:gemini-2.5-flash, api:openai:custom-unlisted",
                "budget_tokens_day": 50000,
                "budget_tokens_project": 250000,
                "budget_cost_project": 2.5,
            }).encode("utf-8"),
        )
        assert status == 200
        saved = json.loads(body)
        assert saved["budget_tokens_day"] == 50000
        assert saved["budget_tokens_project"] == 250000
        assert saved["budget_cost_project"] == 2.5

        # Negative numbers are rejected with 400
        for bad in ({"budget_tokens_day": -1}, {"budget_tokens_project": -100}, {"budget_cost_project": -0.5}):
            status, _ = _call(
                "PUT",
                f"/api/p/{slug}/settings",
                headers={**AUTH, "Content-Type": "application/json"},
                body=json.dumps(bad).encode("utf-8"),
            )
            assert status == 400

        # /estimate returns pre-run cost estimate
        status, body = _call("GET", f"/api/p/{slug}/estimate", headers=AUTH)
        assert status == 200
        est = json.loads(body)
        assert est["unique_left"] == 1
        assert len(est["models"]) == 2
        assert est["models"][0]["known"] is True
        assert est["models"][1]["known"] is False

        # /runner exposes usage.budget and usage.api without invoking estimate_project
        def _boom(*_args, **_kwargs):
            raise AssertionError("runner_info should not invoke estimate_project")

        monkeypatch.setattr("localie.server.app.estimate.estimate_project", _boom)
        status, body = _call("GET", f"/api/p/{slug}/runner", headers=AUTH)
        assert status == 200
        info = json.loads(body)
        assert info["budget"]["limits"] == {
            "tokens_day": 50000,
            "tokens_project": 250000,
            "cost_project": 2.5,
        }
        assert info["budget"]["unpriced_blocked"] is True
        assert info["budget"]["unpriced_models"] == ["api:openai:custom-unlisted"]
        assert "prices.json" in info["budget"]["unpriced_reason"]
        assert info["usage"]["api"]["project_cost"] == 0.0
        assert info["usage"]["api"]["has_unknown_cost"] is False
        assert info["usage"]["api"]["unknown_cost_tokens"] == 0
        assert "estimate" not in info

        # Recording usage from an unlisted API model sets has_unknown_cost and unknown_cost_tokens
        from localie.core import db
        with db.pooled(folder / "localie.db") as conn:
            db.add_usage(conn, "api", "api:openai:custom-unlisted", calls=1, tokens_in=400, tokens_out=100, cost_usd=0.0)
        status, body = _call("GET", f"/api/p/{slug}/runner", headers=AUTH)
        assert status == 200
        info_unknown = json.loads(body)
        assert info_unknown["budget"]["has_unknown_cost"] is True
        assert info_unknown["budget"]["unknown_cost_tokens"] == 500
        assert info_unknown["usage"]["api"]["has_unknown_cost"] is True
        assert info_unknown["usage"]["api"]["unknown_cost_tokens"] == 500

        # Updating settings refreshes active runner budget cache immediately
        r = runner.get(folder)
        assert r._settings()["budget_cost_project"] == 2.5
        status, _ = _call(
            "PUT",
            f"/api/p/{slug}/settings",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"budget_cost_project": 10.0}).encode("utf-8"),
        )
        assert status == 200
        assert r._settings()["budget_cost_project"] == 10.0
    finally:
        runner.drop(slug)


async def _call_async(method: str, path: str, query: str = "", headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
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
    sent_request = False
    disconnect = asyncio.Event()

    async def receive():
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            disconnect.set()

    await server.app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def test_sse_events_nonblocking_worker_thread(tmp_path: Path, monkeypatch):
    import threading

    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Nonblock SSE")
    proj_mod.clear_caches(folder)
    orig_count = proj_mod.Project._count
    started = threading.Event()
    release = threading.Event()
    count_thread_ids: list[int] = []

    def slow_count(self):
        count_thread_ids.append(threading.get_ident())
        started.set()
        release.wait(timeout=5.0)
        return orig_count(self)

    monkeypatch.setattr(proj_mod.Project, "_count", slow_count)

    async def scenario():
        loop_tid = threading.get_ident()
        sse_task = asyncio.create_task(_call_async("GET", "/api/events", query=f"slug={slug}&limit=1", headers=AUTH))
        # Wait until _count is running in the worker thread
        for _ in range(200):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set(), "_count was never invoked by /api/events"

        # A concurrent HTTP request on the same event loop must complete while _count is blocked
        concurrent_status, _ = await asyncio.wait_for(
            _call_async("GET", "/api/models", headers=AUTH),
            timeout=1.0,
        )
        assert concurrent_status == 200
        assert count_thread_ids and count_thread_ids[0] != loop_tid

        release.set()
        sse_status, sse_body = await asyncio.wait_for(sse_task, timeout=2.0)
        assert sse_status == 200
        assert b"event: state\n" in sse_body

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        runner.drop(slug)


def test_sse_incremental_logs_and_idle_skip(tmp_path: Path, monkeypatch):
    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Incremental Logs")
    r = runner.get(folder)
    r.log("init 1")
    r.log("init 2")

    real_sleep = asyncio.sleep
    sleep_calls = 0

    async def fast_sleep(_delay: float):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls == 3:
            # After 2 idle ticks without changes, append a new log line
            r.log("later 3")
        await real_sleep(0)

    dumps_calls = 0
    real_dumps = server.json.dumps

    def counting_dumps(*args, **kwargs):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(server.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(server.json, "dumps", counting_dumps)

    try:
        status, body = asyncio.run(_call_async("GET", "/api/events", query=f"slug={slug}&limit=2", headers=AUTH))
        assert status == 200
        payloads = [
            json.loads(line[6:])
            for line in body.decode("utf-8").splitlines()
            if line.startswith("data: ")
        ]
        assert len(payloads) == 2
        first_logs = [e["text"] for e in payloads[0]["runner"]["log"]]
        second_logs = [e["text"] for e in payloads[1]["runner"]["log"]]
        assert first_logs == ["init 1", "init 2"]
        assert second_logs == ["later 3"]
        # Idle ticks must skip json.dumps serialization (only the 2 emitted events should serialize)
        assert dumps_calls == 2

        # Initial `since` query parameter also slices initial log delivery
        since_seq = payloads[0]["runner"]["log"][-1]["seq"]
        status2, body2 = _call("GET", "/api/events", query=f"slug={slug}&since={since_seq}&limit=1", headers=AUTH)
        assert status2 == 200
        payload2 = json.loads(next(line[6:] for line in body2.decode("utf-8").splitlines() if line.startswith("data: ")))
        assert [e["text"] for e in payload2["runner"]["log"]] == ["later 3"]
    finally:
        runner.drop(slug)


def test_stats_single_pass_parity_and_write_invalidated_cache(tmp_path: Path, monkeypatch):
    import threading
    import time

    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Stats Parity")

    def reference_count(conn) -> dict:
        by_status = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM units GROUP BY status")}
        by_kind: dict[str, dict] = {}
        for kind, status, n, chars in conn.execute(
                "SELECT kind, status, count(*), sum(length(source)) FROM units GROUP BY kind, status"):
            k = by_kind.setdefault(kind, {"total": 0, "chars": 0})
            k[status] = n
            k["total"] += n
            k["chars"] += chars or 0
        total = sum(v for k, v in by_status.items() if k != "obsolete")
        active = total - by_status.get("skip", 0)
        done = sum(by_status.get(s, 0) for s in proj_mod.TRANSLATED)
        words = conn.execute(
            "SELECT sum(length(source) - length(replace(source, ' ', '')) + 1) FROM units "
            "WHERE status NOT IN ('skip','obsolete')").fetchone()[0] or 0
        unique_left = conn.execute(
            "SELECT count(DISTINCT source_hash) FROM units WHERE status IN ('new','claimed')").fetchone()[0]
        gloss = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
        tasks = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM tasks GROUP BY status")}
        flagged = conn.execute("SELECT count(DISTINCT unit_id) FROM unit_flags").fetchone()[0]
        stuck = conn.execute(
            f"SELECT count(*) FROM units WHERE status='new' AND attempts >= {proj_mod.STUCK_AFTER}"
        ).fetchone()[0]
        return {"total": total, "active": active, "done": done, "by_status": by_status, "by_kind": by_kind,
                "words": words, "unique_left": unique_left, "glossary": gloss, "tasks": tasks, "flagged": flagged,
                "stuck": stuck, "percent": round(100 * done / active, 2) if active else 0.0}

    with server.opened(slug) as p:
        p.conn.execute("DELETE FROM units")
        rows = [
            ("u1", "Hello brave world", "h1", "dialogue", "new", None, 0),
            ("u2", "Hello brave world", "h1", "dialogue", "claimed", "[]", 2),
            ("u3", "Stuck line here", "h2", "dialogue", "new", '[{"code":"length"}]', proj_mod.STUCK_AFTER),
            ("u4", "Translated line", "h3", "name", "translated", '[{"code":"tag"}]', proj_mod.STUCK_AFTER + 1),
            ("u5", "Checked line", "h4", "description", "checked", None, 0),
            ("u6", "Reviewed line", "h5", "description", "reviewed", "[]", 0),
            ("u7", "Skip me", "h6", "dev", "skip", None, 0),
            ("u8", "Old string", "h7", "dialogue", "obsolete", '[{"code":"old"}]', 5),
        ]
        p.conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, status, flags, attempts) VALUES (?,?,?,?,?,?,?)",
            rows,
        )
        p.conn.executemany(
            "INSERT INTO glossary(term, status) VALUES (?,?)",
            [("Hero", "approved"), ("Sword", "proposed"), ("Shield", "candidate")],
        )
        p.conn.executemany(
            "INSERT INTO tasks(id, kind, status, path, created_at) VALUES (?,?,?,?,?)",
            [("t1", "translate", "open", "work/t1", "2026-01-01"), ("t2", "review", "submitted", "work/t2", "2026-01-01")],
        )
        assert p._count() == reference_count(p.conn)

    # Verify GET /api/p/{slug} uses the cache when DB is unchanged, and invalidates immediately on DB write
    proj_mod.clear_caches(folder)
    orig_count = proj_mod.Project._count
    count_calls = 0

    def tracked_count(self):
        nonlocal count_calls
        count_calls += 1
        return orig_count(self)

    monkeypatch.setattr(proj_mod.Project, "_count", tracked_count)

    try:
        st1, b1 = _call("GET", f"/api/p/{slug}", headers=AUTH)
        st2, b2 = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert st1 == 200 and st2 == 200
        assert json.loads(b1)["stats"] == json.loads(b2)["stats"]
        assert count_calls == 1

        # Mutate a unit in the DB -> next GET /api/p/{slug} must invalidate and reflect updated counts
        with server.opened(slug) as p:
            p.conn.execute("UPDATE units SET status='translated', flags='[{\"code\":\"qa\"}]' WHERE uid='u1'")
            expected_after = reference_count(p.conn)

        st3, b3 = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert st3 == 200
        assert json.loads(b3)["stats"] == expected_after
        assert count_calls == 2

        # Verify single-flight concurrency: 5 simultaneous callers trigger only 1 _count()
        proj_mod.clear_caches(folder)
        sf_calls = 0

        def slow_tracked_count(self):
            nonlocal sf_calls
            sf_calls += 1
            time.sleep(0.05)
            return orig_count(self)

        monkeypatch.setattr(proj_mod.Project, "_count", slow_tracked_count)
        barrier = threading.Barrier(5)
        results: list[dict] = []

        def worker():
            with server.opened(slug) as p:
                barrier.wait()
                results.append(p.stats())

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert len(results) == 5
        assert all(r == expected_after for r in results)
        assert sf_calls == 1
    finally:
        runner.drop(slug)


def test_unit_stats_parity_mutations_bulk_import_and_cache_max_age(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Stats Triggers")

    def reference_count(conn) -> dict:
        by_status = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM units GROUP BY status")}
        by_kind: dict[str, dict] = {}
        for kind, status, n, chars in conn.execute(
                "SELECT kind, status, count(*), sum(length(source)) FROM units GROUP BY kind, status"):
            k = by_kind.setdefault(kind, {"total": 0, "chars": 0})
            k[status] = n
            k["total"] += n
            k["chars"] += chars or 0
        total = sum(v for k, v in by_status.items() if k != "obsolete")
        active = total - by_status.get("skip", 0)
        done = sum(by_status.get(s, 0) for s in proj_mod.TRANSLATED)
        words = conn.execute(
            "SELECT sum(length(source) - length(replace(source, ' ', '')) + 1) FROM units "
            "WHERE status NOT IN ('skip','obsolete')").fetchone()[0] or 0
        unique_left = conn.execute(
            "SELECT count(DISTINCT source_hash) FROM units WHERE status IN ('new','claimed')").fetchone()[0]
        gloss = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM glossary GROUP BY status")}
        tasks = {r[0]: r[1] for r in conn.execute("SELECT status, count(*) FROM tasks GROUP BY status")}
        flagged = conn.execute("SELECT count(DISTINCT unit_id) FROM unit_flags").fetchone()[0]
        stuck = conn.execute(
            f"SELECT count(*) FROM units WHERE status='new' AND attempts >= {proj_mod.STUCK_AFTER}"
        ).fetchone()[0]
        return {"total": total, "active": active, "done": done, "by_status": by_status, "by_kind": by_kind,
                "words": words, "unique_left": unique_left, "glossary": gloss, "tasks": tasks, "flagged": flagged,
                "stuck": stuck, "percent": round(100 * done / active, 2) if active else 0.0}

    with server.opened(slug) as p:
        p.conn.execute("DELETE FROM units")
        assert p._count() == reference_count(p.conn)
        assert p._count()["unique_left"] == 0
        assert p._count()["by_status"] == {}
        assert p._count()["by_kind"] == {}

        # Inserts including duplicate hashes, legacy string-array flags, and STUCK_AFTER boundary
        p.conn.executemany(
            "INSERT INTO units(uid, source, source_hash, kind, status, flags, attempts) VALUES (?,?,?,?,?,?,?)",
            [
                ("u1", "Alpha beta", "h1", "dialogue", "new", None, 0),
                ("u2", "Alpha beta", "h1", "dialogue", "claimed", '["legacy_str"]', proj_mod.STUCK_AFTER - 1),
                ("u3", "Gamma delta epsilon", "h2", "name", "new", '[{"code":"length"}]', proj_mod.STUCK_AFTER),
                ("u4", "Dev label", "h3", "dev", "skip", None, 0),
            ],
        )
        assert p._count() == reference_count(p.conn)

        # Updates: status transitions, STUCK_AFTER crossing, flags, source_hash, kind, and deletes
        p.conn.execute("UPDATE units SET status='translated', flags='[{\"code\":\"qa\"}]' WHERE uid='u1'")
        assert p._count() == reference_count(p.conn)
        p.conn.execute("UPDATE units SET attempts=?, kind='description' WHERE uid='u3'", (proj_mod.STUCK_AFTER - 1,))
        assert p._count() == reference_count(p.conn)
        p.conn.execute("UPDATE units SET status='new', attempts=? WHERE uid='u2'", (proj_mod.STUCK_AFTER,))
        assert p._count() == reference_count(p.conn)
        p.conn.execute("UPDATE units SET source='Changed source', source_hash='h_changed' WHERE uid='u2'")
        assert p._count() == reference_count(p.conn)
        p.conn.execute("DELETE FROM units WHERE uid='u4'")
        assert "skip" not in p._count()["by_status"]
        assert "dev" not in p._count()["by_kind"]
        assert p._count() == reference_count(p.conn)

        # Bulk import (>5000 rows) rebuilds stats and restores insert triggers
        entries = [
            SimpleNamespace(uid=f"bulk_{i}", version=1, text=f"Line number {i % 500}")
            for i in range(5005)
        ]
        res = p.import_source(entries_override=entries)
        assert res["added"] == 5005
        assert p._count() == reference_count(p.conn)

        # Insert triggers must be restored after bulk import
        trigs = {
            r[0]
            for r in p.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' "
                "AND name IN ('units_stats_ai', 'units_pending_ai')"
            )
        }
        assert trigs == {"units_stats_ai", "units_pending_ai"}
        p.conn.execute(
            "INSERT INTO units(uid, source, source_hash, kind, status, attempts) "
            "VALUES ('post_bulk', 'Brand new unique line', 'h_post_bulk', 'dialogue', 'new', ?)",
            (proj_mod.STUCK_AFTER,),
        )
        assert p._count() == reference_count(p.conn)

    # Project.close() after a dirty write preserves _STATS entry with version=None for max_age throttling
    proj_mod.clear_caches(folder)
    orig_count = proj_mod.Project._count
    count_calls = 0

    def tracked_count(self):
        nonlocal count_calls
        count_calls += 1
        return orig_count(self)

    monkeypatch.setattr(proj_mod.Project, "_count", tracked_count)

    with server.opened(slug) as p:
        initial = p.stats()
    assert count_calls == 1
    assert str(folder) in proj_mod._STATS

    # Perform a dirty write and close()
    with server.opened(slug) as p:
        p.conn.execute("UPDATE units SET status='translated' WHERE uid='post_bulk'")
        expected_after_write = reference_count(p.conn)

    # Entry stays in _STATS with version cleared to None
    hit = proj_mod._STATS.get(str(folder))
    assert hit is not None
    assert hit[1] is None

    # max_age > 0 caller is throttled and reuses cached stats without recomputing
    with server.opened(slug) as p:
        throttled = p.stats(max_age=30)
    assert throttled == initial
    assert count_calls == 1

    # max_age=0 caller recomputes immediately and returns fresh stats
    with server.opened(slug) as p:
        fresh = p.stats(max_age=0)
    assert fresh == expected_after_write
    assert count_calls == 2

    # Once max_age expires after another dirty write, max_age > 0 recomputes
    with server.opened(slug) as p:
        p.conn.execute("DELETE FROM units WHERE uid='post_bulk'")
        expected_after_delete = reference_count(p.conn)
    with proj_mod._STATS_LOCK:
        ts, ver, cached = proj_mod._STATS[str(folder)]
        assert ver is None
        proj_mod._STATS[str(folder)] = (ts - 10.0, ver, cached)
    with server.opened(slug) as p:
        refreshed = p.stats(max_age=2)
    assert refreshed == expected_after_delete
    assert count_calls == 3



def test_static_css_and_html_layout_a11y_regressions():
    status_css, _ = _call("GET", "/static/style.css", headers={"Host": "127.0.0.1:8765"})
    assert status_css == 200
    css = (server.STATIC_DIR / "style.css").read_text(encoding="utf-8")

    # Grid and split sibling cards reset margin-top while preserving stacked card margin
    assert ".card + .card { margin-top: 14px; }" in css
    assert ".grid > .card + .card, .split > .card + .card { margin-top: 0; }" in css

    # Shared keyboard focus-visible outline for interactive controls
    assert ":focus-visible" in css
    assert "outline: 2px solid var(--accent);" in css
    assert "outline-offset: 2px;" in css

    # Accessible log timestamp contrast (#9aa2b2 on #0f1218 -> 7.31:1)
    assert ".log .t { color: #9aa2b2;" in css
    assert ".log .t { color: #6a7385;" not in css

    # Stopped runner pill is muted without strikethrough
    line_through_rules = [line for line in css.splitlines() if "line-through" in line]
    assert line_through_rules
    assert all(".pill.stopped" not in line for line in line_through_rules)

    # Slide-over drawer for narrow viewports
    assert ".editor.drawer-open" in css

    # Collapsible mobile sidebar toggle in index.html
    status_html, body_html = _call("GET", "/", headers={"Host": "127.0.0.1:8765"})
    assert status_html == 200
    html = body_html.decode("utf-8")
    assert 'id="sidebar-body"' in html
    assert 'id="sidebar-toggle"' in html
    assert 'aria-expanded="false"' in html
    assert 'aria-controls="sidebar-body"' in html


def test_api_hardening_missing_fields_not_found_and_internal_keyerror(tmp_path, monkeypatch):
    from starlette.testclient import TestClient

    slug, _, game_dir, _ = _make_generic_project(tmp_path, monkeypatch, name="Hardening Game")
    headers = {**AUTH, "Content-Type": "application/json"}

    # install() without path returns HTTP 400 with readable message naming path for non-generic adapters
    with server.opened(slug) as p:
        monkeypatch.setattr(type(p.adapter), "install", None)
        status, body = _call(
            "POST",
            f"/api/p/{slug}/install",
            headers=headers,
            body=json.dumps({"game_dir": str(game_dir)}).encode(),
        )
    assert status == 400
    msg = json.loads(body).get("detail") or json.loads(body).get("error") or ""
    assert "path" in msg.lower()

    # validate_unit() with missing unit ID returns HTTP 404
    status, body = _call(
        "POST",
        f"/api/p/{slug}/units/999999/validate",
        headers=headers,
        body=json.dumps({"target": "Γεια"}).encode(),
    )
    assert status == 404

    # Unknown task ID returns HTTP 404 on GET and PUT file
    status, body = _call("GET", f"/api/p/{slug}/tasks/no-such-task", headers=AUTH)
    assert status == 404
    assert "no-such-task" in (json.loads(body).get("error") or "")

    status, body = _call(
        "PUT",
        f"/api/p/{slug}/tasks/no-such-task/file",
        headers=headers,
        body=json.dumps({"name": "translation.txt", "text": "x"}).encode(),
    )
    assert status == 404

    # Internal KeyError is excluded from USER_ERRORS and returns HTTP 500 without leaking raw key name
    assert KeyError not in server.USER_ERRORS

    def boom(*_args, **_kwargs):
        raise KeyError("secret_internal_key")

    monkeypatch.setattr(server.retention, "sizes", boom)
    client = TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)
    resp = client.get(f"/api/p/{slug}/storage", headers=AUTH)
    assert resp.status_code == 500
    assert "secret_internal_key" not in resp.text


def test_unit_suggest_valid_without_db_mutation(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="")
    try:
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": "api:gemini:gemini-2.5-flash", "cli_only": False})
            uid = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]

        seen_calls: list[tuple] = []

        def fake_api_call(model, prompt, stop=None, timeout=600.0, max_tokens=None, cache_static=True):
            seen_calls.append((model, prompt, timeout, max_tokens, cache_static))
            return server.api_engine.ApiReply(
                text="1| Γεια σου κόσμε",
                tokens_in=120,
                tokens_out=18,
                cached_in=0,
                cost_usd=0.00012,
                cost_unknown=False,
                seconds=0.4,
            )

        monkeypatch.setattr(server.api_engine, "available", lambda m: m == "api:gemini:gemini-2.5-flash")
        monkeypatch.setattr(server.api_engine, "call", fake_api_call)

        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["suggestion"] == "Γεια σου κόσμε"
        assert data["model"] == "api:gemini:gemini-2.5-flash"
        assert data["issues"] == []
        assert len(seen_calls) == 1
        assert seen_calls[0][2] == 45.0
        assert 256 <= seen_calls[0][3] <= 4096
        assert seen_calls[0][4] is False

        # Database units/history must not be mutated, while usage row IS recorded
        with server.opened(slug) as p:
            row = p.conn.execute("SELECT target, status FROM units WHERE id=?", (uid,)).fetchone()
            assert row["target"] is None
            assert row["status"] == "new"
            hist_count = p.conn.execute("SELECT count(*) FROM history WHERE unit_id=?", (uid,)).fetchone()[0]
            assert hist_count == 0
            u_row = p.conn.execute(
                "SELECT calls, tokens_in, tokens_out, cached_in, cost_usd FROM usage WHERE engine='api' AND model=?",
                ("api:gemini:gemini-2.5-flash",),
            ).fetchone()
            assert u_row is not None
            assert u_row["calls"] == 1
            assert u_row["tokens_in"] == 120
            assert u_row["tokens_out"] == 18
            assert u_row["cached_in"] == 0
            assert abs(u_row["cost_usd"] - 0.00012) < 1e-9
    finally:
        runner.drop(slug)


def test_unit_suggest_reports_validation_issues(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="gemini-3.8-flash-low")
    try:
        with server.opened(slug) as p:
            p.conn.execute("UPDATE units SET source=? WHERE id=1", ("Hello {name}, welcome to Baldur!",))
            p.conn.execute(
                "INSERT INTO glossary(term, translation, type, status, origin, updated_at) VALUES (?,?,?,?,?,?)",
                ("Baldur", "Μπάλντουρ", "location", "approved", "human", "2026-01-01T00:00:00Z"),
            )
            p.conn.commit()
            uid = 1

        monkeypatch.setattr(
            runner,
            "call_model",
            lambda engine, exe, model, prompt, cwd, stop, **kw: runner.Reply(
                text="1| Γεια σου, καλώς ήρθες!", tokens_in=85, tokens_out=12, cached_in=10, seconds=0.3
            ),
        )

        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["suggestion"] == "Γεια σου, καλώς ήρθες!"
        assert data["model"] == "gemini-3.8-flash-low"
        assert any(i["level"] == "error" for i in data["issues"])
        assert any("{name}" in i["msg"] or "placeholder" in i["msg"].lower() or "tag" in i["msg"].lower() for i in data["issues"])

        # CLI suggestion call must also be recorded in SQLite usage table
        with server.opened(slug) as p:
            u_row = p.conn.execute(
                "SELECT calls, tokens_in, tokens_out, cached_in FROM usage WHERE engine='antigravity' AND model=?",
                ("gemini-3.8-flash-low",),
            ).fetchone()
            assert u_row is not None
            assert u_row["calls"] == 1
            assert u_row["tokens_in"] == 85
            assert u_row["tokens_out"] == 12
            assert u_row["cached_in"] == 10
    finally:
        runner.drop(slug)


def test_unit_suggest_missing_model_cli_only_budget_and_404(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    monkeypatch.setattr(server.api_engine, "available", lambda m: False)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="")
    try:
        with server.opened(slug) as p:
            uid = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]

        # 1. Unknown unit ID -> 404
        status, _ = _call("POST", f"/api/p/{slug}/units/999999/suggest", headers=AUTH)
        assert status == 404

        # 2. No configured CLI or API model -> 400 with setup hint
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 400
        payload = json.loads(body)
        err = payload.get("detail") or payload.get("error") or ""
        assert "Settings" in err

        # 3. cli_only blocks API fallback -> 400
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": "api:gemini:gemini-2.5-flash", "cli_only": True})
        monkeypatch.setattr(server.api_engine, "available", lambda m: True)
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 400
        payload = json.loads(body)
        assert "CLI only" in (payload.get("detail") or payload.get("error") or "")

        # 4. Budget cap blocks API fallback -> 400
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": "api:gemini:gemini-2.5-flash", "cli_only": False})
        monkeypatch.setattr(
            runner,
            "budget_status",
            lambda conn, s: {"blocked": True, "scope": "day", "reason": "Daily API budget cap reached ($1.00 / $1.00)."},
        )
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 400
        payload = json.loads(body)
        assert "Daily API budget cap reached" in (payload.get("detail") or payload.get("error") or "")
    finally:
        runner.drop(slug)


def test_unit_suggest_exact_tm_fast_path_project_and_shared_tm(tmp_path: Path, monkeypatch):
    from localie.core.project import text_hash

    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="")
    api_calls: list = []
    cli_calls: list = []

    def fail_api(*a, **kw):
        api_calls.append((a, kw))
        raise AssertionError("API should not be called on exact TM hit")

    def fail_cli(*a, **kw):
        cli_calls.append((a, kw))
        raise AssertionError("CLI should not be called on exact TM hit")

    monkeypatch.setattr(server.api_engine, "call", fail_api)
    monkeypatch.setattr(runner, "call_model", fail_cli)
    try:
        with server.opened(slug) as p:
            h_same = text_hash("Open the gate now.")
            h_tmdb = text_hash("Close the gate now.")
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status, target, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("u_src_reviewed", 1, "Open the gate now.", h_same, "dialogue", "reviewed", "Άνοιξε την πύλη τώρα.", "2026-01-02T00:00:00Z"),
            )
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status, target, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("u_src_trans", 1, "Open the gate now.", h_same, "dialogue", "translated", "Παλιά μετάφραση.", "2026-01-03T00:00:00Z"),
            )
            uid_local = p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status) VALUES (?,?,?,?,?,?)",
                ("u_new_local", 1, "Open the gate now.", h_same, "dialogue", "new"),
            ).lastrowid
            uid_shared = p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, status) VALUES (?,?,?,?,?,?)",
                ("u_new_shared", 1, "Close the gate now.", h_tmdb, "dialogue", "new"),
            ).lastrowid
            p.conn.commit()

            # Populate shared tm.db with an exact match for u_new_shared
            tm_path = server.tm.tm_db_path(p)
            src_lang, tgt_code = server.tm.project_lang_pair(p)
            with server.db.pooled(tm_path, initialize=False) as tconn:
                server.tm.init_tm(tconn)
                tconn.execute(
                    "INSERT INTO tm_entries(source_lang, target_code, source_hash, source, target, project_slug, origin, status, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (src_lang, tgt_code, h_tmdb, "Close the gate now.", "Κλείσε την πύλη τώρα.", "other-game", "human", "reviewed", "2026-01-02T00:00:00Z"),
                )
                tconn.commit()

        # 1. In-project exact TM hit prefers 'reviewed' over 'translated' and makes zero LLM calls
        status, body = _call("POST", f"/api/p/{slug}/units/{uid_local}/suggest", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["model"] == "tm"
        assert data["suggestion"] == "Άνοιξε την πύλη τώρα."
        assert data["issues"] == []
        assert api_calls == [] and cli_calls == []

        # 2. Shared tm.db exact TM hit makes zero LLM calls
        status, body = _call("POST", f"/api/p/{slug}/units/{uid_shared}/suggest", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["model"] == "tm"
        assert data["suggestion"] == "Κλείσε την πύλη τώρα."
        assert data["issues"] == []
        assert api_calls == [] and cli_calls == []

        # 3. When unit's current target already equals the TM candidate, skip TM and call the LLM
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": "api:gemini:gemini-2.5-flash", "cli_only": False})
            p.conn.execute(
                "UPDATE units SET target=?, status='translated' WHERE id=?",
                ("Κλείσε την πύλη τώρα.", uid_shared),
            )
            p.conn.commit()

        llm_calls: list = []

        def fake_api(model, prompt, stop=None, timeout=600.0, max_tokens=None, cache_static=True):
            llm_calls.append((model, prompt, max_tokens, cache_static))
            return server.api_engine.ApiReply(text="1| Σφράγισε την πύλη αμέσως.", tokens_in=50, tokens_out=10)

        monkeypatch.setattr(server.api_engine, "available", lambda m: True)
        monkeypatch.setattr(server.api_engine, "call", fake_api)

        status, body = _call("POST", f"/api/p/{slug}/units/{uid_shared}/suggest", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["model"] == "api:gemini:gemini-2.5-flash"
        assert data["suggestion"] == "Σφράγισε την πύλη αμέσως."
        assert len(llm_calls) == 1
    finally:
        runner.drop(slug)


def test_unit_suggest_compact_prompt_and_deduplicated_around_examples(tmp_path: Path, monkeypatch):
    from localie.core.project import text_hash

    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="")
    try:
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": "api:anthropic:claude-sonnet-4-5", "cli_only": False})
            neighbor_src = "Beware the silver dragon guardian near the ancient tower."
            target_src = "Watch out for the silver dragon guardian inside the tower."
            p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, status, target) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                ("dlg_1", 1, neighbor_src, text_hash(neighbor_src), "dialogue", "sec_tower", 1, "translated",
                 "Πρόσεχε τον ασημένιο δράκο φύλακα κοντά στον αρχαίο πύργο."),
            )
            uid = p.conn.execute(
                "INSERT INTO units(uid, version, source, source_hash, kind, grp, ord, status) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ("dlg_2", 1, target_src, text_hash(target_src), "dialogue", "sec_tower", 2, "new"),
            ).lastrowid
            p.conn.commit()

        captured: list = []

        def fake_api(model, prompt, stop=None, timeout=600.0, max_tokens=None, cache_static=True):
            captured.append((model, prompt, max_tokens, cache_static))
            return server.api_engine.ApiReply(text="1| Πρόσεχε τον ασημένιο δράκο φύλακα μέσα στον πύργο.", tokens_in=90, tokens_out=15)

        monkeypatch.setattr(server.api_engine, "available", lambda m: True)
        monkeypatch.setattr(server.api_engine, "call", fake_api)

        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 200
        assert len(captured) == 1
        _, prompt, max_tokens, cache_static = captured[0]
        assert isinstance(prompt, server.prompts.PromptParts)
        assert max_tokens == 256
        assert cache_static is False

        # Only the dialogue note from KIND_NOTES, no + term instructions
        assert server.tasks.KIND_NOTES["dialogue"] in prompt.static
        for other in ("name", "rules", "description", "narration", "book"):
            assert server.tasks.KIND_NOTES[other] not in prompt.static
        assert "+ term |" not in prompt.static

        # Neighbor line appears in around context, never duplicated in examples
        assert neighbor_src in prompt.dynamic
        assert "## Lines translated earlier" not in prompt.dynamic
    finally:
        runner.drop(slug)


def test_unit_suggest_unpriced_budget_rejection_and_concurrent_reservations(tmp_path: Path, monkeypatch):
    import concurrent.futures
    import threading
    import pytest

    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    monkeypatch.setattr(server.api_engine, "available", lambda m: True)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="")
    try:
        with server.opened(slug) as p:
            uid = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]
            # 1. Unpriced API model rejected when budget_cost_project > 0
            p.update_settings({
                "api_fallbacks": "api:openai:custom-unpriced-model",
                "cli_only": False,
                "budget_cost_project": 1.0,
            })

        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 400
        err = json.loads(body).get("detail") or ""
        assert "price" in err.lower() or "budget" in err.lower()

        # 2. Concurrent requests respect _reserve_api_budget() and release reservations in finally
        with server.opened(slug) as p:
            p.update_settings({
                "api_fallbacks": "api:gemini:gemini-2.5-flash",
                "cli_only": False,
                "budget_cost_project": 0.0,
                "budget_tokens_day": 1500,
                "budget_tokens_project": 0,
            })
            folder = p.folder

        entered = threading.Event()
        release = threading.Event()

        def slow_api(model, prompt, stop=None, timeout=600.0, max_tokens=None, cache_static=True):
            entered.set()
            release.wait(timeout=5.0)
            return server.api_engine.ApiReply(text="1| Γεια", tokens_in=100, tokens_out=10, cost_usd=0.0001)

        monkeypatch.setattr(server.api_engine, "call", slow_api)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_call, "POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
            assert entered.wait(timeout=5.0)
            # Second concurrent request should be blocked by in-flight reservation headroom
            s2, b2 = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
            assert s2 == 400
            assert "reserved" in (json.loads(b2).get("detail") or "").lower()
            release.set()
            s1, _ = f1.result(timeout=5.0)
            assert s1 == 200

        # Reservation must be released after completion
        rn = runner.get(folder)
        assert rn._reserved_spend()["in_flight"] == 0

        # Reservation must also be released if api_engine.call raises
        def boom_api(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(server.api_engine, "call", boom_api)
        with pytest.raises(RuntimeError):
            rn.call_single("hello", cwd=folder, max_tokens=256, cache_static=False)
        assert rn._reserved_spend()["in_flight"] == 0
    finally:
        runner.drop(slug)


def test_unit_suggest_default_empty_cli_model_and_cli_first_priority(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["claude"] if eng == "claude" else None)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="")
    try:
        with server.opened(slug) as p:
            p.update_settings({"cli_only": True, "api_fallbacks": ""})
            uid = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]
            folder = p.folder

        rn = runner.get(folder)
        rn.config.update(engine="claude", model="", fallback_models=[])
        assert rn._models("translate", p.settings) == [""]

        cli_calls: list[tuple[str, list[str], str]] = []
        api_calls: list[str] = []

        def fake_cli_call(engine, exe, model, prompt, cwd, stop, **kw):
            cli_calls.append((engine, list(exe), model))
            return runner.Reply(text="1| Γεια σου από CLI", tokens_in=12, tokens_out=6, seconds=0.05)

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            api_calls.append(model)
            return server.api_engine.ApiReply(text="1| Από API")

        monkeypatch.setattr(runner, "call_model", fake_cli_call)
        monkeypatch.setattr(server.api_engine, "available", lambda m: True)
        monkeypatch.setattr(server.api_engine, "call", fake_api_call)

        # 1. CLI-only project with default empty CLI model "" succeeds instead of HTTP 400
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["suggestion"] == "Γεια σου από CLI"
        assert data["model"] == "default"
        assert cli_calls == [("claude", ["claude"], "")]
        assert api_calls == []

        # 2. With API fallback also configured, CLI model "" is still used first without touching paid API
        with server.opened(slug) as p:
            p.update_settings({"cli_only": False, "api_fallbacks": "api:gemini:gemini-2.5-flash"})
        status2, body2 = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status2 == 200
        assert json.loads(body2)["suggestion"] == "Γεια σου από CLI"
        assert len(cli_calls) == 2
        assert api_calls == []
    finally:
        runner.drop(slug)


def test_unit_suggest_enforces_usage_logging_unpriced_cap_reservations_and_pauses(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "antigravity_models", lambda force=False: [])
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    slug, _, _, _ = _make_generic_project(tmp_path, monkeypatch, model="")
    try:
        priced = "api:gemini:gemini-2.5-flash"
        unpriced = "api:openai:deepseek-chat"
        with server.opened(slug) as p:
            p.update_settings({
                "cli_only": False,
                "api_fallbacks": priced,
                "budget_cost_project": 1.0,
            })
            uid = p.conn.execute("SELECT id FROM units LIMIT 1").fetchone()["id"]
            folder = p.folder

        monkeypatch.setattr(server.api_engine, "available", lambda m: True)
        api_calls: list[str] = []

        def fake_api_call(model, prompt, stop=None, timeout=600.0):
            api_calls.append(model)
            return server.api_engine.ApiReply(
                text="1| Μετάφραση API",
                tokens_in=120,
                tokens_out=45,
                cached_in=30,
                cost_usd=0.0042,
                cost_unknown=False,
                seconds=0.12,
            )

        monkeypatch.setattr(server.api_engine, "call", fake_api_call)

        # 1. Completed inline API suggestion records exact tokens & USD cost in SQLite usage and updates session
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 200
        assert json.loads(body)["suggestion"] == "Μετάφραση API"
        rn = runner.get(folder)
        assert rn.session["calls"] == 1
        assert rn.session["tokens_in"] == 120
        assert rn.session["tokens_out"] == 45
        assert rn.session["cached_in"] == 30
        assert abs(rn.session["cost_usd"] - 0.0042) < 1e-9
        assert rn._reserved_spend()["in_flight"] == 0
        with server.opened(slug) as p:
            row = p.conn.execute(
                "SELECT engine, model, calls, tokens_in, tokens_out, cached_in, cost_usd, unpriced_tokens "
                "FROM usage WHERE engine='api' AND model=?",
                (priced,),
            ).fetchone()
            assert row is not None
            assert row["calls"] == 1
            assert row["tokens_in"] == 120
            assert row["tokens_out"] == 45
            assert row["cached_in"] == 30
            assert abs(row["cost_usd"] - 0.0042) < 1e-9
            assert row["unpriced_tokens"] == 0

        # 2. Unpriced API model is blocked when budget_cost_project > 0 with standard unpriced-cap message
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": unpriced, "budget_cost_project": 0.50})
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 400
        err = (json.loads(body).get("detail") or json.loads(body).get("error") or "")
        assert "Blocked unpriced API model" in err
        assert unpriced in err
        assert len(api_calls) == 1

        # 3. Active in-flight reservation saturating configured token cap rejects with HTTP 400 (fail-fast)
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": priced, "budget_cost_project": 0.0, "budget_tokens_project": 500})
        res_id, reason, saturated = rn._reserve_api_budget(priced, "in-flight batch prompt")
        assert res_id is not None and reason == "" and saturated is False
        try:
            status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
            assert status == 400
            err = (json.loads(body).get("detail") or json.loads(body).get("error") or "")
            assert "reserved" in err.lower()
            assert len(api_calls) == 1
        finally:
            rn._release_api_reservation(res_id)

        # 4. Paused CLI model in self.pauses is skipped so inline suggestion fails over to next available model
        monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)
        with server.opened(slug) as p:
            p.update_settings({"api_fallbacks": priced, "budget_tokens_project": 0, "budget_cost_project": 0.0})
        rn.config.update(engine="antigravity", model="gemini-cli-1", fallback_models=[])
        rn._pause("gemini-cli-1", 600, "quota exhausted")
        status, body = _call("POST", f"/api/p/{slug}/units/{uid}/suggest", headers=AUTH)
        assert status == 200
        assert json.loads(body)["model"] == priced
        assert len(api_calls) == 2
    finally:
        runner.drop(slug)


def test_runner_endpoint_ignores_failed_zero_token_unpriced_usage(tmp_path: Path, monkeypatch):
    from localie.core import db

    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Unpriced Zero Token Game")
    try:
        status, _ = _call(
            "PUT",
            f"/api/p/{slug}/settings",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({
                "api_fallbacks": "api:openai:custom-unlisted, api:openai:gpt-5-mini",
                "budget_cost_project": 5.0,
            }).encode("utf-8"),
        )
        assert status == 200

        # A failed zero-token call on an unpriced model must not block priced fallbacks
        with db.pooled(folder / "localie.db") as conn:
            db.add_usage(
                conn,
                "api",
                "api:openai:custom-unlisted",
                calls=1,
                failures=1,
                tokens_in=0,
                tokens_out=0,
                cost_usd=0.0,
            )
        status, body = _call("GET", f"/api/p/{slug}/runner", headers=AUTH)
        assert status == 200
        info = json.loads(body)
        assert info["budget"]["blocked"] is False
        assert info["budget"]["has_unknown_cost"] is False
        assert info["usage"]["api"]["has_unknown_cost"] is False
        assert info["usage"]["api"]["today_has_unknown_cost"] is False

        # A subsequent successful zero-token call on the unpriced model fails closed
        with db.pooled(folder / "localie.db") as conn:
            db.add_usage(
                conn,
                "api",
                "api:openai:custom-unlisted",
                calls=1,
                failures=0,
                tokens_in=0,
                tokens_out=0,
                cost_usd=0.0,
            )
        status, body = _call("GET", f"/api/p/{slug}/runner", headers=AUTH)
        assert status == 200
        info_blocked = json.loads(body)
        assert info_blocked["budget"]["blocked"] is True
        assert info_blocked["budget"]["has_unknown_cost"] is True
        assert info_blocked["usage"]["api"]["has_unknown_cost"] is True
        assert info_blocked["usage"]["api"]["today_has_unknown_cost"] is True
    finally:
        runner.drop(slug)


