import {
  api, confirmDialog, confirmDiscardChanges, fail, field, fill, fmt, h, head, main, modal, pill, registerDirtyGuard, renderDiff, rich, select, state, toast, tokenRegex,
} from './core.js';
import { openAddTermModal } from './glossary.js';

function svgIcon(pathD, size = 14) {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('width', String(size));
  svg.setAttribute('height', String(size));
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('aria-hidden', 'true');
  const p = document.createElementNS(ns, 'path');
  p.setAttribute('stroke-linecap', 'round');
  p.setAttribute('stroke-linejoin', 'round');
  p.setAttribute('d', pathD);
  svg.append(p);
  return svg;
}

function formatHistoryTime(iso) {
  if (!iso) return { label: '', title: '' };
  const raw = String(iso).trim();
  const normalized = /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(raw)
    ? raw.replace(' ', 'T') + 'Z'
    : raw;
  const d = new Date(normalized);
  if (Number.isNaN(d.getTime())) return { label: raw, title: raw };
  const title = d.toLocaleString();
  const diffSec = Math.round((Date.now() - d.getTime()) / 1000);
  let label;
  if (diffSec < 45) label = 'Just now';
  else if (diffSec < 3600) label = `${Math.max(1, Math.round(diffSec / 60))}m ago`;
  else if (diffSec < 86400) label = `${Math.max(1, Math.round(diffSec / 3600))}h ago`;
  else if (diffSec < 7 * 86400) label = `${Math.max(1, Math.round(diffSec / 86400))}d ago`;
  else {
    const sameYear = d.getFullYear() === new Date().getFullYear();
    label = d.toLocaleDateString(undefined, sameYear
      ? { month: 'short', day: 'numeric' }
      : { month: 'short', day: 'numeric', year: 'numeric' });
  }
  return { label, title };
}

