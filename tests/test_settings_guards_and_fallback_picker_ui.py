"""Tests for guarded rescan modal, guarded sibling language switcher, and structured API fallback picker."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

sync_api = pytest.importorskip("playwright.sync_api")

from localie import paths
from localie.core import db as db_mod
from localie.core import project as project_mod
from localie.engines import api as api_engine
from localie.server import app as server
from localie.server import runner

_ENV_VARS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_BASE_URL",
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def live_server(tmp_path: Path, monkeypatch):
    cfg_file = tmp_path / "localie.json"
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    monkeypatch.setattr(paths, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(paths, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(project_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)
    for var in _ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    with server._PROVIDER_CACHE_LOCK:
        server._PROVIDER_TEST_CACHE.clear()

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
        yield f"http://127.0.0.1:{port}", projects_dir, cfg_file
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)
        db_mod.close_all_pools()


@pytest.fixture()
def browser_page():
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium browser unavailable: {exc}")
        context = browser.new_context(viewport={"width": 1280, "height": 860})
        page = context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        try:
            yield page
            assert not page_errors, f"Unexpected page errors: {page_errors}"
        finally:
            context.close()
            browser.close()


def _create_project(projects_dir: Path, name: str, target_code: str, target_lang: str, game_group: str = ""):
    src_file = projects_dir.parent / f"en_{target_code}.json"
    src_file.write_text('{"greeting": "Hello", "farewell": "Goodbye", "title": "Chronicles of Elara"}', encoding="utf-8")
    proj = project_mod.Project.create(
        name=name,
        game="generic",
        source_path=str(src_file),
        target_code=target_code,
        target_lang=target_lang,
    )
    if game_group:
        proj.config["game_group"] = game_group
        proj.save_config()
    return proj


def test_meta_and_providers_expose_bundled_priced_models():
    expected = api_engine.priced_models()
    assert set(expected.keys()) == set(api_engine.PROVIDERS)
    assert "gemini-2.5-flash" in expected["gemini"]
    assert "claude-sonnet-4-5" in expected["anthropic"]
    assert "gpt-4o-mini" in expected["openai"]

    meta_payload = server.meta()
    assert meta_payload["models"]["api"] == expected

    providers_payload = server.get_providers()
    by_id = {row["id"]: row for row in providers_payload["api"]}
    for pid in api_engine.PROVIDERS:
        assert by_id[pid]["models"] == expected[pid]


def test_open_rescan_modal_requires_typed_confirmation_and_clears_dirty_guard(live_server, browser_page, monkeypatch):
    base_url, projects_dir, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    proj = _create_project(projects_dir, "Chronicles of Elara", "el", "Greek")

    page = browser_page
    page.goto(f"{base_url}/#/p/{proj.slug}/settings?tab=batches", wait_until="domcontentloaded")
    page.wait_for_selector("#settings-tab-danger")

    # Make Settings dirty before opening Danger Zone -> Re-scan & start anew
    batch_input = page.locator('#settings-panel-batches input[type="number"]').first
    batch_input.fill("350")
    page.wait_for_selector('[data-purpose="settings-unsaved"]:not(.hidden)')

    # Open Danger Zone and launch Re-scan modal
    page.locator("#settings-tab-danger").click()
    page.locator('button:has-text("Re-scan & start anew")').click()
    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")

    # Default (unchecked): non-destructive button enabled, danger box hidden
    go_btn = dlg.locator("footer button").nth(1)
    assert go_btn.inner_text().strip() == "Continue to folder scanner"
    assert not go_btn.is_disabled()
    assert not dlg.locator(".danger-box").is_visible()

    # Checking delete reveals danger box + typed confirmation input and disables destructive button
    del_checkbox = dlg.locator('label:has-text("Delete this current project first") input[type="checkbox"]')
    del_checkbox.check()
    assert dlg.locator(".danger-box").is_visible()
    confirm_input = dlg.locator('input[type="text"]')
    assert confirm_input.is_visible()
    assert go_btn.inner_text().strip() == "Delete project & re-scan"
    assert go_btn.is_disabled()

    # Partial / wrong text keeps button disabled
    confirm_input.fill("wrong-slug")
    assert go_btn.is_disabled()

    # Exact project slug enables destructive button
    confirm_input.fill(proj.slug)
    assert not go_btn.is_disabled()

    # Unchecking resets button back to enabled non-destructive state and hides danger box
    del_checkbox.uncheck()
    assert not dlg.locator(".danger-box").is_visible()
    assert go_btn.inner_text().strip() == "Continue to folder scanner"
    assert not go_btn.is_disabled()

    # Re-check and confirm with project name (also accepted) -> deletes project and navigates without stale discard dialog
    del_checkbox.check()
    assert go_btn.is_disabled()
    confirm_input.fill("Chronicles of Elara")
    assert not go_btn.is_disabled()
    go_btn.click()

    # Navigates directly to home scanner (#/?...) with no discard-changes dialog
    page.wait_for_function("() => location.hash.startsWith('#/?')", timeout=5000)
    assert page.locator("dialog.modal[open]").count() == 0
    assert project_mod.Project.all() == []


def test_sibling_lang_select_guards_unsaved_changes_and_resets_on_cancel(live_server, browser_page, monkeypatch):
    base_url, projects_dir, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    proj_el = _create_project(projects_dir, "Chronicles (Greek)", "el", "Greek", game_group="chronicles")
    proj_de = _create_project(projects_dir, "Chronicles (German)", "de", "German", game_group="chronicles")

    page = browser_page
    page.goto(f"{base_url}/#/p/{proj_el.slug}/settings?tab=batches", wait_until="domcontentloaded")
    lang_sel = page.locator("#sibling-lang-select")
    lang_sel.wait_for(state="visible")
    assert lang_sel.input_value() == proj_el.slug

    # Make Settings dirty
    batch_input = page.locator('#settings-panel-batches input[type="number"]').first
    batch_input.fill("350")
    page.wait_for_selector('[data-purpose="settings-unsaved"]:not(.hidden)')

    # Attempt to switch to German -> discard prompt appears
    lang_sel.select_option(proj_de.slug)
    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    assert "unsaved" in dlg.inner_text().lower()

    # Cancel ("Stay on page") keeps Greek active and resets dropdown to Greek
    dlg.locator('button:has-text("Stay on page")').click()
    dlg.wait_for(state="detached")
    assert lang_sel.input_value() == proj_el.slug
    assert page.evaluate("() => location.hash").startswith(f"#/p/{proj_el.slug}/settings")

    # Attempt again and confirm ("Discard changes") -> switches to German settings
    lang_sel.select_option(proj_de.slug)
    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    dlg.locator('button:has-text("Discard changes")').click()
    page.wait_for_function(
        f"() => location.hash === '#/p/{proj_de.slug}/settings'",
        timeout=5000,
    )
    assert page.locator("#sibling-lang-select").input_value() == proj_de.slug


def test_structured_api_fallback_picker_workflow_and_backwards_compat(live_server, browser_page, monkeypatch):
    base_url, projects_dir, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    # Only Gemini configured; Anthropic & OpenAI unconfigured
    paths.save_config(keys={"gemini_api_key": "AIzaConfiguredKey9999"})

    proj = _create_project(projects_dir, "Chronicles of Elara", "el", "Greek")
    # Pre-seed an existing custom/unlisted fallback to verify backwards compatibility
    proj.update_settings({"api_fallbacks": "api:openai:my-custom-local-llm"})

    page = browser_page
    page.goto(f"{base_url}/#/p/{proj.slug}/settings?tab=models", wait_until="domcontentloaded")
    page.wait_for_selector('[data-purpose="api-fallback-picker"]')

    # Wait for /api/providers status to populate provider options
    page.wait_for_function(
        "() => document.querySelector('select[data-purpose=\"api-fallback-provider\"] option')?.textContent?.includes('Configured')",
        timeout=5000,
    )

    # Pre-existing custom entry is preserved and shows unconfigured-key warning with Set key link
    rows = page.locator(".api-fallback-row")
    assert rows.count() == 1
    assert rows.nth(0).get_attribute("data-fallback") == "api:openai:my-custom-local-llm"
    assert rows.nth(0).locator(".api-key-warn").is_visible()
    assert rows.nth(0).locator('.api-key-warn a[href="#/providers"]').is_visible()

    # Settings starts clean (not dirty)
    assert page.locator('[data-purpose="settings-unsaved"]').is_hidden()

    # Selecting unconfigured provider (Anthropic) shows inline warning with link to Providers & Keys
    prov_sel = page.locator('select[data-purpose="api-fallback-provider"]')
    model_sel = page.locator('select[data-purpose="api-fallback-model"]')
    add_btn = page.locator('button[data-purpose="api-fallback-add"]')

    prov_sel.select_option("anthropic")
    warn_banner = page.locator('[data-purpose="api-fallback-provider-warning"] .issue.warning')
    assert warn_banner.is_visible()
    assert warn_banner.locator('a[href="#/providers"]').inner_text().strip() == "Providers & Keys"

    # Add an Anthropic priced model -> marks dirty and updates cost estimate
    model_sel.select_option("claude-sonnet-4-5")
    add_btn.click()
    assert rows.count() == 2
    assert page.locator('[data-purpose="settings-unsaved"]').is_visible()
    page.wait_for_selector('td.mono:has-text("api:anthropic:claude-sonnet-4-5")')

    # Switch to configured Gemini provider -> inline warning disappears
    prov_sel.select_option("gemini")
    assert page.locator('[data-purpose="api-fallback-provider-warning"] .issue.warning').count() == 0

    # Add a custom Gemini model
    model_sel.select_option("__custom__")
    custom_in = page.locator('input[data-purpose="api-fallback-custom-model"]')
    assert custom_in.is_visible()
    custom_in.fill("gemini-experimental-custom")
    add_btn.click()
    assert rows.count() == 3

    # Reorder: move claude-sonnet-4-5 (row 1) up to first position
    rows.nth(1).locator('button[title="Move up"]').click()
    assert rows.nth(0).get_attribute("data-fallback") == "api:anthropic:claude-sonnet-4-5"
    assert rows.nth(1).get_attribute("data-fallback") == "api:openai:my-custom-local-llm"

    # Remove the old openai custom entry (now row 1)
    rows.nth(1).locator('button[title="Remove"]').click()
    assert rows.count() == 2

    # Save and verify serialized api:<provider>:<model> value persisted
    page.locator('.page-head button.primary:has-text("Save")').click()
    page.wait_for_selector(".toast.ok")
    assert page.locator('[data-purpose="settings-unsaved"]').is_hidden()

    reloaded = project_mod.Project.find(proj.slug)
    assert reloaded.settings["api_fallbacks"] == "api:anthropic:claude-sonnet-4-5, api:gemini:gemini-experimental-custom"
