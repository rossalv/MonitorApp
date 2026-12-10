// Form controls built from a store type's field list (TypeMeta.fields), so a new
// monitor plugin gets its "New task" form without any front-end changes.
//
// Field kinds: text | url | textarea | number | toggle | select | keywords | password

import { h, setTip, switchControl, uid } from './ui.js';
import { icon } from './icons.js';
import { countLines, plural } from './format.js';

const KEYWORD_HINTS = [
  { label: '+include', insert: '+', tip: 'Must contain this word, e.g. +dunk' },
  { label: '-exclude', insert: '-', tip: 'Must not contain this word, e.g. -kids' },
  { label: 'a|b', insert: '|', tip: 'Either word matches, e.g. jordan|yeezy', inline: true },
];

/**
 * A labelled field wrapper: label, control, help, error message.
 * Returns {el, setError(msg)} so callers can build custom fields that look the same.
 */
export function fieldShell({ id, label, required = false, help = '', control, extra = null, labelAside = null }) {
  const errorEl = h('div', { class: 'field-error', id: `${id}-error`, role: 'alert', hidden: true });
  const el = h('div', { class: 'field' },
    h('div', { class: 'field-label-row' },
      h('label', { class: 'field-label', for: id }, label, required ? h('span', { class: 'field-required', 'aria-hidden': 'true' }, '*') : null),
      labelAside),
    control,
    extra,
    help ? h('div', { class: 'field-help' }, help) : null,
    errorEl);
  return {
    el,
    setError(message) {
      el.classList.toggle('has-error', Boolean(message));
      errorEl.textContent = message || '';
      errorEl.hidden = !message;
      const input = el.querySelector(`#${CSS.escape(id)}`);
      if (input) {
        if (message) {
          input.setAttribute('aria-invalid', 'true');
          input.setAttribute('aria-describedby', errorEl.id);
        } else {
          input.removeAttribute('aria-invalid');
          input.removeAttribute('aria-describedby');
        }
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
    const reveal = h('button', { type: 'button', class: 'input-reveal', 'aria-label': 'Show', dataset: { tip: 'Show' } }, icon('eye', { size: 15 }));
    reveal.addEventListener('click', () => {
      const hidden = input.type === 'password';
      input.type = hidden ? 'text' : 'password';
      reveal.replaceChildren(icon(hidden ? 'eye-off' : 'eye', { size: 15 }));
      const label = hidden ? 'Hide' : 'Show';
      reveal.setAttribute('aria-label', label);
      setTip(reveal, label);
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
  };
}

function renderToggle(field, id, initial, changed) {
  const sw = switchControl({ id, checked: Boolean(initial), onchange: changed, as: 'span' });
  const el = h('label', { class: ['toggle-tile', field.help && 'has-help'], for: id, dataset: { key: field.key } },
    h('span', { class: 'toggle-text' },
      h('span', { class: 'toggle-label' }, field.label),
      field.help ? h('span', { class: 'toggle-help' }, field.help) : null),
    sw);
  return {
    field, el, isToggle: true, compact: !field.help,
    get: () => sw.input.checked,
    focus: () => sw.input.focus(),
    setError: () => {},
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
