// Workspace-level Shared Glossary management view (glossary.db across projects).
import {
  api, apiDownload, confirmDialog, fail, field, fill, fmt, h, head, main, modal, registerDirtyGuard, select, state, toast,
} from './core.js';

const DEFAULT_TYPES = [
  'character', 'location', 'organization', 'deity', 'creature', 'item', 'spell', 'mechanic', 'title', 'other',
];
const DEFAULT_GENDERS = ['masculine', 'feminine', 'neuter', 'plural'];

export async function workspaceGlossaryPage(params = {}) {
  const filter = {
    source_lang: params.source_lang || '',
    target_code: params.target_code || '',
    origin: params.origin || '',
    type: params.type || '',
    q: params.q || '',
    sort: params.sort || 'term',
    offset: 0,
    limit: 100,
  };

  const pairBar = h('div', { class: 'ws-pair-pills' });
  const qInput = h('input', {
    value: filter.q,
    placeholder: 'Search shared terms or translations…',
    'aria-label': 'Search shared terms or translations',
  });
  const typeSel = h('select', { 'aria-label': 'Filter by type' });
  const originSel = h('select', { 'aria-label': 'Filter by origin project' });
  const sortSel = select([
    ['term', 'Alphabetical (A–Z)'],
    ['updated', 'Recently updated'],
    ['origin', 'Origin project'],
  ], filter.sort, { 'aria-label': 'Sort order' });
  const info = h('span', { class: 'muted small' });
  const tbody = h('tbody');
  const pager = h('div', { class: 'pager' });
  let meta = { types: DEFAULT_TYPES, genders: DEFAULT_GENDERS, pairs: [], origins: [], total: 0, total_all: 0 };
  const pendingPatches = new Set();
  const dirtyInputs = new Set();
  let loadSeq = 0;
  let searchTimer = null;

  function pruneDirtyInputs() {
    for (const el of dirtyInputs) {
      if (!el.isConnected) dirtyInputs.delete(el);
    }
  }

  registerDirtyGuard({
    isDirty: () => {
      pruneDirtyInputs();
      return dirtyInputs.size > 0;
    },
    isSaving: () => pendingPatches.size > 0,
    title: 'Discard unsaved shared glossary edits?',
    message: () => {
      pruneDirtyInputs();
      if (dirtyInputs.size > 0) {
        return 'You have unsaved shared glossary edits. Leaving this page will discard them.';
      }
      return 'A shared glossary edit is still being saved. Leaving this page now could interrupt it.';
    },
    confirmLabel: 'Leave anyway',
    cancelLabel: 'Stay on page',
  });

  function hasActiveFilters() {
    return qInput.value !== '' || typeSel.value !== '' || originSel.value !== '' || sortSel.value !== 'term';
  }

  const clearFiltersBtn = h('button', {
    type: 'button',
    class: 'small ghost glossary-clear-btn',
    hidden: true,
    onclick: () => {
      clearTimeout(searchTimer);
      searchTimer = null;
      qInput.value = '';
      filter.q = '';
      typeSel.value = '';
      filter.type = '';
      originSel.value = '';
      filter.origin = '';
      sortSel.value = 'term';
      filter.sort = 'term';
      filter.offset = 0;
      updateClearButton();
      load().catch(fail);
    },
  }, 'Clear');

  function updateClearButton() {
    clearFiltersBtn.hidden = !hasActiveFilters();
  }

  function updateSidebarCount(totalAll) {
    if (state.meta && typeof totalAll === 'number') {
      state.meta.workspace_glossary_count = totalAll;
      state.onSidebarRefresh?.();
    }
  }

  function patchEntry(id, body) {
    const req = api(`/workspace/glossary/${id}`, { method: 'PUT', body });
    pendingPatches.add(req);
    req.catch(() => {}).finally(() => pendingPatches.delete(req));
    return req;
  }

  async function deleteEntry(row) {
    const ok = await confirmDialog({
      title: `Remove “${row.term}” from Shared Glossary?`,
      message: 'Projects that inherited this term will stop seeing it. Existing project-local copies are not affected.',
      confirmLabel: 'Remove term',
      danger: true,
    });
    if (!ok) return;
    try {
      const res = await api(`/workspace/glossary/${row.id}`, { method: 'DELETE' });
      updateSidebarCount(res.total_all);
      toast(`Removed “${row.term}” from shared glossary.`, 'ok');
      await load();
    } catch (e) {
      fail(e);
    }
  }

  function renderRow(r) {
    const committed = {
      translation: r.translation || '',
      keep_original: Boolean(r.keep_original),
      type: r.type || '',
      gender: r.gender || '',
      sense: r.sense || '',
      note: r.note || '',
    };

    const saveCue = h('span', {
      class: 'glossary-save-cue',
      role: 'status',
      'aria-live': 'polite',
      hidden: true,
    });
    let saveCueTimer = null;
    const flashSaved = () => {
      clearTimeout(saveCueTimer);
      saveCue.textContent = 'Saved ✓';
      saveCue.hidden = false;
      saveCueTimer = setTimeout(() => {
        saveCue.hidden = true;
        saveCue.textContent = '';
        saveCueTimer = null;
      }, 2200);
    };

    const syncDirty = (el, key) => {
      if (el.value !== committed[key]) dirtyInputs.add(el);
      else dirtyInputs.delete(el);
    };

    const trInput = h('input', {
      value: committed.keep_original ? r.term : committed.translation,
      placeholder: '—',
      'aria-label': `Translation for ${r.term}`,
      class: committed.keep_original ? 'is-keep-original' : '',
      oninput: () => {
        if (!keepCb.checked) syncDirty(trInput, 'translation');
      },
      onchange: async () => {
        if (keepCb.checked) return;
        const nextVal = trInput.value;
        if (nextVal === committed.translation && !committed.keep_original) {
          dirtyInputs.delete(trInput);
          return;
        }
        try {
          const res = await patchEntry(r.id, { translation: nextVal, keep_original: false });
          committed.translation = res?.translation ?? nextVal;
          committed.keep_original = Boolean(res?.keep_original ?? false);
          r.translation = committed.translation;
          r.keep_original = committed.keep_original;
          dirtyInputs.delete(trInput);
          applyKeepOriginal(committed.keep_original, committed.translation);
          flashSaved();
        } catch (err) {
          applyKeepOriginal(committed.keep_original, committed.translation);
          dirtyInputs.delete(trInput);
          fail(err);
        }
      },
    });
    trInput.readOnly = committed.keep_original;

    const keepCb = h('input', {
      type: 'checkbox',
      checked: committed.keep_original,
      onchange: async () => {
        const nextKeep = keepCb.checked;
        keepCb.disabled = true;
        applyKeepOriginal(nextKeep, committed.translation);
        dirtyInputs.delete(trInput);
        try {
          const payload = nextKeep
            ? { keep_original: true }
            : { translation: committed.translation, keep_original: false };
          const res = await patchEntry(r.id, payload);
          committed.keep_original = Boolean(res?.keep_original ?? nextKeep);
          committed.translation = res?.translation ?? committed.translation;
          r.keep_original = committed.keep_original;
          r.translation = committed.translation;
          applyKeepOriginal(committed.keep_original, committed.translation);
          flashSaved();
          if (!committed.keep_original) trInput.focus();
        } catch (err) {
          applyKeepOriginal(committed.keep_original, committed.translation);
          fail(err);
        } finally {
          keepCb.disabled = false;
        }
      },
    });

    function applyKeepOriginal(isKeep, translationVal) {
      keepCb.checked = isKeep;
      trInput.readOnly = isKeep;
      trInput.classList.toggle('is-keep-original', isKeep);
      trInput.value = isKeep ? r.term : translationVal;
    }

    const commitField = async (el, key) => {
      const nextVal = el.value;
      if (nextVal === committed[key]) {
        dirtyInputs.delete(el);
        return;
      }
      try {
        const res = await patchEntry(r.id, { [key]: nextVal });
        committed[key] = res?.[key] ?? nextVal;
        r[key] = committed[key];
        el.value = committed[key];
        dirtyInputs.delete(el);
        flashSaved();
      } catch (err) {
        el.value = committed[key];
        dirtyInputs.delete(el);
        fail(err);
      }
    };

    const tySel = select([['', '—'], ...meta.types.map((x) => [x, x])], committed.type, {
      'aria-label': `Type for ${r.term}`,
      onchange: () => commitField(tySel, 'type'),
    });
    const geSel = select([['', '—'], ...meta.genders.map((x) => [x, x])], committed.gender, {
      'aria-label': `Gender for ${r.term}`,
      onchange: () => commitField(geSel, 'gender'),
    });
    const senseInput = h('input', {
      value: committed.sense,
      placeholder: '—',
      'aria-label': `Used as for ${r.term}`,
      oninput: () => syncDirty(senseInput, 'sense'),
      onchange: () => commitField(senseInput, 'sense'),
    });
    const noteInput = h('input', {
      value: committed.note,
      placeholder: '—',
      'aria-label': `Note for ${r.term}`,
      oninput: () => syncDirty(noteInput, 'note'),
      onchange: () => commitField(noteInput, 'note'),
    });

    return h('tr', {},
      h('td', {},
        h('b', {}, r.term),
        !filter.target_code ? h('div', { class: 'small muted' }, `${r.source_lang} → ${r.target_code}`) : null),
      h('td', { class: 'glossary-tr-cell' },
        h('div', { class: 'glossary-tr-row' }, trInput, h('span', { class: 'glossary-save-slot' }, saveCue)),
        h('label', { class: 'glossary-keep-toggle' }, keepCb, 'Keep original')),
      h('td', {}, tySel),
      h('td', {}, geSel),
      h('td', { class: 'small muted' }, r.origin_project_name || r.origin_project || 'Workspace'),
      h('td', { style: { minWidth: '110px' } }, senseInput),
      h('td', { style: { minWidth: '110px' } }, noteInput),
      h('td', { class: 'ws-actions-cell' },
        h('button', {
          type: 'button',
          class: 'small danger',
          onclick: () => deleteEntry(r),
        }, 'Remove')));
  }

  function renderPairs() {
    const pairs = meta.pairs || [];
    if (!pairs.length) {
      fill(pairBar);
      return;
    }
    const isAll = !filter.source_lang && !filter.target_code;
    fill(pairBar,
      h('button', {
        type: 'button',
        class: `phase-pill${isAll ? ' active' : ''}`,
        onclick: () => {
          filter.source_lang = '';
          filter.target_code = '';
          filter.origin = '';
          filter.offset = 0;
          load().catch(fail);
        },
      }, `All pairs (${fmt(meta.total_all || 0)})`),
      ...pairs.map((p) => {
        const active = filter.source_lang === p.source_lang && filter.target_code === p.target_code;
        return h('button', {
          type: 'button',
          class: `phase-pill${active ? ' active' : ''}`,
          onclick: () => {
            filter.source_lang = p.source_lang;
            filter.target_code = p.target_code;
            filter.origin = '';
            filter.offset = 0;
            load().catch(fail);
          },
        }, `${p.source_label} → ${p.target_label} (${fmt(p.count)})`);
      }));
  }

  async function load() {
    const seq = ++loadSeq;
    updateClearButton();
    const qs = new URLSearchParams({
      source_lang: filter.source_lang,
      target_code: filter.target_code,
      origin: filter.origin,
      type: filter.type,
      q: qInput.value,
      sort: sortSel.value,
      offset: String(filter.offset),
      limit: String(filter.limit),
    });
    const r = await api(`/workspace/glossary?${qs}`);
    if (seq !== loadSeq) return;
    meta = r;
    updateSidebarCount(r.total_all);

    if (!typeSel.options.length) {
      fill(typeSel, ...[['', 'Any type'], ...r.types.map((t) => [t, t])].map(([v, l]) => h('option', { value: v }, l)));
      typeSel.value = filter.type;
    }

    const prevOrigin = filter.origin;
    fill(originSel, ...[['', 'All origin projects'], ...(r.origins || []).map((o) => [o.slug, `${o.name} (${fmt(o.count)})`])].map(([v, l]) => h('option', { value: v }, l)));
    originSel.value = (r.origins || []).some((o) => o.slug === prevOrigin) ? prevOrigin : '';
    filter.origin = originSel.value;
    updateClearButton();

    renderPairs();
    info.textContent = `${fmt(r.total)} shared term${r.total === 1 ? '' : 's'}`;
    if (r.rows.length) {
      fill(tbody, ...r.rows.map(renderRow));
    } else {
      fill(tbody, h('tr', {}, h('td', { colspan: '8', class: 'empty' },
        r.total_all === 0
          ? 'No shared workspace terms yet. Approve terms in a project or click “Sync workspace” to populate.'
          : 'No shared terms match the current filter.')));
    }
    pruneDirtyInputs();

    const page = Math.floor(filter.offset / filter.limit) + 1;
    const pages = Math.max(1, Math.ceil((r.total || 0) / filter.limit));
    fill(pager,
      h('span', { class: 'muted small' }, `Page ${page} of ${fmt(pages)}`),
      h('button', {
        type: 'button',
        disabled: filter.offset <= 0,
        onclick: () => {
          filter.offset = Math.max(0, filter.offset - filter.limit);
          load().catch(fail);
        },
      }, '‹ Prev'),
      h('button', {
        type: 'button',
        disabled: filter.offset + filter.limit >= (r.total || 0),
        onclick: () => {
          filter.offset += filter.limit;
          load().catch(fail);
        },
      }, 'Next ›'));
  }

  function openAddSharedModal() {
    const defaultPair = (meta.pairs && meta.pairs[0]) || { source_lang: 'en', target_code: 'el' };
    const srcInput = h('input', { value: filter.source_lang || defaultPair.source_lang || 'en', placeholder: 'en' });
    const tgtInput = h('input', { value: filter.target_code || defaultPair.target_code || 'el', placeholder: 'el' });
    const termInput = h('input', { placeholder: 'Source term…' });
    const trInput = h('input', { placeholder: 'Approved translation…' });
    const tySel = select([['', '—'], ...meta.types.map((x) => [x, x])], '');
    const geSel = select([['', '—'], ...meta.genders.map((x) => [x, x])], '');
    const senseInput = h('input', { placeholder: 'Optional sense disambiguation' });
    const noteInput = h('input', { placeholder: 'Optional translator note' });
    const keepCb = h('input', { type: 'checkbox' });
    let close = () => {};

    const submitBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: async () => {
        if (!termInput.value.trim()) return toast('Enter a source term.', 'warn');
        if (!trInput.value.trim() && !keepCb.checked) return toast('Enter a translation or check keep original.', 'warn');
        submitBtn.disabled = true;
        try {
          const res = await api('/workspace/glossary', {
            method: 'POST',
            body: {
              source_lang: srcInput.value.trim() || 'en',
              target_code: tgtInput.value.trim() || 'el',
              term: termInput.value.trim(),
              translation: trInput.value.trim(),
              type: tySel.value,
              gender: geSel.value,
              sense: senseInput.value.trim(),
              note: noteInput.value.trim(),
              keep_original: keepCb.checked,
            },
          });
          updateSidebarCount(res.total_all);
          close();
          toast('Shared term saved.', 'ok');
          await load();
        } catch (e) {
          fail(e);
          submitBtn.disabled = false;
        }
      },
    }, 'Save shared term');

    close = modal('Add shared workspace term', h('div', { class: 'stack' },
      h('div', { class: 'grid g2' }, field('Source language code', srcInput), field('Target language code', tgtInput)),
      h('div', { class: 'grid g2' }, field('Term', termInput), field('Translation', trInput)),
      h('div', { class: 'grid g2' }, field('Type', tySel), field('Gender', geSel)),
      field('Used as (sense)', senseInput),
      field('Note', noteInput),
      h('label', { class: 'check' }, keepCb, 'Keep original spelling'),
      h('div', {}, submitBtn)));
    termInput.focus();
  }

  function openExportModal() {
    const fmtSel = select([['csv', 'CSV (.csv)'], ['tsv', 'TSV (.tsv)'], ['tbx', 'TBX (.tbx)']], 'csv');
    const close = modal('Export shared glossary', h('div', { class: 'stack' },
      field('Format', fmtSel),
      h('div', { class: 'row' }, h('button', {
        type: 'button',
        class: 'primary',
        onclick: async (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          try {
            const qs = new URLSearchParams({
              source_lang: filter.source_lang,
              target_code: filter.target_code,
              format: fmtSel.value,
            });
            const name = await apiDownload(
              `/workspace/glossary/export?${qs}`,
              `workspace-glossary-${filter.source_lang || 'all'}-${filter.target_code || 'all'}.${fmtSel.value}`,
            );
            close();
            toast(`Downloaded ${name}.`, 'ok');
          } catch (err) {
            fail(err);
            btn.disabled = false;
          }
        },
      }, 'Download'))), [], { narrow: true });
  }

  const syncBtn = h('button', {
    type: 'button',
    class: 'primary',
    onclick: async () => {
      syncBtn.disabled = true;
      try {
        const res = await api('/workspace/glossary/sync', { method: 'POST', body: {} });
        updateSidebarCount(res.total_all);
        toast(`Synced ${fmt(res.entries)} approved term(s) from ${fmt(res.projects)} project(s).`, 'ok');
        await load();
      } catch (e) {
        fail(e);
      } finally {
        syncBtn.disabled = false;
      }
    },
  }, 'Sync workspace');

  qInput.addEventListener('input', () => {
    filter.q = qInput.value;
    updateClearButton();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      searchTimer = null;
      filter.offset = 0;
      load().catch(fail);
    }, 250);
  });
  qInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      clearTimeout(searchTimer);
      searchTimer = null;
      filter.q = qInput.value;
      filter.offset = 0;
      load().catch(fail);
    }
  });
  typeSel.addEventListener('change', () => { filter.type = typeSel.value; filter.offset = 0; updateClearButton(); load().catch(fail); });
  originSel.addEventListener('change', () => { filter.origin = originSel.value; filter.offset = 0; updateClearButton(); load().catch(fail); });
  sortSel.addEventListener('change', () => { filter.sort = sortSel.value; filter.offset = 0; updateClearButton(); load().catch(fail); });

  main.append(
    head(
      'Shared Glossary',
      'Approved terminology shared across opted-in projects in the same language pair. Project-local overrides always take precedence.',
      h('button', { type: 'button', onclick: openAddSharedModal }, 'Add term'),
      h('button', { type: 'button', onclick: openExportModal }, 'Export'),
      syncBtn,
    ),
    h('div', { class: 'card' },
      pairBar,
      h('div', { class: 'glossary-toolbar' },
        h('div', { class: 'glossary-filters' },
          qInput,
          clearFiltersBtn,
          typeSel,
          originSel,
          sortSel)),
      info,
      h('div', { style: { overflowX: 'auto', marginTop: '8px' } },
        h('table', {},
          h('thead', {}, h('tr', {},
            h('th', {}, 'Term'),
            h('th', {}, 'Translation'),
            h('th', {}, 'Type'),
            h('th', {}, 'Gender'),
            h('th', {}, 'Origin'),
            h('th', {}, 'Used as'),
            h('th', {}, 'Note'),
            h('th', { class: 'num' }, 'Actions'))),
          tbody)),
      pager),
  );

  await load();
}
