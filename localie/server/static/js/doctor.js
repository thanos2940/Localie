// Environment readiness checks, copyable install commands, Home checklist, setup guards, and Environment modal.
import { api, fail, fill, h, isBrokenProject, modal, state, toast } from './core.js';

const AGENT_ORDER = ['claude', 'gemini', 'antigravity'];
const AGENT_LABELS = {
  claude: 'Claude Code',
  gemini: 'Gemini CLI',
  antigravity: 'Antigravity',
};
const AGENT_FALLBACK = {
  claude: {
    fix: 'install Claude Code (npm i -g @anthropic-ai/claude-code)',
    fix_command: 'npm i -g @anthropic-ai/claude-code',
    fix_instruction: null,
    login_command: 'claude login',
  },
  gemini: {
    fix: 'install Gemini CLI (npm i -g @google/gemini-cli)',
    fix_command: 'npm i -g @google/gemini-cli',
    fix_instruction: null,
    login_command: 'gemini',
  },
  antigravity: {
    fix: 'install Antigravity CLI (agy)',
    fix_command: null,
    fix_instruction: 'Manual setup: install Antigravity CLI (agy) and ensure it is on your PATH.',
    login_command: 'agy login',
  },
};
const EXTRACTOR_LABELS = {
  lslib: 'LSLib',
  aesdumpster: 'AESDumpster',
  retoc: 'retoc',
};

export function agentLabel(name) {
  return AGENT_LABELS[name] || name;
}

export function agentFallback(name) {
  return AGENT_FALLBACK[name] || {};
}

export function extractorLabel(name) {
  return EXTRACTOR_LABELS[name] || name;
}

/**
 * Extract a copyable shell command from a legacy fix string only when it matches
 * a known executable command pattern. Never returns arbitrary prose.
 */
export function extractInstallCommand(fix) {
  const raw = (fix || '').trim();
  if (!raw) return '';
  const m = raw.match(/\(((?:npm|pip|pip3)\s+[^)]+)\)/i);
  if (m) return m[1].trim();
  if (/^(?:npm|pip|pip3)\s+/i.test(raw)) return raw;
  return '';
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

function hasVerifiedAgent(doc) {
  if (typeof doc?.agents_verified === 'boolean') return doc.agents_verified;
  return (doc?.agents || []).some((a) => a.auth_status === 'ready');
}

function agentAuthStatus(agent) {
  if (agent?.auth_status) return agent.auth_status;
  return agent?.ok ? 'unverified' : 'not_installed';
}

function settingsHref() {
  if (state.slug) return `#/p/${state.slug}/settings`;
  const healthy = (state.projects || []).find((p) => !isBrokenProject(p) && p.slug);
  return healthy ? `#/p/${healthy.slug}/settings` : null;
}

function buildVerifyAction(agentName, { onVerified = null, onNavigate = null } = {}) {
  const href = settingsHref();
  if (href) {
    return h('a', {
      class: 'verify-link',
      href,
      onclick: () => {
        if (onNavigate) onNavigate();
      },
    }, 'Verify in Settings');
  }
  const btn = h('button', {
    type: 'button',
    class: 'verify-link-btn',
    onclick: async (e) => {
      e.preventDefault();
      e.stopPropagation();
      btn.disabled = true;
      const orig = btn.textContent;
      btn.textContent = 'Checking…';
      try {
        const res = await api('/providers/test', { method: 'POST', body: { provider: agentName, kind: 'cli' } });
        const { doctor } = await refreshEnvironment();
        if (onVerified) onVerified(doctor);
        if (res.ok) toast(`${agentLabel(agentName)} verified and ready.`, 'ok');
        else toast(`${agentLabel(agentName)}: ${res.message || res.status}`, 'warn');
      } catch (err) {
        fail(err);
      } finally {
        if (btn.isConnected) {
          btn.disabled = false;
          btn.textContent = orig;
        }
      }
    },
  }, 'Verify now');
  return btn;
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

export function renderCommandRow(label, command, { action = null } = {}) {
  const cmd = (command || '').trim();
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
    h('div', { class: 'cmd-row-actions' }, action, copyBtn));
}

export function renderInstructionRow(label, instruction, { action = null } = {}) {
  const text = (instruction || '').trim();
  if (!text) return null;
  return h('div', { class: 'fix-instruction-row' },
    h('span', { class: 'fix-instruction' },
      label ? h('span', { class: 'cmd-row-label' }, `${label}: `) : null,
      text),
    action);
}

