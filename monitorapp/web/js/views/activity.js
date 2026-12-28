// Activity page: every alert, newest first, with filters.

import { api } from '../api.js';
import { alertKey, store } from '../store.js';
import {
  confirmDialog, debounce, emptyState, h, pageHeader, relTime, replaceContent, setTip, toast, typeBadge, withBusy,
} from '../ui.js';
import { fmtNumber, intToHex, plural, safeColor, safeUrl, thumbnailUrl } from '../format.js';
import { icon } from '../icons.js';
import { art } from '../art.js';

// Same order and names as ALERT_KINDS on the server; unknown kinds use their own color.
const KINDS = {
  new: 'New product', new_variant: 'New variant', restock: 'Restock', cart_hold: 'Cart hold', low_stock: 'Low stock',
  price: 'Price change', available: 'Now available', sold_out: 'Sold out', removed: 'Removed', auto_buy: 'Auto-buy', info: 'Update', test: 'Test',
};

export function createActivityView({ isActive }) {
  const filters = { kind: 'all', type: 'all', query: '' };

  const clearBtn = h('button', { type: 'button', class: 'btn btn-danger-soft' }, icon('trash', { size: 14 }), 'Clear all');
  clearBtn.addEventListener('click', clearAll);
  const header = pageHeader('Activity', 'Every alert your monitors sent, newest first.', clearBtn);

  const search = h('input', { type: 'search', class: 'input', placeholder: 'Search alerts', 'aria-label': 'Search alerts',
    dataset: { search: '' }, autocomplete: 'off', spellcheck: 'false' });
  search.addEventListener('input', debounce(() => {
    filters.query = search.value.trim().toLowerCase();
    renderFeed();
  }, 150));
  const kindChips = h('div', { class: 'chip-group', role: 'group', 'aria-label': 'Filter by alert type' });
  const typeSelect = h('select', { class: 'select select-sm', 'aria-label': 'Filter by store type' });
  typeSelect.addEventListener('change', () => {
    filters.type = typeSelect.value;
    renderFeed();
  });
  const countEl = h('span', { class: 'toolbar-count' });
  kindChips.classList.add('toolbar-row');
  const toolbar = h('div', { class: 'toolbar' },
    h('div', { class: 'search-box' }, icon('search', { size: 15 }), search),
    typeSelect, h('div', { class: 'toolbar-spacer' }), countEl, kindChips);

  const feed = h('div', { class: 'feed', role: 'feed', 'aria-label': 'Alerts' });
  const noMatches = h('div', { class: 'no-matches', hidden: true },
    icon('search', { size: 18 }), h('span', null, 'No alerts match your filters.'),
    h('button', {
      type: 'button', class: 'link-btn', onclick: () => {
        Object.assign(filters, { kind: 'all', type: 'all', query: '' });
        search.value = '';
        typeSelect.value = 'all';
        renderControls(true);
        renderFeed();
      },
    }, 'Clear filters'));
  const empty = emptyState({
    art: art('activity'),
    title: 'No alerts yet',
    text: 'When a monitor spots a new product, a restock or a price drop, it shows up here and in Discord.',
  });
  const el = h('section', { class: 'page page-activity', 'aria-label': 'Activity' }, header, toolbar, feed, noMatches, empty);

  function matches(alert) {
    if (filters.kind !== 'all' && alert.kind !== filters.kind) return false;
    if (filters.type !== 'all' && alert.type !== filters.type) return false;
    if (!filters.query) return true;
    return [alert.title, alert.store, alert.task_name, alert.price, alert.kind_label]
      .some((v) => String(v || '').toLowerCase().includes(filters.query));
  }

  function renderControls(force = false) {
    const kinds = new Map();
    for (const alert of store.alerts) kinds.set(alert.kind, (kinds.get(alert.kind) || 0) + 1);
    const key = JSON.stringify([...kinds]) + filters.kind;
    if (force || kindChips.dataset.key !== key) {
      kindChips.dataset.key = key;
      const chip = (value, label, count) => h('button', {
        type: 'button', class: ['chip', value !== 'all' && `kind-chip kind-${kindClass(value)}`],
        'aria-pressed': String(filters.kind === value),
        onclick: () => {
          filters.kind = value;
          renderControls(true);
          renderFeed();
        },
      }, value !== 'all' ? h('span', { class: 'chip-dot' }) : null, label, h('span', { class: 'chip-count' }, fmtNumber(count)));
      const ordered = [...kinds.keys()].sort((a, b) => kindOrder(a) - kindOrder(b));
      kindChips.replaceChildren(chip('all', 'All', store.alerts.length),
        ...ordered.map((k) => chip(k, KINDS[k] || store.alerts.find((a) => a.kind === k)?.kind_label || k, kinds.get(k))));
    }
    const types = new Set(store.alerts.map((a) => a.type));
    const typeKey = [...types].join('|');
    if (force || typeSelect.dataset.key !== typeKey) {
      typeSelect.dataset.key = typeKey;
      const current = filters.type;
      replaceContent(typeSelect, h('option', { value: 'all' }, 'All stores'),
        [...types].map((t) => h('option', { value: t }, store.type(t)?.name || store.alerts.find((a) => a.type === t)?.type_name || t)));
      typeSelect.value = types.has(current) ? current : 'all';
      filters.type = typeSelect.value;
      typeSelect.hidden = types.size < 2;
    }
  }

  // One card per alert, built once: filtering only picks which ones are in the feed.
  const cards = new Map(); // alertKey -> card
  const cardFor = (alert) => {
    const key = alertKey(alert);
    let card = cards.get(key);
    if (!card) {
      card = alertCard(alert);
      cards.set(key, card);
    }
    return card;
  };
  const dropStaleCards = () => {
    const keys = new Set(store.alerts.map(alertKey));
    for (const [key, card] of cards) {
      if (keys.has(key)) continue;
      card.remove();
      cards.delete(key);
    }
  };

  function renderFeed() {
    dropStaleCards();
    const shown = store.alerts.filter(matches).map(cardFor);
    feed.replaceChildren(...shown);
    updateCounts(shown.length);
  }

  function updateCounts(visible) {
    const total = store.alerts.length;
    empty.hidden = total > 0;
    toolbar.hidden = total === 0;
    clearBtn.hidden = total === 0;
    feed.hidden = visible === 0;
    noMatches.hidden = !(total > 0 && visible === 0);
    countEl.textContent = visible === total ? plural(total, 'alert') : `${fmtNumber(visible)} of ${fmtNumber(total)}`;
  }

  function onAlerts({ added }) {
    renderControls();
    for (const alert of [...added].reverse()) {
      if (!matches(alert)) continue;
      const card = cardFor(alert);
      card.classList.add('is-new');
      feed.prepend(card);
    }
    dropStaleCards(); // keep the DOM in step with the store's cap
    updateCounts(feed.childElementCount);
    if (isActive()) store.markAlertsSeen();
  }

  function onAlertUpdated({ alert }) {
    const card = cards.get(alertKey(alert));
    if (card) setDelivery(card.deliveryEl, alert);
  }

  async function clearAll() {
    const ok = await confirmDialog({
      title: 'Clear all alerts?',
      message: `This removes ${plural(store.alerts.length, 'alert')} from Activity. Messages already sent to Discord stay there.`,
      confirmLabel: 'Clear alerts',
      danger: true,
    });
    if (!ok) return;
    await withBusy(clearBtn, async () => {
      try {
        await api.del('/api/alerts');
        toast('Activity cleared');
      } catch (err) {
        toast(err.message, { type: 'error' });
      }
    });
  }

  const rerender = () => {
    renderControls(true);
    renderFeed();
  };
  // The slide-in plays once; a card put back by a filter change must not replay it.
  feed.addEventListener('animationend', (event) => event.target.classList?.remove('is-new'));
  store.on('reset', () => {
    cards.clear(); // fresh alerts from the server (delivery states may have changed meanwhile)
    rerender();
  });
  store.on('alerts', onAlerts);
  store.on('alert-updated', onAlertUpdated);
  store.on('alerts-cleared', rerender);
  rerender();

  return {
    el,
    onShow: () => store.markAlertsSeen(),
    focusSearch: () => search.focus(),
  };
}

