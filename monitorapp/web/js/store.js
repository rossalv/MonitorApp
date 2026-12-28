// Client-side state: filled from /api/bootstrap, kept live by the event stream.
// Views subscribe to topics and patch only what changed.
//
// Topics: reset, tasks {changed?, removed?, reordered?}, logs {added}, logs-cleared,
//         alerts {added}, alert-updated {alert}, alerts-cleared, settings, proxies,
//         discord-health, auto-buy, remote, update, connection, unread

const LOG_LIMIT = 1500;
export const ALERT_LIMIT = 300; // the server keeps this many too
const NO_HEALTH = { ok: null, error: '', ts: null };
const NO_AUTO_BUY = { locks: [], error: '' };
const NO_REMOTE = { enabled: false, listening: false, port: null, error: '', addresses: [], devices: [], pairing: { active: false, expires_at: null } };
const LOCAL_CLIENT = { remote: false, device: null };
const SEEN_KEY = 'monitorapp.alertsSeenAt';

function readLocal(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeLocal(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // storage can be disabled; the value just won't survive a reload
  }
}

/** Alert ids restart when the app restarts, so pair them with the timestamp. */
export function alertKey(alert) {
  return `${alert.id}:${alert.ts}`;
}

class Store {
  constructor() {
    this.listeners = new Map();
    this.ready = false;
    this.app = 'MonitorApp';
    this.version = '';
    this.meta = { monitor_types: [], http_backends: {}, impersonate_choices: [] };
    this.types = new Map();
    this.settings = {};
    this.discordHealth = NO_HEALTH; // ok: null = nothing sent yet, false = alerts aren't reaching Discord
    this.autoBuy = NO_AUTO_BUY; // items auto-buy already tried {locks: newest first, error}
    this.remote = NO_REMOTE; // phone access: listener status, addresses, paired devices, pairing
    this.client = LOCAL_CLIENT; // this window: the PC's own dashboard, or a paired phone {remote, device}
    this.update = null; // the in-app updater's status (GET /api/update), null if the server has none
    this.tasks = new Map();
    this.order = [];
    this.proxyLists = [];
    this.alerts = [];
    this.logs = [];
    this.lastLogId = 0;
    this.connection = 'connecting'; // connecting | live | reconnecting | stopped
    this.alertsSeenAt = Number(readLocal(SEEN_KEY)) || 0;
    this.pendingLogs = [];
    this.logFlushTimer = 0;
  }

  // -- subscriptions -------------------------------------------------------------
  on(topic, fn) {
    if (!this.listeners.has(topic)) this.listeners.set(topic, new Set());
    this.listeners.get(topic).add(fn);
    return () => this.listeners.get(topic)?.delete(fn);
  }

  emit(topic, detail = {}) {
    for (const fn of [...(this.listeners.get(topic) || [])]) fn(detail);
  }

  // -- loading -----------------------------------------------------------------
  /** Replace everything with a fresh /api/bootstrap (plus the longer alert list). */
  load(boot, alerts = null) {
    this.app = boot.app || 'MonitorApp';
    this.version = boot.version || '';
    this.meta = boot.meta || this.meta;
    this.types = new Map((this.meta.monitor_types || []).map((t) => [t.type, t]));
    this.settings = boot.settings || {};
    this.discordHealth = boot.discord_health || NO_HEALTH;
    this.autoBuy = { ...NO_AUTO_BUY, ...(boot.auto_buy || {}) };
    this.remote = { ...NO_REMOTE, ...(boot.remote || {}) };
    this.client = { ...LOCAL_CLIENT, ...(boot.client || {}) };
    this.update = boot.update || null;
    this.tasks = new Map((boot.tasks || []).map((t) => [t.id, t]));
    this.order = (boot.tasks || []).map((t) => t.id);
    this.proxyLists = boot.proxy_lists || [];
    this.alerts = (alerts || boot.alerts || []).slice(0, ALERT_LIMIT);
    this.logs = (boot.logs || []).slice(-LOG_LIMIT);
    this.pendingLogs = [];
    this.lastLogId = this.logs.reduce((max, entry) => Math.max(max, entry.id || 0), 0);
    this.ready = true;
    this.emit('reset');
    this.emit('unread');
  }

  setConnection(state) {
    if (this.connection === state || this.connection === 'stopped') return;
    this.connection = state;
    this.emit('connection');
  }

  // -- live events -------------------------------------------------------------
  applyEvent(name, data) {
    switch (name) {
      case 'tasks':
        this.upsertTasks(data);
        break;
      case 'tasks_removed':
        this.removeTasks(data);
        break;
      case 'tasks_reordered':
        this.reorderTasks(data);
        break;
      case 'log':
        this.queueLog(data);
        break;
      case 'alert':
        this.addAlert(data);
        break;
      case 'alert_updated':
        this.updateAlert(data);
        break;
      case 'alerts_cleared':
        this.alerts = [];
        this.emit('alerts-cleared');
        this.emit('unread');
        break;
      case 'settings':
        this.setSettings(data);
        break;
      case 'proxies':
        this.setProxyLists(data);
        break;
      case 'discord_health':
        this.discordHealth = data || NO_HEALTH;
        this.emit('discord-health');
        break;
      case 'auto_buy':
        this.setAutoBuy(data);
        break;
      case 'remote':
        this.setRemote(data);
        break;
      case 'update':
        this.setUpdate(data);
        break;
      default:
        break;
    }
  }

