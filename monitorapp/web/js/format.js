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

export function fmtDate(ts) {
  return new Date(ts).toLocaleDateString([], { dateStyle: 'medium' });
}

export function isToday(ts) {
  const d = new Date(ts);
  const now = new Date();
  return d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
}

/**
 * Hide a proxy's password: "host:port:user:pass" -> "host:port:user:•••". Reads the line
 * in the same order as the server's parser (proxies.py), so a password holding ':' or '@'
 * is hidden whole.
 */
export function maskProxy(line) {
  const text = String(line || '').trim();
  // user:pass@host:port, with or without a scheme: the user ends at the first ':'.
  const userinfo = (rest, prefix = '') => {
    const at = rest.lastIndexOf('@');
    const colon = rest.indexOf(':');
    return at > -1 && colon > -1 && colon < at ? `${prefix}${rest.slice(0, colon)}:•••${rest.slice(at)}` : null;
  };
  const scheme = text.match(/^[a-z][a-z0-9+.-]*:\/\//i);
  if (scheme) return userinfo(text.slice(scheme[0].length), scheme[0]) ?? text;
  const v6 = text.match(/^(\[[0-9a-f:.]+\]:[^:]*:[^:]*):/i); // [v6]:port:user:pass
  if (v6) return `${v6[1]}:•••`;
  const parts = text.split(':');
  if (parts.length >= 4 && /^\s*\d+\s*$/.test(parts[1])) return `${parts.slice(0, 3).join(':')}:•••`; // host:port:user:pass
  return userinfo(text) ?? text;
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

/**
 * A small version of a product photo for a thumbnail. Shopify serves full-size photos (often
 * 2000px or more) unless asked for a width, which made long Activity lists heavy to scroll.
 * Other hosts are left alone.
 */
export function thumbnailUrl(url, width = 240) {
  const safe = safeImageUrl(url);
  if (!safe || safe.startsWith('data:')) return safe;
  try {
    const u = new URL(safe);
    const shopify = u.hostname === 'cdn.shopify.com' || u.pathname.startsWith('/cdn/shop/');
    if (!shopify || u.searchParams.has('width')) return safe;
    u.searchParams.set('width', String(width));
    return u.toString();
  } catch {
    return safe;
  }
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
