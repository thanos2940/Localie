import {
  api, bar, fail, field, fill, fmt, h, head, isBrokenProject, langName, main, modal, openDeleteProjectModal, pathInput, runJob, select, state, toast,
} from './core.js';
import { createAgentSetupDrawer, createReadinessChecklist, ensureDoctor, refreshEnvironment } from './doctor.js';
import { runGroupSyncPatch } from './patch.js';

const ERROR_LABELS = {
  schema_version: 'Update required',
  database_locked: 'Database locked',
  database_corrupt: 'Damaged database',
  config_invalid: 'Invalid config',
  adapter_error: 'Load error',
  unknown: 'Unavailable',
};

export async function home(params = {}) {
  let projects = await api('/projects');
  state.projects = projects;

  main.append(head('Projects', 'Context-aware game translation with AI agents, a shared glossary and human review.'));
  const cardsHost = h('div');
  main.append(cardsHost);

  const refreshProjects = async () => {
    projects = await api('/projects');
    state.projects = projects;
    renderCards(projects);
    if (state.onSidebarRefresh) state.onSidebarRefresh();
  };

  const renderCards = (list) => {
    const healthy = list.filter((p) => !isBrokenProject(p));
    const broken = list.filter(isBrokenProject);
    if (!healthy.length && !broken.length) {
      fill(cardsHost);
      return;
    }

    const sections = [];

    if (healthy.length) {
      const groupsMap = new Map();
      for (const p of healthy) {
        const gid = p.game_group || p.slug;
        if (!groupsMap.has(gid)) {
          groupsMap.set(gid, {
            groupId: gid,
            title: p.game_title || p.game_name || p.name,
            gameName: p.game_name || p.game_title || p.name,
            sourceLang: p.source_lang || 'English',
            projects: [],
          });
        }
        groupsMap.get(gid).projects.push(p);
      }

      const grid = h('div', { class: 'game-group-grid' });
      for (const group of groupsMap.values()) {
        const count = group.projects.length;
        const langCountLabel = `${count} ${count === 1 ? 'language' : 'languages'}`;
        const subLabel = `${group.gameName} · Source: ${group.sourceLang} · ${langCountLabel}`;

        const syncBtn = count > 1
          ? h('button', {
              class: 'small',
              type: 'button',
              title: 'Sync game patch across all languages in this game group',
              onclick: async (e) => {
                const btn = e.currentTarget;
                const origLabel = btn.textContent;
                btn.disabled = true;
                btn.textContent = 'Syncing…';
                try {
                  await runGroupSyncPatch({
                    groupId: group.groupId,
                    title: group.title,
                    onDone: refreshProjects,
                  });
                } catch (err) {
                  fail(err);
                } finally {
                  btn.disabled = false;
                  btn.textContent = origLabel;
                }
              },
            }, 'Sync patch')
          : null;

        const addLangBtn = h('button', {
          class: 'small add-lang-btn',
          type: 'button',
          title: 'Add another target language by cloning source strings from this game',
          onclick: () => openAddLanguageModal(group, refreshProjects),
        }, '+ Add language');

        const rows = group.projects.map((p) => {
          const bs = p.by_status || {};
          const reviewed = bs.reviewed || 0;
          const translated = (bs.translated || 0) + (bs.checked || 0);
          const remaining = Math.max(0, (p.active || 0) - (p.done || 0));
          const isRunning = Boolean(p.runner?.running);

          const liveBadge = isRunning
            ? h('a', {
                class: 'live-badge compact',
                href: `#/p/${p.slug}/agents`,
                title: `Runner status: ${p.runner?.status || 'running'}`,
              },
              h('span', { class: 'pulse-dot' }),
              p.runner?.lanes_active ? `Running (${p.runner.lanes_active}/${p.runner.lanes_total || p.runner.lanes_active})` : 'Running')
            : null;

          const miniSummary = p.by_status
            ? h('div', { class: 'project-stats-mini' },
                h('span', { title: 'Approved by you' }, h('span', { class: 'swatch-dot', style: { background: 'var(--ok)' } }), `${fmt(reviewed)} reviewed`),
                h('span', { title: 'Translated or checked by agents' }, h('span', { class: 'swatch-dot', style: { background: 'var(--warn)' } }), `${fmt(translated)} translated`),
                h('span', { title: 'Strings still waiting' }, h('span', { class: 'swatch-dot', style: { background: 'var(--muted)' } }), `${fmt(remaining)} remaining`))
            : h('div', { class: 'small muted' }, `${fmt(p.done)} / ${fmt(p.active)} strings · ${p.percent}%`);

          const delBtn = h('button', {
            class: 'small danger ghost',
            type: 'button',
            title: 'Delete language project',
            onclick: (e) => {
              e.preventDefault();
              e.stopPropagation();
              openDeleteProjectModal(p, refreshProjects);
            },
          }, 'Delete');

          return h('div', { class: 'game-lang-row', 'data-slug': p.slug },
            h('div', { class: 'game-lang-head' },
              h('div', { class: 'game-lang-title-wrap' },
                h('a', { class: 'game-lang-name', href: `#/p/${p.slug}/overview` }, `${p.target_lang} (${p.target_code})`),
                liveBadge),
              h('span', { class: 'game-lang-pct' }, `${p.percent}% · ${fmt(p.done)}/${fmt(p.active)}`)),
            bar(p.percent, false, p.percent >= 100 ? 'ok' : ''),
            miniSummary,
            h('div', { class: 'game-lang-actions' },
              h('a', { class: 'btn small primary', href: `#/p/${p.slug}/overview` }, 'Open'),
              delBtn));
        });

        grid.append(h('article', { class: 'card game-group-card', 'data-game-group': group.groupId },
          h('div', { class: 'game-group-head' },
            h('div', { class: 'game-group-head-info' },
              h('h2', { class: 'game-group-title' }, group.title),
              h('div', { class: 'game-group-sub' }, subLabel)),
            h('div', { class: 'game-group-actions' }, syncBtn, addLangBtn)),
          h('div', { class: 'game-group-rows' }, rows)));
      }
      sections.push(grid);
    }

    if (broken.length) {
      const brokenGrid = h('div', { class: 'grid g3' });
      for (const p of broken) {
        const badgeLabel = ERROR_LABELS[p.error_type] || 'Unavailable';
        const retryBtn = h('button', {
          class: 'small',
          type: 'button',
          onclick: async () => {
            retryBtn.disabled = true;
            try {
              await refreshProjects();
            } catch (e) {
              fail(e);
              retryBtn.disabled = false;
            }
          },
        }, 'Retry');

        const delBtn = h('button', {
          class: 'small danger ghost',
          type: 'button',
          title: 'Delete broken project folder',
          onclick: (e) => {
            e.preventDefault();
            e.stopPropagation();
            openDeleteProjectModal(p, refreshProjects);
          },
        }, 'Delete');

        brokenGrid.append(h('div', { class: 'card project-card project-card-error', 'data-broken-slug': p.slug },
          h('div', { class: 'stack', style: { gap: '8px' } },
            h('div', { class: 'project-card-head' },
              h('div', {},
                h('div', { class: 'project-card-title' }, p.name || p.slug),
                h('div', { class: 'muted small mono' }, p.slug)),
              h('span', { class: 'pill error' }, badgeLabel)),
            h('div', { class: 'issue error' }, p.error || 'This project could not be opened.'),
            p.error_hint ? h('div', { class: 'small muted' }, p.error_hint) : null),
          h('div', { class: 'row between', style: { paddingTop: '6px', borderTop: '1px solid var(--border)' } },
            retryBtn,
            delBtn)));
      }
      sections.push(
        h('div', { class: 'broken-projects-section' },
          h('h2', { class: 'broken-projects-head' }, `Unavailable projects (${broken.length})`),
          brokenGrid),
      );
    }

    fill(cardsHost, ...sections);
  };

  renderCards(projects);

  const readiness = createReadinessChecklist({ projectsCount: projects.length, providersHref: '#/providers' });
  main.append(readiness.el);
  const loadDoctor = async () => {
    const { doctor } = await refreshEnvironment();
    readiness.update(doctor, { initial: true });
  };
  if (state.doctor) {
    readiness.update(state.doctor, { initial: true });
  } else {
    readiness.update(null);
    ensureDoctor()
      .then((doc) => {
        if (state.onSidebarDoctorRefresh) state.onSidebarDoctorRefresh(doc);
        readiness.update(doc, { initial: true });
      })
      .catch((err) => {
        readiness.setError(err, loadDoctor);
      });
  }

  const activeDrawers = new Set();
  state.onDoctorRefresh = (doc) => {
    readiness.update(doc, { autoCollapse: true });
    for (const d of activeDrawers) d.sync();
  };

  const prefillFolder = params.rescan || '';
  const prefillLang = params.lang || getLastTargetLang();
  main.append(newProjectCard(projects.length === 0 || Boolean(prefillFolder), { folder: prefillFolder, lang: prefillLang, activeDrawers }));

  state.onStateChange = (ev) => {
    if (Array.isArray(ev?.active_runners)) {
      const bySlug = new Map(ev.active_runners.map((r) => [r.slug, r]));
      let changed = false;
      projects = projects.map((p) => {
        if (isBrokenProject(p)) return p;
        const active = bySlug.get(p.slug);
        const wasRunning = Boolean(p.runner?.running);
        const nowRunning = Boolean(active);
        if (wasRunning !== nowRunning || (active && (p.runner?.status !== active.status || p.runner?.lanes_active !== active.lanes_active))) {
          changed = true;
          return {
            ...p,
            runner: active
              ? { ...(p.runner || {}), running: true, status: active.status, lanes_active: active.lanes_active }
              : { ...(p.runner || {}), running: false, status: 'stopped', lanes_active: 0 },
          };
        }
        return p;
      });
      if (changed) {
        state.projects = projects;
        renderCards(projects);
      }
    }
  };
}

