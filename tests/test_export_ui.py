"""Tests for reactive export state, generic folder relocation, and export/build warning toasts."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from localie import paths as paths_mod
from localie.core import db, gamefolder, project as proj_mod
from localie.server import app as server
from localie.server import runner


def _call_api(method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, bytes]:
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": hdrs,
        "scheme": "http",
        "server": ("127.0.0.1", 8765),
        "client": ("127.0.0.1", 50000),
        "http_version": "1.1",
        "asgi": {"version": "3.0"},
        "root_path": "",
    }
    sent: list[dict] = []
    done = False
    response_done = asyncio.Event()

    async def receive():
        nonlocal done
        if done:
            await response_done.wait()
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            response_done.set()

    asyncio.run(server.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


AUTH = {"Host": "127.0.0.1:8765", "X-Localie-Token": server.API_TOKEN}


def test_generic_game_folder_relocation_api(tmp_path, monkeypatch):
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(paths_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(proj_mod, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(server, "PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(runner, "PROJECTS_DIR", projects_dir)

    old_dir = tmp_path / "game_old"
    old_dir.mkdir(parents=True, exist_ok=True)
    (old_dir / "strings.json").write_text(json.dumps({"hello": "Hello world"}), encoding="utf-8")

    res = gamefolder.create_project(
        name="Relocate Demo",
        target_lang="Greek",
        target_code="el",
        game_dir=str(old_dir),
        resources=[{
            "path": "strings.json",
            "format": "json",
            "language": "en",
            "install": "replace",
            "strings": 1,
        }],
        title="Relocate Demo",
        engine={"id": "unknown", "name": "Indie Engine"},
    )
    slug = res["slug"]
    try:
        # Simulate moving the game folder to a new location
        new_dir = tmp_path / "game_new"
        shutil.move(str(old_dir), str(new_dir))

        status, body = _call_api("GET", f"/api/p/{slug}/game", AUTH)
        assert status == 200
        g_missing = json.loads(body)
        assert g_missing["generic"] is True
        assert g_missing["game_exists"] is False
        assert g_missing["files"][0]["exists"] is False

        # Non-existent folder is rejected with HTTP 400
        from starlette.testclient import TestClient

        client = TestClient(
            server.app,
            base_url="http://127.0.0.1:8765",
            headers={"X-Localie-Token": server.API_TOKEN},
            raise_server_exceptions=False,
        )
        bad_resp = client.put(f"/api/p/{slug}/game", json={"game_dir": str(tmp_path / "does_not_exist")})
        assert bad_resp.status_code == 400
        assert "folder not found" in bad_resp.json()["error"]

        # Valid relocated folder is persisted and refreshes game status + fonts
        good_payload = json.dumps({"game_dir": str(new_dir)}).encode("utf-8")
        status, body = _call_api("PUT", f"/api/p/{slug}/game", {**AUTH, "Content-Type": "application/json"}, good_payload)
        assert status == 200
        g_saved = json.loads(body)
        assert g_saved["game_exists"] is True
        assert Path(g_saved["game_dir"]) == new_dir
        assert g_saved["files"][0]["exists"] is True

        status, body = _call_api("GET", f"/api/p/{slug}/game", AUTH)
        assert status == 200
        g_reloaded = json.loads(body)
        assert g_reloaded["game_exists"] is True
        assert Path(g_reloaded["game_dir"]) == new_dir

        status, body = _call_api("GET", f"/api/p/{slug}/fonts", AUTH)
        assert status == 200
        fonts_data = json.loads(body)
        assert "fonts" in fonts_data
    finally:
        db.close_all_pools()


def test_build_js_reactive_state_relocation_and_toasts():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    build_js = (Path(__file__).resolve().parent.parent / "localie" / "server" / "static" / "js" / "build.js").as_uri()
    core_js = (Path(__file__).resolve().parent.parent / "localie" / "server" / "static" / "js" / "core.js").as_uri()

    script = f"""
class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.tag = tag.toLowerCase();
    this.attrs = {{}};
    this.className = '';
    this.style = {{}};
    this.children = [];
    this.listeners = {{}};
    this.parentNode = null;
    this.disabled = false;
    this.checked = false;
    this.selected = false;
    this._value = '';
    this.open = false;
  }}
  get value() {{
    if (this.tag === 'select') {{
      const opts = this.children.filter((c) => c instanceof FakeNode && c.tag === 'option');
      const sel = opts.find((o) => o.selected);
      if (this._value) return this._value;
      return sel ? sel.value : (opts[0]?.value || '');
    }}
    return this._value;
  }}
  set value(v) {{
    this._value = String(v ?? '');
    if (this.tag === 'select') {{
      for (const c of this.children) {{
        if (c instanceof FakeNode && c.tag === 'option') {{
          c.selected = String(c.value) === this._value;
        }}
      }}
    }}
  }}
  get textContent() {{
    return this.children.map((c) => (c instanceof FakeNode ? c.textContent : String(c))).join('');
  }}
  set textContent(v) {{
    this.children = v === '' ? [] : [String(v)];
  }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k] ?? null; }}
  hasAttribute(k) {{ return k in this.attrs || (k === 'disabled' && this.disabled); }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }}
  dispatchEvent(ev) {{
    const list = this.listeners[ev.type] || [];
    for (const fn of list) fn(ev);
  }}
  append(...items) {{
    for (const item of items) {{
      if (item instanceof FakeNode) item.parentNode = this;
      this.children.push(item);
    }}
  }}
  replaceChildren(...items) {{
    this.children = [];
    this.append(...items);
  }}
  remove() {{
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }}
  after(node) {{
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) {{
      if (node instanceof FakeNode) node.parentNode = this.parentNode;
      this.parentNode.children.splice(idx + 1, 0, node);
    }}
  }}
  focus() {{}}
  showModal() {{ this.open = true; }}
  close() {{ this.open = false; this.remove(); }}
  querySelectorAll(sel) {{
    const out = [];
    const visit = (n) => {{
      if (!(n instanceof FakeNode)) return;
      if (matchesSelector(n, sel)) out.push(n);
      for (const c of n.children) visit(c);
    }};
    for (const c of this.children) visit(c);
    return out;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
}}

