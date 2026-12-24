"""Regression tests for core project guards and typed HTTP schemas."""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localie.core import db, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner

from .fixtures import make_english_pak, make_game

AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}
JSON_HEADERS = {**AUTH, "Content-Type": "application/json"}


def _client() -> TestClient:
    return TestClient(server.app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def _setup_workspace(tmp_path: Path, monkeypatch) -> Path:
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    return projects_dir


def _seed_bg3_project(tmp_path: Path, monkeypatch, name: str = "Guards BG3") -> tuple[str, Path, Path]:
    projects_dir = _setup_workspace(tmp_path, monkeypatch)
    game_dir = make_game(tmp_path / "game_bg3")
    live = game_dir / "Data" / "Localization" / "English.pak"
    p = proj_mod.Project.create(name, "bg3", "Greek", "el", source_path=str(live))
    try:
        p.update_settings({"game_dir": str(game_dir)})
        slug = p.slug
    finally:
        p.close()
    return slug, projects_dir / slug, game_dir


def _seed_generic_project(tmp_path: Path, monkeypatch, name: str = "Guards Generic") -> tuple[str, Path, Path]:
    projects_dir = _setup_workspace(tmp_path, monkeypatch)
    game_dir = tmp_path / "game_generic"
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "strings.json").write_text(json.dumps({"hello": "Hello world"}), encoding="utf-8")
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
            "strings": 1,
        }],
        title=name,
        engine={"id": "unknown", "name": "Unknown"},
    )
    return res["slug"], projects_dir / res["slug"], game_dir


def _assert_400_error(resp) -> dict:
    assert resp.status_code == 400, f"expected 400, got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert isinstance(data.get("error"), str) and data["error"].strip(), data
    return data


# ---- 1. Core Project.update_settings guards ----------------------------------------------------


def test_core_update_settings_enforces_types_enums_and_containment(tmp_path: Path, monkeypatch):
    slug, folder, game_dir = _seed_bg3_project(tmp_path, monkeypatch, name="Core Settings")
    cfg_path = folder / "project.json"
    outside_file = tmp_path / "outside.pak"
    outside_file.write_bytes(b"secret")
    outside_work = tmp_path / "outside_work"
    outside_work.mkdir()

    try:
        with server.opened(slug) as p:
            before = cfg_path.read_text(encoding="utf-8")

            # Invalid numeric values raise ValueError (never TypeError)
            for bad_int in (None, True, False, 1.5, ["300"], {"v": 1}, "", "   ", "abc", -1, "-5"):
                with pytest.raises(ValueError):
                    p.update_settings({"batch_units": bad_int})
                assert cfg_path.read_text(encoding="utf-8") == before

            for bad_float in (
                None, True, False, ["1.0"], {"v": 1.0}, "", "abc", -0.1, "-2.5",
                math.nan, math.inf, -math.inf, "nan", "inf", "-inf",
            ):
                with pytest.raises(ValueError):
                    p.update_settings({"budget_cost_project": bad_float})
                assert cfg_path.read_text(encoding="utf-8") == before

            # Invalid string values are rejected instead of stringified via str(v)
            for bad_str in (None, True, 123, ["x"], {"k": "v"}):
                for key in ("game_dir", "game_source_file", "work_dir", "export_mode", "claude_model"):
                    with pytest.raises(ValueError):
                        p.update_settings({key: bad_str})
                    assert cfg_path.read_text(encoding="utf-8") == before

            # Invalid boolean values are rejected
            for bad_bool in (None, 123, ["true"], {"v": True}, "maybe"):
                with pytest.raises(ValueError):
                    p.update_settings({"cli_only": bad_bool})
                assert cfg_path.read_text(encoding="utf-8") == before

            # Invalid enum values are rejected
            for bad_payload in (
                {"export_mode": "hourly"},
                {"build_fallback": "empty"},
                {"export_min_status": "approved"},
                {"export_qa_gate": "warn"},
            ):
                with pytest.raises(ValueError):
                    p.update_settings(bad_payload)
                assert cfg_path.read_text(encoding="utf-8") == before

            # Non-existent game_dir and traversal game paths are rejected
            for bad_paths in (
                {"game_dir": str(tmp_path / "missing_game_dir")},
                {"game_dir": f"{game_dir}\x00bad"},
                {"game_source_file": str(outside_file)},
                {"game_source_file": "../outside.pak"},
                {"game_context_files": f"{game_dir / 'Data' / 'Gustav.pak'};{outside_file}"},
                {"work_dir": str(outside_work)},
                {"work_dir": "../../outside_work"},
                # Atomic rejection: valid key + invalid key must not write partial changes
                {"batch_units": "450", "export_mode": "invalid"},
            ):
                with pytest.raises(ValueError):
                    p.update_settings(bad_paths)
                assert cfg_path.read_text(encoding="utf-8") == before

            # Valid numeric strings, stripped quoted paths, and valid enums succeed
            valid_work = game_dir / "work_sub"
            updated = p.update_settings({
                "batch_units": "350",
                "budget_cost_project": "12.5",
                "export_mode": "interval",
                "build_fallback": "source",
                "game_dir": f'  "{game_dir}"  ',
                "work_dir": f' "{valid_work}" ',
            })
            assert updated["batch_units"] == 350
            assert updated["budget_cost_project"] == 12.5
            assert updated["export_mode"] == "interval"
            assert updated["build_fallback"] == "source"
            assert updated["game_dir"] == str(game_dir)
            assert updated["work_dir"] == str(valid_work)
    finally:
        runner.drop(slug)
        db.close_all_pools()


