import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

// ---- Minimal DOM / Browser shim for zero-dependency ES module testing -------------------------
class FakeEvent {
  constructor(type, init = {}) {
    this.type = type;
    this.bubbles = Boolean(init.bubbles);
    this.cancelable = init.cancelable !== false;
    this.defaultPrevented = false;
    this.returnValue = undefined;
    this.target = null;
    this.currentTarget = null;
    this.key = init.key || '';
    this.ctrlKey = Boolean(init.ctrlKey);
    this.metaKey = Boolean(init.metaKey);
    this.altKey = Boolean(init.altKey);
    this.shiftKey = Boolean(init.shiftKey);
  }
  preventDefault() {
    this.defaultPrevented = true;
  }
}

class FakeClassList {
  constructor(el) {
    this.el = el;
  }
  _set() {
    return new Set((this.el.className || '').split(/\s+/).filter(Boolean));
  }
  _write(set) {
    this.el.className = [...set].join(' ');
  }
  add(...names) {
    const s = this._set();
    names.forEach((n) => s.add(n));
    this._write(s);
  }
  remove(...names) {
    const s = this._set();
    names.forEach((n) => s.delete(n));
    this._write(s);
  }
  contains(name) {
    return this._set().has(name);
  }
  toggle(name, force) {
    const s = this._set();
    const shouldAdd = force === undefined ? !s.has(name) : Boolean(force);
    if (shouldAdd) s.add(name);
    else s.delete(name);
    this._write(s);
    return shouldAdd;
  }
}

class FakeNode {
  constructor(nodeType) {
    this.nodeType = nodeType;
    this.parentNode = null;
    this.childNodes = [];
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.childNodes.indexOf(this);
    if (idx >= 0) this.parentNode.childNodes.splice(idx, 1);
    this.parentNode = null;
  }
}

class FakeText extends FakeNode {
  constructor(text) {
    super(3);
    this.textContent = String(text);
  }
}

class FakeDocumentFragment extends FakeNode {
  constructor() {
    super(11);
  }
  append(...kids) {
    for (const k of kids) {
      const n = k instanceof FakeNode ? k : new FakeText(k);
      if (n.nodeType === 11) {
        this.append(...n.childNodes.slice());
      } else {
        n.remove();
        n.parentNode = this;
        this.childNodes.push(n);
      }
    }
  }
}

class FakeElement extends FakeNode {
  constructor(tag) {
    super(1);
    this.tagName = tag.toUpperCase();
    this.id = '';
    this.className = '';
    this.classList = new FakeClassList(this);
    this.style = {};
    this.dataset = {};
    this.attributes = {};
    this.listeners = new Map();
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.selected = false;
    this.type = '';
    this._value = '';
  }

  get value() {
    if (this.tagName === 'SELECT') {
      const opts = this.querySelectorAll('option');
      if (this._value && opts.some((o) => o.value === this._value)) return this._value;
      const sel = opts.find((o) => o.selected);
      if (sel) return sel.value;
      return opts[0] ? opts[0].value : this._value;
    }
    return this._value;
  }

  set value(v) {
    this._value = v === undefined || v === null ? '' : String(v);
    if (this.tagName === 'SELECT') {
      for (const o of this.querySelectorAll('option')) {
        o.selected = o.value === this._value;
      }
    }
  }

  get children() {
    return this.childNodes.filter((c) => c.nodeType === 1);
  }

  get textContent() {
    return this.childNodes.map((c) => c.textContent).join('');
  }

  set textContent(v) {
    this.childNodes.forEach((c) => { c.parentNode = null; });
    this.childNodes = v === '' || v === null || v === undefined ? [] : [new FakeText(v)];
    if (this.childNodes[0]) this.childNodes[0].parentNode = this;
  }

  setAttribute(k, v) {
    this.attributes[k] = String(v);
    if (k === 'id') this.id = String(v);
    else if (k === 'class') this.className = String(v);
    else if (k === 'hidden') this.hidden = true;
    else if (k === 'type') this.type = String(v);
    else if (k === 'value') this.value = String(v);
  }

