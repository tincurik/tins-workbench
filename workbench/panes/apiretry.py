"""Retry a turn the API turned away for a moment ("what was the api error 403 attention required if i was away
form pc now everything would be over").

13-11 09:50-09:53 UTC two panes drew the CLI's synthetic "Please run /login · API Error: 403 Attention Required! |
Cloudflare" (error code `authentication_failed`): Cloudflare's challenge page in front of the API, not a login problem.
Nothing sent the turn again, so it ended there; a wake or worker turn that hit it overnight would have died the same way.

`classify(text)` tells a transient refusal (Cloudflare 403 challenge, 429 that is not a usage limit, 5xx, overloaded, a
dropped connection) from a real auth failure (401, expired token, invalid key). A transient one is scheduled: the same
session is sent "continue" after 30 s, 1, 2, 5, 10 min, then every 10 min, until a turn ends well. An auth failure is
never retried: it alerts once. After `ALERT_S` (15 min) of failing the front panes get one notice and the owner's phone one push
when he is awake (tools/sleep.py).

Separate from agentresume.py, which times a continue for a usage-limit reset: a limit is not retried here (`classify`
returns None for it) and an armed, fired continue keeps its own back-off there (`panes/_agent/session.py _api_hiccup`).
State is on disk like the resume file, so a server restart does not lose a retry. Nothing here spawns a process; the
caller's `fire` sends the prompt exactly as the composer would.
"""
import json
import re
import threading
import time
from pathlib import Path

import atomic
from panes._live import keep, once

FILE = Path.home() / ".claude" / "workbench-agent" / "apiretry.json"
PROMPT = "continue"
BACKOFF = (30, 60, 120, 300, 600)     # seconds before retry 1, 2, ...; the last repeats
MAX_TRIES = 144                       # ~24 h at 10 min intervals: covers overnight outages, never loops for days
ALERT_S = 15 * 60                     # failing this long: front panes and (awake) the phone hear of it
STALE_S = 6 * 3600                    # an entry whose retries never reported back lapses
TICK = 5

# Cloudflare's challenge page is the API's front door answering for it: a 403 with this body is the edge, not our token.
_EDGE = r"Attention Required|Cloudflare|Just a moment|cf-ray|cf-chl|challenge-platform"
TRANSIENT_RE = re.compile(
    rf"API Error: 403\b[^\n]*(?:{_EDGE})|(?:{_EDGE})[^\n]*API Error: 403\b"
    r"|API Error: (?:408|425|429|5\d\d)\b|\boverloaded_error\b|\bOverloaded\b|\brate_limit_error\b"
    r"|API Error: (?:Can't reach the API server|Connection error|Request timed out|fetch failed|Unable to connect)"
    r"|\b(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|EPIPE)\b|socket hang up", re.I)
AUTH_RE = re.compile(
    r"API Error: 401\b|\bauthentication_error\b|\binvalid (?:x-api-key|api key|bearer token)\b"
    r"|OAuth token (?:has )?(?:expired|revoked)|\btoken has expired\b|Please run /login"
    r"|organization has disabled Claude subscription access|\boauth_org_not_allowed\b"
    r"|can't use your Claude subscription|payment is past due|claude\.ai/settings/billing|\bbilling_error\b", re.I)
LOGIN_RE = re.compile(r"Not logged in|Please run /login|tokenSource\W*none|API Error: 401\b", re.I)    # never signed in here
_CODES = {"authentication_failed", "api_error", "unknown", "rate_limit", "server_error"}

_L = keep(globals(), "_L", threading.RLock)
_started = keep(globals(), "_started", lambda: False)


def classify(text):
    """"transient" (retry it), "auth" (alert, never retry) or None (not an API refusal, or a usage limit: agentresume's)."""
    t = str(text or "").strip()
    if not t or t.lower() in _CODES:             # the result event of a headed turn carries only the error code
        return None
    from panes import agentresume
    if agentresume.is_limit(t) or agentresume.is_credit_stop(t):
        return None
    if TRANSIENT_RE.search(t):
        return "transient"      # before auth: the 403 challenge also says "Please run /login"
    if AUTH_RE.search(t):
        return "auth"
    return None


def delay(tries):
    """Seconds to wait before retry number `tries` (1-based)."""
    return BACKOFF[min(max(tries, 1), len(BACKOFF)) - 1]


def label(text):
    """A short name for what the API said, for the quiet line."""
    t = str(text or "")
    if re.search(_EDGE, t, re.I):
        return "Cloudflare 403"
    m = re.search(r"API Error: (\d{3})", t)
    if m:
        return f"API error {m.group(1)}"
    if re.search(r"overloaded", t, re.I):
        return "API overloaded"
    return "API unreachable"


def _load():
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(FILE, json.dumps(d))           # a tmp per writer, as agentresume


def get(key):
    with _L:
        return _load().get(key)


def hit(key, pid, cwd, text, now=None):
    """A turn of `key` ended on a transient refusal: schedule the retry. The CLI's synthetic text and the error result that
    follows it are one failure: while a retry is pending (not yet fired) a second hit changes nothing. A retry that fired and
    failed again moves on to the next back-off. Permanent auth/billing refusals and entries past MAX_TRIES clear any retry
    and return None."""
    now = time.time() if now is None else now
    if classify(text) == "auth":
        with _L:
            d = _load()
            if d.pop(key, None) is not None:
                _save(d)
        return None
    autostart()                                  # a server that loaded this module by reload has no ticker yet
    with _L:
        d = _load()
        e = d.get(key)
        if isinstance(e, dict) and not e.get("fired"):
            return e
        prev = e if isinstance(e, dict) else {}
        tries = _tries(prev) + 1
        if tries > MAX_TRIES:
            if d.pop(key, None) is not None:
                _save(d)
            return None
        e = {"pid": pid, "cwd": str(cwd), "first": prev.get("first") or round(now, 1), "tries": tries,
             "at": round(now + delay(tries), 1), "fired": 0, "what": label(text), "text": str(text)[:200],
             "alerted": prev.get("alerted", 0), "last": round(now, 1)}
        d[key] = e
        _save(d)
        return e


