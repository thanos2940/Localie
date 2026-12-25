import {
  INSTALL_LABEL, api, apiDownload, confirmDialog, fail, field, fill, fmt, h, head, langName, main, mb, modal, pathInput, registerDirtyGuard, runJob, select, state, tableWrap, toast,
} from './core.js';
import { runGroupSyncPatch, runPatchFlow } from './patch.js';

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

export function createQaGateController({
  slug,
  getQaHardErrors,
  getMinStatus,
  getQaGate,
  bannerSlot = null,
  exportBtn = null,
  canExport = () => true,
  exportDisabledTitle = '',
  isExportBusy = () => false,
}) {
  let buildBtn = null;
  let buildBlockedSlot = null;
  let isBuildBusy = () => false;

  function compute() {
    const minStatusVal = getMinStatus();
    const qaGateVal = getQaGate();
    const info = qaErrorInfo(getQaHardErrors(), minStatusVal);
    const total = info.total || 0;
    const blocked = qaGateVal === 'block' && total > 0;
    const noun = total === 1 ? 'hard QA error' : 'hard QA errors';
    return { info, total, blocked, noun, minStatusVal, qaGateVal };
  }

  function sync() {
    const { info, total, blocked, noun, minStatusVal, qaGateVal } = compute();
    if (exportBtn) {
      const allowed = Boolean(canExport());
      const busy = Boolean(isExportBusy());
      exportBtn.disabled = busy || !allowed || blocked;
      if (!allowed) {
        exportBtn.title = exportDisabledTitle || '';
      } else if (blocked) {
        exportBtn.title = `Resolve ${fmt(total)} ${noun} to enable export`;
      } else {
        exportBtn.title = '';
      }
    }
    if (buildBtn) {
      const busy = Boolean(isBuildBusy());
      buildBtn.disabled = busy || blocked;
      buildBtn.title = blocked ? `Resolve ${fmt(total)} ${noun} to enable standalone builds` : '';
    }
    if (buildBlockedSlot) {
      if (blocked) {
        fill(buildBlockedSlot,
          `Blocked by ${fmt(total)} ${noun} · `,
          h('a', { class: 'export-qa-link', href: `#/p/${slug}/qa` }, 'Open Quality checks'));
      } else {
        fill(buildBlockedSlot);
      }
    }
    if (bannerSlot) {
      if (total <= 0) {
        fill(bannerSlot);
      } else {
        const entries = Object.entries(info.by_code || {}).filter(([, n]) => n > 0);
        const breakdown = entries.length ? ` (${entries.map(([code, n]) => `${fmt(n)} ${code}`).join(', ')})` : '';
        const scopeText = minStatusVal === 'reviewed'
          ? 'reviewed strings'
          : minStatusVal === 'checked'
            ? 'checked & reviewed strings'
            : 'translated strings';
        const actionText = qaGateVal === 'block'
          ? 'Export and standalone builds are blocked until resolved.'
          : qaGateVal === 'skip'
            ? 'Flagged strings will fall back to the reference/original on export.'
            : 'These strings will be exported unless you change Hard QA errors.';
        fill(bannerSlot,
          h('div', { class: 'issue warning export-qa-banner', role: 'status' },
            h('div', { class: 'issue-main' },
              h('span', { class: 'issue-icon', 'aria-hidden': 'true' }, '⚠'),
              h('span', { class: 'issue-msg' },
                h('strong', {}, fmt(total)),
                ` ${noun} in ${scopeText}${breakdown}. ${actionText} `,
                h('a', { class: 'export-qa-link', href: `#/p/${slug}/qa` }, 'Open Quality checks')))));
      }
    }
    return { total, blocked };
  }

  return {
    compute,
    sync,
    attachBuildControls(btn, blockedSlot, busyFn = () => false) {
      buildBtn = btn;
      buildBlockedSlot = blockedSlot;
      isBuildBusy = busyFn;
      sync();
    },
  };
}

function makeUnsavedIndicator() {
  return h('span', { class: 'unsaved-indicator hidden', role: 'status' }, 'Unsaved changes');
}

function setIndicatorDirty(el, dirty) {
  if (!el) return;
  const cls = new Set((el.className || '').split(/\s+/).filter(Boolean));
  if (dirty) cls.delete('hidden');
  else cls.add('hidden');
  el.className = [...cls].join(' ');
}

function cardHeader(title, unsavedEl) {
  return h('div', { class: 'card-head-row' }, h('h2', {}, title), unsavedEl);
}

function confirmExportDialog({ title, details, hasUnsavedExport }) {
  return new Promise((resolve) => {
    let settled = false;
    let closeFn = () => {};
    const finish = (choice) => {
      if (settled) return;
      settled = true;
      resolve(choice);
    };

    const cancelBtn = h('button', {
      type: 'button',
      onclick: () => {
        finish('cancel');
        closeFn();
      },
    }, 'Cancel');

    const exportBtn = h('button', {
      type: 'button',
      class: hasUnsavedExport ? '' : 'primary',
      onclick: () => {
        finish('export');
        closeFn();
      },
    }, 'Export to game');

    const saveAndExportBtn = hasUnsavedExport
      ? h('button', {
          type: 'button',
          class: 'primary',
          onclick: () => {
            finish('save-and-export');
            closeFn();
          },
        }, 'Save settings & export')
      : null;

    const body = h('div', { class: 'stack' },
      details,
      hasUnsavedExport
        ? h('div', { class: 'issue warning small' }, 'You have unsaved export settings. Save them before exporting, or export now while keeping your draft edits.')
        : null,
      h('p', { class: 'modal-hint' }, 'Press Esc to cancel'));

    const footer = hasUnsavedExport ? [cancelBtn, exportBtn, saveAndExportBtn] : [cancelBtn, exportBtn];
    closeFn = modal(title, body, [], {
      narrow: true,
      footer,
      initialFocus: hasUnsavedExport ? saveAndExportBtn : exportBtn,
      onClose: () => finish('cancel'),
    });
  });
}

