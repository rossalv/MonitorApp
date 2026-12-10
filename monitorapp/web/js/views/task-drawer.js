// Right-side drawer with one task's details and its live log.

import { api } from '../api.js';
import { store } from '../store.js';
import { breakable, h, iconButton, openDrawer, relTime, replaceContent, setRelTime, setStatusPill, setText, statusPill, typeBadge } from '../ui.js';
import { fmtDuration, fmtNumber, plural } from '../format.js';
import { icon } from '../icons.js';
import { logLine } from './log-line.js';
import { deleteTask, duplicateTask, toggleTask } from './task-actions.js';
import { openTaskEditor } from './task-editor.js';

const LOG_LINES = 300;

export function openTaskDrawer(taskId) {
  const initial = store.tasks.get(taskId);
  if (!initial) return null;
  const drawer = openDrawer({ className: 'task-drawer', label: `${initial.name} details` });
  const current = () => store.tasks.get(taskId);

  // --- header & actions -------------------------------------------------------------
  const nameEl = h('h2', { class: 'drawer-title' });
  const targetEl = h('span', { class: 'drawer-target' });
  const createdEl = relTime(null);
  const subtitleEl = h('div', { class: 'drawer-subtitle' }, targetEl, h('span', null, 'Added ', createdEl));
  const toggleBtn = h('button', { type: 'button', class: 'btn', onclick: () => current() && toggleTask(current()) });
  const header = h('header', { class: 'drawer-header' },
    typeBadge(initial, 'lg'),
    h('div', { class: 'drawer-heading' }, nameEl, subtitleEl),
    iconButton('x', 'Close', () => drawer.close()));
  const actions = h('div', { class: 'drawer-actions' },
    toggleBtn,
    h('button', { type: 'button', class: 'btn', onclick: () => current() && openTaskEditor({ task: current() }) }, icon('edit'), 'Edit'),
    h('button', { type: 'button', class: 'btn', onclick: async () => {
      const copy = current() && await duplicateTask(current());
      if (copy) openTaskDrawer(copy.id);
    } }, icon('copy'), 'Duplicate'),
    h('div', { class: 'footer-spacer' }),
    iconButton('trash', 'Delete task', async () => {
      if (current() && await deleteTask(current())) drawer.close();
    }, { className: 'icon-btn-danger' }));

  // --- stats --------------------------------------------------------------------------
  const pill = statusPill('idle');
  const statusText = h('div', { class: 'stat-note' });
  const checksEl = h('div', { class: 'mini-value' });
  const alertsEl = h('div', { class: 'mini-value' });
  const errorsEl = h('div', { class: 'mini-value' });
  const latencyEl = h('div', { class: 'mini-value' });
  const lastCheck = relTime(null, 'mini-value');
  const started = relTime(null, 'mini-value');
  const mini = (label, value) => h('div', { class: 'mini-stat' }, h('div', { class: 'mini-label' }, label), value);
  const stats = h('section', { class: 'drawer-section' },
    h('div', { class: 'drawer-status' }, pill, statusText),
    h('div', { class: 'mini-stats' },
      mini('Checks', checksEl), mini('Alerts', alertsEl), mini('Errors', errorsEl),
      mini('Last check', lastCheck), mini('Response time', latencyEl), mini('Started', started)));

  const errorMsg = h('div', { class: 'error-box-msg' });
  const errorTime = relTime(null);
  const errorBox = h('section', { class: 'drawer-section' },
    h('div', { class: 'error-box' }, icon('alert-triangle', { size: 16 }),
      h('div', { class: 'error-box-text' }, h('div', { class: 'error-box-title' }, 'Last error ', h('span', { class: 'muted' }, '· '), errorTime), errorMsg)));

  const settingsList = h('dl', { class: 'detail-list' });
  const settings = h('section', { class: 'drawer-section' }, h('h3', { class: 'section-title' }, 'Settings'), settingsList);

  // --- live log -------------------------------------------------------------------------
  const logBox = h('div', { class: 'console console-compact', role: 'log', 'aria-live': 'off' },
    h('div', { class: 'console-empty' }, 'Loading log…'));
  const logSection = h('section', { class: 'drawer-section drawer-log' },
    h('h3', { class: 'section-title' }, 'Live log'), logBox);
  let lastLogId = 0;
  const appendLogs = (entries) => {
    const fresh = entries.filter((e) => e.task_id === taskId && e.id > lastLogId);
    if (!fresh.length) return;
    logBox.querySelector('.console-empty')?.remove();
    const atBottom = logBox.scrollHeight - logBox.scrollTop - logBox.clientHeight < 32;
    logBox.append(...fresh.map((e) => logLine(e, { showTask: false })));
    lastLogId = fresh[fresh.length - 1].id;
    while (logBox.childElementCount > LOG_LINES) logBox.firstElementChild.remove();
    if (atBottom) logBox.scrollTop = logBox.scrollHeight;
  };
  api.get(`/api/logs?task_id=${encodeURIComponent(taskId)}&limit=${LOG_LINES}`).then((entries) => {
    logBox.replaceChildren();
    if (!entries.length) logBox.append(h('div', { class: 'console-empty' }, 'Nothing logged yet. Start the task to see what it does.'));
    appendLogs(entries);
    logBox.scrollTop = logBox.scrollHeight;
  }).catch((err) => {
    logBox.replaceChildren(h('div', { class: 'console-empty' }, err.message));
  });

  drawer.el.append(header, actions, h('div', { class: 'drawer-body' }, stats, errorBox, logSection, settings));

  // --- updates --------------------------------------------------------------------------
  let settingsKey = '';
  function render(task) {
    setText(nameEl, task.name);
    // The automatic name already contains the target; only repeat it under a custom name.
    setText(targetEl, task.target && !task.name.includes(task.target) ? task.target : '');
    targetEl.hidden = !targetEl.textContent;
    setRelTime(createdEl, task.created_at, 'recently');
    const running = Boolean(task.running);
    if (toggleBtn.dataset.running !== String(running)) {
      toggleBtn.dataset.running = String(running);
      toggleBtn.className = running ? 'btn' : 'btn btn-primary';
      toggleBtn.replaceChildren(icon(running ? 'stop' : 'play', { size: 14 }), running ? 'Stop' : 'Start');
    }
    setStatusPill(pill, task.status);
    setText(statusText, task.status_text || (task.status === 'idle' ? (task.started_at ? 'Stopped' : 'Not started yet') : ''));
    setText(checksEl, fmtNumber(task.checks));
    setText(alertsEl, fmtNumber(task.alerts));
    setText(errorsEl, fmtNumber(task.errors));
    errorsEl.classList.toggle('is-bad', task.errors > 0);
    setText(latencyEl, task.latency_ms != null ? `${fmtNumber(task.latency_ms)} ms` : '—');
    setRelTime(lastCheck, task.last_check);
    setRelTime(started, task.running ? task.started_at : null);
    errorBox.hidden = !task.last_error;
    if (errorMsg.dataset.text !== (task.last_error || '')) {
      errorMsg.dataset.text = task.last_error || '';
      replaceContent(errorMsg, breakable(task.last_error));
    }
    setRelTime(errorTime, task.last_error_at, 'recently');

    const key = JSON.stringify([task.config, task.delay_ms, task.proxy_list_id, task.webhook_url, store.proxyList(task.proxy_list_id)?.name]);
    if (key !== settingsKey) {
      settingsKey = key;
      settingsList.replaceChildren(...settingsRows(task));
    }
  }
  render(initial);

  const unsubscribe = [
    store.on('tasks', ({ changed, removed }) => {
      if (removed?.includes(taskId)) drawer.close();
      else if (changed?.includes(taskId) && current()) render(current());
    }),
    store.on('proxies', () => current() && render(current())),
    store.on('logs', ({ added }) => appendLogs(added)),
    store.on('reset', () => (current() ? render(current()) : drawer.close())),
  ];
  drawer.onClose = () => unsubscribe.forEach((off) => off());
  return drawer;
}

/** The task's settings as label/value rows, using the type's field labels. */
function settingsRows(task) {
  const type = store.type(task.type);
  const rows = [];
  const row = (label, value, mono = false) => {
    rows.push(h('dt', null, label), h('dd', { class: mono ? 'mono' : null }, typeof value === 'string' ? breakable(value) : value));
  };
  for (const field of type?.fields || []) {
    const value = task.config?.[field.key];
    if (field.kind === 'toggle') row(field.label, h('span', { class: ['bool', value ? 'is-on' : 'is-off'] }, value ? 'On' : 'Off'));
    else if (field.kind === 'password') row(field.label, value ? '••••••••' : '—');
    else if (field.kind === 'select') row(field.label, field.options?.find((o) => o.value === value)?.label ?? String(value ?? '—'));
    else row(field.label, value === '' || value == null ? '—' : String(value), field.kind === 'keywords' || field.kind === 'url');
  }
  const plist = store.proxyList(task.proxy_list_id);
  row('Check every', fmtDuration(task.delay_ms));
  row('Proxies', plist ? `${plist.name} · ${plural(plist.count, 'proxy', 'proxies')}` : 'None (your IP)');
  row('Discord webhook', task.webhook_url ? 'Custom for this task' : 'Default');
  return rows;
}
