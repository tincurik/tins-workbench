/* The chat beside a course, on the Workbench origin (workbench/panes/coursechat.py). Shut it is one small mark. Opening it resizes and reloads nothing: the page keeps playing under it.
   The page proposes where he is and nothing else; a question leaves here on a trusted click or key only, and an answer is shown as text, never as markup from the model.
   A switched setting stays switched (localStorage wb.course.*). */
(() => {
'use strict';
const H = {'Content-Type': 'application/json', 'X-Workbench': '1'};
const S = COURSE_SHELL, frame = document.getElementById('f');
let REL = S.rel;
const LS = 'wb.course.';
const store = {get: (k, d) => { try { const v = localStorage.getItem(LS + k); return v === null ? d : v; } catch (_) { return d; } },
               set: (k, v) => { try { localStorage.setItem(LS + k, v); } catch (_) {} }};
const el = (tag, attrs, ...kids) => {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) { if (k === 'class') n.className = v; else if (k.startsWith('on')) n.addEventListener(k.slice(2), v); else if (v !== null && v !== undefined) n.setAttribute(k, v); }
  for (const c of kids) if (c !== null && c !== undefined && c !== false) n.append(c);
  return n;
};
const svg = d => { const t = document.createElement('template'); t.innerHTML = `<svg viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`; return t.content.firstChild; };
const mark = el('button', {id: 'cc-mark', type: 'button', 'aria-label': 'Ask about this step', title: 'Ask about this step (q)', 'aria-expanded': 'false'});
mark.append(svg('<path d="M3 4.5h12v8H8l-3 2.6v-2.6H3z"/>'), el('i'));
const whereLine = el('span'), whereNum = el('b');
const log = el('div', {id: 'cc-log', 'aria-live': 'polite'});
const text = el('textarea', {id: 'cc-text', rows: '1', placeholder: 'Ask about this step', 'aria-label': 'Your question'});
const mic = el('button', {id: 'cc-mic', class: 'cc-btn', type: 'button', 'aria-label': 'Dictate', title: 'Dictate'}, svg('<rect x="6.8" y="2.5" width="4.4" height="8" rx="2.2"/><path d="M4 9a5 5 0 0 0 10 0M9 14v2"/>'));
const send = el('button', {id: 'cc-send', class: 'cc-btn', type: 'button', 'aria-label': 'Send'}, svg('<path d="M3 9h12M10 4l5 5-5 5"/>'));
const panel = el('div', {id: 'cc-panel', hidden: '', role: 'dialog', 'aria-label': 'Ask about this step'},
  el('div', {id: 'cc-where'}, whereLine, whereNum), log, el('div', {id: 'cc-form'}, text, mic, send));
document.body.append(panel, mark);

let where = null, cap = null, theme = null, outline = '', openNow = false, lastChat = [], slides = [], pollT = 0, fontsDone = false, seen = {}, failedShut = false;
const growErr = {}, broke = {};     // said once to him in this tab: a refused drawing, and a slide that broke while it played
try { seen = JSON.parse(store.get('seen', '{}')) || {}; } catch (_) { seen = {}; }
const toFrame = m => { if (frame.contentWindow) frame.contentWindow.postMessage(Object.assign({course: 1}, m), '*'); };
const narrow = () => matchMedia('(max-width:640px)').matches;

/* ---------- the look comes from the lesson ---------- */
function paintTheme(t) {
  if (!t) return;
  theme = t;
  const r = document.documentElement.style, fg = t.fg || '#ddd';
  r.setProperty('--cc-bg', t.bg || '#111'); r.setProperty('--cc-fg', fg); r.setProperty('--cc-hl', t.hl || '#f90');
  r.setProperty('--cc-line', `color-mix(in srgb, ${fg} 34%, transparent)`); r.setProperty('--cc-faint', `color-mix(in srgb, ${fg} 13%, transparent)`);
}
function takeFonts(list) {
  if (fontsDone || !Array.isArray(list)) return;
  fontsDone = true;
  const css = list.filter(s => typeof s === 'string' && s.length < 900000 && /^@font-face\s*\{/.test(s) && !/url\(\s*["']?(?!data:)/.test(s)).join('\n');
  if (css) document.head.append(el('style', {id: 'cc-fonts'}, css));
}

/* ---------- opening: nothing in the frame moves except, on a phone, a lift so the caption stays above the sheet ---------- */
function place() {
  if (!openNow) { frame.style.transform = ''; return; }
  if (narrow()) {
    panel.classList.remove('left', 'right');
    const sheet = panel.getBoundingClientRect().top;
    let lift = 0;
    if (cap && cap.y + cap.h > sheet - 8) lift = Math.min(cap.y + cap.h - sheet + 12, Math.max(0, cap.y - 8));
    frame.classList.add('cc-lift');
    frame.style.transform = lift > 0 ? `translateY(${-Math.round(lift)}px)` : '';
    return;
  }
  frame.style.transform = '';
  const W = innerWidth, H = innerHeight, M = 14, pw = panel.offsetWidth || 330, ph = parseFloat(getComputedStyle(panel).maxHeight) || panel.offsetHeight || 220;  // its full height: a thread that grows must not flip it later
  const over = x => !cap ? 0 : Math.max(0, Math.min(x + pw, cap.x + cap.w) - Math.max(x, cap.x)) * Math.max(0, Math.min(54 + ph, cap.y + cap.h) - Math.max(54, cap.y));
  const l = over(M), r = over(W - M - pw), side = l < r ? 'left' : 'right';
  panel.classList.toggle('left', side === 'left'); panel.classList.toggle('right', side === 'right');
  // a caption too wide to pass on either side, at the top: the panel opens under it
  const under = Math.min(l, r) > 0 && cap.y < H * .4;
  panel.style.top = under ? Math.round(cap.y + cap.h + 10) + 'px' : '';
  panel.style.maxHeight = under ? Math.round(H - cap.y - cap.h - 24) + 'px' : '';
}
/* The page says where its light/dark switch is, and the mark sits beside it. Clamped: a page cannot push the mark out of reach. */
function placeMark(c) {
  if (!c || !Number.isFinite(c.x) || !Number.isFinite(c.y) || !Number.isFinite(c.h)) return;
  mark.style.right = Math.round(Math.min(innerWidth - 40, Math.max(14, innerWidth - c.x + 8))) + 'px';
  mark.style.top = Math.round(Math.min(60, Math.max(4, c.y + c.h / 2 - 13))) + 'px';
}
function setOpen(on, focus = true) {
  openNow = !!on;
  panel.hidden = !openNow;
  mark.classList.toggle('on', openNow);
  mark.setAttribute('aria-expanded', String(openNow));
  store.set('open', openNow ? '1' : '0');
  toFrame({t: 'panel', open: openNow});
  if (openNow) {
    failedShut = false;
    mark.classList.remove('ready');
    paintWhere(); refresh();
    place();
    if (focus) text.focus({preventScroll: true});
    log.scrollTop = log.scrollHeight;
  } else {
    place();
    frame.focus();
  }
}
mark.addEventListener('click', e => { if (e.isTrusted) setOpen(!openNow); });
addEventListener('keydown', e => {
  if (e.key === 'Escape' && openNow) { e.preventDefault(); setOpen(false); }
});
if (window.visualViewport) {
  const kb = () => {
    const v = visualViewport, h = Math.max(0, innerHeight - v.height - v.offsetTop);
    document.documentElement.style.setProperty('--cc-kb', h + 'px');
    place();
  };
  visualViewport.addEventListener('resize', kb); visualViewport.addEventListener('scroll', kb);
}
addEventListener('resize', place);
// on a phone the sheet grows as the thread does: the lift follows, or an answer covers the caption it opened clear of
if (window.ResizeObserver) new ResizeObserver(() => { if (openNow && narrow()) place(); }).observe(panel);

/* ---------- what he sees in the thread ---------- */
function paintWhere() {
  whereLine.textContent = where ? (where.side ? 'side step: ' : '') + (where.shown || where.cap || where.title || '') : '';
  whereNum.textContent = where && where.scenes > 1 ? `${where.scene + 1}/${where.scenes}` : '';
}
function answerNode(body, sources) {
  const n = el('div', {class: 'cc-a'}), guess = /^guessing\b\s*:?/i.test(body);
  if (guess) { n.classList.add('guess'); n.append(el('span', {class: 'tag'}, 'guessing, not in his records')); body = body.replace(/^guessing\b\s*:?\s*/i, ''); body = body.charAt(0).toUpperCase() + body.slice(1); }
  for (const part of body.split(/(\[\d+\])/)) {
    const m = /^\[(\d+)\]$/.exec(part), s = m && (sources || [])[+m[1] - 1];
    if (s) { const a = el('a', {href: s.link, target: '_blank', rel: 'noopener', title: `${s.title}, ${s.date}`}, m[1]); n.append(el('sup', null, a)); }
    else if (!m) n.append(part);
  }
  return n;
}
function slideFor(aid) { return slides.find(s => s.ask === aid) || slides.find(s => s.id === 's' + String(aid).slice(1)); }
function actions(r) {
  const s = slideFor(r.id), row = el('div', {class: 'cc-acts'});
  if (s && s.status === 'ready') {
    row.append(el('button', {class: 'cc-act', type: 'button', onclick: e => { if (e.isTrusted) { noteSeen(s.id); toFrame({t: 'open-slide', id: s.id}); if (narrow()) setOpen(false); } }}, el('i'), 'See the side step'));
  } else if (s && s.status === 'making') {
    row.append(el('button', {class: 'cc-act busy', type: 'button', disabled: ''}, el('i'), 'Drawing it, you can carry on'));
  } else if (s && s.status === 'failed') {
    row.append(el('span', {class: 'cc-err'}, s.why || 'The drawing failed.'), el('button', {class: 'cc-act', type: 'button', onclick: e => { if (e.isTrusted) grow(r, true); }}, el('i'), 'Try again'));
  } else if (r.draw) {
    row.append(el('button', {class: 'cc-act', type: 'button', onclick: e => { if (e.isTrusted) grow(r); }}, el('i'), 'Draw it'));
  }
  return row.children.length ? row : null;
}
function paintLog() {
  const keep = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  log.replaceChildren();
  for (const r of lastChat) {
    log.append(el('div', {class: 'cc-q'}, r.q || ''));
    if (r.a) { log.append(answerNode(r.a, r.sources)); const a = actions(r); if (a) log.append(a); if (growErr[r.id]) log.append(el('div', {class: 'cc-err'}, growErr[r.id])); }
    else if (r.error) log.append(el('div', {class: 'cc-err'}, 'No answer: ' + r.error));
    else if (r.live) log.append(el('span', {class: 'cc-wait'}));
  }
  if (keep) log.scrollTop = log.scrollHeight;
}
function paintMark() {
  const making = slides.some(s => s.status === 'making'), ready = slides.some(s => s.status === 'ready' && !seen[s.id]);
  mark.classList.toggle('making', making);
  mark.classList.toggle('ready', (ready || failedShut) && !openNow && !making);
}
function noteSeen(id) { seen[id] = 1; store.set('seen', JSON.stringify(seen)); paintMark(); }

/* ---------- server ---------- */
async function refresh() {
  try {
    const d = await fetch('/api/course/state?rel=' + encodeURIComponent(REL), {cache: 'no-store'}).then(r => r.json());
    if (d.error) return;
    const live = lastChat.filter(r => r.live && !(d.chat || []).some(x => x.id === r.id && x.a));
    lastChat = (d.chat || []).map(r => { const l = live.find(x => x.id === r.id); return l || r; }).concat(live.filter(r => r.id === 'pending'));
    const ready = JSON.stringify((d.slides || []).filter(s => s.status === 'ready').map(s => s.id));
    const was = JSON.stringify(slides.filter(s => s.status === 'ready').map(s => s.id));
    const wasMaking = slides.filter(s => s.status === 'making').map(s => s.id);
    slides = d.slides || [];
    for (const s of slides) if (broke[s.id] && s.status === 'ready') Object.assign(s, {status: 'failed', why: broke[s.id]});
    if (!openNow && slides.some(s => s.status === 'failed' && wasMaking.includes(s.id))) failedShut = true;      // the mark says there is something to read; the panel says what
    if (ready !== was) toFrame({t: 'slides', list: slides.filter(s => s.status === 'ready'), seen});
    paintLog(); paintMark();
  } catch (_) {}
  clearTimeout(pollT);
  if (slides.some(s => s.status === 'making')) pollT = setTimeout(refresh, 4000);
}
function askShot() {
  return new Promise(res => {
    const r = Math.random().toString(36).slice(2, 9), done = v => { removeEventListener('message', on); clearTimeout(t); res(v); };
    const on = e => { if (e.source === frame.contentWindow && e.data && e.data.course === 1 && e.data.t === 'shot' && e.data.r === r) done(e.data); };
    const t = setTimeout(() => done(null), 400);
    addEventListener('message', on);
    toFrame({t: 'shot', r});
  });
}
async function ask() {
  const q = text.value.trim();
  if (!q) { text.focus(); return; }
  text.value = ''; text.style.height = 'auto';
  const t0 = performance.now();
  const row = {id: 'pending', q, live: true, a: ''};
  lastChat.push(row); paintLog(); log.scrollTop = log.scrollHeight;
  const got = await askShot();
  const at = (got && got.where) || where || {};
  let d;
  try {
    d = await fetch('/api/course/ask', {method: 'POST', headers: H, body: JSON.stringify({rel: REL, text: q, where: at, shot: (got && typeof got.url === 'string') ? got.url : '', outline})}).then(r => r.json());
  } catch (e) { d = {error: String(e.message || e)}; }
  if (d.error) { row.live = false; row.error = d.error; paintLog(); return; }
  row.id = d.id; row.sources = d.sources;
  let len = 0;
  const tick = async () => {
    let a;
    try { a = await fetch(`/api/course/answer?id=${d.id}&from=${len}`, {cache: 'no-store'}).then(r => r.json()); } catch (_) { setTimeout(tick, 400); return; }
    if (a.done) { row.live = false; row.a = a.full || row.a; row.draw = a.draw; row.error = a.error; row.first_ms = a.first_ms; window.__ccFirst = a.first_ms; paintLog(); return; }
    if (a.text) {
      if (row.client_ms === undefined) { row.client_ms = Math.round(performance.now() - t0); window.__ccClientFirst = row.client_ms; }
      row.a += a.text; len = a.len; paintLog();
    }
    setTimeout(tick, 140);
  };
  tick();
}
async function grow(r, again) {
  const d = await fetch('/api/course/grow', {method: 'POST', headers: H, body: JSON.stringify({rel: REL, id: r.id, again: !!again})}).then(x => x.json()).catch(e => ({error: String(e)}));
  delete growErr[r.id];
  if (d.error) { growErr[r.id] = d.error; paintLog(); return; }
  const s = slideFor(r.id);
  if (s) delete broke[s.id];
  await refresh();
}
send.addEventListener('click', e => { if (e.isTrusted) ask(); });
text.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.isTrusted) { e.preventDefault(); ask(); }
  e.stopPropagation();
  if (e.key === 'Escape') { e.preventDefault(); setOpen(false); }
});
text.addEventListener('input', () => { text.style.height = 'auto'; text.style.height = Math.min(120, text.scrollHeight) + 'px'; });

/* ---------- dictation: the Workbench's own speech worker, nothing leaves the machine ---------- */
let rec = null;
if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.MediaRecorder) mic.hidden = true;
async function micStop() { if (rec && rec.state === 'recording') rec.stop(); }
mic.addEventListener('click', async e => {
  if (!e.isTrusted) return;
  if (rec && rec.state === 'recording') { micStop(); return; }
  fetch('/api/stt/warm', {method: 'POST', headers: H, body: '{}'}).catch(() => {});
  let stream;
  try { stream = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true}}); }
  catch (err) { text.placeholder = 'The browser refused the microphone'; return; }
  const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4'].find(m => MediaRecorder.isTypeSupported(m)) || '';
  const chunks = [];
  rec = new MediaRecorder(stream, mime ? {mimeType: mime} : {});
  rec.ondataavailable = ev => { if (ev.data && ev.data.size) chunks.push(ev.data); };
  rec.onstop = async () => {
    stream.getTracks().forEach(t => t.stop());
    mic.classList.remove('rec'); mic.classList.add('busy');
    try {
      const blob = new Blob(chunks, {type: rec.mimeType || 'audio/webm'});
      const b64 = await new Promise((ok, no) => { const f = new FileReader(); f.onload = () => ok(String(f.result).split(',')[1] || ''); f.onerror = no; f.readAsDataURL(blob); });
      const d = await fetch('/api/stt/transcribe', {method: 'POST', headers: H, body: JSON.stringify({audio: b64, mime: blob.type})}).then(r => r.json());
      if (d.text) { text.value = (text.value ? text.value + ' ' : '') + d.text.trim(); text.dispatchEvent(new Event('input')); text.focus(); }
      else if (d.error) text.placeholder = d.error;
    } catch (err) { text.placeholder = 'Dictation failed'; }
    mic.classList.remove('busy');
  };
  rec.start();
  mic.classList.add('rec');
});

