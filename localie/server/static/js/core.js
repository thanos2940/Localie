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
  sseAbort: null,
  sseConnected: false,
  sessionExpired: false,
  onStateChange: null,
  onDoctorRefresh: null,
  onSidebarDoctorRefresh: null,
  onRouteRefresh: null,
};

// ---- Shared dirty-state guard registry -------------------------------------------------------
let activeDirtyGuard = null;
let pendingDiscardConfirm = null;

function normalizeDirtyGuard(guard) {
  if (!guard) return null;
  if (typeof guard === 'function') return { isDirty: guard };
  return guard;
}

export function registerDirtyGuard(guard) {
  const normalized = normalizeDirtyGuard(guard);
  activeDirtyGuard = normalized;
  return () => {
    if (activeDirtyGuard === normalized) {
      activeDirtyGuard = null;
    }
  };
}

export function clearDirtyGuard(guard) {
  if (!guard || activeDirtyGuard === guard) {
    activeDirtyGuard = null;
  }
}

export function hasUnsavedChanges() {
  if (!activeDirtyGuard) return false;
  try {
    if (typeof activeDirtyGuard.isDirty === 'function' && activeDirtyGuard.isDirty()) return true;
    if (typeof activeDirtyGuard.isSaving === 'function' && activeDirtyGuard.isSaving()) return true;
  } catch {
    return false;
  }
  return false;
}

export function confirmDiscardChanges(opts = {}) {
  const dirty = opts.forcePrompt ? true : hasUnsavedChanges();
  if (!dirty) return Promise.resolve(true);
  if (pendingDiscardConfirm) return pendingDiscardConfirm;

  const guard = activeDirtyGuard || {};
  const rawMessage = opts.message ?? guard.message ?? 'You have unsaved changes. Leaving this page will discard them.';
  const message = typeof rawMessage === 'function' ? rawMessage() : rawMessage;

  pendingDiscardConfirm = confirmDialog({
    title: opts.title ?? guard.title ?? 'Discard unsaved changes?',
    message,
    confirmLabel: opts.confirmLabel ?? guard.confirmLabel ?? 'Discard changes',
    cancelLabel: opts.cancelLabel ?? guard.cancelLabel ?? 'Stay',
    danger: true,
  }).finally(() => {
    pendingDiscardConfirm = null;
  });
  return pendingDiscardConfirm;
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('beforeunload', (e) => {
    if (!hasUnsavedChanges()) return;
    e.preventDefault();
    e.returnValue = '';
  });
}

export const isBrokenProject = (p) => Boolean(p && (p.status === 'error' || p.error));

export const fmt = (n) => (n ?? 0).toLocaleString();
export const mb = (n) => `${((n ?? 0) / 1048576).toFixed((n ?? 0) > 10485760 ? 0 : 1)} MB`;
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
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

export function tableWrap(table, opts = {}) {
  const scrollerAttrs = {
    class: 'table-wrap-scroll',
    tabindex: '0',
  };
  if (opts.label) {
    scrollerAttrs.role = 'region';
    scrollerAttrs['aria-label'] = opts.label;
  }
  const scroller = h('div', scrollerAttrs, table);
  const wrapClass = opts.class ? `table-wrap ${opts.class}` : 'table-wrap';
  const wrap = h('div', { class: wrapClass }, scroller);

  const sync = () => {
    if (!wrap.classList) return;
    const maxScroll = (scroller.scrollWidth || 0) - (scroller.clientWidth || 0);
    const hasOverflow = maxScroll > 1;
    wrap.classList.toggle('can-scroll-left', hasOverflow && (scroller.scrollLeft || 0) > 1);
    wrap.classList.toggle('can-scroll-right', hasOverflow && (scroller.scrollLeft || 0) < maxScroll - 1);
  };

  scroller.addEventListener('scroll', sync, { passive: true });
  if (typeof ResizeObserver === 'function') {
    const ro = new ResizeObserver(sync);
    ro.observe(scroller);
    if (typeof Element !== 'undefined' && table instanceof Element) ro.observe(table);
  } else if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('resize', sync, { passive: true });
  }
  if (typeof MutationObserver === 'function' && typeof Node !== 'undefined' && table instanceof Node) {
    const mo = new MutationObserver(sync);
    mo.observe(table, { childList: true, subtree: true });
  }
  if (typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(sync);
  } else {
    sync();
  }
  wrap.updateScrollCues = sync;
  return wrap;
}

