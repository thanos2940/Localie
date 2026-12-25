// Localie GUI — zero-build ES module entry point (API & SSE requests authenticate via X-Localie-Token in ./js/core.js).
import {
  $, api, clearDirtyGuard, confirmDiscardChanges, connectEvents, fill, fmt, h, hasUnsavedChanges, initTheme, isBrokenProject, main, renderThemeSwitcher, select, showSessionExpiredBanner, state,
} from './js/core.js';
import { ensureDoctor, renderEnvironmentPill } from './js/doctor.js';
import { home } from './js/home.js';
import { overview } from './js/overview.js';
import { strings } from './js/strings.js';
import { glossaryPage } from './js/glossary.js';
import { context } from './js/context.js';
import { agentsPage } from './js/agents.js';
import { qaPage } from './js/qa.js';
import { tmPage } from './js/tm.js';
import { buildPage } from './js/build.js';
import { settings } from './js/settings.js';
import { providersPage } from './js/providers.js';
import { workspaceGlossaryPage } from './js/workspace_glossary.js';

initTheme();
renderThemeSwitcher($('#theme-switch'));

const skipLink = $('.skip-link');
if (skipLink && main) {
  skipLink.addEventListener('click', (e) => {
    e.preventDefault();
    main.focus();
  });
}

const PAGES = {
  overview,
  strings,
  glossary: glossaryPage,
  context,
  agents: agentsPage,
  qa: qaPage,
  tm: tmPage,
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
  ['tm', 'TM & interchange'],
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
    .filter((p) => !isBrokenProject(p) && p.runner?.running)
    .map((p) => ({ slug: p.slug, status: p.runner.status, lanes_active: p.runner.lanes_active }));
  updateLiveBadgeFromRunners(active);
}

async function renderSidebar(page) {
  const projects = await api('/projects');
  state.projects = projects;
  const healthy = projects.filter((p) => !isBrokenProject(p));
  updateLiveBadge(healthy);

  const sw = $('#project-switch');
  sw.replaceChildren(select([['', 'All projects…'], ...healthy.map((p) => [p.slug, p.name])], state.slug || '', {
    onchange: async (e) => {
      const nextSlug = e.target.value;
      const prevSlug = state.slug || '';
      if (nextSlug === prevSlug) return;
      if (hasUnsavedChanges()) {
        const ok = await confirmDiscardChanges({
          message: 'You have unsaved changes. Switching projects will discard them.',
        });
        if (!ok) {
          e.target.value = prevSlug;
          return;
        }
        clearDirtyGuard();
      }
      location.hash = nextSlug ? `#/p/${nextSlug}/overview` : '#/';
    },
  }));

  const langSw = $('#lang-switch');
  if (langSw) {
    const activeGroup = state.info?.game_group || healthy.find((p) => p.slug === state.slug)?.game_group;
    const siblings = state.slug && activeGroup
      ? healthy.filter((p) => p.game_group === activeGroup)
      : [];
    if (siblings.length > 1) {
      const targetPage = PAGES[page] ? page : 'overview';
      langSw.replaceChildren(
        h('div', { class: 'lang-switch-wrap' },
          h('label', { class: 'lang-switch-label', for: 'sibling-lang-select' }, 'Language'),
          select(
            siblings.map((p) => [p.slug, `${p.target_lang} (${p.target_code})`]),
            state.slug,
            {
              id: 'sibling-lang-select',
              'aria-label': 'Switch target language',
              onchange: async (e) => {
                const nextSlug = e.target.value;
                const prevSlug = state.slug || '';
                if (!nextSlug || nextSlug === prevSlug) return;
                if (hasUnsavedChanges()) {
                  const ok = await confirmDiscardChanges({
                    message: 'You have unsaved changes. Switching languages will discard them.',
                  });
                  if (!ok) {
                    e.target.value = prevSlug;
                    return;
                  }
                  clearDirtyGuard();
                }
                location.hash = `#/p/${nextSlug}/${targetPage}`;
              },
            },
          )),
      );
    } else {
      langSw.replaceChildren();
    }
  }

  const wsCount = state.meta?.workspace_glossary_count || 0;
  const sharedGlossaryLink = () => h('a', {
    href: '#/glossary',
    class: page === 'workspace_glossary' ? 'active' : '',
    'aria-current': page === 'workspace_glossary' ? 'page' : null,
  }, 'Shared Glossary', wsCount > 0 ? h('span', { class: 'count' }, fmt(wsCount)) : null);

  const nav = $('#nav');
  nav.replaceChildren();
  if (!state.slug || !state.info) {
    nav.append(
      h('a', { href: '#/', class: page === 'home' ? 'active' : '', 'aria-current': page === 'home' ? 'page' : null }, 'Projects'),
      sharedGlossaryLink(),
      h('a', { href: '#/providers', class: page === 'providers' ? 'active' : '', 'aria-current': page === 'providers' ? 'page' : null }, 'Providers & Keys'),
    );
    return;
  }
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
    nav.append(h('a', { href: `#/p/${state.slug}/${id}`, class: id === page ? 'active' : '', 'aria-current': id === page ? 'page' : null },
      label,
      counts[id] ? h('span', { class: 'count' }, counts[id]) : null));
  }
  nav.append(
    h('div', { class: 'nav-sep', role: 'separator' }),
    sharedGlossaryLink(),
    h('a', { href: '#/providers', class: page === 'providers' ? 'active' : '', 'aria-current': page === 'providers' ? 'page' : null }, 'Providers & Keys'),
  );
}

