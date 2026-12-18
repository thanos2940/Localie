// Environment readiness checks, copyable install commands, Home checklist, setup guards, and Environment modal.
import { api, fail, fill, h, modal, state, toast } from './core.js';

const AGENT_ORDER = ['claude', 'gemini', 'antigravity'];
const AGENT_LABELS = {
  claude: 'Claude Code',
  gemini: 'Gemini CLI',
  antigravity: 'Antigravity',
};
const AGENT_FALLBACK_FIX = {
  claude: 'install Claude Code (npm i -g @anthropic-ai/claude-code)',
  gemini: 'install Gemini CLI (npm i -g @google/gemini-cli)',
  antigravity: 'install Antigravity CLI (agy)',
};
const EXTRACTOR_LABELS = {
  lslib: 'LSLib',
  aesdumpster: 'AESDumpster',
  retoc: 'retoc',
};

export function agentLabel(name) {
  return AGENT_LABELS[name] || name;
}

export function extractorLabel(name) {
  return EXTRACTOR_LABELS[name] || name;
}

/**
 * Extract a copyable shell command from a doctor_report() fix string when wrapped in
 * parentheses (e.g. "install Claude Code (npm i -g @anthropic-ai/claude-code)" -> "npm i -g ...").
 * Otherwise returns the exact fix string.
 */
export function extractInstallCommand(fix) {
  const raw = (fix || '').trim();
  if (!raw) return '';
  const m = raw.match(/\(((?:npm|pip)\s+[^)]+)\)/i);
  return m ? m[1].trim() : raw;
}

export async function copyCommand(cmd, btn = null) {
  if (!cmd) return;
  let copied = false;
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(cmd);
      copied = true;
    }
  } catch { /* fall through to textarea fallback */ }
  if (!copied) {
    try {
      const ta = document.createElement('textarea');
      ta.value = cmd;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.append(ta);
      ta.select();
      copied = document.execCommand('copy');
      ta.remove();
    } catch { /* ignore */ }
  }
  if (copied) {
    toast('Copied command to clipboard.', 'ok');
    if (btn) {
      const orig = btn.textContent;
      btn.textContent = 'Copied!';
      setTimeout(() => {
        if (btn.isConnected) btn.textContent = orig;
      }, 1500);
    }
  } else {
    toast('Could not access clipboard — copy the command manually.', 'warn');
  }
}

export async function ensureDoctor() {
  if (state.doctor) return state.doctor;
  state.doctor = await api('/doctor');
  return state.doctor;
}

export async function refreshEnvironment() {
  const [doc, meta] = await Promise.all([api('/doctor'), api('/meta')]);
  state.doctor = doc;
  state.meta = meta;
  if (state.onSidebarDoctorRefresh) state.onSidebarDoctorRefresh(doc);
  if (state.onDoctorRefresh) state.onDoctorRefresh(doc);
  return { doctor: doc, meta };
}

function checkIcon() {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 20 20');
  svg.setAttribute('fill', 'currentColor');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('class', 'check-icon');
  const path = document.createElementNS(ns, 'path');
  path.setAttribute('fill-rule', 'evenodd');
  path.setAttribute('clip-rule', 'evenodd');
  path.setAttribute('d', 'M10 18a8 8 0 100-16 8 8 0 000 16zm3.707-9.293a1 1 0 00-1.414-1.414L9 10.586 7.707 9.293a1 1 0 00-1.414 1.414l2 2a1 1 0 001.414 0l4-4z');
  svg.append(path);
  return svg;
}

function chevronRightIcon() {
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '2');
  svg.setAttribute('aria-hidden', 'true');
  svg.setAttribute('class', 'env-pill-chevron');
  const path = document.createElementNS(ns, 'path');
  path.setAttribute('stroke-linecap', 'round');
  path.setAttribute('stroke-linejoin', 'round');
  path.setAttribute('d', 'M9 5l7 7-7 7');
  svg.append(path);
  return svg;
}