const LAST_LANG_KEY = 'localie-last-target-lang';

function getLastTargetLang() {
  try {
    return (localStorage.getItem(LAST_LANG_KEY) || '').trim();
  } catch {
    return '';
  }
}

function saveLastTargetLang(code) {
  const c = (code || '').trim().toLowerCase();
  if (!c || c === 'other') return;
  try {
    localStorage.setItem(LAST_LANG_KEY, c);
  } catch { /* ignore storage errors */ }
}

function langPicker(value = '', opts = {}) {
  const m = state.meta;
  const exclude = opts.excludeCodes || new Set();
  const clean = (value || '').trim();
  const available = m.languages.filter((l) => !exclude.has(l.code.toLowerCase()));
  const known = Boolean(clean) && available.some((l) => l.code === clean);
  const initial = !clean ? '' : (known ? clean : 'other');
  const selectOpts = [
    ['', 'Select target language…'],
    ...available.map((l) => [l.code, `${l.name} (${l.code})`]),
    ['other', 'Other…'],
  ];
  const sel = select(selectOpts, initial);
  const code = h('input', {
    placeholder: 'code, e.g. pt',
    value: !clean || known ? '' : clean,
    style: { display: initial === 'other' ? '' : 'none', width: '110px' },
  });
  const name = h('input', {
    placeholder: 'name, e.g. Portuguese',
    value: !clean || known ? '' : langName(clean),
    style: { display: initial === 'other' ? '' : 'none' },
  });
  sel.addEventListener('change', () => {
    const o = sel.value === 'other';
    code.style.display = name.style.display = o ? '' : 'none';
    if (sel.value && !o) saveLastTargetLang(sel.value);
  });
  code.addEventListener('change', () => {
    if (code.value.trim()) saveLastTargetLang(code.value.trim());
  });
  return {
    el: h('div', { class: 'row' }, field('Target language', sel), code, name),
    sel,
    code: () => (sel.value === 'other' ? code.value.trim() : sel.value),
    name: () => (sel.value === 'other' ? name.value.trim() : m.languages.find((l) => l.code === sel.value)?.name),
  };
}

