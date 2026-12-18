import {
  api, fail, field, fill, fmt, h, head, isAbortError, main, pill, rich, safeAction, select, state, toast,
} from './core.js';

const DIFF_TOKEN = /<LSTag\b[^>]*>|<\/LSTag>|<\/?(?:i|b|hl|B|I)>|<[Bb][Rr]\s*\/?>|\[\d+\]|\[[A-Za-z][A-Za-z0-9]*_[\w-]+\]|\{[^{}\s]+\}|%(?:\d+\$)?[sdif]|[\p{L}\p{N}_'-]+|\s+|./gu;

function tokenizeForDiff(text) {
  return (text || '').match(DIFF_TOKEN) || [];
}

function diffTokens(oldText, newText) {
  const a = tokenizeForDiff(oldText);
  const b = tokenizeForDiff(newText);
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
    let i = 0, j = 0;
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

function renderDiff(oldText, newText) {
  const frag = document.createDocumentFragment();
  for (const seg of diffTokens(oldText, newText)) {
    if (seg.type === 'del') frag.append(h('span', { class: 'diff-del' }, seg.text));
    else if (seg.type === 'add') frag.append(h('span', { class: 'diff-add' }, seg.text));
    else frag.append(document.createTextNode(seg.text));
  }
  return frag;
}

export async function strings(params = {}, { signal: routeSignal } = {}) {
  const i = state.info;
  const f = {
    q: params.q || '',
    field: params.field || 'both',
    status: params.status || '',
    kind: params.kind || '',
    flagged: params.flagged === '1',
    code: params.code || '',
    sort: params.sort || '',
    limit: 50,
  };
  let rows = [], total = null, selected = null, historyOpen = false, showDiff = false;
  let nav = { cursor: '', direction: 'next', page: 1 };
  let nextCursor = null, prevCursor = null;
  const q = h('input', { placeholder: 'Search text or handle…', value: f.q, style: { flex: 1, minWidth: '200px' } });
  const fieldSel = select([['both', 'Source + translation'], ['source', 'Source'], ['target', 'Translation'], ['ref', 'Reference'], ['uid', 'Handle']], f.field);
  const statusSel = select([
    ['', 'Any status'], ['todo', 'To do'], ['done', 'Translated (any)'],
    ['translated', 'Translated by agent'], ['checked', 'Checked by review agent'],
    ['reviewed', 'Approved by you'], ['claimed', 'In a task'],
    ['stuck', 'Needs a person (agents gave up)'], ['skip', 'Skipped'],
  ], f.status);
  const kindSel = select([['', 'Any kind'], ...i.kinds.map((k) => [k, i.kind_labels[k]]), ['dev', 'Developer notes'], ['empty', 'Symbols / numbers']], f.kind);
  const flagged = h('input', { type: 'checkbox', checked: f.flagged });
  const byRisk = h('input', { type: 'checkbox', checked: f.sort === 'risk' });
  const tbody = h('tbody');
  const info = h('span', { class: 'muted small' });
  const editor = h('div', { class: 'card editor' }, h('div', { class: 'empty' }, 'Select a string to edit it.'));
  const pager = h('div', { class: 'pager' });

  let loadSeq = 0;
  let loadAbort = null;
  let openSeq = 0;
  let openAbort = null;
  if (routeSignal) {
    routeSignal.addEventListener('abort', () => {
      loadAbort?.abort();
      openAbort?.abort();
    }, { once: true });
  }

  async function load(fetchTotal = true) {
    const seq = ++loadSeq;
    if (loadAbort) loadAbort.abort();
    const controller = new AbortController();
    loadAbort = controller;
    Object.assign(f, {
      q: q.value,
      field: fieldSel.value,
      status: statusSel.value,
      kind: kindSel.value,
      flagged: flagged.checked,
      sort: byRisk.checked ? 'risk' : '',
    });
    const needTotal = fetchTotal || total === null;
    const qs = new URLSearchParams({
      q: f.q, field: f.field, status: f.status, kind: f.kind,
      flagged: f.flagged, code: f.code, sort: f.sort, limit: f.limit,
      include_total: needTotal ? '1' : '0',
    });
    if (nav.cursor) {
      qs.set('cursor', nav.cursor);
      qs.set('direction', nav.direction);
    }
    let r;
    try {
      r = await api(`/p/${state.slug}/units?${qs}`, { signal: controller.signal });
    } catch (e) {
      if (isAbortError(e)) return;
      throw e;
    }
    if (seq !== loadSeq || controller.signal.aborted || routeSignal?.aborted) return;
    if (!r.rows.length && nav.cursor) {
      nav = { cursor: '', direction: 'next', page: 1 };
      return load(true);
    }
    rows = r.rows;
    if (r.total !== null && r.total !== undefined) total = r.total;
    nextCursor = r.next_cursor || null;
    prevCursor = r.prev_cursor || null;
    if (!prevCursor) nav.page = 1;
    info.textContent = `${fmt(total ?? rows.length)} strings${f.code ? ` · issue: ${f.code}` : ''}`;
    tbody.replaceChildren(...rows.map((u) => h('tr', {
      class: `clickable${selected === u.id ? ' selected' : ''}`,
      onclick: safeAction(() => open(u.id)),
    },
    h('td', {}, h('div', { class: 'cell-text' }, rich(u.source))),
    h('td', {}, u.target
      ? h('div', { class: 'cell-text' }, rich(u.target))
      : h('span', { class: 'muted small' }, u.ref ? 'ref: ' + u.ref.slice(0, 80) : '—')),
    h('td', {},
      pill(u.status),
      u.flags.length
        ? h('div', { class: 'small', style: { color: u.flags.some((x) => x.level === 'error') ? 'var(--err)' : 'var(--warn)' } },
            `${u.flags.length} issue${u.flags.length > 1 ? 's' : ''}`)
        : null,
      u.risk
        ? h('div', { class: 'small muted', title: 'How likely this translation needs a change (0–100), from its warnings, failed attempts, earlier re-translations and length' }, `risk ${u.risk}`)
        : null))));
    const pages = Math.max(1, Math.ceil((total ?? rows.length) / f.limit));
    pager.replaceChildren(
      h('span', { class: 'muted small' }, `Page ${nav.page} of ${fmt(pages)}`),
      h('button', {
        disabled: !prevCursor,
        onclick: safeAction(() => {
          nav = { cursor: prevCursor, direction: 'prev', page: Math.max(1, nav.page - 1) };
          return load(false);
        }),
      }, '‹ Prev'),
      h('button', {
        disabled: !nextCursor,
        onclick: safeAction(() => {
          nav = { cursor: nextCursor, direction: 'next', page: nav.page + 1 };
          return load(false);
        }),
      }, 'Next ›'));
  }

  async function open(id) {
    const seq = ++openSeq;
    selected = id;
    [...tbody.children].forEach((tr, idx) => tr.classList.toggle('selected', rows[idx]?.id === id));
    if (openAbort) openAbort.abort();
    const controller = new AbortController();
    openAbort = controller;

    let u;
    try {
      u = await api(`/p/${state.slug}/units/${id}`, { signal: controller.signal });
    } catch (e) {
      if (isAbortError(e)) return;
      throw e;
    }
    if (seq !== openSeq || selected !== id || controller.signal.aborted || routeSignal?.aborted) return;
    renderEditor(u);
  }

  function move(delta) {
    const idx = rows.findIndex((r) => r.id === selected);
    const next = rows[idx + delta];
    if (next) open(next.id).catch(fail);
  }

  function renderEditor(u) {
    const ta = h('textarea', {
      class: 'target',
      value: u.target || '',
      placeholder: u.ref ? 'Reference: ' + u.ref : `Translation in ${i.target_lang}…`,
    });
    const taF = h('textarea', {
      value: u.target_f || '',
      placeholder: 'Feminine form (only when the line must change for a female player character)',
      rows: 2,
    });
    const issuesEl = h('div', { class: 'issues' });
    const note = h('input', { value: u.note || '', placeholder: 'Note for yourself / reviewers' });
    const showIssues = (list) => issuesEl.replaceChildren(...(list.length
      ? list.map((x) => h('div', { class: `issue ${x.level}` }, x.msg))
      : [ta.value ? h('div', { class: 'issue ok' }, 'No problems found.') : '']));
    showIssues(u.issues || []);
    let t;
    const validate = () => {
      clearTimeout(t);
      t = setTimeout(async () => {
        if (!ta.value.trim()) return showIssues([]);
        try {
          const res = await api(`/p/${state.slug}/units/${u.id}/validate`, {
            method: 'POST',
            body: { target: ta.value, target_f: taF.value },
          });
          showIssues(res.issues);
        } catch (e) { fail(e); }
      }, 350);
    };
    ta.addEventListener('input', validate);
    taF.addEventListener('input', validate);

    async function save(approve, force = false) {
      try {
        const r = await api(`/p/${state.slug}/units/${u.id}`, {
          method: 'PUT',
          body: { target: ta.value, target_f: taF.value, approve, note: note.value, force },
        });
        if (!r.ok) {
          showIssues(r.issues);
          if (confirm('This translation has errors (see the list). Save it anyway?')) return save(approve, true);
          return;
        }
        const savedId = u.id;
        const msg = `Saved${r.propagated ? ` (+${r.propagated} identical strings)` : ''}.`;
        const toastOpts = r.history_id
          ? {
              action: {
                label: 'Undo',
                onClick: async () => {
                  try {
                    await api(`/p/${state.slug}/units/${savedId}/history/${r.history_id}/restore`, { method: 'POST' });
                    toast('Restored previous version.', 'ok');
                    await load();
                    await open(savedId);
                  } catch (e) { fail(e); }
                },
              },
            }
          : null;
        toast(msg, 'ok', toastOpts);
        await load();
        move(1);
      } catch (e) { fail(e); }
    }

    async function act(action) {
      try {
        await api(`/p/${state.slug}/units/${u.id}`, { method: 'PUT', body: { action } });
        await load();
        await open(u.id);
      } catch (e) { fail(e); }
    }

    ta.addEventListener('keydown', (e) => {
      if (e.ctrlKey && e.key === 'Enter') { e.preventDefault(); save(true); }
      else if (e.ctrlKey && e.key.toLowerCase() === 's') { e.preventDefault(); save(undefined); }
      else if (e.altKey && e.key === 'ArrowDown') { e.preventDefault(); move(1); }
      else if (e.altKey && e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
    });

    function buildHistory() {
      if (!u.history.length) return null;
      const listEl = h('div', { class: 'history-list' });
      const arrow = h('span', { class: 'history-arrow' }, historyOpen ? '▼' : '▶');
      const toggleBtn = h('button', {
        type: 'button',
        class: 'history-toggle-btn',
        'aria-expanded': String(historyOpen),
        onclick: () => {
          historyOpen = !historyOpen;
          arrow.textContent = historyOpen ? '▼' : '▶';
          toggleBtn.setAttribute('aria-expanded', String(historyOpen));
          listEl.style.display = historyOpen ? '' : 'none';
        },
      }, arrow, h('span', {}, `History (${u.history.length})`));
      const diffInput = h('input', {
        type: 'checkbox',
        checked: showDiff,
        onchange: () => {
          showDiff = diffInput.checked;
          if (showDiff && !historyOpen) {
            historyOpen = true;
            arrow.textContent = '▼';
            toggleBtn.setAttribute('aria-expanded', 'true');
            listEl.style.display = '';
          }
          renderHistoryRows();
        },
      });

      function renderHistoryRows() {
        fill(listEl, u.history.map((x) => {
          const restoreBtn = h('button', {
            type: 'button',
            class: 'small history-restore',
            onclick: async () => {
              restoreBtn.disabled = true;
              try {
                await api(`/p/${state.slug}/units/${u.id}/history/${x.id}/restore`, { method: 'POST' });
                toast('Restored.', 'ok');
                await load();
                await open(u.id);
              } catch (e) {
                fail(e);
                restoreBtn.disabled = false;
              }
            },
          }, 'Restore');
          return h('div', { class: 'history-row' },
            h('div', { class: 'history-row-head' },
              h('span', { class: 'small muted' }, `${x.at} · ${x.origin || 'unknown'}`),
              restoreBtn),
            h('div', { class: 'history-text' },
              showDiff ? renderDiff(x.target || '', u.target || '') : (x.target || '')));
        }));
      }

      listEl.style.display = historyOpen ? '' : 'none';
      renderHistoryRows();

      return h('section', { class: 'history-section' },
        h('div', { class: 'history-head' },
          toggleBtn,
          h('label', { class: 'diff-switch' },
            h('span', { class: 'small muted' }, 'Show diff'),
            diffInput,
            h('span', { class: 'diff-switch-track', 'aria-hidden': 'true' }))),
        listEl);
    }

    fill(editor,
      h('div', { class: 'row between' },
        h('div', { class: 'row' },
          pill(u.status),
          h('span', { class: 'muted small' }, `${i.kind_labels[u.kind] || u.kind}${u.speaker ? ' · ' + u.speaker : ''} · ${u.uid}`)),
        h('div', { class: 'row' },
          h('button', { class: 'small', onclick: () => move(-1) }, '↑'),
          h('button', { class: 'small', onclick: () => move(1) }, '↓'))),
      h('h3', {}, `Source (${i.source_lang})`),
      h('div', { class: 'text-block' }, rich(u.source)),
      u.twins > 1 ? h('div', { class: 'small muted', style: { marginTop: '4px' } }, `Identical text appears ${u.twins}× in the game — saving updates the untranslated copies too.`) : null,
      u.ref ? h('details', {},
        h('summary', { class: 'small muted', style: { cursor: 'pointer', marginTop: '8px' } }, 'Reference translation'),
        h('div', { class: 'text-block small' }, rich(u.ref))) : null,
      h('h3', {}, `Translation (${i.target_lang})`),
      ta,
      h('details', { open: !!u.target_f },
        h('summary', { class: 'small muted', style: { cursor: 'pointer', margin: '6px 0' } }, 'Feminine variant for the player'),
        taF),
      h('div', { style: { margin: '8px 0' } }, issuesEl),
      h('div', { class: 'row' },
        h('button', { class: 'primary', onclick: () => save(true), title: 'Saves your text and marks it approved by you, then opens the next string (Ctrl+Enter)' }, 'Approve & next'),
        h('button', { onclick: () => save(undefined), title: 'Saves your text without approving it — come back to it later (Ctrl+S)' }, 'Save'),
        u.status === 'skip'
          ? h('button', { onclick: () => act('unskip') }, 'Un-skip')
          : h('button', { onclick: () => act('skip') }, 'Skip'),
        u.target
          ? h('button', { class: 'danger', onclick: () => confirm('Clear this translation and send it back to the queue?') && act('reset') }, 'Reset')
          : null),
      h('div', { class: 'small muted', style: { marginTop: '6px' } },
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'Enter'), ' save + mark approved, next · ',
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'S'), ' save, not approved yet · ',
        h('kbd', {}, 'Alt'), '+', h('kbd', {}, '↑↓'), ' move'),
      field('Note', note),
      u.conversation
        ? h('div', {},
            h('h3', {}, `Conversation · ${u.conversation.group}`),
            u.conversation.synopsis ? h('div', { class: 'small muted', style: { marginBottom: '6px' } }, u.conversation.synopsis) : null,
            h('div', { class: 'text-block small', style: { whiteSpace: 'normal' } }, u.conversation.lines.map((x) => h('div', {
              style: {
                padding: '3px 0',
                fontWeight: x.id === u.id ? '600' : '400',
                borderLeft: x.id === u.id ? '3px solid var(--accent)' : '3px solid transparent',
                paddingLeft: '6px',
              },
            },
            h('span', { class: 'muted' }, `${x.speaker || '—'}: `),
            rich(x.source),
            x.target ? h('div', { class: 'muted' }, rich(x.target)) : null))))
        : null,
      u.context ? h('div', { class: 'small muted', style: { marginTop: '6px' } }, `Stage note: ${u.context}`) : null,
      u.glossary.length
        ? h('div', {},
            h('h3', {}, 'Glossary terms'),
            u.glossary.map((g) => h('span', { class: 'chip', title: [g.type, g.gender, g.note].filter(Boolean).join(' · ') },
              h('b', {}, g.term), '→', g.keep_original ? g.term : g.translation,
              g.status === 'proposed' ? h('span', { class: 'muted' }, '(proposed)') : null)))
        : null,
      u.similar.length
        ? h('div', {},
            h('h3', {}, 'Similar translated lines'),
            u.similar.map((s) => h('div', { class: 'small', style: { marginBottom: '6px' } }, h('div', { class: 'muted' }, s.source), h('div', {}, s.target))))
        : null,
      buildHistory());
    ta.focus();
  }

  const go = safeAction(() => {
    nav = { cursor: '', direction: 'next', page: 1 };
    total = null;
    f.code = '';
    return load(true);
  });
  q.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
  [fieldSel, statusSel, kindSel, flagged, byRisk].forEach((el) => el.addEventListener('change', go));

  main.append(
    head('Strings', `${i.source_lang} → ${i.target_lang}`),
    h('div', { class: 'split' },
      h('div', { class: 'card' },
        h('div', { class: 'row', style: { marginBottom: '10px' } },
          q, fieldSel, statusSel, kindSel,
          h('label', { class: 'check small' }, flagged, 'With issues'),
          h('label', { class: 'check small', title: 'Model translations that show a warning sign, the most doubtful first' }, byRisk, 'Riskiest first'),
          h('button', { onclick: go }, 'Search')),
        h('div', { class: 'row between' }, info),
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {}, h('th', {}, i.source_lang), h('th', {}, i.target_lang), h('th', { style: { width: '96px' } }, 'Status'))),
          tbody),
        pager),
      editor));
  await load();
  if (params.id) open(Number(params.id)).catch(fail);
}