export function renderCommandRow(label, fix) {
  const cmd = extractInstallCommand(fix);
  if (!cmd) return null;
  const copyBtn = h('button', {
    type: 'button',
    class: 'small copy-btn',
    'data-copy': cmd,
    onclick: (e) => {
      e.preventDefault();
      e.stopPropagation();
      copyCommand(cmd, copyBtn);
    },
  }, 'Copy');
  return h('div', { class: 'cmd-row' },
    h('div', { class: 'cmd-row-text' },
      label ? h('span', { class: 'cmd-row-label' }, `${label}:`) : null,
      h('code', { class: 'mono', title: cmd }, cmd)),
    copyBtn);
}

function orderedAgents(doc) {
  const list = doc?.agents || [];
  const byName = new Map(list.map((c) => [c.name, c]));
  const ordered = [];
  for (const name of AGENT_ORDER) {
    if (byName.has(name)) ordered.push(byName.get(name));
    else {
      ordered.push({
        name,
        ok: Boolean(state.meta?.tools?.[name]),
        detail: state.meta?.tools?.[name] || 'not installed',
        fix: state.meta?.tools?.[name] ? '' : AGENT_FALLBACK_FIX[name],
      });
    }
  }
  for (const item of list) {
    if (!AGENT_ORDER.includes(item.name)) ordered.push(item);
  }
  return ordered;
}

// ---- Sidebar Environment Status Pill ----------------------------------------------------------
export function renderEnvironmentPill(container) {
  if (!container) return;
  const doc = state.doctor;
  const meta = state.meta;
  const ready = doc ? Boolean(doc.required_ok) : Boolean(meta?.agents_ready);
  const label = ready ? 'Environment: Ready' : 'Environment: Setup needed';
  const pillBtn = h('button', {
    type: 'button',
    class: `env-pill ${ready ? 'ok' : 'warn'}`,
    'data-testid': 'env-status-pill',
    title: 'Inspect Python, AI agent CLIs, storage, and optional game extractors',
    onclick: () => openEnvironmentModal(),
  },
  h('span', { class: 'env-pill-left' },
    h('span', { class: `env-dot ${ready ? 'ok' : 'warn'}`, 'aria-hidden': 'true' }),
    h('span', { class: 'env-pill-label' }, label)),
  chevronRightIcon());

  fill(container,
    pillBtn,
    meta?.version ? h('div', { class: 'small muted env-version' }, `Localie ${meta.version}`) : null);
}

