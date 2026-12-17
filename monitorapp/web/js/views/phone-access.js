// Settings → Phone access (on the PC): the remote listener switch, its port and status,
// the PC's addresses, paired phones, and the "Pair a phone" dialog with its QR code.
// On a paired phone the section is "This phone" instead: its name and Sign out.

import { api } from '../api.js';
import { store } from '../store.js';
import {
  confirmDialog, copyText, focusInside, h, openModal, relTime, replaceContent, segmented, setRelTime, setText, spinner, toast,
  withBusy,
} from '../ui.js';
import { fmtDate } from '../format.js';
import { icon } from '../icons.js';
import { qrSvg } from '../qr.js';

const DEFAULT_PORT = 8676;
const KIND_LABELS = { lan: 'Home network', tailscale: 'Tailscale', tailscale_https: 'Tailscale (https)' };
const KIND_ICONS = { lan: 'wifi', tailscale: 'globe', tailscale_https: 'globe' };

/** Re-read the phone access status (the 'remote' event also brings it). */
function refreshRemote() {
  return api.get('/api/remote').then((remote) => store.setRemote(remote), () => {});
}

function kindOfUrl(url) {
  try {
    const host = new URL(url).hostname;
    return store.remote.addresses.find((a) => a.address === host)?.kind
      || (/^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./.test(host) ? 'tailscale' : 'lan');
  } catch {
    return 'lan';
  }
}

/**
 * The PC's "Phone access" settings section. `helpers` are the settings page's own
 * builders, so these rows look and save like every other setting.
 */
