import {
  api, bar, fail, fill, fmt, h, head, main, pct, state, toast,
} from './core.js';
import { runPatchFlow } from './patch.js';

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) el.setAttribute(k, String(v));
  }
  return el;
}

function completionVisual(i) {
  const s = i.stats || {};
  const bs = s.by_status || {};
  const slug = state.slug;
  const stuck = s.stuck || 0;
  const pureNew = Math.max(0, (bs.new || 0) - stuck);

  const segments = [
    { key: 'reviewed', label: 'Reviewed', count: bs.reviewed || 0, color: 'var(--ok)', filter: 'reviewed' },
    { key: 'checked', label: 'Checked', count: bs.checked || 0, color: 'var(--accent)', filter: 'checked' },
    { key: 'translated', label: 'Translated', count: bs.translated || 0, color: 'var(--warn)', filter: 'translated' },
    { key: 'claimed', label: 'Claimed', count: bs.claimed || 0, color: 'var(--info)', filter: 'claimed' },
    { key: 'new', label: 'New', count: pureNew, color: 'var(--muted)', filter: 'todo' },
    { key: 'stuck', label: 'Stuck', count: stuck, color: 'var(--err)', filter: 'stuck' },
    { key: 'skip', label: 'Skipped', count: bs.skip || 0, color: 'var(--dim)', filter: 'skip' },
  ];

  // SVG Donut over active strings (excluding skip) so center % matches s.percent
  const r = 46;
  const circ = 2 * Math.PI * r;
  const svg = svgEl('svg', { viewBox: '0 0 120 120', role: 'img', 'aria-label': `${s.percent}% translated` });
  svg.append(svgEl('circle', { cx: 60, cy: 60, r, fill: 'none', stroke: 'var(--panel-2)', 'stroke-width': 13 }));

  const activeTotal = Math.max(1, s.active || 0);
  let offset = 0;
  for (const seg of segments) {
    if (seg.key === 'skip' || !seg.count) continue;
    const len = (seg.count / activeTotal) * circ;
    svg.append(svgEl('circle', {
      cx: 60,
      cy: 60,
      r,
      fill: 'none',
      stroke: seg.color,
      'stroke-width': 13,
      'stroke-dasharray': `${len} ${circ}`,
      'stroke-dashoffset': -offset,
    }));
    offset += len;
  }

  const donut = h('div', { class: 'donut-wrap' },
    svg,
    h('div', { class: 'donut-center' },
      h('div', { class: 'pct' }, `${s.percent ?? 0}%`),
      h('div', { class: 'lbl' }, 'Done')));

  const totalAll = Math.max(1, s.total || 0);
  const segBar = h('div', { class: 'seg-bar', title: `${fmt(s.done)} of ${fmt(s.active)} active strings (${fmt(s.total)} total)` },
    segments.filter((seg) => seg.count > 0).map((seg) => {
      const w = (seg.count / totalAll) * 100;
      return h('a', {
        href: `#/p/${slug}/strings?status=${seg.filter}`,
        style: { width: `${w}%`, background: seg.color },
        title: `${seg.label}: ${fmt(seg.count)} (${pct(seg.count, totalAll)}%)`,
      });
    }));

  const legend = h('div', { class: 'seg-legend' },
    segments.map((seg) => {
      const p = pct(seg.count, totalAll);
      return h('a', { class: 'legend-item', href: `#/p/${slug}/strings?status=${seg.filter}` },
        h('span', { class: 'legend-swatch', style: { background: seg.color } }),
        h('span', {}, `${seg.label}: `),
        h('b', {}, fmt(seg.count)),
        h('span', { class: 'muted small' }, `(${p}%)`));
    }));

  return h('div', { class: 'card' },
    h('div', { class: 'completion-hero' },
      donut,
      h('div', { class: 'stack', style: { gap: '8px' } },
        h('div', { class: 'row between' },
          h('h2', { style: { margin: 0 } }, `${s.percent ?? 0}% translated`),
          h('span', { class: 'muted' }, `${fmt(s.done)} of ${fmt(s.active)} active · ${fmt(s.unique_left)} unique texts left`)),
        segBar,
        legend)));
}