// ---- Environment Diagnostic Modal -------------------------------------------------------------
export function openEnvironmentModal() {
  const body = h('div', { class: 'stack', style: { gap: '14px' } },
    h('div', { class: 'small muted' }, 'Checking environment…'));

  const recheckBtn = h('button', {
    type: 'button',
    class: 'small',
    onclick: async () => {
      recheckBtn.disabled = true;
      const orig = recheckBtn.textContent;
      recheckBtn.textContent = 'Checking…';
      try {
        const { doctor } = await refreshEnvironment();
        draw(doctor);
        toast(doctor.required_ok ? 'Environment ready.' : 'Environment status updated.', doctor.required_ok ? 'ok' : '');
      } catch (e) {
        fail(e);
      } finally {
        recheckBtn.disabled = false;
        recheckBtn.textContent = orig;
      }
    },
  }, 'Re-check');

  const renderGroup = (title, subtitle, items, { required = false, labelFn = (n) => n } = {}) => {
    return h('div', { class: 'doctor-modal-group' },
      h('div', { class: 'row between', style: { marginBottom: '6px' } },
        h('span', { class: 'readiness-section-title', style: { margin: 0 } }, title),
        subtitle ? h('span', { class: 'small muted' }, subtitle) : null),
      h('div', { class: 'stack', style: { gap: '6px' } }, items.map((item) => {
        const statusEl = item.ok
          ? checkIcon()
          : h('span', { class: `status-dot ${required ? 'warn' : 'muted'}`, 'aria-hidden': 'true' });
        const rightText = item.ok ? (item.detail || 'Ready') : (item.detail || 'not installed');
        return h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' }, statusEl, h('span', {}, labelFn(item.name))),
            h('span', { class: 'small muted doctor-detail', title: rightText }, rightText)),
          !item.ok && item.fix ? h('div', { class: 'readiness-cmds' }, renderCommandRow('', item.fix)) : null);
      })));
  };

  const draw = (doc) => {
    if (!doc) return;
    const optTotal = (doc.extractors || []).length;
    const optInstalled = optTotal - (doc.missing_optional || 0);
    const summaryClass = doc.required_ok ? 'issue ok' : 'issue warning';
    const summaryText = doc.required_ok
      ? `All required prerequisites are ready. ${optInstalled} of ${optTotal} optional game extractors installed.`
      : `${doc.missing_required} required item${doc.missing_required === 1 ? ' needs' : 's need'} setup before automatic translation. ${optInstalled} of ${optTotal} optional extractors installed.`;

    fill(body,
      h('div', { class: summaryClass }, summaryText),
      renderGroup('Runtime', null, doc.runtime || [], { required: true }),
      renderGroup('Storage', null, doc.storage || [], {
        required: true,
        labelFn: (n) => (n === 'projects_dir' ? 'Projects folder' : n),
      }),
      renderGroup('AI agent CLIs', doc.agents_ready ? 'Ready' : 'Install at least one', orderedAgents(doc), {
        required: !doc.agents_ready,
        labelFn: agentLabel,
      }),
      renderGroup('Optional game extractors', `${optInstalled} of ${optTotal} installed`, doc.extractors || [], {
        required: false,
        labelFn: extractorLabel,
      }));
  };

  modal('Environment', body, [recheckBtn]);

  if (state.doctor) {
    draw(state.doctor);
  } else {
    ensureDoctor().then(draw).catch((e) => {
      fill(body, h('div', { class: 'issue error' }, e?.message || 'Failed to check environment.'));
    });
  }
}

