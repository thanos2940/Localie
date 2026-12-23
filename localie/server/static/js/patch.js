// Dry-run patch diff preview modal with selective keep and approval preservation.
import {
  api, fail, fill, fmt, h, modal, pill, renderDiff, runJob, toast,
} from './core.js';

const PAGE_LIMIT = 200;

function plural(n, singular, pluralWord) {
  return `${fmt(n)} ${n === 1 ? singular : (pluralWord || `${singular}s`)}`;
}

function summaryToast(isGeneric, res) {
  if (isGeneric) {
    const files = res.changed?.length || 0;
    if (!files) return 'The game\'s text has not changed.';
    const imp = res.import || {};
    const keptPart = imp.kept ? `, ${fmt(imp.kept)} kept` : '';
    const demotedPart = imp.demoted ? `, ${fmt(imp.demoted)} reset (QA error)` : '';
    return `${files} file(s) changed: ${fmt(imp.added)} new, ${fmt(imp.changed)} changed${keptPart}${demotedPart}, ${fmt(imp.obsolete)} removed.`;
  }
  const keptPart = res.kept ? `, ${fmt(res.kept)} kept` : '';
  const demotedPart = res.demoted ? `, ${fmt(res.demoted)} reset (QA error)` : '';
  return `Re-imported: ${fmt(res.added)} new, ${fmt(res.changed)} changed${keptPart}${demotedPart}, ${fmt(res.obsolete)} removed.`;
}

function formatQaErrorBadge(issues) {
  const errors = (issues || []).filter((i) => i && i.level === 'error');
  if (!errors.length) return 'QA error — will reset to new';
  const parts = errors.map((e) => {
    const msg = String(e.msg || '').trim();
    const missingOnly = msg.match(/^tags\/placeholders differ from the source:\s*missing\s+([^;]+)$/i);
    if (missingOnly) return `Missing placeholder ${missingOnly[1].trim()}`;
    const cleaned = msg.replace(/^tags\/placeholders differ from the source:\s*/i, '');
    return cleaned ? cleaned.charAt(0).toUpperCase() + cleaned.slice(1) : (e.code || 'QA error');
  });
  return `${parts.join('; ')} — will reset to new`;
}

export function formatGroupSyncSummary(res) {
  const projs = res?.projects || [];
  const errs = res?.errors || [];
  const changedFiles = res?.changed_files || res?.changed || [];
  if (!changedFiles.length && !errs.length) {
    return 'The game\'s text has not changed.';
  }
  const parts = projs.map((p) => `${p.target_lang || p.target_code}: +${fmt(p.added)} new, ${fmt(p.changed)} changed, ${fmt(p.obsolete)} obsolete`);
  const headText = `${changedFiles.length} file(s) synced across ${projs.length} language${projs.length === 1 ? '' : 's'}`;
  const errNote = errs.length ? ` (${errs.length} failed)` : '';
  return parts.length ? `${headText}${errNote} — ${parts.join(' · ')}` : `${headText}${errNote}.`;
}

export async function runGroupSyncPatch({ groupId, title = 'Game', statusEl = null, onDone = null }) {
  const jobResp = await api(`/game-groups/${encodeURIComponent(groupId)}/rescan`, {
    method: 'POST',
    body: {},
  });
  const res = await runJob(jobResp.job, statusEl);
  if (statusEl) statusEl.textContent = '';

  const changedFiles = res?.changed_files || res?.changed || [];
  const errs = res?.errors || [];
  if (!changedFiles.length && !errs.length) {
    toast('The game\'s text has not changed.', 'ok');
    if (onDone) await onDone(res);
    return res;
  }

  toast(formatGroupSyncSummary(res), errs.length ? 'warn' : 'ok', { duration: 7500 });
  if (onDone) await onDone(res);
  return res;
}

