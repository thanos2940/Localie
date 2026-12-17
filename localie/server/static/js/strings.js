import {
  api, confirmLeaveIfDirty, fail, field, fill, fmt, h, head, main, pill, rich, select, setDirtyGuard, state, toast,
} from './core.js';

export async function strings(params = {}) {
  const i = state.info;
  const f = {
    q: params.q || '',
    field: params.field || 'both',
    status: params.status || '',
    kind: params.kind || '',
    flagged: params.flagged === '1',
    code: params.code || '',
    sort: params.sort || '',
    offset: 0,
    limit: 50,
  };
  let rows = [], total = 0, selected = null;
  let isEditorDirty = () => false;
  let editorKeyHandler = null;
  setDirtyGuard(() => isEditorDirty());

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

  function resetEditor() {
    selected = null;
    isEditorDirty = () => false;
    if (editorKeyHandler) {
      editor.removeEventListener('keydown', editorKeyHandler);
      editorKeyHandler = null;
    }
    fill(editor, h('div', { class: 'empty' }, 'Select a string to edit it.'));
  }

  async function load() {
    Object.assign(f, {
      q: q.value,
      field: fieldSel.value,
      status: statusSel.value,
      kind: kindSel.value,
      flagged: flagged.checked,
      sort: byRisk.checked ? 'risk' : '',
    });
    const qs = new URLSearchParams({
      q: f.q, field: f.field, status: f.status, kind: f.kind,
      flagged: f.flagged, code: f.code, sort: f.sort, offset: f.offset, limit: f.limit,
    });
    const r = await api(`/p/${state.slug}/units?${qs}`);
    rows = r.rows;
    total = r.total;
    info.textContent = `${fmt(total)} strings${f.code ? ` · issue: ${f.code}` : ''}`;
    tbody.replaceChildren(...rows.map((u) => h('tr', {
      class: `clickable${selected === u.id ? ' selected' : ''}`,
      onclick: () => open(u.id).catch(fail),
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
    const page = Math.floor(f.offset / f.limit) + 1;
    const pages = Math.max(1, Math.ceil(total / f.limit));
    pager.replaceChildren(
      h('span', { class: 'muted small' }, `Page ${page} of ${fmt(pages)}`),
      h('button', {
        disabled: f.offset === 0,
        onclick: () => {
          if (!confirmLeaveIfDirty()) return;
          if (isEditorDirty()) resetEditor();
          f.offset = Math.max(0, f.offset - f.limit);
          load().catch(fail);
        },
      }, '‹ Prev'),
      h('button', {
        disabled: f.offset + f.limit >= total,
        onclick: () => {
          if (!confirmLeaveIfDirty()) return;
          if (isEditorDirty()) resetEditor();
          f.offset += f.limit;
          load().catch(fail);
        },
      }, 'Next ›'));
  }

  async function open(id, { force = false } = {}) {
    if (!force) {
      if (id === selected) return false;
      if (!confirmLeaveIfDirty()) return false;
    }
    selected = id;
    [...tbody.children].forEach((tr, idx) => tr.classList.toggle('selected', rows[idx]?.id === id));
    const u = await api(`/p/${state.slug}/units/${id}`);
    renderEditor(u);
    return true;
  }

  async function move(delta) {
    if (!delta) return;
    const idx = rows.findIndex((r) => r.id === selected);
    if (idx === -1) {
      if (rows.length) {
        await open(delta > 0 ? rows[0].id : rows[rows.length - 1].id);
      } else if (delta < 0 && f.offset > 0) {
        if (!confirmLeaveIfDirty()) return;
        f.offset = Math.max(0, f.offset - f.limit);
        await load();
        if (rows.length) await open(rows[rows.length - 1].id, { force: true });
      }
      return;
    }
    const nextIdx = idx + delta;
    if (nextIdx >= 0 && nextIdx < rows.length) {
      await open(rows[nextIdx].id);
      return;
    }
    if (delta > 0 && f.offset + f.limit < total) {
      if (!confirmLeaveIfDirty()) return;
      f.offset += f.limit;
      await load();
      if (rows.length) await open(rows[0].id, { force: true });
    } else if (delta < 0 && f.offset > 0) {
      if (!confirmLeaveIfDirty()) return;
      f.offset = Math.max(0, f.offset - f.limit);
      await load();
      if (rows.length) await open(rows[rows.length - 1].id, { force: true });
    }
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
    const statusPill = pill(u.status);
    const dirtyPill = h('span', { class: 'pill dirty', hidden: true }, 'Unsaved changes');
    const saveBtn = h('button', {
      onclick: () => save(undefined),
      title: 'Saves your text in place without approving it (Ctrl+S)',
    }, 'Save');

    let saved = {
      target: u.target || '',
      target_f: u.target_f || '',
      note: u.note || '',
    };
    const checkDirty = () => ta.value !== saved.target || taF.value !== saved.target_f || note.value !== saved.note;
    const syncDirty = () => {
      const dirty = checkDirty();
      dirtyPill.hidden = !dirty;
      saveBtn.classList.toggle('dirty', dirty);
    };
    isEditorDirty = checkDirty;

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
    ta.addEventListener('input', () => { syncDirty(); validate(); });
    taF.addEventListener('input', () => { syncDirty(); validate(); });
    note.addEventListener('input', syncDirty);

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
        saved = { target: ta.value, target_f: taF.value, note: note.value };
        syncDirty();
        if (r.status) {
          statusPill.className = `pill ${r.status}`;
          statusPill.textContent = r.status;
        }
        if (Array.isArray(r.issues)) showIssues(r.issues);
        toast(`Saved${r.propagated ? ` (+${r.propagated} identical strings)` : ''}.`, 'ok');
        await load();
        if (approve) await move(1);
      } catch (e) { fail(e); }
    }

    async function act(action) {
      if (action !== 'reset' && !confirmLeaveIfDirty()) return;
      try {
        await api(`/p/${state.slug}/units/${u.id}`, { method: 'PUT', body: { action } });
        isEditorDirty = () => false;
        await load();
        await open(u.id, { force: true });
      } catch (e) { fail(e); }
    }

    if (editorKeyHandler) editor.removeEventListener('keydown', editorKeyHandler);
    editorKeyHandler = (e) => {
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key === 'Enter') { e.preventDefault(); save(true); }
      else if (mod && e.key.toLowerCase() === 's') { e.preventDefault(); save(undefined); }
      else if (e.altKey && e.key === 'ArrowDown') { e.preventDefault(); move(1).catch(fail); }
      else if (e.altKey && e.key === 'ArrowUp') { e.preventDefault(); move(-1).catch(fail); }
    };
    editor.addEventListener('keydown', editorKeyHandler);

    fill(editor,
      h('div', { class: 'row between' },
        h('div', { class: 'row' },
          statusPill,
          dirtyPill,
          h('span', { class: 'muted small' }, `${i.kind_labels[u.kind] || u.kind}${u.speaker ? ' · ' + u.speaker : ''} · ${u.uid}`)),
        h('div', { class: 'row' },
          h('button', { class: 'small', onclick: () => move(-1).catch(fail) }, '↑'),
          h('button', { class: 'small', onclick: () => move(1).catch(fail) }, '↓'))),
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
        saveBtn,
        u.status === 'skip'
          ? h('button', { onclick: () => act('unskip') }, 'Un-skip')
          : h('button', { onclick: () => act('skip') }, 'Skip'),
        u.target
          ? h('button', { class: 'danger', onclick: () => confirm('Clear this translation and send it back to the queue?') && act('reset') }, 'Reset')
          : null),
      h('div', { class: 'small muted', style: { marginTop: '6px' } },
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'Enter'), ' approve & next · ',
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'S'), ' save in place · ',
        h('kbd', {}, 'Alt'), '+', h('kbd', {}, '↑↓'), ' move across pages'),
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
      u.history.length
        ? h('details', {},
            h('summary', { class: 'small muted', style: { cursor: 'pointer', marginTop: '10px' } }, `History (${u.history.length})`),
            u.history.map((x) => h('div', { class: 'small', style: { marginTop: '4px' } }, h('span', { class: 'muted' }, `${x.at} · ${x.origin}: `), x.target)))
        : null);
    ta.focus();
  }

  const go = () => {
    if (!confirmLeaveIfDirty()) {
      q.value = f.q;
      fieldSel.value = f.field;
      statusSel.value = f.status;
      kindSel.value = f.kind;
      flagged.checked = f.flagged;
      byRisk.checked = f.sort === 'risk';
      return;
    }
    if (isEditorDirty()) resetEditor();
    f.offset = 0;
    f.code = '';
    load().catch(fail);
  };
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
