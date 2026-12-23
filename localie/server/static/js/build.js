import {
  INSTALL_LABEL, api, apiDownload, apiUpload, confirmDialog, fail, field, fill, fmt, h, head, langName, main, mb, modal, pathInput, runJob, select, state, toast,
} from './core.js';
import { runPatchFlow } from './patch.js';

const MIN_STATUS_OPTS = [
  ['translated', 'All translated strings'],
  ['checked', 'Checked & reviewed'],
  ['reviewed', 'Reviewed only'],
];
const MIN_STATUS_LABEL = Object.fromEntries(MIN_STATUS_OPTS);

const QA_GATE_OPTS = [
  ['off', 'Allow export (off)'],
  ['skip', 'Skip flagged strings (fall back)'],
  ['block', 'Block export'],
];
const QA_GATE_LABEL = Object.fromEntries(QA_GATE_OPTS);

function qaErrorInfo(qaHardErrors, minStatus) {
  if (!qaHardErrors) return { total: 0, by_code: {} };
  const scoped = qaHardErrors.by_min_status?.[minStatus];
  if (scoped) return scoped;
  return { total: qaHardErrors.total || 0, by_code: qaHardErrors.by_code || {} };
}

function formatLastExportCounts(c) {
  if (!c) return '';
  const parts = [
    `${fmt(c.translated || 0)} translated`,
    `${fmt(c.reference || 0)} from the reference`,
    `${fmt(c.source || 0)} original`,
  ];
  if (c.skipped_status) parts.push(`${fmt(c.skipped_status)} skipped by status filter`);
  if (c.skipped_qa) parts.push(`${fmt(c.skipped_qa)} skipped by QA gate`);
  return parts.join(', ');
}

function renderQaWarningBanner(slot, slug, qaHardErrors, minStatusVal, qaGateVal, exportBtn) {
  const info = qaErrorInfo(qaHardErrors, minStatusVal);
  const total = info.total || 0;
  if (exportBtn) {
    const blocked = qaGateVal === 'block' && total > 0;
    exportBtn.disabled = blocked;
    exportBtn.title = blocked ? `Resolve ${fmt(total)} hard QA error${total === 1 ? '' : 's'} to enable export` : '';
  }
  if (total <= 0) {
    fill(slot);
    return;
  }
  const entries = Object.entries(info.by_code || {}).filter(([, n]) => n > 0);
  const breakdown = entries.length ? ` (${entries.map(([code, n]) => `${fmt(n)} ${code}`).join(', ')})` : '';
  const noun = total === 1 ? 'hard QA error' : 'hard QA errors';
  const scopeText = minStatusVal === 'reviewed'
    ? 'reviewed strings'
    : minStatusVal === 'checked'
      ? 'checked & reviewed strings'
      : 'translated strings';
  const actionText = qaGateVal === 'block'
    ? 'Export is blocked until resolved.'
    : qaGateVal === 'skip'
      ? 'Flagged strings will fall back to the reference/original on export.'
      : 'These strings will be exported unless you change Hard QA errors.';
  fill(slot,
    h('div', { class: 'issue warning export-qa-banner', role: 'status' },
      h('div', { class: 'issue-main' },
        h('span', { class: 'issue-icon', 'aria-hidden': 'true' }, '⚠'),
        h('span', { class: 'issue-msg' },
          h('strong', {}, fmt(total)),
          ` ${noun} in ${scopeText}${breakdown}. ${actionText} `,
          h('a', { class: 'export-qa-link', href: `#/p/${slug}/qa` }, 'Open Quality checks')))));
}

function formatBuildDate(iso) {
  if (!iso) return '—';
  const s = iso.replace('T', ' ');
  const today = new Date().toISOString().slice(0, 10);
  return s.startsWith(today) ? `Today ${s.slice(11, 16)}` : s.slice(0, 16);
}

