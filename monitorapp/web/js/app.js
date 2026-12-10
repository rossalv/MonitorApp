// MonitorApp UI entry point: builds the shell, keeps the store live and routes
// between pages (#/tasks, #/activity, #/proxies, #/logs, #/settings).

import { api, connectEvents } from './api.js';
import { ALERT_LIMIT, store } from './store.js';
import { h, hasOpenLayer, initUi, toast } from './ui.js';
import { logoMark } from './icons.js';
import { applyTheme } from './theme.js';
import { desktopNotify, playChime } from './notify.js';
import { NAV, createSidebar } from './sidebar.js';
import { createTasksView } from './views/tasks.js';
import { createActivityView } from './views/activity.js';
import { createProxiesView } from './views/proxies.js';
import { createLogsView } from './views/logs.js';
import { createSettingsView } from './views/settings.js';
import { openTaskEditor } from './views/task-editor.js';

const views = new Map();
const scrollPositions = new Map();
let activeRoute = null;
let main = null;
let sidebar = null;
let closeEvents = null;

const factories = {
  tasks: () => createTasksView(),
  activity: () => createActivityView({ isActive: () => activeRoute === 'activity' && !document.hidden }),
  proxies: () => createProxiesView(),
  logs: () => createLogsView(),
  settings: () => createSettingsView({ onQuit: showStopped }),
};

function currentRoute() {
  const name = location.hash.replace(/^#\/?/, '').split(/[/?]/)[0];
  return factories[name] ? name : 'tasks';
}

function route() {
  if (!store.ready) return;
  const name = currentRoute();
  if (name !== activeRoute && activeRoute) scrollPositions.set(activeRoute, main.scrollTop);
  if (!views.has(name)) {
    const view = factories[name]();
    view.el.hidden = true;
    views.set(name, view);
    main.append(view.el);
  }
  for (const [key, view] of views) {
    const on = key === name;
    view.el.hidden = !on;
    view.el.classList.toggle('is-active', on);
  }
  const changed = name !== activeRoute;
  activeRoute = name;
  sidebar.setActive(name);
  main.dataset.route = name;
  document.title = `${NAV.find((n) => n.route === name).label} · MonitorApp`;
  if (changed) main.scrollTop = scrollPositions.get(name) || 0;
  views.get(name).onShow?.();
}

// --- live data ----------------------------------------------------------------------------

/**
 * Every 'hello' (first connect and each reconnect) re-fetches the full state.
 * Events that arrive while that request is in flight are held back and replayed
 * on top of it, so nothing is lost or applied twice.
 */
function startLive() {
  let syncing = false;
  let held = [];

  async function resync() {
    if (syncing) return;
    syncing = true;
    held = [];
    try {
      const [boot, alerts] = await Promise.all([
        api.get('/api/bootstrap'),
        api.get(`/api/alerts?limit=${ALERT_LIMIT}`).catch(() => null), // bootstrap only has the latest 100
      ]);
      applyTheme(boot.settings?.theme || 'system');
      store.load(boot, alerts);
      store.setConnection('live');
      const replay = held;
      held = [];
      syncing = false;
      for (const [name, data] of replay) store.applyEvent(name, data);
    } catch (err) {
      syncing = false;
      store.setConnection('reconnecting');
      setTimeout(resync, 2000);
      if (!store.ready) showBootError(err.message);
    }
  }

  closeEvents = connectEvents({
    onEvent(name, data) {
      if (name === 'hello') {
        resync();
        return;
      }
      if (syncing) held.push([name, data]);
      else if (store.ready) store.applyEvent(name, data);
    },
    onDown() {
      store.setConnection('reconnecting');
    },
  });
  // If the event stream can't open at all, still show the data.
  setTimeout(() => {
    if (!store.ready) resync();
  }, 2500);
}

// A check can send many alerts at once (a restock, a new drop): one chime and one
// notification per burst, not one per alert. A fixed window, so a steady stream of
// alerts can't hold them back forever.
const CHIME_GAP_MS = 1500;
const NOTIFY_WINDOW_MS = 400;
let lastChime = -Infinity;
let pendingNotes = [];
let noteTimer = 0;

function onAlerts({ added }) {
  if (!added.length) return;
  const now = performance.now();
  if (store.settings.sound && now - lastChime > CHIME_GAP_MS) {
    lastChime = now;
    playChime();
  }
  if (store.settings.desktop_notifications) {
    pendingNotes.push(...added);
    if (!noteTimer) noteTimer = setTimeout(flushNotes, NOTIFY_WINDOW_MS);
  }
}

function flushNotes() {
  const batch = pendingNotes;
  pendingNotes = [];
  noteTimer = 0;
  desktopNotify(batch, () => { location.hash = '#/activity'; });
}

// --- screens ------------------------------------------------------------------------------

function bootScreen(message) {
  return h('div', { class: 'boot-screen' }, logoMark(44), h('p', null, message));
}

function showBootError(message) {
  const screen = main?.querySelector('.boot-screen');
  if (screen) screen.replaceChildren(logoMark(44), h('p', null, message), h('p', { class: 'muted' }, 'Retrying…'));
}

function showStopped() {
  store.setConnection('stopped');
  closeEvents?.();
  document.getElementById('app').replaceChildren(h('div', { class: 'stopped-screen' },
    logoMark(52),
    h('h1', null, 'MonitorApp has stopped.'),
    h('p', null, 'You can close this window.')));
  document.title = 'MonitorApp has stopped';
}

// --- keyboard -------------------------------------------------------------------------------

function isTyping(target) {
  return target instanceof HTMLElement && (target.isContentEditable || target.matches('input, textarea, select'));
}

function onShortcut(event) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || !store.ready) return;
  if (isTyping(event.target) || hasOpenLayer()) return;
  if (event.key === 'n' || event.key === 'N') {
    event.preventDefault();
    openTaskEditor();
  } else if (event.key === '/') {
    const view = views.get(activeRoute);
    if (view?.focusSearch) {
      event.preventDefault();
      view.focusSearch();
    }
  }
}

// --- boot ---------------------------------------------------------------------------------

function boot() {
  initUi();
  sidebar = createSidebar();
  main = h('main', { class: 'main', id: 'main' }, bootScreen('Connecting to MonitorApp…'));
  document.getElementById('app').replaceChildren(sidebar.el, main);

  store.on('reset', () => {
    main.querySelector('.boot-screen')?.remove();
    route();
  });
  store.on('alerts', onAlerts);
  store.on('settings', () => applyTheme(store.settings.theme || 'system')); // e.g. changed in another window
  store.on('connection', () => {
    if (store.connection === 'reconnecting' && store.ready) {
      toast('Lost the connection to MonitorApp. Reconnecting…', { type: 'warning', key: 'connection', timeout: 4000 });
    }
  });
  window.addEventListener('hashchange', route);
  document.addEventListener('keydown', onShortcut);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && activeRoute === 'activity') store.markAlertsSeen();
  });
  startLive();
}

boot();
