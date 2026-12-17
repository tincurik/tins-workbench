"""Unified lightweight revision pulse (GET /api/pulse + WS /api/pulse/ws) for Workbench v3."""
import json, os, select, sys, threading, time
import core
import guest_policy as GP
from panes._live import keep
from panes._ws import ws_close, ws_is_upgrade, ws_ping, ws_pong, ws_read_frame, ws_refused, ws_text, ws_upgrade

CHANNELS = ("questions", "grants", "agents", "runs", "tabs", "calls", "board", "todo", "apps", "chat")
WS_MAX, WS_WATCH_S, WS_PING_S, WS_POLL_S = 32, 2.0, 25.0, 1.0
_GEN = object()
_LOCK = keep(globals(), "_LOCK", threading.Lock)
_CV = keep(globals(), "_CV", lambda: threading.Condition(_LOCK))
_WS_LOCK = keep(globals(), "_WS_LOCK", threading.Lock)
_WS_STREAMS = keep(globals(), "_WS_STREAMS", list)
_WATCH = keep(globals(), "_WATCH", lambda: {"thread": None, "stop": threading.Event()})
_STATE = keep(globals(), "_STATE", lambda: {
    "rev": 1, "calls_state": "armed", "agents_count": 0, "workers_running": 0, "agents_queued": 0, "agents_cloud": 0,
    "agents_slowdown": 1.0, "runs_count": 0, "autoreload_rev": "", "sigs": {}, "runs_busy": False, "runs_at": 0.0, "_seq": 1, **{f"{c}_rev": 1 for c in CHANNELS}})
with _CV:
    for _c in CHANNELS: _STATE.setdefault(f"{_c}_rev", 1)
    for _k, _v in (("workers_running", 0), ("agents_queued", 0), ("agents_cloud", 0), ("agents_slowdown", 1.0), ("autoreload_rev", ""), ("_seq", 1)): _STATE.setdefault(_k, _v)
    _STATE["_gen"] = _GEN; _CV.notify_all()

def bump(channel, n=1):
    """Increment one channel's revision counter and wake all pulse WebSockets (O(1))."""
    key = f"{channel}_rev"
    with _CV:
        if key in _STATE: _STATE[key] = int(_STATE[key]) + n
        _STATE["rev"] = int(_STATE["rev"]) + n
        _STATE["_seq"] = int(_STATE.get("_seq", 0)) + 1
        _CV.notify_all()
        return _STATE["rev"]

def _stat_sig(path):
    try: st = os.stat(path); return (st.st_mtime_ns, st.st_size)
    except OSError: return None

def _sync_sig(channel, sig):
    prev = _STATE["sigs"].get(channel)
    if prev is None: _STATE["sigs"][channel] = sig; return False
    if sig != prev:
        _STATE["sigs"][channel] = sig; _STATE[f"{channel}_rev"] += 1; _STATE["rev"] += 1
        return True
    return False

_sync_stat = lambda ch, p: _sync_sig(ch, _stat_sig(p))

def _autoreload_rev():
    st = getattr(sys.modules.get("autoreload"), "STATE", None)
    rev, notice = (str(st.get("rev") or ""), st.get("notice")) if isinstance(st, dict) else ("", None)
    try: cue = (core.WS / "study" / ".rehearse_cue.json").stat().st_mtime_ns
    except OSError: cue = 0
    return f"{rev}:{1 if notice else 0}:{cue}" if (rev or notice or cue) else ""