function matchesSelector(node, sel) {{
  if (sel === '*') return true;
  return sel.split(',').some((part) => {{
    const s = part.trim();
    if (s.startsWith('#')) return node.attrs.id === s.slice(1);
    if (s.startsWith('.')) {{
      const needed = s.slice(1).split('.');
      const cls = (node.className || '').split(/\\s+/);
      return needed.every((c) => cls.includes(c));
    }}
    if (s.includes('.')) {{
      const [tag, ...clsParts] = s.split('.');
      if (tag && node.tag !== tag.toLowerCase()) return false;
      const cls = (node.className || '').split(/\\s+/);
      return clsParts.every((c) => cls.includes(c));
    }}
    return node.tag === s.toLowerCase();
  }});
}}

const mainEl = new FakeNode('main');
mainEl.attrs.id = 'main';
const toastsEl = new FakeNode('div');
toastsEl.attrs.id = 'toasts';
const bodyEl = new FakeNode('body');
bodyEl.append(mainEl, toastsEl);

globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.Event = class Event {{ constructor(type) {{ this.type = type; }} }};
globalThis.document = {{
  body: bodyEl,
  activeElement: null,
  querySelector: (s) => (s === '#main' ? mainEl : s === '#toasts' ? toastsEl : bodyEl.querySelector(s)),
  querySelectorAll: () => [],
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (t) => String(t),
  createDocumentFragment: () => new FakeNode('#frag'),
}};
globalThis.localStorage = {{ getItem: () => null, setItem() {{}} }};

const activeTimers = [];
const origSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => {{
  const id = origSetTimeout(fn, ms);
  id.unref?.();
  activeTimers.push(id);
  return id;
}};

function click(btn) {{
  const ev = {{ type: 'click', target: btn, currentTarget: btn, preventDefault() {{}} }};
  btn.dispatchEvent(ev);
}}
const flush = async (n = 8) => {{
  for (let k = 0; k < n; k++) await new Promise((r) => setImmediate(r));
}};
const findButtons = (root, text) => root.querySelectorAll('button').filter((b) => b.textContent.trim() === text);
const getToasts = () => toastsEl.children.map((t) => ({{ className: t.className, text: t.textContent }}));
const clearToasts = () => toastsEl.replaceChildren();

let fetchHandler = async () => ({{ ok: true, status: 200, json: async () => ({{}}) }});
globalThis.fetch = async (url, opts = {{}}) => fetchHandler(url, opts);

const core = await import({json.dumps(core_js)});
const buildMod = await import({json.dumps(build_js)});

function assert(cond, msg) {{
  if (!cond) throw new Error('ASSERTION FAILED: ' + msg);
}}

// --- 1. Pure helper unit checks ---
{{
  const gWarn = buildMod.summarizeGenericExport({{ counts: {{ translated: 42 }}, problems: ['p1', 'p2'] }});
  assert(gWarn.kind === 'warn', 'generic export with problems should be warn');
  assert(gWarn.toastMessage.includes('2 warnings'), 'generic export warn message should include problem count');

  const gOk = buildMod.summarizeGenericExport({{ counts: {{ translated: 42 }}, problems: [] }});
  assert(gOk.kind === 'ok', 'clean generic export should be ok');

  const sbErr1 = buildMod.summarizeStandaloneBuild({{ counts: {{ translated: 10 }}, verified: false, mismatches: 3, problems: [] }});
  assert(sbErr1.kind === 'error' && sbErr1.issueClass === 'error', 'mismatches > 0 should be error');

  const sbErr2 = buildMod.summarizeStandaloneBuild({{ counts: {{ translated: 10 }}, verified: false, mismatches: 0, problems: [] }});
  assert(sbErr2.kind === 'error' && sbErr2.issueClass === 'error', 'verified === false should be error');

  const sbWarn1 = buildMod.summarizeStandaloneBuild({{ counts: {{ translated: 10 }}, verified: true, mismatches: 0, verify_error: 'lslib missing', problems: [] }});
  assert(sbWarn1.kind === 'warn' && sbWarn1.issueClass === 'warning', 'verify_error should be warn');
  assert(sbWarn1.details.some((d) => d.includes('lslib missing')), 'verify_error detail should be included');

  const sbWarn2 = buildMod.summarizeStandaloneBuild({{ counts: {{ translated: 10 }}, verified: true, mismatches: 0, problems: ['14 strings could not be stored'] }});
  assert(sbWarn2.kind === 'warn' && sbWarn2.issueClass === 'warning', 'problems should be warn');

  const sbOk = buildMod.summarizeStandaloneBuild({{ counts: {{ translated: 10 }}, verified: true, mismatches: 0, problems: [] }});
  assert(sbOk.kind === 'ok' && sbOk.issueClass === null, 'clean standalone build should be ok');
}}

