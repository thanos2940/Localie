import { api, fail, h, head, main, state, toast } from './core.js';

export async function context() {
  const names = ['context_guide', 'style_rules'];
  const docs = await Promise.all(names.map((n) => api(`/p/${state.slug}/docs/${n}`)));
  const saved = docs.map((d) => d.text || '');
  const saving = [false, false];

  const editors = docs.map((d) => h('textarea', { value: d.text || '', rows: 26, class: 'file' }));
  const badges = names.map(() => h('span', { class: 'pill dirty-badge', hidden: true }, 'Unsaved changes'));

  const isDirty = (i) => editors[i].value !== saved[i];
  const anyDirty = () => names.some((_, i) => isDirty(i));

  const saveBtns = names.map((name, i) => h('button', {
    class: 'primary',
    disabled: true,
    onclick: () => saveEditor(i),
  }, 'Save'));

  function syncState(i) {
    const dirty = isDirty(i);
    badges[i].hidden = !dirty;
    saveBtns[i].disabled = saving[i] || !dirty;
    saveBtns[i].textContent = saving[i] ? 'Saving…' : 'Save';
  }

  async function saveEditor(i) {
    if (saving[i] || !isDirty(i)) return false;
    saving[i] = true;
    syncState(i);
    const snapshot = editors[i].value;
    try {
      await api(`/p/${state.slug}/docs/${names[i]}`, { method: 'PUT', body: { text: snapshot } });
      saved[i] = snapshot;
      toast('Saved. New batches use it from now on.', 'ok');
      return true;
    } catch (e) {
      fail(e);
      return false;
    } finally {
      saving[i] = false;
      syncState(i);
    }
  }

  editors.forEach((ed, i) => {
    ed.addEventListener('input', () => syncState(i));
    syncState(i);
  });

  const onKeyDown = (e) => {
    if (!(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== 's') return;
    e.preventDefault();
    const activeIdx = editors.indexOf(document.activeElement);
    if (activeIdx !== -1) {
      if (isDirty(activeIdx)) saveEditor(activeIdx);
      return;
    }
    names.forEach((_, i) => {
      if (isDirty(i)) saveEditor(i);
    });
  };
  document.addEventListener('keydown', onKeyDown);

  const onBeforeUnload = (e) => {
    if (!anyDirty()) return;
    e.preventDefault();
    e.returnValue = '';
  };
  window.addEventListener('beforeunload', onBeforeUnload);

  state.beforeLeave = () => {
    if (!anyDirty()) return true;
    return confirm('You have unsaved changes in Context & style. Leave this page and discard them?');
  };

  state.cleanups.push(() => {
    document.removeEventListener('keydown', onKeyDown);
    window.removeEventListener('beforeunload', onBeforeUnload);
  });

  main.append(
    head('Context & style', 'Included in every agent brief. The more specific, the better the translations. Press Ctrl+S / Cmd+S to save.'),
    h('div', { class: 'grid g2' },
      h('div', { class: 'card' },
        h('div', { class: 'row between', style: { marginBottom: '8px' } },
          h('h2', { style: { margin: 0 } }, 'Game context guide'),
          h('div', { class: 'row' }, badges[0], saveBtns[0])),
        h('p', { class: 'muted small' }, 'Setting, story, tone, characters (gender, voice, how they address others), recurring situations.'),
        editors[0]),
      h('div', { class: 'card' },
        h('div', { class: 'row between', style: { marginBottom: '8px' } },
          h('h2', { style: { margin: 0 } }, `Style rules (${state.info.target_lang})`),
          h('div', { class: 'row' }, badges[1], saveBtns[1])),
        h('p', { class: 'muted small' }, 'Language rules: register, address forms, punctuation, capitalisation, how to handle names and tags.'),
        editors[1])));
}