  getAttribute(k) {
    return this.attributes[k] ?? null;
  }

  append(...kids) {
    for (const k of kids) {
      if (k === null || k === undefined) continue;
      const n = k instanceof FakeNode ? k : new FakeText(k);
      if (n.nodeType === 11) {
        this.append(...n.childNodes.slice());
      } else {
        n.remove();
        n.parentNode = this;
        this.childNodes.push(n);
      }
    }
  }

  replaceChildren(...kids) {
    for (const c of this.childNodes) c.parentNode = null;
    this.childNodes = [];
    this.append(...kids);
  }

  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }

  removeEventListener(type, fn) {
    const arr = this.listeners.get(type);
    if (!arr) return;
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  }

  dispatchEvent(ev) {
    if (!ev.target) ev.target = this;
    let cur = this;
    while (cur) {
      ev.currentTarget = cur;
      const arr = (cur.listeners.get(ev.type) || []).slice();
      for (const fn of arr) fn.call(cur, ev);
      if (!ev.bubbles) break;
      cur = cur.parentNode && cur.parentNode.nodeType === 1 ? cur.parentNode : null;
    }
    return !ev.defaultPrevented;
  }

  click() {
    this.dispatchEvent(new FakeEvent('click', { bubbles: true }));
  }

  focus() {
    globalThis.document.activeElement = this;
  }

  _matchesSingle(sel) {
    sel = sel.trim();
    if (!sel) return false;
    if (sel.startsWith('#')) return this.id === sel.slice(1);
    const attrMatch = sel.match(/^([a-z0-9_-]*)\[([^\]=]+)(?:="([^"]*)")?\]$/i);
    if (attrMatch) {
      const [, tag, attr, val] = attrMatch;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      const actual = this.getAttribute(attr);
      return val === undefined ? actual !== null : actual === val;
    }
    const parts = sel.split('.');
    const tag = parts[0];
    const classes = parts.slice(1);
    if (tag && this.tagName !== tag.toUpperCase()) return false;
    return classes.every((c) => this.classList.contains(c));
  }

  matches(selector) {
    const chain = selector.trim().split(/\s+/);
    if (!this._matchesSingle(chain[chain.length - 1])) return false;
    let anc = this.parentNode;
    for (let i = chain.length - 2; i >= 0; i--) {
      while (anc && anc.nodeType === 1 && !anc._matchesSingle(chain[i])) anc = anc.parentNode;
      if (!anc || anc.nodeType !== 1) return false;
      anc = anc.parentNode;
    }
    return true;
  }

  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const child of node.children || []) {
        if (child.matches(selector)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function setupEnvironment() {
  const root = new FakeElement('html');
  const body = new FakeElement('body');
  const mainEl = new FakeElement('main');
  mainEl.id = 'main';
  const sidebar = new FakeElement('aside');
  sidebar.id = 'sidebar';
  for (const id of ['project-switch', 'live-pill', 'nav', 'theme-switch', 'tools']) {
    const d = new FakeElement('div');
    d.id = id;
    sidebar.append(d);
  }
  const toasts = new FakeElement('div');
  toasts.id = 'toasts';
  body.append(sidebar, mainEl, toasts);
  root.append(body);

  const windowListeners = new Map();
  const win = {
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = windowListeners.get(type);
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
    dispatchEvent(ev) {
      const arr = (windowListeners.get(ev.type) || []).slice();
      for (const fn of arr) fn.call(win, ev);
      return !ev.defaultPrevented;
    },
  };

  let currentHash = '';
  const locationObj = {
    get hash() { return currentHash; },
    set hash(v) {
      const next = v ? (v.startsWith('#') ? v : `#${v}`) : '';
      if (next === currentHash) return;
      currentHash = next;
      queueMicrotask(() => win.dispatchEvent(new FakeEvent('hashchange')));
    },
  };

  const storage = new Map();
  globalThis.Node = FakeNode;
  globalThis.Event = FakeEvent;
  globalThis.window = win;
  globalThis.location = locationObj;
  globalThis.localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  };
  globalThis.document = {
    documentElement: root,
    body,
    activeElement: null,
    createElement: (tag) => new FakeElement(tag),
    createTextNode: (t) => new FakeText(t),
    createDocumentFragment: () => new FakeDocumentFragment(),
    querySelector: (s) => root.querySelector(s),
    querySelectorAll: (s) => root.querySelectorAll(s),
  };
  return { root, mainEl, win, locationObj };
}

const origSetTimeout = globalThis.setTimeout;
const origSetInterval = globalThis.setInterval;
globalThis.setTimeout = (...args) => {
  const t = origSetTimeout(...args);
  if (t && typeof t.unref === 'function') t.unref();
  return t;
};
globalThis.setInterval = (...args) => {
  const t = origSetInterval(...args);
  if (t && typeof t.unref === 'function') t.unref();
  return t;
};

const env = setupEnvironment();

// Mock confirm + fetch before importing app modules
let confirmResponses = [];
let confirmCalls = [];
globalThis.confirm = (msg) => {
  confirmCalls.push(msg);
  return confirmResponses.length ? confirmResponses.shift() : true;
};

let fetchHandler = null;
globalThis.fetch = async (url, opts = {}) => {
  if (!fetchHandler) throw new Error(`Unexpected fetch: ${url}`);
  const res = await fetchHandler(url, opts);
  return {
    ok: res.ok !== false,
    status: res.status || 200,
    statusText: res.statusText || 'OK',
    json: async () => res.json,
    body: null,
  };
};

const staticDir = path.resolve('localie/server/static');
const core = await import(pathToFileURL(path.join(staticDir, 'js/core.js')).href);
const { strings } = await import(pathToFileURL(path.join(staticDir, 'js/strings.js')).href);
const { context } = await import(pathToFileURL(path.join(staticDir, 'js/context.js')).href);
const { settings } = await import(pathToFileURL(path.join(staticDir, 'js/settings.js')).href);

function flush() {
  return new Promise((r) => origSetTimeout(r, 0));
}

function makeProjectInfo(overrides = {}) {
  return {
    slug: 'demo',
    name: 'Demo Game',
    source_lang: 'English',
    target_lang: 'Greek',
    kinds: ['dialogue'],
    kind_labels: { dialogue: 'Dialogue' },
    stats: { percent: 50, glossary: { approved: 1, proposed: 0 }, tasks: { open: 0 }, flagged: 0 },
    default_models: { antigravity: 'gemini-4-hydrogen-low' },
    settings: {
      batch_units: 250,
      batch_chars: 12000,
      review_units: 100,
      glossary_units: 100,
      tm_examples: 4,
      include_reference: true,
      stage_notes: true,
      antigravity_model: 'gemini-4-hydrogen-low',
      claude_model: '',
      antigravity_fallbacks: '',
      gemini_model: '',
      api_fallbacks: '',
      cli_only: false,
      review_share: 20,
      keep_work_days: 30,
      keep_history: 3,
      keep_builds: 3,
    },
    legacy_model: null,
    ...overrides,
  };
}

function makeUnits(count) {
  return Array.from({ length: count }, (_, idx) => {
    const id = idx + 1;
    return {
      id,
      uid: `h_${id}`,
      kind: 'dialogue',
      speaker: 'Shadowheart',
      status: 'translated',
      source: `Source line ${id}`,
      target: `Target line ${id}`,
      target_f: '',
      note: '',
      ref: '',
      flags: [],
      risk: 0,
      issues: [],
      twins: 1,
      conversation: null,
      context: '',
      glossary: [],
      similar: [],
      history: [],
    };
  });
}

test('core.js: dirty guard API and single beforeunload listener', () => {
  confirmCalls = [];
  confirmResponses = [];
  core.clearDirtyGuard();
  assert.equal(core.confirmLeaveIfDirty(), true);
  assert.equal(confirmCalls.length, 0);

  let dirty = false;
  core.setDirtyGuard(() => dirty);

  // Clean beforeunload does not preventDefault
  const evClean = new FakeEvent('beforeunload');
  env.win.dispatchEvent(evClean);
  assert.equal(evClean.defaultPrevented, false);

  // Dirty beforeunload prevents default and sets returnValue
  dirty = true;
  const evDirty = new FakeEvent('beforeunload');
  env.win.dispatchEvent(evDirty);
  assert.equal(evDirty.defaultPrevented, true);
  assert.equal(evDirty.returnValue, '');

  // confirmLeaveIfDirty prompts and respects response
  confirmResponses = [false, true];
  assert.equal(core.confirmLeaveIfDirty(), false);
  assert.equal(core.confirmLeaveIfDirty(), true);
  assert.equal(confirmCalls.length, 2);

  core.clearDirtyGuard();
  assert.equal(core.confirmLeaveIfDirty(), true);
});

test('strings.js: dirty guards, in-place Ctrl+S, Approve & next, cross-page move(), and editor-wide shortcuts', async () => {
  const units = makeUnits(55);
  const putCalls = [];
  core.state.slug = 'demo';
  core.state.info = makeProjectInfo();
  core.main.replaceChildren();
  confirmCalls = [];
  confirmResponses = [];

  fetchHandler = async (url, opts) => {
    if (url.startsWith('/api/p/demo/units?')) {
      const qs = new URLSearchParams(url.split('?')[1]);
      const limit = Number(qs.get('limit') || 50);
      const cursor = qs.get('cursor') || '';
      const direction = qs.get('direction') || 'next';
      let start = 0;
      if (cursor) {
        const curId = Number(cursor);
        if (direction === 'prev') {
          start = Math.max(0, curId - 1 - limit);
        } else {
          start = curId;
        }
      }
      const slice = units.slice(start, start + limit);
      const hasPrev = start > 0;
      const hasNext = start + limit < units.length;
      return {
        json: {
          total: units.length,
          rows: slice,
          prev_cursor: hasPrev && slice.length ? String(slice[0].id) : null,
          next_cursor: hasNext && slice.length ? String(slice[slice.length - 1].id) : null,
        },
      };
    }
    const unitMatch = url.match(/^\/api\/p\/demo\/units\/(\d+)$/);
    if (unitMatch && (!opts.method || opts.method === 'GET')) {
      return { json: { ...units[Number(unitMatch[1]) - 1] } };
    }
    if (unitMatch && opts.method === 'PUT') {
      const id = Number(unitMatch[1]);
      const body = JSON.parse(opts.body);
      putCalls.push({ id, body });
      const u = units[id - 1];
      u.target = body.target;
      u.target_f = body.target_f;
      u.note = body.note;
      u.status = body.approve ? 'reviewed' : 'translated';
      return { json: { ok: true, status: u.status, issues: [], propagated: 0 } };
    }
    if (url.endsWith('/validate')) {
      return { json: { issues: [] } };
    }
    throw new Error(`Unhandled fetch ${url}`);
  };

  await strings();

  // Open row 1
  const getRows = () => core.main.querySelectorAll('tbody tr');
  getRows()[0].click();
  await flush();

  const editor = core.main.querySelector('.editor');
  const getTa = () => editor.querySelector('textarea.target');
  const getTaF = () => editor.querySelectorAll('textarea')[1];
  const getNote = () => editor.querySelector('input');
  const getDirtyPill = () => editor.querySelector('.pill.dirty');
  const getSaveBtn = () => editor.querySelectorAll('button').find((b) => b.textContent === 'Save');

  assert.equal(getDirtyPill().hidden, true);
  assert.equal(getSaveBtn().classList.contains('dirty'), false);

  // Edit translation -> shows Unsaved changes pill and highlights Save button
  getTa().value = 'Edited line 1';
  getTa().dispatchEvent(new FakeEvent('input', { bubbles: true }));
  assert.equal(getDirtyPill().hidden, false);
  assert.equal(getSaveBtn().classList.contains('dirty'), true);

  // Cancel row switch keeps row 1 and unsaved edits
  confirmResponses = [false];
  getRows()[1].click();
  await flush();
  assert.equal(confirmCalls.length, 1);
  assert.equal(getTa().value, 'Edited line 1');

  // Cancel pager switch stays on page 1
  confirmResponses = [false];
  const nextPageBtn = () => core.main.querySelectorAll('.pager button')[1];
  nextPageBtn().click();
  await flush();
  assert.equal(confirmCalls.length, 2);
  assert.match(core.main.querySelector('.pager').textContent, /Page 1 of 2/);

  // Ctrl+S inside note saves IN PLACE without advancing
  getNote().value = 'Translator note 1';
  getNote().dispatchEvent(new FakeEvent('input', { bubbles: true }));
  getNote().dispatchEvent(new FakeEvent('keydown', { bubbles: true, ctrlKey: true, key: 's' }));
  await flush();
  assert.equal(putCalls.length, 1);
  assert.equal(putCalls[0].id, 1);
  assert.equal(putCalls[0].body.approve, undefined);
  assert.equal(putCalls[0].body.note, 'Translator note 1');
  assert.equal(getDirtyPill().hidden, true);
  assert.equal(getSaveBtn().classList.contains('dirty'), false);
  // Still on row 1
  assert.equal(getTa().value, 'Edited line 1');

  // Cmd+Enter (metaKey) inside taF approves & advances to row 2 WITHOUT dirty prompt
  getTaF().value = 'Feminine form 1';
  getTaF().dispatchEvent(new FakeEvent('input', { bubbles: true }));
  assert.equal(getDirtyPill().hidden, false);
  const confirmsBeforeApprove = confirmCalls.length;
  getTaF().dispatchEvent(new FakeEvent('keydown', { bubbles: true, metaKey: true, key: 'Enter' }));
  await flush();
  await flush();
  assert.equal(confirmCalls.length, confirmsBeforeApprove);
  assert.equal(putCalls.length, 2);
  assert.equal(putCalls[1].id, 1);
  assert.equal(putCalls[1].body.approve, true);
  assert.equal(putCalls[1].body.target_f, 'Feminine form 1');
  // Now on row 2
  assert.equal(getTa().value, 'Target line 2');

  // Re-render cleared old keydown listener: single Ctrl+S on row 2 only sends 1 PUT
  getTa().value = 'Edited line 2';
  getTa().dispatchEvent(new FakeEvent('input', { bubbles: true }));
  getTa().dispatchEvent(new FakeEvent('keydown', { bubbles: true, ctrlKey: true, key: 's' }));
  await flush();
  assert.equal(putCalls.length, 3);
  assert.equal(putCalls[2].id, 2);

  // Cross-page navigation: open row 50 (last on page 1), Alt+ArrowDown -> page 2, row 51
  getRows()[49].click();
  await flush();
  assert.equal(getTa().value, 'Target line 50');

  getNote().dispatchEvent(new FakeEvent('keydown', { bubbles: true, altKey: true, key: 'ArrowDown' }));
  await flush();
  await flush();
  assert.match(core.main.querySelector('.pager').textContent, /Page 2 of 2/);
  assert.equal(getTa().value, 'Target line 51');

  // Alt+ArrowUp from row 51 -> page 1, row 50
  getTaF().dispatchEvent(new FakeEvent('keydown', { bubbles: true, altKey: true, key: 'ArrowUp' }));
  await flush();
  await flush();
  assert.match(core.main.querySelector('.pager').textContent, /Page 1 of 2/);
  assert.equal(getTa().value, 'Target line 50');

  // Confirming page switch when dirty discards edits and moves to page 2
  getTa().value = 'Discard me';
  getTa().dispatchEvent(new FakeEvent('input', { bubbles: true }));
  confirmResponses = [true];
  nextPageBtn().click();
  await flush();
  assert.match(core.main.querySelector('.pager').textContent, /Page 2 of 2/);
  assert.equal(core.confirmLeaveIfDirty(), true);
});

test('context.js: per-document Unsaved changes indicators and combined dirty guard', async () => {
  core.state.slug = 'demo';
  core.state.info = makeProjectInfo();
  core.main.replaceChildren();
  const savedDocs = { context_guide: 'Initial context', style_rules: 'Initial style' };

  fetchHandler = async (url, opts) => {
    const m = url.match(/^\/api\/p\/demo\/docs\/(\w+)$/);
    if (m && (!opts.method || opts.method === 'GET')) {
      return { json: { text: savedDocs[m[1]] } };
    }
    if (m && opts.method === 'PUT') {
      savedDocs[m[1]] = JSON.parse(opts.body).text;
      return { json: { ok: true } };
    }
    throw new Error(`Unhandled fetch ${url}`);
  };

  await context();
  const textareas = core.main.querySelectorAll('textarea');
  const pills = core.main.querySelectorAll('.pill.dirty');
  const buttons = core.main.querySelectorAll('button');
  assert.equal(pills.length, 2);
  assert.equal(pills[0].hidden, true);
  assert.equal(pills[1].hidden, true);

  // Edit both textareas
  textareas[0].value = 'Updated context';
  textareas[0].dispatchEvent(new FakeEvent('input', { bubbles: true }));
  textareas[1].value = 'Updated style';
  textareas[1].dispatchEvent(new FakeEvent('input', { bubbles: true }));
  assert.equal(pills[0].hidden, false);
  assert.equal(pills[1].hidden, false);

  confirmResponses = [false];
  assert.equal(core.confirmLeaveIfDirty(), false);

  // Save first doc -> first pill hides, guard stays active because second doc is still dirty
  buttons[0].click();
  await flush();
  assert.equal(pills[0].hidden, true);
  assert.equal(pills[1].hidden, false);
  confirmResponses = [false];
  assert.equal(core.confirmLeaveIfDirty(), false);

  // Save second doc -> both clean
  buttons[1].click();
  await flush();
  assert.equal(pills[1].hidden, true);
  assert.equal(core.confirmLeaveIfDirty(), true);
});

test('settings.js: dirty tracking across inputs, presets, range, fallback chips, agyPicker, save, and model migration', async () => {
  core.state.slug = 'demo';
  core.state.meta = {
    projects_dir: '/tmp/projects',
    tools: {},
    models: {
      default_antigravity: 'gemini-4-hydrogen-low',
      antigravity: [
        { id: 'gemini-4-hydrogen-low', name: 'Gemini 4 Hydrogen (Low)' },
        { id: 'claude-sonnet-5-5-low', name: 'Claude Sonnet 5.5 (Low)' },
      ],
    },
  };
  core.state.info = makeProjectInfo({ legacy_model: 'gemini-3.8-flash-low' });
  core.main.replaceChildren();

  fetchHandler = async (url, opts) => {
    if (url === '/api/p/demo/storage') {
      return { json: { total: 100, database: 50, history: 1, work: { bytes: 10, folders: 1, archives: 0 }, builds: { bytes: 0, count: 0 }, backups: 0, source: 10 } };
    }
    if (url === '/api/p/demo/settings' && opts.method === 'PUT') {
      return { json: { ...core.state.info.settings, ...JSON.parse(opts.body) } };
    }
    if (url === '/api/p/demo/migrate-model' && opts.method === 'POST') {
      return { json: { ...core.state.info.settings, antigravity_model: 'gemini-4-hydrogen-low' } };
    }
    throw new Error(`Unhandled fetch ${url}`);
  };

  await settings();
  await flush();

  const dirtyBadge = core.main.querySelector('.page-head .pill.dirty');
  const saveBtn = core.main.querySelector('.page-head button.primary');
  assert.equal(dirtyBadge.hidden, true);

  // Click preset button (500) -> marks dirty
  const preset500 = core.main.querySelectorAll('.preset-btn').find((b) => b.textContent === '500');
  preset500.click();
  assert.equal(dirtyBadge.hidden, false);

  // Save clears dirty badge
  saveBtn.click();
  await flush();
  assert.equal(dirtyBadge.hidden, true);

  // Range slider -> marks dirty
  const rangeInput = core.main.querySelector('input[type="range"]');
  rangeInput.value = '60';
  rangeInput.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  assert.equal(dirtyBadge.hidden, false);

  // Reset range back to 20 -> clean again
  rangeInput.value = '20';
  rangeInput.dispatchEvent(new FakeEvent('input', { bubbles: true }));
  assert.equal(dirtyBadge.hidden, true);

  // Fallback chip -> marks dirty
  const chip = core.main.querySelector('.chip-btn');
  chip.click();
  assert.equal(dirtyBadge.hidden, false);

  // Save clears dirty
  saveBtn.click();
  await flush();
  assert.equal(dirtyBadge.hidden, true);

  // Antigravity model picker change -> marks dirty
  const agySelect = core.main.querySelector('select');
  agySelect.value = 'claude-sonnet-5-5-low';
  agySelect.dispatchEvent(new FakeEvent('change', { bubbles: true }));
  assert.equal(dirtyBadge.hidden, false);

  // Legacy model upgrade clears dirty badge
  const upgradeBtn = core.main.querySelector('.upgrade-banner button.primary');
  upgradeBtn.click();
  await flush();
  assert.equal(dirtyBadge.hidden, true);
  assert.equal(core.confirmLeaveIfDirty(), true);
});

test('app.js: hashchange guard reverts hash without double-prompting and #project-switch restores select on cancel', async () => {
  confirmCalls = [];
  confirmResponses = [];
  env.locationObj.hash = '#/p/demo/context';
  await flush();

  const savedDocs = { context_guide: 'Doc A', style_rules: 'Doc B' };
  fetchHandler = async (url) => {
    if (url === '/api/meta') {
      return { json: { version: '0.4.0', tools: {}, models: { antigravity: [] } } };
    }
    if (url === '/api/projects') {
      return { json: [{ slug: 'demo', name: 'Demo Game' }, { slug: 'other', name: 'Other Game' }] };
    }
    if (url === '/api/p/demo') return { json: makeProjectInfo() };
    if (url === '/api/p/other') return { json: makeProjectInfo({ slug: 'other', name: 'Other Game' }) };
    if (url.startsWith('/api/p/demo/docs/')) {
      const name = url.split('/').pop();
      return { json: { text: savedDocs[name] } };
    }
    if (url === '/api/p/demo/tasks') return { json: [] };
    throw new Error(`Unhandled fetch ${url}`);
  };

  // Import app.js after setting initial hash and fetchHandler
  await import(pathToFileURL(path.join(staticDir, 'app.js')).href);
  await flush();
  await flush();

  // Edit context_guide to make page dirty
  const ta = core.main.querySelector('textarea');
  assert.ok(ta, 'context textarea rendered');
  ta.value = 'Unsaved edits';
  ta.dispatchEvent(new FakeEvent('input', { bubbles: true }));

  // Trigger hashchange to overview and cancel -> should prompt ONCE and revert hash
  confirmCalls = [];
  confirmResponses = [false];
  env.locationObj.hash = '#/p/demo/overview';
  await flush();
  await flush();
  assert.equal(confirmCalls.length, 1);
  assert.equal(env.locationObj.hash, '#/p/demo/context');
  assert.equal(core.main.querySelector('textarea').value, 'Unsaved edits');

  // Trigger #project-switch change and cancel -> should prompt ONCE and restore select value
  const swSel = document.querySelector('#project-switch select');
  assert.equal(swSel.value, 'demo');
  confirmCalls = [];
  confirmResponses = [false];
  swSel.value = 'other';
  swSel.dispatchEvent(new FakeEvent('change', { bubbles: true }));
  await flush();
  assert.equal(confirmCalls.length, 1);
  assert.equal(swSel.value, 'demo');
  assert.equal(env.locationObj.hash, '#/p/demo/context');

  // Trigger #project-switch change and confirm -> should prompt ONCE and navigate cleanly
  confirmCalls = [];
  confirmResponses = [true];
  swSel.value = 'other';
  swSel.dispatchEvent(new FakeEvent('change', { bubbles: true }));
  await flush();
  await flush();
  assert.equal(confirmCalls.length, 1);
  assert.equal(env.locationObj.hash, '#/p/other/overview');
  assert.equal(core.confirmLeaveIfDirty(), true);

  core.disconnectEvents();
  core.state.timers.forEach(clearInterval);
  core.state.timers = [];
});