function renderLastExportProblems(last) {
  if (!last?.problems?.length) return null;
  return h('div', { class: 'stack', style: { marginTop: '8px' } },
    last.problems.map((p) => h('div', { class: `issue ${last.status === 'failed' ? 'error' : 'warning'}` }, p)));
}

function formatBuildDate(iso) {
  if (!iso) return '—';
  const s = iso.replace('T', ' ');
  const today = new Date().toISOString().slice(0, 10);
  return s.startsWith(today) ? `Today ${s.slice(11, 16)}` : s.slice(0, 16);
}

// ", 3 skipped by status, 1 skipped by QA": what the export's status and QA gates left out.
function skippedNote(r) {
  const parts = [];
  if (r?.counts?.skipped_status) parts.push(`${fmt(r.counts.skipped_status)} skipped by status`);
  if (r?.counts?.skipped_qa) parts.push(`${fmt(r.counts.skipped_qa)} skipped by QA`);
  return parts.length ? `, ${parts.join(', ')}` : '';
}

export function summarizeGameExport(r) {
  const translated = fmt(r?.counts?.translated || 0);
  const skipped = skippedNote(r);
  const problems = Array.isArray(r?.problems) ? r.problems.filter(Boolean) : [];
  const fnote = r?.fonts_applied ? ` (+ ${r.fonts_applied} font replacement${r.fonts_applied > 1 ? 's' : ''})` : '';
  const updatedNote = r?.game_updated ? ' The game had been updated: source re-imported.' : '';
  const wrote = (r?.written_files || []).length > 0 || Boolean(r?.fonts_applied);
  if (r?.status === 'failed' || (!r?.status && problems.length > 0 && r?.written_files && !wrote)) {
    return {
      kind: 'error',
      problems,
      toastMessage: `Export failed: no files were written${problems.length ? ` (${fmt(problems.length)} problem${problems.length === 1 ? '' : 's'}). Review details in Export into the game` : ''}.${updatedNote}`,
    };
  }
  if (problems.length > 0) {
    return {
      kind: 'warn',
      problems,
      toastMessage: `Exported ${translated} translated strings${fnote}${skipped} with ${fmt(problems.length)} warning${problems.length === 1 ? '' : 's'}. Review details in Export into the game.${updatedNote}`,
    };
  }
  return {
    kind: 'ok',
    problems: [],
    toastMessage: `Exported ${translated} translated strings${fnote}${skipped} into the game.${updatedNote}`,
  };
}

export const summarizeGenericExport = summarizeGameExport;

export function summarizeStandaloneBuild(r) {
  const translated = fmt(r?.counts?.translated || 0);
  const skipped = skippedNote(r);
  const problems = Array.isArray(r?.problems) ? r.problems.filter(Boolean) : [];
  const mismatches = Number(r?.mismatches || 0);
  const failedVerification = mismatches > 0 || r?.verified === false;
  const verifyError = r?.verify_error ? String(r.verify_error) : '';
  const details = [];
  if (failedVerification) {
    details.push(mismatches > 0
      ? `Verification failed: ${fmt(mismatches)} mismatch${mismatches === 1 ? '' : 'es'} detected when reading back the built file.`
      : 'Verification failed when reading back the built file.');
  }
  if (verifyError) {
    details.push(`External verification error: ${verifyError}`);
  }
  for (const p of problems) details.push(String(p));

  if (failedVerification) {
    const mismatchNote = mismatches > 0 ? ` (${fmt(mismatches)} mismatch${mismatches === 1 ? '' : 'es'})` : '';
    return {
      kind: 'error',
      issueClass: 'error',
      title: 'Last standalone build failed verification',
      details,
      toastMessage: `Standalone build created (${translated} translated strings${skipped}) with verification error${mismatchNote}. Review details in Standalone builds.`,
    };
  }
  if (details.length > 0) {
    return {
      kind: 'warn',
      issueClass: 'warning',
      title: 'Last standalone build completed with warnings',
      details,
      toastMessage: `Standalone build created (${translated} translated strings${skipped}) with ${fmt(details.length)} warning${details.length === 1 ? '' : 's'}. Review details in Standalone builds.`,
    };
  }
  return {
    kind: 'ok',
    issueClass: null,
    title: null,
    details: [],
    toastMessage: `Standalone build created (${translated} translated strings${skipped}).`,
  };
}

function standaloneBuildsCard(slug, getExportOpts, buildState = { lastReport: null }, qaGateCtrl = null) {
  const buildsBody = h('tbody', {}, h('tr', {}, h('td', { colspan: '3', class: 'small muted' }, 'Loading builds…')));
  const buildsFooter = h('div', { class: 'builds-footer small muted' });
  const buildDiagnostics = h('div', { class: 'stack' });
  const buildStatus = h('span', { class: 'progress-msgs' });
  const blockedSlot = h('div', { class: 'standalone-qa-blocked', role: 'status' });
  let buildsList = [];
  let showAllBuilds = false;
  let isBuilding = false;

  function renderBuildDiagnostics() {
    const report = buildState?.lastReport;
    if (!report) {
      fill(buildDiagnostics);
      return;
    }
    const summary = summarizeStandaloneBuild(report);
    if (!summary.issueClass || !summary.details.length) {
      fill(buildDiagnostics);
      return;
    }
    fill(buildDiagnostics, h('div', { class: `issue ${summary.issueClass}`, style: { marginBottom: '10px' } },
      h('div', { class: 'stack', style: { gap: '4px' } },
        h('strong', {}, summary.title),
        summary.details.length === 1
          ? h('div', { class: 'small' }, summary.details[0])
          : h('ul', { class: 'small', style: { margin: '2px 0 0', paddingLeft: '18px' } },
              summary.details.map((d) => h('li', {}, d))))));
  }
  renderBuildDiagnostics();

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
      if (qaGateCtrl && qaGateCtrl.compute().blocked) return;
      isBuilding = true;
      createBuildBtn.disabled = true;
      try {
        const opts = typeof getExportOpts === 'function' ? getExportOpts() : {};
        const payload = typeof opts === 'string'
          ? { fallback: opts }
          : { fallback: opts.fallback, min_status: opts.min_status, qa_gate: opts.qa_gate };
        const j = await api(`/p/${slug}/build`, { method: 'POST', body: payload });
        const r = await runJob(j.job, buildStatus);
        buildStatus.textContent = '';
        if (buildState) buildState.lastReport = r;
        renderBuildDiagnostics();
        const summary = summarizeStandaloneBuild(r);
        toast(summary.toastMessage, summary.kind);
        await loadBuilds();
      } catch (e) {
        fail(e);
        buildStatus.textContent = '';
      } finally {
        isBuilding = false;
        if (qaGateCtrl) qaGateCtrl.sync();
        else createBuildBtn.disabled = false;
      }
    },
  }, 'Create standalone build');

  if (qaGateCtrl) {
    qaGateCtrl.attachBuildControls(createBuildBtn, blockedSlot, () => isBuilding);
  }

  return h('div', { class: 'card' },
    h('h2', {}, 'Standalone builds'),
    h('p', { class: 'small muted' }, 'Build a shareable package without modifying your game folder.'),
    h('div', { class: 'builds-table-wrap' },
      h('table', {},
        h('thead', {}, h('tr', {}, h('th', {}, 'Build file'), h('th', {}, 'Date'), h('th', { class: 'num' }, ''))),
        buildsBody)),
    buildsFooter,
    buildDiagnostics,
    h('div', { class: 'row' }, createBuildBtn, blockedSlot, buildStatus));
}