export function renderFixRow(item, { label = '', action = null } = {}) {
  if (!item) return null;
  const cmd = (item.fix_command || '').trim();
  if (cmd) return renderCommandRow(label, cmd, { action });
  const instr = (item.fix_instruction || '').trim();
  if (instr) return renderInstructionRow(label, instr, { action });
  if (item.fix) {
    const legacyCmd = extractInstallCommand(item.fix);
    if (legacyCmd) return renderCommandRow(label, legacyCmd, { action });
    return renderInstructionRow(label, item.fix, { action });
  }
  return null;
}

function renderAgentSetupRow(agent, { onVerified = null, onNavigate = null } = {}) {
  const status = agentAuthStatus(agent);
  const fb = AGENT_FALLBACK[agent.name] || {};
  const loginCmd = (agent.login_command || fb.login_command || '').trim();

  let statusEl = null;
  let bodyEl = null;
  if (status === 'ready') {
    statusEl = h('span', { class: 'readiness-badge ok' }, 'Ready');
  } else if (status === 'auth_error') {
    statusEl = h('span', { class: 'readiness-badge warn' }, 'Not logged in');
    bodyEl = loginCmd
      ? renderCommandRow('', loginCmd, { action: buildVerifyAction(agent.name, { onVerified, onNavigate }) })
      : renderInstructionRow('', 'Sign in to this CLI, then verify the connection.', {
          action: buildVerifyAction(agent.name, { onVerified, onNavigate }),
        });
  } else if (status === 'unreachable') {
    statusEl = h('span', { class: 'readiness-badge err' }, 'Unreachable');
    bodyEl = loginCmd
      ? renderCommandRow('', loginCmd, { action: buildVerifyAction(agent.name, { onVerified, onNavigate }) })
      : renderInstructionRow('', 'CLI did not respond — check your installation and verify.', {
          action: buildVerifyAction(agent.name, { onVerified, onNavigate }),
        });
  } else if (status === 'unverified') {
    statusEl = h('span', { class: 'readiness-badge warn' }, 'Unverified');
    bodyEl = renderInstructionRow('', 'Installed — verify sign-in before translating.', {
      action: buildVerifyAction(agent.name, { onVerified, onNavigate }),
    });
  } else {
    statusEl = h('span', { class: 'small muted' }, 'Not installed');
    const fixSource = (agent.fix_command || agent.fix_instruction || agent.fix) ? agent : fb;
    bodyEl = renderFixRow(fixSource);
  }

  return h('div', { class: 'agent-setup-row', 'data-agent': agent.name, 'data-auth-status': status },
    h('div', { class: 'agent-setup-head' },
      h('span', { class: 'agent-setup-name' }, agentLabel(agent.name)),
      statusEl),
    bodyEl);
}

