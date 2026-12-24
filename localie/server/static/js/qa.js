import { api, confirmDialog, fail, fmt, h, head, main, runJob, state, tableWrap, toast } from './core.js';

export function formatCheckedAt(iso, nowMs = Date.now()) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const now = new Date(nowMs);
  const diffSec = Math.floor((nowMs - d.getTime()) / 1000);
  let rel = '';
  if (diffSec >= 0 && diffSec < 60) rel = 'just now';
  else if (diffSec >= 60 && diffSec < 3600) rel = `${Math.floor(diffSec / 60)} min ago`;
  else if (diffSec >= 3600 && diffSec < 86400) rel = `${Math.floor(diffSec / 3600)} hr ago`;

  const sameDay = (a, b) =>
    a.getFullYear() === b.getFullYear() &&
    a.getMonth() === b.getMonth() &&
    a.getDate() === b.getDate();

  const timeStr = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (sameDay(d, now)) {
    return rel ? `Today, ${timeStr} (${rel})` : `Today, ${timeStr}`;
  }
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (sameDay(d, yesterday)) {
    return `Yesterday, ${timeStr}`;
  }
  return d.toLocaleString([], {
    month: 'short',
    day: 'numeric',
    year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  });
}

export async function qaPage() {
  const r = await api(`/p/${state.slug}/qa`);
  const status = h('span', { class: 'progress-msgs' });
  const out = h('div');

  function render(last, ignoredByCode = r.ignored_by_code || {}, errorCodes = r.error_codes || []) {
    if (!last) {
      out.replaceChildren(h('div', { class: 'card empty' }, 'No check has run yet.'));
      return;
    }
    const errorSet = new Set(errorCodes || []);
    const ignoredMap = ignoredByCode || last.ignored_by_code || {};
    const totalIgnored = Object.values(ignoredMap).reduce((acc, n) => acc + (n || 0), 0);
    const sortedCodes = Object.entries(r.codes).sort(
      ([a], [b]) => Number(errorSet.has(b)) - Number(errorSet.has(a))
    );
    out.replaceChildren(
      h('div', { class: 'grid g4' },
        h('div', { class: 'card tile' },
          h('div', { class: 'label' }, 'Checked'),
          h('div', { class: 'value' }, fmt(last.checked)),
          h('div', { class: 'sub', title: last.at || '' }, formatCheckedAt(last.at))),
        h('div', { class: 'card tile' }, h('div', { class: 'label' }, 'With issues'), h('div', { class: 'value' }, fmt(last.flagged))),
        h('div', { class: 'card tile' }, h('div', { class: 'label' }, 'With errors'), h('div', { class: 'value', style: { color: last.errors ? 'var(--err)' : '' } }, fmt(last.errors))),
        h('div', { class: 'card tile' },
          h('div', { class: 'label' }, 'Ignored warnings'),
          h('div', { class: 'value' }, fmt(totalIgnored)),
          totalIgnored
            ? h('div', { class: 'sub' }, h('a', { href: `#/p/${state.slug}/strings?ignored=1` }, 'Audit ignored'))
            : null)),
      last.risk
        ? h('div', { class: 'card', style: { marginTop: '14px' } },
            h('h2', {}, 'Risk'),
            h('p', {}, `${fmt(last.risk.high)} high · ${fmt(last.risk.medium)} medium · ${fmt(last.risk.low)} low · ${fmt(last.risk.none)} without any warning sign. `,
              h('a', { href: `#/p/${state.slug}/strings?sort=risk` }, 'Read the riskiest first')),
            h('p', { class: 'small muted' }, 'Each model translation gets a score from its warnings, failed attempts, earlier re-translations and length. The review agent and this list start from the top.'))
        : null,
      h('div', { class: 'card', style: { marginTop: '14px' } },
        h('h2', {}, 'Issues by type'),
        tableWrap(h('table', {},
          h('thead', {}, h('tr', {},
            h('th', {}, 'Issue'),
            h('th', {}, 'Severity'),
            h('th', { class: 'num' }, 'Active'),
            h('th', { class: 'num' }, 'Ignored'),
            h('th', {}, ''),
            h('th', {}, ''))),
          h('tbody', {}, sortedCodes.map(([code, label]) => {
            const isError = errorSet.has(code);
            const activeCount = last.by_code[code] || 0;
            const ignoredCount = ignoredMap[code] || 0;
            return h('tr', {},
              h('td', {}, label),
              h('td', {}, h('span', { class: `pill ${isError ? 'error' : 'warning'}` }, isError ? 'Error' : 'Warning')),
              h('td', { class: 'num' }, fmt(activeCount)),
              h('td', { class: 'num' }, isError
                ? h('span', { class: 'muted', title: 'Errors cannot be ignored' }, '-')
                : (ignoredCount
                    ? h('a', {
                        href: `#/p/${state.slug}/strings?code=${code}&ignored=1`,
                        title: `Show strings with ignored "${code}" warnings`,
                      }, fmt(ignoredCount))
                    : h('span', { class: 'muted' }, '0'))),
              h('td', {}, activeCount ? h('a', { href: `#/p/${state.slug}/strings?code=${code}&flagged=1` }, 'Show') : null),
              h('td', {}, activeCount && r.retranslate.includes(code)
                ? h('button', {
                    class: 'small',
                    title: 'Clears these translations and puts the strings back in the translation queue; the current text is kept in each string’s history. Your own edits and approved strings are not touched.',
                    onclick: (e) => sendBack(e.target, code, label),
                  }, 'Translate again')
                : null));
          }))), { label: 'Issues by type' })));
  }

  async function sendBack(btn, code, label) {
    if (!(await confirmDialog({
      title: 'Translate flagged strings again?',
      message: `Send the strings flagged “${label}” back to the translation queue? The agents translate them again (start them on Agents & tasks).`,
      confirmLabel: 'Send back to queue',
      danger: true,
    }))) return;
    btn.disabled = true;
    try {
      const res = await api(`/p/${state.slug}/qa/send-back`, { method: 'POST', body: { codes: [code] } });
      const sentLabel = res.count === 1 ? '1 string' : `${fmt(res.count)} strings`;
      const skipped = res.skipped || 0;
      const msg = skipped > 0
        ? `${sentLabel} sent back to queue. ${fmt(skipped)} ${skipped === 1 ? 'human, approved, or in-progress string remains' : 'human, approved, or in-progress strings remain'} flagged.`
        : `${sentLabel} sent back to queue.`;
      toast(msg, 'ok');
      const fresh = await api(`/p/${state.slug}/qa`);
      render(fresh.last, fresh.ignored_by_code, fresh.error_codes);
    } catch (err) {
      fail(err);
      btn.disabled = false;
    }
  }

  render(r.last, r.ignored_by_code, r.error_codes);
  main.append(
    head('Quality checks', 'Re-validates every translated string: translations on the wrong line, tags, untranslated text, glossary use, punctuation, length, consistency.',
      h('button', {
        class: 'primary',
        onclick: async (e) => {
          e.target.disabled = true;
          try {
            const j = await api(`/p/${state.slug}/qa`, { method: 'POST' });
            const res = await runJob(j.job, status);
            render(res, res.ignored_by_code || {}, r.error_codes);
            toast('Check finished.', 'ok');
          } catch (err) { fail(err); } finally {
            e.target.disabled = false;
            status.textContent = '';
          }
        },
      }, 'Run checks'),
      status),
    h('div', { class: 'card small muted', style: { marginBottom: '14px' } }, 'Tip: on Agents & tasks, a “Review translations” task sends flagged strings first to a second agent with the original next to each line.'),
    out);
}