export function createPhoneAccessSection({ section, row, boundSwitch, boundInput }) {
  // --- on / off and port ----------------------------------------------------------------
  const enable = boundSwitch('remote_access', { label: 'Phone access' });
  const port = boundInput('remote_port', {
    type: 'number',
    placeholder: String(DEFAULT_PORT),
    toValue: (v) => {
      const n = Number(v);
      if (!v.trim() || !Number.isInteger(n) || n < 1024 || n > 65535) {
        toast('Use a whole number between 1024 and 65535 for the port.', { type: 'error' });
        return null;
      }
      if (location.port && n === Number(location.port)) {
        toast(`Port ${n} is this dashboard’s own port: pick another one, e.g. ${DEFAULT_PORT}.`, { type: 'error' });
        return null;
      }
      return n;
    },
    fromValue: (v) => v ?? DEFAULT_PORT,
    attrs: { min: 1024, max: 65535, step: 1, inputmode: 'numeric', class: 'input input-port' },
  });

  const tailscaleOnly = boundSwitch('remote_tailscale_only', { label: 'Tailscale only' });

  // --- status ------------------------------------------------------------------------------
  const badge = h('span', { class: 'status-badge' });
  const statusError = h('div', { class: 'inline-result is-bad', hidden: true });
  const firewall = h('div', { class: 'setting-help remote-firewall' },
    h('strong', null, 'Phone can’t open it? '),
    'Windows Firewall may be blocking it. When Windows asks, allow Python on ', h('strong', null, 'Private networks'),
    ' (or later: Windows Security → Firewall & network protection → Allow an app through firewall → Python → Private). ',
    'And make sure this PC’s Wi-Fi is a ', h('strong', null, 'Private network'),
    ': Settings → Network & internet → Wi-Fi → your network → Private network.');
  const statusRow = row('Status', null, h('div', { class: 'stack-sm' }, h('div', null, badge), statusError, firewall));

  // --- addresses ---------------------------------------------------------------------------
  const addressList = h('div', { class: 'remote-addresses' });
  const addressRow = row('Addresses',
    'Where phones reach this PC: the home network address on your Wi-Fi, the Tailscale one from anywhere.',
    addressList, { stacked: true });

  // --- safety ------------------------------------------------------------------------------
  const safety = h('div', { class: 'setting-row is-stacked' },
    h('div', { class: 'callout remote-safety' },
      icon('shield', { size: 16 }),
      h('p', null,
        h('strong', null, 'Home Wi-Fi or Tailscale only. '),
        'Don’t turn this on while this PC is on public Wi-Fi (cafés, hotels, airports). Only phones you pair can see or change anything. ',
        'Away from home, use ', h('strong', null, 'Tailscale'),
        ': install it on this PC and your phone, sign in to both with the same account, and use the Tailscale address.')));

  // --- paired phones -----------------------------------------------------------------------
  const pairBtn = h('button', { type: 'button', class: 'btn btn-primary', onclick: () => openPairDialog() }, icon('qr', { size: 15 }), 'Pair a phone');
  const pairNote = h('span', { class: 'field-help' });
  const deviceList = h('div', { class: 'device-list' });
  const devicesRow = row('Paired phones', 'Phones you paired stay paired, even while phone access is off. Remove one to sign it out at once.',
    h('div', { class: 'stack-sm' }, h('div', { class: 'input-row remote-pair-row' }, pairBtn, pairNote), deviceList), { stacked: true });

  const el = section('phone', 'Phone access', 'Control MonitorApp from your phone. The monitors keep running on this PC.',
    row('Allow phones to connect', 'Your phone opens MonitorApp in its browser, over your home Wi-Fi or Tailscale.', enable, { inline: true }),
    statusRow,
    row('Port', `The port phones connect to (${DEFAULT_PORT} unless something else uses it).`, port),
    row('Tailscale only', 'Only devices on your Tailscale network can connect, not the Wi-Fi or the internet. '
      + 'Turn this on for a server with a public address, or a PC on a network you don’t trust.', tailscaleOnly, { inline: true }),
    addressRow,
    safety,
    devicesRow);
  el.classList.add('settings-phone');

  function render() {
    const remote = store.remote;
    const on = Boolean(store.settings.remote_access);
    statusRow.hidden = !on;
    addressRow.hidden = !on;

    // Status
    let state;
    if (remote.listening) state = ['is-ok', 'check', `Listening on port ${remote.port}`];
    else if (remote.error) state = ['is-bad', 'alert-circle', 'Not listening'];
    else state = ['is-warn', 'clock', 'Starting…'];
    if (badge.dataset.key !== state.join('|')) {
      badge.dataset.key = state.join('|');
      badge.className = `status-badge ${state[0]}`;
      badge.replaceChildren(icon(state[1], { size: 12, strokeWidth: state[0] === 'is-ok' ? 2.5 : 1.75 }), state[2]);
    }
    statusError.hidden = !remote.error;
    if (remote.error) {
      statusError.replaceChildren(icon('alert-circle', { size: 15 }), h('span', null, remote.error));
    }
    firewall.hidden = !remote.listening;

    // Addresses
    const key = JSON.stringify([remote.addresses, Boolean(store.settings.remote_tailscale_only)]);
    if (addressList.dataset.key !== key) {
      addressList.dataset.key = key;
      addressList.replaceChildren(...(remote.addresses.length ? remote.addresses.map(addressItem) : [
        h('div', { class: 'inline-result is-warn' }, icon('alert-triangle', { size: 15 }),
          h('span', null, store.settings.remote_tailscale_only
            ? 'No Tailscale address found. Start Tailscale on this computer, or turn off Tailscale only.'
            : 'No home network or Tailscale address found. Connect this PC to your Wi-Fi or router, or start Tailscale.')),
      ]));
    }

    // Pairing and devices
    // Without an address there is no QR code, but the code can still be typed in.
    const canPair = on && remote.listening;
    pairBtn.disabled = !canPair;
    setText(pairNote, !on ? 'Turn on phone access first.'
      : remote.error ? 'Phone access isn’t working: see Status above.'
        : !remote.listening ? 'Phone access isn’t listening yet.' : '');
    pairNote.hidden = canPair;
    renderDevices(deviceList, remote.devices, { removable: () => true });
  }

  store.on('remote', render);
  store.on('settings', render);
  store.on('reset', render);
  // Switching phone access on or off (or a new port) restarts the listener: fetch the
  // outcome, in case its event comes before the settings reply.
  let lastKey = '';
  store.on('settings', () => {
    const k = `${store.settings.remote_access}|${store.settings.remote_port}|${store.settings.remote_tailscale_only}`;
    if (lastKey && k !== lastKey) setTimeout(refreshRemote, 300);
    lastKey = k;
  });
  lastKey = `${store.settings.remote_access}|${store.settings.remote_port}|${store.settings.remote_tailscale_only}`;
  render();
  refreshRemote(); // addresses can change while the app runs (Wi-Fi, Tailscale)
  return { el, onShow: refreshRemote };
}

