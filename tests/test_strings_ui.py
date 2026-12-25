"""Browser E2E tests for Strings queue navigation, lock banner, offset pagination, empty state, and search."""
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
from localie.core import db, qa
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
def live_strings_project(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    entries = []
    for idx in range(1, 61):
        uid = f"u{idx:03d}"
        if idx == 4:
            text = "Welcome back, traveler. The storm washed out the eastern bridge."
        elif idx == 27:
            text = "UniqueDragonPhrase guards the mountain pass."
        elif idx == 33:
            text = "SilverLantern shines inside the tavern."
        else:
            text = f"Line number {idx:03d} in the translation queue."
        entries.append((uid, text))

    pak = make_english_pak(tmp_path / "English.pak", entries)
    p = Project.create("Eldoria Queue", "bg3", "French", "fr", source_path=str(pak))
    p.import_source()
    with db.Tx(p.conn):
        p.conn.execute(
            "INSERT INTO tasks (id, kind, status, unit_count, created_at, path) VALUES (?, 'translate', 'open', 1, ?, ?)",
            ("task_014", db.now(), "work/task_014"),
        )
        p.conn.execute(
            "UPDATE units SET status='claimed', task_id='task_014', target=? WHERE uid='u004'",
            ("Bon retour, voyageur. La tempête a emporté le pont est.",),
        )
    slug = p.slug
    db_path = projects_dir / slug / "localie.db"
    p.close()

    port = _free_port()
    config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error")
    uv_server = uvicorn.Server(config)
    uv_server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while not uv_server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert uv_server.started, "uvicorn test server failed to start"

    try:
        yield f"http://127.0.0.1:{port}", slug
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)
        db.close_pool(db_path)


@pytest.fixture()
def browser_page():
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        except Exception as exc:
            pytest.skip(f"Chromium browser unavailable: {exc}")
        context = browser.new_context(viewport={"width": 1280, "height": 840})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        try:
            yield page
            assert not page_errors, f"Uncaught page errors: {page_errors}"
        finally:
            context.close()
            browser.close()


def test_filtered_approve_preserves_queue_position(live_strings_project, browser_page):
    base_url, slug = live_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings?status=todo", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    # Click row 12 (0-indexed 11) in status=todo and capture its neighbor (row 13)
    row_12_source = page.locator("tbody tr.clickable").nth(11).locator("td").nth(1).inner_text().strip()
    row_13_source = page.locator("tbody tr.clickable").nth(12).locator("td").nth(1).inner_text().strip()
    assert row_12_source != row_13_source

    page.locator("tbody tr.clickable").nth(11).click()
    page.wait_for_selector(".editor textarea.target")
    page.locator(".editor textarea.target").fill("Traduction approuvée pour la ligne douze.")
    page.locator(".editor button:has-text('Approve & next')").click()

    # The editor should open the string that shifted into row 12 (old row 13), not row 0
    page.wait_for_function(
        "(expected) => document.querySelector('.editor .text-block')?.textContent?.includes(expected)",
        arg=row_13_source,
        timeout=5000,
    )
    assert page.locator("tbody tr.clickable").nth(11).locator("td").nth(1).inner_text().strip() == row_13_source


def test_cross_page_navigation_and_offset_reload(live_strings_project, browser_page):
    base_url, slug = live_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")
    assert page.locator("tbody tr.clickable").count() == 50

    # Open row 1: ↑ disabled, ↓ enabled
    page.locator("tbody tr.clickable").first.click()
    page.wait_for_selector(".editor textarea.target")
    assert page.locator(".editor button[aria-label='Previous string']").is_disabled()
    assert not page.locator(".editor button[aria-label='Next string']").is_disabled()

    # Open row 50 (index 49): ↓ still enabled because page 2 exists
    page.locator("tbody tr.clickable").nth(49).click()
    page.wait_for_function(
        "() => document.querySelector('.editor .text-block')?.textContent?.includes('Line number 050')",
        timeout=5000,
    )
    assert not page.locator(".editor button[aria-label='Next string']").is_disabled()

    # Alt+ArrowDown from row 50 loads page 2 and opens its first string (u051)
    page.keyboard.press("Alt+ArrowDown")
    page.wait_for_function(
        "() => document.querySelector('.pager')?.textContent?.includes('Page 2 of 2')"
        " && document.querySelector('.editor .text-block')?.textContent?.includes('Line number 051')",
        timeout=5000,
    )
    assert "offset=50" in page.url
    assert not page.locator(".editor button[aria-label='Previous string']").is_disabled()

    # Stepping backward from page 2 row 1 loads page 1 and opens row 50 (u050)
    page.locator(".editor button[aria-label='Previous string']").click()
    page.wait_for_function(
        "() => document.querySelector('.pager')?.textContent?.includes('Page 1 of 2')"
        " && document.querySelector('.editor .text-block')?.textContent?.includes('Line number 050')",
        timeout=5000,
    )

    # Approve & next on row 50 loads page 2 and opens its first string (u051)
    page.locator(".editor textarea.target").fill("Ligne cinquante approuvée.")
    page.locator(".editor button:has-text('Approve & next')").click()
    page.wait_for_function(
        "() => document.querySelector('.pager')?.textContent?.includes('Page 2 of 2')"
        " && document.querySelector('.editor .text-block')?.textContent?.includes('Line number 051')",
        timeout=5000,
    )

    # At true end of queue (u060), ↓ is disabled
    page.locator("tbody tr.clickable").last.click()
    page.wait_for_function(
        "() => document.querySelector('.editor .text-block')?.textContent?.includes('Line number 060')",
        timeout=5000,
    )
    assert page.locator(".editor button[aria-label='Next string']").is_disabled()

    # Reloading #/p/{slug}/strings?offset=50 restores page 2 directly
    page.goto(f"{base_url}/#/p/{slug}/strings?offset=50", wait_until="domcontentloaded")
    page.wait_for_function(
        "() => document.querySelector('.pager')?.textContent?.includes('Page 2 of 2')",
        timeout=5000,
    )
    first_row_text = page.locator("tbody tr.clickable").first.locator("td").nth(1).inner_text().strip()
    assert "Line number 051" in first_row_text