function sharedTmCard(slug, onApplied) {
  const card = h('div', { class: 'card' });
  let tmData = null;

  const tmxInput = h('input', {
    type: 'file',
    accept: '.tmx,.xml',
    style: { display: 'none' },
  });

  function openTmxImportModal(file, res) {
    const stats = h('div', { class: 'preview-stats' },
      h('span', { class: 'pill' }, `Format: TMX`),
      h('span', { class: 'pill approved' }, `New: ${fmt(res.new)}`),
      h('span', { class: 'pill checked' }, `Matched: ${fmt(res.matched)}`),
      res.invalid ? h('span', { class: 'pill error' }, `Invalid: ${fmt(res.invalid)}`) : null,
      res.skipped ? h('span', { class: 'pill' }, `Skipped: ${fmt(res.skipped)}`) : null);

    const rows = (res.preview || []).map((r) => h('tr', {},
      h('td', { class: 'small' }, h('div', { class: 'cell-text' }, r.source || '—')),
      h('td', { class: 'small' },
        r.old_target ? h('div', { class: 'muted cell-text' }, r.old_target) : null,
        r.new_target ? h('div', { class: 'cell-text' }, r.new_target) : null),
      h('td', {},
        h('span', { class: `pill ${r.action === 'new' ? 'approved' : r.action === 'matched' ? 'checked' : r.action === 'invalid' ? 'error' : ''}` }, r.action),
        r.reason ? h('div', { class: 'small muted', style: { marginTop: '2px' } }, r.reason) : null)));

    const table = rows.length
      ? h('table', { class: 'fixed' },
          h('colgroup', {},
            h('col', { style: { width: '34%' } }),
            h('col', { style: { width: '40%' } }),
            h('col', { style: { width: '26%' } })),
          h('thead', {}, h('tr', {}, h('th', {}, 'Source'), h('th', {}, 'Translation'), h('th', {}, 'Status'))),
          h('tbody', {}, rows))
      : h('div', { class: 'empty' }, 'No TMX segments found for this language pair.');

    let close;
    const applyBtn = h('button', {
      type: 'button',
      class: 'primary',
      disabled: !res.imported,
      onclick: async () => {
        applyBtn.disabled = true;
        try {
          const fd = new FormData();
          fd.append('file', file);
          fd.append('dry_run', 'false');
          const applied = await apiUpload(`/p/${slug}/tm/import`, fd);
          close();
          toast(`Loaded ${fmt(applied.imported)} segment(s) into workspace TM (${fmt(applied.new)} new, ${fmt(applied.matched)} matched).`, 'ok');
          await loadTm();
        } catch (e) {
          fail(e);
          applyBtn.disabled = false;
        }
      },
    }, `Load ${fmt(res.imported)} segment${res.imported === 1 ? '' : 's'} into TM`);

    close = modal(`Import TMX preview — ${file.name}`, h('div', { class: 'stack' },
      stats,
      res.invalid ? h('div', { class: 'issue warning' }, `${fmt(res.invalid)} segment(s) are missing source or target text for this language pair and will be skipped.`) : null,
      h('div', { style: { overflowX: 'auto', maxHeight: '50vh' } }, table)),
    [applyBtn]);
  }

  function openProjectPretranslateModal() {
    const conflictSel = select([
      ['fill_empty', 'Fill empty strings only'],
      ['overwrite_unapproved', 'Overwrite unapproved translations'],
    ], 'fill_empty');
    const previewWrap = h('div', { class: 'stack' },
      h('div', { class: 'muted small' }, 'Checking workspace TM for 100% exact matches…'));

    let closeFn = () => {};
    const excludedIds = new Set();

    async function runPreview() {
      fill(previewWrap, h('div', { class: 'muted small' }, 'Checking workspace TM for 100% exact matches…'));
      excludedIds.clear();
      try {
        const res = await api(`/p/${slug}/tm/pretranslate`, {
          method: 'POST',
          body: { conflict_mode: conflictSel.value, dry_run: true },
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
        fill(previewWrap, stats, h('div', { class: 'empty', style: { padding: '18px' } }, 'No exact 100% matches found for eligible unlocked strings.'));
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
              const out = await api(`/p/${slug}/tm/pretranslate`, {
                method: 'POST',
                body: { conflict_mode: conflictSel.value, dry_run: false, exclude_ids: [...excludedIds] },
              });
              closeFn();
              const parts = [`Pre-translated ${fmt(out.updated)} string${out.updated === 1 ? '' : 's'} from workspace TM.`];
              if (out.invalid) parts.push(`${fmt(out.invalid)} invalid skipped.`);
              toast(parts.join(' '), out.updated > 0 ? 'ok' : 'warn');
              if (onApplied) await onApplied();
            } catch (e) {
              fail(e);
              applyBtn.disabled = false;
            }
          },
        }, `Apply ${fmt(validCount)} match${validCount === 1 ? '' : 'es'}`);
        fill(actionsRow,
          h('span', { class: 'small muted' }, `${fmt(validCount)} valid match${validCount === 1 ? '' : 'es'} will be written.`),
          applyBtn);
      }

      const table = h('div', { style: { maxHeight: '45vh', overflow: 'auto', border: '1px solid var(--border)', borderRadius: '8px' } },
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, ''),
            h('th', { style: { width: '28%' } }, 'Source'),
            h('th', {}, 'Translation'),
            h('th', { style: { width: '16%' } }, 'From'),
            h('th', { style: { width: '20%' } }, 'Validation'))),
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
              h('td', { class: 'small' }, h('div', { class: 'cell-text' }, r.source)),
              h('td', { class: 'small' },
                r.before ? h('div', { class: 'diff-before' }, r.before) : null,
                h('div', { class: 'diff-after' }, r.after)),
              h('td', { class: 'small' }, h('span', { class: 'pill' }, r.source_project)),
              h('td', {}, r.has_error
                ? h('div', { class: 'issues' }, r.issues.map((x) => h('div', { class: `issue ${x.level} small` }, x.msg)))
                : h('span', { class: 'pill approved' }, 'ok')));
          }))));

      updateApply();
      fill(previewWrap,
        stats,
        res.preview_truncated ? h('div', { class: 'small muted' }, `Showing first ${fmt(res.rows.length)} of ${fmt(res.matched)} matches.`) : null,
        table,
        actionsRow);
    }

    conflictSel.addEventListener('change', runPreview);
    closeFn = modal('Pre-translate project (100% TM)', h('div', { class: 'stack' },
      field('Conflict rule', conflictSel),
      previewWrap), []);
    runPreview();
  }

  tmxInput.addEventListener('change', async () => {
    const file = tmxInput.files?.[0];
    tmxInput.value = '';
    if (!file) return;
    try {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('dry_run', 'true');
      const res = await apiUpload(`/p/${slug}/tm/import`, fd);
      openTmxImportModal(file, res);
    } catch (e) { fail(e); }
  });

  function renderCard() {
    if (!tmData) {
      fill(card, h('h2', {}, 'Shared Translation Memory'), h('div', { class: 'small muted' }, 'Loading workspace TM…'));
      return;
    }
    const pairLabel = `${tmData.source_lang || 'English'} → ${tmData.target_lang || tmData.target_code} · ${fmt(tmData.total_segments)} segments`;

    const projList = tmData.projects && tmData.projects.length
      ? h('ul', { class: 'tm-projects-list' },
          tmData.projects.map((p) => h('li', { class: 'tm-project-row' },
            h('span', {}, p.name, p.is_current ? h('span', { class: 'pill', style: { marginLeft: '6px' } }, 'this project') : null),
            h('span', { class: 'tm-project-count' }, fmt(p.count)))))
      : h('div', { class: 'tm-projects-list' },
          h('div', { class: 'tm-project-row muted small' }, 'No indexed segments for this language pair yet. Approve strings, import a TMX file, or sync workspace projects.'));

    const shareCb = h('input', {
      type: 'checkbox',
      checked: Boolean(tmData.share_tm),
      onchange: async () => {
        shareCb.disabled = true;
        try {
          tmData = await api(`/p/${slug}/tm/settings`, { method: 'PUT', body: { share_tm: shareCb.checked } });
          if (state.info?.settings) state.info.settings.share_tm = tmData.share_tm;
          toast(tmData.share_tm ? 'Sharing approved strings with workspace TM.' : 'Paused sharing with workspace TM.', 'ok');
          renderCard();
        } catch (e) {
          shareCb.checked = !shareCb.checked;
          fail(e);
        } finally { shareCb.disabled = false; }
      },
    });

    const autoCb = h('input', {
      type: 'checkbox',
      checked: Boolean(tmData.auto_pretranslate_tm),
      onchange: async () => {
        autoCb.disabled = true;
        try {
          tmData = await api(`/p/${slug}/tm/settings`, { method: 'PUT', body: { auto_pretranslate_tm: autoCb.checked } });
          if (state.info?.settings) state.info.settings.auto_pretranslate_tm = tmData.auto_pretranslate_tm;
          toast(tmData.auto_pretranslate_tm ? 'Auto-pre-translate on source import enabled.' : 'Auto-pre-translate on source import disabled.', 'ok');
          renderCard();
        } catch (e) {
          autoCb.checked = !autoCb.checked;
          fail(e);
        } finally { autoCb.disabled = false; }
      },
    });

    const preBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: () => openProjectPretranslateModal(),
    }, 'Pre-translate project (100% TM)');

    const importTmxBtn = h('button', {
      type: 'button',
      onclick: () => tmxInput.click(),
    }, 'Import TMX…');

    const exportTmxBtn = h('button', {
      type: 'button',
      onclick: async () => {
        exportTmxBtn.disabled = true;
        try {
          const name = await apiDownload(`/p/${slug}/tm/export`, `workspace-tm-${tmData.source_code || 'en'}-${tmData.target_code || 'el'}.tmx`);
          toast(`Downloaded ${name}.`, 'ok');
        } catch (e) { fail(e); } finally { exportTmxBtn.disabled = false; }
      },
    }, 'Export workspace TMX');

    const syncBtn = h('button', {
      type: 'button',
      class: 'small',
      onclick: async () => {
        syncBtn.disabled = true;
        try {
          const res = await api(`/p/${slug}/tm/sync`, { method: 'POST', body: { all_projects: true } });
          tmData = res;
          toast(`Synced ${fmt(res.synced)} segment(s) across workspace projects.`, 'ok');
          renderCard();
        } catch (e) { fail(e); } finally { syncBtn.disabled = false; }
      },
    }, 'Sync workspace TM');

    fill(card,
      h('div', { class: 'tm-card-head' },
        h('h2', {}, 'Shared Translation Memory'),
        h('span', { class: 'pill approved' }, pairLabel)),
      h('div', { class: 'tm-grid' },
        h('div', {},
          h('div', { class: 'small muted' }, 'Contributing workspace projects'),
          projList,
          h('div', { class: 'tm-toggles' },
            h('label', { class: 'check' }, shareCb, 'Share approved strings with workspace TM'),
            h('label', { class: 'check' }, autoCb, 'Auto-pre-translate 100% matches on source import'))),
        h('div', { class: 'tm-actions-box' },
          preBtn,
          h('div', { class: 'tm-actions-row' }, importTmxBtn, exportTmxBtn),
          tmxInput,
          h('div', { class: 'tm-sync-row' },
            h('span', { class: 'small muted' }, 'Exact matches pass placeholder checks before updating unlocked strings.'),
            syncBtn))));
  }

  async function loadTm() {
    try {
      tmData = await api(`/p/${slug}/tm`);
      renderCard();
    } catch (e) {
      fill(card, h('h2', {}, 'Shared Translation Memory'), h('div', { class: 'small muted' }, `Could not load workspace TM: ${e.message}`));
    }
  }

  renderCard();
  loadTm();
  return card;
}

