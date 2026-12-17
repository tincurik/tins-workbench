"""Continue a conversation when its usage limit resets.

An agent that hits the five-hour or weekly limit stops mid-task with "You've
hit your session limit · resets 1:10pm", and until now the only way on was to
come back after 1:10 and type "continue" by hand (user, 2026-09-11). The pane
now offers a button on that message: one click arms a wake-up, and just after
the reset this module sends "continue" to the same session.

The arming lives on disk, not on the Session object, because a limit wait is
hours long and neither the session nor the server is guaranteed to last that
long: an unwatched session is reaped after 45 minutes and the server restarts
for handovers. A ticker thread reads the file, so an armed continue survives
both, and rebuilds the session from its transcript if it has to.

The pane menu's toggle is sticky ("why does my continue at
usage reset button keep getting reset to off, when i turn it on it needs to
stay on"). An entry it arms carries `sticky`: after each fire, a turn that
settles it, a stop, a conversation swap or a missed fire, `release` puts it
back to watching for the next reset it has not fired for (`last`), and it
never lapses. Only the toggle turned off, the pane closed or its child
cancelled (`disarm`) removes it. The automatic continue of a limited delegated
worker stays one-shot.

Nothing here spawns a process. It hands a prompt to `Session.send`, exactly as
the composer would.
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import atomic
from panes._live import keep

try:
    from zoneinfo import ZoneInfo
except ImportError:                                   # pragma: no cover
    ZoneInfo = None

FILE = Path.home() / ".claude" / "workbench-agent" / "resume.json"
PROMPT = "continue"
BUFFER = 90          # seconds past the reset: the meter's clock and ours differ
RETRY = 15 * 60      # no reset time known, or it is already behind us
MAX_TRIES = 8        # a continue that hits the limit again re-arms, this often
TICK = 15
WATCH_S = 6 * 3600   # a watch with no known window reset lapses after this: the window it was armed in has reset
STICKY_TTL = 48 * 3600  # sticky auto-resume expires after 48h so forgotten panes cannot wake for weeks

# Anthropic: "You've hit your session limit", "You've hit your limit".
# Codex: "You've hit your usage limit ... try again at 3:05 PM".
# Antigravity (agy): "Individual quota reached. ... Resets in 4h4m51s.",
# "Third-party quota reached. ... Resets in ...", "Your AI credits balance is too low to continue.".
LIMIT_RE = re.compile(r"\bhit your (?:[\w-]+ )?limit\b|\busage limit (?:reached|exceeded|hit)\b"
                      r"|\byou've reached your (?:[\w-]+ )?limit\b"
                      r"|\bquota\b[^.\n]{0,40}\b(?:exceeded|exhausted|used up|reached|depleted)\b"
                      r"|\b(?:exceeded|exhausted|reached|used up|depleted)\b[^.\n]{0,40}\bquota\b"
                      r"|\bai credits? balance is too low\b", re.I)
# Not a usage limit: the CLI's synthetic stop when the API key a process runs on has no credit left ("Credit balance
# is too low"; 24-10, three workers on the owner's API credits, panes/apibilling.py). No reset follows it, so nothing here
# times a continue for it: apibilling.on_stop moves the session to the subscription and arms a worker's continue now.
CREDIT_RE = re.compile(r"\bcredit balance is too low\b|\binsufficient[_ ](?:credit|funds|balance)", re.I)
# Not a limit either: the API turned the turn away for a while. 25-10 07:21 UTC the reset continue of three panes drew the
# CLI's synthetic "Your organization has disabled Claude subscription access" (oauth_org_not_allowed) and an error
# result; it still refused at 08:38 and ran at 08:43, but the fired entries sat until the next window (5-11 h idle).
# 529 Overloaded and "Can't reach the API server" are the same kind. A continue that fires into one is sent again
# (`retry`), backing off SOON, 2xSOON, ... up to RETRY, at most MAX_TRIES times.
TRANSIENT_RE = re.compile(r"organization has disabled Claude subscription access|\boauth_org_not_allowed\b"
                          r"|\bAPI Error: (?:5\d\d\b|Can't reach the API server)", re.I)
SOON = 5 * 60
_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_AT_RE = re.compile(
    r"(?:resets|try again at|again at)\s+"
    r"(?:(?P<mon>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+(?:\d{4},?\s+)?(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap])\.?\s*m\b\.?"
    r"(?:\s*\((?P<tz>[A-Za-z_]+/[A-Za-z_+-]+)\))?", re.I)
_IN_RE = re.compile(
    r"(?:try again|resets?)\s+in\s+"
    r"(?:(?P<d>\d+)\s*d(?:ays?)?(?![a-z])\s*)?"
    r"(?:(?P<h>\d+)\s*h(?:ours?|rs?)?(?![a-z])\s*)?"
    r"(?:(?P<m>\d+)\s*m(?:in(?:ute)?s?)?(?![a-z])\s*)?"
    r"(?:(?P<s>\d+)\s*s(?:ec(?:ond)?s?)?(?![a-z]))?", re.I)


def is_limit(text):
    return bool(text) and bool(LIMIT_RE.search(str(text)))


def is_credit_stop(text):
    return bool(text) and bool(CREDIT_RE.search(str(text)))


def is_transient(text):
    return bool(text) and bool(TRANSIENT_RE.search(str(text)))


def parse_reset(text, now=None):
    """Epoch seconds of the reset the message names, or None.

    The CLI writes a wall-clock time in a named zone ("resets 1:10pm
    (Europe/the city)", sometimes with a date for the weekly limit); Codex writes
    "try again at 3:05 PM" or "try again in 2 hours 5 minutes". A time with no
    date that is already behind us means tomorrow."""
    now = time.time() if now is None else now
    text = str(text or "")
    m = _AT_RE.search(text)
    if m:
        tz = None
        if m.group("tz") and ZoneInfo:
            try:
                tz = ZoneInfo(m.group("tz"))
            except Exception:
                tz = None
        base = datetime.fromtimestamp(now, tz) if tz else datetime.fromtimestamp(now)
        h = int(m.group("h")) % 12 + (12 if m.group("ap").lower() == "p" else 0)
        mins = int(m.group("m") or 0)
        if h > 23 or mins > 59:
            return None
        mon = _MONTHS.get((m.group("mon") or "").lower()[:3])
        try:
            if mon and m.group("day"):
                when = base.replace(month=mon, day=int(m.group("day")), hour=h, minute=mins,
                                    second=0, microsecond=0)
                if when.timestamp() < now - 86400:
                    when = when.replace(year=when.year + 1)
            else:
                when = base.replace(hour=h, minute=mins, second=0, microsecond=0)
                if when.timestamp() < now - 60:
                    when += timedelta(days=1)
        except ValueError:
            return None
        return when.timestamp()
    m = _IN_RE.search(text)
    if m and any(m.group(g) for g in ("d", "h", "m", "s")):
        return (now + int(m.group("d") or 0) * 86400 + int(m.group("h") or 0) * 3600
                + int(m.group("m") or 0) * 60 + int(m.group("s") or 0))
    return None


def reset_of(text, rate_limit=None, now=None):
    """The best reset time we have for a limit message.

    The CLI's own rate-limit event is exact when it says `rejected`; the text is
    the fallback, and it is minute-precise."""
    now = time.time() if now is None else now
    rl = rate_limit or {}
    at = rl.get("resetsAt") or rl.get("resets_at")
    if isinstance(at, (int, float)) and str(rl.get("status")) in ("rejected", "rate_limited"):
        at = at / 1000 if at > 10 ** 12 else at
        if at > now - 60:
            return float(at)
    return parse_reset(text, now)


# ── the armed registry ──────────────────────────────────────────────────
_L = keep(globals(), "_L", threading.RLock)
_memo = {"sig": None, "d": {}}      # every poll's snapshot asks; read on change only


def _read():
    """The armed entries; no file is none. A file that cannot be read right now raises OSError: whoever adds an entry goes
    through here, so a write never replaces entries it has not seen."""
    try:
        st = FILE.stat()
    except FileNotFoundError:
        return {}
    sig = (str(FILE), st.st_mtime_ns, st.st_size)
    if _memo["sig"] != sig:
        try:
            d = json.loads(FILE.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}
        _memo["sig"], _memo["d"] = sig, d if isinstance(d, dict) else {}
    return json.loads(json.dumps(_memo["d"]))       # callers mutate; never the memo


def _load():
    """For who only looks at an entry or settles one that is there: unreadable is none, and then they write nothing."""
    try:
        return _read()
    except OSError:
        return {}


def _save(d):
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(FILE, json.dumps(d, indent=1))   # a tmp per writer: a handover's two servers shared one
    except OSError:
        pass


def get(key):
    with _L:
        return _load().get(key)


def _carry(old, entry, sticky, prompt):
    """A sticky toggle survives every re-arming of its key: whoever arms it next
    (a limit, a goal loop, a worker's auto-continue) keeps it on."""
    old = old if isinstance(old, dict) else {}
    if sticky or old.get("sticky"):
        entry["sticky"] = True
        entry["sticky_prompt"] = prompt if sticky else (old.get("sticky_prompt") or PROMPT)
        entry["sticky_since"] = entry["armed"] if (sticky and not old.get("sticky")) else (old.get("sticky_since") or old.get("armed") or entry["armed"])
        if old.get("last"):
            entry["last"] = old["last"]
    return entry


def arm(key, pid, cwd, reset_at, prompt=PROMPT, tries=0, now=None, sticky=False):
    """Send `prompt` to session `key` just after `reset_at` (epoch; None = retry soon,
    a reset already behind us = at the next tick). `sticky`: the toggle, on until
    turned off; an entry that already is sticky stays so."""
    now = time.time() if now is None else now
    if not reset_at:
        at = now + RETRY
    else:
        at = max(reset_at + BUFFER, now)
    entry = {"at": round(at, 1), "reset": reset_at, "prompt": prompt, "pid": pid,
             "cwd": str(cwd), "tries": tries, "fired": 0, "armed": round(now, 1)}
    with _L:
        d = _read()
        d[key] = _carry(d.get(key), entry, sticky, prompt)
        _save(d)
    return d[key]


def disarm(key):
    """Off: the toggle turned off, the pane closed or its child cancelled."""
    with _L:
        d = _load()
        had = d.pop(key, None)
        if had is not None:
            _save(d)
        return had


def watch(key, pid, cwd, prompt=PROMPT, provider=None, reset_at=None, now=None, sticky=False):
    """The toggle turned on before any limit: send `prompt` just after the reset
    of the usage window it was turned on in (`reset_at`, from the meter).

    The owner, 2026-10-11, toggle on at 14:36, window reset 16:30, the pane idle at 93%:
    "i turned on continue at usage reset and yet nothing". It used to wait for a
    limit in this pane only, and a window that ran out elsewhere, or not quite,
    sent nothing. A limit hit first re-times it to that limit's reset (outcome);
    a normal turn leaves it. No window known (a provider without a meter): it
    waits for the next actual limit, as before."""
    now = time.time() if now is None else now
    entry = {"at": round(reset_at + BUFFER, 1) if reset_at else None, "watching": True,
             "prompt": prompt, "pid": pid, "cwd": str(cwd), "tries": 0, "fired": 0,
             "armed": round(now, 1)}
    if reset_at:
        entry["reset"] = reset_at
    if provider:
        entry["provider"] = provider
    with _L:
        d = _read()
        d[key] = _carry(d.get(key), entry, sticky, prompt)
        _save(d)
    return d[key]


def release(key, now=None):
    """Settle an entry; sticky ones return to watching unless past STICKY_TTL."""
    now = time.time() if now is None else now
    with _L:
        d = _load()
        e = d.get(key)
        if not isinstance(e, dict) or not e.get("sticky"):
            return disarm(key) and None
        since = e.get("sticky_since") or e.get("armed") or now
        if now - since > STICKY_TTL:
            return disarm(key) and None
        # no provider: the session's own is read (a swap may have changed it)
        d[key] = {"at": None, "watching": True, "sticky": True, "sticky_since": since,
                  "sticky_prompt": e.get("sticky_prompt") or PROMPT,
                  "prompt": e.get("sticky_prompt") or PROMPT, "pid": e.get("pid"),
                  "cwd": e.get("cwd"), "tries": 0, "fired": 0, "armed": round(now, 1)}
        if e.get("last"):
            d[key]["last"] = e["last"]
        _save(d)
        return d[key]


def due(now=None):
    now = time.time() if now is None else now
    with _L:
        return {k: v for k, v in _load().items()
                if isinstance(v, dict) and not v.get("fired")
                and v.get("at") is not None and v["at"] <= now}


def mark_fired(key, now=None):
    """Fired: `last` is the reset it fired for, so a sticky entry never fires twice for one."""
    with _L:
        d = _load()
        e = d.get(key)
        if isinstance(e, dict):
            e["fired"] = round(time.time() if now is None else now, 1)
            e["last"] = e.get("reset") or e.get("at")
            _save(d)
            return e
        return None


def outcome(key, limited, reset_at=None, now=None):
    """A turn finished on an armed session: settle the entry.

    Hit the limit again after firing → re-arm for the new reset (the user's
    intent was "carry on once it resets", not "try once"). Any other finish
    after firing, or a finish that was not a limit while still waiting (the
    user carried on by hand), ends the wait; a sticky entry goes back to
    watching (`release`) instead."""
    with _L:
        e = _load().get(key)
        if not isinstance(e, dict):
            return None
        if e.get("watching") and not e.get("fired"):
            if limited:
                return arm(key, e.get("pid"), e.get("cwd"), reset_at, e.get("prompt") or PROMPT,
                           now=now)
            return e  # Normal turns must not cancel an advance opt-in.
        if limited and e.get("fired"):
            if e.get("tries", 0) + 1 >= MAX_TRIES:
                return release(key, now)
            return arm(key, e.get("pid"), e.get("cwd"), reset_at, e.get("prompt") or PROMPT,
                       e.get("tries", 0) + 1, now)
        if limited:
            return e                     # the same limit, reported again while waiting
        return release(key, now)


def retry(key, now=None):
    """A fired continue whose turn the API turned away (TRANSIENT_RE): send it again after a back-off, keeping the reset
    it fired for. Only a fired entry moves, so the synthetic text and the error result that follows it count once."""
    now = time.time() if now is None else now
    with _L:
        e = _load().get(key)
        if not isinstance(e, dict) or not e.get("fired"):
            return None
        tries = e.get("tries", 0) + 1
        if tries >= MAX_TRIES:
            return release(key, now)
        arm(key, e.get("pid"), e.get("cwd"), e.get("reset"), e.get("prompt") or PROMPT, tries, now)
        d = _load()
        if isinstance(d.get(key), dict):
            d[key]["at"] = round(now + min(SOON * 2 ** (tries - 1), RETRY), 1)
            _save(d)
            return d[key]
        return None


def stopped_by_limit(events):
    """Did the session's last turn stop on a usage limit (or on a credit stop), judged from its events?

    The message reader can miss a form (a limit inside /compact came as the
    CLI's synthetic text and then an empty, successful result; 2026-10-09).
    So besides limit text anywhere in the last turn, a last result that is an
    error, or that reached no model at all, counts. A turn still running, or
    one that ended in a model's reply, does not."""
    tail = []
    for ev in events or []:
        if not isinstance(ev, dict): continue
        if ev.get("kind") == "user": tail = []
        else: tail.append(ev)
    res = None
    for ev in tail:
        kind = ev.get("kind")
        if (kind in ("result", "error") or (kind == "text" and ev.get("model") == "<synthetic>")) \
                and (is_limit(ev.get("text")) or is_credit_stop(ev.get("text"))):
            return True
        if kind == "result":
            res = ev
    if res is None or res.get("interrupted"):
        return False
    return bool(res.get("is_error")) or (not res.get("api_ms") and not res.get("num_turns"))


def sweep(now=None, full_reset=None, stopped=None, window_reset=None):
    """Settle the entries no turn will settle. Called every few seconds.

    - an entry for a folder this host does not have (armed on another host,
      2026-10-09: two watches from the Windows laptop sat in the file for weeks)
      is dropped;
    - a watch older than WATCH_S that saw no limit is dropped, unless sticky;
    - a sticky watch with no time takes its window's reset (`window_reset(key,
      entry)`) once that is a reset it has not fired for;
    - a watch whose session sits stopped (`stopped(key, entry)`) while the meter
      shows a full window (`full_reset(key, entry)`: its reset, or None) is armed for
      that reset: the limit came in a form the message reader missed.
    Returns {"dropped": [...], "armed": [...]}."""
    now = time.time() if now is None else now
    with _L:
        d = _load()
    drop, found, timed = [], {}, {}
    for k, e in d.items():
        if not isinstance(e, dict):
            drop.append(k)
            continue
        if e.get("cwd") and not Path(e["cwd"]).is_dir():
            drop.append(k)
            continue
        if not e.get("watching"):
            continue
        if e.get("sticky") and now - (e.get("sticky_since") or e.get("armed") or 0) > STICKY_TTL:
            drop.append(k); continue
        if e.get("at") is None and e.get("sticky") and window_reset:
            try:
                at = window_reset(k, e)
                if at and at > now and at > (e.get("last") or 0) + 60:
                    timed[k] = at
            except Exception:
                pass
        elif e.get("at") is None and not e.get("sticky") and now - (e.get("armed") or 0) > WATCH_S:
            drop.append(k)
            continue
        if full_reset and stopped:
            try:
                at = full_reset(k, e)
                if at and at > now and stopped(k, e):
                    found[k] = at
            except Exception:
                pass
    armed = []
    with _L:
        cur = _load()
        drop = [k for k in drop if cur.get(k) == d.get(k)]     # re-armed while the callbacks ran: it stays
        for k in drop:
            disarm(k)
        for k, at in timed.items():
            d = _load()
            e = d.get(k)
            if isinstance(e, dict) and e.get("watching") and e.get("at") is None and not e.get("fired"):
                e["at"], e["reset"] = round(at + BUFFER, 1), at
                _save(d)
        for k, at in found.items():
            e = _load().get(k)
            if isinstance(e, dict) and e.get("watching"):
                arm(k, e.get("pid"), e.get("cwd"), at, e.get("prompt") or PROMPT, now=now)
                armed.append(k)
    return {"dropped": drop, "armed": armed}


# the loop and the file lock it holds belong to the process, not to one execution
_started = keep(globals(), "_started", bool)
_owner = keep(globals(), "_owner", lambda: None)


def _own():
    """Only one process may fire. A probe or a second server that imports the
    agent pane while the real one runs must never send a turn from its own,
    short-lived session table. The lock is held for the life of the process
    and retried every tick, so a server started during a handover takes over
    once the old one has gone."""
    global _owner
    with _L:
        if _owner is not None:
            return True
        f = None
        try:
            FILE.parent.mkdir(parents=True, exist_ok=True)
            f = open(FILE.with_suffix(".lock"), "a+b")
            try:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except ImportError:                       # pragma: no cover
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if f is not None: f.close()
            return False
        except BaseException:
            if f is not None: f.close()
            raise
        _owner = f
        return True


def step(fire, now=None):
    """One tick: fire what is due, drop fired entries that never reported back.
    Returns the keys fired."""
    now = time.time() if now is None else now
    fired = []
    for k, e in due(now).items():
        with _L:
            if _load().get(k) != e:                   # disarmed or re-armed while an earlier fire ran
                continue
            mark_fired(k, now)
        fired.append(k)
        try:
            fire(k, e)
        except Exception:
            release(k, now)
    # a fired continue whose turn never reported back (the process died, the
    # server went down mid-turn) must not show as "sending" for ever
    with _L:
        stale = [k for k, v in _load().items() if isinstance(v, dict)
                 and v.get("fired") and now - v["fired"] > 3 * 3600]
    for k in stale:
        release(k, now)
    return fired


def start(fire, tick=TICK):
    """Run `fire(key, entry)` for every entry that comes due. Once per process."""
    global _started
    with _L:
        if _started:
            return
        _started = True

    def loop():
        while True:
            if not _own():
                time.sleep(tick)
                continue
            try:
                step(fire)
            except Exception:
                pass
            time.sleep(tick)

    threading.Thread(target=loop, daemon=True, name="agent-resume").start()
