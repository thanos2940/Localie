import {
  api, confirmDialog, fail, field, fill, fmt, h, head, main, modal, pill, rich, select, state, toast,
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

function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function buildPreviewRegex(find, { caseSensitive, wholeWord, regex }) {
  if (!find) return null;
  try {
    const core = regex ? find : escapeRegExp(find);
    const expr = wholeWord ? `(?<![\\p{L}\\p{N}_])(?:${core})(?![\\p{L}\\p{N}_])` : core;
    return new RegExp(expr, caseSensitive ? 'gu' : 'giu');
  } catch {
    return null;
  }
}

function highlightMatches(text, re, cls) {
  const frag = document.createDocumentFragment();
  if (!re || !text) {
    frag.append(text || '');
    return frag;
  }
  const clone = new RegExp(re.source, re.flags);
  let last = 0;
  let guard = 0;
  for (const m of text.matchAll(clone)) {
    if (guard++ > 500) break;
    if (m[0].length === 0) continue;
    frag.append(text.slice(last, m.index), h('span', { class: cls }, m[0]));
    last = m.index + m[0].length;
  }
  frag.append(text.slice(last));
  return frag;
}

function highlightAfterDiff(before, after, re, replacement, isRegex) {
  const frag = document.createDocumentFragment();
  if (!re || !before) {
    frag.append(after || '');
    return frag;
  }
  const clone = new RegExp(re.source, re.flags);
  let last = 0;
  let guard = 0;
  for (const m of before.matchAll(clone)) {
    if (guard++ > 500) break;
    if (m[0].length === 0) continue;
    frag.append(before.slice(last, m.index));
    let rep = replacement;
    if (isRegex) {
      try { rep = m[0].replace(new RegExp(re.source, re.flags.replace('g', '')), replacement); } catch { /* keep raw */ }
    }
    if (rep) frag.append(h('span', { class: 'diff-ins' }, rep));
    last = m.index + m[0].length;
  }
  frag.append(before.slice(last));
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
        h('button', { type: 'button', class: 'primary', onclick: () => openFindReplaceModal('selected') }, 'Find & Replace')));
  }

  async function runBulkAction(action) {
    const count = selectedCount();
    if (!count) return;
    if (action === 'reset') {
      if (!(await confirmDialog({
        title: 'Send strings back to queue?',
        message: `Send ${fmt(count)} string${count === 1 ? '' : 's'} back to the translation queue? Existing translations will be saved in history and cleared.`,
        confirmLabel: 'Send back',
        danger: true,
      }))) {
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

  function openFindReplaceModal(defaultScope = selectedCount() > 0 ? 'selected' : 'filtered') {
    const selCnt = selectedCount();
    const findInput = h('input', { placeholder: 'Text to find in translations…' });
    const replaceInput = h('input', { placeholder: 'Replacement text…' });
    const caseCb = h('input', { type: 'checkbox', checked: false });
    const wordCb = h('input', { type: 'checkbox', checked: false });
    const regexCb = h('input', { type: 'checkbox', checked: false });
    const scopeOptions = [];
    if (selCnt > 0) scopeOptions.push(['selected', `Selected strings (${fmt(selCnt)})`]);
    scopeOptions.push(['filtered', `Active filter (${fmt(total ?? rows.length)} strings)`]);
    const scopeSel = select(scopeOptions, selCnt > 0 ? defaultScope : 'filtered');
    const targetSel = select([
      ['target', `Translation (${i.target_lang})`],
      ['target_f', 'Feminine variant'],
    ], 'target');

    const previewArea = h('div', { class: 'stack' });
    const summaryEl = h('div', { class: 'small muted' }, 'Enter text to find and click Preview to inspect changes and validation checks before applying.');
    let closeFn = () => {};
    let previewData = null;
    let previewOffset = 0;
    const previewExcluded = new Set();

    const previewBtn = h('button', { type: 'button', onclick: () => runPreview(0) }, 'Preview');
    const applyBtn = h('button', { type: 'button', class: 'primary', disabled: true, onclick: () => runApply(false) }, 'Apply replacements');

    function invalidatePreview() {
      previewData = null;
      previewOffset = 0;
      previewExcluded.clear();
      applyBtn.disabled = true;
      applyBtn.textContent = 'Apply replacements';
      summaryEl.textContent = 'Parameters changed — click Preview to inspect matches before applying.';
      fill(previewArea);
    }

    [findInput, replaceInput].forEach((el) => {
      el.addEventListener('input', invalidatePreview);
      el.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); runPreview(0); } });
    });
    [caseCb, wordCb, regexCb, scopeSel, targetSel].forEach((el) => el.addEventListener('change', invalidatePreview));

    function buildPayload(extra = {}) {
      const baseScope = scopeSel.value === 'selected' && selCnt > 0
        ? bulkTargetPayload()
        : { filter: currentFilterObj() };
      return {
        find: findInput.value,
        replace: replaceInput.value,
        case_sensitive: caseCb.checked,
        whole_word: wordCb.checked,
        regex: regexCb.checked,
        target_field: targetSel.value,
        ...baseScope,
        exclude_ids: [...previewExcluded],
        ...extra,
      };
    }

    function updateApplyButton() {
      if (!previewData || previewData.total_matches === 0) {
        applyBtn.disabled = true;
        applyBtn.textContent = 'Apply replacements';
        return;
      }
      const includedCount = Math.max(0, previewData.total_matches - previewExcluded.size);
      applyBtn.disabled = includedCount === 0;
      applyBtn.textContent = `Apply replacements (${fmt(includedCount)})`;
    }

    function renderPreview() {
      if (!previewData) return;
      const d = previewData;
      const parts = [`${fmt(d.total_matches)} matching string${d.total_matches === 1 ? '' : 's'}`];
      if (d.skipped_locked) parts.push(`${fmt(d.skipped_locked)} locked in open task${d.skipped_locked === 1 ? '' : 's'} (skipped)`);
      if (d.error_rows) parts.push(`${fmt(d.error_rows)} with errors`);
      if (d.warning_rows) parts.push(`${fmt(d.warning_rows)} with warnings`);
      summaryEl.textContent = parts.join(' · ');

      if (!d.rows.length) {
        fill(previewArea, h('div', { class: 'empty', style: { padding: '18px' } }, d.skipped_locked
          ? 'All matching strings are currently locked in open tasks.'
          : 'No matching translations found.'));
        updateApplyButton();
        return;
      }

      const re = buildPreviewRegex(findInput.value, {
        caseSensitive: caseCb.checked,
        wholeWord: wordCb.checked,
        regex: regexCb.checked,
      });

      const allVisIncluded = d.rows.every((r) => !previewExcluded.has(r.id));
      const visHeaderCb = h('input', {
        type: 'checkbox',
        checked: allVisIncluded,
        'aria-label': 'Include all visible preview rows',
        onchange: () => {
          d.rows.forEach((r) => (visHeaderCb.checked ? previewExcluded.delete(r.id) : previewExcluded.add(r.id)));
          renderPreview();
        },
      });

      const previewTable = h('div', { class: 'replace-preview-wrap' },
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, visHeaderCb),
            h('th', { style: { width: '24%' } }, i.source_lang),
            h('th', {}, 'Before → After'),
            h('th', { style: { width: '200px' } }, 'Checks'))),
          h('tbody', {}, d.rows.map((r) => {
            const included = !previewExcluded.has(r.id);
            const rowCb = h('input', {
              type: 'checkbox',
              checked: included,
              'aria-label': `Include ${r.uid}`,
              onchange: () => {
                if (rowCb.checked) previewExcluded.delete(r.id);
                else previewExcluded.add(r.id);
                updateApplyButton();
              },
            });
            const issuesNode = r.issues.length
              ? h('div', { class: 'issues' }, r.issues.map((x) => h('div', { class: `issue ${x.level} small` }, x.msg)))
              : h('span', { class: 'pill approved' }, 'OK');
            return h('tr', { style: included ? {} : { opacity: 0.55 } },
              h('td', { class: 'col-check' }, rowCb),
              h('td', {}, h('div', { class: 'small muted cell-text' }, rich(r.source))),
              h('td', {},
                h('div', { class: 'diff-line' }, h('span', { class: 'diff-label' }, 'Before'), highlightMatches(r.before, re, 'diff-del')),
                h('div', { class: 'diff-line' }, h('span', { class: 'diff-label' }, 'After'), highlightAfterDiff(r.before, r.after, re, replaceInput.value, regexCb.checked))),
              h('td', {}, issuesNode));
          }))));

      const previewPager = d.total_matches > d.limit
        ? h('div', { class: 'pager' },
            h('span', { class: 'muted small' }, `Showing ${fmt(d.offset + 1)}–${fmt(d.offset + d.rows.length)} of ${fmt(d.total_matches)}`),
            h('button', { type: 'button', class: 'small', disabled: d.offset === 0, onclick: () => runPreview(Math.max(0, d.offset - d.limit)) }, '‹ Prev'),
            h('button', { type: 'button', class: 'small', disabled: !d.has_more, onclick: () => runPreview(d.offset + d.limit) }, 'Next ›'))
        : null;

      fill(previewArea, previewTable, previewPager);
      updateApplyButton();
    }

    async function runPreview(offset = 0) {
      if (!findInput.value) {
        toast('Enter text to find first.', 'warn');
        findInput.focus();
        return;
      }
      previewBtn.disabled = true;
      previewBtn.textContent = 'Previewing…';
      try {
        previewOffset = offset;
        const payload = buildPayload({ dry_run: true, offset: previewOffset, limit: 200, exclude_ids: [] });
        previewData = await api(`/p/${state.slug}/units/replace`, { method: 'POST', body: payload });
        renderPreview();
      } catch (e) {
        fail(e);
      } finally {
        previewBtn.disabled = false;
        previewBtn.textContent = 'Preview';
      }
    }

    async function runApply(force = false) {
      if (!previewData) return;
      const includedPreviewErrors = previewData.rows.filter((r) => !previewExcluded.has(r.id) && r.has_errors).length;
      if (includedPreviewErrors > 0 && !force) {
        if (!(await confirmDialog({
          title: 'Apply replacements with errors?',
          message: `${includedPreviewErrors} replacement${includedPreviewErrors === 1 ? '' : 's'} have validation errors. Apply them anyway?`,
          confirmLabel: 'Apply anyway',
          danger: true,
        }))) {
          return;
        }
        force = true;
      }
      applyBtn.disabled = true;
      try {
        const res = await api(`/p/${state.slug}/units/replace`, {
          method: 'POST',
          body: buildPayload({ dry_run: false, force }),
        });
        if (!res.ok && res.error_count > 0 && !force) {
          if (await confirmDialog({
            title: 'Apply replacements with errors?',
            message: `${fmt(res.error_count)} replacement${res.error_count === 1 ? '' : 's'} have validation errors. Apply them anyway?`,
            confirmLabel: 'Apply anyway',
            danger: true,
          })) {
            return runApply(true);
          }
          updateApplyButton();
          return;
        }
        closeFn();
        const lockNote = res.skipped_locked ? ` (${fmt(res.skipped_locked)} skipped: locked in open task)` : '';
        toast(`Updated ${fmt(res.updated)} string${res.updated === 1 ? '' : 's'}${lockNote}.`, res.updated ? 'ok' : 'warn');
        clearSelection();
        await load();
        if (selected) open(selected).catch(() => {});
        state.onSidebarRefresh?.();
      } catch (e) {
        fail(e);
        updateApplyButton();
      }
    }

    const body = h('div', { class: 'stack', style: { gap: '12px' } },
      h('div', { class: 'grid g2' },
        field('Find', findInput),
        field('Replace with', replaceInput)),
      h('div', { class: 'row', style: { gap: '14px' } },
        h('label', { class: 'check small' }, caseCb, 'Case-sensitive'),
        h('label', { class: 'check small' }, wordCb, 'Whole word'),
        h('label', { class: 'check small' }, regexCb, 'Regex'),
        h('span', { class: 'spacer' }),
        h('div', { class: 'row', style: { gap: '8px' } },
          h('span', { class: 'small muted' }, 'Scope:'), scopeSel,
          h('span', { class: 'small muted' }, 'Field:'), targetSel)),
      h('div', { class: 'row between' },
        summaryEl,
        h('div', { class: 'row' }, previewBtn, applyBtn)),
      previewArea);

    closeFn = modal('Find & replace', body);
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
      document.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('resize', onResize);
      return;
    }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === 'h') {
      e.preventDefault();
      if (!document.querySelector('dialog[open], .modal-back')) openFindReplaceModal();
      return;
    }
    if (e.key === 'Escape' && editor.classList.contains('drawer-open') && !document.querySelector('dialog[open], .modal-back')) {
      e.preventDefault();
      closeDrawer();
    }
  };

  const onResize = () => {
    if (!editor.isConnected) {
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
          h('button', { class: 'small', onclick: () => move(1) }, '↓'),
          h('button', { type: 'button', class: 'small editor-close', 'aria-label': 'Close editor', title: 'Close (Esc)', onclick: closeDrawer }, '✕'))),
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
          h('button', { type: 'button', onclick: go }, 'Search'),
          h('button', { type: 'button', title: 'Find & replace across selected or filtered strings (Ctrl+Shift+H)', onclick: () => openFindReplaceModal() }, 'Find & replace')),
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
