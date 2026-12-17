/* Browser Back is off in Workbench (user, 2026-10-01: "just turn off browser
   back in general"). Mouse button 4 is push-to-talk (ptt.js), and Chrome did
   not honour preventDefault on its release, so every dictation also left the
   page. Back never meant anything inside Workbench anyway: the shell only
   ever replaceStates its route (app.js), so Back could only leave it.

   How: one spare history entry sits under the current one. A Back pops into
   it, and popstate immediately pushes the page back to where it was. The
   spare still carries an older route, so the hashchange that traversal
   fires is swallowed here, before app.js would re-route to it. That is why
   this file loads BEFORE app.js: its listener must run first.

   Chrome skips history entries pushed without a user gesture, so the spare
   is (re)armed on the next click or key rather than at load or inside
   popstate.

   The spare is marked (`__wbSpare` in its state): Chrome fires popstate for
   an in-app `#hash` navigation too, and treating that as Back reverted the
   navigation and toggled the mic (audit 17-12). Only a pop INTO the spare is
   a Back; any other pop is a navigation, left to hashchange and app.js.

   Desktop only: on a touch device Back is the system gesture for leaving
   the installed app, and trapping it would leave no way out. */
(() => {
  if (matchMedia('(pointer: coarse)').matches) return;
  let armed = false, suppress = false, supT = null;
  let lastUrl = location.href, lastState = history.state;

  const push = history.pushState.bind(history), replace = history.replaceState.bind(history);
  const note = () => { lastUrl = location.href; lastState = history.state; };
  history.replaceState = function (...a) { const r = replace(...a); note(); return r; };
  history.pushState = function (...a) { const r = push(...a); note(); return r; };

  function arm() {
    if (armed) return;
    const st = history.state;
    try { replace({...(st || {}), __wbSpare: 1}, '', location.href); push(st, '', location.href); armed = true; note(); } catch (_) {}
  }
  for (const ev of ['pointerdown', 'mousedown', 'keydown'])
    window.addEventListener(ev, arm, true);

  window.addEventListener('popstate', e => {
    e.stopImmediatePropagation();
    if (!(history.state && history.state.__wbSpare)) { note(); armed = false; return; }     // a #hash navigation, not a Back
    if (location.href !== lastUrl) {
      suppress = true; clearTimeout(supT);
      supT = setTimeout(() => { suppress = false; }, 500);    // in case no hashchange follows
    }
    try { push(lastState, '', lastUrl); } catch (_) {}
    armed = false;                                     // re-arm on the next gesture
    // the Back is someone's gesture: ptt.js uses it as push-to-talk when the
    // mouse's side button reaches the page only as a Back
    window.dispatchEvent(new Event('wb:back'));
  });
  window.addEventListener('hashchange', e => {
    if (suppress) { suppress = false; e.stopImmediatePropagation(); return; }
    note();
  });
})();
