// Tasks page: stats, Discord setup, toolbar and the live task list.
// Rows are created once per task and patched in place on every update.

import { api } from '../api.js';
import { ALERT_LIMIT, store } from '../store.js';
import {
  emptyState, h, iconButton, pageHeader, PHONE_QUERY, relTime, setLabel, setRelTime, setStatusPill, setText, setTip, statusPill,
  toast, typeBadge, withBusy,
} from '../ui.js';
import { fmtDuration, fmtNumber, isToday, plural, safeColor } from '../format.js';
import { icon } from '../icons.js';
import { art } from '../art.js';
import { bulkAction, deleteTask, duplicateTask, toggleTask } from './task-actions.js';
import { openTaskEditor } from './task-editor.js';
import { openTaskDrawer } from './task-drawer.js';

const SETUP_DISMISSED_KEY = 'monitorapp.discordSetupDismissed';

export function createTasksView() {
  const filters = { query: '', type: 'all' };
  const selected = new Set();
  const rows = new Map(); // task id -> row refs

  // --- header -------------------------------------------------------------------------
  const newButton = h('button', { type: 'button', class: 'btn btn-primary', onclick: () => openTaskEditor() },
    icon('plus'), 'New task', h('kbd', { class: 'kbd-on-primary' }, 'N'));
  const header = pageHeader('Tasks', 'Each task watches one store and pings you the moment something changes.', newButton);

  const stats = createStats();
  const setup = createDiscordSetup();
  const discordBanner = createDiscordBanner();

  // --- toolbar ------------------------------------------------------------------------
  const search = h('input', { type: 'search', class: 'input', placeholder: 'Search tasks', 'aria-label': 'Search tasks',
    dataset: { search: '' }, autocomplete: 'off', spellcheck: 'false' });
  search.addEventListener('input', () => {
    filters.query = search.value.trim().toLowerCase();
    applyFilters();
  });
  const chips = h('div', { class: 'chip-group', role: 'group', 'aria-label': 'Filter by store type' });
  const startAll = h('button', { type: 'button', class: 'btn btn-sm' }, icon('play', { size: 13 }), 'Start all');
  const stopAll = h('button', { type: 'button', class: 'btn btn-sm' }, icon('stop', { size: 13 }), 'Stop all');
  startAll.addEventListener('click', () => withBusy(startAll, () => bulkAction('start')));
  stopAll.addEventListener('click', () => withBusy(stopAll, () => bulkAction('stop')));
  const globalActions = h('div', { class: 'toolbar-group' }, startAll, stopAll);

  // Phones have no checkbox column: "Select" turns taps on tasks into selecting them.
  let selectMode = false;
  const selectBtn = h('button', { type: 'button', class: 'btn btn-sm select-toggle', onclick: () => setSelectMode(true) },
    icon('list-checks', { size: 14 }), 'Select');
  globalActions.append(selectBtn);
  const selectedCount = h('span', { class: 'bulk-count' });
  const selectAllBtn = h('button', { type: 'button', class: 'btn btn-sm select-all-btn', onclick: toggleSelectAll });
  const bulkButtons = [
    h('button', { type: 'button', class: 'btn btn-sm', onclick: (e) => runBulk(e.currentTarget, 'start') }, icon('play', { size: 13 }), 'Start'),
    h('button', { type: 'button', class: 'btn btn-sm', onclick: (e) => runBulk(e.currentTarget, 'stop') }, icon('stop', { size: 13 }), 'Stop'),
    h('button', { type: 'button', class: 'btn btn-sm btn-danger-soft', onclick: (e) => runBulk(e.currentTarget, 'delete') }, icon('trash', { size: 13 }), 'Delete'),
  ];
  const bulkBar = h('div', { class: 'toolbar-group bulk-bar', role: 'toolbar', 'aria-label': 'Selected tasks' },
    h('div', { class: 'bulk-head' }, selectedCount, selectAllBtn),
    h('div', { class: 'bulk-actions' }, bulkButtons,
      iconButton('x', 'Clear selection', () => {
        selected.clear();
        setSelectMode(false);
        refreshSelection();
      }, { className: 'icon-btn-sm bulk-close' })));
  const toolbar = h('div', { class: 'toolbar' },
    h('div', { class: 'search-box' }, icon('search', { size: 15 }), search),
    chips,
    h('div', { class: 'toolbar-spacer' }),
    globalActions, bulkBar);

  function setSelectMode(on) {
    selectMode = on;
    el.classList.toggle('is-selecting', on);
    if (!on) selected.clear();
    refreshSelection();
  }

  function toggleSelectAll() {
    const visibleIds = [...rows].filter(([, r]) => !r.el.hidden).map(([id]) => id);
    const all = visibleIds.length > 0 && visibleIds.every((id) => selected.has(id));
    for (const id of visibleIds) {
      if (all) selected.delete(id);
      else selected.add(id);
    }
    refreshSelection();
  }

  async function runBulk(button, action) {
    const ids = [...selected];
    const done = await withBusy(button, () => bulkAction(action, ids));
    if (done && action === 'delete') {
      selected.clear();
      setSelectMode(false);
    }
  }

  // --- table --------------------------------------------------------------------------
  const selectAll = h('input', { type: 'checkbox', class: 'checkbox', 'aria-label': 'Select all visible tasks' });
  selectAll.addEventListener('change', () => {
    for (const [id, refs] of rows) {
      if (refs.el.hidden) continue;
      if (selectAll.checked) selected.add(id);
      else selected.delete(id);
    }
    refreshSelection();
  });
  const head = h('div', { class: 'task-head task-grid', role: 'row' },
    h('label', { class: 'cell cell-check' }, selectAll),
    h('div', { class: 'cell' }, 'Task'),
    h('div', { class: 'cell' }, 'Status'),
    h('div', { class: 'cell col-proxy' }, 'Proxies'),
    h('div', { class: 'cell col-delay' }, 'Interval'),
    h('div', { class: 'cell col-last' }, 'Last check'),
    h('div', { class: 'cell col-alerts' }, 'Alerts'),
    h('div', { class: 'cell cell-actions' }, h('span', { class: 'visually-hidden' }, 'Actions')));
  const body = h('div', { class: 'task-body', role: 'rowgroup' });
  const table = h('div', { class: 'task-table', role: 'table', 'aria-label': 'Tasks' }, head, body);
  const noMatches = h('div', { class: 'no-matches', hidden: true },
    icon('search', { size: 18 }), h('span', null, 'No tasks match your filters.'),
    h('button', { type: 'button', class: 'link-btn', onclick: clearFilters }, 'Clear filters'));
  const empty = emptyState({
    art: art('tasks'),
    title: 'Add your first monitor',
    text: 'Pick a store, paste its link and MonitorApp checks it around the clock. New products and restocks land in Discord within seconds.',
    actions: [h('button', { type: 'button', class: 'btn btn-primary btn-lg', onclick: () => openTaskEditor() }, icon('plus'), 'New task')],
  });
  const listArea = h('div', { class: 'task-area' }, table, noMatches);

  const el = h('section', { class: 'page page-tasks', 'aria-label': 'Tasks' },
    header, discordBanner.el, stats.el, setup.el, toolbar, listArea, empty);

  // Clicks and keys on rows are handled once, here.
  body.addEventListener('click', (event) => {
    const row = event.target.closest('.task-row');
    if (!row) return;
    const task = store.tasks.get(row.dataset.id);
    if (!task) return;
    const action = event.target.closest('[data-action]')?.dataset.action;
    if (event.target.closest('.cell-check')) return; // checkbox handles itself
    if (selectMode && PHONE_QUERY.matches) { // a tap selects, or unselects
      if (selected.has(task.id)) selected.delete(task.id);
      else selected.add(task.id);
      refreshSelection();
      return;
    }
    if (action === 'toggle') toggleTask(task);
    else if (action === 'edit') openTaskEditor({ task });
    else if (action === 'duplicate') { if (event.detail <= 1) duplicateTask(task); } // a double-click makes one copy
    else if (action === 'delete') deleteTask(task);
    else if (!event.target.closest('button, a, input')) openTaskDrawer(task.id);
  });
  body.addEventListener('change', (event) => {
    if (!event.target.matches('.cell-check input')) return;
    const id = event.target.closest('.task-row').dataset.id;
    if (event.target.checked) selected.add(id);
    else selected.delete(id);
    refreshSelection();
  });
  body.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || !event.target.classList.contains('task-row')) return;
    event.preventDefault();
    openTaskDrawer(event.target.dataset.id);
  });

  // --- rendering ------------------------------------------------------------------------
  function createRow(task) {
    const refs = {
      check: h('input', { type: 'checkbox', class: 'checkbox' }),
      // Their tooltips show only while the text is cut off (narrow windows cut more).
      name: h('div', { class: 'task-name', dataset: { tipWhen: 'truncated' } }),
      target: h('div', { class: 'task-target', dataset: { tipWhen: 'truncated' } }),
      pill: statusPill(task.status),
      statusText: h('div', { class: 'task-status-text', dataset: { tipWhen: 'truncated' } }),
      proxy: h('div', { class: 'proxy-cell' }),
      delay: h('div', { class: 'num muted-2' }),
      last: relTime(null, 'muted-2'),
      alerts: h('span', { class: 'alerts-num' }),
      alertsCell: h('div', { class: 'num alerts-count' }),
      toggle: h('button', { type: 'button', class: 'icon-btn btn-toggle', dataset: { action: 'toggle' } }),
      state: {},
    };
    refs.el = h('div', { class: 'task-row task-grid', role: 'row', tabindex: '0', dataset: { id: task.id } },
      h('label', { class: 'cell cell-check' }, refs.check),
      h('div', { class: 'cell cell-task' }, typeBadge(task), h('div', { class: 'task-text' }, refs.name, refs.target)),
      h('div', { class: 'cell cell-status' }, refs.pill, refs.statusText),
      h('div', { class: 'cell col-proxy' }, refs.proxy),
      h('div', { class: 'cell col-delay' }, refs.delay),
      h('div', { class: 'cell col-last' }, h('span', { class: 'phone-label' }, 'Last check '), refs.last),
      h('div', { class: 'cell col-alerts' }, refs.alertsCell),
      h('div', { class: 'cell cell-actions' },
        refs.toggle,
        actionButton('edit', 'Edit'),
        actionButton('copy', 'Duplicate', 'duplicate'),
        actionButton('trash', 'Delete', 'delete', 'icon-btn-danger')));
    refs.alertsCell.append(h('span', { class: 'phone-label' }, icon('bell', { size: 13 })), refs.alerts);
    rows.set(task.id, refs);
    updateRow(refs, task);
    return refs;
  }

  function updateRow(refs, task) {
    setText(refs.name, task.name);
    setTip(refs.name, task.name);
    const target = subtitle(task);
    setText(refs.target, target);
    setTip(refs.target, target);
    refs.check.setAttribute('aria-label', `Select ${task.name}`);
    refs.el.setAttribute('aria-label', task.name);

    setStatusPill(refs.pill, task.status);
    const isError = task.status === 'error';
    setTip(refs.pill, isError || isRetrying(task) ? task.last_error : '');
    const line = statusLine(task);
    setText(refs.statusText, line);
    refs.statusText.classList.toggle('is-error', isError);
    setTip(refs.statusText, line);
    refs.el.classList.toggle('is-error', isError);

    const plist = store.proxyList(task.proxy_list_id);
    const proxyKey = plist ? `${plist.name}|${plist.count}` : '';
    if (refs.state.proxy !== proxyKey) {
      refs.state.proxy = proxyKey;
      refs.proxy.replaceChildren(plist
        ? h('span', { class: 'chip-static', 'data-tip': `${plist.name}: ${plural(plist.count, 'proxy', 'proxies')}` },
          icon('shield', { size: 13 }), h('span', { class: 'chip-text' }, plist.name), h('span', { class: 'chip-count' }, fmtNumber(plist.count)))
        : h('span', { class: 'muted-3' }, 'Your IP'));
    }
    setText(refs.delay, `every ${fmtDuration(task.delay_ms)}`);
    setRelTime(refs.last, task.last_check, 'Never');
    setText(refs.alerts, fmtNumber(task.alerts));
    refs.alertsCell.classList.toggle('has-alerts', task.alerts > 0);
    refs.alertsCell.setAttribute('aria-label', plural(task.alerts, 'alert'));

    const running = Boolean(task.running);
    if (refs.state.running !== running) {
      refs.state.running = running;
      refs.toggle.replaceChildren(icon(running ? 'stop' : 'play', { size: 15 }));
      refs.toggle.classList.toggle('is-running', running);
      setLabel(refs.toggle, running ? 'Stop' : 'Start');
    }
  }

  function render(changedIds = null) {
    const tasks = store.orderedTasks();
    const ids = new Set(tasks.map((t) => t.id));
    for (const [id, refs] of rows) {
      if (!ids.has(id)) {
        refs.el.remove();
        rows.delete(id);
        selected.delete(id);
      }
    }
    for (const task of tasks) {
      const refs = rows.get(task.id);
      if (!refs) createRow(task);
      else if (!changedIds || changedIds.includes(task.id)) updateRow(refs, task);
    }
    // Put rows in order, moving only the ones that are out of place.
    let expected = body.firstElementChild;
    for (const task of tasks) {
      const rowEl = rows.get(task.id).el;
      if (rowEl === expected) expected = expected.nextElementSibling;
      else body.insertBefore(rowEl, expected);
    }
    renderChips();
    applyFilters();
    stats.update();
  }

  function renderChips() {
    const counts = new Map();
    for (const task of store.tasks.values()) counts.set(task.type, (counts.get(task.type) || 0) + 1);
    const key = JSON.stringify([...counts]) + filters.type;
    if (chips.dataset.key === key) return;
    chips.dataset.key = key;
    if (filters.type !== 'all' && !counts.has(filters.type)) filters.type = 'all';
    const chip = (value, label, count, color = null) => h('button', {
      type: 'button', class: 'chip', 'aria-pressed': String(filters.type === value), style: color ? { '--c': color } : null,
      onclick: () => {
        filters.type = value;
        chips.dataset.key = '';
        renderChips();
        applyFilters();
      },
    }, color ? h('span', { class: 'chip-dot' }) : null, label, h('span', { class: 'chip-count' }, fmtNumber(count)));
    const types = (store.meta.monitor_types || []).filter((t) => counts.has(t.type));
    const unknown = [...counts.keys()].filter((t) => !store.type(t));
    chips.replaceChildren(
      chip('all', 'All', store.tasks.size),
      ...types.map((t) => chip(t.type, t.name, counts.get(t.type), safeColor(t.color))),
      ...unknown.map((t) => chip(t, t, counts.get(t))));
    chips.hidden = counts.size < 2; // a single type needs no filter
  }

  function matches(task) {
    if (filters.type !== 'all' && task.type !== filters.type) return false;
    if (!filters.query) return true;
    return [task.name, task.target, task.type_name, task.status_text].some((v) => String(v || '').toLowerCase().includes(filters.query));
  }

  function applyFilters() {
    let visible = 0;
    for (const [id, refs] of rows) {
      const show = matches(store.tasks.get(id));
      if (refs.el.hidden === show) refs.el.hidden = !show;
      if (show) visible += 1;
    }
    const hasTasks = rows.size > 0;
    empty.hidden = hasTasks;
    listArea.hidden = !hasTasks;
    toolbar.hidden = !hasTasks;
    table.hidden = hasTasks && visible === 0;
    noMatches.hidden = !(hasTasks && visible === 0);
    refreshSelection();
  }

  function clearFilters() {
    filters.query = '';
    filters.type = 'all';
    search.value = '';
    chips.dataset.key = '';
    renderChips();
    applyFilters();
  }

  function refreshSelection() {
    for (const [id, refs] of rows) {
      const on = selected.has(id);
      if (refs.check.checked !== on) refs.check.checked = on;
      refs.el.classList.toggle('is-selected', on);
    }
    const visibleIds = [...rows].filter(([, r]) => !r.el.hidden).map(([id]) => id);
    const selectedVisible = visibleIds.filter((id) => selected.has(id)).length;
    selectAll.checked = visibleIds.length > 0 && selectedVisible === visibleIds.length;
    selectAll.indeterminate = selectedVisible > 0 && selectedVisible < visibleIds.length;
    const n = selected.size;
    bulkBar.hidden = n === 0 && !selectMode;
    globalActions.hidden = n > 0 || selectMode;
    setText(selectedCount, n || !selectMode ? `${plural(n, 'task')} selected` : 'Tap tasks to select them');
    for (const button of bulkButtons) button.disabled = n === 0;
    const allVisible = visibleIds.length > 0 && selectedVisible === visibleIds.length;
    setText(selectAllBtn, allVisible ? 'Select none' : 'Select all');
    const tasks = store.orderedTasks();
    startAll.disabled = tasks.every((t) => t.running);
    stopAll.disabled = !tasks.some((t) => t.running);
  }

  store.on('reset', () => render());
  store.on('tasks', ({ changed }) => render(changed || null));
  store.on('proxies', () => render());
  store.on('alerts', () => stats.update());
  store.on('alerts-cleared', () => stats.update());
  store.on('settings', () => setup.update());
  store.on('discord-health', () => {
    discordBanner.update();
    stats.update();
  });
  render();
  setup.update();
  discordBanner.update();

  return {
    el,
    focusSearch: () => search.focus(),
  };
}

