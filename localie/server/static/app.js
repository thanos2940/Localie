// Localie GUI — zero-build ES module entry point (API & SSE requests authenticate via X-Localie-Token in ./js/core.js).
import {
  $, api, connectEvents, fill, fmt, h, initTheme, main, renderThemeSwitcher, select, state,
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

async function renderSidebar(page) {
  const projects = await api('/projects');
  state.projects = projects;
  updateLiveBadge(projects);

  const sw = $('#project-switch');
  sw.replaceChildren(select([['', 'All projects…'], ...projects.map((p) => [p.slug, p.name])], state.slug || '', {
    onchange: (e) => { location.hash = e.target.value ? `#/p/${e.target.value}/overview` : '#/'; },
  }));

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

let currentBasePath = null;
let revertingHash = false;

function runCleanups() {
  state.timers.forEach(clearInterval);
  state.timers = [];
  state.onStateChange = null;
  state.onParamsChange = null;
  state.beforeLeave = null;
  const fns = state.cleanups.splice(0);
  for (const fn of fns) {
    try { fn(); } catch { /* ignore */ }
  }
}

async function route() {
  runCleanups();

  const { parts, params } = parseHash();
  state.currentHash = location.hash || '#/';
  currentBasePath = parts.join('/');

  try {
    if (!state.meta) {
      state.meta = await api('/meta');
      renderTools();
    }
    if (parts[0] === 'p' && parts[1]) {
      state.slug = parts[1];
      state.info = await api(`/p/${state.slug}`);
      const page = PAGES[parts[2]] ? parts[2] : 'overview';
      await renderSidebar(page);
      main.replaceChildren();
      await PAGES[page](params);
    } else {
      state.slug = null;
      state.info = null;
      await renderSidebar(null);
      main.replaceChildren();
      await home(params);
    }

    // Connect SSE for live updates (runner status, active pill, page live refresh)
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
      api('/projects').then((list) => {
        state.projects = list;
        updateLiveBadge(list);
      }).catch(() => {});
    });
  } catch (e) {
    main.replaceChildren(h('div', { class: 'card' }, h('h2', {}, 'Something went wrong'), h('p', {}, e.message)));
  }
}

function onNavigate() {
  if (revertingHash) {
    revertingHash = false;
    return;
  }
  const nextHash = location.hash || '#/';
  if (nextHash === state.currentHash) return;

  const { parts, params } = parseHash();
  const nextBasePath = parts.join('/');

  if (nextBasePath === currentBasePath && state.onParamsChange) {
    state.currentHash = nextHash;
    state.onParamsChange(params);
    return;
  }

  if (state.beforeLeave && !state.beforeLeave()) {
    revertingHash = true;
    location.hash = state.currentHash;
    const swSel = $('#project-switch select');
    if (swSel) swSel.value = state.slug || '';
    return;
  }

  route();
}

window.addEventListener('hashchange', onNavigate);
window.addEventListener('popstate', onNavigate);
route();
