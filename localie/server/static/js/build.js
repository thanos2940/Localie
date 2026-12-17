import {
  INSTALL_LABEL, api, fail, field, fill, fmt, h, head, main, mb, pathInput, runJob, select, state, toast,
} from './core.js';

function exportTimingRow(mode, gap, interval) {
  const gapField = field('At most every (minutes, after batches)', gap);
  const intervalField = field('Every (minutes, timed)', interval);
  const timingRow = h('div', { class: 'row', style: { marginTop: '8px' } }, gapField, intervalField);
  const sync = () => {
    const m = mode.value;
    gapField.hidden = m !== 'batch';
    gapField.style.display = m === 'batch' ? '' : 'none';
    intervalField.hidden = m !== 'interval';
    intervalField.style.display = m === 'interval' ? '' : 'none';
    timingRow.hidden = m === 'manual';
    timingRow.style.display = m === 'manual' ? 'none' : '';
  };
  mode.addEventListener('change', sync);
  sync();
  return timingRow;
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

    if (!g.configured) {
      fill(body, folderCard);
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
          onclick: (e) => confirm('Put the original back into the game? (Your translation stays in Localie; export again any time.)') && runAction(e.target, async () => {
            const r = await api(`/p/${slug}/game/restore`, { method: 'POST' });
            toast(`Restored ${r.restored}.`, 'ok');
            g = await api(`/p/${slug}/game`);
            render();
          }),
        }, 'Put the original back') : null),
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, `Project source: ${g.project_source || '—'}. After a game patch, the next export notices the new original, refreshes the backup and re-imports the text (translations of unchanged lines are kept).`));

    const mode = select([['manual', 'Only when I click Export'], ['batch', 'After translation batches'], ['interval', 'Every few minutes while translating']], g.export_mode || 'manual');
    const gap = h('input', { type: 'number', min: 1, value: g.export_min_gap || 3, style: { width: '80px' } });
    const interval = h('input', { type: 'number', min: 1, value: g.export_interval || 15, style: { width: '80px' } });
    const fallback = select([['reference', 'the reference translation, then the original'], ['source', 'the original text']], i.settings.build_fallback);
    const exportStatus = h('span', { class: 'progress-msgs' });
    const last = g.last_export;
    const exportCard = h('div', { class: 'card' },
      h('h2', {}, 'Export into the game'),
      h('div', { class: 'grid g2' }, field('Export automatically', mode), field('Untranslated strings use', fallback)),
      exportTimingRow(mode, gap, interval),
      h('div', { class: 'row', style: { marginTop: '10px' } },
        h('button', {
          onclick: (e) => runAction(e.target, async () => {
            g = await api(`/p/${slug}/game`, {
              method: 'PUT',
              body: { export_mode: mode.value, export_min_gap: Number(gap.value) || 3, export_interval: Number(interval.value) || 15, build_fallback: fallback.value },
            });
            state.info = await api(`/p/${slug}`);
            toast('Export settings saved.', 'ok');
            render();
          }),
        }, 'Save settings'),
        h('button', {
          class: 'primary',
          onclick: (e) => runAction(e.target, async () => {
            const j = await api(`/p/${slug}/game/export`, { method: 'POST', body: { fallback: fallback.value } });
            const r = await runJob(j.job, exportStatus);
            toast(`Exported ${fmt(r.counts.translated)} translated strings into the game.${r.game_updated ? ' The game had been updated: source re-imported.' : ''}`, 'ok');
            exportStatus.textContent = '';
            g = await api(`/p/${slug}/game`);
            render();
          }),
        }, 'Export to the game now'),
        exportStatus),
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, last
        ? `Last export: ${last.at.replace('T', ' ').slice(0, 19)} — ${fmt(last.counts.translated)} translated, ${fmt(last.counts.reference)} from the reference, ${fmt(last.counts.source)} original (${last.reason}).`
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

    fill(body, folderCard, h('div', { class: 'grid g2' }, filesCard, exportCard), ctxCard);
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
            const j = await api(`/p/${slug}/game/rescan`, { method: 'POST' });
            const r = await runJob(j.job, status);
            toast(r.changed.length
              ? `${r.changed.length} file(s) changed in the game; re-imported (${fmt(r.import?.changed || 0)} strings changed).`
              : 'The game\'s text has not changed.', 'ok');
            status.textContent = '';
            state.info = await api(`/p/${slug}`);
            await reload();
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
    const exportStatus = h('span', { class: 'progress-msgs' });
    const last = g.last_export;
    const exportCard = h('div', { class: 'card' },
      h('h2', {}, 'Export into the game'),
      h('div', { class: 'grid g2' }, field('Export automatically', mode), field('Untranslated strings use', fallback)),
      exportTimingRow(mode, gap, interval),
      h('div', { class: 'row', style: { marginTop: '10px' } },
        h('button', {
          onclick: (e) => runAction(e.target, async () => {
            await api(`/p/${slug}/game`, {
              method: 'PUT',
              body: { export_mode: mode.value, export_min_gap: Number(gap.value) || 3, export_interval: Number(interval.value) || 15, build_fallback: fallback.value },
            });
            state.info = await api(`/p/${slug}`);
            toast('Export settings saved.', 'ok');
            await reload();
          }),
        }, 'Save settings'),
        h('button', {
          class: 'primary',
          onclick: (e) => runAction(e.target, async () => {
            const j = await api(`/p/${slug}/game/export`, { method: 'POST', body: { fallback: fallback.value } });
            const r = await runJob(j.job, exportStatus);
            exportStatus.textContent = '';
            if (r.problems?.length) r.problems.forEach((p) => toast(p, 'error'));
            const fnote = r.fonts_applied ? ` (+ ${r.fonts_applied} font replacement${r.fonts_applied > 1 ? 's' : ''})` : '';
            toast(`Exported ${fmt(r.counts.translated)} translated strings${fnote} into the game.`, 'ok');
            await reload();
          }),
        }, 'Export to the game now'),
        h('button', {
          class: 'danger',
          onclick: (e) => confirm('Put the original files back into the game? (Your translation stays in Localie.)') && runAction(e.target, async () => {
            const r = await api(`/p/${slug}/game/restore`, { method: 'POST' });
            toast(`Restored ${r.restored.length} file(s).${r.kept.length ? ` Kept ${r.kept.length} that Localie did not write.` : ''}`, 'ok');
            await reload();
          }),
        }, 'Put the originals back'),
        exportStatus),
      last?.problems?.length ? h('div', { class: 'stack', style: { marginTop: '8px' } }, last.problems.map((p) => h('div', { class: 'issue warning' }, p))) : null,
      h('p', { class: 'small muted', style: { marginTop: '8px' } }, last
        ? `Last export: ${last.at.replace('T', ' ').slice(0, 19)} — ${fmt(last.counts.translated)} translated, ${fmt(last.counts.reference)} from the reference, ${fmt(last.counts.source)} original (${last.reason})${last.fonts_applied ? ` · ${last.fonts_applied} font(s) patched` : ''}.`
        : 'Not exported yet.'),
      h('p', { class: 'small muted' }, 'Each file is written, read back and checked before it replaces the game\'s copy. Set the game to its original language (usually English) to see the translation. If the game is running, the export waits for the next chance.'));

    const fontsCard = h('div', { class: 'card' }, h('h2', {}, 'Fonts & Greek glyph repair'), h('div', { class: 'small muted' }, 'Checking game fonts…'));
    const loadFonts = async () => {
      try {
        const fd = await api(`/p/${slug}/fonts`);
        const missing = fd.fonts || [];
        const lib = fd.library || [];
        const reps = { ...(fd.replacements || {}) };
        const fontStatus = h('span', { class: 'progress-msgs' });
        if (!missing.length) {
          const checkedCount = Number(fd.checked_count || 0);
          const checkStatus = fd.font_check_status || (checkedCount > 0 ? 'verified' : 'unverified');
          const scriptLabel = fd.script ? fd.script[0].toUpperCase() + fd.script.slice(1) : 'target';
          if (checkStatus === 'verified') {
            fill(fontsCard,
              h('div', { class: 'row', style: { marginBottom: '10px' } },
                h('h2', { style: { margin: 0 } }, 'Fonts & glyph compatibility'),
                h('span', { class: 'pill ok' }, 'Verified')),
              h('div', { class: 'issue ok' },
                `Verified ${fmt(checkedCount)} game font${checkedCount === 1 ? '' : 's'}: all checked fonts support ${scriptLabel} letters.`));
          } else {
            fill(fontsCard,
              h('div', { class: 'row', style: { marginBottom: '10px' } },
                h('h2', { style: { margin: 0 } }, 'Fonts & glyph compatibility'),
                h('span', { class: 'pill warn' }, 'Unverified')),
              h('div', { class: 'issue warning' },
                `Could not verify fonts: ${fmt(checkedCount)} loose font files were checked because fonts may live inside game packages. Make sure the game can display ${scriptLabel} letters before publishing.`));
          }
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
            ? h('span', { class: 'pill proposed', title: 'Original font supports Greek; single-page TMP atlas is full' }, 'atlas full')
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

    fill(body, h('div', { class: 'grid g2' }, folderCard, exportCard), fontsCard, filesCard);
  }
  render();
}
