// Form controls built from a store type's field list (TypeMeta.fields), so a new
// monitor plugin gets its "New task" form without any front-end changes.
//
// Field kinds: text | url | textarea | number | toggle | select | keywords | password

import { h, setLabel, switchControl, uid } from './ui.js';
import { icon } from './icons.js';
import { countLines, plural } from './format.js';

const KEYWORD_HINTS = [
  { label: '+include', insert: '+', tip: 'Must contain this word, e.g. +dunk' },
  { label: '-exclude', insert: '-', tip: 'Must not contain this word, e.g. -kids' },
  { label: 'a|b', insert: '|', tip: 'Either word matches, e.g. jordan|yeezy', inline: true },
];

// Plugin help text spells out syntax such as +word, -word, a|b, a+b, /a/path or ?name=. Those
// tokens are shown as code so they never break across lines (a lone "-" at a line end
// reads as a dash, not as part of "-word").
const HELP_TOKEN = /(^|[\s(“"'])([+-][\p{L}\p{N}_]+|[\p{L}\p{N}_]+(?:[|+][\p{L}\p{N}_]+)+|\/[\w-]+(?:\/[\w.-]+)+|\?\w+=)(?=$|[\s,.;:)”"'])/gu;

export function helpText(text) {
  const source = String(text || '');
  const out = [];
  let last = 0;
  for (const match of source.matchAll(HELP_TOKEN)) {
    const start = match.index + match[1].length;
    if (start > last) out.push(source.slice(last, start));
    out.push(h('code', { class: 'help-code' }, match[2]));
    last = start + match[2].length;
  }
  if (last < source.length) out.push(source.slice(last));
  return out;
}

/**
 * A labelled field wrapper: label, control, help, error message.
 * Returns {el, setError(msg)} so callers can build custom fields that look the same.
 */
export function fieldShell({ id, label, required = false, help = '', control, extra = null, labelAside = null }) {
  const errorEl = h('div', { class: 'field-error', id: `${id}-error`, role: 'alert', hidden: true });
  const helpId = help ? `${id}-help` : '';
  const el = h('div', { class: 'field' },
    h('div', { class: 'field-label-row' },
      h('label', { class: 'field-label', for: id }, label, required ? h('span', { class: 'field-required', 'aria-hidden': 'true' }, '*') : null),
      labelAside),
    control,
    extra,
    help ? h('div', { class: 'field-help', id: helpId }, typeof help === 'string' ? helpText(help) : help) : null,
    errorEl);
  const input = () => el.querySelector(`#${CSS.escape(id)}`);
  if (helpId) input()?.setAttribute('aria-describedby', helpId);
  return {
    el,
    setError(message) {
      el.classList.toggle('has-error', Boolean(message));
      errorEl.textContent = message || '';
      errorEl.hidden = !message;
      const target = input();
      if (target) {
        if (message) target.setAttribute('aria-invalid', 'true');
        else target.removeAttribute('aria-invalid');
        const described = [helpId, message ? errorEl.id : ''].filter(Boolean).join(' ');
        if (described) target.setAttribute('aria-describedby', described);
        else target.removeAttribute('aria-describedby');
      }
    },
  };
}

/** A text input with an optional icon and suffix, e.g. [ 30 | sec ]. */
export function inputWithAffix(input, { prefixIcon = null, suffix = null } = {}) {
  return h('div', { class: ['input-affix', prefixIcon && 'has-prefix', suffix && 'has-suffix'] },
    prefixIcon ? h('span', { class: 'input-prefix' }, icon(prefixIcon, { size: 15 })) : null,
    input,
    suffix ? h('span', { class: 'input-suffix' }, suffix) : null);
}

/**
 * Render one TypeMeta field.
 * Returns {field, el, get(), focus(), setError(msg), isToggle, compact}.
 * `onInput` fires on every change (used for the live "creates N tasks" hint).
 */
export function renderField(field, value, { editing = false, onInput = null } = {}) {
  const id = uid(`field-${field.key}`);
  const initial = value === undefined || value === null ? field.default : value;
  const changed = () => onInput?.();

  if (field.kind === 'toggle') return renderToggle(field, id, initial, changed);

  let input;
  let extra = null;
  let get;
  const multi = field.multi && !editing && (field.kind === 'url' || field.kind === 'textarea');
  const common = { id, class: 'input', placeholder: field.placeholder || null, oninput: changed, autocomplete: 'off' };

  if (multi || field.kind === 'textarea') {
    input = h('textarea', { ...common, class: 'input textarea', rows: multi ? 3 : 4, spellcheck: 'false' });
    input.value = initial == null ? '' : String(initial);
    get = () => input.value;
    if (multi) {
      const count = h('span', { class: 'multi-count', 'aria-live': 'polite' });
      extra = h('div', { class: 'multi-hint' }, count);
      const update = () => {
        const n = countLines(input.value, field.kind);
        count.textContent = n > 1 ? `→ creates ${plural(n, 'task')}` : '';
        extra.hidden = n <= 1;
      };
      input.addEventListener('input', update);
      update();
    }
  } else if (field.kind === 'number') {
    input = h('input', { ...common, type: 'number', inputmode: 'decimal', step: 'any', min: field.min ?? null, max: field.max ?? null });
    input.value = initial == null ? '' : String(initial);
    get = () => (input.value.trim() === '' ? '' : Number(input.value));
  } else if (field.kind === 'select') {
    input = h('select', { id, class: 'select', onchange: changed },
      (field.options || []).map((opt) => h('option', { value: opt.value }, opt.label ?? opt.value)));
    input.value = initial == null ? (field.options?.[0]?.value ?? '') : String(initial);
    get = () => input.value;
  } else if (field.kind === 'password') {
    input = h('input', { ...common, type: 'password', spellcheck: 'false' });
    input.value = initial == null ? '' : String(initial);
    const reveal = h('button', { type: 'button', class: 'input-reveal' }, icon('eye', { size: 15 }));
    setLabel(reveal, 'Show');
    reveal.addEventListener('click', () => {
      const hidden = input.type === 'password';
      input.type = hidden ? 'text' : 'password';
      reveal.replaceChildren(icon(hidden ? 'eye-off' : 'eye', { size: 15 }));
      setLabel(reveal, hidden ? 'Hide' : 'Show');
    });
    input = h('div', { class: 'input-affix has-suffix-button' }, input, reveal);
    get = () => input.querySelector('input').value;
  } else {
    const isUrl = field.kind === 'url';
    input = h('input', { ...common, type: 'text', inputmode: isUrl ? 'url' : null, spellcheck: isUrl || field.kind === 'keywords' ? 'false' : null });
    input.value = initial == null ? '' : String(initial);
    get = () => input.value;
    if (field.kind === 'keywords') extra = keywordHints(input, changed);
  }

  const shell = fieldShell({ id, label: field.label, required: field.required, help: field.help, control: input, extra });
  shell.el.dataset.key = field.key;
  // Numbers are short; a full-width box makes them look like free text.
  if (field.kind === 'number') shell.el.classList.add('field-number');
  const focusTarget = input.matches('input, textarea, select') ? input : input.querySelector('input');
  return {
    field, el: shell.el, get, setError: shell.setError, isToggle: false,
    focus: () => focusTarget.focus(),
    setDisabled: (off) => setDisabled(shell.el, off),
  };
}

function setDisabled(el, off) {
  el.classList.toggle('is-disabled', off);
  for (const control of el.querySelectorAll('input, textarea, select, button')) control.disabled = off;
}

/**
 * Grey out fields whose `disabled_by` toggle is on (e.g. Shopify's "New products only"
 * makes the restock toggles moot). `disabled_by` is one toggle key or a list of them:
 * the field is greyed while any of them is on. Values are kept and still sent, so
 * turning the toggle off again brings them back as they were. A field with `shown_by`
 * (one toggle key) is only there while that toggle is on.
 */
export function linkDisabledFields(controls) {
  for (const c of controls) {
    const shower = controls.find((o) => o.isToggle && o.field.key === c.field.shown_by);
    if (shower) {
      const show = () => { c.el.hidden = !shower.get(); };
      shower.el.addEventListener('change', show);
      show();
    }
    const keys = [].concat(c.field.disabled_by || []);
    const owners = controls.filter((o) => o.isToggle && keys.includes(o.field.key));
    if (!owners.length) continue;
    const update = () => {
      const on = owners.find((o) => Boolean(o.get()));
      c.setDisabled(Boolean(on));
      if (on) c.el.title = `Doesn't apply while “${on.field.label}” is on`;
      else c.el.removeAttribute('title');
    };
    for (const owner of owners) owner.el.addEventListener('change', update);
    update();
  }
}

function renderToggle(field, id, initial, changed) {
  const sw = switchControl({ id, checked: Boolean(initial), onchange: changed, as: 'span' });
  const el = h('label', { class: ['toggle-tile', field.help && 'has-help'], for: id, dataset: { key: field.key } },
    h('span', { class: 'toggle-text' },
      h('span', { class: 'toggle-label' }, field.label),
      field.help ? h('span', { class: 'toggle-help' }, helpText(field.help)) : null),
    sw);
  return {
    field, el, isToggle: true, compact: !field.help,
    get: () => sw.input.checked,
    focus: () => sw.input.focus(),
    setError: () => {},
    setDisabled: (off) => setDisabled(el, off),
  };
}

/** Clickable syntax chips under a keywords input: they insert +, - or |. */
function keywordHints(input, changed) {
  const insert = (hint) => {
    const { value } = input;
    const start = input.selectionStart ?? value.length;
    const end = input.selectionEnd ?? value.length;
    let text = hint.insert;
    if (!hint.inline) {
      // Start a new comma-separated term unless the caret is already at one.
      const before = value.slice(0, start).trimEnd();
      if (before && !before.endsWith(',')) text = `, ${text}`;
      else if (before) text = ` ${text}`;
    }
    input.value = value.slice(0, start) + text + value.slice(end);
    const caret = start + text.length;
    input.focus();
    input.setSelectionRange(caret, caret);
    changed();
  };
  return h('div', { class: 'syntax-hints' },
    h('span', { class: 'syntax-label' }, 'Syntax'),
    KEYWORD_HINTS.map((hint) => h('button', {
      type: 'button', class: 'syntax-chip', dataset: { tip: hint.tip },
      onmousedown: (event) => event.preventDefault(), // keep the caret where it is
      onclick: () => insert(hint),
    }, hint.label)));
}
