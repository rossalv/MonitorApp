// "New task" / "Edit task" modal: pick a store type, then fill a form generated
// from that type's fields.

import { api } from '../api.js';
import { store } from '../store.js';
import { h, openModal, focusInside, iconButton, replaceContent, switchControl, toast, typeBadge, withBusy, uid } from '../ui.js';
import { fieldShell, inputWithAffix, linkDisabledFields, renderField } from '../forms.js';
import { countLines, fmtDuration, msToSeconds, plural, safeColor } from '../format.js';
import { icon } from '../icons.js';
import { attachAutoBuyNotes } from './auto-buy.js';
import { openProxyEditor } from './proxy-dialogs.js';

/** Open the editor: no task = create (store picker first), a task = edit it. */
export function openTaskEditor({ task = null } = {}) {
  const types = store.meta.monitor_types || [];
  if (!types.length) {
    toast('No store types are installed. Check the monitors folder.', { type: 'error' });
    return null;
  }
  const modal = openModal({ size: 'lg', className: 'task-editor' });
  if (task) {
    const type = store.type(task.type);
    if (!type) {
      modal.close();
      toast(`The “${task.type_name || task.type}” store type isn't installed, so this task can't be edited.`, { type: 'error' });
      return null;
    }
    showForm(modal, type, task);
  } else if (types.length === 1) {
    showForm(modal, types[0], null);
  } else {
    showPicker(modal, types);
  }
  return modal;
}

function showPicker(modal, types) {
  modal.el.dataset.step = 'pick';
  modal.setTitle('New task', 'Choose the store you want to monitor.');
  modal.lead.replaceChildren();
  const cards = types.map((type) => h('button', {
    type: 'button', class: 'type-card', style: { '--c': safeColor(type.color) },
    onclick: () => showForm(modal, type, null, { fromPicker: true }),
  },
  typeBadge(type, 'xl'),
  h('span', { class: 'type-card-text' },
    h('span', { class: 'type-card-name' }, type.name),
    h('span', { class: 'type-card-desc' }, type.description || '')),
  icon('chevron-right', { size: 18, className: 'type-card-arrow' })));
  modal.body.replaceChildren(h('div', { class: 'type-grid' }, cards));
  modal.setFooter();
  modal.body.scrollTop = 0;
  focusInside(modal.el, cards[0]);
}