function interchangeCard(slug, getExportOpts, onApplied) {
  let activeFmt = 'xliff';
  const fmtDefs = [['csv', 'CSV'], ['xliff', 'XLIFF 1.2'], ['po', 'PO'], ['tmx', 'TMX']];
  const fmtSeg = h('div', { class: 'format-seg', role: 'group', 'aria-label': 'Interchange format' });
  const renderSeg = () => {
    fill(fmtSeg, fmtDefs.map(([id, label]) => h('button', {
      type: 'button',
      class: activeFmt === id ? 'active' : '',
      'aria-pressed': activeFmt === id ? 'true' : 'false',
      onclick: () => { activeFmt = id; renderSeg(); },
    }, label)));
  };
  renderSeg();

  const scopeSel = select([
    ['active', 'All active strings'],
    ['untranslated', 'Untranslated only'],
    ['translated', 'Translated only'],
    ['flagged', 'Flagged only'],
  ], 'active');
  const conflictSel = select([
    ['fill_empty', 'Fill empty only'],
    ['overwrite_unapproved', 'Overwrite unapproved only'],
    ['overwrite_all', 'Overwrite all'],
  ], 'overwrite_unapproved');

  const exportBtn = h('button', {
    type: 'button',
    onclick: async () => {
      exportBtn.disabled = true;
      try {
        const qs = new URLSearchParams({ format: activeFmt, scope: scopeSel.value });
        const name = await apiDownload(`/p/${slug}/interchange/export?${qs}`, `${slug}.${activeFmt === 'xliff' ? 'xliff' : activeFmt}`);
        toast(`Downloaded ${name}.`, 'ok');
      } catch (e) { fail(e); } finally { exportBtn.disabled = false; }
    },
  }, 'Export file');

  const fileInput = h('input', {
    type: 'file',
    accept: '.csv,.tsv,.xlf,.xliff,.po,.pot,.tmx',
    style: { display: 'none' },
  });

  function openPreviewModal(file, res) {
    const stats = h('div', { class: 'preview-stats' },
      h('span', { class: 'pill' }, `Format: ${(res.format || '').toUpperCase()}`),
      h('span', { class: 'pill checked' }, `Matched: ${fmt(res.matched)}`),
      h('span', { class: 'pill approved' }, `Will update: ${fmt(res.updated)}`),
      h('span', { class: 'pill' }, `Skipped: ${fmt(res.skipped)}`),
      res.unknown_uids ? h('span', { class: 'pill proposed' }, `Unknown UIDs: ${fmt(res.unknown_uids)}`) : null,
      res.invalid ? h('span', { class: 'pill error' }, `Validation errors: ${fmt(res.invalid)}`) : null);

    const previewRows = (res.preview || []).map((r) => h('tr', {},
      h('td', { class: 'small mono' }, r.uid),
      h('td', { class: 'small' }, h('div', { class: 'cell-text' }, r.source || '—')),
      h('td', { class: 'small' },
        r.old_target ? h('div', { class: `muted cell-text${r.action === 'skipped' ? '' : ' preview-old'}` }, r.old_target) : null,
        r.new_target ? h('div', { class: 'cell-text preview-new' }, r.new_target) : null),
      h('td', {},
        h('span', { class: `pill ${r.action === 'update' ? 'approved' : r.action === 'invalid' ? 'error' : r.action === 'unknown' ? 'proposed' : ''}` }, r.action),
        r.reason ? h('div', { class: `small ${r.action === 'invalid' ? 'preview-err' : 'muted'}`, style: { marginTop: '2px' } }, r.reason) : null,
        ...(r.warnings || []).map((w) => h('div', { class: 'small', style: { marginTop: '2px', color: 'var(--warn, #b45309)' } }, w)))));

    const notices = [];
    if (res.preview_truncated) {
      notices.push(`Showing first ${fmt(previewRows.length)} of ${fmt(res.preview_total ?? previewRows.length)} previewable rows.`);
    }
    if (res.errors_truncated) {
      notices.push(`Showing first ${fmt((res.errors || []).length)} of ${fmt(res.invalid)} validation errors.`);
    }
    if (res.invalid) {
      notices.push(`${fmt(res.invalid)} row(s) failed placeholder or markup validation and will be skipped.`);
    }

    const table = previewRows.length
      ? h('table', { class: 'fixed' },
          h('colgroup', {},
            h('col', { style: { width: '18%' } }), h('col', { style: { width: '26%' } }),
            h('col', { style: { width: '34%' } }), h('col', { style: { width: '22%' } })),
          h('thead', {}, h('tr', {}, h('th', {}, 'UID'), h('th', {}, 'Source'), h('th', {}, 'Translation'), h('th', {}, 'Action'))),
          h('tbody', {}, previewRows))
      : h('div', { class: 'empty' }, 'No changes to preview.');

    let close = () => {};
    const cancelBtn = h('button', {
      type: 'button',
      onclick: () => close(),
    }, 'Cancel');

    const applyBtn = h('button', {
      type: 'button',
      class: 'primary',
      disabled: !res.updated,
      onclick: async () => {
        applyBtn.disabled = true;
        try {
          const fd = new FormData();
          fd.append('file', file);
          fd.append('conflict_mode', res.conflict_mode);
          fd.append('dry_run', 'false');
          const applied = await apiUpload(`/p/${slug}/interchange/import`, fd);
          close();
          toast(`Imported ${fmt(applied.updated)} translation(s) (${fmt(applied.skipped)} skipped).`, 'ok');
          if (onApplied) await onApplied();
        } catch (e) {
          fail(e);
          applyBtn.disabled = false;
        }
      },
    }, `Apply ${fmt(res.updated)} update${res.updated === 1 ? '' : 's'}`);

    close = modal(`Import preview — ${file.name}`, h('div', { class: 'stack' },
      stats,
      notices.length ? h('div', { class: 'issue warning preview-banner' }, notices.join(' ')) : null,
      h('div', { style: { overflowX: 'auto' } }, table)),
    [], {
      footer: [
        h('span', { class: 'small muted' }, 'Dry-run preview. No changes have been saved yet.'),
        h('div', { class: 'row' }, cancelBtn, applyBtn),
      ],
    });
  }

  fileInput.addEventListener('change', async () => {
    const file = fileInput.files?.[0];
    fileInput.value = '';
    if (!file) return;
    importBtn.disabled = true;
    try {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('conflict_mode', conflictSel.value);
      fd.append('dry_run', 'true');
      const res = await apiUpload(`/p/${slug}/interchange/import`, fd);
      openPreviewModal(file, res);
    } catch (e) { fail(e); } finally { importBtn.disabled = false; }
  });

  const importBtn = h('button', {
    type: 'button',
    class: 'primary',
    onclick: () => fileInput.click(),
  }, 'Import translations…');

  // Right column: Standalone builds
  const buildsBody = h('tbody', {}, h('tr', {}, h('td', { colspan: '3', class: 'small muted' }, 'Loading builds…')));
  const buildsFooter = h('div', { class: 'builds-footer small muted' });
  const buildStatus = h('span', { class: 'progress-msgs' });
  let buildsList = [];
  let showAllBuilds = false;

  function renderBuilds() {
    if (!buildsList.length) {
      fill(buildsBody, h('tr', {}, h('td', { colspan: '3', class: 'small muted' }, 'No standalone builds yet.')));
      fill(buildsFooter);
      return;
    }
    const visible = showAllBuilds ? buildsList : buildsList.slice(0, 5);
    fill(buildsBody, visible.map((b) => h('tr', {},
      h('td', { class: 'small mono' }, b.file_name || b.name),
      h('td', { class: 'small muted' }, formatBuildDate(b.at)),
      h('td', { class: 'num' }, h('button', {
        type: 'button',
        class: 'small',
        onclick: async (e) => {
          const btn = e.target;
          btn.disabled = true;
          try {
            const name = await apiDownload(`/p/${slug}/builds/${encodeURIComponent(b.name)}/download`, b.file_name || b.name);
            toast(`Downloaded ${name}.`, 'ok');
          } catch (err) { fail(err); } finally { btn.disabled = false; }
        },
      }, 'Download')))));
    if (buildsList.length > 5) {
      fill(buildsFooter,
        showAllBuilds
          ? `Showing all ${fmt(buildsList.length)} builds — `
          : `Showing 5 of ${fmt(buildsList.length)} builds — `,
        h('button', {
          type: 'button',
          class: 'link-btn',
          onclick: () => {
            showAllBuilds = !showAllBuilds;
            renderBuilds();
          },
        }, showAllBuilds ? 'Show fewer' : `Show all ${fmt(buildsList.length)} builds`));
    } else {
      fill(buildsFooter);
    }
  }

  async function loadBuilds() {
    try {
      buildsList = await api(`/p/${slug}/builds`);
      renderBuilds();
    } catch (e) {
      fill(buildsBody, h('tr', {}, h('td', { colspan: '3', class: 'small muted' }, `Could not load builds: ${e.message}`)));
      fill(buildsFooter);
    }
  }
  loadBuilds();

  const createBuildBtn = h('button', {
    type: 'button',
    onclick: async () => {
      createBuildBtn.disabled = true;
      try {
        const opts = typeof getExportOpts === 'function' ? getExportOpts() : {};
        const payload = typeof opts === 'string'
          ? { fallback: opts }
          : { fallback: opts.fallback, min_status: opts.min_status, qa_gate: opts.qa_gate };
        const j = await api(`/p/${slug}/build`, { method: 'POST', body: payload });
        const r = await runJob(j.job, buildStatus);
        buildStatus.textContent = '';
        const extra = [];
        if (r.counts?.skipped_status) extra.push(`${fmt(r.counts.skipped_status)} skipped by status`);
        if (r.counts?.skipped_qa) extra.push(`${fmt(r.counts.skipped_qa)} skipped by QA`);
        const suffix = extra.length ? `, ${extra.join(', ')}` : '';
        toast(`Standalone build created (${fmt(r.counts?.translated || 0)} translated strings${suffix}).`, 'ok');
        await loadBuilds();
      } catch (e) {
        fail(e);
        buildStatus.textContent = '';
      } finally {
        createBuildBtn.disabled = false;
      }
    },
  }, 'Create standalone build');

  return h('div', { class: 'card' },
    h('h2', {}, 'Interchange & offline review'),
    h('div', { class: 'interchange-grid' },
      h('div', { class: 'interchange-col' },
        h('div', {},
          h('h3', { style: { marginTop: 0 } }, 'String interchange'),
          h('div', { style: { marginBottom: '12px' } },
            h('div', { class: 'small muted', style: { marginBottom: '5px' } }, 'Format'),
            fmtSeg),
          h('div', { class: 'grid g2', style: { marginBottom: '12px' } },
            field('Export scope', scopeSel),
            field('Import conflict rule', conflictSel))),
        h('div', {},
          h('div', { class: 'row' }, exportBtn, importBtn, fileInput),
          h('p', { class: 'small muted', style: { marginTop: '8px', marginBottom: 0 } },
            'Imports show a dry-run preview before updating translations.'))),
      h('div', { class: 'interchange-col' },
        h('div', {},
          h('h3', { style: { marginTop: 0 } }, 'Standalone builds'),
          h('div', { class: 'builds-table-wrap' },
            h('table', {},
              h('thead', {}, h('tr', {}, h('th', {}, 'Build file'), h('th', {}, 'Date'), h('th', { class: 'num' }, ''))),
              buildsBody)),
          buildsFooter),
        h('div', {},
          h('div', { class: 'row' }, createBuildBtn, buildStatus),
          h('p', { class: 'small muted', style: { marginTop: '8px', marginBottom: 0 } },
            'Build a shareable package without modifying your game folder.')))));
}