function actionButton(iconName, label, action = iconName, className = '') {
  const button = h('button', { type: 'button', class: ['icon-btn', className], dataset: { action } }, icon(iconName, { size: 15 }));
  setLabel(button, label);
  return button;
}

/**
 * The muted line under a task's name: its target (unless the name already says it)
 * and what it watches for: the keywords, or for types without them (Website) the
 * main choices and text of its form, e.g. "Text appears · “Add to cart”".
 */
function subtitle(task) {
  const parts = [];
  if (task.target && !task.name.includes(task.target)) parts.push(task.target);
  else if (!task.name.includes(task.type_name)) parts.push(task.type_name);
  parts.push(...watchSummary(task));
  return parts.join(' · ') || task.type_name;
}

function watchSummary(task) {
  const fields = store.type(task.type)?.fields || [];
  const config = task.config || {};
  const keywordField = fields.find((f) => f.kind === 'keywords');
  if (keywordField) return [String(config[keywordField.key] ?? '').trim() || 'All products'];
  const out = [];
  for (const field of fields) {
    if (field.advanced) continue;
    const value = config[field.key];
    if (field.kind === 'select') {
      const option = (field.options || []).find((o) => String(o.value) === String(value));
      if (option) out.push(option.label);
      // "Page changes" ignores the text to look for, so don't show a leftover one.
      if (value === 'changes') break;
    } else if (field.kind === 'text' && String(value ?? '').trim()) {
      out.push(`“${String(value).trim()}”`);
    }
  }
  return out;
}