function pipelineStepper(i) {
  const s = i.stats || {};
  const g = s.glossary || {};
  const pipe = i.pipeline || {
    context_ready: true,
    style_ready: true,
    glossary_approved: g.approved || 0,
    glossary_proposed: g.proposed || 0,
    glossary_candidates: g.candidate || 0,
    translated_pct: s.percent || 0,
    qa_run: Boolean(i.qa),
    qa_flagged: s.flagged || 0,
    exported: false,
  };
  const slug = state.slug;

  const glossApproved = g.approved ?? pipe.glossary_approved ?? 0;
  const glossProposed = g.proposed ?? pipe.glossary_proposed ?? 0;
  const glossCand = g.candidate ?? pipe.glossary_candidates ?? 0;
  const translatedPct = s.percent ?? pipe.translated_pct ?? 0;
  const qaFlagged = s.flagged ?? pipe.qa_flagged ?? 0;

  const steps = [
    {
      num: 1,
      title: 'Scan',
      href: `#/p/${slug}/build`,
      done: (s.total || 0) > 0,
      sub: s.total ? `${fmt(s.active)} active strings` : 'Import game text',
    },
    {
      num: 2,
      title: 'Context & Style',
      href: `#/p/${slug}/context`,
      done: Boolean(pipe.context_ready && pipe.style_ready),
      sub: pipe.context_ready && pipe.style_ready ? 'Guides ready' : 'Needs context or style',
    },
    {
      num: 3,
      title: 'Glossary',
      href: `#/p/${slug}/glossary`,
      done: glossApproved > 0 && glossProposed === 0,
      sub: `${fmt(glossApproved)} approved · ${fmt(glossCand)} cand.`,
    },
    {
      num: 4,
      title: 'Translate',
      href: `#/p/${slug}/agents`,
      done: translatedPct >= 100,
      sub: i.runner?.running ? `Running (${translatedPct}%)` : `${translatedPct}% complete`,
    },
    {
      num: 5,
      title: 'Review',
      href: `#/p/${slug}/qa`,
      done: Boolean(pipe.qa_run) && qaFlagged === 0,
      sub: pipe.qa_run ? `${fmt(qaFlagged)} flagged` : 'QA not run yet',
    },
    {
      num: 6,
      title: 'Export',
      href: `#/p/${slug}/build`,
      done: Boolean(pipe.exported),
      sub: pipe.exported ? 'Exported to game' : 'Ready when you are',
    },
  ];

  let activeAssigned = false;
  const nodes = steps.map((st) => {
    let cls = 'pending';
    if (st.done) cls = 'done';
    else if (!activeAssigned) {
      cls = 'active';
      activeAssigned = true;
    }
    return h('a', { class: `step-node ${cls}`, href: st.href },
      h('div', { class: 'step-top' },
        h('span', { class: 'step-num' }, st.done ? '✓' : String(st.num)),
        st.num === 4 && i.runner?.running ? h('span', { class: 'pulse-dot', style: { color: 'var(--ok)' } }) : null),
      h('div', { class: 'step-title' }, `${st.num}. ${st.title}`),
      h('div', { class: 'step-sub' }, st.sub));
  });

  return h('div', { class: 'card' },
    h('div', { class: 'row between', style: { marginBottom: '10px' } },
      h('h2', { style: { margin: 0 } }, 'Translation Pipeline'),
      h('span', { class: 'small muted' }, 'Click any stage to open it')),
    h('div', { class: 'stepper' }, nodes));
}

const SSE_THROTTLE_MS = 300;
const SECTIONS_PAGE_SIZE = 60;

function isSectionOff(section) {
  return section.skipped > 0 && section.todo === 0;
}

function isSectionSuggested(section) {
  return Boolean(section.suggest_skip && section.todo > 0);
}

function matchesSectionQuery(section, query) {
  if (!query) return true;
  if ((section.title || '').toLowerCase().includes(query)) return true;
  return (section.sample || []).some((sample) => String(sample || '').toLowerCase().includes(query));
}

