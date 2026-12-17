import {
  api, fail, field, fill, fmt, h, head, main, modal, pill, rich, select, state, toast,
} from './core.js';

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
  let rows = [], total = 0, activeId = null;
  const checked = new Set();
  const excluded = new Set();
  let selectAllMatching = false;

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
  const headerCb = h('input', {
    type: 'checkbox',
    'aria-label': 'Select all strings on this page',
    onchange: () => {
      if (headerCb.checked) {
        rows.forEach((u) => {
          if (selectAllMatching) excluded.delete(u.id);
          else checked.add(u.id);
        });
      } else if (selectAllMatching) {
        clearSelection();
        return;
      } else {
        rows.forEach((u) => checked.delete(u.id));
      }
      syncSelectionUI();
    },
  });
  const tbody = h('tbody');
  const info = h('span', { class: 'muted small' });
  const selBanner = h('div');
  const bulkBar = h('div', { class: 'bulk-bar', role: 'region', 'aria-label': 'Bulk actions', hidden: true });
  const editor = h('div', { class: 'card editor' }, h('div', { class: 'empty' }, 'Select a string to edit it.'));
  const pager = h('div', { class: 'pager' });

  function isRowChecked(id) {
    return selectAllMatching ? !excluded.has(id) : checked.has(id);
  }

  function selectedCount() {
    return selectAllMatching ? Math.max(0, total - excluded.size) : checked.size;
  }

  function activeFilterPayload() {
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

  function selectionScopePayload() {
    if (selectAllMatching) {
      return { filter: activeFilterPayload(), exclude_ids: [...excluded] };
    }
    return { ids: [...checked] };
  }

  function clearSelection() {
    checked.clear();
    excluded.clear();
    selectAllMatching = false;
    syncSelectionUI();
  }

  function syncSelectionUI() {
    const count = selectedCount();
    const pageCheckedCount = rows.filter((u) => isRowChecked(u.id)).length;
    headerCb.checked = rows.length > 0 && pageCheckedCount === rows.length;
    headerCb.indeterminate = pageCheckedCount > 0 && pageCheckedCount < rows.length;

    [...tbody.children].forEach((tr, idx) => {
      const u = rows[idx];
      if (!u) return;
      const isChk = isRowChecked(u.id);
      tr.classList.toggle('bulk-selected', isChk);
      const cb = tr.querySelector('td.cb-col input[type="checkbox"]');
      if (cb) cb.checked = isChk;
    });

    // Cross-page selection banner
    if (selectAllMatching) {
      fill(selBanner, h('div', { class: 'selection-banner' },
        h('span', {}, `All ${fmt(count)} matching strings selected`),
        h('span', {}, '·'),
        h('button', { type: 'button', class: 'link-btn', onclick: clearSelection }, 'Clear selection')));
    } else if (count > 0 && count < total) {
      const pageLabel = pageCheckedCount === count
        ? `${fmt(count)} selected on this page`
        : `${fmt(count)} selected`;
      fill(selBanner, h('div', { class: 'selection-banner' },
        h('span', {}, pageLabel),
        h('span', {}, '·'),
        h('button', {
          type: 'button',
          class: 'link-btn',
          onclick: () => {
            selectAllMatching = true;
            checked.clear();
            excluded.clear();
            syncSelectionUI();
          },
        }, `Select all ${fmt(total)} matching strings`)));
    } else {
      fill(selBanner);
    }

    // Floating bulk actions bar
    bulkBar.hidden = count === 0;
    if (count > 0) {
      fill(bulkBar,
        h('div', { class: 'row', style: { gap: '6px' } },
          h('span', { class: 'bulk-count' }, `${fmt(count)} selected`),
          h('button', { type: 'button', class: 'primary small', onclick: () => runBulk('approve') }, 'Approve'),
          h('button', { type: 'button', class: 'small', onclick: () => runBulk('skip') }, 'Skip'),
          h('button', { type: 'button', class: 'small', onclick: () => runBulk('unskip') }, 'Un-skip'),
          h('button', { type: 'button', class: 'small', onclick: () => openFindReplace('selected') }, 'Find & replace'),
          h('button', { type: 'button', class: 'danger small', onclick: () => runBulk('reset') }, 'Reset')),
        h('button', { type: 'button', class: 'bulk-clear', onclick: clearSelection }, 'Clear'));
    } else {
      fill(bulkBar);
    }
  }

  async function runBulk(action) {
    const count = selectedCount();
    if (!count) return;
    if (action === 'reset') {
      if (!confirm(`Reset ${fmt(count)} selected string${count === 1 ? '' : 's'}? This clears their translations and sends them back to the queue.`)) {
        return;
      }
    }
    try {
      const res = await api(`/p/${state.slug}/units/bulk`, {
        method: 'POST',
        body: { action, ...selectionScopePayload() },
      });
      const verb = { approve: 'Approved', skip: 'Skipped', unskip: 'Un-skipped', reset: 'Reset' }[action] || 'Updated';
      const skipNotes = [];
      if (res.skipped_locked) skipNotes.push(`${fmt(res.skipped_locked)} locked in open task${res.skipped_locked === 1 ? '' : 's'}`);
      if (res.skipped_other) {
        const reason = action === 'approve' ? 'untranslated' : 'unchanged';
        skipNotes.push(`${fmt(res.skipped_other)} ${reason}`);
      }
      const suffix = skipNotes.length ? ` (skipped: ${skipNotes.join(', ')})` : '';
      toast(`${verb} ${fmt(res.updated)} string${res.updated === 1 ? '' : 's'}${suffix}.`, res.updated ? 'ok' : 'warn');
      clearSelection();
      await load();
      if (activeId) open(activeId).catch(fail);
      state.onSidebarRefresh?.();
    } catch (e) {
      fail(e);
    }
  }

  function openFindReplace(initialScope) {
    const selCnt = selectedCount();
    const defaultScope = initialScope === 'selected' && selCnt > 0 ? 'selected' : (selCnt > 0 && initialScope !== 'filtered' ? 'selected' : 'filtered');
    const findInput = h('input', { placeholder: 'Text or pattern to find…', style: { width: '100%' } });
    const replaceInput = h('input', { placeholder: 'Replacement text (leave empty to remove)…', style: { width: '100%' } });
    const caseCb = h('input', { type: 'checkbox' });
    const wordCb = h('input', { type: 'checkbox' });
    const regexCb = h('input', { type: 'checkbox' });
    const scopeOptions = [];
    if (selCnt > 0) scopeOptions.push(['selected', `Selected strings (${fmt(selCnt)})`]);
    scopeOptions.push(['filtered', `Active filter (${fmt(total)} strings)`]);
    const scopeSel = select(scopeOptions, selCnt > 0 ? defaultScope : 'filtered');
    const targetSel = select([
      ['target', `Translation (${i.target_lang})`],
      ['target_f', 'Feminine variant'],
    ], 'target');

    const previewArea = h('div', { class: 'stack' });
    const summaryEl = h('div', { class: 'small muted' }, 'Enter search text and click Preview to inspect changes before applying.');
    let previewData = null;
    let previewOffset = 0;
    const previewExcluded = new Set();
    let closeModal = () => {};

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
        ? selectionScopePayload()
        : { filter: activeFilterPayload(), exclude_ids: [] };
      const combinedExclude = [...new Set([...(baseScope.exclude_ids || []), ...previewExcluded])];
      return {
        find: findInput.value,
        replace: replaceInput.value,
        case_sensitive: caseCb.checked,
        whole_word: wordCb.checked,
        regex: regexCb.checked,
        target_field: targetSel.value,
        ...(baseScope.ids !== undefined ? { ids: baseScope.ids } : { filter: baseScope.filter }),
        exclude_ids: combinedExclude,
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
        fill(previewArea, h('div', { class: 'empty' }, d.skipped_locked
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
            h('th', { class: 'cb-col' }, visHeaderCb),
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
              ? h('div', { class: 'issues' }, r.issues.map((x) => h('div', { class: `issue ${x.level}`, style: { fontSize: '11.5px', padding: '3px 6px' } }, x.msg)))
              : h('span', { class: 'pill approved' }, 'OK');
            return h('tr', { style: included ? {} : { opacity: 0.55 } },
              h('td', { class: 'cb-col' }, rowCb),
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
        const payload = buildPayload({ dry_run: true, offset: previewOffset, limit: 200 });
        // Do not exclude previewExcluded during preview fetch so unchecked rows stay visible and toggleable
        const baseScope = scopeSel.value === 'selected' && selCnt > 0
          ? selectionScopePayload()
          : { filter: activeFilterPayload(), exclude_ids: [] };
        payload.exclude_ids = baseScope.exclude_ids || [];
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
        if (!confirm(`${includedPreviewErrors} replacement${includedPreviewErrors === 1 ? '' : 's'} have validation errors. Apply them anyway?`)) {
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
          if (confirm(`${fmt(res.error_count)} replacement${res.error_count === 1 ? '' : 's'} have validation errors. Apply them anyway?`)) {
            return runApply(true);
          }
          updateApplyButton();
          return;
        }
        closeModal();
        const lockNote = res.skipped_locked ? ` (${fmt(res.skipped_locked)} skipped: locked in open task)` : '';
        toast(`Updated ${fmt(res.updated)} string${res.updated === 1 ? '' : 's'}${lockNote}.`, res.updated ? 'ok' : 'warn');
        await load();
        if (activeId) open(activeId).catch(fail);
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

    closeModal = modal('Find & replace', body);
    findInput.focus();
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
    tbody.replaceChildren(...rows.map((u, idx) => {
      const isChk = isRowChecked(u.id);
      const cb = h('input', {
        type: 'checkbox',
        checked: isChk,
        'aria-label': `Select row ${idx + 1}`,
        onclick: (e) => e.stopPropagation(),
        onchange: () => {
          if (selectAllMatching) {
            if (cb.checked) excluded.delete(u.id);
            else excluded.add(u.id);
          } else {
            if (cb.checked) checked.add(u.id);
            else checked.delete(u.id);
          }
          syncSelectionUI();
        },
      });
      return h('tr', {
        class: `clickable${activeId === u.id ? ' selected' : ''}${isChk ? ' bulk-selected' : ''}`,
        onclick: () => open(u.id),
      },
      h('td', { class: 'cb-col', onclick: (e) => e.stopPropagation() }, cb),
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
    syncSelectionUI();
    const page = Math.floor(f.offset / f.limit) + 1;
    const pages = Math.max(1, Math.ceil(total / f.limit));
    pager.replaceChildren(
      h('span', { class: 'muted small' }, `Page ${page} of ${fmt(pages)}`),
      h('button', { disabled: f.offset === 0, onclick: () => { f.offset = Math.max(0, f.offset - f.limit); load().catch(fail); } }, '‹ Prev'),
      h('button', { disabled: f.offset + f.limit >= total, onclick: () => { f.offset += f.limit; load().catch(fail); } }, 'Next ›'));
  }

  async function open(id) {
    activeId = id;
    [...tbody.children].forEach((tr, idx) => tr.classList.toggle('selected', rows[idx]?.id === id));
    const u = await api(`/p/${state.slug}/units/${id}`);
    renderEditor(u);
  }

  function move(delta) {
    const idx = rows.findIndex((r) => r.id === activeId);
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
        toast(`Saved${r.propagated ? ` (+${r.propagated} identical strings)` : ''}.`, 'ok');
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
      u.history.length
        ? h('details', {},
            h('summary', { class: 'small muted', style: { cursor: 'pointer', marginTop: '10px' } }, `History (${u.history.length})`),
            u.history.map((x) => h('div', { class: 'small', style: { marginTop: '4px' } }, h('span', { class: 'muted' }, `${x.at} · ${x.origin}: `), x.target)))
        : null);
    ta.focus();
  }

  const go = () => { f.offset = 0; f.code = ''; clearSelection(); load().catch(fail); };
  q.addEventListener('keydown', (e) => { if (e.key === 'Enter') go(); });
  [fieldSel, statusSel, kindSel, flagged, byRisk].forEach((el) => el.addEventListener('change', go));

  const onShortcut = (e) => {
    if (!document.body.contains(tbody)) {
      window.removeEventListener('keydown', onShortcut);
      return;
    }
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === 'h') {
      e.preventDefault();
      if (!document.querySelector('.modal-back')) openFindReplace();
    }
  };
  window.addEventListener('keydown', onShortcut);

  main.append(
    head('Strings', `${i.source_lang} → ${i.target_lang}`),
    h('div', { class: 'split' },
      h('div', { class: 'card' },
        h('div', { class: 'row', style: { marginBottom: '10px' } },
          q, fieldSel, statusSel, kindSel,
          h('label', { class: 'check small' }, flagged, 'With issues'),
          h('label', { class: 'check small', title: 'Model translations that show a warning sign, the most doubtful first' }, byRisk, 'Riskiest first'),
          h('button', { type: 'button', onclick: go }, 'Search'),
          h('button', { type: 'button', title: 'Find & replace across selected or filtered strings (Ctrl+Shift+H)', onclick: () => openFindReplace() }, 'Find & replace')),
        h('div', { class: 'row between', style: { marginBottom: '6px' } }, info, selBanner),
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'cb-col' }, headerCb),
            h('th', {}, i.source_lang),
            h('th', {}, i.target_lang),
            h('th', { style: { width: '96px' } }, 'Status'))),
          tbody),
        pager,
        bulkBar),
      editor));
  await load();
  if (params.id) open(Number(params.id)).catch(fail);
}
