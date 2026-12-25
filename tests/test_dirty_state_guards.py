"""Unit and contract tests for the shared dirty-state guard registry and SPA wiring."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC_DIR = Path(__file__).resolve().parent.parent / "localie" / "server" / "static"


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def test_static_js_modules_pass_syntax_check() -> None:
    node = _require_node()
    js_files = [STATIC_DIR / "app.js", *sorted((STATIC_DIR / "js").glob("*.js"))]
    assert js_files
    for path in js_files:
        proc = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=path.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert proc.returncode == 0, f"Syntax error in {path.name}: {proc.stderr}"


def test_core_dirty_guard_registry_and_beforeunload() -> None:
    node = _require_node()
    core_url = (STATIC_DIR / "js" / "core.js").as_uri()
    script = f"""
const listeners = new Map();
globalThis.Node = class Node {{}};
globalThis.HTMLElement = class HTMLElement extends globalThis.Node {{}};
globalThis.localStorage = {{ getItem: () => null, setItem: () => {{}} }};
globalThis.document = {{
  querySelector: () => null,
  activeElement: null,
  body: {{ append: () => {{}} }},
  createElement: () => ({{
    setAttribute: () => {{}},
    addEventListener: () => {{}},
    append: () => {{}},
    replaceChildren: () => {{}},
    showModal: () => {{}},
    close: () => {{}},
    remove: () => {{}},
    focus: () => {{}},
    querySelectorAll: () => [],
    style: {{}},
  }}),
  createTextNode: (t) => ({{ textContent: t }}),
  documentElement: {{ dataset: {{}} }},
}};
globalThis.window = {{
  addEventListener: (ev, fn) => {{
    if (!listeners.has(ev)) listeners.set(ev, []);
    listeners.get(ev).push(fn);
  }},
}};

const core = await import({json.dumps(core_url)});
const results = {{}};

results.beforeunloadListeners = (listeners.get('beforeunload') || []).length;
results.initialDirty = core.hasUnsavedChanges();

// Clean beforeunload does not preventDefault
let prevented = false;
let returnVal = undefined;
for (const fn of listeners.get('beforeunload') || []) {{
  fn({{ preventDefault: () => {{ prevented = true; }}, set returnValue(v) {{ returnVal = v; }} }});
}}
results.cleanPrevented = prevented;

// Register dirty guard
let dirty = false;
let saving = false;
const unregister = core.registerDirtyGuard({{
  isDirty: () => dirty,
  isSaving: () => saving,
}});
results.registeredClean = core.hasUnsavedChanges();
results.cleanConfirmImmediate = await core.confirmDiscardChanges();

dirty = true;
results.dirtyActive = core.hasUnsavedChanges();

prevented = false;
returnVal = undefined;
for (const fn of listeners.get('beforeunload') || []) {{
  fn({{ preventDefault: () => {{ prevented = true; }}, set returnValue(v) {{ returnVal = v; }} }});
}}
results.dirtyPrevented = prevented;
results.dirtyReturnVal = returnVal;

// isSaving also activates guard
dirty = false;
saving = true;
results.savingActive = core.hasUnsavedChanges();

// Stale unregister does not clear a newer guard
const unregister2 = core.registerDirtyGuard(() => true);
unregister();
results.newerGuardPreserved = core.hasUnsavedChanges();

// clearDirtyGuard clears active guard
core.clearDirtyGuard();
results.clearedGuard = core.hasUnsavedChanges();
unregister2();

console.log(JSON.stringify(results));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"Node test failed: {proc.stderr}"
    data = json.loads(proc.stdout.strip())
    assert data["beforeunloadListeners"] == 1
    assert data["initialDirty"] is False
    assert data["cleanPrevented"] is False
    assert data["registeredClean"] is False
    assert data["cleanConfirmImmediate"] is True
    assert data["dirtyActive"] is True
    assert data["dirtyPrevented"] is True
    assert data["dirtyReturnVal"] == ""
    assert data["savingActive"] is True
    assert data["newerGuardPreserved"] is True
    assert data["clearedGuard"] is False


