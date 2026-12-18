// Core utilities, API client, SSE live events, theme switcher, and shared modals.
export const $ = (s, el = document) => el.querySelector(s);
export const main = $('#main');

export const state = {
  meta: null,
  doctor: null,
  slug: null,
  info: null,
  projects: [],
  timers: [],
  routeAbort: null,
  sseAbort: null,
  sseConnected: false,
  onStateChange: null,
  onDoctorRefresh: null,
  onSidebarDoctorRefresh: null,
};

export const isBrokenProject = (p) => Boolean(p && (p.status === 'error' || p.error));

export const fmt = (n) => (n ?? 0).toLocaleString();
export const mb = (n) => `${((n ?? 0) / 1048576).toFixed((n ?? 0) > 10485760 ? 0 : 1)} MB`;
export function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      const err = new Error('Aborted');
      err.name = 'AbortError';
      err.aborted = true;
      reject(err);
      return;
    }
    const onAbort = () => {
      clearTimeout(timer);
      const err = new Error('Aborted');
      err.name = 'AbortError';
      err.aborted = true;
      reject(err);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}
export const pct = (a, b) => (b ? Math.round((1000 * a) / b) / 10 : 0);

export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'value' || k === 'checked' || k === 'selected' || k === 'disabled') el[k] = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

