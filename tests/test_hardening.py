"""Tests for launcher hardening, port-conflict handling, CLI clean/OSError, session expiry, and pick-file errors."""
from __future__ import annotations

import json
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from localie import cli
from localie.core.project import Project
from localie.server import app as server

from .fixtures import make_english_pak
from .test_server_guard import GOOD, TOKEN, call


def test_guard_token_mismatch_returns_session_expired_code():
    status, body = call("GET", "/api/meta", GOOD)
    assert status == 403
    payload = json.loads(body)
    assert payload["code"] == "session_expired"
    assert "error" in payload

    status, body = call("GET", "/api/meta", {**GOOD, "X-Localie-Token": "stale-token"})
    assert status == 403
    payload = json.loads(body)
    assert payload["code"] == "session_expired"


def test_guard_foreign_origin_is_not_session_expired():
    status, body = call("GET", "/api/meta", {**GOOD, **TOKEN, "Origin": "https://evil.example"})
    assert status == 403
    payload = json.loads(body)
    assert payload.get("code") != "session_expired"


def test_pick_file_returns_503_when_tkinter_fails(monkeypatch):
    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="_tkinter.TclError: no display name and no $DISPLAY")

    monkeypatch.setattr(server.subprocess_supervisor, "run_captured", fake_run)
    status, body = call("POST", "/api/pick-file", {**GOOD, **TOKEN, "Content-Type": "application/json"}, b'{"folder": true}')
    assert status in (500, 503)
    payload = json.loads(body)
    assert "no display name" in payload["error"]


def test_pick_file_returns_503_on_subprocess_error(monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="python", timeout=600)

    monkeypatch.setattr(server.subprocess_supervisor, "run_captured", fake_run)
    status, body = call("POST", "/api/pick-file", {**GOOD, **TOKEN, "Content-Type": "application/json"}, b"{}")
    assert status in (503, 504)
    payload = json.loads(body)
    assert payload.get("detail") or payload.get("error")


def test_pick_file_returns_200_empty_on_cancel(monkeypatch):
    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(server.subprocess_supervisor, "run_captured", fake_run)
    status, body = call("POST", "/api/pick-file", {**GOOD, **TOKEN, "Content-Type": "application/json"}, b"{}")
    assert status == 200
    assert json.loads(body) == {"path": ""}


def test_serve_exits_cleanly_on_occupied_port_without_opening_browser(monkeypatch, capsys):
    opened: list[str] = []
    monkeypatch.setattr(server.webbrowser, "open", lambda url: opened.append(url))

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    occupied_port = sock.getsockname()[1]
    try:
        with pytest.raises(SystemExit) as excinfo:
            server.serve(host="127.0.0.1", port=occupied_port, open_browser=True)
        assert excinfo.value.code != 0
    finally:
        sock.close()

    assert opened == []
    err = capsys.readouterr().err
    assert str(occupied_port) in err
    assert "--port" in err


def test_cli_clean_runs_without_name_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("localie.core.project.PROJECTS_DIR", tmp_path / "projects")
    pak = make_english_pak(tmp_path / "English.pak")
    p = Project.create("Clean CLI Test", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    p.close()

    cli.main(["clean", "-p", p.slug, "--no-compact"])
    out = capsys.readouterr().out
    assert "Clean CLI Test:" in out
    assert "batch folders:" in out


def test_cli_main_catches_oserror_with_exit_code_2(monkeypatch, capsys):
    def boom(_args):
        raise PermissionError("access denied to projects folder")

    monkeypatch.setattr(cli, "cmd_projects", boom)
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["projects"])
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "Error: access denied to projects folder" in err


def test_run_bat_checks_python_version_separates_optional_and_pauses_on_failure():
    bat = (Path(__file__).resolve().parent.parent / "run.bat").read_text(encoding="utf-8")
    assert "sys.version_info >= (3, 11)" in bat
    assert bat.index("sys.version_info >= (3, 11)") < bat.index("python -m venv .venv")
    assert "pip install -q" not in bat
    assert ":install_optional" in bat
    assert "Warning:" in bat
    assert "if errorlevel 1 goto :gui_error" in bat
    assert ":gui_error" in bat