def test_modal_on_before_close_hook() -> None:
    node = _require_node()
    core_url = (STATIC_DIR / "js" / "core.js").as_uri()
    script = f"""
class FakeNode {{
  constructor(tag = '') {{
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = {{}};
    this.listeners = new Map();
    this.style = {{}};
    this.dataset = {{}};
    this.open = false;
    this.isConnected = false;
    this.classList = {{
      _set: new Set(),
      add: (...c) => c.forEach((x) => this.classList._set.add(x)),
      remove: (...c) => c.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    }};
  }}
  get childElementCount() {{ return this.children.length; }}
  setAttribute(k, v) {{
    this.attributes[k] = String(v);
    if (k === 'class') {{
      this.classList._set = new Set(String(v).split(/\\s+/).filter(Boolean));
    }}
  }}
  getAttribute(k) {{ return this.attributes[k] ?? null; }}
  hasAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attributes, k); }}
  addEventListener(ev, fn) {{
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }}
  dispatchEvent(ev) {{
    for (const fn of this.listeners.get(ev.type) || []) fn(ev);
  }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (n && typeof n === 'object') {{
        n.parentNode = this;
        n.isConnected = this.isConnected;
        this.children.push(n);
      }}
    }}
  }}
  replaceChildren(...nodes) {{
    this.children = [];
    this.append(...nodes);
  }}
  remove() {{
    this.isConnected = false;
    if (this.parentNode) {{
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      this.parentNode = null;
    }}
  }}
  showModal() {{ this.open = true; }}
  close() {{
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent({{ type: 'close' }});
  }}
  focus() {{ globalThis.document.activeElement = this; }}
  getBoundingClientRect() {{ return {{ left: 100, right: 400, top: 100, bottom: 400 }}; }}
  querySelector(sel) {{
    const all = this.querySelectorAll(sel);
    return all[0] || null;
  }}
  querySelectorAll(sel) {{
    const out = [];
    const visit = (el) => {{
      for (const c of el.children || []) {{
        if (sel === '#toasts' && c.attributes?.id === 'toasts') out.push(c);
        else if (sel === 'button[aria-label="Close modal"]' && c.tagName === 'BUTTON' && c.attributes?.['aria-label'] === 'Close modal') out.push(c);
        else if (sel.includes('button') && c.tagName === 'BUTTON') out.push(c);
        visit(c);
      }}
    }};
    visit(this);
    return out;
  }}
  contains(node) {{
    let cur = node;
    while (cur) {{
      if (cur === this) return true;
      cur = cur.parentNode;
    }}
    return false;
  }}
}}

class FakeHTMLElement extends FakeNode {{}}
globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeHTMLElement;
globalThis.localStorage = {{ getItem: () => null, setItem: () => {{}} }};

const body = new FakeHTMLElement('body');
body.isConnected = true;
globalThis.document = {{
  body,
  activeElement: null,
  querySelector: (sel) => body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  createElement: (tag) => new FakeHTMLElement(tag),
  createTextNode: (t) => ({{ textContent: t }}),
  documentElement: {{ dataset: {{}} }},
}};
globalThis.window = {{ addEventListener: () => {{}} }};

const core = await import({json.dumps(core_url)});
const tick = () => new Promise((r) => setTimeout(r, 10));

// 1. Backward compatibility: modal without onBeforeClose closes immediately on Close button.
let compatClosed = false;
core.modal('Compat', core.h('div', {{}}, 'Hello'), [], {{ onClose: () => {{ compatClosed = true; }} }});
const compatDlg = body.children[body.children.length - 1];
const compatCloseBtn = compatDlg.querySelector('button[aria-label="Close modal"]');
compatCloseBtn.dispatchEvent({{ type: 'click' }});
const compatResult = {{ open: compatDlg.open, closed: compatClosed }};

// 2. Async onBeforeClose returning false blocks Close button, backdrop click, Escape, and cancel.
const reasons = [];
let allowClose = false;
let guardedClosed = false;
let pendingResolve = null;
const closeFn = core.modal('Guarded', core.h('div', {{}}, 'Draft'), [], {{
  onBeforeClose: (reason) => {{
    reasons.push(reason);
    if (reason === 'reentrant') {{
      return new Promise((r) => {{ pendingResolve = r; }});
    }}
    return Promise.resolve(allowClose);
  }},
  onClose: () => {{ guardedClosed = true; }},
}});
const dlg = body.children[body.children.length - 1];
const closeBtn = dlg.querySelector('button[aria-label="Close modal"]');

closeBtn.dispatchEvent({{ type: 'click' }});
await tick();
const afterCloseBtnBlocked = {{ open: dlg.open, closed: guardedClosed }};

dlg.dispatchEvent({{ type: 'pointerdown', target: dlg }});
dlg.dispatchEvent({{ type: 'click', target: dlg, clientX: 10, clientY: 10 }});
await tick();
const afterBackdropBlocked = {{ open: dlg.open, closed: guardedClosed }};

let escPrevented = false;
dlg.dispatchEvent({{ type: 'keydown', key: 'Escape', preventDefault: () => {{ escPrevented = true; }} }});
await tick();
const afterEscBlocked = {{ open: dlg.open, closed: guardedClosed, escPrevented }};

let cancelPrevented = false;
dlg.dispatchEvent({{ type: 'cancel', preventDefault: () => {{ cancelPrevented = true; }} }});
await tick();
const afterCancelBlocked = {{ open: dlg.open, closed: guardedClosed, cancelPrevented }};

// 3. Returning true allows close.
allowClose = true;
closeBtn.dispatchEvent({{ type: 'click' }});
await tick();
const afterAllowed = {{ open: dlg.open, closed: guardedClosed }};

// 4. Programmatic close() bypasses onBeforeClose.
let progBeforeCloseCalls = 0;
let progClosed = false;
const progClose = core.modal('Programmatic', core.h('div', {{}}, 'Text'), [], {{
  onBeforeClose: () => {{ progBeforeCloseCalls += 1; return false; }},
  onClose: () => {{ progClosed = true; }},
}});
progClose();

// 5. Re-entrancy guard prevents duplicate onBeforeClose calls while pending.
let reentrantCalls = 0;
let resolvePending;
core.modal('Reentrant', core.h('div', {{}}, 'Text'), [], {{
  onBeforeClose: () => {{
    reentrantCalls += 1;
    return new Promise((r) => {{ resolvePending = r; }});
  }},
}});
const reDlg = body.children[body.children.length - 1];
const reBtn = reDlg.querySelector('button[aria-label="Close modal"]');
reBtn.dispatchEvent({{ type: 'click' }});
reBtn.dispatchEvent({{ type: 'click' }});
resolvePending(true);
await tick();

console.log(JSON.stringify({{
  compatResult,
  reasons,
  afterCloseBtnBlocked,
  afterBackdropBlocked,
  afterEscBlocked,
  afterCancelBlocked,
  afterAllowed,
  progBeforeCloseCalls,
  progClosed,
  reentrantCalls,
  reentrantClosed: !reDlg.open,
}}));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"Node test failed: {proc.stderr}"
    data = json.loads(proc.stdout.strip())
    assert data["compatResult"] == {"open": False, "closed": True}
    assert data["reasons"] == ["close-button", "backdrop", "escape", "cancel", "close-button"]
    assert data["afterCloseBtnBlocked"] == {"open": True, "closed": False}
    assert data["afterBackdropBlocked"] == {"open": True, "closed": False}
    assert data["afterEscBlocked"] == {"open": True, "closed": False, "escPrevented": True}
    assert data["afterCancelBlocked"] == {"open": True, "closed": False, "cancelPrevented": True}
    assert data["afterAllowed"] == {"open": False, "closed": True}
    assert data["progBeforeCloseCalls"] == 0
    assert data["progClosed"] is True
    assert data["reentrantCalls"] == 1
    assert data["reentrantClosed"] is True


def test_app_route_refresh_and_sibling_lang_select_guard() -> None:
    node = _require_node()
    app_url = (STATIC_DIR / "app.js").as_uri()
    core_url = (STATIC_DIR / "js" / "core.js").as_uri()

    # Contract check on overview.js: uses state.onRouteRefresh instead of synthetic HashChangeEvent.
    overview_src = (STATIC_DIR / "js" / "overview.js").read_text(encoding="utf-8")
    assert "state.onRouteRefresh?.()" in overview_src
    assert "new HashChangeEvent" not in overview_src

    script = f"""
