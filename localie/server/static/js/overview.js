import {
  api, bar, fail, fill, fmt, h, head, main, openDeleteProjectModal, openRescanModal, pct, runJob, state, toast,
} from './core.js';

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
    context_status: 'template',
    style_status: 'template',
    glossary_approved: g.approved || 0,
    glossary_proposed: g.proposed || 0,
    glossary_candidates: g.candidate || 0,
    translated_pct: s.percent || 0,
    qa_run: Boolean(i.qa),
    qa_flagged: s.flagged || 0,
    exported: false,
  };
  const slug = state.slug;
  const ctxStatus = pipe.context_status ?? (pipe.context_ready ? 'customized' : 'empty');
  const styleStatus = pipe.style_status ?? (pipe.style_ready ? 'customized' : 'empty');
  const guidesEmpty = ctxStatus === 'empty' || styleStatus === 'empty';
  const guidesCustomized = !guidesEmpty && (ctxStatus === 'customized' || styleStatus === 'customized');
  const guidesUsingDefaults = !guidesEmpty && !guidesCustomized;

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
      done: guidesCustomized,
      neutral: guidesUsingDefaults,
      badge: guidesUsingDefaults ? 'Defaults' : null,
      sub: guidesCustomized ? 'Guides customized' : guidesUsingDefaults ? 'Using defaults' : 'Needs context or style',
    },
    {
      num: 3,
      title: 'Glossary',
      href: `#/p/${slug}/glossary`,
      done: (pipe.glossary_approved || 0) > 0 && (pipe.glossary_proposed || 0) === 0,
      sub: `${fmt(pipe.glossary_approved || 0)} approved · ${fmt(pipe.glossary_candidates || 0)} cand.`,
    },
    {
      num: 4,
      title: 'Translate',
      href: `#/p/${slug}/agents`,
      done: (pipe.translated_pct ?? s.percent ?? 0) >= 100,
      sub: i.runner?.running ? `Running (${pipe.translated_pct ?? s.percent ?? 0}%)` : `${pipe.translated_pct ?? s.percent ?? 0}% complete`,
    },
    {
      num: 5,
      title: 'Review',
      href: `#/p/${slug}/qa`,
      done: Boolean(pipe.qa_run) && (pipe.qa_flagged || 0) === 0,
      sub: pipe.qa_run ? `${fmt(pipe.qa_flagged || 0)} flagged` : 'QA not run yet',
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
    else if (st.neutral) cls = 'neutral';
    else if (!activeAssigned) {
      cls = 'active';
      activeAssigned = true;
    }
    return h('a', { class: `step-node ${cls}`, href: st.href },
      h('div', { class: 'step-top' },
        h('span', { class: 'step-num' }, st.done ? '✓' : String(st.num)),
        st.badge ? h('span', { class: 'pill' }, st.badge) : null,
        st.num === 4 && i.runner?.running ? h('span', { class: 'pulse-dot', style: { color: 'var(--ok)' } }) : null),
      h('div', { class: 'step-title' }, `${st.num}. ${st.title}`),
      h('div', { class: 'step-sub' }, st.sub));
  });

  return h('div', { class: 'card', style: { marginTop: '14px' } },
    h('div', { class: 'row between', style: { marginBottom: '10px' } },
      h('h2', { style: { margin: 0 } }, 'Translation Pipeline'),
      h('span', { class: 'small muted' }, 'Click any stage to open it')),
    h('div', { class: 'stepper' }, nodes));
}

