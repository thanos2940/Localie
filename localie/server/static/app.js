// Localie GUI — zero-build ES module entry point (API & SSE requests authenticate via X-Localie-Token in ./js/core.js).
import {
  $, api, connectEvents, disconnectEvents, fill, fmt, h, initTheme, isAbortError, main, renderThemeSwitcher, select, state,
} from './js/core.js';
import { home } from './js/home.js';
import { overview } from './js/overview.js';
import { strings } from './js/strings.js';
import { glossaryPage } from './js/glossary.js';
import { context } from './js/context.js';
import { agentsPage } from './js/agents.js';
import { qaPage } from './js/qa.js';
import { buildPage } from './js/build.js';
import { settings } from './js/settings.js';

initTheme();
renderThemeSwitcher($('#theme-switch'));

const PAGES = {
  overview,
  strings,
  glossary: glossaryPage,
  context,
  agents: agentsPage,
  qa: qaPage,
  build: buildPage,
  settings,
};

const NAV = [
  ['overview', 'Overview'],
  ['strings', 'Strings'],
  ['glossary', 'Glossary'],
  ['context', 'Context & style'],
  ['agents', 'Agents & tasks'],
  ['qa', 'Quality checks'],
  ['build', 'Game files & export'],
  ['settings', 'Settings'],
];

