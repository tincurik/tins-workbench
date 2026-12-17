"""Agent hosts: CLIs that outlive the server (`panes/agenthost.py`). `WB_AGENT_KEEPER=0` disables and spawns directly."""
import json
import os
import time

from .. import agent as A
from .. import agenthost
from . import deaths


def _keeper_on():
    return os.environ.get("WB_AGENT_KEEPER", "1") != "0"


def _is_keeper(p):
    # `is True`: a test double answers any attribute with something truthy
    return getattr(p, "keeper", False) is True


def _keeper_launch(s, argv, env, console=None):
    extra = {"project": s.pid, **({"console": console} if console else {})}
    from panes import roles          # The owner's own panes (front, front-solo) run outside the workers' memory cap
    entry = agenthost.launch(s.key, argv, s.cwd, env, state=A.STATE_DIR, extra=extra,
                             front=roles.of_session(s) in ("front", "front-solo"))
    return agenthost.Proxy(s.key, entry)


def _keeper_spawn(s, argv, env=None, console=None):
    """A Proxy for `argv` running under a host for session `s`, or None, and
    the caller spawns it directly: the keeper is off, or the host failed to
    start (`s.keeper_error` says why, and the pane is told)."""
    s.keeper_error = None
    if not _keeper_on():
        return None
    try:
        return _keeper_launch(s, argv, env or {}, console)
    except Exception as e:
        s.keeper_error = f"{type(e).__name__}: {e}"[:300]
        s._put({"kind": "notice", "text":
                "the agent host did not start, so this session runs directly "
                f"and a server restart will end it ({s.keeper_error})"})
        return None


def _keeper_find(key):
    return agenthost.find(key, state=A.STATE_DIR)


def _keeper_attach(key, entry, since):
    return agenthost.Proxy(key, entry, since=since)


def _keeper_since(lines, hid):
    """The newest host frame of `hid` the log shows as applied (`hs` stamps,
    session._put); a reattach replays from after it."""
    tag = '"hid": "%s"' % hid
    for ln in reversed(lines):
        if tag in ln:
            try:
                o = json.loads(ln)
                hs = o.get("hs") if isinstance(o, dict) else 0
                return 0 if isinstance(hs, bool) else int(hs or 0)
            except (ValueError, TypeError, AttributeError):
                continue
    return 0


def _keeper_dangling(events):
    """The user row of a turn the ring shows as unfinished, else None."""
    for ev in reversed(events):
        if not isinstance(ev, dict):
            continue
        k = ev.get("kind")
        if k in ("result", "stopped") or (k == "error" and ev.get("unsent")):
            return None
        if k == "user":
            return ev
    return None


def _keeper_reconnect(s, p):
    """A new socket to the host `p` lost, for a session whose bridge client
    reads it (agenthost.follow), from the last frame read. None means give up:
    the client then treats the process as gone. Claude's own reader does the
    same in ClaudeProcess._reconnect."""
    now = time.time()
    with s.life:
        if (p is not s.proc or s.retired or s.stopping or s._stop_owns(p)
                or A._DETACHED_ALL[0] or not p.host_alive()):
            return None
        s._reconnects = [t for t in s._reconnects if now - t < 60]
        if len(s._reconnects) >= 3:
            s._put({"kind": "error", "text": "lost the connection to the agent "
                    "host three times in a minute; giving up on it"})
            return None
        s._reconnects.append(now)
        try:
            q = _keeper_attach(s.key, p.entry, p.seq)
        except Exception:
            return None
        s.procs = [x for x in s.procs if x is not p] + [q]
        deaths.err_tail(q).lines.extend(deaths.err_tail(p).lines)   # an exit record's tail
        s.proc = q
        A._register(q, s.key)
        detach = getattr(p, "detach", None)
        if callable(detach):
            try: detach()
            except Exception: pass
        return q


def reattach_hosts():
    """Rebuild every session whose CLI survived the previous server.

    Called once at server start. Only this checkout's hosts are listed, so a
    twin or scratch server under the same home never adopts another's agents.
    Sessions are rebuilt through `_get`, the path a pane's first poll takes,
    so a pane that asks before this loop reaches its key gets the same object.
    """
    done = []
    try:
        if not _keeper_on() or A.DISABLED:
            return []
        for key, m in sorted(agenthost.find_all(state=A.STATE_DIR).items()):
            try:
                if not isinstance(m, dict):
                    continue
                s = A._get(m.get("project") or "workspace", key, cwd=m.get("cwd") or None)
                if _is_keeper(s.proc):
                    done.append(key)
            except Exception as e:                  # one bad sidecar is not fatal
                print(f"[agent] could not reattach {key}: {type(e).__name__}: {e}", flush=True)
    finally:
        A._HOSTS_BACK.set()                         # the mail loop waits for this (completion_outbox.start)
    if done:
        print(f"[agent] reattached {len(done)} running session(s): {', '.join(done)}", flush=True)
    return done
