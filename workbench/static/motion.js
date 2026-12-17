/* One motion rule for every page (The owner passed it, 03-11): animation stops when the page is hidden, under load, or while he selects text; and on reduced motion.
   Ported from the redesign previews' governor (analysis/workbench-redesign-2026-11/src/kit.js): the same reasons, the same late-frame count and the same back-off, 30 s doubling to
   5 min. Only what runs without end stops: an entrance or a flash plays out, or it would freeze half faded. <html data-still="reading"> names the reason. A same-origin frame is
   reached; a sandboxed one is not. A continuous draw loop, if one is ever added, registers with WBmotion.onChange (today every requestAnimationFrame here is one shot). */
(() => {
  const LATE_MS = 190, SLOW = 40, MAX_BACKOFF = 300000;   // a frame is late past 3 frames of 30 fps + 90 ms; a net 40 of them is the machine, not the scene
  const why = new Set(), held = new Set(), told = new Set();
  let backoff = 30000, slow = 0, raf = 0, last = 0, moving = false;

  const docs = () => {
    const out = [document];
    document.querySelectorAll('iframe').forEach(f => { try { if (f.contentDocument) out.push(f.contentDocument); } catch (e) { /* another origin */ } });
    return out;
  };
  const endless = () => docs().flatMap(d => d.getAnimations ? d.getAnimations() : []).filter(a => a.effect && a.effect.getComputedTiming().iterations === Infinity);

  function sweep() {
    if (why.size) {
      endless().forEach(a => { if (a.playState === 'running') { a.pause(); held.add(a); } });
    } else {
      held.forEach(a => { if (a.playState === 'paused') a.play(); });   // a cancelled one (its row went) stays cancelled
      held.clear();
    }
  }
  function watch() {
    moving = !why.size && endless().some(a => a.playState === 'running');
    if (moving && !raf) { last = performance.now(); raf = requestAnimationFrame(frame); }
  }
  function frame(now) {
    raf = 0;
    if (why.size || !moving) return;
    slow = now - last > LATE_MS ? slow + 1 : Math.max(0, slow - .5);
    last = now;
    if (slow > SLOW) {
      slow = 0;
      set('machine load', true);
      setTimeout(() => set('machine load', false), backoff);
      backoff = Math.min(backoff * 2, MAX_BACKOFF);
      return;
    }
    raf = requestAnimationFrame(frame);
  }
  function set(reason, on) {
    const had = why.has(reason);
    if (on) why.add(reason); else why.delete(reason);
    if (had === !!on) return;
    if (why.size) { document.documentElement.dataset.still = [...why][0]; if (raf) { cancelAnimationFrame(raf); raf = 0; } } else delete document.documentElement.dataset.still;
    sweep();
    if (!why.size) watch();
    told.forEach(fn => fn(why.size > 0));
  }

  document.addEventListener('visibilitychange', () => set('hidden', document.hidden));
  document.addEventListener('selectionchange', () => { const s = getSelection(); set('reading', !!s && !s.isCollapsed && String(s).length > 1); });
  const rm = matchMedia('(prefers-reduced-motion:reduce)');
  rm.addEventListener('change', () => set('reduced motion', rm.matches));
  set('reduced motion', rm.matches);
  set('hidden', document.hidden);
  document.addEventListener('animationstart', () => { if (why.size) sweep(); }, true);   // a row drawn while parked comes in still
  setInterval(() => { if (why.size) sweep(); else watch(); }, 2000);                     // frames, whose own starts this page does not hear

  window.WBmotion = {still: () => why.size > 0, why: () => [...why], onChange: fn => { told.add(fn); return () => told.delete(fn); }};
})();
