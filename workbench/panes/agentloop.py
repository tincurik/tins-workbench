"""Goal loop: keep an agent pane working toward a goal by waking it when it is idle.

"i want another slider in the settings that makes it so i can easily create a loop for an
agent ... a goal field where i write it out and force loop with wakes - make it unbreakable ... how often it
should do a wake check - if the agent is already working/thinking then no wake and if its idle then wake".

The `/` menu's Loop switch (per pane) carries a goal and a wake interval. Every interval the server looks at
the pane: a turn running, a queued message, a stop under way or a background job open means it is working and
nothing is sent; an idle pane gets one message with the goal.

"the wake check shouldnt happen if the agent was active at any time during the last x minutes
(dependant on wake window) ... if agent was active 7 min ago and wake check is every 30 it shouldnt fire bcs he
isnt idle". So idle means idle for the whole interval: a pane that did anything (a prompt from the owner or an automatic
one, the loop's own wake included, any output, a turn's end) within the last interval is not woken, and the next
check moves to that activity + the interval; every activity restarts the timer. The signal is `last_active`: the
newest turn event in the session's ring (a rebuilt session restores it with the transcript's own times; none
found means the plain schedule). Activity from before the loop was switched on, or resumed after LOOP DONE,
does not count: the switch is the owner saying start now. A dead CLI process or a hibernated pane is
restarted by that send (`Session.send` -> `ensure`, the same conversation).

Why this and not Claude Code's own `/loop`, a Stop hook or cron (comparison in LOOP.md): those live inside
one CLI process and one provider, die with the process, cannot see the pane's queue or limit and do not exist for
Codex, Gemini or the local Qwen panes. The Workbench already owns the pane, so the loop is a server-side
schedule on the 5 s child-monitor sweep that also runs `delegation.tick`, with the state in
`~/.claude/workbench-agent/loops.json`, never in the browser or the session object.

  * restart / reap / hibernation   the file is the truth; a tick rebuilds a reaped session from its transcript
                                   (`A._get`, as an armed continue does) and a late check is one wake, never a burst
  * usage limit                    the pane is not poked; a continue carrying the loop message is armed for the
                                   reset through panes/agentresume.py (reset + 90 s, re-armed on a second hit)
  * failures                       a send that raises, or a wake whose turn ends in an error, backs the next check
                                   off (doubling, at most 16 x the interval); never more than one wake per check
  * LOOP DONE                      the agent ends a reply with a line `LOOP DONE: <why>`: the loop stays on but
                                   pauses as `done`, a letter asks the owner keep going or stop (his menu buttons or his
                                   letter answer settle it); nothing is switched off silently
  * Stop                           ends the running turn only; the next check wakes the pane again. The switch is
                                   the way out. End session (the pane is gone) switches the loop off.
"""
import json
import re
import threading
import time
from pathlib import Path

import atomic

try:
    from ._live import keep
except ImportError:                                   # pragma: no cover
    from panes._live import keep

FILE = Path.home() / ".claude" / "workbench-agent" / "loops.json"
DEFAULT_MIN = 5
MIN_MIN, MAX_MIN = 1, 1440
GOAL_MAX = 4000
BACKOFF_MAX = 16
LOOP_MAX_AGE = 48 * 3600  # forgotten goal loops auto-expire after 48h
MARK = "LOOP DONE"
DONE_RE = re.compile(r"^[ \t>*_`#-]*LOOP DONE\b[:\-–— ]*([^\n]*)", re.M)
ANSWER_STOP = re.compile(r"\b(stop|off|end|no|enough|finished|done)\b", re.I)
ANSWER_KEEP = re.compile(r"\b(keep|continue|go on|going|yes|more|again|resume)\b", re.I)

STATES = ("off", "needs-goal", "waiting", "working", "limit", "done", "error")
_L = keep(globals(), "_L", threading.RLock)
_memo = {"sig": None, "d": {}}
_seen = keep(globals(), "_seen", dict)             # key -> events seen at the last done-scan (memory only)


# ── the store (the shape of agentresume.py's) ──────────────────────────────

