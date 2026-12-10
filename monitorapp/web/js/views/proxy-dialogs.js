// Proxy list editor and proxy tester modals (used by the Proxies page and the task form).

import { api } from '../api.js';
import { store } from '../store.js';
import { h, openModal, focusInside, toast, withBusy, setTip, spinner } from '../ui.js';
import { fieldShell } from '../forms.js';
import { fmtNumber, plural } from '../format.js';
import { icon } from '../icons.js';

const DEFAULT_TEST_URL = 'https://www.google.com/generate_204';

function parsedCount(text) {
  return text.split(/\r?\n/).filter((line) => line.trim() && !line.trim().startsWith('#')).length;
}

/** Create (no list) or edit a proxy list. `onSaved(view)` runs after saving. */
export function openProxyEditor({ list = null, onSaved = null } = {}) {
  const modal = openModal({
    title: list ? 'Edit proxy list' : 'New proxy list',
    subtitle: 'Requests rotate through these proxies, one per request.',
    size: 'md',
    className: 'proxy-editor',
  });
  const nameInput = h('input', { id: 'proxy-name', class: 'input', placeholder: `e.g. Resi US`, maxlength: 60, autocomplete: 'off' });
  nameInput.value = list?.name || '';
  const textarea = h('textarea', {
    id: 'proxy-lines', class: 'input textarea textarea-mono', rows: 12, spellcheck: 'false', autocomplete: 'off',
    placeholder: 'host:port:user:pass\nhost:port:user:pass\nhost:port',
  });
  textarea.value = (list?.proxies || []).join('\n');
  const count = h('span', { class: 'proxy-count' });
  const updateCount = () => {
    const n = parsedCount(textarea.value);
    count.textContent = n ? plural(n, 'proxy', 'proxies') : 'No proxies yet';
    count.classList.toggle('is-empty', !n);
  };
  textarea.addEventListener('input', updateCount);
  updateCount();

  const nameField = fieldShell({ id: 'proxy-name', label: 'Name', control: nameInput });
  const linesField = fieldShell({
    id: 'proxy-lines', label: 'Proxies', control: textarea, required: true, labelAside: count,
    help: 'One per line: host:port:user:pass, user:pass@host:port, host:port or http:// / socks5:// URLs. Lines starting with # are ignored.',
  });
  const banner = h('div', { class: 'form-banner', role: 'alert', hidden: true });
  const form = h('form', { id: 'proxy-form', class: 'form', novalidate: true }, banner, nameField.el, linesField.el);
  modal.body.append(form);

  const submit = h('button', { type: 'submit', form: 'proxy-form', class: 'btn btn-primary' }, list ? 'Save changes' : 'Create list');
  modal.setFooter(h('button', { type: 'button', class: 'btn', onclick: () => modal.close() }, 'Cancel'), submit);

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    banner.hidden = true;
    linesField.setError('');
    if (!parsedCount(textarea.value)) {
      linesField.setError('Paste at least one proxy.');
      textarea.focus();
      return;
    }
    await withBusy(submit, async () => {
      try {
        const body = { name: nameInput.value.trim(), proxies: textarea.value };
        const view = list ? await api.put(`/api/proxies/${list.id}`, body) : await api.post('/api/proxies', body);
        const others = store.proxyLists.filter((p) => p.id !== view.id);
        store.setProxyLists(list ? store.proxyLists.map((p) => (p.id === view.id ? view : p)) : [...others, view]);
        toast(list ? `Saved “${view.name}”` : `Created “${view.name}” with ${plural(view.count, 'proxy', 'proxies')}`);
        modal.close();
        onSaved?.(view);
      } catch (err) {
        // Parsing errors are about the pasted lines; anything else goes in the banner.
        if (/prox/i.test(err.message)) linesField.setError(err.message);
        else {
          banner.textContent = err.message;
          banner.hidden = false;
        }
      }
    });
  });
  focusInside(modal.el, list ? textarea : nameInput);
  return modal;
}

