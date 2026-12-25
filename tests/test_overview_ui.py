"""Browser tests for live overview SSE sync, post-toggle metric refresh, and searchable paginated sections."""
from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

sync_api = pytest.importorskip("playwright.sync_api")

from localie import paths
from localie.core import db
from localie.core import project as proj_mod
from localie.formats import uetext
from localie.server import app as server
from localie.server import runner


def _build_large_generic_project(tmp_path: Path, projects_dir: Path) -> tuple[str, Path]:
    """Create a generic uetext project with 72 sections (including 2 suggested editor-label sections)."""
    texts: list[dict] = []
    idx = 1

    # 2 large editor-only label sections (>= 30 rows, no prose, non-UI title) -> suggest_skip = True
    for s_idx in range(1, 3):
        sec_name = f"EditorPresets_{s_idx:02d}"
        for k in range(1, 33):
            texts.append({
                "ns": "",
                "key": f"{idx:032X}",
                "text": f"Preset Layer {s_idx}_{k}",
                "file": sec_name,
            })
            idx += 1

    # 70 regular sections (6 strings each -> 420 strings) so total sections = 72 (> 60 page size)
    for s_idx in range(1, 71):
        sec_name = f"Chapter_{s_idx:02d}"
        for k in range(1, 7):
            if s_idx == 68 and k == 1:
                line = "The lanterns of Elara never fade before dawn in the northern watchtower."
            else:
                line = f"Chapter {s_idx} dialogue line {k} spoken by the traveler in the valley."
            texts.append({
                "ns": "",
                "key": f"{idx:032X}",
                "text": line,
                "file": sec_name,
            })
            idx += 1

    src = tmp_path / "large_source"
    (src / "originals").mkdir(parents=True, exist_ok=True)
    (src / "originals" / "Game.uetext").write_bytes(uetext.dump(texts, culture="en"))
    manifest = {
        "title": "Chronicles of Elara",
        "resources": [{
            "id": "r01",
            "path": "Elara/Content/Localization/Game/en/Game.locres",
            "format": "uetext",
            "original": "originals/Game.uetext",
            "options": {},
        }],
    }
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    p = proj_mod.Project.create("Chronicles of Elara", "generic", "Greek", "el", source_path=str(src / "manifest.json"))
    try:
        p.import_source()
        # Mark 100 strings from Chapter sections as translated/checked/reviewed so EditorPresets stay todo (suggested)
        rows = p.conn.execute(
            "SELECT id FROM units WHERE status='new' AND grp NOT LIKE '%EditorPresets%' ORDER BY id LIMIT 100"
        ).fetchall()
        with db.Tx(p.conn):
            for n, row in enumerate(rows):
                st = "reviewed" if n < 40 else ("checked" if n < 70 else "translated")
                p.conn.execute("UPDATE units SET target=?, status=? WHERE id=?", (f"Μετάφραση {n}", st, row["id"]))
        slug = p.slug
        folder = p.folder
    finally:
        p.close()
    return slug, folder


@pytest.fixture()
def live_overview(tmp_path: Path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", tmp_path / "localie.json")
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects)
    for mod in (proj_mod, server, runner):
        monkeypatch.setattr(mod, "PROJECTS_DIR", projects)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    slug, folder = _build_large_generic_project(tmp_path, projects)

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
        yield f"http://127.0.0.1:{port}/", slug, folder
    finally:
        runner._RUNNERS.pop(slug, None)
        srv.should_exit = True
        thread.join(timeout=5)
        for pdir in projects.iterdir():
            db.close_pool(pdir / "localie.db")


def _launch_browser(pw):
    try:
        return pw.chromium.launch(args=["--no-sandbox"])
    except Exception as exc:
        pytest.skip(f"Chromium browser unavailable: {exc}")