def test_locked_string_banner_and_disabled_controls(live_strings_project, browser_page):
    base_url, slug = live_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    # Row 4 (u004) shows the compact Locked indicator
    locked_row = page.locator("tbody tr.clickable").nth(3)
    assert locked_row.locator(".pill.locked").is_visible()
    assert "Locked" in locked_row.locator(".pill.locked").inner_text()

    # Open locked row in editor
    locked_row.click()
    banner = page.locator("[data-purpose='task-lock-banner']")
    banner.wait_for(state="visible", timeout=5000)
    assert "task_014" in banner.inner_text()
    link = banner.locator("a.lock-banner-link")
    assert link.get_attribute("href") == f"#/p/{slug}/agents"

    # Translation, feminine variant, and note inputs are read-only
    assert page.locator(".editor textarea.target").evaluate("el => el.readOnly") is True
    assert page.locator(".editor input[placeholder*='Note']").evaluate("el => el.readOnly") is True

    # All mutating controls are disabled
    for label in ("Approve & next", "Save", "Suggest with AI", "Skip", "Reset"):
        assert page.locator(f".editor button:has-text('{label}')").is_disabled(), f"{label} should be disabled"


def test_search_debounce_button_and_empty_state_clear_filters(live_strings_project, browser_page):
    base_url, slug = live_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    search_input = page.locator("[data-purpose='search-toolbar'] > input")
    search_btn = page.locator("[data-purpose='search-toolbar'] > button:has-text('Search')")
    assert search_btn.is_visible()

    # Debounced typing filters without Enter
    search_input.fill("UniqueDragonPhrase")
    page.wait_for_function(
        "() => document.querySelectorAll('tbody tr.clickable').length === 1",
        timeout=5000,
    )
    assert "UniqueDragonPhrase" in page.locator("tbody tr.clickable").first.inner_text()

    # Clicking Search filters immediately without Enter
    search_input.fill("SilverLantern")
    search_btn.click()
    page.wait_for_function(
        "() => document.querySelectorAll('tbody tr.clickable').length === 1"
        " && document.querySelector('tbody tr.clickable')?.textContent?.includes('SilverLantern')",
        timeout=5000,
    )

    # Zero matches displays empty state with Clear filters button
    search_input.fill("NoSuchStringExistsAnywhere999")
    page.wait_for_selector("[data-purpose='strings-empty-state']", timeout=5000)
    clear_btn = page.locator("[data-purpose='strings-empty-state'] button:has-text('Clear filters')")
    assert clear_btn.is_visible()

    # Clicking Clear filters restores the full queue
    clear_btn.click()
    page.wait_for_function(
        "() => document.querySelectorAll('tbody tr.clickable').length === 50",
        timeout=5000,
    )
    assert search_input.input_value() == ""


