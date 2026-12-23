// Global provider credentials, custom base URLs, and CLI agent auth readiness.
import { api, fail, fill, h, head, main, registerDirtyGuard, toast } from './core.js';

export function apiStatusInfo(p, { testing = false } = {}) {
  if (testing) return { cls: 'muted', text: 'Testing connection…' };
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
}

export function cliStatusInfo(c, { testing = false } = {}) {
  if (!c.installed) return { cls: 'muted', text: 'Not installed' };
  if (testing) return { cls: 'muted', text: 'Checking…' };
  if (c.status === 'ok') return { cls: 'ok', text: 'Ready' };
  if (c.status === 'auth_error') return { cls: 'warn', text: c.message || 'Not logged in' };
  if (c.status === 'unreachable') return { cls: 'err', text: c.message || 'Unreachable' };
  return { cls: 'muted', text: 'Installed — click Test' };
}

export async function providersPage() {
  const root = h('div', { class: 'providers-page' });

  const testAllBtn = h('button', {
    type: 'button',
    class: 'small',
    disabled: true,
  }, 'Test all');

  const apiListHost = h('div', { class: 'provider-list' },
    h('div', { class: 'provider-row-loading small muted' }, 'Loading…'));

  const providersCard = h('section', { class: 'card provider-card', 'data-testid': 'provider-credentials-card' },
    h('div', { class: 'provider-card-head' },
      h('h2', {}, 'Provider Credentials & Connection'),
      testAllBtn),
    apiListHost);

  const cliListHost = h('div', { class: 'cli-list-body' },
    h('div', { class: 'provider-row-loading small muted' }, 'Loading…'));

  const cliCard = h('section', { class: 'card provider-card', 'data-testid': 'cli-agents-card' },
    h('div', { class: 'provider-card-head' },
      h('h2', {}, 'CLI Agents & Auth Readiness')),
    cliListHost);

  root.append(
    head(
      'Providers & Keys',
      h('span', {},
        'Configure global API keys, custom base URLs, and CLI agent readiness stored in ',
        h('code', {}, 'localie.json'),
        '.'),
    ),
    providersCard,
    cliCard,
  );
  main.append(root);

  let providerData = { api: [], cli: [] };
  const drafts = new Map(); // providerId -> { apiKey?: string, baseUrl?: string }
  const testingKeys = new Set();
  const showCustomUrl = new Set();
  const apiRowRefs = new Map();
  const cliRowRefs = new Map();
  let testingAll = false;
  let savingIds = new Set();
  let clearingIds = new Set();

  const getApiProvider = (id) => providerData.api.find((p) => p.id === id);
  const getCliProvider = (id) => providerData.cli.find((c) => c.id === id);

  const hasUnsavedDraft = (p) => {
    const d = drafts.get(p.id);
    if (!d) return false;
    const isEnvKey = p.source === 'env' && Boolean(p.env_var);
    const isEnvUrl = p.base_url_source === 'env' && Boolean(p.base_url_env_var);
    const keyDirty = !isEnvKey && Boolean((d.apiKey || '').trim());
    const urlDirty = !isEnvUrl && d.baseUrl !== undefined && d.baseUrl.trim() !== (p.base_url || '');
    return keyDirty || urlDirty;
  };

  registerDirtyGuard({
    isDirty: () => providerData.api.some(hasUnsavedDraft),
    isSaving: () => savingIds.size > 0,
    title: 'Discard unsaved changes?',
    message: 'You have unsaved provider credentials. Leaving this page will discard them.',
    confirmLabel: 'Discard changes',
    cancelLabel: 'Stay on page',
  });

  const setDraft = (id, patch) => {
    const prev = drafts.get(id) || {};
    const next = { ...prev, ...patch };
    const p = getApiProvider(id);
    if (p) {
      const isEnvKey = p.source === 'env' && Boolean(p.env_var);
      const isEnvUrl = p.base_url_source === 'env' && Boolean(p.base_url_env_var);
      const keyDirty = !isEnvKey && Boolean((next.apiKey || '').trim());
      const urlDirty = !isEnvUrl && next.baseUrl !== undefined && next.baseUrl.trim() !== (p.base_url || '');
      if (!keyDirty && !urlDirty) {
        drafts.delete(id);
        return;
      }
    }
    drafts.set(id, next);
  };

  const syncTestAllButton = () => {
    testAllBtn.disabled = testingAll || providerData.api.length === 0;
    testAllBtn.textContent = testingAll ? 'Testing…' : 'Test all';
  };

  const createUrlInput = (p) => {
    const isEnvUrl = p.base_url_source === 'env' && Boolean(p.base_url_env_var);
    const draft = drafts.get(p.id);
    const initialVal = isEnvUrl
      ? `Controlled by ${p.base_url_env_var}`
      : (draft?.baseUrl !== undefined ? draft.baseUrl : (p.base_url || ''));
    const input = h('input', {
      type: 'url',
      class: 'url-input',
      disabled: isEnvUrl,
      value: initialVal,
      placeholder: p.default_base_url || 'Custom Base URL (optional)',
      title: 'Base URL (optional)',
      'aria-label': `${p.name} base URL (optional)`,
      oninput: () => {
        setDraft(p.id, { baseUrl: input.value });
        syncApiRow(p.id);
      },
    });
    return input;
  };

  const syncApiRow = (id) => {
    const p = getApiProvider(id);
    const refs = apiRowRefs.get(id);
    if (!p || !refs) return;

    const isEnvKey = p.source === 'env' && Boolean(p.env_var);
    const isEnvUrl = p.base_url_source === 'env' && Boolean(p.base_url_env_var);
    const showUrlInline = p.id === 'openai' || Boolean(p.base_url) || showCustomUrl.has(p.id);
    const busy = testingAll || testingKeys.has(`api:${p.id}`);
    const dirty = hasUnsavedDraft(p);
    const st = apiStatusInfo(p, { testing: testingKeys.has(`api:${p.id}`) });

    refs.statusEl.className = `provider-status ${st.cls}`;
    refs.statusEl.textContent = st.text;

    if (dirty) {
      if (!refs.unsavedEl.isConnected) refs.metaEl.append(refs.unsavedEl);
    } else if (refs.unsavedEl.isConnected) {
      refs.unsavedEl.remove();
    }

    // Update keyInput metadata without replacing node or clobbering user input
    if (isEnvKey) {
      refs.keyInput.type = 'text';
      refs.keyInput.disabled = true;
      refs.keyInput.value = `Controlled by ${p.env_var}`;
      refs.keyInput.placeholder = '';
    } else {
      refs.keyInput.type = 'password';
      refs.keyInput.disabled = false;
      refs.keyInput.autocomplete = 'off';
      refs.keyInput.placeholder = p.masked_key || 'Enter API key';
    }

    // URL input visibility (in-place insert/remove only when visibility toggles)
    if (showUrlInline) {
      if (!refs.urlInput) {
        refs.urlInput = createUrlInput(p);
      }
      if (!refs.urlInput.isConnected) {
        refs.keyInput.after(refs.urlInput);
      }
      refs.urlInput.disabled = isEnvUrl;
      refs.urlInput.placeholder = p.default_base_url || 'Custom Base URL (optional)';
      if (isEnvUrl) {
        refs.urlInput.value = `Controlled by ${p.base_url_env_var}`;
      } else if (drafts.get(p.id)?.baseUrl === undefined && document.activeElement !== refs.urlInput) {
        refs.urlInput.value = p.base_url || '';
      }
    } else if (refs.urlInput && refs.urlInput.isConnected) {
      refs.urlInput.remove();
    }

    // + URL toggle button: allowed whenever !showUrlInline && !isEnvUrl
    const wantUrlToggle = !showUrlInline && !isEnvUrl;
    if (wantUrlToggle) {
      if (!refs.urlToggleBtn.isConnected) {
        const anchor = refs.saveBtn.isConnected ? refs.saveBtn : refs.testBtn;
        refs.controlsEl.insertBefore(refs.urlToggleBtn, anchor);
      }
      refs.urlToggleBtn.disabled = busy;
    } else if (refs.urlToggleBtn.isConnected) {
      refs.urlToggleBtn.remove();
    }

    // Save button: shown whenever !isEnvKey || (showUrlInline && !isEnvUrl)
    const wantSave = !isEnvKey || (showUrlInline && !isEnvUrl);
    if (wantSave) {
      if (!refs.saveBtn.isConnected) {
        refs.controlsEl.insertBefore(refs.saveBtn, refs.testBtn);
      }
      refs.saveBtn.disabled = busy || savingIds.has(p.id);
      refs.saveBtn.className = dirty ? 'primary small' : 'small';
    } else if (refs.saveBtn.isConnected) {
      refs.saveBtn.remove();
    }

    // Test button
    refs.testBtn.disabled = busy;
    refs.testBtn.textContent = testingKeys.has(`api:${p.id}`) ? 'Testing…' : 'Test';

    // Clear button
    const wantClear = Boolean(p.has_stored_key || p.has_stored_url);
    if (wantClear) {
      if (!refs.clearBtn.isConnected) {
        refs.controlsEl.append(refs.clearBtn);
      }
      refs.clearBtn.disabled = busy || clearingIds.has(p.id);
    } else if (refs.clearBtn.isConnected) {
      refs.clearBtn.remove();
    }
  };

  const syncCliRow = (id) => {
    const c = getCliProvider(id);
    const refs = cliRowRefs.get(id);
    if (!c || !refs) return;

    const st = cliStatusInfo(c, { testing: testingKeys.has(`cli:${c.id}`) });
    const busy = testingAll || testingKeys.has(`cli:${c.id}`);

    refs.statusEl.className = `provider-status ${st.cls}`;
    refs.statusEl.textContent = st.text;

    if (c.installed && c.path) {
      refs.pathEl.textContent = c.path;
      if (!refs.pathEl.isConnected) refs.infoEl.append(refs.pathEl);
    } else if (refs.pathEl.isConnected) {
      refs.pathEl.remove();
    }

    if (c.installed) {
      if (!refs.testBtn.isConnected) refs.row.append(refs.testBtn);
      refs.testBtn.disabled = busy;
      refs.testBtn.textContent = testingKeys.has(`cli:${c.id}`) ? 'Testing…' : 'Test';
    } else if (refs.testBtn.isConnected) {
      refs.testBtn.remove();
    }
  };

  const syncAllRows = () => {
    syncTestAllButton();
    for (const p of providerData.api) syncApiRow(p.id);
    for (const c of providerData.cli) syncCliRow(c.id);
  };

  const runSingleTest = async (kind, id, { silent = false } = {}) => {
    const key = `${kind}:${id}`;
    testingKeys.add(key);
    if (kind === 'api') syncApiRow(id);
    else syncCliRow(id);
    try {
      const res = await api('/providers/test', { method: 'POST', body: { provider: id, kind } });
      if (!root.isConnected) return;
      if (kind === 'api') {
        providerData.api = providerData.api.map((p) => (p.id === id ? { ...p, last_test: res } : p));
      } else {
        providerData.cli = providerData.cli.map((c) => (c.id === id
          ? { ...c, status: res.status, message: res.message, ok: Boolean(res.ok), last_test: res }
          : c));
      }
      if (!silent) {
        if (res.ok) toast(`${res.name || id}: connected.`, 'ok');
        else toast(`${res.name || id}: ${res.message || res.status}`, res.status === 'not_configured' ? 'warn' : 'error');
      }
    } catch (e) {
      if (!silent && root.isConnected) fail(e);
    } finally {
      testingKeys.delete(key);
      if (root.isConnected) {
        if (kind === 'api') syncApiRow(id);
        else syncCliRow(id);
      }
    }
  };

  const runTestAll = async () => {
    testingAll = true;
    providerData.api.forEach((p) => testingKeys.add(`api:${p.id}`));
    providerData.cli.filter((c) => c.installed).forEach((c) => testingKeys.add(`cli:${c.id}`));
    syncAllRows();
    try {
      const res = await api('/providers/test', { method: 'POST', body: { provider: 'all' } });
      if (!root.isConnected) return;
      if (res.providers) providerData = res.providers;
      toast('Connection checks completed.', 'ok');
    } catch (e) {
      if (root.isConnected) fail(e);
    } finally {
      testingAll = false;
      testingKeys.clear();
      if (root.isConnected) syncAllRows();
    }
  };
  testAllBtn.addEventListener('click', runTestAll);

  const buildApiRow = (p) => {
    const isEnvKey = p.source === 'env' && Boolean(p.env_var);
    const statusEl = h('span', { class: 'provider-status muted' });
    const unsavedEl = h('span', { class: 'provider-status warn provider-unsaved', 'data-unsaved': 'true' }, 'Unsaved');
    const metaEl = h('div', { class: 'provider-meta' },
      h('span', { class: 'provider-name' }, p.name),
      statusEl);

    const keyInput = h('input', isEnvKey
      ? {
          type: 'text',
          disabled: true,
          value: `Controlled by ${p.env_var}`,
          'aria-label': `${p.name} key`,
        }
      : {
          type: 'password',
          autocomplete: 'off',
          placeholder: p.masked_key || 'Enter API key',
          'aria-label': `${p.name} key`,
        });

    keyInput.addEventListener('input', () => {
      setDraft(p.id, { apiKey: keyInput.value });
      syncApiRow(p.id);
    });

    const urlToggleBtn = h('button', {
      type: 'button',
      class: 'ghost small',
      title: 'Set a custom base URL for this provider',
      onclick: () => {
        showCustomUrl.add(p.id);
        syncApiRow(p.id);
        const refs = apiRowRefs.get(p.id);
        if (refs?.urlInput && !refs.urlInput.disabled) refs.urlInput.focus();
      },
    }, '+ URL');

    const saveBtn = h('button', {
      type: 'button',
      class: 'small',
      onclick: async () => {
        const current = getApiProvider(p.id);
        const refs = apiRowRefs.get(p.id);
        if (!current || !refs) return;
        const envKey = current.source === 'env' && Boolean(current.env_var);
        const envUrl = current.base_url_source === 'env' && Boolean(current.base_url_env_var);
        const payload = {};
        const rawKey = envKey ? '' : refs.keyInput.value.trim();
        if (rawKey) payload.api_key = rawKey;
        if (refs.urlInput && refs.urlInput.isConnected && !envUrl) {
          const rawUrl = refs.urlInput.value.trim();
          if (rawUrl !== (current.base_url || '')) payload.base_url = rawUrl;
          else if (!rawKey && rawUrl) payload.base_url = rawUrl;
        }
        if (!Object.keys(payload).length) {
          toast('Enter an API key or base URL to save.', 'warn');
          return;
        }
        savingIds.add(p.id);
        syncApiRow(p.id);
        try {
          const updated = await api(`/providers/${p.id}`, { method: 'PUT', body: payload });
          if (!root.isConnected) return;
          providerData.api = providerData.api.map((x) => (x.id === p.id ? { ...updated, last_test: null } : x));
          drafts.delete(p.id);
          if (!(updated.source === 'env' && Boolean(updated.env_var))) {
            refs.keyInput.value = '';
          }
          if (refs.urlInput && !(updated.base_url_source === 'env' && Boolean(updated.base_url_env_var))) {
            refs.urlInput.value = updated.base_url || '';
          }
          toast(`${current.name} credentials saved.`, 'ok');
        } catch (e) {
          if (root.isConnected) fail(e);
        } finally {
          savingIds.delete(p.id);
          if (root.isConnected) syncApiRow(p.id);
        }
      },
    }, 'Save');

    const testBtn = h('button', {
      type: 'button',
      class: 'small',
      onclick: () => runSingleTest('api', p.id),
    }, 'Test');

    const clearBtn = h('button', {
      type: 'button',
      class: 'danger ghost small',
      onclick: async () => {
        const current = getApiProvider(p.id);
        const refs = apiRowRefs.get(p.id);
        if (!current || !refs) return;
        clearingIds.add(p.id);
        syncApiRow(p.id);
        try {
          const updated = await api(`/providers/${p.id}`, { method: 'DELETE' });
          if (!root.isConnected) return;
          providerData.api = providerData.api.map((x) => (x.id === p.id ? { ...updated, last_test: null } : x));
          drafts.delete(p.id);
          showCustomUrl.delete(p.id);
          if (!(updated.source === 'env' && Boolean(updated.env_var))) {
            refs.keyInput.value = '';
          }
          if (refs.urlInput && !(updated.base_url_source === 'env' && Boolean(updated.base_url_env_var))) {
            refs.urlInput.value = updated.base_url || '';
          }
          toast(`${current.name} stored credentials cleared.`, 'ok');
        } catch (e) {
          if (root.isConnected) fail(e);
        } finally {
          clearingIds.delete(p.id);
          if (root.isConnected) syncApiRow(p.id);
        }
      },
    }, 'Clear');

    const controlsEl = h('div', { class: 'provider-controls' }, keyInput, testBtn);
    const row = h('div', { class: 'provider-row', 'data-provider': p.id }, metaEl, controlsEl);

    apiRowRefs.set(p.id, {
      row,
      metaEl,
      statusEl,
      unsavedEl,
      controlsEl,
      keyInput,
      urlInput: null,
      urlToggleBtn,
      saveBtn,
      testBtn,
      clearBtn,
    });
    syncApiRow(p.id);
    return row;
  };

  const buildCliRow = (c) => {
    const statusEl = h('span', { class: 'provider-status muted' });
    const pathEl = h('code', { class: 'cli-path' });
    const infoEl = h('div', { class: 'cli-info' },
      h('span', { class: 'cli-name' }, c.name),
      statusEl);
    const testBtn = h('button', {
      type: 'button',
      class: 'small',
      onclick: () => runSingleTest('cli', c.id),
    }, 'Test');
    const row = h('div', { class: 'cli-row', 'data-cli': c.id }, infoEl);

    cliRowRefs.set(c.id, { row, infoEl, statusEl, pathEl, testBtn });
    syncCliRow(c.id);
    return row;
  };

  try {
    providerData = await api('/providers');
    if (!root.isConnected) return;

    fill(apiListHost, providerData.api.map(buildApiRow));
    fill(cliListHost, providerData.cli.map(buildCliRow));
    syncTestAllButton();

    const toProbe = providerData.cli.filter((c) => c.installed && !c.last_test);
    for (const c of toProbe) {
      runSingleTest('cli', c.id, { silent: true });
    }
  } catch (e) {
    if (!root.isConnected) return;
    fill(apiListHost, h('div', { class: 'issue error', style: { margin: '12px 16px' } },
      `Could not load provider credentials: ${e.message}`));
    fill(cliListHost);
    testAllBtn.disabled = true;
  }
}