function openAddLanguageModal(group, onAdded) {
  const sourceProj = group.projects[0];
  const existingCodes = new Set(group.projects.map((p) => (p.target_code || '').toLowerCase()));
  const picker = langPicker('', { excludeCodes: existingCodes });
  const copyContextCb = h('input', { type: 'checkbox', checked: true });
  const copyGlossaryCb = h('input', { type: 'checkbox', checked: true });
  let close = () => {};

  const submitBtn = h('button', {
    type: 'button',
    class: 'primary',
    onclick: async () => {
      const targetCode = picker.code().trim().toLowerCase();
      if (!targetCode) {
        toast('Please choose a target language.', 'error');
        return;
      }
      if (existingCodes.has(targetCode)) {
        toast(`This game already has a ${targetCode} project.`, 'error');
        return;
      }
      const targetLang = picker.name() || langName(targetCode) || targetCode;
      submitBtn.disabled = true;
      submitBtn.textContent = 'Adding…';
      try {
        const created = await api(`/p/${encodeURIComponent(sourceProj.slug)}/add-language`, {
          method: 'POST',
          body: {
            target_code: targetCode,
            target_lang: targetLang,
            copy_context_guide: copyContextCb.checked,
            copy_glossary: copyGlossaryCb.checked,
          },
        });
        close();
        toast(`Added ${created.target_lang} (${created.target_code}) — ${fmt(created.active)} strings cloned without rescanning.`, 'ok');
        if (onAdded) await onAdded();
      } catch (e) {
        fail(e);
        submitBtn.disabled = false;
        submitBtn.textContent = 'Add language';
      }
    },
  }, 'Add language');

  const body = h('div', { class: 'stack', style: { gap: '12px' } },
    h('p', { class: 'small muted', style: { margin: 0 } },
      `Clone extracted source strings, dialogs, and manifest from ${sourceProj.target_lang} (${sourceProj.target_code}) into a new isolated language project — no folder rescan needed.`),
    picker.el,
    h('div', { class: 'stack', style: { gap: '6px' } },
      h('label', { class: 'check small' }, copyContextCb, h('span', {}, 'Copy context guide (context_guide.md)')),
      h('label', { class: 'check small' }, copyGlossaryCb, h('span', {}, 'Copy glossary source terms (untranslated candidates)'))));

  close = modal(`Add language — ${group.title}`, body, [submitBtn]);
}

