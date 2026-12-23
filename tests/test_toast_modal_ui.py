"""Browser E2E tests for Popover API toast promotion and hardened modal() API."""
from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

sync_api = pytest.importorskip("playwright.sync_api")

from localie import paths
from localie.core import project as project_mod
from localie.server import app as server
from localie.server import runner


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


@pytest.fixture()
def browser_page():
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Chromium browser unavailable: {exc}")
        context = browser.new_context(viewport={"width": 1280, "height": 840})
        page = context.new_page()
        try:
            yield page
        finally:
            context.close()
            browser.close()


from tests.fixtures import make_english_pak


def _create_sample_project(projects_dir: Path) -> project_mod.Project:
    pak = make_english_pak(
        projects_dir.parent / "English.pak",
        [("u01", "Hello hero!"), ("u02", "Goodbye!")],
    )
    proj = project_mod.Project.create(
        name="Odyssey RPG",
        game="bg3",
        source_path=str(pak),
        target_code="el",
        target_lang="Greek",
    )
    proj.import_source()
    return proj


def _mock_doctor_with_auth_error(monkeypatch):
    def fake_doctor(check_auth=False):
        return {
            "required_ok": True,
            "missing_required": 0,
            "missing_optional": 2,
            "runtime": [{"name": "Python 3.12", "ok": True, "detail": "Python 3.12"}],
            "storage": [{"name": "projects_dir", "ok": True, "detail": "Writable"}],
            "agents": [
                {
                    "name": "claude",
                    "ok": True,
                    "auth_status": "auth_error",
                    "login_command": "claude login",
                    "detail": "Not logged in",
                },
                {
                    "name": "gemini",
                    "ok": True,
                    "auth_status": "ready",
                    "detail": "Ready",
                },
            ],
            "extractors": [
                {"name": "unity", "ok": True, "detail": "Installed"},
                {"name": "unreal", "ok": False, "detail": "Not installed"},
            ],
        }

    monkeypatch.setattr(server, "_build_doctor", fake_doctor, raising=False)
    monkeypatch.setattr(runner, "engine_command", lambda eng: ["/usr/local/bin/claude"] if eng == "claude" else None)


def test_environment_modal_toast_top_layer_dismiss_escape_and_verify_navigation(live_server, browser_page, monkeypatch):
    base_url, projects_dir, _ = live_server
    proj = _create_sample_project(projects_dir)
    _mock_doctor_with_auth_error(monkeypatch)

    page = browser_page
    page.goto(f"{base_url}/#/")
    page.wait_for_selector(".env-pill")

    # Open Environment modal
    page.locator(".env-pill").click()
    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    assert dlg.locator("header h2").inner_text().strip() == "Environment"

    # Trigger Re-check inside open modal -> toast must be promoted to Top Layer above backdrop
    dlg.get_by_role("button", name="Re-check").click()
    toast_el = page.locator("#toasts .toast").first
    toast_el.wait_for(state="visible")

    is_popover_open = page.evaluate("() => document.querySelector('#toasts').matches(':popover-open')")
    assert is_popover_open is True

    # Verify toast and its close button are hit-testable above the modal backdrop
    hit_ok = page.evaluate("""() => {
      const btn = document.querySelector('#toasts .toast-close');
      const r = btn.getBoundingClientRect();
      const topEl = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return Boolean(topEl && (topEl === btn || btn.contains(topEl)));
    }""")
    assert hit_ok is True

    # Click dismiss button -> toast is removed immediately
    toast_el.locator(".toast-close").click()
    assert page.locator("#toasts .toast").count() == 0
    is_popover_open_after = page.evaluate("() => document.querySelector('#toasts').matches(':popover-open')")
    assert is_popover_open_after is False

    # Trigger another toast, then press Escape -> closes modal only, keeps manual popover toast open
    dlg.get_by_role("button", name="Re-check").click()
    page.locator("#toasts .toast").first.wait_for(state="visible")
    page.keyboard.press("Escape")
    assert page.locator("dialog.modal[open]").count() == 0
    assert page.locator("#toasts .toast").count() == 1
    page.locator("#toasts .toast-close").first.click()

    # Re-open Environment modal -> Verify in Settings closes dialog and navigates to project Settings
    page.locator(".env-pill").click()
    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    verify_link = dlg.locator("a.verify-link", has_text="Verify in Settings")
    verify_link.wait_for(state="visible")
    verify_link.click()

    page.wait_for_function(f"() => location.hash.startsWith('#/p/{proj.slug}/settings')")
    assert page.locator("dialog.modal[open]").count() == 0


