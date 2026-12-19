import { api, confirmDialog, fail, fmt, h, head, main, runJob, state, toast } from './core.js';

export async function qaPage() {
  const r = await api(`/p/${state.slug}/qa`);
  const status = h('span', { class: 'progress-msgs' });
  const out = h('div');

  function render(last, ignoredByCode = r.ignored_by_code || {}) {
    if (!last) {
      out.replaceChildren(h('div', { class: 'card empty' }, 'No check has run yet.'));
      return;
    }
    const ignoredMap = ignoredByCode || last.ignored_by_code || {};
    const totalIgnored = Object.values(ignoredMap).reduce((acc, n) => acc + (n || 0), 0);
    out.replaceChildren(
      h('div', { class: 'grid g4' },
        h('div', { class: 'card tile' }, h('div', { class: 'label' }, 'Checked'), h('div', { class: 'value' }, fmt(last.checked)), h('div', { class: 'sub' }, last.at)),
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
        h('table', {},
          h('thead', {}, h('tr', {},
            h('th', {}, 'Issue'),
            h('th', { class: 'num' }, 'Active'),
            h('th', { class: 'num' }, 'Ignored'),
            h('th', {}, ''),
            h('th', {}, ''))),
          h('tbody', {}, Object.entries(r.codes).map(([code, label]) => {
            const activeCount = last.by_code[code] || 0;
            const ignoredCount = ignoredMap[code] || 0;
            return h('tr', {},
              h('td', {}, label),
              h('td', { class: 'num' }, fmt(activeCount)),
              h('td', { class: 'num' }, ignoredCount
                ? h('a', {
                    href: `#/p/${state.slug}/strings?code=${code}&ignored=1`,
                    title: `Show strings with ignored "${code}" warnings`,
                  }, fmt(ignoredCount))
                : h('span', { class: 'muted' }, '0')),
              h('td', {}, activeCount ? h('a', { href: `#/p/${state.slug}/strings?code=${code}&flagged=1` }, 'Show') : null),
              h('td', {}, activeCount && r.retranslate.includes(code)
                ? h('button', {
                    class: 'small',
                    title: 'Clears these translations and puts the strings back in the translation queue; the current text is kept in each string’s history. Your own edits and approved strings are not touched.',
                    onclick: (e) => sendBack(e.target, code, label),
                  }, 'Translate again')
                : null));
          })))));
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
      toast(`${fmt(res.count)} strings are back in the translation queue.`, 'ok');
      const fresh = await api(`/p/${state.slug}/qa`);
      render(fresh.last, fresh.ignored_by_code);
    } catch (err) {
      fail(err);
      btn.disabled = false;
    }
  }

  render(r.last, r.ignored_by_code);
  main.append(
    head('Quality checks', 'Re-validates every translated string: translations on the wrong line, tags, untranslated text, glossary use, punctuation, length, consistency.',
      h('button', {
        class: 'primary',
        onclick: async (e) => {
          e.target.disabled = true;
          try {
            const j = await api(`/p/${state.slug}/qa`, { method: 'POST' });
            const res = await runJob(j.job, status);
            render(res, res.ignored_by_code || {});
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