state.onSidebarRefresh = () => {
  const { parts } = parseHash();
  const active = parts[0] === 'p' && parts[1]
    ? (parts[2] || 'overview')
    : (parts[0] === 'providers' ? 'providers' : (parts[0] === 'glossary' ? 'workspace_glossary' : 'home'));
  return renderSidebar(active).catch(() => {});
};

state.onRouteRefresh = () => route();

function renderTools() {
  renderEnvironmentPill($('#tools'));
}

state.onSidebarDoctorRefresh = () => renderTools();

const sidebar = $('#sidebar');
const sidebarToggle = $('#sidebar-toggle');

function setSidebarOpen(open) {
  if (!sidebar || !sidebarToggle) return;
  sidebar.classList.toggle('open', open);
  sidebarToggle.setAttribute('aria-expanded', String(open));
  sidebarToggle.textContent = open ? 'Close' : 'Menu';
}

if (sidebarToggle) {
  sidebarToggle.addEventListener('click', () => {
    setSidebarOpen(!sidebar.classList.contains('open'));
  });
}

let lastCommittedHash = location.hash || '#/';

function syncProjectSwitch() {
  const sel = $('#project-switch select');
  if (sel) sel.value = state.slug || '';
  const langSel = $('#sibling-lang-select');
  if (langSel) langSel.value = state.slug || '';
}

function hashFromUrl(url) {
  if (!url) return '';
  try {
    return new URL(url, location.href).hash || '#/';
  } catch {
    const idx = url.indexOf('#');
    return idx >= 0 ? url.slice(idx) : '#/';
  }
}

function restoreHash(prevHash) {
  const target = prevHash || '#/';
  if (typeof history !== 'undefined' && typeof history.replaceState === 'function') {
    history.replaceState(null, '', target);
  } else {
    location.hash = target;
  }
  syncProjectSwitch();
}

async function guardSidebarLinkClick(e) {
  const link = e.target?.closest?.('a[href^="#"]');
  if (!link) return;
  if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
  const href = link.getAttribute('href');
  if (!href || href === (location.hash || '#/')) return;
  if (!hasUnsavedChanges()) return;
  e.preventDefault();
  const ok = await confirmDiscardChanges();
  if (!ok) return;
  clearDirtyGuard();
  location.hash = href;
}

if (sidebar) {
  sidebar.addEventListener('click', guardSidebarLinkClick);
}

async function route() {
  setSidebarOpen(false);
  if (state.sessionExpired) {
    showSessionExpiredBanner();
    return;
  }
  clearDirtyGuard();
  lastCommittedHash = location.hash || '#/';
  state.timers.forEach(clearInterval);
  state.timers = [];
  state.onStateChange = null;
  state.onDoctorRefresh = null;

  const { parts, params } = parseHash();
  try {
    if (!state.meta) {
      const [meta, doctor] = await Promise.all([
        api('/meta'),
        ensureDoctor().catch(() => null),
      ]);
      state.meta = meta;
      if (doctor) state.doctor = doctor;
      renderTools();
    }
    if (parts[0] === 'p' && parts[1]) {
      state.slug = parts[1];
      state.info = await api(`/p/${state.slug}`);
      const page = PAGES[parts[2]] ? parts[2] : 'overview';
      await renderSidebar(page);
      main.replaceChildren();
      await PAGES[page](params);
    } else if (parts[0] === 'glossary') {
      state.slug = null;
      state.info = null;
      await renderSidebar('workspace_glossary');
      main.replaceChildren();
      await workspaceGlossaryPage(params);
    } else if (parts[0] === 'providers') {
      state.slug = null;
      state.info = null;
      await renderSidebar('providers');
      main.replaceChildren();
      await providersPage(params);
    } else {
      state.slug = null;
      state.info = null;
      await renderSidebar('home');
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
        let sidebarDirty = false;
        if (payload.stats) {
          if (JSON.stringify(state.info.stats) !== JSON.stringify(payload.stats)) {
            sidebarDirty = true;
          }
          state.info.stats = payload.stats;
        }
        if (payload.runner) {
          const nextRunner = {
            running: Boolean(payload.runner.running),
            status: payload.runner.status,
            message: payload.runner.message,
          };
          const prevRunner = state.info.runner || {};
          if (
            Boolean(prevRunner.running) !== nextRunner.running ||
            prevRunner.status !== nextRunner.status ||
            prevRunner.message !== nextRunner.message
          ) {
            sidebarDirty = true;
          }
          state.info.runner = nextRunner;
        }
        if (sidebarDirty) state.onSidebarRefresh?.();
      }
      if (state.onStateChange) state.onStateChange(payload);
    }, () => {
      api('/projects').then((list) => {
        state.projects = list;
        updateLiveBadge(list);
      }).catch(() => {});
    });
  } catch (e) {
    if (state.sessionExpired) {
      showSessionExpiredBanner();
      return;
    }
    main.replaceChildren(h('div', { class: 'card' },
      h('h2', {}, 'Something went wrong'),
      h('p', {}, e.message),
      h('div', { class: 'row', style: { marginTop: '10px' } },
        h('a', { class: 'btn primary', href: '#/' }, 'Back to Projects'))));
  }
}

async function onHashChange(e) {
  const prevHash = hashFromUrl(e?.oldURL) || lastCommittedHash;
  const nextHash = location.hash || '#/';
  if (nextHash === prevHash) return;
  if (hasUnsavedChanges()) {
    const ok = await confirmDiscardChanges();
    if (!ok) {
      restoreHash(prevHash);
      return;
    }
    clearDirtyGuard();
  }
  await route();
}

window.addEventListener('hashchange', onHashChange);
route();
