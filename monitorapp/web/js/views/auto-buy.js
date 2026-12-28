// Auto-buy once: the Settings section (Valor address, on/off, locked items with "Allow
// another buy") and the notes under "Item to buy" in the task form.

import { api } from '../api.js';
import { store } from '../store.js';
import { confirmDialog, h, replaceContent, setHref, setText, toast, withBusy } from '../ui.js';
import { fmtDateTime, safeUrl } from '../format.js';
import { icon } from '../icons.js';

// The outcomes in autobuy.py. "Sent" is not "bought": MonitorApp can't see the checkout.
const OUTCOMES = {
  sending: { label: 'Waiting for Valor…', tone: 'is-warn' },
  accepted: { label: 'Quick task sent', tone: 'is-ok' },
  refused: { label: 'Refused by Valor', tone: 'is-bad' },
  unreachable: { label: 'Couldn’t reach Valor', tone: 'is-bad' },
  unknown: { label: 'No clear answer', tone: 'is-warn' },
};
const BEFORE_RESET = {
  accepted: 'Valor took the quick task, so you may already have this item. Check Valor and your orders first.',
  unknown: 'The quick task may have gone through. Check Valor before you reset this.',
};

const outcomeOf = (lock) => OUTCOMES[lock.outcome] || OUTCOMES.unknown;
const nameOf = (lock) => [lock.title, lock.size].filter(Boolean).join(' – ') || `Variant ${lock.variant_id}`;

// --- Settings → Auto-buy --------------------------------------------------------------------

/** `helpers` are the settings page's own builders. A phone sees the address but can't change it. */
export function createAutoBuySection({ section, row, boundInput, remote }) {
  const badge = h('span', { class: 'status-badge' });
  const address = remote ? h('code', { class: 'addr-url' })
    : boundInput('valor_url', { placeholder: 'http://192.168.1.50:PORT', attrs: { inputmode: 'url' } });
  const listError = h('div', { class: 'inline-result is-bad', hidden: true });
  const list = h('div', { class: 'device-list' });

  const el = section('cart', 'Auto-buy', 'Lets a Shopify task buy one chosen item, once, through Valor.',
    row('Status', null, h('div', null, badge)),
    row('Valor address', remote
      ? 'Only the computer running MonitorApp can change this.'
      : 'The computer Valor runs on and the port from its quick task link. Paste the whole link if you like. Leave empty to turn auto-buy off everywhere.', address),
    h('div', { class: 'setting-row is-stacked' },
      h('div', { class: 'callout auto-buy-care' },
        icon('alert-triangle', { size: 16 }),
        h('p', null,
          h('strong', null, 'This can spend real money. '),
          'One quick task can start several checkouts, so set Valor to ', h('strong', null, '1 profile and 1 checkout task'),
          ' and use a ', h('strong', null, 'low-limit card'),
          '. Valor must be open, and the store must be in its list. MonitorApp can’t see whether a checkout went through.'))),
    row('Locked items', 'Items that had their one try. Restocks still alert, but nothing more is bought until you allow it here.',
      h('div', { class: 'stack-sm' }, listError, list), { stacked: true }));
  el.classList.add('settings-auto-buy');

  function render() {
    const url = store.settings.valor_url || '';
    const { locks, error } = store.autoBuy;
    const state = error ? ['is-bad', 'alert-circle', 'Stopped: see Locked items below']
      : url ? ['is-ok', 'check', 'On for tasks with Auto-buy once'] : ['is-off', 'power', 'Off: no Valor address'];
    if (badge.dataset.key !== state.join('|')) {
      badge.dataset.key = state.join('|');
      badge.className = `status-badge ${state[0]}`;
      badge.replaceChildren(icon(state[1], { size: 12, strokeWidth: 2.25 }), state[2]);
    }
    if (remote) setText(address, url || 'Not set');
    listError.hidden = !error;
    listError.replaceChildren(icon('alert-circle', { size: 15 }), h('span', null, error));
    list.hidden = Boolean(error);
    const key = JSON.stringify(locks);
    if (list.dataset.key === key) return;
    list.dataset.key = key;
    replaceContent(list, locks.length ? locks.map(lockRow)
      : h('div', { class: 'device-empty' }, icon('cart', { size: 16 }), 'Nothing bought or tried yet.'));
  }

  store.on('auto-buy', render);
  store.on('settings', render);
  store.on('reset', render);
  render();
  return { el };
}

