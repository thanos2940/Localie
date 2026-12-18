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
    disconnected = asyncio.Event()

    async def receive():
        nonlocal done
        if not done:
            done = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            disconnected.set()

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


def test_antigravity_models_does_not_cache_empty_output(monkeypatch):
    monkeypatch.setattr(runner, "_MODELS_CACHE", None)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["agy"] if eng == "antigravity" else None)

    outputs = [
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout="no tab separator here\n", stderr=""),
        SimpleNamespace(returncode=0, stdout="live-flash-1\tLive Flash 1\n", stderr=""),
    ]
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return outputs[len(calls) - 1]

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Empty stdout on exit code 0 must NOT populate _MODELS_CACHE
    assert runner.antigravity_models() == []
    assert runner._MODELS_CACHE is None
    assert len(calls) == 1

    # Non-tab-separated output also must NOT populate _MODELS_CACHE
    assert runner.antigravity_models() == []
    assert runner._MODELS_CACHE is None
    assert len(calls) == 2

    # Next call retries immediately and caches once a valid model is parsed
    models = runner.antigravity_models()
    assert models == [{"id": "live-flash-1", "name": "Live Flash 1"}]
    assert runner._MODELS_CACHE is not None
    assert len(calls) == 3

    # Subsequent call uses the cache
    assert runner.antigravity_models() == models
    assert len(calls) == 3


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


def test_guide_statuses_new_saved_and_legacy(tmp_path: Path, monkeypatch):
    slug, folder, _, _ = _make_generic_project(tmp_path, monkeypatch, name="Guide State Game")
    try:
        # Newly created project starts with starter templates, backward-compatible *_ready=True
        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        assert status == 200
        pipe = json.loads(body)["pipeline"]
        assert pipe["context_status"] == "template"
        assert pipe["style_status"] == "template"
        assert pipe["context_ready"] is True
        assert pipe["style_ready"] is True

        # Saving an edit to context_guide marks it customized
        status, _ = _call(
            "PUT",
            f"/api/p/{slug}/docs/context_guide",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"text": "# Custom Context\n\nDark fantasy RPG."}).encode("utf-8"),
        )
        assert status == 200
        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        pipe = json.loads(body)["pipeline"]
        assert pipe["context_status"] == "customized"
        assert pipe["style_status"] == "template"
        assert pipe["context_ready"] is True

        # Saving blank text marks it empty and *_ready=False
        status, _ = _call(
            "PUT",
            f"/api/p/{slug}/docs/style_rules",
            headers={**AUTH, "Content-Type": "application/json"},
            body=json.dumps({"text": "   "}).encode("utf-8"),
        )
        assert status == 200
        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        pipe = json.loads(body)["pipeline"]
        assert pipe["style_status"] == "empty"
        assert pipe["style_ready"] is False

        # Legacy project without stored metadata falls back gracefully
        cfg_path = folder / "project.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg.pop("context_status", None)
        cfg.pop("style_status", None)
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        (folder / "style_rules.md").write_text("<!-- localie:default-style -->\n- Rule 1", encoding="utf-8")

        status, body = _call("GET", f"/api/p/{slug}", headers=AUTH)
        pipe = json.loads(body)["pipeline"]
        assert pipe["context_status"] == "customized"
        assert pipe["style_status"] == "template"
    finally:
        runner.drop(slug)


def test_fonts_endpoint_reports_unverified_verified_and_incompatible(tmp_path: Path, monkeypatch):
    from localie.core import fontfix
    from localie.scan import fonts as fontscan

    slug, _, game_dir, _ = _make_generic_project(tmp_path, monkeypatch, name="Font Status Game")
    try:
        # No font files in game_dir -> unverified
        status, body = _call("GET", f"/api/p/{slug}/fonts", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["font_check_status"] == "unverified"
        assert data["checked_count"] == 0
        assert data["fonts"] == []

        # Drop a Greek-capable font from Localie's library -> verified
        fonts_dir = game_dir / "fonts"
        fonts_dir.mkdir(parents=True, exist_ok=True)
        (fonts_dir / "NotoSans.ttf").write_bytes(fontfix.font_bytes("noto-sans-regular"))

        status, body = _call("GET", f"/api/p/{slug}/fonts", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["font_check_status"] == "verified"
        assert data["checked_count"] == 1
        assert data["fonts"] == []

        # Simulate incompatible font coverage -> incompatible
        monkeypatch.setattr(fontscan, "coverage", lambda data, script: 0.1)
        status, body = _call("GET", f"/api/p/{slug}/fonts", headers=AUTH)
        assert status == 200
        data = json.loads(body)
        assert data["font_check_status"] == "incompatible"
        assert data["checked_count"] == 1
        assert len(data["fonts"]) == 1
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
        assert after["origin"] == "human"
        assert len(after["history"]) == 3
        assert after["history"][0]["target"] == "Γεια σου κόσμε"
        assert after["history"][0]["origin"] == "human"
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

        # /runner exposes usage.budget, usage.api, and estimate
        status, body = _call("GET", f"/api/p/{slug}/runner", headers=AUTH)
        assert status == 200
        info = json.loads(body)
        assert info["budget"]["limits"] == {
            "tokens_day": 50000,
            "tokens_project": 250000,
            "cost_project": 2.5,
        }
        assert info["usage"]["api"]["project_cost"] == 0.0
        assert info["estimate"]["unique_left"] == 1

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