def ok(key):
    """A turn ended well: the API is back. Returns the entry that was waiting, or None."""
    with _L:
        d = _load()
        e = d.pop(key, None)
        gone = d.pop("auth:" + key, None)
        if e is not None or gone is not None:
            _save(d)
        return e


def drop(key):
    """The pane was closed, retired or taken over by the owner's own message: nothing to retry."""
    return ok(key)


def auth_once(key, now=None):
    """A real auth/billing failure on `key`: clears any armed retry, returns True the first time in STALE_S (the caller
    alerts), never a retry. Kept as a fired, alerted entry, so `due` and `overdue` skip it and `step` lapses it."""
    now = time.time() if now is None else now
    with _L:
        d = _load()
        had = d.pop(key, None)
        k = "auth:" + key
        if k in d:
            if had is not None:
                _save(d)
            return False
        d[k] = {"fired": round(now, 1), "alerted": 1, "first": round(now, 1)}
        _save(d)
        return True


def _tries(v):
    try: return int(v.get("tries") or 0)
    except (ValueError, TypeError): return 0


def due(now=None):
    now = time.time() if now is None else now
    with _L:
        return {k: v for k, v in _load().items() if isinstance(v, dict) and not v.get("fired")
                and isinstance(v.get("at", 0), (int, float)) and v.get("at", 0) <= now}


def mark_fired(key, now=None):
    now = time.time() if now is None else now
    with _L:
        d = _load()
        if isinstance(d.get(key), dict):
            d[key]["fired"] = round(now, 1)
            _save(d)
            return d[key]
    return None


def overdue(now=None):
    """Entries failing for ALERT_S and not yet alerted."""
    now = time.time() if now is None else now
    with _L:
        return {k: v for k, v in _load().items() if isinstance(v, dict) and not v.get("alerted")
                and isinstance(v.get("first", now), (int, float)) and now - v.get("first", now) >= ALERT_S}


def mark_alerted(key):
    with _L:
        d = _load()
        if isinstance(d.get(key), dict):
            d[key]["alerted"] = 1
            _save(d)


def step(fire, alert=None, now=None):
    """One tick: send what is due, alert what has failed for 15 min, drop entries whose retry never reported back
    (or whose stored error is permanent auth/billing or exceeded MAX_TRIES). Returns the keys fired."""
    now = time.time() if now is None else now
    fired = []
    for k, e in due(now).items():
        with _L:
            if _load().get(k) != e:                   # dropped or hit again while an earlier fire ran
                continue
            if classify(e.get("text")) == "auth" or _tries(e) > MAX_TRIES:
                drop(k)
                continue
            mark_fired(k, now)
        fired.append(k)
        try:
            fire(k, e)
        except Exception:
            drop(k)
    if alert is not None:
        for k, e in overdue(now).items():
            if classify(e.get("text")) == "auth" or _tries(e) > MAX_TRIES:
                drop(k)
                continue
            mark_alerted(k)
            try:
                alert(k, e)
            except Exception:
                pass
    with _L:
        stale = [k for k, v in _load().items() if isinstance(v, dict) and (
            (isinstance(v.get("fired"), (int, float)) and v["fired"] and now - v["fired"] > STALE_S)
            or (not k.startswith("auth:") and (classify(v.get("text")) == "auth" or _tries(v) > MAX_TRIES))
        )]
    for k in stale:
        drop(k)
    return fired


def start(fire, alert=None, tick=TICK, stop=None):
    """Run `fire(key, entry)` for every retry that comes due. Once per process, and only in the process that owns firing
    (agentresume's lock): a probe or second server must not send turns from its own session table."""
    global _started
    with _L:
        if _started:
            return
        _started = True
    from panes import agentresume

    def loop():
        while not (stop and stop.is_set()):
            if not agentresume._own():
                time.sleep(tick)
                continue
            try:
                step(fire, alert)
            except Exception:
                pass
            time.sleep(tick)

    threading.Thread(target=loop, daemon=True, name="agent-apiretry").start()


def _is_server():
    """Only the Workbench server sends turns (as agent.py `_server_loops`): a probe, a test or a tool that imports this
    module must not start a ticker."""
    import sys
    main = Path(getattr(sys.modules.get("__main__"), "__file__", "") or "")
    return main.name == "server.py" and main.resolve().parent == Path(__file__).resolve().parent.parent


def autostart():
    """Start the ticker in the server process, from here and not only from agent.py's boot code. 13-11 10:16 UTC a worker's
    Cloudflare 403 was scheduled and never sent: this module reached the running server by autoreload, which cannot run
    boot code, so no ticker existed until the next restart (a restart is the owner's call). Imported, or first hit, is enough."""
    if _started or not _is_server():
        return False
    from panes import agent as A
    start(lambda k, e: A._fire_apiretry(k, e), lambda k, e: A._api_alert(A._SESSIONS.get(k) or k, e))
    return True


once(globals(), "_AUTOSTARTED", lambda: autostart())
