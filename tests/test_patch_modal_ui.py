"""Browser E2E tests for in-modal patch job progress, removal-only confirmation, and group sync preview."""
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
from localie.core import db, gamefolder, project as project_mod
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
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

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
        yield f"http://127.0.0.1:{port}", tmp_path, projects_dir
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


def _seed_generic_game(tmp_path: Path, *, title: str = "Chronicles of Elara", strings: dict[str, str] | None = None):
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    initial = strings or {
        "DLG_001": "Keep your voice down in the tavern.",
        "ITEM_001": "Restores {0} Health.",
        "UI_OK": "Confirm",
        "OLD_001": "Obsolete tutorial line.",
        "OLD_002": "Another obsolete line.",
    }
    loc_file = game_dir / "strings.json"
    loc_file.write_text(json.dumps(initial, indent=2), encoding="utf-8")
    res = gamefolder.create_project(
        name=f"{title} — Greek",
        target_lang="Greek",
        target_code="el",
        game_dir=str(game_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": len(initial),
        }],
        title=title,
        engine={"id": "unknown", "name": "Unknown"},
    )
    return res["slug"], game_dir, loc_file


def test_single_project_patch_modal_in_modal_progress_busy_lock_and_stop(live_server, browser_page):
    base_url, tmp_path, _ = live_server
    slug, _game_dir, loc_file = _seed_generic_game(tmp_path)

    with server.opened(slug) as p:
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target='Χαμήλωσε τη φωνή σου.', status='reviewed', origin='human' WHERE uid LIKE '%:DLG_001'"
            )

    # Patch modifies DLG_001 so Patch diff preview modal opens
    loc_file.write_text(json.dumps({
        "DLG_001": "Keep your voice down in the shadowed tavern.",
        "ITEM_001": "Restores {0} Health.",
        "UI_OK": "Confirm",
        "OLD_001": "Obsolete tutorial line.",
        "OLD_002": "Another obsolete line.",
    }, indent=2), encoding="utf-8")

    page = browser_page
    held_apply_job_id = "fake-apply-job"
    state = {"cancelled": False}

    def handle_rescan(route):
        body = route.request.post_data_json or {}
        if body.get("dry_run") is False:
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"job": held_apply_job_id}),
            )
            return
        route.continue_()

    def handle_job(route):
        if route.request.url.endswith(f"/api/jobs/{held_apply_job_id}"):
            if state["cancelled"]:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "id": held_apply_job_id,
                        "label": "rescan",
                        "status": "cancelled",
                        "can_cancel": True,
                        "messages": ["Stopped."],
                        "result": None,
                        "error": None,
                    }),
                )
            else:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "id": held_apply_job_id,
                        "label": "rescan",
                        "status": "running",
                        "can_cancel": True,
                        "messages": ["Syncing 5 strings…"],
                        "result": None,
                        "error": None,
                    }),
                )
            return
        if route.request.url.endswith(f"/api/jobs/{held_apply_job_id}/cancel"):
            state["cancelled"] = True
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))
            return
        route.continue_()

    page.route(f"**/api/p/{slug}/game/rescan", handle_rescan)
    page.route("**/api/jobs/**", handle_job)

    page.goto(f"{base_url}/#/p/{slug}/build", wait_until="domcontentloaded")
    reread_btn = page.get_by_role("button", name="Re-read the game (after a patch)")
    reread_btn.wait_for(state="visible")
    reread_btn.click()

    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    assert dlg.locator("header h2").inner_text().strip() == "Patch diff preview"

    apply_btn = dlg.locator("#btn-apply-patch")
    apply_btn.click()

    # Verify in-modal progress, Stop button, Applying... label, and busy lock
    assert apply_btn.inner_text().strip() == "Applying..."
    assert apply_btn.is_disabled()
    status_wrap = dlg.locator('[data-purpose="modal-job-status"]')
    status_wrap.wait_for(state="visible")
    stop_btn = status_wrap.get_by_role("button", name="Stop")
    stop_btn.wait_for(state="visible")
    assert "Syncing 5 strings" in status_wrap.inner_text()

    # Header close button is disabled and Escape does not close modal while busy
    assert dlg.locator('header button[aria-label="Close modal"]').is_disabled()
    page.keyboard.press("Escape")
    assert page.locator("dialog.modal[open]").count() == 1

    # Clicking Stop cancels the job, re-enables controls, and keeps modal open
    stop_btn.click()
    page.wait_for_function("() => !document.querySelector('#btn-apply-patch')?.disabled")
    assert page.locator("dialog.modal[open]").count() == 1
    assert "Apply patch update" in apply_btn.inner_text()
    assert not dlg.locator('header button[aria-label="Close modal"]').is_disabled()

    # Now Escape closes the unlocked modal cleanly
    page.keyboard.press("Escape")
    assert page.locator("dialog.modal[open]").count() == 0