export async function buildPage() {
  const slug = state.slug;
  const head1 = head('Game files & export', `${state.info?.game_name || ''} is read and written where it is installed — nothing large is copied to Localie's drive.`);
  const loading = h('div', { class: 'card muted' }, 'Checking the game files…');
  main.append(head1, loading);
  let g = await api(`/p/${slug}/game`);
  loading.remove();
  const body = h('div', { class: 'stack', style: { gap: '14px' } });
  main.append(body);
  if (g.generic) return genericGamePage(g, body);

  const buildState = { lastReport: null };
  let folderDraft = null;
  let exportDraft = null;
  let currentFolderChecker = () => false;
  let currentExportChecker = () => false;
  let captureCurrentDrafts = () => {};

  const isAnyDirty = () => currentFolderChecker() || currentExportChecker();
  registerDirtyGuard({
    isDirty: isAnyDirty,
    title: 'Discard unsaved changes?',
    message: 'You have unsaved changes on Game files & export. Leaving this page will discard them.',
    confirmLabel: 'Discard changes',
    cancelLabel: 'Stay on page',
  });

  const langPill = (l) => ({
    source: h('span', { class: 'pill approved' }, `original ${state.info?.source_lang || ''}`),
    translated: h('span', { class: 'pill proposed' }, 'translated'),
    other: h('span', { class: 'pill' }, 'unknown content'),
  }[l] || h('span', { class: 'pill error' }, 'missing'));

  async function runAction(btn, fn, onFinally) {
    btn.disabled = true;
    try { await fn(); } catch (e) { fail(e); } finally { btn.disabled = false; onFinally?.(); }
  }

  function render() {
    const info = state.info || {};
    const settings = info.settings || {};
    const savedFolder = {
      game_dir: g.game_dir || '',
      game_source_file: settings.game_source_file || '',
      game_context_files: settings.game_context_files || '',
      work_dir: settings.work_dir || '',
    };
    const initialFolder = folderDraft || savedFolder;
    const dir = pathInput(initialFolder.game_dir, 'e.g. S:\\Games\\Baldurs Gate 3', { folder: true });
    const srcOverride = h('input', { value: initialFolder.game_source_file, placeholder: g.source?.path || 'default: from the game folder' });
    const ctxOverride = h('input', { value: initialFolder.game_context_files, placeholder: (g.context_files || []).map((c) => c.path).join(';') || 'default: Gustav.pak;Shared.pak' });
    const workDir = h('input', { value: initialFolder.work_dir, placeholder: g.work_dir || 'default: next to the game folder' });
    const folderUnsaved = makeUnsavedIndicator();
    const isFolderDirty = () => (
      dir.input.value !== savedFolder.game_dir
      || srcOverride.value !== savedFolder.game_source_file
      || ctxOverride.value !== savedFolder.game_context_files
      || workDir.value !== savedFolder.work_dir
    );
    const syncFolderDirty = () => {
      const dirty = isFolderDirty();
      setIndicatorDirty(folderUnsaved, dirty);
      if (!dirty) folderDraft = null;
    };
    for (const el of [dir.input, srcOverride, ctxOverride, workDir]) {
      el.addEventListener('input', syncFolderDirty);
      el.addEventListener('change', syncFolderDirty);
    }
    syncFolderDirty();
    currentFolderChecker = isFolderDirty;

    const snapshotFolderDraft = () => {
      folderDraft = isFolderDirty()
        ? {
            game_dir: dir.input.value,
            game_source_file: srcOverride.value,
            game_context_files: ctxOverride.value,
            work_dir: workDir.value,
          }
        : null;
    };

    const saveDir = h('button', {
      class: 'primary',
      onclick: (e) => runAction(e.target, async () => {
        captureCurrentDrafts();
        g = await api(`/p/${slug}/game`, {
          method: 'PUT',
          body: { game_dir: dir.input.value, game_source_file: srcOverride.value, game_context_files: ctxOverride.value, work_dir: workDir.value },
        });
        state.info = await api(`/p/${slug}`);
        folderDraft = null;
        toast('Saved.', 'ok');
        render();
      }),
    }, 'Save');
    const detected = (g.detected || []).filter((d) => d.toLowerCase() !== (g.game_dir || '').toLowerCase());
    const folderCard = h('div', { class: 'card' },
      cardHeader('Game folder', folderUnsaved),
      g.problem ? h('div', { class: 'issue error' }, g.problem) : null,
      field('Where the game is installed', dir.el),
      detected.length ? h('div', { class: 'row small', style: { marginTop: '6px' } }, h('span', { class: 'muted' }, 'Found:'),
        detected.map((d) => h('button', { class: 'small', onclick: () => { dir.input.value = d; syncFolderDirty(); } }, d))) : null,
      h('details', { open: Boolean(g.problem), style: { marginTop: '8px' } },
        h('summary', { class: 'small muted', style: { cursor: 'pointer' } }, 'Other files and work folder'),
        h('div', { class: 'stack', style: { marginTop: '8px' } },
          field('Localization file', srcOverride, 'Inside the game folder. Leave empty to use the usual one.'),
          field('Data files with conversations', ctxOverride, 'Inside the game folder. Separate several files with ;'),
          field('Work folder (temporary files)', workDir, 'Inside the game folder or this project\'s folder. Leave empty for the usual one next to the game.'))),
      h('div', { class: 'row', style: { marginTop: '10px' } }, saveDir));

    if (!g.configured) {
      currentExportChecker = () => false;
      captureCurrentDrafts = () => { snapshotFolderDraft(); };
      const unconfiguredMinStatus = g.export_min_status || settings.export_min_status || 'translated';
      const unconfiguredQaGate = g.export_qa_gate || settings.export_qa_gate || 'off';
      const qaBannerSlot = h('div', { class: 'export-qa-banner-slot', style: { marginTop: 0 } });
      const qaGateCtrl = createQaGateController({
        slug,
        getQaHardErrors: () => g.qa_hard_errors,
        getMinStatus: () => unconfiguredMinStatus,
        getQaGate: () => unconfiguredQaGate,
        bannerSlot: qaBannerSlot,
      });
      qaGateCtrl.sync();
      fill(body, folderCard, qaBannerSlot, standaloneBuildsCard(slug, () => ({
        fallback: settings.build_fallback || 'reference',
        min_status: unconfiguredMinStatus,
        qa_gate: unconfiguredQaGate,
      }), buildState, qaGateCtrl));
      return;
    }

    const candidate = pathInput('', `an original ${g.source?.path?.split('\\').pop() || 'file'} — only needed if the game's own file is already translated`);
    const src = g.source || {};
    const bak = g.backup || {};
    const fileRow = (label, f, extra) => h('tr', {},
      h('td', { class: 'file-label' }, label),
      h('td', { class: 'small mono file-path' }, f?.path || '—'),
      h('td', { class: 'file-nowrap' }, f?.exists ? (f.language === undefined ? h('span', { class: 'pill approved' }, 'found') : langPill(f.language)) : langPill(null)),
      h('td', { class: 'num small file-nowrap' }, f?.exists ? mb(f.size) : ''),
      h('td', { class: 'small muted file-nowrap' }, f?.modified ? f.modified.replace('T', ' ') : ''),
      h('td', { class: 'file-nowrap' }, extra || ''));
    const needOriginal = !(bak.exists && bak.language === 'source');
    const bg3Siblings = (state.projects || []).filter((p) => p && !p.error && p.game_group && p.game_group === state.info?.game_group);
    const bg3SyncStatus = h('span', { class: 'progress-msgs' });
    const bg3SyncAllBtn = bg3Siblings.length > 1
      ? h('button', {
          type: 'button',
          onclick: (e) => runAction(e.target, async () => {
            await runGroupSyncPatch({
              groupId: state.info.game_group,
              title: state.info.game_title || state.info.game_name || state.info.name,
              sourceLang: state.info.source_lang,
              activeSlug: slug,
              statusEl: bg3SyncStatus,
              onDone: async () => {
                captureCurrentDrafts();
                state.info = await api(`/p/${slug}`);
                g = await api(`/p/${slug}/game`);
                render();
              },
            });
          }),
        }, `Sync patch (all ${bg3Siblings.length} languages)`)
      : null;

    const filesCard = h('div', { class: 'card' },
      h('h2', {}, 'Files'),
      tableWrap(h('table', { class: 'files-table' }, h('tbody', {},
        fileRow("Game's localization file", src),
        fileRow('Original (backup)', bak, g.using_backup ? h('span', { class: 'pill checked' }, 'project source') : null),
        (g.context_files || []).map((c) => fileRow('Conversation data', c)))), { label: 'Files' }),
      needOriginal ? h('div', { class: 'issue warning', style: { margin: '10px 0' } },
        src.language === 'source'
          ? `The game's file is the original ${info.source_lang || ''}. Back it up next to it before the first export.`
          : `The game's file is not the original (${src.language || 'missing'}). Point to an original copy so it can be backed up next to the game's file — Localie never takes a translated file as the original.`) : null,
      needOriginal && src.language !== 'source' ? field('Original copy', candidate.el) : null,
      h('div', { class: 'row', style: { marginTop: '10px' } },
        needOriginal || !g.using_backup ? h('button', {
          class: needOriginal ? 'primary' : '',
          onclick: (e) => runAction(e.target, async () => {
            captureCurrentDrafts();
            const r = await api(`/p/${slug}/game/original`, { method: 'POST', body: { candidate: candidate.input.value } });
            g = r.status;
            toast(r.copied_from ? `Original backed up from ${r.copied_from}.` : 'The project now reads its source from the backup.', 'ok');
            render();
          }),
        }, needOriginal ? 'Back up the original' : 'Use the backup as the source') : null,
        bg3SyncAllBtn,
        bg3SyncStatus,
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
              captureCurrentDrafts();
              const r = await api(`/p/${slug}/game/restore`, { method: 'POST' });
              toast(`Restored ${r.restored}.`, 'ok');
              g = await api(`/p/${slug}/game`);
              render();
            });
          },
        }, 'Put the original back') : null),
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, `Project source: ${g.project_source || '—'}. After a game patch, the next export notices the new original, refreshes the backup and re-imports the text (translations of unchanged lines are kept).`));

    const savedExport = {
      mode: g.export_mode || 'manual',
      gap: String(g.export_min_gap || 3),
      interval: String(g.export_interval || 15),
      fallback: settings.build_fallback || 'reference',
      minStatus: g.export_min_status || settings.export_min_status || 'translated',
      qaGate: g.export_qa_gate || settings.export_qa_gate || 'off',
    };
    const initialExport = exportDraft || savedExport;
    const mode = select([['manual', 'Only when I click Export'], ['batch', 'After translation batches'], ['interval', 'Every few minutes while translating']], initialExport.mode);
    const gap = h('input', { type: 'number', min: 1, value: initialExport.gap, style: { width: '80px' } });
    const interval = h('input', { type: 'number', min: 1, value: initialExport.interval, style: { width: '80px' } });
    const fallback = select([['reference', 'the reference translation, then the original'], ['source', 'the original text']], initialExport.fallback);
    const minStatus = select(MIN_STATUS_OPTS, initialExport.minStatus);
    const qaGate = select(QA_GATE_OPTS, initialExport.qaGate);
    const exportUnsaved = makeUnsavedIndicator();
    const isExportDirty = () => (
      mode.value !== savedExport.mode
      || String(gap.value) !== savedExport.gap
      || String(interval.value) !== savedExport.interval
      || fallback.value !== savedExport.fallback
      || minStatus.value !== savedExport.minStatus
      || qaGate.value !== savedExport.qaGate
    );
    const syncExportDirty = () => {
      const dirty = isExportDirty();
      setIndicatorDirty(exportUnsaved, dirty);
      if (!dirty) exportDraft = null;
    };
    for (const el of [mode, gap, interval, fallback, minStatus, qaGate]) {
      el.addEventListener('input', syncExportDirty);
      el.addEventListener('change', syncExportDirty);
    }
    syncExportDirty();
    currentExportChecker = isExportDirty;

    const snapshotExportDraft = () => {
      exportDraft = isExportDirty()
        ? {
            mode: mode.value,
            gap: String(gap.value),
            interval: String(interval.value),
            fallback: fallback.value,
            minStatus: minStatus.value,
            qaGate: qaGate.value,
          }
        : null;
    };
    captureCurrentDrafts = () => {
      snapshotFolderDraft();
      snapshotExportDraft();
    };

    const saveExportSettings = async () => {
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
      exportDraft = null;
    };

    const qaBannerSlot = h('div', { class: 'export-qa-banner-slot' });
    const exportStatus = h('span', { class: 'progress-msgs' });
    const last = g.last_export;
    let isExporting = false;
    let qaGateCtrl = null;
    const exportNowBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: async (e) => {
        const btn = e.currentTarget;
        if (qaGateCtrl && qaGateCtrl.compute().blocked) return;
        const targetPath = g.source?.path || g.game_dir || '—';
        const choice = await confirmExportDialog({
          title: 'Export to the game?',
          details: h('div', { class: 'stack', style: { gap: '6px' } },
            h('p', { style: { margin: 0 } }, 'Write the translated localization file into your game folder?'),
            h('div', { class: 'small' }, h('b', {}, 'Target path: '), h('span', { class: 'mono' }, targetPath)),
            h('div', { class: 'small' }, h('b', {}, 'Files: '), '1 file'),
            h('div', { class: 'small' }, h('b', {}, 'Install mode: '), `replace — ${INSTALL_LABEL.replace}`),
            h('div', { class: 'small' }, h('b', {}, 'Include translations: '), MIN_STATUS_LABEL[minStatus.value] || minStatus.value),
            h('div', { class: 'small' }, h('b', {}, 'Hard QA errors: '), QA_GATE_LABEL[qaGate.value] || qaGate.value)),
          hasUnsavedExport: isExportDirty(),
        });
        if (choice === 'cancel') return;
        isExporting = true;
        runAction(btn, async () => {
          snapshotFolderDraft();
          if (choice === 'save-and-export') {
            await saveExportSettings();
          } else {
            snapshotExportDraft();
          }
          const j = await api(`/p/${slug}/game/export`, {
            method: 'POST',
            body: { fallback: fallback.value, min_status: minStatus.value, qa_gate: qaGate.value },
          });
          const r = await runJob(j.job, exportStatus);
          exportStatus.textContent = '';
          const summary = summarizeGameExport(r);
          toast(summary.toastMessage, summary.kind);
          g = await api(`/p/${slug}/game`);
          render();
        }, () => {
          isExporting = false;
          qaGateCtrl?.sync();
        });
      },
    }, 'Export to the game now');
    qaGateCtrl = createQaGateController({
      slug,
      getQaHardErrors: () => g.qa_hard_errors,
      getMinStatus: () => minStatus.value,
      getQaGate: () => qaGate.value,
      bannerSlot: qaBannerSlot,
      exportBtn: exportNowBtn,
      isExportBusy: () => isExporting,
    });
    minStatus.addEventListener('change', () => qaGateCtrl.sync());
    qaGate.addEventListener('change', () => qaGateCtrl.sync());
    qaGateCtrl.sync();

    const exportCard = h('div', { class: 'card' },
      cardHeader('Export into the game', exportUnsaved),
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
            snapshotFolderDraft();
            await saveExportSettings();
            toast('Export settings saved.', 'ok');
            render();
          }),
        }, 'Save settings'),
        exportNowBtn,
        exportStatus),
      renderLastExportProblems(last),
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
            captureCurrentDrafts();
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

    fill(body, folderCard, h('div', { class: 'grid g2' }, filesCard, exportCard), standaloneBuildsCard(slug, () => ({
      fallback: fallback.value,
      min_status: minStatus.value,
      qa_gate: qaGate.value,
    }), buildState, qaGateCtrl), ctxCard);
  }
  render();
}

