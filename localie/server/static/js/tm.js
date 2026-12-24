import {
  api, apiDownload, apiUpload, fail, field, fill, fmt, h, head, main, modal, select, state, toast,
} from './core.js';

function makeInfoIcon() {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('class', 'tm-scope-icon');
  svg.setAttribute('aria-hidden', 'true');
  const circle = document.createElementNS(ns, 'circle');
  circle.setAttribute('cx', '12');
  circle.setAttribute('cy', '12');
  circle.setAttribute('r', '10');
  const line1 = document.createElementNS(ns, 'path');
  line1.setAttribute('stroke-linecap', 'round');
  line1.setAttribute('d', 'M12 16v-4');
  const line2 = document.createElementNS(ns, 'path');
  line2.setAttribute('stroke-linecap', 'round');
  line2.setAttribute('d', 'M12 8h.01');
  svg.append(circle, line1, line2);
  return svg;
}

function sharedTmCard(slug, onApplied) {
  const card = h('div', { class: 'card' });
  let tmData = null;
  let tmxUploading = false;
  let importTmxBtn = null;

  function syncTmxUploadBtn() {
    if (!importTmxBtn) return;
    importTmxBtn.disabled = tmxUploading;
    importTmxBtn.textContent = tmxUploading ? 'Parsing TMX…' : 'Import TMX…';
  }

  const tmxInput = h('input', {
    type: 'file',
    accept: '.tmx,.xml',
    style: { display: 'none' },
  });

  function openTmxImportModal(file, res) {
    const stats = h('div', { class: 'preview-stats' },
      h('span', { class: 'pill' }, 'Format: TMX'),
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

    let close = () => {};
    const cancelBtn = h('button', {
      type: 'button',
      onclick: () => close(),
    }, 'Cancel');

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
    [], {
      footer: [
        h('span', { class: 'small muted' }, 'Dry-run preview. No changes have been saved yet.'),
        h('div', { class: 'row' }, cancelBtn, applyBtn),
      ],
    });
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

      const allRows = res.rows || [];
      const eligibleRows = allRows.filter((r) => !r.has_error);
      const rowCheckboxes = [];

      const selectAllCb = h('input', {
        type: 'checkbox',
        'aria-label': 'Select all eligible matches',
        checked: eligibleRows.length > 0,
        disabled: eligibleRows.length === 0,
        onchange: () => {
          const checkAll = selectAllCb.checked;
          for (const { id, cb } of rowCheckboxes) {
            cb.checked = checkAll;
            if (checkAll) excludedIds.delete(id);
            else excludedIds.add(id);
          }
          syncSelectAll();
          updateApply();
        },
      });

      function syncSelectAll() {
        if (!eligibleRows.length) {
          selectAllCb.checked = false;
          selectAllCb.indeterminate = false;
          selectAllCb.disabled = true;
          return;
        }
        const selectedCount = rowCheckboxes.filter(({ cb }) => cb.checked).length;
        selectAllCb.checked = selectedCount === eligibleRows.length;
        selectAllCb.indeterminate = selectedCount > 0 && selectedCount < eligibleRows.length;
      }

      const table = h('div', { style: { maxHeight: '45vh', overflow: 'auto', border: '1px solid var(--border)', borderRadius: '8px' } },
        h('table', { class: 'fixed' },
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, selectAllCb),
            h('th', { style: { width: '28%' } }, 'Source'),
            h('th', {}, 'Translation'),
            h('th', { style: { width: '16%' } }, 'From'),
            h('th', { style: { width: '20%' } }, 'Validation'))),
          h('tbody', {}, allRows.map((r) => {
            const cb = h('input', {
              type: 'checkbox',
              checked: !r.has_error,
              disabled: r.has_error,
              onchange: (e) => {
                if (e.target.checked) excludedIds.delete(r.id);
                else excludedIds.add(r.id);
                syncSelectAll();
                updateApply();
              },
            });
            if (!r.has_error) rowCheckboxes.push({ id: r.id, cb });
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

      syncSelectAll();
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
    if (!file || tmxUploading) return;
    tmxUploading = true;
    syncTmxUploadBtn();
    try {
      const fd = new FormData();
      fd.append('file', file);
      fd.append('dry_run', 'true');
      const res = await apiUpload(`/p/${slug}/tm/import`, fd);
      openTmxImportModal(file, res);
    } catch (e) {
      fail(e);
    } finally {
      tmxUploading = false;
      syncTmxUploadBtn();
    }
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
            h('span', {}, p.name, p.is_current ? h('span', { class: 'pill checked', style: { marginLeft: '6px' } }, 'this project') : null),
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

    importTmxBtn = h('button', {
      type: 'button',
      disabled: tmxUploading,
      onclick: () => { if (!tmxUploading) tmxInput.click(); },
    }, tmxUploading ? 'Parsing TMX…' : 'Import TMX…');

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
      h('div', { class: 'tm-scope-note' },
        makeInfoIcon(),
        h('span', {}, 'Workspace-wide scope: TMX files here update the shared memory index for 100% pre-translation and do not overwrite project strings directly.')),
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
    tmData = null;
    renderCard();
    try {
      tmData = await api(`/p/${slug}/tm`);
      renderCard();
    } catch (e) {
      const retryBtn = h('button', {
        type: 'button',
        class: 'small',
        onclick: () => loadTm(),
      }, 'Retry');
      fill(card,
        h('h2', {}, 'Shared Translation Memory'),
        h('div', { class: 'row between', style: { gap: '12px', alignItems: 'center' } },
          h('div', { class: 'small muted' }, `Could not load workspace TM: ${e.message || String(e)}`),
          retryBtn));
    }
  }

  loadTm();
  return card;
}

function projectInterchangeCard(slug, projectName, onApplied) {
  let activeFmt = 'xliff';
  const fmtDefs = [['csv', 'CSV'], ['xliff', 'XLIFF 1.2'], ['po', 'PO'], ['tmx', 'TMX']];
  const fmtSeg = h('div', { class: 'format-seg', role: 'group', 'aria-label': 'Export format' });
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

  return h('div', { class: 'card' },
    h('div', { class: 'tm-card-head' },
      h('h2', {}, 'Project string interchange'),
      h('span', { class: 'pill' }, 'This project only')),
    h('p', { class: 'interchange-scope-note' },
      `Project scope: CSV, XLIFF 1.2, PO, and TMX exports and imports apply only to ${projectName} strings and show a dry-run preview before saving.`),
    h('div', { class: 'interchange-grid', style: { paddingTop: '14px', borderTop: '1px solid var(--border)' } },
      h('div', { class: 'interchange-col' },
        h('div', { class: 'stack', style: { gap: '12px' } },
          h('h3', { style: { margin: 0 } }, 'Export'),
          h('div', {},
            h('div', { class: 'small muted', style: { marginBottom: '5px' } }, 'Export format'),
            fmtSeg),
          field('Export scope', scopeSel)),
        h('div', { style: { marginTop: '14px' } }, exportBtn)),
      h('div', { class: 'interchange-col' },
        h('div', { class: 'stack', style: { gap: '12px' } },
          h('h3', { style: { margin: 0 } }, 'Import'),
          h('p', { class: 'small muted', style: { margin: 0 } }, 'Format is detected automatically (CSV, XLIFF 1.2, PO, TMX).'),
          field('Import conflict rule', conflictSel)),
        h('div', { style: { marginTop: '14px' } }, importBtn, fileInput))));
}

export async function tmPage() {
  const i = state.info;
  const slug = state.slug;
  const projectName = i?.name || slug;

  const refreshInfo = async () => {
    state.info = await api(`/p/${slug}`);
    if (state.onSidebarRefresh) await state.onSidebarRefresh();
  };

  const body = h('div', { class: 'stack', style: { gap: '14px' } },
    sharedTmCard(slug, refreshInfo),
    projectInterchangeCard(slug, projectName, refreshInfo));

  main.append(
    head('TM & interchange', "Reuse approved translations across projects or exchange this project's strings for offline review."),
    body,
  );
}
