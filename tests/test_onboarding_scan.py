"""Tests for stateful onboarding backend contracts: file-mode scan errors, BG3 scan diagnostics, and create_project(start=True)."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from localie import paths
from localie.core import db, fontfix
from localie.core import project as proj_mod
from localie.scan import scanner
from localie.server import app as server
from localie.server import jobs, runner


def _call(method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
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


AUTH = {
    "Host": "127.0.0.1:8765",
    "X-Localie-Token": server.API_TOKEN,
    "Content-Type": "application/json",
}


def _wait_job(job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = jobs.get(job_id)
        if info["status"] != "running":
            return info
        time.sleep(0.02)
    raise TimeoutError(f"job {job_id} did not finish within {timeout}s")


def test_scan_empty_file_returns_file_specific_error():
    from starlette.testclient import TestClient

    client = TestClient(
        server.app,
        base_url="http://127.0.0.1:8765",
        headers={"X-Localie-Token": server.API_TOKEN},
        raise_server_exceptions=False,
    )
    res = client.post("/api/scan", json={"file": "", "target_code": "el"})
    assert res.status_code == 400
    data = res.json()
    err = (data.get("error") or data.get("detail") or "").lower()
    assert "localization file" in err
    assert "folder" not in err

    res2 = client.post("/api/scan", json={"folder": "", "target_code": "el"})
    assert res2.status_code == 400
    data2 = res2.json()
    err2 = (data2.get("error") or data2.get("detail") or "").lower()
    assert "folder" in err2


def test_bg3_report_includes_font_diagnostics_and_reference_paks(tmp_path: Path):
    bg3_dir = tmp_path / "Baldurs Gate 3"
    loc = bg3_dir / "Data" / "Localization"
    loc.mkdir(parents=True)
    (bg3_dir / "Data" / "Gustav.pak").write_bytes(b"LSPK" + b"\0" * 32)
    (loc / "English.pak").write_bytes(b"LSPK" + b"\0" * 32)
    (loc / "Greek.pak").write_bytes(b"LSPK" + b"\0" * 32)
    (loc / "French.pak").write_bytes(b"LSPK" + b"\0" * 32)

    # Without loose fonts, verdict should be unknown with the target script identified
    rep_no_fonts = scanner.scan(bg3_dir, "en", "el")
    assert rep_no_fonts.adapter == "bg3"
    assert rep_no_fonts.fonts["verdict"] == "unknown"
    assert rep_no_fonts.fonts["script"] == "greek"
    assert rep_no_fonts.suggested["reference_path"] == str(loc / "Greek.pak")
    assert rep_no_fonts.suggested["reference_paths"] == [str(loc / "Greek.pak")]

    # With a loose Greek-capable TTF font, verdict should be ok and fonts list populated
    fonts_dir = bg3_dir / "Data" / "Public" / "Fonts"
    fonts_dir.mkdir(parents=True)
    (fonts_dir / "OpenSans.ttf").write_bytes(fontfix.font_bytes("open-sans-regular"))

    rep_with_fonts = scanner.scan(bg3_dir, "en", "el")
    assert rep_with_fonts.adapter == "bg3"
    assert rep_with_fonts.fonts["verdict"] == "ok"
    assert rep_with_fonts.fonts["script"] == "greek"
    assert len(rep_with_fonts.fonts["fonts"]) == 1
    assert rep_with_fonts.fonts["fonts"][0]["coverage"] >= 0.9


def test_create_project_accepts_start_flag_and_game_dir(tmp_path: Path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    game_dir = tmp_path / "bg3_game"
    game_dir.mkdir()
    xml_src = game_dir / "english.xml"
    xml_src.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<contentList>\n'
        '  <content contentuid="h12345678g1234g4123g8123g123456789012" version="1">Hello adventurer</content>\n'
        '</contentList>\n',
        encoding="utf-8",
    )

    started_calls: list[str] = []

    def fake_start(slug: str, progress=lambda m: None) -> dict:
        started_calls.append(slug)
        return {"ok": True, "lanes": 1}

    monkeypatch.setattr(server, "start_translating", fake_start)

    try:
        # 1. With start=True
        payload = {
            "name": "BG3 Start Test",
            "game": "bg3",
            "source_path": str(xml_src),
            "game_dir": str(game_dir),
            "target_code": "el",
            "target_lang": "Greek",
            "start": True,
        }
        status, body = _call("POST", "/api/projects", AUTH, json.dumps(payload).encode())
        assert status == 200, body
        resp = json.loads(body)
        job_info = _wait_job(resp["job"])
        assert job_info["status"] == "done", job_info
        assert job_info["result"]["started"] == {"ok": True, "lanes": 1}
        assert started_calls == [resp["slug"]]
        with server.opened(resp["slug"]) as p:
            assert p.settings.get("game_dir") == str(game_dir)

        # 2. With start=False
        payload2 = {
            "name": "BG3 No Start Test",
            "game": "bg3",
            "source_path": str(xml_src),
            "target_code": "el",
            "target_lang": "Greek",
            "start": False,
        }
        status2, body2 = _call("POST", "/api/projects", AUTH, json.dumps(payload2).encode())
        assert status2 == 200, body2
        resp2 = json.loads(body2)
        job_info2 = _wait_job(resp2["job"])
        assert job_info2["status"] == "done", job_info2
        assert "started" not in job_info2["result"]
        assert started_calls == [resp["slug"]]
    finally:
        db.close_all_pools()