def test_removal_only_patch_requires_confirmation_before_applying(live_server, browser_page):
    base_url, tmp_path, _ = live_server
    slug, _game_dir, loc_file = _seed_generic_game(tmp_path)

    # Removal-only patch: 0 changed, 1 added, 2 removed
    loc_file.write_text(json.dumps({
        "DLG_001": "Keep your voice down in the tavern.",
        "ITEM_001": "Restores {0} Health.",
        "UI_OK": "Confirm",
        "NEW_001": "A brand new quest.",
    }, indent=2), encoding="utf-8")

    page = browser_page
    recorded_payloads = []

    def track_rescan(route):
        recorded_payloads.append(route.request.post_data_json or {})
        route.continue_()

    page.route(f"**/api/p/{slug}/game/rescan", track_rescan)

    page.goto(f"{base_url}/#/p/{slug}/build", wait_until="domcontentloaded")
    reread_btn = page.get_by_role("button", name="Re-read the game (after a patch)")
    reread_btn.wait_for(state="visible")
    reread_btn.click()

    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    assert dlg.locator("header h2").inner_text().strip() == "Confirm patch update"
    body_text = dlg.locator(".body").inner_text()
    assert "1 new string" in body_text
    assert "2 removed strings" in body_text
    assert "obsolete" in body_text.lower()

    # No dry_run: false request was made before confirmation
    assert len(recorded_payloads) == 1
    assert recorded_payloads[0].get("dry_run") is True

    # Cancelling makes zero mutations
    dlg.locator("#btn-cancel-patch").click()
    assert page.locator("dialog.modal[open]").count() == 0
    assert len(recorded_payloads) == 1
    with server.opened(slug) as p:
        obsolete_count = p.conn.execute("SELECT count(*) FROM units WHERE status='obsolete'").fetchone()[0]
        assert obsolete_count == 0

    # Re-open and confirm -> applies update
    reread_btn.click()
    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    dlg.locator("#btn-apply-patch").click()
    page.wait_for_function("() => document.querySelectorAll('dialog.modal[open]').length === 0")

    assert any(p.get("dry_run") is False for p in recorded_payloads)
    with server.opened(slug) as p:
        obsolete_count = p.conn.execute("SELECT count(*) FROM units WHERE status='obsolete'").fetchone()[0]
        assert obsolete_count == 2


def test_group_sync_preview_modal_on_home_and_build_with_no_change_fast_path(live_server, browser_page):
    base_url, tmp_path, _ = live_server
    slug, _game_dir, loc_file = _seed_generic_game(tmp_path, title="Chronicles of Elara")

    # Add German sibling language
    with server.opened(slug) as p:
        project_mod.clone_project_language(p, "German", "de")
        with db.Tx(p.conn):
            p.conn.execute(
                "UPDATE units SET target='Χαμήλωσε τη φωνή σου.', status='reviewed', origin='human' WHERE uid LIKE '%:DLG_001'"
            )
            p.conn.execute(
                "UPDATE units SET target='Επαναφέρει {0} Υγεία.', status='reviewed', origin='human' WHERE uid LIKE '%:ITEM_001'"
            )

    page = browser_page
    page.goto(f"{base_url}/#/", wait_until="domcontentloaded")
    sync_btn = page.get_by_role("button", name="Sync patch")
    sync_btn.wait_for(state="visible")

    # 1. No-change fast path: toast appears, no modal opens
    sync_btn.click()
    toast_el = page.locator("#toasts .toast").first
    toast_el.wait_for(state="visible")
    assert "not changed" in toast_el.inner_text().lower()
    assert page.locator("dialog.modal[open]").count() == 0
    toast_el.locator(".toast-close").click()

    # 2. Apply a patch with 1 new, 2 changed (1 placeholder mismatch in Greek), 1 removed
    loc_file.write_text(json.dumps({
        "DLG_001": "Keep your voice down in the shadowed tavern.",
        "ITEM_001": "Restores {0} Health over {1} seconds.",
        "UI_OK": "Confirm",
        "OLD_001": "Obsolete tutorial line.",
        "NEW_001": "A new chapter begins.",
    }, indent=2), encoding="utf-8")

    sync_btn.click()
    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    assert dlg.locator("header h2").inner_text().strip() == "Group patch sync preview — Chronicles of Elara"

    pills_text = dlg.locator('[data-purpose="summary-pills"]').inner_text()
    assert "1 file changed" in pills_text
    assert "1 new string" in pills_text
    assert "2 changed strings" in pills_text
    assert "1 removed string" in pills_text
    assert "1 placeholder mismatch" in pills_text

    table_text = dlg.locator('[data-purpose="language-sync-table"]').inner_text()
    assert "Greek (el)" in table_text
    assert "German (de)" in table_text
    assert "1 mismatch" in table_text

    assert dlg.locator("#cb-group-keep-safe").is_checked()
    assert not dlg.locator("#cb-group-keep-approvals").is_checked()

    # Apply sync from Home modal
    dlg.locator("#btn-apply-group-sync").click()
    page.wait_for_function("() => document.querySelectorAll('dialog.modal[open]').length === 0")
    toast_el = page.locator("#toasts .toast").first
    toast_el.wait_for(state="visible")
    assert "synced across 2 languages" in toast_el.inner_text().lower()

    # Verify Greek safe translation kept (as translated) and mismatch demoted to new
    with server.opened(slug) as p:
        by_key = {r["uid"].split(":", 1)[1]: r for r in p.conn.execute("SELECT uid, status FROM units")}
        assert by_key["DLG_001"]["status"] == "translated"
        assert by_key["ITEM_001"]["status"] == "new"
        assert by_key["OLD_002"]["status"] == "obsolete"

    # 3. Verify Build page Sync patch button also opens the preview modal
    loc_file.write_text(json.dumps({
        "DLG_001": "Keep your voice down in the shadowed tavern!",
        "ITEM_001": "Restores {0} Health over {1} seconds.",
        "UI_OK": "Confirm",
        "OLD_001": "Obsolete tutorial line.",
        "NEW_001": "A new chapter begins.",
    }, indent=2), encoding="utf-8")

    page.goto(f"{base_url}/#/p/{slug}/build", wait_until="domcontentloaded")
    build_sync_btn = page.get_by_role("button", name="Sync patch (all 2 languages)")
    build_sync_btn.wait_for(state="visible")
    build_sync_btn.click()

    dlg = page.locator("dialog.modal[open]")
    dlg.wait_for(state="visible")
    assert "Group patch sync preview" in dlg.locator("header h2").inner_text()
    dlg.locator("#btn-cancel-group-sync").click()
    assert page.locator("dialog.modal[open]").count() == 0
