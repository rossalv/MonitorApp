// Settings page. Every control saves on its own (text fields when you leave them
// or press Enter) and confirms with a small "Saved" toast.

import { api } from '../api.js';
import { store } from '../store.js';
import { confirmDialog, copyText, h, relTime, segmented, setRelTime, switchControl, toast, withBusy, uid } from '../ui.js';
import { inputWithAffix } from '../forms.js';
import { msToSeconds, plural, safeImageUrl } from '../format.js';
import { icon, logoMark } from '../icons.js';
import { applyTheme, onThemeChange } from '../theme.js';
import { notificationPermission, notificationsSupported, playChime, requestNotificationPermission } from '../notify.js';
import { createAutoBuySection } from './auto-buy.js';
import { createPhoneAccessSection, createThisPhoneSection } from './phone-access.js';
import { createUpdatesSection } from './updates-section.js';

const HTTP_CLIENTS = [
  { value: 'auto', label: 'Automatic (recommended)' },
  { value: 'curl_cffi', label: 'curl_cffi: looks like a real browser' },
  { value: 'urllib', label: 'urllib: built into Python' },
];
const FINGERPRINT_LABELS = { chrome: 'Chrome', edge: 'Edge', safari: 'Safari', firefox: 'Firefox' };
// Same pattern as is_discord_webhook() on the server.
const DISCORD_WEBHOOK = /^https:\/\/(?:(?:ptb|canary)\.)?discord(?:app)?\.com\/api(?:\/v\d+)?\/webhooks\/\d+\/[\w-]+\/?(?:\?.*)?$/;

