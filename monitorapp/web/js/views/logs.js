// Logs page: a live console with level / task / text filters.

import { api } from '../api.js';
import { store } from '../store.js';
import { emptyState, h, pageHeader, replaceContent, toast } from '../ui.js';
import { fmtNumber } from '../format.js';
import { icon } from '../icons.js';
import { art } from '../art.js';
import { logLine } from './log-line.js';

const MAX_LINES = 1500; // the DOM never holds more than this many lines
const LEVELS = [
  { value: 'info', label: 'Info' },
  { value: 'warning', label: 'Warnings' },
  { value: 'error', label: 'Errors' },
  { value: 'alert', label: 'Alerts' },
];
const LEVEL_VALUES = new Set(LEVELS.map((l) => l.value));
const APP_ONLY = '__app__'; // task filter value for app-wide messages

export function createLogsView() {
  const filters = { levels: new Set(LEVELS.map((l) => l.value)), task: 'all', query: '' };
  let paused = false;

  const pauseBtn = h('button', { type: 'button', class: 'btn' });
  const clearBtn = h('button', { type: 'button', class: 'btn' }, icon('trash', { size: 14 }), 'Clear');
  const header = pageHeader('Logs', 'What every task is doing, live. Newest at the bottom.', pauseBtn, clearBtn);

  const search = h('input', { type: 'search', class: 'input', placeholder: 'Search logs', 'aria-label': 'Search logs',
    dataset: { search: '' }, autocomplete: 'off', spellcheck: 'false' });
  search.addEventListener('input', () => {
    filters.query = search.value.trim().toLowerCase();
    rebuild();
  });
  const levelChips = h('div', { class: 'chip-group', role: 'group', 'aria-label': 'Filter by level' },
    LEVELS.map((level) => {
      const chip = h('button', { type: 'button', class: `chip level-chip lvl-${level.value}`, 'aria-pressed': 'true' },
        h('span', { class: 'chip-dot' }), level.label);
      chip.addEventListener('click', () => {
        if (filters.levels.has(level.value)) filters.levels.delete(level.value);
        else filters.levels.add(level.value);
        chip.setAttribute('aria-pressed', String(filters.levels.has(level.value)));
        rebuild();
      });
      return chip;
    }));
  const taskSelect = h('select', { class: 'select select-sm', 'aria-label': 'Filter by task' });
  taskSelect.addEventListener('change', () => {
    filters.task = taskSelect.value;
    rebuild();
  });
  const countEl = h('span', { class: 'toolbar-count' });
  const toolbar = h('div', { class: 'toolbar' },
    h('div', { class: 'search-box' }, icon('search', { size: 15 }), search),
    levelChips, h('div', { class: 'toolbar-spacer' }), countEl, taskSelect);

  const consoleEl = h('div', { class: 'console', role: 'log', 'aria-live': 'off', tabindex: '0' });
  const jumpBtn = h('button', { type: 'button', class: 'jump-latest', hidden: true }, icon('arrow-down', { size: 14 }), 'Jump to latest');
  const noMatches = h('div', { class: 'console-empty', hidden: true }, 'No log lines match your filters.');
  const consoleWrap = h('div', { class: 'console-wrap' }, consoleEl, noMatches, jumpBtn);
  const empty = emptyState({ art: art('logs'), title: 'Nothing logged yet', text: 'Start a task and its checks, alerts and errors stream in here.' });
  const el = h('section', { class: 'page page-logs', 'aria-label': 'Logs' }, header, toolbar, consoleWrap, empty);

  const nearBottom = () => consoleEl.scrollHeight - consoleEl.scrollTop - consoleEl.clientHeight < 48;
  const scrollToEnd = () => {
    consoleEl.scrollTop = consoleEl.scrollHeight;
    jumpBtn.hidden = true;
  };
  consoleEl.addEventListener('scroll', () => {
    if (nearBottom()) jumpBtn.hidden = true;
  });
  jumpBtn.addEventListener('click', () => {
    setPaused(false);
    scrollToEnd();
  });

  function setPaused(value) {
    paused = value;
    pauseBtn.replaceChildren(icon(paused ? 'play' : 'pause', { size: 13 }), paused ? 'Resume autoscroll' : 'Pause autoscroll');
    pauseBtn.classList.toggle('is-active', paused);
    if (!paused) scrollToEnd();
  }
  pauseBtn.addEventListener('click', () => setPaused(!paused));
  setPaused(false);

  clearBtn.addEventListener('click', async () => {
    try {
      await api.del('/api/logs');
      store.clearLogs();
      toast('Logs cleared');
    } catch (err) {
      toast(err.message, { type: 'error' });
    }
  });

  function matches(entry) {
    if (!filters.levels.has(LEVEL_VALUES.has(entry.level) ? entry.level : 'info')) return false;
    if (filters.task === APP_ONLY ? entry.task_id : filters.task !== 'all' && entry.task_id !== filters.task) return false;
    if (!filters.query) return true;
    return `${entry.msg} ${entry.task_name || ''}`.toLowerCase().includes(filters.query);
  }

  function rebuild() {
    const lines = store.logs.filter(matches).slice(-MAX_LINES).map((e) => logLine(e));
    consoleEl.replaceChildren(...lines);
    updateState();
    scrollToEnd();
  }

  function append(entries) {
    const fresh = entries.filter(matches);
    if (!fresh.length) return;
    const stick = !paused && nearBottom();
    consoleEl.append(...fresh.map((e) => logLine(e)));
    let extra = consoleEl.childElementCount - MAX_LINES;
    while (extra-- > 0) consoleEl.firstElementChild.remove();
    updateState();
    if (stick) scrollToEnd();
    else if (!nearBottom()) jumpBtn.hidden = false;
  }

  function updateState() {
    const total = store.logs.length;
    const shown = consoleEl.childElementCount;
    empty.hidden = total > 0;
    toolbar.hidden = total === 0;
    consoleWrap.hidden = total === 0;
    noMatches.hidden = shown > 0;
    countEl.textContent = shown === total ? `${fmtNumber(total)} lines` : `${fmtNumber(shown)} of ${fmtNumber(total)} lines`;
  }

  function renderTaskOptions() {
    const tasks = store.orderedTasks();
    const key = tasks.map((t) => `${t.id}:${t.name}`).join('|');
    if (taskSelect.dataset.key === key) return;
    taskSelect.dataset.key = key;
    replaceContent(taskSelect,
      h('option', { value: 'all' }, 'All tasks'),
      h('option', { value: APP_ONLY }, 'MonitorApp only'),
      tasks.map((t) => h('option', { value: t.id }, t.name)));
    const stillThere = filters.task === 'all' || filters.task === APP_ONLY || store.tasks.has(filters.task);
    filters.task = stillThere ? filters.task : 'all';
    taskSelect.value = filters.task;
  }

  store.on('reset', () => {
    renderTaskOptions();
    rebuild();
  });
  store.on('logs', ({ added }) => append(added));
  store.on('logs-cleared', rebuild);
  store.on('tasks', renderTaskOptions); // cheap: only rebuilds when ids or names change
  renderTaskOptions();
  rebuild();

  return {
    el,
    onShow: () => {
      if (!paused) requestAnimationFrame(scrollToEnd);
    },
    focusSearch: () => search.focus(),
  };
}
