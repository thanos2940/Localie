import { api, fail, h, head, main, registerDirtyGuard, state, toast } from './core.js';

export async function context() {
  const docs = await Promise.all(['context_guide', 'style_rules'].map((n) => api(`/p/${state.slug}/docs/${n}`)));
  const savedTexts = docs.map((d) => d.text || '');
  const editors = docs.map((d) => h('textarea', { value: d.text || '', rows: 26, class: 'file' }));
  const badges = docs.map((_, i) => h('span', {
    class: 'pill unsaved-badge hidden',
    'data-purpose': i === 0 ? 'context-guide-unsaved' : 'style-rules-unsaved',
  }, 'Unsaved changes'));

  const syncBadge = (i) => {
    badges[i].classList.toggle('hidden', editors[i].value === savedTexts[i]);
  };
  editors.forEach((ed, i) => ed.addEventListener('input', () => syncBadge(i)));

  registerDirtyGuard({
    isDirty: () => editors.some((ed, i) => ed.value !== savedTexts[i]),
    title: 'Discard unsaved changes?',
    message: 'You have unsaved changes in Context & style. Leaving this page will discard them.',
    confirmLabel: 'Discard changes',
    cancelLabel: 'Stay on page',
  });

  const saveBtn = (i, name) => h('button', {
    class: 'primary',
    onclick: async () => {
      try {
        await api(`/p/${state.slug}/docs/${name}`, { method: 'PUT', body: { text: editors[i].value } });
        savedTexts[i] = editors[i].value;
        syncBadge(i);
        toast('Saved. New batches use it from now on.', 'ok');
      } catch (e) { fail(e); }
    },
  }, 'Save');

  main.append(
    head('Context & style', 'Included in every agent brief. The more specific, the better the translations.'),
    h('div', { class: 'grid g2' },
      h('div', { class: 'card' },
        h('div', { class: 'row between' },
          h('h2', {}, 'Game context guide'),
          h('div', { class: 'row' }, badges[0], saveBtn(0, 'context_guide'))),
        h('p', { class: 'muted small' }, 'Setting, story, tone, characters (gender, voice, how they address others), recurring situations.'),
        editors[0]),
      h('div', { class: 'card' },
        h('div', { class: 'row between' },
          h('h2', {}, `Style rules (${state.info.target_lang})`),
          h('div', { class: 'row' }, badges[1], saveBtn(1, 'style_rules'))),
        h('p', { class: 'muted small' }, 'Language rules: register, address forms, punctuation, capitalisation, how to handle names and tags.'),
        editors[1])));
}
