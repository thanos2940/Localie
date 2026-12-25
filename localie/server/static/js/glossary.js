import {
  api, apiDownload, apiUpload, confirmDialog, fail, field, fill, fmt, h, head, main, modal, pill, registerDirtyGuard, rich, runJob, select, sleep, state, tableWrap, toast,
} from './core.js';

const DEFAULT_GLOSSARY_TYPES = [
  'character', 'location', 'organization', 'deity', 'creature', 'item', 'spell', 'mechanic', 'title', 'other',
];
const DEFAULT_GLOSSARY_GENDERS = ['masculine', 'feminine', 'neuter', 'plural'];

export function openAddTermModal({ term: initialTerm = '', types, genders, onAdded } = {}) {
  const typeList = types?.length ? types : DEFAULT_GLOSSARY_TYPES;
  const genderList = genders?.length ? genders : DEFAULT_GLOSSARY_GENDERS;
  const term = h('input', { value: initialTerm, placeholder: 'Source term…' });
  const tr = h('input', { placeholder: `Translation in ${state.info?.target_lang || 'target language'}…` });
  const ty = select([['', '—'], ...typeList.map((x) => [x, x])], '');
  const ge = select([['', '—'], ...genderList.map((x) => [x, x])], '');
  const note = h('input');
  const sense = h('input', { placeholder: 'only if the word also means something else, e.g. “the menu command”' });
  const keep = h('input', { type: 'checkbox' });
  let close = () => {};

  const submitBtn = h('button', {
    type: 'button',
    class: 'primary',
    onclick: async () => {
      if (!term.value.trim()) {
        toast('Enter a source term.', 'warn');
        term.focus();
        return;
      }
      submitBtn.disabled = true;
      try {
        const r = await api(`/p/${state.slug}/glossary`, {
          method: 'POST',
          body: {
            term: term.value,
            translation: tr.value,
            type: ty.value,
            gender: ge.value,
            note: note.value,
            sense: sense.value,
            keep_original: keep.checked,
          },
        });
        close();
        toast('Term added.', 'ok');
        await onAdded?.(r);
      } catch (e) {
        fail(e);
        submitBtn.disabled = false;
      }
    },
  }, 'Add (approved)');

  [term, tr, sense, note].forEach((el) => el.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      submitBtn.click();
    }
  }));

  close = modal('Add a glossary term', h('div', { class: 'stack' },
    h('div', { class: 'grid g2' }, field('Term (source language)', term), field(`Translation (${state.info?.target_lang || 'target'})`, tr)),
    h('div', { class: 'grid g2' }, field('Type', ty), field('Gender', ge)),
    field('Used as', sense),
    field('Note', note),
    h('label', { class: 'check' }, keep, 'Keep the original spelling (no translation)'),
    h('div', {}, submitBtn)));
  (initialTerm ? tr : term).focus();
  return close;
}