# ---- 2. Core Project.create and clone_project_language target_code guards ----------------------


def test_core_create_and_clone_reject_unsafe_target_codes(tmp_path: Path, monkeypatch):
    slug, _folder, _game_dir = _seed_generic_project(tmp_path, monkeypatch, name="Clone Base")
    projects_dir = proj_mod.PROJECTS_DIR
    before_dirs = sorted(p.name for p in projects_dir.iterdir())

    unsafe_codes = ["../secret", "el/../../x", "bad code", "", "   ", "el\x00x", None, 123, ["fr"]]
    try:
        for bad_code in unsafe_codes:
            with pytest.raises(ValueError):
                proj_mod.Project.create("Unsafe Create", "bg3", "Test", bad_code)
            assert sorted(p.name for p in projects_dir.iterdir()) == before_dirs

            with server.opened(slug) as src:
                with pytest.raises(ValueError):
                    proj_mod.clone_project_language(src, "Test", bad_code)
            assert sorted(p.name for p in projects_dir.iterdir()) == before_dirs

        # Valid uppercase/padded target_code is normalized cleanly
        p_ok = proj_mod.Project.create("Normalized Code", "bg3", "French", " FR ")
        try:
            assert p_ok.config["target_code"] == "fr"
        finally:
            p_ok.close()
    finally:
        runner.drop(slug)
        db.close_all_pools()


# ---- 3. HTTP PUT /api/p/{slug}/settings and PUT /api/p/{slug}/game -----------------------------


def test_http_settings_and_game_endpoints_enforce_schemas_and_containment(tmp_path: Path, monkeypatch):
    slug, folder, game_dir = _seed_bg3_project(tmp_path, monkeypatch, name="HTTP Settings")
    cfg_path = folder / "project.json"
    outside_file = tmp_path / "escape.pak"
    outside_file.write_bytes(b"escape")
    outside_work = tmp_path / "escape_work"
    outside_work.mkdir()
    client = _client()

    try:
        before = cfg_path.read_text(encoding="utf-8")

        bad_settings_payloads = [
            {"game_source_file": str(outside_file)},
            {"game_source_file": "../escape.pak"},
            {"game_context_files": f"{game_dir / 'Data' / 'Gustav.pak'};{outside_file}"},
            {"work_dir": str(outside_work)},
            {"export_mode": "bogus"},
            {"build_fallback": "bogus"},
            {"export_min_status": "bogus"},
            {"export_qa_gate": "bogus"},
            {"game_dir": str(tmp_path / "does_not_exist")},
            {"game_dir": None},
            {"game_dir": ["bad"]},
            {"game_dir": {"path": str(game_dir)}},
            {"claude_model": None},
            {"claude_model": 123},
            {"batch_units": None},
            {"batch_units": True},
            {"batch_units": ["300"]},
            {"batch_units": {"n": 300}},
            {"batch_units": -5},
            {"budget_cost_project": None},
            {"budget_cost_project": False},
            {"budget_cost_project": ["2.5"]},
            {"budget_cost_project": -1.0},
            {"budget_cost_project": "nan"},
            {"budget_cost_project": "inf"},
            {"cli_only": None},
            {"cli_only": ["yes"]},
        ]

        for payload in bad_settings_payloads:
            resp = client.put(f"/api/p/{slug}/settings", headers=AUTH, json=payload)
            _assert_400_error(resp)
            assert cfg_path.read_text(encoding="utf-8") == before

        for raw_bad in (b'{"budget_cost_project": NaN}', b'{"budget_cost_project": Infinity}'):
            resp = client.put(f"/api/p/{slug}/settings", headers=JSON_HEADERS, content=raw_bad)
            _assert_400_error(resp)
            assert cfg_path.read_text(encoding="utf-8") == before

        # PUT /api/p/{slug}/game enforces identical rules
        for payload in (
            {"game_source_file": str(outside_file)},
            {"work_dir": str(outside_work)},
            {"game_dir": str(tmp_path / "does_not_exist")},
            {"game_dir": None},
            {"export_mode": "bogus"},
            {"build_fallback": "bogus"},
            {"export_min_gap": None},
            {"export_min_gap": ["3"]},
        ):
            resp = client.put(f"/api/p/{slug}/game", headers=AUTH, json=payload)
            _assert_400_error(resp)
            assert cfg_path.read_text(encoding="utf-8") == before

        # Valid numeric strings from settings.js succeed and store parsed numeric values
        ok = client.put(
            f"/api/p/{slug}/settings",
            headers=AUTH,
            json={
                "batch_units": "300",
                "batch_chars": "25000",
                "review_share": "35",
                "budget_tokens_day": "50000",
                "budget_cost_project": "4.25",
                "include_reference": True,
                "export_mode": "batch",
                "build_fallback": "source",
            },
        )
        assert ok.status_code == 200, ok.text
        saved = ok.json()
        assert saved["batch_units"] == 300
        assert saved["batch_chars"] == 25000
        assert saved["review_share"] == 35
        assert saved["budget_tokens_day"] == 50000
        assert saved["budget_cost_project"] == 4.25
        assert saved["include_reference"] is True
        assert saved["export_mode"] == "batch"
        assert saved["build_fallback"] == "source"
    finally:
        runner.drop(slug)
        db.close_all_pools()