function kindClass(kind) {
  return KINDS[kind] ? kind.replace(/_/g, '-') : 'other';
}

function kindOrder(kind) {
  const idx = Object.keys(KINDS).indexOf(kind);
  return idx === -1 ? 99 : idx;
}

function alertCard(alert) {
  const href = safeUrl(alert.url);
  const type = store.type(alert.type) || { color: '#8b93a7', icon: 'store', name: alert.type_name || alert.type };
  const kind = kindClass(alert.kind);
  const customColor = kind === 'other' ? intToHex(alert.color) : '';

  const thumb = h('div', { class: 'alert-thumb' });
  const image = thumbnailUrl(alert.image);
  const placeholder = () => thumb.replaceChildren(h('span', { class: 'thumb-placeholder', style: { '--c': safeColor(type.color) } }, icon('image', { size: 22 })));
  if (image) {
    const img = h('img', { src: image, alt: '', loading: 'lazy', decoding: 'async', referrerpolicy: 'no-referrer' });
    img.addEventListener('error', placeholder, { once: true });
    thumb.append(img);
  } else {
    placeholder();
  }

  const title = href
    ? h('a', { class: 'alert-title', href, target: '_blank', rel: 'noopener noreferrer' }, h('span', null, alert.title || 'Untitled'), icon('external-link', { size: 13, className: 'alert-title-icon' }))
    : h('span', { class: 'alert-title' }, alert.title || 'Untitled');

  const storeName = alert.store || type.name;
  // Default task names start with the store or type ("Rockstar Store · store.rockstargames.com"):
  // drop what the line already says instead of repeating it.
  let taskLabel = String(alert.task_name || '').trim();
  for (const prefix of [storeName, type.name]) {
    if (prefix && taskLabel.startsWith(`${prefix} · `)) taskLabel = taskLabel.slice(prefix.length + 3);
  }
  if (taskLabel === storeName) taskLabel = '';
  const meta = h('div', { class: 'alert-meta' },
    typeBadge(type, 'sm'),
    h('span', { class: 'alert-store' }, storeName),
    taskLabel ? [h('span', { class: 'dot-sep', 'aria-hidden': 'true' }, '·'), h('span', { class: 'alert-task' }, taskLabel)] : null,
    h('span', { class: 'dot-sep', 'aria-hidden': 'true' }, '·'),
    relTime(alert.ts));

  const chips = [];
  const blocks = [];
  for (const field of mergeFields(alert.fields)) {
    const lines = field.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
    if (lines.length > 1) {
      blocks.push(h('div', { class: 'field-block' },
        h('span', { class: 'field-block-name' }, field.name),
        h('div', { class: 'pill-list' }, lines.map(linePill))));
    } else {
      const chip = h('span', { class: 'field-chip' },
        field.name ? h('span', { class: 'field-chip-name' }, field.name) : null,
        h('span', { class: 'field-chip-value' }, inlineNodes(lines[0] || '')));
      const plain = plainText(lines[0] || '');
      setTip(chip, plain.length > 48 ? `${field.name}: ${plain}` : '');
      chips.push(chip);
    }
  }
  const links = (alert.links || []).map((l) => ({ ...l, href: safeUrl(l.url) })).filter((l) => l.href).map((l) => h('a', {
    class: 'link-chip', href: l.href, target: '_blank', rel: 'noopener noreferrer',
  }, h('span', null, l.label || 'Link'), icon('external-link', { size: 11 })));

  const delivery = h('span', { class: 'delivery-badge' });
  setDelivery(delivery, alert);
  const card = h('article', { class: ['alert-card', `kind-${kind}`], dataset: { key: alertKey(alert) },
    style: customColor ? { '--k': customColor } : null },
  thumb,
  h('div', { class: 'alert-main' },
    h('div', { class: 'alert-top' },
      h('span', { class: 'alert-badges' }, h('span', { class: 'kind-badge' }, alert.kind_label || KINDS[alert.kind] || alert.kind), delivery),
      alert.price ? h('span', { class: 'alert-price' }, alert.price) : null),
    title,
    meta,
    alert.description ? h('p', { class: 'alert-desc' }, alert.description) : null,
    chips.length ? h('div', { class: 'alert-fields' }, chips) : null,
    blocks,
    links.length ? h('div', { class: 'alert-links' }, links) : null));
  card.deliveryEl = delivery;
  return card;
}

