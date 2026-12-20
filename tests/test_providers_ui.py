"""Browser E2E tests for the dedicated global #/providers route and in-place row updates."""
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


def test_zero_project_access_and_readiness_link(live_server, browser_page, monkeypatch):
    base_url, _, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)

    page = browser_page
    page.goto(f"{base_url}/#/")
    page.wait_for_selector('[data-testid="readiness-checklist"]')

    # Sidebar renders persistent Projects and Providers & Keys links with zero projects
    providers_nav = page.locator('#nav a[href="#/providers"]')
    assert providers_nav.is_visible()
    assert providers_nav.inner_text().strip() == "Providers & Keys"

    # Home Readiness checklist contains Configure API keys shortcut link
    shortcut = page.locator('[data-testid="configure-api-keys-link"]')
    assert shortcut.is_visible()
    assert shortcut.inner_text().strip() == "Configure API keys"
    assert shortcut.get_attribute("href") == "#/providers"

    # Navigating via shortcut opens #/providers with both sections
    shortcut.click()
    page.wait_for_selector('[data-testid="provider-credentials-card"]')
    page.wait_for_selector('[data-testid="cli-agents-card"]')
    assert page.locator("h1").inner_text().strip() == "Providers & Keys"
    assert page.locator('[data-provider="gemini"]').is_visible()
    assert page.locator('[data-provider="anthropic"]').is_visible()
    assert page.locator('[data-provider="openai"]').is_visible()
    assert page.locator('#nav a[href="#/providers"].active').is_visible()


def test_drafts_and_focus_preserved_during_silent_cli_probes_and_url_toggle(live_server, browser_page, monkeypatch):
    base_url, _, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: {
        "claude": ["/usr/local/bin/claude"],
        "gemini": ["/usr/local/bin/gemini"],
        "antigravity": None,
    }.get(eng))

    probe_release = threading.Event()
    probe_started = threading.Event()

    def slow_probe(prov: str, timeout: float = 8.0) -> dict:
        probe_started.set()
        probe_release.wait(timeout=5.0)
        return {
            "id": prov,
            "name": "Claude Code" if prov == "claude" else "Gemini CLI",
            "installed": True,
            "path": f"/usr/local/bin/{prov}",
            "status": "ok",
            "ok": True,
            "message": "Ready",
        }

    monkeypatch.setattr(runner, "probe_cli_auth", slow_probe)

    page = browser_page
    page.goto(f"{base_url}/#/providers")
    page.wait_for_selector('[data-provider="anthropic"] input[type="password"]')
    assert probe_started.wait(timeout=3.0), "expected silent CLI probe to start"

    # Verify CLI row shows Checking... while probe is in flight
    claude_status = page.locator('[data-cli="claude"] .provider-status')
    assert "Checking" in claude_status.inner_text()

    # Type unsaved draft into Anthropic key input and keep focus there
    ant_key = page.locator('[data-provider="anthropic"] input[type="password"]')
    ant_key.click()
    ant_key.fill("sk-ant-draft-preserved-12345")

    # Also type unsaved draft into OpenAI URL input, then refocus Anthropic key input
    openai_url = page.locator('[data-provider="openai"] input[type="url"]')
    openai_url.fill("https://draft-openai.example.com/v1")
    ant_key.click()

    assert page.locator('[data-provider="anthropic"] [data-unsaved="true"]').is_visible()
    assert page.locator('[data-provider="openai"] [data-unsaved="true"]').is_visible()

    # Release slow CLI probes so both finish while user is focused in Anthropic key input
    probe_release.set()
    page.wait_for_function(
        "() => document.querySelector('[data-cli=\"claude\"] .provider-status')?.textContent === 'Ready'",
        timeout=5000,
    )
    page.wait_for_function(
        "() => document.querySelector('[data-cli=\"gemini\"] .provider-status')?.textContent === 'Ready'",
        timeout=5000,
    )

    # Exact typed values and active keyboard focus must be preserved!
    assert ant_key.input_value() == "sk-ant-draft-preserved-12345"
    assert openai_url.input_value() == "https://draft-openai.example.com/v1"
    active_provider = page.evaluate(
        "() => document.activeElement?.closest('[data-provider]')?.getAttribute('data-provider')"
    )
    assert active_provider == "anthropic"

    # Clicking + URL on Gemini must preserve unsaved drafts on Anthropic and OpenAI
    page.locator('[data-provider="gemini"] button:has-text("+ URL")').click()
    assert page.locator('[data-provider="gemini"] input[type="url"]').is_visible()
    assert ant_key.input_value() == "sk-ant-draft-preserved-12345"
    assert openai_url.input_value() == "https://draft-openai.example.com/v1"


