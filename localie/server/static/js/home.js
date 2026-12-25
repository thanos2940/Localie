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
                btn.textContent = 'Checking…';
                try {
                  await runGroupSyncPatch({
                    groupId: group.groupId,
                    title: group.title,
                    sourceLang: group.sourceLang,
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
  const activeDrawers = new Set();
  const prefillFolder = params.rescan || '';
  const prefillLang = params.lang || getLastTargetLang();
  const firstRun = projects.length === 0;
  const projectCard = newProjectCard(firstRun || Boolean(prefillFolder), {
    folder: prefillFolder,
    lang: prefillLang,
    activeDrawers,
    welcome: firstRun,
  });

  if (firstRun) {
    main.append(projectCard, readiness.el);
  } else {
    main.append(readiness.el, projectCard);
  }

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

  state.onDoctorRefresh = (doc) => {
    readiness.update(doc, { autoCollapse: true });
    for (const d of activeDrawers) d.sync();
  };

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
  const { onChange } = opts;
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
    onChange?.();
  });
  code.addEventListener('input', () => { onChange?.(); });
  code.addEventListener('change', () => {
    if (code.value.trim()) saveLastTargetLang(code.value.trim());
    onChange?.();
  });
  return {
    el: h('div', { class: 'row' }, field('Target language', sel), code, name),
    sel,
    codeInput: code,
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

function setValidationHint(el, msg, isError = false) {
  el.textContent = msg || '';
  el.classList.toggle('is-error', Boolean(msg && isError));
  el.hidden = !msg;
}

function setNameInputState(input, valid) {
  input.classList.toggle('input-valid', Boolean(valid));
  input.classList.toggle('input-invalid', !valid);
}

function renderFontDiagnostics(fontsObj) {
  const f = fontsObj || {};
  if (!f.verdict) return [null, null];
  const script = f.script || 'target-language';
  const fontMsg = {
    ok: ['ok', `The game's fonts have ${script} letters.`],
    partial: ['warning', `Some of the game's fonts lack ${script} letters: text in those fonts will show as boxes.`],
    missing: ['error', `The game's fonts have no ${script} letters: the translation would show as boxes unless a font is replaced.`],
    unknown: ['warning', `Could not check the fonts (they are inside the game's packages): make sure the game can show ${script} letters.`],
  }[f.verdict || 'unknown'];
  const fontList = (f.fonts || []).length
    ? h('div', { class: 'small muted' }, 'Fonts checked: ',
        f.fonts.slice(0, 8).map((x) => `${x.name || x.path.split(/[\\/›]/).pop().trim()} (${Math.round(x.coverage * 100)}%)`).join(', '),
        f.fonts.length > 8 ? ` … ${f.fonts.length - 8} more` : '')
    : null;
  return [
    fontMsg ? h('div', { class: `issue ${fontMsg[0]}` }, fontMsg[1]) : null,
    fontList,
  ];
}

function newProjectCard(open, prefill = {}) {
  const modes = [['folder', 'From a game folder'], ['file', 'From a localization file']];
  let mode = 'folder';

  const panels = {
    folder: h('div', { class: 'tab-panel', role: 'tabpanel', 'data-panel': 'folder' }, folderProjectForm(prefill)),
    file: h('div', { class: 'tab-panel', role: 'tabpanel', 'data-panel': 'file', hidden: true }, fileProjectForm(prefill)),
  };

  const tabButtons = new Map();
  const updateTabs = () => {
    for (const [id, btn] of tabButtons.entries()) {
      const active = id === mode;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', String(active));
      panels[id].hidden = !active;
    }
  };

  const tabList = h('div', { class: 'tabs-list', role: 'tablist' },
    modes.map(([id, label]) => {
      const btn = h('button', {
        type: 'button',
        role: 'tab',
        'data-tab': id,
        'aria-selected': String(id === mode),
        class: id === mode ? 'active' : '',
        onclick: () => {
          if (mode === id) return;
          mode = id;
          updateTabs();
        },
      }, label);
      tabButtons.set(id, btn);
      return btn;
    }));

  const tabsBar = h('div', { class: 'tabs tabs-bar' },
    tabList,
    h('span', { class: 'tabs-hint small muted' }, 'Scan results stay preserved when switching tabs'));

  const body = h('div', { class: 'tab-panels' }, panels.folder, panels.file);
  updateTabs();

  const subtitle = prefill.welcome
    ? h('p', { class: 'onboarding-subtitle small muted' }, 'Point Localie at a game folder or localization file to start your first translation project.')
    : null;

  return h('details', { class: 'card new-project-card', 'data-testid': 'new-project-card', open, style: { marginTop: '14px' } },
    h('summary', { style: { cursor: 'pointer', fontWeight: 650 } }, 'New project'),
    h('div', { style: { marginTop: '10px' } }, subtitle, tabsBar, body));
}

function folderProjectForm(prefill = {}) {
  const dir = pathInput(prefill.folder || '', 'the game\'s install folder, e.g. S:\\Games\\Kingdom Come Deliverance II', { folder: true });
  let busy = false;
  let touched = false;
  const hint = h('div', { class: 'inline-validation', role: 'status', 'aria-live': 'polite', 'data-testid': 'folder-validation-hint' });
  const status = h('span', { class: 'progress-msgs' });
  const result = h('div', { class: 'stack', style: { marginTop: '14px' } });

  let lang;
  const getError = () => {
    const folder = dir.input.value.trim();
    const targetCode = lang.code();
    if (!folder && !targetCode) return 'Enter a game folder path and select a target language to scan.';
    if (!folder) return 'Enter a game folder path to scan.';
    if (!targetCode) return 'Select a target language to scan.';
    return '';
  };

  const sync = (markTouched = false) => {
    if (markTouched) touched = true;
    const err = getError();
    btn.disabled = busy || Boolean(err);
    setValidationHint(hint, err, touched);
    return !err;
  };

  lang = langPicker(prefill.lang || getLastTargetLang(), { onChange: () => sync(true) });
  dir.input.addEventListener('input', () => sync(true));
  dir.input.addEventListener('change', () => sync(true));

  const btn = h('button', {
    type: 'button',
    class: 'primary',
    onclick: async () => {
      if (!sync(true)) {
        if (!dir.input.value.trim()) dir.input.focus();
        else (lang.sel.value === 'other' ? lang.codeInput : lang.sel).focus();
        return;
      }
      const folderPath = dir.input.value.trim();
      const targetCode = lang.code();
      saveLastTargetLang(targetCode);
      busy = true;
      sync();
      fill(result);
      try {
        status.textContent = 'Scanning…';
        const r = await api('/scan', { method: 'POST', body: { folder: folderPath, target_code: targetCode } });
        const rep = await runJob(r.job, status);
        status.textContent = '';
        fill(result, scanResult(rep, lang, prefill.activeDrawers));
      } catch (e) {
        fail(e);
        status.textContent = '';
      } finally {
        busy = false;
        sync();
      }
    },
  }, 'Find the localization files');

  sync(false);

  return h('div', { class: 'stack' },
    prefill.folder ? h('div', { class: 'issue ok' }, 'Game folder pre-filled from your previous project — click "Find the localization files" when ready.') : null,
    field('Game folder', dir.el, 'Localie looks through the folder (and inside the game\'s archives) for the files that hold the game\'s text. Nothing is changed.'),
    lang.el,
    h('div', { class: 'row' }, btn, status),
    hint,
    result);
}

function scanResult(rep, lang, activeDrawers = null, opts = {}) {
  const e = rep.engine || {};
  const head1 = h('div', {},
    h('h2', { style: { marginBottom: '2px' } }, rep.title),
    h('div', { class: 'small muted' }, `${e.name || 'Unknown engine'}${(e.evidence || []).length ? ' — ' + e.evidence.slice(0, 2).join(', ') : ''} · `
      + `${fmt(rep.stats?.files)} files looked at in ${rep.stats?.seconds ?? '?'} s`));
  const notes = (rep.notes || []).map((n) => h('div', { class: 'issue warning' }, n));
  if (rep.adapter === 'bg3') return [head1, ...notes, bg3FromScan(rep, lang, activeDrawers)];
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
  const name = h('input', { value: rep.suggested?.name || '', placeholder: 'Enter a project name' });
  const status = h('span', { class: 'progress-msgs' });
  const validationHint = h('div', { class: 'inline-validation', role: 'status', 'aria-live': 'polite', 'data-testid': 'scan-validation-hint' });
  const setupDrawer = createAgentSetupDrawer();
  if (activeDrawers) activeDrawers.add(setupDrawer);
  let busy = false;
  let create;
  let createStart;

  const selectAll = h('input', {
    type: 'checkbox',
    'aria-label': 'Select all files',
    onchange: () => {
      for (const box of checks.values()) box.checked = selectAll.checked;
      recount();
    },
  });

  const getChosen = () => sources.filter((r) => checks.get(r.id)?.checked);

  const updateCreateState = (showError = false) => {
    const chosenCount = getChosen().length;
    const hasName = Boolean(name.value.trim());
    setNameInputState(name, hasName);
    let msg = '';
    if (!sources.length) {
      msg = 'No readable localization files were found to import.';
    } else if (!chosenCount && !hasName) {
      msg = 'Select at least one file to translate and enter a project name.';
    } else if (!chosenCount) {
      msg = 'Select at least one file to translate.';
    } else if (!hasName) {
      msg = 'Enter a project name.';
    }
    if (create && createStart) {
      create.disabled = createStart.disabled = busy || !sources.length || !chosenCount || !hasName;
    }
    setValidationHint(validationHint, msg, showError || Boolean(msg && sources.length));
  };

  const recount = () => {
    const chosen = getChosen();
    total.textContent = fmt(chosen.reduce((a, r) => a + r.strings, 0));
    selectAll.checked = sources.length > 0 && chosen.length === sources.length;
    selectAll.indeterminate = chosen.length > 0 && chosen.length < sources.length;
    updateCreateState();
  };

  const label = (r) => (r.member ? h('span', {}, h('span', { class: 'muted' }, `${r.path} › `), r.member) : r.path);
  const rows = [...sources].sort((a, b) => (b.selected - a.selected) || (b.strings - a.strings)).map((r) => {
    const box = h('input', { type: 'checkbox', checked: r.selected, onchange: recount });
    checks.set(r.id, box);
    return h('tr', {},
      h('td', { class: 'col-check' }, box),
      h('td', { class: 'small mono' }, label(r)),
      h('td', { class: 'small' }, r.format),
      h('td', { class: 'small' }, langName(r.language)),
      h('td', { class: 'num' }, fmt(r.strings)),
      h('td', { class: 'small muted' }, h('div', { class: 'cell-text' }, (r.sample || [])[0] || '')));
  });

  const table = rows.length
    ? h('div', { class: 'table-scroll' },
        h('table', { class: 'fixed' },
          h('colgroup', {},
            h('col', { style: { width: '36px' } }), h('col', { style: { width: '40%' } }),
            h('col', { style: { width: '100px' } }), h('col', { style: { width: '96px' } }),
            h('col', { style: { width: '84px' } }), h('col')),
          h('thead', {}, h('tr', {},
            h('th', { class: 'col-check' }, selectAll),
            h('th', {}, 'File'), h('th', {}, 'Format'), h('th', {}, 'Language'),
            h('th', { class: 'num' }, 'Strings'), h('th', {}, 'Example'))),
          h('tbody', {}, rows)))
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

  const make = async (start) => {
    const chosen = getChosen();
    const projectName = name.value.trim();
    if (!chosen.length || !projectName) {
      updateCreateState(true);
      if (!projectName) name.focus();
      return;
    }
    busy = true;
    updateCreateState();
    try {
      const r = await api('/projects/from-scan', {
        method: 'POST',
        body: {
          name: projectName,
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
      busy = false;
      updateCreateState();
    }
  };

  create = h('button', { type: 'button', onclick: () => make(false) }, 'Create project & import');
  createStart = h('button', {
    type: 'button',
    class: 'primary',
    onclick: () => {
      if (!getChosen().length || !name.value.trim()) {
        updateCreateState(true);
        if (!name.value.trim()) name.focus();
        return;
      }
      if (!state.meta?.agents_ready) {
        setupDrawer.open();
        return;
      }
      make(true);
    },
    title: 'Creates the project, collects glossary terms, writes the context guide and starts continuous translation with your default agent',
  }, 'Create & start translating');

  name.addEventListener('input', () => updateCreateState(true));
  name.addEventListener('change', () => updateCreateState(true));
  recount();

  const [fontBanner, fontList] = renderFontDiagnostics(rep.fonts);

  return [
    head1, ...notes, table,
    otherLangs.length ? h('div', { class: 'small muted' }, `Also in: ${otherLangs.map(langName).join(', ')} (not needed).`) : null,
    engineOwn.length ? h('div', { class: 'small muted' }, `Left out: ${fmt(engineOwn.reduce((a, r) => a + r.strings, 0))} strings of the engine itself (editor and system messages in ${engineOwn.length} file${engineOwn.length > 1 ? 's' : ''}). They are not the game's text and are never shown to a player.`) : null,
    refBlock, detBlock,
    fontBanner,
    fontList,
    h('div', { class: 'row', style: { marginTop: '6px', alignItems: 'flex-end', gap: '12px' } },
      h('div', { style: { flex: '1 1 260px', maxWidth: '460px', minWidth: '0' } }, field('Project name', name)),
      h('div', { class: 'small muted', style: { paddingBottom: '8px' } }, 'Selected: ', total, ' strings')),
    validationHint,
    h('div', { class: 'row' }, createStart, create, status),
    setupDrawer.el,
  ];
}

function bg3FromScan(rep, lang, activeDrawers = null) {
  const name = h('input', { value: rep.suggested?.name || '', placeholder: 'Enter a project name' });
  const status = h('span', { class: 'progress-msgs' });
  const validationHint = h('div', { class: 'inline-validation', role: 'status', 'aria-live': 'polite', 'data-testid': 'bg3-validation-hint' });
  const setupDrawer = createAgentSetupDrawer();
  if (activeDrawers) activeDrawers.add(setupDrawer);

  const refPaths = Array.isArray(rep.suggested?.reference_paths) && rep.suggested.reference_paths.length
    ? rep.suggested.reference_paths
    : (rep.suggested?.reference_path ? [rep.suggested.reference_path] : []);
  const refChecks = new Map();
  const refAsEditable = h('input', { type: 'checkbox' });

  const getSelectedRef = () => {
    for (const [p, box] of refChecks.entries()) {
      if (box.checked) return p;
    }
    return '';
  };

  const syncRefControls = () => {
    const hasRef = Boolean(getSelectedRef());
    refAsEditable.disabled = !hasRef;
    if (!hasRef) refAsEditable.checked = false;
  };

  const refBlock = refPaths.length
    ? h('div', { class: 'stack' },
        h('h3', {}, `Already in ${langName(lang.code())}`),
        h('p', { class: 'small muted' }, 'Found an existing target-language localization package in Data/Localization. Use it as a read-only reference hint, or import it directly as editable project translations.'),
        refPaths.map((p, idx) => {
          const box = h('input', {
            type: 'checkbox',
            checked: idx === 0,
            onchange: () => {
              if (box.checked) {
                for (const [otherPath, otherBox] of refChecks.entries()) {
                  if (otherPath !== p) otherBox.checked = false;
                }
              }
              syncRefControls();
            },
          });
          refChecks.set(p, box);
          const display = p.split(/[\\/]/).slice(-3).join('/');
          return h('label', { class: 'check small' }, box, h('span', { class: 'mono' }, display));
        }),
        h('label', { class: 'check small' }, refAsEditable, 'Import as editable translations (populates project progress directly)'))
    : null;
  if (refPaths.length) syncRefControls();

  let busy = false;
  let create;
  let createStart;

  const updateState = (showError = false) => {
    const hasName = Boolean(name.value.trim());
    const hasSource = Boolean(rep.suggested?.source_path);
    setNameInputState(name, hasName);
    let msg = '';
    if (!hasSource) msg = 'No Baldur\'s Gate 3 source package was found.';
    else if (!hasName) msg = 'Enter a project name.';
    if (create && createStart) {
      create.disabled = createStart.disabled = busy || !hasName || !hasSource;
    }
    setValidationHint(validationHint, msg, showError || Boolean(msg));
  };

  const make = async (start) => {
    const projectName = name.value.trim();
    if (!projectName || !rep.suggested?.source_path) {
      updateState(true);
      if (!projectName) name.focus();
      return;
    }
    busy = true;
    updateState();
    try {
      const selectedRef = getSelectedRef();
      const r = await api('/projects', {
        method: 'POST',
        body: {
          name: projectName,
          game: 'bg3',
          source_path: rep.suggested.source_path,
          game_dir: rep.suggested.game_dir || '',
          reference_path: selectedRef,
          import_reference_as_editable: Boolean(selectedRef && refAsEditable.checked),
          target_code: lang.code(),
          target_lang: lang.name(),
          start,
        },
      });
      const res = await runJob(r.job, status);
      const ed = res.reference?.editable_imported;
      const edNote = ed ? ` (${fmt(ed)} editable translations loaded)` : '';
      if (start && res.started?.ok) toast(`Imported ${fmt(res.total)} strings${edNote}. Translation is running.`, 'ok');
      else if (start) toast(`Imported ${fmt(res.total)} strings${edNote}, but translation did not start: ${res.started?.why || 'unknown reason'}`, 'warn');
      else toast(`Imported ${fmt(res.total)} strings${edNote}.`, 'ok');
      location.hash = `#/p/${r.slug}/${start && res.started?.ok ? 'agents' : 'overview'}`;
    } catch (e) {
      fail(e);
      status.textContent = '';
    } finally {
      busy = false;
      updateState();
    }
  };

  create = h('button', { type: 'button', onclick: () => make(false) }, 'Create project & import');
  createStart = h('button', {
    type: 'button',
    class: 'primary',
    onclick: () => {
      if (!name.value.trim() || !rep.suggested?.source_path) {
        updateState(true);
        if (!name.value.trim()) name.focus();
        return;
      }
      if (!state.meta?.agents_ready) {
        setupDrawer.open();
        return;
      }
      make(true);
    },
    title: 'Creates the project, collects glossary terms, writes the context guide and starts continuous translation with your default agent',
  }, 'Create & start translating');

  name.addEventListener('input', () => updateState(true));
  name.addEventListener('change', () => updateState(true));
  updateState(false);

  const [fontBanner, fontList] = renderFontDiagnostics(rep.fonts);

  return h('div', { class: 'stack' },
    h('div', { class: 'small mono' }, rep.suggested?.source_path || ''),
    refBlock,
    fontBanner,
    fontList,
    field('Project name', name),
    validationHint,
    h('div', { class: 'row' }, createStart, create, status),
    setupDrawer.el);
}

function fileProjectForm(prefill = {}) {
  const m = state.meta;
  const name = h('input', { placeholder: "e.g. Baldur's Gate 3 — Spanish" });
  const game = select(m.games.map((g) => [g.id, g.id === 'generic' ? 'Another game (CSV, JSON, XML, PO, YML, INI, locres, STRINGS…)' : g.name]), 'bg3');
  const src = pathInput('', m.games[0].source_hint, { title: 'Original-language localization file' });
  const ref = pathInput('', 'optional — e.g. an existing machine translation', { title: 'Existing translation (reference)' });
  const asEditable = h('input', { type: 'checkbox' });
  const hint = h('div', { class: 'inline-validation', role: 'status', 'aria-live': 'polite', 'data-testid': 'file-validation-hint' });
  const status = h('div', { class: 'progress-msgs' });
  const result = h('div', { class: 'stack' });
  let busy = false;
  let touched = false;
  let lang;

  const getError = () => {
    const generic = game.value === 'generic';
    const missing = [];
    if (!generic && !name.value.trim()) missing.push('a project name');
    if (!src.input.value.trim()) missing.push('a source localization file');
    if (!lang.code()) missing.push('a target language');
    if (!missing.length) return '';
    if (missing.length === 1) return `Provide ${missing[0]} to continue.`;
    const last = missing.pop();
    return `Provide ${missing.join(', ')} and ${last} to continue.`;
  };

  const sync = (markTouched = false) => {
    if (markTouched) touched = true;
    const err = getError();
    btn.disabled = busy || Boolean(err);
    setValidationHint(hint, err, touched);
    return !err;
  };

  lang = langPicker(prefill.lang || getLastTargetLang(), { onChange: () => sync(true) });
  name.addEventListener('input', () => sync(true));
  name.addEventListener('change', () => sync(true));
  src.input.addEventListener('input', () => sync(true));
  src.input.addEventListener('change', () => sync(true));

  const btn = h('button', {
    type: 'button',
    class: 'primary',
    onclick: async () => {
      if (!sync(true)) {
        if (game.value !== 'generic' && !name.value.trim()) name.focus();
        else if (!src.input.value.trim()) src.input.focus();
        else (lang.sel.value === 'other' ? lang.codeInput : lang.sel).focus();
        return;
      }
      const code = lang.code();
      const lname = lang.name();
      saveLastTargetLang(code);
      busy = true;
      sync();
      try {
        if (game.value === 'generic') {
          status.textContent = 'Reading the file…';
          const r = await api('/scan', { method: 'POST', body: { file: src.input.value.trim(), target_code: code } });
          const rep = await runJob(r.job, status);
          status.textContent = '';
          if (name.value.trim()) rep.suggested = { ...(rep.suggested || {}), name: name.value.trim() };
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
            name: name.value.trim(),
            game: game.value,
            source_path: src.input.value.trim(),
            reference_path: ref.input.value.trim(),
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
        busy = false;
        sync();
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
    sync(false);
  });

  sync(false);

  return h('div', { class: 'stack' },
    h('div', { class: 'grid g2' }, field('Project name', name), field('Game', game)),
    field('Source file (original language)', src.el, 'For Baldur\'s Gate 3: Data\\Localization\\English.pak from an unmodified install (.pak, .loca or LSLib .xml). For other games pick any supported text file — or use "From a game folder" to let Localie find them.'),
    refField,
    lang.el,
    h('div', { class: 'row' }, btn, status),
    hint,
    result);
}