function addressItem(addr) {
  const kind = KIND_LABELS[addr.kind] ? addr.kind : 'lan';
  return h('div', { class: 'remote-address' },
    h('span', { class: ['addr-kind', `addr-${kind}`] }, icon(KIND_ICONS[kind], { size: 14 }), KIND_LABELS[kind]),
    h('code', { class: 'addr-url' }, addr.url),
    h('button', { type: 'button', class: 'btn btn-sm', onclick: () => copyText(addr.url, 'Address copied') }, icon('copy', { size: 13 }), 'Copy'));
}

/** Paired devices; `removable(device)` says which get a Remove button. */
function renderDevices(list, devices, { removable }) {
  const currentId = store.client.device?.id;
  const key = JSON.stringify([devices.map((d) => [d.id, d.name, d.created_at, d.last_seen, d.last_ip]), currentId]);
  if (list.dataset.key === key) return;
  list.dataset.key = key;
  if (!devices.length) {
    list.replaceChildren(h('div', { class: 'device-empty' }, icon('phone', { size: 16 }), 'No phones paired yet.'));
    return;
  }
  list.replaceChildren(...devices.map((device) => {
    const current = device.id === currentId;
    const seen = relTime(null);
    setRelTime(seen, device.last_seen, 'never');
    return h('div', { class: 'device-row', dataset: { id: device.id } },
      h('span', { class: 'device-icon' }, icon('phone', { size: 17 })),
      h('div', { class: 'device-text' },
        h('div', { class: 'device-name' }, h('span', null, device.name || 'Phone'), current ? h('span', { class: 'device-tag' }, 'This phone') : null),
        h('div', { class: 'device-meta' },
          h('span', null, `Paired ${device.created_at ? fmtDate(device.created_at) : 'recently'}`),
          h('span', null, 'Last seen ', seen),
          device.last_ip ? h('span', { class: 'mono' }, device.last_ip) : null)),
      removable(device) ? h('button', {
        type: 'button', class: 'btn btn-sm btn-danger-soft', onclick: (e) => removeDevice(e.currentTarget, device),
      }, 'Remove') : null);
  }));
}

async function removeDevice(button, device) {
  const ok = await confirmDialog({
    title: `Remove “${device.name || 'this phone'}”?`,
    message: 'It is signed out at once and can’t see or change anything until you pair it again with a new code.',
    confirmLabel: 'Remove',
    danger: true,
  });
  if (!ok) return;
  await withBusy(button, async () => {
    try {
      await api.del(`/api/remote/devices/${encodeURIComponent(device.id)}`);
      toast(`Removed “${device.name || 'phone'}”`);
      await refreshRemote();
    } catch (err) {
      toast(err.message, { type: 'error' });
    }
  });
}

// --- "Pair a phone" dialog ------------------------------------------------------------------