export async function glossaryPage(params = {}) {
  const g = { status: params.status ?? 'proposed', q: '', type: '', origin: '', sort: 'freq', wsSort: 'term', limit: 100 };
  const tabs = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Glossary status' });
  const tabPanelId = 'glossary-tabpanel';
  let tabPanelEl = null;
  let pendingTabFocus = false;
  const q = h('input', { placeholder: 'Search terms or translations…', 'aria-label': 'Search terms or translations' });
  const typeSel = h('select', { 'aria-label': 'Filter by type' });
  const originSel = h('select', { 'aria-label': 'Filter by origin project', style: { display: 'none' } });
  const sortSel = select([['freq', 'Most used first'], ['term', 'A → Z'], ['updated', 'Recently changed']], 'freq', { 'aria-label': 'Sort order' });
  const wsSortSel = select([['term', 'Alphabetical (A–Z)'], ['updated', 'Recently updated'], ['origin', 'Origin project']], 'term', { 'aria-label': 'Workspace sort order' });
  wsSortSel.style.display = 'none';
  const thead = h('thead');
  const tbody = h('tbody');
  const info = h('span', { class: 'muted small' });
  const pager = h('div', { class: 'pager' });
  const status = h('span', { class: 'progress-msgs' });
  const wsStrip = h('section', { class: 'card ws-glossary-strip', 'data-testid': 'workspace-glossary-strip' });
  const wsPausedNotice = h('div', { class: 'issue warning ws-paused-notice', style: { display: 'none' } });
  let meta = { types: [], genders: [] }, wsStats = null, selected = new Set(), rowsCache = [];
  let activePropJob = null;
  const pendingPatches = new Set();
  const dirtyInputs = new Set();
  const recentlySaved = new Map(); // row id -> expiry timestamp (ms)
  const overrideDrafts = new Map(); // term_key -> unsaved local override translation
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
      return overrideDrafts.size > 0 || dirtyInputs.size > 0;
    },
    isSaving: () => pendingPatches.size > 0,
    title: 'Discard unsaved glossary changes?',
    message: () => {
      pruneDirtyInputs();
      if (overrideDrafts.size > 0 || dirtyInputs.size > 0) {
        return 'You have unsaved glossary edits or override drafts. Leaving this page will discard them.';
      }
      return 'A glossary edit is still being saved. Leaving this page now could interrupt it.';
    },
    confirmLabel: 'Leave anyway',
    cancelLabel: 'Stay on page',
  });

  async function awaitPendingPatches() {
    while (pendingPatches.size > 0) {
      await Promise.allSettled([...pendingPatches]);
    }
  }

  async function reloadAfterPatches() {
    await awaitPendingPatches();
    if (document.body.contains(status)) {
      await load().catch(fail);
    }
  }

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
          tbody.addEventListener('focusout', () => {
            setTimeout(() => { reloadAfterPatches(); }, 0);
          }, { once: true });
        } else {
          await reloadAfterPatches();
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
  const selectedLabel = h('span', { class: 'small muted' }, 'Selected:');
  const bulkApproveBtn = h('button', { type: 'button', class: 'small', disabled: true, onclick: () => bulk('approved') }, 'Approve');
  const bulkRejectBtn = h('button', { type: 'button', class: 'small', disabled: true, onclick: () => bulk('rejected') }, 'Reject');
  const bulkCandidateBtn = h('button', { type: 'button', class: 'small', disabled: true, onclick: () => bulk('candidate') }, 'Back to candidates');
  const bulkDeleteBtn = h('button', {
    type: 'button',
    class: 'small danger',
    disabled: true,
    onclick: async () => {
      if (!selected.size) return;
      const n = selected.size;
      if (await confirmDialog({
        title: `Delete ${fmt(n)} selected term${n === 1 ? '' : 's'}?`,
        message: `Permanently delete the ${fmt(n)} selected glossary term${n === 1 ? '' : 's'}?`,
        confirmLabel: `Delete ${fmt(n)} term${n === 1 ? '' : 's'}`,
        danger: true,
      })) bulk('delete');
    },
  }, 'Delete');

  const bulkBar = h('div', { class: 'glossary-bulk' },
    selectedLabel,
    bulkApproveBtn,
    bulkRejectBtn,
    bulkCandidateBtn,
    bulkDeleteBtn);

  function hasActiveFilters() {
    if (q.value !== '' || typeSel.value !== '') return true;
    if (g.status === 'workspace') {
      return originSel.value !== '' || wsSortSel.value !== 'term';
    }
    return sortSel.value !== 'freq';
  }

  const clearFiltersBtn = h('button', {
    type: 'button',
    class: 'small ghost glossary-clear-btn',
    hidden: true,
    onclick: () => {
      clearTimeout(searchTimer);
      searchTimer = null;
      q.value = '';
      typeSel.value = '';
      originSel.value = '';
      g.origin = '';
      sortSel.value = 'freq';
      wsSortSel.value = 'term';
      updateClearButton();
      resetNav();
      load(true).catch(fail);
    },
  }, 'Clear');

  function updateClearButton() {
    clearFiltersBtn.hidden = !hasActiveFilters();
  }

  function updateBulkButtons() {
    const n = selected.size;
    const none = n === 0;
    selectedLabel.textContent = none ? 'Selected:' : `Selected (${fmt(n)}):`;
    bulkApproveBtn.disabled = none;
    bulkRejectBtn.disabled = none;
    bulkCandidateBtn.disabled = none;
    bulkDeleteBtn.disabled = none;
  }

  let total = null, nav = { cursor: '', direction: 'next', page: 1 };
  let wsOffset = 0;
  let nextCursor = null, prevCursor = null;

  const resetNav = () => { nav = { cursor: '', direction: 'next', page: 1 }; wsOffset = 0; total = null; };

  function renderWorkspaceStrip() {
    if (!wsStats) {
      fill(wsStrip, h('span', { class: 'small muted' }, 'Loading workspace glossary…'));
      return;
    }
    const srcLabel = wsStats.source_lang || state.info?.source_lang || 'English';
    const tgtLabel = wsStats.target_lang || state.info?.target_lang || wsStats.target_code || '';
    const nTerms = wsStats.total_terms || 0;
    const nProjs = wsStats.project_count || 0;
    const projWord = nProjs === 1 ? 'project' : 'projects';
    const termWord = nTerms === 1 ? 'approved term' : 'approved terms';
    const titleText = `Shared Workspace Glossary — ${srcLabel} → ${tgtLabel} (${fmt(nTerms)} ${termWord} across ${fmt(nProjs)} ${projWord})`;

    const shareCb = h('input', {
      type: 'checkbox',
      checked: Boolean(wsStats.share_glossary),
      onchange: async () => {
        shareCb.disabled = true;
        try {
          wsStats = await api(`/p/${state.slug}/glossary/workspace/settings`, {
            method: 'PUT',
            body: { share_glossary: shareCb.checked },
          });
          if (state.info?.settings) state.info.settings.share_glossary = wsStats.share_glossary;
          toast(
            wsStats.share_glossary
              ? 'Sharing approved terms with workspace glossary.'
              : 'Paused sharing approved terms with workspace glossary.',
            'ok',
          );
          renderWorkspaceStrip();
          if (g.status === 'workspace') await load(true);
        } catch (err) {
          shareCb.checked = !shareCb.checked;
          fail(err);
        } finally {
          shareCb.disabled = false;
        }
      },
    });

    const useCb = h('input', {
      type: 'checkbox',
      checked: Boolean(wsStats.use_workspace_glossary),
      onchange: async () => {
        useCb.disabled = true;
        try {
          wsStats = await api(`/p/${state.slug}/glossary/workspace/settings`, {
            method: 'PUT',
            body: { use_workspace_glossary: useCb.checked },
          });
          if (state.info?.settings) state.info.settings.use_workspace_glossary = wsStats.use_workspace_glossary;
          toast(
            wsStats.use_workspace_glossary
              ? 'Workspace glossary terms enabled in prompts and QA.'
              : 'Workspace glossary terms disabled for this project.',
            'ok',
          );
          renderWorkspaceStrip();
          if (g.status === 'workspace') await load(true);
        } catch (err) {
          useCb.checked = !useCb.checked;
          fail(err);
        } finally {
          useCb.disabled = false;
        }
      },
    });

    const manageQs = new URLSearchParams({
      source_lang: wsStats.source_code || '',
      target_code: wsStats.target_code || '',
    });

    fill(wsStrip,
      h('div', { class: 'ws-glossary-strip-main' },
        h('div', { class: 'ws-glossary-strip-title' }, titleText),
        h('div', { class: 'ws-glossary-strip-toggles' },
          h('label', { class: 'check' }, shareCb, 'Share approved terms with workspace'),
          h('label', { class: 'check' }, useCb, 'Use workspace terms in prompts & QA'))),
      h('a', {
        class: 'ws-glossary-manage-link',
        href: `#/glossary?${manageQs}`,
      }, 'Manage workspace glossary →'));
  }

  function renderTabs(counts = {}) {
    const tabDefs = [['candidate', 'Candidates'], ['proposed', 'Proposed'], ['approved', 'Approved'], ['rejected', 'Rejected'], ['workspace', 'Workspace'], ['', 'All']];
    const tabIdFor = (s) => `glossary-tab-${s || 'all'}`;
    const selectTab = (s, focusAfter = false) => {
      g.status = s;
      pendingTabFocus = focusAfter;
      resetNav();
      selected.clear();
      updateBulkButtons();
      load(true).catch(fail);
    };
    tabs.replaceChildren(...tabDefs.map(([s, l], idx) => {
      const isSelected = g.status === s;
      return h('button', {
        id: tabIdFor(s),
        type: 'button',
        role: 'tab',
        'aria-selected': isSelected ? 'true' : 'false',
        'aria-controls': tabPanelId,
        tabindex: isSelected ? '0' : '-1',
        class: isSelected ? 'active' : '',
        onclick: () => selectTab(s, false),
        onkeydown: (e) => {
          let nextIdx = null;
          if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabDefs.length;
          else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabDefs.length) % tabDefs.length;
          else if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = tabDefs.length - 1;
          if (nextIdx !== null) {
            e.preventDefault();
            selectTab(tabDefs[nextIdx][0], true);
          }
        },
      }, `${l}${s ? ` (${fmt(counts[s] || 0)})` : ''}`);
    }));
    if (tabPanelEl) tabPanelEl.setAttribute('aria-labelledby', tabIdFor(g.status));
    if (pendingTabFocus) {
      pendingTabFocus = false;
      tabs.querySelector('[aria-selected="true"]')?.focus();
    }
  }

  function renderLocalHead() {
    fill(thead, h('tr', {},
      h('th', {}, h('input', {
        type: 'checkbox',
        checked: rowsCache.length > 0 && rowsCache.every((r) => selected.has(r.id)),
        onchange: (e) => {
          rowsCache.forEach((r) => (e.target.checked ? selected.add(r.id) : selected.delete(r.id)));
          updateBulkButtons();
          load(false);
        },
      })),
      h('th', {}, 'Term'),
      h('th', {}, 'Translation'),
      h('th', {}, 'Type'),
      h('th', {}, 'Gender'),
      h('th', { class: 'num' }, 'Used'),
      h('th', {}, 'Status'),
      h('th', { title: 'Only for words that also mean something else: the sense in which this is the game term' }, 'Used as'),
      h('th', {}, 'Note'),
      h('th', {}, '')));
  }

  function renderWorkspaceHead() {
    fill(thead, h('tr', {},
      h('th', {}, 'Term'),
      h('th', {}, 'Translation'),
      h('th', {}, 'Type'),
      h('th', {}, 'Gender'),
      h('th', {}, 'Origin'),
      h('th', {}, 'Status'),
      h('th', { class: 'num' }, 'Actions')));
  }

  async function saveLocalOverride(w, translationVal, statusVal = 'approved') {
    const res = await api(`/p/${state.slug}/glossary/workspace/override`, {
      method: 'POST',
      body: {
        term: w.term,
        translation: translationVal,
        type: w.type || '',
        gender: w.gender || '',
        note: w.note || '',
        sense: w.sense || '',
        case_sensitive: Boolean(w.case_sensitive),
        keep_original: statusVal === 'approved' ? Boolean(w.keep_original && !translationVal.trim()) : false,
        status: statusVal,
      },
    });
    overrideDrafts.delete(w.term_key);
    if (res?.propagation_job) watchPropagation(res.propagation_job);
    toast(
      statusVal === 'rejected'
        ? `“${w.term}” rejected locally for this project.`
        : `Saved local override for “${w.term}”.`,
      'ok',
    );
    await load(true);
  }

  async function resetLocalOverride(w) {
    if (!w.local_row?.id) {
      overrideDrafts.delete(w.term_key);
      await load(false);
      return;
    }
    const res = await api(`/p/${state.slug}/glossary/workspace/override/${w.local_row.id}`, { method: 'DELETE' });
    overrideDrafts.delete(w.term_key);
    if (res?.propagation_job) watchPropagation(res.propagation_job);
    toast(`Restored workspace term for “${w.term}”.`, 'ok');
    await load(true);
  }

  function workspaceRow(w) {
    const local = w.local_row;
    const isOverridden = w.override_state === 'overridden';
    const isRejected = w.override_state === 'rejected';
    const isDraft = !isOverridden && !isRejected && overrideDrafts.has(w.term_key);
    const isEditing = isOverridden || isDraft;

    const currentTranslation = local
      ? (local.keep_original ? local.term : (local.translation || ''))
      : (w.keep_original ? w.term : (w.translation || ''));

    const draftValue = overrideDrafts.has(w.term_key) ? overrideDrafts.get(w.term_key) : currentTranslation;

    let trEl = null;
    let trCell;
    let actionCell;

    if (isEditing && !isRejected) {
      const trInput = h('input', {
        class: 'ws-inline-input',
        value: draftValue,
        'aria-label': `${w.term} translation`,
        placeholder: 'Local translation…',
        oninput: () => {
          if (isDraft) {
            overrideDrafts.set(w.term_key, trInput.value);
          } else if (trInput.value !== currentTranslation) {
            overrideDrafts.set(w.term_key, trInput.value);
          } else {
            overrideDrafts.delete(w.term_key);
          }
        },
      });
      const saveBtn = h('button', {
        type: 'button',
        class: 'small primary',
        onclick: async () => {
          saveBtn.disabled = true;
          try {
            await saveLocalOverride(w, trInput.value, 'approved');
          } catch (err) {
            fail(err);
            saveBtn.disabled = false;
          }
        },
      }, 'Save');
      const secondaryBtn = isDraft
        ? h('button', {
            type: 'button',
            class: 'small ghost',
            onclick: () => {
              overrideDrafts.delete(w.term_key);
              if (trEl) trEl.replaceWith(workspaceRow(w));
            },
          }, 'Cancel')
        : h('button', {
            type: 'button',
            class: 'small ghost',
            onclick: async () => {
              secondaryBtn.disabled = true;
              try {
                await resetLocalOverride(w);
              } catch (err) {
                fail(err);
                secondaryBtn.disabled = false;
              }
            },
          }, 'Reset');
      trInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          saveBtn.click();
        } else if (e.key === 'Escape' && isDraft) {
          e.preventDefault();
          secondaryBtn.click();
        }
      });
      trCell = h('td', {}, trInput);
      actionCell = h('td', { class: 'ws-actions-cell' }, h('div', { class: 'row' }, secondaryBtn, saveBtn));
    } else if (isRejected) {
      trCell = h('td', { class: 'muted' }, w.keep_original ? w.term : (w.translation || '—'));
      actionCell = h('td', { class: 'ws-actions-cell' },
        h('div', { class: 'row' },
          h('button', {
            type: 'button',
            class: 'small',
            onclick: () => resetLocalOverride(w).catch(fail),
          }, 'Reset')));
    } else if (w.override_state === 'own') {
      trCell = h('td', {}, w.keep_original ? w.term : (w.translation || '—'));
      actionCell = h('td', { class: 'ws-actions-cell small muted' }, 'Edit under Approved');
    } else {
      trCell = h('td', {}, w.keep_original ? w.term : (w.translation || '—'));
      actionCell = h('td', { class: 'ws-actions-cell' },
        h('div', { class: 'row' },
          h('button', {
            type: 'button',
            class: 'small ghost',
            onclick: () => {
              overrideDrafts.set(w.term_key, currentTranslation);
              const nextRow = workspaceRow(w);
              if (trEl) trEl.replaceWith(nextRow);
              nextRow.querySelector('input')?.focus();
            },
          }, 'Override locally'),
          h('button', {
            type: 'button',
            class: 'small ghost',
            title: 'Ignore this shared workspace term in this project only',
            onclick: () => saveLocalOverride(w, '', 'rejected').catch(fail),
          }, 'Reject locally')));
    }

    const statusBadge = isRejected
      ? h('span', { class: 'pill rejected' }, 'Rejected locally')
      : isOverridden
        ? h('span', { class: 'pill overridden' }, 'Overridden locally')
        : isDraft
          ? h('span', { class: 'pill editing-override' }, 'Editing override')
          : h('span', { class: 'pill inherited' }, w.override_state === 'own' ? 'This project' : 'Inherited');

    trEl = h('tr', { class: isOverridden ? 'row-overridden' : '' },
      h('td', {},
        h('b', {}, w.term),
        w.note ? h('div', { class: 'small muted cell-text' }, w.note) : null),
      trCell,
      h('td', { class: 'small muted' }, w.type || '—'),
      h('td', { class: 'small muted' }, w.gender || '—'),
      h('td', { class: 'small muted' }, w.origin_project_name || w.origin_project || 'Workspace'),
      h('td', {}, statusBadge),
      actionCell);
    return trEl;
  }

  async function loadWorkspace(seq) {
    originSel.style.display = '';
    sortSel.style.display = 'none';
    wsSortSel.style.display = '';
    bulkBar.style.display = 'none';
    updateClearButton();

    const qs = new URLSearchParams({
      q: q.value,
      type: typeSel.value,
      origin: originSel.value || g.origin,
      sort: wsSortSel.value,
      offset: String(wsOffset),
      limit: String(g.limit),
    });
    const r = await api(`/p/${state.slug}/glossary/workspace?${qs}`);
    if (seq !== loadSeq) return;
    meta = r;
    wsStats = r.workspace;
    rowsCache = r.rows;
    renderWorkspaceStrip();

    if (!typeSel.options.length) {
      typeSel.replaceChildren(...[['', 'Any type'], ...r.types.map((t) => [t, t])].map(([v, l]) => h('option', { value: v }, l)));
    }
    const prevOrigin = originSel.value || g.origin;
    fill(originSel, ...[['', 'All origin projects'], ...(r.origins || []).map((o) => [o.slug, `${o.name} (${fmt(o.count)})`])].map(([v, l]) => h('option', { value: v }, l)));
    originSel.value = (r.origins || []).some((o) => o.slug === prevOrigin) ? prevOrigin : '';
    g.origin = originSel.value;
    updateClearButton();

    renderTabs(r.counts);
    renderWorkspaceHead();

    if (wsStats && !wsStats.use_workspace_glossary) {
      wsPausedNotice.style.display = '';
      fill(wsPausedNotice,
        h('span', { class: 'issue-main' }, 'Workspace glossary inheritance is paused for this project. Enable “Use workspace terms in prompts & QA” above to apply these terms.'));
    } else {
      wsPausedNotice.style.display = 'none';
    }

    info.textContent = `${fmt(r.total)} workspace term${r.total === 1 ? '' : 's'}`;
    if (r.rows.length) {
      tbody.replaceChildren(...r.rows.map(workspaceRow));
    } else {
      tbody.replaceChildren(h('tr', {}, h('td', { colspan: '7', class: 'empty' },
        (wsStats?.total_terms || 0) === 0
          ? 'No shared workspace terms for this language pair yet. Approve terms in an opted-in project or click “Sync workspace”.'
          : 'No workspace terms match the current filters.')));
    }
    pruneDirtyInputs();

    const page = Math.floor(wsOffset / g.limit) + 1;
    const pages = Math.max(1, Math.ceil((r.total || 0) / g.limit));
    pager.replaceChildren(
      h('span', { class: 'muted small' }, `Page ${page} of ${fmt(pages)}`),
      h('button', {
        type: 'button',
        disabled: wsOffset <= 0,
        onclick: () => {
          wsOffset = Math.max(0, wsOffset - g.limit);
          load(false).catch(fail);
        },
      }, '‹ Prev'),
      h('button', {
        type: 'button',
        disabled: wsOffset + g.limit >= (r.total || 0),
        onclick: () => {
          wsOffset += g.limit;
          load(false).catch(fail);
        },
      }, 'Next ›'));
  }

  async function load(fetchTotal = true) {
    const seq = ++loadSeq;
    if (g.status === 'workspace') {
      return loadWorkspace(seq);
    }
    originSel.style.display = 'none';
    sortSel.style.display = '';
    wsSortSel.style.display = 'none';
    bulkBar.style.display = '';
    wsPausedNotice.style.display = 'none';
    updateClearButton();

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
    if (seq !== loadSeq) return;
    if (!r.rows.length && nav.cursor) {
      resetNav();
      return load(true);
    }
    meta = r;
    if (r.workspace) {
      wsStats = r.workspace;
      renderWorkspaceStrip();
    }
    rowsCache = r.rows;
    if (r.propagation_job) watchPropagation(r.propagation_job);
    if (r.total !== null && r.total !== undefined) total = r.total;
    nextCursor = r.next_cursor || null;
    prevCursor = r.prev_cursor || null;
    if (!prevCursor) nav.page = 1;
    if (!typeSel.options.length) {
      typeSel.replaceChildren(...[['', 'Any type'], ...r.types.map((t) => [t, t])].map(([v, l]) => h('option', { value: v }, l)));
    }
    renderTabs(r.counts);
    renderLocalHead();
    info.textContent = `${fmt(total ?? r.rows.length)} terms`;
    tbody.replaceChildren(...r.rows.map(row));
    pruneDirtyInputs();
    updateBulkButtons();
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

  function patch(id, body) {
    const req = (async () => {
      const res = await api(`/p/${state.slug}/glossary/${id}`, { method: 'PUT', body });
      if (res?.propagation_job) watchPropagation(res.propagation_job);
      return res;
    })();
    pendingPatches.add(req);
    req.catch(() => {}).finally(() => pendingPatches.delete(req));
    return req;
  }

  function row(t) {
    const committed = {
      translation: t.translation || '',
      keep_original: Boolean(t.keep_original),
      type: t.type || '',
      gender: t.gender || '',
      sense: t.sense || '',
      note: t.note || '',
    };

    const cb = h('input', {
      type: 'checkbox',
      checked: selected.has(t.id),
      onchange: (e) => {
        if (e.target.checked) selected.add(t.id);
        else selected.delete(t.id);
        updateBulkButtons();
      },
    });
    const flags = Array.isArray(t.flags) ? t.flags : [];
    const blockedFlag = flags.find((f) => f && f.code === 'blocked');
    const blockedBadge = blockedFlag
      ? h('div', { style: { marginTop: '4px' } },
          h('span', {
            class: 'pill warning',
            title: blockedFlag.msg || 'Refused by model safety filter',
          }, 'blocked'))
      : null;

    const saveCue = h('span', {
      class: 'glossary-save-cue',
      role: 'status',
      'aria-live': 'polite',
      hidden: true,
    });
    let saveCueTimer = null;
    const showSavedFor = (ms) => {
      clearTimeout(saveCueTimer);
      saveCue.textContent = 'Saved ✓';
      saveCue.hidden = false;
      saveCueTimer = setTimeout(() => {
        saveCue.hidden = true;
        saveCue.textContent = '';
        saveCueTimer = null;
        if ((recentlySaved.get(t.id) || 0) <= Date.now()) recentlySaved.delete(t.id);
      }, ms);
    };
    const flashSaved = () => {
      recentlySaved.set(t.id, Date.now() + 2200);
      showSavedFor(2200);
    };
    const remainingSavedMs = (recentlySaved.get(t.id) || 0) - Date.now();
    if (remainingSavedMs > 50) {
      showSavedFor(remainingSavedMs);
    }

    const patchRow = async (body) => {
      const res = await patch(t.id, body);
      if (res && blockedBadge && !(Array.isArray(res.flags) && res.flags.some((f) => f && f.code === 'blocked'))) {
        blockedBadge.remove();
      }
      return res;
    };

    const syncDirty = (el, key) => {
      if (el.value !== committed[key]) dirtyInputs.add(el);
      else dirtyInputs.delete(el);
    };

    const tr = h('input', {
      value: committed.keep_original ? t.term : committed.translation,
      placeholder: '—',
      'aria-label': `Translation for ${t.term}`,
      class: committed.keep_original ? 'is-keep-original' : '',
      oninput: () => {
        if (!keepCb.checked) syncDirty(tr, 'translation');
      },
      onchange: async () => {
        if (keepCb.checked) return;
        const nextVal = tr.value;
        if (nextVal === committed.translation && !committed.keep_original) {
          dirtyInputs.delete(tr);
          return;
        }
        try {
          const res = await patchRow({ translation: nextVal, keep_original: false });
          committed.translation = res?.translation ?? nextVal;
          committed.keep_original = Boolean(res?.keep_original ?? false);
          t.translation = committed.translation;
          t.keep_original = committed.keep_original;
          dirtyInputs.delete(tr);
          applyKeepOriginal(committed.keep_original, committed.translation);
          flashSaved();
        } catch (err) {
          applyKeepOriginal(committed.keep_original, committed.translation);
          dirtyInputs.delete(tr);
          fail(err);
        }
      },
    });
    tr.readOnly = committed.keep_original;

    const keepCb = h('input', {
      type: 'checkbox',
      checked: committed.keep_original,
      onchange: async () => {
        const nextKeep = keepCb.checked;
        keepCb.disabled = true;
        applyKeepOriginal(nextKeep, committed.translation);
        dirtyInputs.delete(tr);
        try {
          const payload = nextKeep
            ? { keep_original: true }
            : { translation: committed.translation, keep_original: false };
          const res = await patchRow(payload);
          committed.keep_original = Boolean(res?.keep_original ?? nextKeep);
          committed.translation = res?.translation ?? committed.translation;
          t.keep_original = committed.keep_original;
          t.translation = committed.translation;
          applyKeepOriginal(committed.keep_original, committed.translation);
          flashSaved();
          if (!committed.keep_original) tr.focus();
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
      tr.readOnly = isKeep;
      tr.classList.toggle('is-keep-original', isKeep);
      tr.value = isKeep ? t.term : translationVal;
    }

    const commitField = async (el, key) => {
      const nextVal = el.value;
      if (nextVal === committed[key]) {
        dirtyInputs.delete(el);
        return;
      }
      try {
        const res = await patchRow({ [key]: nextVal });
        committed[key] = res?.[key] ?? nextVal;
        t[key] = committed[key];
        el.value = committed[key];
        dirtyInputs.delete(el);
        flashSaved();
      } catch (err) {
        el.value = committed[key];
        dirtyInputs.delete(el);
        fail(err);
      }
    };

    const ty = select([['', '—'], ...meta.types.map((x) => [x, x])], committed.type, {
      'aria-label': `Type for ${t.term}`,
      onchange: () => commitField(ty, 'type'),
    });
    const ge = select([['', '—'], ...meta.genders.map((x) => [x, x])], committed.gender, {
      'aria-label': `Gender for ${t.term}`,
      onchange: () => commitField(ge, 'gender'),
    });
    const note = h('input', {
      value: committed.note,
      'aria-label': `Note for ${t.term}`,
      oninput: () => syncDirty(note, 'note'),
      onchange: () => commitField(note, 'note'),
    });
    const sense = h('input', {
      value: committed.sense,
      placeholder: '—',
      'aria-label': `Used as for ${t.term}`,
      title: 'For words that also mean something else: the sense in which this is the game term (e.g. “the menu command”). Translators use the rendering only there.',
      oninput: () => syncDirty(sense, 'sense'),
      onchange: () => commitField(sense, 'sense'),
    });
    const setStatus = async (s) => {
      try {
        await patchRow({ status: s });
        load().catch(fail);
      } catch (err) {
        fail(err);
      }
    };
    const stale = t.stale_count || 0;
    return h('tr', {},
      h('td', {}, cb),
      h('td', { title: (t.examples || []).join('\n\n') }, h('b', {}, t.term), t.examples?.length ? h('div', { class: 'small muted cell-text' }, t.examples[0]) : null),
      h('td', { class: 'glossary-tr-cell', style: { minWidth: '180px' } },
        h('div', { class: 'glossary-tr-row' }, tr, h('span', { class: 'glossary-save-slot' }, saveCue)),
        h('label', { class: 'glossary-keep-toggle' }, keepCb, 'Keep original')),
      h('td', { class: 'glossary-type-cell glossary-type-col' }, ty),
      h('td', { class: 'glossary-gender-cell glossary-gender-col' }, ge),
      h('td', { class: 'num' }, fmt(t.freq)),
      h('td', {},
        pill(t.status),
        blockedBadge,
        stale > 0
          ? h('div', { style: { marginTop: '4px' } },
              h('span', {
                class: 'pill error',
                title: `${fmt(stale)} translated line(s) still do not use this rendering`,
              }, `${fmt(stale)} stale`))
          : null),
      h('td', { style: { minWidth: '140px' } }, sense),
      h('td', { style: { minWidth: '140px' } }, note),
      h('td', { class: 'glossary-actions-col' }, h('div', { class: 'row', style: { flexWrap: 'nowrap' } },
        t.status !== 'approved' ? h('button', { type: 'button', class: 'small', title: 'Approve', onclick: () => setStatus('approved') }, '✓') : null,
        t.status !== 'rejected' ? h('button', { type: 'button', class: 'small', title: 'Reject (not a term)', onclick: () => setStatus('rejected') }, '✕') : null,
        stale > 0
          ? h('button', {
              type: 'button',
              class: 'small',
              title: `Send ${fmt(stale)} translated line(s) missing this rendering back to the translation queue (human edits and reviewed lines are kept)`,
              onclick: (e) => requeueTerm(t, e.target),
            }, `Requeue ${fmt(stale)}`)
          : null,
        h('button', { type: 'button', class: 'small', title: 'Where is it used?', onclick: () => usage(t) }, 'Usage'))));
  }

  async function usage(t) {
    const r = await api(`/p/${state.slug}/glossary/${t.id}/usage`);
    const ok = r.counts.used;
    const missCount = r.counts.missing;
    const ctx = r.counts.context;
    let closeUsage = () => {};
    const requeue = missCount
      ? h('button', {
          class: 'small',
          title: 'Clears those translations and puts the strings back in the translation queue (the old text stays in their history). Your own edits and approved strings are not touched.',
          onclick: async (e) => {
            const btn = e.currentTarget;
            if (!(await confirmDialog({
              title: 'Translate strings again?',
              message: `Translate again the ${missCount} strings whose translation does not use “${t.translation}”?`,
              confirmLabel: `Translate ${missCount} again`,
              danger: true,
            }))) return;
            btn.disabled = true;
            try {
              const res = await api(`/p/${state.slug}/glossary/${t.id}/requeue`, { method: 'POST' });
              toast(`${fmt(res.count)} strings are back in the translation queue.`, 'ok');
              closeUsage();
              load().catch(fail);
            } catch (err) {
              fail(err);
              btn.disabled = false;
            }
          },
        }, `Translate those ${missCount} again`)
      : null;

    closeUsage = modal(`“${t.term}” → ${t.translation || '—'}`, h('div', {},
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
          onclick: () => closeUsage(),
        }, 'Edit'))))))));
  }

  async function bulk(action) {
    if (!selected.size) return toast('Select terms first.');
    const r = await api(`/p/${state.slug}/glossary/bulk`, { method: 'POST', body: { ids: [...selected], action } });
    if (r?.propagation_job) watchPropagation(r.propagation_job);
    selected.clear();
    updateBulkButtons();
    load().catch(fail);
  }

  async function bootstrap(btn) {
    if (btn) btn.disabled = true;
    try {
      const r = await api(`/p/${state.slug}/glossary/bootstrap`, { method: 'POST', body: {} });
      const res = await runJob(r.job, status);
      toast(`${fmt(res.added)} new candidates (${fmt(res.candidates)} found).`, 'ok');
      g.status = 'candidate';
      resetNav();
      load(true);
    } catch (err) { fail(err); } finally {
      if (btn) btn.disabled = false;
      status.textContent = '';
    }
  }

  function addTerm() {
    openAddTermModal({
      types: meta.types,
      genders: meta.genders,
      onAdded: (r) => {
        if (r?.propagation_job) watchPropagation(r.propagation_job);
        load();
      },
    });
  }

  function exportGlossaryModal() {
    const fmtSel = select([['csv', 'CSV (.csv)'], ['tsv', 'TSV (.tsv)'], ['tbx', 'TBX (.tbx)']], 'csv');
    const stSel = select([
      ['', 'All terms'],
      ['approved', 'Approved only'],
      ['proposed', 'Proposed only'],
      ['candidate', 'Candidates only'],
      ['rejected', 'Rejected only'],
      ['workspace', 'Workspace terms (current language pair)'],
    ], g.status || '');
    const close = modal('Export glossary', h('div', { class: 'stack' },
      h('div', { class: 'grid g2' }, field('Format', fmtSel), field('Terms to include', stSel)),
      h('div', { class: 'row' }, h('button', {
        type: 'button',
        class: 'primary',
        onclick: async (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          try {
            let name;
            if (stSel.value === 'workspace') {
              const sourceLang = wsStats?.source_code || state.info?.source_code || 'en';
              const targetCode = wsStats?.target_code || state.info?.target_code || '';
              const qs = new URLSearchParams({
                source_lang: sourceLang,
                target_code: targetCode,
                format: fmtSel.value,
              });
              name = await apiDownload(
                `/workspace/glossary/export?${qs}`,
                `workspace-glossary-${sourceLang || 'all'}-${targetCode || 'all'}.${fmtSel.value}`,
              );
            } else {
              const qs = new URLSearchParams({ format: fmtSel.value, status: stSel.value });
              name = await apiDownload(`/p/${state.slug}/glossary/export?${qs}`, `${state.slug}-glossary.${fmtSel.value}`);
            }
            close();
            toast(`Downloaded ${name}.`, 'ok');
          } catch (err) {
            fail(err);
            btn.disabled = false;
          }
        },
      }, 'Download'))), [], { narrow: true });
  }

  function openGlossaryPreviewModal(file, initialRes) {
    let curRes = initialRes;
    const statusSel = select([
      ['proposed', 'Proposed (review before approving)'],
      ['approved', 'Approved'],
    ], curRes.target_status || 'proposed');
    const conflictSel = select([
      ['preserve_approved', 'Preserve approved status (default)'],
      ['add_only', 'Add new terms only (skip existing)'],
      ['overwrite_all', 'Overwrite all (including approved status)'],
    ], curRes.conflict_mode || 'preserve_approved');

    const bodyWrap = h('div', { class: 'stack' });
    let close = () => {};
    const cancelBtn = h('button', { type: 'button', onclick: () => close() }, 'Cancel');
    const applyBtn = h('button', { type: 'button', class: 'primary' }, 'Apply');

    async function refreshPreview() {
      statusSel.disabled = true;
      conflictSel.disabled = true;
      applyBtn.disabled = true;
      try {
        const fd = new FormData();
        fd.append('file', file);
        fd.append('target_status', statusSel.value);
        fd.append('conflict_mode', conflictSel.value);
        fd.append('dry_run', 'true');
        curRes = await apiUpload(`/p/${state.slug}/glossary/import`, fd);
        renderPreview();
      } catch (err) {
        fail(err);
      } finally {
        statusSel.disabled = false;
        conflictSel.disabled = false;
        const changes = (curRes.created || 0) + (curRes.updated || 0);
        applyBtn.disabled = !changes;
      }
    }

    statusSel.addEventListener('change', refreshPreview);
    conflictSel.addEventListener('change', refreshPreview);

    function renderPreview() {
      const res = curRes;
      const changes = (res.created || 0) + (res.updated || 0);
      applyBtn.textContent = `Apply ${fmt(changes)} change${changes === 1 ? '' : 's'}`;
      applyBtn.disabled = !changes;

      const stats = h('div', { class: 'preview-stats' },
        h('span', { class: 'pill' }, `Format: ${(res.format || '').toUpperCase()}`),
        h('span', { class: 'pill' }, `Total: ${fmt(res.total)}`),
        h('span', { class: 'pill approved' }, `Will create: ${fmt(res.created)}`),
        h('span', { class: 'pill checked' }, `Will update: ${fmt(res.updated)}`),
        h('span', { class: 'pill' }, `Skipped: ${fmt(res.skipped)}`));

      const preview = res.preview || [];
      const downgrades = preview.filter((r) => r.old_status === 'approved' && r.new_status && r.new_status !== 'approved').length;
      const notices = [];
      if (res.preview_truncated) {
        notices.push(`Showing first ${fmt(preview.length)} of ${fmt(res.preview_total ?? preview.length)} previewable terms.`);
      }
      if (downgrades > 0) {
        notices.push(`Overwrite all will downgrade ${fmt(downgrades)} shown approved term(s) to ${res.target_status}.`);
      }

      const rows = preview.map((r) => {
        const statusChanged = r.old_status && r.new_status && r.old_status !== r.new_status;
        const downgraded = r.old_status === 'approved' && r.new_status && r.new_status !== 'approved';
        const trChanged = r.old_translation && r.new_translation && r.old_translation !== r.new_translation;
        return h('tr', {},
          h('td', { class: 'small' }, h('b', {}, r.term)),
          h('td', { class: 'small' },
            trChanged
              ? [
                  h('div', { class: `muted cell-text${r.action === 'skipped' ? '' : ' preview-old'}` }, r.old_translation),
                  h('div', { class: 'cell-text preview-new' }, r.new_translation),
                ]
              : h('div', { class: 'cell-text' }, r.new_translation || r.old_translation || '—')),
          h('td', {},
            statusChanged
              ? h('div', { class: 'row', style: { gap: '4px' } },
                  pill(r.old_status),
                  h('span', { class: 'small muted' }, '→'),
                  pill(r.new_status))
              : pill(r.new_status || r.old_status || 'proposed')),
          h('td', {},
            h('span', { class: `pill ${r.action === 'create' ? 'approved' : r.action === 'update' ? (downgraded ? 'proposed' : 'checked') : ''}` }, r.action),
            r.reason ? h('div', { class: `small ${downgraded ? 'preview-err' : 'muted'}`, style: { marginTop: '2px' } }, r.reason) : null));
      });

      const table = rows.length
        ? h('table', { class: 'fixed' },
            h('colgroup', {},
              h('col', { style: { width: '24%' } }), h('col', { style: { width: '32%' } }),
              h('col', { style: { width: '22%' } }), h('col', { style: { width: '22%' } })),
            h('thead', {}, h('tr', {}, h('th', {}, 'Term'), h('th', {}, 'Translation'), h('th', {}, 'Status'), h('th', {}, 'Action'))),
            h('tbody', {}, rows))
        : h('div', { class: 'empty' }, 'No glossary terms to preview.');

      fill(bodyWrap,
        h('div', { class: 'grid g2' },
          field('Conflict policy', conflictSel),
          field('Imported term status', statusSel)),
        stats,
        notices.length ? h('div', { class: 'issue warning preview-banner' }, notices.join(' ')) : null,
        h('div', { style: { overflowX: 'auto' } }, table));
    }

    applyBtn.onclick = async () => {
      applyBtn.disabled = true;
      try {
        const fd = new FormData();
        fd.append('file', file);
        fd.append('target_status', statusSel.value);
        fd.append('conflict_mode', conflictSel.value);
        fd.append('dry_run', 'false');
        const applied = await apiUpload(`/p/${state.slug}/glossary/import`, fd);
        close();
        toast(
          `Glossary imported (${applied.format.toUpperCase()}): ${fmt(applied.created)} created, ${fmt(applied.updated)} updated, ${fmt(applied.skipped)} skipped.`,
          'ok',
        );
        if (applied?.propagation_job) watchPropagation(applied.propagation_job);
        g.status = statusSel.value;
        resetNav();
        load(true);
      } catch (err) {
        fail(err);
        applyBtn.disabled = false;
      }
    };

    renderPreview();
    close = modal(`Glossary import preview — ${file.name}`, bodyWrap, [], {
      footer: [
        h('span', { class: 'small muted' }, 'Dry-run preview. No changes have been saved yet.'),
        h('div', { class: 'row' }, cancelBtn, applyBtn),
      ],
    });
  }

  function importGlossaryModal() {
    const fileInput = h('input', { type: 'file', accept: '.csv,.tsv,.tbx,.xml' });
    const statusSel = select([
      ['proposed', 'Proposed (review before approving)'],
      ['approved', 'Approved'],
    ], 'proposed');
    const conflictSel = select([
      ['preserve_approved', 'Preserve approved status (default)'],
      ['add_only', 'Add new terms only (skip existing)'],
      ['overwrite_all', 'Overwrite all (including approved status)'],
    ], 'preserve_approved');

    let close = () => {};
    const cancelBtn = h('button', { type: 'button', onclick: () => close() }, 'Cancel');
    const previewBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: async () => {
        const file = fileInput.files?.[0];
        if (!file) return toast('Choose a CSV, TSV, or TBX file first.');
        previewBtn.disabled = true;
        try {
          const fd = new FormData();
          fd.append('file', file);
          fd.append('target_status', statusSel.value);
          fd.append('conflict_mode', conflictSel.value);
          fd.append('dry_run', 'true');
          const res = await apiUpload(`/p/${state.slug}/glossary/import`, fd);
          close();
          openGlossaryPreviewModal(file, res);
        } catch (err) {
          fail(err);
          previewBtn.disabled = false;
        }
      },
    }, 'Preview import');

    close = modal('Import glossary', h('div', { class: 'stack' },
      field('Glossary file (CSV, TSV, or TBX)', fileInput, 'Existing source terms are matched case-insensitively without creating duplicates.'),
      field('Conflict policy', conflictSel, 'By default, already approved terms keep their approved status.'),
      field('Imported term status', statusSel)),
    [], {
      narrow: true,
      footer: [
        h('span', { class: 'small muted' }, 'Runs a dry-run preview first.'),
        h('div', { class: 'row' }, cancelBtn, previewBtn),
      ],
    });
  }

  q.addEventListener('input', () => {
    updateClearButton();
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      searchTimer = null;
      resetNav();
      load(true).catch(fail);
    }, 250);
  });
  q.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      clearTimeout(searchTimer);
      searchTimer = null;
      resetNav();
      load(true).catch(fail);
    }
  });
  [typeSel, originSel, sortSel, wsSortSel].forEach((el) => el.addEventListener('change', () => {
    updateClearButton();
    resetNav();
    load(true).catch(fail);
  }));

  const syncWorkspaceBtn = h('button', {
    type: 'button',
    onclick: async () => {
      syncWorkspaceBtn.disabled = true;
      try {
        const res = await api(`/p/${state.slug}/glossary/workspace/sync`, { method: 'POST', body: { all_projects: true } });
        wsStats = res;
        renderWorkspaceStrip();
        if (state.meta) {
          const wg = await api('/workspace/glossary?limit=1').catch(() => null);
          if (wg && typeof wg.total_all === 'number') {
            state.meta.workspace_glossary_count = wg.total_all;
            state.onSidebarRefresh?.();
          }
        }
        toast(`Synced ${fmt(res.synced)} approved term(s) across workspace projects.`, 'ok');
        await load(true);
      } catch (err) {
        fail(err);
      } finally {
        syncWorkspaceBtn.disabled = false;
      }
    },
  }, 'Sync workspace');

  const moreMenuId = 'glossary-more-menu';
  let menuOpen = false;
  let moreMenuWrap = null;

  const closeMoreMenu = (restoreFocus = false) => {
    if (!menuOpen) return;
    menuOpen = false;
    moreMenu.hidden = true;
    moreTriggerBtn.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', onDocumentPointerDown);
    if (restoreFocus && moreTriggerBtn.isConnected) moreTriggerBtn.focus();
  };

  const onDocumentPointerDown = (e) => {
    if (!moreMenuWrap || !moreMenuWrap.isConnected) {
      document.removeEventListener('pointerdown', onDocumentPointerDown);
      menuOpen = false;
      return;
    }
    if (!moreMenuWrap.contains(e.target)) closeMoreMenu(false);
  };

  const getEnabledMenuItems = () => [...moreMenu.querySelectorAll('[role="menuitem"]:not([disabled])')];

  const openMoreMenu = (focusTarget = null) => {
    menuOpen = true;
    moreMenu.hidden = false;
    moreTriggerBtn.setAttribute('aria-expanded', 'true');
    document.addEventListener('pointerdown', onDocumentPointerDown);
    const items = getEnabledMenuItems();
    if (focusTarget === 'first' && items[0]) items[0].focus();
    else if (focusTarget === 'last' && items.length) items[items.length - 1].focus();
  };

  const makeChevronSvg = () => {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('class', 'glossary-menu-chevron');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('stroke-linecap', 'round');
    path.setAttribute('stroke-linejoin', 'round');
    path.setAttribute('d', 'M19 9l-7 7-7-7');
    svg.append(path);
    return svg;
  };

  const moreTriggerBtn = h('button', {
    type: 'button',
    class: 'glossary-menu-trigger',
    'aria-haspopup': 'menu',
    'aria-expanded': 'false',
    'aria-controls': moreMenuId,
    onclick: () => {
      if (menuOpen) closeMoreMenu(false);
      else openMoreMenu('first');
    },
    onkeydown: (e) => {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        openMoreMenu('first');
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        openMoreMenu('last');
      } else if (e.key === 'Escape' && menuOpen) {
        e.preventDefault();
        closeMoreMenu(true);
      }
    },
  }, 'More actions', makeChevronSvg());

  const makeMenuItem = (label, handler) => {
    const item = h('button', {
      type: 'button',
      role: 'menuitem',
      class: 'glossary-menu-item',
      onclick: () => {
        closeMoreMenu(false);
        handler(item);
      },
    }, label);
    return item;
  };

  const moreMenu = h('div', {
    id: moreMenuId,
    role: 'menu',
    class: 'glossary-menu',
    hidden: true,
    onkeydown: (e) => {
      const items = getEnabledMenuItems();
      const idx = items.indexOf(document.activeElement);
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        if (items.length) items[(idx + 1) % items.length].focus();
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        if (items.length) items[(idx - 1 + items.length) % items.length].focus();
      } else if (e.key === 'Home') {
        e.preventDefault();
        items[0]?.focus();
      } else if (e.key === 'End') {
        e.preventDefault();
        items[items.length - 1]?.focus();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closeMoreMenu(true);
      } else if (e.key === 'Tab') {
        closeMoreMenu(false);
      }
    },
  },
  makeMenuItem('Find candidates', (item) => { bootstrap(item); }),
  makeMenuItem('Import…', () => { importGlossaryModal(); }),
  makeMenuItem('Export', () => { exportGlossaryModal(); }),
  makeMenuItem('Approve all proposed', async () => {
    if (!(await confirmDialog({
      title: 'Approve all proposed terms?',
      message: 'Approve every proposed glossary term so it is used in future agent batches?',
      confirmLabel: 'Approve all',
    }))) return;
    try {
      const r = await api(`/p/${state.slug}/glossary/bulk`, { method: 'POST', body: { action: 'approve_all_proposed' } });
      if (r?.propagation_job) watchPropagation(r.propagation_job);
      toast(`${r.count} approved.`, 'ok');
      load();
    } catch (err) {
      fail(err);
    }
  }));

  moreMenuWrap = h('div', { class: 'glossary-menu-wrap' }, moreTriggerBtn, moreMenu);

  main.append(
    head('Glossary', 'Every agent batch is told how to render the terms it contains. Approve what is right; edit what is not.',
      h('button', { type: 'button', class: 'primary', onclick: addTerm }, 'Add term'),
      syncWorkspaceBtn,
      moreMenuWrap),
    wsStrip,
    status,
    h('div', { class: 'card' },
      tabs,
      (tabPanelEl = h('div', { id: tabPanelId, role: 'tabpanel', 'aria-labelledby': `glossary-tab-${g.status || 'all'}` },
        wsPausedNotice,
        h('div', { class: 'glossary-toolbar' },
          h('div', { class: 'glossary-filters' }, q, clearFiltersBtn, typeSel, originSel, sortSel, wsSortSel),
          bulkBar),
        info,
        tableWrap(h('table', { class: 'glossary-table' }, thead, tbody), { label: 'Glossary terms' }),
        pager))));
  await load();
}
