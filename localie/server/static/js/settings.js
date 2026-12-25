import {
  antigravityModelSelect, api, clearDirtyGuard, confirmDialog, fail, field, fill, fmt, h, head, main, mb, openDeleteProjectModal, openRescanModal, registerDirtyGuard, runJob, select, state, toast,
} from './core.js';
import { createProvidersSummaryCard } from './providers.js';

export async function settings(params = {}) {
  const i = state.info;
  const s = i.settings;
  const slug = state.slug;
  const agyModels = state.meta?.models?.antigravity || [];
  const defaultAgy = i.default_models?.antigravity || state.meta?.models?.default_antigravity || agyModels[0]?.id || '';
  const defaultEntry = agyModels.find((m) => m.id === defaultAgy);
  const defaultAgyLabel = defaultEntry ? `${defaultEntry.name}` : (defaultAgy || 'the CLI default model');

  let syncDirtyUI = () => {};
  const agyPicker = antigravityModelSelect({
    value: s.antigravity_model || '',
    defaultLabel: defaultAgy,
    includeDefaultOption: true,
    onChange: () => syncDirtyUI(),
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
    api_fallbacks: h('input', { type: 'hidden', value: s.api_fallbacks || '' }),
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
      onclick: () => { inputs.batch_units.value = String(n); renderPresets(); syncDirtyUI(); },
    }, String(n))));
  };
  inputs.batch_units.addEventListener('input', renderPresets);
  renderPresets();

  const reviewRange = h('input', { type: 'range', min: 0, max: 100, value: s.review_share ?? 20, style: { flex: 1 } });
  reviewRange.addEventListener('input', () => { inputs.review_share.value = reviewRange.value; syncDirtyUI(); });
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
        syncDirtyUI();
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
  const budgetWarnEl = h('div');
  let lastEstimate = null;
  const renderBudgetWarning = () => {
    const costCap = Number(inputs.budget_cost_project.value) || 0;
    const unlisted = (lastEstimate?.models || []).filter((m) => !m.known);
    if (costCap > 0 && unlisted.length > 0) {
      const names = unlisted.map((m) => m.model).join(', ');
      fill(budgetWarnEl, h('div', { class: 'issue warning', style: { marginTop: '6px' } },
        h('b', {}, 'Unlisted model cannot use a USD budget: '),
        `${names} ${unlisted.length === 1 ? 'is' : 'are'} not in prices.json. `,
        'The runner will pause unpriced API models while Project API USD budget is active. Pick a priced model or switch to a token cap instead.'));
    } else {
      fill(budgetWarnEl);
    }
  };
  const renderEstimate = (est) => {
    lastEstimate = est;
    const costCapActive = (Number(inputs.budget_cost_project.value) || 0) > 0;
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
            h('td', { class: 'num' }, m.known
              ? h('b', {}, usd(m.cost_usd))
              : h('span', { class: `pill${costCapActive ? ' warning' : ''}` }, costCapActive ? 'blocked by USD cap' : 'unknown'))))))
      : h('div', { class: 'muted', style: { marginTop: '6px' } },
          'Add an API fallback model above to preview USD cost estimates.');
    fill(estimateEl,
      tiles,
      modelTable,
      h('div', { class: 'muted', style: { marginTop: '6px' } },
        `Price table updated ${est.prices_updated || '—'}. Estimates assume API fallback translates all remaining strings.`));
    renderBudgetWarning();
  };
  let estTimer = null;
  const refreshEstimate = () => {
    clearTimeout(estTimer);
    const q = encodeURIComponent(inputs.api_fallbacks.value || '');
    api(`/p/${slug}/estimate?api_fallbacks=${q}`).then(renderEstimate).catch(() => fill(estimateEl, 'Could not estimate cost.'));
  };
  inputs.api_fallbacks.addEventListener('input', () => {
    clearTimeout(estTimer);
    estTimer = setTimeout(refreshEstimate, 300);
  });
  inputs.budget_cost_project.addEventListener('input', () => {
    if (lastEstimate) renderEstimate(lastEstimate);
    else renderBudgetWarning();
  });
  refreshEstimate();

  // Structured API fallback picker (synced with /api/providers and prices.json via /api/meta)
  const API_PROVIDER_DEFAULTS = [
    { id: 'gemini', name: 'Gemini API' },
    { id: 'anthropic', name: 'Anthropic API' },
    { id: 'openai', name: 'OpenAI-compatible API' },
  ];
  const API_PROVIDER_LABELS = Object.fromEntries(API_PROVIDER_DEFAULTS.map((p) => [p.id, p.name]));
  const CUSTOM_MODEL_VALUE = '__custom__';

  const makePickerIcon = (pathD) => {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', pathD);
    path.setAttribute('stroke-linecap', 'round');
    path.setAttribute('stroke-linejoin', 'round');
    svg.append(path);
    return svg;
  };

  const parseApiFallbacks = (rawStr) => String(rawStr || '')
    .split(',')
    .map((x) => x.trim())
    .filter(Boolean)
    .map((token) => {
      const m = token.match(/^api:(gemini|anthropic|openai):(.+)$/i);
      if (m && m[2].trim()) {
        const provider = m[1].toLowerCase();
        const model = m[2].trim();
        return { kind: 'api', provider, model, raw: `api:${provider}:${model}` };
      }
      return { kind: 'raw', provider: '', model: token, raw: token };
    });

  let apiEntries = parseApiFallbacks(inputs.api_fallbacks.value);
  let providerInfoById = new Map();
  let providersLoaded = false;
  let apiModelsByProvider = { ...(state.meta?.models?.api || {}) };

  const providerStatusLabel = (p) => {
    if (!p) return null;
    if (p.last_test?.status === 'ok') return 'Connected';
    if (p.last_test?.status === 'auth_error') return 'Auth error';
    if (p.last_test?.status === 'unreachable') return 'Unreachable';
    if (p.source === 'env') return 'Env var';
    if (p.configured) return 'Configured';
    return 'Not configured';
  };

  const listHost = h('div', { class: 'api-fallback-list', 'data-purpose': 'api-fallback-list' });
  const providerSel = select(
    API_PROVIDER_DEFAULTS.map((p) => [p.id, p.name]),
    API_PROVIDER_DEFAULTS[0].id,
    { 'aria-label': 'API provider', 'data-purpose': 'api-fallback-provider' },
  );
  const modelSel = h('select', { 'aria-label': 'API model', 'data-purpose': 'api-fallback-model' });
  const customModelInput = h('input', {
    type: 'text',
    class: 'api-fallback-custom',
    placeholder: 'Enter custom model ID',
    'aria-label': 'Custom API model ID',
    'data-purpose': 'api-fallback-custom-model',
    autocomplete: 'off',
    spellcheck: 'false',
    style: { display: 'none' },
    hidden: true,
  });
  const providerWarnHost = h('div', { 'data-purpose': 'api-fallback-provider-warning' });

  const commitApiFallbacks = () => {
    inputs.api_fallbacks.value = apiEntries.map((e) => e.raw).join(', ');
    renderFallbackList();
    syncDirtyUI();
    refreshEstimate();
  };

  const renderProviderOptions = () => {
    const current = providerSel.value || API_PROVIDER_DEFAULTS[0].id;
    const opts = API_PROVIDER_DEFAULTS.map((def) => {
      const info = providerInfoById.get(def.id);
      const name = info?.name || def.name;
      const st = providerStatusLabel(info);
      const label = st ? `${name} (${st})` : name;
      return h('option', { value: def.id, selected: def.id === current }, label);
    });
    fill(providerSel, opts);
    providerSel.value = current;
  };

  const syncCustomModelVisibility = () => {
    const isCustom = modelSel.value === CUSTOM_MODEL_VALUE;
    customModelInput.hidden = !isCustom;
    customModelInput.style.display = isCustom ? '' : 'none';
  };

  const renderModelOptions = () => {
    const prov = providerSel.value || API_PROVIDER_DEFAULTS[0].id;
    const prev = modelSel.value;
    const models = apiModelsByProvider[prov] || [];
    const opts = [
      ...models.map((m) => h('option', { value: m }, m)),
      h('option', { value: CUSTOM_MODEL_VALUE }, 'Custom model…'),
    ];
    fill(modelSel, opts);
    if (prev && (models.includes(prev) || prev === CUSTOM_MODEL_VALUE)) {
      modelSel.value = prev;
    } else {
      modelSel.value = models[0] || CUSTOM_MODEL_VALUE;
    }
    syncCustomModelVisibility();
  };

  const renderSelectedProviderWarning = () => {
    const prov = providerSel.value || API_PROVIDER_DEFAULTS[0].id;
    const info = providerInfoById.get(prov);
    if (providersLoaded && info && !info.configured) {
      fill(providerWarnHost, h('div', { class: 'issue warning api-provider-warn-banner' },
        `${info.name || API_PROVIDER_LABELS[prov] || prov} key is not configured. Configure it in `,
        h('a', { href: '#/providers' }, 'Providers & Keys'),
        ' before running.'));
    } else {
      fill(providerWarnHost);
    }
  };

  const renderFallbackList = () => {
    if (!apiEntries.length) {
      fill(listHost, h('div', { class: 'api-fallback-empty small muted' },
        'No API fallbacks configured. Select a provider and model below to add one.'));
      return;
    }
    fill(listHost, apiEntries.map((entry, idx) => {
      const info = entry.kind === 'api' ? providerInfoById.get(entry.provider) : null;
      const badgeLabel = entry.kind === 'api'
        ? (info?.name || API_PROVIDER_LABELS[entry.provider] || entry.provider)
        : 'Custom';
      const showKeyWarn = entry.kind === 'api' && providersLoaded && info && !info.configured;

      const upBtn = h('button', {
        type: 'button',
        class: 'api-fallback-icon-btn',
        'aria-label': `Move ${entry.model} up`,
        title: 'Move up',
        disabled: idx === 0,
        onclick: () => {
          if (idx === 0) return;
          const next = [...apiEntries];
          [next[idx - 1], next[idx]] = [next[idx], next[idx - 1]];
          apiEntries = next;
          commitApiFallbacks();
        },
      }, makePickerIcon('M5 15l7-7 7 7'));

      const downBtn = h('button', {
        type: 'button',
        class: 'api-fallback-icon-btn',
        'aria-label': `Move ${entry.model} down`,
        title: 'Move down',
        disabled: idx === apiEntries.length - 1,
        onclick: () => {
          if (idx >= apiEntries.length - 1) return;
          const next = [...apiEntries];
          [next[idx], next[idx + 1]] = [next[idx + 1], next[idx]];
          apiEntries = next;
          commitApiFallbacks();
        },
      }, makePickerIcon('M19 9l-7 7-7-7'));

      const removeBtn = h('button', {
        type: 'button',
        class: 'api-fallback-icon-btn remove',
        'aria-label': `Remove ${entry.model}`,
        title: 'Remove',
        onclick: () => {
          apiEntries = apiEntries.filter((_, i) => i !== idx);
          commitApiFallbacks();
        },
      }, makePickerIcon('M6 18L18 6M6 6l12 12'));

      return h('div', { class: 'api-fallback-row', 'data-fallback': entry.raw },
        h('div', { class: 'api-fallback-info' },
          h('span', { class: 'api-fallback-idx' }, `${idx + 1}.`),
          h('span', { class: 'pill api-provider-badge' }, badgeLabel),
          h('span', { class: 'api-fallback-model mono' }, entry.model),
          showKeyWarn
            ? h('span', { class: 'pill warning api-key-warn' },
                'Key not configured ',
                h('a', { href: '#/providers' }, 'Set key'))
            : null),
        h('div', { class: 'api-fallback-actions' }, upBtn, downBtn, removeBtn));
    }));
  };

  const addSelectedFallback = () => {
    const prov = providerSel.value || API_PROVIDER_DEFAULTS[0].id;
    const isCustom = modelSel.value === CUSTOM_MODEL_VALUE;
    const model = (isCustom ? customModelInput.value : modelSel.value).trim();
    if (!model) {
      if (isCustom) customModelInput.focus();
      toast('Enter a model ID before adding a custom fallback.', 'warn');
      return;
    }
    if (model.includes(',')) {
      customModelInput.focus();
      toast('Model IDs cannot contain commas.', 'warn');
      return;
    }
    const raw = `api:${prov}:${model}`;
    if (apiEntries.some((e) => e.raw.toLowerCase() === raw.toLowerCase())) {
      toast(`${model} is already in the API fallback list.`, 'warn');
      return;
    }
    apiEntries = [...apiEntries, { kind: 'api', provider: prov, model, raw }];
    if (isCustom) customModelInput.value = '';
    commitApiFallbacks();
  };

  const addFallbackBtn = h('button', {
    type: 'button',
    'data-purpose': 'api-fallback-add',
    onclick: addSelectedFallback,
  }, 'Add fallback');

  providerSel.addEventListener('change', () => {
    renderModelOptions();
    renderSelectedProviderWarning();
  });
  modelSel.addEventListener('change', () => {
    syncCustomModelVisibility();
    if (modelSel.value === CUSTOM_MODEL_VALUE) customModelInput.focus();
  });
  customModelInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      addSelectedFallback();
    }
  });

  renderProviderOptions();
  renderModelOptions();
  renderFallbackList();
  renderSelectedProviderWarning();

  const onProvidersLoaded = (data) => {
    providersLoaded = true;
    providerInfoById = new Map((data?.api || []).map((p) => [p.id, p]));
    const updatedModels = { ...apiModelsByProvider };
    for (const p of data?.api || []) {
      if (Array.isArray(p.models) && p.models.length) {
        updatedModels[p.id] = p.models;
      }
    }
    apiModelsByProvider = updatedModels;
    renderProviderOptions();
    renderModelOptions();
    renderFallbackList();
    renderSelectedProviderWarning();
  };

  const apiFallbackPickerEl = h('div', { class: 'api-fallback-picker stack', 'data-purpose': 'api-fallback-picker' },
    h('div', { class: 'stack', style: { gap: '2px' } },
      h('span', { class: 'api-fallback-label' }, 'API fallback models'),
      h('span', { class: 'small muted' }, 'Used in order only when CLI agents cannot run (quota exhausted or safety refusal).')),
    inputs.api_fallbacks,
    listHost,
    h('div', { class: 'api-fallback-bar', 'data-purpose': 'add-fallback-bar' },
      providerSel,
      modelSel,
      customModelInput,
      addFallbackBtn),
    providerWarnHost);

  const budgetKeys = new Set(['budget_tokens_day', 'budget_tokens_project', 'budget_cost_project']);
  const tabKeys = {
    batches: [
      'batch_units', 'batch_chars', 'review_units', 'glossary_units',
      'tm_examples', 'tm_example_chars', 'include_reference', 'stage_notes', 'review_share',
    ],
    models: [
      'claude_model', 'antigravity_fallbacks', 'gemini_model', 'api_fallbacks',
      'cli_only', 'budget_tokens_day', 'budget_tokens_project', 'budget_cost_project',
      'antigravity_model',
    ],
    storage: ['keep_work_days', 'keep_history', 'keep_builds'],
  };

  const readFieldValue = (k) => {
    if (k === 'antigravity_model') return agyPicker.value() || '';
    const el = inputs[k];
    if (!el) return '';
    if (el.type === 'checkbox') return Boolean(el.checked);
    if (budgetKeys.has(k) && el.value === '') return '0';
    return String(el.value ?? '');
  };

  const snapshotForm = () => {
    const snap = {};
    for (const k of Object.keys(inputs)) snap[k] = readFieldValue(k);
    snap.antigravity_model = readFieldValue('antigravity_model');
    return snap;
  };

  let baseline = snapshotForm();
  const isTabDirty = (tabId) => (tabKeys[tabId] || []).some((k) => readFieldValue(k) !== baseline[k]);
  const isAnyDirty = () => Object.keys(tabKeys).some((tid) => isTabDirty(tid));

  const unsavedLabel = h('span', {
    class: 'pill unsaved-badge hidden',
    'data-purpose': 'settings-unsaved',
  }, 'Unsaved changes');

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
      baseline = snapshotForm();
      syncDirtyUI();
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
          baseline.antigravity_model = readFieldValue('antigravity_model');
          syncDirtyUI();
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
  const providersSummary = createProvidersSummaryCard(onProvidersLoaded);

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
      providersSummary,
      h('div', { class: 'provider-section' },
        h('h3', { style: { margin: 0 } }, 'API models & fallback options'),
        apiFallbackPickerEl,
        h('label', { class: 'check' }, inputs.cli_only, 'CLI only: never call an API model, even if one is listed'),
        h('h3', {}, 'API spend budgets'),
        h('div', { class: 'grid g3' },
          field('Daily API token cap (0 = no limit)', inputs.budget_tokens_day, 'Pauses API models until local midnight once reached. Free CLI models keep running.'),
          field('Project API token cap (0 = no limit)', inputs.budget_tokens_project, 'Pauses API models until you raise this limit.'),
          field('Project API USD budget (0 = no limit)', inputs.budget_cost_project, 'Estimated from the bundled price table; pauses API models once reached.')),
        budgetWarnEl,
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
          onclick: () => openDeleteProjectModal(state.info, () => { clearDirtyGuard(); location.hash = '#/'; }),
        }, 'Delete project'))),
  };

  const tabDefs = [
    ['batches', 'Translation & Batches'],
    ['models', 'Models & Agents'],
    ['storage', 'Storage'],
    ['danger', 'Danger Zone'],
  ];
  for (const [tid, el] of Object.entries(panels)) {
    el.id = `settings-panel-${tid}`;
    el.setAttribute('role', 'tabpanel');
    el.setAttribute('aria-labelledby', `settings-tab-${tid}`);
  }
  let activeTab = panels[params.tab] ? params.tab : 'batches';
  const tabsBar = h('div', { class: 'tabs', role: 'tablist', 'aria-label': 'Settings sections' });
  const tabBtns = new Map();
  const tabDots = new Map();
  tabDefs.forEach(([tid, label], idx) => {
    const dot = h('span', {
      class: 'tab-dirty-dot',
      title: 'Unsaved changes',
      'aria-label': 'Unsaved changes',
      style: { display: 'none' },
    });
    const btn = h('button', {
      id: `settings-tab-${tid}`,
      type: 'button',
      role: 'tab',
      'data-tab': tid,
      'aria-controls': `settings-panel-${tid}`,
      onclick: () => showTab(tid),
      onkeydown: (e) => {
        let nextIdx = null;
        if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabDefs.length;
        else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabDefs.length) % tabDefs.length;
        else if (e.key === 'Home') nextIdx = 0;
        else if (e.key === 'End') nextIdx = tabDefs.length - 1;
        if (nextIdx !== null) {
          e.preventDefault();
          showTab(tabDefs[nextIdx][0], true);
        }
      },
    }, label, dot);
    tabBtns.set(tid, btn);
    tabDots.set(tid, dot);
    tabsBar.append(btn);
  });
  const showTab = (id, focusTab = false) => {
    activeTab = id;
    for (const [tid, btn] of tabBtns.entries()) {
      const isSelected = tid === activeTab;
      btn.classList.toggle('active', isSelected);
      btn.setAttribute('aria-selected', String(isSelected));
      btn.setAttribute('tabindex', isSelected ? '0' : '-1');
    }
    for (const [tid, el] of Object.entries(panels)) {
      const visible = tid === activeTab;
      el.style.display = visible ? '' : 'none';
      el.hidden = !visible;
    }
    if (focusTab) tabsBar.querySelector(`#settings-tab-${activeTab}`)?.focus();
  };
  syncDirtyUI = () => {
    const dirty = isAnyDirty();
    unsavedLabel.classList.toggle('hidden', !dirty);
    for (const [tid, dot] of tabDots.entries()) {
      const tabDirty = isTabDirty(tid);
      dot.style.display = tabDirty ? '' : 'none';
      tabBtns.get(tid)?.classList.toggle('has-unsaved', tabDirty);
    }
  };
  for (const el of Object.values(inputs)) {
    el.addEventListener('input', syncDirtyUI);
    el.addEventListener('change', syncDirtyUI);
  }
  showTab(activeTab);
  syncDirtyUI();

  registerDirtyGuard({
    isDirty: () => isAnyDirty(),
    title: 'Discard unsaved changes?',
    message: 'You have unsaved settings changes. Leaving this page will discard them.',
    confirmLabel: 'Discard changes',
    cancelLabel: 'Stay on page',
  });

  main.append(
    head('Settings', state.info.name, unsavedLabel, h('button', { class: 'primary', onclick: save }, 'Save')),
    bannerHost,
    tabsBar,
    panels.batches,
    panels.models,
    panels.storage,
    panels.danger,
  );
}
