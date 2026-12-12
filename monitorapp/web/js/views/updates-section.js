// Settings → Updates: the version you have, whether a newer one is out (and why it can't
// be installed from here, if it can't), "Check for updates", the automatic check, and the
// progress of an update that is running. Also the phone layout's "Version x is available"
// banner at the top of Settings (on a wide window the sidebar has the indicator).

import { store } from '../store.js';
import { h, relTime, setRelTime, setText, spinner, toast, withBusy } from '../ui.js';
import { icon } from '../icons.js';
import { checkForUpdates, installState, installUpdate, isUpdating, restartStatus, unskipVersion, updateInfo, updateWaiting } from '../updates.js';
import { openUpdateDialog } from './update-dialog.js';

const BUSY_TITLES = {
  downloading: 'Downloading the update',
  verifying: 'Checking the download',
  installing: 'Installing the update',
  restarting: 'Restarting MonitorApp',
};

export function createUpdatesSection({ section, row, boundSwitch }) {
  const statusIcon = h('span', { class: 'update-status-icon', 'aria-hidden': 'true' });
  const title = h('div', { class: 'update-status-title', role: 'status' });
  const have = h('span');
  const checked = relTime(null);
  const checkedWrap = h('span', null, 'Last checked ', checked);
  const meta = h('div', { class: 'update-status-meta' }, have, checkedWrap);
  const barFill = h('span', { class: 'update-bar-fill' });
  const bar = h('div', { class: 'update-bar', 'aria-hidden': 'true' }, barFill);
  const note = h('div', { class: 'inline-result', hidden: true });

  const checkBtn = h('button', { type: 'button', class: 'btn btn-sm' }, icon('refresh', { size: 14 }), 'Check for updates');
  const notesBtn = h('button', { type: 'button', class: 'btn btn-sm', onclick: () => openUpdateDialog() }, 'See what’s new');
  const installBtn = h('button', { type: 'button', class: 'btn btn-sm btn-primary' }, icon('download', { size: 14 }), h('span', null, 'Update now'));
  const unskipBtn = h('button', { type: 'button', class: 'btn btn-sm' }, 'Undo skip');
  const progressBtn = h('button', { type: 'button', class: 'btn btn-sm', onclick: () => openUpdateDialog() }, 'Show progress');
  const actions = h('div', { class: 'update-actions' }, installBtn, notesBtn, unskipBtn, progressBtn, checkBtn);

  checkBtn.addEventListener('click', () => withBusy(checkBtn, async () => {
    try {
      await checkForUpdates();
    } catch (err) {
      toast(err.message, { type: 'error' });
    }
  }));
  installBtn.addEventListener('click', () => withBusy(installBtn, async () => {
    try {
      await installUpdate(store.update?.latest?.version);
      openUpdateDialog(); // shows the progress
    } catch (err) {
      toast(err.message, { type: 'error' });
    }
  }));
  unskipBtn.addEventListener('click', () => withBusy(unskipBtn, async () => {
    try {
      await unskipVersion();
    } catch (err) {
      toast(err.message, { type: 'error' });
    }
  }));

  const status = h('div', { class: 'update-status' }, statusIcon,
    h('div', { class: 'update-status-text' }, title, meta, bar, note, actions));
  const el = section('download', 'Updates', 'New versions come from MonitorApp’s page on GitHub.',
    h('div', { class: 'setting-row is-stacked' }, status),
    row('Check automatically', 'When MonitorApp starts and once a day. Nothing is installed until you say so.',
      boundSwitch('update_check', { label: 'Check for updates automatically' }), { inline: true }));
  el.classList.add('settings-updates');

  // Phones: the sidebar (and its indicator) is a tab bar there, so Settings starts with this.
  const bannerText = h('span', { class: 'update-banner-text' });
  const banner = h('button', { type: 'button', class: 'update-banner', hidden: true, onclick: () => openUpdateDialog() },
    icon('arrow-up-circle', { size: 18 }), bannerText, icon('chevron-right', { size: 16, className: 'update-banner-chevron' }));

  function setIcon(key, node) {
    if (statusIcon.dataset.key === key) return;
    statusIcon.dataset.key = key;
    statusIcon.className = `update-status-icon is-${key}`;
    statusIcon.replaceChildren(node);
  }

  function setNote(kind, text) {
    note.hidden = !text;
    if (!text) return;
    const key = `${kind}|${text}`;
    if (note.dataset.key === key) return;
    note.dataset.key = key;
    note.className = `inline-result is-${kind}`;
    note.replaceChildren(icon(kind === 'bad' ? 'alert-circle' : kind === 'warn' ? 'alert-triangle' : 'info', { size: 15 }), h('span', null, text));
  }

  function show(...buttons) {
    for (const btn of [installBtn, notesBtn, unskipBtn, progressBtn, checkBtn]) btn.hidden = !buttons.includes(btn);
  }

  function render() {
    const info = updateInfo();
    el.hidden = !info;
    banner.hidden = true;
    if (!info) return;
    const latest = info.latest?.version || '';
    const state = restartStatus().waiting ? 'restarting' : installState(info);
    const lastChecked = Date.parse(info.last_checked || '');
    setText(have, `You have ${info.current || store.version}`);
    checkedWrap.hidden = !Number.isFinite(lastChecked);
    setRelTime(checked, Number.isFinite(lastChecked) ? lastChecked : null);
    bar.hidden = true;
    checkBtn.classList.toggle('btn-ghost', Boolean(info.available));
    checkBtn.disabled = Boolean(info.checking);

    if (isUpdating(info)) {
      const pct = state === 'downloading' && typeof info.install?.progress === 'number' ? Math.round(info.install.progress * 100) : null;
      setIcon('busy', spinner(16));
      setText(title, `${BUSY_TITLES[state] || 'Updating'}${pct === null ? '…' : `… ${pct}%`}`);
      bar.hidden = false;
      bar.classList.toggle('is-indeterminate', pct === null);
      barFill.style.width = pct === null ? '' : `${pct}%`;
      setNote('', '');
      show(progressBtn);
      banner.hidden = false;
      setText(bannerText, `Updating to ${latest}…`);
      return;
    }
    if (info.checking) {
      setIcon('busy', spinner(16));
      setText(title, 'Checking for updates…');
      setNote('', '');
      show(checkBtn);
      return;
    }
    if (info.available && latest) {
      const skipped = info.skipped === latest;
      const failed = state === 'failed';
      const canInstall = info.can_install !== false;
      setIcon(failed ? 'bad' : skipped ? 'muted' : 'new', icon(failed ? 'alert-circle' : 'arrow-up-circle', { size: 18 }));
      setText(title, skipped ? `You skipped version ${latest}` : `Version ${latest} is available`);
      if (failed) setNote('bad', info.install?.error || 'The update didn’t work. Nothing was changed.');
      else if (!canInstall) setNote('info', info.cannot_install_reason || 'This copy of MonitorApp can’t install updates by itself.');
      else if (info.check_error) setNote('warn', `The last check didn’t work: ${info.check_error}`);
      else setNote('', '');
      installBtn.querySelector('span').textContent = failed ? 'Try again' : 'Update now';
      if (skipped) show(notesBtn, unskipBtn, checkBtn);
      else show(...(canInstall ? [installBtn] : []), notesBtn, checkBtn);
      banner.hidden = skipped;
      setText(bannerText, `Version ${latest} is available`);
      return;
    }
    if (info.check_error) {
      setIcon('warn', icon('alert-triangle', { size: 18 }));
      setText(title, 'Couldn’t check for updates');
      setNote('warn', info.check_error);
    } else if (!Number.isFinite(lastChecked)) {
      setIcon('muted', icon('clock', { size: 18 }));
      setText(title, 'Not checked yet');
      setNote('', '');
    } else {
      setIcon('ok', icon('check-circle', { size: 18 }));
      setText(title, 'You’re up to date');
      setNote('', '');
    }
    show(checkBtn);
  }

  store.on('update', render);
  store.on('reset', render);
  render();
  return { el, banner };
}
