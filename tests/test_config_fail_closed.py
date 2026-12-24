"""Tests for fail-closed localie.json parsing, write blocking, doctor reporting, and quarantine repair."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from localie import cli, paths
from localie.server import app as server


def _asgi_call(method: str, path: str, headers: dict | None = None, body: object | None = None) -> tuple[int, bytes]:
    raw_body = b""
    hdrs = dict(headers or {})
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in hdrs.items()],
        "scheme": "http",
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 50000),
        "http_version": "1.1",
        "asgi": {"version": "3.0"},
        "root_path": "",
    }
    sent: list[dict] = []
    done = False

    async def receive():
        nonlocal done
        if done:
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": raw_body, "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}

CORRUPT_PAYLOADS = [
    pytest.param(b"[]", "json object", id="json-array"),
    pytest.param(b'"text"', "json object", id="json-string"),
    pytest.param(b"\xff\xfe", "utf-8", id="invalid-utf8"),
    pytest.param(b'{"projects_dir": "/tmp/moved", "keys": {', "invalid json", id="truncated-json"),
]


@pytest.mark.parametrize("raw_bytes,expected_err", CORRUPT_PAYLOADS)
def test_inspect_and_load_config_corrupt_modes_are_read_only(tmp_path: Path, monkeypatch, raw_bytes: bytes, expected_err: str):
    cfg_file = tmp_path / "localie.json"
    cfg_file.write_bytes(raw_bytes)
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)

    status = paths.inspect_config()
    assert status.state == "corrupt"
    assert status.path == cfg_file
    assert status.data == {}
    assert status.error is not None
    assert expected_err in status.error.lower()

    assert paths.load_config() == {}
    # Read-only operations must never alter or remove localie.json
    assert cfg_file.read_bytes() == raw_bytes
    assert list(tmp_path.iterdir()) == [cfg_file]


def test_inspect_config_missing_valid_and_oserror(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)

    missing = paths.inspect_config()
    assert missing.state == "missing"
    assert missing.data == {}
    assert missing.error is None
    assert paths.load_config() == {}
    assert not cfg_file.exists()

    cfg_file.write_text(json.dumps({"projects_dir": "/data/projects", "theme": "dark"}), encoding="utf-8")
    valid = paths.inspect_config()
    assert valid.state == "valid"
    assert valid.data == {"projects_dir": "/data/projects", "theme": "dark"}
    assert valid.error is None
    assert paths.load_config() == {"projects_dir": "/data/projects", "theme": "dark"}

    # Directory in place of localie.json triggers OSError -> corrupt
    dir_cfg = tmp_path / "dir-localie.json"
    dir_cfg.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", dir_cfg)
    unreadable = paths.inspect_config()
    assert unreadable.state == "corrupt"
    assert unreadable.data == {}
    assert unreadable.error is not None
    assert paths.load_config() == {}


@pytest.mark.parametrize("raw_bytes,_expected_err", CORRUPT_PAYLOADS)
def test_import_localie_paths_and_cli_succeeds_with_corrupt_config(raw_bytes: bytes, _expected_err: str):
    """Fresh subprocess imports of localie.paths and localie.cli must succeed and fall back to ROOT / 'projects'."""
    root_cfg = paths.ROOT / "localie.json"
    had_original = root_cfg.exists()
    original_bytes = root_cfg.read_bytes() if had_original else None

    try:
        root_cfg.write_bytes(raw_bytes)
        env = dict(os.environ)
        env.pop("LOCALIE_PROJECTS", None)
        code = (
            "from localie import paths, cli; "
            "assert isinstance(paths.PROJECTS_DIR, paths.Path); "
            "assert paths.PROJECTS_DIR == paths.ROOT / 'projects'; "
            "assert paths.inspect_config().state == 'corrupt'; "
            "print('IMPORT_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(paths.ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr!r}, stdout={proc.stdout!r}"
        assert "IMPORT_OK" in proc.stdout
        # Importing must never modify or delete localie.json
        assert root_cfg.read_bytes() == raw_bytes
    finally:
        if had_original and original_bytes is not None:
            root_cfg.write_bytes(original_bytes)
        else:
            root_cfg.unlink(missing_ok=True)


@pytest.mark.parametrize("raw_bytes,_expected_err", CORRUPT_PAYLOADS)
def test_save_config_blocks_overwrite_when_corrupt(tmp_path: Path, monkeypatch, raw_bytes: bytes, _expected_err: str):
    cfg_file = tmp_path / "localie.json"
    cfg_file.write_bytes(raw_bytes)
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)

    assert issubclass(paths.ConfigCorruptError, ValueError)
    with pytest.raises(paths.ConfigCorruptError) as exc_info:
        paths.save_config(theme="dark")
    assert "localie doctor --repair-config" in str(exc_info.value)
    assert cfg_file.read_bytes() == raw_bytes


@pytest.mark.parametrize("raw_bytes,_expected_err", CORRUPT_PAYLOADS)
def test_provider_put_and_delete_block_overwrite_when_corrupt(
    tmp_path: Path, monkeypatch, raw_bytes: bytes, _expected_err: str
):
    cfg_file = tmp_path / "localie.json"
    cfg_file.write_bytes(raw_bytes)
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)

    status_put, body_put = _asgi_call("PUT", "/api/providers/gemini", AUTH, {"api_key": "AIzaShouldNotOverwrite1234"})
    assert 400 <= status_put < 500
    assert b"repair-config" in body_put
    assert cfg_file.read_bytes() == raw_bytes

    status_del, body_del = _asgi_call("DELETE", "/api/providers/gemini", AUTH)
    assert 400 <= status_del < 500
    assert b"repair-config" in body_del
    assert cfg_file.read_bytes() == raw_bytes


def test_move_data_fails_closed_without_copying_or_overwriting_corrupt_config(tmp_path: Path, monkeypatch, capsys):
    cfg_file = tmp_path / "localie.json"
    raw_bytes = b'{"keys": {"gemini_api_key": "AIzaKeepMe"}'  # truncated JSON
    cfg_file.write_bytes(raw_bytes)
    old_projects = tmp_path / "old-projects"
    sample_proj = old_projects / "sample-game"
    sample_proj.mkdir(parents=True)
    (sample_proj / "project.json").write_text(json.dumps({"name": "Sample"}), encoding="utf-8")
    new_projects = tmp_path / "new-projects"

    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "PROJECTS_DIR", old_projects)

    with pytest.raises(SystemExit) as exc_info:
        cli.main(["move-data", str(new_projects)])
    assert exc_info.value.code == 2

    err = capsys.readouterr().err
    assert "repair-config" in err
    assert cfg_file.read_bytes() == raw_bytes
    assert sample_proj.is_dir()
    assert not new_projects.exists()


@pytest.mark.parametrize("raw_bytes,expected_err", CORRUPT_PAYLOADS)
def test_doctor_report_and_cli_repair_config(
    tmp_path: Path, monkeypatch, capsys, raw_bytes: bytes, expected_err: str
):
    cfg_file = tmp_path / "localie.json"
    cfg_file.write_bytes(raw_bytes)
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)

    # 1. doctor_report flags localie_config as ok: False with exact error & repair command
    report = cli.doctor_report()
    cfg_item = next(c for c in report if c["name"] == "localie_config")
    assert cfg_item["ok"] is False
    assert expected_err in cfg_item["detail"].lower()
    assert cfg_item["fix"] == "localie doctor --repair-config"
    assert cfg_item["fix_command"] == "localie doctor --repair-config"
    assert cfg_item["fix_instruction"] is None
    # Reading doctor_report must not alter the corrupt file
    assert cfg_file.read_bytes() == raw_bytes

    # 2. `localie doctor` prints the error and repair command
    cli.main(["doctor"])
    doctor_out = capsys.readouterr().out
    assert "localie_config" in doctor_out
    assert "localie doctor --repair-config" in doctor_out
    assert cfg_file.read_bytes() == raw_bytes

    # 3. `localie doctor --repair-config` creates restricted backup, writes {}, and prints backup path
    cli.main(["doctor", "--repair-config"])
    repair_out = capsys.readouterr().out

    backups = sorted(tmp_path.glob("localie.json.corrupt.*.bak"))
    assert len(backups) == 1
    backup = backups[0]
    assert str(backup) in repair_out
    assert backup.read_bytes() == raw_bytes
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {}
    if os.name != "nt":
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    # 4. Subsequent doctor_report reports localie_config as ok: True
    after_report = cli.doctor_report()
    after_item = next(c for c in after_report if c["name"] == "localie_config")
    assert after_item["ok"] is True
    assert after_item["fix"] == ""
    assert after_item["fix_command"] is None


def test_repair_config_applies_windows_acl_on_backup_and_reset_file(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    raw_bytes = b'{"keys": {"openai_api_key": "sk-secret-win"}'
    cfg_file.write_bytes(raw_bytes)
    acl_calls: list[Path] = []

    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "_is_windows", lambda: True)
    monkeypatch.setattr(paths, "_restrict_windows_acl", lambda p: acl_calls.append(Path(p)))

    result = paths.repair_config()
    assert result.repaired is True
    assert result.backup_path is not None
    assert result.backup_path.read_bytes() == raw_bytes
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {}
    assert result.backup_path in acl_calls
    assert cfg_file in acl_calls


def test_repair_config_is_noop_when_missing_or_valid(tmp_path: Path, monkeypatch, capsys):
    cfg_file = tmp_path / "localie.json"
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)

    # Missing config -> no-op, no file created
    cli.main(["doctor", "--repair-config"])
    out_missing = capsys.readouterr().out
    assert "no repair needed" in out_missing.lower()
    assert not cfg_file.exists()
    assert list(tmp_path.glob("*.bak")) == []

    # Valid config -> no-op, preserved intact
    valid_payload = json.dumps({"projects_dir": "/data/projects", "keys": {"openai_api_key": "sk-keep"}})
    cfg_file.write_text(valid_payload, encoding="utf-8")
    cli.main(["doctor", "--repair-config"])
    out_valid = capsys.readouterr().out
    assert "no repair needed" in out_valid.lower()
    assert cfg_file.read_text(encoding="utf-8") == valid_payload
    assert list(tmp_path.glob("*.bak")) == []