export async function overview() {
  const i = state.info;
  const s = i.stats;
  const g = s.glossary;

  const runnerBadge = i.runner?.running
    ? h('a', { class: 'live-badge compact', href: `#/p/${state.slug}/agents` }, h('span', { class: 'pulse-dot' }), `Agents: ${i.runner.status || 'running'}`)
    : null;

  main.append(head(
    i.name,
    `${i.game_name} · ${i.source_lang} → ${i.target_lang}`,
    runnerBadge,
    h('button', { onclick: () => openRescanModal(i) }, 'Re-scan & start anew'),
    h('button', {
      class: 'danger',
      onclick: () => openDeleteProjectModal(i, () => { location.hash = '#/'; }),
    }, 'Delete project'),
  ));

  main.append(completionVisual(i));
  main.append(pipelineStepper(i));

  const tile = (label, value, sub) => h('div', { class: 'card tile' },
    h('div', { class: 'label' }, label),
    h('div', { class: 'value' }, value),
    h('div', { class: 'sub' }, sub));

  main.append(h('div', { class: 'grid g4', style: { marginTop: '14px' } },
    tile('Strings', fmt(s.active), `${fmt(s.total - s.active)} skipped (developer notes, symbols)`),
    tile('Words to translate', fmt(s.words), 'in the source language'),
    tile('Glossary', fmt((g.approved || 0) + (g.proposed || 0)), `${fmt(g.approved || 0)} approved · ${fmt(g.proposed || 0)} proposed · ${fmt(g.candidate || 0)} candidates`),
    tile('Needs attention', fmt(s.flagged + s.stuck), `${fmt(s.flagged)} with issues · ${fmt(s.stuck)} left for you · ${s.tasks.open || 0} open tasks`)));

  main.append(h('div', { class: 'card', style: { marginTop: '14px' } },
    h('h2', {}, 'By kind of text'),
    kindTable(s.by_kind, i.kind_labels)));

  if (i.game === 'generic') {
    const partsEl = h('div', { class: 'card', style: { marginTop: '14px' } }, h('h2', {}, 'What is translated'), h('div', { class: 'muted small' }, 'Loading…'));
    main.append(partsEl);
    const drawParts = async () => {
      const { sections } = await api(`/p/${state.slug}/sections`);
      if (!sections.length) { partsEl.remove(); return; }
      const flip = async (ids, skip) => {
        try {
          const r = await api(`/p/${state.slug}/sections`, { method: 'POST', body: { ids, skip } });
          toast(`${fmt(r.changed)} strings ${skip ? 'switched off' : 'switched on'}.`, 'ok');
          await drawParts();
        } catch (err) { fail(err); }
      };
      const off = sections.filter((x) => x.skipped && !x.todo);
      const suggested = sections.filter((x) => x.suggest_skip && x.todo);
      const row = (x) => {
        const isOff = x.skipped > 0 && x.todo === 0;
        const box = h('input', { type: 'checkbox', checked: !isOff, disabled: !x.todo && !x.skipped, onchange: () => flip([x.id], !box.checked) });
        return h('tr', { style: isOff ? { opacity: 0.55 } : {} },
          h('td', {}, box),
          h('td', { class: 'small mono' }, x.title),
          h('td', { class: 'num' }, fmt(x.total)),
          h('td', { class: 'num small muted' }, x.sentences ? `${fmt(x.sentences)} sentences` : 'labels only'),
          h('td', { class: 'small muted' }, h('div', { class: 'cell-text' }, x.sample.join(' · '))));
      };
      fill(partsEl,
        h('h2', {}, 'What is translated'),
        h('p', { class: 'small muted' }, 'Each row is one part of the game\'s text. Untick a part that is never shown to a player (a plugin\'s setting names, preset lists, developer labels): its strings are skipped, cost no model quota and stay in the original language. Tick it again to bring them back.'
          + (off.length ? ` ${off.length} part${off.length > 1 ? 's are' : ' is'} switched off.` : '')),
        suggested.length ? h('div', { class: 'row', style: { marginBottom: '8px' } }, h('button', {
          class: 'small',
          onclick: () => flip(suggested.map((x) => x.id), true),
        }, `Switch off ${suggested.length} part${suggested.length > 1 ? 's' : ''} that look like editor labels`)) : null,
        h('table', { class: 'fixed' },
          h('colgroup', {}, h('col', { style: { width: '32px' } }), h('col', { style: { width: '34%' } }), h('col', { style: { width: '70px' } }), h('col', { style: { width: '110px' } }), h('col')),
          h('tbody', {}, sections.slice(0, 60).map(row))),
        sections.length > 60 ? h('div', { class: 'small muted' }, `Showing the 60 largest of ${sections.length} parts.`) : null);
    };
    drawParts().catch(() => partsEl.remove());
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
            if (i.game === 'generic') {
              const r = await api(`/p/${state.slug}/game/rescan`, { method: 'POST' });
              const res = await runJob(r.job, reimportStatus);
              toast(res.changed.length
                ? `${res.changed.length} file(s) changed: ${fmt(res.import.added)} new, ${fmt(res.import.changed)} changed, ${fmt(res.import.obsolete)} removed.`
                : 'The game\'s text has not changed.', 'ok');
              window.dispatchEvent(new HashChangeEvent('hashchange'));
              return;
            }
            const r = await api(`/p/${state.slug}/import`, { method: 'POST', body: {} });
            const res = await runJob(r.job, reimportStatus);
            toast(`Re-imported: ${fmt(res.added)} new, ${fmt(res.changed)} changed, ${fmt(res.obsolete)} removed.`, 'ok');
            window.dispatchEvent(new HashChangeEvent('hashchange'));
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