function kpiGrid(i) {
  const s = i.stats || {};
  const g = s.glossary || {};
  const tasks = s.tasks || {};
  const tile = (label, value, sub) => h('div', { class: 'card tile' },
    h('div', { class: 'label' }, label),
    h('div', { class: 'value' }, value),
    h('div', { class: 'sub' }, sub));

  return h('div', { class: 'grid g4' },
    tile('Strings', fmt(s.active), `${fmt((s.total || 0) - (s.active || 0))} skipped (developer notes, symbols)`),
    tile('Words to translate', fmt(s.words), 'in the source language'),
    tile('Glossary', fmt((g.approved || 0) + (g.proposed || 0)), `${fmt(g.approved || 0)} approved · ${fmt(g.proposed || 0)} proposed · ${fmt(g.candidate || 0)} candidates`),
    tile('Needs attention', fmt((s.flagged || 0) + (s.stuck || 0)), `${fmt(s.flagged || 0)} with issues · ${fmt(s.stuck || 0)} left for you · ${tasks.open || 0} open tasks`));
}

export async function overview() {
  const slug = state.slug;
  const i = state.info;

  const runnerBadgeSlot = h('span', { class: 'overview-runner-slot' });
  const completionSlot = h('div', { class: 'overview-slot' });
  const pipelineSlot = h('div', { class: 'overview-slot', style: { marginTop: '14px' } });
  const kpiSlot = h('div', { class: 'overview-slot', style: { marginTop: '14px' } });
  const kindTableSlot = h('div', {});
  const kindCard = h('div', { class: 'card', style: { marginTop: '14px' } },
    h('h2', {}, 'By kind of text'),
    kindTableSlot);

  const renderSummary = () => {
    const cur = state.info;
    if (!cur || state.slug !== slug || !completionSlot.isConnected) return;
    const badge = cur.runner?.running
      ? h('a', { class: 'live-badge compact', href: `#/p/${slug}/agents` },
          h('span', { class: 'pulse-dot' }),
          `Agents: ${cur.runner.status || 'running'}`)
      : null;
    fill(runnerBadgeSlot, badge);
    fill(completionSlot, completionVisual(cur));
    fill(pipelineSlot, pipelineStepper(cur));
    fill(kpiSlot, kpiGrid(cur));
    fill(kindTableSlot, kindTable(cur.stats?.by_kind || {}, cur.kind_labels || {}));
  };

  main.append(head(
    i.name,
    `${i.game_name} · ${i.source_lang} → ${i.target_lang}`,
    runnerBadgeSlot,
    h('a', { class: 'btn primary', href: `#/p/${slug}/strings?status=todo` }, 'Continue translating'),
    h('a', { class: 'btn', href: `#/p/${slug}/agents` }, 'Run agents'),
  ));
  main.append(completionSlot, pipelineSlot, kpiSlot, kindCard);
  renderSummary();

  let lastSummaryRenderAt = 0;
  let pendingTimer = null;

  const clearPendingTimer = () => {
    if (pendingTimer !== null) {
      clearTimeout(pendingTimer);
      const idx = state.timers.indexOf(pendingTimer);
      if (idx >= 0) state.timers.splice(idx, 1);
      pendingTimer = null;
    }
  };

  const handleStateChange = (payload) => {
    if (!payload || payload.slug !== slug || state.slug !== slug || !state.info || !completionSlot.isConnected) return;
    if (!payload.stats && !payload.runner) return;

    const runRender = () => {
      clearPendingTimer();
      if (state.slug !== slug || !completionSlot.isConnected || state.onStateChange !== handleStateChange) return;
      lastSummaryRenderAt = Date.now();
      renderSummary();
    };

    const elapsed = Date.now() - lastSummaryRenderAt;
    if (elapsed >= SSE_THROTTLE_MS && pendingTimer === null) {
      runRender();
    } else if (pendingTimer === null) {
      const delay = Math.max(0, SSE_THROTTLE_MS - elapsed);
      pendingTimer = setTimeout(runRender, delay);
      state.timers.push(pendingTimer);
    }
  };
  state.onStateChange = handleStateChange;

  if (i.game === 'generic') {
    const partsEl = h('div', { class: 'card sections-card', style: { marginTop: '14px' } },
      h('h2', {}, 'What is translated'),
      h('div', { class: 'muted small' }, 'Loading…'));
    main.append(partsEl);
    let allSections = [];
    let searchQuery = '';
    let statusFilter = 'all';
    let currentPage = 0;
    let shellMounted = false;
    let partsBusy = false;

    let subtitleEl = null;
    let bulkSlot = null;
    let filterButtons = {};
    let tableSlot = null;
    let footerSlot = null;
    let searchInput = null;

    const flip = async (ids, skip, triggerEl = null) => {
      if (partsBusy) return;
      partsBusy = true;
      const controls = [...partsEl.querySelectorAll('input[type="checkbox"], button')];
      const prevDisabled = controls.map((el) => el.disabled);
      controls.forEach((el) => { el.disabled = true; });
      let refreshed = false;
      try {
        const r = await api(`/p/${slug}/sections`, { method: 'POST', body: { ids, skip } });
        toast(`${fmt(r.changed)} strings ${skip ? 'switched off' : 'switched on'}.`, 'ok');
        const [freshInfo, freshSections] = await Promise.all([
          api(`/p/${slug}`),
          api(`/p/${slug}/sections`),
        ]);
        if (state.slug !== slug || !partsEl.isConnected) return;
        state.info = freshInfo;
        renderSummary();
        state.onSidebarRefresh?.();
        allSections = freshSections.sections || [];
        renderSections();
        refreshed = true;
      } catch (err) {
        fail(err);
        if (triggerEl && triggerEl.isConnected && triggerEl.type === 'checkbox') {
          triggerEl.checked = skip;
        }
      } finally {
        partsBusy = false;
        if (!refreshed) {
          controls.forEach((el, idx) => {
            if (el.isConnected) el.disabled = prevDisabled[idx];
          });
        }
      }
    };

    const mountShell = () => {
      if (shellMounted) return;
      shellMounted = true;

      subtitleEl = h('p', { class: 'small muted sections-subtitle' });
      bulkSlot = h('div', { class: 'sections-bulk-slot' });

      searchInput = h('input', {
        type: 'search',
        class: 'sections-search',
        value: searchQuery,
        placeholder: 'Search sections or sample text…',
        'aria-label': 'Search sections or sample text',
        oninput: (e) => {
          searchQuery = e.target.value;
          currentPage = 0;
          renderSections();
        },
      });

      const filters = [
        ['all', 'All'],
        ['included', 'Included'],
        ['off', 'Switched off'],
        ['suggested', 'Suggested'],
      ];
      filterButtons = {};
      const filterGroup = h('div', { class: 'sections-filter-group', role: 'group', 'aria-label': 'Filter sections by status' },
        filters.map(([key, label]) => {
          const btn = h('button', {
            type: 'button',
            class: statusFilter === key ? 'active' : '',
            'aria-pressed': statusFilter === key ? 'true' : 'false',
            'data-filter': key,
            onclick: () => {
              if (statusFilter === key) return;
              statusFilter = key;
              currentPage = 0;
              renderSections();
            },
          }, label);
          filterButtons[key] = btn;
          return btn;
        }));

      const toolbar = h('div', { class: 'sections-toolbar' }, searchInput, filterGroup);
      tableSlot = h('div', { class: 'sections-table-wrap' });
      footerSlot = h('div', { class: 'sections-footer' });

      fill(partsEl,
        h('h2', {}, 'What is translated'),
        subtitleEl,
        bulkSlot,
        toolbar,
        tableSlot,
        footerSlot);
    };

    const renderSections = () => {
      if (!partsEl.isConnected) return;
      if (!allSections.length) {
        partsEl.remove();
        return;
      }
      mountShell();

      const off = allSections.filter(isSectionOff);
      const suggested = allSections.filter(isSectionSuggested);

      subtitleEl.textContent = 'Each row is one part of the game\'s text. Untick a part that is never shown to a player (a plugin\'s setting names, preset lists, developer labels): its strings are skipped, cost no model quota and stay in the original language. Tick it again to bring them back.'
        + (off.length ? ` ${off.length} part${off.length > 1 ? 's are' : ' is'} switched off.` : '');

      fill(bulkSlot, suggested.length
        ? h('div', { class: 'row', style: { marginBottom: '10px' } }, h('button', {
            type: 'button',
            class: 'small',
            onclick: (e) => flip(suggested.map((x) => x.id), true, e.currentTarget),
          }, `Switch off ${suggested.length} part${suggested.length > 1 ? 's' : ''} that look like editor labels`))
        : null);

      const filterLabels = {
        all: `All (${fmt(allSections.length)})`,
        included: 'Included',
        off: 'Switched off',
        suggested: 'Suggested',
      };
      for (const [key, btn] of Object.entries(filterButtons)) {
        const active = statusFilter === key;
        btn.className = active ? 'active' : '';
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        btn.textContent = filterLabels[key];
      }

      const q = searchQuery.trim().toLowerCase();
      const filtered = allSections.filter((x) => {
        if (statusFilter === 'included' && isSectionOff(x)) return false;
        if (statusFilter === 'off' && !isSectionOff(x)) return false;
        if (statusFilter === 'suggested' && !isSectionSuggested(x)) return false;
        return matchesSectionQuery(x, q);
      });

      const totalPages = Math.max(1, Math.ceil(filtered.length / SECTIONS_PAGE_SIZE));
      if (currentPage >= totalPages) currentPage = totalPages - 1;
      if (currentPage < 0) currentPage = 0;

      const start = currentPage * SECTIONS_PAGE_SIZE;
      const pageItems = filtered.slice(start, start + SECTIONS_PAGE_SIZE);

      const row = (x) => {
        const isOff = isSectionOff(x);
        const box = h('input', {
          type: 'checkbox',
          checked: !isOff,
          disabled: !x.todo && !x.skipped,
          'aria-label': `Include ${x.title}`,
          onchange: () => flip([x.id], !box.checked, box),
        });
        const href = x.id.startsWith('file:')
          ? `#/p/${slug}/strings?q=${encodeURIComponent(x.id.slice(5) + ':')}&field=uid`
          : `#/p/${slug}/strings?grp=${encodeURIComponent(x.id)}`;
        return h('tr', { class: isOff ? 'section-row-off' : '' },
          h('td', { class: 'col-check' }, box),
          h('td', { class: 'small mono' }, h('a', { href }, x.title)),
          h('td', { class: 'num' }, fmt(x.total)),
          h('td', { class: 'num small muted' }, x.sentences ? `${fmt(x.sentences)} sentences` : 'labels only'),
          h('td', { class: 'small muted' }, h('div', { class: 'cell-text' }, (x.sample || []).join(' · '))));
      };

      if (!pageItems.length) {
        const hasFilters = Boolean(q || statusFilter !== 'all');
        fill(tableSlot, h('div', { class: 'sections-empty' },
          h('div', { class: 'small muted' }, 'No sections match your current search or filter.'),
          hasFilters ? h('button', {
            type: 'button',
            class: 'small',
            onclick: () => {
              searchQuery = '';
              statusFilter = 'all';
              currentPage = 0;
              if (searchInput) searchInput.value = '';
              renderSections();
            },
          }, 'Clear filters') : null));
      } else {
        fill(tableSlot, h('table', { class: 'fixed sections-table' },
          h('colgroup', {},
            h('col', { style: { width: '36px' } }),
            h('col', { style: { width: '34%' } }),
            h('col', { style: { width: '76px' } }),
            h('col', { style: { width: '120px' } }),
            h('col')),
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, ''),
            h('th', {}, 'Section'),
            h('th', { class: 'num' }, 'Strings'),
            h('th', { class: 'num' }, 'Content'),
            h('th', {}, 'Sample text'))),
          h('tbody', {}, pageItems.map(row))));
      }

      const end = Math.min(filtered.length, start + pageItems.length);
      const isFiltered = filtered.length !== allSections.length;
      const rangeText = filtered.length
        ? (isFiltered
            ? `Showing ${fmt(start + 1)}–${fmt(end)} of ${fmt(filtered.length)} matching parts (${fmt(allSections.length)} total)`
            : `Showing ${fmt(start + 1)}–${fmt(end)} of ${fmt(filtered.length)} parts`)
        : `Showing 0 of ${fmt(allSections.length)} parts`;

      fill(footerSlot,
        h('span', { class: 'small muted sections-range' }, rangeText),
        h('div', { class: 'sections-pager' },
          h('button', {
            type: 'button',
            class: 'small',
            disabled: currentPage <= 0,
            onclick: () => {
              if (currentPage > 0) {
                currentPage -= 1;
                renderSections();
              }
            },
          }, 'Previous'),
          h('button', {
            type: 'button',
            class: 'small',
            disabled: currentPage >= totalPages - 1 || !filtered.length,
            onclick: () => {
              if (currentPage < totalPages - 1) {
                currentPage += 1;
                renderSections();
              }
            },
          }, 'Next')));
    };

    const renderSectionsError = (err) => {
      if (!partsEl.isConnected) return;
      shellMounted = false;
      fill(partsEl,
        h('h2', {}, 'What is translated'),
        h('div', { class: 'issue error sections-error', role: 'alert' },
          h('div', { class: 'issue-main' },
            h('span', { class: 'issue-msg' }, `Could not load sections: ${err?.message || 'Unexpected error'}`)),
          h('button', {
            type: 'button',
            class: 'small',
            onclick: () => loadSections(),
          }, 'Retry')));
    };

    const loadSections = async () => {
      if (!shellMounted && partsEl.isConnected) {
        fill(partsEl,
          h('h2', {}, 'What is translated'),
          h('div', { class: 'muted small' }, 'Loading…'));
      }
      try {
        const { sections } = await api(`/p/${slug}/sections`);
        if (state.slug !== slug || !partsEl.isConnected) return;
        allSections = sections || [];
        renderSections();
      } catch (err) {
        if (state.slug !== slug || !partsEl.isConnected) return;
        renderSectionsError(err);
      }
    };

    loadSections();
  }

  const reimportStatus = h('span', { class: 'progress-msgs' });
  main.append(h('div', { class: 'card', style: { marginTop: '14px' } },
    h('h2', {}, 'Files'),
    h('div', { class: 'small' },
      h('div', {}, h('span', { class: 'muted' }, 'Source: '), i.source_path || '—'),
      h('div', {}, h('span', { class: 'muted' }, 'Reference: '), i.reference_path || '—'),
      h('div', {}, h('span', { class: 'muted' }, 'Imported: '), i.imported_at || '—')),
    h('div', { class: 'row', style: { marginTop: '10px' } },
      h('button', {
        onclick: async (e) => {
          e.target.disabled = true;
          try {
            await runPatchFlow({
              slug: state.slug,
              isGeneric: i.game === 'generic',
              sourceLang: i.source_lang,
              targetLang: i.target_lang,
              statusEl: reimportStatus,
              onApplied: () => {
                window.dispatchEvent(new HashChangeEvent('hashchange'));
              },
            });
          } catch (err) {
            fail(err);
          } finally {
            e.target.disabled = false;
          }
        },
      }, i.game === 'generic' ? 'Re-read the game (after a patch)' : 'Re-import source (after a game patch)'),
      reimportStatus)));
}

