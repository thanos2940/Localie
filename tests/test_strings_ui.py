"""Browser E2E tests for Strings queue navigation, lock banner, offset pagination, empty state, and search."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

sync_api = pytest.importorskip("playwright.sync_api")

from localie import paths
from localie.core import db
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

