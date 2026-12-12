// Left sidebar: logo, navigation, theme switch, live-connection status, version, and an
// "Update available" button when a newer version is out (a dot on Settings in the phone tab bar).

import { api } from './api.js';
import { store } from './store.js';
import { h, segmented, setText, setTip, spinner } from './ui.js';
import { icon, logoMark } from './icons.js';
import { applyTheme, onThemeChange, themePreference } from './theme.js';
import { installState, isUpdating, restartStatus, updateInfo, updateWaiting } from './updates.js';
import { openUpdateDialog } from './views/update-dialog.js';

export const NAV = [
  { route: 'tasks', label: 'Tasks', icon: 'list' },
  { route: 'activity', label: 'Activity', icon: 'activity' },
  { route: 'proxies', label: 'Proxies', icon: 'shield' },
  { route: 'logs', label: 'Logs', icon: 'terminal' },
  { route: 'settings', label: 'Settings', icon: 'settings' },
];

const CONNECTION_LABELS = {
  connecting: 'Connecting…',
  live: 'Live',
  reconnecting: 'Reconnecting…',
  stopped: 'Stopped',
};

export function createSidebar() {
  const links = new Map();
  const unreadBadge = h('span', { class: 'nav-badge', hidden: true });
  const issueDot = h('span', { class: 'nav-dot', hidden: true });
  const updateDot = h('span', { class: 'nav-dot nav-dot-update', hidden: true });
  const nav = h('nav', { class: 'nav', 'aria-label': 'Main' }, NAV.map((item) => {
    const link = h('a', {
      class: 'nav-item', href: `#/${item.route}`, dataset: { route: item.route, tip: item.label, tipPos: 'right', tipWhen: 'rail' },
    }, icon(item.icon, { size: 18 }), h('span', { class: 'nav-label' }, item.label),
    item.route === 'activity' ? unreadBadge : null, item.route === 'tasks' ? issueDot : null,
    item.route === 'settings' ? updateDot : null);
    links.set(item.route, link);
    return link;
  }));

  const theme = segmented({
    label: 'Theme',
    size: 'sm',
    iconOnly: true,
    value: themePreference(),
    options: [
      { value: 'system', label: 'System theme', icon: 'monitor' },
      { value: 'light', label: 'Light theme', icon: 'sun' },
      { value: 'dark', label: 'Dark theme', icon: 'moon' },
    ],
    onchange: (value) => {
      applyTheme(value);
      api.put('/api/settings', { theme: value }).then((s) => store.setSettings(s)).catch(() => {});
    },
  });
  theme.classList.add('sidebar-theme');
  onThemeChange((pref) => theme.setValue(pref)); // e.g. picked on the Settings page

  const connDot = h('span', { class: 'conn-dot' });
  const connLabel = h('span', { class: 'conn-label' });
  const conn = h('div', { class: 'conn', role: 'status', dataset: { tipPos: 'right', tipWhen: 'rail' } }, connDot, connLabel);
  const version = h('span', { class: 'version' });
  const updateIcon = h('span', { class: 'update-chip-icon' });
  const updateLabel = h('span', { class: 'update-chip-label' });
  const updateVersion = h('span', { class: 'update-chip-version' });
  const updateChip = h('button', {
    type: 'button', class: 'update-chip', hidden: true, onclick: () => openUpdateDialog(),
    dataset: { tipPos: 'right', tipWhen: 'rail' },
  }, updateIcon, updateLabel, updateVersion);

  const el = h('aside', { class: 'sidebar' },
    h('a', { class: 'brand', href: '#/tasks', 'aria-label': 'MonitorApp home' }, logoMark(30), h('span', { class: 'brand-name' }, 'MonitorApp')),
    nav,
    h('div', { class: 'sidebar-footer' }, theme, updateChip, h('div', { class: 'sidebar-meta' }, conn, version)));

  function updateUnread() {
    const n = store.unreadCount();
    unreadBadge.hidden = n === 0;
    setText(unreadBadge, n > 99 ? '99+' : String(n));
    links.get('activity').setAttribute('aria-label', n ? `Activity, ${n} new alerts` : 'Activity');
  }
  function updateIssues() {
    const bad = [...store.tasks.values()].filter((t) => t.status === 'error').length;
    const discordDown = store.discordFailing();
    issueDot.hidden = bad === 0 && !discordDown;
    const notes = [bad ? `${bad} with errors` : '', discordDown ? 'Discord isn’t receiving alerts' : ''].filter(Boolean);
    const label = ['Tasks', ...notes].join(', ');
    setTip(links.get('tasks'), label);
    links.get('tasks').setAttribute('aria-label', label);
  }
  function updateUpdate() {
    const info = updateInfo();
    const busy = isUpdating(info);
    const waiting = updateWaiting(info);
    const latest = info?.latest?.version || '';
    updateChip.hidden = !busy && !waiting;
    updateDot.hidden = !waiting;
    const settingsLink = links.get('settings');
    settingsLink.setAttribute('aria-label', waiting ? `Settings, version ${latest} is available` : 'Settings');
    setTip(settingsLink, waiting ? `Settings: version ${latest} is available` : 'Settings');
    if (updateChip.hidden) return;
    const state = restartStatus().waiting ? 'restarting' : installState(info);
    const pct = state === 'downloading' && typeof info?.install?.progress === 'number' ? `${Math.round(info.install.progress * 100)}%` : '';
    const key = busy ? 'busy' : 'new';
    if (updateIcon.dataset.key !== key) {
      updateIcon.dataset.key = key;
      updateIcon.replaceChildren(busy ? spinner(14) : icon('arrow-up-circle', { size: 16 }));
    }
    updateChip.classList.toggle('is-busy-update', busy);
    setText(updateLabel, busy ? (state === 'restarting' ? 'Restarting…' : 'Updating…') : 'Update available');
    setText(updateVersion, busy ? pct : latest);
    const label = busy ? `Updating to ${latest}${pct ? `, ${pct}` : ''}. Show progress` : `Update available: version ${latest}`;
    updateChip.setAttribute('aria-label', label);
    setTip(updateChip, busy ? `Updating to ${latest}…` : `Update available: ${latest}`);
  }
  function updateConnection() {
    conn.dataset.state = store.connection;
    setText(connLabel, CONNECTION_LABELS[store.connection] || store.connection);
    setTip(conn, CONNECTION_LABELS[store.connection]);
  }

  store.on('unread', updateUnread);
  store.on('tasks', updateIssues);
  store.on('discord-health', updateIssues);
  store.on('reset', () => {
    updateIssues();
    setText(version, store.version ? `v${store.version}` : '');
    theme.setValue(store.settings.theme || 'system');
  });
  store.on('settings', () => theme.setValue(store.settings.theme || 'system'));
  store.on('connection', updateConnection);
  store.on('update', updateUpdate);
  store.on('reset', updateUpdate);
  updateConnection();

  return {
    el,
    setActive(route) {
      for (const [name, link] of links) {
        if (name === route) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      }
    },
  };
}
