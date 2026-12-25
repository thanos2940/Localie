"""Regression tests for TM & interchange UI layout, upload busy state, modals, and error recovery."""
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


def test_tm_js_passes_syntax_check() -> None:
    node = _require_node()
    tm_js = STATIC_DIR / "js" / "tm.js"
    proc = subprocess.run(
        [node, "--input-type=module", "--check"],
        input=tm_js.read_bytes(),
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Syntax error in tm.js: {proc.stderr.decode('utf-8', errors='replace')}"
    )


def test_tm_ui_interchange_columns_busy_state_modals_select_all_and_retry() -> None:
    node = _require_node()
    tm_url = (STATIC_DIR / "js" / "tm.js").as_uri()
    core_url = (STATIC_DIR / "js" / "core.js").as_uri()

    script = f"""
class FakeNode {{
  constructor(tag) {{
    this.tagName = tag.toUpperCase();
    this.tag = tag.toLowerCase();
    this.attrs = {{}};
    this.className = '';
    this.style = {{}};
    this.children = [];
    this.listeners = new Map();
    this.dataset = {{}};
    this.parentNode = null;
    this.isConnected = true;
    this.disabled = false;
    this.checked = false;
    this.indeterminate = false;
    this.value = '';
    this.open = false;
    this.files = [];
    this._text = '';
  }}

  get childElementCount() {{
    return this.children.filter((c) => c instanceof FakeNode).length;
  }}

  get textContent() {{
    if (!this.children.length) return this._text;
    return this.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join('');
  }}

  set textContent(v) {{
    this.children = [];
    this._text = v == null ? '' : String(v);
  }}

  setAttribute(k, v) {{
    this.attrs[k] = String(v);
    if (k === 'class') this.className = String(v);
    if (k === 'disabled') this.disabled = true;
  }}

  getAttribute(k) {{
    if (k === 'class') return this.className;
    return this.attrs[k] ?? null;
  }}

  hasAttribute(k) {{
    if (k === 'disabled') return Boolean(this.disabled);
    return Object.prototype.hasOwnProperty.call(this.attrs, k);
  }}

  append(...items) {{
    for (const item of items) {{
      if (item == null || item === false) continue;
      if (typeof item === 'string') {{
        this.children.push(item);
      }} else {{
        item.parentNode = this;
        this.children.push(item);
      }}
    }}
  }}

  replaceChildren(...items) {{
    this.children = [];
    this._text = '';
    this.append(...items);
  }}

  addEventListener(ev, fn) {{
    if (!this.listeners.has(ev)) this.listeners.set(ev, []);
    this.listeners.get(ev).push(fn);
  }}

  dispatch(ev, eventObj = {{}}) {{
    const e = {{ target: this, preventDefault: () => {{}}, ...eventObj }};
    if (typeof this['on' + ev] === 'function') this['on' + ev](e);
    for (const fn of this.listeners.get(ev) || []) fn(e);
  }}

  click() {{
    if (this.disabled) return;
    this.dispatch('click');
  }}

  showModal() {{
    this.open = true;
  }}

  close() {{
    if (!this.open) return;
    this.open = false;
    this.dispatch('close');
  }}

  remove() {{
    if (this.parentNode) {{
      this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
      this.parentNode = null;
    }}
  }}

  focus() {{}}

  contains(node) {{
    if (node === this) return true;
    for (const c of this.children) {{
      if (c instanceof FakeNode && c.contains(node)) return true;
    }}
    return false;
  }}

  querySelectorAll(sel) {{
    const out = [];
    const match = (el) => {{
      let s = sel;
      if (s.endsWith('[open]')) {{
        if (!el.open) return false;
        s = s.slice(0, -6);
      }}
      if (s.startsWith('.')) {{
        const cls = s.slice(1);
        return (el.className || '').split(/\\s+/).includes(cls);
      }}
      if (s.startsWith('#')) {{
        return el.id === s.slice(1) || el.attrs.id === s.slice(1);
      }}
      if (s.includes('.')) {{
        const [tag, cls] = s.split('.');
        return el.tag === tag.toLowerCase() && (el.className || '').split(/\\s+/).includes(cls);
      }}
      return el.tag === s.toLowerCase();
    }};
    const walk = (node) => {{
      for (const c of node.children) {{
        if (!(c instanceof FakeNode)) continue;
        if (match(c)) out.push(c);
        walk(c);
      }}
    }};
    walk(this);
    return out;
  }}

  querySelector(sel) {{
    return this.querySelectorAll(sel)[0] || null;
  }}
}}

globalThis.Node = FakeNode;
globalThis.HTMLElement = FakeNode;
globalThis.localStorage = {{ getItem: () => null, setItem: () => {{}} }};
globalThis.FormData = class FormData {{
  constructor() {{ this.entries = []; }}
  append(k, v) {{ this.entries.push([k, v]); }}
}};

const mainEl = new FakeNode('main');
mainEl.id = 'main';
const toastsEl = new FakeNode('div');
toastsEl.id = 'toasts';
const bodyEl = new FakeNode('body');
bodyEl.append(mainEl, toastsEl);

globalThis.document = {{
  activeElement: null,
  body: bodyEl,
  documentElement: {{ dataset: {{}} }},
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: (t) => String(t),
  querySelectorAll: (sel) => bodyEl.querySelectorAll(sel),
  querySelector: (sel) => {{
    if (sel === '#main') return mainEl;
    if (sel === '#toasts') return toastsEl;
    if (sel === 'meta[name="localie-token"]') return {{ content: 'test-token' }};
    return bodyEl.querySelector(sel);
  }},
}};

globalThis.window = {{
  addEventListener: () => {{}},
  location: {{ hash: '#/p/demo/tm' }},
}};

const tmPayload = {{
  source_lang: 'English',
  source_code: 'en',
  target_lang: 'Greek',
  target_code: 'el',
  total_segments: 2,
  share_tm: true,
  auto_pretranslate_tm: true,
  projects: [{{ name: 'Chronicles of Elara', count: 2, is_current: true }}],
}};

let tmLoadAttempts = 0;
let failFirstTmLoad = true;
let uploadDeferred = null;
let uploadShouldFail = false;
let pretranslatePayload = null;
const pretranslateRequests = [];

function jsonResponse(data, status = 200) {{
  return {{
    ok: status >= 200 && status < 300,
    status,
    headers: {{ get: () => 'application/json' }},
    json: async () => data,
    text: async () => JSON.stringify(data),
  }};
}}

globalThis.fetch = async (url, opts = {{}}) => {{
  const method = (opts.method || 'GET').toUpperCase();
  if (url === '/api/p/demo/tm' && method === 'GET') {{
    tmLoadAttempts += 1;
    if (failFirstTmLoad && tmLoadAttempts === 1) {{
      return jsonResponse({{ error: 'TM unavailable' }}, 500);
    }}
    return jsonResponse(tmPayload);
  }}
  if (url === '/api/p/demo/tm/settings' && method === 'PUT') {{
    const body = JSON.parse(opts.body);
    Object.assign(tmPayload, body);
    return jsonResponse(tmPayload);
  }}
  if (url === '/api/p/demo/tm/import' && method === 'POST') {{
    if (uploadDeferred) {{
      await uploadDeferred.promise;
    }}
    if (uploadShouldFail) {{
      return jsonResponse({{ error: 'Bad TMX XML' }}, 400);
    }}
    return jsonResponse({{
      imported: 3,
      new: 2,
      matched: 1,
      invalid: 0,
      skipped: 0,
      preview: [{{ source: 'Hello', old_target: '', new_target: 'Γεια', action: 'new' }}],
    }});
  }}
  if (url === '/api/p/demo/tm/pretranslate' && method === 'POST') {{
    const body = JSON.parse(opts.body);
    pretranslateRequests.push(body);
    if (body.dry_run) {{
      return jsonResponse(pretranslatePayload);
    }}
    return jsonResponse({{ updated: 1, invalid: 0 }});
  }}
  if (url === '/api/p/demo' && method === 'GET') {{
    return jsonResponse({{ name: 'Chronicles of Elara', settings: {{}} }});
  }}
  throw new Error(`Unexpected fetch: ${{method}} ${{url}}`);
}};

const core = await import({json.dumps(core_url)});
const {{ tmPage }} = await import({json.dumps(tm_url)});

core.state.slug = 'demo';
core.state.info = {{ name: 'Chronicles of Elara', settings: {{ share_tm: true, auto_pretranslate_tm: true }} }};

const flush = () => new Promise((r) => setTimeout(r, 0));

await tmPage();
await flush();

const results = {{}};

// 1. Project string interchange column split
const grid = mainEl.querySelector('.interchange-grid');
const cols = grid ? grid.querySelectorAll('.interchange-col') : [];
results.interchangeColCount = cols.length;
results.leftColText = cols[0] ? cols[0].textContent : '';
results.rightColText = cols[1] ? cols[1].textContent : '';
results.leftHasFormatSeg = Boolean(cols[0] && cols[0].querySelector('.format-seg'));
results.rightHasFormatSeg = Boolean(cols[1] && cols[1].querySelector('.format-seg'));
results.leftButtons = cols[0] ? cols[0].querySelectorAll('button').map((b) => b.textContent) : [];
results.rightButtons = cols[1] ? cols[1].querySelectorAll('button').map((b) => b.textContent) : [];

// 2. loadTm error recovery & Retry button
const sharedCard = mainEl.querySelectorAll('.card')[0];
results.errorText = sharedCard.textContent;
const retryBtn = sharedCard.querySelectorAll('button').find((b) => b.textContent === 'Retry');
results.hasRetryBtn = Boolean(retryBtn);

retryBtn.click();
results.loadingAfterRetryClick = sharedCard.textContent.includes('Loading workspace TM');
await flush();
results.loadedAfterRetry = sharedCard.textContent.includes('English → Greek · 2 segments');
results.tmLoadAttempts = tmLoadAttempts;

// 3. TMX upload busy state (including mid-upload renderCard) & modal footer
const findImportTmxBtn = () => sharedCard.querySelectorAll('button').find((b) => b.textContent.includes('TMX'));
const tmxInput = sharedCard.querySelectorAll('input').find((i) => i.attrs.type === 'file');

let resolveUpload;
uploadDeferred = {{ promise: new Promise((r) => {{ resolveUpload = r; }}) }};
tmxInput.files = [{{ name: 'shared.tmx' }}];
tmxInput.dispatch('change');

const busyBtnBeforeRerender = findImportTmxBtn();
results.tmxBusyDisabled = busyBtnBeforeRerender.disabled;
results.tmxBusyLabel = busyBtnBeforeRerender.textContent;

// Trigger renderCard() mid-upload via share_tm checkbox toggle
const shareCb = sharedCard.querySelectorAll('input').find((i) => i.attrs.type === 'checkbox');
shareCb.checked = false;
shareCb.dispatch('change');
await flush();

const busyBtnAfterRerender = findImportTmxBtn();
results.tmxBusyPreservedAfterRerender = busyBtnAfterRerender.disabled && busyBtnAfterRerender.textContent === 'Parsing TMX…';

resolveUpload();
await flush();

const restoredBtnAfterSuccess = findImportTmxBtn();
results.tmxRestoredAfterSuccess = !restoredBtnAfterSuccess.disabled && restoredBtnAfterSuccess.textContent === 'Import TMX…';

// Inspect openTmxImportModal structure
const tmxDlg = bodyEl.querySelector('dialog');
const tmxHeader = tmxDlg ? tmxDlg.querySelector('header') : null;
const tmxFooter = tmxDlg ? tmxDlg.querySelector('footer') : null;
results.tmxModalHeaderHasApply = Boolean(tmxHeader && tmxHeader.textContent.includes('Load 3 segments into TM'));
results.tmxModalFooterText = tmxFooter ? tmxFooter.textContent : '';
const tmxCancelBtn = tmxFooter ? tmxFooter.querySelectorAll('button').find((b) => b.textContent === 'Cancel') : null;
results.tmxModalHasCancel = Boolean(tmxCancelBtn);
tmxCancelBtn.click();
results.tmxModalClosedByCancel = !bodyEl.querySelector('dialog');

// Failed TMX upload still restores button in finally
uploadDeferred = null;
uploadShouldFail = true;
tmxInput.files = [{{ name: 'broken.tmx' }}];
tmxInput.dispatch('change');
await flush();
const restoredBtnAfterError = findImportTmxBtn();
results.tmxRestoredAfterError = !restoredBtnAfterError.disabled && restoredBtnAfterError.textContent === 'Import TMX…';

// 4. openProjectPretranslateModal Select All checkbox synchronization
pretranslatePayload = {{
  matched: 3,
  valid: 2,
  invalid: 1,
  skipped_locked: 0,
  rows: [
    {{ id: 101, source: 'Play', before: '', after: 'Παίξε', source_project: 'Core', has_error: false, issues: [] }},
    {{ id: 102, source: 'Quit', before: '', after: 'Έξοδος', source_project: 'Core', has_error: false, issues: [] }},
    {{ id: 103, source: 'Hi {{name}}', before: '', after: 'Γεια', source_project: 'Core', has_error: true, issues: [{{ level: 'error', msg: 'Missing placeholder' }}] }},
  ],
}};

const preBtn = sharedCard.querySelectorAll('button').find((b) => b.textContent.includes('Pre-translate'));
preBtn.click();
await flush();

const preDlg = bodyEl.querySelector('dialog');
const headerCheck = preDlg.querySelector('thead').querySelector('input');
const rowChecks = preDlg.querySelector('tbody').querySelectorAll('input');

results.selectAllInitial = {{
  checked: headerCheck.checked,
  indeterminate: headerCheck.indeterminate,
  disabled: headerCheck.disabled,
}};

// Uncheck first eligible row -> indeterminate
rowChecks[0].checked = false;
rowChecks[0].dispatch('change');
results.selectAllAfterOneUncheck = {{
  checked: headerCheck.checked,
  indeterminate: headerCheck.indeterminate,
}};

// Uncheck via Select All -> all eligible unchecked, invalid still disabled
headerCheck.checked = false;
headerCheck.dispatch('change');
const applyBtnWhenNone = preDlg.querySelectorAll('button').find((b) => b.textContent.startsWith('Apply '));
results.afterSelectAllUncheck = {{
  headerChecked: headerCheck.checked,
  headerIndeterminate: headerCheck.indeterminate,
  row0: rowChecks[0].checked,
  row1: rowChecks[1].checked,
  row2Disabled: rowChecks[2].disabled,
  applyDisabled: applyBtnWhenNone.disabled,
  applyLabel: applyBtnWhenNone.textContent,
}};

// Check via Select All -> all eligible checked again
headerCheck.checked = true;
headerCheck.dispatch('change');
results.afterSelectAllCheck = {{
  headerChecked: headerCheck.checked,
  headerIndeterminate: headerCheck.indeterminate,
  row0: rowChecks[0].checked,
  row1: rowChecks[1].checked,
  row2Checked: rowChecks[2].checked,
}};

// Edge case: all rows have validation errors -> Select All is disabled
pretranslatePayload = {{
  matched: 1,
  valid: 0,
  invalid: 1,
  skipped_locked: 0,
  rows: [
    {{ id: 201, source: 'Hi {{name}}', before: '', after: 'Γεια', source_project: 'Core', has_error: true, issues: [{{ level: 'error', msg: 'Missing placeholder' }}] }},
  ],
}};
const conflictSel = preDlg.querySelector('select');
conflictSel.value = 'overwrite_unapproved';
conflictSel.dispatch('change');
await flush();

const headerCheckAllInvalid = preDlg.querySelector('thead').querySelector('input');
results.selectAllWhenAllInvalid = {{
  checked: headerCheckAllInvalid.checked,
  indeterminate: headerCheckAllInvalid.indeterminate,
  disabled: headerCheckAllInvalid.disabled,
}};

console.log(JSON.stringify(results));
"""

    proc = subprocess.run(
        [node, "--input-type=module"],
        input=script,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    data = json.loads(proc.stdout.strip())

    # 1. Split Export & Import columns
    assert data["interchangeColCount"] == 2
    assert "Export" in data["leftColText"]
    assert "Export format" in data["leftColText"]
    assert "Export scope" in data["leftColText"]
    assert "Import conflict rule" not in data["leftColText"]
    assert data["leftHasFormatSeg"] is True
    assert "Export file" in data["leftButtons"]
    assert "Import translations…" not in data["leftButtons"]

    assert "Import" in data["rightColText"]
    assert "Format is detected automatically" in data["rightColText"]
    assert "Import conflict rule" in data["rightColText"]
    assert "Export format" not in data["rightColText"]
    assert data["rightHasFormatSeg"] is False
    assert data["rightButtons"] == ["Import translations…"]

    # 2. loadTm error recovery
    assert "Could not load workspace TM: TM unavailable" in data["errorText"]
    assert data["hasRetryBtn"] is True
    assert data["loadingAfterRetryClick"] is True
    assert data["loadedAfterRetry"] is True
    assert data["tmLoadAttempts"] == 2

    # 3. TMX upload busy state & modal footer
    assert data["tmxBusyDisabled"] is True
    assert data["tmxBusyLabel"] == "Parsing TMX…"
    assert data["tmxBusyPreservedAfterRerender"] is True
    assert data["tmxRestoredAfterSuccess"] is True
    assert data["tmxModalHeaderHasApply"] is False
    assert "Dry-run preview. No changes have been saved yet." in data["tmxModalFooterText"]
    assert "Load 3 segments into TM" in data["tmxModalFooterText"]
    assert data["tmxModalHasCancel"] is True
    assert data["tmxModalClosedByCancel"] is True
    assert data["tmxRestoredAfterError"] is True

    # 4. Pre-translate Select All checkbox
    assert data["selectAllInitial"] == {"checked": True, "indeterminate": False, "disabled": False}
    assert data["selectAllAfterOneUncheck"] == {"checked": False, "indeterminate": True}
    assert data["afterSelectAllUncheck"] == {
        "headerChecked": False,
        "headerIndeterminate": False,
        "row0": False,
        "row1": False,
        "row2Disabled": True,
        "applyDisabled": True,
        "applyLabel": "Apply 0 matches",
    }
    assert data["afterSelectAllCheck"] == {
        "headerChecked": True,
        "headerIndeterminate": False,
        "row0": True,
        "row1": True,
        "row2Checked": False,
    }
    assert data["selectAllWhenAllInvalid"] == {"checked": False, "indeterminate": False, "disabled": True}