// ---- Home Readiness Checklist Card ------------------------------------------------------------
export function createReadinessChecklist({ projectsCount = 0, providersHref = '#/providers' } = {}) {
  const card = h('details', { class: 'card readiness-card', 'data-testid': 'readiness-checklist' });
  const statusBadgeHost = h('span');
  const bodyHost = h('div', { class: 'readiness-body' });

  const recheckBtn = h('button', {
    type: 'button',
    class: 'small',
    onclick: async (e) => {
      e.preventDefault();
      e.stopPropagation();
      recheckBtn.disabled = true;
      const orig = recheckBtn.textContent;
      recheckBtn.textContent = 'Checking…';
      try {
        const { doctor } = await refreshEnvironment();
        update(doctor, { autoCollapse: true });
        toast(doctor.required_ok ? 'All required items are ready.' : 'Environment re-checked.', doctor.required_ok ? 'ok' : '');
      } catch (err) {
        fail(err);
      } finally {
        recheckBtn.disabled = false;
        recheckBtn.textContent = orig;
      }
    },
  }, 'Re-check');

  const summary = h('summary', { class: 'readiness-summary' },
    h('span', { class: 'readiness-title-wrap' },
      h('span', { class: 'readiness-title' }, 'Readiness checklist'),
      statusBadgeHost),
    recheckBtn);

  card.append(summary, bodyHost);

  const update = (doc, { initial = false, autoCollapse = false } = {}) => {
    if (!doc) {
      fill(bodyHost, h('div', { class: 'small muted' }, 'Checking environment…'));
      return;
    }

    if (initial) {
      card.open = !doc.required_ok || projectsCount === 0;
    } else if (autoCollapse && doc.required_ok) {
      card.open = false;
    }

    fill(statusBadgeHost, doc.required_ok
      ? h('span', { class: 'readiness-badge ok' }, 'Ready')
      : h('span', { class: 'readiness-badge warn' }, 'Action needed'));

    const py = (doc.runtime || []).find((c) => c.name === 'Python');
    const storage = (doc.storage || []).find((c) => c.name === 'projects_dir');
    const agents = orderedAgents(doc);
    const installedAgents = agents.filter((a) => a.ok);
    const extractors = doc.extractors || [];
    const extInstalled = extractors.filter((c) => c.ok).length;

    const pyMajorMinor = py?.detail ? py.detail.split('.').slice(0, 2).join('.') : '';
    const pyRow = py
      ? h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' },
              py.ok ? checkIcon() : h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
              h('span', {}, pyMajorMinor ? `Python ${pyMajorMinor}` : 'Python 3.11+')),
            py.ok
              ? h('span', { class: 'small muted', title: py.detail }, 'Ready')
              : h('span', { class: 'readiness-badge warn' }, 'Action needed')),
          !py.ok && py.fix ? h('div', { class: 'readiness-cmds' }, renderCommandRow('', py.fix)) : null)
      : null;

    const storageRow = storage
      ? h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' },
              storage.ok ? checkIcon() : h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
              h('span', {}, 'Projects folder')),
            storage.ok
              ? h('span', { class: 'small muted', title: storage.detail }, 'Writable')
              : h('span', { class: 'readiness-badge warn' }, 'Action needed')),
          !storage.ok && storage.fix ? h('div', { class: 'readiness-cmds' }, renderCommandRow('', storage.fix)) : null)
      : null;

    const agentsRow = h('div', { class: 'doctor-item' },
      h('div', { class: 'readiness-row' },
        h('div', { class: 'readiness-row-left' },
          doc.agents_ready ? checkIcon() : h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
          h('span', {}, 'AI agent CLI (install at least one)')),
        doc.agents_ready
          ? h('span', { class: 'small muted' }, installedAgents.map((a) => agentLabel(a.name)).join(', '))
          : h('span', { class: 'readiness-badge warn' }, 'Action needed')),
      !doc.agents_ready
        ? h('div', { class: 'readiness-cmds' },
            agents.map((a) => renderCommandRow(agentLabel(a.name), a.fix || AGENT_FALLBACK_FIX[a.name])))
        : null);

    const optionalSection = h('details', { class: 'optional-extractors' },
      h('summary', { class: 'optional-extractors-summary' },
        `Optional game extractors (${extInstalled} of ${extractors.length} installed)`),
      h('div', { class: 'stack', style: { gap: '8px', marginTop: '10px' } },
        extractors.map((ext) => h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' },
              ext.ok ? checkIcon() : h('span', { class: 'status-dot muted', 'aria-hidden': 'true' }),
              h('span', {}, extractorLabel(ext.name))),
            h('span', { class: 'small muted doctor-detail', title: ext.detail }, ext.ok ? 'Installed' : ext.detail)),
          !ext.ok && ext.fix ? h('div', { class: 'readiness-cmds' }, renderCommandRow('', ext.fix)) : null))));

    const providersRow = providersHref
      ? h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' },
              h('span', { class: 'status-dot muted', 'aria-hidden': 'true' }),
              h('span', {}, 'API provider keys (optional fallback)')),
            h('a', { class: 'btn small', href: providersHref, 'data-testid': 'configure-api-keys-link' }, 'Configure API keys')))
      : null;

    fill(bodyHost,
      h('div', { class: 'readiness-section' },
        h('div', { class: 'readiness-section-title' }, 'Required for translation'),
        h('div', { class: 'stack', style: { gap: '6px' } }, pyRow, storageRow, agentsRow, providersRow)),
      optionalSection);
  };

  return { el: card, update };
}