export async function buildPage() {
  const i = state.info;
  const slug = state.slug;
  const head1 = head('Game files & export', `${i.game_name} is read and written where it is installed — nothing large is copied to Localie's drive.`);
  const loading = h('div', { class: 'card muted' }, 'Checking the game files…');
  main.append(head1, loading);
  let g = await api(`/p/${slug}/game`);
  loading.remove();
  const body = h('div', { class: 'stack', style: { gap: '14px' } });
  main.append(body);
  if (g.generic) return genericGamePage(g, body);

  const langPill = (l) => ({
    source: h('span', { class: 'pill approved' }, `original ${i.source_lang}`),
    translated: h('span', { class: 'pill proposed' }, 'translated'),
    other: h('span', { class: 'pill' }, 'unknown content'),
  }[l] || h('span', { class: 'pill error' }, 'missing'));

  async function runAction(btn, fn) {
    btn.disabled = true;
    try { await fn(); } catch (e) { fail(e); } finally { btn.disabled = false; }
  }

  function render() {
    const dir = pathInput(g.game_dir, 'e.g. S:\\Games\\Baldurs Gate 3', { folder: true });
    const srcOverride = h('input', { value: i.settings.game_source_file || '', placeholder: g.source?.path || 'default: from the game folder' });
    const ctxOverride = h('input', { value: i.settings.game_context_files || '', placeholder: (g.context_files || []).map((c) => c.path).join(';') || 'default: Gustav.pak;Shared.pak' });
    const workDir = h('input', { value: i.settings.work_dir || '', placeholder: g.work_dir || 'default: next to the game folder' });
    const saveDir = h('button', {
      class: 'primary',
      onclick: (e) => runAction(e.target, async () => {
        g = await api(`/p/${slug}/game`, {
          method: 'PUT',
          body: { game_dir: dir.input.value, game_source_file: srcOverride.value, game_context_files: ctxOverride.value, work_dir: workDir.value },
        });
        state.info = await api(`/p/${slug}`);
        toast('Saved.', 'ok');
        render();
      }),
    }, 'Save');
    const detected = (g.detected || []).filter((d) => d.toLowerCase() !== (g.game_dir || '').toLowerCase());
    const folderCard = h('div', { class: 'card' },
      h('h2', {}, 'Game folder'),
      field('Where the game is installed', dir.el),
      detected.length ? h('div', { class: 'row small', style: { marginTop: '6px' } }, h('span', { class: 'muted' }, 'Found:'),
        detected.map((d) => h('button', { class: 'small', onclick: () => { dir.input.value = d; } }, d))) : null,
      h('details', { style: { marginTop: '8px' } },
        h('summary', { class: 'small muted', style: { cursor: 'pointer' } }, 'Use files from other places'),
        h('div', { class: 'stack', style: { marginTop: '8px' } },
          field('Localization file', srcOverride, 'Leave empty to use the one inside the game folder.'),
          field('Data files with conversations', ctxOverride, 'Separate several files with ;'),
          field('Work folder (temporary files, on the game\'s disk)', workDir))),
      h('div', { class: 'row', style: { marginTop: '10px' } }, saveDir));

    const refreshInfo = async () => {
      state.info = await api(`/p/${slug}`);
      g = await api(`/p/${slug}/game`);
      render();
    };

    if (!g.configured) {
      fill(body, folderCard, sharedTmCard(slug, refreshInfo), interchangeCard(slug, () => ({
        fallback: i.settings.build_fallback || 'reference',
        min_status: g.export_min_status || i.settings.export_min_status || 'translated',
        qa_gate: g.export_qa_gate || i.settings.export_qa_gate || 'off',
      }), refreshInfo));
      return;
    }

    const candidate = pathInput('', `an original ${g.source?.path?.split('\\').pop() || 'file'} — only needed if the game's own file is already translated`);
    const src = g.source || {};
    const bak = g.backup || {};
    const fileRow = (label, f, extra) => h('tr', {},
      h('td', {}, label),
      h('td', { class: 'small mono' }, f?.path || '—'),
      h('td', {}, f?.exists ? (f.language === undefined ? h('span', { class: 'pill approved' }, 'found') : langPill(f.language)) : langPill(null)),
      h('td', { class: 'num small' }, f?.exists ? mb(f.size) : ''),
      h('td', { class: 'small muted' }, f?.modified ? f.modified.replace('T', ' ') : ''),
      h('td', {}, extra || ''));
    const needOriginal = !(bak.exists && bak.language === 'source');
    const filesCard = h('div', { class: 'card' },
      h('h2', {}, 'Files'),
      h('table', {}, h('tbody', {},
        fileRow("Game's localization file", src),
        fileRow('Original (backup)', bak, g.using_backup ? h('span', { class: 'pill checked' }, 'project source') : null),
        (g.context_files || []).map((c) => fileRow('Conversation data', c)))),
      needOriginal ? h('div', { class: 'issue warning', style: { margin: '10px 0' } },
        src.language === 'source'
          ? `The game's file is the original ${i.source_lang}. Back it up next to it before the first export.`
          : `The game's file is not the original (${src.language || 'missing'}). Point to an original copy so it can be backed up next to the game's file — Localie never takes a translated file as the original.`) : null,
      needOriginal && src.language !== 'source' ? field('Original copy', candidate.el) : null,
      h('div', { class: 'row', style: { marginTop: '10px' } },
        needOriginal || !g.using_backup ? h('button', {
          class: needOriginal ? 'primary' : '',
          onclick: (e) => runAction(e.target, async () => {
            const r = await api(`/p/${slug}/game/original`, { method: 'POST', body: { candidate: candidate.input.value } });
            g = r.status;
            toast(r.copied_from ? `Original backed up from ${r.copied_from}.` : 'The project now reads its source from the backup.', 'ok');
            render();
          }),
        }, needOriginal ? 'Back up the original' : 'Use the backup as the source') : null,
        bak.exists ? h('button', {
          class: 'danger',
          onclick: async (e) => {
            const btn = e.currentTarget;
            if (!(await confirmDialog({
              title: 'Put the original back?',
              message: 'Put the original back into the game? Your translation stays in Localie and you can export again any time.',
              confirmLabel: 'Put original back',
              danger: true,
            }))) return;
            runAction(btn, async () => {
              const r = await api(`/p/${slug}/game/restore`, { method: 'POST' });
              toast(`Restored ${r.restored}.`, 'ok');
              g = await api(`/p/${slug}/game`);
              render();
            });
          },
        }, 'Put the original back') : null),
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, `Project source: ${g.project_source || '—'}. After a game patch, the next export notices the new original, refreshes the backup and re-imports the text (translations of unchanged lines are kept).`));

    const mode = select([['manual', 'Only when I click Export'], ['batch', 'After translation batches'], ['interval', 'Every few minutes while translating']], g.export_mode || 'manual');
    const gap = h('input', { type: 'number', min: 1, value: g.export_min_gap || 3, style: { width: '80px' } });
    const interval = h('input', { type: 'number', min: 1, value: g.export_interval || 15, style: { width: '80px' } });
    const fallback = select([['reference', 'the reference translation, then the original'], ['source', 'the original text']], i.settings.build_fallback);
    const minStatus = select(MIN_STATUS_OPTS, g.export_min_status || i.settings.export_min_status || 'translated');
    const qaGate = select(QA_GATE_OPTS, g.export_qa_gate || i.settings.export_qa_gate || 'off');
    const qaBannerSlot = h('div', { class: 'export-qa-banner-slot' });
    const exportStatus = h('span', { class: 'progress-msgs' });
    const last = g.last_export;
    const exportNowBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: async (e) => {
        const btn = e.currentTarget;
        const targetPath = g.source?.path || g.game_dir || '—';
        const ok = await confirmDialog({
          title: 'Export to the game?',
          message: h('div', { class: 'stack', style: { gap: '6px' } },
            h('p', { style: { margin: 0 } }, 'Write the translated localization file into your game folder?'),
            h('div', { class: 'small' }, h('b', {}, 'Target path: '), h('span', { class: 'mono' }, targetPath)),
            h('div', { class: 'small' }, h('b', {}, 'Files: '), '1 file'),
            h('div', { class: 'small' }, h('b', {}, 'Install mode: '), `replace — ${INSTALL_LABEL.replace}`),
            h('div', { class: 'small' }, h('b', {}, 'Include translations: '), MIN_STATUS_LABEL[minStatus.value] || minStatus.value),
            h('div', { class: 'small' }, h('b', {}, 'Hard QA errors: '), QA_GATE_LABEL[qaGate.value] || qaGate.value)),
          confirmLabel: 'Export to game',
        });
        if (!ok) return;
        runAction(btn, async () => {
          const j = await api(`/p/${slug}/game/export`, {
            method: 'POST',
            body: { fallback: fallback.value, min_status: minStatus.value, qa_gate: qaGate.value },
          });
          const r = await runJob(j.job, exportStatus);
          toast(`Exported ${fmt(r.counts.translated)} translated strings into the game.${r.game_updated ? ' The game had been updated: source re-imported.' : ''}`, 'ok');
          exportStatus.textContent = '';
          g = await api(`/p/${slug}/game`);
          render();
        });
      },
    }, 'Export to the game now');
    const syncQaBanner = () => renderQaWarningBanner(qaBannerSlot, slug, g.qa_hard_errors, minStatus.value, qaGate.value, exportNowBtn);
    minStatus.addEventListener('change', syncQaBanner);
    qaGate.addEventListener('change', syncQaBanner);
    syncQaBanner();

    const exportCard = h('div', { class: 'card' },
      h('h2', {}, 'Export into the game'),
      h('div', { class: 'stack', style: { gap: '10px' } },
        field('Export automatically', mode),
        field('Untranslated strings use', fallback),
        field('Include translations', minStatus),
        field('Hard QA errors', qaGate)),
      h('div', { class: 'row', style: { marginTop: '8px' } }, field('At most every (minutes, after batches)', gap), field('Every (minutes, timed)', interval)),
      qaBannerSlot,
      h('div', { class: 'row', style: { marginTop: '10px' } },
        h('button', {
          onclick: (e) => runAction(e.target, async () => {
            g = await api(`/p/${slug}/game`, {
              method: 'PUT',
              body: {
                export_mode: mode.value,
                export_min_gap: Number(gap.value) || 3,
                export_interval: Number(interval.value) || 15,
                build_fallback: fallback.value,
                export_min_status: minStatus.value,
                export_qa_gate: qaGate.value,
              },
            });
            state.info = await api(`/p/${slug}`);
            toast('Export settings saved.', 'ok');
            render();
          }),
        }, 'Save settings'),
        exportNowBtn,
        exportStatus),
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, last
        ? `Last export: ${last.at.replace('T', ' ').slice(0, 19)} — ${formatLastExportCounts(last.counts)} (${last.reason}).`
        : 'Not exported yet.'),
      h('p', { class: 'small muted' }, 'The new file is written next to the game\'s file, verified, then swapped in. If the game is running (file in use), the export waits for the next chance.'));

    const ctxStatus = h('span', { class: 'progress-msgs' });
    const c = g.context;
    const ctxCard = h('div', { class: 'card' },
      h('h2', {}, 'Conversation context'),
      h('p', {}, c
        ? `${fmt(c.lines)} strings linked to ${fmt(c.dialogs)} conversations; speaker known for ${c.named_pct}% (${fmt(c.characters)} characters). Read ${c.at.replace('T', ' ').slice(0, 16)}.`
        : 'Not read yet. Reading the conversations puts each line in its scene, in story order, with the speaker, the scene synopsis and the writers\' stage notes — batches then follow whole conversations.'),
      h('div', { class: 'row' },
        h('button', {
          class: c ? '' : 'primary',
          onclick: (e) => runAction(e.target, async () => {
            const j = await api(`/p/${slug}/game/context`, { method: 'POST' });
            const r = await runJob(j.job, ctxStatus);
            toast(`Linked ${fmt(r.lines)} strings to ${fmt(r.dialogs)} conversations.`, 'ok');
            ctxStatus.textContent = '';
            g = await api(`/p/${slug}/game`);
            render();
          }),
        }, c ? 'Read again (after a game patch)' : 'Read conversations from the game'),
        ctxStatus),
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, 'Read directly from the game\'s data files; only small character files are converted temporarily in the work folder.'));

    fill(body, folderCard, h('div', { class: 'grid g2' }, filesCard, exportCard), sharedTmCard(slug, refreshInfo), interchangeCard(slug, () => ({
      fallback: fallback.value,
      min_status: minStatus.value,
      qa_gate: qaGate.value,
    }), refreshInfo), ctxCard);
  }
  render();
}