def test_draft_save_and_ctrl_s_stay_in_place_while_approve_advances(live_strings_project, browser_page):
    base_url, slug = live_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings?status=todo", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    row_1_source = page.locator("tbody tr.clickable").nth(0).locator("td").nth(1).inner_text().strip()
    row_2_source = page.locator("tbody tr.clickable").nth(1).locator("td").nth(1).inner_text().strip()
    assert "Line number 001" in row_1_source
    assert "Line number 002" in row_2_source

    # Open row 1 under status=todo filter, edit, and click draft Save
    page.locator("tbody tr.clickable").nth(0).click()
    page.wait_for_selector(".editor textarea.target")
    ta = page.locator(".editor textarea.target")
    ta.fill("Brouillon ligne un.")
    assert page.locator("[data-purpose='unsaved-badge']").is_visible()

    page.locator(".editor button:text-is('Save')").click()
    # Unit leaves status=todo rows, but editor stays on row 1 with updated status and cleared dirty state
    page.wait_for_function(
        "() => document.querySelector('.editor .pill.translated') !== null"
        " && document.querySelector('[data-purpose=\"unsaved-badge\"]')?.classList.contains('hidden')",
        timeout=5000,
    )
    assert row_1_source in page.locator(".editor .text-block").first.inner_text()
    assert ta.input_value() == "Brouillon ligne un."
    assert page.locator("tbody tr.clickable").nth(0).locator("td").nth(1).inner_text().strip() == row_2_source

    # Edit again and save via Ctrl+S — stays on the same string
    ta.fill("Brouillon ligne un révisé.")
    assert page.locator("[data-purpose='unsaved-badge']").is_visible()
    ta.press("Control+s")
    page.wait_for_function(
        "() => document.querySelector('[data-purpose=\"unsaved-badge\"]')?.classList.contains('hidden')"
        " && document.querySelector('.editor textarea.target')?.value === 'Brouillon ligne un révisé.'",
        timeout=5000,
    )
    assert row_1_source in page.locator(".editor .text-block").first.inner_text()

    # In unfiltered view, draft Save refreshes the row preview in place, while Approve & next advances
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")
    page.locator("tbody tr.clickable").nth(1).click()
    page.wait_for_function(
        "() => document.querySelector('.editor .text-block')?.textContent?.includes('Line number 002')",
        timeout=5000,
    )
    ta = page.locator(".editor textarea.target")
    ta.fill("Brouillon ligne deux.")
    page.locator(".editor button:text-is('Save')").click()
    page.wait_for_function(
        "() => document.querySelectorAll('tbody tr.clickable')[1]?.textContent?.includes('Brouillon ligne deux.')"
        " && document.querySelector('[data-purpose=\"unsaved-badge\"]')?.classList.contains('hidden')",
        timeout=5000,
    )
    assert "Line number 002" in page.locator(".editor .text-block").first.inner_text()

    page.locator(".editor button:has-text('Approve & next')").click()
    page.wait_for_function(
        "() => document.querySelector('.editor .text-block')?.textContent?.includes('Line number 003')",
        timeout=5000,
    )


def test_ai_apply_prompts_on_dirty_draft_and_preserves_on_cancel(live_strings_project, browser_page):
    base_url, slug = live_strings_project
    page = browser_page

    def _mock_suggest(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body='{"suggestion":"Suggestion IA pour la ligne un.","model":"mock-model","issues":[]}',
        )

    page.route("**/api/p/*/units/*/suggest", _mock_suggest)

    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")
    page.locator("tbody tr.clickable").nth(0).click()
    page.wait_for_selector(".editor textarea.target")
    ta = page.locator(".editor textarea.target")

    # 1. Clean draft: Apply replaces immediately without confirmation dialog
    page.locator(".editor button:has-text('Suggest with AI')").click()
    card = page.locator("[data-purpose='ai-suggestion-card']")
    card.wait_for(state="visible", timeout=5000)
    card.locator("button:text-is('Apply')").click()
    card.wait_for(state="detached", timeout=5000)
    assert page.locator("dialog.modal[open]").count() == 0
    assert ta.input_value() == "Suggestion IA pour la ligne un."

    # 2. Dirty draft matching AI suggestion: Apply skips redundant confirmation dialog
    page.locator(".editor button:has-text('Suggest with AI')").click()
    card.wait_for(state="visible", timeout=5000)
    card.locator("button:text-is('Apply')").click()
    card.wait_for(state="detached", timeout=5000)
    assert page.locator("dialog.modal[open]").count() == 0
    assert ta.input_value() == "Suggestion IA pour la ligne un."

    # 3. Dirty draft differing from AI suggestion: prompts, preserves draft & card on Cancel
    ta.fill("Mon brouillon manuel.")
    page.locator(".editor button:has-text('Suggest with AI')").click()
    card.wait_for(state="visible", timeout=5000)
    card.locator("button:text-is('Apply')").click()

    dialog = page.locator("dialog.modal[open]")
    dialog.wait_for(state="visible", timeout=5000)
    assert "Replace unsaved edits?" in dialog.inner_text()

    dialog.locator("button:text-is('Cancel')").click()
    dialog.wait_for(state="detached", timeout=5000)
    assert ta.input_value() == "Mon brouillon manuel."
    assert card.is_visible()

    # 4. Confirming replaces draft text and closes the AI suggestion card
    card.locator("button:text-is('Apply')").click()
    dialog.wait_for(state="visible", timeout=5000)
    dialog.locator("button:text-is('Apply suggestion')").click()
    dialog.wait_for(state="detached", timeout=5000)
    card.wait_for(state="detached", timeout=5000)
    assert ta.input_value() == "Suggestion IA pour la ligne un."


