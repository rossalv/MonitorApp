// Loaded synchronously in <head>: picks light or dark before the first paint,
// from the last choice saved in this window (the server copy is applied later).
(function () {
  var pref = 'system';
  try {
    pref = localStorage.getItem('monitorapp.theme') || 'system';
  } catch (e) { /* storage can be disabled; fall back to the system theme */ }
  var dark = pref === 'dark' ||
    (pref !== 'light' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  document.documentElement.setAttribute('data-theme-pref', pref);
})();