export function openPairDialog() {
  const modal = openModal({ title: 'Pair a phone', subtitle: 'Scan the code with your phone’s camera.', size: 'sm', className: 'pair-dialog' });
  const known = new Set(store.remote.devices.map((d) => d.id));
  let state = 'loading'; // loading | ready | paired | expired | error
  let pairing = null;
  let urlIndex = 0;
  let errorText = '';
  let pairedName = '';
  let closeTimer = 0;
  let closed = false;

  const countdown = h('span', { class: 'pair-countdown num' });
  const body = h('div', { class: 'pair-dialog-body', 'aria-live': 'polite' });
  modal.body.append(body);
  const cancelBtn = h('button', { type: 'button', class: 'btn', onclick: () => modal.close() }, 'Cancel');
  const newBtn = h('button', { type: 'button', class: 'btn btn-primary', onclick: () => start() }, icon('refresh', { size: 14 }), 'New code');

  async function start() {
    state = 'loading';
    render();
    try {
      pairing = await api.post('/api/remote/pairing');
      if (closed) { // closed while the code was being made: don't leave it usable
        api.del('/api/remote/pairing').catch(() => {});
        return;
      }
      urlIndex = 0;
      state = 'ready';
    } catch (err) {
      state = 'error';
      errorText = err.message;
    }
    render();
  }

  function secondsLeft() {
    return Math.max(0, Math.round(((pairing?.expires_at || 0) - Date.now()) / 1000));
  }

  function tick() {
    if (state !== 'ready') return;
    const left = secondsLeft();
    setText(countdown, `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`);
    if (left <= 0) {
      state = 'expired';
      render();
    }
  }
  const timer = setInterval(tick, 1000);

  function render() {
    modal.el.dataset.state = state;
    if (state === 'loading') {
      body.replaceChildren(h('div', { class: 'pair-loading' }, spinner(20), h('span', null, 'Making a code…')));
      modal.setFooter(cancelBtn);
      return;
    }
    if (state === 'error') {
      body.replaceChildren(h('div', { class: 'inline-result is-bad' }, icon('alert-circle', { size: 15 }), h('span', null, errorText)));
      modal.setFooter(cancelBtn, newBtn);
      return;
    }
    if (state === 'paired') {
      modal.setTitle('Phone paired');
      body.replaceChildren(h('div', { class: 'pair-done' },
        h('span', { class: 'pair-done-icon' }, icon('check', { size: 28, strokeWidth: 2.5 })),
        h('strong', { class: 'pair-done-title' }, `${pairedName} paired`),
        h('span', { class: 'muted' }, 'It can use MonitorApp now.')));
      modal.setFooter(h('button', { type: 'button', class: 'btn btn-primary', onclick: () => modal.close() }, 'Done'));
      return;
    }
    if (state === 'expired') {
      body.replaceChildren(h('div', { class: 'pair-expired' },
        icon('clock', { size: 22 }),
        h('strong', null, 'This code doesn’t work any more'),
        h('span', { class: 'muted' }, 'It expired, or it was typed wrong too many times. Make a new one to pair a phone.')));
      modal.setFooter(cancelBtn, newBtn);
      return;
    }
    // ready
    const urls = pairing.urls || [];
    const url = urls[urlIndex] || '';
    const kind = url ? kindOfUrl(url) : 'lan';
    const chooser = urls.length > 1 ? segmented({
      label: 'Network',
      size: 'sm',
      value: String(urlIndex),
      options: urls.map((u, i) => ({ value: String(i), label: KIND_LABELS[kindOfUrl(u)] || `Address ${i + 1}`, icon: KIND_ICONS[kindOfUrl(u)] })),
      onchange: (value) => {
        urlIndex = Number(value);
        render();
      },
    }) : null;
    chooser?.classList.add('pair-network');
    const code = String(pairing.code || '');
    modal.setTitle('Pair a phone', url ? 'Scan the code with your phone’s camera.' : 'Type the code on your phone.');
    replaceContent(body,
      chooser,
      url ? h('div', { class: 'pair-qr' }, qrSvg(url, { label: `QR code for ${url}` })) : h('div', { class: 'inline-result is-warn' },
        icon('alert-triangle', { size: 15 }), h('span', null, `No home network or Tailscale address found for this PC. On the phone, open http://<this PC’s address>:${store.remote.port || DEFAULT_PORT}/ and type the code.`)),
      url ? h('p', { class: 'pair-network-note muted' }, kind.startsWith('tailscale')
        ? 'The phone needs Tailscale switched on.'
        : 'The phone must be on the same Wi-Fi as this PC.') : null,
      url ? h('div', { class: 'pair-url' }, h('code', null, url),
        h('button', { type: 'button', class: 'btn btn-sm', onclick: () => copyText(url, 'Link copied') }, icon('copy', { size: 13 }), 'Copy')) : null,
      h('div', { class: 'pair-code-box' },
        h('span', { class: 'pair-code-label' }, url ? 'Or type this code on the phone' : 'Type this code on the phone'),
        h('span', { class: 'pair-code', 'aria-label': code.split('').join(' ') }, code.slice(0, 4), h('span', { class: 'pair-code-gap' }), code.slice(4)),
        h('span', { class: 'pair-expires' }, 'Expires in ', countdown, ' · works once')));
    tick();
    modal.setFooter(cancelBtn);
  }

  const off = store.on('remote', () => {
    if (state !== 'ready') return;
    const fresh = store.remote.devices.find((d) => !known.has(d.id));
    if (fresh) {
      state = 'paired';
      pairedName = fresh.name || 'Phone';
      render();
      closeTimer = setTimeout(() => modal.close(), 2200);
      return;
    }
    if (!store.remote.pairing?.active) {
      // Events can cross the reply that started this code: ask before calling it over.
      api.get('/api/remote').then((now) => {
        if (state === 'ready' && !now.pairing?.active && !now.devices?.some((d) => !known.has(d.id))) {
          state = 'expired';
          render();
        }
      }, () => {});
    }
  });

  modal.onClose = () => {
    closed = true;
    off();
    clearInterval(timer);
    clearTimeout(closeTimer);
    if (state === 'ready' || state === 'loading') api.del('/api/remote/pairing').catch(() => {});
  };
  start();
  focusInside(modal.el, cancelBtn);
  return modal;
}

