/* Tab attention — "an agent is waiting for you", readable from the tab strip.

   When an agent finishes a turn while this tab is in the background (hidden,
   or the window not focused), the tab lights up: the favicon becomes a solid
   orange square with the number waiting, and for the first 30 s the title and
   icon blink ("● 2 waiting" / the normal title). After that it holds steady,
   orange icon and "(2) Workbench · fun", until you come back, which clears it.
   A turn that ends while you are looking at it marks nothing.
   ("when there's an agent waiting for me ... the tab lights
   up"; then "I want the whole tab to go like orange" — a page cannot colour
   Chrome's tab itself, so the icon goes fully orange and the title blinks.)

   Each window keeps its own count: a popped-out window lights its own tab.
   The pane calls WB.attention.waiting(key) on the falling edge of a turn
   (panes/agent.js _setRunning); the key is the pane, so one agent finishing
   twice still counts as one. A background tab's timers run at most once a
   second, which is the blink rate anyway. */
(() => {
  const ORANGE = '#e8590c';
  const waiting = new Set();
  const icons = {};
  let link = null, plain = null;
  let base = null, shown = null;     // the app's own title, and what we last set
  let timer = null, phase = true, until = 0;

  function icon() {
    if (!link) {
      link = document.querySelector('link[rel="icon"]');
      plain = link ? link.href : null;
    }
    return link && plain;
  }

  function orange(n) {
    const k = n > 9 ? '9+' : String(n);
    if (icons[k]) return icons[k];
    try {
      const c = document.createElement('canvas'); c.width = c.height = 64;
      const g = c.getContext('2d');
      g.fillStyle = ORANGE; g.beginPath(); g.roundRect(0, 0, 64, 64, 14); g.fill();
      g.fillStyle = '#fff'; g.font = 'bold 46px system-ui, sans-serif';
      g.textAlign = 'center'; g.textBaseline = 'middle'; g.fillText(k, 32, 35);
      return (icons[k] = c.toDataURL('image/png'));
    } catch (_) { return plain; }
  }

  function setTitle(t) {
    shown = t;
    if (document.title !== t) document.title = t;
  }

  function paint() {
    const n = waiting.size;
    if (!n) {
      if (timer) { clearInterval(timer); timer = null; phase = true; }
      if (base !== null) setTitle(base);
      base = null;
      if (icon()) link.href = plain;
      return;
    }
    if (base === null) base = document.title;
    const blinking = Date.now() < until;
    const lit = !blinking || phase;
    setTitle(!blinking ? `(${n}) ${base}` : phase ? `● ${n} waiting` : base);
    if (icon()) link.href = lit ? orange(n) : plain;
  }

  function blink() {
    until = Date.now() + WB.attention.blinkMs;
    phase = true;
    if (timer) return;
    timer = setInterval(() => {
      phase = !phase;
      if (Date.now() >= until || !waiting.size) {
        clearInterval(timer); timer = null; phase = true;
      }
      paint();
    }, 1000);
  }

  // app.js rewrites the title on every render: take that as the new base
  new MutationObserver(() => {
    if (waiting.size && document.title !== shown) { base = document.title; paint(); }
  }).observe(document.head, {childList: true, characterData: true, subtree: true});

  const away = () => document.hidden || !document.hasFocus();
  function back() {
    if (away() || !waiting.size) return;
    waiting.clear();
    until = 0;
    paint();
  }
  window.addEventListener('focus', back);
  document.addEventListener('visibilitychange', back);

  WB.attention = {
    blinkMs: 30000,
    waiting(key) {
      if (!away()) return;
      waiting.add(key);
      blink();
      paint();
    },
    count: () => waiting.size,
  };
})();