function newProjectCard(open, prefill = {}) {
  const tabs = h('div', { class: 'tabs' });
  const body = h('div');
  const modes = [['folder', 'From a game folder'], ['file', 'From a localization file']];
  let mode = 'folder';
  const show = () => {
    fill(tabs, modes.map(([id, label]) => h('button', {
      class: id === mode ? 'active' : '',
      onclick: () => { mode = id; show(); },
    }, label)));
    fill(body, mode === 'folder' ? folderProjectForm(prefill) : fileProjectForm(prefill));
  };
  show();
  return h('details', { class: 'card', open, style: { marginTop: '14px' } },
    h('summary', { style: { cursor: 'pointer', fontWeight: 650 } }, 'New project'),
    h('div', { style: { marginTop: '12px' } }, tabs, body));
}

function folderProjectForm(prefill = {}) {
  const dir = pathInput(prefill.folder || '', 'the game\'s install folder, e.g. S:\\Games\\Kingdom Come Deliverance II', { folder: true });
  const lang = langPicker(prefill.lang || getLastTargetLang());
  const status = h('span', { class: 'progress-msgs' });
  const result = h('div', { class: 'stack', style: { marginTop: '14px' } });
  const btn = h('button', {
    class: 'primary',
    onclick: async () => {
      const targetCode = lang.code();
      if (!targetCode) {
        toast('Please choose a target language.', 'error');
        return;
      }
      saveLastTargetLang(targetCode);
      btn.disabled = true;
      fill(result);
      try {
        status.textContent = 'Scanning…';
        const r = await api('/scan', { method: 'POST', body: { folder: dir.input.value, target_code: targetCode } });
        const rep = await runJob(r.job, status);
        status.textContent = '';
        fill(result, scanResult(rep, lang, prefill.activeDrawers));
      } catch (e) {
        fail(e);
        status.textContent = '';
      } finally {
        btn.disabled = false;
      }
    },
  }, 'Find the localization files');

  return h('div', { class: 'stack' },
    prefill.folder ? h('div', { class: 'issue ok' }, 'Game folder pre-filled from your previous project — click "Find the localization files" when ready.') : null,
    field('Game folder', dir.el, 'Localie looks through the folder (and inside the game\'s archives) for the files that hold the game\'s text. Nothing is changed.'),
    lang.el,
    h('div', { class: 'row' }, btn, status),
    result);
}

