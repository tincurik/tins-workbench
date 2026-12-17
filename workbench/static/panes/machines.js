/* Machines — Ops tab: one card per computer, live ("a realtime pc temperature power etc
   screen on phone workbench and on pc workbench ... where i see all of my computers"). Read-only; the data
   is panes/machines.py (GPU numbers are the watchdog's own readings). Polls every 3 s while the page is
   visible. Open/closed lists persist (localStorage wb.machines.open). A card has a
   [data-slot=kill] row on this machine's card: the GPU queue's pause, the night's clock and the GPU guard (static/gpuq.js),
   their one home on phone and desktop ("also gpu guard and the little clock thing dont belong in the header"). */
WB.registerPane('machines', {
  full: false,
  EVERY_MS: 3000,
  GB: 1073741824,
  async mount(root) {
    const el = WB.el, self = this, KEY = 'wb.machines.open';
    root.classList.add('mc');
    let open = {};
    try { open = JSON.parse(localStorage.getItem(KEY) || '{}'); } catch (_) {}
    const setOpen = (id, v) => { open[id] = v; try { localStorage.setItem(KEY, JSON.stringify(open)); } catch (_) {} };
    const list = el('div', {class: 'mc-list'});
    root.append(list);

    const gb = b => b == null || !isFinite(b) ? '–' : (b / self.GB).toFixed(b / self.GB >= 100 ? 0 : 1);
    const age = s => s == null || !isFinite(s) ? '–' : s < 90 ? `${Math.round(s)} s` : s < 5400 ? `${Math.round(s / 60)} min`
      : s < 172800 ? `${Math.round(s / 3600)} h` : `${Math.round(s / 86400)} d`;
    const up = s => s == null || !isFinite(s) ? '–' : s < 3600 ? `${Math.round(s / 60)} min` : s < 172800 ? `${(s / 3600).toFixed(1)} h` : `${Math.round(s / 86400)} d`;
    const dm = t => { if (!isFinite(t)) return '–'; const d = new Date(t * 1000), p = n => String(n).padStart(2, '0');
      return `${p(d.getDate())}-${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}`; };
    const num = (v, d = 0) => v == null || !isFinite(Number(v)) ? '–' : Number(v).toFixed(d);

    /* a sparkline over a fixed domain, so a flat low line looks flat; `hot` colours the last point */
    const spark = (vals, lo, hi, hotAt) => {
      const W = 96, H = 24, ns = 'http://www.w3.org/2000/svg';
      const svg = document.createElementNS(ns, 'svg');
      svg.setAttribute('viewBox', `0 0 ${W} ${H}`); svg.setAttribute('class', 'mc-spark');
      svg.setAttribute('preserveAspectRatio', 'none');
      const clean = Array.isArray(vals) ? vals.filter(Number.isFinite) : [];
      if (clean.length < 2) return svg;
      const span = (hi - lo) || 1;
      const y = v => H - 1.5 - (Math.max(lo, Math.min(hi, v)) - lo) / span * (H - 3);
      const pts = clean.map((v, i) => `${(i / (clean.length - 1) * W).toFixed(1)},${y(v).toFixed(1)}`);
      const line = document.createElementNS(ns, 'polyline');
      line.setAttribute('points', pts.join(' ')); line.setAttribute('fill', 'none');
      line.setAttribute('vector-effect', 'non-scaling-stroke');
      if (hotAt != null && clean[clean.length - 1] >= hotAt) line.setAttribute('class', 'mc-hot');
      svg.append(line);
      return svg;
    };
    const bar = (frac, tone) => el('span', {class: 'mc-bar'},
      el('i', {style: {width: Math.max(0, Math.min(1, frac || 0)) * 100 + '%'}, 'data-tone': tone || ''}));
    const stat = (label, value, unit, extra, hot) => el('div', {class: 'mc-stat'},
      el('span', {class: 'mc-lbl'}, label),
      el('b', {class: 'mc-val mono', ...(hot ? {'data-tone': 'bad'} : {})}, value, unit ? el('small', {}, unit) : null), extra);

    const gpu = g => {
      if (g.error) return el('div', {class: 'mc-gpu', 'data-bad': '1'}, el('b', {}, `GPU${g.i}`), ' ', g.error);
      const hot = g.temp >= 83, thr = (g.thr || []).filter(Boolean);
      const tone = hot || thr.length ? 'bad' : g.temp >= 75 ? 'warn' : '';
      const procs = (g.procs || []).filter(p => p.mib > 8);
      return el('div', {class: 'mc-gpu', 'data-i': g.i, 'data-tone': tone},
        el('div', {class: 'mc-gpu-h'}, el('b', {}, `GPU${g.i}`), el('span', {class: 'faint'}, g.slot || ''),
          thr.length ? el('span', {class: 'mc-chip', 'data-tone': 'bad'}, 'throttle: ' + thr.join(', ')) : null,
          el('span', {class: 'faint mc-link'}, g.gen ? `gen${g.gen} x${g.width}` : '')),
        el('div', {class: 'mc-row'},
          stat('temp', num(g.temp), '°C', el('span', {class: 'faint'},
            g.margin != null ? `${g.margin}° to slowdown` : ''), hot),
          spark(g.hist && g.hist.temp, 20, 90, 83)),
        el('div', {class: 'mc-row'},
          stat('power', num(g.power), ` / ${num(g.limit)} W`, null, g.limit && g.power > g.limit * 1.05),
          spark(g.hist && g.hist.power, 0, g.limit || 300)),
        el('div', {class: 'mc-meter'}, el('span', {class: 'mc-lbl'}, 'util'), bar(g.util / 100),
          el('span', {class: 'mono'}, `${num(g.util)} %`)),
        el('div', {class: 'mc-meter'}, el('span', {class: 'mc-lbl'}, 'vram'),
          bar(g.vram_total ? (g.vram || 0) / g.vram_total : 0),
          el('span', {class: 'mono'}, g.vram_total ? `${((g.vram || 0) / 1024).toFixed(1)} / ${(g.vram_total / 1024).toFixed(0)} GB`
            : `${((g.vram || 0) / 1024).toFixed(1)} GB`)),
        el('div', {class: 'mc-meter'}, el('span', {class: 'mc-lbl'}, 'fan'), bar((g.fan || 0) / 100),
          el('span', {class: 'mono'}, g.fan ? `${g.fan} %` : '0 % (idle)')),
        procs.length ? el('div', {class: 'mc-procs'}, ...procs.map(p =>
          el('span', {title: `pid ${p.pid}`}, el('b', {}, p.name), ' ', el('span', {class: 'faint mono'},
            p.mib >= 1024 ? `${(p.mib / 1024).toFixed(1)} GB` : `${p.mib} MB`)))) : null);
    };

    const wdLine = w => {
      if (!w) return null;
      const bad = !w.alive || (w.alerts || []).length;
      const la = w.last_alert;
      return el('div', {class: 'mc-wd', 'data-tone': bad ? 'bad' : 'ok'},
        el('i'), el('span', {}, !w.alive ? `GPU watchdog not running (last reading ${age(w.age)} ago)`
          : (w.alerts || []).length ? 'GPU watchdog: ' + w.alerts.map(a => a.text || a.key || a).join(' · ')
          : `GPU watchdog ok · ${age(w.age)} ago`),
        la ? el('span', {class: 'faint mc-last', title: la.text}, `last alert ${dm(la.t)}`) : null);
    };

    const jobs = (id, j) => {
      if (!j) return null;
      const run = j.running || [], pend = j.pending || [], rows = [...run, ...pend];
      const d = el('details', {class: 'mc-jobs', ...(open[id + ':jobs'] ? {open: ''} : {})},
        el('summary', {}, el('b', {}, 'Slurm'), ` ${run.length} running · ${pend.length} queued`),
        rows.length ? el('div', {class: 'mc-joblist'}, ...rows.map(r => el('div', {class: 'mc-job', title: r.why},
          el('span', {class: 'mono faint'}, '#' + r.id), el('b', {}, r.name),
          el('span', {class: 'faint'}, r.state === 'RUNNING' ? r.time : 'queued'),
          el('span', {class: 'faint'}, r.gres)))) : null);
      d.addEventListener('toggle', () => setOpen(id + ':jobs', d.open));
      return d;
    };

    const system = l => el('div', {class: 'mc-sys'},
      l.cpu ? el('div', {class: 'mc-row'}, stat('cpu', num(l.cpu.temp), '°C', el('span', {class: 'faint'},
          `load ${num(l.cpu.load)} %${l.cpu.cores ? ' · ' + l.cpu.cores + ' threads' : ''}${l.cpu.nvme_temp != null ? ' · nvme ' + num(l.cpu.nvme_temp) + '°' : ''}`)),
        spark(l.cpu.hist && l.cpu.hist.temp, 20, 95, 85)) : null,
      l.ram ? el('div', {class: 'mc-meter'}, el('span', {class: 'mc-lbl'}, 'ram'),
        bar(l.ram.used / l.ram.total, l.ram.used / l.ram.total > .9 ? 'bad' : ''),
        el('span', {class: 'mono'}, `${gb(l.ram.used)} / ${gb(l.ram.total)} GB`)) : null,
      l.disk ? el('div', {class: 'mc-meter'}, el('span', {class: 'mc-lbl'}, 'disk'),
        bar(l.disk.used / l.disk.total, l.disk.used / l.disk.total > .9 ? 'bad' : ''),
        el('span', {class: 'mono'}, `${gb(l.disk.used)} / ${gb(l.disk.total)} GB`)) : null);

    const work = (id, l) => {
      const chips = [];
      if (l.model && (l.model.up || l.model.loading || l.model.idle)) chips.push(el('span', {class: 'mc-chip', 'data-tone': l.model.up ? 'ok' : '',
        title: 'the local model server on :8080 (loads at the first chat request, unloads when idle)'},
        `local model ${l.model.up ? 'up' : l.model.loading ? 'loading' : 'not loaded'}`));
      if (l.workers != null) chips.push(el('span', {class: 'mc-chip', 'data-tone': l.workers ? 'busy' : ''},
        `${l.workers} worker${l.workers === 1 ? '' : 's'} running`));
      return [chips.length ? el('div', {class: 'mc-chips'}, ...chips) : null, jobs(id, l.jobs)];
    };

    /* how full the laptop is for agent work (laptoprun.room): the tightest of RAM above the Windows reserve, CPU against its stop and the
       worker guard; the laptop is filled before the server takes any (17-11 22:42). Drawn on the laptop's own card. */
    /* Cockpit (hackaTUM 27-11..29-11, workbench/laptoprun.py cockpit()): the owner works on the laptop, so the server sends it no background work. One click
       flips it; the server pins the state (laptoprun.py cockpit on|off|auto does the same). */
    const cockpitBtn = F => F.cockpit == null ? null : el('button', {class: 'mc-chip mc-cockpit', type: 'button', role: 'switch', 'aria-checked': String(!!F.cockpit),
        'data-tone': F.cockpit ? 'ok' : 'idle', title: F.cockpit ? 'Cockpit on: no background agents run on the laptop. Click to let agents fill it again.'
          : 'Agents may fill the laptop. Click to keep it free for you (cockpit).',
        onclick: async ev => {
          const btn = ev.currentTarget; btn.disabled = true;
          const r = await WB.post('/api/machines/cockpit', {mode: F.cockpit ? 'off' : 'on'}).catch(() => null);
          if (r && !r.error) { F.cockpit = r.cockpit; F.switch = r.switch; }
          try { const st = await WB.get('/api/machines/state'); if (!dead) draw(st); }
          catch (e) { console.error(e); }
          finally { if (btn.isConnected) btn.disabled = false; }
        }}, F.cockpit ? 'cockpit: yours' : 'cockpit off');
    const fillRow = F => {
      if (!F) return null;
      if (F.error || F.fill == null) return el('div', {class: 'faint mc-note', 'data-slot': 'fill'}, 'agent fill: ' + (F.error || F.why || 'no reading'), ' ', cockpitBtn(F));
      const full = F.fill >= 90;
      return el('div', {class: 'mc-fill', 'data-slot': 'fill', title: F.why || ''},
        el('span', {class: 'mc-lbl'}, 'agent fill'),
        bar(F.fill / 100, F.fill >= 98 ? 'ok' : ''),
        el('b', {class: 'mono'}, F.fill + ' %'),
        el('span', {class: 'faint mc-fillnote'}, `${F.workers} worker${F.workers === 1 ? '' : 's'} · ${F.slots} slot${F.slots === 1 ? '' : 's'} free`
          + ` · ${gb(F.free_mb * 1048576)} GB free · cpu ${F.cpu} %` + (F.inflight ? ` · ${F.inflight} starting` : '')),
        F.cockpit ? null : el('span', {class: 'mc-chip', 'data-tone': !F.switch ? 'bad' : full ? 'ok' : 'busy'},
          !F.switch ? 'routing off' : full ? 'full' : 'filling first'),
        cockpitBtn(F));
    };

    let gq = null;
    const card = h => {
      const l = h.live, live = h.state === 'live';
      const alertish = l && l.watchdog && (!l.watchdog.alive || (l.watchdog.alerts || []).length);
      const tone = alertish ? 'bad' : live ? 'ok' : h.state === 'up' ? 'idle' : 'off';
      const head = el('div', {class: 'mc-head'},
        el('i', {class: 'mc-dot', 'data-tone': tone}),
        el('b', {class: 'mc-name'}, h.label), el('span', {class: 'faint mc-os'}, h.os || ''),
        el('span', {class: 'faint mc-up'}, live && l && l.uptime != null ? 'up ' + up(l.uptime)
          : h.state === 'up' ? 'online · no readings'
          : h.seen ? `offline · last seen ${age(self.now - h.seen)} ago${self.now - h.seen > 86400 ? ' (' + dm(h.seen) + ')' : ''}`
          : 'offline'));
      const body = [];
      if (h.note) body.push(el('div', {class: 'faint mc-note'}, h.note));
      if (l) {
        if (!live) body.push(el('div', {class: 'faint mc-note'}, 'last heartbeat, not live'));
        if (l.gpus && l.gpus.length) body.push(el('div', {class: 'mc-gpus'}, ...l.gpus.map(gpu)));
        body.push(system(l));
        if (live && h.self) body.push(...work(h.name, l));
        if (l.watchdog) body.push(wdLine(l.watchdog));
      }
      if (self.fill && self.fill.host === h.name) body.push(fillRow(self.fill));
      if (h.self && window.WBgpuq) {
        gq = gq || WBgpuq.buttons('mc-killbtn', true);     // one group for the mount: the list repaints every beat
        body.push(el('div', {class: 'mc-kill', 'data-slot': 'kill'}, gq));
      }
      return el('section', {class: 'card mc-card', 'data-host': h.name, 'data-state': h.state}, head, ...body.filter(Boolean));
    };

    /* the compute pool (tools/pool/pool.py): the owner's and the guest's machines, who holds which slot, both people's fair-share use, and this
       person's own jobs (the other person's jobs are never sent here) */
    const poolCard = P => {
      const tone = m => !m.mine ? 'off' : !m.live ? 'idle' : m.live.down ? 'off' : (m.live.idle_ms >= 0 && m.live.idle_ms < 600000) ? 'idle' : 'ok';
      const rows = (P.machines || []).map(m => {
        const occ = m.occupancy || [], used = occ.length, tot = m.slots || 0;
        const who = {}; occ.forEach(o => { const p = o.split(':')[0]; who[p] = (who[p] || 0) + 1; });
        const L = m.live;
        const state = !m.mine ? 'no account for you' : m.status !== 'joined' ? m.status : !L ? '…' : L.down ? (String(L.down).startsWith('no reading here') ? 'no reading here (test copy)' : 'offline')
          : (L.idle_ms >= 0 && L.idle_ms < 600000) ? 'in use: ' + (m.active_slots || 1) + ' slot for jobs' : 'idle';
        return el('div', {class: 'mc-pool-row', 'data-machine': m.id},
          el('i', {class: 'mc-dot', 'data-tone': tone(m)}), el('b', {class: 'mc-pool-name'}, m.id),
          el('span', {class: 'mc-chip'}, 'owner ' + m.owner), el('span', {class: 'faint'}, m.os + (m.scheduler !== 'runner' ? ' · ' + m.scheduler : '')),
          el('span', {class: 'faint mc-pool-acc'}, Object.entries(m.users || {}).map(([p, a]) => `${p}=${a}`).join(' ')),
          tot ? el('span', {class: 'mc-pool-slots'}, bar(used / tot, used >= tot ? 'bad' : ''), el('small', {class: 'mono'},
            ` ${used}/${tot} ` + Object.entries(who).map(([p, n]) => `${p} ${n}`).join(' '))) : null,
          el('span', {class: 'faint'}, state + (L && !L.down ? ` · ${L.cpus} cpu · ${gb(L.free_mb * 1048576)} GB free` : '')));
      });
      const ppl = P.people || [], tot = Math.max(1, ...ppl.map(x => x.cpu_s || 0));
      const use = ppl.map(x => el('div', {class: 'mc-pool-use'}, el('span', {}, x.person), bar((x.cpu_s || 0) / tot, ''),
        el('small', {class: 'mono faint'}, ` ${Math.round((x.cpu_s || 0) / 60)} cpu-min (24 h, decayed) · ${x.jobs || 0} jobs`)));
      const myJobs = P.mine || [], mine = myJobs.length ? el('div', {class: 'mc-pool-mine'}, el('span', {class: 'mc-lbl'}, `${P.me}'s jobs`),
        ...myJobs.map(j => el('div', {class: 'mc-pool-job'}, el('span', {class: 'mc-chip', 'data-tone': j.state === 'running' ? 'busy' : j.state === 'done' ? 'ok' : j.state === 'failed' ? 'bad' : ''}, j.state),
          el('span', {}, j.title || j.id), el('span', {class: 'faint'}, j.machine ? ' on ' + j.machine : ' ' + (j.note || '')))))
        : el('div', {class: 'faint mc-note'}, `no pool jobs of ${P.me} yet`);
      return el('section', {class: 'card mc-card', 'data-host': 'pool'},
        el('div', {class: 'mc-head'}, el('b', {class: 'mc-name'}, 'Compute pool'),
          el('span', {class: 'faint mc-os'}, 'The owner and the guest share every machine; each runs as their own account, nothing readable across'),
          el('span', {class: 'mc-chip'}, 'claude workers: ' + P.claude)),
        ...rows, el('div', {class: 'mc-pool-uses'}, ...use), mine);
    };

    /* each operator's share of what they may use, against their cap (workbench/guestcap.py; security team 18-11). A guest sees only his own rows. */
    const quotaCard = Q => {
      let prev = null;
      const rows = Q.map(r => {
        const first = r.gid !== prev; prev = r.gid;
        const frac = r.cap ? (r.used || 0) / r.cap : 0;
        const tone = r.state === 'full' ? 'bad' : r.state === 'near' ? 'warn' : '';
        const text = r.used == null ? (r.note || 'not counted')
          : `${num(r.used, 1)}${r.cap != null ? ' / ' + num(r.cap, 0) : ''} ${r.unit}` + (r.state === 'off' ? ' · no cap' : '');
        return el('div', {class: 'mc-quota-row', 'data-kind': r.kind, 'data-who': r.gid, 'data-state': r.state},
          el('b', {class: 'mc-quota-who'}, first ? r.who : ''), el('span', {class: 'mc-lbl'}, r.label),
          r.used != null && r.cap != null ? bar(frac, tone) : null,
          el('span', {class: (r.used == null ? 'faint' : 'mono') + ' mc-quota-text', ...(tone ? {'data-tone': tone} : {})}, text),
          r.state === 'full' ? el('span', {class: 'mc-chip', 'data-tone': 'bad'}, 'used up') : null);
      });
      return el('section', {class: 'card mc-card', 'data-host': 'quotas'},
        el('div', {class: 'mc-head'}, el('b', {class: 'mc-name'}, 'Shares'),
          el('span', {class: 'faint mc-os'}, 'what each person may use of the shared subscription and machines')), ...rows);
    };

    let t = null, dead = false;
    const stopGq = () => { if (gq) WBgpuq.release(gq); gq = null; };
    const draw = d => {
      if (dead || !d || d.error || !Array.isArray(d.hosts) || WB.selecting(root)) return;        // a held text selection stays; the next beat paints (probe_user_journey.py, 25-10)
      self.now = d.now; self.fill = d.laptop_fill || null;
      WB.clear(list);
      if (d.quotas && d.quotas.length) list.append(quotaCard(d.quotas));
      d.hosts.forEach(h => list.append(card(h)));
      if (d.pool && !d.pool.error) list.append(poolCard(d.pool));
      else if (d.pool && d.pool.error) list.append(el('div', {class: 'faint mc-note'}, 'compute pool: ' + d.pool.error));
    };
    const tick = async () => {
      if (dead) return;
      if (!document.hidden) { try { const st = await WB.get('/api/machines/state'); if (!dead) draw(st); } catch (e) { console.error(e); } }
      if (!dead) t = setTimeout(tick, self.EVERY_MS);
    };
    tick();
    this._stop = () => { dead = true; clearTimeout(t); stopGq(); };
  },
  unmount() { if (this._stop) this._stop(); this._stop = null; },
});
