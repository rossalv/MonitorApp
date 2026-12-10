// Formatting helpers shared by the views. Pure functions: no DOM.

const numberFormat = new Intl.NumberFormat();

export function fmtNumber(n) {
  return numberFormat.format(Number(n) || 0);
}

/** plural(3, 'task') -> "3 tasks" */
export function plural(n, one, many = `${one}s`) {
  return `${fmtNumber(n)} ${n === 1 ? one : many}`;
}

/** "just now", "12s ago", "4m ago", "3h ago", "2d ago", then a date. */
export function timeAgo(ts, now = Date.now()) {
  if (!ts) return 'never';
  const s = Math.max(0, Math.floor((now - ts) / 1000));
  if (s < 3) return 'just now';
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const hrs = Math.floor(m / 60);
  if (hrs < 24) return `${hrs}h ago`;
  const d = Math.floor(hrs / 24);
  if (d < 7) return `${d}d ago`;
  return new Date(ts).toLocaleDateString();
}

/** 1500 -> "1.5s", 30000 -> "30s", 90000 -> "1m 30s", 5400000 -> "1h 30m". */
export function fmtDuration(ms) {
  const totalS = Math.max(0, Number(ms) || 0) / 1000;
  if (totalS < 60) return `${totalS < 10 ? +totalS.toFixed(1) : Math.round(totalS)}s`;
  const totalM = Math.floor(totalS / 60);
  const s = Math.floor(totalS % 60);
  if (totalM < 60) return s ? `${totalM}m ${s}s` : `${totalM}m`;
  const hrs = Math.floor(totalM / 60);
  const m = totalM % 60;
  return m ? `${hrs}h ${m}m` : `${hrs}h`;
}

/** Milliseconds -> seconds for a form input, without float noise (1500 -> 1.5). */
export function msToSeconds(ms) {
  return Math.round((Number(ms) || 0) / 10) / 100;
}

export function fmtClock(ts) {
  return new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
}

export function fmtDateTime(ts) {
  return new Date(ts).toLocaleString([], { dateStyle: 'medium', timeStyle: 'medium' });
}

export function isToday(ts) {
  const d = new Date(ts);
  const now = new Date();
  return d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
}

/** Hide a proxy's password: "host:port:user:pass" -> "host:port:user:•••". */
export function maskProxy(line) {
  const text = String(line || '').trim();
  const at = text.lastIndexOf('@');
  if (at > -1) {
    const auth = text.slice(0, at);
    const colon = auth.lastIndexOf(':');
    const schemeEnd = auth.indexOf('://');
    if (colon > schemeEnd + 2) return `${auth.slice(0, colon)}:•••${text.slice(at)}`;
    return text;
  }
  const parts = text.split(':');
  if (parts.length === 4) return `${parts[0]}:${parts[1]}:${parts[2]}:•••`;
  return text;
}

/** Only http(s) links may become hrefs. */
export function safeUrl(url) {
  const text = String(url || '').trim();
  return /^https?:\/\//i.test(text) ? text : '';
}

/** Images may also be inline data: images. */
export function safeImageUrl(url) {
  const text = String(url || '').trim();
  return /^(https?:\/\/|data:image\/)/i.test(text) ? text : '';
}

/** "#95BF47" passes; anything else falls back to the accent. */
export function safeColor(color, fallback = '#6d5efc') {
  return /^#[0-9a-f]{3,8}$/i.test(String(color || '')) ? color : fallback;
}

/** Discord embed colors are integers: 3066993 -> "#2ecc71". */
export function intToHex(value) {
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? `#${Math.floor(n).toString(16).padStart(6, '0').slice(-6)}` : '';
}

/** Count the lines a multi field turns into tasks, the way the server splits them. */
export function countLines(text, kind) {
  const source = kind === 'url' ? String(text || '').replace(/,/g, '\n') : String(text || '');
  return source.split(/\r?\n/).filter((line) => line.trim()).length;
}