def _agents_probe():
    mod = sys.modules.get("panes.agent")
    sessions = getattr(mod, "_SESSIONS", None)
    if not isinstance(sessions, dict): return 0, 0, 0, 0, ()
    slock = getattr(mod, "_SLOCK", None)
    if slock is not None:
        with slock: items = list(sessions.items())
    else:
        items = list(sessions.items())
    busy_keys, worker_keys, sig = set(), set(), []
    for k, s in items:
        if getattr(s, "retired", False) or getattr(s, "ghost", False): continue
        busy = bool(getattr(s, "busy", False) or getattr(s, "in_flight", False) or getattr(s, "starting", False))
        if busy: busy_keys.add(k)
        sig.append((k, busy, getattr(s, "name", "") or "", getattr(s, "title", "") or "", getattr(s, "queued_count", 0)))
    cloud_n = laptop_n = queued_n = 0
    try:
        mon = mod._children() if hasattr(mod, "_children") else None
        if mon is not None:
            with mon.lock:
                for ck, r in mon.records.items():
                    d = r.get("delegate")
                    if not d or r.get("cancelled") or d.get("dropped") or d.get("signoff"): continue
                    if r.get("status") in ("running", "stalled") or ck in busy_keys:
                        worker_keys.add(ck); busy_keys.add(ck)
                        sig.append((ck, True, d.get("name") or "", r.get("status") or "", 0))
            sw = sys.modules.get("panes.swarm")
            if sw is not None and hasattr(sw, "_read_external"):
                ext = sw._read_external()
                cloud_n, laptop_n, queued_n = len(ext.get("cloud") or ()), len(ext.get("laptop") or ()), len(ext.get("queued") or ())
                for r in (ext.get("cloud") or ()): sig.append(("cloud:" + str(r.get("run") or ""), True, r.get("name") or "", "cloud", 0))
                for r in (ext.get("laptop") or ()): sig.append(("laptop:" + str(r.get("run") or ""), True, r.get("name") or "", "laptop", 0))
                for it in (ext.get("queued") or ()): sig.append(("queued:" + str(it.get("id") or ""), False, it.get("name") or "", "queued", 1))
    except Exception: pass
    sig.sort()
    return len(busy_keys) + cloud_n + laptop_n, len(worker_keys) + cloud_n + laptop_n, queued_n, cloud_n, tuple(sig)

def _runs_refresh_bg(runs_mod):
    try: runs_mod.shared_state(time.time())
    except Exception: pass
    finally:
        with _CV:
            _STATE["runs_busy"] = False; _STATE["_seq"] = int(_STATE.get("_seq", 0)) + 1; _CV.notify_all()

def _runs_probe():
    mod = sys.modules.get("panes.runs")
    if mod is None: return 0, False
    sdir = getattr(mod, "STATUS_DIR", None)
    moved = _sync_stat("runs", sdir) if sdir else False
    shared = getattr(mod, "_SHARED", None)
    data = shared.get("data") if isinstance(shared, dict) else None
    count = int(((data or {}).get("counts") or {}).get("live") or 0)
    now = time.time()
    if (moved or data is None) and not _STATE["runs_busy"] and (now - _STATE["runs_at"] >= 2.0):
        _STATE["runs_busy"], _STATE["runs_at"] = True, now
        threading.Thread(target=_runs_refresh_bg, args=(mod,), daemon=True, name="pulse-runs").start()
    return count, moved

def _calls_probe():
    mod = sys.modules.get("panes.callrec")
    cr = getattr(mod, "CR", None) if mod is not None else None
    if cr is None: return _STATE["calls_state"], False
    ctl = _stat_sig(getattr(cr, "CONTROL", ""))
    fsig = (_stat_sig(getattr(cr, "STATUS", "")), ctl)
    if fsig != _STATE["sigs"].get("calls_files"):    # the recorder's heartbeat rewrites STATUS every few s: re-read it, but only a state change bumps calls_rev
        _STATE["sigs"]["calls_files"] = fsig
        try:
            ctrl = json.loads(cr.CONTROL.read_text(encoding="utf-8")) if cr.CONTROL.exists() else {}
            raw = json.loads(cr.STATUS.read_text(encoding="utf-8")) if cr.STATUS.exists() else {}
            _STATE["calls_read"] = (ctrl.get("enabled") is not False, bool(raw.get("recording")), float(raw.get("ts") or raw.get("t") or 0), bool(raw))
        except Exception: pass
    on, rec, t, have = _STATE.get("calls_read") or (True, False, 0.0, False)
    moved, sig = False, (ctl, on, rec)
    if sig != _STATE["sigs"].get("calls"):
        prev = _STATE["sigs"].get("calls"); _STATE["sigs"]["calls"] = sig
        if prev is not None: _STATE["calls_rev"] += 1; _STATE["rev"] += 1; moved = True
    st = "off" if not on else "down" if (not have or time.time() - t > getattr(mod, "FRESH_S", 15)) else ("rec" if rec else "armed")
    if st != _STATE["calls_state"]: _STATE["calls_state"], moved = st, True
    return _STATE["calls_state"], moved