# ---- 4. HTTP POST /api/p/{slug}/install --------------------------------------------------------


def test_http_install_validates_game_dir_before_mutating_project_json(tmp_path: Path, monkeypatch):
    slug, folder, game_dir = _seed_bg3_project(tmp_path, monkeypatch, name="Install Guards")
    cfg_path = folder / "project.json"
    client = _client()

    # Create a valid build artifact and a valid game_source_file inside game_dir
    build_stamp = "20260101-120000"
    build_dir = folder / "build" / build_stamp
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "English.pak").write_bytes(b"built-pak")

    other_game_dir = tmp_path / "other_game_dir"
    other_game_dir.mkdir(parents=True, exist_ok=True)

    try:
        with server.opened(slug) as p:
            p.update_settings({"game_source_file": str(game_dir / "Data" / "Localization" / "English.pak")})
        before = cfg_path.read_text(encoding="utf-8")

        bad_payloads = [
            {"game_dir": 123, "build_name": build_stamp},
            {"game_dir": True, "build_name": build_stamp},
            {"game_dir": ["dir"], "build_name": build_stamp},
            {"game_dir": {"dir": str(game_dir)}, "build_name": build_stamp},
            {"game_dir": None, "build_name": build_stamp},
            {"game_dir": "", "build_name": build_stamp},
            {"game_dir": "   ", "build_name": build_stamp},
            {"game_dir": str(tmp_path / "missing_game_dir"), "build_name": build_stamp},
            # Fails gamefiles.validate_settings because saved game_source_file is outside other_game_dir
            {"game_dir": str(other_game_dir), "build_name": build_stamp},
        ]

        for payload in bad_payloads:
            resp = client.post(f"/api/p/{slug}/install", headers=AUTH, json=payload)
            _assert_400_error(resp)
            assert cfg_path.read_text(encoding="utf-8") == before
    finally:
        runner.drop(slug)
        db.close_all_pools()


# ---- 5. HTTP POST /api/projects and POST /api/p/{slug}/add-language ----------------------------


def test_http_create_project_and_add_language_reject_unsafe_target_codes(tmp_path: Path, monkeypatch):
    slug, _folder, _game_dir = _seed_generic_project(tmp_path, monkeypatch, name="Lang Guard Base")
    projects_dir = proj_mod.PROJECTS_DIR
    pak = make_english_pak(tmp_path / "English.pak", [("h0001", "Hello world.")])
    client = _client()
    before_dirs = sorted(p.name for p in projects_dir.iterdir())

    unsafe_codes = ["../secret", "el/../../x", "bad code", "", "   ", None, 123, ["de"]]
    try:
        for bad_code in unsafe_codes:
            resp_create = client.post(
                "/api/projects",
                headers=AUTH,
                json={
                    "name": "Bad Code Project",
                    "game": "bg3",
                    "target_code": bad_code,
                    "source_path": str(pak),
                },
            )
            _assert_400_error(resp_create)
            assert sorted(p.name for p in projects_dir.iterdir()) == before_dirs

            resp_clone = client.post(
                f"/api/p/{slug}/add-language",
                headers=AUTH,
                json={"target_code": bad_code, "target_lang": "Broken"},
            )
            _assert_400_error(resp_clone)
            assert sorted(p.name for p in projects_dir.iterdir()) == before_dirs

        # POST /api/projects with non-existent game_dir returns 400 and creates no project directory
        resp_bad_dir = client.post(
            "/api/projects",
            headers=AUTH,
            json={
                "name": "Bad Game Dir Project",
                "game": "bg3",
                "target_code": "el",
                "source_path": str(pak),
                "game_dir": str(tmp_path / "no_such_game_dir"),
            },
        )
        _assert_400_error(resp_bad_dir)
        assert sorted(p.name for p in projects_dir.iterdir()) == before_dirs
    finally:
        runner.drop(slug)
        db.close_all_pools()
