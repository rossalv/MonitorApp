// The update dialog: what's new in the latest release, then "Update and restart" /
// "Skip this version" / "Later". Once an update runs, the same dialog shows its progress
// (Downloading -> Checking the download -> Installing -> Restarting) and, while the new
// version starts, waits for it (updates.js reloads the page when it is back).

import { store } from '../store.js';
import { focusInside, h, openModal, setHref, setText, spinner, toast, withBusy } from '../ui.js';
import { icon } from '../icons.js';
import { fmtDate } from '../format.js';
import { githubUrl, renderReleaseNotes } from '../release-notes.js';
import { installState, installUpdate, isUpdating, restartStatus, skipVersion, updateInfo } from '../updates.js';

const STEPS = [
  { state: 'downloading', label: 'Downloading' },
  { state: 'verifying', label: 'Checking the download' },
  { state: 'installing', label: 'Installing' },
  { state: 'restarting', label: 'Restarting' },
];
const SLOW_RESTART_MS = 45_000;

let current = null; // the open dialog

/** Open the dialog for the latest release (or its progress while an update runs). */
export function openUpdateDialog() {
  if (current) return current;
  const info = updateInfo();
  if (!info?.latest?.version) return null;
  const off = [];
  let ticker = 0;
  const modal = openModal({
    size: 'md',
    className: 'update-dialog',
    onClose: () => {
      off.forEach((fn) => fn());
      clearInterval(ticker);
      current = null;
    },
  });
  current = modal;

  let version = '';
  let mode = '';
  let restarted = false; // the server went away to restart while this dialog was open
  let notes = null;

  // --- details: notes, what is kept, why it can't be installed here, a failed attempt -------
  const notesBox = h('section', { class: 'release-notes', tabindex: '0' });
  const githubLink = h('a', { class: 'release-link', target: '_blank', rel: 'noopener noreferrer' },
    'Release page on GitHub', icon('external-link', { size: 13 }));
  const keepNote = h('p', { class: 'update-keep' }, icon('info', { size: 15 }),
    h('span', null, 'Your tasks stop for a moment while MonitorApp restarts. Your settings, tasks and Discord webhook are kept.'));
  const failure = h('div', { class: 'inline-result is-bad update-failure', role: 'alert', hidden: true });
  const reason = h('div', { class: 'callout update-reason', hidden: true });
  const details = h('div', { class: 'update-details' }, failure, notesBox, githubLink, keepNote, reason);

  const skipBtn = h('button', { type: 'button', class: 'btn btn-ghost update-skip' }, 'Skip this version');
  const laterBtn = h('button', { type: 'button', class: 'btn', onclick: () => modal.close() }, 'Later');
  const installBtn = h('button', { type: 'button', class: 'btn btn-primary update-install' },
    icon('download', { size: 15 }), h('span', null, 'Update and restart'));
  const installLabel = installBtn.querySelector('span');
  skipBtn.addEventListener('click', () => withBusy(skipBtn, async () => {
    try {
      await skipVersion(version);
      modal.close();
      toast(`Skipped version ${version}. You can still install it from Settings → Updates.`, { type: 'info', key: 'update-skip' });
    } catch (err) {
      toast(err.message, { type: 'error' });
    }
  }));
  installBtn.addEventListener('click', () => withBusy(installBtn, async () => {
    try {
      await installUpdate(version);
    } catch (err) {
      toast(err.message, { type: 'error' });
    }
  }));

  // --- progress ------------------------------------------------------------------------------
  const stepItems = STEPS.map((step) => {
    const detail = h('span', { class: 'update-step-detail' });
    const el = h('li', { class: 'update-step' }, h('span', { class: 'update-step-mark', 'aria-hidden': 'true' }),
      h('span', { class: 'update-step-label' }, step.label), detail);
    return { ...step, el, detail };
  });
  const barFill = h('span', { class: 'update-bar-fill' });
  const bar = h('div', { class: 'update-bar', role: 'progressbar', 'aria-label': 'Update progress', 'aria-valuemin': '0', 'aria-valuemax': '100' }, barFill);
  const announce = h('p', { class: 'visually-hidden', role: 'status' });
  const progressNote = h('p', { class: 'update-progress-note' });
  const progress = h('div', { class: 'update-progress', tabindex: '-1' },
    h('ol', { class: 'update-steps' }, stepItems.map((s) => s.el)), bar, progressNote, announce);
  const hideBtn = h('button', { type: 'button', class: 'btn', onclick: () => modal.close() }, 'Hide');

  function render() {
    const info = updateInfo();
    const busy = isUpdating();
    if (!info?.latest?.version && !busy) {
      modal.close();
      return;
    }
    const restartNow = restartStatus().waiting;
    if (restartNow) restarted = true;
    else if (restarted && !busy) {
      // Back from the restart on the same version: updates.js says what happened.
      modal.close();
      return;
    }
    if (info?.latest?.version && info.latest.version !== version) {
      version = info.latest.version;
      notes = renderReleaseNotes(info.latest.notes);
      if (!notes.childElementCount) notes.append(h('p', { class: 'muted' }, 'This release has no notes.'));
      notesBox.replaceChildren(h('h3', { class: 'visually-hidden' }, `What’s new in ${version}`), notes);
      notesBox.setAttribute('aria-label', `What’s new in ${version}`);
      const href = githubUrl(info.latest.url);
      githubLink.hidden = !href;
      if (href) setHref(githubLink, href);
    }
    const published = Date.parse(info?.latest?.published_at || '');
    const have = info?.current || store.version;
    modal.setTitle(`Update to ${version}`, [
      Number.isFinite(published) ? `Released ${fmtDate(published)}` : '',
      have ? `You have ${have}` : '',
    ].filter(Boolean).join(' · '));

    const nextMode = busy ? 'progress' : 'details';
    if (nextMode !== mode) {
      // (A button that was clicked may have lost focus already: a busy button is disabled.)
      const active = document.activeElement;
      const hadFocus = !active || active === document.body || modal.el.contains(active);
      mode = nextMode;
      if (mode === 'progress') {
        modal.body.replaceChildren(progress);
        modal.setFooter(hideBtn);
        if (hadFocus) progress.focus({ preventScroll: true });
      } else {
        modal.body.replaceChildren(details);
        modal.setFooter(skipBtn, h('span', { class: 'footer-spacer' }), laterBtn, installBtn);
        if (hadFocus) focusInside(modal.el, notesBox);
      }
    }
    if (mode === 'progress') renderProgress(info);
    else renderDetails(info);
  }

  function renderDetails(info) {
    const state = installState(info);
    const error = state === 'failed' ? info.install?.error || 'The update didn’t work. Nothing was changed.' : '';
    failure.hidden = !error;
    if (error) failure.replaceChildren(icon('alert-circle', { size: 15 }), h('span', null, error));
    const canInstall = info.can_install !== false;
    installBtn.hidden = !canInstall;
    setText(installLabel, error ? 'Try again' : 'Update and restart');
    keepNote.hidden = !canInstall;
    reason.hidden = canInstall;
    if (!canInstall) {
      const text = info.cannot_install_reason || 'This copy of MonitorApp can’t install updates by itself.';
      if (reason.dataset.text !== text) {
        reason.dataset.text = text;
        reason.replaceChildren(icon('info', { size: 16 }), h('p', null, text));
      }
    }
    skipBtn.hidden = info.skipped === version;
    setText(laterBtn, canInstall ? 'Later' : 'Close');
  }

  function renderProgress(info) {
    const waiting = restartStatus().waiting;
    const state = waiting ? 'restarting' : installState(info);
    const at = Math.max(0, STEPS.findIndex((s) => s.state === state));
    const pct = state === 'downloading' && typeof info?.install?.progress === 'number'
      ? Math.round(Math.min(1, Math.max(0, info.install.progress)) * 100) : null;
    stepItems.forEach((step, i) => {
      step.el.className = `update-step ${i < at ? 'is-done' : i === at ? 'is-current' : 'is-todo'}`;
      if (i === at) step.el.setAttribute('aria-current', 'step');
      else step.el.removeAttribute('aria-current');
      const mark = step.el.firstChild;
      const markKey = i < at ? 'done' : i === at ? 'current' : 'todo';
      if (mark.dataset.key !== markKey) {
        mark.dataset.key = markKey;
        mark.replaceChildren(markKey === 'done' ? icon('check', { size: 13, strokeWidth: 2.5 }) : markKey === 'current' ? spinner(14) : '');
      }
      setText(step.detail, i === at && pct !== null ? `${pct}%` : '');
    });
    bar.classList.toggle('is-indeterminate', pct === null);
    barFill.style.width = pct === null ? '' : `${pct}%`;
    if (pct === null) bar.removeAttribute('aria-valuenow');
    else bar.setAttribute('aria-valuenow', String(pct));
    setText(announce, `${STEPS[at].label}…`);

    const slow = waiting && Date.now() - restartStatus().since > SLOW_RESTART_MS;
    progressNote.classList.toggle('is-slow', slow);
    setText(progressNote, slow
      ? 'MonitorApp is taking longer than usual to come back. If its window or console closed, start MonitorApp again.'
      : state === 'restarting'
        ? 'MonitorApp is starting the new version. This page reloads by itself when it’s back.'
        : 'Your tasks stop for a moment while MonitorApp restarts. Your settings, tasks and Discord webhook are kept.');
  }

  off.push(store.on('update', render), store.on('reset', render));
  ticker = setInterval(() => { if (mode === 'progress' && restartStatus().waiting) render(); }, 1000);
  render();
  if (mode === 'details') focusInside(modal.el, notesBox);
  else focusInside(modal.el, progress);
  return modal;
}
