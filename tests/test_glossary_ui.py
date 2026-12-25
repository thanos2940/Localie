"""Browser E2E tests for project Glossary and Shared Glossary UX improvements."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

sync_api = pytest.importorskip("playwright.sync_api")

from localie import paths
from localie.core import db, workspace_glossary
from localie.core import project as project_mod
from localie.core.project import Project
from localie.server import app as server
from localie.server import runner

from .fixtures import make_english_pak


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def live_glossary_env(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    pak_a = make_english_pak(
        tmp_path / "Elara.pak",
        [
            ("u1", "Elara carries the Starlight Relic into the Citadel."),
            ("u2", "The Astral Blade glows near the Moonwell."),
        ],
    )
    proj_a = Project.create("Chronicles of Elara", "bg3", "Greek", "el", source_path=str(pak_a))
    proj_a.import_source()
    now = db.now()
    with db.Tx(proj_a.conn):
        proj_a.conn.execute(
            """INSERT INTO glossary
               (term, translation, type, gender, note, sense, status, freq, keep_original, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("Starlight Relic", "Κειμήλιο του Αστρόφωτος", "item", "neuter", "Key quest artifact", "", "proposed", 5, 0, now),
        )
        proj_a.conn.execute(
            """INSERT INTO glossary
               (term, translation, type, gender, note, sense, status, freq, keep_original, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("Elara", "", "character", "feminine", "Main protagonist", "", "proposed", 12, 1, now),
        )
        proj_a.conn.execute(
            """INSERT INTO glossary
               (term, translation, type, gender, note, sense, status, freq, keep_original, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("Citadel", "Ακρόπολη", "location", "feminine", "Capital fortress", "", "approved", 8, 0, now),
        )
    slug_a = proj_a.slug
    proj_a.close()

    # Create a second project in the same language pair to provide inherited workspace terms
    pak_b = make_english_pak(tmp_path / "Other.pak", [("u1", "Astral Blade and Moonwell.")])
    proj_b = Project.create("Realm of Echoes", "bg3", "Greek", "el", source_path=str(pak_b))
    proj_b.import_source()
    with db.Tx(proj_b.conn):
        proj_b.conn.execute(
            """INSERT INTO glossary
               (term, translation, type, gender, note, sense, status, freq, keep_original, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("Astral Blade", "Αστρική Λεπίδα", "item", "feminine", "Legendary sword", "", "approved", 4, 0, now),
        )
        proj_b.conn.execute(
            """INSERT INTO glossary
               (term, translation, type, gender, note, sense, status, freq, keep_original, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("Moonwell", "Πηγή της Σελήνης", "location", "feminine", "Sacred spring", "", "approved", 3, 0, now),
        )
    workspace_glossary.rebuild_workspace_glossary(projects_dir)
    proj_b.close()

    port = _free_port()
    config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error")
    uv_server = uvicorn.Server(config)
    uv_server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while not uv_server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert uv_server.started

    try:
        yield f"http://127.0.0.1:{port}/", slug_a, projects_dir
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)
        for folder in projects_dir.iterdir():
            if folder.is_dir():
                db.close_pool(folder / "localie.db")
        db.close_pool(projects_dir / "glossary.db")


def _launch_browser(pw):
    try:
        return pw.chromium.launch(args=["--no-sandbox"])
    except Exception as exc:
        pytest.skip(f"Chromium browser unavailable: {exc}")


def test_project_glossary_inline_save_rollback_and_keep_original(live_glossary_env):
    base, slug, projects_dir = live_glossary_env
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(f"{base}#/p/{slug}/glossary")
        page.wait_for_selector("tbody tr", timeout=5000)

        # Elara starts with keep_original=True: read-only input displaying source term
        elara_row = page.locator("tbody tr", has_text="Elara")
        elara_tr = elara_row.locator('input[aria-label="Translation for Elara"]')
        elara_keep = elara_row.locator('label.glossary-keep-toggle input[type="checkbox"]')
        assert elara_keep.is_checked()
        assert elara_tr.input_value() == "Elara"
        assert elara_tr.get_attribute("readonly") is not None

        # Editing Elara's note shows inline Saved cue and does NOT overwrite keep_original
        elara_note = elara_row.locator('input[aria-label="Note for Elara"]')
        elara_note.fill("Heroine of the realm")
        elara_note.press("Tab")
        sync_api.expect(elara_row.locator(".glossary-save-cue")).to_be_visible(timeout=3000)
        sync_api.expect(elara_row.locator(".glossary-save-cue")).to_contain_text("Saved")
        assert elara_keep.is_checked()

        # Verify keep_original remained 1 in DB
        p = Project(projects_dir / slug)
        try:
            row_db = p.conn.execute("SELECT keep_original, note FROM glossary WHERE term='Elara'").fetchone()
            assert row_db["keep_original"] == 1
            assert row_db["note"] == "Heroine of the realm"
        finally:
            p.close()

        # Toggle Keep original OFF on Elara, then edit translation
        elara_keep.uncheck()
        sync_api.expect(elara_row.locator(".glossary-save-cue")).to_be_visible(timeout=3000)
        assert elara_tr.get_attribute("readonly") is None
        elara_tr.fill("Ελάρα")
        elara_tr.press("Tab")
        sync_api.expect(elara_row.locator(".glossary-save-cue")).to_be_visible(timeout=3000)

        # Simulate a 500 error on PUT and verify automatic rollback + error toast
        starlight_row = page.locator("tbody tr", has_text="Starlight Relic")
        starlight_tr = starlight_row.locator('input[aria-label="Translation for Starlight Relic"]')
        original_val = starlight_tr.input_value()

        def fail_put(route):
            if route.request.method == "PUT":
                route.fulfill(status=500, content_type="application/json", body='{"detail":"Simulated server error"}')
            else:
                route.continue_()

        page.route(f"**/api/p/{slug}/glossary/*", fail_put)
        starlight_tr.fill("Broken translation")
        starlight_tr.press("Tab")
        sync_api.expect(page.locator("#toasts .toast.error")).to_be_visible(timeout=3000)
        sync_api.expect(starlight_tr).to_have_value(original_val, timeout=3000)
        page.unroute(f"**/api/p/{slug}/glossary/*", fail_put)

        browser.close()


def test_workspace_override_drafts_preserve_siblings_and_dirty_guard(live_glossary_env):
    base, slug, _ = live_glossary_env
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(f"{base}#/p/{slug}/glossary")
        page.wait_for_selector("#glossary-tab-workspace", timeout=5000)

        # Open Workspace tab
        page.locator("#glossary-tab-workspace").click()
        page.wait_for_selector("tbody tr:has-text('Astral Blade')", timeout=5000)

        row_astral = page.locator("tbody tr", has_text="Astral Blade")
        row_moon = page.locator("tbody tr", has_text="Moonwell")

        # Click Override locally on Astral Blade and type a draft
        row_astral.get_by_role("button", name="Override locally").click()
        astral_input = row_astral.locator('input[aria-label="Astral Blade translation"]')
        sync_api.expect(astral_input).to_be_visible()
        sync_api.expect(row_astral.locator(".pill.editing-override")).to_have_text("Editing override")
        assert "row-overridden" not in (row_astral.get_attribute("class") or "")
        sync_api.expect(row_astral.get_by_role("button", name="Cancel")).to_be_visible()
        astral_input.fill("Αστρικό Ξίφος")

        # Now click Override locally on Moonwell — Astral Blade's unsaved draft must remain intact
        row_moon.get_by_role("button", name="Override locally").click()
        moon_input = row_moon.locator('input[aria-label="Moonwell translation"]')
        sync_api.expect(moon_input).to_be_visible()
        moon_input.fill("Φεγγαροπηγή")

        assert astral_input.input_value() == "Αστρικό Ξίφος"
        sync_api.expect(row_astral.locator(".pill.editing-override")).to_have_text("Editing override")
        sync_api.expect(row_moon.locator(".pill.editing-override")).to_have_text("Editing override")

        # Navigating away while drafts are open triggers the dirty-guard dialog
        page.locator("#nav a", has_text="Overview").click()
        dlg = page.locator("dialog.modal[open]")
        sync_api.expect(dlg).to_be_visible(timeout=3000)
        sync_api.expect(dlg).to_contain_text("unsaved")
        dlg.get_by_role("button", name="Stay on page").click()
        sync_api.expect(dlg).to_be_hidden(timeout=3000)

        # Both drafts still intact after staying on page
        assert astral_input.input_value() == "Αστρικό Ξίφος"
        assert moon_input.input_value() == "Φεγγαροπηγή"

        # Cancel Moonwell draft only — Astral Blade draft remains
        row_moon.get_by_role("button", name="Cancel").click()
        sync_api.expect(row_moon.get_by_role("button", name="Override locally")).to_be_visible()
        assert astral_input.input_value() == "Αστρικό Ξίφος"

        # Save Astral Blade override — transitions to Overridden locally with row-overridden & Reset
        row_astral.get_by_role("button", name="Save").click()
        sync_api.expect(row_astral.locator(".pill.overridden")).to_have_text("Overridden locally", timeout=3000)
        assert "row-overridden" in (row_astral.get_attribute("class") or "")
        sync_api.expect(row_astral.get_by_role("button", name="Reset")).to_be_visible()

        browser.close()


def test_debounced_search_clear_tab_aware_export_and_header_layout(live_glossary_env):
    base, slug, _ = live_glossary_env
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(f"{base}#/p/{slug}/glossary")
        page.wait_for_selector("tbody tr", timeout=5000)

        # Header has 3 top-level controls: Add term, Sync workspace, More actions
        head_actions = page.locator(".page-head .row > button, .page-head .row > .glossary-menu-wrap")
        assert head_actions.count() == 3
        sync_api.expect(page.locator(".page-head").get_by_role("button", name="Add term")).to_be_visible()
        sync_api.expect(page.locator(".page-head").get_by_role("button", name="Sync workspace")).to_be_visible()
        more_btn = page.locator(".page-head").get_by_role("button", name="More actions")
        sync_api.expect(more_btn).to_be_visible()

        # Debounced search without pressing Enter + Clear button
        search = page.locator('input[aria-label="Search terms or translations"]')
        clear_btn = page.locator("button.glossary-clear-btn")
        sync_api.expect(clear_btn).to_be_hidden()

        search.fill("Starlight")
        sync_api.expect(clear_btn).to_be_visible()
        sync_api.expect(page.locator("tbody tr")).to_have_count(1, timeout=3000)
        sync_api.expect(page.locator("tbody tr").first).to_contain_text("Starlight Relic")

        # Verify single-row toolbar alignment at 1280x800 (no wrapping)
        toolbar_box = page.locator(".glossary-toolbar").bounding_box()
        search_box = search.bounding_box()
        bulk_box = page.locator(".glossary-bulk").bounding_box()
        assert toolbar_box and search_box and bulk_box
        assert abs(search_box["y"] - bulk_box["y"]) < 12, "Filter controls and bulk bar should stay on one row at 1280px"

        # Clear resets search and restores both rows
        clear_btn.click()
        sync_api.expect(clear_btn).to_be_hidden()
        sync_api.expect(search).to_have_value("")
        sync_api.expect(page.locator("tbody tr")).to_have_count(2, timeout=3000)

        # Keyboard navigation on More actions menu
        more_btn.focus()
        page.keyboard.press("ArrowDown")
        menu = page.locator("#glossary-more-menu")
        sync_api.expect(menu).to_be_visible()
        assert page.evaluate("document.activeElement?.textContent") == "Find candidates"
        page.keyboard.press("Escape")
        sync_api.expect(menu).to_be_hidden()
        assert page.evaluate("document.activeElement?.textContent") == "More actions"

        # Switch to Workspace tab and verify Export modal defaults to Workspace terms & calls /api/workspace/glossary/export
        page.locator("#glossary-tab-workspace").click()
        page.wait_for_selector("tbody tr:has-text('Astral Blade')", timeout=5000)

        more_btn.click()
        menu.get_by_role("menuitem", name="Export").click()
        dlg = page.locator("dialog.modal[open]")
        sync_api.expect(dlg).to_be_visible()
        scope_sel = dlg.locator("select").nth(1)
        assert scope_sel.input_value() == "workspace"

        captured_urls: list[str] = []

        def capture_export(route):
            captured_urls.append(route.request.url)
            route.continue_()

        page.route("**/api/workspace/glossary/export*", capture_export)
        dlg.get_by_role("button", name="Download").click()
        sync_api.expect(dlg).to_be_hidden(timeout=3000)
        assert len(captured_urls) == 1
        assert "source_lang=en" in captured_urls[0]
        assert "target_code=el" in captured_urls[0]

        browser.close()


def test_shared_glossary_save_rollback_keep_original_search_and_dirty_guard(live_glossary_env):
    base, _, _ = live_glossary_env
    with sync_api.sync_playwright() as pw:
        browser = _launch_browser(pw)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(f"{base}#/glossary")
        page.wait_for_selector("tbody tr:has-text('Astral Blade')", timeout=5000)

        # Debounced search & Clear in Shared Glossary
        search = page.locator('input[aria-label="Search shared terms or translations"]')
        clear_btn = page.locator("button.glossary-clear-btn")
        search.fill("Moonwell")
        sync_api.expect(clear_btn).to_be_visible()
        sync_api.expect(page.locator("tbody tr")).to_have_count(1, timeout=3000)
        clear_btn.click()
        sync_api.expect(clear_btn).to_be_hidden()
        sync_api.expect(page.locator("tbody tr")).to_have_count(3, timeout=3000)

        # Keep original toggle ON -> read-only + Saved cue
        row_moon = page.locator("tbody tr", has_text="Moonwell")
        moon_tr = row_moon.locator('input[aria-label="Translation for Moonwell"]')
        moon_keep = row_moon.locator('label.glossary-keep-toggle input[type="checkbox"]')
        moon_keep.check()
        sync_api.expect(row_moon.locator(".glossary-save-cue")).to_be_visible(timeout=3000)
        assert moon_tr.input_value() == "Moonwell"
        assert moon_tr.get_attribute("readonly") is not None

        # Simulate 409 error on Shared Glossary PUT -> reverts value and shows error toast
        row_astral = page.locator("tbody tr", has_text="Astral Blade")
        astral_tr = row_astral.locator('input[aria-label="Translation for Astral Blade"]')
        orig_astral = astral_tr.input_value()

        def fail_409(route):
            if route.request.method == "PUT":
                route.fulfill(status=409, content_type="application/json", body='{"detail":"Conflict"}')
            else:
                route.continue_()

        page.route("**/api/workspace/glossary/*", fail_409)
        astral_tr.fill("Conflict translation")
        astral_tr.press("Tab")
        sync_api.expect(page.locator("#toasts .toast.error")).to_be_visible(timeout=3000)
        sync_api.expect(astral_tr).to_have_value(orig_astral, timeout=3000)
        page.unroute("**/api/workspace/glossary/*", fail_409)

        # Dirty guard triggers on uncommitted inline input edit
        astral_note = row_astral.locator('input[aria-label="Note for Astral Blade"]')
        astral_note.focus()
        page.keyboard.type(" uncommitted")
        page.locator("#nav a", has_text="Providers & Keys").click()
        dlg = page.locator("dialog.modal[open]")
        sync_api.expect(dlg).to_be_visible(timeout=3000)
        dlg.get_by_role("button", name="Stay on page").click()
        sync_api.expect(dlg).to_be_hidden(timeout=3000)

        browser.close()
