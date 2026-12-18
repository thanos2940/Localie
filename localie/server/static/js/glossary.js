import {
  api, fail, field, fmt, h, head, main, modal, pill, rich, runJob, select, sleep, state, toast,
} from './core.js';

export async function glossaryPage(params = {}) {
  const g = { status: params.status ?? 'proposed', q: '', type: '', sort: 'freq', limit: 100 };
  const tabs = h('div', { class: 'tabs' });
  const q = h('input', { placeholder: 'Search terms or translations…', style: { flex: 1, minWidth: '200px' } });
  const typeSel = h('select');
  const sortSel = select([['freq', 'Most used first'], ['term', 'A → Z'], ['updated', 'Recently changed']], 'freq');
  const tbody = h('tbody');
  const info = h('span', { class: 'muted small' });
  const pager = h('div', { class: 'pager' });
  const status = h('span', { class: 'progress-msgs' });
  const emptyBox = h('div', { class: 'empty', hidden: true });
  const filterRow = h('div', { class: 'row', style: { marginBottom: '10px' } });
  const bulkControls = h('div', { class: 'row' });
  const tableWrap = h('div', { style: { overflowX: 'auto' } });
  let meta = { types: [], genders: [] }, selected = new Set(), rowsCache = [];
  let activePropJob = null;

  async function watchPropagation(jobId) {
    if (!jobId || activePropJob === jobId) return;
    activePropJob = jobId;
    status.textContent = 'Checking translations for updated glossary terms…';
    try {
      for (;;) {
        if (!document.body.contains(status)) return;
        const j = await api(`/jobs/${jobId}`);
        if (j.messages?.length) status.textContent = j.messages.at(-1);
        if (j.status !== 'running') break;
        await sleep(350);
      }
      if (document.body.contains(status)) {
        status.textContent = '';
        if (tbody.contains(document.activeElement)) {
          tbody.addEventListener('focusout', () => load().catch(fail), { once: true });
        } else {
          await load().catch(fail);
        }
      }
    } catch {
      if (document.body.contains(status)) status.textContent = '';
    } finally {
      if (activePropJob === jobId) activePropJob = null;
    }
  }

  async function requeueTerm(t, btn) {
    if (btn) btn.disabled = true;
    try {
      const res = await api(`/p/${state.slug}/glossary/${t.id}/requeue`, { method: 'POST' });
      if (res.count > 0) {
        toast(`${fmt(res.count)} strings sent back to the translation queue.`, 'ok');
      } else {
        toast('No eligible strings to requeue (human edits and reviewed lines are kept).');
      }
      await load();
    } catch (err) {
      fail(err);
      if (btn) btn.disabled = false;
    }
  }
  let total = null, nav = { cursor: '', direction: 'next', page: 1 };
  let nextCursor = null, prevCursor = null;

  const resetNav = () => { nav = { cursor: '', direction: 'next', page: 1 }; total = null; };

  async function load(fetchTotal = true) {
    const needTotal = fetchTotal || total === null;
    const qs = new URLSearchParams({
      status: g.status, q: q.value, type: typeSel.value, sort: sortSel.value, limit: g.limit,
      include_total: needTotal ? '1' : '0',
    });
    if (nav.cursor) {
      qs.set('cursor', nav.cursor);
      qs.set('direction', nav.direction);
    }
    const r = await api(`/p/${state.slug}/glossary?${qs}`);
    if (!r.rows.length && nav.cursor) {
      resetNav();
      return load(true);
    }
    meta = r;
    rowsCache = r.rows;
    if (r.propagation_job) watchPropagation(r.propagation_job);
    if (r.total !== null && r.total !== undefined) total = r.total;
    nextCursor = r.next_cursor || null;
    prevCursor = r.prev_cursor || null;
    if (!prevCursor) nav.page = 1;
    if (!typeSel.options.length) {
      typeSel.replaceChildren(...[['', 'Any type'], ...r.types.map((t) => [t, t])].map(([v, l]) => h('option', { value: v }, l)));
    }
    const tabDefs = [['candidate', 'Candidates'], ['proposed', 'Proposed'], ['approved', 'Approved'], ['rejected', 'Rejected'], ['', 'All']];
    tabs.replaceChildren(...tabDefs.map(([s, l]) => h('button', {
      class: g.status === s ? 'active' : '',
      onclick: () => { g.status = s; resetNav(); selected.clear(); load(true).catch(fail); },
    }, `${l}${s ? ` (${fmt(r.counts[s] || 0)})` : ''}`)));
    const projectTotal = Object.values(r.counts || {}).reduce((acc, n) => acc + (n || 0), 0);
    const hasRows = r.rows.length > 0;
    filterRow.hidden = projectTotal === 0;
    bulkControls.hidden = !hasRows;
    info.hidden = !hasRows;
    tableWrap.hidden = !hasRows;
    pager.hidden = !hasRows;
    emptyBox.hidden = hasRows;

    if (!hasRows) {
      tbody.replaceChildren();
      pager.replaceChildren();
      if (projectTotal === 0) {
        emptyBox.replaceChildren(
          h('div', { style: { fontWeight: 650, fontSize: '15px', color: 'var(--text)', marginBottom: '6px' } }, 'No glossary terms yet'),
          h('p', { class: 'small muted', style: { maxWidth: '460px', margin: '0 auto 14px' } },
            'Scan the game\'s source text to discover recurring names, locations, and game terms, or add a term manually.'),
          h('div', { class: 'row', style: { justifyContent: 'center' } },
            h('button', { class: 'primary', onclick: bootstrap }, 'Find candidates in the source'),
            h('button', { onclick: addTerm }, 'Add term')));
      } else if (q.value.trim() || typeSel.value) {
        emptyBox.replaceChildren(
          h('div', { style: { fontWeight: 650, color: 'var(--text)', marginBottom: '6px' } }, 'No matching glossary terms'),
          h('p', { class: 'small muted', style: { marginBottom: '12px' } }, 'Try adjusting or clearing your search and type filters.'),
          h('button', {
            onclick: () => { q.value = ''; typeSel.value = ''; resetNav(); load(true).catch(fail); },
          }, 'Clear filters'));
      } else if (g.status === 'proposed' && (r.counts?.candidate || 0) > 0) {
        emptyBox.replaceChildren(
          h('div', { style: { fontWeight: 650, color: 'var(--text)', marginBottom: '6px' } }, 'No proposed terms yet'),
          h('p', { class: 'small muted', style: { maxWidth: '460px', margin: '0 auto 12px' } },
            `You have ${fmt(r.counts.candidate)} candidate terms ready. Run a Glossary task on Agents & tasks to propose translations, or review the candidates now.`),
          h('button', {
            class: 'primary',
            onclick: () => { g.status = 'candidate'; resetNav(); selected.clear(); load(true).catch(fail); },
          }, `View candidates (${fmt(r.counts.candidate)})`));
      } else {
        const label = tabDefs.find(([s]) => s === g.status)?.[1]?.toLowerCase() || 'glossary';
        emptyBox.replaceChildren(
          h('div', { style: { fontWeight: 650, color: 'var(--text)', marginBottom: '4px' } }, `No ${label} terms`),
          h('p', { class: 'small muted', style: { marginBottom: 0 } }, 'Switch tabs above or add a term to populate this list.'));
      }
      return;
    }

    info.textContent = `${fmt(total ?? r.rows.length)} terms`;
    tbody.replaceChildren(...r.rows.map(row));
    const pages = Math.max(1, Math.ceil((total ?? r.rows.length) / g.limit));
    pager.replaceChildren(
      h('span', { class: 'muted small' }, `Page ${nav.page} of ${fmt(pages)}`),
      h('button', {
        disabled: !prevCursor,
        onclick: () => {
          nav = { cursor: prevCursor, direction: 'prev', page: Math.max(1, nav.page - 1) };
          load(false).catch(fail);
        },
      }, '‹ Prev'),
      h('button', {
        disabled: !nextCursor,
        onclick: () => {
          nav = { cursor: nextCursor, direction: 'next', page: nav.page + 1 };
          load(false).catch(fail);
        },
      }, 'Next ›'));
  }

  async function patch(id, body) {
    try {
      const res = await api(`/p/${state.slug}/glossary/${id}`, { method: 'PUT', body });
      if (res?.propagation_job) watchPropagation(res.propagation_job);
      return res;
    } catch (e) { fail(e); }
  }

  function row(t) {
    const cb = h('input', { type: 'checkbox', checked: selected.has(t.id), onchange: (e) => (e.target.checked ? selected.add(t.id) : selected.delete(t.id)) });
    const tr = h('input', { value: t.keep_original ? t.term : (t.translation || ''), placeholder: '—', onchange: (e) => patch(t.id, { translation: e.target.value, keep_original: false }) });
    const ty = select([['', '—'], ...meta.types.map((x) => [x, x])], t.type || '', { onchange: (e) => patch(t.id, { type: e.target.value }) });
    const ge = select([['', '—'], ...meta.genders.map((x) => [x, x])], t.gender || '', { onchange: (e) => patch(t.id, { gender: e.target.value }) });
    const note = h('input', { value: t.note || '', onchange: (e) => patch(t.id, { note: e.target.value }) });
    const sense = h('input', {
      value: t.sense || '',
      placeholder: '—',
      title: 'For words that also mean something else: the sense in which this is the game term (e.g. “the menu command”). Translators use the rendering only there.',
      onchange: (e) => patch(t.id, { sense: e.target.value }),
    });
    const setStatus = async (s) => { await patch(t.id, { status: s }); load().catch(fail); };
    const stale = t.stale_count || 0;
    return h('tr', {},
      h('td', {}, cb),
      h('td', { title: (t.examples || []).join('\n\n') }, h('b', {}, t.term), t.examples?.length ? h('div', { class: 'small muted cell-text' }, t.examples[0]) : null),
      h('td', { style: { minWidth: '180px' } }, tr),
      h('td', {}, ty),
      h('td', {}, ge),
      h('td', { class: 'num' }, fmt(t.freq)),
      h('td', {},
        pill(t.status),
        stale > 0
          ? h('div', { style: { marginTop: '4px' } },
              h('span', {
                class: 'pill error',
                title: `${fmt(stale)} translated line(s) still do not use this rendering`,
              }, `${fmt(stale)} stale`))
          : null),
      h('td', { style: { minWidth: '140px' } }, sense),
      h('td', { style: { minWidth: '140px' } }, note),
      h('td', {}, h('div', { class: 'row', style: { flexWrap: 'nowrap' } },
        t.status !== 'approved' ? h('button', { class: 'small', title: 'Approve', onclick: () => setStatus('approved') }, '✓') : null,
        t.status !== 'rejected' ? h('button', { class: 'small', title: 'Reject (not a term)', onclick: () => setStatus('rejected') }, '✕') : null,
        stale > 0
          ? h('button', {
              class: 'small',
              title: `Send ${fmt(stale)} translated line(s) missing this rendering back to the translation queue (human edits and reviewed lines are kept)`,
              onclick: (e) => requeueTerm(t, e.target),
            }, `Requeue ${fmt(stale)}`)
          : null,
        h('button', { class: 'small', title: 'Where is it used?', onclick: () => usage(t) }, 'Usage'))));
  }

  async function usage(t) {
    const r = await api(`/p/${state.slug}/glossary/${t.id}/usage`);
    const ok = r.counts.used;
    const missCount = r.counts.missing;
    const ctx = r.counts.context;
    const requeue = missCount
      ? h('button', {
          class: 'small',
          title: 'Clears those translations and puts the strings back in the translation queue (the old text stays in their history). Your own edits and approved strings are not touched.',
          onclick: async (e) => {
            if (!confirm(`Translate again the ${missCount} strings whose translation does not use “${t.translation}”?`)) return;
            e.target.disabled = true;
            try {
              const res = await api(`/p/${state.slug}/glossary/${t.id}/requeue`, { method: 'POST' });
              toast(`${fmt(res.count)} strings are back in the translation queue.`, 'ok');
              document.querySelector('.modal-back')?.remove();
              load().catch(fail);
            } catch (err) {
              fail(err);
              e.target.disabled = false;
            }
          },
        }, `Translate those ${missCount} again`)
      : null;

    modal(`“${t.term}” → ${t.translation || '—'}`, h('div', {},
      h('p', { class: 'muted' },
        `${fmt(r.total)} strings contain this term · ${ok} translations use it · ${missCount} don't`
        + (ctx ? ` · ${ctx} by context (the word may mean something else there)` : '')
        + (r.total > r.rows.length ? ` · showing ${fmt(r.rows.length)}, the missing ones first` : ''),
        requeue ? ' ' : null,
        requeue),
      h('table', {}, h('tbody', {}, r.rows.map((x) => h('tr', {},
        h('td', {}, x.uses_term === false
          ? h('span', { class: 'pill error' }, 'missing')
          : x.uses_term === 'context'
            ? h('span', { class: 'pill', title: 'An everyday word or another sense here: translated by context' }, 'context')
            : x.uses_term
              ? h('span', { class: 'pill approved' }, 'ok')
              : pill(x.status)),
        h('td', {}, h('div', {}, rich(x.source)), x.target ? h('div', { class: 'muted' }, rich(x.target)) : null),
        h('td', {}, h('a', {
          href: `#/p/${state.slug}/strings?field=uid&q=${x.uid}&id=${x.id}`,
          onclick: () => document.querySelector('.modal-back')?.remove(),
        }, 'Edit'))))))));
  }

  async function bulk(action) {
    if (!selected.size) return toast('Select terms first.');
    const r = await api(`/p/${state.slug}/glossary/bulk`, { method: 'POST', body: { ids: [...selected], action } });
    if (r?.propagation_job) watchPropagation(r.propagation_job);
    selected.clear();
    load().catch(fail);
  }

  async function bootstrap(e) {
    e.target.disabled = true;
    try {
      const r = await api(`/p/${state.slug}/glossary/bootstrap`, { method: 'POST', body: {} });
      const res = await runJob(r.job, status);
      toast(`${fmt(res.added)} new candidates (${fmt(res.candidates)} found).`, 'ok');
      g.status = 'candidate';
      resetNav();
      load(true);
    } catch (err) { fail(err); } finally {
      e.target.disabled = false;
      status.textContent = '';
    }
  }

  function addTerm() {
    const term = h('input'), tr = h('input');
    const ty = select([['', '—'], ...meta.types.map((x) => [x, x])], '');
    const ge = select([['', '—'], ...meta.genders.map((x) => [x, x])], '');
    const note = h('input');
    const sense = h('input', { placeholder: 'only if the word also means something else, e.g. “the menu command”' });
    const keep = h('input', { type: 'checkbox' });
    const close = modal('Add a glossary term', h('div', { class: 'stack' },
      h('div', { class: 'grid g2' }, field('Term (source language)', term), field(`Translation (${state.info.target_lang})`, tr)),
      h('div', { class: 'grid g2' }, field('Type', ty), field('Gender', ge)),
      field('Used as', sense),
      field('Note', note),
      h('label', { class: 'check' }, keep, 'Keep the original spelling (no translation)'),
      h('div', {}, h('button', {
        class: 'primary',
        onclick: async () => {
          try {
            const r = await api(`/p/${state.slug}/glossary`, {
              method: 'POST',
              body: { term: term.value, translation: tr.value, type: ty.value, gender: ge.value, note: note.value, sense: sense.value, keep_original: keep.checked },
            });
            close();
            if (r?.propagation_job) watchPropagation(r.propagation_job);
            load();
            toast('Term added.', 'ok');
          } catch (e) { fail(e); }
        },
      }, 'Add (approved)'))));
  }

  q.addEventListener('keydown', (e) => { if (e.key === 'Enter') { resetNav(); load(true).catch(fail); } });
  [typeSel, sortSel].forEach((el) => el.addEventListener('change', () => { resetNav(); load(true).catch(fail); }));

  bulkControls.append(
    h('span', { class: 'small muted' }, 'Selected:'),
    h('button', { class: 'small', onclick: () => bulk('approved') }, 'Approve'),
    h('button', { class: 'small', onclick: () => bulk('rejected') }, 'Reject'),
    h('button', { class: 'small', onclick: () => bulk('candidate') }, 'Back to candidates'),
    h('button', { class: 'small danger', onclick: () => confirm('Delete the selected terms?') && bulk('delete') }, 'Delete'));
  filterRow.append(q, typeSel, sortSel, h('span', { class: 'spacer' }), bulkControls);
  tableWrap.append(
    h('table', {},
      h('thead', {}, h('tr', {},
        h('th', {}, h('input', {
          type: 'checkbox',
          onchange: (e) => {
            rowsCache.forEach((r) => (e.target.checked ? selected.add(r.id) : selected.delete(r.id)));
            load(false);
          },
        })),
        h('th', {}, 'Term'), h('th', {}, 'Translation'), h('th', {}, 'Type'), h('th', {}, 'Gender'),
        h('th', { class: 'num' }, 'Used'), h('th', {}, 'Status'),
        h('th', { title: 'Only for words that also mean something else: the sense in which this is the game term' }, 'Used as'),
        h('th', {}, 'Note'), h('th', {}, ''))),
      tbody));

  main.append(
    head('Glossary', 'Every agent batch is told how to render the terms it contains. Approve what is right; edit what is not.',
      h('button', { onclick: bootstrap }, 'Find candidates in the source'),
      h('button', { onclick: addTerm }, 'Add term'),
      h('button', {
        onclick: async () => {
          if (!confirm('Approve every proposed term?')) return;
          const r = await api(`/p/${state.slug}/glossary/bulk`, { method: 'POST', body: { action: 'approve_all_proposed' } });
          if (r?.propagation_job) watchPropagation(r.propagation_job);
          toast(`${r.count} approved.`, 'ok');
          load();
        },
      }, 'Approve all proposed')),
    h('div', { class: 'card small muted', style: { marginBottom: '14px' } },
      'Flow: “Find candidates” scans the source for tooltip terms and recurring names → on Agents & tasks run a ',
      h('b', {}, 'Glossary'),
      ' task so an agent proposes translations with types and genders → review the Proposed tab → approve. Agents also add new terms while translating. ',
      h('b', {}, 'Used as'),
      ' marks a word that also means something else (“Load” the menu command, not “a heavy load”): translators then use the rendering only in that sense and translate the rest by context; the quality check only insists on it inside game tags.'),
    status,
    h('div', { class: 'card' },
      tabs,
      filterRow,
      info,
      tableWrap,
      emptyBox,
      pager));
  await load();
}
