// Proxies page: proxy lists as cards with test / edit / delete.

import { api } from '../api.js';
import { store } from '../store.js';
import { confirmDialog, emptyState, h, iconButton, pageHeader, toast } from '../ui.js';
import { fmtNumber, maskProxy, plural } from '../format.js';
import { icon } from '../icons.js';
import { art } from '../art.js';
import { openProxyEditor, openProxyTester } from './proxy-dialogs.js';

const PREVIEW_LINES = 3;

export function createProxiesView() {
  const newBtn = h('button', { type: 'button', class: 'btn btn-primary', onclick: () => openProxyEditor() }, icon('plus'), 'New proxy list');
  const header = pageHeader('Proxies', 'Spread requests over your own proxies so stores don’t rate-limit your IP.', newBtn);
  const tip = h('div', { class: 'callout' },
    icon('info', { size: 16 }),
    h('p', null,
      h('strong', null, 'How it works: '),
      'each request of a task goes through the next proxy in its list. A proxy that fails or gets rate limited sits out for 30–60 seconds while the others carry on. Pick a list per task in its settings.'));
  const grid = h('div', { class: 'proxy-grid' });
  const empty = emptyState({
    art: art('proxies'),
    title: 'No proxy lists yet',
    text: 'Tasks use your own IP until you add proxies. Paste them in host:port:user:pass format, one per line.',
    actions: [h('button', { type: 'button', class: 'btn btn-primary btn-lg', onclick: () => openProxyEditor() }, icon('plus'), 'New proxy list')],
  });
  const el = h('section', { class: 'page page-proxies', 'aria-label': 'Proxies' }, header, tip, grid, empty);

  function render() {
    const lists = store.proxyLists;
    grid.replaceChildren(...lists.map(proxyCard));
    grid.hidden = !lists.length;
    tip.hidden = !lists.length;
    empty.hidden = lists.length > 0;
  }

  store.on('reset', render);
  store.on('proxies', render);
  // "Used by" counts come from the tasks, so refresh when tasks are added or removed.
  let usageKey = '';
  store.on('tasks', () => {
    const key = [...store.tasks.values()].map((t) => t.proxy_list_id || '').join('|');
    if (key !== usageKey) {
      usageKey = key;
      render();
    }
  });
  render();
  return { el };
}

function proxyCard(list) {
  const used = store.proxyUsage(list.id);
  const preview = list.proxies.slice(0, PREVIEW_LINES).map((line) => h('div', { class: 'proxy-line' }, maskProxy(line)));
  const more = list.count - PREVIEW_LINES;
  return h('article', { class: 'proxy-card' },
    h('div', { class: 'proxy-card-top' },
      h('span', { class: 'proxy-icon' }, icon('shield', { size: 18 })),
      h('div', { class: 'proxy-card-heading' },
        h('h3', { class: 'proxy-name' }, list.name),
        h('div', { class: 'proxy-sub' }, plural(list.count, 'proxy', 'proxies'))),
      h('div', { class: 'proxy-card-tools' },
        iconButton('edit', 'Edit list', () => openProxyEditor({ list })),
        iconButton('trash', 'Delete list', () => deleteList(list), { className: 'icon-btn-danger' }))),
    h('div', { class: 'proxy-preview' }, preview, more > 0 ? h('div', { class: 'proxy-more' }, `+ ${fmtNumber(more)} more`) : null),
    h('div', { class: 'proxy-card-foot' },
      h('span', { class: ['usage', used ? 'is-used' : ''] }, icon('list', { size: 13 }), used ? `Used by ${plural(used, 'task')}` : 'Not used by any task'),
      h('button', { type: 'button', class: 'btn btn-sm', onclick: () => openProxyTester(list) }, icon('pulse', { size: 14 }), 'Test')));
}

async function deleteList(list) {
  const used = store.proxyUsage(list.id);
  const ok = await confirmDialog({
    title: `Delete “${list.name}”?`,
    message: used
      ? `${plural(used, 'task')} use this list. They keep running, but on your own IP.`
      : 'No task uses this list.',
    confirmLabel: 'Delete list',
    danger: true,
  });
  if (!ok) return;
  try {
    await api.del(`/api/proxies/${encodeURIComponent(list.id)}`);
    store.setProxyLists(store.proxyLists.filter((p) => p.id !== list.id));
    toast(`Deleted “${list.name}”`);
  } catch (err) {
    toast(err.message, { type: 'error' });
  }
}
