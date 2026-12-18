import {
  antigravityModelSelect, api, bar, copyText, every, fail, field, fill, fmt, h, head, main, modal, pill, select, state, toast,
} from './core.js';
import { ensureDoctor, renderMissingEngineCallout } from './doctor.js';

function defaultCliOs(platform) {
  const p = String(platform || '').toLowerCase();
  if (p.startsWith('win')) return 'windows';
  if (p.startsWith('darwin') || p.includes('mac')) return 'macos';
  return 'linux';
}

function formatElapsed(since) {
  if (!since) return '—';
  const t = Date.parse(since);
  if (Number.isNaN(t)) return '—';
  const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  const hrs = Math.floor(sec / 3600);
  const mins = Math.floor((sec % 3600) / 60);
  const rem = sec % 60;
  if (hrs > 0) return `${hrs}h ${String(mins).padStart(2, '0')}m ${String(rem).padStart(2, '0')}s`;
  if (mins > 0) return `${mins}m ${String(rem).padStart(2, '0')}s`;
  return `${rem}s`;
}

export async function agentsPage(params = {}) {
  const i = state.info;
  const s = i.settings;
  const slug = state.slug;

  let [info] = await Promise.all([
    api(`/p/${slug}/runner`),
    ensureDoctor().catch(() => null),
  ]);
  const cfg = info.config;

  const engines = [
    ['antigravity', 'Antigravity'],
    ['claude', 'Claude Code'],
    ['gemini', 'Gemini CLI (needs an API key)'],
  ];
  const engine = select(engines.map(([k, l]) => [k, `${l}${state.meta?.tools?.[k] ? '' : ' — not found'}`]), cfg.engine);
  const engineCalloutHost = h('div');

  const updateEngineOptions = () => {
    const tools = state.meta?.tools || {};
    [...engine.options].forEach((opt) => {
      const def = engines.find(([k]) => k === opt.value);
      if (def) opt.textContent = `${def[1]}${tools[def[0]] ? '' : ' — not found'}`;
    });
  };

  // Model & review model controls (dropdown + custom for Antigravity, input for other engines)
  const agyModelPicker = antigravityModelSelect({
    value: cfg.model || '',
    defaultLabel: info.default_models?.antigravity || s.antigravity_model || state.meta?.models?.default_antigravity || '',
  });
  const textModelInput = h('input', {
    value: cfg.model || '',
    placeholder: info.default_models?.[cfg.engine] || 'CLI default',
  });
  const modelHost = h('div');

  const agyReviewPicker = antigravityModelSelect({
    value: cfg.review_model || '',
    defaultLabel: 'same as the main model',
  });
  const textReviewInput = h('input', {
    value: cfg.review_model || '',
    placeholder: 'same as the main model',
  });
  const reviewHost = h('div');

  // Fallbacks input + clickable model chips
  const fallbacks = h('input', {
    value: (cfg.fallback_models || []).join(', '),
    placeholder: s[`${cfg.engine}_fallbacks`] ? `default: ${s[`${cfg.engine}_fallbacks`]}` : 'optional, comma-separated model IDs',
  });
  const fallbackChipsHost = h('div', { class: 'chip-picker' });

  const parseFallbacks = () => fallbacks.value.split(',').map((x) => x.trim()).filter(Boolean);
  const renderFallbackChips = () => {
    if (engine.value !== 'antigravity') {
      fill(fallbackChipsHost);
      return;
    }
    const models = state.meta?.models?.antigravity || [];
    const current = new Set(parseFallbacks());
    const known = new Set(models.map((m) => m.id));
    const chips = [
      ...models.map((m) => ({ id: m.id, label: m.name })),
      ...[...current].filter((id) => !known.has(id)).map((id) => ({ id, label: id })),
    ];
    fill(fallbackChipsHost, chips.map((c) => h('button', {
      type: 'button',
      class: `chip-btn${current.has(c.id) ? ' active' : ''}`,
      title: c.id,
      onclick: () => {
        const list = parseFallbacks();
        const next = current.has(c.id) ? list.filter((x) => x !== c.id) : [...list, c.id];
        fallbacks.value = next.join(', ');
        renderFallbackChips();
      },
    }, current.has(c.id) ? `✓ ${c.label}` : `+ ${c.label}`)));
  };
  fallbacks.addEventListener('input', renderFallbackChips);

  let syncEngineGuard = () => {};
  const syncEngineControls = () => {
    const isAgy = engine.value === 'antigravity';
    fill(modelHost, isAgy ? agyModelPicker.el : textModelInput);
    fill(reviewHost, isAgy ? agyReviewPicker.el : textReviewInput);
    textModelInput.placeholder = info.default_models?.[engine.value] || 'CLI default';
    fallbacks.placeholder = s[`${engine.value}_fallbacks`] ? `default: ${s[`${engine.value}_fallbacks`]}` : 'optional, comma-separated model IDs';
    renderFallbackChips();
    syncEngineGuard();
  };
  engine.addEventListener('change', syncEngineControls);
  syncEngineControls();

  // Lanes stepper + range slider (1-6)
  let lanesVal = Math.min(6, Math.max(1, Number(cfg.lanes) || 1));
  const lanesDisplay = h('span', { class: 'val' }, String(lanesVal));
  const lanesRange = h('input', { type: 'range', min: 1, max: 6, value: lanesVal, style: { width: '90px' } });
  const setLanes = (v) => {
    lanesVal = Math.min(6, Math.max(1, Number(v) || 1));
    lanesRange.value = lanesVal;
    lanesDisplay.textContent = String(lanesVal);
  };
  lanesRange.addEventListener('input', () => setLanes(lanesRange.value));
  const lanesCtrl = h('div', { class: 'row', style: { gap: '8px' } },
    h('div', { class: 'stepper-ctrl' },
      h('button', { type: 'button', onclick: () => setLanes(lanesVal - 1) }, '−'),
      lanesDisplay,
      h('button', { type: 'button', onclick: () => setLanes(lanesVal + 1) }, '+')),
    lanesRange);

  // Batch size quick presets (150, 250, 350, 500, or custom)
  const sizeInput = h('input', {
    type: 'number',
    min: 20,
    value: cfg.batch_units || '',
    placeholder: String(s.batch_units || 250),
    style: { width: '92px' },
  });
  const presets = [150, 250, 350, 500];
  const presetHost = h('div', { class: 'preset-group' });
  const renderPresets = () => {
    const cur = Number(sizeInput.value) || 0;
    fill(presetHost,
      presets.map((n) => h('button', {
        type: 'button',
        class: `preset-btn${cur === n ? ' active' : ''}`,
        onclick: () => { sizeInput.value = String(n); renderPresets(); },
      }, String(n))),
      h('button', {
        type: 'button',
        class: `preset-btn${cur === 0 ? ' active' : ''}`,
        title: `Use project setting (${s.batch_units || 250})`,
        onclick: () => { sizeInput.value = ''; renderPresets(); },
      }, 'Default'),
      sizeInput);
  };
  sizeInput.addEventListener('input', renderPresets);
  renderPresets();

  const maxBatches = h('input', { type: 'number', min: 0, value: cfg.max_batches || 0, style: { width: '96px' } });
  const unitKind = select([['', 'All kinds'], ...i.kinds.map((k) => [k, i.kind_labels[k]])], cfg.unit_kind || '');

  // Phase pill toggles
  const activePhases = new Set(cfg.phases || ['translate']);
  const phaseDefs = [
    ['glossary', 'Glossary', 'An agent proposes translations for glossary candidates first'],
    ['translate', 'Translate', 'Untranslated strings, one kind of text per batch'],
    ['review', 'Review', 'A second pass over agent translations, the riskiest first, up to “Share to review” in Settings'],
  ];
  const phasesHost = h('div', { class: 'phase-pills' });
  const renderPhasePills = () => {
    fill(phasesHost, phaseDefs.map(([id, label, hint]) => {
      const on = activePhases.has(id);
      return h('button', {
        type: 'button',
        class: `phase-pill${on ? ' active' : ''}`,
        title: hint,
        onclick: () => {
          if (on) activePhases.delete(id);
          else activePhases.add(id);
          renderPhasePills();
        },
      }, on ? `✓ ${label}` : label);
    }));
  };
  renderPhasePills();

  const statusEl = h('span', { class: 'row', style: { gap: '8px' } });
  const pausesEl = h('div', { class: 'small muted' });
  const summaryEl = h('div', { class: 'agents-summary' });
  const budgetEl = h('div', { class: 'monitor-slot' });
  const quotaEl = h('div', { class: 'monitor-slot' });
  const lanesEl = h('div', { class: 'monitor-slot' });
  const statsEl = h('div', { class: 'grid g4' });
  const usageEl = h('div');
  const logPlaceholder = h('div', { class: 'log-empty' }, 'Waiting for runner output...');
  const logEl = h('div', { class: 'log' }, logPlaceholder);
  let seq = 0;

  const config = () => {
    const isAgy = engine.value === 'antigravity';
    return {
      engine: engine.value,
      model: isAgy ? agyModelPicker.value() : textModelInput.value.trim(),
      fallback_models: fallbacks.value,
      review_model: isAgy ? agyReviewPicker.value() : textReviewInput.value.trim(),
      lanes: lanesVal,
      unit_kind: unitKind.value,
      batch_units: Number(sizeInput.value) || 0,
      max_batches: Number(maxBatches.value) || 0,
      phases: phaseDefs.map(([id]) => id).filter((id) => activePhases.has(id)),
    };
  };

  const startBtn = h('button', {
    class: 'primary',
    onclick: async () => {
      if (!state.meta?.tools?.[engine.value]) {
        syncEngineGuard();
        return;
      }
      try {
        await api(`/p/${slug}/runner/start`, { method: 'POST', body: config() });
        toast(info.running ? 'Changes apply from the next batch.' : 'Continuous translation started.', 'ok');
        refresh();
      } catch (e) { fail(e); }
    },
  }, 'Start');

  syncEngineGuard = () => {
    const installed = Boolean(state.meta?.tools?.[engine.value]);
    startBtn.disabled = !installed;
    renderMissingEngineCallout(engineCalloutHost, engine.value, {
      onRechecked: () => {
        updateEngineOptions();
        syncEngineGuard();
      },
    });
  };
  syncEngineGuard();
  state.onDoctorRefresh = () => {
    updateEngineOptions();
    syncEngineGuard();
  };

  const stopBtn = h('button', {
    class: 'danger',
    title: 'Take no new batches; stop when the running ones are saved',
    onclick: async () => {
      try { await api(`/p/${slug}/runner/stop`, { method: 'POST' }); refresh(); } catch (e) { fail(e); }
    },
  }, 'Stop');

  const stopNowBtn = h('button', {
    class: 'danger small',
    title: 'Also cut off requests that are running (their finished lines are kept)',
    onclick: async () => {
      if (!confirm('Stop now? Requests that are still running are cut off and their tokens are lost.')) return;
      try { await api(`/p/${slug}/runner/stop-now`, { method: 'POST' }); refresh(); } catch (e) { fail(e); }
    },
  }, 'Stop now');

  const nowBtn = h('button', {
    onclick: async () => {
      try { await api(`/p/${slug}/runner/resume-now`, { method: 'POST' }); refresh(); } catch (e) { fail(e); }
    },
  }, 'Try again now');

  const tile = (label, value, sub) => h('div', { class: 'card tile' },
    h('div', { class: 'label' }, label),
    h('div', { class: 'value' }, value),
    h('div', { class: 'sub' }, sub));
  const tok = (n) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(Math.round(n || 0)));
  const usd = (n) => {
    if (n === null || n === undefined) return 'unknown';
    const v = Number(n);
    if (!Number.isFinite(v)) return 'unknown';
    if (v > 0 && v < 0.01) return `$${v.toFixed(4)}`;
    return `$${v.toFixed(2)}`;
  };

  function renderQuota() {
    if (!info.quota || !info.quota.length) {
      quotaEl.replaceChildren();
      return;
    }
    const when = (iso) => {
      const d = new Date(iso);
      const today = new Date().toDateString() === d.toDateString();
      return d.toLocaleString([], today ? { hour: '2-digit', minute: '2-digit' } : { weekday: 'short', hour: '2-digit', minute: '2-digit' });
    };
    const label = { '5h': '5-hour', weekly: 'weekly' };
    const groupOf = (m) => info.quota.find((g) => ['gemini', 'claude', 'gpt'].some((f) => (m || '').toLowerCase().startsWith(f) && g.name.toLowerCase().includes(f)));
    const empty = (g) => g && g.buckets.some((b) => (b.remaining ?? 1) <= 0.001);
    const models = (info.models || []).filter(Boolean);
    const mainEmpty = empty(groupOf(models[0]));
    const otherOk = info.quota.filter((g) => !empty(g) && !models.some((m) => groupOf(m) === g));
    const otherModel = (state.meta?.models?.antigravity || []).find((m) => otherOk.includes(groupOf(m.id)));
    const fallbackHint = otherModel ? ` (e.g. ${otherModel.id})` : '';
    fill(quotaEl,
      h('div', { class: 'small muted', style: { marginBottom: '6px' } }, `Antigravity quota (checked ${info.quota_fetched ? info.quota_fetched.slice(11, 16) : ''}) — models in a group share it:`),
      h('div', { class: 'grid g2' }, info.quota.map((g) => h('div', { class: 'card', style: { padding: '10px 12px' } },
        h('div', { class: 'small', style: { fontWeight: 650, marginBottom: '6px' } }, g.name),
        g.buckets.map((b) => {
          const pctRem = Math.round(100 * (b.remaining ?? 0));
          const tone = pctRem <= 10 ? 'err' : pctRem <= 40 ? 'warn' : 'ok';
          return h('div', { class: 'row', style: { gap: '8px', flexWrap: 'nowrap', marginTop: '4px' } },
            h('span', { class: 'small', style: { width: '64px' } }, label[b.window] || b.window),
            h('div', { style: { flex: 1 } }, bar(pctRem, false, tone)),
            h('span', { class: 'small', style: { width: '140px', textAlign: 'right', color: pctRem <= 0 ? 'var(--err)' : '' } },
              `${pctRem}% · ${b.reset ? when(b.reset) : '?'}`));
        })))),
      mainEmpty && otherOk.length
        ? h('div', { class: 'issue warning', style: { marginTop: '8px' } },
            `${groupOf(models[0])?.name || 'This group'} is used up, but ${otherOk.map((g) => g.name).join(', ')} still has quota. `
            + `Add one of its models as a fallback${fallbackHint} to keep translating meanwhile — it costs more quota per string.`)
        : null);
  }

  function renderLanes() {
    if (!info.lanes || !info.lanes.length || (!info.running && info.lanes.every((l) => l.state === 'stopped'))) {
      fill(lanesEl);
      return;
    }
    const isWorkingState = (st) => st === 'working' || String(st || '').startsWith('round') || String(st || '').startsWith('writing') || st === 'starting';
    fill(lanesEl, h('div', { class: 'lane-grid' }, info.lanes.map((l) => {
      const working = isWorkingState(l.state);
      return h('div', { class: `lane-card${working ? ' working' : ''}` },
        h('div', { class: 'row between' },
          h('div', { class: 'row', style: { gap: '6px' } },
            working ? h('span', { class: 'pulse-dot', style: { color: 'var(--ok)' } }) : null,
            h('b', {}, `Lane ${l.lane}`),
            l.phase ? h('span', { class: 'pill checked' }, l.phase) : null),
          h('span', { class: 'lane-timer', 'data-since': l.since || '' }, formatElapsed(l.since))),
        h('div', { class: 'row between', style: { gap: '6px' } },
          pill(l.state || 'idle'),
          l.items ? h('span', { class: 'small muted' }, `${fmt(l.items)} items`) : null),
        h('div', { class: 'small muted', style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' } },
          l.model || '—'),
        h('div', { class: 'small' },
          'Task: ',
          l.task
            ? h('a', { href: '#', onclick: (e) => { e.preventDefault(); openTask(l.task); } }, l.task)
            : h('span', { class: 'muted' }, '—')));
    })));
  }

  function updateLaneTimers() {
    lanesEl.querySelectorAll('.lane-timer[data-since]').forEach((el) => {
      const s0 = el.getAttribute('data-since');
      if (s0) el.textContent = formatElapsed(s0);
    });
  }

  const engineNames = Object.fromEntries(engines);
  const phaseNames = Object.fromEntries(phaseDefs.map(([id, label]) => [id, label]));

  let activeTab = 'monitor';
  let setTab = () => {};

  function renderSummary() {
    const c = info.config || cfg;
    const engId = c.engine || 'antigravity';
    const engLabel = engineNames[engId] || engId;
    const effModel = c.model || info.default_models?.[engId] || s[`${engId}_model`] || 'default';
    const laneCount = Math.max(1, Number(c.lanes) || 1);
    const phasesList = (c.phases && c.phases.length ? c.phases : ['translate']).map((p) => phaseNames[p] || p).join(', ');
    fill(summaryEl,
      h('span', {}, 'Engine: ', h('strong', {}, engLabel)),
      h('span', {}, '·'),
      h('span', {}, 'Model: ', h('strong', {}, effModel)),
      h('span', {}, '·'),
      h('strong', {}, `${laneCount} ${laneCount === 1 ? 'lane' : 'lanes'}`),
      h('span', {}, '·'),
      h('span', {}, 'Phase: ', h('strong', {}, phasesList)),
      h('a', {
        href: `#/p/${slug}/agents?tab=config`,
        style: { marginLeft: '6px', fontWeight: 500 },
        onclick: (e) => {
          e.preventDefault();
          setTab('config');
        },
      }, 'Edit settings'));
  }

  let refreshing = false;
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      info = await api(`/p/${slug}/runner?since=${seq}&quota=1`);
      const st = info.running ? info.status : (info.status === 'running' ? 'stopped' : info.status);
      const pauses = Object.entries(info.pauses || {});
      fill(statusEl,
        info.running ? h('span', { class: 'pulse-dot', style: { color: 'var(--ok)' } }) : null,
        pill(st),
        h('span', { class: 'small muted' }, info.message || (info.running ? `Working with ${(info.models || []).filter(Boolean).join(', ') || 'the default model'}.` : 'Not running.')));
      fill(pausesEl, pauses.length ? `Paused models: ${pauses.map(([m, until]) => `${m} until ${until.slice(11, 16)}`).join(' · ')}` : null);
      pausesEl.style.display = pauses.length ? '' : 'none';
      renderSummary();
      renderQuota();
      startBtn.textContent = info.running ? 'Apply changes' : 'Start';
      stopBtn.disabled = !info.running || info.status === 'stopping';
      stopBtn.textContent = info.status === 'stopping' ? 'Stopping…' : 'Stop';
      stopNowBtn.style.display = info.running ? '' : 'none';
      nowBtn.style.display = pauses.length ? '' : 'none';
      renderLanes();

      const u = info.usage;
      const ses = info.session;
      const b = u.budget || info.budget || null;
      const apiSpend = u.api || b?.spend || { today_tokens: 0, today_cost: 0, project_tokens: 0, project_cost: 0 };
      const lim = b?.limits || { tokens_day: 0, tokens_project: 0, cost_project: 0 };
      const hasBudget = (lim.tokens_day > 0) || (lim.tokens_project > 0) || (lim.cost_project > 0);

      if (b?.blocked) {
        const suffix = b.scope === 'day'
          ? 'API models are paused until local midnight; CLI models continue when available.'
          : 'API models are paused until you raise the cap in Settings.';
        fill(budgetEl, h('div', { class: 'issue warning' },
          h('b', {}, `${b.reason}. `),
          `${suffix} `,
          h('a', { href: `#/p/${slug}/settings` }, 'Adjust budgets')));
      } else {
        fill(budgetEl);
      }

      fill(statsEl,
        tile('This session', `${fmt(ses.saved)} saved`, `${ses.batches} batches · ${ses.calls} model calls · ${ses.quota_hits} quota stops`),
        tile('Tokens per string', u.per_line_in ? `${tok(u.per_line_in)} in` : '—', u.per_line_out ? `${tok(u.per_line_out)} out (last 7 days)` : 'no data yet'),
        tile('Speed', u.lines_per_hour ? `${fmt(Math.round(u.lines_per_hour))}/h` : '—', 'strings per hour per lane'),
        tile('Left', fmt(info.unique_left), info.eta_hours ? `≈ ${info.eta_hours} h of model time at this speed` : 'unique texts to translate'));

      const capParts = [];
      if (lim.tokens_day > 0) capParts.push(`Daily cap: ${tok(apiSpend.today_tokens)} / ${tok(lim.tokens_day)} tok`);
      if (lim.tokens_project > 0) capParts.push(`Project cap: ${tok(apiSpend.project_tokens)} / ${tok(lim.tokens_project)} tok`);
      if (lim.cost_project > 0) capParts.push(`Project cost cap: ${usd(apiSpend.project_cost)} / ${usd(lim.cost_project)}`);

      const spendBanner = (apiSpend.project_tokens > 0 || apiSpend.project_cost > 0 || hasBudget)
        ? h('div', { class: 'card', style: { padding: '9px 12px', marginBottom: '10px', background: 'var(--panel-2)' } },
            h('div', { class: 'row between', style: { gap: '8px' } },
              h('div', { class: 'small' },
                h('b', {}, 'API spend: '),
                `Today ${usd(apiSpend.today_cost)} (${tok(apiSpend.today_tokens)} tok) · `,
                `Project ${usd(apiSpend.project_cost)} (${tok(apiSpend.project_tokens)} tok)`),
              hasBudget
                ? h('span', { class: `pill ${b?.blocked ? 'error' : 'approved'}` }, b?.blocked ? 'Budget reached' : 'Within budget')
                : null),
            capParts.length
              ? h('div', { class: 'small muted', style: { marginTop: '4px' } },
                  capParts.join(' · '),
                  u.prices_updated ? ` · prices ${u.prices_updated}` : '')
              : null)
        : null;

      fill(usageEl,
        spendBanner,
        u.today.length
          ? h('div', { style: { overflowX: 'auto' } },
              h('table', { class: 'small' },
                h('thead', {}, h('tr', {}, h('th', {}, 'Today'), h('th', { class: 'num' }, 'Calls'), h('th', { class: 'num' }, 'In'),
                  h('th', { class: 'num' }, 'Out'), h('th', { class: 'num' }, 'Cost'), h('th', { class: 'num' }, 'Saved'), h('th', { class: 'num' }, 'Quota'))),
                h('tbody', {}, u.today.map((r) => h('tr', {},
                  h('td', { style: { wordBreak: 'break-word' } }, r.engine === 'api' ? r.model : `${r.engine} · ${r.model}`),
                  h('td', { class: 'num' }, fmt(r.calls)),
                  h('td', { class: 'num', title: r.cached_in > 0 ? `${fmt(r.tokens_in)} uncached + ${fmt(r.cached_in)} cached` : '' },
                    r.cached_in > 0 ? `${tok(r.tokens_in)} (+${tok(r.cached_in)})` : tok(r.tokens_in)),
                  h('td', { class: 'num' }, tok(r.tokens_out)),
                  h('td', { class: 'num' }, r.engine === 'api' ? (r.cost_unknown ? 'unknown' : usd(r.cost_usd)) : '—'),
                  h('td', { class: 'num' }, fmt(r.saved)),
                  h('td', { class: 'num' }, fmt(r.quota_hits)))))))
          : h('div', { class: 'muted small' }, 'No model calls today.'),
        info.stuck ? h('div', { class: 'issue warning', style: { marginTop: '10px' } }, `${fmt(info.stuck)} strings failed 3 times and are left for you. `,
          h('a', { href: `#/p/${slug}/strings?status=stuck` }, 'Open them')) : null);

      const near = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 40;
      for (const e of info.log) {
        if (e.seq <= seq) continue;
        seq = e.seq;
        if (logPlaceholder.parentNode === logEl) logPlaceholder.remove();
        logEl.append(h('div', { class: e.level }, h('span', { class: 't' }, e.t), e.text));
      }
      while (logEl.childElementCount > 1500) logEl.firstChild.remove();
      if (info.log.length && near) logEl.scrollTop = logEl.scrollHeight;
    } finally {
      refreshing = false;
    }
  }

  // ---- tasks (manual batches, chat agents)
  const tasksBody = h('tbody');
  const manualKind = select([['translate', 'Translate'], ['review', 'Review translations'], ['glossary', 'Glossary candidates']], 'translate');

  async function refreshTasks() {
    const list = await api(`/p/${slug}/tasks`);
    tasksBody.replaceChildren(...(list.length ? list.slice(0, 60).map((x) => {
      const p = x.progress;
      const prog = x.status === 'open'
        ? (p?.done !== null && p?.done !== undefined ? `${p.done}/${p.total}` : `${p?.changed ?? 0} changed`)
        : (x.report ? `${x.report.saved} saved` : '');
      return h('tr', {},
        h('td', {}, h('a', { href: '#', onclick: (e) => { e.preventDefault(); openTask(x.id); } }, x.id)),
        h('td', {}, x.kind),
        h('td', { class: 'small' }, (x.agent || '—').replace('runner:', '')),
        h('td', {}, pill(x.status)),
        h('td', {}, prog),
        h('td', { class: 'small muted' }, x.created_at.replace('T', ' ').slice(0, 16)),
        h('td', {}, x.status === 'open' ? h('div', { class: 'row', style: { flexWrap: 'nowrap' } },
          h('button', { class: 'small', onclick: () => taskAction(x.id, 'check') }, 'Check'),
          h('button', { class: 'small', onclick: () => taskAction(x.id, 'submit') }, 'Submit'),
          h('button', { class: 'small danger', onclick: () => confirm('Release this task? Its strings go back to the queue (edits in the work file are not saved).') && taskAction(x.id, 'release') }, 'Release')) : null));
    }) : [h('tr', {}, h('td', { colspan: 7, class: 'muted' }, 'No tasks yet.'))]));
  }

  async function taskAction(id, action, body = {}) {
    try {
      const r = await api(`/p/${slug}/tasks/${id}/${action}`, { method: 'POST', body });
      if (action === 'release') toast(`Released ${id}.`, 'ok');
      else if (r.ok) toast(`Submitted ${id}: ${r.saved} saved, ${r.released} returned.`, 'ok');
      else showReport(id, r);
      refreshTasks();
    } catch (e) { fail(e); }
  }

  function showReport(id, r) {
    const lines = [];
    r.problems.forEach((p) => lines.push(h('div', { class: 'issue error' }, p)));
    if (r.remaining.length) lines.push(h('div', { class: 'issue warning' }, `Not done yet: ${r.remaining.slice(0, 80).join(', ')}${r.remaining.length > 80 ? ' …' : ''}`));
    Object.entries(r.errors).forEach(([n, l]) => l.forEach((x) => lines.push(h('div', { class: 'issue error' }, `${n}: ${x.msg}`))));
    Object.entries(r.warnings).slice(0, 100).forEach(([n, l]) => l.forEach((x) => lines.push(h('div', { class: 'issue warning' }, `${n}: ${x.msg}`))));
    modal(`Check ${id}: ${r.done}/${r.total} OK`,
      h('div', { class: 'issues' }, lines.length ? lines : h('div', { class: 'issue ok' }, 'Everything looks good.')),
      r.status === 'open' ? [
        h('button', { onclick: () => taskAction(id, 'submit', { partial: true }) }, 'Save valid lines, return the rest'),
        h('button', { class: 'primary', onclick: () => taskAction(id, 'submit') }, 'Submit'),
      ] : []);
  }

  async function openTask(id) {
    const d = await api(`/p/${slug}/tasks/${id}`);
    const names = Object.keys(d.files);
    const body = h('div');
    const tabs = h('div', { class: 'tabs' });
    const editable = ['translation.txt', 'glossary.txt', 'new_terms.json'];
    function show(name) {
      [...tabs.children].forEach((b) => b.classList.toggle('active', b.textContent === name));
      if (d.status === 'open' && editable.includes(name)) {
        const ta = h('textarea', { class: 'file', value: d.files[name] });
        body.replaceChildren(ta, h('div', { class: 'row', style: { marginTop: '8px' } },
          h('button', {
            class: 'primary',
            onclick: async () => {
              try {
                await api(`/p/${slug}/tasks/${id}/file`, { method: 'PUT', body: { name, text: ta.value } });
                d.files[name] = ta.value;
                toast('Saved.', 'ok');
              } catch (e) { fail(e); }
            },
          }, 'Save file'),
          h('button', { onclick: () => taskAction(id, 'check') }, 'Check')));
      } else {
        body.replaceChildren(h('pre', { class: 'file' }, d.files[name]));
      }
    }
    names.forEach((n) => tabs.append(h('button', { onclick: () => show(n) }, n)));
    modal(`Task ${id}`, h('div', {}, h('p', { class: 'small muted' }, d.path), tabs, body));
    show(['translation.txt', 'glossary.txt'].find((n) => names.includes(n)) || names[0]);
  }

  async function manualTask() {
    try {
      const x = await api(`/p/${slug}/tasks`, { method: 'POST', body: { kind: manualKind.value } });
      toast(`Claimed ${x.id} (${x.unit_count} items).`, 'ok');
      refreshTasks();
      openTask(x.id);
    } catch (e) { fail(e); }
  }

  // ---- Log expand / collapse
  let logExpanded = false;
  const expandLogBtn = h('button', {
    type: 'button',
    class: 'small',
    onclick: () => {
      logExpanded = !logExpanded;
      logCard.classList.toggle('expanded', logExpanded);
      expandLogBtn.textContent = logExpanded ? 'Collapse' : 'Expand';
    },
  }, 'Expand');
  const logCard = h('div', { class: 'card log-card' },
    h('div', { class: 'row between', style: { marginBottom: '10px' } },
      h('h2', { style: { margin: 0 } }, 'Log'),
      expandLogBtn),
    logEl);

  // ---- OS-aware CLI snippets
  let cliOs = defaultCliOs(state.meta?.platform);
  const cliSwitchHost = h('div', { class: 'cli-switcher', role: 'group', 'aria-label': 'Operating system' });
  const cliListHost = h('div', { class: 'cli-list' });
  const cliCommands = (osId) => {
    const py = osId === 'windows' ? '.venv\\Scripts\\python.exe -m localie' : '.venv/bin/python -m localie';
    return [
      [`${py} run`, 'Continuous, quota-aware translation'],
      [`${py} run --work translate,review --lanes 2`, 'Run translate and review with 2 parallel lanes'],
      [`${py} next`, 'Claim one batch by hand'],
      [`${py} check`, 'Validate the open batch'],
      [`${py} submit`, 'Save valid lines from the open batch'],
      [`${py} status`, 'Show project translation progress'],
    ];
  };
  const copyAllBtn = h('button', {
    type: 'button',
    class: 'small',
    onclick: () => {
      const full = cliCommands(cliOs).map(([cmd, desc]) => `${cmd}  # ${desc}`).join('\n');
      copyText(full, copyAllBtn);
    },
  }, 'Copy all');
  function renderCli() {
    const osDefs = [['windows', 'Windows'], ['macos', 'macOS'], ['linux', 'Linux']];
    fill(cliSwitchHost, osDefs.map(([id, label]) => h('button', {
      type: 'button',
      class: cliOs === id ? 'active' : '',
      'aria-pressed': String(cliOs === id),
      onclick: () => { cliOs = id; renderCli(); },
    }, label)));
    fill(cliListHost, cliCommands(cliOs).map(([cmd, desc]) => {
      const btn = h('button', {
        type: 'button',
        class: 'small',
        onclick: () => copyText(cmd, btn),
      }, 'Copy');
      return h('div', { class: 'cli-row' },
        h('div', { class: 'cli-cmd' },
          h('code', {}, cmd),
          h('span', { class: 'small' }, desc)),
        btn);
    }));
  }
  renderCli();

  // ---- Tab panels
  const monitorPanel = h('section', { class: 'stack', style: { gap: '14px' }, 'data-tab-panel': 'monitor' },
    budgetEl,
    quotaEl,
    lanesEl,
    statsEl,
    h('div', { class: 'grid g2' },
      h('div', { class: 'card' },
        h('h2', {}, 'Usage'),
        usageEl,
        h('p', { class: 'small muted', style: { marginTop: '10px' } }, 'One request per batch: instructions, context, glossary and lines go in a single prompt and the model answers with the translations. Only missing or broken lines are asked again. Batches are written to disk after every answer, so nothing is lost when a quota is hit, Localie closes, or you press Stop.')),
      logCard));

  const configPanel = h('section', { 'data-tab-panel': 'config' },
    h('div', { class: 'card' },
      h('h2', {}, 'Runner configuration'),
      h('div', { class: 'grid g2' },
        field('Engine', engine),
        field('Model', modelHost, 'Empty = default from Settings.')),
      engineCalloutHost,
      h('div', { style: { marginTop: '10px' } },
        field('Fallback models', h('div', { class: 'stack', style: { gap: '4px' } }, fallbacks, fallbackChipsHost),
          'Used in order while the main model is out of quota. Click chips to toggle.')),
      h('div', { class: 'grid g3', style: { marginTop: '10px' } },
        field('Review model', reviewHost, 'A stronger model here improves the review pass.'),
        field('Kind of text', unitKind),
        field('Stop after batches (0 = until done)', maxBatches)),
      h('div', { class: 'grid g2', style: { marginTop: '10px' } },
        field('Lanes (parallel batches)', lanesCtrl),
        field('Batch size (strings)', presetHost)),
      h('div', { style: { marginTop: '12px' } },
        field('Work phases (in order)', phasesHost))));

  const manualPanel = h('section', { 'data-tab-panel': 'manual' },
    h('div', { class: 'grid g2' },
      h('div', { class: 'card' },
        h('div', { class: 'row between', style: { marginBottom: '10px' } },
          h('h2', { style: { margin: 0 } }, 'Tasks'),
          h('div', { class: 'row' },
            manualKind,
            h('button', { onclick: manualTask, title: 'Claim a batch without the runner — do it yourself or with a chat agent' }, 'Claim manually'),
            h('button', { class: 'small', onclick: refreshTasks }, 'Refresh'))),
        h('table', {},
          h('thead', {}, h('tr', {}, h('th', {}, 'Task'), h('th', {}, 'Type'), h('th', {}, 'Agent'), h('th', {}, 'Status'), h('th', {}, 'Progress'), h('th', {}, 'Created'), h('th', {}, ''))),
          tasksBody)),
      h('div', { class: 'card' },
        h('div', { class: 'row between', style: { marginBottom: '8px' } },
          h('h2', { style: { margin: 0 } }, 'Chat agents & CLI'),
          h('div', { class: 'row' }, cliSwitchHost, copyAllBtn)),
        h('p', { class: 'small muted' }, 'Open the Localie folder in Antigravity or Claude Code and type ', h('code', {}, '/localie-translate'), '. Without the GUI, the same continuous runner is available from a terminal:'),
        cliListHost)));

  const TAB_DEFS = [
    ['monitor', 'Run & Monitor', monitorPanel],
    ['config', 'Configuration', configPanel],
    ['manual', 'Manual & CLI', manualPanel],
  ];
  const validTabs = new Set(TAB_DEFS.map(([id]) => id));
  const tabBar = h('nav', { class: 'workspace-tabs', role: 'tablist', 'aria-label': 'Agents workspace tabs' });
  const tabButtons = new Map();

  for (const [id, label] of TAB_DEFS) {
    const btn = h('button', {
      type: 'button',
      role: 'tab',
      'data-tab': id,
      onclick: () => setTab(id, { pushUrl: true }),
    }, label);
    tabButtons.set(id, btn);
    tabBar.append(btn);
  }

  setTab = (rawId, { pushUrl = true } = {}) => {
    const id = validTabs.has(rawId) ? rawId : 'monitor';
    activeTab = id;
    for (const [tid, , panel] of TAB_DEFS) {
      const on = tid === id;
      panel.style.display = on ? '' : 'none';
      const btn = tabButtons.get(tid);
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', String(on));
    }
    if (pushUrl) {
      const nextHash = `#/p/${slug}/agents?tab=${id}`;
      if (location.hash !== nextHash) {
        history.pushState(null, '', nextHash);
        state.currentHash = nextHash;
      }
    }
  };

  setTab(params.tab || 'monitor', { pushUrl: false });
  state.onParamsChange = (nextParams) => setTab(nextParams.tab || 'monitor', { pushUrl: false });

  const headerCard = h('div', { class: 'card agents-header-card' },
    h('div', { class: 'agents-header-row' },
      h('div', { class: 'stack', style: { gap: '6px' } },
        h('div', { class: 'row', style: { gap: '10px' } },
          h('h2', { style: { margin: 0 } }, 'Continuous translation'),
          statusEl),
        summaryEl,
        pausesEl),
      h('div', { class: 'row' }, nowBtn, stopNowBtn, stopBtn, startBtn)));

  main.append(
    head('Agents & tasks', 'Continuous translation runs until everything is done or you stop it, waits out quota limits, and picks up where it left off — even after a restart.'),
    headerCard,
    tabBar,
    monitorPanel,
    configPanel,
    manualPanel);

  await Promise.all([refresh(), refreshTasks()]);

  state.onStateChange = () => {
    refresh().catch(() => {});
  };
  every(1000, updateLaneTimers);
  every(2500, () => {
    if (!state.sseConnected) refresh().catch(() => {});
  });
  every(8000, () => refreshTasks().catch(() => {}));
}
