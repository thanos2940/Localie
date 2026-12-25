"""Unit tests for standardized export outcomes and font scan diagnostics across all surfaces."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from localie.cli import main as cli_main
from localie.core import db, fontfix, gamefiles, gamefolder
from localie.core.project import Project
from localie.server import app as server_app
from localie.server import runner as runner_mod
from localie.server.runner import Runner

from .fixtures import make_game


def _make_two_file_generic_project(tmp_path: Path, monkeypatch) -> tuple[Project, Path, Path, Path]:
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server_app, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner_mod, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "game"
    loc = game_dir / "Localization"
    loc.mkdir(parents=True)
    a_path = loc / "english_a.json"
    b_path = loc / "english_b.json"
    a_path.write_text(
        json.dumps({"greet": "Hello world", "play": "Play game", "opt": "Options"}, indent=2),
        encoding="utf-8",
    )
    b_path.write_text(
        json.dumps({"bye": "Goodbye world", "quit": "Exit game", "save": "Save progress"}, indent=2),
        encoding="utf-8",
    )

    resources = [
        {
            "id": "r_a",
            "path": "Localization/english_a.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 3,
        },
        {
            "id": "r_b",
            "path": "Localization/english_b.json",
            "format": "json",
            "install": "replace",
            "options": {},
            "strings": 3,
        },
    ]
    res = gamefolder.create_project(
        "OutcomeGame", "Greek", "el", str(game_dir), resources, "OutcomeGame", {"id": "custom"}
    )
    p = Project(projects_dir / res["slug"])
    with db.Tx(p.conn):
        p.conn.execute("UPDATE units SET target='Γεια σου κόσμε', status='translated' WHERE source='Hello world'")
        p.conn.execute("UPDATE units SET target='Αντίο κόσμε', status='translated' WHERE source='Goodbye world'")
    return p, game_dir, a_path, b_path


def _api_client() -> TestClient:
    return TestClient(
        server_app.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": server_app.API_TOKEN},
    )


def _wait_job(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200
        data = r.json()
        if data["status"] in ("done", "error"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")


# ---- 1. Core export outcome contract (gamefolder & gamefiles) ------------------------------------

def test_gamefolder_export_outcomes_ok_partial_failed_and_failed_retry(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    try:
        # 1) Clean ok export
        ok_res = gamefolder.export(p)
        assert ok_res["status"] == "ok"
        assert ok_res["problems"] == []
        assert ok_res["written_files"] == ["Localization/english_a.json", "Localization/english_b.json"]
        assert ok_res["destination"] == "Localization/english_a.json, Localization/english_b.json"
        assert set(ok_res["files"].keys()) == {"Localization/english_a.json", "Localization/english_b.json"}
        assert "pending" in ok_res and "counts" in ok_res and "fonts_applied" in ok_res

        # 2) Partial export: modify english_b.json externally so english_a.json writes and english_b.json fails
        b_path.write_text(json.dumps({"bye": "Modified externally"}), encoding="utf-8")
        partial_res = gamefolder.export(p)
        assert partial_res["status"] == "partial"
        assert partial_res["written_files"] == ["Localization/english_a.json"]
        assert partial_res["destination"] == "Localization/english_a.json"
        assert len(partial_res["problems"]) == 1
        assert "Localization/english_b.json" in partial_res["problems"][0]

        # 3) Failed retry after earlier successful export: modify english_a.json externally too -> 0 current-run writes
        a_path.write_text(json.dumps({"greet": "Modified externally"}), encoding="utf-8")
        failed_res = gamefolder.export(p)
        assert failed_res["status"] == "failed"
        assert failed_res["written_files"] == []
        assert failed_res["destination"] == str(game_dir)
        assert len(failed_res["problems"]) == 2
        # Cumulative checkpoint files are preserved even though current-run written_files is empty
        assert set(failed_res["files"].keys()) == {"Localization/english_a.json", "Localization/english_b.json"}
    finally:
        p.close()
        db.close_all_pools()


def test_gamefiles_single_file_export_includes_normalized_contract(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    game = make_game(tmp_path / "Baldurs Gate 3")
    live = game / "Data" / "Localization" / "English.pak"
    p = Project.create("BG3 Outcome", "bg3", "Greek", "el", source_path=str(live))
    try:
        p.import_source()
        p.update_settings({"game_dir": str(game)})
        p.conn.execute("UPDATE units SET target='Ελληνικά ' || id, status='translated' WHERE status='new'")
        res = gamefiles.export_to_game(p)
        assert res["status"] == "ok"
        assert res["path"] == str(live)
        assert res["destination"] == str(live)
        assert res["written_files"] == [str(live)]
        assert res["problems"] == []
    finally:
        p.close()
        db.close_all_pools()


# ---- 2. CLI: localie export & localie auto --export ----------------------------------------------

def test_cli_export_generic_ok_partial_and_failed(tmp_path: Path, monkeypatch, capsys):
    p, game_dir, a_path, b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    slug = p.slug
    p.close()
    try:
        # ok: no KeyError, prints destination, exits 0
        cli_main(["export", "-p", slug])
        captured = capsys.readouterr()
        assert "Localization/english_a.json" in captured.out
        assert captured.err == ""

        # partial: prints problem to stderr, exits non-zero
        b_path.write_text(json.dumps({"bye": "External edit"}), encoding="utf-8")
        with pytest.raises(SystemExit) as exc_partial:
            cli_main(["export", "-p", slug])
        assert exc_partial.value.code != 0
        captured = capsys.readouterr()
        assert "Localization/english_b.json" in captured.err
        assert "Partially exported" in captured.err

        # failed: prints problems to stderr, exits non-zero
        a_path.write_text(json.dumps({"greet": "External edit"}), encoding="utf-8")
        with pytest.raises(SystemExit) as exc_failed:
            cli_main(["export", "-p", slug])
        assert exc_failed.value.code != 0
        captured = capsys.readouterr()
        assert "Localization/english_a.json" in captured.err
        assert "Localization/english_b.json" in captured.err
        assert "Export failed" in captured.err
    finally:
        db.close_all_pools()


def test_cli_auto_export_ok_partial_and_failed(tmp_path: Path, monkeypatch, capsys):
    p, game_dir, a_path, b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    p.close()
    try:
        # ok
        cli_main(["auto", str(game_dir), "--no-run", "--export"])
        captured = capsys.readouterr()
        assert "Exported" in captured.out
        assert "Localization/english_a.json" in captured.out
        assert "Export problem" not in captured.err
        assert "Export failed" not in captured.err

        # partial
        b_path.write_text(json.dumps({"bye": "External edit"}), encoding="utf-8")
        with pytest.raises(SystemExit) as exc_partial:
            cli_main(["auto", str(game_dir), "--no-run", "--export"])
        assert exc_partial.value.code != 0
        captured = capsys.readouterr()
        assert "Localization/english_b.json" in captured.err

        # failed
        a_path.write_text(json.dumps({"greet": "External edit"}), encoding="utf-8")
        with pytest.raises(SystemExit) as exc_failed:
            cli_main(["auto", str(game_dir), "--no-run", "--export"])
        assert exc_failed.value.code != 0
        captured = capsys.readouterr()
        assert "Export failed" in captured.err
        assert "Localization/english_a.json" in captured.err
    finally:
        db.close_all_pools()


# ---- 3. Runner._export ---------------------------------------------------------------------------

def test_runner_export_respects_status_and_unexported(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    folder = p.folder
    p.close()
    try:
        r = Runner(folder)

        # 1) failed export: unexported stays unchanged, logs error (no ok)
        a_path.unlink()
        b_path.unlink()
        r.unexported = 10
        r._export(pending=10, final=False)
        assert r.unexported == 10
        assert r.log_lines[-1]["level"] == "error"
        assert "Export failed" in r.log_lines[-1]["text"]
        assert not any(e["level"] == "ok" for e in r.log_lines)

        # Restore english_a.json only -> partial export: unexported decremented, logs warn (no ok)
        a_path.write_text(
            json.dumps({"greet": "Hello world", "play": "Play game", "opt": "Options"}, indent=2),
            encoding="utf-8",
        )
        r.log_lines.clear()
        r.unexported = 10
        r._export(pending=10, final=False)
        assert r.unexported == 0
        assert r.log_lines[-1]["level"] == "warn"
        assert not any(e["level"] == "ok" for e in r.log_lines)

        # Restore english_b.json too -> ok export: unexported decremented, logs ok
        b_path.write_text(
            json.dumps({"bye": "Goodbye world", "quit": "Exit game", "save": "Save progress"}, indent=2),
            encoding="utf-8",
        )
        r.log_lines.clear()
        r.unexported = 7
        r._export(pending=7, final=False)
        assert r.unexported == 0
        assert r.log_lines[-1]["level"] == "ok"
        assert "Exported to the game" in r.log_lines[-1]["text"]
    finally:
        db.close_all_pools()


def test_runner_export_handles_project_open_failure(tmp_path: Path, monkeypatch):
    p, _game_dir, _a_path, _b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    folder = p.folder
    p.close()
    try:
        r = Runner(folder)
        r.log_lines.clear()
        r.unexported = 5
        r.last_export = 0.0

        def boom(_folder):
            raise RuntimeError("project open boom")

        monkeypatch.setattr(runner_mod, "Project", boom)

        r._export(pending=5, final=True)

        assert r.unexported == 5
        assert r.last_export > 0.0
        assert r.log_lines[-1]["level"] == "error"
        assert "Export failed: project open boom" in r.log_lines[-1]["text"]
    finally:
        db.close_all_pools()


# ---- 4. Server API: POST /api/p/{slug}/game/export & GET /api/p/{slug}/fonts ---------------------

def test_api_manual_export_preserves_unexported_on_failed(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    slug = p.slug
    folder = p.folder
    p.close()
    try:
        client = _api_client()
        r_inst = runner_mod.get(folder)

        # Make both files missing so export fails with 0 written files
        a_path.unlink()
        b_path.unlink()
        r_inst.unexported = 12
        resp = client.post(f"/api/p/{slug}/game/export", json={})
        assert resp.status_code == 200
        job = _wait_job(client, resp.json()["job"])
        assert job["status"] == "done"
        assert job["result"]["status"] == "failed"
        assert job["result"]["written_files"] == []
        assert r_inst.unexported == 12

        # Restore one file -> partial export clears unexported
        a_path.write_text(
            json.dumps({"greet": "Hello world", "play": "Play game", "opt": "Options"}, indent=2),
            encoding="utf-8",
        )
        resp2 = client.post(f"/api/p/{slug}/game/export", json={})
        assert resp2.status_code == 200
        job2 = _wait_job(client, resp2.json()["job"])
        assert job2["status"] == "done"
        assert job2["result"]["status"] == "partial"
        assert job2["result"]["written_files"] == ["Localization/english_a.json"]
        assert r_inst.unexported == 0
    finally:
        runner_mod._RUNNERS.pop(folder.resolve(), None)
        db.close_all_pools()


def test_api_fonts_scan_status_complete_partial_and_failed(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    slug = p.slug
    p.close()
    try:
        client = _api_client()

        # 1) Clean scan -> complete
        monkeypatch.setattr(fontfix, "scan_project_fonts", lambda proj, diagnostics=None: [])
        r = client.get(f"/api/p/{slug}/fonts")
        assert r.status_code == 200
        body = r.json()
        assert body["scan_status"] == "complete"
        assert body["diagnostics"] == []
        assert body["fonts"] == []

        # 2) Archive read error with no fonts -> failed
        def _failed_scan(proj, diagnostics=None):
            if diagnostics is not None:
                diagnostics.append({
                    "code": "archive_read_error",
                    "message": "Could not open Unity asset resources.assets: corrupt header",
                    "path": "Game_Data/resources.assets",
                })
            return []

        monkeypatch.setattr(fontfix, "scan_project_fonts", _failed_scan)
        r = client.get(f"/api/p/{slug}/fonts")
        assert r.status_code == 200
        body = r.json()
        assert body["scan_status"] == "failed"
        assert len(body["diagnostics"]) == 1
        assert body["diagnostics"][0]["code"] == "archive_read_error"

        # 3) Missing UnityPy with no fonts -> failed
        def _missing_unitypy(proj, diagnostics=None):
            if diagnostics is not None:
                diagnostics.append({
                    "code": "missing_unitypy",
                    "message": "UnityPy is not installed; Unity asset fonts were not scanned",
                })
            return []

        monkeypatch.setattr(fontfix, "scan_project_fonts", _missing_unitypy)
        r = client.get(f"/api/p/{slug}/fonts")
        assert r.status_code == 200
        assert r.json()["scan_status"] == "failed"

        # 4) Diagnostics present AND fonts found -> partial
        def _partial_scan(proj, diagnostics=None):
            if diagnostics is not None:
                diagnostics.append({
                    "code": "archive_read_error",
                    "message": "Could not read archive broken.pak: bad magic",
                    "path": "Paks/broken.pak",
                })
            return [{
                "key": "fonts/ui.ttf",
                "path": "fonts/ui.ttf",
                "member": "",
                "container": "",
                "install": "replace",
                "name": "UI",
                "coverage": 0.0,
                "size": 1024,
                "engine_fallback": False,
            }]

        monkeypatch.setattr(fontfix, "scan_project_fonts", _partial_scan)
        r = client.get(f"/api/p/{slug}/fonts")
        assert r.status_code == 200
        body = r.json()
        assert body["scan_status"] == "partial"
        assert len(body["fonts"]) == 1
        assert len(body["diagnostics"]) == 1

        # 5) Truncated scan with no missing fonts -> partial
        def _truncated_scan(proj, diagnostics=None):
            if diagnostics is not None:
                diagnostics.append({
                    "code": "truncated",
                    "message": "Loose font scan truncated at 80 fonts; additional fonts were not scanned",
                })
            return []

        monkeypatch.setattr(fontfix, "scan_project_fonts", _truncated_scan)
        r = client.get(f"/api/p/{slug}/fonts")
        assert r.status_code == 200
        assert r.json()["scan_status"] == "partial"
    finally:
        db.close_all_pools()


def test_api_fonts_match_surfaces_diagnostics_and_guards_prepared_cache(tmp_path: Path, monkeypatch):
    p, game_dir, a_path, b_path = _make_two_file_generic_project(tmp_path, monkeypatch)
    slug = p.slug
    folder = p.folder
    p.close()
    try:
        client = _api_client()
        monkeypatch.setattr(runner_mod, "engine_command", lambda e: None)

        def _read_prepared():
            proj = Project(folder)
            try:
                return db.get_meta(proj.conn, fontfix.PREPARED_META_KEY)
            finally:
                proj.close()

        # 1) Failed scan -> scan_status="failed", diagnostics present, PREPARED_META_KEY unset
        def _failed_scan(proj, progress=lambda m: None, diagnostics=None):
            if diagnostics is not None:
                diagnostics.append({
                    "code": "archive_read_error",
                    "message": "Could not open broken.pak: bad magic",
                    "path": "Paks/broken.pak",
                })
            return []

        monkeypatch.setattr(fontfix, "scan_project_fonts", _failed_scan)
        resp = client.post(f"/api/p/{slug}/fonts/match")
        assert resp.status_code == 200
        job = _wait_job(client, resp.json()["job"])
        assert job["status"] == "done"
        res = job["result"]
        assert res["scan_status"] == "failed"
        assert res["count"] == 0
        assert res["matched"] == {}
        assert res["used_ai"] is False
        assert res["model"] == ""
        assert len(res["diagnostics"]) == 1
        assert res["diagnostics"][0]["code"] == "archive_read_error"
        assert _read_prepared() is None

        # 2) Partial scan -> replacements saved, scan_status="partial", PREPARED_META_KEY still unset
        def _partial_scan(proj, progress=lambda m: None, diagnostics=None):
            if diagnostics is not None:
                diagnostics.append({
                    "code": "unreadable_font",
                    "message": "Could not parse font cmap for broken.ttf",
                    "path": "fonts/broken.ttf",
                })
            return [{
                "key": "fonts/ui.ttf",
                "path": "fonts/ui.ttf",
                "member": "",
                "container": "",
                "install": "replace",
                "name": "UI",
                "coverage": 0.0,
                "size": 1024,
                "engine_fallback": False,
            }]

        monkeypatch.setattr(fontfix, "scan_project_fonts", _partial_scan)
        resp2 = client.post(f"/api/p/{slug}/fonts/match")
        assert resp2.status_code == 200
        job2 = _wait_job(client, resp2.json()["job"])
        assert job2["status"] == "done"
        res2 = job2["result"]
        assert res2["scan_status"] == "partial"
        assert res2["count"] == 1
        assert "fonts/ui.ttf" in res2["matched"]
        assert len(res2["diagnostics"]) == 1
        assert res2["diagnostics"][0]["code"] == "unreadable_font"
        assert _read_prepared() is None

        # 3) Clean recovered scan -> scan_status="complete", diagnostics=[], PREPARED_META_KEY written
        monkeypatch.setattr(fontfix, "scan_project_fonts", lambda proj, progress=lambda m: None, diagnostics=None: [])
        resp3 = client.post(f"/api/p/{slug}/fonts/match")
        assert resp3.status_code == 200
        job3 = _wait_job(client, resp3.json()["job"])
        assert job3["status"] == "done"
        res3 = job3["result"]
        assert res3["scan_status"] == "complete"
        assert res3["diagnostics"] == []
        assert res3["count"] == 0
        prep = _read_prepared()
        assert prep is not None and prep["count"] == 0
    finally:
        db.close_all_pools()