export function createSettingsView({ onQuit, onSignOut }) {
  const syncers = []; // re-read values from store.settings after any change
  const remote = store.isRemote(); // a paired phone: no Quit, no phone access management

  async function save(patch) {
    try {
      const settings = await api.put('/api/settings', patch);
      store.setSettings(settings);
      toast('Saved', { key: 'settings-saved', timeout: 1600 });
      return true;
    } catch (err) {
      toast(err.message, { type: 'error' });
      sync(true);
      return false;
    }
  }

  function sync(force = false) {
    for (const fn of syncers) fn(force);
  }

  /** A text/number input bound to one setting. */
  function boundInput(key, { type = 'text', placeholder = '', toValue = (v) => v.trim(), fromValue = (v) => v ?? '', attrs = {} } = {}) {
    const id = uid(`setting-${key}`);
    const input = h('input', { id, type, class: 'input', placeholder, autocomplete: 'off', spellcheck: 'false', ...attrs });
    // The value last sent: until its reply arrives, store.settings still has the one before.
    let sending;
    input.addEventListener('change', async () => {
      const value = toValue(input.value);
      if (value === null) {
        sync(true);
        return;
      }
      if (value === (sending === undefined ? store.settings[key] : sending)) return;
      sending = value;
      await save({ [key]: value });
      if (sending === value) sending = undefined;
    });
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') input.blur(); // commits through 'change'
    });
    syncers.push((force) => {
      if (!force && document.activeElement === input) return; // don't clobber typing
      input.value = String(fromValue(store.settings[key]));
    });
    return input;
  }

  function boundSwitch(key, { onBeforeEnable = null, label = '' } = {}) {
    const sw = switchControl({ label });
    // An update that arrives while this switch is saving (another setting's event) must not flip it back.
    let saving = false;
    sw.input.addEventListener('change', async () => {
      const on = sw.input.checked;
      if (on && onBeforeEnable && !(await onBeforeEnable())) {
        sw.input.checked = false;
        return;
      }
      saving = true;
      try { await save({ [key]: on }); } finally { saving = false; }
      sw.input.checked = Boolean(store.settings[key]);
    });
    syncers.push(() => { if (!saving) sw.input.checked = Boolean(store.settings[key]); });
    return sw;
  }

  function boundSelect(key, options) {
    const select = h('select', { id: uid(`setting-${key}`), class: 'select' },
      options.map((o) => h('option', { value: o.value }, o.label)));
    select.addEventListener('change', () => save({ [key]: select.value }));
    syncers.push(() => { select.value = store.settings[key]; });
    return select;
  }

  const seconds = (min, max) => ({
    type: 'number',
    toValue: (v) => {
      const n = Number(v);
      return v.trim() === '' || !Number.isFinite(n) ? null : Math.round(Math.min(max, Math.max(min, n)) * 1000);
    },
    fromValue: (ms) => msToSeconds(ms),
    attrs: { min, max, step: 'any', inputmode: 'decimal' },
  });

  // --- Discord ---------------------------------------------------------------------------
  const webhookInput = boundInput('webhook_url', { placeholder: 'https://discord.com/api/webhooks/…', attrs: { inputmode: 'url' } });
  const testResult = h('div', { class: 'inline-result', 'aria-live': 'polite', hidden: true });
  const testBtn = h('button', { type: 'button', class: 'btn' }, icon('send', { size: 14 }), 'Send test');
  testBtn.addEventListener('click', () => withBusy(testBtn, async () => {
    const url = webhookInput.value.trim();
    const show = (ok, message) => { // a URL that isn't Discord's is pointed out by the note above
      testResult.hidden = false;
      testResult.className = `inline-result ${ok ? 'is-ok' : 'is-bad'}`;
      testResult.replaceChildren(icon(ok ? 'check-circle' : 'alert-circle', { size: 15 }), h('span', null, message));
    };
    if (!url) {
      show(false, 'Paste your webhook URL first.');
      webhookInput.focus();
      return;
    }
    try {
      const res = await api.post('/api/webhook/test', { url });
      show(res.ok, res.ok ? 'Test message sent. Check your Discord channel.' : res.message);
    } catch (err) {
      show(false, err.message);
    }
  }));
  // Under the field: alerts that stopped reaching Discord, or a URL that isn't a Discord webhook.
  const webhookNote = h('div', { class: 'inline-result', 'aria-live': 'polite', hidden: true });
  const failedAt = relTime(null);
  const updateWebhookNote = () => {
    const saved = store.settings.webhook_url || '';
    const url = (document.activeElement === webhookInput ? webhookInput.value : saved).trim();
    const health = store.discordHealth;
    const failing = Boolean(url) && url === saved && health?.ok === false;
    const notDiscord = Boolean(url) && !DISCORD_WEBHOOK.test(url);
    const key = JSON.stringify([failing && health.error, notDiscord]);
    webhookNote.hidden = !failing && !notDiscord;
    if (failing) setRelTime(failedAt, health.ts, 'recently');
    if (webhookNote.dataset.key === key) return;
    webhookNote.dataset.key = key;
    const notDiscordText = 'This doesn’t look like a Discord webhook URL: copy it again from Discord (it starts with https://discord.com/api/webhooks/).';
    webhookNote.className = `inline-result ${failing ? 'is-bad' : 'is-warn'}`;
    webhookNote.replaceChildren(icon(failing ? 'alert-circle' : 'alert-triangle', { size: 15 }), failing
      ? h('span', null, `Discord isn’t receiving alerts${health.error ? `: ${health.error}` : ''} (last failure `, failedAt, '). ',
        notDiscord ? notDiscordText : 'Check the URL and send a test.')
      : h('span', null, notDiscordText));
  };
  webhookInput.addEventListener('input', updateWebhookNote);
  webhookInput.addEventListener('blur', updateWebhookNote);
  syncers.push(updateWebhookNote);

  const avatarInput = boundInput('webhook_avatar_url', { placeholder: 'https://…/avatar.png', attrs: { inputmode: 'url' } });
  const avatarPreview = h('span', { class: 'avatar-preview' });
  const updateAvatar = () => {
    const src = safeImageUrl(store.settings.webhook_avatar_url);
    if (avatarPreview.dataset.src === src) return;
    avatarPreview.dataset.src = src;
    if (!src) {
      avatarPreview.replaceChildren(logoMark(30));
      return;
    }
    const img = h('img', { src, alt: '', referrerpolicy: 'no-referrer' });
    img.addEventListener('error', () => avatarPreview.replaceChildren(icon('image', { size: 16 })), { once: true });
    avatarPreview.replaceChildren(img);
  };
  syncers.push(updateAvatar);

  const discord = section('discord', 'Discord', 'Where your alerts go.',
    row('Webhook URL', h('span', null, 'Discord: channel ', h('strong', null, 'Edit Channel → Integrations → Webhooks'), ', create one and copy its URL.'),
      h('div', { class: 'stack-sm' }, h('div', { class: 'input-row' }, webhookInput, testBtn), webhookNote, testResult),
      { stacked: true, labelFor: webhookInput.id }),
    row('Bot name', 'The name alerts are posted under.', boundInput('webhook_username', { placeholder: 'MonitorApp' })),
    row('Bot avatar', 'Link to a square image. Leave empty for the webhook’s own picture.',
      h('div', { class: 'input-row' }, avatarPreview, avatarInput)),
    row('Message text', h('span', null, 'Sent above every alert, e.g. ', h('code', null, '@everyone'), ' or ', h('code', null, '<@&ROLE_ID>'), ' to ping a role.'),
      boundInput('webhook_content', { placeholder: '@everyone or <@&ROLE_ID>' })));

  // --- Monitoring -------------------------------------------------------------------------
  const hasCurl = Boolean(store.meta.http_backends?.curl_cffi);
  const engineBadge = hasCurl
    ? h('span', { class: 'status-badge is-ok' }, icon('check', { size: 12, strokeWidth: 2.5 }), 'curl_cffi installed')
    : h('span', { class: 'status-badge is-warn' }, icon('alert-triangle', { size: 12 }), 'curl_cffi not installed');
  // The server knows which Python runs the app: run.bat / run.sh use their own .venv,
  // which a plain "py -m pip install" would miss.
  const installCmd = store.meta.install_curl_cffi || 'py -m pip install curl_cffi';
  const ownVenv = Boolean(store.meta.in_venv) && /^\.venv[\\/]/.test(installCmd);
  const installBox = hasCurl ? null : h('div', { class: 'install-box' },
    h('p', null, 'Stores like Shopify block plain Python much more often. ', ownVenv
      ? 'Close MonitorApp and start it again with run.bat (run.sh on macOS/Linux): it retries the install. If it still fails, open a terminal in the MonitorApp folder, run this, then restart MonitorApp:'
      : 'Install curl_cffi by running this in a terminal in the MonitorApp folder, then restart MonitorApp:'),
    h('div', { class: 'command' }, h('code', null, installCmd),
      h('button', { type: 'button', class: 'btn btn-sm', onclick: () => copyText(installCmd, 'Command copied') }, icon('copy', { size: 13 }), 'Copy')));
  const fingerprint = boundSelect('impersonate', (store.meta.impersonate_choices || ['chrome'])
    .map((v) => ({ value: v, label: FINGERPRINT_LABELS[v] || v })));
  const fingerprintNote = h('div', { class: 'field-help' });
  syncers.push(() => {
    const usesCurl = hasCurl && store.settings.http_client !== 'urllib';
    fingerprint.disabled = !usesCurl;
    fingerprintNote.textContent = usesCurl ? '' : 'Only used with curl_cffi.';
    fingerprintNote.hidden = usesCurl;
  });

  const monitoring = section('pulse', 'Monitoring', 'How tasks reach the stores.',
    row('Default check interval', 'New tasks start with this or the store type’s recommended interval, whichever is longer.',
      inputWithAffix(boundInput('default_delay_ms', seconds(0.25, 3600)), { suffix: 'seconds' })),
    row('Request timeout', 'Give up on a request after this long. Between 3 and 120 seconds.',
      inputWithAffix(boundInput('request_timeout_s', {
        ...seconds(3, 120),
        toValue: (v) => (v.trim() === '' || !Number.isFinite(Number(v)) ? null : Math.round(Math.min(120, Math.max(3, Number(v))))),
        fromValue: (v) => v,
      }), { suffix: 'seconds' })),
    row('HTTP engine', 'curl_cffi sends requests with a real browser’s fingerprint, which stores rate-limit far less.',
      h('div', { class: 'stack-sm' }, h('div', { class: 'input-row' }, boundSelect('http_client', HTTP_CLIENTS), engineBadge), installBox)),
    row('Browser fingerprint', 'Which browser curl_cffi imitates.', h('div', { class: 'stack-sm' }, fingerprint, fingerprintNote)),
    row('Resume running tasks on launch', 'Tasks that were running when you closed MonitorApp start again next time.',
      boundSwitch('resume_on_launch', { label: 'Resume running tasks on launch' }), { inline: true }));

  // --- Appearance ---------------------------------------------------------------------------
  const theme = segmented({
    label: 'Theme',
    value: store.settings.theme || 'system',
    options: [
      { value: 'system', label: 'System', icon: 'monitor' },
      { value: 'light', label: 'Light', icon: 'sun' },
      { value: 'dark', label: 'Dark', icon: 'moon' },
    ],
    onchange: (value) => {
      applyTheme(value);
      save({ theme: value });
    },
  });
  syncers.push(() => theme.setValue(store.settings.theme || 'system'));
  onThemeChange((pref) => theme.setValue(pref)); // e.g. picked in the sidebar

  const notifyNote = h('span');
  const refreshNotifyNote = () => {
    const perm = notificationPermission();
    const text = perm === 'unsupported' ? 'This window can’t show desktop notifications.'
      : perm === 'denied' ? 'Notifications are blocked for MonitorApp. Allow them in your browser’s site settings, then turn this on again.'
        : 'Shown when MonitorApp is in the background.';
    notifyNote.textContent = text;
  };
  syncers.push(refreshNotifyNote);
  const notifySwitch = boundSwitch('desktop_notifications', {
    label: 'Desktop notifications',
    onBeforeEnable: async () => {
      const perm = await requestNotificationPermission();
      refreshNotifyNote();
      if (perm !== 'granted') {
        toast(perm === 'unsupported' ? 'This window can’t show desktop notifications.' : 'Notifications were not allowed.', { type: 'error' });
        return false;
      }
      return true;
    },
  });
  if (!notificationsSupported()) notifySwitch.input.disabled = true;

  const appearance = section('sun', 'Appearance & alerts', 'How MonitorApp looks and gets your attention.',
    row('Theme', remote ? 'System follows this device’s light or dark setting.' : 'System follows your Windows setting.', theme),
    row('Alert sound', 'A soft chime for every new alert.',
      h('div', { class: 'input-row input-row-end' },
        h('button', { type: 'button', class: 'btn btn-sm btn-ghost', onclick: playChime }, icon('volume', { size: 14 }), 'Preview'),
        boundSwitch('sound', { label: 'Alert sound' })), { inline: true }),
    row('Desktop notifications', notifyNote, notifySwitch, { inline: true }));

  // --- About & danger zone ------------------------------------------------------------------
  const typeNames = (store.meta.monitor_types || []).map((t) => t.name);
  const about = section('info', 'About', '',
    h('div', { class: 'about' },
      logoMark(44),
      h('div', null,
        h('div', { class: 'about-name' }, store.app || 'MonitorApp', h('span', { class: 'version-tag' }, `v${store.version}`)),
        h('div', { class: 'about-sub' }, typeNames.length ? `${plural(typeNames.length, 'store type')}: ${typeNames.join(', ')}` : 'No store types installed')),
      h('dl', { class: 'shortcuts' },
        h('dt', null, h('kbd', null, 'N')), h('dd', null, 'New task'),
        h('dt', null, h('kbd', null, '/')), h('dd', null, 'Search'),
        h('dt', null, h('kbd', null, 'Esc')), h('dd', null, 'Close dialog'))));

  const quitBtn = h('button', { type: 'button', class: 'btn btn-danger' }, icon('power', { size: 14 }), 'Quit MonitorApp');
  quitBtn.addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: 'Quit MonitorApp?',
      message: 'All monitors stop and the app closes. Running tasks start again next time if “Resume running tasks on launch” is on.',
      confirmLabel: 'Quit',
      danger: true,
    });
    if (!ok) return;
    await withBusy(quitBtn, async () => {
      try {
        await api.post('/api/shutdown');
        onQuit();
      } catch (err) {
        toast(err.message, { type: 'error' });
      }
    });
  });
  const danger = remote ? null : section('power', 'Quit', '',
    row('Quit MonitorApp', 'Stops every monitor and shuts down the app.', quitBtn, { inline: true }));
  danger?.classList.add('settings-danger');

  // --- Phone access (on the PC) / This phone (on a paired phone) ----------------------------
  const phone = remote
    ? createThisPhoneSection({ section, row, onSignOut })
    : createPhoneAccessSection({ section, row, boundSwitch, boundInput });

  const updates = createUpdatesSection({ section, row, boundSwitch });
  const autoBuy = createAutoBuySection({ section, row, boundInput, remote });

  const el = h('section', { class: 'page page-settings', 'aria-label': 'Settings' },
    h('header', { class: 'page-header' }, h('div', { class: 'page-heading' },
      h('h1', { class: 'page-title' }, 'Settings'),
      h('p', { class: 'page-subtitle' }, 'Changes save automatically.'))),
    h('div', { class: 'settings-stack' }, updates.banner, remote ? phone.el : null, discord, monitoring, autoBuy.el, appearance,
      remote ? null : phone.el, updates.el, about, danger));

  store.on('settings', () => sync());
  store.on('reset', () => sync());
  store.on('discord-health', updateWebhookNote);
  sync(true);
  return { el, onShow: () => phone.onShow?.() };
}

function section(iconName, title, description, ...rows) {
  return h('section', { class: 'settings-section' },
    h('header', { class: 'settings-section-header' },
      h('span', { class: 'settings-section-icon' }, icon(iconName, { size: 16 })),
      h('div', null, h('h2', { class: 'settings-section-title' }, title),
        description ? h('p', { class: 'settings-section-desc' }, description) : null)),
    h('div', { class: 'settings-rows' }, rows));
}

/** One setting: label + help on the left, the control on the right (or below when stacked). */
function row(label, help, control, { stacked = false, inline = false, labelFor = null } = {}) {
  const forId = labelFor || control.querySelector?.('input, select, textarea')?.id || (control.matches?.('input, select') ? control.id : null);
  return h('div', { class: ['setting-row', stacked && 'is-stacked', inline && 'is-inline'] },
    h('div', { class: 'setting-label' },
      forId ? h('label', { for: forId }, label) : h('span', { class: 'setting-label-text' }, label),
      help ? h('div', { class: 'setting-help' }, help) : null),
    h('div', { class: 'setting-control' }, control));
}
