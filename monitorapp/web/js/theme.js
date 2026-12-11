// Light / dark / system theme. The choice is saved on the server (settings.theme)
// and mirrored in localStorage so theme-boot.js can paint the right theme at once.

const STORAGE_KEY = 'monitorapp.theme';
// The page background (--bg in base.css): phone browsers color their own bars with it.
const BAR_COLORS = { dark: '#0b0d12', light: '#f6f7f9' };
const root = document.documentElement;
const systemDark = window.matchMedia('(prefers-color-scheme: dark)');

let preference = root.dataset.themePref || 'system';
const listeners = new Set();

function resolved() {
  if (preference === 'light' || preference === 'dark') return preference;
  return systemDark.matches ? 'dark' : 'light';
}

function paint() {
  const next = resolved();
  if (root.dataset.theme === next) return;
  // Swap every color at once instead of letting each element animate on its own.
  root.classList.add('theme-switching');
  root.dataset.theme = next;
  document.querySelector('meta[name="theme-color"]')?.setAttribute('content', BAR_COLORS[next]);
  requestAnimationFrame(() => requestAnimationFrame(() => root.classList.remove('theme-switching')));
}

export function themePreference() {
  return preference;
}

/** Call fn(preference) whenever the theme choice changes (both theme switches use it). */
export function onThemeChange(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function applyTheme(pref) {
  const previous = preference;
  preference = ['light', 'dark'].includes(pref) ? pref : 'system';
  root.dataset.themePref = preference;
  try {
    localStorage.setItem(STORAGE_KEY, preference);
  } catch {
    // storage disabled: the server copy still applies on the next load
  }
  paint();
  if (preference !== previous) for (const fn of listeners) fn(preference);
}

systemDark.addEventListener('change', () => {
  if (preference === 'system') paint();
});
