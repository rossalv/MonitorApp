// Task actions shared by the task list and the task drawer.

import { api } from '../api.js';
import { store } from '../store.js';
import { confirmDialog, h, toast } from '../ui.js';
import { plural } from '../format.js';

const taskPath = (id) => `/api/tasks/${encodeURIComponent(id)}`;

export async function startTask(task) {
  // Show "Starting" at once; the server's own update follows within half a second.
  store.patchTask(task.id, { running: true, status: 'starting' });
  try {
    await api.post(`${taskPath(task.id)}/start`);
  } catch (err) {
    store.patchTask(task.id, { running: false, status: 'idle' });
    toast(err.message, { type: 'error' });
  }
}

export async function stopTask(task) {
  store.patchTask(task.id, { running: false, status: task.status === 'idle' ? 'idle' : 'stopping' });
  try {
    await api.post(`${taskPath(task.id)}/stop`);
  } catch (err) {
    toast(err.message, { type: 'error' });
  }
}

export function toggleTask(task) {
  return task.running ? stopTask(task) : startTask(task);
}

const duplicating = new Set(); // ids of tasks being copied right now

/** Copy a task. A click while its copy is still being made does nothing (no second copy). */
export async function duplicateTask(task) {
  if (duplicating.has(task.id)) return null;
  duplicating.add(task.id);
  try {
    const view = await api.post(`${taskPath(task.id)}/duplicate`);
    store.upsertTasks([view]);
    toast(`Duplicated as “${view.name}”`);
    return view;
  } catch (err) {
    toast(err.message, { type: 'error' });
    return null;
  } finally {
    duplicating.delete(task.id);
  }
}

/** Make a task forget everything it has seen: its next check is a silent baseline again. */
export async function resetTaskState(task) {
  const ok = await confirmDialog({
    title: 'Reset what this task has seen?',
    message: h('p', { class: 'confirm-message' },
      h('strong', null, task.name), ' forgets every product and page it has seen. Its next check records the store again without sending alerts; after that it alerts on changes as usual.'),
    confirmLabel: 'Reset',
  });
  if (!ok) return false;
  try {
    const view = await api.post(`${taskPath(task.id)}/reset-state`);
    store.upsertTasks([view]);
    toast(view.running ? `“${view.name}” is starting over` : `“${view.name}” starts over when you start it`);
    return true;
  } catch (err) {
    toast(err.message, { type: 'error' });
    return false;
  }
}

export async function deleteTask(task) {
  const ok = await confirmDialog({
    title: 'Delete this task?',
    message: h('p', { class: 'confirm-message' },
      h('strong', null, task.name), ' stops and its settings are removed. Alerts it already sent stay in Activity.'),
    confirmLabel: 'Delete task',
    danger: true,
  });
  if (!ok) return false;
  try {
    await api.del(taskPath(task.id));
    store.removeTasks([task.id]);
    toast(`Deleted “${task.name}”`);
    return true;
  } catch (err) {
    toast(err.message, { type: 'error' });
    return false;
  }
}

/** Start, stop or delete several tasks; no ids means every task. */
export async function bulkAction(action, ids = null) {
  if (action === 'delete') {
    const count = ids ? ids.length : store.tasks.size;
    const ok = await confirmDialog({
      title: `Delete ${plural(count, 'task')}?`,
      message: 'They stop and their settings are removed. Alerts they already sent stay in Activity.',
      confirmLabel: `Delete ${plural(count, 'task')}`,
      danger: true,
    });
    if (!ok) return false;
  }
  try {
    const result = await api.post('/api/tasks/bulk', { action, ids: ids || undefined });
    if (action === 'delete' && ids) store.removeTasks(ids);
    else if (action !== 'delete') {
      // Show it at once (as one task's Start/Stop does); the server's own updates follow shortly.
      for (const task of ids ? ids.map((id) => store.tasks.get(id)).filter(Boolean) : [...store.tasks.values()]) {
        if (action === 'start' && !task.running) store.patchTask(task.id, { running: true, status: 'starting' });
        if (action === 'stop' && task.running) store.patchTask(task.id, { running: false, status: task.status === 'idle' ? 'idle' : 'stopping' });
      }
    }
    const verb = { start: 'Started', stop: 'Stopped', delete: 'Deleted' }[action];
    toast(`${verb} ${plural(result.count, 'task')}`);
    return true;
  } catch (err) {
    toast(err.message, { type: 'error' });
    return false;
  }
}