export function createProvidersSummaryCard() {
  const statusHost = h('div', { class: 'provider-summary-grid' },
    h('span', { class: 'small muted' }, 'Loading provider status…'));

  const card = h('div', { class: 'provider-section provider-summary-card', 'data-testid': 'providers-summary-card' },
    h('div', { class: 'provider-section-head' },
      h('div', { class: 'stack', style: { gap: '2px' } },
        h('h2', { style: { margin: 0 } }, 'Providers & Keys'),
        h('span', { class: 'small muted' },
          'API keys and custom base URLs are stored globally in ',
          h('code', {}, 'localie.json'),
          '. Project Settings Save only updates this project.')),
      h('a', { class: 'btn small', href: '#/providers' }, 'Manage providers')),
    statusHost);

  const compactApiStatus = (p) => {
    const full = apiStatusInfo(p);
    if (p.last_test?.status === 'ok') return { cls: 'ok', text: 'Connected', title: full.text };
    if (p.last_test?.status === 'auth_error') return { cls: 'err', text: 'Auth error', title: full.text };
    if (p.last_test?.status === 'unreachable') return { cls: 'err', text: 'Unreachable', title: full.text };
    if (p.source === 'env') return { cls: 'env', text: 'Env var', title: full.text };
    if (p.configured) return { cls: 'ok', text: 'Configured', title: full.text };
    return { cls: 'muted', text: 'Not configured', title: full.text };
  };

  const renderSummary = (data) => {
    if (!card.isConnected) return;
    const apiItems = (data.api || []).map((p) => {
      const st = compactApiStatus(p);
      return h('div', { class: 'provider-summary-item', 'data-summary-provider': p.id },
        h('span', { class: 'provider-summary-name' }, p.name),
        h('span', { class: `provider-status ${st.cls}`, title: st.title }, st.text));
    });
    const cliItems = (data.cli || []).map((c) => {
      const st = cliStatusInfo(c);
      return h('div', { class: 'provider-summary-item', 'data-summary-cli': c.id },
        h('span', { class: 'provider-summary-name' }, c.name),
        h('span', { class: `provider-status ${st.cls}`, title: st.text }, st.text));
    });
    fill(statusHost, ...apiItems, ...cliItems);
  };

  api('/providers')
    .then(renderSummary)
    .catch((e) => {
      if (card.isConnected) {
        fill(statusHost, h('div', { class: 'issue error' }, `Could not load provider status: ${e.message}`));
      }
    });

  return card;
}
