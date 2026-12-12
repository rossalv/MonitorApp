// DOM helpers and shared components: element builder, toasts, modals, drawer,
// tooltips, live relative times. All text goes in through textContent, so
// anything coming from a store or the server is rendered as plain text.

import { hasIcon, icon } from './icons.js';
import { fmtDateTime, safeColor, timeAgo } from './format.js';

// Keys set as DOM properties rather than attributes.
const PROPS = new Set(['value', 'checked', 'disabled', 'hidden', 'selected', 'indeterminate', 'textContent',
  'readOnly', 'required', 'open']);

/**
 * h('button', {class: 'btn', onclick: fn}, icon('plus'), 'Add')
 * Children may be nodes, strings, numbers, arrays, or null/false (skipped).
 */
export function h(tag, props = null, ...children) {
  const el = document.createElement(tag);
  if (props) setProps(el, props);
  append(el, children);
  return el;
}

export function setProps(el, props) {
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null) continue;
    if (key === 'class') el.className = classNames(value);
    else if (key === 'style') setStyle(el, value);
    else if (key === 'dataset') Object.assign(el.dataset, value);
    else if (key === 'href' && el.tagName === 'A') setHref(el, value);
    else if (key.startsWith('on') && typeof value === 'function') el.addEventListener(key.slice(2), value);
    else if (PROPS.has(key)) el[key] = value;
    else if (value !== false) el.setAttribute(key, value === true ? '' : String(value));
  }
}

// --- links -------------------------------------------------------------------------------
// A real href makes the browser show its URL in a bubble at the bottom left of the window
// whenever the pointer is over the link, which looks out of place in the app window. So a
// link keeps its address in data-href instead, and initLinks() follows it on click, middle
// click and Enter. h('a', { href }) does this by itself.

/** Point a link at `url` (an in-app '#/route' or an http(s) page, which opens in a new window). */
export function setHref(el, url) {
  el.removeAttribute('href');
  el.dataset.href = url;
  el.setAttribute('role', 'link');
  if (!el.hasAttribute('tabindex')) el.tabIndex = 0;
}

function followLink(url) {
  if (url.startsWith('#')) location.hash = url;
  else window.open(url, '_blank', 'noopener,noreferrer');
}

function linkFor(event) {
  if (event.defaultPrevented) return null;
  const link = event.target.closest?.('a[data-href]');
  return link && link.dataset.href ? link : null;
}

function initLinks() {
  document.addEventListener('click', (event) => {
    if (event.button !== 0) return;
    const link = linkFor(event);
    if (!link) return;
    event.preventDefault();
    const url = link.dataset.href;
    // Ctrl/Cmd/Shift+click on an in-app link opens it in a new window, as a real link would.
    if (url.startsWith('#') && (event.ctrlKey || event.metaKey || event.shiftKey)) window.open(`/${url}`, '_blank');
    else followLink(url);
  });
  document.addEventListener('auxclick', (event) => {
    if (event.button !== 1) return;
    const link = linkFor(event);
    if (!link) return;
    event.preventDefault();
    const url = link.dataset.href;
    window.open(url.startsWith('#') ? `/${url}` : url, '_blank', url.startsWith('#') ? '' : 'noopener,noreferrer');
  });
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.repeat) return;
    const link = linkFor(event);
    if (!link || link !== event.target) return;
    event.preventDefault();
    link.click();
  });
}

function setStyle(el, style) {
  if (typeof style === 'string') {
    el.setAttribute('style', style);
    return;
  }
  for (const [prop, value] of Object.entries(style)) {
    if (value == null) continue;
    if (prop.startsWith('--')) el.style.setProperty(prop, String(value));
    else el.style[prop] = value;
  }
}

export function classNames(value) {
  if (!value) return '';
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) return value.map(classNames).filter(Boolean).join(' ');
  return Object.entries(value).filter(([, on]) => on).map(([name]) => name).join(' ');
}

export function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false || child === true) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

/** Like el.replaceChildren(), but flattens arrays and skips null/false like h(). */
export function replaceContent(el, ...children) {
  el.replaceChildren();
  return append(el, children);
}

/**
 * Text with long unbroken values (URLs, paths, proxy addresses) made to wrap at sensible
 * points: a break opportunity after / . ? & = : _ - instead of anywhere mid-word.
 */