/** Only trouble is shown: an alert Discord hasn't taken yet, or never took. */
const DELIVERY = {
  retrying: { label: 'Retrying Discord', icon: 'clock', tip: (err) => `Discord hasn’t taken this alert yet${err ? ` (${err})` : ''}. MonitorApp keeps trying.` },
  failed: { label: 'Not sent to Discord', icon: 'alert-circle', tip: (err) => `Discord didn’t take this alert${err ? `: ${err}` : ''}` },
};

function setDelivery(el, alert) {
  const state = DELIVERY[alert.discord] ? alert.discord : '';
  if (el.dataset.state === state && el.dataset.error === (alert.discord_error || '')) return;
  el.dataset.state = state;
  el.dataset.error = alert.discord_error || '';
  el.hidden = !state;
  el.className = state ? `delivery-badge is-${state}` : 'delivery-badge';
  el.replaceChildren(...(state ? [icon(DELIVERY[state].icon, { size: 12 }), DELIVERY[state].label] : []));
  setTip(el, state ? DELIVERY[state].tip(alert.discord_error) : '');
}

// --- Discord markdown in alert fields ----------------------------------------------------------
// Monitors format fields for Discord: [label](url) links, ~~struck~~ text, **bold**,
// `code` and backslash escapes. Rendered here as real links and styles, never as HTML.