class FakeNode {{
  constructor(tag = '') {{
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = {{}};
    this.listeners = new Map();
    this.style = {{}};
    this.dataset = {{}};
    this.open = false;
    this.isConnected = false;
    this._value = '';
    this.textContent = '';
    this.classList = {{
      _set: new Set(),
      add: (...c) => c.forEach((x) => this.classList._set.add(x)),
      remove: (...c) => c.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    }};
  }}
  get value() {{ return this._value; }}
  set value(v) {{ this._value = String(v ?? ''); }}
  get id() {{ return this.attributes.id || ''; }}
  set id(v) {{ this.attributes.id = String(v); }}
  get childElementCount() {{ return this.children.length; }}
  setAttribute(k, v) {{
    this.attributes[k] = String(v);
    if (k === 'class') this.classList._set = new Set(String(v).split(/\\s+/).filter(Boolean));
    if (k === 'value') this._value = String(v);
  }}
  getAttribute(k) {{ return this.attributes[k] ?? null; }}
  hasAttribute(k) {{ return Object.prototype.hasOwnProperty.call(this.attributes, k); }}
  addEventListener(ev, fn) {{
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }}
  dispatchEvent(ev) {{
    for (const fn of this.listeners.get(ev.type) || []) fn(ev);
  }}
  append(...nodes) {{
    for (const n of nodes) {{
      if (n && typeof n === 'object') {{
        n.parentNode = this;
        n.isConnected = this.isConnected;
        this.children.push(n);
        if (this.tagName === 'SELECT' && n.tagName === 'OPTION' && n.selected) {{
          this._value = n.value;
        }}
      }}
    }}
  }}
  replaceChildren(...nodes) {{
    this.children = [];
    this.append(...nodes);
  }}
  remove() {{
    this.isConnected = false;
    if (this.parentNode) {{
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      this.parentNode = null;
    }}
  }}
  showModal() {{ this.open = true; }}
  close() {{
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent({{ type: 'close' }});
  }}
  focus() {{ globalThis.document.activeElement = this; }}
  getBoundingClientRect() {{ return {{ left: 0, right: 300, top: 0, bottom: 300 }}; }}
  querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
  querySelectorAll(sel) {{
    const out = [];
    const match = (el, s) => {{
      if (s.startsWith('#')) return el.attributes?.id === s.slice(1);
      if (s === 'select') return el.tagName === 'SELECT';
      if (s === 'button') return el.tagName === 'BUTTON';
      if (s === 'dialog') return el.tagName === 'DIALOG';
      return false;
    }};
    const parts = sel.trim().split(/\\s+/);
    const visit = (el, idx) => {{
      for (const c of el.children || []) {{
        if (match(c, parts[idx])) {{
          if (idx === parts.length - 1) out.push(c);
          else visit(c, idx + 1);
        }}
        visit(c, idx);
      }}
    }};
    visit(this, 0);
    return out;
  }}
  contains(node) {{
    let cur = node;
    while (cur) {{
      if (cur === this) return true;
      cur = cur.parentNode;
    }}
    return false;
  }}
}}