/** A check failed since the last good one, but not often enough yet to count as an error. */
function isRetrying(task) {
  return (task.status === 'starting' || task.status === 'running') && Boolean(task.last_error)
    && (task.last_error_at || 0) > (task.last_check || 0);
}

/** The muted line under the status pill. */
function statusLine(task) {
  if (task.status === 'error') return task.last_error || 'Something went wrong';
  if (isRetrying(task)) return `Retrying · ${task.last_error}`;
  if (task.status === 'starting') return task.status_text || 'Connecting…';
  if (task.status === 'stopping') return 'Finishing the current check…';
  if (task.status === 'running') return task.status_text || `${plural(task.checks, 'check')} so far`;
  return task.started_at ? 'Stopped' : 'Not started yet';
}

// --- stat cards ---------------------------------------------------------------------------

function createStats() {
  const card = (label, iconName, tone) => {
    const value = h('div', { class: 'stat-value' });
    const sub = h('div', { class: 'stat-sub' });
    const el = h('div', { class: ['stat-card', `tone-${tone}`] },
      h('div', { class: 'stat-top' }, h('span', { class: 'stat-icon' }, icon(iconName, { size: 15 })), h('span', { class: 'stat-label' }, label)),
      value, sub);
    return { el, value, sub };
  };
  const running = card('Running', 'play', 'green');
  const runningBar = h('span', { class: 'meter-fill' });
  running.el.append(h('div', { class: 'meter' }, runningBar));
  const alerts = card('Alerts today', 'bell', 'accent');
  const lastAlert = relTime(null);
  const checks = card('Checks', 'pulse', 'blue');
  const issues = card('Issues', 'alert-triangle', 'red');
  const el = h('div', { class: 'stats' }, running.el, alerts.el, checks.el, issues.el);

  function update() {
    const tasks = [...store.tasks.values()];
    const total = tasks.length;
    const active = tasks.filter((t) => t.running).length;
    // A wall of zeros adds nothing before the first task exists.
    el.hidden = total === 0;
    running.value.replaceChildren(fmtNumber(active), h('span', { class: 'stat-of' }, ` of ${fmtNumber(total)}`));
    setText(running.sub, total ? (active ? `${plural(active, 'task')} watching stores` : 'All tasks are stopped') : 'No tasks yet');
    runningBar.style.width = `${total ? (active / total) * 100 : 0}%`;

    // Only the latest ALERT_LIMIT alerts are kept: if all of them are from today, there were more.
    const today = store.alerts.filter((a) => isToday(a.ts)).length;
    const oldest = store.alerts[store.alerts.length - 1];
    const capped = store.alerts.length >= ALERT_LIMIT && Boolean(oldest) && isToday(oldest.ts);
    setText(alerts.value, capped ? `${fmtNumber(today)}+` : fmtNumber(today));
    setTip(alerts.value, capped ? `Only the latest ${fmtNumber(ALERT_LIMIT)} alerts are kept` : '');
    if (store.alerts.length) {
      setRelTime(lastAlert, store.alerts[0].ts);
      if (!alerts.sub.contains(lastAlert)) alerts.sub.replaceChildren('Last one ', lastAlert);
    } else {
      alerts.sub.replaceChildren('None yet');
    }

    setText(checks.value, fmtNumber(tasks.reduce((sum, t) => sum + (t.checks || 0), 0)));
    setText(checks.sub, 'Since MonitorApp started');

    const failing = tasks.filter((t) => t.status === 'error').length;
    const discordDown = store.discordFailing();
    const bad = failing + (discordDown ? 1 : 0);
    setText(issues.value, fmtNumber(bad));
    issues.el.classList.toggle('is-alarm', bad > 0);
    const notes = []; // [short, long]: both problems at once only fit in short words
    if (failing) notes.push([`${plural(failing, 'task')} failing`, `${plural(failing, 'task')} ${failing === 1 ? 'keeps' : 'keep'} failing`]);
    if (discordDown) notes.push(['Discord alerts failing', 'Discord isn’t receiving alerts']);
    const both = notes.length > 1;
    setText(issues.sub, notes.map(([short, long]) => (both ? short : long)).join(' · ') || 'Everything looks good');
    setTip(issues.sub, both ? notes.map(([, long]) => long).join(' · ') : '');
  }
  return { el, update };
}