@pytest.fixture()
def live_plural_strings_project(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    entries = [
        ("u001", "New Game"),
        ("u002", "%d gold coin!"),
        ("u003", "Continue Journey"),
    ]
    pak = make_english_pak(tmp_path / "English.pak", entries)
    p = Project.create("Plural Queue", "bg3", "Polish", "pl", source_path=str(pak))
    p.import_source()
    forms = {
        "one": "%d złota moneta znaleziona w pradawnej skrzyni skarbów ukrytej głęboko pod zamkiem!",
        "few": "%d złote monety!",
        "many": "%d złotych monet!",
        "other": "%d złotej monety!",
    }
    with db.Tx(p.conn):
        p.conn.execute(
            "UPDATE units SET source_plural=?, target=?, plural_forms=?, status='translated' WHERE uid='u002'",
            ("%d gold coins!", forms["one"], json.dumps(forms, ensure_ascii=False)),
        )
        p.conn.execute(
            "UPDATE units SET target=?, status='reviewed' WHERE uid='u001'",
            ("Nowa gra",),
        )
    qa.run(p)
    slug = p.slug
    db_path = projects_dir / slug / "localie.db"
    p.close()

    port = _free_port()
    config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error")
    uv_server = uvicorn.Server(config)
    uv_server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while not uv_server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert uv_server.started, "uvicorn test server failed to start"

    try:
        yield f"http://127.0.0.1:{port}", slug
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)
        db.close_pool(db_path)


def test_plural_qa_dismissal_is_form_aware_and_tracks_dirty_tabs(live_plural_strings_project, browser_page):
    base_url, slug = live_plural_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    # Open the plural string (row 2)
    page.locator("tbody tr.clickable").nth(1).click()
    page.wait_for_selector(".plural-tabs button[role='tab']")

    # Warning is present and Ignore button is visible on 'one'
    ignore_btn = page.locator(".editor .issue-ignore-btn")
    assert ignore_btn.count() >= 1
    assert ignore_btn.first.is_visible()
    assert page.locator("[data-purpose='issues-unsaved-hint']").count() == 0

    # Switching to 'few', 'many', and 'other' keeps Ignore visible on saved string
    for cat in ("few", "many", "other"):
        page.locator(f".plural-tabs button[data-plural='{cat}']").click()
        assert ignore_btn.first.is_visible(), f"Ignore button should remain visible on '{cat}' tab"

    # Editing 'other' hides Ignore, marks 'other' tab dirty, and shows save hint
    ta = page.locator(".editor textarea.target")
    orig_other = ta.input_value()
    ta.fill(orig_other + " (edited)")
    assert ignore_btn.count() == 0
    assert page.locator("[data-purpose='issues-unsaved-hint']").is_visible()
    other_tab = page.locator(".plural-tabs button[data-plural='other']")
    one_tab = page.locator(".plural-tabs button[data-plural='one']")
    assert other_tab.get_attribute("data-dirty") == "true"
    assert one_tab.get_attribute("data-dirty") == "false"

    # Returning to 'one' STILL hides Ignore and keeps 'other' marked dirty
    one_tab.click()
    assert ignore_btn.count() == 0
    assert page.locator("[data-purpose='issues-unsaved-hint']").is_visible()
    assert other_tab.get_attribute("data-dirty") == "true"

    # Reverting 'other' back to saved text immediately restores Ignore and clears dirty marker
    other_tab.click()
    ta.fill(orig_other)
    assert other_tab.get_attribute("data-dirty") == "false"
    assert ignore_btn.first.is_visible()
    assert page.locator("[data-purpose='issues-unsaved-hint']").count() == 0

    # Clicking Ignore from 'other' tab dismisses the warning
    ignore_btn.first.click()
    page.wait_for_selector("[data-purpose='ignored-warnings']", timeout=5000)
    assert page.locator(".editor .issue-ignore-btn").count() == 0