export function breakable(text) {
  const out = [];
  for (const part of String(text ?? '').split(/(\s+)/)) {
    if (part.length < 24) {
      out.push(part);
      continue;
    }
    part.split(/(?<=[/.?&=:_-])/).forEach((piece, i) => {
      if (i) out.push(document.createElement('wbr'));
      out.push(piece);
    });
  }
  return out;
}

/** Set text only when it changed (keeps selection and avoids layout work). */
export function setText(el, text) {
  const value = text == null ? '' : String(text);
  if (el.textContent !== value) el.textContent = value;
}

/** Set or clear a tooltip. */
export function setTip(el, text) {
  if (text) {
    if (el.dataset.tip !== text) el.dataset.tip = text;
  } else if ('tip' in el.dataset) {
    delete el.dataset.tip;
  }
}

/**
 * Name an icon-only control: aria-label for screen readers, plus a title and the
 * styled tooltip for everyone else (the tooltip hides the native title while it shows).
 */
export function setLabel(el, label) {
  el.setAttribute('aria-label', label);
  if ('tipTitle' in el.dataset) el.dataset.tipTitle = label; // its title is lifted while hovered
  else el.title = label;
  setTip(el, label);
}

let uidCount = 0;
export function uid(prefix = 'id') {
  uidCount += 1;
  return `${prefix}-${uidCount}`;
}

export function debounce(fn, wait = 200) {
  let timer = 0;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), wait);
  };
}

// --------------------------------------------------------------------------------
// Small building blocks
// --------------------------------------------------------------------------------

export function iconButton(name, label, onclick, { className = '', size = 16 } = {}) {
  const button = h('button', { type: 'button', class: ['icon-btn', className], onclick }, icon(name, { size }));
  setLabel(button, label);
  return button;
}

/**
 * A switch (styled checkbox). Returns the wrapper; the checkbox is `.input`.
 * Use as: 'span' when the switch sits inside another <label>.
 */
export function switchControl({ checked = false, onchange = null, label = '', id = uid('switch'), disabled = false, as = 'label' } = {}) {
  const input = h('input', { type: 'checkbox', role: 'switch', id, checked, disabled, onchange, 'aria-label': label || null });
  const el = h(as, { class: 'switch' }, input, h('span', { class: 'switch-track' }));
  el.input = input;
  return el;
}

/** Segmented control: [{value, label, icon}] -> el with el.setValue(v). */
export function segmented({ options, value, onchange, label = '', size = 'md', iconOnly = false }) {
  const el = h('div', { class: ['segmented', `segmented-${size}`], role: 'radiogroup', 'aria-label': label });
  const buttons = options.map((opt) => {
    const btn = h('button', {
      type: 'button', role: 'radio', class: 'segment', dataset: { value: opt.value },
      'aria-label': iconOnly ? opt.label : null, 'data-tip': iconOnly ? opt.label : null, title: iconOnly ? opt.label : null,
      onclick: () => {
        if (el.dataset.value === opt.value) return;
        el.setValue(opt.value);
        onchange?.(opt.value);
      },
    }, opt.icon ? icon(opt.icon, { size: 15 }) : null, iconOnly ? null : h('span', null, opt.label));
    return btn;
  });
  // Arrow keys move between options, like native radio buttons.
  el.addEventListener('keydown', (event) => {
    if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) return;
    event.preventDefault();
    const idx = buttons.findIndex((b) => b.dataset.value === el.dataset.value);
    const step = event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? -1 : 1;
    const next = buttons[(idx + step + buttons.length) % buttons.length];
    next.click();
    next.focus();
  });
  el.setValue = (v) => {
    el.dataset.value = v;
    for (const btn of buttons) {
      const on = btn.dataset.value === v;
      btn.setAttribute('aria-checked', String(on));
      btn.tabIndex = on ? 0 : -1;
    }
  };
  append(el, buttons);
  el.setValue(value);
  return el;
}

