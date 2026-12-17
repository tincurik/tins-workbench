"""A change that autoreload cannot put live must surface within minutes (20-10-2026).

On 20-10 a commit changed seven files, the restart check failed on a circular import, and the server ran the old code
from 15:40 to 21:41: `/api/autoreload` showed a notice and waiting files the whole time, `server.log` said "NOT applied",
and nobody looked (workers and seats ran without their role files). The owner: "make sure that doesnt happen again - that
stands for all bugs in the future". The notice exists for a human; this module is the part that does not need one.

completion_outbox.tick (every 2 s) calls tick(), which reads autoreload.STATE and times how long each file has waited:

  - NOTIFY_S (3 min): the live agent sessions that edited or committed a waiting file in the last EDITED_S get one wake
    (outbox mail, source "autoreload:", so it is a normal completion turn). Nobody attributable: the record below is
    written at once instead.
  - FIXER_S (10 min): one errors.jsonl record, kind "autoreload stuck: <check|reload|restart|held|watcher>", which the
    fixer (panes/_fixwatch.py) takes like any server error. A hold for busy sessions is by design and waits HELD_S.
  - every REMIND_S after that while it lasts: the same two, again.

Why these numbers: the logs kept from 20-10 hold 30 "NOT applied" lines in 12 episodes; every one that was an editor
mid-edit was fixed by its next save within 3 minutes, and the one that sat was the 6-hour incident.

Also a dead watcher thread (autoreload on, no thread named "autoreload"): then no notice would ever be written.
`summary()` is the same state as one line for a worker's stop report (panes/delegation.py) and for the post-commit
hook (tools/githooks/autoreload_check.py reads /api/autoreload and uses the same words).
"""
import hashlib
import json
import os
import threading
import time

from ._live import keep

NOTIFY_S = 180
FIXER_S = 600
HELD_S = 1800
REMIND_S = 1800
EDITED_S = 2 * 3600           # a session that touched the file this long ago still counts as its author
MAX_WAKES = 3                 # sessions woken for one episode
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
SCAN_EVENTS = 600             # newest events looked at per session

_since = keep(globals(), "_since", dict)       # waiting file -> when this module first saw it wait
_sent = keep(globals(), "_sent", dict)         # (kind, "note"|"record") -> when it last went out
_last = keep(globals(), "_last", lambda: [0.0])
_LOCK = keep(globals(), "_LOCK", threading.Lock)


class AutoreloadStuck(RuntimeError):
    """What errlog records: the message says which files, since when, and why."""


def enabled():
    flag = os.environ.get("WB_RELOADWATCH")
    if flag in ("0", "1"):
        return flag == "1"
    return True


def _state():
    import autoreload
    return autoreload.STATE


def _watcher_alive():
    return any(t.name == "autoreload" and t.is_alive() for t in threading.enumerate())


def stuck(state, now=None, alive=True):
    """Episodes that have outlived autoreload's own timing, from its STATE dict. -> [{kind, files, since, file, line,
    error, why}] for every stuck thing, oldest first; empty when all is well. Updates the per-file clock."""
    now = time.time() if now is None else now
    out = []
    notice = state.get("notice") or {}
    waits = list(notice.get("waits") or [])
    held = state.get("waiting") or {}
    with _LOCK:
        for f in list(_since):
            if f != "<watcher>" and f not in waits and f not in (held.get("files") or []):
                _since.pop(f, None)
        for f in waits:
            _since.setdefault(f, now)
        if waits:
            out.append({"kind": notice.get("kind") or "check", "files": waits,
                        "since": min(_since[f] for f in waits), "file": notice.get("file") or "",
                        "line": notice.get("line"), "error": notice.get("error") or "", "why": ""})
        if held.get("files"):
            for f in held["files"]:
                _since.setdefault(f, held.get("since") or now)
            out.append({"kind": "held", "files": list(held["files"]), "since": held.get("since") or now,
                        "file": "", "line": None, "error": "", "why": held.get("why") or ""})
        if state.get("on") and not alive:
            out.append({"kind": "watcher", "files": [], "since": _since.setdefault("<watcher>", now),
                        "file": "", "line": None, "error": "the autoreload thread is not running", "why": ""})
        else:
            _since.pop("<watcher>", None)
    return sorted(out, key=lambda e: e["since"])


def _age(seconds):
    m = int(seconds // 60)
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60:02d} min"


def describe(ep, now=None):
    """One episode as words: what is not live, for how long, and why."""
    now = time.time() if now is None else now
    what = ", ".join(ep["files"][:8]) + (f" (+{len(ep['files']) - 8} more)" if len(ep["files"]) > 8 else "")
    if ep["kind"] == "watcher":
        head = "autoreload's watcher thread is not running: no saved change goes live"
    elif ep["kind"] == "held":
        head = f"a restart is held back ({ep['why']}): {what} is not live"
    else:
        where = f"{ep['file']}:{ep['line']}" if ep["line"] else ep["file"]
        head = f"{what} is NOT live ({ep['kind']} failed at {where}: {ep['error']})"
    return f"{head}; waiting {_age(now - ep['since'])}"