// replaceChildren() would turn null into the text "null"; skip empty children like h() does.
export function fill(el, ...kids) {
  el.replaceChildren(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
  return el;
}

export const API_TOKEN = document.querySelector('meta[name="localie-token"]')?.content || '';

export async function api(path, { method = 'GET', body, signal } = {}) {
  const res = await fetch('/api' + path, {
    method,
    headers: {
      'X-Localie-Token': API_TOKEN,
      ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
    signal,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error((data && (data.error || data.detail)) || res.statusText);
  return data;
}

export async function apiUpload(path, formData) {
  const res = await fetch('/api' + path, {
    method: 'POST',
    headers: { 'X-Localie-Token': API_TOKEN },
    body: formData,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error((data && (data.error || data.detail)) || res.statusText);
  return data;
}

export async function apiDownload(path, fallbackName = 'download') {
  const res = await fetch('/api' + path, {
    headers: { 'X-Localie-Token': API_TOKEN },
  });
  if (!res.ok) {
    let data = null;
    try { data = await res.json(); } catch { /* empty */ }
    throw new Error((data && (data.error || data.detail)) || res.statusText);
  }
  const cd = res.headers.get('content-disposition') || '';
  const match = cd.match(/filename="?([^";]+)"?/i);
  const filename = match ? match[1] : fallbackName;
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

export function toast(msg, kind = '', opts = null) {
  const action = opts?.action;
  const t = h('div', { class: `toast ${kind}${action ? ' with-action' : ''}`, role: 'status' },
    h('span', { class: 'toast-msg' }, msg));
  const ms = opts?.duration ?? (kind === 'error' ? 9000 : (action ? 7000 : 4500));
  const timer = setTimeout(() => t.remove(), ms);
  if (action) {
    const btn = h('button', {
      type: 'button',
      class: 'toast-action',
      onclick: async () => {
        clearTimeout(timer);
        btn.disabled = true;
        try {
          await action.onClick();
        } finally {
          t.remove();
        }
      },
    }, action.label);
    t.append(btn);
  }
  $('#toasts').append(t);
  return t;
}

export const isAbortError = (e) => Boolean(e && (e.name === 'AbortError' || e.aborted));

export const fail = (e) => {
  if (isAbortError(e)) return;
  toast(e?.message || String(e), 'error');
};

function makeAbortError() {
  const err = new Error('Navigation aborted');
  err.name = 'AbortError';
  err.aborted = true;
  return err;
}

function formatJobStatus(j) {
  const msg = (j.messages && j.messages.at(-1)) || 'Working…';
  const parts = [];
  if (j.stage) parts.push(`[${j.stage}]`);
  parts.push(msg);
  if (j.percent !== null && j.percent !== undefined) {
    parts.push(`(${Math.round(j.percent)}%)`);
  }
  return parts.join(' ');
}

export async function runJob(jobId, statusEl, opts = {}) {
  const signal = opts.signal || state.routeAbort?.signal;
  let stop = null;
  refreshJobTray();
  try {
    for (;;) {
      if (signal?.aborted || (statusEl && !statusEl.isConnected)) {
        throw makeAbortError();
      }
      const j = await api(`/jobs/${jobId}`, { signal });
      if (signal?.aborted || (statusEl && !statusEl.isConnected)) {
        throw makeAbortError();
      }
      if (statusEl) statusEl.textContent = formatJobStatus(j);
      if (statusEl && j.can_cancel && !stop && j.status === 'running') {
        stop = h('button', {
          class: 'small',
          style: { marginLeft: '8px' },
          onclick: () => {
            stop.disabled = true;
            api(`/jobs/${jobId}/cancel`, { method: 'POST' }).then(() => refreshJobTray()).catch(() => {});
          },
        }, 'Stop');
        statusEl.after(stop);
      }
      if (j.status === 'error') {
        refreshJobTray();
        throw new Error(j.error || 'Job failed.');
      }
      if (j.status === 'cancelled') {
        refreshJobTray();
        throw new Error('Stopped before it finished.');
      }
      if (j.status === 'interrupted') {
        refreshJobTray();
        throw new Error(j.error || 'Interrupted by server restart.');
      }
      if (j.status === 'done') {
        refreshJobTray();
        return j.result;
      }
      await sleep(700, signal);
    }
  } finally {
    stop?.remove();
  }
}

// ---- Global Job Tray (persists across route navigation and reloads) ---------------------------
const JOB_LABELS = {
  import: 'Import',
  scan: 'Game scan',
  export: 'Export',
  context: 'Context',
  rescan: 'Rescan',
  glossary: 'Glossary',
  fonts: 'Fonts',
  qa: 'Quality checks',
  build: 'Build',
  clean: 'Clean up',
};

let _trayTimer = null;
let _trayInFlight = false;
const _trayDismissed = new Set();

function renderJobTray(jobsList) {
  const host = $('#job-tray');
  if (!host) return;
  const visible = (jobsList || []).filter((j) => j.status === 'running' || !_trayDismissed.has(j.id)).slice(0, 5);
  if (!visible.length) {
    fill(host);
    return;
  }
  const runningCount = visible.filter((j) => j.status === 'running').length;
  const hasFinished = visible.some((j) => j.status !== 'running');
  const headRow = h('div', { class: 'job-tray-head' },
    h('span', { class: 'job-tray-title' },
      runningCount ? h('span', { class: 'pulse-dot', style: { color: 'var(--accent)', width: '6px', height: '6px' } }) : null,
      runningCount ? `Jobs (${runningCount} active)` : 'Recent jobs'),
    hasFinished ? h('button', {
      type: 'button',
      class: 'ghost small job-tray-clear',
      title: 'Hide finished jobs',
      onclick: () => {
        for (const j of visible) {
          if (j.status !== 'running') _trayDismissed.add(j.id);
        }
        renderJobTray(jobsList);
      },
    }, 'Clear') : null);

  const items = visible.map((j) => {
    const title = JOB_LABELS[j.label] || j.label || 'Job';
    const lastMsg = (j.messages && j.messages.at(-1)) || j.error || (j.status === 'running' ? 'Working…' : '');
    const isRunning = j.status === 'running';
    const hasPct = j.percent !== null && j.percent !== undefined;
    const pctVal = hasPct ? Math.min(100, Math.max(0, Number(j.percent))) : null;
    const tone = j.status === 'done' ? 'ok' : (j.status === 'error' || j.status === 'interrupted') ? 'err' : '';

    const stopBtn = (isRunning && j.can_cancel) ? h('button', {
      type: 'button',
      class: 'small job-stop-btn',
      onclick: (e) => {
        e.currentTarget.disabled = true;
        api(`/jobs/${j.id}/cancel`, { method: 'POST' })
          .then(() => refreshJobTray())
          .catch(() => { e.currentTarget.disabled = false; });
      },
    }, 'Stop') : null;

    const progressMeta = [];
    if (j.stage) progressMeta.push(j.stage);
    if (j.current !== null && j.current !== undefined && j.total) {
      progressMeta.push(`${fmt(j.current)}/${fmt(j.total)}`);
    } else if (hasPct) {
      progressMeta.push(`${Math.round(pctVal)}%`);
    }

    const progressBar = hasPct
      ? bar(pctVal, false, tone)
      : (isRunning ? h('div', { class: 'bar indeterminate' }, h('span')) : null);

    return h('div', { class: `job-item ${j.status}`, 'data-job-id': j.id },
      h('div', { class: 'job-item-head' },
        h('span', { class: 'job-item-label' }, title),
        h('div', { class: 'job-item-actions' }, pill(j.status), stopBtn)),
      progressMeta.length ? h('div', { class: 'job-stage' }, progressMeta.join(' · ')) : null,
      progressBar,
      lastMsg ? h('div', { class: 'job-msg', title: lastMsg }, lastMsg) : null);
  });

  fill(host, headRow, h('div', { class: 'job-tray-list' }, items));
}

function scheduleJobTray(hasRunning) {
  if (_trayTimer) clearTimeout(_trayTimer);
  _trayTimer = setTimeout(() => {
    refreshJobTray();
  }, hasRunning ? 1200 : 5000);
}

export async function refreshJobTray() {
  if (_trayInFlight) return;
  _trayInFlight = true;
  let hasRunning = false;
  try {
    const list = await api('/jobs?limit=8');
    hasRunning = Array.isArray(list) && list.some((j) => j.status === 'running');
    renderJobTray(list);
  } catch {
    /* ignore transient poll failures */
  } finally {
    _trayInFlight = false;
    scheduleJobTray(hasRunning);
  }
}

export function initJobTray() {
  refreshJobTray();
}

const FALLBACK_TOKEN = /<LSTag\b[^>]*>|<\/LSTag>|<\/?(?:i|b|hl|B|I)>|<[Bb][Rr]\s*\/?>|\[\d+\]|\[[A-Za-z][A-Za-z0-9]*_[\w-]+\]/g;
let _tokSource = null;
let _tokRegex = FALLBACK_TOKEN;

export function tokenRegex(pattern = state.info?.highlight) {
  const src = typeof pattern === 'string' && pattern ? pattern : null;
  if (src === _tokSource) return _tokRegex;
  _tokSource = src;
  if (!src) {
    _tokRegex = FALLBACK_TOKEN;
    return _tokRegex;
  }
  try {
    _tokRegex = new RegExp(src, 'g');
  } catch {
    _tokRegex = FALLBACK_TOKEN;
  }
  return _tokRegex;
}

export function rich(text, pattern) {
  const str = text || '';
  const rx = pattern !== undefined ? tokenRegex(pattern) : tokenRegex();
  const frag = document.createDocumentFragment();
  let last = 0;
  for (const m of str.matchAll(rx)) {
    if (!m[0]) continue;
    frag.append(str.slice(last, m.index), h('span', { class: 'tok' }, m[0]));
    last = m.index + m[0].length;
  }
  frag.append(str.slice(last));
  return frag;
}

export const pill = (s) => h('span', { class: `pill ${s}` }, s);
export const bar = (p, big, tone = '') => h('div', { class: `bar${big ? ' big' : ''}${tone ? ' ' + tone : ''}` },
  h('span', { style: { width: `${Math.min(100, Math.max(0, p || 0))}%` } }));

export function head(title, sub, ...actions) {
  return h('div', { class: 'page-head' },
    h('div', {}, h('h1', {}, title), sub ? h('div', { class: 'muted' }, sub) : null),
    h('div', { class: 'row' }, actions));
}

export function field(label, input, hint) {
  return h('label', { class: 'field' }, label, input, hint ? h('span', { class: 'small muted' }, hint) : null);
}

export function select(options, value, attrs = {}) {
  return h('select', attrs, options.map(([v, l]) => h('option', { value: v, selected: String(v) === String(value) }, l)));
}

export function every(ms, fn) {
  const id = setInterval(fn, ms);
  state.timers.push(id);
  return id;
}

export function modal(title, body, actions = [], opts = {}) {
  const back = h('div', { class: 'modal-back', onclick: (e) => { if (e.target === back) back.remove(); } });
  const close = () => back.remove();
  back.append(h('div', { class: `modal${opts.narrow ? ' narrow' : ''}` },
    h('header', {}, h('h2', { style: { margin: 0 } }, title), h('div', { class: 'spacer' }), actions, h('button', { onclick: close }, 'Close')),
    h('div', { class: 'body' }, body)));
  document.body.append(back);
  return close;
}

export async function pickFile(input, opts = {}) {
  try {
    const r = await api('/pick-file', { method: 'POST', body: opts });
    if (r.path) {
      input.value = r.path;
      input.dispatchEvent(new Event('change'));
    }
  } catch (e) { fail(e); }
}

export function pathInput(value, placeholder, opts = {}) {
  const input = h('input', { value: value || '', placeholder });
  return { input, el: h('div', { class: 'input-group' }, input, h('button', { type: 'button', onclick: () => pickFile(input, opts) }, 'Browse…')) };
}

export const INSTALL_LABEL = {
  replace: 'written in place (the original is kept as .localie-original)',
  archive: 'the archive is rebuilt with the translated files (the original is kept)',
  'patch-pak': 'an extra patch pak in ~mods (nothing of the game is changed)',
  loose: 'loose files next to the archive, which override it',
};

const LANG_NAMES = {
  en: 'English', fr: 'French', de: 'German', es: 'Spanish', 'es-419': 'Spanish (LatAm)', it: 'Italian', pt: 'Portuguese',
  'pt-br': 'Portuguese (BR)', ru: 'Russian', pl: 'Polish', cs: 'Czech', tr: 'Turkish', ja: 'Japanese', ko: 'Korean',
  'zh-hans': 'Chinese (S)', 'zh-hant': 'Chinese (T)', uk: 'Ukrainian', hu: 'Hungarian', el: 'Greek', nl: 'Dutch',
  sv: 'Swedish', no: 'Norwegian', da: 'Danish', fi: 'Finnish', vi: 'Vietnamese', th: 'Thai', ar: 'Arabic',
  id: 'Indonesian', ro: 'Romanian', bg: 'Bulgarian', sk: 'Slovak', he: 'Hebrew', sr: 'Serbian', hr: 'Croatian',
};
export const langName = (c) => LANG_NAMES[c] || c || '?';

// ---- Theme switcher (Light / Dark / System) ---------------------------------------------------
const THEME_KEY = 'localie-theme';

export function getTheme() {
  const saved = localStorage.getItem(THEME_KEY);
  return saved === 'light' || saved === 'dark' ? saved : 'system';
}

export function applyTheme(mode) {
  const clean = mode === 'light' || mode === 'dark' ? mode : 'system';
  localStorage.setItem(THEME_KEY, clean);
  if (clean === 'system') document.documentElement.dataset.theme = 'system';
  else document.documentElement.dataset.theme = clean;
}

export function initTheme() {
  applyTheme(getTheme());
}

export function renderThemeSwitcher(container) {
  if (!container) return;
  const modes = [['light', 'Light'], ['dark', 'Dark'], ['system', 'System']];
  const draw = () => {
    const cur = getTheme();
    fill(container, h('div', { class: 'seg-control', role: 'group', 'aria-label': 'Theme' },
      modes.map(([id, label]) => h('button', {
        type: 'button',
        class: cur === id ? 'active' : '',
        onclick: () => { applyTheme(id); draw(); },
      }, label))));
  };
  draw();
}

// ---- Live SSE + Polling Fallback --------------------------------------------------------------
export function disconnectEvents() {
  if (state.sseAbort) {
    state.sseAbort.abort();
    state.sseAbort = null;
  }
  state.sseConnected = false;
}

/**
 * Subscribe to live backend SSE `/api/events` using fetch streaming (so X-Localie-Token
 * header passes _guard cleanly). Falls back to polling if SSE isn't available or drops.
 */
export function connectEvents(slug, onEvent, onFallbackPoll) {
  disconnectEvents();
  const controller = new AbortController();
  state.sseAbort = controller;
  let fallbackTimer = null;

  const startFallback = () => {
    if (controller.signal.aborted || fallbackTimer || !onFallbackPoll) return;
    fallbackTimer = setInterval(() => {
      if (!controller.signal.aborted) onFallbackPoll();
    }, 4500);
    state.timers.push(fallbackTimer);
  };

  const stopFallback = () => {
    if (fallbackTimer) {
      clearInterval(fallbackTimer);
      fallbackTimer = null;
    }
  };

  (async () => {
    let retryMs = 2000;
    while (!controller.signal.aborted) {
      try {
        const qs = slug ? `?slug=${encodeURIComponent(slug)}` : '';
        const res = await fetch(`/api/events${qs}`, {
          headers: { 'X-Localie-Token': API_TOKEN, Accept: 'text/event-stream' },
          signal: controller.signal,
        });
        if (!res.ok || !res.body) throw new Error(`SSE HTTP ${res.status}`);
        state.sseConnected = true;
        retryMs = 2000;
        stopFallback();

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split(/\r?\n\r?\n/);
          buffer = frames.pop() || '';
          for (const frame of frames) {
            if (!frame.trim() || frame.startsWith(':')) continue;
            let evName = 'message';
            const dataLines = [];
            for (const line of frame.split(/\r?\n/)) {
              if (line.startsWith(':')) continue;
              if (line.startsWith('event:')) evName = line.slice(6).trim();
              else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart());
            }
            if (!dataLines.length) continue;
            const raw = dataLines.join('\n');
            let payload = raw;
            try { payload = JSON.parse(raw); } catch { /* keep raw string */ }
            if (onEvent) onEvent(evName, payload);
          }
        }
        state.sseConnected = false;
      } catch (err) {
        if (controller.signal.aborted) return;
        state.sseConnected = false;
        startFallback();
      }
      if (controller.signal.aborted) return;
      await sleep(retryMs);
      retryMs = Math.min(15000, Math.round(retryMs * 1.5));
    }
  })();

  return () => {
    stopFallback();
    if (state.sseAbort === controller) disconnectEvents();
    else controller.abort();
  };
}

// ---- Model catalog & selector ----------------------------------------------------------------
export async function refreshModels(force = true) {
  const data = await api(`/models${force ? '?refresh=1' : ''}`);
  if (!state.meta) state.meta = {};
  state.meta.models = data;
  return data;
}

export function antigravityModelSelect({ value = '', defaultLabel = '', includeDefaultOption = true, onChange } = {}) {
  let curVal = value || '';
  const sel = h('select');
  const customInput = h('input', {
    value: curVal,
    placeholder: 'Enter Antigravity model ID',
    style: { display: 'none', flex: 1, minWidth: '160px' },
  });
  const refreshBtn = h('button', {
    type: 'button',
    class: 'small',
    title: 'Fetch latest model list from Antigravity CLI',
    onclick: async () => {
      refreshBtn.disabled = true;
      const old = refreshBtn.textContent;
      refreshBtn.textContent = '…';
      try {
        await refreshModels(true);
        populate();
        toast('Model list refreshed.', 'ok');
      } catch (e) { fail(e); } finally {
        refreshBtn.disabled = false;
        refreshBtn.textContent = old;
      }
    },
  }, 'Refresh models');

  const getModels = () => state.meta?.models?.antigravity || [];
  const getDef = () => defaultLabel || state.meta?.models?.default_antigravity || state.info?.default_models?.antigravity || getModels()[0]?.id || '';

  function populate() {
    const models = getModels();
    const defId = getDef();
    const defEntry = models.find((m) => m.id === defId);
    const defText = defEntry ? `${defEntry.name} (${defId})` : (defId || 'CLI default (auto)');
    const opts = [];
    if (includeDefaultOption) opts.push(['', `Default — ${defText}`]);
    for (const m of models) opts.push([m.id, `${m.name} (${m.id})`]);
    opts.push(['__custom__', 'Custom…']);

    const knownIds = new Set(models.map((m) => m.id));
    const isCustom = Boolean(curVal) && !knownIds.has(curVal);
    sel.replaceChildren(...opts.map(([v, l]) => h('option', {
      value: v,
      selected: isCustom ? v === '__custom__' : v === curVal,
    }, l)));
    customInput.style.display = isCustom ? '' : 'none';
    if (isCustom) customInput.value = curVal;
  }

  sel.addEventListener('change', () => {
    if (sel.value === '__custom__') {
      customInput.style.display = '';
      customInput.focus();
      curVal = customInput.value.trim();
    } else {
      customInput.style.display = 'none';
      curVal = sel.value;
    }
    if (onChange) onChange(curVal);
  });

  customInput.addEventListener('input', () => {
    curVal = customInput.value.trim();
    if (onChange) onChange(curVal);
  });

  populate();
  const wrap = h('div', { class: 'stack', style: { gap: '6px' } },
    h('div', { class: 'input-group' }, sel, refreshBtn),
    customInput);

  return {
    el: wrap,
    selectEl: sel,
    customEl: customInput,
    value: () => (sel.value === '__custom__' ? customInput.value.trim() : sel.value),
    setValue: (v) => { curVal = v || ''; populate(); },
    refresh: populate,
  };
}

// ---- Shared Delete Project Modal --------------------------------------------------------------
export function openDeleteProjectModal(project, onDeleted) {
  const slug = project.slug;
  const name = project.name || slug;
  const broken = isBrokenProject(project);
  const totalStrings = broken ? 0 : (project.total ?? project.stats?.total ?? project.active ?? 0);
  const hasGameDir = !broken && Boolean(project.game_dir || project.settings?.game_dir);

  const restoreBox = h('input', { type: 'checkbox', checked: hasGameDir });
  const statusEl = h('span', { class: 'progress-msgs' });
  let closeFn = () => {};

  const delBtn = h('button', {
    class: 'danger',
    onclick: async () => {
      delBtn.disabled = true;
      statusEl.textContent = 'Deleting project…';
      try {
        const restore = !broken && restoreBox.checked;
        const res = await api(`/p/${encodeURIComponent(slug)}?restore=${restore ? '1' : '0'}`, {
          method: 'DELETE',
          body: { restore },
        });
        closeFn();
        const extra = res?.restored ? ' Original game files were restored.' : '';
        toast(`Deleted "${name}".${extra}`, 'ok');
        if (onDeleted) await onDeleted(res);
      } catch (e) {
        fail(e);
        statusEl.textContent = '';
        delBtn.disabled = false;
      }
    },
  }, 'Delete project permanently');

  const body = h('div', { class: 'stack' },
    h('div', { class: 'danger-box' },
      h('b', {}, broken ? 'This permanently deletes the broken project folder ' : 'This permanently deletes the project folder '),
      h('code', {}, slug),
      totalStrings > 0
        ? ` including its database (${fmt(totalStrings)} strings), translations, glossary, batch logs, and builds.`
        : ' and all of its local data.'),
    broken ? null : h('label', { class: 'check' }, restoreBox, 'Put original game files back into the game first (if exported/backed up)'),
    h('div', { class: 'row', style: { marginTop: '6px' } }, delBtn, statusEl));

  closeFn = modal(`Delete "${name}"?`, body, [], { narrow: true });
}

export async function openRescanModal(info) {
  const slug = info.slug;
  const name = info.name || slug;
  let gameDir = info.game_dir || info.settings?.game_dir || '';
  if (!gameDir) {
    try {
      const g = await api(`/p/${encodeURIComponent(slug)}/game`);
      gameDir = g.game_dir || '';
    } catch { /* ignore */ }
  }
  const delOld = h('input', { type: 'checkbox', checked: true });
  const restoreBox = h('input', { type: 'checkbox', checked: Boolean(gameDir) });
  delOld.addEventListener('change', () => { restoreBox.disabled = !delOld.checked; });
  const statusEl = h('span', { class: 'progress-msgs' });
  let closeFn = () => {};

  const goBtn = h('button', {
    class: 'primary',
    onclick: async () => {
      goBtn.disabled = true;
      try {
        if (delOld.checked) {
          statusEl.textContent = 'Removing old project…';
          const restore = restoreBox.checked;
          await api(`/p/${encodeURIComponent(slug)}?restore=${restore ? '1' : '0'}`, {
            method: 'DELETE',
            body: { restore },
          });
          toast(`Removed "${name}" — ready to re-scan.`, 'ok');
        }
        closeFn();
        const qs = new URLSearchParams();
        if (gameDir) qs.set('rescan', gameDir);
        if (info.target_code) qs.set('lang', info.target_code);
        location.hash = `#/?${qs.toString()}`;
      } catch (e) {
        fail(e);
        statusEl.textContent = '';
        goBtn.disabled = false;
      }
    },
  }, 'Continue to folder scanner');

  const body = h('div', { class: 'stack' },
    h('p', {}, 'Start a fresh scan using the game folder from ', h('b', {}, name), '.'),
    gameDir ? h('div', { class: 'small mono text-block' }, gameDir) : h('div', { class: 'small muted' }, 'No game folder saved; you can pick one on the scanner page.'),
    h('label', { class: 'check' }, delOld, 'Delete this current project first (so you can reuse the same project name)'),
    h('label', { class: 'check' }, restoreBox, 'Put original game files back into the game before scanning'),
    h('div', { class: 'row', style: { marginTop: '8px' } }, goBtn, statusEl));

  closeFn = modal('Re-scan & start anew', body, [], { narrow: true });
}