def test_env_key_saves_custom_base_url_for_inline_and_revealed_rows(live_server, browser_page, monkeypatch):
    base_url, _, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai-9999")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env-anthropic-8888")

    page = browser_page
    page.goto(f"{base_url}/#/providers")
    page.wait_for_selector('[data-provider="openai"]')

    # OpenAI: key input disabled with env var label, URL input inline, Save button visible
    openai_row = page.locator('[data-provider="openai"]')
    assert openai_row.locator('input[disabled]').input_value() == "Controlled by OPENAI_API_KEY"
    openai_url = openai_row.locator('input[type="url"]')
    openai_url.fill("https://proxy.example.com/v1")
    assert openai_row.locator('[data-unsaved="true"]').is_visible()
    openai_row.locator('button:has-text("Save")').click()

    page.wait_for_function(
        "() => !document.querySelector('[data-provider=\"openai\"] [data-unsaved=\"true\"]')",
        timeout=5000,
    )

    # Anthropic: key input disabled with env var label, + URL reveals URL input + Save button
    ant_row = page.locator('[data-provider="anthropic"]')
    assert ant_row.locator('input[disabled]').input_value() == "Controlled by ANTHROPIC_API_KEY"
    ant_row.locator('button:has-text("+ URL")').click()
    ant_url = ant_row.locator('input[type="url"]')
    assert ant_url.is_visible()
    ant_url.fill("https://anthropic-proxy.example.com/v1")
    ant_row.locator('button:has-text("Save")').click()

    page.wait_for_function(
        "() => !document.querySelector('[data-provider=\"anthropic\"] [data-unsaved=\"true\"]')",
        timeout=5000,
    )

    # Verify persisted globally in localie.json without storing env keys
    cfg = paths.load_config()
    assert cfg["keys"]["openai_base_url"] == "https://proxy.example.com/v1"
    assert cfg["keys"]["anthropic_base_url"] == "https://anthropic-proxy.example.com/v1"
    assert "openai_api_key" not in cfg["keys"]
    assert "anthropic_api_key" not in cfg["keys"]


def test_project_settings_shows_readonly_summary_and_saves_only_project_settings(live_server, browser_page, monkeypatch):
    base_url, projects_dir, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: None)
    paths.save_config(keys={"gemini_api_key": "AIzaStoredKey4321"})

    # Create a minimal project so #/p/<slug>/settings works
    src_file = projects_dir.parent / "en.json"
    src_file.write_text('{"greeting": "Hello"}', encoding="utf-8")
    proj = project_mod.Project.create(
        name="Test Game",
        game="generic",
        source_path=str(src_file),
        target_code="el",
        target_lang="Greek",
    )

    page = browser_page
    page.goto(f"{base_url}/#/p/{proj.slug}/settings?tab=models")
    page.wait_for_selector('[data-testid="providers-summary-card"]')

    # Sidebar still has persistent Providers & Keys link when a project is open
    assert page.locator('#nav a[href="#/providers"]').is_visible()

    # Models & Agents tab has read-only summary card with Manage providers link and NO provider key inputs
    summary = page.locator('[data-testid="providers-summary-card"]')
    manage_link = summary.locator('a[href="#/providers"]')
    assert manage_link.is_visible()
    assert manage_link.inner_text().strip() == "Manage providers"
    assert summary.locator("input").count() == 0
    assert page.locator('[data-provider]').count() == 0

    # Header Save updates project settings and leaves global provider credentials untouched
    page.locator('input[placeholder*="api:<provider>:<model>"]').fill("api:gemini:gemini-2.5-flash")
    page.locator('.page-head button.primary:has-text("Save")').click()
    page.wait_for_selector('.toast.ok')

    reloaded = project_mod.Project.find(proj.slug)
    assert reloaded.settings["api_fallbacks"] == "api:gemini:gemini-2.5-flash"
    assert paths.load_config()["keys"]["gemini_api_key"] == "AIzaStoredKey4321"