class FakeHTMLElement extends FakeNode {{}}
globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeHTMLElement;
globalThis.localStorage = {{ getItem: () => null, setItem: () => {{}} }};
globalThis.EventSource = class EventSource {{
  constructor() {{}}
  addEventListener() {{}}
  close() {{}}
}};

const body = new FakeHTMLElement('body');
body.isConnected = true;
const mk = (id, tag = 'div') => {{
  const el = new FakeHTMLElement(tag);
  el.setAttribute('id', id);
  body.append(el);
  return el;
}};
mk('main');
mk('sidebar');
mk('project-switch');
mk('lang-switch');
mk('nav');
mk('tools');
mk('theme-switch');
mk('live-pill');

globalThis.document = {{
  body,
  activeElement: null,
  querySelector: (sel) => body.querySelector(sel),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  createElement: (tag) => new FakeHTMLElement(tag),
  createElementNS: (_ns, tag) => new FakeHTMLElement(tag),
  createTextNode: (t) => ({{ textContent: t }}),
  documentElement: {{ dataset: {{}} }},
}};

const winListeners = new Map();
globalThis.location = {{ hash: '#/p/game-fr/overview', href: 'http://127.0.0.1/#/p/game-fr/overview' }};
globalThis.history = {{
  replaceState: (_s, _t, url) => {{
    globalThis.location.hash = url;
    globalThis.location.href = 'http://127.0.0.1/' + url;
  }},
}};
globalThis.window = {{
  addEventListener: (ev, fn) => {{
    if (!winListeners.has(ev)) winListeners.set(ev, []);
    winListeners.get(ev).push(fn);
  }},
  matchMedia: () => ({{ matches: false, addEventListener: () => {{}} }}),
}};