function kindTable(byKind, labels) {
  const order = ['name', 'rules', 'description', 'dialogue', 'narration', 'book', 'dev', 'empty'];
  const rows = order.filter((k) => byKind[k]).map((k) => {
    const v = byKind[k];
    const done = (v.translated || 0) + (v.checked || 0) + (v.reviewed || 0);
    const active = v.total - (v.skip || 0) - (v.obsolete || 0);
    const label = labels[k] || { dev: 'Developer notes (skipped)', empty: 'Symbols & numbers (skipped)' }[k] || k;
    return h('tr', {},
      h('td', {}, label),
      h('td', { class: 'num' }, fmt(v.total)),
      h('td', { class: 'num' }, fmt(done)),
      h('td', { style: { width: '35%' } }, active ? bar(pct(done, active)) : h('span', { class: 'muted small' }, 'skipped')),
      h('td', { class: 'num' }, h('a', { href: `#/p/${state.slug}/strings?kind=${k}&status=todo` }, fmt((v.new || 0) + (v.claimed || 0)))));
  });
  return h('table', {},
    h('thead', {}, h('tr', {}, h('th', {}, 'Kind'), h('th', { class: 'num' }, 'Total'), h('th', { class: 'num' }, 'Done'), h('th', {}, ''), h('th', { class: 'num' }, 'To do'))),
    h('tbody', {}, rows));
}