/** Test every proxy of a list against a URL and show the results. */
export function openProxyTester(list) {
  const modal = openModal({
    title: `Test “${list.name}”`,
    subtitle: `Sends one request through each of its ${plural(list.count, 'proxy', 'proxies')}.`,
    size: 'lg',
    className: 'proxy-tester',
  });
  const urlInput = h('input', { id: 'proxy-test-url', class: 'input', spellcheck: 'false', autocomplete: 'off', inputmode: 'url' });
  urlInput.value = DEFAULT_TEST_URL;
  const run = h('button', { type: 'submit', class: 'btn btn-primary' }, icon('play', { size: 14 }), 'Run test');
  const form = h('form', { class: 'tester-form', novalidate: true },
    h('div', { class: 'tester-row' }, urlInput, run));
  const urlField = fieldShell({
    id: 'proxy-test-url', label: 'Test URL', control: form,
    help: 'Tip: test against the store you monitor (paste its homepage link) to see if it blocks these proxies.',
  });
  const results = h('div', { class: 'tester-results' }, idleState());
  modal.body.append(urlField.el, results);
  modal.setFooter(h('button', { type: 'button', class: 'btn', onclick: () => modal.close() }, 'Done'));

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    urlField.setError('');
    await withBusy(run, async () => {
      results.replaceChildren(progressState(list.count));
      try {
        const report = await api.post('/api/proxies/test', { list_id: list.id, url: urlInput.value.trim() });
        results.replaceChildren(...renderReport(report));
      } catch (err) {
        results.replaceChildren(idleState());
        urlField.setError(err.message);
      }
    });
  });
  focusInside(modal.el, run);
  return modal;
}

function idleState() {
  return h('div', { class: 'tester-placeholder' }, icon('pulse', { size: 20 }), h('span', null, 'Results show up here: which proxies answer, and how fast.'));
}

function progressState(total) {
  return h('div', { class: 'tester-placeholder is-running' }, spinner(18),
    h('span', null, `Testing ${plural(total, 'proxy', 'proxies')}… this can take up to 15 seconds.`),
    h('div', { class: 'progress-indeterminate' }));
}

function renderReport(report) {
  const { results = [], ok = 0, total = 0 } = report;
  const failed = total - ok;
  const times = results.filter((r) => r.ok && r.ms != null).map((r) => r.ms);
  const avg = times.length ? Math.round(times.reduce((a, b) => a + b, 0) / times.length) : null;
  const pct = total ? (ok / total) * 100 : 0;
  const tone = ok === total ? 'good' : ok === 0 ? 'bad' : 'mixed';

  const summary = h('div', { class: ['tester-summary', `is-${tone}`] },
    h('div', { class: 'tester-summary-text' },
      h('strong', null, ok === total ? 'All proxies work' : ok === 0 ? 'No proxy answered' : `${fmtNumber(ok)} of ${fmtNumber(total)} work`),
      h('span', { class: 'muted' }, [
        `${fmtNumber(ok)} working`, ` · ${fmtNumber(failed)} failed`, avg != null ? ` · avg ${fmtNumber(avg)} ms` : '',
      ].join(''))),
    h('div', { class: 'split-bar', role: 'img', 'aria-label': `${ok} working, ${failed} failed` },
      h('span', { class: 'split-ok', style: { width: `${pct}%` } }),
      h('span', { class: 'split-fail', style: { width: `${100 - pct}%` } })),
    h('div', { class: 'tester-url muted' }, `Tested against ${report.url}`));

  const rows = results.map((r) => {
    const error = h('td', { class: 'cell-error' }, r.error || '');
    setTip(error, r.error && r.error.length > 40 ? r.error : '');
    return h('tr', { class: r.ok ? 'is-ok' : 'is-fail' },
      h('td', { class: 'mono cell-proxy-addr' }, r.proxy),
      h('td', null, h('span', { class: ['result-pill', r.ok ? 'is-ok' : 'is-fail'] },
        icon(r.ok ? 'check' : 'x', { size: 12, strokeWidth: 2.5 }), r.ok ? 'OK' : 'Fail')),
      h('td', { class: 'num' }, r.status ? String(r.status) : '—'),
      h('td', { class: 'num' }, r.ms != null ? `${fmtNumber(r.ms)} ms` : '—'),
      error);
  });
  const table = h('div', { class: 'table-scroll' },
    h('table', { class: 'data-table' },
      h('thead', null, h('tr', null,
        h('th', null, 'Proxy'), h('th', null, 'Result'), h('th', { class: 'num' }, 'Status'),
        h('th', { class: 'num' }, 'Latency'), h('th', null, 'Details'))),
      h('tbody', null, rows)));
  return [summary, table];
}