def summary(state=None, now=None, child=None):
    """Everything autoreload holds back right now, as one line ("" when nothing). No grace: a worker that has just
    committed wants to know at once. With `child`, only what that session edited (and a dead watcher, which is
    everyone's): another agent's mid-edit save is not its news."""
    try:
        state = state if state is not None else _state()
        eps = stuck(state, now, alive=_watcher_alive())
        if child is not None:
            mine = {f for e in eps for f in e["files"] if editors([f], [child], now)}
            eps = [e for e in eps if e["kind"] == "watcher" or mine & set(e["files"])]
        return "; ".join(describe(e, now) for e in eps)
    except Exception:                                  # noqa: BLE001
        return ""


# ── who edited it ─────────────────────────────────────────────────────────
def editors(files, sessions, now=None, root=None):
    """Live sessions that edited or `git add`ed one of `files` in the last EDITED_S, newest edit first.
    -> [(session, file)]. A tool row carries the pretty-printed input, so a path in it is a path the tool touched."""
    now = time.time() if now is None else now
    root = (root or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))).replace("\\", "/")
    want = {f: (f, f"{root}/{f}") for f in files}
    found = {}
    for s in sessions:
        if getattr(s, "retired", False) or getattr(s, "ghost", False):
            continue
        try:
            evs = list(s.events)[-SCAN_EVENTS:]
        except Exception:                              # noqa: BLE001
            continue
        for ev in reversed(evs):
            t = ev.get("t") or 0
            if ev.get("kind") != "tool" or now - t > EDITED_S:
                continue
            if ev.get("name") not in EDIT_TOOLS + ("Bash",):
                continue
            text = str(ev.get("input") or "").replace("\\\\", "/").replace("\\", "/")
            hit = next((f for f, names in want.items() if any(n in text for n in names)), None)
            if hit:
                if s.key not in found or t > found[s.key][0]:
                    found[s.key] = (t, s, hit)
                break
    return [(s, f) for _t, s, f in sorted(found.values(), key=lambda x: -x[0])]


def _note(ep, now):
    return ("[Autoreload] A change you made is not live. " + describe(ep, now) + ".\n"
            "The server keeps running the old code until this is fixed, and every other agent works against it. "
            "Fix the file (compile it and import it in a scratch checkout first for a core module), save it, and "
            "check `curl -s http://127.0.0.1:8380/api/autoreload` shows `notice: null`. Never restart the server "
            "to get around it. If the cause is not yours, say who it belongs to in your reply.")


def _notify(ep, sessions, store, now):
    """Mail each attributable session once per REMIND_S. -> the sessions mailed."""
    mailed = []
    for s, f in editors(ep["files"], sessions, now)[:MAX_WAKES]:
        slot = int(now // REMIND_S)
        ident = hashlib.sha256(json.dumps([ep["kind"], sorted(ep["files"]), s.key, slot]).encode()).hexdigest()
        try:
            store.enqueue(project=s.pid, parent_key=s.key, parent_sid=s.sid or "",
                          attempt_id=f"autoreload:{ident[:12]}", source=f"autoreload:{ep['kind']}",
                          outcome="failure", summary=_note(ep, now), event_id=ident)
            mailed.append(s)
        except ValueError:
            pass
    return mailed


def _record(ep, now):
    import errlog
    kind = ep["kind"]
    errlog.record(f"autoreload stuck: {kind}", AutoreloadStuck(
        describe(ep, now) + ". The notice is on /api/autoreload and the lines '[autoreload] NOT applied' are in "
        "server.log; the cause is in the file named, not in the watcher unless the kind is 'watcher'."))


def tick(now=None, store=None, sessions=None, state=None, alive=None, record=None):
    """Check autoreload's state; mail and record what has outlived its grace. -> list of (what, kind) acted on."""
    if not enabled():
        return []
    now = time.time() if now is None else now
    if state is None and now - _last[0] < 5:
        return []
    _last[0] = now
    try:
        state = state if state is not None else _state()
        alive = _watcher_alive() if alive is None else alive
    except Exception:                                  # noqa: BLE001 - no autoreload module: nothing to watch
        return []
    done = []
    eps = stuck(state, now, alive)
    for ep in eps:
        age = now - ep["since"]
        kind = ep["kind"]
        hold, fixer = (HELD_S, HELD_S) if kind == "held" else (NOTIFY_S, FIXER_S)
        if age >= hold and now - _sent.get((kind, "note"), -REMIND_S) >= REMIND_S:
            if store is None:
                from .completion_outbox import Outbox
                store = Outbox()
            if sessions is None:
                from . import agent as A
                sessions = list(A._SESSIONS.values())
            mailed = _notify(ep, sessions, store, now) if kind != "watcher" else []
            _sent[(kind, "note")] = now
            _sent[(kind, "mailed")] = len(mailed)
            done += [("mailed", kind, s.key) for s in mailed]
        # nobody to tell: the fixer's record goes out with the first notice instead of waiting for the second
        late = age >= fixer or (age >= hold and _sent.get((kind, "mailed")) == 0)
        if late and now - _sent.get((kind, "record"), -REMIND_S) >= REMIND_S:
            (record or _record)(ep, now)
            _sent[(kind, "record")] = now
            done.append(("recorded", kind, ""))
    live = {e["kind"] for e in eps}
    for k in [k for k in _sent if k[0] not in live]:
        _sent.pop(k, None)                              # it cleared: the next one starts from nothing
    return done
