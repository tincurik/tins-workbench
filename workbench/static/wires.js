/* Clean, lightweight per-pane live workers panel (replaced the 664-line Butterfly SVG).
   Preserves the WBwires.Panel contract (`node, open, set, paint, setWhy, destroy, agents, busy, trouble, marks, d`). */
(function () {
  const OPEN_KEY = 'wb.agent.workersMenu';
  const WORKING_NOW = ['working', 'tool', 'stalled'], RUNNING = ['running', 'reporting'];
  const busyNow = n => n && n.kind !== 'process' && n.kind !== 'family' &&
    (WORKING_NOW.includes(n.state) || !!n.reviewing || (n.runs || []).some(r => RUNNING.includes(r.state)));
  const liveNow = n => busyNow(n) || ((n && n.kids) || []).some(liveNow);
  const dur = s => {
    const n = Math.max(0, Math.round(+s || 0));
    return n < 90 ? n + 's' : n < 5400 ? Math.round(n / 60) + 'm' : (n / 3600).toFixed(1) + 'h';
  };

  function model(tree) {
    const top = tree && tree.top, rows = [];
    if (!top) return {rows: [], list: [], shown: []};
    const walk = (n, tier) => {
      if (!liveNow(n)) return;
      rows.push({n, tier});
      (n.kids || []).forEach(k => walk(k, tier + 1));
    };
    (top.kids || []).forEach(k => walk(k, 0));
    return {rows, list: rows, shown: rows};
  }

  class Panel {
    constructor(WB, opts) {
      this.WB = WB;
      this.opts = opts || {};
      const el = WB.el;
      this.d = null; this.agents = 0; this.marks = []; this.busy = 0; this.trouble = 0;
      try { this.open = localStorage.getItem(OPEN_KEY) === '1'; } catch (_) { this.open = false; }
      this.why = el('div', {class: 'wx-why', hidden: true});
      this.stage = el('div', {class: 'ga-list'});
      this.sum = el('span', {class: 'wx-sum'});
      this.foot = el('div', {class: 'wx-foot'},
        this.sum, el('span', {class: 'grow'}),
        el('button', {class: 'wx-link', type: 'button', 'data-wx-runs': '', onclick: () => this.opts.onRuns && this.opts.onRuns()}, 'Run list'),
        el('button', {class: 'wx-link', type: 'button', 'data-sw-page': '', onclick: () => this._page()}, 'All agents ›'));
      this.body = el('div', {class: 'wx-body'}, this.stage);
      this.node = el('div', {class: 'wx-panel ga-panel', 'data-open': String(this.open)}, this.body, this.why, this.foot);
      this._shape();
    }
    _page() {
      const WB = this.WB, phone = matchMedia('(max-width:640px)').matches;
      if (phone) return WB.goTo('swarm');
      WB.showPane('swarm') || WB.addCell('swarm') || WB.goTo('swarm');
    }
    setWhy(lines) {
      const sig = (lines || []).join('\n');
      if (this.whySig === sig) return;
      this.whySig = sig;
      this.why.replaceChildren(...(lines || []).map(l => this.WB.el('div', {title: l}, l)));
      this.why.hidden = !(lines && lines.length);
    }
    set(on) {
      this.open = !!on;
      try { localStorage.setItem(OPEN_KEY, on ? '1' : '0'); } catch (_) {}
      this._shape();
      if (on) this._draw();
    }
    _shape() {
      this.node.dataset.open = String(this.open);
      this._listen(this.open);
      if (this.opts.onShape) this.opts.onShape(this.open);
    }
    destroy() {
      this._listen(false);
      if (this._ro) { this._ro.disconnect(); this._ro = null; }
    }
    _listen(on) {
      if (!on) { if (this._unlisten) { this._unlisten(); this._unlisten = null; } return; }
      if (this._unlisten) return;
      const down = e => {
        if (e.button === 3 || e.button === 4) return;
        if (!this.node.isConnected) return this._listen(false);
        const t = e.target;
        if (!this.node.contains(t) && !t?.closest?.('.agent-workersbtn,.agent-runsbtn')) this.set(false);
      };
      const key = e => {
        if (!this.node.isConnected) return this._listen(false);
        if (e.key === 'Escape' && this.node.getClientRects().length) this.set(false);
      };
      document.addEventListener('pointerdown', down, true);
      document.addEventListener('keydown', key);
      this._unlisten = () => {
        document.removeEventListener('pointerdown', down, true);
        document.removeEventListener('keydown', key);
      };
    }
    _fit() {
      const pane = this.node.closest('.agentpane');
      if (!pane) return;
      if (!this._ro && window.ResizeObserver) {
        this._ro = new ResizeObserver(() => {
          if (!this.node.isConnected) { this._ro.disconnect(); this._ro = null; return; }
          if (this.open) this._fit();
        });
        this._ro.observe(pane);
      }
      const comp = pane.querySelector('.agent-composer');
      const end = comp && comp.getClientRects().length ? comp.getBoundingClientRect().top : pane.getBoundingClientRect().bottom;
      const room = Math.max(180, Math.round(end - this.node.getBoundingClientRect().top - 14));
      if (room !== this._room) { this._room = room; this.node.style.maxHeight = room + 'px'; }
    }
    paint(d) {
      this.d = d;
      const top = d && d.top, SW = window.WBswarm;
      if (!top) return false;
      const c = {}, marks = []; let agents = 0;
      const walk = n => {
        if (!liveNow(n)) return;
        if (busyNow(n)) {
          agents++;
          const st = n.reviewing ? 'review' : n.state;
          c[st] = (c[st] || 0) + 1;
          if (SW && SW.markOf) marks.push(SW.markOf(n));
        }
        (n.kids || []).forEach(walk);
      };
      (top.kids || []).forEach(walk);
      this.agents = agents;
      this.marks = marks;
      this.busy = (c.working || 0) + (c.tool || 0);
      this.trouble = (c.stalled || 0) + (c.limit || 0) + (c.dead || 0);
      const own = (top.runs || []).some(r => RUNNING.includes(r.state));
      if (!agents && !own) return false;
      if (this.open) this._draw();
      return true;
    }
    _openRow(n) {
      const WB = this.WB;
      if (WB.openAgent) return WB.openAgent(n.key, n.project, n.url);
      if (n.url) { location.hash = n.url.replace(/^\/?#/, ''); return; }
      WB.goTo && WB.goTo('agent', n.project || WB.project);
    }
    _draw() {
      if (!this.open || !this.d || !this.d.top) return;
      this._fit();
      const el = this.WB.el, M = model(this.d);
      const rows = M.rows.map(({n, tier}) => {
        const st = n.reviewing ? 'review' : (n.state || 'idle');
        const badge = n.model ? el('span', {class: 'ga-badge'}, n.model) : null;
        const stopBtn = n.kind === 'worker' && this.opts.onStop
          ? el('button', {class: 'ga-stop', type: 'button', title: 'Stop worker', onclick: async e => {
              e.stopPropagation();
              stopBtn.disabled = true;
              try { await this.opts.onStop(n); } catch (_) { stopBtn.disabled = false; }
            }}, 'Stop') : null;
        return el('div', {class: 'ga-row' + (tier ? ' ga-sub' : ''), style: tier ? {'padding-left': (12 + Math.min(tier, 2) * 18) + 'px'} : {},
          onclick: () => this._openRow(n)},
          el('i', {class: 'ga-dot st-' + st, 'aria-hidden': 'true'}),
          el('div', {class: 'ga-main'},
            el('div', {class: 'ga-top'},
              el('span', {class: 'ga-name'}, n.name || n.key),
              badge,
              n.worked_s ? el('span', {class: 'ga-dur'}, dur(n.worked_s)) : null),
            n.step ? el('div', {class: 'ga-step'}, n.step) : null),
          stopBtn);
      });
      this.stage.replaceChildren(...(rows.length ? rows : [el('div', {class: 'hb-drop-empty'}, 'No active workers.')]));
      this.sum.textContent = this.agents ? `${this.agents} working` : 'Idle';
    }
  }

  window.WBwires = {Panel, model};
})();