const LINK = String.raw`\[((?:\\.|[^\]\\])+)\]\((https?:\/\/[^\s)]+)\)`;
const INLINE = new RegExp(`${LINK}|~~(.+?)~~|\\*\\*(.+?)\\*\\*|\`([^\`]+)\``, 'g');
const LINK_ONLY = new RegExp(`^${LINK}$`);

function unescapeMd(text) {
  return text.replace(/\\([\\[\]()*_~`|>#-])/g, '$1');
}

function plainText(text) {
  return unescapeMd(text.replace(INLINE, (m, label, url, struck, bold, code) => label ?? struck ?? bold ?? code ?? m));
}

function inlineNodes(text) {
  const out = [];
  let last = 0;
  for (const m of text.matchAll(INLINE)) {
    if (m.index > last) out.push(unescapeMd(text.slice(last, m.index)));
    const [, label, url, struck, bold, code] = m;
    if (label !== undefined) out.push(h('a', { href: url, target: '_blank', rel: 'noopener noreferrer' }, unescapeMd(label)));
    else if (struck !== undefined) out.push(h('s', null, unescapeMd(struck)));
    else if (bold !== undefined) out.push(h('strong', null, unescapeMd(bold)));
    else out.push(h('code', null, code));
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(unescapeMd(text.slice(last)));
  return out;
}

/** One line of a multi-line field (e.g. a size) as a pill; a lone link becomes a clickable pill. */
function linePill(line) {
  const link = line.match(LINK_ONLY);
  if (link) {
    const isCart = /\/cart\//.test(link[2]);
    return h('a', {
      class: 'size-pill is-link', href: link[2], target: '_blank', rel: 'noopener noreferrer',
      'data-tip': isCart ? 'Add to cart' : null,
    }, unescapeMd(link[1]));
  }
  return h('span', { class: ['size-pill', /~~.+?~~/.test(line) && 'is-out'] }, inlineNodes(line));
}

/** Discord splits long fields into continuations named with a zero-width space: join them back. */
function mergeFields(fields) {
  const out = [];
  for (const field of fields || []) {
    if (!field || field.value == null || field.value === '') continue;
    const name = String(field.name || '').replace(/​/g, '').trim();
    const value = String(field.value);
    if (!name && out.length) out[out.length - 1].value += `\n${value}`;
    else out.push({ name, value });
  }
  return out;
}
