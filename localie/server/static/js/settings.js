import {
  antigravityModelSelect, api, confirmDialog, fail, field, fill, fmt, h, head, main, mb, openDeleteProjectModal, openRescanModal, runJob, state, toast,
} from './core.js';
import { refreshEnvironment } from './doctor.js';

export async function settings(params = {}) {
  const i = state.info;
  const s = i.settings;
  const slug = state.slug;
  const agyModels = state.meta?.models?.antigravity || [];
  const defaultAgy = i.default_models?.antigravity || state.meta?.models?.default_antigravity || agyModels[0]?.id || '';
  const defaultEntry = agyModels.find((m) => m.id === defaultAgy);
  const defaultAgyLabel = defaultEntry ? `${defaultEntry.name}` : (defaultAgy || 'the CLI default model');

  const agyPicker = antigravityModelSelect({
    value: s.antigravity_model || '',
    defaultLabel: defaultAgy,
    includeDefaultOption: true,
  });

  const inputs = {
    batch_units: h('input', { type: 'number', min: 20, value: s.batch_units }),
    batch_chars: h('input', { type: 'number', min: 500, value: s.batch_chars }),
    review_units: h('input', { type: 'number', min: 10, value: s.review_units }),
    glossary_units: h('input', { type: 'number', min: 10, value: s.glossary_units }),
    tm_examples: h('input', { type: 'number', min: 0, value: s.tm_examples }),
    tm_example_chars: h('input', { type: 'number', min: 0, value: s.tm_example_chars ?? 4000 }),
    include_reference: h('input', { type: 'checkbox', checked: s.include_reference }),
    stage_notes: h('input', { type: 'checkbox', checked: s.stage_notes }),
    claude_model: h('input', { value: s.claude_model || '', placeholder: 'e.g. opus, sonnet' }),
    antigravity_fallbacks: h('input', { value: s.antigravity_fallbacks || '', placeholder: 'optional, comma-separated model IDs' }),
    gemini_model: h('input', { value: s.gemini_model || '', placeholder: 'empty = the CLI default' }),
    api_fallbacks: h('input', { value: s.api_fallbacks || '', placeholder: 'e.g. api:<provider>:<model>' }),
    cli_only: h('input', { type: 'checkbox', checked: !!s.cli_only }),
    budget_tokens_day: h('input', { type: 'number', min: 0, step: 1000, value: s.budget_tokens_day ?? 0 }),
    budget_tokens_project: h('input', { type: 'number', min: 0, step: 1000, value: s.budget_tokens_project ?? 0 }),
    budget_cost_project: h('input', { type: 'number', min: 0, step: 0.5, value: s.budget_cost_project ?? 0 }),
    review_share: h('input', { type: 'number', min: 0, max: 100, value: s.review_share ?? 20, style: { width: '90px' } }),
    keep_work_days: h('input', { type: 'number', min: 0, value: s.keep_work_days ?? 30 }),
    keep_history: h('input', { type: 'number', min: 0, value: s.keep_history ?? 3 }),
    keep_builds: h('input', { type: 'number', min: 0, value: s.keep_builds ?? 3 }),
  };

  // Batch size presets + synced slider for review_share
  const batchPresets = [150, 250, 350, 500];
  const presetHost = h('div', { class: 'preset-group', style: { marginTop: '4px' } });
  const renderPresets = () => {
    const cur = Number(inputs.batch_units.value) || 0;
    fill(presetHost, batchPresets.map((n) => h('button', {
      type: 'button',
      class: `preset-btn${cur === n ? ' active' : ''}`,
      onclick: () => { inputs.batch_units.value = String(n); renderPresets(); },
    }, String(n))));
  };
  inputs.batch_units.addEventListener('input', renderPresets);
  renderPresets();

  const reviewRange = h('input', { type: 'range', min: 0, max: 100, value: s.review_share ?? 20, style: { flex: 1 } });
  reviewRange.addEventListener('input', () => { inputs.review_share.value = reviewRange.value; });
  inputs.review_share.addEventListener('input', () => { reviewRange.value = inputs.review_share.value || 0; });

  // Antigravity fallback chips
  const fallbackChips = h('div', { class: 'chip-picker' });
  const parseFb = () => inputs.antigravity_fallbacks.value.split(',').map((x) => x.trim()).filter(Boolean);
  const renderFbChips = () => {
    const models = state.meta?.models?.antigravity || [];
    const current = new Set(parseFb());
    const known = new Set(models.map((m) => m.id));
    const chips = [
      ...models.map((m) => ({ id: m.id, label: m.name })),
      ...[...current].filter((id) => !known.has(id)).map((id) => ({ id, label: id })),
    ];
    fill(fallbackChips, chips.map((c) => h('button', {
      type: 'button',
      class: `chip-btn${current.has(c.id) ? ' active' : ''}`,
      title: c.id,
      onclick: () => {
        const list = parseFb();
        const next = current.has(c.id) ? list.filter((x) => x !== c.id) : [...list, c.id];
        inputs.antigravity_fallbacks.value = next.join(', ');
        renderFbChips();
      },
    }, current.has(c.id) ? `✓ ${c.label}` : `+ ${c.label}`)));
  };
  inputs.antigravity_fallbacks.addEventListener('input', renderFbChips);
  renderFbChips();

  const usd = (n) => {
    if (n === null || n === undefined) return 'unknown';
    const v = Number(n);
    if (!Number.isFinite(v)) return 'unknown';
    if (v > 0 && v < 0.01) return `$${v.toFixed(4)}`;
    return `$${v.toFixed(2)}`;
  };
  const tok = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(Math.round(n || 0)));

  const estimateEl = h('div', { class: 'small' }, 'Estimating…');
  const renderEstimate = (est) => {
    const tiles = h('div', { class: 'grid g4' },
      h('div', { class: 'card tile', style: { marginTop: 0, padding: '10px 12px' } },
        h('div', { class: 'label' }, 'Remaining'),
        h('div', { class: 'value', style: { fontSize: '18px' } }, fmt(est.unique_left)),
        h('div', { class: 'sub' }, `${fmt(est.chars_left)} chars`)),
      h('div', { class: 'card tile', style: { marginTop: 0, padding: '10px 12px' } },
        h('div', { class: 'label' }, 'Est. requests'),
        h('div', { class: 'value', style: { fontSize: '18px' } }, fmt(est.requests)),
        h('div', { class: 'sub' }, est.basis === 'history' ? 'from project history' : 'from prompt & text size')),
      h('div', { class: 'card tile', style: { marginTop: 0, padding: '10px 12px' } },
        h('div', { class: 'label' }, 'Est. input tokens'),
        h('div', { class: 'value', style: { fontSize: '18px' } }, tok((est.tokens_in || 0) + (est.cached_in || 0))),
        h('div', { class: 'sub' }, `static ~${tok(est.static_tokens)}/req`)),
      h('div', { class: 'card tile', style: { marginTop: 0, padding: '10px 12px' } },
        h('div', { class: 'label' }, 'Est. output tokens'),
        h('div', { class: 'value', style: { fontSize: '18px' } }, tok(est.tokens_out)),
        h('div', { class: 'sub' }, `total ${tok(est.total_tokens)} tokens`)));
    const modelTable = est.models && est.models.length
      ? h('table', { style: { marginTop: '8px' } },
          h('thead', {}, h('tr', {},
            h('th', {}, 'API fallback model'),
            h('th', { class: 'num' }, 'Rates ($/1M in / out / cached)'),
            h('th', { class: 'num' }, 'Est. USD cost'))),
          h('tbody', {}, est.models.map((m) => h('tr', {},
            h('td', { class: 'mono' }, m.model),
            h('td', { class: 'num muted' }, m.known && m.rates ? `$${m.rates.in} / $${m.rates.out} / $${m.rates.cached_in}` : 'unlisted'),
            h('td', { class: 'num' }, m.known ? h('b', {}, usd(m.cost_usd)) : h('span', { class: 'pill' }, 'unknown'))))))
      : h('div', { class: 'muted', style: { marginTop: '6px' } },
          'Add an api:<provider>:<model> fallback above to preview USD cost estimates.');
    fill(estimateEl,
      tiles,
      modelTable,
      h('div', { class: 'muted', style: { marginTop: '6px' } },
        `Price table updated ${est.prices_updated || '—'}. Estimates assume API fallback translates all remaining strings.`));
  };
  let estTimer = null;
  const refreshEstimate = () => {
    const q = encodeURIComponent(inputs.api_fallbacks.value || '');
    api(`/p/${slug}/estimate?api_fallbacks=${q}`).then(renderEstimate).catch(() => fill(estimateEl, 'Could not estimate cost.'));
  };
  inputs.api_fallbacks.addEventListener('input', () => {
    clearTimeout(estTimer);
    estTimer = setTimeout(refreshEstimate, 300);
  });
  refreshEstimate();

  const budgetKeys = new Set(['budget_tokens_day', 'budget_tokens_project', 'budget_cost_project']);
  const save = async () => {
    const body = Object.fromEntries(Object.entries(inputs).map(([k, el]) => {
      if (el.type === 'checkbox') return [k, el.checked];
      if (budgetKeys.has(k) && el.value === '') return [k, 0];
      return [k, el.value];
    }));
    body.antigravity_model = agyPicker.value();
    try {
      const updated = await api(`/p/${slug}/settings`, { method: 'PUT', body });
      state.info.settings = updated;
      refreshEstimate();
      toast('Settings saved.', 'ok');
    } catch (e) { fail(e); }
  };

  // Legacy model upgrade banner
  const bannerHost = h('div');
  const renderBanner = () => {
    if (!state.info.legacy_model) {
      fill(bannerHost);
      return;
    }
    const upgradeBtn = h('button', {
      class: 'primary',
      onclick: async () => {
        upgradeBtn.disabled = true;
        try {
          const updated = await api(`/p/${slug}/migrate-model`, { method: 'POST', body: { model: defaultAgy } });
          state.info.settings = updated;
          state.info.legacy_model = null;
          agyPicker.setValue(updated.antigravity_model || defaultAgy);
          renderBanner();
          toast(`Switched project model to ${defaultAgyLabel}.`, 'ok');
        } catch (e) {
          fail(e);
          upgradeBtn.disabled = false;
        }
      },
    }, `Switch to ${defaultAgyLabel}`);
    fill(bannerHost, h('div', { class: 'upgrade-banner' },
      h('div', { class: 'stack', style: { gap: '2px' } },
        h('b', {}, `Legacy model configured: ${state.info.legacy_model}`),
        h('span', { class: 'small muted' }, defaultAgy
          ? `Upgrade to the recommended default (${defaultAgy}) for better quality and quota reliability.`
          : 'Switch to the live CLI default model for better quality and quota reliability.')),
      upgradeBtn));
  };
  renderBanner();

  // Storage card
  let lastStorage = null;
  const storageEl = h('div', { class: 'small' }, 'Measuring…');
  const cleanStatus = h('span', { class: 'progress-msgs' });
  const showStorage = (z) => {
    lastStorage = z;
    fill(storageEl,
      h('div', { class: 'grid g4' },
        h('div', { class: 'card tile', style: { padding: '10px 12px' } }, h('div', { class: 'label' }, 'Whole project'), h('div', { class: 'value', style: { fontSize: '18px' } }, mb(z.total))),
        h('div', { class: 'card tile', style: { padding: '10px 12px' } }, h('div', { class: 'label' }, 'Database'), h('div', { class: 'value', style: { fontSize: '18px' } }, mb(z.database)), h('div', { class: 'sub' }, `${fmt(z.history)} history rows`)),
        h('div', { class: 'card tile', style: { padding: '10px 12px' } }, h('div', { class: 'label' }, 'Batch folders'), h('div', { class: 'value', style: { fontSize: '18px' } }, mb(z.work.bytes)), h('div', { class: 'sub' }, `${fmt(z.work.folders)} folders, ${z.work.archives} zips`)),
        h('div', { class: 'card tile', style: { padding: '10px 12px' } }, h('div', { class: 'label' }, 'Builds & Backups'), h('div', { class: 'value', style: { fontSize: '18px' } }, mb(z.builds.bytes + z.backups)), h('div', { class: 'sub' }, `${z.builds.count} builds · src ${mb(z.source)}`))));
  };
  api(`/p/${slug}/storage`).then(showStorage).catch(() => fill(storageEl, 'Could not measure the folder.'));

  const readRetention = (el, fallback) => {
    const raw = String(el.value ?? '').trim();
    if (raw === '') return fallback;
    const n = Number(raw);
    return Number.isFinite(n) && n >= 0 ? Math.floor(n) : fallback;
  };

  const cleanBtn = h('button', {
    type: 'button',
    title: 'Packs finished batch folders into monthly zip files, removes old history rows and old builds as set above, and compacts the database. Translations, your own edits and backups of game files are never removed.',
    onclick: async (e) => {
      const btn = e.currentTarget;
      const keepWorkDays = readRetention(inputs.keep_work_days, s.keep_work_days ?? 30);
      const keepHistory = readRetention(inputs.keep_history, s.keep_history ?? 3);
      const keepBuilds = readRetention(inputs.keep_builds, s.keep_builds ?? 3);
      const curFolders = lastStorage?.work?.folders ?? 0;
      const curArchives = lastStorage?.work?.archives ?? 0;
      const curHistory = lastStorage?.history ?? 0;
      const curBuilds = lastStorage?.builds?.count ?? 0;
      const buildsToRemove = keepBuilds > 0 ? Math.max(0, curBuilds - keepBuilds) : 0;

      const archiveSummary = keepWorkDays > 0
        ? `Pack finished batch folders older than ${fmt(keepWorkDays)} day${keepWorkDays === 1 ? '' : 's'} into monthly zip archives (currently ${fmt(curFolders)} folders, ${fmt(curArchives)} zips).`
        : `Keep batch folders unarchived (0 days; rebuildable files in finished batches will still be trimmed).`;
      const historySummary = keepHistory > 0
        ? `Prune older model translation history beyond the newest ${fmt(keepHistory)} per string (currently ${fmt(curHistory)} history rows; your own edits are always kept).`
        : `Keep all ${fmt(curHistory)} history rows (0 = keep everything).`;
      const buildsSummary = keepBuilds > 0
        ? `Remove old standalone builds beyond the newest ${fmt(keepBuilds)} (${fmt(curBuilds)} currently on disk; ${fmt(buildsToRemove)} will be removed).`
        : `Keep all ${fmt(curBuilds)} standalone builds (0 = keep every build).`;

      const ok = await confirmDialog({
        title: 'Clean up project storage?',
        message: h('div', { class: 'stack', style: { gap: '6px' } },
          h('p', { style: { margin: 0 } }, 'This cleanup runs with the storage retention values shown on this tab without saving edits from other settings tabs:'),
          h('ul', { class: 'small', style: { margin: '2px 0 0 18px', padding: 0 } },
            h('li', {}, archiveSummary),
            h('li', {}, historySummary),
            h('li', {}, buildsSummary),
            h('li', {}, 'Compact the SQLite database if translation is not running.')),
          h('p', { class: 'small muted', style: { margin: 0 } }, 'Translations, your own edits, and game file backups are never removed.')),
        confirmLabel: 'Clean up now',
      });
      if (!ok) return;

      btn.disabled = true;
      try {
        const { job } = await api(`/p/${slug}/storage/clean`, {
          method: 'POST',
          body: {
            keep_work_days: keepWorkDays,
            keep_history: keepHistory,
            keep_builds: keepBuilds,
          },
        });
        const r = await runJob(job, cleanStatus);
        showStorage(r.after);
        cleanStatus.textContent = '';
        toast(`Freed ${mb(Math.max(0, r.freed))}.`, 'ok');
      } catch (err) { fail(err); }
      btn.disabled = false;
    },
  }, 'Clean up now');

  const t = state.meta.tools;

  // ---- Provider Credentials & CLI Auth Readiness ----------------------------------------------
  const providersHost = h('div', { class: 'provider-section' },
    h('div', { class: 'provider-section-head' },
      h('h2', {}, 'Provider Credentials & Connection'),
      h('span', { class: 'small muted' }, 'Loading…')));
  const cliHost = h('div', { class: 'provider-section' },
    h('h2', { style: { margin: 0 } }, 'CLI Agents & Auth Readiness'),
    h('div', { class: 'small muted' }, 'Loading…'));

  let providerData = { api: [], cli: [] };
  const testingKeys = new Set();
  const showCustomUrl = new Set();
  let testingAll = false;
  let autoProbedCli = false;

  const apiStatusInfo = (p) => {
    if (testingKeys.has(`api:${p.id}`)) return { cls: 'muted', text: 'Testing connection…' };
    const lt = p.last_test;
    if (lt) {
      if (lt.status === 'ok') {
        const src = p.source === 'env' ? 'environment variable' : (p.source || 'localie.json');
        const ms = typeof lt.latency_ms === 'number' ? ` (${lt.latency_ms} ms)` : '';
        return { cls: 'ok', text: `Connected · ${src}${ms}` };
      }
      if (lt.status === 'auth_error' || lt.status === 'unreachable') {
        return { cls: 'err', text: lt.message || 'Connection failed' };
      }
    }
    if (p.source === 'env') {
      return { cls: 'env', text: 'Controlled by environment variable' };
    }
    if (p.configured) {
      const preview = p.masked_key ? ` · ${p.masked_key}` : '';
      return { cls: 'ok', text: `Configured · localie.json${preview}` };
    }
    return { cls: 'muted', text: 'Not configured' };
  };

  const cliStatusInfo = (c) => {
    if (!c.installed) return { cls: 'muted', text: 'Not installed' };
    if (testingKeys.has(`cli:${c.id}`)) return { cls: 'muted', text: 'Checking…' };
    if (c.status === 'ok') return { cls: 'ok', text: 'Ready' };
    if (c.status === 'auth_error') return { cls: 'warn', text: c.message || 'Not logged in' };
    if (c.status === 'unreachable') return { cls: 'err', text: c.message || 'Unreachable' };
    return { cls: 'muted', text: 'Installed — click Test' };
  };

  const runSingleTest = async (kind, id, { silent = false } = {}) => {
    const key = `${kind}:${id}`;
    testingKeys.add(key);
    renderProviders();
    try {
      const res = await api('/providers/test', { method: 'POST', body: { provider: id, kind } });
      if (kind === 'api') {
        providerData.api = providerData.api.map((p) => (p.id === id ? { ...p, last_test: res } : p));
      } else {
        providerData.cli = providerData.cli.map((c) => (c.id === id
          ? { ...c, status: res.status, message: res.message, ok: Boolean(res.ok), last_test: res }
          : c));
        refreshEnvironment().catch(() => {});
      }
      if (!silent) {
        if (res.ok) toast(`${res.name || id}: connected.`, 'ok');
        else toast(`${res.name || id}: ${res.message || res.status}`, res.status === 'not_configured' ? 'warn' : 'error');
      }
    } catch (e) {
      if (!silent) fail(e);
    } finally {
      testingKeys.delete(key);
      renderProviders();
    }
  };

  const runTestAll = async () => {
    testingAll = true;
    providerData.api.forEach((p) => testingKeys.add(`api:${p.id}`));
    providerData.cli.filter((c) => c.installed).forEach((c) => testingKeys.add(`cli:${c.id}`));
    renderProviders();
    try {
      const res = await api('/providers/test', { method: 'POST', body: { provider: 'all' } });
      if (res.providers) providerData = res.providers;
      refreshEnvironment().catch(() => {});
      toast('Connection checks completed.', 'ok');
    } catch (e) {
      fail(e);
    } finally {
      testingAll = false;
      testingKeys.clear();
      renderProviders();
    }
  };

  const renderProviders = () => {
    const testAllBtn = h('button', {
      type: 'button',
      class: 'small',
      disabled: testingAll,
      onclick: runTestAll,
    }, testingAll ? 'Testing…' : 'Test all');

    const apiRows = providerData.api.map((p) => {
      const st = apiStatusInfo(p);
      const isEnvKey = p.source === 'env' && Boolean(p.env_var);
      const isEnvUrl = p.base_url_source === 'env' && Boolean(p.base_url_env_var);
      const busy = testingAll || testingKeys.has(`api:${p.id}`);

      const keyInput = isEnvKey
        ? h('input', {
            type: 'text',
            disabled: true,
            value: `Controlled by ${p.env_var}`,
            'aria-label': `${p.name} key`,
          })
        : h('input', {
            type: 'password',
            autocomplete: 'off',
            placeholder: p.masked_key || 'Enter API key',
            'aria-label': `${p.name} key`,
          });

      const showUrlInline = p.id === 'openai' || Boolean(p.base_url) || showCustomUrl.has(p.id);
      const urlInput = showUrlInline
        ? h('input', {
            type: 'url',
            class: 'url-input',
            disabled: isEnvUrl,
            value: isEnvUrl ? `Controlled by ${p.base_url_env_var}` : (p.base_url || ''),
            placeholder: p.default_base_url,
            title: 'Base URL (optional)',
            'aria-label': `${p.name} base URL (optional)`,
          })
        : null;

      const saveBtn = !isEnvKey
        ? h('button', {
            type: 'button',
            class: 'primary small',
            disabled: busy,
            onclick: async () => {
              const payload = {};
              const rawKey = keyInput.value.trim();
              if (rawKey) payload.api_key = rawKey;
              if (urlInput && !isEnvUrl) {
                const rawUrl = urlInput.value.trim();
                if (rawUrl !== (p.base_url || '')) payload.base_url = rawUrl;
                else if (!rawKey && rawUrl) payload.base_url = rawUrl;
              }
              if (!Object.keys(payload).length) {
                toast('Enter an API key or base URL to save.', 'warn');
                return;
              }
              saveBtn.disabled = true;
              try {
                const updated = await api(`/providers/${p.id}`, { method: 'PUT', body: payload });
                providerData.api = providerData.api.map((x) => (x.id === p.id ? { ...updated, last_test: null } : x));
                toast(`${p.name} credentials saved.`, 'ok');
                renderProviders();
              } catch (e) {
                fail(e);
                saveBtn.disabled = false;
              }
            },
          }, 'Save')
        : null;

      const testBtn = h('button', {
        type: 'button',
        class: 'small',
        disabled: busy,
        onclick: () => runSingleTest('api', p.id),
      }, testingKeys.has(`api:${p.id}`) ? 'Testing…' : 'Test');

      const clearBtn = (p.has_stored_key || p.has_stored_url)
        ? h('button', {
            type: 'button',
            class: 'danger small',
            disabled: busy,
            onclick: async () => {
              const ok = await confirmDialog({
                title: `Clear ${p.name} credentials?`,
                message: `Remove the stored ${p.name} API key and custom base URL from localie.json?`,
                confirmLabel: 'Clear credentials',
                danger: true,
              });
              if (!ok) return;
              clearBtn.disabled = true;
              try {
                const updated = await api(`/providers/${p.id}`, { method: 'DELETE' });
                providerData.api = providerData.api.map((x) => (x.id === p.id ? { ...updated, last_test: null } : x));
                showCustomUrl.delete(p.id);
                toast(`${p.name} stored credentials cleared.`, 'ok');
                renderProviders();
              } catch (e) {
                fail(e);
                clearBtn.disabled = false;
              }
            },
          }, 'Clear')
        : null;

      const urlToggle = (!showUrlInline && !isEnvKey)
        ? h('button', {
            type: 'button',
            class: 'ghost small',
            title: 'Set a custom base URL for this provider',
            onclick: () => { showCustomUrl.add(p.id); renderProviders(); },
          }, '+ URL')
        : null;

      return h('div', { class: 'provider-row', 'data-provider': p.id },
        h('div', { class: 'provider-meta' },
          h('div', { class: 'provider-name' }, p.name),
          h('div', { class: `provider-status ${st.cls}` }, st.text)),
        h('div', { class: 'provider-controls' },
          keyInput,
          urlInput,
          saveBtn,
          testBtn,
          clearBtn,
          urlToggle));
    });

    fill(providersHost,
      h('div', { class: 'provider-section-head' },
        h('h2', {}, 'Provider Credentials & Connection'),
        testAllBtn),
      h('div', { class: 'provider-list' }, apiRows));

    const cliRows = providerData.cli.map((c) => {
      const st = cliStatusInfo(c);
      const busy = testingAll || testingKeys.has(`cli:${c.id}`);
      return h('div', { class: 'cli-row', 'data-cli': c.id },
        h('div', { class: 'cli-info' },
          h('span', { class: 'cli-name' }, c.name),
          c.installed && c.path ? h('code', { class: 'cli-path' }, c.path) : null,
          h('span', { class: `provider-status ${st.cls}` }, st.text)),
        c.installed
          ? h('button', {
              type: 'button',
              class: 'small',
              disabled: busy,
              onclick: () => runSingleTest('cli', c.id),
            }, testingKeys.has(`cli:${c.id}`) ? 'Testing…' : 'Test')
          : null);
    });

    fill(cliHost,
      h('h2', { style: { margin: 0 } }, 'CLI Agents & Auth Readiness'),
      h('div', { class: 'cli-list' }, cliRows));
  };

  const loadProviders = async () => {
    try {
      providerData = await api('/providers');
      renderProviders();
      if (!autoProbedCli) {
        autoProbedCli = true;
        const toProbe = providerData.cli.filter((c) => c.installed && !c.last_test);
        for (const c of toProbe) {
          runSingleTest('cli', c.id, { silent: true });
        }
      }
    } catch (e) {
      fill(providersHost, h('div', { class: 'issue error' }, `Could not load provider credentials: ${e.message}`));
      fill(cliHost);
    }
  };
  loadProviders();

  // Tab panels (all stay mounted so Save preserves edits across tabs)
  const panels = {
    batches: h('div', { class: 'card stack' },
      h('h2', {}, 'Translation & Batches'),
      h('div', { class: 'grid g2' },
        field('Strings per translation batch', h('div', { class: 'stack', style: { gap: '4px' } }, inputs.batch_units, presetHost),
          'How many lines are sent in one model request. Quick presets: 150–500.'),
        field('Max source characters per batch', inputs.batch_chars, 'Keeps long books and letters in smaller batches.'),
        field('Strings per review batch', inputs.review_units),
        field('Share to review (%)', h('div', { class: 'row' }, reviewRange, inputs.review_share),
          'The review agent reads this share of the translations, the riskiest first. 100 reviews everything.'),
        field('Terms per glossary batch', inputs.glossary_units),
        field('Similar translated lines shown per batch', inputs.tm_examples, 'Translation memory: keeps wording consistent with earlier batches.'),
        field('Max characters for similar lines', inputs.tm_example_chars, 'Caps total source + target characters across translation-memory examples.')),
      h('label', { class: 'check' }, inputs.include_reference, 'Show the reference (old) translation to agents as a hint'),
      h('label', { class: 'check' }, inputs.stage_notes, 'Include the game’s stage notes for dialogue lines (better tone, ~25% more tokens)')),

    models: h('div', { class: 'card stack', style: { gap: '16px' } },
      providersHost,
      cliHost,
      h('div', { class: 'provider-section' },
        h('h3', { style: { margin: 0 } }, 'API models & fallback options'),
        field('API fallback models', inputs.api_fallbacks, 'Used only when CLI agents cannot work (quota exhausted or safety filter refusal). Format: api:<gemini|anthropic|openai>:<model>, comma-separated. Configure provider keys above or via environment variables.'),
        h('label', { class: 'check' }, inputs.cli_only, 'CLI only: never call an API model, even if one is listed'),
        h('h3', {}, 'API spend budgets'),
        h('div', { class: 'grid g3' },
          field('Daily API token cap (0 = no limit)', inputs.budget_tokens_day, 'Pauses API models until local midnight once reached. Free CLI models keep running.'),
          field('Project API token cap (0 = no limit)', inputs.budget_tokens_project, 'Pauses API models until you raise this limit.'),
          field('Project API USD budget (0 = no limit)', inputs.budget_cost_project, 'Estimated from the bundled price table; pauses API models once reached.')),
        h('h3', {}, 'Pre-run cost estimate'),
        estimateEl),
      h('div', { class: 'provider-section' },
        h('h3', { style: { margin: 0 } }, 'CLI Agent Models'),
        field('Antigravity model', agyPicker.el, 'Default model used by the Antigravity CLI runner.'),
        field('Antigravity fallback models', h('div', { class: 'stack', style: { gap: '4px' } }, inputs.antigravity_fallbacks, fallbackChips),
          'Used while the main model’s quota is used up, whenever the Agents panel leaves fallbacks empty. Comma-separated.'),
        h('div', { class: 'grid g2' },
          field('Claude Code model', inputs.claude_model),
          field('Gemini CLI model', inputs.gemini_model))),
      h('div', { class: 'provider-section' },
        h('h3', { style: { margin: 0 } }, 'Game Archive Tools & Project Folder'),
        h('div', { class: 'small stack', style: { gap: '3px' } },
          [['lslib', 'LSLib'], ['aesdumpster', 'AESDumpster (Unreal AES)'], ['retoc', 'retoc (UE5 IoStore)']].map(([k, l]) =>
            h('div', {}, h('span', { class: `dot ${t[k] ? 'on' : 'off'}` }), `${l}: `, t[k] || 'not found'))),
        h('div', { class: 'small mono muted' }, `${state.meta.projects_dir}\\${slug}`))),

    storage: h('div', { class: 'card stack' },
      h('h2', {}, 'Storage & Cleanup'),
      storageEl,
      h('div', { class: 'grid g3', style: { marginTop: '6px' } },
        field('Pack batch folders after (days)', inputs.keep_work_days, 'Finished batches older than this go into one zip file per month. 0 keeps the folders.'),
        field('Earlier model translations kept per string', inputs.keep_history, 'Your own edits are always kept. 0 keeps everything.'),
        field('Builds kept', inputs.keep_builds, '0 keeps every build.')),
      h('div', { class: 'row', style: { marginTop: '6px' } }, cleanBtn, cleanStatus)),

    danger: h('div', { class: 'card stack danger-zone' },
      h('h2', { style: { color: 'var(--err)' } }, 'Danger Zone'),
      h('div', { class: 'row between', style: { padding: '10px 0', borderBottom: '1px solid var(--border)' } },
        h('div', { class: 'stack', style: { gap: '2px', flex: 1 } },
          h('b', {}, 'Re-scan & start anew'),
          h('span', { class: 'small muted' }, 'Delete this project (optionally restoring original game files) and open the folder scanner pre-filled with this game.')),
        h('button', { onclick: () => openRescanModal(state.info) }, 'Re-scan & start anew')),
      h('div', { class: 'row between', style: { padding: '10px 0' } },
        h('div', { class: 'stack', style: { gap: '2px', flex: 1 } },
          h('b', {}, 'Delete project'),
          h('span', { class: 'small muted' }, 'Permanently remove this project folder, database, glossary, and builds from Localie.')),
        h('button', {
          class: 'danger',
          onclick: () => openDeleteProjectModal(state.info, () => { location.hash = '#/'; }),
        }, 'Delete project'))),
  };

  const tabDefs = [
    ['batches', 'Translation & Batches'],
    ['models', 'Models & Agents'],
    ['storage', 'Storage'],
    ['danger', 'Danger Zone'],
  ];
  let activeTab = panels[params.tab] ? params.tab : 'batches';
  const tabsBar = h('div', { class: 'tabs' });
  const showTab = (id) => {
    activeTab = id;
    fill(tabsBar, tabDefs.map(([tid, label]) => h('button', {
      type: 'button',
      class: tid === activeTab ? 'active' : '',
      onclick: () => showTab(tid),
    }, label)));
    for (const [tid, el] of Object.entries(panels)) {
      el.style.display = tid === activeTab ? '' : 'none';
    }
  };
  showTab(activeTab);

  main.append(
    head('Settings', state.info.name, h('button', { class: 'primary', onclick: save }, 'Save')),
    bannerHost,
    tabsBar,
    panels.batches,
    panels.models,
    panels.storage,
    panels.danger,
  );
}