/** Store-type badge: colored tile with the type's icon, or its first letter. */
export function typeBadge(type, size = 'md') {
  const color = safeColor(type?.color);
  const name = type?.name || type?.type_name || type?.type || '?';
  const iconSize = { sm: 13, md: 16, lg: 20, xl: 24 }[size] || 16;
  const content = hasIcon(type?.icon)
    ? icon(type.icon, { size: iconSize, strokeWidth: 1.9 })
    : h('span', { class: 'type-letter' }, name.trim().charAt(0).toUpperCase() || '?');
  return h('span', { class: ['type-badge', `type-badge-${size}`], style: { '--c': color }, 'aria-hidden': 'true' }, content);
}

const STATUS_LABELS = { running: 'Running', starting: 'Starting', stopping: 'Stopping', error: 'Error', idle: 'Idle' };

export function statusPill(status = 'idle') {
  const pill = h('span', { class: 'pill' }, h('span', { class: 'pill-dot' }), h('span', { class: 'pill-label' }));
  setStatusPill(pill, status);
  return pill;
}

export function setStatusPill(pill, status) {
  const key = STATUS_LABELS[status] ? status : 'idle';
  if (pill.dataset.status === key) return;
  pill.dataset.status = key;
  pill.className = `pill pill-${key}`;
  pill.querySelector('.pill-label').textContent = STATUS_LABELS[key];
}

export function pageHeader(title, subtitle, ...actions) {
  return h('header', { class: 'page-header' },
    h('div', { class: 'page-heading' }, h('h1', { class: 'page-title' }, title), subtitle ? h('p', { class: 'page-subtitle' }, subtitle) : null),
    h('div', { class: 'page-actions' }, actions));
}

export function emptyState({ art = null, title, text = '', actions = [] }) {
  return h('div', { class: 'empty-state' },
    art ? h('div', { class: 'empty-art' }, art) : null,
    h('h3', { class: 'empty-title' }, title),
    text ? h('p', { class: 'empty-text' }, text) : null,
    actions.length ? h('div', { class: 'empty-actions' }, actions) : null);
}

export function spinner(size = 16) {
  return h('span', { class: 'spinner', style: { width: `${size}px`, height: `${size}px` }, 'aria-hidden': 'true' });
}

/** Put a button into a busy state (spinner, disabled) while `work` runs. */
export async function withBusy(button, work) {
  if (!button || button.classList.contains('is-busy')) return undefined;
  button.classList.add('is-busy');
  button.disabled = true;
  try {
    return await work();
  } finally {
    button.classList.remove('is-busy');
    button.disabled = false;
  }
}

export async function copyText(text, what = 'Copied') {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // Clipboard API can be unavailable in some app windows; fall back to a hidden textarea.
    const area = h('textarea', { class: 'visually-hidden' });
    area.value = text;
    document.body.append(area);
    area.select();
    document.execCommand('copy');
    area.remove();
  }
  toast(what, { key: 'copied', timeout: 1800 });
}

// --------------------------------------------------------------------------------
// Relative times that tick every second
// --------------------------------------------------------------------------------

export function relTime(ts, className = '') {
  const el = h('time', { class: ['reltime', className] });
  setRelTime(el, ts);
  return el;
}

export function setRelTime(el, ts, empty = '—') {
  const key = ts ? String(ts) : '';
  if (el.dataset.ts === key && el.textContent) return;
  if (ts) {
    el.dataset.ts = key;
    el.dateTime = new Date(ts).toISOString();
    el.dataset.tip = fmtDateTime(ts);
    el.textContent = timeAgo(ts);
  } else {
    el.dataset.ts = '';
    el.removeAttribute('datetime');
    delete el.dataset.tip;
    el.textContent = empty;
  }
}

function tickRelativeTimes() {
  const now = Date.now();
  const nodes = document.querySelectorAll('.page.is-active time[data-ts], .drawer time[data-ts], .modal time[data-ts]');
  for (const el of nodes) {
    if (!el.dataset.ts) continue;
    const text = timeAgo(Number(el.dataset.ts), now);
    if (el.textContent !== text) el.textContent = text;
  }
}

// --------------------------------------------------------------------------------
// Toasts (bottom-right)
// --------------------------------------------------------------------------------

const TOAST_ICONS = { success: 'check-circle', error: 'alert-circle', info: 'info', warning: 'alert-triangle' };
const keyedToasts = new Map();

