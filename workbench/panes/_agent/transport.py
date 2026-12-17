"""The held stream: server-sent events or a WebSocket, delta frames and stream eviction.

Why two. A browser keeps six HTTP/1.1 sockets per host, across all its tabs, and a held event stream sits on one for
its whole life: with six agent panes open every other request of that browser, a new pane's first among them, waited for
ever ("add a pane is taking 3 seconds too long"; test/probe_agent_add.py). A WebSocket does not count against
those six. The frames are the same, the page's stream code the same (static/panes/agent/transport.js), and a client or a
proxy that does not upgrade gets the event stream as before.
"""
import contextlib
import core
import json
import select
import socket
import time

from .. import agent as A
import guest_policy as GP
from .. import completion_outbox as completions
from .._ws import (WS_GUID as _WS_GUID, ws_is_upgrade as _ws_is_upgrade, ws_pong as _ws_pong, ws_read_frame as _ws_read,
                   ws_refused as _ws_refused, ws_text as _ws_text, ws_upgrade as _ws_upgrade)
from . import replyline


def _stream_keep(st):
    with A._STREAM_LOCK:
        A._STREAMS.append(st)
        while len(A._STREAMS) > A.SSE_MAX:
            A._STREAMS.pop(0).evict()


def _stream_drop(st):
    with A._STREAM_LOCK:
        try:
            A._STREAMS.remove(st)
        except ValueError:
            pass


def _loop_fp(key):
    try:
        from .. import agentloop
        return agentloop.fp(key)
    except Exception:
        return None