/* ---------- the page: it says where he is, nothing it says is ever posted as him ---------- */
const POS = () => 'pos.' + REL;
addEventListener('message', e => {
  if (e.source !== frame.contentWindow || !e.data || e.data.course !== 1) return;
  const m = e.data;
  if (m.t === 'ready' || m.t === 'where') {
    if (m.where && typeof m.where === 'object') {
      where = m.where;
      if (typeof where.lesson === 'string' && where.lesson && where.lesson !== REL && /\.html?$/.test(where.lesson)) { REL = where.lesson; lastChat = []; slides = []; refresh(); }
      if (m.t === 'where' && Number.isInteger(where.scene)) store.set(POS(), `${where.scene}.${where.step || 0}`);
    }
    cap = m.cap && typeof m.cap === 'object' ? m.cap : null;
    placeMark(m.ctl);
    if (m.theme && typeof m.theme === 'object') paintTheme(m.theme);
    paintWhere(); place();
  }
  if (m.t === 'ready') {
    takeFonts(m.fonts);
    if (typeof m.outline === 'string') outline = m.outline.slice(0, 6000);
    refresh();
    const saved = store.get(POS(), ''), mm = /^(\d+)\.(\d+)$/.exec(saved);
    if (mm && where && where.scene === 0 && where.step === 0 && +mm[1] > 0 && +mm[1] < (where.scenes || 1) - 1) toFrame({t: 'go', scene: +mm[1], step: +mm[2]});
    if (store.get('open', '0') === '1' && !openNow) setOpen(true, false);
  } else if (m.t === 'open') setOpen(true);
  else if (m.t === 'close') { if (openNow) setOpen(false); }
  else if (m.t === 'slide-opened' && typeof m.id === 'string') noteSeen(m.id);
  else if (m.t === 'slide-broke' && typeof m.id === 'string') {
    broke[m.id] = 'It broke while it played: ' + String(m.why || '').slice(0, 200);
    const s = slides.find(x => x.id === m.id);
    if (s) { s.status = 'failed'; s.why = broke[m.id]; paintLog(); paintMark(); }
  }
});
frame.src = S.doc + encodeURIComponent(REL);
window.__cc = {setOpen, state: () => ({where, cap, openNow, slides, chat: lastChat, rel: REL})};
})();