def _raw():
    """The memoized file as it is (shared, never mutated by callers); re-read only when the file changed. No file is no
    loops; a file that cannot be read right now raises OSError, so a write never replaces loops it has not seen."""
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
    return _memo["d"]


def _load():
    return json.loads(json.dumps(_raw()))


def fp(key):
    """What the stream watches for this pane (panes/_agent/transport.py `_fp`): a loop change (a wake, LOOP DONE,
    a failure) has no chat event of its own, but an open menu shows it. Cheap: no copy."""
    with _L:
        try: e = _raw().get(key)
        except OSError: return None
        if not isinstance(e, dict): return None
        return (e.get("on"), e.get("state"), e.get("done"), e.get("min"), e.get("wakes"), e.get("next_at"), e.get("error"), e.get("goal"))


def _save(d):
    try:
        FILE.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(FILE, json.dumps(d, indent=1))   # a tmp per writer: a shared one lost saves
    except OSError:
        pass


def get(key):
    with _L:
        try: e = _load().get(key)
        except OSError: return None
        return e if isinstance(e, dict) else None


def _put(key, e):
    with _L:
        d = _load()
        d[key] = e
        _save(d)


def end(key):
    """The pane is gone (End session): its loop goes with it."""
    with _L:
        try:
            d = _load()
        except OSError:                                # ending the session must not fail on it
            return None
        had = d.pop(key, None)
        if had is not None:
            _save(d)
        _seen.pop(key, None)
        return had


def is_on(key):
    e = get(key)
    return bool(e and e.get("on"))


# ── settings (the `/` menu, routes._settings) ──────────────────────────────