function scanResult(rep, lang, activeDrawers = null, opts = {}) {
  const e = rep.engine || {};
  const head1 = h('div', {},
    h('h2', { style: { marginBottom: '2px' } }, rep.title),
    h('div', { class: 'small muted' }, `${e.name || 'Unknown engine'}${(e.evidence || []).length ? ' — ' + e.evidence.slice(0, 2).join(', ') : ''} · `
      + `${fmt(rep.stats?.files)} files looked at in ${rep.stats?.seconds ?? '?'} s`));
  const notes = (rep.notes || []).map((n) => h('div', { class: 'issue warning' }, n));
  if (rep.adapter === 'bg3') return [head1, ...notes, bg3FromScan(rep, lang)];
  const readable = rep.resources.filter((r) => r.format && (r.support === 'ready' || r.support === 'archive'));
  const target = lang.code();
  const sources = readable.filter((r) => r.language !== target && !r.engine_text);
  const engineOwn = readable.filter((r) => r.engine_text);
  const refs = readable.filter((r) => r.language === target);
  const others = rep.resources.filter((r) => r.support === 'other-language');
  const detected = rep.resources.filter((r) => r.support === 'detected');
  const checks = new Map();
  const refChecks = new Map();
  const total = h('b');
  const recount = () => {
    total.textContent = fmt(sources.filter((r) => checks.get(r.id).checked).reduce((a, r) => a + r.strings, 0));
  };
  const label = (r) => (r.member ? h('span', {}, h('span', { class: 'muted' }, `${r.path} › `), r.member) : r.path);
  const rows = [...sources].sort((a, b) => (b.selected - a.selected) || (b.strings - a.strings)).map((r) => {
    const box = h('input', { type: 'checkbox', checked: r.selected, onchange: recount });
    checks.set(r.id, box);
    return h('tr', {},
      h('td', {}, box),
      h('td', { class: 'small mono' }, label(r)),
      h('td', { class: 'small' }, r.format),
      h('td', { class: 'small' }, langName(r.language)),
      h('td', { class: 'num' }, fmt(r.strings)),
      h('td', { class: 'small muted' }, h('div', { class: 'cell-text' }, (r.sample || [])[0] || '')));
  });
  recount();
  const table = rows.length
    ? h('table', { class: 'fixed' },
        h('colgroup', {},
          h('col', { style: { width: '32px' } }), h('col', { style: { width: '42%' } }),
          h('col', { style: { width: '100px' } }), h('col', { style: { width: '90px' } }),
          h('col', { style: { width: '80px' } }), h('col')),
        h('thead', {}, h('tr', {}, h('th', {}), h('th', {}, 'File'), h('th', {}, 'Format'), h('th', {}, 'Language'), h('th', { class: 'num' }, 'Strings'), h('th', {}, 'Example'))),
        h('tbody', {}, rows))
    : h('div', { class: 'empty' }, 'No text Localie can read was found.');
  const otherLangs = [...new Set(others.map((r) => r.language))].filter(Boolean);
  const refAsEditable = h('input', { type: 'checkbox', checked: Boolean(opts.asEditable) });
  const refBlock = refs.length
    ? h('div', { class: 'stack' },
        h('h3', {}, `Already in ${langName(target)}`),
        h('p', { class: 'small muted' }, 'These files are in the target language already (an official or fan translation). Use them as a reference hint, or import them directly as editable project translations.'),
        refs.map((r) => {
          const b = h('input', { type: 'checkbox', checked: true });
          refChecks.set(r.id, b);
          return h('label', { class: 'check small' }, b, label(r), ` (${fmt(r.strings)})`);
        }),
        h('label', { class: 'check small' }, refAsEditable, 'Import as editable translations (populates project progress directly)'))
    : null;
  const groups = {};
  for (const r of detected) {
    const k = `${r.path}|${r.why}`;
    (groups[k] ||= { r, n: 0 }).n += 1;
  }
  const detBlock = detected.length
    ? h('details', {},
        h('summary', { class: 'small muted', style: { cursor: 'pointer' } }, `Found but not readable (${detected.length})`),
        h('div', { class: 'stack', style: { marginTop: '6px' } }, Object.values(groups).map(({ r, n }) =>
          h('div', { class: 'small' },
            h('span', { class: 'mono' }, r.member && n === 1 ? `${r.path} › ${r.member}` : r.path),
            n > 1 ? ` (${n} files)` : '',
            ' — ',
            h('span', { class: 'muted' }, r.why)))))
    : null;
  const f = rep.fonts || {};
  const fontMsg = {
    ok: ['ok', `The game's fonts have ${f.script} letters.`],
    partial: ['warning', `Some of the game's fonts lack ${f.script} letters: text in those fonts will show as boxes.`],
    missing: ['error', `The game's fonts have no ${f.script} letters: the translation would show as boxes unless a font is replaced.`],
    unknown: ['warning', `Could not check the fonts (they are inside the game's packages): make sure the game can show ${f.script} letters.`],
  }[f.verdict || 'unknown'];
  const name = h('input', { value: rep.suggested?.name || '' });
  const status = h('span', { class: 'progress-msgs' });
  const make = async (start) => {
    create.disabled = createStart.disabled = true;
    try {
      const chosen = sources.filter((r) => checks.get(r.id).checked);
      const r = await api('/projects/from-scan', {
        method: 'POST',
        body: {
          name: name.value,
          target_code: lang.code(),
          target_lang: lang.name(),
          game_dir: rep.root,
          resources: chosen,
          title: rep.title,
          engine: rep.engine,
          source_lang: rep.source_lang,
          reference: refs.filter((x) => refChecks.get(x.id)?.checked),
          reference_path: opts.referencePath || '',
          import_reference_as_editable: Boolean(refAsEditable.checked || opts.asEditable),
          start,
        },
      });
      const res = await runJob(r.job, status);
      if (start && res.started?.ok) toast(`Imported ${fmt(res.total)} strings. Translation is running.`, 'ok');
      else if (start) toast(`Imported ${fmt(res.total)} strings, but translation did not start: ${res.started?.why || 'unknown reason'}`, 'warn');
      else toast(`Imported ${fmt(res.total)} strings.`, 'ok');
      if (res.switched_off?.strings) {
        toast(`${fmt(res.switched_off.strings)} strings that look like editor labels were switched off (${res.switched_off.sections.slice(0, 3).join(', ')}). See “What is translated” on the overview.`, 'warn');
      }
      location.hash = `#/p/${res.slug}/${start && res.started?.ok ? 'agents' : 'overview'}`;
    } catch (e) {
      fail(e);
      status.textContent = '';
    } finally {
      create.disabled = createStart.disabled = !rows.length;
    }
  };
  const setupDrawer = createAgentSetupDrawer();
  if (activeDrawers) activeDrawers.add(setupDrawer);
  const create = h('button', { disabled: !rows.length, onclick: () => make(false) }, 'Create project & import');
  const createStart = h('button', {
    class: 'primary',
    disabled: !rows.length,
    onclick: () => {
      if (!state.meta?.agents_ready) {
        setupDrawer.open();
        return;
      }
      make(true);
    },
    title: 'Creates the project, collects glossary terms, writes the context guide and starts continuous translation with your default agent',
  }, 'Create & start translating');
  const fontList = (f.fonts || []).length
    ? h('div', { class: 'small muted' }, 'Fonts checked: ',
        f.fonts.slice(0, 8).map((x) => `${x.name || x.path.split(/[\\/›]/).pop().trim()} (${Math.round(x.coverage * 100)}%)`).join(', '),
        f.fonts.length > 8 ? ` … ${f.fonts.length - 8} more` : '')
    : null;
  return [
    head1, ...notes, table,
    otherLangs.length ? h('div', { class: 'small muted' }, `Also in: ${otherLangs.map(langName).join(', ')} (not needed).`) : null,
    engineOwn.length ? h('div', { class: 'small muted' }, `Left out: ${fmt(engineOwn.reduce((a, r) => a + r.strings, 0))} strings of the engine itself (editor and system messages in ${engineOwn.length} file${engineOwn.length > 1 ? 's' : ''}). They are not the game's text and are never shown to a player.`) : null,
    refBlock, detBlock,
    fontMsg ? h('div', { class: `issue ${fontMsg[0]}` }, fontMsg[1]) : null,
    fontList,
    h('div', { class: 'row', style: { marginTop: '6px' } }, field('Project name', name), h('div', { class: 'small muted' }, 'Selected: ', total, ' strings')),
    h('div', { class: 'row' }, createStart, create, status),
    setupDrawer.el,
  ];
}