function toastHost() {
  let host = document.getElementById('toasts');
  if (!host) {
    host = h('div', { id: 'toasts', class: 'toasts', 'aria-live': 'polite' });
    document.body.append(host);
  }
  return host;
}

/**
 * toast('Saved') / toast(err.message, {type: 'error'})
 * `key` makes repeated toasts (e.g. "Saved") refresh one toast instead of stacking.
 */
export function toast(message, { type = 'success', title = '', timeout, key = '' } = {}) {
  const duration = timeout ?? (type === 'error' ? 6000 : 3200);
  const existing = key && keyedToasts.get(key);
  if (existing && existing.el.isConnected) {
    existing.restart(duration);
    return existing;
  }
  const host = toastHost();
  const el = h('div', { class: ['toast', `toast-${type}`], role: type === 'error' ? 'alert' : 'status' },
    h('span', { class: 'toast-icon' }, icon(TOAST_ICONS[type] || 'info', { size: 17 })),
    h('div', { class: 'toast-text' }, title ? h('strong', { class: 'toast-title' }, title) : null, h('span', null, message)),
    iconButton('x', 'Dismiss', () => handle.dismiss(), { className: 'toast-close', size: 14 }));
  let timer = 0;
  const handle = {
    el,
    dismiss() {
      clearTimeout(timer);
      if (key) keyedToasts.delete(key);
      el.classList.remove('is-in');
      el.classList.add('is-out');
      setTimeout(() => el.remove(), 220);
    },
    restart(ms) {
      clearTimeout(timer);
      timer = setTimeout(() => handle.dismiss(), ms);
    },
  };
  el.addEventListener('mouseenter', () => clearTimeout(timer));
  el.addEventListener('mouseleave', () => handle.restart(1800));
  host.append(el);
  while (host.children.length > 4) host.firstElementChild.remove();
  requestAnimationFrame(() => el.classList.add('is-in'));
  handle.restart(duration);
  if (key) keyedToasts.set(key, handle);
  return handle;
}

/** Remove every toast at once, e.g. when the whole screen changes. */
export function dismissToasts() {
  keyedToasts.clear();
  document.getElementById('toasts')?.replaceChildren();
}

// --------------------------------------------------------------------------------
// Layers: modals and the drawer. Esc closes the top one; Tab stays inside the top one.
// --------------------------------------------------------------------------------

const layers = [];

export function hasOpenLayer() {
  return layers.length > 0;
}

/** Close every modal and the drawer (e.g. when a phone is signed out). */
export function closeAllLayers() {
  for (const layer of [...layers].reverse()) layer.close();
}

export function hasOpenModal() {
  return layers.some((layer) => layer.kind === 'modal');
}

const FOCUSABLE = 'a[href], a[data-href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function focusables(root) {
  return [...root.querySelectorAll(FOCUSABLE)].filter((el) => el.offsetParent !== null || el === document.activeElement);
}

function onLayerKeydown(event) {
  const top = layers[layers.length - 1];
  if (!top) return;
  if (event.key === 'Escape' && !event.defaultPrevented) {
    event.preventDefault();
    top.close();
  } else if (event.key === 'Tab') {
    const items = focusables(top.el);
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    const active = document.activeElement;
    // The drawer itself holds focus right after it opens; it counts as outside its items.
    const inside = active !== top.el && top.el.contains(active);
    if (event.shiftKey && (active === first || !inside)) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (active === last || !inside)) {
      event.preventDefault();
      first.focus();
    }
  }
}

function removeLayer(layer) {
  const idx = layers.indexOf(layer);
  if (idx > -1) layers.splice(idx, 1);
}

/**
 * A double-click that opens a layer (a task row, "New task", a delete button) lands its
 * second click on the new layer's backdrop: that click must neither close the layer
 * nor take focus out of it. Only the backdrop itself, not the dialog inside it.
 */
function ignoreSecondClick(backdrop) {
  backdrop.addEventListener('mousedown', (event) => {
    if (event.detail > 1 && event.target === backdrop) event.preventDefault();
  });
}

/**
 * Open a modal dialog. Returns {el, body, footer, lead, setTitle, setFooter, close}.
 * `lead` is a slot left of the title (e.g. a back button).
 */
