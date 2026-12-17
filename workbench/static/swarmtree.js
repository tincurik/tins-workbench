/* The agent tree, as the Agents page (panes/swarm.js) draws it; its glyphs and words are every pane's (an agent pane's own workers: wires.js Panel).
   A real tree: cards joined by branches you can follow, thick where more is at work, with work flowing along them to whoever is busy
   (Agent Flow's particles, Langfuse's deterministic layout and counted nodes). Who works comes first and what has ended folds into a
   count on its parent, so a night of 40 agents fits one screen. Runs and processes sit beside their agent as pods, never between rows.
   Wide: left to right. Narrow, a phone: top down. Cards are patched in place and glide when the tree changes: a poll never
   replaces what is under the pointer. Clicking a card opens that agent's pane beside the page. A global because its callers are
   evaluated separately. */
(function () {
const WORK = ['working', 'tool', 'stalled'];
const STATES = ['working', 'tool', 'child', 'review', 'stalled', 'limit', 'dead', 'awaiting', 'ended', 'stopped', 'idle', 'process'];
const WORD = {working: 'working', tool: 'waiting on a tool', child: 'waiting on a child', review: 'in review', stalled: 'stalled',
              limit: 'hit a limit', dead: 'dead', awaiting: 'awaiting sign-off', ended: 'ended', stopped: 'stopped', idle: 'idle', process: 'other processes'};
/* A worker stopped on a question has not finished: the waiting ring, not the check of a finished one */
/* A worker whose report is in the loop's blind review (swarm._reviewing) is still at work, with a mark of its own: a lens, not the finished check */
const markOf = (n, st = n.state) => n.holding ? 'child' : n.reviewing ? 'review' : st || 'idle';
const NS = 'http://www.w3.org/2000/svg';
/* One device pixel's grid, in css px. A card's translate must be whole device pixels: at 1.25 or 1.5 a whole css px is not. */
const onGrid = (v, dpr = window.devicePixelRatio || 1) => Math.round(v * dpr) / dpr;
const overGrid = (v, dpr = window.devicePixelRatio || 1) => Math.ceil(v * dpr - 1e-6) / dpr;
/* A line of W device pixels has both edges on the grid when an odd W is centred on a pixel's middle. */
const onLine = (v, W, dpr = window.devicePixelRatio || 1) => (Math.round(v * dpr - W / 2) + W / 2) / dpr;
const scaleChange = fn => matchMedia(`(resolution:${window.devicePixelRatio || 1}dppx)`).addEventListener('change', fn, {once: true});
const MARK = {
  working: '<circle cx="9" cy="9" r="7.2" fill="none" stroke="currentColor" stroke-width="1.8" opacity=".22"/><circle class="sw-spin" cx="9" cy="9" r="7.2" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-dasharray="11 34.3"/><circle class="sw-core" cx="9" cy="9" r="3" fill="currentColor"/>',
  tool: '<circle cx="9" cy="9" r="7" fill="none" stroke="currentColor" stroke-width="1.5" opacity=".4"/><path class="sw-core" d="M9 3.6a5.4 5.4 0 0 1 0 10.8z" fill="currentColor"/>',
  child: '<circle cx="9" cy="9" r="6.4" fill="none" stroke="currentColor" stroke-width="1.5"/><circle cx="9" cy="9" r="1.9" fill="currentColor"/>',
  review: '<circle cx="7.8" cy="7.8" r="4.6" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M11.3 11.3 15.4 15.4" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
  stalled: '<path d="M9 2.8 16 15H2z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/>',
  limit: '<rect x="3.4" y="3.4" width="11.2" height="11.2" rx="2.4" fill="currentColor"/>',
  dead: '<path d="M4 4l10 10M14 4 4 14" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/>',
  awaiting: '<path d="M9 2.4 15.6 9 9 15.6 2.4 9z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/>',
  ended: '<path d="M3.8 9.4 7.4 13l6.8-7.8" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/>',
  stopped: '<circle cx="9" cy="9" r="6.4" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M4.6 13.4l8.8-8.8" stroke="currentColor" stroke-width="1.5"/>',
  idle: '<circle cx="9" cy="9" r="2.2" fill="currentColor"/>',
  process: '<circle cx="9" cy="9" r="3.4" fill="none" stroke="currentColor" stroke-width="1.5"/>'};
const AGENT = ['pane', 'worker', 'subagent'];
const POD = 168, TIGHT = 106;    // a pod's width plus its gap, roomy and tight; the layout needs them without measuring
const RUN_RECENT_S = 3 * 3600;   // a failed run is news for this long, then it is in Runs

/* Anything a person should see moving or needs to look at. A death stays loud for an hour, then it is history. What waits for his
   sign-off is on the ledger above the tree, so its branch folds with the rest. A worker holding for an answer stays (swarm._holding): nothing else moves until someone answers it. */
function loud(n, now) {
  const here = ['working', 'tool', 'child', 'stalled', 'limit'].includes(n.state) || n.holding || n.reviewing || (n.state === 'dead' && now - (n.dead_at || 0) < 3600);
  return here || (n.runs || []).some(r => r.live) || (n.kids || []).some(k => isAgent(k) && loud(k, now));
}
const isAgent = n => n.kind !== 'process' && n.kind !== 'family';
const phone = () => document.documentElement.classList.contains('phone-shell');
function el0(tag, cls, text) { const n = document.createElement(tag); n.className = cls; if (text != null) n.textContent = text; return n; }
/* A glyph brings its stylesheet: the agent head, the picker and the bar's search draw it with no View on the page, and without the sheet
   the working circle stood still ("the little green circles ... arent rotating anymore?"). */
function glyph(st) { ensureCss(); st = st || 'idle'; const s = el0('span', 'sw-glyph sw-st-' + st); s.innerHTML = `<svg viewBox="0 0 18 18" aria-hidden="true">${MARK[st] || MARK.idle}</svg>`; return s; }
function set(node, text) { if (node.textContent !== text) node.textContent = text; }
function svgEl(tag, attrs) {
  const n = document.createElementNS(NS, tag);
  Object.entries(attrs).forEach(([k, v]) => n.setAttribute(k, v));
  return n;
}
function dur(s) { s = Math.max(0, Math.round(s || 0)); return s < 90 ? s + 's' : s < 5400 ? Math.round(s / 60) + 'm' : (s / 3600).toFixed(1) + 'h'; }
function money(v) { return v == null ? '' : WB.fmt.eur(v); }
function shortModel(m, eff) {
  if (!m) return '';
  const s = String(m).toLowerCase();
  let tag = s.includes('neon') ? 'Neon' : s.includes('opus') ? 'Opus' : s.includes('sonnet') ? 'Sonnet'
    : s.includes('haiku') ? 'Haiku' : s.includes('fable') ? 'Fable' : s.includes('gpt-5') || s.includes('codex') ? 'Codex'
    : s.includes('gemini') ? 'Gemini' : String(m).replace(/^[^:]+:/, '').slice(0, 12);
  if (eff && !phone() && eff !== 'high') tag += ' ' + eff;
  return tag;
}
/* What it is doing, in a few words: the first sentence of a line the card would cut anyway. */
function few(s) {
  s = String(s || '').trim();
  const cmd = /^(run_command|Bash|read_file|Read|edit_file|Edit|write_file|Write|Grep|Glob|search_web|WebSearch|WebFetch):\s*([^\n]*)/i.exec(s);
  if (cmd) {
    const [, tool, arg] = cmd;
    if (phone()) {
      if (tool === 'run_command' || tool === 'Bash') return 'Running command…';
      if (tool === 'read_file' || tool === 'Read') return 'Reading ' + (arg.split('/').pop() || 'file').slice(0, 36);
      if (tool === 'edit_file' || tool === 'Edit') return 'Editing ' + (arg.split('/').pop() || 'file').slice(0, 36);
      if (tool === 'write_file' || tool === 'Write') return 'Writing ' + (arg.split('/').pop() || 'file').slice(0, 36);
      if (tool === 'Grep' || tool === 'Glob') return 'Searching codebase…';
      return 'Searching web…';
    }
    return s.split(/\s*(?:<<|\||&&|;|\n)/)[0];
  }
  if (/^[A-Z]\w+: /.test(s)) return s.split(/\s*(?:<<|\||&&|;|\n)/)[0];     // a tool call: the command, not its script
  const m = /^(.{18,}?)[.;:](\s|$)/.exec(s);
  return m ? m[1] : s;
}
const MACHINE = /^(Bash|Read|Edit|Write|Grep|Glob|WebFetch|WebSearch|Agent|Task|Skill|ToolSearch|TodoWrite|NotebookEdit): /;


const CSS = `
.sw-page{container-type:inline-size;display:flex;flex-direction:column;height:100%;min-height:0;background:var(--bg)}
.sw-top{display:flex;align-items:center;gap:12px;padding:9px 14px 7px;flex-wrap:wrap}
.sw-sum{display:flex;flex-wrap:wrap;gap:4px 14px;flex:1 1 0;min-width:0;font-size:12px;color:var(--dim)}
.sw-count{display:inline-flex;align-items:center;gap:5px;white-space:nowrap;cursor:pointer}
.sw-count:hover{color:var(--ink)}
.sw-count b{font-weight:600;color:var(--ink)}
.sw-total{color:var(--faint);cursor:default}
.sw-total:hover{color:var(--faint)}
.sw-wins{display:flex;gap:2px;flex:0 0 auto}
.sw-wins button{background:none;border:0;color:var(--faint);font:inherit;font-size:11.5px;padding:2px 7px;border-radius:5px;cursor:pointer}
.sw-wins button[aria-pressed=true]{background:var(--sunk);color:var(--ink)}
.sw-theme{background:none;border:0;color:var(--dim);font-size:14px;line-height:1;padding:3px 6px;cursor:pointer;flex:0 0 auto;border-radius:5px}
.sw-theme:hover,.sw-wins button:hover{color:var(--ink)}
.sw-axis{position:relative;flex:0 0 240px;height:24px;min-width:0}
.sw-lane{position:absolute;inset:0;width:100%;height:100%;display:block}
.sw-lane path{fill:var(--gain);opacity:.32;stroke:none}
.sw-lanepeak{position:absolute;right:calc(100% + 6px);bottom:0;font-size:10px;font-family:var(--mono);color:var(--faint);white-space:nowrap}
.sw-scroll{flex:1 1 auto;min-height:0;overflow:auto}
.sw-list{position:relative;min-height:100%;overflow:hidden}
.sw-branches{position:absolute;left:0;top:0;pointer-events:none;overflow:visible}
.sw-br,.sw-flow{fill:none;transition:d .45s cubic-bezier(.22,.8,.3,1),opacity .2s}
.sw-br{stroke:color-mix(in srgb,var(--dim) 42%,var(--bg));stroke-linecap:round;stroke-linejoin:round}
.sw-br[data-b=wait]{stroke:color-mix(in srgb,var(--dim) 80%,var(--bg))}
.sw-br[data-b=busy]{stroke:color-mix(in srgb,var(--gain) 68%,var(--bg))}
.sw-br[data-b=look]{stroke:color-mix(in srgb,var(--yel) 78%,var(--bg))}
.sw-br[data-b=dead]{stroke:color-mix(in srgb,var(--loss) 72%,var(--bg))}
.sw-trunk{fill:color-mix(in srgb,var(--gain) 68%,var(--bg));stroke:none;transition:d .45s cubic-bezier(.22,.8,.3,1),opacity .2s}
.sw-flow{stroke:var(--gain);stroke-linecap:round;stroke-dasharray:.1 17;animation:sw-flow 1.7s linear infinite}
@keyframes sw-flow{to{stroke-dashoffset:-17.1}}
.sw-node{position:absolute;left:0;top:0;box-sizing:border-box;display:flex;align-items:center;gap:7px;padding:0 9px 0 7px;border-radius:9px;background:var(--panel);border:1px solid var(--line);transition:transform .45s cubic-bezier(.22,.8,.3,1),opacity .25s,border-color .3s,box-shadow .3s}
.sw-node.sw-enter{opacity:0}
.sw-clickable{cursor:pointer}
.sw-clickable:hover{border-color:var(--dim)}
.sw-node[data-state=working]{border-color:color-mix(in srgb,var(--gain) 60%,var(--line));box-shadow:0 0 0 3px color-mix(in srgb,var(--gain) 10%,transparent)}
.sw-node[data-state=tool]{border-color:color-mix(in srgb,var(--gain) 38%,var(--line))}
.sw-node[data-state=stalled],.sw-node[data-state=limit],.sw-node[data-state=awaiting]{border-color:color-mix(in srgb,var(--yel) 55%,var(--line))}
.sw-node[data-state=dead]{border-color:color-mix(in srgb,var(--loss) 60%,var(--line))}
.sw-node[data-state=ended],.sw-node[data-state=stopped],.sw-node[data-state=idle]{background:transparent;border-color:var(--hair)}
.sw-node[data-state=awaiting][data-off=true]{border-color:var(--line)}
.sw-node[data-kind=group]{background:transparent;border-style:dashed}
.sw-glyph{display:inline-flex;width:15px;height:15px;flex:0 0 auto;align-self:center}
.sw-glyph svg{width:100%;height:100%;display:block;overflow:visible}
.sw-node>.sw-glyph{width:18px;height:18px}
.sw-st-working,.sw-st-tool{color:var(--gain)}
.sw-st-child{color:var(--dim)}
.sw-st-review{color:var(--accent,var(--dim))}
.sw-st-stalled,.sw-st-limit,.sw-st-awaiting{color:var(--yel)}
.sw-st-dead{color:var(--loss)}
.sw-st-ended,.sw-st-stopped,.sw-st-idle,.sw-st-process{color:var(--faint)}
.sw-node[data-off=true] .sw-st-awaiting,.sw-node[data-state=awaiting][data-off=true] .sw-word{color:var(--ink,var(--fg))}
/* Never an endless transform or opacity here: the compositor then lifts every card drawn after the mark onto a layer, and their text loses its LCD smoothing ("agents is still soft and blurry af"). */
.sw-spin{animation:sw-spin 2.4s linear infinite}
@keyframes sw-spin{to{stroke-dashoffset:-45.3}}
.sw-core{animation:sw-breathe 2.4s ease-in-out infinite}
@keyframes sw-breathe{50%{fill-opacity:.55;r:2.46px}}
.parked .sw-spin,.parked .sw-core,.parked .sw-flow{animation-play-state:paused}
@media (prefers-reduced-motion:reduce){.sw-spin,.sw-core,.sw-flow{animation:none}.sw-node,.sw-br,.sw-flow{transition:none}.sw-flow{display:none}}
.sw-text{min-width:0;flex:1 1 auto;display:flex;flex-direction:column;justify-content:center;gap:2px}
.sw-line{display:flex;align-items:center;gap:7px;min-width:0;line-height:18px}
.sw-name{font-size:12.5px;font-weight:600;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:0 1 auto}
.sw-node[data-depth="0"] .sw-name{font-size:13px}
.sw-model{font-size:10px;color:var(--faint);font-family:var(--mono);white-space:nowrap;flex:0 1000 auto;min-width:0;overflow:hidden}
.sw-narrowcard .sw-model{display:none}
.sw-time,.sw-cost{font-size:10.5px;font-family:var(--mono);color:var(--dim);white-space:nowrap;flex:0 0 auto}
.sw-time{margin-left:auto}
.sw-over{color:var(--yel)}
.sw-line2{font-size:11.5px;color:var(--dim);line-height:17px}
.sw-word{color:var(--faint);white-space:nowrap;flex:0 0 auto;max-width:70%;overflow:hidden;text-overflow:ellipsis}
.sw-word:empty{display:none}
.sw-step{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;flex:1 1 0}
.sw-machine{font-family:var(--mono);font-size:10.5px}
.sw-fresh{animation:sw-fresh .5s ease-out}
@keyframes sw-fresh{from{opacity:.25}}
.sw-age{font-size:10px;color:var(--faint);flex:0 0 auto;font-family:var(--mono)}
.sw-age:empty{display:none}
.sw-node[data-state=ended] .sw-name,.sw-node[data-state=stopped] .sw-name,.sw-node[data-state=idle] .sw-name,.sw-node[data-kind=group] .sw-name{font-weight:500;color:var(--dim)}
.sw-node[data-state=ended] .sw-line2,.sw-node[data-state=stopped] .sw-line2,.sw-node[data-state=idle] .sw-line2{color:var(--faint)}
.sw-node[data-state=dead] .sw-word{color:var(--loss)}
.sw-node[data-state=stalled] .sw-word,.sw-node[data-state=limit] .sw-word,.sw-node[data-state=awaiting] .sw-word{color:var(--yel)}
.sw-flash{animation:sw-flash 1.6s ease-out}
@keyframes sw-flash{0%,40%{box-shadow:0 0 0 3px var(--accent)}}
.sw-pods{display:flex;gap:4px;align-items:center;min-width:0;flex-wrap:nowrap}
.sw-pods:empty{display:none}
.sw-beside{position:absolute;left:100%;top:0;bottom:0;height:max-content;margin:auto 0 auto 8px}
.sw-beside::before{content:"";position:absolute;left:-8px;top:50%;width:8px;border-top:1px dotted var(--faint)}
.sw-inside{margin-top:3px}
.sw-inside .sw-pod{width:auto;max-width:164px;flex:0 1 auto;min-width:0}
.sw-inside .sw-podname{flex:0 1 auto}
.sw-tight .sw-pod{width:102px}
.sw-tight .sw-podbar{display:none}
.sw-tight .sw-podsum,.sw-tight .sw-proc{width:auto;max-width:102px}
.sw-node:has(.sw-inside:not(:empty)){align-items:flex-start;padding-top:4px}
.sw-pod{box-sizing:border-box;flex:0 0 auto;width:164px;height:18px;display:inline-flex;align-items:center;gap:4px;padding:0 6px 0 3px;border-radius:9px;border:1px solid var(--line);background:var(--bg);font-size:10px;color:var(--dim);white-space:nowrap;overflow:hidden}
.sw-pod.sw-run,.sw-podsum,.sw-more{cursor:pointer}
.sw-pod:hover{border-color:var(--dim);color:var(--ink)}
.sw-podname{min-width:0;flex:1 1 0;overflow:hidden;text-overflow:ellipsis}
.sw-podeta{flex:0 0 auto;font-family:var(--mono);color:var(--faint)}
.sw-podbar{flex:0 0 22px;height:4px;border-radius:2px;background:var(--line);overflow:hidden;display:block}
.sw-podbar i{display:block;height:100%;background:var(--gain);border-radius:2px;transition:width .6s}
.sw-podbar:empty{display:none}
.sw-pod[data-state=queued] .sw-podbar i{background:var(--faint)}
.sw-runglyph{font-family:var(--mono);font-size:8.5px;letter-spacing:.02em;color:var(--dim);border-radius:7px;padding:0 4px;line-height:12px;background:var(--sunk);flex:0 0 auto}
.sw-pod[data-gpu] .sw-runglyph{background:color-mix(in srgb,var(--gain) 22%,transparent);color:var(--gain);font-weight:600}
.sw-podsum,.sw-more,.sw-proc{width:auto;padding:0 8px;background:transparent}
.sw-podsum[data-kind=failed]{color:var(--loss);border-color:color-mix(in srgb,var(--loss) 45%,var(--line))}
.sw-podsum[data-kind=stale],.sw-proc[data-stale]{color:var(--yel);border-color:color-mix(in srgb,var(--yel) 45%,var(--line))}
.sw-more{color:var(--faint);border-style:dashed}
.sw-more b{font-weight:500;color:var(--yel)}
.sw-knob{position:absolute;right:-8px;top:50%;margin-top:-7px;width:14px;height:14px;padding:0;border-radius:50%;border:1px solid var(--line);background:var(--panel);color:var(--faint);font-size:10px;line-height:11px;cursor:pointer;opacity:0;transition:opacity .15s;z-index:1}
.sw-node:hover .sw-knob,.sw-knob:focus-visible{opacity:1}
.sw-knob:hover{color:var(--ink);border-color:var(--dim)}
.sw-quiet{position:absolute;left:0;top:0;height:22px;line-height:20px;box-sizing:border-box;padding:0 10px;font-size:11px;color:var(--faint);cursor:pointer;border:1px dashed var(--line);border-radius:11px;background:none;transition:transform .45s cubic-bezier(.22,.8,.3,1)}
.sw-quiet:hover{color:var(--ink);border-color:var(--dim)}
.sw-empty{padding:16px 14px;font-size:12px;color:var(--faint)}
.sw-focus .sw-node:not(.sw-chain){opacity:.42}
.sw-focus .sw-br:not(.sw-chain),.sw-focus .sw-flow:not(.sw-chain),.sw-focus .sw-trunk{opacity:.22}
/* On the Agents page the attention colour means one thing: it needs the owner (The owner passed it, 03-11). A stalled agent, a limit, a stale pod read in ink; dead stays red. Rail and the workers strip keep their amber. */
.sw-page .sw-st-stalled,.sw-page .sw-st-limit,.sw-page .sw-over,.sw-page .sw-node[data-state=stalled] .sw-word,.sw-page .sw-node[data-state=limit] .sw-word,.sw-page .sw-podsum[data-kind=stale],.sw-page .sw-proc[data-stale]{color:var(--ink,var(--fg))}
.sw-page .sw-node[data-state=stalled],.sw-page .sw-node[data-state=limit]{border-color:var(--line)}
.sw-page .sw-podsum[data-kind=stale],.sw-page .sw-proc[data-stale]{border-color:var(--line)}
.sw-page .sw-br[data-b=look]{stroke:color-mix(in srgb,var(--dim) 70%,var(--bg))}
.sw-page .sw-node[data-need=true]{border-color:color-mix(in srgb,var(--yel) 55%,var(--line))}
.sw-page .sw-node[data-need=true] .sw-word{color:var(--yel)}
.sw-count[data-count=need]{font-weight:700;color:var(--yel)}
.sw-count[data-count=need][data-none]{font-weight:400;color:var(--faint)}
.sw-count[data-count=need] b{color:inherit}
@container (max-width:1120px){.sw-axis{display:none}}
@container (max-width:680px){
  .sw-top{padding:8px;gap:6px;flex-wrap:nowrap;align-items:flex-start}
  .sw-axis,.sw-wins{display:none}
  .sw-sum{gap:2px 10px}
  .sw-count[data-count=ended],.sw-count[data-count=stopped],.sw-count[data-count=process]{display:none}
}
@media (pointer:coarse){.sw-knob{display:none}}
`;

function ensureCss() {
  if (document.getElementById('sw-css')) return;
  const s = document.createElement('style');
  s.id = 'sw-css';
  s.textContent = CSS;
  document.head.append(s);
}

class View {
  constructor(WB) {
    ensureCss();
    this.WB = WB;
    this._rows = new Map();
    this._paths = new Map();
    this._trunks = new Map();
    const pre = 'wb.swarm.';
    const load = (k, d) => { try { return JSON.parse(localStorage.getItem(pre + k)) ?? d; } catch (_) { return d; } };
    this._save = (k, v) => { try { localStorage.setItem(pre + k, JSON.stringify(v)); } catch (_) {} };
    this._win = load('window', 3600);
    this._fold = load('fold', {});          // node key -> true: its branch is shut
    this._open = load('open', {});          // node key -> true: what has ended under it is shown
    this._quiet = load('quiet', false);     // the quiet roots are shown
    this._list = el0('div', 'sw-list');
    this._svg = svgEl('svg', {class: 'sw-branches', 'aria-hidden': 'true'});
    this._list.append(this._svg);
    this.node = this._list;
    this._w = 0; this._h = 0;
    if (window.ResizeObserver) {
      this._ro = new ResizeObserver(() => {
        if (!this._list.isConnected) { this.destroy(); return; }
        const box = this._scroller();
        const w = this._list.clientWidth, h = box ? box.clientHeight : 0;
        if (w === this._w && h === this._h) return;
        this._w = w; this._h = h;
        this._paint();
      });
      this._ro.observe(this._list);
    }
  }
  destroy() {
    if (this._ro) { this._ro.disconnect(); this._ro = null; }
  }
  _scroller() { return this._list.closest('.sw-scroll'); }
  setWindow(s) { this._win = s; this._save('window', s); }
  get window() { return this._win; }
  paint(d) { this._d = d; this._paint(); }

  /* What shows of a node's agents, and what has folded into its count. */
  _kids(n, now) {
    const agents = (n.kids || []).filter(isAgent);
    if (this._fold[n.key]) return {shown: [], hidden: agents};
    if (this._open[n.key]) return {shown: agents, hidden: []};
    return {shown: agents.filter(k => loud(k, now)), hidden: agents.filter(k => !loud(k, now))};
  }

  /* The pods beside an agent: its live runs and processes one by one, what else happened as a count, and its folded branch. */
  _podsOf(n, hidden, now) {
    const runs = n.runs || [];
    const live = runs.filter(r => r.live).sort((a, b) => (b.job ? 1 : 0) - (a.job ? 1 : 0));
    const fresh = r => now - (r.updated || 0) < RUN_RECENT_S;
    const failed = runs.filter(r => !r.live && r.outcome === 'failure' && fresh(r)).length;
    const stale = runs.filter(r => !r.live && r.off && r.outcome !== 'failure' && fresh(r)).length;
    const items = [];
    if (hidden.length || this._open[n.key] && (n.kids || []).some(k => isAgent(k) && !loud(k, now))) items.push({more: true, hidden});
    live.forEach(r => items.push({run: r}));
    (n.kids || []).filter(k => !isAgent(k)).forEach(k => items.push({proc: k}));
    if (failed) items.push({sum: 'failed', count: failed});
    if (stale) items.push({sum: 'stale', count: stale});
    return items;
  }

  /* Every card's place, from the data and the widths alone: the same tree always draws the same. */
  _layout(d) {
    const now = d.now, roots = d.roots || [];
    const out = [];
    const mob = phone();
    const tops = roots.filter(r => (mob && r.kind === 'group') ? this._quiet : (loud(r, now) || now - (r.touched || 0) < 1800 || r.kind === 'group' || this._quiet));
    const quietRoots = roots.filter(r => !tops.includes(r));
    const W = this._list.clientWidth || this._w || 1000;
    const wide = W >= 760, big = W >= 1300;
    const touch = window.matchMedia && matchMedia('(pointer:coarse)').matches;
    // the visible tree first: its leaves decide the row height, its depth the column width
    const make = (n, depth, parent) => {
      const {shown, hidden} = this._kids(n, now);
      const spec = {key: n.key, n, depth, parent, pods: this._podsOf(n, hidden, now), hidden, kids: []};
      spec.kids = shown.map(k => make(k, depth + 1, spec));
      out.push(spec);
      return spec;
    };
    const trees = tops.map(n => make(n, 0, null));
    const maxDepth = out.reduce((m, s) => Math.max(m, s.depth), 0);
    const leaves = s => s.kids.length ? s.kids.reduce((a, k) => a + leaves(k), 0) : 1;
    const nLeaves = trees.reduce((a, t) => a + leaves(t), 0);
    const pad = mob ? 14 : 10, rootGap = wide ? 10 : mob ? 10 : 6, foot = quietRoots.length ? 42 : 0;
    const box = this._scroller();
    const room = box && box.clientHeight || 700;
    const avail = room - pad * 2 - foot - rootGap * Math.max(0, trees.length - 1);
    const rowH = wide ? Math.max(35, Math.min(46, Math.floor(avail / Math.max(1, nLeaves)))) : mob ? 68 : touch ? 54 : 48;
    const h0 = mob ? 62 : rowH - 4, gapX = 46;
    // Roomy: equal columns. Beside an open pane the outer columns give way, so the deepest keeps its words and its pods their place.
    const deepPods = out.some(s => s.depth === maxDepth && s.pods.length);
    const free = W - pad * 2 - gapX * maxDepth - (deepPods ? (big ? POD + 12 : 2 * TIGHT + 12) : 0);
    const even = Math.floor(free / (maxDepth + 1));
    const inner = big ? Math.max(210, Math.min(360, even)) : Math.max(210, Math.min(280, Math.floor(even * 0.8)));
    const deep = big ? inner : Math.max(210, Math.min(360, free - inner * maxDepth));
    const colX = d => pad + d * (inner + gapX), colW = d => d === maxDepth ? deep : inner;
    const step = mob ? 18 : 13;
    let y = pad, maxRight = W;
    const place = s => {
      const x = wide ? colX(s.depth) : pad + Math.min(s.depth, 5) * step;
      const w = wide ? colW(s.depth) : Math.max(150, W - x - pad);
      let beside = 0;
      s.tight = false;
      if (s.pods.length && wide && !s.kids.length) {
        const room = W - (x + w) - 18;
        beside = Math.floor(room / POD);
        if (beside < Math.min(3, s.pods.length) && Math.floor(room / TIGHT) > beside) { beside = Math.floor(room / TIGHT); s.tight = true; }
        if (beside < 2 && s.pods.length > 1) beside = 0;   // a lone "+2" would hide the job it stands for
      }
      const inside = s.pods.length && !beside;
      s.podMax = beside || Math.max(1, Math.floor((w - 34) / 100));
      s.podsAt = beside ? 'beside' : 'inside';
      const h = inside ? Math.max(h0, mob ? 86 : 62) : h0;
      s.x = x; s.w = w; s.h = h;
      if (!s.kids.length) {
        s.y = y;
        y += Math.max(rowH, h + 4);
        return;
      }
      if (!wide) {
        s.y = y;
        y += h + 4;
        s.kids.forEach(place);
        return;
      }
      const top = y;
      s.kids.forEach(place);
      const first = s.kids[0], last = s.kids[s.kids.length - 1];
      const mid = (first.y + first.h / 2 + last.y + last.h / 2) / 2;
      s.y = Math.max(top, Math.round(mid - h / 2));
      y = Math.max(y, s.y + h + 4);
      maxRight = Math.max(maxRight, x + w + pad);
    };
    trees.forEach(t => { place(t); y += rootGap; });
    if (wide) out.forEach(s => { maxRight = Math.max(maxRight, s.x + s.w + pad); });
    out.forEach(s => {
      const right = onGrid(s.x + s.w), bottom = onGrid(s.y + s.h);
      s.x = onGrid(s.x); s.y = onGrid(s.y);
      s.w = onGrid(right - s.x); s.h = onGrid(bottom - s.y);
    });
    const quiet = quietRoots.length ? {count: quietRoots.length, x: onGrid(pad), y: onGrid(y)} : null;
    return {specs: out, wide, height: overGrid(y + (quiet ? 26 : 0) + pad - rootGap), width: overGrid(maxRight), quiet};
  }

  _paint() {
    const d = this._d;
    if (!d) return;
    const W = this._list.clientWidth;
    if (!W) return;                    // a shut strip draws when it opens
    const scale = window.devicePixelRatio || 1;
    if (this._scale !== scale) {   // another screen or a browser zoom moves the grid, and may leave every size as it was
      this._scale = scale;
      scaleChange(() => { if (this._scale === scale && this._list.isConnected) { this._scale = 0; this._paint(); } });
    }
    const L = this._layout(d), next = new Map(), wasEmpty = !this._rows.size;
    if (!L.specs.length && !L.quiet) {
      this._rows.forEach(r => r.node.remove());
      this._rows = next;
      this._paths.forEach(p => { p.br.remove(); p.flow.remove(); });
      this._paths.clear();
      this._trunks.forEach(p => p.remove());
      this._trunks.clear();
      if (!this._empty) { this._empty = el0('div', 'sw-empty', d.disabled ? 'agents are disabled on this server' : 'no agents'); this._list.append(this._empty); }
      this._list.style.height = '';
      return;
    }
    if (this._empty) { this._empty.remove(); this._empty = null; }
    this._list.style.height = L.height + 'px';
    this._list.style.minWidth = L.width > W ? L.width + 'px' : '';
    this._svg.setAttribute('width', overGrid(Math.max(W, L.width)));   // a root svg off the grid is resized to fit it, and all its lines with it
    this._svg.setAttribute('height', L.height);
    L.specs.forEach(spec => {
      let row = this._rows.get(spec.key);
      const fresh = !row;
      if (fresh) row = this._make(spec);
      row.spec = spec;
      this._update(row, spec, d);
      const at = `translate(${spec.x}px,${spec.y}px)`;
      if (fresh) {
        const from = spec.parent && !wasEmpty && this._rows.get(spec.parent.key);
        row.node.style.transform = from ? from.node.style.transform : at;
        if (!wasEmpty) row.node.classList.add('sw-enter');
        this._list.append(row.node);
        void row.node.offsetWidth;
        row.node.classList.remove('sw-enter');
      }
      if (row.at !== at) { row.at = at; row.node.style.transform = at; }
      row.node.style.width = spec.w + 'px';
      row.node.style.height = spec.h + 'px';
      next.set(spec.key, row);
    });
    this._rows.forEach((row, key) => { if (!next.has(key)) row.node.remove(); });
    this._rows = next;
    this._branches(L);
    this._quietPill(L);
  }

  /* One path per child along a shared spine, so work flowing to everyone runs down one trunk and leaves it at each child. The trunk is a
     tapered shape of its own, as thick as the work below it. Every path keeps the same commands so it can glide. */
  _branches(L) {
    const seen = new Set(), trunks = new Set(), now = this._d.now;
    if (!this._layers) {
      this._layers = ['quiet', 'busy', 'flow'].map(() => svgEl('g', {}));
      this._svg.append(...this._layers);
    }
    const [under, over, flows] = this._layers;
    const dpr = window.devicePixelRatio || 1;
    const spineOf = p => L.wide ? p.x + p.w + 22 : p.x + 8;
    L.specs.forEach(s => {
      if (!s.parent) return;
      const p = s.parent, key = s.key, n = s.n, work = (n.sub && n.sub.working) || 0;
      const kind = work ? 'busy' : (n.sub && n.sub.attention) ? (n.state === 'dead' ? 'dead' : 'look') : loud(n, now) ? 'wait' : 'quiet';
      const w = kind === 'busy' ? 1.7 + 0.7 * Math.sqrt(Math.min(work, 16)) : kind === 'quiet' ? 1.3 : 1.6;
      const W = Math.max(1, Math.round(w * dpr));   // whole device pixels wide, with both edges on the grid
      const sx = onLine(spineOf(p), W), y = onLine(s.y + s.h / 2, W);
      seen.add(key);
      let d;
      if (L.wide) {
        const py = onLine(p.y + p.h / 2, W), r = Math.min(9, Math.abs(y - py) / 2), sign = y < py ? -1 : 1;
        d = `M${p.x + p.w} ${py}H${sx}V${onGrid(y - sign * r)}Q${sx} ${y} ${onGrid(sx + r)} ${y}H${s.x}`;
      } else {
        const py = p.y + p.h, r = Math.min(6, Math.max(0, s.x - sx));
        d = `M${sx} ${py}V${onGrid(y - r)}Q${sx} ${y} ${onGrid(sx + r)} ${y}H${s.x}`;
      }
      let path = this._paths.get(key);
      if (!path) {
        path = {br: svgEl('path', {class: 'sw-br'}), flow: svgEl('path', {class: 'sw-flow'})};
        flows.append(path.flow);
        this._paths.set(key, path);
      }
      const layer = kind === 'quiet' || kind === 'wait' ? under : over;
      if (path.br.parentNode !== layer) layer.append(path.br);
      path.br.dataset.b = kind;
      path.br.dataset.key = key;
      path.flow.dataset.key = key;
      path.br.setAttribute('stroke-width', W / dpr);
      if (path.d !== d) {
        path.d = d;
        path.br.setAttribute('d', d); path.flow.setAttribute('d', d);
        path.br.style.d = path.flow.style.d = `path("${d}")`;
      }
      path.flow.style.display = work > 0 ? '' : 'none';
      path.flow.setAttribute('stroke-width', (W + 2 * Math.round(.75 * dpr)) / dpr);
    });
    L.specs.forEach(p => {
      const busy = p.kids.filter(k => k.n.sub && k.n.sub.working);
      const total = busy.reduce((a, k) => a + k.n.sub.working, 0);
      if (total < 2) return;
      trunks.add(p.key);
      const sx = onGrid(spineOf(p)), T = 2 * Math.round(Math.min(9, 2 + Math.sqrt(total)) * dpr / 2) / dpr, ys = busy.map(k => onGrid(k.y + k.h / 2));   // T is an even count of device pixels: its halves stay on the grid
      let d;
      if (L.wide) {
        const py = onGrid(p.y + p.h / 2), top = Math.min(py, ...ys), bot = Math.max(py, ...ys), e = onGrid(1);
        d = `M${p.x + p.w} ${py - T / 2}L${sx - T / 2} ${py - T / 2}L${sx - e} ${top}L${sx + e} ${top}L${sx + T / 2} ${py - T / 2}L${sx + T / 2} ${py + T / 2}L${sx + e} ${bot}L${sx - e} ${bot}L${sx - T / 2} ${py + T / 2}L${p.x + p.w} ${py + T / 2}Z`;
      } else {
        const py = p.y + p.h, bot = Math.max(py, ...ys);
        const e = onGrid(1);
        d = `M${sx - T / 2} ${py}L${sx - e} ${bot}L${sx + e} ${bot}L${sx + T / 2} ${py}Z`;
      }
      let tr = this._trunks.get(p.key);
      if (!tr) { tr = svgEl('path', {class: 'sw-trunk'}); over.prepend(tr); this._trunks.set(p.key, tr); }
      if (tr.dataset.d !== d) { tr.dataset.d = d; tr.setAttribute('d', d); tr.style.d = `path("${d}")`; }
    });
    this._paths.forEach((p, k) => { if (!seen.has(k)) { p.br.remove(); p.flow.remove(); this._paths.delete(k); } });
    this._trunks.forEach((p, k) => { if (!trunks.has(k)) { p.remove(); this._trunks.delete(k); } });
  }

  _quietPill(L) {
    if (!L.quiet) { if (this._qp) { this._qp.remove(); this._qp = null; } return; }
    if (!this._qp) {
      this._qp = this.WB.el('button', {class: 'sw-quiet', onclick: () => { this._quiet = !this._quiet; this._save('quiet', this._quiet); this._paint(); }});
      this._list.append(this._qp);
    }
    set(this._qp, `▸ ${L.quiet.count} quiet`);
    this._qp.style.transform = `translate(${L.quiet.x}px,${L.quiet.y}px)`;
  }

  _make(spec) {
    const el = this.WB.el, row = {type: 'node', pods: new Map()};
    row.mark = el('span', {class: 'sw-glyph'});
    row.name = el('span', {class: 'sw-name'});
    row.model = el('span', {class: 'sw-model'});
    row.time = el('span', {class: 'sw-time'});
    row.cost = el('span', {class: 'sw-cost'});
    row.word = el('span', {class: 'sw-word'});
    row.step = el('span', {class: 'sw-step'});
    row.age = el('span', {class: 'sw-age'});
    row.podbox = el('div', {class: 'sw-pods'});
    row.text = el('div', {class: 'sw-text'},
      el('div', {class: 'sw-line'}, row.name, row.model, row.time, row.cost),
      el('div', {class: 'sw-line sw-line2'}, row.word, row.step, row.age));
    row.knob = el('button', {class: 'sw-knob', 'aria-label': 'fold this branch', title: 'fold this branch',
      onclick: e => { e.stopPropagation(); this._shut(row.spec); }});
    row.node = el('div', {class: 'sw-node', onclick: e => this._click(row, e),
      onmouseenter: () => this._focus(row.spec, true), onmouseleave: () => this._focus(row.spec, false)}, row.mark, row.text, row.podbox, row.knob);
    return row;
  }

  /* The branch a card hangs on stands out while the pointer is on it: a path to follow among forty. */
  _focus(spec, on) {
    this._list.classList.toggle('sw-focus', on);
    if (!on) { this._list.querySelectorAll('.sw-chain').forEach(x => x.classList.remove('sw-chain')); return; }
    const mark = k => {
      const row = this._rows.get(k), p = this._paths.get(k);
      if (row) row.node.classList.add('sw-chain');
      if (p) { p.br.classList.add('sw-chain'); p.flow.classList.add('sw-chain'); }
    };
    for (let s = spec; s; s = s.parent) mark(s.key);
    const down = s => s.kids.forEach(k => { mark(k.key); down(k); });
    down(spec);
  }

  /* The knob shuts a whole branch. The pod opens it again, and shows or folds what has ended under it. */
  _shut(spec) {
    this._fold[spec.key] = true;
    delete this._open[spec.key];
    this._save('fold', this._fold); this._save('open', this._open);
    this._paint();
  }
  _toggle(spec) {
    const k = spec.key;
    if (this._fold[k]) delete this._fold[k];
    else if (this._open[k]) delete this._open[k];
    else this._open[k] = true;
    this._save('fold', this._fold); this._save('open', this._open);
    this._paint();
  }

  _update(row, spec, d) {
    const n = spec.n, now = d.now, st = n.state || 'idle', ds = row.node.dataset;
    if (ds.state !== st) ds.state = st;
    const off = String(!!n.off_ledger); if (ds.off !== off) ds.off = off;      // awaiting, but not on his ledger (put off, or taken up by him): plain ink, not amber
    const need = String(!!n.need); if (ds.need !== need) ds.need = need;
    ds.key = n.key; ds.kind = n.kind; ds.depth = spec.depth;
    row.node.classList.toggle('sw-clickable', AGENT.includes(n.kind));
    row.node.classList.toggle('sw-narrowcard', spec.w < 280);
    const gst = markOf(n, st);
    if (row.gst !== gst) { row.gst = gst; const g = glyph(gst); g.dataset.state = st; row.mark.replaceChildren(...g.childNodes); row.mark.className = g.className; }
    set(row.name, n.name || n.key || '');
    set(row.model, shortModel(n.model, n.effort));
    // the state in words, unless the mark and the step already say it
    const mob = phone();
    const word = st === 'working' || n.kind === 'group' || (mob && st === 'idle' && (n.sentence || n.step)) ? '' : (n.word || '');
    set(row.word, word);
    const busy = WORK.includes(st);
    const step = few(n.sentence || n.step);      // the agent's own words, or panes/swarm_sentence.py's; the tool call stays in the tooltip
    if (row.step.textContent !== step) {
      const moved = !!row.step.textContent;
      row.step.textContent = step;
      if (moved) { row.step.classList.remove('sw-fresh'); void row.step.offsetWidth; row.step.classList.add('sw-fresh'); }
    }
    row.step.classList.toggle('sw-machine', !mob && !n.sentence && MACHINE.test(n.step || ''));
    row.step.title = n.sentence ? n.step || '' : '';
    const calls = (n.ticks || []).filter(x => now - x < 300).length;
    const title = [n.name, n.word, n.brief, n.step, [n.model, n.effort].filter(Boolean).join(' '), calls ? `${calls} tool calls in the last 5 minutes` : '', AGENT.includes(n.kind) ? 'click opens its pane' : ''].filter(Boolean).join('\n');
    if (row.node.title !== title) row.node.title = title;
    const stale = n.step_at ? now - n.step_at : 0;
    const worked = n.worked_s != null ? n.worked_s : n.wall_s;
    if (mob) {
      set(row.age, '');
      set(row.time, busy ? (worked != null ? dur(worked) : '') : (stale ? dur(stale) + ' ago' : (worked != null ? dur(worked) : '')));
    } else {
      set(row.age, n.step && n.step_at && (!busy || stale > 120) ? dur(stale) + ' ago' : '');
      set(row.time, worked != null ? dur(worked) : '');
    }
    row.time.classList.toggle('sw-over', !!(n.estimate_p80 && worked > n.estimate_p80 && busy));
    row.time.title = n.worked_s != null ? `worked ${dur(n.worked_s)}, on the clock ${dur(n.wall_s)}` + (n.estimate ? `\nestimate ${dur(n.estimate)}, p80 ${dur(n.estimate_p80)}` : '') : '';
    const pw = Number(n.pct_week) || 0, dp = Number(n.dept_pct_week) || 0, kp = Number(n.kids_pct_week) || 0;
    const isDept = !n.parent && (dp > pw || (n.sub && n.sub.agents > 1));
    const wkTxt = isDept && dp >= 0.1 ? `dept ${dp.toFixed(1)}% wk` : (pw >= 0.1 ? `${pw.toFixed(1)}% wk` : '');
    const own = n.eur != null ? money(n.eur) : '';
    const all = n.sub && n.sub.agents > 1 && n.sub.eur ? 'Σ ' + money(n.sub.eur) : '';
    set(row.cost, wkTxt || all || own);
    row.cost.title = [wkTxt ? `This agent: ${pw.toFixed(1)}% wk` + (kp > 0 ? `\nWorkers under it: ${kp.toFixed(1)}% wk\nDept total: ${dp.toFixed(1)}% wk` : '') + '\nShare of active weekly meter' : '',
      own ? `Self ${own}` : '', all ? `Subtree ${money(n.sub.eur)}` : ''].filter(Boolean).join('\n');
    row.knob.hidden = !spec.kids.length;
    set(row.knob, '–');
    this._patchPods(row, spec, d);
  }

  _patchPods(row, spec, d) {
    const el = this.WB.el, box = row.podbox;
    box.className = 'sw-pods ' + (spec.podsAt === 'beside' ? 'sw-beside' : 'sw-inside') + (spec.tight ? ' sw-tight' : '');
    const parent = spec.podsAt === 'beside' ? row.node : row.text;
    if (box.parentNode !== parent) parent.append(box);
    let items = spec.pods;
    if (items.length > spec.podMax) {
      const over = items.length - Math.max(0, spec.podMax - 1);
      const name = x => x.more ? 'folded' : x.run ? (x.run.job ? 'job ' + x.run.job : x.run.name || x.run.run || '') : x.proc ? (x.proc.name || '') : `${x.count} ${x.sum}`;
      const kept = Math.max(0, spec.podMax - 1);
      items = items.slice(0, kept).concat({sum: 'more', count: over, label: '+' + over, names: items.slice(kept).map(name).join('\n')});
    }
    const next = new Map();
    items.forEach(it => {
      const key = it.more ? 'more' : it.run ? 'run:' + it.run.run : it.proc ? 'proc:' + it.proc.key : 'sum:' + it.sum;
      let pod = row.pods.get(key);
      if (!pod) { pod = this._makePod(it, el); box.append(pod.node); }
      pod.item = it;
      this._updatePod(pod, it, spec, d);
      next.set(key, pod);
    });
    row.pods.forEach((p, k) => { if (!next.has(k)) p.node.remove(); });
    row.pods = next;
  }

  _makePod(it, el) {
    const pod = {};
    if (it.more) {
      pod.node = el('span', {class: 'sw-pod sw-more', 'data-more': 'fold', role: 'button',
        onclick: e => { e.stopPropagation(); this._toggle(pod.spec); }});
      return pod;
    }
    if (it.sum) {
      pod.node = el('span', {class: 'sw-pod sw-podsum', 'data-kind': it.sum, title: 'open Runs', onclick: e => { e.stopPropagation(); this._openRuns(); }});
      return pod;
    }
    if (it.proc) {
      pod.name = el('span', {class: 'sw-podname'});
      pod.eta = el('span', {class: 'sw-podeta'});
      pod.node = el('span', {class: 'sw-pod sw-proc'}, pod.name, pod.eta);
      return pod;
    }
    pod.glyph = el('span', {class: 'sw-runglyph'});
    pod.name = el('span', {class: 'sw-podname'});
    pod.bar = el('span', {class: 'sw-podbar'});
    pod.eta = el('span', {class: 'sw-podeta'});
    pod.node = el('span', {class: 'sw-pod sw-run', onclick: e => { e.stopPropagation(); this._openRuns(pod.item.run.run); }}, pod.glyph, pod.name, pod.bar, pod.eta);
    return pod;
  }

  _updatePod(pod, it, spec, d) {
    pod.spec = spec;
    if (it.more) {
      const open = !it.hidden.length;
      const count = {a: 0, n: 0};
      const walk = k => { count.n++; if (k.state === 'awaiting' && !k.off_ledger) count.a++; (k.kids || []).filter(isAgent).forEach(walk); };
      it.hidden.forEach(walk);
      const rest = count.n - count.a;
      const parts = [rest ? `${rest} ${this._fold[spec.key] ? 'below' : 'ended'}` : '', count.a ? `<b>${count.a} awaiting</b>` : ''].filter(Boolean).join(' · ');
      const html = open ? '▾ fold' : '▸ ' + parts;
      if (pod.html !== html) { pod.html = html; pod.node.innerHTML = html; }
      pod.node.title = (open ? 'Fold what has ended' : 'Show what has ended under this agent') + (spec.n.earlier ? `\n${spec.n.earlier} more older than a day` : '');
      return;
    }
    if (it.sum) {
      set(pod.node, it.label || `${it.count} ${it.sum}`);
      pod.node.title = (it.names ? it.names + '\n' : '') + 'click opens Runs';
      return;
    }
    if (it.proc) {
      const p = it.proc, many = p.kind === 'family' && (p.kids || []).length > 1 ? ' ×' + p.kids.length : '';
      set(pod.name, (p.name || '') + many);
      set(pod.eta, p.stale ? 'stale' : '');
      pod.node.toggleAttribute('data-stale', !!p.stale);
      pod.node.title = [p.name, p.word, p.brief].filter(Boolean).join('\n');
      return;
    }
    const r = it.run, st = r.state === 'queued' ? 'queued' : 'running';
    pod.node.dataset.run = r.run;
    pod.node.dataset.state = st;
    pod.node.toggleAttribute('data-gpu', !!r.job);
    set(pod.glyph, r.job ? 'GPU' : 'run');
    set(pod.name, r.job ? String(r.job) : (r.name || r.run || ''));
    const pct = r.total > 1 ? Math.min(100, Math.round(100 * (r.done || 0) / r.total)) : null;
    if (pct == null) pod.bar.replaceChildren();
    else {
      if (!pod.bar.firstChild) pod.bar.append(document.createElement('i'));
      pod.bar.firstChild.style.width = pct + '%';
    }
    set(pod.eta, r.state === 'queued' ? 'queued' : r.eta_s != null ? dur(r.eta_s) : r.elapsed_s != null ? dur(r.elapsed_s) : '');
    pod.node.title = [r.title || r.name, r.detail, r.job ? 'Slurm job ' + r.job : '', r.total > 1 ? `${r.done || 0} of ${r.total}` : '', r.eta_s != null ? dur(r.eta_s) + ' left' : '', 'click opens Runs'].filter(Boolean).join('\n');
  }

  _openRuns(run) {
    if (run) try { localStorage.setItem('wb.runs.focus', JSON.stringify({run, at: Date.now()})); } catch (_) {}
    if (phone()) return this.WB.goTo('runs');
    return void (this.WB.showPane('runs') || this.WB.addCell('runs') || this.WB.goTo('runs'));
  }

  /* Opens whatever hides the next card in this state, and shows it. For the counts above the tree. */
  reveal(state) {
    const d = this._d, hits = [];
    const walk = (n, chain) => {
      if (!isAgent(n)) return;
      if (n.state === state && !(state === 'awaiting' && n.off_ledger)) hits.push({n, chain});
      (n.kids || []).forEach(k => walk(k, chain.concat(n.key)));
    };
    (d && d.roots || []).forEach(r => walk(r, []));
    if (!hits.length) return;
    this._at = ((this._at === undefined ? -1 : this._at) + 1) % hits.length;
    const hit = hits[this._at];
    if (!this._rows.has(hit.n.key)) {
      this._quiet = true; this._save('quiet', true);
      hit.chain.forEach(k => { delete this._fold[k]; this._open[k] = true; });
      this._save('fold', this._fold); this._save('open', this._open);
      this._paint();
    }
    const row = this._rows.get(hit.n.key);
    if (!row) return;
    row.node.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'smooth'});
    row.node.classList.remove('sw-flash'); void row.node.offsetWidth; row.node.classList.add('sw-flash');
  }

  _click(row, ev) {
    if (String(window.getSelection && getSelection()) !== '') return;     // a selection is not a click
    const n = row.spec.n;
    if (!AGENT.includes(n.kind)) return;
    this._openAgent(n.owner || n.key, n.project || this.WB.project, n.url, ev);
  }

  /* The pane beside this page: the same way an agent opens a chat in a new cell (agent/menus.js _openChat). */
  _openAgent(key, project, url, ev) {
    const WB = this.WB;
    if (ev && (ev.ctrlKey || ev.metaKey || ev.shiftKey) && url) return void window.open(url, '_blank', 'noopener');
    if (phone() && window.WBphone && WBphone.goTo && WBphone.goTo(key)) return;
    if (!phone() && WB.showAgent(key)) return;
    const adopt = {session: key, project, ...(WB.solo ? {} : {targetSlot: WB.windowSlot}), at: Date.now()};
    try { localStorage.setItem('wb-agent-adopt', JSON.stringify(adopt)); } catch (_) {}
    if (phone()) return WB.goTo('agent', project);
    if (!WB.addCell('agent', project)) {
      try { localStorage.removeItem('wb-agent-adopt'); } catch (_) {}
      if (url) window.open(url, '_blank', 'noopener');
    }
  }
}

/* How many agents worked at each moment, for the page's axis: the swarm's shape over the window. */
function laneOf(d, win, bins) {
  if (!d || !win || !bins) return [];
  const to = d.now, from = to - win, step = win / bins, n = new Array(bins).fill(0);
  const walk = x => {
    if (x.kind === 'worker' || x.kind === 'pane' || x.kind === 'subagent') (x.strip || []).forEach(([a, b, s]) => {
      if (s !== 'working' && s !== 'stalled' && s !== 'limit') return;
      for (let i = Math.max(0, Math.floor((a - from) / step)); i < Math.min(bins, Math.ceil((b - from) / step)); i++) n[i]++;
    });
    (x.kids || []).forEach(walk);
  };
  (d.roots || []).forEach(walk);
  return n;
}

window.WBswarm = {View, laneOf, svgEl, glyph, markOf, money, dur, loud, few, WORD, STATES};
})();