def _sync_external():
    moved = False
    for mn, fn, ch in (("panes.question", "_path", "questions"), ("panes.letters", "_path", "grants"), ("panes.tabs", "path", "tabs")):
        m = sys.modules.get(mn)
        if m is not None and hasattr(m, fn): moved |= _sync_stat(ch, getattr(m, fn)())
    bm = sys.modules.get("panes.board")
    moved |= _sync_sig("board", (_stat_sig(getattr(bm, "STATE", core.WS / "study" / ".board.json")),
                                 _stat_sig(getattr(bm, "CHANNELS", core.WS / "study" / ".boards"))))
    moved |= _sync_stat("todo", core.WS / "registry" / "todo.jsonl")
    alist = getattr(sys.modules.get("panes.apps"), "_LIST", None)
    asig = tuple(sorted((k, (v[1] or {}).get("state"), (v[1] or {}).get("detail")) for k, v in list(alist.items()))) if isinstance(alist, dict) else ()
    moved |= _sync_sig("apps", (_stat_sig(core.WS / "registry" / "reports" / "reports.jsonl"), asig))
    cm = sys.modules.get("panes.chat")
    if cm is not None and hasattr(cm, "_dir"):
        cd = cm._dir(); moved |= _sync_sig("chat", (_stat_sig(cd / "messages.jsonl"), _stat_sig(cd / "read.json")))
    return moved

def snapshot():
    """Return the current O(1) pulse snapshot."""
    agents_count, workers_running, agents_queued, agents_cloud, agents_sig = _agents_probe()
    sw = sys.modules.get("panes.swarm")
    slow_x = float((sw._fleet_load() or {}).get("slowdown_x", 1.0)) if (sw is not None and hasattr(sw, "_fleet_load")) else 1.0
    ar_rev = _autoreload_rev()
    with _CV:
        moved = _sync_external() | _sync_sig("agents", agents_sig)
        if (agents_count != _STATE["agents_count"] or workers_running != _STATE.get("workers_running", 0)
                or agents_queued != _STATE.get("agents_queued", 0) or agents_cloud != _STATE.get("agents_cloud", 0)
                or slow_x != _STATE.get("agents_slowdown", 1.0)):
            moved = True
        _STATE["agents_count"], _STATE["workers_running"] = agents_count, workers_running
        _STATE["agents_queued"], _STATE["agents_cloud"], _STATE["agents_slowdown"] = agents_queued, agents_cloud, slow_x
        runs_count, runs_moved = _runs_probe(); moved |= runs_moved
        if runs_count != _STATE["runs_count"]: _STATE["runs_count"] = runs_count; _STATE["runs_rev"] += 1; _STATE["rev"] += 1; moved = True
        calls_state, calls_moved = _calls_probe(); moved |= calls_moved
        if ar_rev != _STATE.get("autoreload_rev", ""): _STATE["autoreload_rev"], moved = ar_rev, True
        if moved: _STATE["_seq"] = int(_STATE.get("_seq", 0)) + 1; _CV.notify_all()
        return {"rev": _STATE["rev"], "agents_count": _STATE["agents_count"], "workers_running": _STATE.get("workers_running", 0),
                "agents_queued": _STATE.get("agents_queued", 0), "agents_cloud": _STATE.get("agents_cloud", 0),
                "agents_slowdown": _STATE.get("agents_slowdown", 1.0), "runs_count": _STATE["runs_count"], "autoreload_rev": ar_rev, "calls_state": calls_state,
                **{f"{c}_rev": _STATE[f"{c}_rev"] for c in CHANNELS}}

_change_key = lambda s: (s.get("rev"), s.get("autoreload_rev"), s.get("agents_count"), s.get("workers_running"), s.get("agents_queued"), s.get("agents_cloud"), s.get("agents_slowdown"), s.get("runs_count"), s.get("calls_state"))

def _watcher_loop():
    try:
        while True:
            _WATCH["stop"].wait(WS_WATCH_S)
            with _WS_LOCK:
                if not _WS_STREAMS: _WATCH["thread"] = None; return
            try: snapshot()
            except Exception: pass
    finally:
        with _WS_LOCK:
            if _WATCH.get("thread") is threading.current_thread(): _WATCH["thread"] = None