let projectFetches = 0;
const makeProjectInfo = (slug, lang, code) => ({{
  slug,
  name: `Game (${{lang}})`,
  game: 'generic',
  game_group: 'rpg',
  source_lang: 'English',
  target_lang: lang,
  target_code: code,
  stats: {{
    total: 10,
    percent: 50,
    flagged: 0,
    by_status: {{ translated: 5, new: 5 }},
    by_kind: {{}},
    glossary: {{ approved: 1, proposed: 0 }},
    tasks: {{ open: 0 }},
  }},
  kind_labels: {{}},
  runner: {{ running: false }},
}});
const projectsList = [
  makeProjectInfo('game-fr', 'French', 'fr'),
  makeProjectInfo('game-de', 'German', 'de'),
];

globalThis.fetch = async (url) => {{
  const path = String(url);
  let data = {{}};
  if (path.endsWith('/meta')) data = {{ workspace_glossary_count: 0 }};
  else if (path.endsWith('/doctor')) data = {{ engines: [] }};
  else if (path.endsWith('/projects')) data = projectsList;
  else if (path.endsWith('/p/game-fr')) {{ projectFetches += 1; data = projectsList[0]; }}
  else if (path.endsWith('/p/game-de')) {{ projectFetches += 1; data = projectsList[1]; }}
  else if (path.includes('/sections')) data = {{ sections: [] }};
  return {{
    ok: true,
    status: 200,
    headers: {{ get: () => 'application/json' }},
    json: async () => data,
    text: async () => JSON.stringify(data),
  }};
}};

const core = await import({json.dumps(core_url)});
await import({json.dumps(app_url)});
const tick = () => new Promise((r) => setTimeout(r, 25));
await tick();

const initialFetches = projectFetches;
const hasOnRouteRefresh = typeof core.state.onRouteRefresh === 'function';
await core.state.onRouteRefresh();
await tick();
const afterRouteRefreshFetches = projectFetches;

// Dirty guard active: changing #sibling-lang-select and cancelling resets select and keeps hash.
core.registerDirtyGuard(() => true);
const langSel = body.querySelector('#sibling-lang-select');
langSel.value = 'game-de';
langSel.dispatchEvent({{ type: 'change', target: langSel }});
await tick();

// Cancel the open confirmDialog
const dialogs1 = body.querySelectorAll('dialog');
const cancelBtn1 = dialogs1[dialogs1.length - 1].querySelectorAll('button').find((b) => b.textContent === 'Stay' || b.children.some((c) => c.textContent === 'Stay'));
cancelBtn1.dispatchEvent({{ type: 'click' }});
await tick();

const afterLangCancelHash = globalThis.location.hash;
const afterLangCancelVal = langSel.value;

// Hashchange while dirty and cancelling calls restoreHash -> syncProjectSwitch, resetting both selects.
const projSel = body.querySelector('#project-switch select');
projSel.value = 'game-de';
langSel.value = 'game-de';
globalThis.location.hash = '#/p/game-de/overview';
for (const fn of winListeners.get('hashchange') || []) {{
  fn({{ oldURL: 'http://127.0.0.1/#/p/game-fr/overview' }});
}}
await tick();
const dialogs2 = body.querySelectorAll('dialog');
const cancelBtn2 = dialogs2[dialogs2.length - 1].querySelectorAll('button').find((b) => b.textContent === 'Stay' || b.children.some((c) => c.textContent === 'Stay'));
cancelBtn2.dispatchEvent({{ type: 'click' }});
await tick();