function genericGamePage(g, body) {
  const i = state.info;
  const slug = state.slug;
  async function runAction(btn, fn) {
    btn.disabled = true;
    try { await fn(); } catch (e) { fail(e); } finally { btn.disabled = false; }
  }
  const reload = async () => { g = await api(`/p/${slug}/game`); render(); };

  function render() {
    const status = h('span', { class: 'progress-msgs' });
    const engine = g.engine || {};
    const folderCard = h('div', { class: 'card' },
      h('h2', {}, 'Game folder'),
      h('div', { class: 'mono small' }, g.game_dir || '—'),
      h('div', { class: 'small muted', style: { marginTop: '4px' } }, `${engine.name || 'Unknown engine'}${g.game_exists ? '' : ' — the folder is not there any more'}`),
      h('div', { class: 'row', style: { marginTop: '10px' } },
        h('button', {
          onclick: (e) => runAction(e.target, async () => {
            await runPatchFlow({
              slug,
              isGeneric: true,
              sourceLang: state.info?.source_lang,
              targetLang: state.info?.target_lang,
              statusEl: status,
              onApplied: async () => {
                state.info = await api(`/p/${slug}`);
                await reload();
              },
            });
          }),
        }, 'Re-read the game (after a patch)'),
        status));

    const rows = g.files.map((f) => h('tr', {},
      h('td', { class: 'small mono' }, f.path, f.members.length
        ? h('div', { class: 'muted' }, f.members.length > 3 ? `${f.members.slice(0, 3).join(', ')} … (${f.members.length} files)` : f.members.join(', '))
        : null),
      h('td', { class: 'num' }, fmt(f.strings)),
      h('td', { class: 'small' }, INSTALL_LABEL[f.install] || f.install, f.writes ? h('div', { class: 'muted mono' }, [].concat(f.writes).slice(0, 2).join(', ')) : null),
      h('td', {}, !f.exists
        ? h('span', { class: 'pill error' }, 'missing')
        : f.exported || f.installed
          ? h('span', { class: 'pill approved' }, 'translated')
          : h('span', { class: 'pill' }, 'original'),
      f.backup ? h('span', { class: 'pill checked', style: { marginLeft: '4px' } }, 'original kept') : null)));

    const filesCard = h('div', { class: 'card' },
      h('h2', {}, 'Files'),
      h('table', {},
        h('thead', {}, h('tr', {}, h('th', {}, 'In the game'), h('th', { class: 'num' }, 'Strings'), h('th', {}, 'Written back as'), h('th', {}, 'Now'))),
        h('tbody', {}, rows)));

    const mode = select([['manual', 'Only when I click Export'], ['batch', 'After translation batches'], ['interval', 'Every few minutes while translating']], g.export_mode || 'manual');
    const gap = h('input', { type: 'number', min: 1, value: g.export_min_gap || 3, style: { width: '80px' } });
    const interval = h('input', { type: 'number', min: 1, value: g.export_interval || 15, style: { width: '80px' } });
    const fallback = select([['reference', 'the reference translation, then the original'], ['source', 'the original text']], i.settings.build_fallback);
    const minStatus = select(MIN_STATUS_OPTS, g.export_min_status || i.settings.export_min_status || 'translated');
    const qaGate = select(QA_GATE_OPTS, g.export_qa_gate || i.settings.export_qa_gate || 'off');
    const qaBannerSlot = h('div', { class: 'export-qa-banner-slot' });
    const exportStatus = h('span', { class: 'progress-msgs' });
    const last = g.last_export;
    const exportNowBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: async (e) => {
        const btn = e.currentTarget;
        const fileCount = (g.files || []).length;
        const modes = [...new Set((g.files || []).map((f) => f.install).filter(Boolean))];
        const modeText = modes.length
          ? modes.map((m) => (INSTALL_LABEL[m] ? `${m} — ${INSTALL_LABEL[m]}` : m)).join('; ')
          : 'default';
        const ok = await confirmDialog({
          title: 'Export to the game?',
          message: h('div', { class: 'stack', style: { gap: '6px' } },
            h('p', { style: { margin: 0 } }, 'Write translated files into your game folder?'),
            h('div', { class: 'small' }, h('b', {}, 'Target game folder: '), h('span', { class: 'mono' }, g.game_dir || '—')),
            h('div', { class: 'small' }, h('b', {}, 'Files: '), `${fmt(fileCount)} file${fileCount === 1 ? '' : 's'}`),
            h('div', { class: 'small' }, h('b', {}, 'Install mode: '), modeText),
            h('div', { class: 'small' }, h('b', {}, 'Include translations: '), MIN_STATUS_LABEL[minStatus.value] || minStatus.value),
            h('div', { class: 'small' }, h('b', {}, 'Hard QA errors: '), QA_GATE_LABEL[qaGate.value] || qaGate.value)),
          confirmLabel: 'Export to game',
        });
        if (!ok) return;
        runAction(btn, async () => {
          const j = await api(`/p/${slug}/game/export`, {
            method: 'POST',
            body: { fallback: fallback.value, min_status: minStatus.value, qa_gate: qaGate.value },
          });
          const r = await runJob(j.job, exportStatus);
          exportStatus.textContent = '';
          if (r.problems?.length) r.problems.forEach((p) => toast(p, 'error'));
          const fnote = r.fonts_applied ? ` (+ ${r.fonts_applied} font replacement${r.fonts_applied > 1 ? 's' : ''})` : '';
          toast(`Exported ${fmt(r.counts.translated)} translated strings${fnote} into the game.`, 'ok');
          await reload();
        });
      },
    }, 'Export to the game now');
    const syncQaBanner = () => renderQaWarningBanner(qaBannerSlot, slug, g.qa_hard_errors, minStatus.value, qaGate.value, exportNowBtn);
    minStatus.addEventListener('change', syncQaBanner);
    qaGate.addEventListener('change', syncQaBanner);
    syncQaBanner();

    const exportCard = h('div', { class: 'card' },
      h('h2', {}, 'Export into the game'),
      h('div', { class: 'stack', style: { gap: '10px' } },
        field('Export automatically', mode),
        field('Untranslated strings use', fallback),
        field('Include translations', minStatus),
        field('Hard QA errors', qaGate)),
      h('div', { class: 'row', style: { marginTop: '8px' } }, field('At most every (minutes, after batches)', gap), field('Every (minutes, timed)', interval)),
      qaBannerSlot,
      h('div', { class: 'row', style: { marginTop: '10px' } },
        h('button', {
          onclick: (e) => runAction(e.target, async () => {
            await api(`/p/${slug}/game`, {
              method: 'PUT',
              body: {
                export_mode: mode.value,
                export_min_gap: Number(gap.value) || 3,
                export_interval: Number(interval.value) || 15,
                build_fallback: fallback.value,
                export_min_status: minStatus.value,
                export_qa_gate: qaGate.value,
              },
            });
            state.info = await api(`/p/${slug}`);
            toast('Export settings saved.', 'ok');
            await reload();
          }),
        }, 'Save settings'),
        exportNowBtn,
        h('button', {
          class: 'danger',
          onclick: async (e) => {
            const btn = e.currentTarget;
            if (!(await confirmDialog({
              title: 'Put the originals back?',
              message: 'Put the original files back into the game? Your translation stays in Localie.',
              confirmLabel: 'Put originals back',
              danger: true,
            }))) return;
            runAction(btn, async () => {
              const r = await api(`/p/${slug}/game/restore`, { method: 'POST' });
              toast(`Restored ${r.restored.length} file(s).${r.kept.length ? ` Kept ${r.kept.length} that Localie did not write.` : ''}`, 'ok');
              await reload();
            });
          },
        }, 'Put the originals back'),
        exportStatus),
      last?.problems?.length ? h('div', { class: 'stack', style: { marginTop: '8px' } }, last.problems.map((p) => h('div', { class: 'issue warning' }, p))) : null,
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, last
        ? `Last export: ${last.at.replace('T', ' ').slice(0, 19)} — ${formatLastExportCounts(last.counts)} (${last.reason})${last.fonts_applied ? ` · ${last.fonts_applied} font(s) patched` : ''}.`
        : 'Not exported yet.'),
      h('p', { class: 'small muted' }, 'Each file is written, read back and checked before it replaces the game\'s copy. Set the game to its original language (usually English) to see the translation. If the game is running, the export waits for the next chance.'));

    const targetLabel = state.info?.target_lang || langName(state.info?.target_code) || 'target language';
    const fontsCard = h('div', { class: 'card' }, h('h2', {}, `Fonts & ${targetLabel} glyph repair`), h('div', { class: 'small muted' }, 'Checking game fonts…'));
    const loadFonts = async () => {
      try {
        const fd = await api(`/p/${slug}/fonts`);
        const missing = fd.fonts || [];
        const lib = fd.library || [];
        const reps = { ...(fd.replacements || {}) };
        const fontStatus = h('span', { class: 'progress-msgs' });
        if (!missing.length) {
          fill(fontsCard,
            h('h2', {}, 'Fonts & glyph compatibility'),
            h('div', { class: 'issue ok' }, `All checked game fonts support ${fd.script} letters (or no replaceable .ufont/.ttf/.otf fonts were found).`));
          return;
        }
        const selects = new Map();
        const libOpts = [['', 'Keep original (do not replace)'], ...lib.map((c) => [c.id, `${c.name} (${c.style}${c.weight === 'bold' ? ', bold' : ''})`])];
        const multiOpts = [['__keep_multi_atlas__', 'Keep original font — enable TMP multi-atlas'], ['', 'Do not patch']];
        const frows = missing.map((f) => {
          const cur = reps[f.key] || {};
          const isMulti = f.action === 'tmp_multi_atlas';
          const sel = select(isMulti ? multiOpts : libOpts, cur.font_id || '');
          selects.set(f.key, { sel, f, reason: cur.reason || '' });
          const covPct = Math.round((f.coverage || 0) * 100);
          const badge = isMulti
            ? h('span', { class: 'pill proposed', title: `Original font supports ${targetLabel}; single-page TMP atlas is full` }, 'atlas full')
            : h('span', { class: `pill ${covPct < 50 ? 'error' : 'proposed'}` }, `${covPct}% ${fd.script}`);
          return h('tr', {},
            h('td', {},
              h('div', { style: { fontWeight: 600 } }, f.name, f.engine_fallback ? h('span', { class: 'pill', style: { marginLeft: '6px' } }, 'fallback') : null),
              h('div', { class: 'small mono muted' }, f.member || f.path)),
            h('td', {}, badge),
            h('td', {}, sel, cur.reason ? h('div', { class: 'small muted', style: { marginTop: '3px' } }, cur.reason) : null));
        });
        const saveFonts = async () => {
          const payload = {};
          for (const [k, { sel, f, reason }] of selects.entries()) {
            if (sel.value) {
              const entry = {
                font_id: sel.value,
                reason: sel.value === (reps[k]?.font_id || '') ? reason : 'Chosen manually',
                path: f.path, member: f.member, container: f.container, install: f.install, name: f.name,
              };
              for (const extra of ['action', 'path_id', 'settings_path_id', 'fallback_path_id', 'font_path_id']) {
                if (f[extra] !== undefined && f[extra] !== null && f[extra] !== '') entry[extra] = f[extra];
              }
              payload[k] = entry;
            }
          }
          await api(`/p/${slug}/fonts`, { method: 'PUT', body: { replacements: payload } });
          toast(`Saved ${Object.keys(payload).length} font repair(s). Click "Export to the game now" to apply them.`, 'ok');
          await loadFonts();
        };
        const autoMatch = (e) => runAction(e.target, async () => {
          const j = await api(`/p/${slug}/fonts/match`, { method: 'POST' });
          const r = await runJob(j.job, fontStatus);
          fontStatus.textContent = '';
          toast(r.used_ai
            ? `AI matched ${r.count} font(s) by style (${r.model || 'default'}). Click "Export to the game now" to apply.`
            : `Matched ${r.count} font(s) by style. Click "Export to the game now" to apply.`, 'ok');
          await loadFonts();
        });
        fill(fontsCard,
          h('div', { class: 'row between', style: { marginBottom: '8px' } },
            h('div', {},
              h('h2', { style: { marginBottom: '2px' } }, `Fonts needing ${fd.script} repair (${missing.length})`),
              h('div', { class: 'small muted' }, 'Replacements are applied automatically into patch paks, rebuilt Unity assets, or backed-up loose fonts when you click Export.')),
            h('div', { class: 'row' },
              h('button', { class: 'primary', onclick: autoMatch }, 'Auto-match with AI'),
              h('button', { onclick: (e) => runAction(e.target, saveFonts) }, 'Save font choices'),
              fontStatus)),
          h('table', {},
            h('thead', {}, h('tr', {}, h('th', {}, 'Game font'), h('th', { style: { width: '110px' } }, 'Coverage'), h('th', {}, 'Replacement font'))),
            h('tbody', {}, frows)));
      } catch (e) {
        fill(fontsCard, h('h2', {}, 'Fonts'), h('div', { class: 'small muted' }, `Could not inspect fonts: ${e.message}`));
      }
    };
    loadFonts();

    const refreshGeneric = async () => {
      state.info = await api(`/p/${slug}`);
      await reload();
    };
    fill(body, h('div', { class: 'grid g2' }, folderCard, exportCard), sharedTmCard(slug, refreshGeneric), interchangeCard(slug, () => ({
      fallback: fallback.value,
      min_status: minStatus.value,
      qa_gate: qaGate.value,
    }), refreshGeneric), fontsCard, filesCard);
  }
  render();
}
