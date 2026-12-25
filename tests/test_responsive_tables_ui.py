"""Responsive layout, table scroll container, scroll cues, and grid collapse UI tests."""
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
from localie.core import db, gamefolder, qa, tasks
from localie.core import project as proj_mod
from localie.server import app as server
from localie.server import runner

from .fixtures import make_english_pak

VIEWPORTS = [
    (1440, 900),
    (1024, 768),
    (768, 900),
]


@pytest.fixture()
def live(tmp_path: Path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", tmp_path / "localie.json")
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects)
    for mod in (proj_mod, server, runner):
        monkeypatch.setattr(mod, "PROJECTS_DIR", projects)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    # Generic game project
    game = tmp_path / "sample-games" / "Deep-Nested-Generic-RPG"
    game.mkdir(parents=True)
    (game / "localization_strings_dialogue_act1.po").write_text(
        'msgid ""\nmsgstr ""\n\nmsgid "Leave the camp"\nmsgstr ""\n',
        encoding="utf-8",
    )
    generic_slug = gamefolder.create_project(
        "Generic Quest",
        "Greek",
        "el",
        str(game),
        [{
            "path": "localization_strings_dialogue_act1.po",
            "format": "po",
            "options": {},
            "language": "en",
            "install": "replace",
            "strings": 1,
        }],
        "Generic Quest",
        {"id": "custom"},
    )["slug"]

    # BG3 project with long paths, QA issues, open task, and glossary terms
    bg3 = tmp_path / "sample-games" / "Baldurs Gate 3"
    source = bg3_game.game_paths(bg3)["source"]
    source.parent.mkdir(parents=True)
    strings = [
        ("h001", "Health: [1]/[2] in the Emerald Grove."),
        ("h002", "Shadowheart waits by the gate."),
        ("h003", "Beware the Mind Flayer parasite."),
        ("h004", "Open the ancient door."),
    ]
    pak = make_english_pak(source, strings)
    p = proj_mod.Project.create("BG3", "bg3", "Greek", "el", source_path=str(pak))
    p.import_source()
    p.update_settings({"game_dir": str(bg3)})
    with db.Tx(p.conn):
        p.conn.execute(
            "UPDATE units SET target=?, status='translated', origin='agent:test' WHERE uid='h001'",
            ("Υγεία στο Σμαραγδένιο Άλσος.",),  # missing [1]/[2] -> markup error
        )
        p.conn.execute(
            "INSERT INTO glossary(term, translation, type, gender, status, sense, note, freq) VALUES "
            "('Emerald Grove', 'Σμαραγδένιο Άλσος', 'location', 'neuter', 'proposed', 'druid sanctuary', 'Keep capitalized', 14),"
            "('Shadowheart', 'Σκιάκαρδη', 'character', 'feminine', 'approved', '', 'Companion name', 42),"
            "('Mind Flayer', 'Νοοφάγος', 'creature', 'masculine', 'proposed', '', 'Illithid', 19)"
        )
    qa.run(p)
    tasks.claim(p, kind="translate", max_units=2, agent="manual")
    bg3_slug = p.slug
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
        yield f"http://127.0.0.1:{port}/", bg3_slug, generic_slug
    finally:
        srv.should_exit = True
        thread.join(timeout=5)
        for folder in projects.iterdir():
            db.close_pool(folder / "localie.db")


def _open_route(page, base: str, route: str, wait_sel: str) -> None:
    page.goto("about:blank")
    page.goto(base + route, wait_until="domcontentloaded")
    page.wait_for_selector(wait_sel, timeout=5000)
    page.wait_for_timeout(300)


