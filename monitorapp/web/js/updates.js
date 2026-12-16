// The in-app updater, client side: the update status the server sends (store.update),
// the actions (check, install, skip), and what happens around the restart. While the
// new version starts, the page waits for MonitorApp to come back; if it then runs
// another version, the page reloads so the new JS and CSS load; then it says how the
// update went (a toast from last_result, which is cleared once shown).

import { api } from './api.js';
import { store } from './store.js';
import { toast } from './ui.js';

export const BUSY_STATES = ['downloading', 'verifying', 'installing', 'restarting'];
const PHONE_REASON = 'Install updates on the computer running MonitorApp.';

/** The update status as this window should show it (a phone never installs). */
export function updateInfo() {
  const update = store.update;
  if (!update) return null;
  if (store.isRemote() && update.can_install !== false) {
    return { ...update, can_install: false, cannot_install_reason: PHONE_REASON };
  }
  return update;
}

export function installState(update = store.update) {
  return update?.install?.state || 'idle';
}

/** Downloading, checking, installing or restarting right now. */
export function isUpdating(update = store.update) {
  return BUSY_STATES.includes(installState(update)) || restart.waiting;
}

/** A newer version that wasn't skipped: worth the "Update available" indicator. */
export function updateWaiting(update = store.update) {
  return Boolean(update?.available && update.latest?.version && update.skipped !== update.latest.version);
}

// --- actions ------------------------------------------------------------------------------------

async function send(method, path, body) {
  const result = await api[method](path, body);
  if (result && typeof result === 'object' && 'current' in result) store.setUpdate(result);
  return result;
}

export const checkForUpdates = () => send('post', '/api/update/check');
export const installUpdate = (version) => send('post', '/api/update/install', { version });
export const skipVersion = (version) => send('post', '/api/update/skip', { version });
export const unskipVersion = () => send('del', '/api/update/skip');
const dismissResult = () => send('post', '/api/update/dismiss-result').catch(() => {});

// --- the restart --------------------------------------------------------------------------------

const restart = { waiting: false, since: 0 };
let loadedVersion = ''; // the version whose JS and CSS this page runs
let restartToast = null;
let resultToast = null;
let shownResult = '';
let waitingForView = false;

/** {waiting, since}: the server went away to restart into the new version. */
export function restartStatus() {
  return { ...restart };
}

/** True while MonitorApp restarts after an update: losing the connection is expected. */
export function updateRestarting() {
  return restart.waiting;
}

function startWaiting() {
  if (restart.waiting) return;
  restart.waiting = true;
  restart.since = Date.now();
  store.emit('update');
}

function stopWaiting() {
  restartToast?.dismiss();
  restartToast = null;
  if (!restart.waiting) return;
  restart.waiting = false;
  restart.since = 0;
  store.emit('update');
}

function onReset() {
  if (!loadedVersion) loadedVersion = store.version;
  else if (store.version && store.version !== loadedVersion) {
    location.reload(); // the new version's page: new JS and CSS
    return;
  }
  stopWaiting(); // the server is back (an update that didn't take keeps the old version)
  onUpdate();
}

function onUpdate() {
  const update = store.update;
  if (installState(update) === 'restarting') startWaiting();
  showResult(update?.last_result);
}

function onConnection() {
  if (store.connection !== 'reconnecting') return;
  // The "restarting" event may not have made it out before the server stopped.
  if (['installing', 'restarting'].includes(installState())) startWaiting();
  if (restart.waiting && !document.querySelector('.update-dialog')) {
    restartToast = toast('MonitorApp is restarting to finish the update…', { type: 'info', key: 'update-restart', timeout: 120_000 });
  }
}

/** "Updated to 1.2.0", or why it didn't work. Shown once (when the window is in view), then cleared. */
function showResult(result) {
  if (!result || typeof result !== 'object') return;
  const key = JSON.stringify(result);
  if (key === shownResult) return;
  if (document.hidden) {
    if (!waitingForView) {
      waitingForView = true;
      document.addEventListener('visibilitychange', () => {
        waitingForView = false;
        showResult(store.update?.last_result);
      }, { once: true });
    }
    return;
  }
  shownResult = key;
  // A keyed toast that is still up would only be refreshed, keeping its old text: close the
  // last result first (a second update can finish while "Updated to ..." is still showing).
  resultToast?.dismiss();
  if (result.ok) {
    resultToast = toast(`Updated to ${result.to || store.version}`, { type: 'success', key: 'update-result', timeout: 7000 });
  } else {
    const message = result.message || `The update to ${result.to || 'the new version'} didn’t work. Nothing was changed.`;
    resultToast = toast(message, { type: 'error', title: 'Update didn’t work', key: 'update-result', timeout: 15_000 });
  }
  dismissResult();
}

/** Call once, before the first bootstrap. */
export function initUpdates() {
  store.on('reset', onReset);
  store.on('update', onUpdate);
  store.on('connection', onConnection);
}
