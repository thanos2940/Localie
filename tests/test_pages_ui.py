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


def test_desktop_layout_donut_dark_controls_and_labels(live):
    base, slugs = live
    slug = slugs[0]
    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--no-sandbox"])
        except Exception as exc:
            pytest.skip(f"Chromium browser unavailable: {exc}")
        page = browser.new_page(viewport={"width": 1440, "height": 900})

        # 1. Home: game-group-grid cards align horizontally at the top edge
        page.goto(base + "#/")
        page.wait_for_selector(".game-group-grid > .card", timeout=5000)
        card_tops = page.eval_on_selector_all(
            ".game-group-grid > .card",
            "els => els.map(el => Math.round(el.getBoundingClientRect().top))",
        )
        assert len(card_tops) >= 2
        assert abs(card_tops[0] - card_tops[1]) == 0, f"Home cards misaligned vertically: {card_tops}"

        # 2. Overview: donut percentage text fits inside the 81.6px inner ring
        page.goto(base + f"#/p/{slug}/overview")
        page.wait_for_selector(".donut-center .pct", timeout=5000)
        for sample in ("58.33%", "99.99%", "100%", "0%"):
            metrics = page.eval_on_selector(
                ".donut-center .pct",
                """(el, text) => {
                    el.textContent = text;
                    const r = el.getBoundingClientRect();
                    return { width: r.width, height: r.height, scrollWidth: el.scrollWidth, clientWidth: el.clientWidth };
                }""",
                sample,
            )
            assert metrics["width"] < 81.6, f"Donut pct {sample} too wide for 81.6px hole: {metrics}"
            assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1, f"Donut pct {sample} overflows: {metrics}"
            assert metrics["height"] < 30, f"Donut pct {sample} wrapped onto multiple lines: {metrics}"

        # 3. Settings: provider summary names fit without clipping + dark-mode color-scheme on checkboxes
        page.goto(base + f"#/p/{slug}/settings")
        page.wait_for_selector("#settings-tab-models", timeout=5000)
        page.click("#settings-tab-models")
        page.wait_for_selector(".provider-summary-item", timeout=5000)
        provider_checks = page.eval_on_selector_all(
            ".provider-summary-name",
            "els => els.map(el => ({ text: el.textContent.trim(), scrollWidth: el.scrollWidth, clientWidth: el.clientWidth }))",
        )
        assert provider_checks, "Expected provider summary items on Settings page"
        clipped = [p for p in provider_checks if p["scrollWidth"] > p["clientWidth"] + 1]
        assert not clipped, f"Provider summary labels clipped at 1440x900: {clipped}"

        # Verify dark theme sets color-scheme: dark on :root and checkboxes, and accent-color is applied
        page.evaluate("document.documentElement.setAttribute('data-theme', 'dark')")
        dark_state = page.evaluate("""() => {
            const rootScheme = getComputedStyle(document.documentElement).colorScheme;
            const cbs = [...document.querySelectorAll('input[type="checkbox"]')];
            return {
                rootScheme,
                count: cbs.length,
                cbSchemes: cbs.map(cb => getComputedStyle(cb).colorScheme),
                cbAccents: cbs.map(cb => getComputedStyle(cb).accentColor),
            };
        }""")
        assert dark_state["rootScheme"] == "dark", f"Expected dark color-scheme on :root: {dark_state}"
        assert dark_state["count"] > 0, "Expected checkboxes on Settings page"
        assert all(s == "dark" for s in dark_state["cbSchemes"]), f"Non-dark checkbox color-scheme: {dark_state}"
        assert all(a != "auto" for a in dark_state["cbAccents"]), f"Checkbox missing accent-color: {dark_state}"

        # Verify OS dark mode is overridden when user explicitly selects Light
        page.emulate_media(color_scheme="dark")
        page.evaluate("document.documentElement.removeAttribute('data-theme')")
        assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "dark"
        page.evaluate("document.documentElement.setAttribute('data-theme', 'light')")
        assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "light"
        page.emulate_media(color_scheme="light")

        # 4. Agents: Review model select uses concise default label without clipping
        page.goto(base + f"#/p/{slug}/agents")
        page.wait_for_selector("label.field:has-text('Review model') select", timeout=5000)
        review_select = page.evaluate("""() => {
            const labels = [...document.querySelectorAll('label.field')];
            const reviewField = labels.find(l => l.textContent.includes('Review model'));
            const sel = reviewField ? reviewField.querySelector('select') : null;
            if (!sel) return null;
            const selectedText = sel.options[sel.selectedIndex]?.textContent || '';
            const cs = getComputedStyle(sel);
            const canvas = document.createElement('canvas');
            const ctx = canvas.getContext('2d');
            ctx.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
            const textWidth = ctx.measureText(selectedText).width;
            const padLeft = parseFloat(cs.paddingLeft) || 0;
            const padRight = parseFloat(cs.paddingRight) || 0;
            // Reserve ~24px for native dropdown chevron
            const availableWidth = sel.clientWidth - padLeft - padRight - 24;
            return { selectedText, textWidth, availableWidth, clientWidth: sel.clientWidth };
        }""")
        assert review_select is not None, "Review model select not found on Agents page"
        assert review_select["selectedText"] == "Default — same as main", review_select
        assert review_select["textWidth"] <= review_select["availableWidth"], f"Review select text clipped: {review_select}"

        browser.close()