def test_plural_tabs_roving_tabindex_and_arrow_navigation(live_plural_strings_project, browser_page):
    base_url, slug = live_plural_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    page.locator("tbody tr.clickable").nth(1).click()
    page.wait_for_selector(".plural-tabs button[role='tab']")

    tabs = page.locator(".plural-tabs button[role='tab']")
    assert tabs.count() == 4
    panel = page.locator(".editor [role='tabpanel']")
    panel_id = panel.get_attribute("id")
    assert panel_id

    # Verify roving tabindex and ARIA wiring on initial active tab ('one')
    assert tabs.nth(0).get_attribute("tabindex") == "0"
    assert tabs.nth(0).get_attribute("aria-selected") == "true"
    assert tabs.nth(0).get_attribute("aria-controls") == panel_id
    assert panel.get_attribute("aria-labelledby") == tabs.nth(0).get_attribute("id")
    for idx in (1, 2, 3):
        assert tabs.nth(idx).get_attribute("tabindex") == "-1"
        assert tabs.nth(idx).get_attribute("aria-selected") == "false"
        assert tabs.nth(idx).get_attribute("aria-controls") == panel_id

    # Focus active tab and navigate with ArrowRight, End, Home, ArrowLeft
    tabs.nth(0).focus()
    page.keyboard.press("ArrowRight")
    assert page.evaluate("() => document.activeElement?.dataset?.plural") == "few"
    assert tabs.nth(1).get_attribute("tabindex") == "0"
    assert tabs.nth(0).get_attribute("tabindex") == "-1"
    assert panel.get_attribute("aria-labelledby") == tabs.nth(1).get_attribute("id")

    page.keyboard.press("End")
    assert page.evaluate("() => document.activeElement?.dataset?.plural") == "other"
    assert tabs.nth(3).get_attribute("tabindex") == "0"
    assert panel.get_attribute("aria-labelledby") == tabs.nth(3).get_attribute("id")

    page.keyboard.press("ArrowRight")
    assert page.evaluate("() => document.activeElement?.dataset?.plural") == "one"

    page.keyboard.press("ArrowLeft")
    assert page.evaluate("() => document.activeElement?.dataset?.plural") == "other"

    page.keyboard.press("Home")
    assert page.evaluate("() => document.activeElement?.dataset?.plural") == "one"

    # Pressing Tab from the active tab moves directly to the textarea (one Tab stop for tablist)
    page.keyboard.press("Tab")
    assert page.evaluate("() => document.activeElement?.matches('.editor textarea.target')") is True

    # Pointer click on a tab moves focus to the textarea
    tabs.nth(2).click()
    assert tabs.nth(2).get_attribute("aria-selected") == "true"
    assert page.evaluate("() => document.activeElement?.matches('.editor textarea.target')") is True


def test_keyboard_table_rows_and_narrow_drawer_focus_return(live_plural_strings_project, browser_page):
    base_url, slug = live_plural_strings_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    rows = page.locator("tbody tr.clickable")
    assert rows.count() == 3
    for idx in range(3):
        assert rows.nth(idx).get_attribute("tabindex") == "0"
        assert rows.nth(idx).get_attribute("data-unit-id")
        assert rows.nth(idx).get_attribute("aria-selected") == "false"

    # Activate row 1 with Enter
    rows.nth(0).focus()
    page.keyboard.press("Enter")
    page.wait_for_selector(".editor textarea.target")
    assert rows.nth(0).get_attribute("aria-selected") == "true"
    assert "New Game" in page.locator(".editor .text-block").inner_text()

    # Activate row 3 with Space
    rows.nth(2).focus()
    page.keyboard.press(" ")
    page.wait_for_function(
        "() => document.querySelector('.editor .text-block')?.textContent?.includes('Continue Journey')",
        timeout=5000,
    )
    assert rows.nth(2).get_attribute("aria-selected") == "true"
    assert rows.nth(0).get_attribute("aria-selected") == "false"

    # Pressing Space on the row checkbox toggles selection without opening that row
    cb = rows.nth(0).locator("td.col-check input[type='checkbox']")
    cb.focus()
    page.keyboard.press(" ")
    assert cb.is_checked() is True
    assert rows.nth(2).get_attribute("aria-selected") == "true"
    assert "Continue Journey" in page.locator(".editor .text-block").inner_text()

    # Narrow viewport (<= 1200px): Enter opens drawer, Escape restores focus to originating row
    page.set_viewport_size({"width": 1024, "height": 800})
    target_row = rows.nth(1)
    target_uid = target_row.get_attribute("data-unit-id")
    target_row.focus()
    page.keyboard.press("Enter")
    page.wait_for_selector(".editor.drawer-open", timeout=5000)

    page.keyboard.press("Escape")
    page.wait_for_function(
        "() => !document.querySelector('.editor')?.classList.contains('drawer-open')",
        timeout=5000,
    )
    focused_uid = page.evaluate("() => document.activeElement?.getAttribute?.('data-unit-id')")
    assert focused_uid == target_uid