function orderedAgents(doc) {
  const list = doc?.agents || [];
  const byName = new Map(list.map((c) => [c.name, c]));
  const ordered = [];
  for (const name of AGENT_ORDER) {
    if (byName.has(name)) ordered.push(byName.get(name));
    else {
      const installed = Boolean(state.meta?.tools?.[name]);
      const fb = AGENT_FALLBACK[name] || {};
      ordered.push({
        name,
        ok: installed,
        auth_status: installed ? 'unverified' : 'not_installed',
        detail: state.meta?.tools?.[name] || 'not installed',
        fix: installed ? '' : (fb.fix || ''),
        fix_command: installed ? null : (fb.fix_command || null),
        fix_instruction: installed ? null : (fb.fix_instruction || null),
        login_command: fb.login_command || null,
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
  const verified = doc ? hasVerifiedAgent(doc) : Boolean(meta?.agents_verified);
  const ok = ready && verified;
  let label = 'Environment: Setup needed';
  if (ok) label = 'Environment: Ready';
  else if (ready && !verified) label = 'Environment: Verify CLI';

  const pillBtn = h('button', {
    type: 'button',
    class: `env-pill ${ok ? 'ok' : 'warn'}`,
    'data-testid': 'env-status-pill',
    title: 'Inspect Python, AI agent CLIs, storage, and optional game extractors',
    onclick: () => openEnvironmentModal(),
  },
  h('span', { class: 'env-pill-left' },
    h('span', { class: `env-dot ${ok ? 'ok' : 'warn'}`, 'aria-hidden': 'true' }),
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

  let dlgHandle = null;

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
        const allOk = doctor.required_ok && hasVerifiedAgent(doctor);
        toast(allOk ? 'Environment ready.' : 'Environment status updated.', allOk ? 'ok' : '');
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
        const fixRow = !item.ok ? renderFixRow(item) : null;
        return h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' }, statusEl, h('span', {}, labelFn(item.name))),
            h('span', { class: 'small muted doctor-detail', title: rightText }, rightText)),
          fixRow ? h('div', { class: 'readiness-cmds' }, fixRow) : null);
      })));
  };

  const renderAgentsGroup = (doc) => {
    const agents = orderedAgents(doc);
    const verified = hasVerifiedAgent(doc);
    let subtitle = 'Install at least one';
    if (doc.agents_ready && verified) subtitle = 'Ready';
    else if (doc.agents_ready) subtitle = 'Verify sign-in';

    return h('div', { class: 'doctor-modal-group' },
      h('div', { class: 'row between', style: { marginBottom: '6px' } },
        h('span', { class: 'readiness-section-title', style: { margin: 0 } }, 'AI agent CLIs'),
        h('span', { class: 'small muted' }, subtitle)),
      h('div', { class: 'stack', style: { gap: '8px' } }, agents.map((agent) => {
        const status = agentAuthStatus(agent);
        const isReady = status === 'ready';
        const dotClass = status === 'unreachable' ? 'err' : (status === 'not_installed' && doc.agents_ready ? 'muted' : 'warn');
        const statusEl = isReady
          ? checkIcon()
          : h('span', { class: `status-dot ${dotClass}`, 'aria-hidden': 'true' });
        let rightEl = h('span', { class: 'small muted doctor-detail', title: agent.detail }, agent.detail || 'Not installed');
        if (status === 'ready') {
          rightEl = h('span', { class: 'readiness-badge ok' }, 'Ready');
        } else if (status === 'auth_error') {
          rightEl = h('span', { class: 'readiness-badge warn' }, 'Not logged in');
        } else if (status === 'unreachable') {
          rightEl = h('span', { class: 'readiness-badge err' }, 'Unreachable');
        } else if (status === 'unverified') {
          rightEl = h('span', { class: 'readiness-badge warn' }, 'Unverified');
        }

        const fb = AGENT_FALLBACK[agent.name] || {};
        const loginCmd = (agent.login_command || fb.login_command || '').trim();
        const verifyAction = buildVerifyAction(agent.name, {
          onVerified: (updated) => draw(updated),
          onNavigate: () => dlgHandle?.close?.(),
        });
        let detailRow = null;
        if (status === 'auth_error' || status === 'unreachable') {
          detailRow = loginCmd
            ? renderCommandRow('', loginCmd, { action: verifyAction })
            : renderInstructionRow('', 'Verify sign-in for this CLI.', { action: verifyAction });
        } else if (status === 'unverified') {
          detailRow = renderInstructionRow('', 'Installed — verify sign-in before translating.', { action: verifyAction });
        } else if (status === 'not_installed') {
          detailRow = renderFixRow((agent.fix_command || agent.fix_instruction || agent.fix) ? agent : fb);
        }

        return h('div', { class: 'doctor-item', 'data-agent': agent.name, 'data-auth-status': status },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' }, statusEl, h('span', {}, agentLabel(agent.name))),
            rightEl),
          detailRow ? h('div', { class: 'readiness-cmds' }, detailRow) : null);
      })));
  };

  const draw = (doc) => {
    if (!doc) return;
    const optTotal = (doc.extractors || []).length;
    const optInstalled = optTotal - (doc.missing_optional || 0);
    const verified = hasVerifiedAgent(doc);
    const allOk = Boolean(doc.required_ok && verified);
    const summaryClass = allOk ? 'issue ok' : 'issue warning';
    let summaryText;
    if (allOk) {
      summaryText = `All required prerequisites are ready. ${optInstalled} of ${optTotal} optional game extractors installed.`;
    } else if (doc.required_ok && !verified) {
      summaryText = `An AI agent CLI is installed, but sign-in has not been verified yet. ${optInstalled} of ${optTotal} optional extractors installed.`;
    } else {
      summaryText = `${doc.missing_required} required item${doc.missing_required === 1 ? ' needs' : 's need'} setup before automatic translation. ${optInstalled} of ${optTotal} optional extractors installed.`;
    }

    fill(body,
      h('div', { class: summaryClass }, summaryText),
      renderGroup('Runtime', null, doc.runtime || [], { required: true }),
      renderGroup('Storage', null, doc.storage || [], {
        required: true,
        labelFn: (n) => (n === 'projects_dir' ? 'Projects folder' : n),
      }),
      renderAgentsGroup(doc),
      renderGroup('Optional game extractors', `${optInstalled} of ${optTotal} installed`, doc.extractors || [], {
        required: false,
        labelFn: extractorLabel,
      }));
  };

  dlgHandle = modal('Environment', body, [recheckBtn]);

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
        const allOk = doctor.required_ok && hasVerifiedAgent(doctor);
        toast(allOk ? 'All required items are ready.' : 'Environment re-checked.', allOk ? 'ok' : '');
      } catch (err) {
        if (!state.doctor) setError(err);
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

  const setError = (err, onRetry = null) => {
    card.open = true;
    fill(statusBadgeHost, h('span', { class: 'readiness-badge err', 'data-testid': 'readiness-status-badge' }, 'Check failed'));
    const msg = err?.message || 'Could not reach the local server.';
    const retryBtn = h('button', {
      type: 'button',
      class: 'small',
      'data-testid': 'readiness-retry-btn',
      onclick: async () => {
        retryBtn.disabled = true;
        retryBtn.textContent = 'Checking…';
        try {
          if (onRetry) {
            await onRetry();
          } else {
            const { doctor } = await refreshEnvironment();
            update(doctor, { initial: true });
          }
        } catch (retryErr) {
          setError(retryErr, onRetry);
        }
      },
    }, 'Retry');

    fill(bodyHost,
      h('div', { class: 'issue error readiness-error-row', 'data-testid': 'readiness-error' },
        h('span', {}, `Failed to check environment: ${msg}`),
        retryBtn));
  };

  const update = (doc, { initial = false, autoCollapse = false } = {}) => {
    if (!doc) {
      fill(statusBadgeHost);
      fill(bodyHost, h('div', { class: 'small muted' }, 'Checking environment…'));
      return;
    }

    const verified = hasVerifiedAgent(doc);
    const allOk = Boolean(doc.required_ok && verified);

    if (initial) {
      card.open = !allOk || projectsCount === 0;
    } else if (autoCollapse && allOk) {
      card.open = false;
    }

    if (allOk) {
      fill(statusBadgeHost, h('span', { class: 'readiness-badge ok', 'data-testid': 'readiness-status-badge' }, 'Ready'));
    } else if (!doc.required_ok) {
      fill(statusBadgeHost, h('span', { class: 'readiness-badge warn', 'data-testid': 'readiness-status-badge' }, 'Action needed'));
    } else {
      fill(statusBadgeHost, h('span', { class: 'readiness-badge warn', 'data-testid': 'readiness-status-badge' }, 'Verify CLI'));
    }

    const py = (doc.runtime || []).find((c) => c.name === 'Python');
    const storage = (doc.storage || []).find((c) => c.name === 'projects_dir');
    const agents = orderedAgents(doc);
    const readyAgents = agents.filter((a) => agentAuthStatus(a) === 'ready');
    const extractors = doc.extractors || [];
    const extInstalled = extractors.filter((c) => c.ok).length;

    const pyMajorMinor = py?.detail ? py.detail.split('.').slice(0, 2).join('.') : '';
    const pyFix = py && !py.ok ? renderFixRow(py) : null;
    const pyRow = py
      ? h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' },
              py.ok ? checkIcon() : h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
              h('span', {}, pyMajorMinor ? `Python ${pyMajorMinor}` : 'Python 3.11+')),
            py.ok
              ? h('span', { class: 'small muted', title: py.detail }, 'Ready')
              : h('span', { class: 'readiness-badge warn' }, 'Action needed')),
          pyFix ? h('div', { class: 'readiness-cmds' }, pyFix) : null)
      : null;

    const storageFix = storage && !storage.ok ? renderFixRow(storage) : null;
    const storageRow = storage
      ? h('div', { class: 'doctor-item' },
          h('div', { class: 'readiness-row' },
            h('div', { class: 'readiness-row-left' },
              storage.ok ? checkIcon() : h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
              h('span', {}, 'Projects folder')),
            storage.ok
              ? h('span', { class: 'small muted', title: storage.detail }, 'Writable')
              : h('span', { class: 'readiness-badge warn' }, 'Action needed')),
          storageFix ? h('div', { class: 'readiness-cmds' }, storageFix) : null)
      : null;

    const agentsOk = Boolean(doc.agents_ready && verified);
    const agentsRow = h('div', { class: 'doctor-item' },
      h('div', { class: 'readiness-row' },
        h('div', { class: 'readiness-row-left' },
          agentsOk ? checkIcon() : h('span', { class: 'status-dot warn', 'aria-hidden': 'true' }),
          h('span', {}, 'AI agent CLI (install at least one)')),
        agentsOk
          ? h('span', { class: 'small muted' }, readyAgents.map((a) => agentLabel(a.name)).join(', '))
          : h('span', { class: 'readiness-badge warn' }, doc.agents_ready ? 'Verify CLI' : 'Action needed')),
      !agentsOk
        ? h('div', { class: 'readiness-cmds agent-setup-list' },
            agents.map((a) => renderAgentSetupRow(a, {
              onVerified: (updated) => update(updated, { autoCollapse: true }),
            })))
        : null);

    const optionalSection = h('details', { class: 'optional-extractors' },
      h('summary', { class: 'optional-extractors-summary' },
        `Optional game extractors (${extInstalled} of ${extractors.length} installed)`),
      h('div', { class: 'stack', style: { gap: '8px', marginTop: '10px' } },
        extractors.map((ext) => {
          const extFix = !ext.ok ? renderFixRow(ext) : null;
          return h('div', { class: 'doctor-item' },
            h('div', { class: 'readiness-row' },
              h('div', { class: 'readiness-row-left' },
                ext.ok ? checkIcon() : h('span', { class: 'status-dot muted', 'aria-hidden': 'true' }),
                h('span', {}, extractorLabel(ext.name))),
              h('span', { class: 'small muted doctor-detail', title: ext.detail }, ext.ok ? 'Installed' : ext.detail)),
            extFix ? h('div', { class: 'readiness-cmds' }, extFix) : null);
        })));

    const configuredApis = Array.isArray(doc.configured_api_providers) ? doc.configured_api_providers : [];
    const configuredApiCount = typeof doc.api_providers_configured === 'number'
      ? doc.api_providers_configured
      : configuredApis.length;
    const hasApiKeys = configuredApiCount > 0;
    const apiStatusText = hasApiKeys
      ? (configuredApis.length ? `${configuredApis.join(', ')} configured` : `${configuredApiCount} configured`)
      : 'Not configured';

    const optionalFallbackSection = providersHref
      ? h('div', { class: 'readiness-section optional-fallback-section', 'data-testid': 'optional-fallback-section' },
          h('div', { class: 'readiness-section-title' }, 'Optional fallback'),
          h('div', { class: 'stack', style: { gap: '6px' } },
            h('div', { class: 'doctor-item', 'data-testid': 'api-keys-fallback-row' },
              h('div', { class: 'readiness-row' },
                h('div', { class: 'readiness-row-left' },
                  hasApiKeys ? checkIcon() : h('span', { class: 'status-dot muted', 'aria-hidden': 'true' }),
                  h('span', {}, 'API provider keys (optional fallback)')),
                h('div', { class: 'readiness-row-right' },
                  h('span', { class: 'small muted', 'data-testid': 'api-keys-status' }, apiStatusText),
                  h('a', { class: 'btn small', href: providersHref, 'data-testid': 'configure-api-keys-link' }, 'Configure API keys'))))))
      : null;

    fill(bodyHost,
      h('div', { class: 'readiness-section', 'data-testid': 'required-translation-section' },
        h('div', { class: 'readiness-section-title' }, 'Required for translation'),
        h('div', { class: 'stack', style: { gap: '6px' } }, pyRow, storageRow, agentsRow)),
      optionalFallbackSection,
      optionalSection);
  };

  return { el: card, update, setError };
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
    const hasAuthIssue = agents.some((a) => {
      const st = agentAuthStatus(a);
      return st === 'auth_error' || st === 'unreachable';
    });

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
            toast('AI agent CLI ready — you can now start translating.', 'ok');
            if (onReady) onReady();
          } else {
            draw();
            toast(
              hasAuthIssue
                ? 'Sign in to an AI agent CLI and verify in Settings, then try again.'
                : 'No AI agent CLI detected yet. Install one above and try again.',
              'warn',
            );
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
          h('strong', {}, hasAuthIssue ? 'Sign in to an AI agent CLI to start translating' : 'Install an AI agent CLI to start translating')),
        h('div', { class: 'row', style: { gap: '6px' } }, recheckBtn, closeBtn)),
      h('p', { class: 'small muted', style: { margin: '6px 0 8px' } },
        hasAuthIssue
          ? 'Your installed AI agent CLI needs sign-in before translating. Run the login command below and verify, or click "Create project & import" to edit strings manually.'
          : 'No AI agent CLI was found on this computer. Install one below and click Re-check, or click "Create project & import" to inspect and edit strings manually.'),
      h('div', { class: 'stack agent-setup-list', style: { gap: '8px' } },
        agents.map((a) => renderAgentSetupRow(a, {
          onVerified: () => draw(),
        }))));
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
  const fb = AGENT_FALLBACK[engineId] || { fix_instruction: `Install ${agentLabel(engineId)}` };
  const fixSource = (docAgent && (docAgent.fix_command || docAgent.fix_instruction || docAgent.fix)) ? docAgent : fb;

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
    renderFixRow(fixSource, { label: agentLabel(engineId) })));
}
