/* The course's side of the chat (workbench/panes/coursechat.py). Runs inside the sandboxed page, after the lesson's own scripts, served at view time so a
   rebuild of the course cannot lose it. It says where he is (lesson, scene, step, caption, what is on the screen) to the shell by postMessage, and it plays the side
   steps grown from his questions. Everything goes through properties the engine already calls (E.go, E.next, E.prev, world.scenes), so the lessons stay untouched.
   Page code gets no origin and no token; the shell decides what to do with anything said here. */
(function () {
'use strict';
const E = window.E;
if (!E || !E.world) return;
const parentWin = window.parent;
const say = m => { try { parentWin.postMessage(Object.assign({course: 1}, m), '*'); } catch (_) {} };
const REL = window.COURSE_REL || '', RAILN = E.world.scenes.length;
const main = E.world.scenes.slice();      // the rail as built; side steps never enter this copy
const plain = html => String(html || '').replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();

/* ---------- where he is ---------- */
const capOf = (s, k) => { const c = s && (s.caps || [s.cap]); return c ? c[Math.min(k, c.length - 1)] : ''; };
let side = null, sent = '', started = false;     // side = {slide, scene, from: [scene, step]}
function where() {
  const si = side ? side.from[0] : E.scene(), sk = side ? side.from[1] : E.step(), s = main[si];
  const cap = document.getElementById('capin');
  return {lesson: REL, scene: si, step: sk, steps: (s && s.steps) || 1, scenes: RAILN, title: document.title,
          cap: plain(capOf(s, sk)), shown: cap ? plain(cap.textContent) : '', side: side ? side.slide.id : ''};
}
function capRect() {
  const c = document.getElementById('cap');
  if (!c || !c.classList.contains('on')) return null;
  const r = c.getBoundingClientRect();
  return {x: r.left, y: r.top, w: r.width, h: r.height};
}
function ctlRect() {        // the shared light/dark switch: the shell sets its mark beside it
  const b = document.querySelector('.tsw');
  if (!b) return null;
  const r = b.getBoundingClientRect();
  return {x: r.left, y: r.top, w: r.width, h: r.height};
}
function theme() {
  const cs = getComputedStyle(document.documentElement), v = n => cs.getPropertyValue('--' + n).trim();
  return {night: !!E.night, bg: v('bg'), fg: v('fg'), hl: v('hl')};
}
function report() {
  if (!started) return;
  const w = where(), j = JSON.stringify([w, E.night]);
  if (j === sent) return;
  sent = j;
  say({t: 'where', where: w, theme: theme(), cap: capRect(), ctl: ctlRect()});
}
const go0 = E.go;
E.go = function (i, k, opts) { const r = go0.call(E, i, k || 0, opts); report(); setTimeout(report, 320); return r; };
document.addEventListener('click', e => { if (e.target.closest && e.target.closest('.tsw')) setTimeout(report, 30); });     // the shared light/dark switch
addEventListener('resize', () => setTimeout(() => { sent = ''; report(); }, 90));

/* A small picture of what is on the stage, asked for when he sends a question: the swarm and the ink layer. */
function shot() {
  try {
    const gl = document.getElementById('gl'), fx = document.getElementById('fx'), W = 640, H = Math.round(W * gl.height / Math.max(1, gl.width));
    const c = document.createElement('canvas'); c.width = W; c.height = H;
    const x = c.getContext('2d');
    x.fillStyle = theme().bg || '#000'; x.fillRect(0, 0, W, H);
    x.drawImage(gl, 0, 0, W, H); x.drawImage(fx, 0, 0, W, H);
    return c.toDataURL('image/jpeg', .6);
  } catch (_) { return ''; }
}

/* ---------- side steps ---------- */
let slides = [];
const seen = {};      // what he has seen stays with the shell (wb.course.seen): it comes back with the slides
let panelOpen = false;
function compile(sl) {
  // the slide's code is a function body returning a scene; a scene that throws anywhere sends him back where he was, never a dead page
  const scene = new Function('E', '"use strict";\n' + sl.code)(E);
  if (!scene || typeof scene !== 'object') throw new Error('no scene');
  return scene;
}
function guarded(scene, slide) {
  const wrap = name => {
    const f = scene[name];
    if (typeof f !== 'function') return;
    scene[name] = function () {
      try { return f.apply(scene, arguments); } catch (e) { fail(slide, name + ': ' + (e && e.message)); }
    };
  };
  ['enter', 'step', 'draw', 'leave', 'layout', 'move', 'down', 'up', 'cursor'].forEach(wrap);
  scene.noBar = true; scene.keepCam = false;
  return scene;
}
function fail(slide, why) {
  say({t: 'slide-broke', id: slide.id, why: String(why).slice(0, 300)});
  slide.broken = true;
  if (side && side.slide === slide) leaveSide(0);
}
function badge(on, slide) {
  let b = document.getElementById('sidetag');
  if (!on) { if (b) b.remove(); return; }
  if (!b) { b = document.createElement('button'); b.id = 'sidetag'; document.body.appendChild(b); }
  b.innerHTML = '<i></i><span></span><u>back</u>';
  b.querySelector('span').textContent = slide.title || 'Your question';
  b.onclick = () => leaveSide(0);
}
function enterSide(slide) {
  if (side || slide.broken) return false;
  let scene;
  try { scene = guarded(compile(slide), slide); } catch (e) { fail(slide, 'load: ' + (e && e.message)); return false; }
  const from = [E.scene(), E.step()];
  for (const s of E.swarms) s.to((i, o) => { o.a = 0; }, {dur: .35, stag: 0});
  E.world.scenes.push(scene);
  side = {slide, scene, from};
  seen[slide.id] = 1;
  say({t: 'slide-opened', id: slide.id});
  badge(true, slide);
  go0.call(E, E.world.scenes.length - 1, 0);
  sent = ''; report();
  return !slide.broken;
}
function leaveSide(dir) {
  if (!side) return;
  const {from, slide} = side, s = main[from[0]];
  side = null;
  badge(false);
  let [i, k] = from;
  if (dir > 0) { const n = (s && s.steps) || 1; if (k < n - 1) k++; else if (i < main.length - 1) { i++; k = 0; } }
  go0.call(E, i, k);
  E.world.scenes.length = main.length;
  for (const sw of E.swarms) if (sw.own === slide.id) sw.visible = false;
  sent = ''; report();
  say({t: 'slide-left', id: slide.id});
}
function dueHere() {
  const si = E.scene(), sk = E.step();
  return slides.find(s => !seen[s.id] && !s.broken && s.place && s.place[0] === si && s.place[1] === sk);
}
const next0 = E.next, prev0 = E.prev;
E.next = function () {
  if (side) {
    const n = side.scene.steps || 1;
    if (E.step() < n - 1) return go0.call(E, E.scene(), E.step() + 1), report();
    return leaveSide(1);
  }
  const due = dueHere();
  if (due && enterSide(due)) return;
  return next0();
};
E.prev = function () {
  if (side) {
    if (E.step() > 0) return go0.call(E, E.scene(), E.step() - 1), report();
    return leaveSide(0);
  }
  return prev0();
};
addEventListener('keydown', e => {
  const tag = e.target && e.target.tagName;
  if (tag === 'INPUT' || tag === 'TEXTAREA') return;
  if (e.key === 'Escape') { if (panelOpen) say({t: 'close'}); else if (side) leaveSide(0); }      // one thing at a time: the panel first, then the side step
  if ((e.key === '?' || e.key === 'q') && !e.metaKey && !e.ctrlKey && !e.altKey) { e.preventDefault(); say({t: 'open'}); }
});

/* A slide knows its place by the caption it hangs from, so a rebuild that moves a scene does not lose it. A caption that is gone falls back to the scene it was on,
   and a scene past the rail to the last one. */
function placeOf(sl) {
  const a = sl.anchor || {};
  if (a.cap) {
    for (let i = 0; i < main.length; i++) {
      const s = main[i], n = (s.caps || [s.cap]).length;
      for (let k = 0; k < n; k++) if (plain(capOf(s, k)) === a.cap) return [i, k, true];
    }
  }
  return [Math.min(a.scene || 0, main.length - 1), a.step || 0, false];
}
function take(list) {
  const old = {}; for (const s of slides) old[s.id] = s;
  slides = (list || []).map(s => {
    const o = old[s.id];
    const n = Object.assign(o || {}, s);
    if (o && o.broken && o.drawn !== s.code) n.broken = false;       // drawn again
    n.drawn = s.code;
    n.place = placeOf(n);
    return n;
  });
  drawMarks();
}

/* ---------- the mark on the rail: a small diamond above the step a slide hangs from ---------- */
let markHits = [];
function drawMarks() { markHits = []; }
const worldProgress = E.world.progress;
if (worldProgress) {
  E.world.progress = function (c, f, n, barX, y, si) {
    worldProgress.call(this, c, f, n, barX, y, si);
    markHits = [];
    for (const s of slides) {
      if (s.broken || !s.place) continue;
      const x = barX(s.place[0]), yy = y - 15, r = 4.5;
      c.save();
      c.translate(x, yy); c.rotate(Math.PI / 4);
      c.fillStyle = E.h('hl'); c.globalAlpha = seen[s.id] ? .45 : 1;
      c.fillRect(-r * .72, -r * .72, r * 1.44, r * 1.44);
      c.restore();
      markHits.push({x, y: yy, id: s.id});
    }
  };
}
document.getElementById('fx').addEventListener('pointerdown', e => {
  const hit = markHits.find(h => Math.hypot(h.x - e.clientX, h.y - e.clientY) < 13);
  if (!hit || side) return;
  const sl = slides.find(s => s.id === hit.id);
  if (sl) { e.stopImmediatePropagation(); enterSide(sl); }
}, true);

const style = document.createElement('style');
style.textContent = '#sidetag{position:fixed;z-index:6;top:16px;left:50%;transform:translateX(-50%);display:flex;align-items:center;gap:9px;max-width:min(70vw,620px);padding:6px 13px;border:1px solid var(--hl);border-radius:3px;background:var(--bg);color:var(--fg);font:400 14px News,Georgia,serif;cursor:pointer}'
  + '#sidetag i{width:8px;height:8px;background:var(--hl);transform:rotate(45deg);flex:none}#sidetag span{overflow:hidden;white-space:nowrap;text-overflow:ellipsis}#sidetag u{opacity:.65;flex:none}'
  + '@media (max-width:640px){#sidetag{left:54px;transform:none;max-width:calc(100vw - 186px);padding:6px 9px;gap:7px}}';
document.head.appendChild(style);

/* ---------- the shell's orders; the shell's messages are the only ones honoured ---------- */
addEventListener('message', e => {
  if (e.source !== parentWin || !e.data || e.data.course !== 1) return;
  const m = e.data;
  if (m.t === 'slides') { Object.assign(seen, m.seen); take(m.list); }
  else if (m.t === 'panel') panelOpen = !!m.open;
  else if (m.t === 'open-slide') { const sl = slides.find(s => s.id === m.id); if (sl) { if (side) leaveSide(0); enterSide(sl); } }
  else if (m.t === 'shot') say({t: 'shot', r: m.r, url: shot(), where: where()});
  else if (m.t === 'go' && Number.isInteger(m.scene)) { if (side) leaveSide(0); E.go(m.scene, m.step || 0); }
});
take(window.COURSE_SLIDES || []);

/* fonts of the lesson, offered to the shell so the chat reads as part of it; a shell that cannot use them keeps its fallback */
function fonts() {
  const out = [];
  try {
    for (const sh of document.styleSheets) for (const r of sh.cssRules) {
      if (r.type === CSSRule.FONT_FACE_RULE && /News/.test(r.cssText) && !/italic/.test(r.cssText)) out.push(r.cssText);
    }
  } catch (_) {}
  return out.slice(0, 1);
}
window.__course = {enterSide, leaveSide, where, shot, slides: () => slides, side: () => side, marks: () => markHits, seen: () => seen};
const outline = main.map((s, i) => (s.caps || [s.cap]).map((c, k) => `screen ${i + 1}: ${plain(c)}`).filter(x => !/^screen \d+: $/.test(x)).join('\n')).join('\n');
// the engine starts its first scene after the fonts load; he is nowhere before that
(function hello() {
  if (E.scene() < 0) { setTimeout(hello, 60); return; }
  started = true;
  say({t: 'ready', where: where(), theme: theme(), cap: capRect(), ctl: ctlRect(), fonts: fonts(), outline});
})();
})();