function parseHash() {
  const [path, query] = location.hash.replace(/^#/, '').split('?');
  return { parts: path.split('/').filter(Boolean), params: Object.fromEntries(new URLSearchParams(query || '')) };
}

function updateLiveBadgeFromRunners(activeRunners) {
  const host = $('#live-pill');
  if (!host) return;
  const active = (activeRunners || []).filter(Boolean);
  if (!active.length) {
    fill(host);
    return;
  }
  const bySlug = new Map((state.projects || []).map((p) => [p.slug, p.name]));
  const target = state.slug && active.find((r) => r.slug === state.slug) ? state.slug : active[0].slug;
  const name = bySlug.get(active[0].slug) || active[0].slug;
  const label = active.length === 1
    ? `${name}: ${active[0].status || 'running'}`
    : `${active.length} active agents`;
  fill(host, h('a', {
    class: 'live-badge',
    href: `#/p/${target}/agents`,
    title: active.map((r) => `${bySlug.get(r.slug) || r.slug} (${r.status || 'running'})`).join('\n'),
  }, h('span', { class: 'pulse-dot' }), h('span', { style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' } }, label)));
}

function updateLiveBadge(projects) {
  const active = (projects || [])
    .filter((p) => p.runner?.running)
    .map((p) => ({ slug: p.slug, status: p.runner.status, lanes_active: p.runner.lanes_active }));
  updateLiveBadgeFromRunners(active);
}

function renderNav(page) {
  const nav = $('#nav');
  nav.replaceChildren();
  if (!state.slug || !state.info) return;
  const s = state.info.stats;
  const counts = {
    strings: `${s.percent}%`,
    glossary: fmt((s.glossary.approved || 0) + (s.glossary.proposed || 0)),
    agents: state.info.runner?.running
      ? h('span', { class: 'pulse-dot', style: { color: 'var(--ok)', marginRight: 0 } })
      : (s.tasks.open ? `${s.tasks.open} open` : ''),
    qa: s.flagged ? fmt(s.flagged) : '',
  };
  for (const [id, label] of NAV) {
    nav.append(h('a', { href: `#/p/${state.slug}/${id}`, class: id === page ? 'active' : '' },
      label,
      counts[id] ? h('span', { class: 'count' }, counts[id]) : null));
  }
}

async function renderSidebar(page, { signal } = {}) {
  const projects = await api('/projects', { signal });
  if (signal?.aborted) return;
  state.projects = projects;
  updateLiveBadge(projects);

  const sw = $('#project-switch');
  sw.replaceChildren(select([['', 'All projects…'], ...projects.map((p) => [p.slug, p.name])], state.slug || '', {
    onchange: (e) => { location.hash = e.target.value ? `#/p/${e.target.value}/overview` : '#/'; },
  }));

  renderNav(page);
}

state.onSidebarRefresh = () => renderSidebar(parseHash().parts[2] || 'overview').catch(() => {});

function renderTools() {
  const t = state.meta.tools;
  const line = (ok, label) => h('div', {}, h('span', { class: `dot ${ok ? 'on' : 'off'}` }), label);
  $('#tools').replaceChildren(
    line(t.lslib, 'LSLib'),
    line(t.claude, 'Claude Code'),
    line(t.antigravity, 'Antigravity'),
    line(t.gemini, 'Gemini CLI'),
    h('div', { title: 'Extracts AES keys from Unreal Engine 4/5 executables (tools/aesdumpster/AESDumpster-Win64.exe)' },
      h('span', { class: `dot ${t.aesdumpster ? 'on' : 'off'}` }), 'AESDumpster'),
    h('div', { title: 'Unreal Engine 5 IoStore (.utoc/.ucas) tool (tools/retoc/retoc.exe)' },
      h('span', { class: `dot ${t.retoc ? 'on' : 'off'}` }), 'retoc'),
    h('div', { title: 'Total War packs and some other archives (pip install zstandard)' },
      h('span', { class: `dot ${t.zstd ? 'on' : 'off'}` }), 'Zstandard'),
    h('div', { title: 'Oodle-compressed Unreal paks (pip install pyooz)' },
      h('span', { class: `dot ${t.oodle ? 'on' : 'off'}` }), 'Oodle'),
    h('div', { class: 'small', style: { marginTop: '6px' } }, `Localie ${state.meta.version}`));
}

let routeGen = 0;
let routeAbort = null;

async function route() {
  const gen = ++routeGen;
  if (routeAbort) routeAbort.abort();
  const controller = new AbortController();
  routeAbort = controller;
  const { signal } = controller;
  const isCurrent = () => gen === routeGen && !signal.aborted;

  disconnectEvents();
  state.timers.forEach(clearInterval);
  state.timers = [];
  state.onStateChange = null;

  const { parts, params } = parseHash();
  const isProjectRoute = parts[0] === 'p' && Boolean(parts[1]);

  try {
    if (!state.meta) {
      const meta = await api('/meta', { signal });
      if (!isCurrent()) return;
      state.meta = meta;
      renderTools();
    }
    if (isProjectRoute) {
      const slug = parts[1];
      const page = PAGES[parts[2]] ? parts[2] : 'overview';
      state.slug = slug;
      state.info = null;
      await renderSidebar(page, { signal });
      if (!isCurrent()) return;
      const info = await api(`/p/${slug}`, { signal });
      if (!isCurrent()) return;
      state.info = info;
      renderNav(page);
      main.replaceChildren();
      await PAGES[page](params, { signal });
      if (!isCurrent()) return;
    } else {
      state.slug = null;
      state.info = null;
      await renderSidebar(null, { signal });
      if (!isCurrent()) return;
      main.replaceChildren();
      await home(params, { signal });
      if (!isCurrent()) return;
    }

    // Connect SSE for live updates (runner status, active pill, page live refresh)
    if (!state.sessionExpired && isCurrent()) {
      connectEvents(state.slug || '', (evName, payload) => {
        if (evName !== 'state' || !payload || typeof payload !== 'object') return;
        if (Array.isArray(payload.active_runners)) {
          updateLiveBadgeFromRunners(payload.active_runners);
        }
        if (payload.slug && payload.slug === state.slug && state.info) {
          if (payload.stats) state.info.stats = payload.stats;
          if (payload.runner) {
            state.info.runner = {
              running: Boolean(payload.runner.running),
              status: payload.runner.status,
              message: payload.runner.message,
            };
          }
        }
        if (state.onStateChange) state.onStateChange(payload);
      }, () => {
        if (state.sessionExpired) return;
        api('/projects').then((list) => {
          state.projects = list;
          updateLiveBadge(list);
        }).catch(() => {});
      });
    }
  } catch (e) {
    if (isAbortError(e) || !isCurrent()) return;
    state.info = null;
    renderNav(null);
    main.replaceChildren(h('section', { class: 'card error-card' },
      h('h2', {}, isProjectRoute ? 'Could not load project' : 'Something went wrong'),
      h('p', {}, e?.message || String(e)),
      h('div', { class: 'row error-actions' },
        h('button', { type: 'button', class: 'primary', onclick: () => route() }, 'Retry'),
        h('button', { type: 'button', onclick: () => { location.hash = '#/'; } }, 'Back to projects'))));
  }
}

window.addEventListener('hashchange', route);
route();