class _Stream:
    """One held SSE response. server.py's _dispatch calls `.sse(handler)`."""

    def __init__(self, key, s, since, viewer):
        self.key, self.s, self.since, self.viewer = key, s, since, viewer
        self.closed = False

    def evict(self):
        self.closed = True

    # ---- the append-only live-text diff --------------------------------
    @staticmethod
    def _delta(s, sent):
        """`sent` maps a live block id to how many characters this stream has
        already pushed. Live text is append-only per block (`_partial` only
        ever concatenates), so the suffix is the whole update; a block that
        SHRANK was restarted under the same key and is re-sent whole."""
        cur = {}
        for k, v in list(s.live.items()):
            v = replyline.shown(v) if not k else v   # still the suffix of what it was: `shown` only ever grows
            if v:
                cur["t:" + k] = v
        for k, v in list(s.live_think.items()):
            if v:
                cur["k:" + k] = v
        add, whole, drop = {}, {}, []
        for i, v in cur.items():
            n = sent.get(i)
            if n is None or len(v) < n:
                whole[i] = v
            elif len(v) > n:
                add[i] = v[n:]
            else:
                continue
            sent[i] = len(v)
        for i in list(sent):
            if i not in cur:
                drop.append(i)
                sent.pop(i, None)
        if not (add or whole or drop):
            return None
        out = {}
        if add:
            out["append"] = add
        if whole:
            out["set"] = whole
        if drop:
            out["drop"] = drop
        return out

    @staticmethod
    def _fp(s):
        """Everything in the snapshot that a person would notice moving. Cheap
        on purpose: it is read every tick, and the snapshot itself is not."""
        p = s.proc
        act = s.activity() if hasattr(s, "activity") else {}
        return (s.total, s.busy, s.starting, s.interrupting, len(s.pending),
                len(s.perms), s.turns, round(s.cost, 6), s.ctx_used, s.gen,
                s.retired, s.mode, s.model, s.live_model, s.title, s.name, s.artifacts,
                tuple(sorted(s.restart_why)), bool(p and p.poll() is None),
                s.ready.is_set(), sum(1 for t in list(s.viewers.values())
                                      if time.time() - t < 9),
                s.limit, A._resume_at.get(s.key), _loop_fp(s.key), s._missed_fp(),
                act.get("phase"), act.get("tool"))

    def sse(self, h):
        A._stream_keep(self)
        try:
            self._run(h)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError,
                OSError, ValueError):
            pass                     # the browser went away; that is normal
        finally:
            A._stream_drop(self)

    def _run(self, h):
        h.close_connection = True    # no keep-alive: the body ends at close
        ws = (h.headers.get("Upgrade") or "").lower() == "websocket" and h.headers.get("Sec-WebSocket-Key")
        if ws:
            why = _ws_refused(h)
            if why:
                return h._send(403, "application/json", core.dumps({"error": why}))
            _ws_upgrade(h, ws)
        else:
            h.send_response(200)
            h.send_header("Content-Type", "text/event-stream; charset=utf-8")
            h.send_header("Cache-Control", "no-store")
            h.send_header("Connection", "close")
            h.send_header("X-Accel-Buffering", "no")
            h.end_headers()
        if h.command == "HEAD":
            return
        w = h.wfile
        s = self.s

        def frame(name, obj, eid=None, retry=None):
            who_ = getattr(h, "_wb_who", None)
            if who_ is not None:
                import guest_policy as GP
                obj = GP.filter_stream_frame(who_, self.key, name, obj)
            if ws:                   # first line the event's name, the rest its JSON (transport.js _socket)
                return w.write(_ws_text(name + "\n" + json.dumps(core.clean(obj), default=str)))
            b = ""
            if retry is not None:
                b += "retry: %d\n" % retry
            b += "event: %s\n" % name
            if eid is not None:
                b += "id: %d\n" % eid
            b += "data: " + json.dumps(core.clean(obj), default=str) + "\n\n"
            w.write(b.encode("utf-8"))

        self.begin(frame)
        while not self.closed:
            with s.wake:
                s.wake.wait(A.SSE_TICK)
            if self.closed:
                break
            # The page never writes to this socket: anything it sends is its close frame, and a thread is worth freeing now.
            if ws and select.select([h.connection], [], [], 0)[0]:
                return
            if not GP.still_allowed(h):                   # a guest revoked or unshared since this stream opened
                return frame("bye", {"why": "guest access revoked"})
            if not self.step(frame):
                return

        frame("bye", {"why": "evicted", "hint":
                      f"more than {A.SSE_MAX} streams were open on this server"})

    def begin(self, frame):
        """This subscription's cursor and change marks, then `hello`."""
        s = self.s
        # A cursor past the end means the server restarted under a mounted
        # pane: the ring was rebuilt from the log and its indices start again.
        # Clamp rather than replay — the browser already holds those rows, and
        # this is exactly what /api/agent/poll does with the same `since`.
        self.since = max(0, min(self.since, s.total))
        from .. import human
        self.sent, self.fp, self.last_snap, self.last_tap, self.rev = {}, None, 0.0, None, human.rev()
        self.last_out = time.time()
        frame("hello", {"key": self.key, "since": self.since, "n": s.total,
                        "token": A.TOKEN}, retry=A.SSE_RETRY_MS)

    def step(self, frame):
        """Push what moved since the last step. False: the session under this key was replaced, and `bye` is sent."""
        s = self.s
        # /new, /resume and /close swap a whole new Session in under this
        # key. Holding the old object would watch a corpse, so hand the
        # browser back to its own reconnect path.
        cur = A._SESSIONS.get(self.key)
        if cur is not None and cur is not s:
            frame("bye", {"why": "session replaced"})
            return False
        from .. import human
        now = time.time()
        s.touched = now
        if self.viewer:
            s.viewers[self.viewer] = now
        wrote = False

        if human.rev() != self.rev:
            self.rev = human.rev()
            frame("ledger", {"rev": self.rev})
            wrote = True

        evs, n, base = s.tail(self.since)
        if evs:
            self.since = n
            frame("ev", {"events": evs, "n": n, "base": base, "gen": s.gen},
                  eid=n)
            wrote = True

        d = self._delta(s, self.sent)
        if d:
            # A ring event carries its own `t` from `_put`; a live delta
            # has none, and without one the delta→paint number cannot be
            # measured for the very text this transport exists to move.
            d["t"] = round(time.time(), 3)
            frame("d", d)
            wrote = True

        f = self._fp(s)
        # Whether a turn runs and how many subagents it has open decide
        # what one tap on Stop does. Behind the floor the page could hold
        # "0 subagents" for two seconds after a spawn, and one fast tap
        # ended them (fixups-1, 2026-10-05); a change to either goes now.
        act = s.activity() if hasattr(s, "activity") else {}
        tap_key = (s.busy, s._subagents() if hasattr(s, "_subagents") else 0,
                   act.get("phase"), act.get("tool"))
        if tap_key != self.last_tap or (now - self.last_snap >= A.SSE_SNAP and (f != self.fp or wrote or s.busy)):
            snap = s.snapshot()
            # The live maps are the delta stream's job; re-shipping the
            # 4KB tail here would put back the exact cost this replaces.
            snap.pop("live", None)
            snap.pop("live_think", None)
            snap["n"] = self.since   # what we have actually PUSHED
            snap["token"] = A.TOKEN
            frame("snap", snap)
            self.fp, self.last_snap, self.last_tap, wrote = f, now, tap_key, True

        if wrote:
            self.last_out = now
        elif now - self.last_out >= A.SSE_HB:
            frame("hb", {"t": round(now, 3)})
            self.last_out = now
        return True