const afterHashCancelHash = globalThis.location.hash;
const afterHashCancelProjVal = projSel.value;
const afterHashCancelLangVal = langSel.value;

// Confirming #sibling-lang-select navigates to target language.
langSel.value = 'game-de';
langSel.dispatchEvent({{ type: 'change', target: langSel }});
await tick();
const dialogs3 = body.querySelectorAll('dialog');
const confirmBtn3 = dialogs3[dialogs3.length - 1].querySelectorAll('button').find((b) => b.textContent === 'Discard changes' || b.children.some((c) => c.textContent === 'Discard changes'));
confirmBtn3.dispatchEvent({{ type: 'click' }});
await tick();
const afterLangConfirmHash = globalThis.location.hash;

core.disconnectEvents();
core.state.timers.forEach(clearInterval);
core.state.timers = [];

console.log(JSON.stringify({{
  initialFetches,
  hasOnRouteRefresh,
  afterRouteRefreshFetches,
  afterLangCancelHash,
  afterLangCancelVal,
  afterHashCancelHash,
  afterHashCancelProjVal,
  afterHashCancelLangVal,
  afterLangConfirmHash,
}}));
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"Node test failed: {proc.stderr}"
    data = json.loads(proc.stdout.strip())
    assert data["hasOnRouteRefresh"] is True
    assert data["afterRouteRefreshFetches"] > data["initialFetches"]
    assert data["afterLangCancelHash"] == "#/p/game-fr/overview"
    assert data["afterLangCancelVal"] == "game-fr"
    assert data["afterHashCancelHash"] == "#/p/game-fr/overview"
    assert data["afterHashCancelProjVal"] == "game-fr"
    assert data["afterHashCancelLangVal"] == "game-fr"
    assert data["afterLangConfirmHash"] == "#/p/game-de/overview"


def test_strings_guarded_refresh_and_ai_apply_contracts() -> None:
    strings_src = (STATIC_DIR / "js" / "strings.js").read_text(encoding="utf-8")

    # No bulk handler may silently swallow errors or call open(selected) without guarded refresh.
    assert "open(selected).catch(() => {})" not in strings_src
    assert "onAdded: () => open(u.id).catch(fail)" not in strings_src

    # Guarded refresh helper exists and checks dirty state, prompts, warns on cancel, and force-reloads with fail().
    assert "async function refreshOpenEditor(" in strings_src
    assert "if (editorDirtyCheck())" in strings_src
    assert "await confirmDiscardEditor(actionDesc)" in strings_src
    assert "toast(keptDraftMessage, 'warn')" in strings_src
    assert "await open(id, { force: true })" in strings_src

    # All 6 bulk handlers + openEditorAddTerm invoke refreshOpenEditor.
    assert strings_src.count("await refreshOpenEditor();") == 6
    assert "onAdded: () => refreshOpenEditor(u.id," in strings_src

    # AI suggestion Apply checks singular, plural, and feminine dirty state before overwriting.
    assert "const isAnyTargetDirty = () => (isPlural ? pluralState() !== origPlurals : ta.value !== origTarget) || taF.value !== origTargetF;" in strings_src
    assert "if (isAnyTargetDirty())" in strings_src
    assert "await confirmReplaceTarget(" in strings_src


def test_agents_open_task_error_and_dirty_guards() -> None:
    agents_src = (STATIC_DIR / "js" / "agents.js").read_text(encoding="utf-8")

    # Task fetch is wrapped in try/catch with fail(e).
    assert "d = await api(`/p/${slug}/tasks/${id}`);" in agents_src
    assert "fail(e);" in agents_src

    # Dirty checks guard both tab switching and modal close via onBeforeClose.
    assert "activeTa.value !== (d.files[currentName] ?? '')" in agents_src
    assert "confirmDiscardFile('Switching tabs will discard them.')" in agents_src
    assert "onBeforeClose: () => confirmDiscardFile('Closing this task will discard them.')" in agents_src