// --- 2. Standard buildPage() reactive settings + standalone build error banner ---
{{
  mainEl.replaceChildren();
  clearToasts();
  const stdSettings = {{
    game_source_file: '',
    game_context_files: '',
    work_dir: '',
    build_fallback: 'reference',
  }};
  let stdGame = {{
    generic: false,
    configured: true,
    game_dir: 'C:\\\\Games\\\\BG3',
    work_dir: 'C:\\\\Games\\\\work',
    source: {{ path: 'C:\\\\Games\\\\BG3\\\\English.pak', exists: true, language: 'source', size: 1024 }},
    backup: {{ path: 'C:\\\\Games\\\\BG3\\\\English.pak.orig', exists: true, language: 'source', size: 1024 }},
    using_backup: true,
    context_files: [],
    export_mode: 'manual',
    export_min_gap: 3,
    export_interval: 15,
    last_export: null,
  }};
  const jobs = new Map();
  let nextJobId = 1;

  fetchHandler = async (url, opts = {{}}) => {{
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/p/std/game' && method === 'GET') return {{ ok: true, status: 200, json: async () => ({{ ...stdGame }}) }};
    if (url === '/api/p/std/game' && method === 'PUT') {{
      Object.assign(stdSettings, body);
      if (body.game_dir !== undefined) stdGame.game_dir = body.game_dir;
      return {{ ok: true, status: 200, json: async () => ({{ ...stdGame }}) }};
    }}
    if (url === '/api/p/std' && method === 'GET') {{
      return {{ ok: true, status: 200, json: async () => ({{ game_name: 'BG3', source_lang: 'English', target_lang: 'Greek', settings: {{ ...stdSettings }} }}) }};
    }}
    if (url === '/api/p/std/tm') return {{ ok: true, status: 200, json: async () => ({{ total_segments: 0, projects: [] }}) }};
    if (url === '/api/p/std/builds') return {{ ok: true, status: 200, json: async () => [] }};
    if (url === '/api/p/std/build' && method === 'POST') {{
      const id = 'job-' + (nextJobId++);
      jobs.set(id, {{ status: 'done', messages: [], result: {{ counts: {{ translated: 12 }}, verified: false, mismatches: 2, problems: ['1 format error'] }} }});
      return {{ ok: true, status: 200, json: async () => ({{ job: id }}) }};
    }}
    if (url.startsWith('/api/jobs/')) {{
      const id = url.slice('/api/jobs/'.length);
      return {{ ok: true, status: 200, json: async () => jobs.get(id) }};
    }}
    throw new Error('Unexpected fetch: ' + method + ' ' + url);
  }};

  core.state.slug = 'std';
  core.state.info = {{ game_name: 'BG3', source_lang: 'English', target_lang: 'Greek', settings: {{ ...stdSettings }} }};
  await buildMod.buildPage();
  await flush();

  // Edit folder overrides inside details and click Save
  const details = mainEl.querySelector('details');
  const overrideInputs = details.querySelectorAll('input');
  assert(overrideInputs.length === 3, 'expected 3 override inputs');
  overrideInputs[0].value = 'D:\\\\Alt\\\\English.pak';
  overrideInputs[1].value = 'D:\\\\Alt\\\\Gustav.pak';
  overrideInputs[2].value = 'D:\\\\Alt\\\\work';
  click(findButtons(mainEl, 'Save')[0]);
  await flush();

  const updatedOverrides = mainEl.querySelector('details').querySelectorAll('input');
  assert(updatedOverrides[0].value === 'D:\\\\Alt\\\\English.pak', 'srcOverride reverted after render()');
  assert(updatedOverrides[1].value === 'D:\\\\Alt\\\\Gustav.pak', 'ctxOverride reverted after render()');
  assert(updatedOverrides[2].value === 'D:\\\\Alt\\\\work', 'workDir reverted after render()');

  // Change build_fallback to 'source' and click Save settings
  const fallbackSel = mainEl.querySelectorAll('select').find((s) => s.children.some((o) => o.value === 'source'));
  fallbackSel.value = 'source';
  click(findButtons(mainEl, 'Save settings')[0]);
  await flush();

  const fallbackAfter = mainEl.querySelectorAll('select').find((s) => s.children.some((o) => o.value === 'source'));
  assert(fallbackAfter.value === 'source', 'build_fallback reverted after render() in buildPage()');

  // Run standalone build with verification failure
  clearToasts();
  click(findButtons(mainEl, 'Create standalone build')[0]);
  await flush();
  const sbToasts = getToasts();
  assert(sbToasts.some((t) => t.className.includes('error')), 'expected error toast on failed standalone build');
  assert(!sbToasts.some((t) => t.className.includes('ok')), 'must not emit ok toast on failed standalone build');
  const errBanners = mainEl.querySelectorAll('.issue.error');
  assert(errBanners.length === 1 && errBanners[0].textContent.includes('2 mismatches'), 'expected inline .issue.error banner with mismatch details');
}}