export function openModal({ title = '', subtitle = '', size = 'md', className = '', onClose = null } = {}) {
  const returnFocus = document.activeElement;
  const titleEl = h('h2', { class: 'modal-title', id: uid('modal-title') });
  const subtitleEl = h('p', { class: 'modal-subtitle' });
  const lead = h('div', { class: 'modal-lead' });
  const header = h('header', { class: 'modal-header' },
    lead,
    h('div', { class: 'modal-heading' }, titleEl, subtitleEl),
    iconButton('x', 'Close', () => layer.close(), { className: 'modal-close' }));
  const body = h('div', { class: 'modal-body' });
  const footer = h('footer', { class: 'modal-footer', hidden: true });
  const el = h('div', {
    class: ['modal', `modal-${size}`, className], role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': titleEl.id,
  }, header, body, footer);
  const backdrop = h('div', { class: 'modal-backdrop' }, el);
  let pointerDownOnBackdrop = false;
  backdrop.addEventListener('pointerdown', (event) => { pointerDownOnBackdrop = event.target === backdrop; });
  ignoreSecondClick(backdrop);
  backdrop.addEventListener('click', (event) => {
    if (event.target === backdrop && pointerDownOnBackdrop && event.detail <= 1) layer.close();
  });

  let closed = false;
  const layer = {
    kind: 'modal', el, body, footer, lead, header,
    onClose,
    setTitle(text, sub = '') {
      titleEl.textContent = text;
      subtitleEl.textContent = sub;
      subtitleEl.hidden = !sub;
    },
    setFooter(...nodes) {
      footer.replaceChildren();
      append(footer, nodes);
      footer.hidden = footer.childElementCount === 0;
    },
    close(result) {
      if (closed) return;
      closed = true;
      removeLayer(layer);
      backdrop.classList.remove('is-open');
      setTimeout(() => backdrop.remove(), 180);
      if (returnFocus && returnFocus.isConnected) returnFocus.focus({ preventScroll: true });
      layer.onClose?.(result);
    },
  };
  layer.setTitle(title, subtitle);
  layers.push(layer);
  document.body.append(backdrop);
  requestAnimationFrame(() => backdrop.classList.add('is-open'));
  return layer;
}

/** Focus the first field (or the given element) of a modal once it is visible. */
export function focusInside(root, preferred = null) {
  setTimeout(() => {
    // The dialog may already be closed again (Esc right after opening).
    if (!layers.some((layer) => layer.el === root || layer.el.contains(root))) return;
    const target = preferred || root.querySelector('[autofocus]') || focusables(root.querySelector('.modal-body') || root)[0];
    target?.focus({ preventScroll: true });
  }, 40);
}

/** Ask before something destructive. Resolves true when confirmed. */
export function confirmDialog({ title, message, confirmLabel = 'Confirm', cancelLabel = 'Cancel', danger = false }) {
  return new Promise((resolve) => {
    let confirmed = false;
    const modal = openModal({ title, size: 'sm', className: 'modal-confirm', onClose: () => resolve(confirmed) });
    modal.body.append(typeof message === 'string' ? h('p', { class: 'confirm-message' }, message) : message);
    const ok = h('button', {
      type: 'button', class: ['btn', danger ? 'btn-danger' : 'btn-primary'],
      onclick: () => { confirmed = true; modal.close(); },
    }, confirmLabel);
    modal.setFooter(h('button', { type: 'button', class: 'btn', onclick: () => modal.close() }, cancelLabel), ok);
    focusInside(modal.el, ok);
  });
}

/** Right-side drawer. Only one is open at a time. */
export function openDrawer({ className = '', label = 'Details', onClose = null } = {}) {
  for (const layer of [...layers]) if (layer.kind === 'drawer') layer.close();
  const returnFocus = document.activeElement;
  const el = h('aside', { class: ['drawer', className], role: 'dialog', 'aria-modal': 'true', 'aria-label': label, tabindex: '-1' });
  const scrim = h('div', { class: 'drawer-scrim', onclick: (event) => { if (event.detail <= 1) layer.close(); } });
  ignoreSecondClick(scrim);
  let closed = false;
  const layer = {
    kind: 'drawer', el, onClose,
    close() {
      if (closed) return;
      closed = true;
      removeLayer(layer);
      el.classList.remove('is-open');
      scrim.classList.remove('is-open');
      setTimeout(() => { el.remove(); scrim.remove(); }, 220);
      if (returnFocus && returnFocus.isConnected) returnFocus.focus({ preventScroll: true });
      layer.onClose?.();
    },
  };
  layers.push(layer);
  document.body.append(scrim, el);
  requestAnimationFrame(() => {
    el.classList.add('is-open');
    scrim.classList.add('is-open');
    el.focus({ preventScroll: true });
  });
  return layer;
}