def test_inline_verify_and_providers_link_across_readiness_surfaces(live_server, browser_page, monkeypatch):
    base_url, projects_dir, _ = live_server
    monkeypatch.setattr(runner, "engine_command", lambda eng: {
        "claude": ["/usr/local/bin/claude"],
        "gemini": None,
        "antigravity": None,
    }.get(eng))

    # Create a healthy project so state.projects is non-empty (previously triggered Settings detour)
    src_file = projects_dir.parent / "en.json"
    src_file.write_text('{"greeting": "Hello", "farewell": "Goodbye"}', encoding="utf-8")
    project_mod.Project.create(
        name="Existing Game",
        game="generic",
        source_path=str(src_file),
        target_code="el",
        target_lang="Greek",
    )

    game_dir = projects_dir.parent / "sample_game"
    loc_dir = game_dir / "localization"
    loc_dir.mkdir(parents=True)
    (loc_dir / "en.json").write_text(
        '{"greeting": "Welcome back, traveler!", "quest_start": "Speak with the elder in the village square.", '
        '"quest_done": "You have completed the ancient trial.", "shop_buy": "Would you like to purchase supplies?", '
        '"farewell": "Safe travels on the road ahead."}',
        encoding="utf-8",
    )

    probe_state = {"ok": False}
    probe_calls: list[str] = []

    def fake_probe(prov: str, timeout: float = 8.0) -> dict:
        probe_calls.append(prov)
        if probe_state["ok"]:
            return {
                "id": prov,
                "name": "Claude Code",
                "installed": True,
                "path": "/usr/local/bin/claude",
                "status": "ok",
                "ok": True,
                "message": "Ready",
            }
        return {
            "id": prov,
            "name": "Claude Code",
            "installed": True,
            "path": "/usr/local/bin/claude",
            "status": "auth_error",
            "ok": False,
            "message": "Not logged in",
        }

    monkeypatch.setattr(runner, "probe_cli_auth", fake_probe)

    page = browser_page
    test_requests: list[dict] = []

    def on_request(req):
        if req.method == "POST" and req.url.endswith("/api/providers/test"):
            test_requests.append(req.post_data_json)

    page.on("request", on_request)

    # 1. Home readiness checklist: unverified CLI shows inline Verify now + Providers & Keys
    page.goto(f"{base_url}/#/")
    checklist_row = page.locator('[data-testid="readiness-checklist"] [data-agent="claude"]')
    checklist_row.wait_for(state="visible")
    assert checklist_row.locator('.verify-actions button.verify-link-btn').inner_text().strip() == "Verify now"
    checklist_link = checklist_row.locator('.verify-actions a.verify-link')
    assert checklist_link.inner_text().strip() == "Providers & Keys"
    assert checklist_link.get_attribute("href") == "#/providers"
    assert "Verify in Settings" not in page.locator('[data-testid="readiness-checklist"]').inner_text()

    # 2. Environment modal: shows inline Verify now + Providers & Keys, and clicking link closes dialog
    page.locator('[data-testid="env-status-pill"]').click()
    modal_row = page.locator('dialog[open] [data-agent="claude"]')
    modal_row.wait_for(state="visible")
    assert modal_row.locator('.verify-actions button.verify-link-btn').inner_text().strip() == "Verify now"
    modal_link = modal_row.locator('.verify-actions a.verify-link')
    assert modal_link.inner_text().strip() == "Providers & Keys"
    assert modal_link.get_attribute("href") == "#/providers"
    assert "Verify in Settings" not in page.locator('dialog[open]').inner_text()

    modal_link.click()
    page.wait_for_selector('[data-testid="cli-agents-card"]')
    assert page.locator('dialog[open]').count() == 0
    assert page.evaluate("() => location.hash") == "#/providers"

    # 3. Agent Setup drawer: auth_error state shows Verify now + Providers & Keys and updated toast copy
    with server._PROVIDER_CACHE_LOCK:
        server._PROVIDER_TEST_CACHE[("cli", "claude")] = {
            "id": "claude",
            "name": "Claude Code",
            "installed": True,
            "path": "/usr/local/bin/claude",
            "status": "auth_error",
            "ok": False,
            "message": "Not logged in",
        }

    page.goto(f"{base_url}/#/")
    page.reload()
    page.wait_for_selector('[data-testid="readiness-checklist"] [data-agent="claude"][data-auth-status="auth_error"]')
    new_proj_summary = page.locator('details > summary:has-text("New project")')
    new_proj_summary.click()
    new_proj_details = new_proj_summary.locator("xpath=..")
    new_proj_details.locator('input[placeholder*="game\'s install folder"]').fill(str(game_dir))
    new_proj_details.locator("select").first.select_option("el")
    new_proj_details.locator('button:has-text("Find the localization files")').click()

    create_start_btn = new_proj_details.locator('button:has-text("Create & start translating")')
    create_start_btn.wait_for(state="visible")
    create_start_btn.click()

    drawer = page.locator('[data-testid="agent-setup-drawer"]')
    drawer.wait_for(state="visible")
    drawer_row = drawer.locator('[data-agent="claude"]')
    assert drawer_row.locator('.verify-actions button.verify-link-btn').inner_text().strip() == "Verify now"
    drawer_link = drawer_row.locator('.verify-actions a.verify-link')
    assert drawer_link.inner_text().strip() == "Providers & Keys"
    assert drawer_link.get_attribute("href") == "#/providers"
    assert "Verify in Settings" not in drawer.inner_text()

    # Clicking Re-check while auth_error persists shows updated toast copy (no Settings mention)
    drawer.locator('button:has-text("Re-check")').click()
    toast_warn = page.locator('.toast.warn').last
    toast_warn.wait_for(state="visible")
    toast_text = toast_warn.inner_text()
    assert "Verify now" in toast_text
    assert "Providers & Keys" in toast_text
    assert "Settings" not in toast_text

    # Clicking Verify now posts to /api/providers/test and transitions readiness to Ready
    probe_state["ok"] = True
    test_requests.clear()
    probe_calls.clear()
    drawer_row.locator('.verify-actions button.verify-link-btn').click()

    page.wait_for_function(
        "() => document.querySelector('[data-testid=\"readiness-status-badge\"]')?.textContent === 'Ready'",
        timeout=5000,
    )
    assert {"provider": "claude", "kind": "cli"} in test_requests
    assert "claude" in probe_calls
    assert not drawer.is_visible()

