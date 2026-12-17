import { api, fail, fill, fmt, h, head, main, runJob, startRunnerPhase, state, toast } from './core.js';

export async function qaPage() {
  const r = await api(`/p/${state.slug}/qa`);
  const status = h('span', { class: 'progress-msgs' });
  const runnerStatus = h('div', { style: { marginBottom: '10px' } });
  const requeueBanner = h('div');
  const out = h('div');

  function render(last) {
    if (!last) {
      out.replaceChildren(h('div', { class: 'card empty' }, 'No check has run yet.'));
      return;
    }
    out.replaceChildren(
      h('div', { class: 'grid g3' },
        h('div', { class: 'card tile' }, h('div', { class: 'label' }, 'Checked'), h('div', { class: 'value' }, fmt(last.checked)), h('div', { class: 'sub' }, last.at)),
        h('div', { class: 'card tile' }, h('div', { class: 'label' }, 'With issues'), h('div', { class: 'value' }, fmt(last.flagged))),
        h('div', { class: 'card tile' }, h('div', { class: 'label' }, 'With errors'), h('div', { class: 'value', style: { color: last.errors ? 'var(--err)' : '' } }, fmt(last.errors)))),
      last.risk
        ? h('div', { class: 'card', style: { marginTop: '14px' } },
            h('h2', {}, 'Risk'),
            h('p', {}, `${fmt(last.risk.high)} high · ${fmt(last.risk.medium)} medium · ${fmt(last.risk.low)} low · ${fmt(last.risk.none)} without any warning sign. `,
              h('a', { href: `#/p/${state.slug}/strings?sort=risk` }, 'Read the riskiest first')),
            h('p', { class: 'small muted' }, 'Each model translation gets a score from its warnings, failed attempts, earlier re-translations and length. The review agent and this list start from the top.'))
        : null,
      h('div', { class: 'card', style: { marginTop: '14px' } },
        h('h2', {}, 'Issues by type'),
        h('table', {}, h('tbody', {}, Object.entries(r.codes).map(([code, label]) => h('tr', {},
          h('td', {}, label),
          h('td', { class: 'num' }, fmt(last.by_code[code] || 0)),
          h('td', {}, last.by_code[code] ? h('a', { href: `#/p/${state.slug}/strings?code=${code}&flagged=1` }, 'Show') : null),
          h('td', {}, last.by_code[code] && r.retranslate.includes(code)
            ? h('button', {
                class: 'small',
                title: 'Clears these translations and puts the strings back in the translation queue; the current text is kept in each string’s history. Your own edits and approved strings are not touched.',
                onclick: (e) => sendBack(e.target, code, label),
              }, 'Translate again')
            : null)))))));
  }

  async function sendBack(btn, code, label) {
    if (!confirm(`Send the strings flagged “${label}” back to the translation queue?`)) return;
    btn.disabled = true;
    try {
      const res = await api(`/p/${state.slug}/qa/send-back`, { method: 'POST', body: { codes: [code] } });
      const startNowBtn = h('button', {
        class: 'primary small',
        onclick: () => startRunnerPhase(state.slug, 'translate', {
          label: 'Translate',
          button: startNowBtn,
          statusEl: runnerStatus,
        }),
      }, 'Start translation now');
      fill(requeueBanner, h('div', { class: 'inline-banner' },
        h('span', {}, `${fmt(res.count)} strings flagged “${label}” are back in the translation queue.`),
        h('div', { class: 'row' },
          startNowBtn,
          h('a', { href: `#/p/${state.slug}/agents?tab=monitor`, class: 'small' }, 'Open Agents & tasks'))));
      toast(`${fmt(res.count)} strings are back in the translation queue.`, 'ok');
      const fresh = await api(`/p/${state.slug}/qa`);
      render(fresh.last);
    } catch (err) {
      fail(err);
      btn.disabled = false;
    }
  }

  const reviewPassBtn = h('button', {
    title: 'Start the agent runner on the Review phase to check the riskiest flagged translations first',
    onclick: () => startRunnerPhase(state.slug, 'review', {
      label: 'Review',
      button: reviewPassBtn,
      statusEl: runnerStatus,
    }),
  }, 'Run review pass');

  render(r.last);
  main.append(
    head('Quality checks', 'Re-validates every translated string: translations on the wrong line, tags, untranslated text, glossary use, punctuation, length, consistency.',
      h('button', {
        class: 'primary',
        onclick: async (e) => {
          e.target.disabled = true;
          try {
            const j = await api(`/p/${state.slug}/qa`, { method: 'POST' });
            const res = await runJob(j.job, status);
            render(res);
            toast('Check finished.', 'ok');
          } catch (err) { fail(err); } finally {
            e.target.disabled = false;
            status.textContent = '';
          }
        },
      }, 'Run checks'),
      reviewPassBtn,
      status),
    h('div', { class: 'card small muted', style: { marginBottom: '14px' } },
      'Tip: click ',
      h('b', {}, 'Run review pass'),
      ' to send the riskiest flagged strings to a second agent with the original next to each line, or monitor live progress on ',
      h('a', { href: `#/p/${state.slug}/agents?tab=monitor` }, 'Agents & tasks'),
      '.'),
    runnerStatus,
    requeueBanner,
    out);
}
