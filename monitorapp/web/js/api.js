// Talks to the local MonitorApp server: JSON API + Server-Sent Events.

// The server refuses state-changing requests without these headers (blocks
// other websites from driving the app through the browser).
const WRITE_HEADERS = { 'X-MonitorApp': '1', 'Content-Type': 'application/json' };

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

async function request(method, path, body) {
  const init = { method, headers: method === 'GET' ? { Accept: 'application/json' } : { ...WRITE_HEADERS } };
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

const EVENT_NAMES = ['hello', 'tasks', 'tasks_removed', 'tasks_reordered', 'log', 'alert', 'alerts_cleared',
  'settings', 'proxies'];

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