function genericGamePage(g, body) {
  const slug = state.slug;
  const buildState = { lastReport: null };
  let folderDraft = null;
  let exportDraft = null;
  let fontsDraft = null;
  let fontsLoadSeq = 0;
  let currentFolderChecker = () => false;
  let currentExportChecker = () => false;
  let currentFontsChecker = () => false;
  let captureCurrentDrafts = () => {};

  const isAnyDirty = () => currentFolderChecker() || currentExportChecker() || currentFontsChecker();
  registerDirtyGuard({
    isDirty: isAnyDirty,
    title: 'Discard unsaved changes?',
    message: 'You have unsaved changes on Game files & export. Leaving this page will discard them.',
    confirmLabel: 'Discard changes',
    cancelLabel: 'Stay on page',
  });

  async function runAction(btn, fn, onFinally) {
    btn.disabled = true;
    try { await fn(); } catch (e) { fail(e); } finally { btn.disabled = false; onFinally?.(); }
  }
  const reload = async ({ preserveDrafts = true } = {}) => {
    if (preserveDrafts) captureCurrentDrafts();
    g = await api(`/p/${slug}/game`);
    render();
  };

  function render() {
    const settings = state.info?.settings || {};
    const status = h('span', { class: 'progress-msgs' });
    const engine = g.engine || {};
    const folderExists = Boolean(g.game_exists);
    const savedDir = g.game_dir || '';
    const dir = pathInput(folderDraft !== null ? folderDraft : savedDir, 'e.g. D:\\Games\\MyGame', { folder: true });
    const folderUnsaved = makeUnsavedIndicator();
    const isFolderDirty = () => dir.input.value !== savedDir;
    const syncFolderDirty = () => {
      const dirty = isFolderDirty();
      setIndicatorDirty(folderUnsaved, dirty);
      if (!dirty) folderDraft = null;
    };
    dir.input.addEventListener('input', syncFolderDirty);
    dir.input.addEventListener('change', syncFolderDirty);
    syncFolderDirty();
    currentFolderChecker = isFolderDirty;

    const snapshotFolderDraft = () => {
      folderDraft = isFolderDirty() ? dir.input.value : null;
    };

    const saveFolderBtn = h('button', {
      type: 'button',
      class: 'primary',
      onclick: (e) => runAction(e.currentTarget, async () => {
        const nextDir = dir.input.value.trim();
        if (!nextDir) {
          toast('Enter a game folder path.', 'warn');
          dir.input.focus();
          return;
        }
        snapshotExportDraft();
        await api(`/p/${slug}/game`, {
          method: 'PUT',
          body: { game_dir: nextDir },
        });
        state.info = await api(`/p/${slug}`);
        folderDraft = null;
        fontsDraft = null;
        toast('Game folder saved.', 'ok');
        await reload({ preserveDrafts: false });
      }),
    }, 'Save folder');
    const rereadBtn = h('button', {
      type: 'button',
      disabled: !folderExists,
      title: !folderExists ? 'Save a valid game folder first' : null,
      onclick: (e) => runAction(e.currentTarget, async () => {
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
    }, 'Re-read the game (after a patch)');
    const siblings = (state.projects || []).filter((p) => p && !p.error && p.game_group && p.game_group === state.info?.game_group);
    const syncAllBtn = siblings.length > 1
      ? h('button', {
          type: 'button',
          onclick: (e) => runAction(e.target, async () => {
            await runGroupSyncPatch({
              groupId: state.info.game_group,
              title: state.info.game_title || state.info.game_name || state.info.name,
              sourceLang: state.info.source_lang,
              activeSlug: slug,
              statusEl: status,
              onDone: async () => {
                state.info = await api(`/p/${slug}`);
                await reload();
              },
            });
          }),
        }, `Sync patch (all ${siblings.length} languages)`)
      : null;

    const folderCard = h('div', { class: 'card' },
      cardHeader('Game folder', folderUnsaved),
      field('Where the game is installed', dir.el),
      h('div', { class: 'small muted', style: { marginTop: '4px' } }, engine.name || 'Unknown engine'),
      !folderExists ? h('div', { class: 'issue warning', style: { marginTop: '10px' } },
        'Game folder not found at the saved path. Choose the relocated folder and click Save folder to re-enable export.') : null,
      h('div', { class: 'row', style: { marginTop: '10px' } },
        saveFolderBtn,
        rereadBtn,
        syncAllBtn,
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
      tableWrap(h('table', {},
        h('thead', {}, h('tr', {}, h('th', {}, 'In the game'), h('th', { class: 'num' }, 'Strings'), h('th', {}, 'Written back as'), h('th', {}, 'Now'))),
        h('tbody', {}, rows)), { label: 'Files' }));

    const savedExport = {
      mode: g.export_mode || 'manual',
      gap: String(g.export_min_gap || 3),
      interval: String(g.export_interval || 15),
      fallback: settings.build_fallback || 'reference',
      minStatus: g.export_min_status || settings.export_min_status || 'translated',
      qaGate: g.export_qa_gate || settings.export_qa_gate || 'off',
    };
    const initialExport = exportDraft || savedExport;
    const mode = select([['manual', 'Only when I click Export'], ['batch', 'After translation batches'], ['interval', 'Every few minutes while translating']], initialExport.mode);
    const gap = h('input', { type: 'number', min: 1, value: initialExport.gap, style: { width: '80px' } });
    const interval = h('input', { type: 'number', min: 1, value: initialExport.interval, style: { width: '80px' } });
    const fallback = select([['reference', 'the reference translation, then the original'], ['source', 'the original text']], initialExport.fallback);
    const minStatus = select(MIN_STATUS_OPTS, initialExport.minStatus);
    const qaGate = select(QA_GATE_OPTS, initialExport.qaGate);
    const exportUnsaved = makeUnsavedIndicator();
    const isExportDirty = () => (
      mode.value !== savedExport.mode
      || String(gap.value) !== savedExport.gap
      || String(interval.value) !== savedExport.interval
      || fallback.value !== savedExport.fallback
      || minStatus.value !== savedExport.minStatus
      || qaGate.value !== savedExport.qaGate
    );
    const syncExportDirty = () => {
      const dirty = isExportDirty();
      setIndicatorDirty(exportUnsaved, dirty);
      if (!dirty) exportDraft = null;
    };
    for (const el of [mode, gap, interval, fallback, minStatus, qaGate]) {
      el.addEventListener('input', syncExportDirty);
      el.addEventListener('change', syncExportDirty);
    }
    syncExportDirty();
    currentExportChecker = isExportDirty;

    const snapshotExportDraft = () => {
      exportDraft = isExportDirty()
        ? {
            mode: mode.value,
            gap: String(gap.value),
            interval: String(interval.value),
            fallback: fallback.value,
            minStatus: minStatus.value,
            qaGate: qaGate.value,
          }
        : null;
    };

    let snapshotFontsDraft = () => {};
    captureCurrentDrafts = () => {
      snapshotFolderDraft();
      snapshotExportDraft();
      snapshotFontsDraft();
    };

    const saveExportSettings = async () => {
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
      exportDraft = null;
    };

    const qaBannerSlot = h('div', { class: 'export-qa-banner-slot' });
    const exportStatus = h('span', { class: 'progress-msgs' });
    const last = g.last_export;
    let isExporting = false;
    let qaGateCtrl = null;
    const exportNowBtn = h('button', {
      type: 'button',
      class: 'primary',
      disabled: !folderExists,
      title: !folderExists ? 'Save a valid game folder first' : null,
      onclick: async (e) => {
        const btn = e.currentTarget;
        if (!folderExists || (qaGateCtrl && qaGateCtrl.compute().blocked)) return;
        const fileCount = (g.files || []).length;
        const modes = [...new Set((g.files || []).map((f) => f.install).filter(Boolean))];
        const modeText = modes.length
          ? modes.map((m) => (INSTALL_LABEL[m] ? `${m} — ${INSTALL_LABEL[m]}` : m)).join('; ')
          : 'default';
        const choice = await confirmExportDialog({
          title: 'Export to the game?',
          details: h('div', { class: 'stack', style: { gap: '6px' } },
            h('p', { style: { margin: 0 } }, 'Write translated files into your game folder?'),
            h('div', { class: 'small' }, h('b', {}, 'Target game folder: '), h('span', { class: 'mono' }, g.game_dir || '—')),
            h('div', { class: 'small' }, h('b', {}, 'Files: '), `${fmt(fileCount)} file${fileCount === 1 ? '' : 's'}`),
            h('div', { class: 'small' }, h('b', {}, 'Install mode: '), modeText),
            h('div', { class: 'small' }, h('b', {}, 'Include translations: '), MIN_STATUS_LABEL[minStatus.value] || minStatus.value),
            h('div', { class: 'small' }, h('b', {}, 'Hard QA errors: '), QA_GATE_LABEL[qaGate.value] || qaGate.value)),
          hasUnsavedExport: isExportDirty(),
        });
        if (choice === 'cancel') return;
        isExporting = true;
        runAction(btn, async () => {
          snapshotFolderDraft();
          snapshotFontsDraft();
          if (choice === 'save-and-export') {
            await saveExportSettings();
          } else {
            snapshotExportDraft();
          }
          const j = await api(`/p/${slug}/game/export`, {
            method: 'POST',
            body: { fallback: fallback.value, min_status: minStatus.value, qa_gate: qaGate.value },
          });
          const r = await runJob(j.job, exportStatus);
          exportStatus.textContent = '';
          const summary = summarizeGameExport(r);
          toast(summary.toastMessage, summary.kind);
          await reload({ preserveDrafts: false });
        }, () => {
          isExporting = false;
          qaGateCtrl?.sync();
        });
      },
    }, 'Export to the game now');
    qaGateCtrl = createQaGateController({
      slug,
      getQaHardErrors: () => g.qa_hard_errors,
      getMinStatus: () => minStatus.value,
      getQaGate: () => qaGate.value,
      bannerSlot: qaBannerSlot,
      exportBtn: exportNowBtn,
      canExport: () => folderExists,
      exportDisabledTitle: 'Save a valid game folder first',
      isExportBusy: () => isExporting,
    });
    minStatus.addEventListener('change', () => qaGateCtrl.sync());
    qaGate.addEventListener('change', () => qaGateCtrl.sync());
    qaGateCtrl.sync();

    const exportCard = h('div', { class: 'card' },
      cardHeader('Export into the game', exportUnsaved),
      h('div', { class: 'stack', style: { gap: '10px' } },
        field('Export automatically', mode),
        field('Untranslated strings use', fallback),
        field('Include translations', minStatus),
        field('Hard QA errors', qaGate)),
      h('div', { class: 'row', style: { marginTop: '8px' } }, field('At most every (minutes, after batches)', gap), field('Every (minutes, timed)', interval)),
      qaBannerSlot,
      h('div', { class: 'row', style: { marginTop: '10px' } },
        h('button', {
          type: 'button',
          onclick: (e) => runAction(e.currentTarget, async () => {
            snapshotFolderDraft();
            snapshotFontsDraft();
            await saveExportSettings();
            toast('Export settings saved.', 'ok');
            await reload({ preserveDrafts: false });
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
      renderLastExportProblems(last),
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, last
        ? `Last export: ${last.at.replace('T', ' ').slice(0, 19)} — ${formatLastExportCounts(last.counts)} (${last.reason})${last.fonts_applied ? ` · ${last.fonts_applied} font(s) patched` : ''}.`
        : 'Not exported yet.'),
      h('p', { class: 'small muted' }, 'Each file is written, read back and checked before it replaces the game\'s copy. Set the game to its original language (usually English) to see the translation. If the game is running, the export waits for the next chance.'));

    const targetLabel = state.info?.target_lang || langName(state.info?.target_code) || 'target language';
    const fontsCard = h('div', { class: 'card' }, h('h2', {}, `Fonts & ${targetLabel} glyph repair`), h('div', { class: 'small muted' }, 'Checking game fonts…'));
    currentFontsChecker = () => Boolean(fontsDraft && Object.keys(fontsDraft).length > 0);
    const loadFonts = async () => {
      const seq = ++fontsLoadSeq;
      try {
        const fd = await api(`/p/${slug}/fonts`);
        if (seq !== fontsLoadSeq) return;
        const missing = fd.fonts || [];
        const diagnostics = fd.diagnostics || [];
        const scanStatus = fd.scan_status || (diagnostics.length ? (missing.length ? 'partial' : 'failed') : 'complete');
        const lib = fd.library || [];
        const reps = { ...(fd.replacements || {}) };
        const fontStatus = h('span', { class: 'progress-msgs' });
        const diagBanners = diagnostics.length
          ? h('div', { class: 'issues', style: { marginBottom: missing.length ? '10px' : '0' } },
              diagnostics.map((d) => {
                const cls = d.code === 'truncated' ? 'warning' : (scanStatus === 'failed' ? 'error' : 'warning');
                return h('div', { class: `issue ${cls}` }, d.message || d.code || 'Font scan diagnostic');
              }))
          : null;
        if (!missing.length) {
          fontsDraft = null;
          currentFontsChecker = () => false;
          snapshotFontsDraft = () => {};
          if (diagnostics.length) {
            fill(fontsCard,
              h('h2', {}, 'Fonts & glyph compatibility'),
              h('div', { class: 'small muted', style: { marginBottom: '8px' } },
                scanStatus === 'failed'
                  ? 'Font scan could not complete — compatibility could not be verified.'
                  : 'Font scan finished with warnings — some fonts could not be checked.'),
              diagBanners);
          } else {
            fill(fontsCard,
              h('h2', {}, 'Fonts & glyph compatibility'),
              h('div', { class: 'issue ok' }, `All checked game fonts support ${fd.script} letters (or no replaceable .ufont/.ttf/.otf fonts were found).`));
          }
          return;
        }
        const selects = new Map();
        const fontsUnsaved = makeUnsavedIndicator();
        const libOpts = [['', 'Keep original (do not replace)'], ...lib.map((c) => [c.id, `${c.name} (${c.style}${c.weight === 'bold' ? ', bold' : ''})`])];
        const multiOpts = [['__keep_multi_atlas__', 'Keep original font — enable TMP multi-atlas'], ['', 'Do not patch']];
        const frows = missing.map((f) => {
          const cur = reps[f.key] || {};
          const savedVal = cur.font_id || '';
          const initialVal = fontsDraft && Object.prototype.hasOwnProperty.call(fontsDraft, f.key) ? fontsDraft[f.key] : savedVal;
          const isMulti = f.action === 'tmp_multi_atlas';
          const sel = select(isMulti ? multiOpts : libOpts, initialVal);
          selects.set(f.key, { sel, f, reason: cur.reason || '', savedVal });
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
        const isFontsDirty = () => {
          for (const { sel, savedVal } of selects.values()) {
            if (sel.value !== savedVal) return true;
          }
          return false;
        };
        const syncFontsDirty = () => {
          const dirty = isFontsDirty();
          setIndicatorDirty(fontsUnsaved, dirty);
          if (!dirty) fontsDraft = null;
        };
        for (const { sel } of selects.values()) {
          sel.addEventListener('change', syncFontsDirty);
        }
        syncFontsDirty();
        currentFontsChecker = isFontsDirty;
        snapshotFontsDraft = () => {
          if (!isFontsDirty()) {
            fontsDraft = null;
            return;
          }
          const next = {};
          for (const [k, { sel, savedVal }] of selects.entries()) {
            if (sel.value !== savedVal) next[k] = sel.value;
          }
          fontsDraft = next;
        };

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
          fontsDraft = null;
          toast(`Saved ${Object.keys(payload).length} font repair(s). Click "Export to the game now" to apply them.`, 'ok');
          await loadFonts();
        };
        const autoMatch = (e) => runAction(e.target, async () => {
          const j = await api(`/p/${slug}/fonts/match`, { method: 'POST' });
          const r = await runJob(j.job, fontStatus);
          fontStatus.textContent = '';
          fontsDraft = null;
          toast(r.used_ai
            ? `AI matched ${r.count} font(s) by style (${r.model || 'default'}). Click "Export to the game now" to apply.`
            : `Matched ${r.count} font(s) by style. Click "Export to the game now" to apply.`, 'ok');
          await loadFonts();
        });
        fill(fontsCard,
          h('div', { class: 'row between', style: { marginBottom: '8px' } },
            h('div', {},
              h('div', { class: 'row', style: { gap: '8px', marginBottom: '2px' } },
                h('h2', { style: { margin: 0 } }, `Fonts needing ${fd.script} repair (${missing.length})`),
                fontsUnsaved),
              h('div', { class: 'small muted' }, 'Replacements are applied automatically into patch paks, rebuilt Unity assets, or backed-up loose fonts when you click Export.')),
            h('div', { class: 'row' },
              h('button', { class: 'primary', onclick: autoMatch }, 'Auto-match with AI'),
              h('button', { onclick: (e) => runAction(e.target, saveFonts) }, 'Save font choices'),
              fontStatus)),
          diagBanners,
          h('table', {},
            h('thead', {}, h('tr', {}, h('th', {}, 'Game font'), h('th', { style: { width: '110px' } }, 'Coverage'), h('th', {}, 'Replacement font'))),
            h('tbody', {}, frows)));
      } catch (e) {
        if (seq !== fontsLoadSeq) return;
        currentFontsChecker = () => false;
        fill(fontsCard, h('h2', {}, 'Fonts'), h('div', { class: 'small muted' }, `Could not inspect fonts: ${e.message}`));
      }
    };
    loadFonts();

    fill(body, h('div', { class: 'grid g2' }, folderCard, exportCard), standaloneBuildsCard(slug, () => ({
      fallback: fallback.value,
      min_status: minStatus.value,
      qa_gate: qaGate.value,
    }), buildState, qaGateCtrl), fontsCard, filesCard);
  }
  render();
}