def clamp_min(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError("loop minutes must be a whole number")
    if not MIN_MIN <= n <= MAX_MIN:
        raise ValueError(f"loop minutes must be {MIN_MIN} to {MAX_MIN}")
    return n


def apply(s, b, now=None):
    """Apply loop settings from a settings body to pane `s`: `loop` (on/off), `loop_goal`, `loop_min`,
    `loop_answer` ("keep" or "stop" once the agent said LOOP DONE). Raises ValueError on a bad value."""
    now = time.time() if now is None else now
    if getattr(s, "ghost", False):
        raise ValueError("Ghost chat: nothing is saved to resume, so a loop could not survive it")
    with _L:
        e = get(s.key) or {"on": False, "goal": "", "min": DEFAULT_MIN, "wakes": 0, "fails": 0}
        was_on = bool(e.get("on"))
        if "loop_goal" in b:
            goal = str(b["loop_goal"] or "").strip()
            if len(goal) > GOAL_MAX:
                raise ValueError(f"the goal is at most {GOAL_MAX} characters")
            if goal and not e.get("goal") and e.get("on"):
                e.update(next_at=now, state="waiting")      # it was waiting for a goal: the first check is the next sweep
            e["goal"] = goal
        if "loop_min" in b:
            e["min"] = clamp_min(b["loop_min"])
        if "loop" in b:
            e["on"] = bool(b["loop"])
        if b.get("loop_answer") in ("keep", "stop"):
            if b["loop_answer"] == "stop":
                e["on"] = False
            elif e.get("done"):
                e.update(done=False, done_text="", done_at=None, ignore_before=now, next_at=now + 10,
                         state="waiting", fails=0)
            _close_letter(e, b["loop_answer"])
        if e["on"] and not was_on:
            # a fresh start: the first check is the next sweep; what happened before it is not read as done
            e.update(on=True, next_at=now, since=now, ignore_before=now, done=False, done_text="", done_at=None,
                     fails=0, error="", wakes=e.get("wakes", 0))
        if not e["on"]:
            e.update(state="off", done=False, done_text="", done_at=None, error="")
            _seen.pop(s.key, None)
        e.update(pid=s.pid, cwd=str(s.cwd), provider=getattr(s, "provider", ""),
                 name=getattr(s, "name", "") or getattr(s, "title", "") or "")
        if e["on"] and "loop_min" in b and e.get("next_at", 0) > now + e["min"] * 60:
            e["next_at"] = now + e["min"] * 60            # a shorter interval applies from now, not after the old one
        e.setdefault("state", "waiting" if e["on"] else "off")
        _put(s.key, e)
        return e


def view(key, now=None):
    """What the menu shows for this pane (rides every snapshot): {on, goal, min, state, next_at, wakes, ...}."""
    e = get(key)
    if not e:
        return {"on": False, "goal": "", "min": DEFAULT_MIN, "state": "off", "wakes": 0}
    state = e.get("state") or ("waiting" if e.get("on") else "off")
    if e.get("on") and not e.get("goal") and not e.get("done"):
        state = "needs-goal"                         # the sweep has not met it yet, but nothing can be sent
    return {"on": bool(e.get("on")), "goal": e.get("goal", ""), "min": e.get("min") or DEFAULT_MIN,
            "state": state, "next_at": e.get("next_at"),
            "wakes": e.get("wakes", 0), "last_wake": e.get("last_wake"), "done": bool(e.get("done")),
            "done_text": e.get("done_text", ""), "error": e.get("error", ""), "reset": e.get("reset")}


# ── the wake ───────────────────────────────────────────────────────────────

def prompt_of(e, n=None):
    n = (e.get("wakes", 0) + 1) if n is None else n
    return (f"[Loop] Goal: {e.get('goal', '')}\n\n"
            f"(Loop wake {n}, every {e.get('min') or DEFAULT_MIN} min, sent because this pane was idle. Check what is already "
            "done, then continue working toward the goal. If it is fully done, end your reply with a line "
            f"\"{MARK}: <why>\" and nothing else makes you stop; otherwise never write that phrase.)")


def _is_busy(s):
    """Is the pane working? A running or queued turn, a start or stop under way, an open background job."""
    try:
        if getattr(s, "busy", False) or getattr(s, "interrupting", False) or getattr(s, "starting", False):
            return True
        if bool(getattr(s, "pending", None)):
            return True
        return bool(getattr(s, "_subagents", lambda: 0)())
    except Exception:
        return True                                     # when in doubt, do not poke it


# what a turn leaves in the ring: its prompt (The owner's or automatic), its output, its end. Not a process start, a
# restore or reattach notice, an error line: those come with server restarts and spawns, not with work.
ACTIVE_KINDS = frozenset(("user", "text", "thinking", "tool", "tool_result", "result", "stopped", "compact",
                          "compact_text", "plan", "permission", "permission_done"))


def last_active(s, now=None):
    """When pane `s` last did anything (epoch seconds), or None if its ring shows nothing. `Session.active` is not
    used: a spawn, a keeper reattach after every server self-restart and a fresh Session object all stamp it."""
    try:
        events = list(s.events)
    except Exception:
        return None
    for ev in reversed(events):
        if not isinstance(ev, dict) or ev.get("ephemeral") or ev.get("kind") not in ACTIVE_KINDS:
            continue
        t = ev.get("t")
        if isinstance(t, (int, float)) and (now is None or t <= now + 1):   # another clock's stamp is no signal
            return t
    return None


def _events(s, key):
    try:
        return list(s.events)[-200:]
    except Exception:
        return []


def _scan(e, events):
    """(done_text or None, errored or None): LOOP DONE in a reply since the loop was last (re)started, and whether
    the turn that answered the last wake ended in an error (None: no such turn yet)."""
    since = max(e.get("ignore_before") or 0, e.get("since") or 0)
    woke = e.get("last_wake") or 0
    done, errored = None, None
    for ev in events:
        if not isinstance(ev, dict): continue
        t = ev.get("t") if isinstance(ev.get("t"), (int, float)) else 0
        if t < since: continue
        kind = ev.get("kind")
        if kind == "text" and not ev.get("parent") and ev.get("model") != "<synthetic>":
            m = DONE_RE.search(str(ev.get("text") or ""))
            if m:
                done = (m.group(1).strip() or "no reason given")[:300]
        elif kind == "result" and not ev.get("ephemeral") and woke and t >= woke:
            errored = bool(ev.get("is_error")) and not ev.get("interrupted")
    return done, errored


def _ask_owner(key, e):
    try:
        from . import letters
        if not letters.ON:
            e["letter"] = ""                          # letters off (28-10): the pane's loop menu settles it
            return
        it = letters.post(
            f"Loop \"{letters.fit(str(e.get('name') or key), 30)}\" is done ({letters.fit(e.get('done_text', ''), 60).replace('?', '').rstrip('.')}): keep or stop?",
            sender=e.get("name") or key, default="paused, no more wakes until you answer",
            link="", project=e.get("pid") or "", key=key)
        e["letter"] = it.get("id", "")
    except Exception as ex:
        e["letter"] = ""
        print(f"[loop] letter not posted: {ex}")


def _close_letter(e, answer):
    lid = e.pop("letter", "")
    if not lid:
        return
    try:
        from . import letters
        it = letters.get(lid)
        if it and it.get("state") in letters.PENDING:
            letters.decide(lid, f"The owner chose '{answer}' in the pane's Loop menu")
    except Exception:
        pass


def _letter_answer(e):
    """The owner's letter answer, as keep / stop / None (ambiguous: the menu's buttons stay the way)."""
    lid = e.get("letter")
    if not lid:
        return None
    try:
        from . import letters
        it = letters.get(lid)
    except Exception:
        return None
    if not it or it.get("state") not in ("answered", "dismissed"):
        return None
    if it["state"] == "dismissed":
        return None
    text = str(it.get("answer") or "")
    stop, keep_ = bool(ANSWER_STOP.search(text)), bool(ANSWER_KEEP.search(text))
    return "stop" if stop and not keep_ else "keep" if keep_ and not stop else None


def _session(A, e, key):
    with A._SLOCK:
        s = A._SESSIONS.get(key)
    if s is not None:
        return s, True
    return A._get(e.get("pid") or "workspace", key, cwd=e.get("cwd")), False


def _arm_limit(A, s, e, now):
    """The pane sits at a usage limit: a continue carrying the loop message goes out after the reset (agentresume)."""
    lim = getattr(s, "limit", None) or {}
    cur = A._resume_at.get(s.key)
    if cur is None or cur.get("watching"):
        reset = lim.get("reset") or A._meter_reset(s)
        A._resume_at.arm(s.key, s.pid, s.cwd, reset, prompt_of(e), now=now)
        e["reset"] = reset
    elif cur.get("reset"):
        e["reset"] = cur["reset"]


def _judge(key, e, s, now):
    """The turn that followed a wake: did it say LOOP DONE (True: the loop pauses and asks), or fail?"""
    if _is_busy(s) or _seen.get(key) == s.total:
        return False
    _seen[key] = s.total
    done, errored = _scan(e, _events(s, key))
    if done is not None:
        e.update(done=True, done_text=done, done_at=now, state="done")
        _ask_owner(key, e)
        return True
    if errored is not None and e.get("scanned_wake") != e.get("last_wake"):
        e["scanned_wake"] = e.get("last_wake")          # one verdict per wake
        e["fails"] = min(e.get("fails", 0) + 1, 8) if errored else 0
    return False


def _step(A, key, e, now, send):
    """One entry's tick. Returns True when `e` changed."""
    before = json.dumps(e, sort_keys=True)
    if not e.get("on"):
        return False
    if not e.get("done") and e.get("since") and now - e["since"] > LOOP_MAX_AGE:
        e.update(on=False, state="off", error="auto-expired after 48h"); return True
    interval = (e.get("min") or DEFAULT_MIN) * 60
    with A._SLOCK:
        s = A._SESSIONS.get(key)
    live = s is not None
    # The owner answered the letter that asked about LOOP DONE
    if e.get("done"):
        ans = _letter_answer(e)
        if ans:
            apply(s or _Stub(key, e), {"loop_answer": ans}, now)    # saves itself
        return False
    if live and _judge(key, e, s, now):
        return True
    if now < e.get("next_at", 0):
        return json.dumps(e, sort_keys=True) != before
    # a check
    backoff = min(2 ** e.get("fails", 0), BACKOFF_MAX)
    e["next_at"] = now + interval * backoff
    e["checked"] = now
    if not e.get("goal"):
        e["state"] = "needs-goal"
    else:
        if s is None:
            s, live = _session(A, e, key)
            if _judge(key, e, s, now):                     # a reaped pane rebuilt from disk: its last reply may say LOOP DONE
                return True
        if getattr(s, "retired", False):
            e["state"] = "error"
            e["error"] = "this pane's session was ended"
        elif _is_busy(s):
            e["state"] = "working"
        elif getattr(s, "limit", None) or (A._resume_at.get(key) or {}).get("at"):
            try:
                _arm_limit(A, s, e, now)
            except Exception as ex:
                e["error"] = f"limit not armed: {ex}"
            e["state"] = "limit"
        else:
            last = last_active(s, now)
            if last is not None and last < max(e.get("ignore_before") or 0, e.get("since") or 0):
                last = None                                 # before the switch: it does not hold the first wake back
            if last is not None and now - last < interval * backoff:
                e["next_at"] = last + interval * backoff    # active within the interval: not idle, try once it is
                e["state"] = "waiting"
                return json.dumps(e, sort_keys=True) != before
            try:
                p = prompt_of(e)
                send(s, p)
                e.update(state="working", wakes=e.get("wakes", 0) + 1, last_wake=now, error="")
                _seen.pop(key, None)
            except Exception as ex:
                e["fails"] = min(e.get("fails", 0) + 1, 8)
                e["error"] = str(ex)[:200]
                e["state"] = "error"
                e["next_at"] = now + interval * min(2 ** e["fails"], BACKOFF_MAX)
    return json.dumps(e, sort_keys=True) != before


class _Stub:
    """apply() only needs key, pid, cwd and a few labels."""
    ghost = False

    def __init__(self, key, e):
        self.key, self.pid, self.cwd = key, e.get("pid") or "", e.get("cwd") or ""
        self.provider, self.name, self.title = e.get("provider", ""), e.get("name", ""), ""


def _send(s, text):
    """What a wake does: the composer's own send. The owner switched the loop on, so in his pane the turn is his update and rings
    like a reply (29-11: "dont be on silent, i wanna read updates"); any other pane's is a quiet automatic turn."""
    from . import agent as A
    from .completion_outbox import quiet_rule, role
    quiet = role(s) not in ("front", "front-solo")
    with A._SWAP:                                      # serialised with pane replacement, like an armed continue
        s.touched = time.time()
        rule = quiet_rule(s) if quiet else ""
        s._loop_prompt = text + ("\n\n" + rule if rule else "")
        s.quiet = quiet
        from . import prompt_from
        prompt_from.note(s, s._loop_prompt, "server")
        s.send(s._loop_prompt)


def tick(now=None, send=None):
    """The 5 s child-monitor sweep calls this. Returns the number of wakes sent. Only the server process that owns
    the resume lock sends turns (agentresume._own), so a probe or a second server never does."""
    from . import agent as A
    if A.DISABLED:
        return 0
    now = time.time() if now is None else now
    send = send or _send
    sent = 0
    with _L:
        try: entries = {k: v for k, v in _load().items() if isinstance(v, dict) and v.get("on")}
        except OSError: return 0
    for key, e in entries.items():
        wakes = e.get("wakes", 0)
        try:
            changed = _step(A, key, e, now, send)
        except Exception as ex:
            e["error"], e["state"] = f"loop tick: {ex}"[:200], "error"
            e["next_at"] = now + 60
            changed = True
        if changed:
            with _L:
                cur = get(key)
                if cur and cur.get("on"):                       # switched off while this tick ran: stays off
                    # settings the owner changed meanwhile win over the tick's copy
                    for k in ("goal", "min"):
                        e[k] = cur.get(k, e.get(k))
                    _put(key, e)
        sent += e.get("wakes", 0) - wakes
    return sent