// --------------------------------------------------------------------------------
// Tooltips: one floating element for every [data-tip] in the page.
// --------------------------------------------------------------------------------

// Keep in sync with the breakpoints in layout.css (icon rail) and phone.css (bottom tab bar).
const RAIL_QUERY = window.matchMedia('(max-width: 1100px) and (min-width: 761px)');
export const PHONE_QUERY = window.matchMedia('(max-width: 760px)');

function initTooltips() {
  const tip = h('div', { class: 'tooltip', role: 'tooltip' });
  document.body.append(tip);
  let target = null;
  let timer = 0;

  const place = () => {
    if (!target) return;
    const rect = target.getBoundingClientRect();
    const box = tip.getBoundingClientRect();
    const gap = 8;
    let top;
    let left;
    if (target.dataset.tipPos === 'right') {
      left = rect.right + gap;
      top = rect.top + rect.height / 2 - box.height / 2;
    } else {
      top = rect.top - box.height - gap;
      if (top < 6) top = rect.bottom + gap;
      left = rect.left + rect.width / 2 - box.width / 2;
    }
    left = Math.max(6, Math.min(left, window.innerWidth - box.width - 6));
    top = Math.max(6, Math.min(top, window.innerHeight - box.height - 6));
    tip.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
  };
  const show = (el) => {
    const text = el.dataset.tip;
    if (!text || !el.isConnected) return;
    // Nav labels only need a tooltip when the sidebar is collapsed to icons.
    if (el.dataset.tipWhen === 'rail' && !RAIL_QUERY.matches) return;
    // Text that repeats itself as a tooltip only while it is cut off with an ellipsis.
    if (el.dataset.tipWhen === 'truncated' && el.scrollWidth <= el.clientWidth + 1) return;
    target = el;
    tip.textContent = text;
    tip.classList.add('is-visible');
    place();
  };
  const hide = () => {
    clearTimeout(timer);
    target = null;
    tip.classList.remove('is-visible');
  };

  // Controls with both a title and a tooltip would show two tooltips on hover, so
  // the title is lifted off while the pointer is over the control and put back after.
  let hovered = null;
  const liftTitle = (el) => {
    if (el && el.hasAttribute('title')) {
      el.dataset.tipTitle = el.title;
      el.removeAttribute('title');
    }
  };
  const restoreTitle = (el) => {
    if (el && 'tipTitle' in el.dataset) {
      el.title = el.dataset.tipTitle;
      delete el.dataset.tipTitle;
    }
  };

  document.addEventListener('pointerover', (event) => {
    // A tap is a pointerover too: on touch screens a tooltip would stay up after the tap.
    if (event.pointerType === 'touch') {
      hide();
      return;
    }
    const el = event.target.closest?.('[data-tip]');
    if (el !== hovered) {
      restoreTitle(hovered);
      liftTitle(el);
      hovered = el;
    }
    if (el === target) return;
    clearTimeout(timer);
    if (!el) {
      hide();
      return;
    }
    const wasVisible = Boolean(target);
    target = null;
    timer = setTimeout(() => show(el), wasVisible ? 0 : 280);
  });
  document.documentElement.addEventListener('pointerleave', () => {
    restoreTitle(hovered);
    hovered = null;
    hide();
  });
  document.addEventListener('focusin', (event) => {
    const el = event.target.closest?.('[data-tip]');
    if (el && el.matches(':focus-visible')) show(el);
  });
  document.addEventListener('focusout', hide);
  document.addEventListener('pointerdown', hide);
  window.addEventListener('scroll', hide, true);
}

/** Call once at startup. */
export function initUi() {
  initTooltips();
  initLinks();
  document.addEventListener('keydown', onLayerKeydown);
  setInterval(tickRelativeTimes, 1000);
}