def test_toast_hover_and_focus_pause_resume_and_error_role(live_server, browser_page, monkeypatch):
    base_url, _, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    page = browser_page
    page.goto(f"{base_url}/#/")
    page.wait_for_selector("#main")

    # Error toast exposes role="alert", status toast exposes role="status"
    page.evaluate("""async () => {
      const { toast } = await import('/static/js/core.js');
      toast('Error happened', 'error', { duration: 10000 });
      toast('Saved', 'ok', { duration: 10000 });
    }""")
    assert page.locator('#toasts .toast.error[role="alert"]').count() == 1
    assert page.locator('#toasts .toast.ok[role="status"]').count() == 1
    # Clear both
    while page.locator("#toasts .toast-close").count():
        page.locator("#toasts .toast-close").first.click()

    # Hover pauses timer, mouseleave resumes dismissal
    page.evaluate("""async () => {
      const { toast } = await import('/static/js/core.js');
      toast('Hover me', 'ok', { duration: 350 });
    }""")
    t = page.locator("#toasts .toast").first
    t.wait_for(state="visible")
    t.hover()
    page.wait_for_timeout(550)
    assert page.locator("#toasts .toast").count() == 1
    page.mouse.move(10, 10)
    page.locator("#toasts .toast").wait_for(state="detached", timeout=2000)

    # Focus-within pauses timer, blur resumes dismissal
    page.evaluate("""async () => {
      const { toast } = await import('/static/js/core.js');
      toast('Focus me', 'ok', { duration: 350 });
    }""")
    t = page.locator("#toasts .toast").first
    t.wait_for(state="visible")
    t.locator(".toast-close").focus()
    page.wait_for_timeout(550)
    assert page.locator("#toasts .toast").count() == 1
    page.evaluate("() => document.activeElement?.blur()")
    page.locator("#toasts .toast").wait_for(state="detached", timeout=2000)


def test_toast_narrow_viewport_bounds(live_server, browser_page, monkeypatch):
    base_url, _, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    page = browser_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{base_url}/#/")
    page.wait_for_selector("#main")

    page.evaluate("""async () => {
      const { toast } = await import('/static/js/core.js');
      toast(
        'Failed to import TMX from /very/long/unbroken/path/to/localization_archive_2026_final_export.tmx: unexpected XML token at line 42.',
        'error',
        { duration: 15000 }
      );
    }""")
    t = page.locator("#toasts .toast.error").first
    t.wait_for(state="visible")

    bounds = page.evaluate("""() => {
      const el = document.querySelector('#toasts .toast.error');
      const r = el.getBoundingClientRect();
      return {
        left: r.left,
        right: r.right,
        width: r.width,
        viewportWidth: window.innerWidth,
        scrollWidth: document.documentElement.scrollWidth,
      };
    }""")
    assert bounds["left"] >= 8
    assert bounds["right"] <= bounds["viewportWidth"] - 8
    assert bounds["scrollWidth"] <= bounds["viewportWidth"]


def test_ignore_warnings_modal_narrow_and_modal_api_hardening(live_server, browser_page, monkeypatch):
    base_url, projects_dir, _ = live_server
    proj = _create_sample_project(projects_dir)
    import json
    from localie.core import db as db_mod
    with db_mod.Tx(proj.conn):
        proj.conn.execute(
            "UPDATE units SET status='translated', target=?, flags=? WHERE uid='u01'",
            (
                "Γεια σου ήρωα!",
                json.dumps([{"code": "length", "level": "warning", "message": "Translation is longer than source"}]),
            ),
        )
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    page = browser_page
    page.goto(f"{base_url}/#/p/{proj.slug}/strings")
    page.wait_for_selector("tbody tr input[type='checkbox']")

    # Select first string row to reveal bulk action bar and click "Ignore warnings"
    page.locator("tbody tr input[type='checkbox']").first.check()
    ignore_btn = page.get_by_role("button", name="Ignore warnings")
    ignore_btn.wait_for(state="visible")
    ignore_btn.click()

    dlg = page.locator("dialog.modal.narrow[open]")
    dlg.wait_for(state="visible")
    header_text = dlg.locator("header").inner_text()
    assert "Ignore warnings" in header_text
    assert "[object Object]" not in header_text
    box = dlg.bounding_box()
    assert box is not None
    assert box["width"] <= 482  # 480px narrow modal (with border tolerance)
    dlg.get_by_role("button", name="Cancel").click()
    assert page.locator("dialog.modal[open]").count() == 0

    # Also verify modal() guards plain options objects passed as actions, re-promotes active toasts,
    # and supports both close() and close.close().
    result = page.evaluate("""async () => {
      const { modal, toast, h } = await import('/static/js/core.js');
      toast('Active before modal', 'ok', { duration: 15000 });
      const handle = modal('Guarded Modal', h('div', {}, 'Body'), { narrow: true });
      const dlg = document.querySelector('dialog.modal[open]');
      const isNarrow = dlg.classList.contains('narrow');
      const headerText = dlg.querySelector('header').textContent;
      const toastStillOpen = document.querySelector('#toasts').matches(':popover-open');
      const closeBtn = document.querySelector('#toasts .toast-close');
      const r = closeBtn.getBoundingClientRect();
      const topEl = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      const toastAboveModal = Boolean(topEl && (topEl === closeBtn || closeBtn.contains(topEl)));
      const hasCloseProp = typeof handle === 'function' && handle.close === handle;
      handle.close();
      const closedAfter = !document.querySelector('dialog.modal[open]');
      return { isNarrow, headerText, toastStillOpen, toastAboveModal, hasCloseProp, closedAfter };
    }""")
    assert result["isNarrow"] is True
    assert "[object Object]" not in result["headerText"]
    assert result["toastStillOpen"] is True
    assert result["toastAboveModal"] is True
    assert result["hasCloseProp"] is True
    assert result["closedAfter"] is True