export const API_TOKEN = document.querySelector('meta[name="localie-token"]')?.content || '';

function makeWarningIcon() {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('class', 'session-banner-icon');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS(ns, 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  path.setAttribute('d', 'M12 9v2m0 4h.01m-6.938 4h13.856c1.54 0 2.502-1.667 1.732-3L13.732 4c-.77-1.333-2.694-1.333-3.464 0L3.34 16c-.77 1.333.192 3 1.732 3z');
  svg.append(path);
  return svg;
}

export function showSessionExpiredBanner() {
  if (!main) return;
  if ($('#session-expired-banner')) return;
  const banner = h('section', {
    id: 'session-expired-banner',
    class: 'session-banner',
    role: 'alert',
  },
  h('div', { class: 'session-banner-body' },
    makeWarningIcon(),
    h('div', { class: 'session-banner-copy' },
      h('p', { class: 'session-banner-title' }, 'Server restarted — session expired'),
      h('p', { class: 'session-banner-sub' }, 'Live updates and background timers are paused. Reload to reconnect with a fresh session.'))),
  h('button', {
    type: 'button',
    class: 'primary session-banner-btn',
    onclick: () => window.location.reload(),
  }, 'Reload page'));
  main.prepend(banner);
}

export function handleSessionExpired() {
  state.sessionExpired = true;
  disconnectEvents();
  state.timers.forEach(clearInterval);
  state.timers = [];
  showSessionExpiredBanner();
}

function checkSessionExpired(res, data) {
  if (res.status === 403 && data?.code === 'session_expired') {
    handleSessionExpired();
    return true;
  }
  return false;
}

function apiError(res, data) {
  checkSessionExpired(res, data);
  const err = new Error((data && (data.error || data.detail)) || res.statusText);
  if (data?.code) err.code = data.code;
  err.status = res.status;
  return err;
}

export async function api(path, { method = 'GET', body } = {}) {
  const res = await fetch('/api' + path, {
    method,
    headers: {
      'X-Localie-Token': API_TOKEN,
      ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty */ }
  if (!res.ok) {
    const err = apiError(res, data);
    err.status = res.status;
    err.data = data;
    throw err;
  }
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
  if (!res.ok) throw apiError(res, data);
  return data;
}

export async function apiDownload(path, fallbackName = 'download') {
  const res = await fetch('/api' + path, {
    headers: { 'X-Localie-Token': API_TOKEN },
  });
  if (!res.ok) {
    let data = null;
    try { data = await res.json(); } catch { /* empty */ }
    throw apiError(res, data);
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

function mountToastsHost(excludeDlg = null) {
  const host = $('#toasts');
  if (!host) return null;
  const openDialogs = [...document.querySelectorAll('dialog.modal[open]')].filter((d) => d !== excludeDlg);
  const target = openDialogs.at(-1) || document.body;
  if (host.parentElement !== target) {
    if (typeof host.hidePopover === 'function') {
      try {
        if (host.matches(':popover-open')) host.hidePopover();
      } catch {
        // Ignore
      }
    }
    target.append(host);
  }
  return host;
}

function promoteToasts() {
  const host = mountToastsHost();
  if (!host || !host.childElementCount) return;
  if (typeof host.showPopover !== 'function') return;
  try {
    if (typeof host.hidePopover === 'function' && host.matches(':popover-open')) {
      host.hidePopover();
    }
    host.showPopover();
  } catch {
    // Ignore if popover promotion is unavailable in the current DOM state.
  }
}

function syncToastsPopover() {
  const host = $('#toasts');
  if (!host || typeof host.hidePopover !== 'function') return;
  if (!host.childElementCount) {
    try {
      if (host.matches(':popover-open')) host.hidePopover();
    } catch {
      // Ignore if popover cannot be hidden.
    }
  }
}

export function toast(msg, kind = '', opts = null) {
  const action = opts?.action;
  const t = h('div', {
    class: `toast ${kind}${action ? ' with-action' : ''}`,
    role: kind === 'error' ? 'alert' : 'status',
  }, h('span', { class: 'toast-msg' }, msg));
  const ms = opts?.duration ?? (kind === 'error' ? 9000 : (action ? 7000 : 4500));

  let timer = null;
  let remaining = ms;
  let startedAt = 0;
  let dismissed = false;
  let hovered = false;
  let focused = false;
  let actionPending = false;

  const remove = () => {
    if (dismissed) return;
    dismissed = true;
    clearTimeout(timer);
    timer = null;
    t.remove();
    syncToastsPopover();
  };

  const pause = () => {
    if (dismissed || timer === null) return;
    clearTimeout(timer);
    timer = null;
    remaining = Math.max(0, remaining - (Date.now() - startedAt));
  };

  const resume = () => {
    if (dismissed || actionPending || hovered || focused || timer !== null) return;
    if (remaining <= 0) {
      remove();
      return;
    }
    startedAt = Date.now();
    timer = setTimeout(remove, remaining);
  };

  t.addEventListener('mouseenter', () => { hovered = true; pause(); });
  t.addEventListener('mouseleave', () => { hovered = false; resume(); });
  t.addEventListener('focusin', () => { focused = true; pause(); });
  t.addEventListener('focusout', (e) => {
    if (e.relatedTarget && t.contains(e.relatedTarget)) return;
    focused = false;
    resume();
  });

  if (action) {
    const btn = h('button', {
      type: 'button',
      class: 'toast-action',
      onclick: async () => {
        actionPending = true;
        pause();
        btn.disabled = true;
        try {
          await action.onClick();
        } finally {
          remove();
        }
      },
    }, action.label);
    t.append(btn);
  }

  const closeBtn = h('button', {
    type: 'button',
    class: 'toast-close',
    'aria-label': 'Dismiss notification',
    onclick: remove,
  }, '×');
  t.append(closeBtn);

  $('#toasts').append(t);
  promoteToasts();
  resume();
  return t;
}

export const fail = (e) => toast(e?.message || String(e), 'error');

export async function runJob(jobId, statusEl) {
  let stop = null;
  try {
    for (;;) {
      const j = await api(`/jobs/${jobId}`);
      if (statusEl) statusEl.textContent = j.messages.at(-1) || 'Working…';
      if (statusEl && j.can_cancel && !stop && j.status === 'running') {
        stop = h('button', {
          type: 'button',
          class: 'small',
          style: { marginLeft: '8px' },
          onclick: () => {
            stop.disabled = true;
            api(`/jobs/${jobId}/cancel`, { method: 'POST' }).catch(() => {});
          },
        }, 'Stop');
        statusEl.after(stop);
      }
      if (j.status === 'error') throw new Error(j.error);
      if (j.status === 'cancelled') throw new Error('Stopped before it finished.');
      if (j.status === 'done') return j.result;
      await sleep(700);
    }
  } finally {
    stop?.remove();
  }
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

export function rich(text, pattern, opts = null) {
  const str = text || '';
  const rx = pattern !== undefined ? tokenRegex(pattern) : tokenRegex();
  const onTokenClick = opts?.onTokenClick;
  const frag = document.createDocumentFragment();
  let last = 0;
  for (const m of str.matchAll(rx)) {
    if (!m[0]) continue;
    const tok = m[0];
    const node = onTokenClick
      ? h('button', {
          type: 'button',
          class: 'tok tok-btn',
          'data-token': tok,
          title: `Insert ${tok} at cursor`,
          onmousedown: (e) => e.preventDefault(),
          onclick: () => onTokenClick(tok),
        }, tok)
      : h('span', { class: 'tok' }, tok);
    frag.append(str.slice(last, m.index), node);
    last = m.index + tok.length;
  }
  frag.append(str.slice(last));
  return frag;
}

const DIFF_TOKEN = /<LSTag\b[^>]*>|<\/LSTag>|<\/?(?:i|b|hl|B|I)>|<[Bb][Rr]\s*\/?>|\[\d+\]|\[[A-Za-z][A-Za-z0-9]*_[\w-]+\]|\{[^{}\s]+\}|%(?:\d+\$)?[sdif]|[\p{L}\p{N}_'-]+|\s+|./gu;

export function diffTokens(oldText, newText) {
  const a = (oldText || '').match(DIFF_TOKEN) || [];
  const b = (newText || '').match(DIFF_TOKEN) || [];
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start++;
  let endA = a.length;
  let endB = b.length;
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA--;
    endB--;
  }
  const midA = a.slice(start, endA);
  const midB = b.slice(start, endB);
  const ops = [];
  if (start > 0) ops.push({ type: 'eq', text: a.slice(0, start).join('') });

  if (!midA.length && !midB.length) {
    // identical
  } else if (midA.length * midB.length > 250000) {
    if (midA.length) ops.push({ type: 'del', text: midA.join('') });
    if (midB.length) ops.push({ type: 'add', text: midB.join('') });
  } else {
    const m = midA.length;
    const n = midB.length;
    const dp = Array.from({ length: m + 1 }, () => new Uint32Array(n + 1));
    for (let i = m - 1; i >= 0; i--) {
      for (let j = n - 1; j >= 0; j--) {
        dp[i][j] = midA[i] === midB[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < m && j < n) {
      if (midA[i] === midB[j]) {
        ops.push({ type: 'eq', text: midA[i] });
        i++;
        j++;
      } else if (dp[i + 1][j] >= dp[i][j + 1]) {
        ops.push({ type: 'del', text: midA[i] });
        i++;
      } else {
        ops.push({ type: 'add', text: midB[j] });
        j++;
      }
    }
    while (i < m) ops.push({ type: 'del', text: midA[i++] });
    while (j < n) ops.push({ type: 'add', text: midB[j++] });
  }

  if (endA < a.length) ops.push({ type: 'eq', text: a.slice(endA).join('') });

  const merged = [];
  for (const op of ops) {
    if (!op.text) continue;
    const last = merged[merged.length - 1];
    if (last && last.type === op.type) last.text += op.text;
    else merged.push({ ...op });
  }
  return merged;
}

export function renderDiff(oldText, newText) {
  const frag = document.createDocumentFragment();
  for (const seg of diffTokens(oldText, newText)) {
    if (seg.type === 'del') frag.append(h('span', { class: 'diff-del' }, seg.text));
    else if (seg.type === 'add') frag.append(h('span', { class: 'diff-add' }, seg.text));
    else frag.append(document.createTextNode(seg.text));
  }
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
  if (state.sessionExpired) return null;
  const id = setInterval(fn, ms);
  state.timers.push(id);
  return id;
}

let modalSeq = 0;

const FOCUSABLE_SELECTOR = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function modal(title, body, actions = [], opts = {}) {
  if (
    actions &&
    !Array.isArray(actions) &&
    !(actions instanceof Node) &&
    typeof actions === 'object' &&
    (!opts || (typeof opts === 'object' && Object.keys(opts).length === 0))
  ) {
    opts = actions;
    actions = [];
  }
  opts = opts || {};
  const prevFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const titleId = `localie-modal-title-${++modalSeq}`;
  let backdropDown = false;
  let closed = false;
  let closing = false;
  let busy = Boolean(opts.busy);

  const getFocusable = () => [...dlg.querySelectorAll(FOCUSABLE_SELECTOR)]
    .filter((el) => el instanceof HTMLElement && !el.hasAttribute('disabled') && (el.offsetParent !== null || el === document.activeElement));

  const restoreToasts = () => {
    const host = dlg.querySelector('#toasts');
    if (!host) return;
    mountToastsHost(dlg);
    if (host.childElementCount) promoteToasts();
  };

  const close = () => {
    if (closed) return;
    closed = true;
    if (dlg.open) dlg.close();
    else {
      restoreToasts();
      dlg.remove();
      if (prevFocus && prevFocus.isConnected) prevFocus.focus();
      opts.onClose?.();
    }
  };

  const requestClose = async (reason = 'user') => {
    if (closed || closing || busy) return;
    if (typeof opts.onBeforeClose === 'function') {
      closing = true;
      let allow = true;
      try {
        allow = (await opts.onBeforeClose(reason)) !== false;
      } catch {
        allow = false;
      } finally {
        closing = false;
      }
      if (!allow || closed || busy) return;
    }
    close();
  };

  const headerCloseBtn = h('button', {
    type: 'button',
    class: 'ghost small',
    'aria-label': 'Close modal',
    disabled: busy,
    onclick: () => requestClose('close-button'),
  }, opts.closeLabel || 'Close');

  let jobStatusWrap = null;
  let jobStatusEl = null;
  if (opts.jobStatus) {
    jobStatusEl = h('span', { class: 'progress-msgs modal-job-msg', 'aria-live': 'polite' });
    jobStatusWrap = h('div', {
      class: 'modal-job-status',
      'data-purpose': 'modal-job-status',
      hidden: true,
    },
    h('span', { class: 'modal-job-spinner', 'aria-hidden': 'true' }),
    jobStatusEl);
  }
  const dlg = h('dialog', {
    class: `modal${opts.narrow ? ' narrow' : opts.medium ? ' medium' : ''}`,
    role: 'dialog',
    'aria-modal': 'true',
    'aria-labelledby': titleId,
    tabindex: '-1',
    onpointerdown: (e) => { backdropDown = e.target === dlg; },
    onclick: (e) => {
      if (e.target !== dlg || busy) return;
      const r = dlg.getBoundingClientRect();
      const outside = e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      if (backdropDown || outside) requestClose('backdrop');
    },
    onkeydown: (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        requestClose('escape');
        return;
      }
      if (e.key === 'Tab') {
        const focusable = getFocusable();
        if (!focusable.length) {
          e.preventDefault();
          dlg.focus();
          return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (e.shiftKey) {
          if (document.activeElement === first || !dlg.contains(document.activeElement) || document.activeElement === dlg) {
            e.preventDefault();
            last.focus();
          }
        } else if (document.activeElement === last || !dlg.contains(document.activeElement)) {
          e.preventDefault();
          first.focus();
        }
      }
    },
  },
  h('header', {},
    opts.subtitle
      ? h('div', { class: 'modal-title-group' },
          h('h2', { id: titleId, style: { margin: 0 } }, title),
          h('p', { class: 'modal-subtitle' }, opts.subtitle))
      : h('h2', { id: titleId, style: { margin: 0 } }, title),
    h('div', { class: 'spacer' }),
    actions,
    headerCloseBtn),
  h('div', { class: 'body' }, body),
  (opts.footer || jobStatusWrap) ? h('footer', {}, jobStatusWrap, opts.footer) : null);

  dlg.addEventListener('cancel', (e) => {
    e.preventDefault();
    requestClose('cancel');
  });

  dlg.addEventListener('close', () => {
    closed = true;
    restoreToasts();
    dlg.remove();
    if (prevFocus && prevFocus.isConnected) prevFocus.focus();
    opts.onClose?.();
  });

  const setBusy = (flag) => {
    busy = Boolean(flag);
    headerCloseBtn.disabled = busy;
    if (busy) {
      dlg.dataset.busy = 'true';
      dlg.setAttribute('aria-busy', 'true');
    } else {
      delete dlg.dataset.busy;
      dlg.removeAttribute('aria-busy');
    }
  };

  const setJobActive = (active, initialMsg = '') => {
    if (!jobStatusWrap || !jobStatusEl) return;
    const on = Boolean(active);
    jobStatusWrap.hidden = !on;
    dlg.classList.toggle('is-job-active', on);
    jobStatusEl.textContent = on ? initialMsg : '';
  };

  if (busy) setBusy(true);

  document.body.append(dlg);
  dlg.showModal();
  promoteToasts();
  if (opts.initialFocus && typeof opts.initialFocus.focus === 'function') {
    opts.initialFocus.focus();
  } else {
    const first = getFocusable()[0];
    if (first) first.focus();
    else dlg.focus();
  }
  close.close = close;
  close.setBusy = setBusy;
  close.setJobActive = setJobActive;
  close.statusEl = jobStatusEl;
  close.statusWrap = jobStatusWrap;
  close.dialog = dlg;
  return close;
}

export function confirmDialog({
  title = 'Confirm',
  message = '',
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  danger = false,
} = {}) {
  return new Promise((resolve) => {
    let settled = false;
    let closeFn = () => {};
    const finish = (value) => {
      if (settled) return;
      settled = true;
      resolve(value);
    };

    const cancelBtn = h('button', {
      type: 'button',
      onclick: () => {
        finish(false);
        closeFn();
      },
    }, cancelLabel);

    const confirmBtn = h('button', {
      type: 'button',
      class: danger ? 'danger' : 'primary',
      onclick: () => {
        finish(true);
        closeFn();
      },
    }, confirmLabel);

    const body = h('div', { class: 'stack' },
      typeof message === 'string' ? h('p', { style: { margin: 0 } }, message) : message,
      h('p', { class: 'modal-hint' }, 'Press Esc to cancel'));

    closeFn = modal(title, body, [], {
      narrow: true,
      footer: [cancelBtn, confirmBtn],
      initialFocus: danger ? cancelBtn : confirmBtn,
      onClose: () => finish(false),
    });
  });
}

export async function pickFile(input, opts = {}) {
  try {
    const r = await api('/pick-file', { method: 'POST', body: opts });
    if (r.path) {
      input.value = r.path;
      input.dispatchEvent(new Event('change'));
    }
  } catch (e) {
    fail(e);
    if (input && typeof input.focus === 'function') input.focus();
  }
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
  en: 'English', ar: 'Arabic', bg: 'Bulgarian', ca: 'Catalan', cs: 'Czech', da: 'Danish', de: 'German', el: 'Greek',
  es: 'Spanish', 'es-419': 'Spanish (Latin America)', et: 'Estonian', fa: 'Persian', fi: 'Finnish', fr: 'French',
  he: 'Hebrew', hi: 'Hindi', hr: 'Croatian', hu: 'Hungarian', id: 'Indonesian', it: 'Italian', ja: 'Japanese',
  ko: 'Korean', lt: 'Lithuanian', lv: 'Latvian', ms: 'Malay', nl: 'Dutch', no: 'Norwegian', pl: 'Polish',
  pt: 'Portuguese', 'pt-br': 'Portuguese (Brazil)', ro: 'Romanian', ru: 'Russian', sk: 'Slovak', sl: 'Slovenian',
  sr: 'Serbian', sv: 'Swedish', th: 'Thai', tr: 'Turkish', uk: 'Ukrainian', vi: 'Vietnamese',
  zh: 'Chinese (Simplified)', 'zh-hans': 'Chinese (Simplified)', 'zh-hant': 'Chinese (Traditional)',
};
export const langName = (c) => LANG_NAMES[c] || state.meta?.languages?.find((l) => l.code === c)?.name || c || '?';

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
        'aria-pressed': cur === id ? 'true' : 'false',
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
  if (state.sessionExpired) return () => {};
  const controller = new AbortController();
  state.sseAbort = controller;
  let fallbackTimer = null;

  const startFallback = () => {
    if (controller.signal.aborted || state.sessionExpired || fallbackTimer || !onFallbackPoll) return;
    fallbackTimer = setInterval(() => {
      if (!controller.signal.aborted && !state.sessionExpired) onFallbackPoll();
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
    while (!controller.signal.aborted && !state.sessionExpired) {
      try {
        const qs = slug ? `?slug=${encodeURIComponent(slug)}` : '';
        const res = await fetch(`/api/events${qs}`, {
          headers: { 'X-Localie-Token': API_TOKEN, Accept: 'text/event-stream' },
          signal: controller.signal,
        });
        if (res.status === 403) {
          let data = null;
          try { data = await res.json(); } catch { /* empty */ }
          if (checkSessionExpired(res, data)) {
            stopFallback();
            return;
          }
        }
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
export async function deleteProjectWithRestoreGuard(slug, name, restore) {
  try {
    return await api(`/p/${encodeURIComponent(slug)}?restore=${restore ? '1' : '0'}`, {
      method: 'DELETE',
      body: { restore },
    });
  } catch (e) {
    if (restore && e?.status === 409 && (e.code || e.data?.code) === 'restore_failed') {
      const ok = await confirmDialog({
        title: 'Could not restore original game files',
        message: h('div', { class: 'stack', style: { gap: '8px' } },
          h('div', { class: 'issue error' }, e.message || 'Original game files could not be restored.'),
          h('p', { style: { margin: 0 } },
            `Project "${name}" and its backup metadata were kept intact. Do you want to delete the project anyway without restoring the game files?`)),
        confirmLabel: 'Delete without restoring',
        danger: true,
      });
      if (!ok) return null;
      return await api(`/p/${encodeURIComponent(slug)}?restore=1&force_delete_without_restore=1`, {
        method: 'DELETE',
        body: { restore: true, force_delete_without_restore: true },
      });
    }
    throw e;
  }
}

export function openDeleteProjectModal(project, onDeleted) {
  const slug = project.slug;
  const name = project.name || slug;
  const broken = isBrokenProject(project);
  const totalStrings = broken ? 0 : (project.total ?? project.stats?.total ?? project.active ?? 0);
  const hasGameDir = !broken && Boolean(project.game_dir || project.settings?.game_dir);

  const restoreBox = h('input', { type: 'checkbox', checked: hasGameDir });
  const confirmId = `confirm-delete-${++modalSeq}`;
  const confirmInput = h('input', {
    id: confirmId,
    type: 'text',
    placeholder: slug,
    autocomplete: 'off',
    spellcheck: 'false',
  });
  const statusEl = h('span', { class: 'progress-msgs' });
  let closeFn = () => {};

  const matches = () => {
    const val = confirmInput.value.trim();
    return val === slug || val === name;
  };

  const cancelBtn = h('button', {
    type: 'button',
    onclick: () => closeFn(),
  }, 'Cancel');

  const delBtn = h('button', {
    type: 'button',
    class: 'danger',
    disabled: true,
    onclick: async () => {
      if (!matches()) return;
      delBtn.disabled = true;
      statusEl.textContent = 'Deleting project…';
      try {
        const restore = !broken && restoreBox.checked;
        const res = await deleteProjectWithRestoreGuard(slug, name, restore);
        if (!res) {
          statusEl.textContent = '';
          delBtn.disabled = !matches();
          return;
        }
        closeFn();
        const extra = res?.restored ? ' Original game files were restored.' : '';
        toast(`Deleted "${name}".${extra}`, 'ok');
        if (onDeleted) await onDeleted(res);
      } catch (e) {
        fail(e);
        statusEl.textContent = '';
        delBtn.disabled = !matches();
      }
    },
  }, 'Delete project permanently');

  confirmInput.addEventListener('input', () => {
    delBtn.disabled = !matches();
  });

  const body = h('div', { class: 'stack', style: { gap: '12px' } },
    h('div', { class: 'danger-box' },
      h('b', {}, broken ? 'This permanently deletes the broken project folder ' : 'This permanently deletes the project folder '),
      h('code', {}, slug),
      totalStrings > 0
        ? ` including its database (${fmt(totalStrings)} strings), translations, glossary, batch logs, and builds.`
        : ' and all of its local data.'),
    broken ? null : h('label', { class: 'check' }, restoreBox, 'Put original game files back into the game first (if exported/backed up)'),
    h('div', { class: 'stack', style: { gap: '5px' } },
      h('label', { for: confirmId, class: 'small' }, 'Type ', h('code', {}, slug), ' to confirm'),
      confirmInput,
      h('p', { class: 'modal-hint' }, 'Press Esc to cancel')),
    statusEl);

  closeFn = modal(`Delete "${name}"?`, body, [], {
    narrow: true,
    footer: [cancelBtn, delBtn],
    initialFocus: cancelBtn,
  });
}

export async function openRescanModal(info) {
  const slug = info.slug;
  const name = info.name || slug;
  const totalStrings = info.total ?? info.stats?.total ?? info.active ?? 0;
  let gameDir = info.game_dir || info.settings?.game_dir || '';
  if (!gameDir) {
    try {
      const g = await api(`/p/${encodeURIComponent(slug)}/game`);
      gameDir = g.game_dir || '';
    } catch { /* ignore */ }
  }
  const delOld = h('input', { type: 'checkbox', checked: false });
  const restoreBox = h('input', { type: 'checkbox', checked: Boolean(gameDir), disabled: true });
  const confirmId = `confirm-rescan-delete-${++modalSeq}`;
  const confirmInput = h('input', {
    id: confirmId,
    type: 'text',
    placeholder: slug,
    autocomplete: 'off',
    spellcheck: 'false',
  });
  const dangerSection = h('div', { class: 'stack', style: { gap: '10px', display: 'none' }, hidden: true },
    h('div', { class: 'danger-box' },
      h('b', {}, 'This permanently deletes the project folder '),
      h('code', {}, slug),
      totalStrings > 0
        ? ` including its database (${fmt(totalStrings)} strings), translations, glossary, batch logs, and builds.`
        : ' and all of its local data.'),
    h('div', { class: 'stack', style: { gap: '5px' } },
      h('label', { for: confirmId, class: 'small' }, 'Type ', h('code', {}, slug), ' to confirm'),
      confirmInput));
  const statusEl = h('span', { class: 'progress-msgs' });
  let closeFn = () => {};

  const matches = () => {
    const val = confirmInput.value.trim();
    return val === slug || val === name;
  };

  const cancelBtn = h('button', {
    type: 'button',
    onclick: () => closeFn(),
  }, 'Cancel');

  const goBtn = h('button', {
    type: 'button',
    onclick: async () => {
      if (delOld.checked && !matches()) return;
      goBtn.disabled = true;
      try {
        if (delOld.checked) {
          statusEl.textContent = 'Removing old project…';
          const restore = restoreBox.checked;
          const res = await deleteProjectWithRestoreGuard(slug, name, restore);
          if (!res) {
            statusEl.textContent = '';
            goBtn.disabled = delOld.checked ? !matches() : false;
            return;
          }
          clearDirtyGuard();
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
        goBtn.disabled = delOld.checked ? !matches() : false;
      }
    },
  }, 'Continue to folder scanner');

  const syncDeleteState = () => {
    const deleting = delOld.checked;
    restoreBox.disabled = !deleting;
    dangerSection.hidden = !deleting;
    dangerSection.style.display = deleting ? 'flex' : 'none';
    if (!deleting) confirmInput.value = '';
    goBtn.className = deleting ? 'danger' : '';
    goBtn.textContent = deleting ? 'Delete project & re-scan' : 'Continue to folder scanner';
    goBtn.disabled = deleting ? !matches() : false;
  };
  delOld.addEventListener('change', syncDeleteState);
  confirmInput.addEventListener('input', () => {
    if (delOld.checked) goBtn.disabled = !matches();
  });
  syncDeleteState();

  const body = h('div', { class: 'stack', style: { gap: '12px' } },
    h('p', { style: { margin: 0 } }, 'Start a fresh scan using the game folder from ', h('b', {}, name), '.'),
    gameDir ? h('div', { class: 'small mono text-block' }, gameDir) : h('div', { class: 'small muted' }, 'No game folder saved; you can pick one on the scanner page.'),
    h('label', { class: 'check' }, delOld, 'Delete this current project first (so you can reuse the same project name)'),
    h('label', { class: 'check' }, restoreBox, 'Put original game files back into the game before scanning'),
    dangerSection,
    h('p', { class: 'modal-hint' }, 'Press Esc to cancel'),
    statusEl);

  closeFn = modal('Re-scan & start anew', body, [], {
    narrow: true,
    footer: [cancelBtn, goBtn],
    initialFocus: cancelBtn,
  });
}