def test_responsive_tables_no_overflow_and_grid_collapse(live):
    base, bg3_slug, generic_slug = live
    routes = [
        (f"#/p/{bg3_slug}/build", ".table-wrap table"),
        (f"#/p/{generic_slug}/build", ".table-wrap table"),
        (f"#/p/{bg3_slug}/qa", ".table-wrap table"),
        (f"#/p/{bg3_slug}/agents", ".table-wrap table"),
        (f"#/p/{bg3_slug}/glossary", ".table-wrap table.glossary-table tbody tr"),
    ]

    with sync_api.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(args=["--no-sandbox"])
        except Exception as exc:
            pytest.skip(f"Chromium browser unavailable: {exc}")

        page = browser.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(f"{page.url}: {err}"))

        for width, height in VIEWPORTS:
            page.set_viewport_size({"width": width, "height": height})
            for route, wait_sel in routes:
                _open_route(page, base, route, wait_sel)

                # 1. Zero horizontal overflow on #main
                main_metrics = page.evaluate("""() => {
                    const m = document.querySelector('#main');
                    return { scrollWidth: m.scrollWidth, clientWidth: m.clientWidth };
                }""")
                assert main_metrics["scrollWidth"] <= main_metrics["clientWidth"], (
                    f"{route} at {width}x{height}: #main overflows ({main_metrics})"
                )

                # 2. Every .table-wrap stays within its .card border and has tabindex="0"
                wrap_checks = page.evaluate("""() => {
                    return [...document.querySelectorAll('.table-wrap')].map((wrap) => {
                        const card = wrap.closest('.card');
                        const scroller = wrap.querySelector('.table-wrap-scroll');
                        const wrapRect = wrap.getBoundingClientRect();
                        const cardRect = card ? card.getBoundingClientRect() : null;
                        return {
                            hasScroller: Boolean(scroller),
                            tabIndex: scroller ? scroller.getAttribute('tabindex') : null,
                            overflowX: scroller ? getComputedStyle(scroller).overflowX : null,
                            bleedRight: cardRect ? Math.round(wrapRect.right - cardRect.right) : 0,
                            bleedLeft: cardRect ? Math.round(cardRect.left - wrapRect.left) : 0,
                        };
                    });
                }""")
                assert wrap_checks, f"{route} at {width}x{height}: expected .table-wrap"
                for wc in wrap_checks:
                    assert wc["hasScroller"] and wc["tabIndex"] == "0"
                    assert wc["overflowX"] in ("auto", "scroll")
                    assert wc["bleedRight"] <= 1 and wc["bleedLeft"] <= 1, (
                        f"{route} at {width}x{height}: table-wrap bleeds past card: {wc}"
                    )

                # 3. At 1024px and 768px, .g2 collapses to a single column
                if width <= 1040 and (route.endswith("/build") or route.endswith("/agents")):
                    g2_cols = page.evaluate("""() => {
                        return [...document.querySelectorAll('.grid.g2')].map((g) => {
                            const tpl = getComputedStyle(g).gridTemplateColumns.trim();
                            return tpl ? tpl.split(/\\s+/).length : 0;
                        });
                    }""")
                    assert g2_cols and all(c == 1 for c in g2_cols), (
                        f"{route} at {width}x{height}: expected .g2 to collapse to 1 column, got {g2_cols}"
                    )

        # 4. Scroll cue toggling & Glossary Type select width at 1024x768
        page.set_viewport_size({"width": 1024, "height": 768})
        _open_route(page, base, f"#/p/{bg3_slug}/glossary", ".table-wrap table.glossary-table tbody tr")

        glossary_state = page.evaluate("""() => {
            const wrap = document.querySelector('.table-wrap');
            const scroller = wrap.querySelector('.table-wrap-scroll');
            const typeSelect = document.querySelector('.glossary-type-col select');
            const genderSelect = document.querySelector('.glossary-gender-col select');
            return {
                overflows: scroller.scrollWidth > scroller.clientWidth + 1,
                canRightInitial: wrap.classList.contains('can-scroll-right'),
                canLeftInitial: wrap.classList.contains('can-scroll-left'),
                typeWidth: typeSelect ? typeSelect.getBoundingClientRect().width : 0,
                genderWidth: genderSelect ? genderSelect.getBoundingClientRect().width : 0,
            };
        }""")
        assert glossary_state["typeWidth"] >= 96, f"Type select too narrow: {glossary_state}"
        assert glossary_state["genderWidth"] >= 96, f"Gender select too narrow: {glossary_state}"
        assert glossary_state["overflows"], "Expected Glossary table to overflow horizontally at 1024x768"
        assert glossary_state["canRightInitial"] is True
        assert glossary_state["canLeftInitial"] is False

        # Scroll to the right boundary -> can-scroll-left appears, can-scroll-right disappears, actions reachable
        after_scroll = page.evaluate("""() => {
            const wrap = document.querySelector('.table-wrap');
            const scroller = wrap.querySelector('.table-wrap-scroll');
            scroller.scrollLeft = scroller.scrollWidth;
            scroller.dispatchEvent(new Event('scroll'));
            const wrapRect = wrap.getBoundingClientRect();
            const usageBtn = [...document.querySelectorAll('.glossary-actions-col button')]
                .find((b) => b.textContent.trim() === 'Usage');
            const btnRect = usageBtn ? usageBtn.getBoundingClientRect() : null;
            return {
                canRightAfter: wrap.classList.contains('can-scroll-right'),
                canLeftAfter: wrap.classList.contains('can-scroll-left'),
                usageReachable: Boolean(btnRect && btnRect.left >= wrapRect.left - 1 && btnRect.right <= wrapRect.right + 1),
            };
        }""")
        assert after_scroll["canLeftAfter"] is True
        assert after_scroll["canRightAfter"] is False
        assert after_scroll["usageReachable"] is True

        browser.close()
    assert not page_errors, "\n".join(page_errors)