  upsertTasks(views) {
    if (!Array.isArray(views) || !views.length) return;
    for (const task of views) {
      this.tasks.set(task.id, task);
      if (!this.order.includes(task.id)) this.order.push(task.id);
    }
    this.emit('tasks', { changed: views.map((t) => t.id) });
  }

  /** Optimistic local change (e.g. "starting") until the server's update arrives. */
  patchTask(id, patch) {
    const task = this.tasks.get(id);
    if (!task) return;
    this.tasks.set(id, { ...task, ...patch });
    this.emit('tasks', { changed: [id] });
  }

  removeTasks(ids) {
    const gone = (ids || []).filter((id) => this.tasks.has(id));
    if (!gone.length) return;
    for (const id of gone) this.tasks.delete(id);
    this.order = this.order.filter((id) => this.tasks.has(id));
    this.emit('tasks', { removed: gone });
  }

  reorderTasks(ids) {
    // Ids can arrive here before their 'tasks' event (duplicate does that), so keep them.
    const order = [...ids];
    for (const id of this.tasks.keys()) if (!order.includes(id)) order.push(id);
    this.order = order;
    this.emit('tasks', { reordered: true });
  }

  queueLog(entry) {
    if (!entry || entry.id <= this.lastLogId) return; // already in the bootstrap
    this.lastLogId = entry.id;
    this.pendingLogs.push(entry);
    // Logs can arrive in bursts; hand them to the views in small batches.
    if (!this.logFlushTimer) this.logFlushTimer = setTimeout(() => this.flushLogs(), 80);
  }

  flushLogs() {
    this.logFlushTimer = 0;
    const added = this.pendingLogs;
    this.pendingLogs = [];
    if (!added.length) return;
    this.logs.push(...added);
    if (this.logs.length > LOG_LIMIT) this.logs.splice(0, this.logs.length - LOG_LIMIT);
    this.emit('logs', { added });
  }

  clearLogs() {
    this.logs = [];
    this.pendingLogs = [];
    this.emit('logs-cleared');
  }

  addAlert(alert) {
    const key = alertKey(alert);
    if (this.alerts.some((a) => alertKey(a) === key)) return;
    this.alerts.unshift(alert);
    if (this.alerts.length > ALERT_LIMIT) this.alerts.length = ALERT_LIMIT;
    this.emit('alerts', { added: [alert] });
    this.emit('unread');
  }

  /** {id, ...changes}, e.g. its Discord delivery status. Ids are never reused, so the id is enough. */
  updateAlert({ id, ...changes } = {}) {
    const idx = this.alerts.findIndex((a) => a.id === id);
    if (idx === -1) return;
    const alert = { ...this.alerts[idx], ...changes };
    this.alerts[idx] = alert;
    this.emit('alert-updated', { alert });
  }

  /** Discord isn't taking alerts (deleted webhook, wrong URL...): the last delivery finally failed. */
  discordFailing() {
    return this.discordHealth?.ok === false;
  }

  setSettings(settings) {
    this.settings = settings || {};
    this.emit('settings');
  }

  setAutoBuy(status) {
    this.autoBuy = { ...NO_AUTO_BUY, ...(status || {}) };
    this.emit('auto-buy');
  }

  setRemote(remote) {
    this.remote = { ...NO_REMOTE, ...(remote || {}) };
    this.emit('remote');
  }

  setUpdate(update) {
    this.update = update && typeof update === 'object' ? update : null;
    this.emit('update');
  }

  /** This window is a paired phone (the server's remote listener), not the PC's own dashboard. */
  isRemote() {
    return Boolean(this.client.remote);
  }

  setProxyLists(lists) {
    this.proxyLists = lists || [];
    this.emit('proxies');
  }

  // -- unread alerts -----------------------------------------------------------
  unreadCount() {
    let n = 0;
    for (const alert of this.alerts) {
      if (alert.ts > this.alertsSeenAt) n += 1;
      else break; // newest first
    }
    return n;
  }

  markAlertsSeen() {
    const newest = this.alerts[0]?.ts || 0;
    if (newest <= this.alertsSeenAt) return;
    this.alertsSeenAt = newest;
    writeLocal(SEEN_KEY, String(newest));
    this.emit('unread');
  }

  // -- lookups -----------------------------------------------------------------
  orderedTasks() {
    const out = [];
    for (const id of this.order) {
      const task = this.tasks.get(id);
      if (task) out.push(task);
    }
    return out;
  }

  type(typeId) {
    return this.types.get(typeId) || null;
  }

  proxyList(id) {
    return id ? this.proxyLists.find((p) => p.id === id) || null : null;
  }

  /** How many tasks use a proxy list (live, unlike the list's own used_by). */
  proxyUsage(id) {
    let n = 0;
    for (const task of this.tasks.values()) if (task.proxy_list_id === id) n += 1;
    return n;
  }
}

export const store = new Store();