@pytest.fixture()
def live_refresh_project(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    from localie.core import qa as qa_mod
    from localie.core import tm as tm_mod

    entries = [
        ("u001", "SilverLantern guards the DragonGate."),
        ("u002", "Open the eastern gate."),
        ("u003", "Short source text here."),
        ("u004", "Travel to the mountain pass."),
    ]
    pak = make_english_pak(tmp_path / "English.pak", entries)
    p = Project.create("Refresh Lab", "bg3", "French", "fr", source_path=str(pak))
    p.import_source()
    with db.Tx(p.conn):
        # u001: translated (for labels, approve, find & replace, dirty stale banner, glossary)
        p.conn.execute(
            "UPDATE units SET status='translated', target=?, target_f=?, note=? WHERE uid='u001'",
            ("Vieille traduction pour la porte.", "Ancienne forme féminine.", "Note initiale"),
        )
        # u002: untranslated with exact workspace TM match (for pre-translate)
        # u003: translated with a dismissible length warning populated by qa.run(p)
        long_target = " ".join(["très long texte"] * 25)
        p.conn.execute(
            "UPDATE units SET status='translated', target=? WHERE uid='u003'",
            (long_target,),
        )
        # u004: translated (secondary row for non-active bulk updates)
        p.conn.execute(
            "UPDATE units SET status='translated', target=? WHERE uid='u004'",
            ("Voyagez vers le col de montagne.",),
        )
    qa_mod.run(p)
    # Seed workspace TM for u002 so Pre-translate (TM) has a 100% exact match
    tm_mod.import_entries(
        p,
        [{"source": "Open the eastern gate.", "target": "Ouvrez la porte est."}],
        source_slug="seed-project",
        dry_run=False,
    )
    slug = p.slug
    db_path = projects_dir / slug / "localie.db"
    tm_path = tm_mod.tm_db_path(projects_dir=projects_dir)
    p.close()

    port = _free_port()
    config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="error")
    uv_server = uvicorn.Server(config)
    uv_server.install_signal_handlers = lambda: None
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while not uv_server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert uv_server.started, "uvicorn test server failed to start"

    try:
        yield f"http://127.0.0.1:{port}", slug
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)
        db.close_pool(db_path)
        db.close_pool(tm_path)


