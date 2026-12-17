"""Delegated worker lifecycle: needed reasons (`keep`, `continue`, `run`, `question`), idle CLI release, and cold hibernation.

`release_idle` returns idle worker CLIs after IDLE_RELEASE_S (DEMAND_GRACE_S under memory pressure) and marks them in
`released.json` so incoming wakes resume them; `sweep` also hibernates DONE idle workers once their cache TTL + GRACE_S expires.
"""
import json
import os
import threading
import time

import atomic

from .. import agent as A
from .. import precold_ledger as L
from .._live import keep

GRACE_S = 60               # a done worker is hibernated this long after its cache TTL ran out
IDLE_RELEASE_S = int(os.environ.get("WB_IDLE_RELEASE_S") or 180)   # "a few minutes" of idle, then the RAM goes back
DEMAND_GRACE_S = 30        # with memory wanted: still long enough for a send-back to the worker that just reported
RELEASED_KEEP_S = 7 * 86400
WARMUP_PREFIX = "Cache warm-up"                     # matches prelimit.WARMUP and precold.AGY_WARMUP
WARMUP = "Cache warm-up before the usage reset."    # prelimit.WARMUP starts with it; old turns too

_LOCK = keep(globals(), "_LOCK", threading.RLock)
NOTED_MAX = 4096           # remembered ledger tags; the oldest go first (an old cache_at never comes back)
_NOTED = keep(globals(), "_NOTED", dict)            # (key, cache_at, ev, how) already written, oldest first


def ledger():
    return L.path(A.STATE_DIR)


# ── the notion ──────────────────────────────────────────────────────────
def record(s):
    """The registry row of a live (not cancelled) delegated worker, else None."""
    from .. import delegation
    r = delegation.record_of(getattr(s, "key", None))
    return r if r and r.get("delegate") and not r.get("cancelled") else None


def _skipped(text):
    """A turn that is not the worker's own report: a cache warm-up, a compaction, the pre-limit continue."""
    t = str(text or "").lstrip()
    if t.startswith(WARMUP_PREFIX) or t.startswith("/compact"):
        return True
    try:
        from . import prelimit
        return t.startswith(prelimit.CONTINUE[:40])
    except Exception:
        return False


def last_report(s):
    """The worker's latest report: the last top-level assistant message of its newest turn that is its own."""
    try:
        lock = getattr(s, "lock", None)
        if lock is not None:
            with lock:
                events = list(s.events)
        else:
            events = list(s.events)
    except Exception:
        return ""
    turns = []                                      # [prompt, last message] in order
    for e in events:
        if not isinstance(e, dict):
            continue
        if e.get("kind") == "user":
            turns.append([e.get("text"), ""])
        elif turns and e.get("kind") == "text" and not e.get("parent") and (e.get("text") or "").strip():
            turns[-1][1] = str(e["text"])
    for prompt, text in reversed(turns):
        if not _skipped(prompt):
            return text
    return ""


def asked(s):
    """The worker's last report ends on a question."""
    from .. import delegation
    text = last_report(s).strip()
    if not text or delegation.QUIET.match(text):
        return False
    last = [x for x in text.splitlines() if x.strip()][-1]
    return last.rstrip(" \t*_`\"')>]").endswith("?")


def _running(s):
    from .. import completion_outbox
    return bool(completion_outbox.holds(s))


def _continue(s):
    return bool(A._resume_at.get(s.key))


def reason(s, safe=False):
    """Why delegated worker `s` is needed later ("keep", "continue", "run", "question"), None if it is done or not a
    worker. `safe`: a check that fails counts as "unknown" (needed) instead of done, for callers that end things."""
    r = record(s)
    if r is None:
        return None
    if r["delegate"].get("keep"):
        return "keep"
    failed = False
    for name, check in (("continue", _continue), ("run", _running), ("question", asked)):
        try:
            if check(s):
                return name
        except Exception:
            failed = True
    return "unknown" if failed and safe else None


def note(ev, s, now, **fields):
    """One ledger row per worker, cache and event."""
    tag = (s.key, s.cache_at, ev, fields.get("how"))
    with _LOCK:
        if tag in _NOTED:
            return False
        _NOTED[tag] = None
        while len(_NOTED) > NOTED_MAX:
            del _NOTED[next(iter(_NOTED))]
    from . import precold as P
    ttl = s.cache_ttl or 300
    L.append(ledger(), {"ev": ev, "key": s.key, "title": str(s.title or s.name or "")[:80], "model": P._model(s),
                        "ctx": int(s.ctx_used or 0), "ttl": ttl,
                        "left": round(s.cache_at + ttl - now) if s.cache_at else None, **fields})
    return True


# ── done workers ────────────────────────────────────────────────────────
def quiet_idle(s, now):
    """Seconds this delegated worker has sat idle with nothing in flight and nobody looking, else None."""
    from . import precold as P
    r = record(s)
    from .. import providers
    if r is None or r["status"] != "idle" or not providers.get_adapter(getattr(s, "provider", "")).caps.supports_prelimit:
        return None
    if s.retired or getattr(s, "hibernated", False) or not P._alive(s):
        return None
    if s.busy or s.in_flight or s.pending or s.perms or s.limit or getattr(s, "interrupting", False):
        return None
    if P._viewed(s, now):
        return None
    from ..delegate_eta import finish_at
    since = max(finish_at(r) or 0, s.cache_at or 0)
    return now - since if since else None