// --- on a paired phone ---------------------------------------------------------------------

export function createThisPhoneSection({ section, row, onSignOut }) {
  const nameEl = h('span');
  const pairedEl = h('span');
  const signOutBtn = h('button', { type: 'button', class: 'btn btn-danger-soft' }, icon('log-out', { size: 14 }), 'Sign out');
  signOutBtn.addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: 'Sign out this phone?',
      message: 'It can’t see or change MonitorApp any more until you pair it again with a new code from the computer running MonitorApp. The monitors keep running.',
      confirmLabel: 'Sign out',
      danger: true,
    });
    if (!ok) return;
    await withBusy(signOutBtn, async () => {
      try {
        await onSignOut();
      } catch (err) {
        toast(err.message, { type: 'error' });
      }
    });
  });
  const label = h('span', { class: 'this-phone-label' }, 'This phone: ', nameEl);
  const el = section('phone', 'This phone', 'Paired with MonitorApp on your computer. The monitors run there, even with this phone off.',
    h('div', { class: 'setting-row is-inline this-phone' },
      h('div', { class: 'setting-label' }, h('span', { class: 'setting-label-text' }, label), h('div', { class: 'setting-help' }, pairedEl)),
      h('div', { class: 'setting-control' }, signOutBtn)),
    h('div', { class: 'setting-row is-stacked' },
      h('div', { class: 'setting-label' },
        h('span', { class: 'setting-label-text' }, 'Add to Home Screen'),
        h('div', { class: 'setting-help' }, 'Opens MonitorApp like an app, full screen. iPhone (Safari): ', h('strong', null, 'Share → Add to Home Screen'),
          '. Android (Chrome): ', h('strong', null, '⋮ → Add to Home screen'), '. If the new icon asks to pair, pair it once more with a new code.'))));
  el.classList.add('settings-phone');

  function render() {
    const device = store.client.device || {};
    const full = store.remote.devices.find((d) => d.id === device.id) || device;
    setText(nameEl, full.name || device.name || 'Phone');
    setText(pairedEl, full.created_at ? `Paired ${fmtDate(full.created_at)}.` : 'Paired.');
  }
  store.on('remote', render);
  store.on('reset', render);
  render();
  return { el };
}