// --- 3. Generic genericGamePage() relocation, reactive fallback, export & standalone warning toasts ---
{{
  mainEl.replaceChildren();
  clearToasts();
  const genSettings = {{ build_fallback: 'reference', game_dir: 'D:\\\\Old\\\\IndieRPG' }};
  let genGame = {{
    generic: true,
    game_dir: 'D:\\\\Old\\\\IndieRPG',
    game_exists: false,
    engine: {{ id: 'unity', name: 'Unity' }},
    files: [{{ path: 'strings.json', install: 'replace', members: [], strings: 5, exists: false, exported: false, installed: false, backup: false }}],
    export_mode: 'manual',
    export_min_gap: 3,
    export_interval: 15,
    last_export: null,
  }};
  const calls = [];
  const jobs = new Map();
  let nextJobId = 1;

  fetchHandler = async (url, opts = {{}}) => {{
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    calls.push(method + ' ' + url);
    if (url === '/api/p/gen/game' && method === 'GET') return {{ ok: true, status: 200, json: async () => ({{ ...genGame }}) }};
    if (url === '/api/p/gen/game' && method === 'PUT') {{
      if (body.game_dir) {{
        genSettings.game_dir = body.game_dir;
        genGame = {{
          ...genGame,
          game_dir: body.game_dir,
          game_exists: true,
          files: genGame.files.map((f) => ({{ ...f, exists: true }})),
        }};
      }}
      if (body.build_fallback) genSettings.build_fallback = body.build_fallback;
      return {{ ok: true, status: 200, json: async () => ({{ ...genGame }}) }};
    }}
    if (url === '/api/p/gen' && method === 'GET') {{
      return {{ ok: true, status: 200, json: async () => ({{ game_name: 'Indie RPG', source_lang: 'English', target_lang: 'Greek', target_code: 'el', settings: {{ ...genSettings }} }}) }};
    }}
    if (url === '/api/p/gen/fonts' && method === 'GET') return {{ ok: true, status: 200, json: async () => ({{ fonts: [], library: [], replacements: {{}}, script: 'Greek' }}) }};
    if (url === '/api/p/gen/tm') return {{ ok: true, status: 200, json: async () => ({{ total_segments: 0, projects: [] }}) }};
    if (url === '/api/p/gen/builds') return {{ ok: true, status: 200, json: async () => [] }};
    if (url === '/api/p/gen/game/export' && method === 'POST') {{
      const id = 'gjob-' + (nextJobId++);
      const problems = ['dialogue_ch2.loc skipped: modified externally'];
      genGame = {{
        ...genGame,
        last_export: {{ at: '2026-12-19T12:00:00', counts: {{ translated: 5, reference: 0, source: 0 }}, reason: 'manual', problems }},
      }};
      jobs.set(id, {{ status: 'done', messages: [], result: {{ counts: {{ translated: 5 }}, problems }} }});
      return {{ ok: true, status: 200, json: async () => ({{ job: id }}) }};
    }}
    if (url === '/api/p/gen/build' && method === 'POST') {{
      const id = 'gjob-' + (nextJobId++);
      jobs.set(id, {{ status: 'done', messages: [], result: {{ counts: {{ translated: 5 }}, verified: true, mismatches: 0, problems: ['14 strings could not be stored'] }} }});
      return {{ ok: true, status: 200, json: async () => ({{ job: id }}) }};
    }}
    if (url.startsWith('/api/jobs/')) {{
      const id = url.slice('/api/jobs/'.length);
      return {{ ok: true, status: 200, json: async () => jobs.get(id) }};
    }}
    throw new Error('Unexpected fetch: ' + method + ' ' + url);
  }};

  core.state.slug = 'gen';
  core.state.info = {{ game_name: 'Indie RPG', source_lang: 'English', target_lang: 'Greek', target_code: 'el', settings: {{ ...genSettings }} }};
  await buildMod.buildPage();
  await flush();

  // Missing folder state: warning banner visible, export & re-read disabled
  const warnBanners = mainEl.querySelectorAll('.issue.warning');
  assert(warnBanners.some((w) => w.textContent.includes('Game folder not found')), 'expected missing-folder warning banner');
  assert(findButtons(mainEl, 'Re-read the game (after a patch)')[0].disabled === true, 'Re-read button must be disabled when folder missing');
  assert(findButtons(mainEl, 'Export to the game now')[0].disabled === true, 'Export button must be disabled when folder missing');

  // Relocate folder and click Save folder
  calls.length = 0;
  const pathInputEl = mainEl.querySelector('.input-group').querySelector('input');
  assert(pathInputEl.value === 'D:\\\\Old\\\\IndieRPG', 'expected initial game_dir in input');
  pathInputEl.value = 'E:\\\\Games\\\\IndieRPG';
  click(findButtons(mainEl, 'Save folder')[0]);
  await flush();

  assert(calls.includes('PUT /api/p/gen/game'), 'Save folder must call PUT /api/p/gen/game');
  assert(calls.includes('GET /api/p/gen'), 'Save folder must refresh state.info');
  assert(calls.includes('GET /api/p/gen/game'), 'Save folder must refresh game status');
  assert(calls.includes('GET /api/p/gen/fonts'), 'Save folder must refresh fonts');
  assert(!mainEl.querySelectorAll('.issue.warning').some((w) => w.textContent.includes('Game folder not found')), 'missing-folder warning should disappear');
  assert(findButtons(mainEl, 'Re-read the game (after a patch)')[0].disabled === false, 'Re-read button should re-enable after valid folder save');
  assert(findButtons(mainEl, 'Export to the game now')[0].disabled === false, 'Export button should re-enable after valid folder save');

  // Save build_fallback = 'source' and verify retained after reload()
  const genFallback = mainEl.querySelectorAll('select').find((s) => s.children.some((o) => o.value === 'source'));
  genFallback.value = 'source';
  click(findButtons(mainEl, 'Save settings')[0]);
  await flush();
  const genFallbackAfter = mainEl.querySelectorAll('select').find((s) => s.children.some((o) => o.value === 'source'));
  assert(genFallbackAfter.value === 'source', 'build_fallback reverted after reload() in genericGamePage()');

  // Run generic export with problems -> warn toast, never ok toast, inline .issue.warning visible
  clearToasts();
  click(findButtons(mainEl, 'Export to the game now')[0]);
  await flush();
  // Confirm modal dialog
  const confirmBtn = findButtons(bodyEl, 'Export to game')[0];
  assert(confirmBtn, 'expected confirm dialog button');
  click(confirmBtn);
  await flush();
  const expToasts = getToasts();
  assert(expToasts.some((t) => t.className.includes('warn')), 'expected warn toast on generic export with problems');
  assert(!expToasts.some((t) => t.className.includes('ok')), 'must not emit ok toast on generic export with problems');
  assert(mainEl.querySelectorAll('.issue.warning').some((w) => w.textContent.includes('dialogue_ch2.loc')), 'expected inline .issue.warning in Export card');

  // Run standalone build with problems -> warn toast, never ok toast, inline warning banner
  clearToasts();
  click(findButtons(mainEl, 'Create standalone build')[0]);
  await flush();
  const genSbToasts = getToasts();
  assert(genSbToasts.some((t) => t.className.includes('warn')), 'expected warn toast on standalone build with problems');
  assert(!genSbToasts.some((t) => t.className.includes('ok')), 'must not emit ok toast on standalone build with problems');
  assert(mainEl.querySelectorAll('.issue.warning').some((w) => w.textContent.includes('14 strings could not be stored')), 'expected inline .issue.warning in Standalone builds column');
}}

