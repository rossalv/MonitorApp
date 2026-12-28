// Talks to the MonitorApp server: JSON API + Server-Sent Events.
//
// On a phone (the server's remote listener) every API call needs the device cookie
// set by pairing: without it the server answers 401 {"error": "not_paired"}, and
// the handler set with onNotPaired() shows the pairing screen.

// The server refuses every API request without X-MonitorApp (reads too): other
// websites can't send it, and neither can a monitor that a store redirects here.
const HEADERS = { 'X-MonitorApp': '1' };

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

let notPairedHandler = null;

/** fn() runs whenever the server says this device isn't paired (a phone, signed out or removed). */
export function onNotPaired(fn) {
  notPairedHandler = fn;
}

export function isNotPaired(err) {
  return err instanceof ApiError && err.status === 401;
}

async function request(method, path, body) {
  const init = {
    method,
    headers: method === 'GET' ? { ...HEADERS, Accept: 'application/json' } : { ...HEADERS, 'Content-Type': 'application/json' },
  };
  if (method !== 'GET') init.body = JSON.stringify(body ?? {});
  let response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiError("Can't reach MonitorApp. Is it still running?", 0);
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (response.status === 401) {
    notPairedHandler?.();
    throw new ApiError('This phone isn’t paired with MonitorApp.', 401);
  }
  if (!response.ok) {
    throw new ApiError(data?.error || `Something went wrong (HTTP ${response.status})`, response.status);
  }
  return data;
}

export const api = {
  get: (path) => request('GET', path),
  post: (path, body) => request('POST', path, body),
  put: (path, body) => request('PUT', path, body),
  del: (path) => request('DELETE', path),
};

const EVENT_NAMES = ['hello', 'tasks', 'tasks_removed', 'tasks_reordered', 'log', 'alert', 'alert_updated',
  'alerts_cleared', 'settings', 'proxies', 'discord_health', 'auto_buy', 'remote', 'update'];

/**
 * Open the live event stream. `onEvent(name, data)` gets every event, including
 * 'hello' after each (re)connect; `onDown()` fires when the connection drops.
 * The browser reconnects on its own; if it gives up, we start over. Returns close().
 */
export function connectEvents({ onEvent, onDown }) {
  let source = null;
  let retryTimer = 0;
  let closed = false;

  const open = () => {
    source = new EventSource('/api/events');
    for (const name of EVENT_NAMES) {
      source.addEventListener(name, (event) => {
        let data;
        try {
          data = JSON.parse(event.data);
        } catch {
          return;
        }
        onEvent(name, data);
      });
    }
    source.onerror = () => {
      if (closed) return;
      onDown();
      if (source.readyState === EventSource.CLOSED) {
        clearTimeout(retryTimer);
        retryTimer = setTimeout(open, 3000);
      }
    };
  };
  open();

  return () => {
    closed = true;
    clearTimeout(retryTimer);
    source?.close();
  };
}