export async function strings(params = {}) {
  const i = state.info;
  const parsedOffset = Math.max(0, Number.parseInt(params.offset, 10) || 0);
  const f = {
    q: params.q || '',
    field: params.field || 'both',
    status: params.status || '',
    kind: params.kind || '',
    flagged: params.flagged === '1' || params.flagged === 'true',
    ignored: params.ignored === '1' || params.ignored === 'true',
    code: params.code || '',
    grp: params.grp || '',
    speaker: params.speaker || '',
    origin: params.origin || '',
    label: params.label || '',
    has_note: params.has_note === '1' || params.has_note === 'true',
    include_obsolete: params.include_obsolete === '1' || params.include_obsolete === 'true',
    sort: params.sort === 'default' ? '' : (params.sort || ''),
    offset: parsedOffset,
    limit: 50,
  };
  const FIELD_OPTS = [
    ['both', 'Source + translation'],
    ['source', 'Source'],
    ['target', 'Translation'],
    ['ref', 'Reference'],
    ['uid', 'Handle'],
    ['note', 'Note'],
  ];
  const STATUS_OPTS = [
    ['', 'Any status'],
    ['todo', 'To do'],
    ['done', 'Translated (any)'],
    ['translated', 'Translated by agent'],
    ['checked', 'Checked by review agent'],
    ['reviewed', 'Approved by you'],
    ['source_changed', 'Source changed'],
    ['claimed', 'In a task'],
    ['stuck', 'Needs a person (agents gave up)'],
    ['skip', 'Skipped'],
    ['obsolete', 'Obsolete'],
  ];
  const KIND_OPTS = [
    ['', 'Any kind'],
    ...i.kinds.map((k) => [k, i.kind_labels[k]]),
    ['dev', 'Developer notes'],
    ['empty', 'Symbols / numbers'],
  ];
  const SORT_OPTS = [
    ['', 'Sort: Default'],
    ['risk', 'Sort: Riskiest first'],
    ['updated_desc', 'Sort: Recently updated'],
    ['updated_asc', 'Sort: Oldest updated'],
    ['grp_ord', 'Sort: File / dialogue order'],
  ];
  const labelFor = (opts, val) => (opts.find(([v]) => v === val)?.[1] || val);

  const parsedPage = Math.max(1, Number.parseInt(params.page, 10) || (parsedOffset > 0 ? Math.floor(parsedOffset / f.limit) + 1 : 1));
  let rows = [], total = null, selected = params.id ? Number(params.id) : null, historyOpen = false, showDiff = false;
  let concordanceOpen = false;
  let concordanceQuery = '';
  let concordanceField = 'both';
  let concordanceTranslatedOnly = true;
  let concordanceRows = [];
  let concordanceHasMore = false;
  let concordanceSearched = false;
  let concordanceReqSeq = 0;
  let editorRenderSeq = 0;
  let editorRefreshSeq = 0;
  let activeEditor = null;
  let activeEditorActions = null;
  let cleanupSourceSelection = null;

  const foldConcordanceChar = (ch) => ch
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/ς/g, 'σ');

  function highlightConcordanceText(text, query) {
    const raw = String(text || '');
    const trimmed = (query || '').trim();
    if (!raw || !trimmed) return raw;
    const rawTerms = trimmed.split(/\s+/).filter(Boolean);
    const foldedTerms = [...new Set(rawTerms.map((t) => [...t].map(foldConcordanceChar).join('')).filter(Boolean))]
      .sort((a, b) => b.length - a.length);
    if (!foldedTerms.length) return raw;

    let folded = '';
    const mapStart = [];
    const mapEnd = [];
    for (let idx = 0; idx < raw.length; ) {
      const cp = raw.codePointAt(idx);
      const ch = String.fromCodePoint(cp);
      const nextIdx = idx + ch.length;
      const fch = foldConcordanceChar(ch);
      for (let k = 0; k < fch.length; k++) {
        folded += fch[k];
        mapStart.push(idx);
        mapEnd.push(nextIdx);
      }
      idx = nextIdx;
    }

    const ranges = [];
    for (const term of foldedTerms) {
      let pos = 0;
      while (pos <= folded.length - term.length) {
        const hit = folded.indexOf(term, pos);
        if (hit === -1) break;
        ranges.push([mapStart[hit], mapEnd[hit + term.length - 1]]);
        pos = hit + term.length;
      }
    }
    if (!ranges.length) return raw;
    ranges.sort((a, b) => a[0] - b[0] || b[1] - a[1]);
    const merged = [ranges[0]];
    for (let idx = 1; idx < ranges.length; idx++) {
      const prev = merged[merged.length - 1];
      if (ranges[idx][0] <= prev[1]) {
        prev[1] = Math.max(prev[1], ranges[idx][1]);
      } else {
        merged.push(ranges[idx]);
      }
    }

    const frag = document.createDocumentFragment();
    let cursor = 0;
    for (const [start, end] of merged) {
      if (start > cursor) frag.append(document.createTextNode(raw.slice(cursor, start)));
      frag.append(h('mark', { class: 'concordance-hit' }, raw.slice(start, end)));
      cursor = end;
    }
    if (cursor < raw.length) frag.append(document.createTextNode(raw.slice(cursor)));
    return frag;
  }
  let nav = { cursor: params.cursor || '', direction: params.direction === 'prev' ? 'prev' : 'next', page: parsedPage };
  let navBusy = false;
  let searchTimer = null;
  let loadSeq = 0;
  let editorDirtyCheck = () => false;
  let resetEditorDraft = () => {};

  registerDirtyGuard({
    isDirty: () => editorDirtyCheck(),
    title: 'Discard unsaved changes?',
    message: 'You have unsaved edits to this translation. Leaving this page will discard them.',
    confirmLabel: 'Discard changes',
    cancelLabel: 'Stay on string',
  });

  async function confirmDiscardEditor(actionDesc = 'Switching strings will discard them.') {
    if (!editorDirtyCheck()) return true;
    return confirmDiscardChanges({
      title: 'Discard unsaved changes?',
      message: `You have unsaved edits to this translation. ${actionDesc}`,
      confirmLabel: 'Discard changes',
      cancelLabel: 'Stay on string',
    });
  }
  let nextCursor = null, prevCursor = null;
  let savedViews = [];
  let activeViewId = null;
  let facetsLoadedForObsolete = null;
  let labelFacets = [];
  let onFacetsUpdated = null;
  let popoverOpen = false;
  const checkedIds = new Set();
  let selectAllMatching = false;

  const q = h('input', { placeholder: 'Search text or handle…', value: f.q });
  const fieldSel = select(FIELD_OPTS, f.field, { 'aria-label': 'Search scope' });
  const statusSel = select(STATUS_OPTS, f.status, { 'aria-label': 'Filter by status' });
  const sortSel = select(SORT_OPTS, f.sort, { 'aria-label': 'Sort order' });

  const grpSel = select([['', 'Any file / section']], f.grp, { 'aria-label': 'File / section' });
  const speakerSel = select([['', 'Any speaker']], f.speaker, { 'aria-label': 'Speaker' });
  const originSel = select([['', 'Any origin']], f.origin, { 'aria-label': 'Origin' });
  const labelSel = select([['', 'Any label']], f.label, { 'aria-label': 'Label' });
  const kindSel = select(KIND_OPTS, f.kind, { 'aria-label': 'Kind' });
  const hasNoteCb = h('input', { type: 'checkbox', checked: f.has_note });
  const flagged = h('input', { type: 'checkbox', checked: f.flagged });
  const includeObsoleteCb = h('input', { type: 'checkbox', checked: f.include_obsolete });

  const filtersBtnLabel = h('span', {}, 'Filters');
  const filtersBtn = h('button', {
    type: 'button',
    class: 'filters-trigger',
    'aria-expanded': 'false',
    'aria-haspopup': 'dialog',
    'data-purpose': 'filters-trigger',
  },
  svgIcon('M3 4a1 1 0 011-1h16a1 1 0 011 1v2.586a1 1 0 01-.293.707l-6.414 6.414a1 1 0 00-.293.707V17l-4 4v-6.586a1 1 0 00-.293-.707L3.293 7.293A1 1 0 013 6.586V4z', 14),
  filtersBtnLabel);

  const savedViewsSel = select([['', 'Select a view…']], '', {
    class: 'saved-views-select',
    'aria-label': 'Saved views',
  });
  const saveViewBtn = h('button', { type: 'button', class: 'small' }, 'Save view');
  const deleteViewBtn = h('button', {
    type: 'button',
    class: 'icon-btn',
    'aria-label': 'Delete saved view',
    title: 'Delete saved view',
    disabled: true,
  }, svgIcon('M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16', 14));

  const chipsEl = h('div', { class: 'filter-chips', 'data-purpose': 'active-filter-chips' });
  const info = h('span', { class: 'muted small' });
  const bannerEl = h('div', { class: 'select-banner', 'data-purpose': 'selection-banner' });
  const headerCb = h('input', {
    type: 'checkbox',
    'aria-label': 'Select all strings on this page',
    onchange: (e) => {
      if (e.target.checked) {
        rows.forEach((u) => checkedIds.add(u.id));
      } else {
        rows.forEach((u) => checkedIds.delete(u.id));
        selectAllMatching = false;
      }
      updateSelectionUI();
    },
  });
  const tbody = h('tbody');
  const editor = h('div', { class: 'card editor' }, h('div', { class: 'empty' }, 'Select a string to edit it.'));
  const backdrop = h('div', { class: 'editor-backdrop', onclick: () => closeDrawer() });
  const pager = h('div', { class: 'pager' });
  const bulkBar = h('div', { class: 'bulk-bar hidden', 'data-purpose': 'bulk-action-bar' });
  let tableCard = null;
  let drawerTrigger = null;
  let drawerTriggerUnitId = null;

  const DRAWER_FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';

  editor.addEventListener('keydown', (e) => {
    if (!activeEditorActions) return;
    if (document.querySelector('dialog[open], .modal-back')) return;
    const key = (e.key || '').toLowerCase();
    const mod = e.ctrlKey || e.metaKey;
    if (mod && !e.altKey && e.key === 'Enter') {
      e.preventDefault();
      activeEditorActions.saveAndApprove();
    } else if (mod && !e.altKey && key === 's') {
      e.preventDefault();
      activeEditorActions.saveDraft();
    } else if (e.altKey && !mod && (key === 'a' || e.code === 'KeyA')) {
      e.preventDefault();
      e.stopPropagation();
      activeEditorActions.suggest();
    } else if (mod && !e.altKey && key === 'g') {
      e.preventDefault();
      e.stopPropagation();
      if (e.shiftKey) activeEditorActions.addTerm();
      else activeEditorActions.concordance();
    } else if (mod && !e.altKey && key === 'h') {
      e.preventDefault();
      e.stopPropagation();
      openFindReplaceModal();
    }
  });

  function populateFacetSelect(el, emptyLabel, items, currentValue) {
    const opts = [['', emptyLabel], ...(items || []).map((x) => [x.value, `${x.value} (${fmt(x.count)})`])];
    if (currentValue && !opts.some(([v]) => v === currentValue)) {
      opts.push([currentValue, currentValue]);
    }
    el.replaceChildren(...opts.map(([v, l]) => h('option', { value: v, selected: v === currentValue }, l)));
    el.value = currentValue || '';
  }

  async function loadFacets(force = false) {
    const wantObs = Boolean(f.include_obsolete);
    if (!force && facetsLoadedForObsolete === wantObs) return;
    facetsLoadedForObsolete = wantObs;
    try {
      const data = await api(`/p/${state.slug}/units/facets?include_obsolete=${wantObs ? '1' : '0'}`);
      labelFacets = data.label || [];
      populateFacetSelect(grpSel, 'Any file / section', data.grp, f.grp);
      populateFacetSelect(speakerSel, 'Any speaker', data.speaker, f.speaker);
      populateFacetSelect(originSel, 'Any origin', data.origin, f.origin);
      populateFacetSelect(labelSel, 'Any label', data.label, f.label);
      onFacetsUpdated?.();
    } catch {
      facetsLoadedForObsolete = null;
    }
  }

  function renderSavedViewsSelect() {
    const opts = [['', 'Select a view…'], ...savedViews.map((v) => [String(v.id), v.name])];
    savedViewsSel.replaceChildren(...opts.map(([v, l]) => h('option', { value: v, selected: String(activeViewId || '') === v }, l)));
    savedViewsSel.value = activeViewId ? String(activeViewId) : '';
    deleteViewBtn.disabled = !activeViewId;
  }

  async function loadSavedViews() {
    try {
      const data = await api(`/p/${state.slug}/saved-filters`);
      savedViews = data.views || [];
      if (activeViewId && !savedViews.some((v) => v.id === activeViewId)) {
        activeViewId = null;
      }
      renderSavedViewsSelect();
    } catch {
      // keep existing UI if saved-filters fails transiently
    }
  }

  function popoverFilterCount() {
    return (f.grp ? 1 : 0)
      + (f.speaker ? 1 : 0)
      + (f.origin ? 1 : 0)
      + (f.label ? 1 : 0)
      + (f.kind ? 1 : 0)
      + (f.has_note ? 1 : 0)
      + (f.flagged ? 1 : 0)
      + (f.include_obsolete ? 1 : 0);
  }

  function updateFiltersBadge() {
    const count = popoverFilterCount();
    filtersBtnLabel.textContent = count > 0 ? `Filters (${count})` : 'Filters';
    filtersBtn.classList.toggle('is-active', count > 0 || popoverOpen);
  }

  function syncPopoverControls() {
    if (f.grp && ![...grpSel.options].some((o) => o.value === f.grp)) {
      grpSel.append(h('option', { value: f.grp }, f.grp));
    }
    if (f.speaker && ![...speakerSel.options].some((o) => o.value === f.speaker)) {
      speakerSel.append(h('option', { value: f.speaker }, f.speaker));
    }
    if (f.origin && ![...originSel.options].some((o) => o.value === f.origin)) {
      originSel.append(h('option', { value: f.origin }, f.origin));
    }
    if (f.label && ![...labelSel.options].some((o) => o.value === f.label)) {
      labelSel.append(h('option', { value: f.label }, f.label));
    }
    grpSel.value = f.grp;
    speakerSel.value = f.speaker;
    originSel.value = f.origin;
    labelSel.value = f.label;
    kindSel.value = f.kind;
    hasNoteCb.checked = f.has_note;
    flagged.checked = f.flagged;
    includeObsoleteCb.checked = f.include_obsolete;
  }

  function syncAllControls() {
    q.value = f.q;
    fieldSel.value = f.field;
    statusSel.value = f.status;
    sortSel.value = f.sort;
    syncPopoverControls();
    updateFiltersBadge();
  }

  function syncHash() {
    const qs = new URLSearchParams();
    if (f.q) qs.set('q', f.q);
    if (f.field && f.field !== 'both') qs.set('field', f.field);
    if (f.status) qs.set('status', f.status);
    if (f.kind) qs.set('kind', f.kind);
    if (f.flagged) qs.set('flagged', '1');
    if (f.ignored) qs.set('ignored', '1');
    if (f.code) qs.set('code', f.code);
    if (f.grp) qs.set('grp', f.grp);
    if (f.speaker) qs.set('speaker', f.speaker);
    if (f.origin) qs.set('origin', f.origin);
    if (f.label) qs.set('label', f.label);
    if (f.has_note) qs.set('has_note', '1');
    if (f.include_obsolete) qs.set('include_obsolete', '1');
    if (f.sort) qs.set('sort', f.sort);
    if (nav.cursor) {
      qs.set('cursor', nav.cursor);
      if (nav.direction !== 'next') qs.set('direction', nav.direction);
      if (nav.page > 1) qs.set('page', String(nav.page));
    }
    if (f.offset > 0) qs.set('offset', String(f.offset));
    if (selected) qs.set('id', String(selected));
    const qstr = qs.toString();
    const nextHash = `#/p/${state.slug}/strings${qstr ? '?' + qstr : ''}`;
    if (location.hash !== nextHash) {
      history.replaceState(null, '', nextHash);
    }
  }

  function clearSelection() {
    checkedIds.clear();
    selectAllMatching = false;
  }

  function currentFilterObj() {
    return {
      q: f.q,
      field: f.field,
      status: f.status,
      kind: f.kind,
      flagged: f.flagged,
      ignored: f.ignored,
      code: f.code,
      grp: f.grp,
      speaker: f.speaker,
      origin: f.origin,
      label: f.label,
      has_note: f.has_note,
      include_obsolete: f.include_obsolete,
      sort: f.sort,
    };
  }

  function bulkTargetPayload() {
    return selectAllMatching ? { filter: currentFilterObj() } : { ids: [...checkedIds] };
  }

  function selectedCount() {
    return selectAllMatching ? (total ?? rows.length) : checkedIds.size;
  }

  function hasActiveFilters() {
    return Boolean(
      f.q.trim()
      || (f.field && f.field !== 'both')
      || f.status
      || f.kind
      || f.flagged
      || f.ignored
      || f.code
      || f.grp
      || f.speaker
      || f.origin
      || f.label
      || f.has_note
      || f.include_obsolete
      || f.sort,
    );
  }

  function cancelSearchDebounce() {
    if (searchTimer) {
      clearTimeout(searchTimer);
      searchTimer = null;
    }
  }

  async function clearAllFilters() {
    cancelSearchDebounce();
    if (!(await confirmDiscardEditor('Clearing filters will discard them.'))) return;
    resetEditorDraft();
    const hadObs = f.include_obsolete;
    Object.assign(f, {
      q: '',
      field: 'both',
      status: '',
      kind: '',
      flagged: false,
      ignored: false,
      code: '',
      grp: '',
      speaker: '',
      origin: '',
      label: '',
      has_note: false,
      include_obsolete: false,
      sort: '',
      offset: 0,
    });
    activeViewId = null;
    renderSavedViewsSelect();
    syncAllControls();
    if (hadObs) loadFacets(true);
    nav = { cursor: '', direction: 'next', page: 1 };
    total = null;
    clearSelection();
    load(true).catch(fail);
  }

  function renderChips() {
    const chips = [];
    const addChip = (label, onRemove) => {
      chips.push(h('span', { class: 'filter-chip' },
        h('span', {}, label),
        h('button', {
          type: 'button',
          'aria-label': `Remove ${label} filter`,
          onclick: async () => {
            if (!(await confirmDiscardEditor('Changing filters will discard them.'))) return;
            resetEditorDraft();
            cancelSearchDebounce();
            onRemove();
            activeViewId = null;
            renderSavedViewsSelect();
            syncAllControls();
            nav = { cursor: '', direction: 'next', page: 1 };
            f.offset = 0;
            total = null;
            clearSelection();
            load(true).catch(fail);
          },
        }, '×')));
    };

    if (f.grp) addChip(`file: ${f.grp}`, () => { f.grp = ''; });
    if (f.speaker) addChip(`speaker: ${f.speaker}`, () => { f.speaker = ''; });
    if (f.origin) addChip(`origin: ${f.origin}`, () => { f.origin = ''; });
    if (f.label) addChip(`Label: ${f.label}`, () => { f.label = ''; });
    if (f.has_note) addChip('Has note', () => { f.has_note = false; });
    if (f.include_obsolete) addChip('Include obsolete', () => { f.include_obsolete = false; loadFacets(true); });
    if (f.code) addChip(`issue: ${f.code}`, () => { f.code = ''; });
    if (f.flagged) addChip('With issues', () => { f.flagged = false; });
    if (f.ignored) addChip('Ignored warnings', () => { f.ignored = false; });
    if (f.sort) addChip(`sort: ${labelFor(SORT_OPTS, f.sort).replace(/^Sort:\s*/i, '')}`, () => { f.sort = ''; });
    if (f.status) addChip(`status: ${labelFor(STATUS_OPTS, f.status)}`, () => { f.status = ''; });
    if (f.kind) addChip(`kind: ${labelFor(KIND_OPTS, f.kind)}`, () => { f.kind = ''; });
    if (f.q.trim()) addChip(`search: “${f.q.trim()}”`, () => { f.q = ''; });
    if (f.field && f.field !== 'both') addChip(`in: ${labelFor(FIELD_OPTS, f.field)}`, () => { f.field = 'both'; });

    if (chips.length) {
      chips.push(h('button', {
        type: 'button',
        class: 'filter-clear',
        onclick: clearAllFilters,
      }, 'Clear all'));
    }
    chipsEl.replaceChildren(...chips);
  }

  function updateSelectionUI() {
    let pageChecked = 0;
    const totalCount = total ?? rows.length;
    [...tbody.children].forEach((tr, idx) => {
      const u = rows[idx];
      if (!u) return;
      const isChecked = selectAllMatching || checkedIds.has(u.id);
      if (isChecked) pageChecked += 1;
      tr.classList.toggle('row-checked', isChecked);
      const cb = tr.querySelector('input[type="checkbox"]');
      if (cb) cb.checked = isChecked;
    });

    headerCb.checked = rows.length > 0 && (selectAllMatching || pageChecked === rows.length);
    headerCb.indeterminate = !selectAllMatching && pageChecked > 0 && pageChecked < rows.length;

    // Cross-page selection banner
    if (selectAllMatching && totalCount > 0) {
      fill(bannerEl,
        h('span', {}, `All ${fmt(totalCount)} matching strings are selected.`),
        h('button', {
          type: 'button',
          class: 'link-btn',
          onclick: () => { clearSelection(); updateSelectionUI(); },
        }, 'Clear selection'));
    } else if (!selectAllMatching && rows.length > 0 && pageChecked === rows.length && totalCount > rows.length) {
      fill(bannerEl,
        h('span', {}, `${fmt(pageChecked)} selected on this page.`),
        h('button', {
          type: 'button',
          class: 'link-btn',
          onclick: () => { selectAllMatching = true; updateSelectionUI(); },
        }, `Select all ${fmt(totalCount)} matching strings`));
    } else {
      fill(bannerEl);
    }

    // Sticky bulk-action bar
    const count = selectedCount();
    bulkBar.classList.toggle('hidden', count === 0);
    if (count === 0) {
      fill(bulkBar);
      return;
    }

    const hasSelectedWarnings = selectAllMatching
      || f.flagged
      || Boolean(f.code && !f.ignored)
      || rows.some((u) => checkedIds.has(u.id) && (u.flags || []).some((x) => x.level === 'warning'));
    const countLabel = selectAllMatching ? `All ${fmt(totalCount)} selected` : `${fmt(count)} selected`;
    fill(bulkBar,
      h('div', { class: 'row', style: { gap: '8px' } },
        h('span', { class: 'bulk-count' }, countLabel),
        h('button', {
          type: 'button',
          class: 'ghost small',
          onclick: () => { clearSelection(); updateSelectionUI(); },
        }, 'Clear')),
      h('div', { class: 'bulk-actions' },
        h('button', { type: 'button', onclick: () => runBulkAction('approve') }, 'Approve'),
        h('button', { type: 'button', onclick: () => openBulkLabelsModal() }, 'Labels'),
        hasSelectedWarnings
          ? h('button', { type: 'button', class: 'warn-btn', onclick: () => openBulkDismissModal() }, 'Ignore warnings')
          : null,
        f.ignored
          ? h('button', { type: 'button', onclick: () => runBulkRestoreWarnings() }, 'Restore warnings')
          : null,
        h('button', { type: 'button', onclick: () => runBulkAction('reset') }, 'Send back'),
        f.status === 'skip'
          ? h('button', { type: 'button', onclick: () => runBulkAction('unskip') }, 'Un-skip')
          : h('button', { type: 'button', onclick: () => runBulkAction('skip') }, 'Skip'),
        h('button', { type: 'button', onclick: () => openPretranslateModal() }, 'Pre-translate (TM)'),
        h('button', { type: 'button', class: 'primary', onclick: () => openFindReplaceModal() }, 'Find & Replace')));
  }

  function parseBulkLabelsInput(raw) {
    const parts = (raw || '').split(',');
    const out = [];
    const seen = new Set();
    for (const part of parts) {
      const norm = part.trim().replace(/\s+/g, ' ');
      if (!norm) continue;
      if (norm.length > 48) {
        return { labels: [], error: `Label "${norm.slice(0, 24)}…" exceeds 48 characters.` };
      }
      if (!seen.has(norm)) {
        seen.add(norm);
        out.push(norm);
      }
    }
    if (!out.length) {
      return { labels: [], error: 'Enter at least one label.' };
    }
    return { labels: out, error: null };
  }

  function openBulkLabelsModal() {
    const count = selectedCount();
    if (!count) return;
    const targetPayload = bulkTargetPayload();
    const scopeText = selectAllMatching
      ? `all ${fmt(total)} matching strings`
      : `${fmt(count)} selected string${count === 1 ? '' : 's'}`;

    let mode = 'add_labels';
    const labelInput = h('input', {
      type: 'text',
      placeholder: 'e.g. patch-1.4, qa-sweep',
      autocomplete: 'off',
    });
    const addTab = h('button', {
      type: 'button',
      class: 'chip-btn active',
      onclick: () => setMode('add_labels'),
    }, 'Add labels');
    const removeTab = h('button', {
      type: 'button',
      class: 'chip-btn',
      onclick: () => setMode('remove_labels'),
    }, 'Remove labels');

    let closeFn = () => {};
    const submitBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: () => submit(),
    }, 'Add labels');

    function setMode(nextMode) {
      mode = nextMode;
      addTab.classList.toggle('active', mode === 'add_labels');
      removeTab.classList.toggle('active', mode === 'remove_labels');
      submitBtn.textContent = mode === 'add_labels' ? 'Add labels' : 'Remove labels';
    }

    async function submit() {
      const { labels, error } = parseBulkLabelsInput(labelInput.value);
      if (error) {
        toast(error, 'warn');
        labelInput.focus();
        return;
      }
      submitBtn.disabled = true;
      try {
        const res = await api(`/p/${state.slug}/units/bulk`, {
          method: 'POST',
          body: { ...targetPayload, action: mode, labels },
        });
        const verb = mode === 'add_labels' ? 'Added' : 'Removed';
        const prep = mode === 'add_labels' ? 'to' : 'from';
        const labelList = (res.labels || labels).join(', ');
        const msg = res.updated > 0
          ? `${verb} "${labelList}" ${prep} ${fmt(res.updated)} string${res.updated === 1 ? '' : 's'}.`
          : `No changes needed for "${labelList}".`;
        toast(msg, res.updated > 0 ? 'ok' : 'warn');
        closeFn();
        clearSelection();
        await Promise.all([loadFacets(true), load(true)]);
if (selected) refreshOpenEditor().catch(() => {});
      } catch (e) {
        fail(e);
        submitBtn.disabled = false;
      }
    }

    labelInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        submit();
      }
    });

    const quickPickEl = labelFacets.length
      ? h('div', { class: 'stack', style: { gap: '4px' } },
          h('span', { class: 'small muted' }, 'Existing labels'),
          h('div', { class: 'chip-picker' }, labelFacets.slice(0, 16).map((x) => h('button', {
            type: 'button',
            class: 'chip-btn',
            onclick: () => {
              const cur = labelInput.value.split(',').map((s) => s.trim().replace(/\s+/g, ' ')).filter(Boolean);
              if (!cur.includes(x.value)) {
                cur.push(x.value);
                labelInput.value = cur.join(', ');
              }
              labelInput.focus();
            },
          }, `${x.value} (${fmt(x.count)})`))))
      : null;

    const body = h('div', { class: 'stack' },
      h('div', { class: 'small muted' }, `Scope: ${scopeText}. Translations, status, and notes are not modified.`),
      h('div', { class: 'chip-picker', role: 'group', 'aria-label': 'Label action' }, addTab, removeTab),
      field('Labels (comma-separated, max 48 chars each)', labelInput),
      quickPickEl,
      h('div', { class: 'row', style: { justifyContent: 'flex-end', marginTop: '6px' } },
        h('button', { type: 'button', onclick: () => closeFn() }, 'Cancel'),
        submitBtn));

    closeFn = modal('Bulk labels', body, [], { narrow: true });
    labelInput.focus();
  }

  function openBulkDismissModal() {
    const count = selectedCount();
    if (!count) return;
    const targetPayload = bulkTargetPayload();
    const scopeText = selectAllMatching
      ? `all ${fmt(total)} matching strings`
      : `${fmt(count)} selected string${count === 1 ? '' : 's'}`;

    const codeCounts = new Map();
    const selectedRows = selectAllMatching ? rows : rows.filter((u) => checkedIds.has(u.id));
    for (const u of selectedRows) {
      const seen = new Set();
      for (const fl of (u.flags || [])) {
        if (fl.level === 'warning' && fl.code && !seen.has(fl.code)) {
          seen.add(fl.code);
          codeCounts.set(fl.code, (codeCounts.get(fl.code) || 0) + 1);
        }
      }
    }
    if (f.code && !f.ignored && !codeCounts.has(f.code)) {
      codeCounts.set(f.code, 0);
    }

    const opts = [['all', 'All non-error warnings']];
    for (const [c, n] of [...codeCounts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))) {
      opts.push([c, n > 0 ? `${c} (${fmt(n)} on this page)` : c]);
    }
    const defaultCode = (f.code && !f.ignored && codeCounts.has(f.code)) ? f.code : 'all';
    const codeSel = select(opts, defaultCode);

    let closeFn = () => {};
    const confirmBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: async () => {
        confirmBtn.disabled = true;
        try {
          const payload = { ...targetPayload, action: 'dismiss_warnings' };
          if (codeSel.value && codeSel.value !== 'all') payload.code = codeSel.value;
          const res = await api(`/p/${state.slug}/units/bulk`, { method: 'POST', body: payload });
          const parts = [
            res.updated > 0
              ? `Ignored ${fmt(res.dismissed)} warning${res.dismissed === 1 ? '' : 's'} on ${fmt(res.updated)} string${res.updated === 1 ? '' : 's'}.`
              : 'No matching warnings to ignore.',
          ];
          if (res.skipped_locked) parts.push(`${fmt(res.skipped_locked)} skipped (locked in open task).`);
          toast(parts.join(' '), res.updated > 0 ? 'ok' : 'warn');
          closeFn();
          clearSelection();
          await load();
          if (selected) refreshOpenEditor().catch(() => {});
          state.onSidebarRefresh?.();
        } catch (e) {
          fail(e);
          confirmBtn.disabled = false;
        }
      },
    }, 'Ignore warnings');

    const body = h('div', { class: 'stack' },
      h('div', { class: 'small muted' }, `Scope: ${scopeText}. Dismissed warnings stay hidden across QA runs until the translation text changes.`),
      field('Warning type to ignore', codeSel),
      h('div', { class: 'small muted' }, 'Hard errors (markup, format, empty, script) are never dismissed. Locked strings in open tasks are skipped.'),
      h('div', { class: 'row', style: { justifyContent: 'flex-end', marginTop: '6px' } },
        h('button', { type: 'button', onclick: () => closeFn() }, 'Cancel'),
        confirmBtn));

    closeFn = modal('Ignore warnings', body, [], { narrow: true });
  }

  async function runBulkRestoreWarnings() {
    const count = selectedCount();
    if (!count) return;
    try {
      const payload = { ...bulkTargetPayload(), action: 'restore_warnings' };
      if (f.code && f.ignored) payload.code = f.code;
      const res = await api(`/p/${state.slug}/units/bulk`, { method: 'POST', body: payload });
      const parts = [
        res.updated > 0
          ? `Restored ${fmt(res.restored)} warning${res.restored === 1 ? '' : 's'} on ${fmt(res.updated)} string${res.updated === 1 ? '' : 's'}.`
          : 'No ignored warnings to restore.',
      ];
      if (res.skipped_locked) parts.push(`${fmt(res.skipped_locked)} skipped (locked in open task).`);
      toast(parts.join(' '), res.updated > 0 ? 'ok' : 'warn');
      clearSelection();
      await load();
      if (selected) refreshOpenEditor().catch(() => {});
      state.onSidebarRefresh?.();
    } catch (e) {
      fail(e);
    }
  }

  async function runBulkAction(action) {
    const count = selectedCount();
    if (!count) return;
    if (action === 'reset') {
      const ok = await confirmDialog({
        title: `Send ${fmt(count)} string${count === 1 ? '' : 's'} back?`,
        message: `Send ${fmt(count)} string${count === 1 ? '' : 's'} back to the translation queue? Existing translations will be saved in history and cleared.`,
        confirmLabel: 'Send back',
        danger: true,
      });
      if (!ok) return;
    }
    try {
      const res = await api(`/p/${state.slug}/units/bulk`, {
        method: 'POST',
        body: { ...bulkTargetPayload(), action },
      });
      const verb = {
        approve: 'Approved',
        reset: 'Sent back',
        skip: 'Skipped',
        unskip: 'Un-skipped',
      }[action] || 'Updated';
      const parts = [`${verb} ${fmt(res.updated)} string${res.updated === 1 ? '' : 's'}.`];
      if (res.skipped_locked) parts.push(`${fmt(res.skipped_locked)} skipped (locked in open task).`);
      if (res.skipped_untranslated) parts.push(`${fmt(res.skipped_untranslated)} skipped (no translation).`);
      toast(parts.join(' '), res.updated > 0 ? 'ok' : 'warn');
      clearSelection();
      await load();
      if (selected) refreshOpenEditor().catch(() => {});
      state.onSidebarRefresh?.();
    } catch (e) {
      fail(e);
    }
  }

  function openPretranslateModal() {
    const count = selectedCount();
    if (!count) return;
    const targetPayload = bulkTargetPayload();
    const scopeText = selectAllMatching
      ? `all ${fmt(total)} matching strings`
      : `${fmt(count)} selected string${count === 1 ? '' : 's'}`;

    const conflictSel = select([
      ['fill_empty', 'Fill empty strings only'],
      ['overwrite_unapproved', 'Overwrite unapproved translations'],
    ], 'fill_empty');
    const previewWrap = h('div', { class: 'stack', style: { marginTop: '10px' } },
      h('div', { class: 'muted small' }, 'Checking workspace TM for 100% exact matches…'));

    let closeFn = () => {};
    const excludedIds = new Set();

    async function runPreview() {
      fill(previewWrap, h('div', { class: 'muted small' }, 'Checking workspace TM for 100% exact matches…'));
      excludedIds.clear();
      try {
        const res = await api(`/p/${state.slug}/units/bulk`, {
          method: 'POST',
          body: {
            ...targetPayload,
            action: 'pretranslate',
            conflict_mode: conflictSel.value,
            dry_run: true,
          },
        });
        renderPreview(res);
      } catch (e) {
        fill(previewWrap, h('div', { class: 'issue error' }, e.message || String(e)));
      }
    }

    function renderPreview(res) {
      const stats = h('div', { class: 'preview-stats' },
        h('span', { class: 'pill checked' }, `100% matches: ${fmt(res.matched)}`),
        h('span', { class: 'pill approved' }, `Valid to apply: ${fmt(res.valid)}`),
        res.invalid ? h('span', { class: 'pill error' }, `Invalid markup skipped: ${fmt(res.invalid)}`) : null,
        res.skipped_locked ? h('span', { class: 'pill' }, `Locked skipped: ${fmt(res.skipped_locked)}`) : null);

      if (!res.matched) {
        fill(previewWrap, stats, h('div', { class: 'empty', style: { padding: '18px' } },
          'No exact 100% TM matches found for the selected unlocked strings.'));
        return;
      }

      const actionsRow = h('div', { class: 'row between', style: { marginTop: '8px' } });
      function updateApply() {
        const validCount = Math.max(0, res.valid - excludedIds.size);
        const applyBtn = h('button', {
          type: 'button',
          class: 'primary',
          disabled: validCount === 0,
          onclick: async () => {
            applyBtn.disabled = true;
            try {
              const out = await api(`/p/${state.slug}/units/bulk`, {
                method: 'POST',
                body: {
                  ...targetPayload,
                  action: 'pretranslate',
                  conflict_mode: conflictSel.value,
                  dry_run: false,
                  exclude_ids: [...excludedIds],
                },
              });
              const parts = [`Pre-translated ${fmt(out.updated)} string${out.updated === 1 ? '' : 's'} from workspace TM.`];
              if (out.invalid) parts.push(`${fmt(out.invalid)} invalid skipped.`);
              if (out.skipped_locked) parts.push(`${fmt(out.skipped_locked)} locked skipped.`);
              toast(parts.join(' '), out.updated > 0 ? 'ok' : 'warn');
              closeFn();
              clearSelection();
              await load();
<<<<<<< HEAD
              if (selected) refreshOpenEditor().catch(() => {});
=======
              await refreshOpenEditor();
>>>>>>> origin/stitch/guarded-refresh-and-modal-close-hooks-jm1-0ee41919-8fd8-4ad7-8ee9-6f64a1900b5a
              state.onSidebarRefresh?.();
            } catch (e) {
              fail(e);
              applyBtn.disabled = false;
            }
          },
        }, `Apply (${fmt(validCount)})`);
        fill(actionsRow,
          h('span', { class: 'small muted' }, `${fmt(validCount)} of ${fmt(res.matched)} matched string${res.matched === 1 ? '' : 's'} will be updated.`),
          applyBtn);
      }

      const previewTable = h('div', { style: { maxHeight: '45vh', overflow: 'auto', border: '1px solid var(--border)', borderRadius: '8px' } },
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, ''),
            h('th', { style: { width: '26%' } }, i.source_lang),
            h('th', {}, 'Before → After'),
            h('th', { style: { width: '16%' } }, 'From'),
            h('th', { style: { width: '22%' } }, 'Validation'))),
          h('tbody', {}, (res.rows || []).map((r) => {
            const cb = h('input', {
              type: 'checkbox',
              checked: !r.has_error,
              disabled: r.has_error,
              onchange: (e) => {
                if (e.target.checked) excludedIds.delete(r.id);
                else excludedIds.add(r.id);
                updateApply();
              },
            });
            return h('tr', {},
              h('td', { class: 'col-check' }, cb),
              h('td', {}, h('div', { class: 'cell-text small' }, rich(r.source))),
              h('td', {},
                r.before ? h('div', { class: 'diff-before' }, rich(r.before)) : null,
                h('div', { class: 'diff-after' }, rich(r.after))),
              h('td', {}, h('span', { class: 'pill' }, r.source_project)),
              h('td', {}, r.has_error
                ? h('div', { class: 'issues' }, r.issues.map((x) => h('div', { class: `issue ${x.level} small` }, x.msg)))
                : h('span', { class: 'pill approved' }, 'ok')));
          }))));

      updateApply();
      fill(previewWrap,
        stats,
        res.preview_truncated ? h('div', { class: 'small muted' }, `Showing first ${fmt(res.rows.length)} of ${fmt(res.matched)} matches.`) : null,
        previewTable,
        actionsRow);
    }

    conflictSel.addEventListener('change', runPreview);
    closeFn = modal(`Pre-translate (TM) — ${scopeText}`, h('div', { class: 'stack' },
      h('div', { class: 'small muted' }, 'Exact 100% matches from the workspace TM are validated for placeholders and markup before saving. Locked and approved strings are never overwritten.'),
      field('Conflict rule', conflictSel),
      previewWrap), []);
    runPreview();
  }

  function openFindReplaceModal() {
    const count = selectedCount();
    const targetAll = !count;
    if (targetAll && !(total ?? rows.length)) {
      toast('No matching strings to search.', 'warn');
      return;
    }
    const targetPayload = targetAll ? { filter: currentFilterObj() } : bulkTargetPayload();
    const scopeText = (targetAll || selectAllMatching)
      ? `all ${fmt(total ?? rows.length)} matching strings`
      : `${fmt(count)} selected string${count === 1 ? '' : 's'}`;

    const findInput = h('input', { placeholder: 'Text to find in translations…' });
    const replaceInput = h('input', { placeholder: 'Replacement text…' });
    const caseCb = h('input', { type: 'checkbox', checked: true });
    const regexCb = h('input', { type: 'checkbox', checked: false });
    const previewWrap = h('div', { class: 'stack', style: { marginTop: '10px' } },
      h('div', { class: 'muted small' }, 'Enter text to find and click Preview to inspect changes and validation checks before applying.'));

    let closeFn = () => {};
    const excludedIds = new Set();

    function renderPreview(res) {
      excludedIds.clear();

      if (!res.matched) {
        const msg = res.skipped_locked
          ? `No matching translations found (${fmt(res.skipped_locked)} locked in open tasks were skipped).`
          : 'No matching translations found in the selected strings.';
        fill(previewWrap, h('div', { class: 'empty', style: { padding: '18px' } }, msg));
        return;
      }

      const actionsRow = h('div', { class: 'row between', style: { marginTop: '8px' } });

      function updateApplyButtons() {
        const includedRows = res.rows.filter((r) => !excludedIds.has(r.id));
        const includedErrors = includedRows.filter((r) => r.has_error).length;
        const totalExcluded = excludedIds.size;
        const totalIncluded = Math.max(0, res.matched - totalExcluded);
        // When preview is truncated, errors beyond the preview window may still exist.
        const hasAnyError = includedErrors > 0 || (res.preview_truncated && res.error_count > res.rows.filter((r) => r.has_error).length);
        const validApprox = Math.max(0, res.matched - res.error_count - res.rows.filter((r) => !r.has_error && excludedIds.has(r.id)).length);

        const summaryBits = [`${fmt(totalIncluded)} of ${fmt(res.matched)} will be updated`];
        if (res.skipped_locked) summaryBits.push(`${fmt(res.skipped_locked)} locked in open tasks skipped`);
        if (res.error_count) summaryBits.push(`${fmt(res.error_count)} with validation errors`);
        if (res.warning_count) summaryBits.push(`${fmt(res.warning_count)} with warnings`);

        const btns = [];
        if (hasAnyError) {
          btns.push(h('button', {
            type: 'button',
            class: 'primary',
            disabled: validApprox === 0,
            onclick: () => commitReplace({ skip_errors: true, force: false }),
          }, `Apply valid only (${fmt(validApprox)})`));
          btns.push(h('button', {
            type: 'button',
            class: 'danger',
            disabled: totalIncluded === 0,
            onclick: async () => {
              const ok = await confirmDialog({
                title: 'Force apply replacements?',
                message: `Force-apply replacements to ${fmt(totalIncluded)} string${totalIncluded === 1 ? '' : 's'}, including rows with validation errors?`,
                confirmLabel: `Force apply all (${fmt(totalIncluded)})`,
                danger: true,
              });
              if (!ok) return;
              commitReplace({ skip_errors: false, force: true });
            },
          }, `Force apply all (${fmt(totalIncluded)})`));
        } else {
          btns.push(h('button', {
            type: 'button',
            class: 'primary',
            disabled: totalIncluded === 0,
            onclick: () => commitReplace({ skip_errors: false, force: false }),
          }, `Apply (${fmt(totalIncluded)})`));
        }

        fill(actionsRow,
          h('span', { class: 'small muted' }, summaryBits.join(' · ')),
          h('div', { class: 'row' }, ...btns));
      }

      async function commitReplace({ skip_errors, force }) {
        try {
          const out = await api(`/p/${state.slug}/units/bulk`, {
            method: 'POST',
            body: {
              ...targetPayload,
              action: 'replace',
              find: findInput.value,
              replace: replaceInput.value,
              case_sensitive: caseCb.checked,
              regex: regexCb.checked,
              dry_run: false,
              skip_errors,
              force,
              exclude_ids: [...excludedIds],
            },
          });
          if (!out.ok) {
            toast(`Cannot apply: ${fmt(out.error_count)} string(s) have validation errors.`, 'error');
            return;
          }
          const parts = [`Replaced text in ${fmt(out.updated)} string${out.updated === 1 ? '' : 's'}.`];
          if (out.skipped_locked) parts.push(`${fmt(out.skipped_locked)} locked skipped.`);
          if (out.skipped_errors) parts.push(`${fmt(out.skipped_errors)} errored skipped.`);
          toast(parts.join(' '), out.updated > 0 ? 'ok' : 'warn');
          closeFn();
          clearSelection();
          await load();
          if (selected) refreshOpenEditor().catch(() => {});
          state.onSidebarRefresh?.();
        } catch (e) {
          fail(e);
        }
      }

      const previewTable = h('div', { style: { maxHeight: '45vh', overflow: 'auto', border: '1px solid var(--border)', borderRadius: '8px' } },
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, ''),
            h('th', { style: { width: '28%' } }, i.source_lang),
            h('th', {}, 'Before → After'),
            h('th', { style: { width: '24%' } }, 'Validation'))),
          h('tbody', {}, res.rows.map((r) => {
            const cb = h('input', {
              type: 'checkbox',
              checked: true,
              onchange: (e) => {
                if (e.target.checked) excludedIds.delete(r.id);
                else excludedIds.add(r.id);
                updateApplyButtons();
              },
            });
            return h('tr', {},
              h('td', { class: 'col-check' }, cb),
              h('td', {}, h('div', { class: 'cell-text small' }, rich(r.source))),
              h('td', {},
                h('div', { class: 'diff-before' }, rich(r.before)),
                h('div', { class: 'diff-after' }, rich(r.after))),
              h('td', {}, r.issues.length
                ? h('div', { class: 'issues' }, r.issues.map((x) => h('div', { class: `issue ${x.level} small` }, x.msg)))
                : h('span', { class: 'pill approved' }, 'ok')));
          }))));

      updateApplyButtons();
      fill(previewWrap,
        res.preview_truncated
          ? h('div', { class: 'small muted' }, `Showing first ${fmt(res.rows.length)} of ${fmt(res.matched)} matching strings.`)
          : null,
        previewTable,
        actionsRow);
    }

    const previewBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: async () => {
        if (!findInput.value) return toast('Enter text to find.', 'warn');
        previewBtn.disabled = true;
        try {
          const res = await api(`/p/${state.slug}/units/bulk`, {
            method: 'POST',
            body: {
              ...targetPayload,
              action: 'replace',
              find: findInput.value,
              replace: replaceInput.value,
              case_sensitive: caseCb.checked,
              regex: regexCb.checked,
              dry_run: true,
            },
          });
          renderPreview(res);
        } catch (e) {
          fail(e);
        } finally {
          previewBtn.disabled = false;
        }
      },
    }, 'Preview');

    [findInput, replaceInput].forEach((el) => el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); previewBtn.click(); }
    }));

    const body = h('div', { class: 'stack' },
      h('div', { class: 'small muted' }, `Scope: ${scopeText}. Locked strings in open agent tasks are automatically skipped.`),
      h('div', { class: 'grid g2' },
        field('Find (in translation)', findInput),
        field('Replace with', replaceInput)),
      h('div', { class: 'row between' },
        h('div', { class: 'row', style: { gap: '14px' } },
          h('label', { class: 'check small' }, caseCb, 'Case sensitive'),
          h('label', { class: 'check small' }, regexCb, 'Regular expression')),
        previewBtn),
      previewWrap);

    closeFn = modal('Find & Replace', body);
    findInput.focus();
  }

  function setBackgroundHidden(hidden) {
    const sidebarEl = document.getElementById('sidebar');
    for (const el of [tableCard, sidebarEl]) {
      if (!el) continue;
      if (hidden) {
        el.setAttribute('aria-hidden', 'true');
        el.inert = true;
      } else {
        el.removeAttribute('aria-hidden');
        el.inert = false;
      }
    }
  }

  function getDrawerFocusable() {
    return [...editor.querySelectorAll(DRAWER_FOCUSABLE)]
      .filter((el) => el instanceof HTMLElement && !el.hasAttribute('disabled') && (el.offsetParent !== null || el === document.activeElement));
  }

  function openDrawer(triggerEl = null) {
    if (window.innerWidth <= 1200) {
      if (!editor.classList.contains('drawer-open')) {
        drawerTrigger = triggerEl || (document.activeElement instanceof HTMLElement && !editor.contains(document.activeElement) ? document.activeElement : null);
        drawerTriggerUnitId = selected;
      }
      editor.classList.add('drawer-open');
      backdrop.classList.add('drawer-open');
      editor.setAttribute('role', 'dialog');
      editor.setAttribute('aria-modal', 'true');
      editor.setAttribute('aria-label', 'String editor');
      editor.setAttribute('tabindex', '-1');
      setBackgroundHidden(true);
      if (!editor.contains(document.activeElement)) {
        const first = getDrawerFocusable()[0];
        if (first) first.focus();
        else editor.focus();
      }
    }
  }

  async function closeDrawer(force = false, { restoreFocus = true } = {}) {
    if (!force && editor.classList.contains('drawer-open') && editorDirtyCheck()) {
      const ok = await confirmDiscardEditor('Closing the editor will discard them.');
      if (!ok) return false;
      resetEditorDraft();
    }
    const wasOpen = editor.classList.contains('drawer-open');
    editor.classList.remove('drawer-open');
    backdrop.classList.remove('drawer-open');
    editor.removeAttribute('role');
    editor.removeAttribute('aria-modal');
    editor.removeAttribute('aria-label');
    editor.removeAttribute('tabindex');
    setBackgroundHidden(false);
    if (wasOpen && restoreFocus) {
      const target = (drawerTrigger && drawerTrigger.isConnected)
        ? drawerTrigger
        : (tbody.querySelector(`tr[data-unit-id="${selected}"]`)
          || (drawerTriggerUnitId != null ? tbody.querySelector(`tr[data-unit-id="${drawerTriggerUnitId}"]`) : null));
      if (target && typeof target.focus === 'function') target.focus();
    }
    drawerTrigger = null;
    drawerTriggerUnitId = null;
    return true;
  }

  function isTextInput(el) {
    if (!el || !(el instanceof HTMLElement)) return false;
    const tag = el.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
  }

  function openShortcutsModal() {
    const shortcuts = [
      [['Ctrl/Cmd', 'Enter'], 'Save translation, mark approved, and open next string'],
      [['Ctrl/Cmd', 'S'], 'Save translation without approving'],
      [['Alt', 'A'], 'Request an AI suggestion for the open string'],
      [['Alt', '↑ / ↓'], 'Move to the previous or next string'],
      [['Ctrl/Cmd', 'G'], 'Open in-editor concordance search (seeds with selected text)'],
      [['Ctrl/Cmd', 'Shift', 'G'], 'Add selected source phrase (or new term) to glossary'],
      [['Ctrl/Cmd', 'H'], 'Open Find & Replace'],
      [['?'], 'Show this keyboard shortcuts list'],
      [['Esc'], 'Close modal or narrow-screen editor drawer'],
    ];
    const table = h('div', { class: 'shortcuts-list' }, shortcuts.map(([keys, desc]) => h('div', { class: 'shortcut-row' },
      h('span', { class: 'shortcut-keys' },
        keys.flatMap((k, idx) => (idx ? [h('span', { class: 'muted' }, '+'), h('kbd', {}, k)] : [h('kbd', {}, k)]))),
      h('span', { class: 'shortcut-desc' }, desc))));
    modal('Keyboard shortcuts', table, [], { narrow: true });
  }

  const onKeyDown = (e) => {
    if (!editor.isConnected) {
      cancelSearchDebounce();
      setBackgroundHidden(false);
      cleanupSourceSelection?.();
      cleanupSourceSelection = null;
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('click', onDocClick);
      window.removeEventListener('resize', onResize);
      return;
    }
    const hasModal = Boolean(document.querySelector('dialog[open], .modal-back'));
    if (e.key === 'Escape' && popoverOpen) {
      e.preventDefault();
      setPopoverOpen(false);
      filtersBtn.focus();
      return;
    }
    if (e.key === 'Tab' && editor.classList.contains('drawer-open') && !hasModal) {
      const focusable = getDrawerFocusable();
      if (!focusable.length) {
        e.preventDefault();
        editor.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (e.shiftKey) {
        if (document.activeElement === first || !editor.contains(document.activeElement) || document.activeElement === editor) {
          e.preventDefault();
          last.focus();
        }
      } else if (document.activeElement === last || !editor.contains(document.activeElement)) {
        e.preventDefault();
        first.focus();
      }
      return;
    }
    if (e.key === 'Escape' && editor.classList.contains('drawer-open') && !hasModal) {
      e.preventDefault();
      closeDrawer();
      return;
    }
    if (hasModal) return;
    const key = (e.key || '').toLowerCase();
    if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowDown' && selected) {
      e.preventDefault();
      move(1).catch(fail);
    } else if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowUp' && selected) {
      e.preventDefault();
      move(-1).catch(fail);
    } else if ((e.ctrlKey || e.metaKey) && !e.altKey && key === 'h') {
      e.preventDefault();
      openFindReplaceModal();
    } else if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && key === 'g' && activeEditorActions) {
      e.preventDefault();
      activeEditorActions.concordance();
    } else if ((e.ctrlKey || e.metaKey) && !e.altKey && e.shiftKey && key === 'g' && activeEditorActions) {
      e.preventDefault();
      activeEditorActions.addTerm();
    } else if (e.altKey && !e.ctrlKey && !e.metaKey && (key === 'a' || e.code === 'KeyA') && activeEditorActions) {
      e.preventDefault();
      activeEditorActions.suggest();
    } else if (e.key === '?' && !e.ctrlKey && !e.metaKey && !e.altKey && !isTextInput(e.target)) {
      e.preventDefault();
      openShortcutsModal();
    }
  };

  const onResize = () => {
    if (!editor.isConnected) {
      setBackgroundHidden(false);
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('click', onDocClick);
      window.removeEventListener('resize', onResize);
      return;
    }
    if (window.innerWidth > 1200 && editor.classList.contains('drawer-open')) {
      closeDrawer(true, { restoreFocus: false });
    }
  };

  let popoverEl = null;
  function setPopoverOpen(open) {
    popoverOpen = Boolean(open);
    if (popoverEl) popoverEl.classList.toggle('hidden', !popoverOpen);
    filtersBtn.setAttribute('aria-expanded', String(popoverOpen));
    updateFiltersBadge();
    if (popoverOpen) {
      syncPopoverControls();
      loadFacets().catch(() => {});
    }
  }

  const onDocClick = (e) => {
    if (!editor.isConnected) {
      document.removeEventListener('click', onDocClick);
      return;
    }
    if (!popoverOpen || !popoverEl) return;
    if (popoverEl.contains(e.target) || filtersBtn.contains(e.target)) return;
    setPopoverOpen(false);
  };

  document.addEventListener('keydown', onKeyDown);
  document.addEventListener('click', onDocClick);
  window.addEventListener('resize', onResize);

  async function load(fetchTotal = true) {
    Object.assign(f, {
      q: q.value,
      field: fieldSel.value,
      status: statusSel.value,
      sort: sortSel.value,
    });
    const needTotal = fetchTotal || total === null;
    updateFiltersBadge();
    renderChips();
    syncHash();
    const qs = new URLSearchParams({
      q: f.q,
      field: f.field,
      status: f.status,
      kind: f.kind,
      flagged: f.flagged,
      ignored: f.ignored,
      code: f.code,
      grp: f.grp,
      speaker: f.speaker,
      origin: f.origin,
      label: f.label,
      has_note: f.has_note,
      include_obsolete: f.include_obsolete,
      sort: f.sort,
      limit: f.limit,
      include_total: needTotal ? '1' : '0',
    });
    if (nav.cursor) {
      qs.set('cursor', nav.cursor);
      qs.set('direction', nav.direction);
    } else if (f.offset > 0) {
      qs.set('offset', String(f.offset));
    }
    const seq = ++loadSeq;
    const r = await api(`/p/${state.slug}/units?${qs}`);
    if (seq !== loadSeq) return;     // a newer request (search as you type) replaced this one
    if (!r.rows.length && (nav.cursor || f.offset > 0)) {
      nav = { cursor: '', direction: 'next', page: 1 };
      f.offset = 0;
      return load(true);
    }
    rows = r.rows;
    if (r.total !== null && r.total !== undefined) total = r.total;
    nextCursor = r.next_cursor || null;
    prevCursor = r.prev_cursor || null;
    if (!prevCursor) {
      nav.page = 1;
      f.offset = 0;
    } else {
      f.offset = Math.max(0, (nav.page - 1) * f.limit);
    }
    syncHash();
    info.textContent = `${fmt(total ?? rows.length)} strings${f.code ? ` · issue: ${f.code}` : ''}`;
    if (!rows.length) {
      const filtered = hasActiveFilters();
      tbody.replaceChildren(
        h('tr', { class: 'empty-row', 'data-purpose': 'strings-empty-state' },
          h('td', { colspan: '4' },
            h('div', { class: 'empty strings-empty' },
              h('div', { class: 'strings-empty-title' },
                filtered ? 'No strings match your current filters.' : 'No strings in this project yet.'),
              h('div', { class: 'small muted' },
                filtered
                  ? 'Try broadening your search query or clearing active filters.'
                  : 'Import source files to populate the translation queue.'),
              filtered
                ? h('button', {
                    type: 'button',
                    class: 'primary small',
                    style: { marginTop: '10px' },
                    onclick: clearAllFilters,
                  }, 'Clear filters')
                : null))),
      );
    } else {
      tbody.replaceChildren(...rows.map((u) => {
        const isChecked = selectAllMatching || checkedIds.has(u.id);
        const cb = h('input', {
          type: 'checkbox',
          checked: isChecked,
          'aria-label': `Select string ${u.uid}`,
          onclick: (e) => e.stopPropagation(),
          onchange: (e) => {
            if (e.target.checked) {
              checkedIds.add(u.id);
            } else {
              if (selectAllMatching) {
                selectAllMatching = false;
                checkedIds.clear();
                rows.forEach((row) => { if (row.id !== u.id) checkedIds.add(row.id); });
              } else {
                checkedIds.delete(u.id);
              }
            }
            updateSelectionUI();
          },
        });
        return h('tr', {
          class: `clickable${selected === u.id ? ' selected' : ''}${isChecked ? ' row-checked' : ''}${u.status === 'obsolete' ? ' row-obsolete' : ''}`,
          'data-unit-id': String(u.id),
          tabindex: '0',
          'aria-selected': selected === u.id ? 'true' : 'false',
          onclick: (e) => open(u.id, { triggerEl: e.currentTarget }),
          onkeydown: (e) => {
            if (e.target !== e.currentTarget && e.target.closest('input, button, a, select, textarea')) return;
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              open(u.id, { triggerEl: e.currentTarget });
            }
          },
        },
        h('td', { class: 'col-check', onclick: (e) => e.stopPropagation() }, cb),
        h('td', {},
          u.source_plural
            ? h('div', {},
                h('div', { class: 'cell-text' }, rich(u.source), ' / ', rich(u.source_plural)),
                h('div', { class: 'small muted plural-row-meta' }, 'plural'))
            : h('div', { class: 'cell-text' }, rich(u.source)),
          (u.labels && u.labels.length)
            ? h('div', { class: 'row-labels', 'data-purpose': 'row-labels' },
                u.labels.map((lbl) => h('span', { class: 'unit-label-chip' }, lbl)))
            : null),
        h('td', {}, u.target
          ? h('div', { class: 'cell-text' }, rich(u.target))
          : h('span', { class: 'muted small' }, u.ref ? 'ref: ' + u.ref.slice(0, 80) : '—')),
        h('td', {},
          pill(u.status),
          u.task_id
            ? h('div', { style: { marginTop: '3px' } },
                h('span', { class: 'pill locked', title: `Locked by open task ${u.task_id}` },
                  svgIcon('M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z', 11),
                  'Locked'))
            : null,
          u.previous_source
            ? h('div', { style: { marginTop: '3px' } }, h('span', { class: 'pill source-changed' }, 'source changed'))
            : null,
          u.flags.length
            ? h('div', { class: 'small', style: { color: u.flags.some((x) => x.level === 'error') ? 'var(--err)' : 'var(--warn)' } },
                `${u.flags.length} issue${u.flags.length > 1 ? 's' : ''}`)
            : null,
          u.risk
            ? h('div', { class: 'small muted', title: 'How likely this translation needs a change (0–100), from its warnings, failed attempts, earlier re-translations and length' }, `risk ${u.risk}`)
            : null));
      }));
    }
    updateSelectionUI();
    const pages = Math.max(1, Math.ceil((total ?? rows.length) / f.limit));
    pager.replaceChildren(
      h('span', { class: 'muted small' }, `Page ${nav.page} of ${fmt(pages)}`),
      h('button', {
        disabled: !prevCursor,
        onclick: () => {
          goToPage('prev', prevCursor).catch(fail);
        },
      }, '‹ Prev'),
      h('button', {
        disabled: !nextCursor,
        onclick: () => {
          goToPage('next', nextCursor).catch(fail);
        },
      }, 'Next ›'));
  }

  async function goToPage(direction, cursor, openPos = null, { force = false } = {}) {
    if (!cursor || navBusy) return;
    navBusy = true;
    try {
      if (!force) {
        if (!(await confirmDiscardEditor('Changing pages will discard them.'))) return;
        resetEditorDraft();
      }
      const page = direction === 'next' ? nav.page + 1 : Math.max(1, nav.page - 1);
      nav = { cursor, direction, page };
      f.offset = (page - 1) * f.limit;
      await load(false);
      if (openPos && rows.length) await open(rows[openPos === 'last' ? rows.length - 1 : 0].id, { force: true });
    } finally {
      navBusy = false;
    }
  }

  function editorBaselineSignature(unitLike) {
    const rawPlurals = (unitLike?.plural_forms && typeof unitLike.plural_forms === 'object')
      ? unitLike.plural_forms
      : {};
    const pluralEntries = Object.entries(rawPlurals)
      .map(([k, v]) => [String(k), String(v || '')])
      .filter(([, v]) => v !== '')
      .sort(([a], [b]) => a.localeCompare(b));
    const labels = [...(unitLike?.labels || [])].map(String).sort();
    const issues = [...(unitLike?.issues || [])]
      .map((x) => `${x?.level || ''}:${x?.code || ''}:${x?.msg || ''}`)
      .sort();
    const dismissed = [...(unitLike?.dismissed_issues || [])]
      .map((x) => `${x?.code || ''}:${x?.msg || ''}`)
      .sort();
    return JSON.stringify({
      target: String(unitLike?.target || ''),
      target_f: String(unitLike?.target_f || ''),
      plural_forms: pluralEntries,
      status: String(unitLike?.status || ''),
      labels,
      issues,
      dismissed_issues: dismissed,
      task_id: unitLike?.task_id ? String(unitLike.task_id) : '',
    });
  }

  async function refreshOpenEditor({ mode = 'bulk', expectedId = null } = {}) {
    const targetId = expectedId ?? selected;
    if (!targetId || targetId !== selected || !editor.isConnected) return false;
    if (!editor.querySelector('textarea.target') || !activeEditor || activeEditor.id !== targetId) return false;

    const startRenderSeq = editorRenderSeq;
    const reqSeq = ++editorRefreshSeq;
    const fresh = await api(`/p/${state.slug}/units/${targetId}`);
    if (
      reqSeq !== editorRefreshSeq
      || startRenderSeq !== editorRenderSeq
      || selected !== targetId
      || !editor.isConnected
      || !activeEditor
      || activeEditor.id !== targetId
    ) {
      return false;
    }

    if (mode === 'glossary') {
      activeEditor.updateGlossary(fresh.glossary || []);
      return true;
    }

    if (!editorDirtyCheck()) {
      renderEditor(fresh, { focusTarget: false });
      return true;
    }

    const baselineSig = editorBaselineSignature(activeEditor.getBaseline());
    const freshSig = editorBaselineSignature(fresh);
    if (freshSig !== baselineSig) {
      activeEditor.showStaleBanner(freshSig);
    }
    return true;
  }

  async function open(id, { force = false, triggerEl = null } = {}) {
    if (!force && id === selected && editor.querySelector('textarea.target')) {
      openDrawer(triggerEl);
      return false;
    }
    if (!force && !(await confirmDiscardEditor('Switching strings will discard them.'))) {
      return false;
    }
    selected = id;
    syncHash();
    [...tbody.children].forEach((tr, idx) => {
      const isSel = rows[idx]?.id === id;
      tr.classList.toggle('selected', isSel);
      if (tr.hasAttribute('aria-selected')) tr.setAttribute('aria-selected', isSel ? 'true' : 'false');
    });
    const openSeq = ++editorRenderSeq;
    const u = await api(`/p/${state.slug}/units/${id}`);
    if (openSeq !== editorRenderSeq || selected !== id || !editor.isConnected) return false;
    renderEditor(u);
    openDrawer(triggerEl);
    return true;
  }

  async function move(delta, opts = {}) {
    if (!rows.length || navBusy) return;
    const idx = rows.findIndex((r) => r.id === selected);
    if (idx === -1) {
      await open(delta > 0 ? rows[0].id : rows[rows.length - 1].id, opts);
      return;
    }
    const targetIdx = idx + delta;
    if (targetIdx >= 0 && targetIdx < rows.length) {
      await open(rows[targetIdx].id, opts);
      return;
    }
    if (delta > 0 && nextCursor) {
      await goToPage('next', nextCursor, 'first', opts);
    } else if (delta < 0 && prevCursor) {
      await goToPage('prev', prevCursor, 'last', opts);
    }
  }

  function renderEditor(u, { focusTarget = true } = {}) {
    cleanupSourceSelection?.();
    cleanupSourceSelection = null;
    const renderSeq = ++editorRenderSeq;
    const isLocked = Boolean(u.task_id);

    let origTarget = u.target || '';
    let origTargetF = u.target_f || '';
    let origNote = u.note || '';

    const isPlural = Boolean(u.source_plural);
    const pluralCats = isPlural
      ? ((u.plural_categories && u.plural_categories.length)
          ? u.plural_categories
          : [{ category: 'one', example: '1' }, { category: 'other', example: '0, 2+' }])
      : [];
    const primaryPluralCategory = isPlural
      ? (pluralCats.some((c) => c.category === 'one')
          ? 'one'
          : (pluralCats.some((c) => c.category === 'other') ? 'other' : pluralCats[0].category))
      : null;
    const draftForms = {};
    if (isPlural) {
      const existing = (u.plural_forms && typeof u.plural_forms === 'object') ? u.plural_forms : null;
      for (const c of pluralCats) {
        draftForms[c.category] = (existing && typeof existing[c.category] === 'string') ? existing[c.category] : '';
      }
      if (!existing && u.target) {
        draftForms[primaryPluralCategory] = u.target;
      }
    }
    const savedPluralForms = isPlural ? { ...draftForms } : {};
    let activeCat = isPlural ? pluralCats[0].category : null;

    function primaryDraftText() {
      if (!isPlural) return ta.value;
      if (draftForms[primaryPluralCategory] && draftForms[primaryPluralCategory].trim()) {
        return draftForms[primaryPluralCategory];
      }
      if (draftForms.other && draftForms.other.trim()) return draftForms.other;
      for (const c of pluralCats) {
        if (draftForms[c.category] && draftForms[c.category].trim()) return draftForms[c.category];
      }
      return '';
    }

    function hasAnyPluralDraft() {
      return isPlural && pluralCats.some((c) => (draftForms[c.category] || '').trim().length > 0);
    }

    function pluralPlaceholder(cat) {
      const def = pluralCats.find((c) => c.category === cat);
      const ex = def && def.example ? ` (${def.example})` : '';
      return `Translation for "${cat}"${ex} in ${i.target_lang}…`;
    }

    const ta = h('textarea', {
      class: 'target',
      value: isPlural ? (draftForms[activeCat] || '') : origTarget,
      readonly: isLocked,
      placeholder: isPlural
        ? pluralPlaceholder(activeCat)
        : (u.ref ? 'Reference: ' + u.ref : `Translation in ${i.target_lang}…`),
    });
    const taF = h('textarea', {
      value: origTargetF,
      readonly: isLocked,
      placeholder: 'Feminine form (only when the line must change for a female player character)',
      rows: 2,
    });
    const pluralPanelId = `plural-panel-${u.id}`;
    const pluralTabId = (cat) => `plural-tab-${u.id}-${cat}`;
    const pluralPanelEl = isPlural
      ? h('div', {
          id: pluralPanelId,
          role: 'tabpanel',
          'aria-labelledby': pluralTabId(activeCat),
        }, ta)
      : ta;
    const pluralTabButtons = new Map();

    function selectPluralTab(cat, { focusTab = false, focusTextarea = false } = {}) {
      if (!isPlural) return;
      draftForms[activeCat] = ta.value;
      activeCat = cat;
      ta.value = draftForms[activeCat] || '';
      ta.placeholder = pluralPlaceholder(activeCat);
      syncPluralTabs();
      updateLengthMeter();
      refreshIssues();
      if (focusTab) {
        pluralTabButtons.get(activeCat)?.btn.focus();
      } else if (focusTextarea) {
        ta.focus();
      }
    }

    const pluralTabsEl = isPlural
      ? h('div', { class: 'plural-tabs', role: 'tablist', 'aria-label': 'CLDR plural forms' },
          pluralCats.map((c, idx) => {
            const label = c.example ? `${c.category} (${c.example})` : c.category;
            const isSelected = c.category === activeCat;
            const dirtyDot = h('span', { class: 'plural-tab-dirty hidden', 'aria-hidden': 'true' });
            const statusDot = h('span', { class: 'plural-tab-status', 'aria-hidden': 'true' });
            const btn = h('button', {
              id: pluralTabId(c.category),
              type: 'button',
              role: 'tab',
              class: 'plural-tab',
              'data-plural': c.category,
              'aria-selected': String(isSelected),
              'aria-controls': pluralPanelId,
              tabindex: isSelected ? '0' : '-1',
              onclick: (e) => selectPluralTab(c.category, { focusTextarea: e.detail > 0 }),
              onkeydown: (e) => {
                let nextIdx = null;
                if (e.key === 'ArrowRight') nextIdx = (idx + 1) % pluralCats.length;
                else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + pluralCats.length) % pluralCats.length;
                else if (e.key === 'Home') nextIdx = 0;
                else if (e.key === 'End') nextIdx = pluralCats.length - 1;
                if (nextIdx !== null) {
                  e.preventDefault();
                  selectPluralTab(pluralCats[nextIdx].category, { focusTab: true });
                }
              },
            },
            h('span', { class: 'plural-tab-label' }, label),
            dirtyDot,
            statusDot);
            pluralTabButtons.set(c.category, { btn, dirtyDot, statusDot });
            return btn;
          }))
      : null;

    function syncPluralTabs() {
      if (!isPlural) return;
      for (const c of pluralCats) {
        const entry = pluralTabButtons.get(c.category);
        if (!entry) continue;
        const selectedTab = c.category === activeCat;
        const curVal = (selectedTab ? ta.value : draftForms[c.category]) || '';
        const filled = curVal.trim().length > 0;
        const isDirty = curVal !== (savedPluralForms[c.category] ?? '');
        entry.btn.classList.toggle('active', selectedTab);
        entry.btn.classList.toggle('is-dirty', isDirty);
        entry.btn.dataset.dirty = isDirty ? 'true' : 'false';
        entry.btn.setAttribute('aria-selected', String(selectedTab));
        entry.btn.setAttribute('tabindex', selectedTab ? '0' : '-1');
        if (isDirty) entry.btn.title = 'Unsaved edits in this plural form';
        else entry.btn.removeAttribute('title');
        entry.dirtyDot.classList.toggle('hidden', !isDirty);
        entry.statusDot.classList.toggle('filled', filled);
        entry.statusDot.textContent = filled ? '✓' : '';
      }
      pluralPanelEl.setAttribute('aria-labelledby', pluralTabId(activeCat));
    }
    syncPluralTabs();

    let activeTa = ta;
    ta.addEventListener('focus', () => { activeTa = ta; });
    taF.addEventListener('focus', () => { activeTa = taF; });

    const stripMarkupForLength = (text) => {
      const raw = text || '';
      if (!raw) return '';
      return raw.replace(tokenRegex(), ' ');
    };
    const lengthExp = Math.max(0.25, Number(i.length_expansion) || 1.0);
    const ratioLimit = (u.kind === 'name' ? 2.2 : 2.8) * lengthExp;
    const lengthCountsEl = h('span', { class: 'length-meter-counts' });
    const lengthStatusEl = h('span', { class: 'length-meter-status' });
    const lengthMeterEl = h('div', { class: 'length-meter', 'aria-live': 'polite' },
      lengthCountsEl,
      lengthStatusEl);

    // A plural form is compared with the source text that has the same number of things.
    const sourceForActiveForm = () => (isPlural && activeCat !== 'one' ? u.source_plural : u.source) || '';
    const updateLengthMeter = () => {
      const srcPlainLen = stripMarkupForLength(sourceForActiveForm()).length;
      const tgtPlainLen = stripMarkupForLength(ta.value).length;
      const hasTarget = ta.value.trim().length > 0;
      const ratio = srcPlainLen > 0 ? tgtPlainLen / srcPlainLen : null;
      const ratioText = (hasTarget && ratio !== null) ? ` · ${ratio.toFixed(1)}×` : '';
      lengthCountsEl.textContent = `${tgtPlainLen} / ${srcPlainLen} chars${ratioText}`;

      const tooLong = hasTarget && srcPlainLen >= 8 && tgtPlainLen > ratioLimit * srcPlainLen + 15;
      const tooShort = hasTarget && u.kind !== 'book' && srcPlainLen >= 20 && tgtPlainLen < 0.35 * lengthExp * srcPlainLen;
      const isWarn = tooLong || tooShort;
      lengthMeterEl.classList.toggle('is-warn', isWarn);
      lengthMeterEl.classList.toggle('is-ok', hasTarget && !isWarn);
      if (tooLong) {
        lengthStatusEl.textContent = '⚠ Too long (QA limit)';
      } else if (tooShort) {
        lengthStatusEl.textContent = '⚠ Too short (QA limit)';
      } else if (hasTarget) {
        lengthStatusEl.textContent = 'Within QA limit';
      } else {
        lengthStatusEl.textContent = '';
      }
    };
    updateLengthMeter();

    const aiSuggestWrap = h('div', { class: 'ai-suggest-slot' });
    const issuesEl = h('div', { class: 'issues' });
    let currentLabels = [...(u.labels || [])];
    const editorLabelsEl = h('div', { class: 'editor-labels', 'data-purpose': 'editor-labels' });
    const labelInput = h('input', {
      type: 'text',
      class: 'label-add-input',
      placeholder: '+ Add label',
      maxlength: '48',
      autocomplete: 'off',
      'aria-label': 'Add label',
    });
    const labelSuggestEl = h('span', { class: 'label-suggestions', 'data-purpose': 'label-suggestions' });

    function syncRowLabels(unitId, nextLabels) {
      const idx = rows.findIndex((row) => row.id === unitId);
      if (idx < 0) return;
      rows[idx].labels = [...nextLabels];
      const tr = tbody.children[idx];
      if (!tr) return;
      const sourceTd = tr.children[1];
      if (!sourceTd) return;
      const existingWrap = sourceTd.querySelector('.row-labels');
      if (nextLabels.length) {
        const nextWrap = h('div', { class: 'row-labels', 'data-purpose': 'row-labels' },
          nextLabels.map((lbl) => h('span', { class: 'unit-label-chip' }, lbl)));
        if (existingWrap) existingWrap.replaceWith(nextWrap);
        else sourceTd.append(nextWrap);
      } else if (existingWrap) {
        existingWrap.remove();
      }
    }

    function renderLabelSuggestions() {
      const qVal = labelInput.value.trim().toLowerCase();
      const matches = labelFacets
        .filter((x) => !currentLabels.includes(x.value) && (!qVal || x.value.toLowerCase().includes(qVal)))
        .slice(0, 4);
      labelSuggestEl.replaceChildren(...matches.map((x) => h('button', {
        type: 'button',
        class: 'label-suggest-btn',
        title: `Attach label "${x.value}" (${fmt(x.count)} strings)`,
        onclick: () => attachLabel(x.value),
      }, `+ ${x.value}`)));
    }

    async function attachLabel(raw) {
      if (typeof raw !== 'string') return;
      if (raw.includes(',')) {
        toast('Labels cannot contain commas.', 'warn');
        return;
      }
      const norm = raw.trim().replace(/\s+/g, ' ');
      if (!norm) return;
      if (norm.length > 48) {
        toast('Labels must be 48 characters or fewer.', 'warn');
        return;
      }
      if (currentLabels.includes(norm)) {
        labelInput.value = '';
        renderLabelSuggestions();
        return;
      }
      labelInput.disabled = true;
      try {
        const res = await api(`/p/${state.slug}/units/${u.id}/labels`, {
          method: 'POST',
          body: { label: norm },
        });
        currentLabels = res.labels || [];
        labelInput.value = '';
        renderEditorLabels();
        syncRowLabels(u.id, currentLabels);
        loadFacets(true).catch(() => {});
      } catch (e) {
        fail(e);
      } finally {
        labelInput.disabled = false;
        labelInput.focus();
      }
    }

    async function detachLabel(lbl, btn) {
      if (btn) btn.disabled = true;
      try {
        const res = await api(`/p/${state.slug}/units/${u.id}/labels?label=${encodeURIComponent(lbl)}`, {
          method: 'DELETE',
        });
        currentLabels = res.labels || [];
        renderEditorLabels();
        syncRowLabels(u.id, currentLabels);
        loadFacets(true).catch(() => {});
        if (f.label && f.label === lbl) {
          load(true).catch(fail);
        }
      } catch (e) {
        fail(e);
        if (btn) btn.disabled = false;
      }
    }

    function renderEditorLabels() {
      const chips = currentLabels.map((lbl) => h('span', { class: 'unit-label-chip is-removable' },
        h('span', {}, lbl),
        h('button', {
          type: 'button',
          'aria-label': `Remove label ${lbl}`,
          onclick: (e) => detachLabel(lbl, e.currentTarget),
        }, '×')));
      editorLabelsEl.replaceChildren(
        ...chips,
        h('div', { class: 'label-add-wrap' }, labelInput, labelSuggestEl),
      );
      renderLabelSuggestions();
    }

    labelInput.addEventListener('input', renderLabelSuggestions);
    labelInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        attachLabel(labelInput.value);
      }
    });
    onFacetsUpdated = () => {
      if (editorLabelsEl.isConnected) renderLabelSuggestions();
    };
    renderEditorLabels();

    const note = h('input', { value: origNote, readonly: isLocked, placeholder: 'Note for yourself / reviewers' });
    const unsavedBadge = h('span', {
      class: 'pill unsaved-badge hidden',
      'data-purpose': 'unsaved-badge',
    }, 'Unsaved changes');

    const pluralState = () => JSON.stringify(pluralCats.map((c) => (c.category === activeCat ? ta.value : draftForms[c.category]) || ''));
    let origPlurals = isPlural ? pluralState() : '';
    const isEditorDirty = () => (isPlural ? pluralState() !== origPlurals : ta.value !== origTarget) || taF.value !== origTargetF || note.value !== origNote;
    const syncDirtyUI = () => {
      unsavedBadge.classList.toggle('hidden', !isEditorDirty());
      updateLengthMeter();
    };
    editorDirtyCheck = isEditorDirty;
    resetEditorDraft = () => {
      if (isPlural) {
        JSON.parse(origPlurals).forEach((text, n) => { draftForms[pluralCats[n].category] = text; });
        ta.value = draftForms[activeCat] || '';
        syncPluralTabs();
      } else {
        ta.value = origTarget;
      }
      taF.value = origTargetF;
      note.value = origNote;
      syncDirtyUI();
      refreshIssues();
    };
    ta.addEventListener('input', syncDirtyUI);
    taF.addEventListener('input', syncDirtyUI);
    note.addEventListener('input', syncDirtyUI);

    let ignoredOpen = true;
    let currentIssues = u.issues || [];
    let baselineIssues = [...currentIssues];
    let currentDismissed = u.dismissed_issues || [];
    let baselineDismissed = [...currentDismissed];

    async function dismissWarning(code, btn) {
      if (btn) btn.disabled = true;
      try {
        const res = await api(`/p/${state.slug}/units/${u.id}/dismissals`, {
          method: 'POST',
          body: { code },
        });
        baselineIssues = [...(res.issues || [])];
        baselineDismissed = [...(res.dismissed_issues || [])];
        showIssues(res.issues || [], res.dismissed_issues || []);
        toast(`Ignored "${code}" warning.`, 'ok', {
          action: {
            label: 'Undo',
            onClick: async () => {
              await restoreWarning(code);
            },
          },
        });
        await load(false);
      } catch (e) {
        fail(e);
        if (btn) btn.disabled = false;
      }
    }

    async function restoreWarning(code, btn) {
      if (btn) btn.disabled = true;
      try {
        const res = await api(`/p/${state.slug}/units/${u.id}/dismissals?code=${encodeURIComponent(code)}`, {
          method: 'DELETE',
        });
        baselineIssues = [...(res.issues || [])];
        baselineDismissed = [...(res.dismissed_issues || [])];
        showIssues(res.issues || [], res.dismissed_issues || []);
        toast(`Restored "${code}" warning.`, 'ok');
        await load(false);
      } catch (e) {
        fail(e);
        if (btn) btn.disabled = false;
      }
    }

    const showIssues = (list, dismissed = currentDismissed) => {
      currentIssues = list || [];
      currentDismissed = dismissed || [];
      const savedTarget = (u.target || '').trim();
      const translationMatchesSaved = (isPlural
        ? pluralState() === origPlurals
        : ta.value.trim() === savedTarget) && taF.value === origTargetF;
      const canDismissSaved = Boolean(savedTarget) && translationMatchesSaved && !u.task_id;
      const hasWarnings = currentIssues.some((x) => x.level === 'warning');
      const blockedByUnsaved = hasWarnings && Boolean(savedTarget) && !u.task_id && !translationMatchesSaved;
      const children = [];

      if (currentIssues.length) {
        children.push(h('div', { class: 'issues-head' },
          h('span', {}, `QA issues (${currentIssues.length})`),
          blockedByUnsaved
            ? h('span', { class: 'issues-dismiss-hint', 'data-purpose': 'issues-unsaved-hint' }, 'Save changes to ignore warnings')
            : null));
        for (const x of currentIssues) {
          const isWarn = x.level === 'warning';
          const ignoreBtn = (isWarn && canDismissSaved)
            ? h('button', {
                type: 'button',
                class: 'issue-ignore-btn',
                title: 'Ignore this warning for the current translation',
                onclick: (e) => dismissWarning(x.code, e.currentTarget),
              }, 'Ignore')
            : null;
          children.push(h('div', { class: `issue ${x.level}`, 'data-code': x.code },
            h('div', { class: 'issue-main' },
              h('span', { class: 'issue-icon', 'aria-hidden': 'true' }, isWarn ? '⚠' : '✕'),
              h('span', { class: 'issue-msg' }, x.msg)),
            ignoreBtn));
        }
      } else if (isPlural ? hasAnyPluralDraft() : ta.value) {
        children.push(h('div', { class: 'issue ok' }, 'No problems found.'));
      }

      if (currentDismissed.length) {
        const listWrap = h('div', {
          class: 'ignored-list',
          style: { display: ignoredOpen ? '' : 'none' },
        }, currentDismissed.map((x) => h('div', { class: 'ignored-item', 'data-code': x.code },
          h('span', { class: 'ignored-item-msg' }, `${x.msg} (${x.code})`),
          h('button', {
            type: 'button',
            class: 'ignored-restore-btn',
            onclick: (e) => restoreWarning(x.code, e.currentTarget),
          }, 'Restore'))));

        const toggleBtn = h('button', {
          type: 'button',
          class: 'ignored-toggle',
          'aria-expanded': String(ignoredOpen),
          onclick: () => {
            ignoredOpen = !ignoredOpen;
            toggleBtn.textContent = `Ignored warnings (${currentDismissed.length}) ${ignoredOpen ? '▾' : '▸'}`;
            toggleBtn.setAttribute('aria-expanded', String(ignoredOpen));
            listWrap.style.display = ignoredOpen ? '' : 'none';
          },
        }, `Ignored warnings (${currentDismissed.length}) ${ignoredOpen ? '▾' : '▸'}`);

        children.push(h('div', { class: 'ignored-section', 'data-purpose': 'ignored-warnings' },
          toggleBtn,
          listWrap));
      }

      issuesEl.replaceChildren(...children);
    };
    const refreshIssues = () => showIssues(currentIssues, currentDismissed);
    showIssues(u.issues || [], u.dismissed_issues || []);
    let t;
    const validate = () => {
      clearTimeout(t);
      t = setTimeout(async () => {
        if (isPlural) {
          draftForms[activeCat] = ta.value;
          if (!hasAnyPluralDraft()) return showIssues([], []);
          try {
            const res = await api(`/p/${state.slug}/units/${u.id}/validate`, {
              method: 'POST',
              body: { target: primaryDraftText(), plural_forms: { ...draftForms }, target_f: taF.value },
            });
            showIssues(res.issues || [], res.dismissed_issues || []);
          } catch (e) { fail(e); }
          return;
        }
        if (!ta.value.trim()) return showIssues([], []);
        try {
          const res = await api(`/p/${state.slug}/units/${u.id}/validate`, {
            method: 'POST',
            body: { target: ta.value, target_f: taF.value },
          });
          showIssues(res.issues || [], res.dismissed_issues || []);
        } catch (e) { fail(e); }
      }, 350);
    };
    ta.addEventListener('input', () => {
      if (isPlural) {
        draftForms[activeCat] = ta.value;
        syncPluralTabs();
      }
      refreshIssues();
      validate();
    });
    taF.addEventListener('input', () => {
      refreshIssues();
      validate();
    });

    const isTargetDirty = () => (isPlural
      ? ta.value !== (JSON.parse(origPlurals)[pluralCats.findIndex((c) => c.category === activeCat)] || '')
      : ta.value !== origTarget);
    const isAnyTargetDirty = () => (isPlural ? pluralState() !== origPlurals : ta.value !== origTarget) || taF.value !== origTargetF;

    function afterTextChange() {
      if (isPlural) {
        draftForms[activeCat] = ta.value;
        syncPluralTabs();
      }
      syncDirtyUI();
      refreshIssues();
      validate();
    }

    function insertAtCursor(text) {
      const str = String(text ?? '');
      if (!str || isLocked) return;
      const el = activeTa.isConnected ? activeTa : ta;
      const start = el.selectionStart ?? el.value.length;
      const end = el.selectionEnd ?? start;
      el.value = el.value.slice(0, start) + str + el.value.slice(end);
      el.selectionStart = el.selectionEnd = start + str.length;
      el.focus();
      afterTextChange();
    }

    async function confirmReplaceTarget({ title, message, confirmLabel = 'Replace' }) {
      return confirmDialog({
        title,
        message,
        confirmLabel,
        danger: true,
      });
    }

    async function replaceTarget(newText, { title, message, confirmLabel = 'Replace' }) {
      if (isLocked) return false;
      const next = String(newText ?? '');
      if (ta.value !== next && isTargetDirty()) {
        const ok = await confirmReplaceTarget({ title, message, confirmLabel });
        if (!ok) return false;
      }
      ta.value = next;
      ta.focus();
      afterTextChange();
      return true;
    }

    const sourceBlock = h('div', { class: isPlural ? 'plural-source-card' : 'text-block' });
    let lastSelectedPhrase = '';

    function getSelectedSourcePhrase() {
      const sel = window.getSelection?.();
      if (!sel || sel.isCollapsed) return '';
      if (!sourceBlock.contains(sel.anchorNode) || !sourceBlock.contains(sel.focusNode)) return '';
      const phrase = sel.toString().replace(/\s+/g, ' ').trim();
      return phrase.length > 120 ? phrase.slice(0, 120).trim() : phrase;
    }

    function getSelectedEditorPhrase() {
      if (document.activeElement === ta && ta.selectionStart !== ta.selectionEnd) {
        const phrase = ta.value.slice(ta.selectionStart, ta.selectionEnd).replace(/\s+/g, ' ').trim();
        if (phrase) return phrase.length > 120 ? phrase.slice(0, 120).trim() : phrase;
      }
      const sel = window.getSelection?.();
      if (sel && !sel.isCollapsed && editor.contains(sel.anchorNode) && editor.contains(sel.focusNode)) {
        const phrase = sel.toString().replace(/\s+/g, ' ').trim();
        if (phrase) return phrase.length > 120 ? phrase.slice(0, 120).trim() : phrase;
      }
      return '';
    }

    function openEditorAddTerm(explicitTerm = '') {
      const phrase = (explicitTerm || getSelectedSourcePhrase() || '').trim();
      openAddTermModal({
        term: phrase,
        onAdded: () => refreshOpenEditor({ mode: 'glossary', expectedId: u.id }).catch(fail),
      });
    }

    const selectionGlossaryBtn = h('button', {
      type: 'button',
      class: 'source-glossary-btn hidden',
      title: 'Add highlighted phrase to glossary (Ctrl/Cmd+Shift+G)',
      onmousedown: (e) => e.preventDefault(),
      onclick: () => {
        const phrase = getSelectedSourcePhrase() || lastSelectedPhrase;
        selectionGlossaryBtn.classList.add('hidden');
        openEditorAddTerm(phrase);
      },
    }, '+ Add to glossary (Ctrl/Cmd+Shift+G)');

    const syncSourceSelection = () => {
      if (!sourceBlock.isConnected) return;
      const phrase = getSelectedSourcePhrase();
      lastSelectedPhrase = phrase;
      selectionGlossaryBtn.classList.toggle('hidden', !phrase);
    };
    sourceBlock.addEventListener('mouseup', syncSourceSelection);
    sourceBlock.addEventListener('keyup', syncSourceSelection);
    document.addEventListener('selectionchange', syncSourceSelection);
    cleanupSourceSelection = () => {
      document.removeEventListener('selectionchange', syncSourceSelection);
    };

    let aiLoading = false;
    const suggestBtn = h('button', {
      type: 'button',
      class: 'ai-suggest-btn',
      disabled: isLocked,
      title: isLocked ? `Locked by open task ${u.task_id}` : 'Request an AI translation suggestion for this string (Alt+A)',
      onclick: () => requestAiSuggestion(),
    }, 'Suggest with AI');

    function renderAiSuggestionCard(res) {
      const resIssues = res.issues || [];
      const errCount = resIssues.filter((x) => x.level === 'error').length;
      const warnCount = resIssues.filter((x) => x.level !== 'error').length;
      const statusBadge = errCount
        ? h('span', { class: 'pill error' }, `${errCount} error${errCount === 1 ? '' : 's'}`)
        : warnCount
          ? h('span', { class: 'pill translated' }, `${warnCount} warning${warnCount === 1 ? '' : 's'}`)
          : h('span', { class: 'pill approved' }, 'No problems found.');

      const card = h('div', { class: 'ai-suggestion-card', 'data-purpose': 'ai-suggestion-card' },
        h('div', { class: 'ai-suggestion-head' },
          h('span', { class: 'ai-suggestion-title' }, `AI suggestion · ${res.model}`),
          statusBadge),
        h('div', { class: 'ai-suggestion-text' }, rich(res.plural_forms ? Object.values(res.plural_forms).join(' ¦ ') : res.suggestion)),
        resIssues.length
          ? h('div', { class: 'issues ai-suggestion-issues' },
              resIssues.map((x) => h('div', { class: `issue ${x.level} small` }, x.msg)))
          : null,
        h('div', { class: 'row ai-suggestion-actions' },
          h('button', {
            type: 'button',
            class: 'primary small',
            onclick: async () => {
              if (isLocked) return;
              const incomingForms = isPlural ? (res.plural_forms || { [activeCat]: String(res.suggestion ?? '') }) : null;
              const nextText = isPlural ? '' : String(res.suggestion ?? '');
              let differs;
              let dirty;
              if (isPlural) {
                const currentState = pluralState();
                const nextForms = { ...draftForms, [activeCat]: ta.value, ...incomingForms };
                const nextState = JSON.stringify(pluralCats.map((c) => nextForms[c.category] || ''));
                differs = nextState !== currentState;
                dirty = currentState !== origPlurals || isAnyTargetDirty();
              } else {
                differs = ta.value !== nextText;
                dirty = isAnyTargetDirty();
              }
              if (differs && dirty) {
                const ok = await confirmDialog({
                  title: 'Replace unsaved edits?',
                  message: 'You have unsaved changes in the translation box. Applying this AI suggestion will replace your current draft.',
                  confirmLabel: 'Apply suggestion',
                  danger: true,
                });
                if (!ok || !ta.isConnected) return;
              }
              if (isPlural) {
                Object.assign(draftForms, incomingForms);
                ta.value = draftForms[activeCat] || '';
                syncPluralTabs();
              } else {
                ta.value = nextText;
              }
              if (res.suggestion_f && !taF.value) taF.value = res.suggestion_f;
              syncDirtyUI();
              fill(aiSuggestWrap);
              showIssues(resIssues);
              validate();
              ta.focus();
            },
          }, 'Apply'),
          h('button', {
            type: 'button',
            class: 'ghost small',
            onclick: () => fill(aiSuggestWrap),
          }, 'Dismiss')));
      fill(aiSuggestWrap, card);
    }

    async function requestAiSuggestion() {
      if (isLocked || aiLoading) return;
      const reqUid = u.id;
      aiLoading = true;
      suggestBtn.disabled = true;
      suggestBtn.textContent = 'Suggesting…';
      try {
        const res = await api(`/p/${state.slug}/units/${reqUid}/suggest`, { method: 'POST' });
        if (selected !== reqUid || renderSeq !== editorRenderSeq || !editor.isConnected) return;
        renderAiSuggestionCard(res);
      } catch (e) {
        if (selected === reqUid && renderSeq === editorRenderSeq && editor.isConnected) {
          fail(e);
        }
      } finally {
        aiLoading = false;
        if (selected === reqUid && renderSeq === editorRenderSeq && editor.isConnected) {
          suggestBtn.disabled = false;
          suggestBtn.textContent = 'Suggest with AI';
        }
      }
    }

    let openConcordanceFromShortcut = () => {};

    activeEditorActions = {
      saveAndApprove: () => save(true),
      saveDraft: () => save(undefined),
      suggest: requestAiSuggestion,
      addTerm: () => openEditorAddTerm(),
      concordance: () => openConcordanceFromShortcut(),
    };

    async function save(approve, force = false) {
      if (isLocked) return;
      try {
        if (isPlural) draftForms[activeCat] = ta.value;
        const payload = isPlural
          ? { target: primaryDraftText(), plural_forms: { ...draftForms }, target_f: taF.value, approve, note: note.value, force }
          : { target: ta.value, target_f: taF.value, approve, note: note.value, force };
        const r = await api(`/p/${state.slug}/units/${u.id}`, {
          method: 'PUT',
          body: payload,
        });
        if (!r.ok) {
          showIssues(r.issues);
          if (await confirmDialog({
            title: 'Save translation with errors?',
            message: 'This translation has errors (see the list). Save it anyway?',
            confirmLabel: 'Save anyway',
            danger: true,
          })) return save(approve, true);
          return;
        }
        const savedId = u.id;
        origTarget = primaryDraftText();
        if (isPlural) {
          origPlurals = pluralState();
          Object.assign(savedPluralForms, draftForms);
          syncPluralTabs();
        }
        origTargetF = taF.value;
        origNote = note.value;
        u.target = origTarget;
        if (isPlural) u.plural_forms = { ...draftForms };
        u.target_f = taF.value;
        u.note = note.value;
        syncDirtyUI();
        refreshIssues();
        const msg = `Saved${r.propagated ? ` (+${r.propagated} identical strings)` : ''}.`;
        const toastOpts = r.history_id
          ? {
              action: {
                label: 'Undo',
                onClick: async () => {
                  try {
                    const res = await api(`/p/${state.slug}/units/${savedId}/history/${r.history_id}/restore`, {
                      method: 'POST',
                      body: { revert_batch: true },
                    });
                    const parts = [];
                    if (res.reverted_twins > 0) {
                      parts.push(`and ${res.reverted_twins} identical ${res.reverted_twins === 1 ? 'string' : 'strings'}`);
                    }
                    if (res.skipped_locked_twins > 0) {
                      parts.push(`${res.skipped_locked_twins} locked ${res.skipped_locked_twins === 1 ? 'copy' : 'copies'} skipped`);
                    }
                    const suffix = parts.length ? ` (${parts.join('; ')})` : '';
                    toast(`Restored previous version${suffix}.`, res.skipped_locked_twins > 0 ? 'warn' : 'ok');
                    await load();
                    await open(savedId, { force: true });
                  } catch (e) { fail(e); }
                },
              },
            }
          : null;
        toast(msg, 'ok', toastOpts);
        if (approve) {
          const prevIdx = rows.findIndex((row) => row.id === u.id);
          const nextNeighborId = prevIdx >= 0 && prevIdx + 1 < rows.length ? rows[prevIdx + 1].id : null;
          const prevNextCursor = nextCursor;
          await load();
          if (nextNeighborId && rows.some((row) => row.id === nextNeighborId)) {
            await open(nextNeighborId, { force: true });
          } else if (rows.some((row) => row.id === u.id)) {
            await move(1, { force: true });
          } else if (rows.length > 0) {
            if (prevIdx >= 0 && prevIdx < rows.length) {
              await open(rows[prevIdx].id, { force: true });
            } else if (nextCursor) {
              await goToPage('next', nextCursor, 'first', { force: true });
            } else {
              await open(rows[rows.length - 1].id, { force: true });
            }
          } else if (prevNextCursor) {
            await goToPage('next', prevNextCursor, 'first', { force: true });
          } else {
            selected = null;
            activeEditorActions = null;
            syncHash();
            fill(editor, h('div', { class: 'empty' }, 'Select a string to edit it.'));
          }
        } else {
          await load();
          await open(savedId, { force: true });
        }
      } catch (e) { fail(e); }
    }

    async function act(action, { force = false } = {}) {
      if (isLocked && action !== 'dismiss_diff') return;
      if (!force && !(await confirmDiscardEditor('This action will discard them.'))) return;
      try {
        await api(`/p/${state.slug}/units/${u.id}`, { method: 'PUT', body: { action } });
        await load();
        open(u.id, { force: true });
      } catch (e) { fail(e); }
    }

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
          const rowStatus = x.status || 'translated';
          const isCurrent = (x.target || '') === (u.target || '')
            && (x.target_f || '') === (u.target_f || '')
            && rowStatus === u.status;
          const tm = formatHistoryTime(x.at);
          const meta = h('div', { class: 'history-row-meta' },
            h('span', {
              class: `small ${isCurrent ? 'history-time-current' : 'muted'}`,
              title: tm.title,
            }, `${tm.label} · ${x.origin || 'unknown'}`),
            x.status ? pill(x.status) : null,
            x.target_f
              ? h('span', { class: 'history-badge history-badge-fem', title: `Feminine variant: ${x.target_f}` }, 'Fem')
              : null,
            x.batch_twins > 0
              ? h('span', {
                  class: 'history-badge history-badge-twins',
                  title: `Saved together with ${x.batch_twins} identical ${x.batch_twins === 1 ? 'string' : 'strings'}`,
                }, `+${x.batch_twins} ${x.batch_twins === 1 ? 'twin' : 'twins'}`)
              : null);

          let rightEl;
          if (isCurrent) {
            rightEl = h('span', { class: 'history-current-badge' }, 'Current');
          } else {
            const restoreBtn = h('button', {
              type: 'button',
              class: 'small history-restore',
              disabled: isLocked,
              onclick: async () => {
                if (isEditorDirty()) {
                  const ok = await confirmDialog({
                    title: 'Discard unsaved changes?',
                    message: 'You have unsaved edits to this translation. Restoring this version will replace your current draft.',
                    confirmLabel: 'Restore version',
                    cancelLabel: 'Stay on string',
                    danger: true,
                  });
                  if (!ok) return;
                }
                restoreBtn.disabled = true;
                try {
                  const res = await api(`/p/${state.slug}/units/${u.id}/history/${x.id}/restore`, {
                    method: 'POST',
                    body: { revert_batch: false },
                  });
                  const restoreUnitId = u.id;
                  const restoreToastOpts = res.undo_history_id
                    ? {
                        action: {
                          label: 'Undo',
                          onClick: async () => {
                            try {
                              await api(`/p/${state.slug}/units/${restoreUnitId}/history/${res.undo_history_id}/restore`, {
                                method: 'POST',
                                body: { revert_batch: false },
                              });
                              toast('Restored previous version.', 'ok');
                              await load();
                              await open(restoreUnitId, { force: true });
                            } catch (e) { fail(e); }
                          },
                        },
                      }
                    : null;
                  toast('Restored previous version.', 'ok', restoreToastOpts);
                  await load();
                  await open(u.id, { force: true });
                } catch (e) {
                  fail(e);
                  restoreBtn.disabled = false;
                }
              },
            }, 'Restore');
            rightEl = restoreBtn;
          }

          const hasFemDiff = showDiff && (x.target_f || '') !== (u.target_f || '');
          const textBody = (!isCurrent || showDiff)
            ? h('div', { class: 'history-text' },
                x.target
                  ? (showDiff ? renderDiff(x.target || '', u.target || '') : x.target)
                  : h('span', { class: 'muted', style: { fontStyle: 'italic' } }, '(untranslated)'))
            : null;
          const femBody = hasFemDiff
            ? h('div', { class: 'history-text history-text-fem' },
                h('span', { class: 'small muted' }, 'Fem: '),
                renderDiff(x.target_f || '', u.target_f || ''))
            : null;

          return h('div', { class: `history-row${isCurrent ? ' history-row-current' : ''}` },
            h('div', { class: 'history-row-head' }, meta, rightEl),
            textBody,
            femBody);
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

    let showSourceDiff = Boolean(u.previous_source);
    const tokenClick = isLocked ? null : { onTokenClick: insertAtCursor };
    const renderSourceBlock = () => {
      lastSelectedPhrase = '';
      selectionGlossaryBtn.classList.add('hidden');
      const singularContent = showSourceDiff && u.previous_source
        ? renderDiff(u.previous_source, u.source)
        : rich(u.source, undefined, tokenClick);
      if (isPlural) {
        fill(sourceBlock,
          h('div', { class: 'plural-source-row' },
            h('span', { class: 'plural-source-label' }, 'Singular'),
            h('div', { class: 'plural-source-text' }, singularContent)),
          h('div', { class: 'plural-source-row' },
            h('span', { class: 'plural-source-label' }, 'Plural'),
            h('div', { class: 'plural-source-text' }, rich(u.source_plural, undefined, tokenClick))));
      } else {
        fill(sourceBlock, singularContent);
      }
    };
    renderSourceBlock();
    function buildConcordance() {
      const CONC_FIELDS = [
        ['both', 'Both'],
        ['source', 'Source'],
        ['target', 'Translation'],
      ];
      const arrow = h('span', { class: 'history-arrow' }, concordanceOpen ? '▼' : '▶');
      const titleLabel = h('span', {});
      const bodyEl = h('div', { class: 'concordance-body' });
      const listEl = h('div', { class: 'concordance-list', 'data-purpose': 'concordance-results' });

      const concInput = h('input', {
        type: 'text',
        value: concordanceQuery,
        placeholder: 'Search phrase…',
        'aria-label': 'Concordance search query',
      });
      const concFieldSel = select(CONC_FIELDS, concordanceField, {
        'aria-label': 'Concordance search scope',
      });
      const concTranslatedCb = h('input', {
        type: 'checkbox',
        checked: concordanceTranslatedOnly,
      });
      const concSearchBtn = h('button', {
        type: 'button',
        class: 'small',
      }, 'Search');

      function updateHeader() {
        const visibleCount = concordanceRows.filter((r) => r.id !== u.id).length;
        if (concordanceSearched && concordanceQuery.trim()) {
          titleLabel.textContent = `Concordance (${visibleCount}${concordanceHasMore ? '+' : ''})`;
        } else {
          titleLabel.textContent = 'Concordance';
        }
      }

      function setOpen(nextOpen) {
        concordanceOpen = Boolean(nextOpen);
        arrow.textContent = concordanceOpen ? '▼' : '▶';
        toggleBtn.setAttribute('aria-expanded', String(concordanceOpen));
        bodyEl.style.display = concordanceOpen ? '' : 'none';
      }

      const toggleBtn = h('button', {
        type: 'button',
        class: 'concordance-toggle-btn',
        'aria-expanded': String(concordanceOpen),
        onclick: () => {
          setOpen(!concordanceOpen);
          if (concordanceOpen) concInput.focus();
        },
      }, arrow, titleLabel);

      async function copyText(text) {
        if (!text) return;
        try {
          if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(text);
          } else {
            const tmp = h('textarea', { value: text, style: { position: 'fixed', opacity: '0' } });
            document.body.append(tmp);
            tmp.select();
            document.execCommand('copy');
            tmp.remove();
          }
          toast('Copied to clipboard.', 'ok');
        } catch (e) {
          fail(e);
        }
      }

      function renderResults({ loading = false, error = '' } = {}) {
        updateHeader();
        if (loading) {
          fill(listEl, h('div', { class: 'concordance-empty' }, 'Searching…'));
          return;
        }
        if (error) {
          fill(listEl, h('div', { class: 'concordance-empty' }, error));
          return;
        }
        const trimmed = concordanceQuery.trim();
        if (!trimmed || !concordanceSearched) {
          fill(listEl, h('div', { class: 'concordance-empty' }, 'Search any word or phrase across the project, or press Ctrl/Cmd+G with text selected.'));
          return;
        }
        const visibleRows = concordanceRows.filter((r) => r.id !== u.id);
        if (!visibleRows.length) {
          fill(listEl, h('div', { class: 'concordance-empty' }, 'No matching lines found.'));
          return;
        }
        const nodes = visibleRows.map((hit) => {
          const insertText = hit.target || hit.source || '';
          const metaLabel = `${i.kind_labels[hit.kind] || hit.kind}${hit.speaker ? ' · ' + hit.speaker : ''} · ${hit.uid}`;
          const showSourceHighlight = concordanceField === 'both' || concordanceField === 'source';
          const showTargetHighlight = concordanceField === 'both' || concordanceField === 'target';
          return h('div', { class: 'concordance-row' },
            h('div', { class: 'concordance-row-head' },
              h('div', { class: 'concordance-row-meta' },
                pill(hit.status),
                h('span', { class: 'small muted' }, metaLabel)),
              h('div', { class: 'concordance-row-actions' },
                h('button', {
                  type: 'button',
                  class: 'small',
                  disabled: isLocked || !insertText,
                  title: hit.target ? 'Insert translation into editor' : 'Insert source text into editor',
                  onclick: () => insertAtCursor(insertText),
                }, 'Insert'),
                h('button', {
                  type: 'button',
                  class: 'small',
                  disabled: !insertText,
                  title: 'Copy text to clipboard',
                  onclick: () => copyText(insertText),
                }, 'Copy'))),
            h('div', { class: 'concordance-source' },
              showSourceHighlight ? highlightConcordanceText(hit.source, trimmed) : hit.source),
            h('div', { class: 'concordance-target' },
              hit.target
                ? (showTargetHighlight ? highlightConcordanceText(hit.target, trimmed) : hit.target)
                : h('span', { class: 'muted', style: { fontStyle: 'italic' } }, '(untranslated)')));
        });
        if (concordanceHasMore) {
          nodes.push(h('div', { class: 'concordance-more' }, `Showing first ${visibleRows.length} matches — narrow your query to see more.`));
        }
        fill(listEl, nodes);
      }

      async function runConcordanceSearch() {
        concordanceQuery = concInput.value;
        concordanceField = concFieldSel.value;
        concordanceTranslatedOnly = concTranslatedCb.checked;
        const trimmed = concordanceQuery.trim();
        const reqId = ++concordanceReqSeq;
        if (!trimmed) {
          concordanceRows = [];
          concordanceHasMore = false;
          concordanceSearched = false;
          renderResults();
          return;
        }
        renderResults({ loading: true });
        try {
          const qs = new URLSearchParams({
            q: trimmed,
            field: concordanceField,
            exclude_id: String(u.id),
            translated_only: String(concordanceTranslatedOnly),
            limit: '20',
          });
          const res = await api(`/p/${state.slug}/concordance?${qs.toString()}`);
          if (reqId !== concordanceReqSeq || renderSeq !== editorRenderSeq || !editor.isConnected) return;
          concordanceRows = res.rows || [];
          concordanceHasMore = Boolean(res.has_more);
          concordanceSearched = true;
          renderResults();
        } catch (e) {
          if (reqId !== concordanceReqSeq || renderSeq !== editorRenderSeq || !editor.isConnected) return;
          renderResults({ error: e?.message || 'Concordance search failed.' });
        }
      }

      concInput.addEventListener('input', () => { concordanceQuery = concInput.value; });
      concInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          e.stopPropagation();
          runConcordanceSearch();
        }
      });
      concFieldSel.addEventListener('change', () => {
        concordanceField = concFieldSel.value;
        if (concInput.value.trim()) runConcordanceSearch();
      });
      concTranslatedCb.addEventListener('change', () => {
        concordanceTranslatedOnly = concTranslatedCb.checked;
        if (concInput.value.trim()) runConcordanceSearch();
      });
      concSearchBtn.addEventListener('click', () => runConcordanceSearch());

      const sectionEl = h('section', { class: 'concordance-section', 'data-purpose': 'concordance-section' },
        h('div', { class: 'concordance-head' },
          toggleBtn,
          h('span', { class: 'small muted' }, 'Ctrl/Cmd+G')),
        bodyEl);

      fill(bodyEl,
        h('div', { class: 'concordance-controls' },
          concInput,
          concFieldSel,
          h('label', { class: 'check' }, concTranslatedCb, 'Translated only'),
          concSearchBtn),
        listEl);

      openConcordanceFromShortcut = () => {
        const phrase = getSelectedEditorPhrase();
        setOpen(true);
        if (phrase) {
          concordanceQuery = phrase;
          concInput.value = phrase;
        }
        concInput.focus();
        concInput.select();
        sectionEl.scrollIntoView?.({ block: 'nearest' });
        if (concInput.value.trim()) {
          runConcordanceSearch();
        } else {
          renderResults();
        }
      };

      bodyEl.style.display = concordanceOpen ? '' : 'none';
      renderResults();
      return sectionEl;
    }
    const copySourceBtn = h('button', {
      type: 'button',
      class: 'ghost small copy-aid-btn',
      disabled: isLocked,
      title: 'Copy source text into translation',
      onclick: () => replaceTarget(sourceForActiveForm(), {
        title: 'Replace unsaved edits?',
        message: 'You have unsaved changes in the translation box. Copying the source text will replace your current draft.',
        confirmLabel: 'Copy source',
      }),
    }, 'Copy source');

    const sourceDiffToggle = u.previous_source
      ? h('input', {
          type: 'checkbox',
          checked: showSourceDiff,
          onchange: (e) => {
            showSourceDiff = e.target.checked;
            renderSourceBlock();
          },
        })
      : null;

    const sourceHeader = u.previous_source
      ? h('div', { class: 'source-changed-bar' },
          h('div', { class: 'row' },
            h('h3', { style: { margin: 0 } }, `Source (${i.source_lang})`),
            h('span', { class: 'pill source-changed', title: u.source_changed_at ? `Source changed at ${u.source_changed_at}` : 'Source changed in last patch' }, 'Source changed')),
          h('div', { class: 'row' },
            h('label', { class: 'diff-switch' },
              h('span', { class: 'small muted' }, 'Show diff'),
              sourceDiffToggle,
              h('span', { class: 'diff-switch-track', 'aria-hidden': 'true' })),
            h('button', {
              type: 'button',
              class: 'small ghost',
              onclick: () => act('dismiss_diff'),
            }, 'Dismiss diff'),
            copySourceBtn))
      : h('div', { class: 'row between source-header' },
          h('h3', { style: { margin: 0 } }, `Source (${i.source_lang})`),
          copySourceBtn);

    const currentIdx = rows.findIndex((row) => row.id === u.id);
    const atQueueStart = rows.length === 0 || (currentIdx <= 0 && !prevCursor);
    const atQueueEnd = rows.length === 0 || ((currentIdx === -1 || currentIdx >= rows.length - 1) && !nextCursor);

    const staleBannerSlot = h('div', { class: 'stale-banner-slot hidden' });
    let dismissedStaleSig = null;

    function hideStaleBanner() {
      staleBannerSlot.classList.add('hidden');
      staleBannerSlot.replaceChildren();
    }

    function showStaleBanner(serverSig = null) {
      if (serverSig && serverSig === dismissedStaleSig) return;
      const reloadBtn = h('button', {
        type: 'button',
        class: 'small stale-banner-reload',
        onclick: async () => {
          reloadBtn.disabled = true;
          try {
            const reloadSeq = ++editorRenderSeq;
            const fresh = await api(`/p/${state.slug}/units/${u.id}`);
            if (reloadSeq !== editorRenderSeq || selected !== u.id || !editor.isConnected) return;
            renderEditor(fresh);
          } catch (e) {
            fail(e);
            if (reloadBtn.isConnected) reloadBtn.disabled = false;
          }
        },
      }, 'Reload latest');
      const dismissBtn = h('button', {
        type: 'button',
        class: 'ghost small stale-banner-dismiss',
        onclick: () => {
          dismissedStaleSig = serverSig;
          hideStaleBanner();
        },
      }, 'Dismiss');
      staleBannerSlot.replaceChildren(
        h('div', { class: 'stale-banner', role: 'status', 'data-purpose': 'stale-editor-banner' },
          h('div', { class: 'stale-banner-main' },
            svgIcon('M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z', 16),
            h('span', { class: 'stale-banner-text' }, 'Updated by a bulk action. Your unsaved edits are still shown.')),
          h('div', { class: 'stale-banner-actions' }, reloadBtn, dismissBtn)),
      );
      staleBannerSlot.classList.remove('hidden');
    }

    const glossaryBodyEl = h('div', { class: 'glossary-body', 'data-purpose': 'editor-glossary-body' });

    function renderGlossaryChips(glossaryList) {
      const list = Array.isArray(glossaryList) ? glossaryList : [];
      if (list.length) {
        glossaryBodyEl.replaceChildren(
          h('div', { class: 'glossary-chips' }, list.map((g) => {
            const insertText = (g.keep_original ? g.term : g.translation) || g.term;
            const metaTitle = [g.type, g.gender, g.note, 'Click to insert at cursor'].filter(Boolean).join(' · ');
            return h('button', {
              type: 'button',
              class: 'chip chip-btn glossary-chip-btn',
              disabled: isLocked,
              'data-term': insertText,
              title: metaTitle,
              onmousedown: (e) => e.preventDefault(),
              onclick: () => insertAtCursor(insertText),
            },
            h('b', {}, g.term), h('span', { class: 'muted', 'aria-hidden': 'true' }, '→'), insertText,
            g.status === 'proposed' ? h('span', { class: 'muted' }, '(proposed)') : null);
          })),
        );
      } else {
        glossaryBodyEl.replaceChildren(h('div', { class: 'small muted' }, 'No matching glossary terms yet.'));
      }
    }
    renderGlossaryChips(u.glossary || []);

    activeEditor = {
      id: u.id,
      getBaseline: () => ({
        target: origTarget,
        target_f: origTargetF,
        plural_forms: u.plural_forms || null,
        status: u.status,
        labels: currentLabels,
        issues: baselineIssues,
        dismissed_issues: baselineDismissed,
        task_id: u.task_id || null,
      }),
      showStaleBanner,
      hideStaleBanner,
      updateGlossary: (nextGlossary) => {
        u.glossary = Array.isArray(nextGlossary) ? nextGlossary : [];
        renderGlossaryChips(u.glossary);
      },
    };

    const lockBanner = isLocked
      ? h('div', { class: 'lock-banner', role: 'alert', 'data-purpose': 'task-lock-banner' },
          h('div', { class: 'lock-banner-main' },
            svgIcon('M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z', 16),
            h('span', { class: 'lock-banner-text' },
              'Locked by open task ',
              h('strong', { class: 'mono' }, u.task_id),
              ' — edits are disabled while an agent task owns this string.')),
          h('a', {
            class: 'lock-banner-link',
            href: `#/p/${state.slug}/agents`,
          }, 'View in Agents & tasks'))
      : null;

    fill(editor,
      h('div', { class: 'row between' },
        h('div', { class: 'row' },
          pill(u.status),
          unsavedBadge,
          h('span', { class: 'muted small' }, `${i.kind_labels[u.kind] || u.kind}${u.speaker ? ' · ' + u.speaker : ''} · ${u.uid}`)),
        h('div', { class: 'row' },
          h('button', {
            type: 'button',
            class: 'small',
            disabled: atQueueStart,
            title: 'Previous string (Alt+Up)',
            'aria-label': 'Previous string',
            onclick: () => move(-1).catch(fail),
          }, '↑'),
          h('button', {
            type: 'button',
            class: 'small',
            disabled: atQueueEnd,
            title: 'Next string (Alt+Down)',
            'aria-label': 'Next string',
            onclick: () => move(1).catch(fail),
          }, '↓'),
          h('button', { type: 'button', class: 'small editor-close', 'aria-label': 'Close editor', title: 'Close (Esc)', onclick: () => closeDrawer() }, '✕'))),
      staleBannerSlot,
      lockBanner,
      sourceHeader,
      h('div', { class: 'source-block-wrap' }, sourceBlock, selectionGlossaryBtn),
      u.twins > 1 ? h('div', { class: 'small muted', style: { marginTop: '4px' } }, `Identical text appears ${u.twins}× in the game — saving updates the untranslated copies too.`) : null,
      u.ref ? h('details', { class: 'ref-block' },
        h('summary', { class: 'ref-summary small muted' },
          h('span', { class: 'ref-summary-label' }, 'Reference translation'),
          h('button', {
            type: 'button',
            class: 'ghost small ref-copy-btn',
            disabled: isLocked,
            title: 'Copy reference translation into target box',
            onclick: (e) => {
              e.preventDefault();
              e.stopPropagation();
              replaceTarget(u.ref || '', {
                title: 'Replace unsaved edits?',
                message: 'You have unsaved changes in the translation box. Copying the reference translation will replace your current draft.',
                confirmLabel: 'Copy to target',
              });
            },
          }, 'Copy to target')),
        h('div', { class: 'text-block small ref-text' }, rich(u.ref))) : null,
      isPlural
        ? h('div', { class: 'plural-head' },
            h('h3', { style: { margin: 0 } }, `Translation (${i.target_lang})`),
            h('span', { class: 'plural-pill' }, 'CLDR Plural'))
        : h('h3', {}, `Translation (${i.target_lang})`),
      pluralTabsEl,
      pluralPanelEl,
      lengthMeterEl,
      aiSuggestWrap,
      h('details', { open: !!u.target_f },
        h('summary', { class: 'small muted', style: { cursor: 'pointer', margin: '6px 0' } }, 'Feminine variant for the player'),
        taF),
      h('div', { style: { margin: '8px 0' } }, issuesEl),
      h('div', { class: 'row' },
        h('button', { type: 'button', class: 'primary', disabled: isLocked, onclick: () => save(true), title: isLocked ? `Locked by open task ${u.task_id}` : 'Saves your text and marks it approved by you, then opens the next string (Ctrl/Cmd+Enter)' }, 'Approve & next'),
        h('button', { type: 'button', disabled: isLocked, onclick: () => save(undefined), title: isLocked ? `Locked by open task ${u.task_id}` : 'Saves your text without approving it — come back to it later (Ctrl/Cmd+S)' }, 'Save'),
        suggestBtn,
        u.status === 'skip'
          ? h('button', { type: 'button', disabled: isLocked, onclick: () => act('unskip') }, 'Un-skip')
          : h('button', { type: 'button', disabled: isLocked, onclick: () => act('skip') }, 'Skip'),
        (u.target || (u.plural_forms && Object.values(u.plural_forms).some(Boolean)))
          ? h('button', {
              type: 'button',
              class: 'danger',
              disabled: isLocked,
              onclick: async () => {
                if (isLocked) return;
                if (await confirmDialog({
                  title: 'Reset translation?',
                  message: 'Clear this translation and send it back to the queue?',
                  confirmLabel: 'Reset',
                  danger: true,
                })) act('reset', { force: true });
              },
            }, 'Reset')
          : null),
      h('div', { class: 'editor-shortcut-hints small muted' },
        h('span', {}, h('kbd', {}, 'Ctrl/Cmd+Enter'), ' Approve'),
        h('span', {}, h('kbd', {}, 'Ctrl/Cmd+S'), ' Save'),
        h('span', {}, h('kbd', {}, 'Alt+Up/Down'), ' Navigate'),
        h('span', {}, h('kbd', {}, 'Alt+A'), ' AI suggest'),
        h('span', {}, h('kbd', {}, 'Ctrl/Cmd+G'), ' Concordance'),
        h('span', {}, h('kbd', {}, 'Ctrl/Cmd+Shift+G'), ' Glossary'),
        h('span', {}, h('kbd', {}, 'Ctrl/Cmd+H'), ' Replace'),
        h('span', {}, h('kbd', {}, '?'), ' Shortcuts')),
      field('Note', note),
      h('div', { class: 'labels-section', 'data-purpose': 'editor-labels-section' },
        h('h3', { style: { margin: '0 0 8px' } }, 'Labels'),
        editorLabelsEl),
      u.conversation
        ? h('div', { class: 'conv-section' },
            h('h3', {}, `Conversation · ${u.conversation.group}`),
            u.conversation.synopsis ? h('div', { class: 'small muted', style: { marginBottom: '6px' } }, u.conversation.synopsis) : null,
            h('div', { class: 'conv-list small' }, u.conversation.lines.map((x) => {
              const isActive = x.id === u.id;
              const content = h('div', { class: 'conv-row-content' },
                h('div', { class: 'conv-row-line' },
                  h('span', { class: isActive ? 'conv-speaker conv-speaker-active' : 'conv-speaker muted' }, `${x.speaker || '—'}: `),
                  rich(x.source)),
                x.target ? h('div', { class: 'conv-row-target muted' }, rich(x.target)) : null);
              if (isActive) {
                return h('div', { class: 'conv-row conv-row-active', 'aria-current': 'true' }, content);
              }
              return h('button', {
                type: 'button',
                class: 'conv-row conv-row-btn',
                'data-unit-id': String(x.id),
                title: `Open line by ${x.speaker || 'speaker'}`,
                onclick: () => open(x.id).catch(fail),
              }, content, h('span', { class: 'conv-chevron', 'aria-hidden': 'true' }, '›'));
            })))
        : null,
      u.context ? h('div', { class: 'small muted', style: { marginTop: '6px' } }, `Stage note: ${u.context}`) : null,
      h('div', { class: 'glossary-section' },
        h('div', { class: 'row between glossary-section-head' },
          h('h3', { style: { margin: 0 } }, 'Glossary terms'),
          h('button', {
            type: 'button',
            class: 'ghost small glossary-add-btn',
            title: 'Add a glossary term (Ctrl/Cmd+Shift+G)',
            onclick: () => openEditorAddTerm(),
          }, '+ Add term')),
        glossaryBodyEl),
      buildConcordance(),
      u.similar.length
        ? h('div', { class: 'tm-section' },
            h('h3', {}, 'Similar translated lines'),
            h('div', { class: 'tm-list' }, u.similar.map((s) => h('div', { class: 'tm-card' },
              h('div', { class: 'tm-card-body' },
                h('div', { class: 'tm-card-source small' },
                  typeof s.similarity === 'number'
                    ? h('span', { class: 'tm-sim-badge', title: `${s.similarity}% source similarity` }, `${s.similarity}%`)
                    : null,
                  h('span', { class: 'tm-diff muted' }, renderDiff(s.source || '', u.source || ''))),
                h('div', { class: 'tm-card-target small' }, rich(s.target || ''))),
              h('button', {
                type: 'button',
                class: 'small tm-apply-btn',
                disabled: isLocked,
                title: 'Apply this translation memory match to target',
                onclick: () => replaceTarget(s.target || '', {
                  title: 'Replace unsaved edits?',
                  message: 'You have unsaved changes in the translation box. Applying this translation memory match will replace your current draft.',
                  confirmLabel: 'Apply match',
                }),
              }, 'Apply')))))
        : null,
      buildHistory());
    if (focusTarget) ta.focus();
  }

  const go = async (keepView = false, { skipDirtyCheck = false } = {}) => {
    cancelSearchDebounce();
    if (!skipDirtyCheck) {
      if (!(await confirmDiscardEditor('Reloading strings will discard them.'))) {
        syncAllControls();
        renderSavedViewsSelect();
        return false;
      }
      resetEditorDraft();
    }
    if (!keepView && activeViewId !== null) {
      activeViewId = null;
      renderSavedViewsSelect();
    }
    nav = { cursor: '', direction: 'next', page: 1 };
    f.offset = 0;
    total = null;
    clearSelection();
    load(true).catch(fail);
    return true;
  };
  const searchBtn = h('button', {
    type: 'button',
    class: 'primary strings-search-btn',
    onclick: () => go(),
  }, 'Search');
  q.addEventListener('input', () => {
    cancelSearchDebounce();
    searchTimer = setTimeout(() => {
      searchTimer = null;
      // Typing never asks about unsaved edits: with a draft open, Enter or Search starts the search.
      if (!editor.isConnected || editorDirtyCheck()) return;
      go();
    }, 300);
  });
  q.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      go();
    }
  });
  [fieldSel, statusSel, sortSel].forEach((el) => el.addEventListener('change', () => go()));

  filtersBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    setPopoverOpen(!popoverOpen);
  });

  const applyPopover = async () => {
    if (!(await confirmDiscardEditor('Applying filters will discard them.'))) {
      syncPopoverControls();
      return;
    }
    resetEditorDraft();
    const obsChanged = f.include_obsolete !== includeObsoleteCb.checked;
    f.grp = grpSel.value;
    f.speaker = speakerSel.value;
    f.origin = originSel.value;
    f.label = labelSel.value;
    f.kind = kindSel.value;
    f.has_note = hasNoteCb.checked;
    f.flagged = flagged.checked;
    f.include_obsolete = includeObsoleteCb.checked;
    setPopoverOpen(false);
    if (obsChanged) loadFacets(true);
    go(false, { skipDirtyCheck: true });
  };

  const resetPopover = async () => {
    if (!(await confirmDiscardEditor('Resetting filters will discard them.'))) {
      syncPopoverControls();
      return;
    }
    resetEditorDraft();
    const hadObs = f.include_obsolete;
    f.grp = '';
    f.speaker = '';
    f.origin = '';
    f.label = '';
    f.kind = '';
    f.has_note = false;
    f.flagged = false;
    f.include_obsolete = false;
    syncPopoverControls();
    setPopoverOpen(false);
    if (hadObs) loadFacets(true);
    go(false, { skipDirtyCheck: true });
  };

  popoverEl = h('div', {
    class: 'filters-popover hidden',
    role: 'dialog',
    'aria-label': 'Filter strings',
    'data-purpose': 'filters-popover',
    onclick: (e) => e.stopPropagation(),
  },
  field('File / section', grpSel),
  field('Speaker', speakerSel),
  field('Origin', originSel),
  field('Label', labelSel),
  field('Kind', kindSel),
  h('div', { class: 'filters-popover-checks' },
    h('label', { class: 'check' }, hasNoteCb, 'Has note'),
    h('label', { class: 'check' }, flagged, 'With issues'),
    h('label', { class: 'check' }, includeObsoleteCb, 'Include obsolete')),
  h('div', { class: 'filters-popover-footer' },
    h('button', { type: 'button', class: 'small', onclick: resetPopover }, 'Reset'),
    h('button', { type: 'button', class: 'primary small', onclick: applyPopover }, 'Apply')));

  savedViewsSel.addEventListener('change', async () => {
    const id = Number(savedViewsSel.value);
    if (!id) {
      activeViewId = null;
      deleteViewBtn.disabled = true;
      return;
    }
    const view = savedViews.find((v) => v.id === id);
    if (!view) return;
    if (!(await confirmDiscardEditor('Loading a saved view will discard them.'))) {
      renderSavedViewsSelect();
      return;
    }
    resetEditorDraft();
    const vf = view.filters || {};
    const prevObs = f.include_obsolete;
    Object.assign(f, {
      q: vf.q || '',
      field: vf.field || 'both',
      status: vf.status || '',
      kind: vf.kind || '',
      flagged: Boolean(vf.flagged),
      ignored: Boolean(vf.ignored),
      code: vf.code || '',
      grp: vf.grp || '',
      speaker: vf.speaker || '',
      origin: vf.origin || '',
      label: vf.label || '',
      has_note: Boolean(vf.has_note),
      include_obsolete: Boolean(vf.include_obsolete),
      sort: vf.sort === 'default' ? '' : (vf.sort || ''),
    });
    activeViewId = view.id;
    deleteViewBtn.disabled = false;
    syncAllControls();
    if (prevObs !== f.include_obsolete) loadFacets(true);
    go(true, { skipDirtyCheck: true });
  });

  saveViewBtn.addEventListener('click', () => {
    const active = savedViews.find((v) => v.id === activeViewId);
    const nameInput = h('input', {
      type: 'text',
      placeholder: 'e.g. Bram - Act 1 Tavern',
      value: active ? active.name : '',
      maxlength: '120',
    });
    let closeModal = null;
    const submit = async () => {
      const name = nameInput.value.trim();
      if (!name) {
        toast('Enter a name for this view.', 'warn');
        nameInput.focus();
        return;
      }
      saveBtn.disabled = true;
      try {
        const saved = await api(`/p/${state.slug}/saved-filters`, {
          method: 'POST',
          body: { name, filters: currentFilterObj() },
        });
        activeViewId = saved.id;
        await loadSavedViews();
        toast(`Saved view “${saved.name}”.`, 'ok');
        closeModal?.();
      } catch (err) {
        fail(err);
      } finally {
        saveBtn.disabled = false;
      }
    };
    const saveBtn = h('button', { type: 'button', class: 'primary', onclick: submit }, 'Save view');
    nameInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        submit();
      }
    });
    const body = h('div', { class: 'stack' },
      h('p', { class: 'small muted', style: { margin: 0 } }, 'Save the current filters and sort order to this project so anyone can reload it later.'),
      field('View name', nameInput));
    closeModal = modal('Save filter view', body, [saveBtn], { narrow: true });
    nameInput.focus();
    nameInput.select();
  });

  deleteViewBtn.addEventListener('click', async () => {
    if (!activeViewId) return;
    const view = savedViews.find((v) => v.id === activeViewId);
    if (!view) return;
    deleteViewBtn.disabled = true;
    try {
      await api(`/p/${state.slug}/saved-filters/${view.id}`, { method: 'DELETE' });
      activeViewId = null;
      await loadSavedViews();
      toast(`Deleted view “${view.name}”.`, 'ok');
    } catch (err) {
      fail(err);
      deleteViewBtn.disabled = false;
    }
  });

  const savedViewsBar = h('div', { class: 'saved-views-bar', 'data-purpose': 'saved-views-row' },
    h('div', { class: 'saved-views-left' },
      h('span', { class: 'saved-views-label' }, 'Saved views'),
      savedViewsSel),
    h('div', { class: 'saved-views-actions' },
      saveViewBtn,
      deleteViewBtn));

  const toolbar = h('div', { class: 'strings-toolbar', 'data-purpose': 'search-toolbar' },
    q, searchBtn, fieldSel, statusSel, sortSel, filtersBtn, popoverEl);

  main.append(
    head('Strings', `${i.source_lang} → ${i.target_lang}`,
      h('button', {
        type: 'button',
        class: 'ghost small shortcuts-trigger',
        title: 'Keyboard shortcuts (?)',
        onclick: openShortcutsModal,
      }, '? Shortcuts')),
    h('div', { class: 'split' },
      (tableCard = h('div', { class: 'card strings-card' },
        savedViewsBar,
        toolbar,
        chipsEl,
        h('div', { class: 'row between' }, info),
        bannerEl,
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, headerCb),
            h('th', {}, i.source_lang),
            h('th', {}, i.target_lang),
            h('th', { style: { width: '104px' } }, 'Status'))),
          tbody),
        pager,
        bulkBar)),
      editor),
    backdrop);
  syncAllControls();
  await Promise.all([load(), loadSavedViews(), loadFacets()]);
  if (params.id) open(Number(params.id)).catch(fail);
}