function showForm(modal, type, task, { fromPicker = false } = {}) {
  const editing = Boolean(task);
  modal.el.dataset.step = 'form';
  modal.setTitle(editing ? 'Edit task' : `New ${type.name} task`, type.description || '');
  replaceContent(modal.lead,
    fromPicker ? iconButton('chevron-left', 'Back to store types', () => showPicker(modal, store.meta.monitor_types), { className: 'modal-back' }) : null,
    typeBadge(type, 'lg'));

  const config = task?.config || {};
  let autoBuyNotes = null;
  const onInput = () => {
    refreshSubmitLabel();
    autoBuyNotes?.update();
  };
  const controls = type.fields.map((field) => renderField(field, config[field.key], { editing, onInput }));
  linkDisabledFields(controls);
  autoBuyNotes = attachAutoBuyNotes(controls);
  const main = controls.filter((c) => !c.field.advanced);
  const advanced = controls.filter((c) => c.field.advanced);

  // --- common settings ---------------------------------------------------------
  const nameId = uid('task-name');
  const nameInput = h('input', { id: nameId, class: 'input', maxlength: 80, autocomplete: 'off',
    placeholder: 'Automatic: named after the store' });
  nameInput.value = task?.name || '';
  const nameField = fieldShell({ id: nameId, label: 'Task name', control: nameInput });

  const minS = msToSeconds(type.min_delay_ms);
  const defaultMs = Math.max(type.default_delay_ms || 0, Number(store.settings.default_delay_ms) || 0);
  const delayId = uid('task-delay');
  const delayInput = h('input', { id: delayId, class: 'input', type: 'number', inputmode: 'decimal', step: 'any', min: minS });
  delayInput.value = String(msToSeconds(task ? task.delay_ms : defaultMs));
  const delayField = fieldShell({
    id: delayId, label: 'Check every', control: inputWithAffix(delayInput, { suffix: 'seconds' }),
    help: `Recommended ${fmtDuration(type.default_delay_ms)} or slower. Minimum ${fmtDuration(type.min_delay_ms)}.`,
  });

  let proxySelect = null;
  let proxyField = null;
  if (type.supports_proxies) {
    const proxyId = uid('task-proxy');
    proxySelect = h('select', { id: proxyId, class: 'select' });
    const fillProxies = (selected) => {
      replaceContent(proxySelect, h('option', { value: '' }, 'No proxies (your IP)'),
        store.proxyLists.map((p) => h('option', { value: p.id }, `${p.name} · ${plural(p.count, 'proxy', 'proxies')}`)));
      proxySelect.value = selected && store.proxyList(selected) ? selected : '';
    };
    fillProxies(task?.proxy_list_id || '');
    const newList = h('button', { type: 'button', class: 'link-btn' }, icon('plus', { size: 13 }), 'New list');
    newList.addEventListener('click', () => openProxyEditor({ onSaved: (view) => fillProxies(view.id) }));
    proxyField = fieldShell({ id: proxyId, label: 'Proxy list', control: proxySelect, labelAside: newList,
      help: 'Each request goes through the next proxy in the list.' });
  }

  const webhookId = uid('task-webhook');
  const webhookInput = h('input', { id: webhookId, class: 'input', spellcheck: 'false', autocomplete: 'off', inputmode: 'url',
    placeholder: store.settings.webhook_url ? 'Uses your default webhook' : 'No default webhook yet: add one in Settings' });
  webhookInput.value = task?.webhook_url || '';
  const webhookField = fieldShell({ id: webhookId, label: 'Discord webhook for this task', control: webhookInput,
    help: 'Send this task’s alerts to a different channel. Leave empty to use the default.' });

  // --- layout ---------------------------------------------------------------------
  const banner = h('div', { class: 'form-banner', role: 'alert', hidden: true });
  const advancedBody = h('div', { class: 'form-section-body' }, layoutControls(advanced), webhookField.el);
  const advancedBox = h('details', { class: 'advanced' },
    h('summary', null, icon('chevron-right', { size: 15, className: 'advanced-chevron' }), 'Advanced',
      h('span', { class: 'advanced-count' }, plural(advanced.length + 1, 'option'))),
    advancedBody);
  const formId = uid('task-form');
  const form = h('form', { id: formId, class: 'form task-form', novalidate: true },
    banner,
    h('section', { class: 'form-section' }, h('div', { class: 'form-section-body' }, layoutControls(main))),
    h('section', { class: 'form-section' },
      h('h3', { class: 'form-section-title' }, 'Monitoring'),
      h('div', { class: 'form-section-body' },
        nameField.el,
        h('div', { class: 'field-row' }, delayField.el, proxyField?.el || noProxyNote(type)))),
    advancedBox);
  modal.body.replaceChildren(form);
  modal.body.scrollTop = 0;

  // --- footer -----------------------------------------------------------------------
  const startSwitch = editing ? null : switchControl({ checked: true, as: 'span' });
  const submit = h('button', { type: 'submit', form: formId, class: 'btn btn-primary' });
  modal.setFooter(
    startSwitch ? h('label', { class: 'footer-switch', for: startSwitch.input.id }, startSwitch, h('span', null, 'Start right away')) : null,
    h('div', { class: 'footer-spacer' }),
    h('button', { type: 'button', class: 'btn', onclick: () => modal.close() }, 'Cancel'),
    submit);

  function taskCount() {
    const multi = !editing && type.fields.find((f) => f.multi && (f.kind === 'url' || f.kind === 'textarea'));
    if (!multi) return 1;
    const control = controls.find((c) => c.field === multi);
    return Math.max(1, countLines(control.get(), multi.kind));
  }
  function refreshSubmitLabel() {
    const n = taskCount();
    submit.replaceChildren(editing ? 'Save changes' : n > 1 ? `Add ${n} tasks` : 'Add task');
  }
  refreshSubmitLabel();

  function clearErrors() {
    banner.hidden = true;
    for (const c of controls) c.setError('');
    nameField.setError('');
    delayField.setError('');
    proxyField?.setError('');
    webhookField.setError('');
  }

  /** Put a server message next to the field it is about, or in the banner. */
  function showServerError(message) {
    const text = message.replace(/^Line \d+: /, '');
    const lower = text.toLowerCase();
    if (/webhook/.test(lower)) {
      advancedBox.open = true;
      webhookField.setError(message);
      webhookInput.focus();
      return;
    }
    if (/proxy list/.test(lower) && proxyField) {
      proxyField.setError(message);
      return;
    }
    const match = controls.find((c) => lower.includes(c.field.label.toLowerCase()));
    if (match && !match.isToggle) {
      if (match.field.advanced) advancedBox.open = true;
      match.setError(message);
      match.focus();
      return;
    }
    banner.textContent = message;
    banner.hidden = false;
    modal.body.scrollTop = 0;
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    clearErrors();
    const values = {};
    let firstInvalid = null;
    for (const c of controls) {
      const value = c.get();
      if (c.field.required && String(value ?? '').trim() === '') {
        c.setError(`${c.field.label} is required`);
        firstInvalid = firstInvalid || c;
      }
      values[c.field.key] = value;
    }
    const seconds = Number(delayInput.value);
    if (!delayInput.value.trim() || !Number.isFinite(seconds) || seconds < minS) {
      delayField.setError(`Use at least ${fmtDuration(type.min_delay_ms)} between checks.`);
      if (!firstInvalid) delayInput.focus();
    }
    if (firstInvalid) {
      if (firstInvalid.field.advanced) advancedBox.open = true;
      firstInvalid.focus();
      return;
    }
    if (delayField.el.classList.contains('has-error')) return;

    const payload = {
      config: values,
      name: nameInput.value.trim(),
      delay_ms: Math.round(seconds * 1000),
      proxy_list_id: proxySelect?.value || null,
      webhook_url: webhookInput.value.trim(),
    };
    await withBusy(submit, async () => {
      try {
        if (editing) {
          const view = await api.put(`/api/tasks/${encodeURIComponent(task.id)}`, payload);
          store.upsertTasks([view]);
          toast(`Saved “${view.name}”`);
        } else {
          const start = startSwitch.input.checked;
          const views = await api.post('/api/tasks', { type: type.type, start, ...payload });
          store.upsertTasks(views);
          toast(views.length === 1 ? `Added “${views[0].name}”` : `Added ${views.length} ${type.name} tasks`, {
            title: start ? (views.length === 1 ? 'Task started' : 'Tasks started') : '',
          });
        }
        modal.close();
      } catch (err) {
        showServerError(err.message);
      }
    });
  });

  focusInside(modal.el, main.find((c) => !c.isToggle)?.el.querySelector('input, textarea, select'));
}

/** Toggles without help text sit side by side; everything else is full width. */
function layoutControls(controls) {
  const out = [];
  let group = null;
  for (const c of controls) {
    if (c.isToggle && c.compact) {
      if (!group) {
        group = h('div', { class: 'toggle-grid' });
        out.push(group);
      }
      group.append(c.el);
    } else {
      group = null;
      out.push(c.el);
    }
  }
  return out;
}

function noProxyNote(type) {
  return h('div', { class: 'field' },
    h('div', { class: 'field-label-row' }, h('span', { class: 'field-label' }, 'Proxy list')),
    h('div', { class: 'field-note' }, icon('info', { size: 14 }), `${type.name} tasks don't use proxies.`));
}
