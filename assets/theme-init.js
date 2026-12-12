/**
 * Runs synchronously in <head>, before the stylesheet paints, so a visitor
 * whose stored (or system) preference is dark never sees a light flash.
 *
 * The CSP forbids inline scripts, so this lives in its own file. The class goes
 * on <html> because <body> does not exist yet.
 */
(function () {
  'use strict';
  var dark = false;
  try {
    var saved = localStorage.getItem('theme');
    if (saved === 'dark') {
      dark = true;
    } else if (saved !== 'light') {
      dark = window.matchMedia('(prefers-color-scheme: dark)').matches;
    }
  } catch (e) {
    // Private mode or blocked storage: fall back to the system preference.
    try {
      dark = window.matchMedia('(prefers-color-scheme: dark)').matches;
    } catch (err) {
      dark = false;
    }
  }
  if (dark) document.documentElement.classList.add('dark-mode');
})();