export async function runPatchFlow({
  slug,
  isGeneric,
  sourceLang = 'Source',
  targetLang = 'Translation',
  statusEl,
  onApplied,
}) {
  const endpoint = isGeneric ? `/p/${slug}/game/rescan` : `/p/${slug}/import`;

  const fetchPreviewPage = async (offset) => {
    const jobResp = await api(endpoint, {
      method: 'POST',
      body: { dry_run: true, diff_offset: offset, diff_limit: PAGE_LIMIT },
    });
    return runJob(jobResp.job, statusEl);
  };

  const preview = await fetchPreviewPage(0);
  if (statusEl) statusEl.textContent = '';

  const imp = isGeneric ? (preview.import || {}) : preview;
  const changedCount = imp.changed || 0;
  const addedCount = imp.added || 0;
  const obsoleteCount = imp.obsolete || 0;

  if (isGeneric && !(preview.changed && preview.changed.length)) {
    toast('The game\'s text has not changed.', 'ok');
    return;
  }

  // Zero modified strings: skip modal, apply immediately if needed, and show summary toast directly.
  if (changedCount === 0) {
    if (addedCount > 0 || obsoleteCount > 0 || (isGeneric && preview.changed?.length)) {
      const applyJob = await api(endpoint, { method: 'POST', body: { dry_run: false } });
      const applied = await runJob(applyJob.job, statusEl);
      if (statusEl) statusEl.textContent = '';
      toast(summaryToast(isGeneric, applied), 'ok');
      if (onApplied) await onApplied(applied);
    } else {
      toast(summaryToast(isGeneric, preview), 'ok');
    }
    return;
  }

  // Open Patch Diff Preview modal.
  const totalDiffs = imp.diff_total ?? changedCount;
  let currentOffset = imp.diff_offset || 0;
  let currentDiffs = imp.diffs || [];
  let loadingPage = false;
  const qaErrorUids = new Set(imp.qa_error_uids || []);
  for (const d of currentDiffs) {
    if (d.has_qa_error) qaErrorUids.add(d.uid);
  }
  const qaErrorCount = imp.qa_error_count ?? qaErrorUids.size;

  // Selection state supports large (>200) paginated patches seamlessly:
  // when bulkKeepAll is false, keepSet holds explicitly checked UIDs;
  // when bulkKeepAll is true, excludeSet holds explicitly unchecked UIDs.
  let bulkKeepAll = false;
  const keepSet = new Set();
  const excludeSet = new Set();

  const isSelected = (uid) => (bulkKeepAll ? !excludeSet.has(uid) : keepSet.has(uid));
  const selectedCount = () => (bulkKeepAll ? Math.max(0, totalDiffs - excludeSet.size) : keepSet.size);

  const keepApprovalsCb = h('input', { type: 'checkbox', checked: false });
  const tbody = h('tbody');
  const pagerEl = h('div', { class: 'patch-pager' });
  let closeModal = () => {};

  const applyBtn = h('button', {
    type: 'button',
    class: 'primary',
    id: 'btn-apply-patch',
  });

  const cancelBtn = h('button', {
    type: 'button',
    onclick: () => closeModal(),
  }, 'Cancel');

  function updateApplyLabel() {
    applyBtn.textContent = `Apply patch update (keep ${fmt(selectedCount())})`;
  }

  function renderRows() {
    fill(tbody, currentDiffs.map((d) => {
      const hasError = Boolean(d.has_qa_error || qaErrorUids.has(d.uid));
      const cb = h('input', {
        type: 'checkbox',
        class: 'row-keep-checkbox',
        checked: isSelected(d.uid),
        'aria-label': `Keep ${d.uid}`,
        title: hasError ? 'Placeholder or tag error detected — keeping this row will still reset it to new on apply.' : undefined,
        onchange: (e) => {
          if (bulkKeepAll) {
            if (e.target.checked) excludeSet.delete(d.uid);
            else excludeSet.add(d.uid);
          } else if (e.target.checked) {
            keepSet.add(d.uid);
          } else {
            keepSet.delete(d.uid);
          }
          updateApplyLabel();
        },
      });
      const targetChildren = [
        h('div', {}, d.target || h('span', { class: 'muted' }, '—')),
      ];
      if (hasError) {
        targetChildren.push(
          h('div', { class: 'patch-mismatch-wrap' },
            h('span', { class: 'patch-mismatch-badge', 'data-qa-error': 'true' }, formatQaErrorBadge(d.qa_issues))),
        );
      }
      return h('tr', hasError ? { class: 'patch-row-error', 'data-qa-error': 'true' } : {},
        h('td', { class: 'patch-col-keep' }, cb),
        h('td', { class: 'mono small patch-col-handle' }, d.uid),
        h('td', { class: 'patch-col-diff' }, renderDiff(d.old_source, d.new_source)),
        h('td', { class: 'patch-col-target' }, ...targetChildren),
        h('td', { class: 'patch-col-status' }, pill(d.status)));
    }));
    updateApplyLabel();

    if (totalDiffs > PAGE_LIMIT) {
      const from = currentOffset + 1;
      const to = Math.min(currentOffset + currentDiffs.length, totalDiffs);
      const prevBtn = h('button', {
        type: 'button',
        class: 'small',
        disabled: loadingPage || currentOffset <= 0,
        onclick: () => loadPage(Math.max(0, currentOffset - PAGE_LIMIT)),
      }, 'Previous');
      const nextBtn = h('button', {
        type: 'button',
        class: 'small',
        disabled: loadingPage || currentOffset + PAGE_LIMIT >= totalDiffs,
        onclick: () => loadPage(currentOffset + PAGE_LIMIT),
      }, 'Next');
      fill(pagerEl,
        h('span', { class: 'small muted' }, `Showing ${fmt(from)}–${fmt(to)} of ${fmt(totalDiffs)} changed strings`),
        h('div', { class: 'row' }, prevBtn, nextBtn));
      pagerEl.style.display = 'flex';
    } else {
      pagerEl.style.display = 'none';
    }
  }

  async function loadPage(offset) {
    loadingPage = true;
    renderRows();
    try {
      const next = await fetchPreviewPage(offset);
      const nextImp = isGeneric ? (next.import || {}) : next;
      currentOffset = nextImp.diff_offset || offset;
      currentDiffs = nextImp.diffs || [];
      for (const d of currentDiffs) {
        if (d.has_qa_error) qaErrorUids.add(d.uid);
      }
    } catch (e) {
      fail(e);
    } finally {
      loadingPage = false;
      if (statusEl) statusEl.textContent = '';
      renderRows();
    }
  }

  const keepSafeBtn = h('button', {
    type: 'button',
    class: 'small patch-btn-safe',
    id: 'btn-keep-safe',
    onclick: () => {
      bulkKeepAll = true;
      keepSet.clear();
      excludeSet.clear();
      for (const uid of qaErrorUids) excludeSet.add(uid);
      renderRows();
    },
  }, 'Keep safe only');

  const keepAllBtn = h('button', {
    type: 'button',
    class: 'small',
    id: 'btn-keep-all',
    onclick: () => {
      bulkKeepAll = true;
      keepSet.clear();
      excludeSet.clear();
      renderRows();
    },
  }, 'Keep all');

  const resetAllBtn = h('button', {
    type: 'button',
    class: 'small',
    id: 'btn-reset-all',
    onclick: () => {
      bulkKeepAll = false;
      keepSet.clear();
      excludeSet.clear();
      renderRows();
    },
  }, 'Reset all');

  applyBtn.addEventListener('click', async () => {
    applyBtn.disabled = true;
    cancelBtn.disabled = true;
    keepSafeBtn.disabled = true;
    keepAllBtn.disabled = true;
    resetAllBtn.disabled = true;
    try {
      const payload = {
        dry_run: false,
        keep_approvals: keepApprovalsCb.checked,
      };
      if (bulkKeepAll) {
        payload.keep_all = true;
        payload.exclude_uids = [...excludeSet];
      } else {
        payload.keep_uids = [...keepSet];
      }
      const applyJob = await api(endpoint, { method: 'POST', body: payload });
      const applied = await runJob(applyJob.job, statusEl);
      if (statusEl) statusEl.textContent = '';
      closeModal();
      toast(summaryToast(isGeneric, applied), 'ok');
      if (onApplied) await onApplied(applied);
    } catch (e) {
      fail(e);
      applyBtn.disabled = false;
      cancelBtn.disabled = false;
      keepSafeBtn.disabled = false;
      keepAllBtn.disabled = false;
      resetAllBtn.disabled = false;
    }
  });

  renderRows();

  const summaryPillItems = [
    h('span', { class: 'pill approved' }, plural(addedCount, 'new string')),
    h('span', { class: 'pill translated' }, plural(changedCount, 'changed string')),
    h('span', { class: 'pill error' }, plural(obsoleteCount, 'removed string')),
  ];
  if (qaErrorCount > 0) {
    summaryPillItems.push(
      h('span', { class: 'pill error patch-mismatch-pill', 'data-purpose': 'patch-mismatch-pill' },
        `⚠ ${plural(qaErrorCount, 'placeholder mismatch', 'placeholder mismatches')}`),
    );
  }
  const summaryPills = h('div', { class: 'patch-summary-pills', 'data-purpose': 'patch-summary-pills' }, ...summaryPillItems);

  const toolbar = h('div', { class: 'patch-toolbar' },
    h('label', { class: 'check small patch-keep-approvals' },
      keepApprovalsCb,
      h('span', {}, 'Keep approvals for kept strings')),
    h('div', { class: 'row' }, keepSafeBtn, keepAllBtn, resetAllBtn));

  const tableWrap = h('div', { class: 'patch-table-wrap' },
    h('table', { class: 'fixed patch-diff-table' },
      h('colgroup', {},
        h('col', { style: { width: '58px' } }),
        h('col', { style: { width: '140px' } }),
        h('col', { style: { width: '36%' } }),
        h('col', { style: { width: '32%' } }),
        h('col', { style: { width: '98px' } })),
      h('thead', {}, h('tr', {},
        h('th', { class: 'patch-col-keep' }, 'Keep'),
        h('th', {}, 'Handle'),
        h('th', {}, `Source diff (${sourceLang})`),
        h('th', {}, `Current translation (${targetLang})`),
        h('th', {}, 'Status'))),
      tbody));

  const footer = [
    h('p', { class: 'modal-hint patch-footer-hint' },
      'Unchecked rows reset to new; rows with placeholder errors cannot stay approved.'),
    h('div', { class: 'row' }, cancelBtn, applyBtn),
  ];

  closeModal = modal(
    'Patch diff preview',
    h('div', { class: 'stack' }, summaryPills, toolbar, tableWrap, pagerEl),
    [],
    { footer, closeLabel: '×' },
  );
}