for (const id of activeTimers) clearTimeout(id);
console.log('EXPORT_UI_JS_OK');
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "EXPORT_UI_JS_OK" in proc.stdout


def test_build_js_qa_gate_dirty_guard_and_bg3_diagnostics():
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")

    build_js = (Path(__file__).resolve().parent.parent / "localie" / "server" / "static" / "js" / "build.js").as_uri()
    core_js = (Path(__file__).resolve().parent.parent / "localie" / "server" / "static" / "js" / "core.js").as_uri()

    script = f"""
class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.tag = tag.toLowerCase();
    this.attrs = {{}};
    this.className = '';
    this.style = {{}};
    this.children = [];
    this.listeners = {{}};
    this.parentNode = null;
    this.disabled = false;
    this.checked = false;
    this.selected = false;
    this._value = '';
    this.open = false;
    this.title = '';
  }}
  get value() {{
    if (this.tag === 'select') {{
      const opts = this.children.filter((c) => c instanceof FakeNode && c.tag === 'option');
      const sel = opts.find((o) => o.selected);
      if (this._value) return this._value;
      return sel ? sel.value : (opts[0]?.value || '');
    }}
    return this._value;
  }}
  set value(v) {{
    this._value = String(v ?? '');
    if (this.tag === 'select') {{
      for (const c of this.children) {{
        if (c instanceof FakeNode && c.tag === 'option') {{
          c.selected = String(c.value) === this._value;
        }}
      }}
    }}
  }}
  get textContent() {{
    return this.children.map((c) => (c instanceof FakeNode ? c.textContent : String(c))).join('');
  }}
  set textContent(v) {{
    this.children = v === '' ? [] : [String(v)];
  }}
  setAttribute(k, v) {{ this.attrs[k] = String(v); }}
  getAttribute(k) {{ return this.attrs[k] ?? null; }}
  hasAttribute(k) {{ return k in this.attrs || (k === 'disabled' && this.disabled); }}
  addEventListener(ev, fn) {{ (this.listeners[ev] ||= []).push(fn); }}
  dispatchEvent(ev) {{
    const list = this.listeners[ev.type] || [];
    for (const fn of list) fn(ev);
  }}
  append(...items) {{
    for (const item of items) {{
      if (item instanceof FakeNode) item.parentNode = this;
      this.children.push(item);
    }}
  }}
  replaceChildren(...items) {{
    this.children = [];
    this.append(...items);
  }}
  remove() {{
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }}
  after(node) {{
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) {{
      if (node instanceof FakeNode) node.parentNode = this.parentNode;
      this.parentNode.children.splice(idx + 1, 0, node);
    }}
  }}
  focus() {{}}
  showModal() {{ this.open = true; }}
  close() {{ this.open = false; this.remove(); }}
  querySelectorAll(sel) {{
    const out = [];
    const visit = (n) => {{
      if (!(n instanceof FakeNode)) return;
      if (matchesSelector(n, sel)) out.push(n);
      for (const c of n.children) visit(c);
    }};
    for (const c of this.children) visit(c);
    return out;
  }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
}}

function matchesSelector(node, sel) {{
  if (sel === '*') return true;
  return sel.split(',').some((part) => {{
    const s = part.trim();
    if (s.startsWith('#')) return node.attrs.id === s.slice(1);
    if (s.startsWith('.')) {{
      const needed = s.slice(1).split('.');
      const cls = (node.className || '').split(/\\s+/);
      return needed.every((c) => cls.includes(c));
    }}
    if (s.includes('.')) {{
      const [tag, ...clsParts] = s.split('.');
      if (tag && node.tag !== tag.toLowerCase()) return false;
      const cls = (node.className || '').split(/\\s+/);
      return clsParts.every((c) => cls.includes(c));
    }}
    return node.tag === s.toLowerCase();
  }});
}}

const mainEl = new FakeNode('main');
mainEl.attrs.id = 'main';
const toastsEl = new FakeNode('div');
toastsEl.attrs.id = 'toasts';
const bodyEl = new FakeNode('body');
bodyEl.append(mainEl, toastsEl);

globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.Event = class Event {{ constructor(type) {{ this.type = type; }} }};
globalThis.document = {{
  body: bodyEl,
  activeElement: null,
  querySelector: (s) => (s === '#main' ? mainEl : s === '#toasts' ? toastsEl : bodyEl.querySelector(s)),
  querySelectorAll: () => [],
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (t) => String(t),
  createDocumentFragment: () => new FakeNode('#frag'),
}};
globalThis.localStorage = {{ getItem: () => null, setItem() {{}} }};

const activeTimers = [];
const origSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (fn, ms) => {{
  const id = origSetTimeout(fn, ms);
  id.unref?.();
  activeTimers.push(id);
  return id;
}};

function click(btn) {{
  btn.dispatchEvent({{ type: 'click', target: btn, currentTarget: btn, preventDefault() {{}} }});
}}
function setVal(el, val, evType = 'change') {{
  el.value = val;
  el.dispatchEvent(new Event(evType));
}}
const flush = async (n = 8) => {{
  for (let k = 0; k < n; k++) await new Promise((r) => setImmediate(r));
}};
const findButtons = (root, text) => root.querySelectorAll('button').filter((b) => b.textContent.trim() === text);
const getToasts = () => toastsEl.children.map((t) => ({{ className: t.className, text: t.textContent }}));
const clearToasts = () => toastsEl.replaceChildren();
const visibleUnsavedCount = (root) => root.querySelectorAll('.unsaved-indicator').filter((el) => !el.className.split(/\\s+/).includes('hidden')).length;

let fetchHandler = async () => ({{ ok: true, status: 200, json: async () => ({{}}) }});
globalThis.fetch = async (url, opts = {{}}) => fetchHandler(url, opts);

const core = await import({json.dumps(core_js)});
const buildMod = await import({json.dumps(build_js)});

function assert(cond, msg) {{
  if (!cond) throw new Error('ASSERTION FAILED: ' + msg);
}}

// --- 1. summarizeGameExport helper (with skippedNote, game_updated, warnings, failure) ---
{{
  assert(buildMod.summarizeGameExport === buildMod.summarizeGenericExport, 'summarizeGenericExport should alias summarizeGameExport');
  const bg3Ok = buildMod.summarizeGameExport({{
    counts: {{ translated: 120, skipped_status: 3, skipped_qa: 1 }},
    problems: [],
    game_updated: true,
  }});
  assert(bg3Ok.kind === 'ok', 'clean BG3 export should be ok');
  assert(bg3Ok.toastMessage.includes('3 skipped by status, 1 skipped by QA'), 'should include skippedNote');
  assert(bg3Ok.toastMessage.includes('The game had been updated: source re-imported.'), 'should include game_updated notice');

  const bg3Warn = buildMod.summarizeGameExport({{
    counts: {{ translated: 50, skipped_qa: 2 }},
    problems: ['1 string truncated'],
    game_updated: true,
  }});
  assert(bg3Warn.kind === 'warn', 'BG3 export with problems should be warn');
  assert(bg3Warn.toastMessage.includes('2 skipped by QA'), 'warn toast should include skippedNote');
  assert(bg3Warn.toastMessage.includes('The game had been updated: source re-imported.'), 'warn toast should preserve game_updated');

  const bg3Fail = buildMod.summarizeGameExport({{
    status: 'failed',
    counts: {{ translated: 0 }},
    written_files: [],
    problems: ['Disk full'],
  }});
  assert(bg3Fail.kind === 'error', 'failed export should be error');
}}

// --- 2. Unconfigured BG3: QA banner above standalone builds + disabled createBuildBtn ---
{{
  mainEl.replaceChildren();
  clearToasts();
  core.clearDirtyGuard();
  const unconfGame = {{
    generic: false,
    configured: false,
    game_dir: '',
    detected: [],
    export_min_status: 'translated',
    export_qa_gate: 'block',
    qa_hard_errors: {{
      total: 2,
      by_code: {{ markup: 2 }},
      by_min_status: {{ translated: {{ total: 2, by_code: {{ markup: 2 }} }} }},
    }},
  }};
  fetchHandler = async (url) => {{
    if (url === '/api/p/unconf/game') return {{ ok: true, status: 200, json: async () => ({{ ...unconfGame }}) }};
    if (url === '/api/p/unconf/builds') return {{ ok: true, status: 200, json: async () => [] }};
    throw new Error('Unexpected fetch: ' + url);
  }};
  core.state.slug = 'unconf';
  core.state.info = {{ game_name: 'BG3', settings: {{ export_qa_gate: 'block', export_min_status: 'translated' }} }};
  await buildMod.buildPage();
  await flush();

  const qaBanner = mainEl.querySelector('.export-qa-banner');
  assert(qaBanner && qaBanner.textContent.includes('2 hard QA errors'), 'unconfigured BG3 must show QA warning banner');
  assert(qaBanner.querySelector('a.export-qa-link')?.getAttribute('href') === '#/p/unconf/qa', 'QA banner must link to Quality checks');
  const buildBtn = findButtons(mainEl, 'Create standalone build')[0];
  assert(buildBtn && buildBtn.disabled === true, 'unconfigured BG3 must disable Create standalone build when QA gate blocks');
  const blockedNote = mainEl.querySelector('.standalone-qa-blocked');
  assert(blockedNote && blockedNote.textContent.includes('Blocked by 2 hard QA errors'), 'unconfigured BG3 must show inline blocked note');

  // Dirty guard works on unconfigured folder input too
  assert(core.hasUnsavedChanges() === false, 'unconfigured BG3 starts clean');
  const folderInput = mainEl.querySelector('.input-group').querySelector('input');
  setVal(folderInput, 'C:\\\\Games\\\\BG3', 'input');
  assert(core.hasUnsavedChanges() === true, 'editing folder path activates dirty guard');
  assert(visibleUnsavedCount(mainEl) === 1, 'folder card shows Unsaved changes indicator');
}}

// --- 3. Configured BG3: unified QA gate, dirty guard, draft preservation, save-and-export, BG3 diagnostics ---
{{
  mainEl.replaceChildren();
  clearToasts();
  core.clearDirtyGuard();
  const bg3Settings = {{
    game_source_file: '',
    game_context_files: '',
    work_dir: '',
    build_fallback: 'reference',
    export_min_status: 'translated',
    export_qa_gate: 'off',
  }};
  let bg3Game = {{
    generic: false,
    configured: true,
    game_dir: 'C:\\\\Games\\\\BG3',
    work_dir: 'C:\\\\Games\\\\work',
    source: {{ path: 'C:\\\\Games\\\\BG3\\\\English.pak', exists: true, language: 'source', size: 1024 }},
    backup: {{ path: 'C:\\\\Games\\\\BG3\\\\English.pak.orig', exists: true, language: 'source', size: 1024 }},
    using_backup: true,
    context_files: [],
    export_mode: 'manual',
    export_min_gap: 3,
    export_interval: 15,
    export_min_status: 'translated',
    export_qa_gate: 'off',
    qa_hard_errors: {{
      total: 1,
      by_code: {{ markup: 1 }},
      by_min_status: {{
        translated: {{ total: 1, by_code: {{ markup: 1 }} }},
        checked: {{ total: 0, by_code: {{}} }},
        reviewed: {{ total: 0, by_code: {{}} }},
      }},
    }},
    last_export: null,
  }};
  const jobs = new Map();
  let nextJobId = 1;
  let putCalls = 0;

  fetchHandler = async (url, opts = {{}}) => {{
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/p/bg3/game' && method === 'GET') return {{ ok: true, status: 200, json: async () => ({{ ...bg3Game }}) }};
    if (url === '/api/p/bg3/game' && method === 'PUT') {{
      putCalls++;
      Object.assign(bg3Settings, body);
      if (body.export_min_status) bg3Game.export_min_status = body.export_min_status;
      if (body.export_qa_gate) bg3Game.export_qa_gate = body.export_qa_gate;
      if (body.export_mode) bg3Game.export_mode = body.export_mode;
      return {{ ok: true, status: 200, json: async () => ({{ ...bg3Game }}) }};
    }}
    if (url === '/api/p/bg3' && method === 'GET') {{
      return {{ ok: true, status: 200, json: async () => ({{ game_name: 'BG3', source_lang: 'English', target_lang: 'Greek', settings: {{ ...bg3Settings }} }}) }};
    }}
    if (url === '/api/p/bg3/builds') return {{ ok: true, status: 200, json: async () => [] }};
    if (url === '/api/p/bg3/game/export' && method === 'POST') {{
      const id = 'bg3-exp-' + (nextJobId++);
      const problems = ['1 string skipped by QA gate'];
      bg3Game = {{
        ...bg3Game,
        last_export: {{
          at: '2026-12-24T12:00:00',
          counts: {{ translated: 80, reference: 2, source: 0, skipped_status: 1, skipped_qa: 1 }},
          reason: 'manual',
          status: 'warning',
          problems,
        }},
      }};
      jobs.set(id, {{
        status: 'done',
        messages: [],
        result: {{
          status: 'warning',
          counts: {{ translated: 80, skipped_status: 1, skipped_qa: 1 }},
          written_files: ['C:\\\\Games\\\\BG3\\\\English.pak'],
          problems,
          game_updated: true,
        }},
      }});
      return {{ ok: true, status: 200, json: async () => ({{ job: id }}) }};
    }}
    if (url.startsWith('/api/jobs/')) {{
      return {{ ok: true, status: 200, json: async () => jobs.get(url.slice('/api/jobs/'.length)) }};
    }}
    throw new Error('Unexpected fetch: ' + method + ' ' + url);
  }};

  core.state.slug = 'bg3';
  core.state.info = {{ game_name: 'BG3', source_lang: 'English', target_lang: 'Greek', settings: {{ ...bg3Settings }} }};
  await buildMod.buildPage();
  await flush();

  const findSelectByOpt = (val) => mainEl.querySelectorAll('select').find((s) => s.children.some((o) => o.value === val));
  let qaGateSel = findSelectByOpt('block');
  let minStatusSel = findSelectByOpt('checked');
  let exportBtn = findButtons(mainEl, 'Export to the game now')[0];
  let buildBtn = findButtons(mainEl, 'Create standalone build')[0];

  assert(exportBtn.disabled === false && buildBtn.disabled === false, 'both buttons enabled when qa_gate is off');
  assert(core.hasUnsavedChanges() === false, 'clean initially');

  // Switch qa_gate to block -> disables BOTH export and standalone build, shows inline blocked note and unsaved indicator
  setVal(qaGateSel, 'block', 'change');
  assert(exportBtn.disabled === true, 'export button disabled when qa_gate=block');
  assert(buildBtn.disabled === true, 'standalone build button disabled when qa_gate=block');
  assert(mainEl.querySelector('.standalone-qa-blocked').textContent.includes('Blocked by 1 hard QA error'), 'standalone blocked notice shown');
  assert(core.hasUnsavedChanges() === true, 'dirty guard active after changing qa_gate');
  assert(visibleUnsavedCount(mainEl) === 1, 'export card shows Unsaved changes');

  // Switch qa_gate to skip (still unsaved!) and edit folder path -> run manual export choosing "Export to game" (keep draft)
  setVal(qaGateSel, 'skip', 'change');
  assert(exportBtn.disabled === false && buildBtn.disabled === false, 'both buttons re-enabled when qa_gate=skip');
  assert(mainEl.querySelector('.standalone-qa-blocked').textContent === '', 'standalone blocked notice cleared when unblocked');

  const folderInput = mainEl.querySelector('.input-group').querySelector('input');
  setVal(folderInput, 'D:\\\\Draft\\\\BG3', 'input');
  assert(visibleUnsavedCount(mainEl) === 2, 'both folder and export cards show Unsaved changes');

  clearToasts();
  click(exportBtn);
  await flush();
  assert(findButtons(bodyEl, 'Save settings & export').length === 1, 'export dialog offers Save settings & export when dirty');
  click(findButtons(bodyEl, 'Export to game')[0]);
  await flush();

  assert(putCalls === 0, 'choosing Export to game must not auto-save settings');
  // Draft inputs survive post-export refresh
  assert(mainEl.querySelector('.input-group').querySelector('input').value === 'D:\\\\Draft\\\\BG3', 'folder draft must survive BG3 export refresh');
  assert(findSelectByOpt('block').value === 'skip', 'export qa_gate draft must survive BG3 export refresh');
  assert(core.hasUnsavedChanges() === true, 'dirty guard remains active when draft preserved');
  assert(visibleUnsavedCount(mainEl) === 2, 'unsaved indicators remain visible when drafts preserved');

  // BG3 export toast includes skippedNote + game_updated + warn kind, and last.problems banner is rendered
  const bg3Toasts = getToasts();
  assert(bg3Toasts.some((t) => t.className.includes('warn') && t.text.includes('1 skipped by status, 1 skipped by QA') && t.text.includes('The game had been updated: source re-imported.')), 'BG3 export toast must include skippedNote, game_updated, and warn kind');
  assert(mainEl.querySelectorAll('.issue.warning').some((w) => w.textContent.includes('1 string skipped by QA gate')), 'BG3 export card must render persistent last.problems banner');

  // Now run export again and choose "Save settings & export" -> saves export settings, clears export dirty, preserves folder draft
  click(findButtons(mainEl, 'Export to the game now')[0]);
  await flush();
  click(findButtons(bodyEl, 'Save settings & export')[0]);
  await flush();
  assert(putCalls === 1, 'Save settings & export must persist export settings');
  assert(bg3Game.export_qa_gate === 'skip', 'saved qa_gate should be skip');
  assert(mainEl.querySelector('.input-group').querySelector('input').value === 'D:\\\\Draft\\\\BG3', 'folder draft still preserved after Save settings & export');
  assert(visibleUnsavedCount(mainEl) === 1, 'only folder card remains dirty after Save settings & export');
}}

// --- 4. Generic game: missing-folder constraint + QA gate + fonts dirty guard & draft preservation ---
{{
  mainEl.replaceChildren();
  clearToasts();
  core.clearDirtyGuard();
  const genSettings = {{ build_fallback: 'reference', export_min_status: 'translated', export_qa_gate: 'off' }};
  let genGame = {{
    generic: true,
    game_dir: 'D:\\\\Missing\\\\Game',
    game_exists: false,
    engine: {{ id: 'unity', name: 'Unity' }},
    files: [{{ path: 'strings.json', install: 'replace', members: [], strings: 5, exists: false, exported: false, installed: false, backup: false }}],
    export_mode: 'manual',
    export_min_gap: 3,
    export_interval: 15,
    export_min_status: 'translated',
    export_qa_gate: 'off',
    qa_hard_errors: {{
      total: 1,
      by_code: {{ script: 1 }},
      by_min_status: {{ translated: {{ total: 1, by_code: {{ script: 1 }} }} }},
    }},
    last_export: null,
  }};
  let savedReps = {{}};
  fetchHandler = async (url, opts = {{}}) => {{
    const method = opts.method || 'GET';
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/p/gen2/game' && method === 'GET') return {{ ok: true, status: 200, json: async () => ({{ ...genGame }}) }};
    if (url === '/api/p/gen2/builds') return {{ ok: true, status: 200, json: async () => [] }};
    if (url === '/api/p/gen2/fonts' && method === 'GET') {{
      return {{
        ok: true,
        status: 200,
        json: async () => ({{
          script: 'Greek',
          fonts: [{{ key: 'ui.ttf', name: 'UI Font', path: 'ui.ttf', coverage: 0.2 }}],
          library: [{{ id: 'noto', name: 'Noto Sans', style: 'sans', weight: 'regular' }}],
          replacements: {{ ...savedReps }},
        }}),
      }};
    }}
    if (url === '/api/p/gen2/fonts' && method === 'PUT') {{
      savedReps = {{ ...(body.replacements || {{}}) }};
      return {{ ok: true, status: 200, json: async () => ({{ ok: true }}) }};
    }}
    throw new Error('Unexpected fetch: ' + method + ' ' + url);
  }};

  core.state.slug = 'gen2';
  core.state.info = {{ game_name: 'Indie', source_lang: 'English', target_lang: 'Greek', target_code: 'el', settings: {{ ...genSettings }} }};
  await buildMod.buildPage();
  await flush();

  const exportBtn = findButtons(mainEl, 'Export to the game now')[0];
  const buildBtn = findButtons(mainEl, 'Create standalone build')[0];
  const qaGateSel = mainEl.querySelectorAll('select').find((s) => s.children.some((o) => o.value === 'block'));
  const fontSel = mainEl.querySelectorAll('select').find((s) => s.children.some((o) => o.value === 'noto'));

  assert(exportBtn.disabled === true, 'generic export button stays disabled when folder is missing');
  assert(buildBtn.disabled === false, 'standalone build button enabled when qa_gate=off even if folder missing');

  // Block QA gate -> disables standalone build too, export stays disabled with missing-folder title
  setVal(qaGateSel, 'block', 'change');
  assert(exportBtn.disabled === true && exportBtn.title.includes('Save a valid game folder first'), 'missing folder title preserved on generic exportBtn');
  assert(buildBtn.disabled === true, 'standalone build disabled when generic qa_gate=block');

  // Reset qa_gate back to off -> export still disabled (folder missing), standalone enabled, clean again
  setVal(qaGateSel, 'off', 'change');
  assert(exportBtn.disabled === true, 'generic export stays disabled when folder missing after unblocking QA gate');
  assert(buildBtn.disabled === false, 'standalone build re-enabled when qa_gate=off');
  assert(core.hasUnsavedChanges() === false, 'dirty guard clears when reverted to saved value');

  // Change font replacement dropdown -> dirty guard active + Unsaved changes indicator shown, cleared on save
  setVal(fontSel, 'noto', 'change');
  assert(core.hasUnsavedChanges() === true, 'font dropdown change must activate dirty guard');
  assert(visibleUnsavedCount(mainEl) === 1, 'fonts card shows Unsaved changes indicator');

  click(findButtons(mainEl, 'Save font choices')[0]);
  await flush();
  assert(core.hasUnsavedChanges() === false, 'saving font choices clears dirty guard');
  assert(visibleUnsavedCount(mainEl) === 0, 'saving font choices clears Unsaved changes indicator');
}}

for (const id of activeTimers) clearTimeout(id);
console.log('QA_DIRTY_BG3_OK');
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "QA_DIRTY_BG3_OK" in proc.stdout

