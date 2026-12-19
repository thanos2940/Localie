"""Tests for 'localie auto' and 'localie doctor'."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from localie.cli import doctor_report, main
from localie.core.project import Project


@pytest.fixture()
def setup_env(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", projects_dir)
    monkeypatch.setattr("localie.paths.PROJECTS_DIR", projects_dir)
    return tmp_path


def make_game_folder(root: Path) -> Path:
    loc = root / "localization"
    loc.mkdir(parents=True)
    (loc / "english.json").write_text(
        json.dumps({"ui_play": "Play game", "ui_settings": "Options", "dlg_welcome": "Welcome, adventurer!"}),
        encoding="utf-8",
    )
    (loc / "german.json").write_text(
        json.dumps({"ui_play": "Spielen", "ui_settings": "Optionen", "dlg_welcome": "Willkommen, Abenteurer!"}),
        encoding="utf-8",
    )
    return root


def test_cli_auto_create_and_idempotent(setup_env, capsys):
    game_dir = make_game_folder(setup_env / "my_game")

    # 1. First run creates the project
    main(["auto", str(game_dir), "--no-run"])
    out = capsys.readouterr().out
    assert "Imported 3 strings." in out
    assert "Project:" in out

    projs = Project.all()
    assert len(projs) == 1
    p = projs[0]
    try:
        assert p.stats()["total"] == 3
    finally:
        p.close()

    # 2. Running again on the same game folder does not create a second project
    main(["auto", str(game_dir), "--no-run"])
    out2 = capsys.readouterr().out
    assert "already exists" in out2
    assert len(Project.all()) == 1


def test_cli_auto_empty_folder_exits_code_4(setup_env, capsys):
    empty_dir = setup_env / "empty_game"
    empty_dir.mkdir()

    with pytest.raises(SystemExit) as exc_info:
        main(["auto", str(empty_dir), "--no-run"])
    assert exc_info.value.code == 4

    out = capsys.readouterr().out
    assert "Nothing Localie can read was found in this folder." in out


def test_cli_auto_custom_name_and_lang(setup_env, capsys):
    game_dir = make_game_folder(setup_env / "custom_game")
    main(["auto", str(game_dir), "--no-run", "--name", "Custom Adventure",
          "--lang", "de", "--language", "German"])
    out = capsys.readouterr().out
    assert "Imported 3 strings." in out
    assert "Custom Adventure" in out

    p = Project.find("custom-adventure")
    try:
        assert p.config["target_code"] == "de"
        assert p.config["target_lang"] == "German"
    finally:
        p.close()


def test_cli_auto_no_agent_cli_exits_code_5(setup_env, monkeypatch, capsys):
    game_dir = make_game_folder(setup_env / "runner_game")
    monkeypatch.setattr(
        "localie.server.runner.engine_status",
        lambda: {"antigravity": None, "claude": None, "gemini": None},
    )

    with pytest.raises(SystemExit) as exc_info:
        main(["auto", str(game_dir)])
    assert exc_info.value.code == 5

    out = capsys.readouterr().out
    assert "No agent CLI is installed" in out
    assert "Antigravity (agy)" in out


def test_doctor_report_and_cmd_doctor(setup_env, capsys):
    report = doctor_report()
    assert isinstance(report, list)
    assert len(report) >= 10

    names = {r["name"] for r in report}
    expected = {
        "Python",
        "UnityPy + TypeTreeGeneratorAPI",
        "ooz (pyooz)",
        "zstandard",
        "cryptography",
        "lz4",
        "antigravity",
        "claude",
        "gemini",
        "projects_dir",
        "lslib",
    }
    assert expected.issubset(names)

    for item in report:
        assert set(item.keys()) == {"name", "ok", "detail", "fix", "fix_command", "fix_instruction"}
        assert isinstance(item["name"], str)
        assert isinstance(item["ok"], bool)
        assert isinstance(item["detail"], str)
        assert isinstance(item["fix"], str)
        assert item["fix_command"] is None or isinstance(item["fix_command"], str)
        assert item["fix_instruction"] is None or isinstance(item["fix_instruction"], str)
        if item["ok"]:
            assert item["fix"] == ""
            assert item["fix_command"] is None
            assert item["fix_instruction"] is None
        else:
            assert bool(item["fix_command"]) ^ bool(item["fix_instruction"])

    # Python check must be ok on 3.11+
    py_check = next(r for r in report if r["name"] == "Python")
    assert py_check["ok"] is True

    # main(["doctor"]) prints all checks and exits code 0
    main(["doctor"])
    out = capsys.readouterr().out
    for exp in expected:
        assert exp in out
    assert "ok" in out or "missing" in out
