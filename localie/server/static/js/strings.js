import {
  api, confirmDialog, extractTokens, fail, field, fill, fmt, h, head, main, modal, pill, rich, select, state, toast,
} from './core.js';

function escapeRe(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function buildGlossaryMatcher(g) {
  const raw = (g.term || '').trim();
  if (!raw) return null;
  let body = escapeRe(raw).replace(/\\['’]/g, "['’]").replace(/['’]/g, "['’]").replace(/\s+/g, '\\s+');
  if (/[A-Za-z]y$/i.test(raw) && raw.length > 3) {
    body = `${body.slice(0, -1)}(?:y|ies)(?:['’]s)?`;
  } else if (/[A-Za-z]$/.test(raw)) {
    body = `${body}(?:es|s)?(?:['’]s)?`;
  }
  const lead = /^[A-Za-z0-9_]/.test(raw) ? '(?<![A-Za-z0-9_])' : '';
  const tail = /[A-Za-z0-9_]$/.test(raw) ? '(?![A-Za-z0-9_])' : '';
  try {
    return new RegExp(`${lead}${body}${tail}`, g.case_sensitive ? 'g' : 'gi');
  } catch {
    return null;
  }
}

function glossaryTarget(g) {
  return g.keep_original ? g.term : (g.translation || g.term);
}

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

export async function strings(params = {}) {
  const i = state.info;
  const parsedOffset = Math.max(0, Number.parseInt(params.offset, 10) || 0);
  const f = {
    q: params.q || '',
    field: params.field || 'both',
    status: params.status || '',
    kind: params.kind || '',
    flagged: params.flagged === '1' || params.flagged === 'true',
    code: params.code || '',
    sort: params.sort || '',
    offset: parsedOffset,
    limit: 50,
  };
  const FIELD_OPTS = [
    ['both', 'Source + translation'],
    ['source', 'Source'],
    ['target', 'Translation'],
    ['ref', 'Reference'],
    ['uid', 'Handle'],
  ];
  const STATUS_OPTS = [
    ['', 'Any status'],
    ['todo', 'To do'],
    ['done', 'Translated (any)'],
    ['translated', 'Translated by agent'],
    ['checked', 'Checked by review agent'],
    ['reviewed', 'Approved by you'],
    ['claimed', 'In a task'],
    ['stuck', 'Needs a person (agents gave up)'],
    ['skip', 'Skipped'],
  ];
  const KIND_OPTS = [
    ['', 'Any kind'],
    ...i.kinds.map((k) => [k, i.kind_labels[k]]),
    ['dev', 'Developer notes'],
    ['empty', 'Symbols / numbers'],
  ];
  const labelFor = (opts, val) => (opts.find(([v]) => v === val)?.[1] || val);

  let rows = [], total = null, selected = params.id ? Number(params.id) : null, historyOpen = false, showDiff = false;
  let currentActions = null;
  let drawerEl = null;
  let nav = { cursor: '', direction: 'next', page: 1 };
  let nextCursor = null, prevCursor = null;
  const checkedIds = new Set();
  let selectAllMatching = false;
  const q = h('input', { placeholder: 'Search text or handle…', value: f.q, style: { flex: 1, minWidth: '200px' } });
  const fieldSel = select(FIELD_OPTS, f.field);
  const statusSel = select(STATUS_OPTS, f.status);
  const kindSel = select(KIND_OPTS, f.kind);
  const flagged = h('input', { type: 'checkbox', checked: f.flagged });
  const byRisk = h('input', { type: 'checkbox', checked: f.sort === 'risk' });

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

  function closeConcordance(refocus = true) {
    if (drawerEl) {
      drawerEl.remove();
      drawerEl = null;
    }
    if (refocus) currentActions?.focusActive?.();
  }

  function openConcordance(initialQuery = '') {
    closeConcordance(false);
    const searchInput = h('input', {
      type: 'search',
      value: initialQuery,
      placeholder: 'Search translated phrases in source or target…',
      style: { flex: 1 },
    });
    const metaEl = h('div', { class: 'small muted' }, 'Up to 20 matches from translated strings.');
    const listEl = h('div', { class: 'concordance-list' });
    let searchTimer = null;
    let reqSeq = 0;

    async function runSearch(term) {
      const cleaned = (term || '').trim();
      const mySeq = ++reqSeq;
      if (!cleaned) {
        metaEl.textContent = 'Type a word or phrase to search translated strings.';
        fill(listEl, h('div', { class: 'empty small' }, 'Enter a query to search translation memory.'));
        return;
      }
      metaEl.textContent = 'Searching…';
      try {
        const res = await api(`/p/${state.slug}/concordance?q=${encodeURIComponent(cleaned)}&limit=20`);
        if (mySeq !== reqSeq) return;
        const items = res.results || [];
        metaEl.textContent = `${items.length} match${items.length === 1 ? '' : 'es'}${items.length === 20 ? ' (max 20)' : ''}`;
        if (!items.length) {
          fill(listEl, h('div', { class: 'empty small' }, `No translated matches for “${cleaned}”.`));
          return;
        }
        fill(listEl, items.map((item) => h('div', {
          class: 'concordance-item',
          onclick: () => {
            currentActions?.insertText?.(item.target);
            closeConcordance(true);
          },
        },
        h('div', { class: 'concordance-item-body' },
          h('div', { class: 'row between', style: { gap: '6px' } },
            h('span', { class: 'small muted mono' }, item.uid),
            pill(item.status)),
          h('div', { class: 'tm-src' }, rich(item.source)),
          h('div', { class: 'tm-tgt' }, rich(item.target))),
        h('button', {
          type: 'button',
          class: 'small primary',
          onmousedown: (e) => e.preventDefault(),
          onclick: (e) => {
            e.stopPropagation();
            currentActions?.insertText?.(item.target);
            closeConcordance(true);
          },
        }, 'Insert'))));
      } catch (e) {
        if (mySeq !== reqSeq) return;
        fail(e);
        metaEl.textContent = 'Search failed.';
      }
    }

    searchInput.addEventListener('input', () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => runSearch(searchInput.value), 220);
    });
    searchInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        clearTimeout(searchTimer);
        runSearch(searchInput.value);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closeConcordance(true);
      }
    });

    const back = h('div', {
      class: 'drawer-back',
      onclick: (e) => { if (e.target === back) closeConcordance(true); },
    },
    h('aside', { class: 'drawer', role: 'dialog', 'aria-label': 'Concordance search' },
      h('header', { class: 'drawer-head' },
        h('div', {},
          h('h2', { style: { margin: 0 } }, 'Concordance search'),
          h('div', { class: 'small muted' }, 'Search translated strings without losing your current draft')),
        h('button', { type: 'button', class: 'small', onclick: () => closeConcordance(true) }, 'Close')),
      h('div', { class: 'drawer-search' },
        searchInput,
        h('button', { type: 'button', class: 'small', onclick: () => runSearch(searchInput.value) }, 'Search')),
      h('div', { class: 'drawer-meta' }, metaEl),
      listEl));

    drawerEl = back;
    document.body.append(back);
    searchInput.focus();
    searchInput.select();
    runSearch(initialQuery);
  }

  function syncHash() {
    const qs = new URLSearchParams();
    if (f.q) qs.set('q', f.q);
    if (f.field && f.field !== 'both') qs.set('field', f.field);
    if (f.status) qs.set('status', f.status);
    if (f.kind) qs.set('kind', f.kind);
    if (f.flagged) qs.set('flagged', '1');
    if (f.code) qs.set('code', f.code);
    if (f.sort) qs.set('sort', f.sort);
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
      code: f.code,
      sort: f.sort,
    };
  }

  function bulkTargetPayload() {
    return selectAllMatching ? { filter: currentFilterObj() } : { ids: [...checkedIds] };
  }

  function selectedCount() {
    return selectAllMatching ? total : checkedIds.size;
  }

  function renderChips() {
    const chips = [];
    const addChip = (label, onRemove) => {
      chips.push(h('span', { class: 'filter-chip' },
        h('span', {}, label),
        h('button', {
          type: 'button',
          'aria-label': `Remove ${label} filter`,
          onclick: () => {
            onRemove();
            f.offset = 0;
            clearSelection();
            load().catch(fail);
          },
        }, '×')));
    };

    if (f.code) addChip(`issue: ${f.code}`, () => { f.code = ''; });
    if (f.flagged) addChip('With issues', () => { f.flagged = false; flagged.checked = false; });
    if (f.sort === 'risk') addChip('Riskiest first', () => { f.sort = ''; byRisk.checked = false; });
    if (f.status) addChip(`status: ${labelFor(STATUS_OPTS, f.status)}`, () => { f.status = ''; statusSel.value = ''; });
    if (f.kind) addChip(`kind: ${labelFor(KIND_OPTS, f.kind)}`, () => { f.kind = ''; kindSel.value = ''; });
    if (f.q.trim()) addChip(`search: “${f.q.trim()}”`, () => { f.q = ''; q.value = ''; });
    if (f.field && f.field !== 'both') addChip(`in: ${labelFor(FIELD_OPTS, f.field)}`, () => { f.field = 'both'; fieldSel.value = 'both'; });

    if (chips.length) {
      chips.push(h('button', {
        type: 'button',
        class: 'filter-clear',
        onclick: () => {
          f.q = ''; q.value = '';
          f.field = 'both'; fieldSel.value = 'both';
          f.status = ''; statusSel.value = '';
          f.kind = ''; kindSel.value = '';
          f.flagged = false; flagged.checked = false;
          f.code = '';
          f.sort = ''; byRisk.checked = false;
          f.offset = 0;
          clearSelection();
          load().catch(fail);
        },
      }, 'Clear all'));
    }
    chipsEl.replaceChildren(...chips);
  }

  function updateSelectionUI() {
    let pageChecked = 0;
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
    if (selectAllMatching && total > 0) {
      fill(bannerEl,
        h('span', {}, `All ${fmt(total)} matching strings are selected.`),
        h('button', {
          type: 'button',
          class: 'link-btn',
          onclick: () => { clearSelection(); updateSelectionUI(); },
        }, 'Clear selection'));
    } else if (!selectAllMatching && rows.length > 0 && pageChecked === rows.length && total > rows.length) {
      fill(bannerEl,
        h('span', {}, `${fmt(pageChecked)} selected on this page.`),
        h('button', {
          type: 'button',
          class: 'link-btn',
          onclick: () => { selectAllMatching = true; updateSelectionUI(); },
        }, `Select all ${fmt(total)} matching strings`));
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

    const countLabel = selectAllMatching ? `All ${fmt(total)} selected` : `${fmt(count)} selected`;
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
        h('button', { type: 'button', onclick: () => runBulkAction('reset') }, 'Send back'),
        f.status === 'skip'
          ? h('button', { type: 'button', onclick: () => runBulkAction('unskip') }, 'Un-skip')
          : h('button', { type: 'button', onclick: () => runBulkAction('skip') }, 'Skip'),
        h('button', { type: 'button', class: 'primary', onclick: () => openFindReplaceModal() }, 'Find & Replace')));
  }

  async function runBulkAction(action) {
    const count = selectedCount();
    if (!count) return;
    if (action === 'reset') {
      if (!confirm(`Send ${fmt(count)} string${count === 1 ? '' : 's'} back to the translation queue? Existing translations will be saved in history and cleared.`)) {
        return;
      }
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
      if (selected) open(selected).catch(() => {});
      state.onSidebarRefresh?.();
    } catch (e) {
      fail(e);
    }
  }

  function openFindReplaceModal() {
    const count = selectedCount();
    if (!count) return;
    const targetPayload = bulkTargetPayload();
    const scopeText = selectAllMatching
      ? `all ${fmt(total)} matching strings`
      : `${fmt(count)} selected string${count === 1 ? '' : 's'}`;

    const findInput = h('input', { placeholder: 'Text to find in translations…' });
    const replaceInput = h('input', { placeholder: 'Replacement text…' });
    const caseCb = h('input', { type: 'checkbox', checked: true });
    const regexCb = h('input', { type: 'checkbox', checked: false });
    const previewWrap = h('div', { class: 'stack', style: { marginTop: '10px' } },
      h('div', { class: 'muted small' }, 'Enter text to find and click Preview to inspect changes and validation checks before applying.'));

    let closeFn = () => {};
    let lastPreview = null;
    const excludedIds = new Set();

    function renderPreview(res) {
      lastPreview = res;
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
            onclick: () => {
              if (!confirm(`Force-apply replacements even on rows with validation errors?`)) return;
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
          if (selected) open(selected).catch(() => {});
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

  function openDrawer() {
    if (window.innerWidth <= 1200) {
      editor.classList.add('drawer-open');
      backdrop.classList.add('drawer-open');
    }
  }

  function closeDrawer() {
    editor.classList.remove('drawer-open');
    backdrop.classList.remove('drawer-open');
  }

  const onKeyDown = (e) => {
    if (!editor.isConnected) {
      closeConcordance(false);
      document.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('resize', onResize);
      return;
    }
    if (e.key === 'Escape') {
      if (drawerEl) {
        e.preventDefault();
        closeConcordance(true);
        return;
      }
      if (editor.classList.contains('drawer-open') && !document.querySelector('dialog[open], .modal-back')) {
        e.preventDefault();
        closeDrawer();
        return;
      }
    }
    if (!currentActions) return;
    const mod = e.ctrlKey || e.metaKey;
    const key = e.key.toLowerCase();
    if (mod && !e.shiftKey && key === 'g') {
      e.preventDefault();
      currentActions.openConcordance();
      return;
    }
    if (drawerEl || document.querySelector('dialog[open], .modal-back')) return;
    if (mod && e.shiftKey && key === 's') {
      e.preventDefault();
      currentActions.copySource();
    } else if (mod && e.shiftKey && key === 'p') {
      e.preventDefault();
      currentActions.insertNextTag();
    }
  };

  const onResize = () => {
    if (!editor.isConnected) {
      closeConcordance(false);
      document.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('resize', onResize);
      return;
    }
    if (window.innerWidth > 1200 && editor.classList.contains('drawer-open')) {
      closeDrawer();
    }
  };

  document.addEventListener('keydown', onKeyDown);
  window.addEventListener('resize', onResize);

  async function load(fetchTotal = true) {
    Object.assign(f, {
      q: q.value,
      field: fieldSel.value,
      status: statusSel.value,
      kind: kindSel.value,
      flagged: flagged.checked,
      sort: byRisk.checked ? 'risk' : '',
    });
    const needTotal = fetchTotal || total === null;
    renderChips();
    syncHash();
    const qs = new URLSearchParams({
      q: f.q, field: f.field, status: f.status, kind: f.kind,
      flagged: f.flagged, code: f.code, sort: f.sort, limit: f.limit,
      include_total: needTotal ? '1' : '0',
    });
    if (nav.cursor) {
      qs.set('cursor', nav.cursor);
      qs.set('direction', nav.direction);
    }
    const r = await api(`/p/${state.slug}/units?${qs}`);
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
        class: `clickable${selected === u.id ? ' selected' : ''}${isChecked ? ' row-checked' : ''}`,
        onclick: () => open(u.id),
      },
      h('td', { class: 'col-check', onclick: (e) => e.stopPropagation() }, cb),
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
          : null));
    }));
    updateSelectionUI();
    const pages = Math.max(1, Math.ceil((total ?? rows.length) / f.limit));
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

  async function open(id) {
    selected = id;
    syncHash();
    [...tbody.children].forEach((tr, idx) => tr.classList.toggle('selected', rows[idx]?.id === id));
    const u = await api(`/p/${state.slug}/units/${id}`);
    renderEditor(u);
    openDrawer();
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
    const taFDetails = h('details', { open: !!u.target_f },
      h('summary', { class: 'small muted', style: { cursor: 'pointer', margin: '6px 0' } }, 'Feminine variant for the player'),
      taF);
    let activeTa = ta;
    ta.addEventListener('focus', () => { activeTa = ta; });
    taF.addEventListener('focus', () => { activeTa = taF; });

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

    function ensureActiveVisible() {
      const targetEl = activeTa || ta;
      if (targetEl === taF) taFDetails.open = true;
      return targetEl;
    }

    function insertAtCursor(text) {
      if (text === null || text === undefined) return;
      const el = ensureActiveVisible();
      const val = el.value || '';
      const start = Number.isInteger(el.selectionStart) ? el.selectionStart : val.length;
      const end = Number.isInteger(el.selectionEnd) ? el.selectionEnd : start;
      const nextVal = val.slice(0, start) + text + val.slice(end);
      el.value = nextVal;
      const caret = start + text.length;
      el.focus();
      el.setSelectionRange(caret, caret);
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }

    function replaceAll(text) {
      const el = ensureActiveVisible();
      const nextVal = text || '';
      el.value = nextVal;
      el.focus();
      el.setSelectionRange(nextVal.length, nextVal.length);
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }

    function copySource() {
      replaceAll(u.source || '');
    }

    function insertNextTag() {
      const srcTokens = extractTokens(u.source || '');
      if (!srcTokens.length) {
        toast('No tags or placeholders in source.', '');
        ensureActiveVisible().focus();
        return;
      }
      const el = ensureActiveVisible();
      const haveCounts = new Map();
      for (const tok of extractTokens(el.value || '')) {
        haveCounts.set(tok, (haveCounts.get(tok) || 0) + 1);
      }
      let nextTok = null;
      for (const tok of srcTokens) {
        const rem = haveCounts.get(tok) || 0;
        if (rem > 0) haveCounts.set(tok, rem - 1);
        else { nextTok = tok; break; }
      }
      if (!nextTok) {
        toast('All source tags are already in the translation.', '');
        el.focus();
        return;
      }
      insertAtCursor(nextTok);
    }

    function getSelectedSnippet() {
      const el = activeTa || ta;
      if (el && Number.isInteger(el.selectionStart) && el.selectionEnd > el.selectionStart) {
        return el.value.slice(el.selectionStart, el.selectionEnd).trim();
      }
      return (window.getSelection?.()?.toString() || '').trim();
    }

    currentActions = {
      copySource,
      insertNextTag,
      insertText: insertAtCursor,
      openConcordance: () => openConcordance(getSelectedSnippet()),
      focusActive: () => (activeTa || ta).focus(),
    };

    async function save(approve, force = false) {
      try {
        const r = await api(`/p/${state.slug}/units/${u.id}`, {
          method: 'PUT',
          body: { target: ta.value, target_f: taF.value, approve, note: note.value, force },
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
        open(u.id);
      } catch (e) { fail(e); }
    }

    const onTaKeydown = (e) => {
      const mod = e.ctrlKey || e.metaKey;
      const key = e.key.toLowerCase();
      if (mod && e.key === 'Enter') { e.preventDefault(); save(true); }
      else if (mod && !e.shiftKey && key === 's') { e.preventDefault(); save(undefined); }
      else if (e.altKey && e.key === 'ArrowDown') { e.preventDefault(); move(1); }
      else if (e.altKey && e.key === 'ArrowUp') { e.preventDefault(); move(-1); }
    };
    ta.addEventListener('keydown', onTaKeydown);
    taF.addEventListener('keydown', onTaKeydown);

    // Inline glossary popover + plain-text matcher (never runs inside protected tag spans)
    const sourceWrap = h('div', { class: 'source-wrap' });
    let activePopover = null;
    let activeAnchor = null;
    let pinnedPopover = false;
    let hideTimer = null;

    function hidePopover(force = false) {
      clearTimeout(hideTimer);
      if (!force && pinnedPopover) return;
      if (activePopover) {
        activePopover.remove();
        activePopover = null;
      }
      activeAnchor = null;
      pinnedPopover = false;
    }

    function scheduleHide() {
      if (pinnedPopover) return;
      clearTimeout(hideTimer);
      hideTimer = setTimeout(() => hidePopover(false), 180);
    }

    function showGlossaryPopover(g, anchorEl, pin = false) {
      clearTimeout(hideTimer);
      if (pin && activePopover && activeAnchor === anchorEl && pinnedPopover) {
        hidePopover(true);
        return;
      }
      hidePopover(true);
      pinnedPopover = pin;
      activeAnchor = anchorEl;
      const insText = glossaryTarget(g);
      const meta = [g.type, g.gender, g.status === 'proposed' ? 'proposed' : ''].filter(Boolean).join(' · ');
      const pop = h('div', {
        class: 'glossary-popover',
        role: 'dialog',
        'aria-label': `Glossary term ${g.term}`,
        onmouseenter: () => clearTimeout(hideTimer),
        onmouseleave: () => scheduleHide(),
        onclick: (e) => e.stopPropagation(),
      },
      h('div', { class: 'glossary-popover-info' },
        h('div', { class: 'glossary-popover-title' }, `${g.term} → ${insText}`),
        meta ? h('div', { class: 'glossary-popover-meta' }, meta) : null,
        g.note ? h('div', { class: 'glossary-popover-note' }, g.note) : null),
      h('button', {
        type: 'button',
        class: 'primary small',
        onmousedown: (e) => e.preventDefault(),
        onclick: () => {
          insertAtCursor(insText);
          hidePopover(true);
        },
      }, 'Insert'));
      sourceWrap.append(pop);
      const wrapRect = sourceWrap.getBoundingClientRect();
      const termRect = anchorEl.getBoundingClientRect();
      const top = termRect.bottom - wrapRect.top + 6;
      const desiredLeft = termRect.left - wrapRect.left;
      const maxLeft = Math.max(0, wrapRect.width - pop.offsetWidth);
      pop.style.top = `${top}px`;
      pop.style.left = `${Math.min(Math.max(0, desiredLeft), maxLeft)}px`;
      activePopover = pop;
    }

    const glossaryMatchers = (u.glossary || [])
      .slice()
      .sort((a, b) => (b.term || '').length - (a.term || '').length)
      .map((g) => ({ g, re: buildGlossaryMatcher(g) }))
      .filter((x) => x.re);

    function renderGlossaryInline(plainSlice) {
      if (!glossaryMatchers.length || !plainSlice) return plainSlice;
      const hits = [];
      for (const { g, re } of glossaryMatchers) {
        re.lastIndex = 0;
        for (const m of plainSlice.matchAll(re)) {
          if (!m[0]) continue;
          hits.push({ start: m.index, end: m.index + m[0].length, text: m[0], g });
        }
      }
      if (!hits.length) return plainSlice;
      hits.sort((a, b) => (a.start - b.start) || ((b.end - b.start) - (a.end - a.start)));
      const picked = [];
      let cursor = 0;
      for (const hit of hits) {
        if (hit.start < cursor) continue;
        picked.push(hit);
        cursor = hit.end;
      }
      const nodes = [];
      let pos = 0;
      for (const hit of picked) {
        if (hit.start > pos) nodes.push(plainSlice.slice(pos, hit.start));
        const span = h('span', {
          class: 'glossary-term',
          tabindex: '0',
          role: 'button',
          'aria-label': `Glossary: ${hit.g.term}`,
          onmouseenter: () => showGlossaryPopover(hit.g, span, false),
          onmouseleave: () => scheduleHide(),
          onmousedown: (e) => e.preventDefault(),
          onclick: (e) => {
            e.stopPropagation();
            showGlossaryPopover(hit.g, span, true);
          },
          onkeydown: (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              showGlossaryPopover(hit.g, span, true);
            } else if (e.key === 'Escape') {
              hidePopover(true);
            }
          },
        }, hit.text);
        nodes.push(span);
        pos = hit.end;
      }
      if (pos < plainSlice.length) nodes.push(plainSlice.slice(pos));
      return nodes;
    }

    const sourceBlock = h('div', {
      class: 'text-block',
      onclick: () => hidePopover(true),
    }, rich(u.source, {
      onTokenClick: insertAtCursor,
      renderPlain: renderGlossaryInline,
    }));
    sourceWrap.append(sourceBlock);

    const onEditorOutsideClick = (e) => {
      if (activePopover && !sourceWrap.contains(e.target)) hidePopover(true);
    };
    editor.onclick = onEditorOutsideClick;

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
          h('button', { class: 'small', onclick: () => move(-1), title: 'Previous string (Alt+↑)' }, '↑'),
          h('button', { class: 'small', onclick: () => move(1), title: 'Next string (Alt+↓)' }, '↓'),
          h('button', { type: 'button', class: 'small editor-close', 'aria-label': 'Close editor', title: 'Close (Esc)', onclick: closeDrawer }, '✕'))),
      h('div', { class: 'row between editor-section-head' },
        h('h3', { style: { margin: 0 } }, `Source (${i.source_lang})`),
        h('div', { class: 'row', style: { gap: '6px' } },
          h('button', {
            type: 'button',
            class: 'small',
            title: 'Copy full source string into active translation box (Ctrl+Shift+S)',
            onmousedown: (e) => e.preventDefault(),
            onclick: () => copySource(),
          }, 'Copy source'),
          h('button', {
            type: 'button',
            class: 'small',
            title: 'Search translation memory concordance (Ctrl+G)',
            onmousedown: (e) => e.preventDefault(),
            onclick: () => openConcordance(getSelectedSnippet()),
          }, 'Concordance'))),
      sourceWrap,
      u.twins > 1 ? h('div', { class: 'small muted', style: { marginTop: '4px' } }, `Identical text appears ${u.twins}× in the game — saving updates the untranslated copies too.`) : null,
      u.ref ? h('details', {},
        h('summary', { class: 'small muted', style: { cursor: 'pointer', marginTop: '8px' } }, 'Reference translation'),
        h('div', { class: 'text-block small' }, rich(u.ref))) : null,
      h('div', { class: 'row between editor-section-head' },
        h('h3', { style: { margin: 0 } }, `Translation (${i.target_lang})`),
        h('button', {
          type: 'button',
          class: 'small',
          title: 'Insert next missing tag or placeholder at cursor (Ctrl+Shift+P)',
          onmousedown: (e) => e.preventDefault(),
          onclick: () => insertNextTag(),
        }, 'Insert next tag')),
      ta,
      taFDetails,
      h('div', { style: { margin: '8px 0' } }, issuesEl),
      h('div', { class: 'row' },
        h('button', { class: 'primary', onclick: () => save(true), title: 'Saves your text and marks it approved by you, then opens the next string (Ctrl+Enter)' }, 'Approve & next'),
        h('button', { onclick: () => save(undefined), title: 'Saves your text without approving it — come back to it later (Ctrl+S)' }, 'Save'),
        u.status === 'skip'
          ? h('button', { onclick: () => act('unskip') }, 'Un-skip')
          : h('button', { onclick: () => act('skip') }, 'Skip'),
        u.target
          ? h('button', {
              class: 'danger',
              onclick: async () => {
                if (await confirmDialog({
                  title: 'Reset translation?',
                  message: 'Clear this translation and send it back to the queue?',
                  confirmLabel: 'Reset',
                  danger: true,
                })) act('reset');
              },
            }, 'Reset')
          : null),
      h('div', { class: 'small muted', style: { marginTop: '6px' } },
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'Enter'), ' save + mark approved, next · ',
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'S'), ' save, not approved yet · ',
        h('kbd', {}, 'Alt'), '+', h('kbd', {}, '↑↓'), ' move · ',
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'Shift'), '+', h('kbd', {}, 'S'), ' copy source · ',
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'Shift'), '+', h('kbd', {}, 'P'), ' next tag · ',
        h('kbd', {}, 'Ctrl'), '+', h('kbd', {}, 'G'), ' concordance'),
      field('Note', note),
      u.conversation
        ? h('div', {},
            h('h3', {}, `Conversation · ${u.conversation.group}`),
            u.conversation.synopsis ? h('div', { class: 'small muted', style: { marginBottom: '6px' } }, u.conversation.synopsis) : null,
            h('div', { class: 'text-block small', style: { whiteSpace: 'normal' } }, u.conversation.lines.map((x) => h('div', {
              class: `conv-line${x.id === u.id ? ' current' : ''}`,
              role: 'button',
              tabindex: '0',
              title: x.id === u.id ? 'Current string' : 'Open this line in the editor',
              onclick: () => open(x.id).catch(fail),
              onkeydown: (e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  open(x.id).catch(fail);
                }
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
            u.glossary.map((g) => {
              const targetText = glossaryTarget(g);
              const meta = [g.type, g.gender, g.note].filter(Boolean).join(' · ');
              return h('button', {
                type: 'button',
                class: 'chip clickable',
                title: `Click to insert “${targetText}”${meta ? ` · ${meta}` : ''}`,
                onmousedown: (e) => e.preventDefault(),
                onclick: () => insertAtCursor(targetText),
              },
              h('b', {}, g.term), '→', targetText,
              g.status === 'proposed' ? h('span', { class: 'muted' }, '(proposed)') : null);
            }))
        : null,
      u.similar.length
        ? h('div', {},
            h('h3', {}, 'Similar translated lines'),
            h('div', { class: 'tm-list' }, u.similar.map((s) => {
              const pctVal = Number.isFinite(s.similarity_pct) ? s.similarity_pct : null;
              const tone = pctVal === null ? 'low' : pctVal >= 80 ? 'high' : pctVal >= 50 ? 'mid' : 'low';
              return h('div', { class: 'tm-row' },
                h('div', { class: 'tm-body' },
                  pctVal !== null ? h('span', { class: `tm-pct ${tone}` }, `${pctVal}%`) : null,
                  h('div', { class: 'tm-text' },
                    h('div', { class: 'tm-src' }, s.source),
                    h('div', { class: 'tm-tgt' }, s.target))),
                h('button', {
                  type: 'button',
                  class: 'small',
                  title: 'Fill the active translation box with this translation',
                  onmousedown: (e) => e.preventDefault(),
                  onclick: () => replaceAll(s.target),
                }, 'Use'));
            })))
        : null,
      buildHistory());
    ta.focus();
  }

  const go = () => {
    nav = { cursor: '', direction: 'next', page: 1 };
    total = null;
    f.offset = 0;
    clearSelection();
    load(true).catch(fail);
  };
  q.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
  [fieldSel, statusSel, kindSel, flagged, byRisk].forEach((el) => el.addEventListener('change', go));

  main.append(
    head('Strings', `${i.source_lang} → ${i.target_lang}`),
    h('div', { class: 'split' },
      h('div', { class: 'card strings-card' },
        h('div', { class: 'row', style: { marginBottom: '10px' } },
          q, fieldSel, statusSel, kindSel,
          h('label', { class: 'check small' }, flagged, 'With issues'),
          h('label', { class: 'check small', title: 'Model translations that show a warning sign, the most doubtful first' }, byRisk, 'Riskiest first'),
          h('button', { onclick: go }, 'Search')),
        chipsEl,
        h('div', { class: 'row between' }, info),
        bannerEl,
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, headerCb),
            h('th', {}, i.source_lang),
            h('th', {}, i.target_lang),
            h('th', { style: { width: '96px' } }, 'Status'))),
          tbody),
        pager,
        bulkBar),
      editor),
    backdrop);
  await load();
  if (params.id) open(Number(params.id)).catch(fail);
}