def _ws_keep(st):
    evicted = []
    with _WS_LOCK:
        _WS_STREAMS.append(st)
        while len(_WS_STREAMS) > WS_MAX: evicted.append(_WS_STREAMS.pop(0))
        t = _WATCH.get("thread"); _WATCH["stop"].clear()    # always: a stop set by the last close left a live watcher spinning on wait()
        if t is None or not t.is_alive():
            t = threading.Thread(target=_watcher_loop, daemon=True, name="pulse-ws-watch")
            _WATCH["thread"] = t; t.start()
    for old in evicted: old.evict()

def _ws_drop(st):
    with _WS_LOCK:
        try: _WS_STREAMS.remove(st)
        except ValueError: pass
        if not _WS_STREAMS: _WATCH["stop"].set()

class _PulseStream:
    """Held WebSocket push stream for GET /api/pulse/ws (duck-typed .sse(handler))."""
    def __init__(self): self.closed, self.gen = False, _GEN
    def evict(self):
        self.closed = True
        with _CV: _CV.notify_all()
    def _sanitize(self, h, snap):
        who = getattr(h, "_wb_who", None)
        return GP.filter_response(who, "/api/pulse", {}, snap) if who is not None else snap
    def _drain_client(self, h, w):
        try: ready = select.select([h.connection], [], [], 0)[0]
        except (OSError, ValueError, TypeError): return True
        if not ready: return False
        frame = ws_read_frame(h.connection)
        if frame is None: return True
        op, payload = frame
        if op == 0x8:
            try: w.write(ws_close(1000)); w.flush()
            except OSError: pass
            return True
        if op == 0x9: w.write(ws_pong(payload)); w.flush()
        return False
    def sse(self, h):
        h.close_connection = True
        key = ws_is_upgrade(h)
        if not key: return h._send(426, "application/json", core.dumps({"error": "WebSocket upgrade required"}), {"Upgrade": "websocket"})
        why = ws_refused(h)
        if why: return h._send(403, "application/json", core.dumps({"error": why}))
        ws_upgrade(h, key)
        if h.command == "HEAD": return
        _ws_keep(self)
        try: self._run(h)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError, ValueError): pass
        finally: _ws_drop(self)
    def _run(self, h):
        w, snap = h.wfile, self._sanitize(h, snapshot())
        with _CV: seen_seq = int(_STATE.get("_seq", 0))
        w.write(ws_text(json.dumps(snap, separators=(",", ":")))); w.flush()
        last_key, last_out = _change_key(snap), time.monotonic()
        while not self.closed:
            if _STATE.get("_gen") is not self.gen: w.write(ws_close(1001, "reload")); w.flush(); return
            if self._drain_client(h, w) or not GP.still_allowed(h): return       # still_allowed: a guest revoked since this socket opened
            wait_s = min(WS_POLL_S, max(0.05, WS_PING_S - (time.monotonic() - last_out)))
            with _CV:
                if not self.closed and _STATE.get("_gen") is self.gen and int(_STATE.get("_seq", 0)) == seen_seq: _CV.wait(timeout=wait_s)
                cur_seq, reloaded = int(_STATE.get("_seq", 0)), _STATE.get("_gen") is not self.gen
            if self.closed or reloaded:
                w.write(ws_close(1001 if reloaded else 1000, "reload" if reloaded else "evicted")); w.flush(); return
            if self._drain_client(h, w) or not GP.still_allowed(h): return
            if cur_seq != seen_seq:
                snap = self._sanitize(h, snapshot())
                with _CV: seen_seq = int(_STATE.get("_seq", 0))
                ck = _change_key(snap)
                if ck != last_key:
                    w.write(ws_text(json.dumps(snap, separators=(",", ":")))); w.flush()
                    last_key, last_out = ck, time.monotonic()
            elif time.monotonic() - last_out >= WS_PING_S:
                w.write(ws_ping(b"hb")); w.flush(); last_out = time.monotonic()

ROUTES = {"/api/pulse": lambda q: snapshot(), "/api/pulse/ws": lambda q: _PulseStream()}