def _taps(s):
    """The callbacks `s.wake.notify_all` also runs: one thread cannot wait on a hundred Conditions."""
    c = s.wake
    with A._STREAM_LOCK:
        if getattr(c, "taps", None) is None:
            c.taps, ring = set(), c.notify_all
            c.notify_all = lambda: (ring(), [f() for f in tuple(c.taps)])
    return c.taps


class _MuxStream:
    """GET /api/agent/ws: one WebSocket and one server thread for every agent pane of a browser tab.

    The page sends {"op":"sub","key","project","since","viewer"} / {"op":"unsub","key"}; frames come back as {"key","ev",
    "data"}, as on /api/agent/stream (each subscription is a `_Stream`). Guests are refused: their door checks the key in
    the address, and here keys arrive inside the socket."""

    GAP = 0.02                      # a burst of token deltas becomes one frame per pane per 20 ms

    closed = False

    def __init__(self):
        self.subs, self.dirty = {}, set()

    def evict(self): self.closed = True

    def sse(self, h):
        h.close_connection = True
        ws = _ws_is_upgrade(h) if h.command == "GET" else ""
        why = ("a WebSocket route" if not ws else "guests use one stream per pane"
               if getattr(h, "_wb_who", None) is not None else _ws_refused(h))
        if why:
            return h._send(403 if ws else 426, "application/json", core.dumps({"error": "agent: " + why}))
        _ws_upgrade(h, ws)
        self.wake_r, self.wake_w = socket.socketpair(); self.wake_w.setblocking(False)
        A._stream_keep(self)
        try:
            with contextlib.suppress(OSError, ValueError):      # the browser went away; that is normal
                self._run(h)
        finally:
            for key in list(self.subs):
                self._unsub(key)
            self.wake_r.close(), self.wake_w.close()
            A._stream_drop(self)

    def _poke(self, key):
        self.dirty.add(key)
        with contextlib.suppress(OSError):      # full: it is awake already
            self.wake_w.send(b".")

    def _run(self, h):
        conn, swept = h.connection, 0.0

        def send(key, name, obj):
            h.wfile.write(_ws_text(json.dumps({"key": key, "ev": name, "data": core.clean(obj)}, default=str)))

        while not self.closed:
            ready = select.select([conn, self.wake_r], [], [], A.SSE_TICK)[0]
            if self.wake_r in ready:
                time.sleep(self.GAP)
                self.wake_r.recv(65536)
            while conn in ready or getattr(conn, "pending", int)():     # pending: TLS bytes `select` cannot see
                got = _ws_read(conn)
                if got is None or got[0] == 8:
                    return
                if got[0] == 9:
                    h.wfile.write(_ws_pong(got[1]))
                elif got[0] == 1:
                    self._op(got[1], send)
                ready = select.select([conn], [], [], 0)[0]
            full = time.time() - swept >= A.SSE_TICK
            swept = time.time() if full else swept
            woke, self.dirty = self.dirty, set()
            for key, (st, frame, _) in list(self.subs.items()):
                if full or key in woke:
                    self._guarded(key, send, lambda: st.step(frame))

    def _guarded(self, key, send, step):
        """One pane's broken session ends its own subscription, never the other panes' socket."""
        try:
            if step() is False:
                self._unsub(key)
        except OSError:
            raise
        except Exception as e:      # noqa: BLE001
            from .routes import _BadKey
            if not isinstance(e, _BadKey):
                import errlog
                errlog.record("/api/agent/ws", e)
            self._unsub(key)
            send(key, "bye", {"why": f"{type(e).__name__}: {e}"[:200]})

    def _op(self, raw, send):
        try:
            m = json.loads(raw)
            op, key, since = m["op"], str(m["key"]), int(m.get("since") or 0)
        except (ValueError, KeyError, TypeError):
            return
        self._unsub(key)
        if op != "sub":
            return
        q = {"key": [key], "project": [str(m.get("project") or "workspace")], "viewer": [str(m.get("viewer") or "")[:48]]}

        def open_():
            s = A._get(A._pid(q), A._key(q))
            A._see(s, q)
            completions.expose_soon(s)
            st = _Stream(key, s, since, q["viewer"][0])

            frame, tap = (lambda name, obj, **_: send(key, name, obj)), (lambda: self._poke(key))
            _taps(s).add(tap)
            self.subs[key] = (st, frame, tap)
            st.begin(frame)
            self.dirty.add(key)
        self._guarded(key, send, open_)

    def _unsub(self, key):
        got = self.subs.pop(key, None)
        if got:
            _taps(got[0].s).discard(got[2])
