"""Every page of a project opens in a real browser without a script error."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

sync_api = pytest.importorskip("playwright.sync_api")

from localie import paths
from localie.adapters.bg3 import game as bg3_game
from localie.core import db, gamefolder
from localie.core import project as proj_mod
from localie.server import app as server
from localie.server import runner

from .fixtures import make_english_pak

PROJECT_PAGES = ("overview", "strings", "glossary", "agents", "qa", "context", "build", "tm", "settings")


@pytest.fixture()
def live(tmp_path: Path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", tmp_path / "localie.json")
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects)
    for mod in (proj_mod, server, runner):
        monkeypatch.setattr(mod, "PROJECTS_DIR", projects)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    game = tmp_path / "game"
    game.mkdir()
    (game / "game.po").write_text('msgid ""\nmsgstr ""\n\nmsgid "Leave the camp"\nmsgstr ""\n', encoding="utf-8")
    generic = gamefolder.create_project("Quest", "Greek", "el", str(game), [
        {"path": "game.po", "format": "po", "options": {}, "language": "en", "install": "replace", "strings": 1}],
        "Quest", {"id": "custom"})["slug"]
    src = proj_mod.Project(projects / generic)
    proj_mod.clone_project_language(src, "German", "de")      # linked languages: more buttons to draw
    src.close()

    bg3 = tmp_path / "Baldurs Gate 3"
    source = bg3_game.game_paths(bg3)["source"]
    source.parent.mkdir(parents=True)
    pak = make_english_pak(source, [("h1", "Hello there, traveler.")])
    p = proj_mod.Project.create("BG3", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    p.update_settings({"game_dir": str(bg3)})
    slugs = [generic, p.slug]
    p.close()

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error"))
    srv.install_signal_handlers = lambda: None
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not srv.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert srv.started
    try:
        yield f"http://127.0.0.1:{port}/", slugs
    finally:
        srv.should_exit = True
        thread.join(timeout=5)
        for folder in projects.iterdir():
            db.close_pool(folder / "localie.db")


def test_every_page_opens(live):
    base, slugs = live
    routes = ["#/", "#/providers", "#/glossary"] + [f"#/p/{s}/{page}" for s in slugs for page in PROJECT_PAGES]
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--no-sandbox"])
        except Exception as exc:
            pytest.skip(f"Chromium browser unavailable: {exc}")
        page = browser.new_page()
        broken: list[str] = []
        page.on("pageerror", lambda err: broken.append(f"{page.url}: {err}"))
        for route in routes:
            page.goto("about:blank")
            page.goto(base + route)
            page.wait_for_selector("#main h1, #main h2", timeout=5000)
            page.wait_for_timeout(250)           # what the page loads after its heading
            text = page.locator("#main").inner_text()
            if "Something went wrong" in text or not text.strip():
                broken.append(f"{route}: {text[:200]}")
        browser.close()
    assert not broken, "\n".join(broken)