function bg3FromScan(rep, lang) {
  const name = h('input', { value: rep.suggested?.name || '' });
  const status = h('span', { class: 'progress-msgs' });
  const btn = h('button', {
    class: 'primary',
    onclick: async () => {
      btn.disabled = true;
      try {
        const r = await api('/projects', {
          method: 'POST',
          body: {
            name: name.value,
            game: 'bg3',
            source_path: rep.suggested.source_path,
            target_code: lang.code(),
            target_lang: lang.name(),
          },
        });
        const res = await runJob(r.job, status);
        if (rep.suggested.game_dir) await api(`/p/${r.slug}/game`, { method: 'PUT', body: { game_dir: rep.suggested.game_dir } });
        toast(`Imported ${fmt(res.total)} strings.`, 'ok');
        location.hash = `#/p/${r.slug}/overview`;
      } catch (e) {
        fail(e);
        status.textContent = '';
      } finally {
        btn.disabled = false;
      }
    },
  }, 'Create project & import');
  return h('div', { class: 'stack' }, h('div', { class: 'small mono' }, rep.suggested?.source_path), field('Project name', name), h('div', { class: 'row' }, btn, status));
}

function fileProjectForm(prefill = {}) {
  const m = state.meta;
  const name = h('input', { placeholder: "e.g. Baldur's Gate 3 — Spanish" });
  const game = select(m.games.map((g) => [g.id, g.id === 'generic' ? 'Another game (CSV, JSON, XML, PO, YML, INI, locres, STRINGS…)' : g.name]), 'bg3');
  const src = pathInput('', m.games[0].source_hint, { title: 'Original-language localization file' });
  const ref = pathInput('', 'optional — e.g. an existing machine translation', { title: 'Existing translation (reference)' });
  const lang = langPicker(getLastTargetLang());
  const asEditable = h('input', { type: 'checkbox' });
  const status = h('div', { class: 'progress-msgs' });
  const result = h('div', { class: 'stack' });
  const btn = h('button', {
    class: 'primary',
    onclick: async () => {
      const code = lang.code();
      const lname = lang.name();
      if (!code) {
        toast('Please choose a target language.', 'error');
        return;
      }
      saveLastTargetLang(code);
      btn.disabled = true;
      try {
        if (game.value === 'generic') {
          status.textContent = 'Reading the file…';
          const r = await api('/scan', { method: 'POST', body: { file: src.input.value, target_code: code } });
          const rep = await runJob(r.job, status);
          status.textContent = '';
          if (name.value) rep.suggested = { ...(rep.suggested || {}), name: name.value };
          fill(result, scanResult(rep, { code: () => code, name: () => lname }, prefill.activeDrawers, {
            referencePath: ref.input.value.trim(),
            asEditable: asEditable.checked,
          }));
          return;
        }
        status.textContent = 'Checking the source file…';
        const r = await api('/projects', {
          method: 'POST',
          body: {
            name: name.value,
            game: game.value,
            source_path: src.input.value,
            reference_path: ref.input.value,
            import_reference_as_editable: asEditable.checked,
            target_code: code,
            target_lang: lname,
          },
        });
        const res = await runJob(r.job, status);
        const ed = res.reference?.editable_imported;
        toast(`Imported ${fmt(res.total)} strings${ed ? ` (${fmt(ed)} editable translations loaded)` : ''}.`, 'ok');
        location.hash = `#/p/${r.slug}/overview`;
      } catch (e) {
        fail(e);
        status.textContent = '';
      } finally {
        btn.disabled = false;
      }
    },
  }, 'Create project & import');
  const refField = h('div', { class: 'stack', style: { gap: '6px' } },
    field('Existing translation / reference file (optional)', ref.el, 'An existing translation of the same file. By default it is stored as a read-only reference hint; check below to import it as editable project translations.'),
    h('label', { class: 'check small' }, asEditable, 'Import as editable translations'));
  game.addEventListener('change', () => {
    const generic = game.value === 'generic';
    btn.textContent = generic ? 'Read the file' : 'Create project & import';
    src.input.placeholder = generic ? 'e.g. ...\\Localization\\en.json, strings.csv, english.po, Game.locres' : m.games[0].source_hint;
  });
  return h('div', { class: 'stack' },
    h('div', { class: 'grid g2' }, field('Project name', name), field('Game', game)),
    field('Source file (original language)', src.el, 'For Baldur\'s Gate 3: Data\\Localization\\English.pak from an unmodified install (.pak, .loca or LSLib .xml). For other games pick any supported text file — or use "From a game folder" to let Localie find them.'),
    refField,
    lang.el,
    h('div', { class: 'row' }, btn, status),
    result);
}