def test_bulk_actions_refresh_clean_open_editor(live_refresh_project, browser_page):
    base_url, slug = live_refresh_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    # 1. Bulk Labels on clean open editor (u001)
    row1 = page.locator("tbody tr.clickable").nth(0)
    row1.click()
    page.wait_for_selector(".editor textarea.target")
    row1.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Labels')").click()
    page.locator("dialog.modal input[placeholder*='qa-sweep']").fill("qa-sweep")
    page.locator("dialog.modal button.primary:has-text('Add labels')").click()
    page.wait_for_function(
        "() => document.querySelector(\"[data-purpose='editor-labels']\")?.textContent?.includes('qa-sweep')",
        timeout=5000,
    )

    # 2. Bulk Find & Replace on clean open editor (u001)
    row1.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Find & Replace')").click()
    page.locator("dialog.modal input[placeholder*='find']").fill("Vieille")
    page.locator("dialog.modal input[placeholder*='Replacement']").fill("Nouvelle")
    page.locator("dialog.modal button:has-text('Preview')").click()
    page.locator("dialog.modal button.primary:has-text('Apply')").click()
    page.wait_for_function(
        "() => document.querySelector('.editor textarea.target')?.value?.includes('Nouvelle traduction')",
        timeout=5000,
    )

    # 3. Bulk Approve (runBulkAction) on clean open editor (u001)
    row1.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Approve')").click()
    page.wait_for_function(
        "() => document.querySelector('.editor .pill')?.textContent?.trim() === 'reviewed'",
        timeout=5000,
    )

    # 4. Bulk Pre-translate (TM) on clean open editor (u002)
    row2 = page.locator("tbody tr.clickable").nth(1)
    row2.click()
    page.wait_for_function(
        "() => document.querySelector('.editor .text-block')?.textContent?.includes('Open the eastern gate.')",
        timeout=5000,
    )
    row2.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Pre-translate (TM)')").click()
    page.locator("dialog.modal button.primary:has-text('Apply')").click()
    page.wait_for_function(
        "() => document.querySelector('.editor textarea.target')?.value === 'Ouvrez la porte est.'",
        timeout=5000,
    )

    # 5 & 6. Bulk Dismiss Warnings and Bulk Restore Warnings on clean open editor (u003)
    row3 = page.locator("tbody tr.clickable").nth(2)
    row3.click()
    page.wait_for_function(
        "() => document.querySelector('.editor .issues .issue.warning') !== null",
        timeout=5000,
    )
    row3.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Ignore warnings')").click()
    page.locator("dialog.modal button.primary:has-text('Ignore warnings')").click()
    page.wait_for_function(
        "() => document.querySelector(\".editor [data-purpose='ignored-warnings']\") !== null"
        " && document.querySelector('.editor .issues .issue.warning') === null",
        timeout=5000,
    )

    # Filter to ignored=1 to trigger Restore warnings bulk action
    page.goto(f"{base_url}/#/p/{slug}/strings?ignored=1", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")
    ign_row = page.locator("tbody tr.clickable").first
    ign_row.click()
    page.wait_for_selector(".editor [data-purpose='ignored-warnings']", timeout=5000)
    ign_row.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Restore warnings')").click()
    page.wait_for_function(
        "() => document.querySelector('.editor .issues .issue.warning') !== null"
        " && document.querySelector(\".editor [data-purpose='ignored-warnings']\") === null",
        timeout=5000,
    )


def test_dirty_editor_shows_stale_banner_preserves_draft_and_reloads(live_refresh_project, browser_page):
    base_url, slug = live_refresh_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    row1 = page.locator("tbody tr.clickable").nth(0)
    row4 = page.locator("tbody tr.clickable").nth(3)
    row1.click()
    page.wait_for_selector(".editor textarea.target")

    # Make target, feminine variant, and note dirty
    page.locator(".editor textarea.target").fill("Mon brouillon non enregistré!")
    page.locator(".editor details textarea").fill("Ma variante féminine brouillon")
    page.locator(".editor input[placeholder*='Note']").fill("Note brouillon")
    page.wait_for_function(
        "() => !document.querySelector(\"[data-purpose='unsaved-badge']\")?.classList.contains('hidden')",
        timeout=5000,
    )

    # Bulk update on a DIFFERENT row (row4) must NOT show the stale banner
    row4.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Approve')").click()
    page.wait_for_function(
        "() => document.querySelectorAll('tbody tr.clickable')[3]?.textContent?.includes('reviewed')",
        timeout=5000,
    )
    assert page.locator("[data-purpose='stale-editor-banner']").count() == 0
    assert page.locator(".editor textarea.target").input_value() == "Mon brouillon non enregistré!"

    # Bulk Labels on the ACTIVE dirty row (row1) must preserve draft and show stale banner
    row1.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Labels')").click()
    page.locator("dialog.modal input[placeholder*='qa-sweep']").fill("bulk-tag")
    page.locator("dialog.modal button.primary:has-text('Add labels')").click()
    banner = page.locator("[data-purpose='stale-editor-banner']")
    banner.wait_for(state="visible", timeout=5000)
    assert "Updated by a bulk action" in banner.inner_text()
    assert page.locator(".editor textarea.target").input_value() == "Mon brouillon non enregistré!"
    assert page.locator(".editor details textarea").input_value() == "Ma variante féminine brouillon"
    assert page.locator(".editor input[placeholder*='Note']").input_value() == "Note brouillon"
    assert page.locator("[data-purpose='unsaved-badge']").is_visible()

    # Clicking Dismiss hides the banner without altering the unsaved draft
    banner.locator("button:has-text('Dismiss')").click()
    page.wait_for_function(
        "() => document.querySelector(\"[data-purpose='stale-editor-banner']\") === null",
        timeout=5000,
    )
    assert page.locator(".editor textarea.target").input_value() == "Mon brouillon non enregistré!"
    assert page.locator("[data-purpose='unsaved-badge']").is_visible()

    # Another bulk mutation on the active row (Approve) re-shows the stale banner
    row1.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Approve')").click()
    banner.wait_for(state="visible", timeout=5000)

    # Clicking Reload latest loads server state and clears banner + Unsaved changes pill
    banner.locator("button:has-text('Reload latest')").click()
    page.wait_for_function(
        "() => document.querySelector(\"[data-purpose='stale-editor-banner']\") === null"
        " && document.querySelector(\"[data-purpose='unsaved-badge']\")?.classList.contains('hidden')"
        " && document.querySelector('.editor textarea.target')?.value === 'Vieille traduction pour la porte.'"
        " && document.querySelector(\"[data-purpose='editor-labels']\")?.textContent?.includes('bulk-tag')"
        " && document.querySelector('.editor .pill')?.textContent?.trim() === 'reviewed'",
        timeout=5000,
    )


def test_glossary_add_term_updates_chips_in_clean_and_dirty_editor(live_refresh_project, browser_page):
    base_url, slug = live_refresh_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    page.locator("tbody tr.clickable").nth(0).click()
    page.wait_for_selector(".editor textarea.target")

    # 1. Clean editor: add term via + Add term button
    page.locator(".editor button.glossary-add-btn").click()
    page.locator("dialog.modal input[placeholder='Source term…']").fill("SilverLantern")
    page.locator("dialog.modal input[placeholder*='Translation in']").fill("Lanterne d'Argent")
    page.locator("dialog.modal button.primary:has-text('Add (approved)')").click()
    page.wait_for_function(
        "() => document.querySelector(\"[data-purpose='editor-glossary-body']\")?.textContent?.includes('SilverLantern')"
        " && document.querySelector(\"[data-purpose='editor-glossary-body']\")?.textContent?.includes(\"Lanterne d'Argent\")",
        timeout=5000,
    )

    # 2. Dirty editor: type unsaved draft, add second term via Ctrl+Shift+G, verify draft stays intact
    page.locator(".editor textarea.target").fill("Brouillon en cours pour DragonGate")
    page.wait_for_function(
        "() => !document.querySelector(\"[data-purpose='unsaved-badge']\")?.classList.contains('hidden')",
        timeout=5000,
    )
    page.keyboard.press("Control+Shift+KeyG")
    page.locator("dialog.modal input[placeholder='Source term…']").fill("DragonGate")
    page.locator("dialog.modal input[placeholder*='Translation in']").fill("Porte du Dragon")
    page.locator("dialog.modal button.primary:has-text('Add (approved)')").click()
    page.wait_for_function(
        "() => document.querySelector(\"[data-purpose='editor-glossary-body']\")?.textContent?.includes('DragonGate')"
        " && document.querySelector(\"[data-purpose='editor-glossary-body']\")?.textContent?.includes('Porte du Dragon')",
        timeout=5000,
    )
    assert page.locator(".editor textarea.target").input_value() == "Brouillon en cours pour DragonGate"
    assert page.locator("[data-purpose='unsaved-badge']").is_visible()
    assert page.locator("[data-purpose='stale-editor-banner']").count() == 0


def test_mobile_closed_drawer_stays_closed_after_bulk_refresh(live_refresh_project, browser_page):
    base_url, slug = live_refresh_project
    page = browser_page
    page.set_viewport_size({"width": 1024, "height": 768})
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    row1 = page.locator("tbody tr.clickable").nth(0)
    row1.click()
    page.wait_for_selector(".editor.drawer-open textarea.target", timeout=5000)

    # Close drawer so selected stays set while drawer is closed
    page.locator(".editor button.editor-close").click()
    page.wait_for_function(
        "() => !document.querySelector('.editor')?.classList.contains('drawer-open')",
        timeout=5000,
    )

    # Run a bulk action on row1 while drawer is closed
    row1.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Labels')").click()
    page.locator("dialog.modal input[placeholder*='qa-sweep']").fill("mobile-tag")
    page.locator("dialog.modal button.primary:has-text('Add labels')").click()
    page.wait_for_function(
        "() => document.querySelector('tbody tr.clickable')?.textContent?.includes('mobile-tag')",
        timeout=5000,
    )

    # Drawer must remain closed after background refresh
    assert not page.locator(".editor").evaluate("el => el.classList.contains('drawer-open')")

    # Re-opening row1 should already show the refreshed label
    row1.click()
    page.wait_for_selector(".editor.drawer-open", timeout=5000)
    assert "mobile-tag" in page.locator("[data-purpose='editor-labels']").inner_text()


def test_out_of_order_refresh_does_not_overwrite_newer_editor(live_refresh_project, browser_page):
    base_url, slug = live_refresh_project
    page = browser_page
    page.goto(f"{base_url}/#/p/{slug}/strings", wait_until="domcontentloaded")
    page.wait_for_selector("tbody tr.clickable")

    row1 = page.locator("tbody tr.clickable").nth(0)
    row2 = page.locator("tbody tr.clickable").nth(1)
    row1.click()
    page.wait_for_selector(".editor textarea.target")

    # Intercept the next GET /units/{id} for row1 to delay it while we switch to row2
    unit1_id = page.evaluate("() => new URLSearchParams(location.hash.split('?')[1]).get('id')")
    assert unit1_id
    delayed = {"count": 0}

    def handle_unit1(route):
        if route.request.method == "GET" and delayed["count"] == 0:
            delayed["count"] += 1
            time.sleep(0.4)
        route.continue_()

    page.route(f"**/api/p/{slug}/units/{unit1_id}", handle_unit1)

    row1.locator("input[type='checkbox']").check()
    page.locator(".bulk-actions button:has-text('Approve')").click()
    # Immediately switch to row2 before the delayed refresh of row1 resolves
    row2.click()
    page.wait_for_function(
        "() => document.querySelector('.editor .text-block')?.textContent?.includes('Open the eastern gate.')",
        timeout=5000,
    )
    # Wait past the delayed response and confirm row2 is still displayed
    time.sleep(0.6)
    assert "Open the eastern gate." in page.locator(".editor .text-block").inner_text()
    page.unroute(f"**/api/p/{slug}/units/{unit1_id}", handle_unit1)