def test_search_filter_and_pagination_beyond_60_rows(live_overview):
    base, slug, _ = live_overview
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(f"{base}#/p/{slug}/overview")
        page.wait_for_selector(".sections-table tbody tr", timeout=5000)

        # Page 1: 60 rows of 72
        assert page.locator(".sections-table tbody tr").count() == 60
        assert "Showing 1–60 of 72 parts" in page.locator(".sections-range").inner_text()
        assert page.get_by_role("button", name="Previous").is_disabled()
        assert not page.get_by_role("button", name="Next").is_disabled()

        # Page 2: 12 rows (61–72)
        page.get_by_role("button", name="Next").click()
        assert page.locator(".sections-table tbody tr").count() == 12
        assert "Showing 61–72 of 72 parts" in page.locator(".sections-range").inner_text()
        assert not page.get_by_role("button", name="Previous").is_disabled()
        assert page.get_by_role("button", name="Next").is_disabled()

        # Previous returns to page 1
        page.get_by_role("button", name="Previous").click()
        assert "Showing 1–60 of 72 parts" in page.locator(".sections-range").inner_text()

        # Search by section title beyond row 60
        search = page.locator(".sections-search")
        search.fill("Chapter_68")
        assert page.locator(".sections-table tbody tr").count() == 1
        assert "Chapter_68" in page.locator(".sections-table tbody tr").first.inner_text()

        # Search by sample text beyond row 60
        search.fill("northern watchtower")
        assert page.locator(".sections-table tbody tr").count() == 1
        assert "Chapter_68" in page.locator(".sections-table tbody tr").first.inner_text()

        # Empty search state + Clear filters
        search.fill("definitely_no_such_section_xyz")
        assert page.locator(".sections-empty").is_visible()
        page.get_by_role("button", name="Clear filters").click()
        assert search.input_value() == ""
        assert page.locator(".sections-table tbody tr").count() == 60

        # Filter chips: Suggested -> 2 editor preset sections
        page.locator(".sections-filter-group button[data-filter='suggested']").click()
        assert page.locator(".sections-table tbody tr").count() == 2
        assert "EditorPresets" in page.locator(".sections-table tbody").inner_text()

        # Filter chips: Switched off -> 0 initially
        page.locator(".sections-filter-group button[data-filter='off']").click()
        assert page.locator(".sections-empty").is_visible()

        browser.close()
        assert not errors


def test_toggle_section_and_bulk_switch_off_sync_metrics_and_preserve_state(live_overview):
    base, slug, _ = live_overview
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(f"{base}#/p/{slug}/overview")
        page.wait_for_selector(".sections-table tbody tr", timeout=5000)

        # Go to page 2 and record initial Strings KPI & sidebar Strings %
        page.get_by_role("button", name="Next").click()
        assert "Showing 61–72 of 72 parts" in page.locator(".sections-range").inner_text()

        strings_kpi = page.locator(".grid.g4 .tile").first.locator(".value")
        sidebar_strings = page.locator("#nav a", has_text="Strings").locator(".count")
        initial_active = int(strings_kpi.inner_text().replace(",", ""))
        initial_sidebar_pct = sidebar_strings.inner_text()

        # Untick first section on page 2
        first_row = page.locator(".sections-table tbody tr").first
        first_row_title = first_row.locator("td a").inner_text()
        first_row.locator("input[type='checkbox']").uncheck()

        # Wait for Strings KPI to decrease and sidebar % to update
        page.wait_for_function(
            "(prev) => parseInt(document.querySelector('.grid.g4 .tile .value').textContent.replace(/,/g, ''), 10) < prev",
            arg=initial_active,
            timeout=5000,
        )
        after_toggle_active = int(strings_kpi.inner_text().replace(",", ""))
        assert after_toggle_active == initial_active - 6
        assert sidebar_strings.inner_text() != initial_sidebar_pct

        # Page index is preserved on page 2 and row is now dimmed
        assert "Showing 61–72 of 72 parts" in page.locator(".sections-range").inner_text()
        assert page.locator(".sections-table tbody tr.section-row-off", has_text=first_row_title).count() == 1

        # Search query & filter are preserved across toggle
        search = page.locator(".sections-search")
        search.fill(first_row_title)
        page.locator(".sections-filter-group button[data-filter='off']").click()
        assert page.locator(".sections-table tbody tr").count() == 1
        # Tick it back on while filtered to 'off'
        page.locator(".sections-table tbody tr input[type='checkbox']").check()
        page.wait_for_function(
            "(expected) => parseInt(document.querySelector('.grid.g4 .tile .value').textContent.replace(/,/g, ''), 10) === expected",
            arg=initial_active,
            timeout=5000,
        )
        assert search.input_value() == first_row_title
        assert page.locator(".sections-filter-group button[data-filter='off']").get_attribute("aria-pressed") == "true"

        # Bulk switch-off button updates metrics and sidebar immediately
        page.get_by_role("button", name="Clear filters").click()
        bulk_btn = page.locator(".sections-bulk-slot button")
        assert bulk_btn.is_visible()
        bulk_btn.click()
        page.wait_for_function(
            "(prev) => parseInt(document.querySelector('.grid.g4 .tile .value').textContent.replace(/,/g, ''), 10) < prev",
            arg=initial_active,
            timeout=5000,
        )
        after_bulk_active = int(strings_kpi.inner_text().replace(",", ""))
        assert after_bulk_active == initial_active - 64  # 2 * 32 editor preset strings
        assert page.locator(".sections-bulk-slot button").count() == 0

        browser.close()
        assert not errors


