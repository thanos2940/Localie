import { api, fail, h, head, main, setDirtyGuard, state, toast } from './core.js';

export async function context() {
  const docs = await Promise.all(['context_guide', 'style_rules'].map((n) => api(`/p/${state.slug}/docs/${n}`)));
  const savedTexts = docs.map((d) => d.text || '');
  const dirtyPills = docs.map(() => h('span', { class: 'pill dirty', hidden: true }, 'Unsaved changes'));
  const editors = docs.map((d, idx) => {
    const ta = h('textarea', { value: d.text || '', rows: 26, class: 'file' });
    ta.addEventListener('input', () => {
      dirtyPills[idx].hidden = ta.value === savedTexts[idx];
    });
    return ta;
  });

  setDirtyGuard(() => editors.some((ed, idx) => ed.value !== savedTexts[idx]));

  const saveBtn = (i, name) => h('button', {
    class: 'primary',
    onclick: async () => {
      try {
        await api(`/p/${state.slug}/docs/${name}`, { method: 'PUT', body: { text: editors[i].value } });
        savedTexts[i] = editors[i].value;
        dirtyPills[i].hidden = true;
        toast('Saved. New batches use it from now on.', 'ok');
      } catch (e) { fail(e); }
    },
  }, 'Save');

  main.append(
    head('Context & style', 'Included in every agent brief. The more specific, the better the translations.'),
    h('div', { class: 'grid g2' },
      h('div', { class: 'card' },
        h('div', { class: 'row between' }, h('h2', {}, 'Game context guide'), h('div', { class: 'row' }, dirtyPills[0], saveBtn(0, 'context_guide'))),
        h('p', { class: 'muted small' }, 'Setting, story, tone, characters (gender, voice, how they address others), recurring situations.'),
        editors[0]),
      h('div', { class: 'card' },
        h('div', { class: 'row between' }, h('h2', {}, `Style rules (${state.info.target_lang})`), h('div', { class: 'row' }, dirtyPills[1], saveBtn(1, 'style_rules'))),
        h('p', { class: 'muted small' }, 'Language rules: register, address forms, punctuation, capitalisation, how to handle names and tags.'),
        editors[1])));
}
