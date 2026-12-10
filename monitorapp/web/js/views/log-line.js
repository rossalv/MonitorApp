// One console line, shared by the Logs page and the task drawer.

import { h } from '../ui.js';
import { fmtClock, fmtDateTime, safeColor } from '../format.js';
import { store } from '../store.js';

const LEVEL_LABELS = { info: 'INFO', warning: 'WARN', error: 'ERROR', alert: 'ALERT' };

export function logLine(entry, { showTask = true } = {}) {
  const level = LEVEL_LABELS[entry.level] ? entry.level : 'info';
  const task = entry.task_id ? store.tasks.get(entry.task_id) : null;
  return h('div', { class: ['log-line', `lvl-${level}`], dataset: { id: entry.id } },
    h('time', { class: 'log-time', 'data-tip': fmtDateTime(entry.ts) }, fmtClock(entry.ts)),
    h('span', { class: 'log-level' }, LEVEL_LABELS[level]),
    showTask ? h('span', {
      class: ['log-task', !entry.task_id && 'is-app'],
      style: task ? { '--c': safeColor(task.color) } : null,
      'data-tip': entry.task_name && entry.task_name.length > 22 ? entry.task_name : null,
    }, entry.task_id ? (entry.task_name || 'Task') : 'MonitorApp') : null,
    h('span', { class: 'log-msg' }, entry.msg));
}
