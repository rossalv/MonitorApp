// "Pair this phone": shown on a phone (the server's remote listener) until it has the
// device cookie. The PC shows a QR code that opens /pair?code=XXXXXXXX here, or the
// code can be typed in.

import { api } from '../api.js';
import { h, uid, withBusy } from '../ui.js';
import { icon, logoMark } from '../icons.js';

const CODE_LENGTH = 8;

/** A friendly default name for this device, from its user agent. */
export function guessDeviceName(ua = navigator.userAgent) {
  if (/iPhone/.test(ua)) return 'iPhone';
  if (/iPad/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1)) return 'iPad';
  if (/Android/.test(ua)) {
    // "Linux; Android 14; Pixel 7)" names the model, unless the browser hides it ("K").
    const model = ua.match(/Android [\d.]+; ([^;)]+?)(?: Build\/[^;)]*)?[;)]/)?.[1]?.trim();
    if (model && model !== 'K' && model.length <= 30 && /[a-z]/i.test(model)) return model;
    return /Mobile/.test(ua) ? 'Android phone' : 'Android tablet';
  }
  if (/Windows/.test(ua)) return 'Windows PC';
  if (/Macintosh/.test(ua)) return 'Mac';
  if (/CrOS/.test(ua)) return 'Chromebook';
  if (/Linux/.test(ua)) return 'Linux PC';
  return 'Phone';
}

/** The code from a /pair?code=… link, if this page was opened by one. */
export function codeFromUrl() {
  const code = new URLSearchParams(location.search).get('code') || '';
  return code.replace(/[^0-9a-z]/gi, '').toUpperCase().slice(0, CODE_LENGTH);
}

/** "abcd-2345" -> "ABCD2345"; the server also ignores case, spaces and dashes. */
function cleanCode(text) {
  return String(text || '').replace(/[\s-]/g, '').toUpperCase();
}

/**
 * The full-screen pairing page. `reason`: '' (first visit), 'signed-out' or 'removed'.
 * `onPaired(device)` runs once the server has set the device cookie.
 */
export function createPairScreen({ reason = '', onPaired }) {
  const fromLink = codeFromUrl();
  const codeId = uid('pair-code');
  const nameId = uid('pair-name');
  const codeInput = h('input', {
    id: codeId, class: 'input pair-code-input', autocomplete: 'one-time-code', autocapitalize: 'characters',
    autocorrect: 'off', spellcheck: 'false', inputmode: 'text', maxlength: 12, placeholder: 'ABCD2345',
    'aria-describedby': `${codeId}-help`,
  });
  codeInput.value = fromLink;
  const nameInput = h('input', { id: nameId, class: 'input', maxlength: 40, autocomplete: 'off', spellcheck: 'false' });
  nameInput.value = guessDeviceName();
  const result = h('div', { class: 'inline-result is-bad', role: 'alert', hidden: true });
  const pairBtn = h('button', { type: 'submit', class: 'btn btn-primary btn-lg pair-submit' }, icon('link', { size: 16 }), 'Pair');

  const notice = {
    'signed-out': 'You signed this phone out. Pair it again to use MonitorApp here.',
    removed: 'This phone isn’t paired any more: it was removed on the computer running MonitorApp, or its pairing ran out. Pair it again to carry on.',
  }[reason];

  const form = h('form', { class: 'pair-form', novalidate: true },
    h('div', { class: 'field' },
      h('label', { class: 'field-label', for: codeId }, 'Pairing code'),
      codeInput,
      h('div', { class: 'field-help', id: `${codeId}-help` }, fromLink
        ? 'Filled in from the QR code. Tap Pair.'
        : `The ${CODE_LENGTH}-character code under the QR code on the computer.`)),
    h('div', { class: 'field' },
      h('label', { class: 'field-label', for: nameId }, 'Name for this phone'),
      nameInput,
      h('div', { class: 'field-help' }, 'Shown on the computer, so you can tell your devices apart.')),
    result,
    pairBtn);

  const showError = (message) => {
    result.hidden = false;
    result.replaceChildren(icon('alert-circle', { size: 15 }), h('span', null, message));
  };

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const code = cleanCode(codeInput.value);
    if (code.length !== CODE_LENGTH) {
      showError(`Type the ${CODE_LENGTH}-character code shown on the computer.`);
      codeInput.setAttribute('aria-invalid', 'true');
      codeInput.focus();
      return;
    }
    codeInput.removeAttribute('aria-invalid');
    result.hidden = true;
    withBusy(pairBtn, async () => {
      try {
        const res = await api.post('/api/pair', { code, name: nameInput.value.trim().slice(0, 40) });
        onPaired(res.device || null);
      } catch (err) {
        showError(err.status === 403
          ? 'That code is wrong or has expired. Check it, or make a new one on the computer: Pair a phone again.'
          : err.message);
      }
    });
  });

  const el = h('div', { class: 'pair-screen' },
    h('main', { class: 'pair-card', 'aria-labelledby': 'pair-title' },
      h('div', { class: 'pair-brand' }, logoMark(40), h('span', null, 'MonitorApp')),
      h('h1', { class: 'pair-title', id: 'pair-title' }, 'Pair this phone'),
      notice ? h('p', { class: 'pair-notice', role: 'status' }, icon('info', { size: 15 }), h('span', null, notice)) : null,
      h('ol', { class: 'pair-steps' },
        h('li', null, 'On the computer running MonitorApp, open ', h('strong', null, 'Settings → Phone access → Pair a phone'),
          '. On a server without a screen, run ', h('code', null, 'python3 main.py --pair'), ' in the MonitorApp folder.'),
        h('li', null, 'Scan the QR code with this phone’s camera, or type the code below.')),
      form,
      h('div', { class: 'pair-hint' },
        icon('share-ios', { size: 16 }),
        h('p', null, h('strong', null, 'Tip: add it to your Home Screen'), ' to open MonitorApp like an app. iPhone: ',
          h('strong', null, 'Share → Add to Home Screen'), '. Android: ', h('strong', null, '⋮ → Add to Home screen'), '.'))));

  // From a QR link, one tap on Pair is all that is left. Otherwise the code field, but
  // not on a touch screen, where its keyboard would cover the instructions.
  requestAnimationFrame(() => {
    if (fromLink.length === CODE_LENGTH) pairBtn.focus({ preventScroll: true });
    else if (window.matchMedia('(pointer: fine)').matches) codeInput.focus({ preventScroll: true });
  });
  return el;
}