// --- "Discord isn't receiving alerts" banner ---------------------------------------------

function createDiscordBanner() {
  const reason = h('span');
  const el = h('div', { class: 'issue-banner', role: 'alert', hidden: true },
    icon('alert-triangle', { size: 18 }),
    h('div', { class: 'issue-banner-text' },
      h('strong', null, 'Discord isn’t receiving alerts', reason),
      h('span', null, 'They still show in Activity. Check the webhook in Settings and send a test.')),
    h('a', { class: 'btn btn-sm', href: '#/settings' }, 'Fix it in Settings'));
  function update() {
    const failing = store.discordFailing();
    el.hidden = !failing;
    setText(reason, failing && store.discordHealth.error ? `: ${store.discordHealth.error}` : '');
  }
  return { el, update };
}

// --- "Connect Discord" setup card ---------------------------------------------------------

function createDiscordSetup() {
  const input = h('input', { id: 'setup-webhook', class: 'input', spellcheck: 'false', autocomplete: 'off', inputmode: 'url',
    placeholder: 'https://discord.com/api/webhooks/…', 'aria-label': 'Discord webhook URL' });
  const result = h('div', { class: 'inline-result is-bad', 'aria-live': 'polite', hidden: true });
  const saveBtn = h('button', { type: 'submit', class: 'btn btn-primary' }, icon('send', { size: 14 }), 'Test & save');
  const form = h('form', { class: 'setup-form', novalidate: true }, input, saveBtn);
  const dismiss = iconButton('x', 'Hide for now', () => {
    sessionStorage.setItem(SETUP_DISMISSED_KEY, '1');
    update();
  }, { className: 'setup-dismiss' });
  const el = h('section', { class: 'setup-card' },
    h('div', { class: 'setup-icon' }, icon('discord', { size: 24 })),
    h('div', { class: 'setup-body' },
      h('h2', { class: 'setup-title' }, 'Connect Discord'),
      h('p', { class: 'setup-text' },
        'Paste a webhook URL so alerts land in your server. To get one in Discord: ',
        h('strong', null, 'Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL'),
        '. MonitorApp sends a test message and saves the webhook once Discord takes it.'),
      form, result),
    dismiss);

  const showError = (message) => {
    result.hidden = false;
    result.replaceChildren(icon('alert-circle', { size: 15 }), h('span', null, message));
  };
  // Test first and save only what works: "connected" has to be true.
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    withBusy(saveBtn, async () => {
      const url = input.value.trim();
      if (!url) {
        showError('Paste your webhook URL first.');
        input.focus();
        return;
      }
      try {
        const res = await api.post('/api/webhook/test', { url });
        if (!res.ok) {
          showError(`The test message didn’t go through, so the webhook wasn’t saved: ${res.message}`);
          return;
        }
        result.hidden = true;
        store.setSettings(await api.put('/api/settings', { webhook_url: url })); // hides this card
        toast(`Test message sent and webhook saved. Alerts now go to your Discord channel.${res.warning ? ` ${res.warning}` : ''}`,
          { title: 'Discord connected', type: res.warning ? 'warning' : 'success', timeout: 6000 });
      } catch (err) {
        showError(err.message);
      }
    });
  });

  function update() {
    el.hidden = Boolean(store.settings.webhook_url) || sessionStorage.getItem(SETUP_DISMISSED_KEY) === '1';
  }
  return { el, update };
}