def _cold(s):
    from . import precold as P
    try:
        return round(L.cold_usd(P._model(s), int(s.ctx_used or 0), s.cache_ttl or 300), 4)
    except Exception:
        return 0.0


def sweep(now=None):
    """Hibernate every done idle worker whose cache is cold, then release the idle ones (`release_idle`); returns their keys."""
    now = now or time.time()
    out = release_idle(now)
    with A._SLOCK:
        sessions = list(A._SESSIONS.items())
    for k, s in sessions:
        try:
            idle = quiet_idle(s, now)
            if idle is None or idle <= (s.cache_ttl or 300) + GRACE_S or reason(s, safe=True) or not s.hibernate():
                continue
            note("hibernate", s, now, why="done", idle_s=round(idle), cold_usd=_cold(s))
            out.append(k)
        except Exception:
            pass                                    # a worker left running costs memory, no more
    return out


# ── idle release ────────────────────────────────────────────────────────
def _released_path():
    return A.STATE_DIR / "released.json"


def _released():
    try:
        d = json.loads(_released_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _mark(keys=(), drop=()):
    d = _released()
    now = time.time()
    for k in keys:
        d[k] = now
    for k in drop:
        d.pop(k, None)
    clean = {}
    for k, t in d.items():
        try:
            if now - float(t or 0) < RELEASED_KEEP_S:
                clean[k] = t
        except (TypeError, ValueError):
            pass
    try:
        _released_path().parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(_released_path(), json.dumps(clean))     # a tmp per writer
    except OSError:
        pass


def released(session):
    """The session's CLI was given back by `release_idle` or reaper hibernation while awaiting a completion
    (it may have been restored cold since): a wake that finds it gone resumes it (panes/completion_outbox.py wake)."""
    if getattr(session, "retired", False) or getattr(session, "stopped_by_user", False):
        return False
    if getattr(session, "_wake_hibernated", False):
        return True
    return str(getattr(session, "key", "")) in _released()


def _cli_holds(s):
    """A live job under the CLI (a background task, a counted shell job, a lease): closing the CLI ends it. Unknown counts as held.
    The CLI's own processes are read now too: the lease sweep writes a job down at most once a minute, and a release can come
    sooner (DEMAND_GRACE_S; 01-12, the suite watch: a worker idle 4 s gave back its CLI with a 25 s job under it, lease empty)."""
    try:
        from .. import agentchildren, leases, shellwake
        if bool(s.sid and (s.sid in agentchildren.RUNNING or s.sid in shellwake.LIVE)) or bool(leases.holds(s)):
            return True
        return bool(shellwake.left_jobs(s))
    except Exception:
        return True


def _wake_due(s, wakeable):
    from .. import completion_outbox as C
    try:
        return any(C.matches(r["event"], s) for r in wakeable)
    except Exception:
        return True


def demand():
    """Does memory want to be given back now: a start or a message waits for it, or no more worker fits above the owner's floor."""
    try:
        from .. import memgate, memqueue
        if memqueue.waiting():
            return True
        r = memgate.read()
        return r.get("slots") == 0
    except Exception:
        return False


def release_idle(now=None):
    """Give back the CLI of every worker idle past IDLE_RELEASE_S (DEMAND_GRACE_S while memory is wanted). Returns the keys."""
    now = now or time.time()
    out = []
    try:
        wakeable = None
        delay = None
        wanted = False
        with A._SLOCK:
            sessions = list(A._SESSIONS.items())
        for k, s in sessions:
            marked = False
            try:
                with A._SLOCK:
                    if A._SESSIONS.get(k) is not s:
                        continue
                idle = quiet_idle(s, now)
                if idle is None:
                    continue
                if delay is None:                       # one reading of memory per sweep, and only when someone is idle
                    wanted = demand()
                    delay = DEMAND_GRACE_S if wanted else IDLE_RELEASE_S
                if idle < delay:
                    continue
                need = reason(s, safe=True)
                if need in ("continue", "run", "unknown") or (need and not wanted) or _cli_holds(s):
                    continue                            # kept by its orchestrator or asking: only memory somebody waits for takes those
                if wakeable is None:
                    from .. import completion_outbox as C
                    wakeable = False                    # one read per sweep: when it fails, nobody is given back until the next
                    wakeable = C.Outbox().wakeable()
                if wakeable is False or _wake_due(s, wakeable):
                    continue
                _mark([k])                              # before the CLI goes: a mail arriving in between must find it marked, or it is silenced
                marked = True
                if not s.hibernate(idle_s=idle):
                    continue
                marked = False                          # given back: the mark stays
                out.append(k)
                note("hibernate", s, now, why="idle-release", idle_s=round(idle), cold_usd=_cold(s))
            except Exception:                           # one worker's error leaves the rest to release, as in sweep()
                import traceback; traceback.print_exc()
            finally:
                if marked:
                    _mark(drop=[k])
        with A._SLOCK:
            live_map = dict(A._SESSIONS)
        alive = []
        for k in _released():
            p = getattr(live_map.get(k), "proc", None)
            if p is not None and p.poll() is None:
                alive.append(k)
        if alive:
            _mark(drop=alive)                       # resumed: no longer given back
    except Exception:                               # a worker left running costs memory, no more; the next sweep tries again
        import traceback; traceback.print_exc()
    return out