def test_live_sse_sync_updates_summary_and_sidebar_without_disrupting_sections(live_overview):
    base, slug, folder = live_overview
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        page.goto(f"{base}#/p/{slug}/overview")
        page.wait_for_selector(".sections-table tbody tr", timeout=5000)

        # User types into search box and leaves it focused
        search = page.locator(".sections-search")
        search.click()
        search.fill("Chapter_68")
        assert page.locator(".sections-table tbody tr").count() == 1

        initial_donut_pct = page.locator(".donut-center .pct").inner_text()
        assert page.locator(".overview-runner-slot .live-badge").count() == 0

        # Simulate live runner activity + newly translated strings in DB so /api/events broadcasts SSE state
        r = runner.get(folder)
        r.status = "translating"
        r.running = lambda: True  # type: ignore[method-assign]
        p = proj_mod.Project(folder)
        try:
            more = p.conn.execute("SELECT id FROM units WHERE status='new' ORDER BY id LIMIT 120").fetchall()
            with db.Tx(p.conn):
                for row in more:
                    p.conn.execute("UPDATE units SET target='Ζωντανή μετάφραση', status='translated' WHERE id=?", (row["id"],))
            # Clear stats cache so next SSE tick sees updated stats immediately
            p._stats_cache = None
        finally:
            p.close()

        # Header runner badge, donut %, pipeline stage 4, and sidebar update live via SSE
        page.wait_for_selector(".overview-runner-slot .live-badge", timeout=5000)
        assert "Agents: translating" in page.locator(".overview-runner-slot .live-badge").inner_text()
        page.wait_for_function(
            "(prev) => document.querySelector('.donut-center .pct')?.textContent !== prev",
            arg=initial_donut_pct,
            timeout=5000,
        )
        new_pct = page.locator(".donut-center .pct").inner_text()
        assert new_pct != initial_donut_pct
        assert f"Running ({new_pct})" in page.locator(".stepper").inner_text()
        assert page.locator("#nav a", has_text="Strings").locator(".count").inner_text() == new_pct
        assert page.locator("#nav a", has_text="Agents & tasks").locator(".pulse-dot").count() == 1

        # Search input value & filtered table were NOT disrupted by SSE updates
        assert search.input_value() == "Chapter_68"
        assert page.locator(".sections-table tbody tr").count() == 1

        # Navigating away clears handler cleanly with no errors
        page.goto(f"{base}#/p/{slug}/settings")
        page.wait_for_selector("#main h1", timeout=5000)
        page.wait_for_timeout(500)

        browser.close()
        assert not errors


def test_sections_fetch_error_shows_inline_retry(live_overview):
    base, slug, _ = live_overview
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1440, "height": 960})
        errors: list[str] = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        attempts = {"count": 0}

        def handle_sections(route):
            if route.request.method == "GET" and attempts["count"] == 0:
                attempts["count"] += 1
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"error": "Database temporarily busy"}),
                )
            else:
                attempts["count"] += 1
                route.continue_()

        page.route(f"**/api/p/{slug}/sections", handle_sections)

        page.goto(f"{base}#/p/{slug}/overview")
        page.wait_for_selector(".sections-error", timeout=5000)
        assert "What is translated" in page.locator(".sections-card").inner_text()
        assert "Database temporarily busy" in page.locator(".sections-error").inner_text()

        # Clicking Retry reloads sections cleanly
        page.locator(".sections-error").get_by_role("button", name="Retry").click()
        page.wait_for_selector(".sections-table tbody tr", timeout=5000)
        assert page.locator(".sections-table tbody tr").count() == 60
        assert attempts["count"] == 2

        browser.close()
        assert not errors