function lockRow(lock) {
  const outcome = outcomeOf(lock);
  const name = h('a', { class: 'lock-name' }, nameOf(lock));
  const url = safeUrl(lock.url);
  if (url) setHref(name, url);
  const reset = h('button', { type: 'button', class: 'btn btn-sm', disabled: lock.outcome === 'sending' }, 'Allow another buy');
  reset.addEventListener('click', () => resetLock(reset, lock));
  return h('div', { class: 'device-row lock-row', dataset: { key: lock.key } },
    h('div', { class: 'device-text' },
      h('div', { class: 'device-name' }, name),
      h('div', { class: 'device-meta' },
        h('span', { class: `lock-outcome ${outcome.tone}` }, outcome.label, lock.detail && lock.outcome !== 'accepted' ? ` (${lock.detail})` : ''),
        h('span', null, fmtDateTime(lock.ts)),
        h('span', null, lock.host))),
    reset);
}

async function resetLock(button, lock) {
  const fact = (label, value) => [h('dt', null, label), h('dd', null, value)];
  const ok = await confirmDialog({
    title: 'Allow another buy?',
    message: h('div', { class: 'confirm-message lock-confirm' },
      h('dl', { class: 'detail-list' },
        fact('Item', nameOf(lock)), fact('Store', lock.host), fact('Tried', fmtDateTime(lock.ts)),
        fact('Outcome', outcomeOf(lock).label + (lock.detail ? ` (${lock.detail})` : ''))),
      BEFORE_RESET[lock.outcome] ? h('p', null, h('strong', null, BEFORE_RESET[lock.outcome])) : null,
      h('p', null, 'Nothing is bought now, even if it’s in stock. The next time it sells out and comes back, a task with Auto-buy once on buys it one more time.')),
    confirmLabel: 'Allow another buy',
    danger: true,
  });
  if (!ok) return;
  await withBusy(button, async () => {
    try {
      store.setAutoBuy(await api.post('/api/auto-buy/reset', { key: lock.key, ts: lock.ts }));
      toast(`“${nameOf(lock)}” can be bought once more`);
    } catch (err) {
      toast(err.message, { type: 'error' });
      api.get('/api/auto-buy').then((status) => store.setAutoBuy(status), () => {});
    }
  });
}

// --- the task form ---------------------------------------------------------------------------

/**
 * What would keep auto-buy from working with the form as it is now, under "Item to buy".
 * Returns null for a store type without auto-buy, else {update()} to call on every change.
 */
export function attachAutoBuyNotes(controls) {
  const byKey = new Map(controls.map((c) => [c.field.key, c]));
  const item = byKey.get('auto_buy_item');
  if (!item || !byKey.has('auto_buy')) return null;
  const value = (key) => byKey.get(key)?.get();
  const box = h('div', { class: 'auto-buy-notes', 'aria-live': 'polite' });
  item.el.append(box);

  function notes() {
    const out = [];
    if (!store.settings.valor_url) out.push('There’s no Valor address yet, so nothing will be bought. Add it in Settings → Auto-buy, on the computer running MonitorApp.');
    const newOnly = value('new_only');
    const restocks = !newOnly && value('alert_restock');
    const sizes = !newOnly && value('alert_variant');
    const products = value('alert_new');
    if (!restocks && !sizes && !products) out.push('This can never buy anything: it goes by the alerts above. Turn on Restocks.');
    else if (newOnly) out.push('With New products only on, it buys only if the product is newly listed. A restock doesn’t alert and doesn’t buy.');
    else if (!restocks) out.push('Restocks is off above, so it won’t buy when this item is restocked.');
    if (String(value('keywords') || '').trim()) out.push('It buys only if the product matches this task’s keywords.');
    const lock = lockFor(value('url'), value('auto_buy_item'));
    if (lock) out.push(`This item already had its one try (${outcomeOf(lock).label.toLowerCase()}, ${fmtDateTime(lock.ts)}). To buy it again, allow it in Settings → Auto-buy.`);
    return out;
  }
  function update() {
    const lines = value('auto_buy') ? notes() : [];
    const key = JSON.stringify(lines);
    if (box.dataset.key === key) return;
    box.dataset.key = key;
    replaceContent(box, lines.map((line) => h('div', { class: 'inline-result is-warn' }, icon('alert-triangle', { size: 15 }), h('span', null, line))));
  }
  update();
  return { update };
}

/** The lock on the item typed into the form, if it has one (keys: autobuy.lock_key). */
function lockFor(url, item) {
  const found = /^\s*(\d+)\s*$|\/cart\/(\d+):1|[?&]variant=(\d+)/.exec(String(item || ''));
  const id = found && (found[1] || found[2] || found[3]);
  const host = String(url || '').trim().split(/\s/)[0].replace(/^[a-z]+:\/\//i, '').split(/[/?#]/)[0].toLowerCase().replace(/^www\./, '');
  return id ? store.autoBuy.locks.find((lock) => lock.key === `${host}/${id}`) : null;
}