// ---- Inline Agent Setup Drawer (Home: Create & start translating) -----------------------------
export function createAgentSetupDrawer({ onReady } = {}) {
  const host = h('div', { class: 'setup-drawer', 'data-testid': 'agent-setup-drawer', style: { display: 'none' } });
  let isOpen = false;

  const draw = () => {
    if (!isOpen) {
      host.style.display = 'none';
      fill(host);
      return;
    }
    if (state.meta?.agents_ready) {
      isOpen = false;
      host.style.display = 'none';
      fill(host);
      return;
    }
    host.style.display = '';
    const agents = orderedAgents(state.doctor);
    const recheckBtn = h('button', {
      type: 'button',
      class: 'small primary',
      onclick: async () => {
        recheckBtn.disabled = true;
        const orig = recheckBtn.textContent;
        recheckBtn.textContent = 'Checking…';
        try {
          const { meta } = await refreshEnvironment();
          if (meta.agents_ready) {
            isOpen = false;
            draw();
            toast('AI agent CLI detected — you can now start translating.', 'ok');
            if (onReady) onReady();
          } else {
            draw();
            toast('No AI agent CLI detected yet. Install one above and try again.', 'warn');
          }
        } catch (e) {
          fail(e);
        } finally {
          recheckBtn.disabled = false;
          recheckBtn.textContent = orig;
        }
      },
    }, 'Re-check');

    const closeBtn = h('button', {
      type: 'button',
      class: 'small ghost',
      onclick: () => { isOpen = false; draw(); },
    }, 'Dismiss');

    fill(host,
      h('div', { class: 'row between' },
        h('div', { class: 'readiness-row-left' },
          h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
          h('strong', {}, 'Install an AI agent CLI to start translating')),
        h('div', { class: 'row', style: { gap: '6px' } }, recheckBtn, closeBtn)),
      h('p', { class: 'small muted', style: { margin: '6px 0 8px' } },
        'No AI agent CLI was found on this computer. Install one below and click Re-check, or click "Create project & import" to inspect and edit strings manually.'),
      h('div', { class: 'stack', style: { gap: '6px' } },
        agents.map((a) => renderCommandRow(agentLabel(a.name), a.fix || AGENT_FALLBACK_FIX[a.name]))));
  };

  return {
    el: host,
    open: async () => {
      isOpen = true;
      if (!state.doctor) {
        try { await ensureDoctor(); } catch { /* fallback commands still shown */ }
      }
      draw();
    },
    close: () => {
      isOpen = false;
      draw();
    },
    sync: () => draw(),
  };
}

// ---- Inline Missing Engine Callout (Agents & tasks) -------------------------------------------
export function renderMissingEngineCallout(host, engineId, { onRechecked } = {}) {
  if (!host) return;
  const installed = Boolean(state.meta?.tools?.[engineId]);
  if (installed) {
    fill(host);
    return;
  }
  const docAgent = (state.doctor?.agents || []).find((a) => a.name === engineId);
  const fix = docAgent?.fix || AGENT_FALLBACK_FIX[engineId] || `Install ${agentLabel(engineId)}`;
  const recheckBtn = h('button', {
    type: 'button',
    class: 'small',
    onclick: async () => {
      recheckBtn.disabled = true;
      const orig = recheckBtn.textContent;
      recheckBtn.textContent = 'Checking…';
      try {
        const { meta } = await refreshEnvironment();
        if (onRechecked) onRechecked(meta);
        if (meta.tools?.[engineId]) {
          toast(`${agentLabel(engineId)} detected — ready to start.`, 'ok');
        } else {
          toast(`${agentLabel(engineId)} still not found.`, 'warn');
        }
      } catch (e) {
        fail(e);
      } finally {
        recheckBtn.disabled = false;
        recheckBtn.textContent = orig;
      }
    },
  }, 'Re-check');

  fill(host, h('div', { class: 'engine-callout', 'data-testid': 'missing-engine-callout' },
    h('div', { class: 'row between' },
      h('div', { class: 'readiness-row-left' },
        h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
        h('strong', {}, `${agentLabel(engineId)} is not installed`)),
      recheckBtn),
    h('p', { class: 'small muted', style: { margin: '4px 0 8px' } },
      'Install this CLI and click Re-check, or switch to an installed engine above.'),
    renderCommandRow(agentLabel(engineId), fix)));
}
