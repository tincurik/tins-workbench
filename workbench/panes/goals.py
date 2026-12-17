"""Today's goals: the live pill in the top header (The owner's Pass on the sketch analysis/todays-goals, 08-11; todo mw3krzumq07: "some kind of live todo of
today ... as i complete stuff it ticks it off so we RL manipulate me like pavlov in games and apps, and so i can better keep track of ongoing work and tasks
of a day"; placement, his note on the sketch: "i want it on the top header between the pane icons and the compute stats").

A SERVICE, NOT A PANE: ROUTES and no PANE, like today.py. The browser half is static/goals.js. The pill rides on the payload the header already polls
(/api/head/now, every 5 s while the page shows): `glance()` adds one key to it, from memory and a short cache, so the pill costs the idle page no request.

WHERE A GOAL COMES FROM. Only from being set ("todos need to be set by me or by my agents with the task of setting todos not automatically like this"). Nothing is
derived: no goal appears because a worker started, a question was asked or a run ran.
  hand      a goal row in registry/today.jsonl: typed by him in the pill ("15:05 call <contact>", "! heavy thing", "15:05 ! both"), or set by an agent told to
            (`goals.py add "..." --at 15:05 --heavy --by "<who>"`). The row records who set it (`by`: "tin" from the pill, the agent's key or --by from the command).
            It ticks when he clicks it, or when an agent runs `goals.py tick` (a goal never ticks by itself: an earlier version let a goal name a task or run and
            ticked it when that finished; it was dropped, since a pruned task or an overnight run un-ticked it again and a mistyped name never ticked).
            A goal not ticked stays on the list for CARRY_DAYS days; one he ticks stays and rewards.
  plan      registry/goals_plan.json, his recurring schedule: {"entries": [{"id", "title", "at": "HH:MM", "days": "daily" | "weekdays" | ["mon", ...] | "YYYY-MM-DD",
            "heavy": false, "run": "<run name>", "read": "radar", "by"}]}. A "run" entry ticks when that run (registry/runs.jsonl) ends today; a
            "read": "radar" entry (no "at": it is not time-based) comes onto the pill the moment today's radar edition is built, and ticks when HIS read marks cover every item of today's radar (his "Read to here" in the Radar pane, registry/radar/marks.json; "you should automatically know when my news are read, when radar is all scored in red, that should just autocomplete"); never from an agent's word; he can
            still click it. Any other entry waits for his click.
With nothing set the list is empty and the pill invites him to add one. One click removes a goal (a hand goal is deleted, a plan entry is put aside for that day only).

ENERGY. A heavy goal waits under "Not now" while the day's energy is low (the default, the sketch's); full energy brings it in. One setting per day.

THE CHAIN. A tick within CHAIN_GAP_S of the last one adds a link (to CHAIN_MAX); a longer gap resets it to 1 (the sketch's rule). The sketch reset the chain on the
very tick that closed the day, as the biggest reward lands: here the tick that closes the day keeps the chain and adds its link.

STATE: goals_state.jsonl in the agent state folder, rows {id, day, op: energy | dismiss | tick, key, v, t}; the last row per (day, op, key) wins. Ticks and
the chain are folds over what happened, so a reload, a restart and the phone all read the same day.

CLI: python workbench/panes/goals.py show | add "<title>" [--at HH:MM] [--heavy] [--by who] | tick "<id or words of the title>" [--undo] | rm "<id or words>"
     | plan "<title>" --at HH:MM [--days ...] [--heavy] [--run name] [--read radar]
"""
import datetime as dt
import hashlib
import json
import os
import atomic
import re
import sys
import threading
import time
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
import core                                               # noqa: E402
from jsonledger import fingerprint as _fingerprint, mutate as _mutate, read_all as _read_all, read_cached as _read_cached   # noqa: E402,F401 - _read_all: the tests read the ledger through it

PLAN_REL = "registry/goals_plan.json"
RADAR = core.WS / "registry" / "radar"                    # digest/<day>.json, run_status.json, marks.json (read only)
STATE = "goals_state.jsonl"
CHAIN_GAP_S = 45 * 60
CHAIN_MAX = 6
CARRY_DAYS = 3
KEEP_DAYS = 21
CACHE_S = 3.0
TITLE_MAX = 90
ENERGIES = ("low", "full")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_CACHE = {"at": 0.0, "day": "", "v": None}
_RADAR = {}                                               # (folder, day, the three files' fingerprints) -> _radar_state
_LOCK = threading.Lock()


def _num(v):
    try:
        return 0.0 if isinstance(v, bool) or v is None else float(v)
    except (TypeError, ValueError):
        return 0.0


class _GoalError(Exception):
    pass


# ── time ──────────────────────────────────────────────────────────────
def _day_of(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def _midnight(day):
    return time.mktime(time.strptime(day, "%Y-%m-%d"))


def _at(day, clock):
    """Epoch of HH:MM on that day, or 0."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(clock or ""))
    return _midnight(day) + int(m.group(1)) * 3600 + int(m.group(2)) * 60 if m else 0.0


def _stamp(s):
    """An ISO local time of today.py (2026-11-08T12:36:00) as epoch, 0 when it does not read."""
    try:
        return time.mktime(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0.0


def _clip(s, n=TITLE_MAX):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


# ── the plan ──────────────────────────────────────────────────────────
def plan_for(entries, day):
    """The plan's entries that fall on this day."""
    wd = DAYS[time.strptime(day, "%Y-%m-%d").tm_wday]
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        d = e.get("days", "daily")
        ok = (d == "daily" or (d == "weekdays" and wd not in ("sat", "sun")) or d == day
              or (isinstance(d, list) and (wd in [str(x).lower()[:3] for x in d] or day in d)))
        if ok and e.get("id") and e.get("title"):
            out.append(e)
    return out


def _read_plan(strict=False):
    """The plan's entries; [] when there is none. `strict` (the CLI about to rewrite the file): a file that is there but does
    not read raises, so a typo in a hand edit never gets the whole schedule replaced by the one new entry."""
    try:
        d = json.loads(core.safe(core.WS, PLAN_REL).read_text(encoding="utf-8"))
        entries = d.get("entries", [])
        if not isinstance(entries, list):
            raise TypeError("entries must be a list")
        return [e for e in entries if isinstance(e, dict)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError, TypeError) as e:
        if strict:
            raise _GoalError(f"{PLAN_REL} does not read ({e}); nothing written")
        return []


def _write_plan(entries):
    p = core.safe(core.WS, PLAN_REL)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(p, json.dumps({"entries": entries}, indent=1) + "\n")


# ── state rows ────────────────────────────────────────────────────────
def _state_path():
    from panes import human as H
    return H._state(STATE)


def _fold(rows):
    """{day: {"energy": v, "dismiss": {key}, "tick": {key: t}}} from the rows; a later row of a (day, op, key) replaces an earlier one."""
    days = {}
    for r in sorted((x for x in (rows or ()) if isinstance(x, dict)), key=lambda x: _num(x.get("t"))):
        d = days.setdefault(r.get("day"), {"energy": "low", "dismiss": set(), "tick": {}})
        op, k = r.get("op"), r.get("key")
        if op == "energy" and r.get("v") in ENERGIES:
            d["energy"] = r["v"]
        elif op == "dismiss":
            (d["dismiss"].add if r.get("v") else d["dismiss"].discard)(k)
        elif op == "tick":
            if r.get("v"):
                d["tick"][k] = _num(r.get("t"))
            else:
                d["tick"].pop(k, None)
    return days


def _put(day, op, key, v, now=None):
    now = time.time() if now is None else now

    def add(items):
        horizon = (dt.date.fromtimestamp(now) - dt.timedelta(days=KEEP_DAYS)).isoformat()   # calendar days, as state(): a 25-hour day in the window cost one
        items = [x for x in items if isinstance(x, dict) and str(x.get("day") or "") >= horizon]
        return items + [{"id": uuid.uuid4().hex[:12], "day": day, "op": op, "key": key, "v": v, "t": now}], None
    _mutate(_state_path(), add)
    with _LOCK:
        _CACHE["at"] = 0.0


# ── the chain ─────────────────────────────────────────────────────────
def chain_of(times, closed):
    """The chain after the last tick. A tick within CHAIN_GAP_S of the one before adds a link; a longer gap resets to 1. The tick that closes the day does not reset: it adds
    its link whatever the gap (the sketch reset on that very tick, as the biggest reward lands: the reviewer's point)."""
    c, prev, ts = 0, None, sorted(times)
    for i, t in enumerate(ts):
        if prev is None:
            c = 1
        elif t - prev <= CHAIN_GAP_S or (closed and i == len(ts) - 1):
            c = min(CHAIN_MAX, c + 1)
        else:
            c = 1
        prev = t
    return c


# ── the goals of a day ────────────────────────────────────────────────
def _hand_goals(rows, day):
    out = []
    for r in rows or ():
        if not isinstance(r, dict) or r.get("kind") != "goal" or not r.get("id"):
            continue
        g = {"id": "hand:" + str(r["id"]), "src": "hand", "t": _clip(r.get("text")), "heavy": bool(r.get("heavy")), "carried": r.get("day") != day, "by": str(r.get("by") or ""), "sent": r.get("sent")}
        if r.get("done"):
            at = _stamp(r.get("done_at")) or _stamp(r.get("updated"))
            if r.get("day") != day and _day_of(at) != day:
                continue                           # ticked on an earlier day
            g.update(st="done", at=at)
        else:
            g.update(st="plan", need="you", at=_at(day, r.get("at")) if r.get("at") else _stamp(r.get("created")))
            g["timed"] = bool(r.get("at"))
        out.append(g)
    return out


def _run_ends(day):
    """{run name: end epoch} of the runs that ended on this day, from registry/runs.jsonl (its newest lines)."""
    p = core.safe(core.WS, "registry/runs.jsonl")
    t0 = _midnight(day)
    ends = {}
    try:
        with open(p, "rb") as f:
            f.seek(0, 2)
            start = max(0, f.tell() - 600_000)
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()[1 if start else 0:]       # a window that starts inside the file cuts its first line
    except OSError:
        return ends
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        try:                                       # one malformed row (a text time, a list for a run name) is skipped, not fatal to state()
            if r.get("outcome") in ("success", "failure", "error", "died") and float(r.get("updated") or 0) >= t0 and float(r.get("started") or 0) >= t0:
                ends[r.get("run")] = float(r["updated"])
        except (TypeError, ValueError, AttributeError):
            continue
    return ends


def radar_ready_at(items, built, status, day):
    """The epoch today's radar edition became ready, 0 before. Ready = the digest of the day holds items and no run for that day is still going (registry/radar/run_status.json:
    a "running" or "starting" state with that date). "The daily radar goal should be wired in when radar is completed, not when it's 10am, so as soon as it's ready"."""
    if not items:
        return 0.0
    if (status or {}).get("date") == day and (status or {}).get("state") in ("running", "starting"):
        return 0.0
    return float(built or 0) or 1.0


def radar_read_at(day, urls, read):
    """The epoch his marks finished today's radar, 0 while any item is unread. `urls` are the day's items (main digest and its papers), `read` the day's entry of
    registry/radar/marks.json's "read" ({"keys": [...], "ts": t}). A day with no items (the digest has not been built) is not read."""
    rd = read if isinstance(read, dict) else {}
    urls = {u for u in (urls or ()) if isinstance(u, str) and u}
    raw_keys = rd.get("keys")
    keys = {k for k in raw_keys if isinstance(k, str)} if isinstance(raw_keys, (list, set, tuple)) else set()
    return _num(rd.get("ts")) if urls and urls <= keys else 0.0


def _radar_json(name):
    try:
        d = json.loads((RADAR / name).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _radar_state(day):
    """{"ready": epoch or 0, "read": epoch or 0} from the live files, read again only when one of them changed: the digest and marks.json
    were 1.6 ms of every header poll (01-12). Never raises (a missing digest or marks file means not ready, not read).
    Reads registry/radar itself (digest/<day>.json, run_status.json, marks.json), read-only: importing panes.radar pulled radar, briefing,
    delegate, bg and cloudroute into the agent pane's import closure (test_githooks pane check, 11-11). Papers are picked as panes/radar.py
    _papers picks them (a dict with a title and an http url)."""
    key = (str(RADAR), day, *(_fingerprint(RADAR / n) for n in (f"digest/{day}.json", "run_status.json", "marks.json")))
    with _LOCK:
        hit = _RADAR.get(key)
    if hit is None:
        hit = _radar_read(day)
        with _LOCK:
            _RADAR.clear()
            _RADAR[key] = hit
    return dict(hit)


def _radar_read(day):
    try:
        d = _radar_json(f"digest/{day}.json")
        items = [i.get("url") for i in d.get("items") or [] if isinstance(i, dict) and i.get("url")]
        ready = radar_ready_at(items, d.get("built"), _radar_json("run_status.json"), day)
        papers = [p.get("url") for p in d.get("papers") or [] if isinstance(p, dict) and p.get("title") and str(p.get("url") or "").startswith("http")]
        read = (_radar_json("marks.json").get("read") or {}).get(day)
        return {"ready": ready, "read": radar_read_at(day, items + papers, read) if ready else 0.0}
    except Exception:                                      # noqa: BLE001
        return {"ready": 0.0, "read": 0.0}


def _plan_goals(entries, day, st, ends, reads=None):
    out = []
    for e in plan_for(entries, day):
        key = "plan:" + str(e["id"])
        rd = (reads or {}).get(e["read"]) or {} if e.get("read") else None
        if rd is not None and not rd.get("ready"):
            continue                                       # a read entry is not on the pill before its edition is ready
        g = {"id": key, "src": "plan", "t": _clip(e["title"]), "heavy": bool(e.get("heavy")), "at": _at(day, e.get("at")), "timed": bool(e.get("at")), "by": str(e.get("by") or "tin")}
        if rd:
            g.update(at=rd["ready"], timed=True)           # it comes in the moment the edition is built
        done = st["tick"].get(key) or (ends.get(e.get("run")) if e.get("run") else 0) or (rd or {}).get("read", 0)
        if done:
            g.update(st="done", at=done)
        elif e.get("run"):
            g.update(st="run", why="waits for its run", auto=True)     # the run ticks it: not his next step, no tick button
        else:
            g.update(st="plan", need="you")
        out.append(g)
    return out


def compute(day, now, hand, plan, state, reads=None):
    """The day's payload from its inputs (pure: the tests feed it). The ring counts goals that are in the day (not "Not now"); next is the earliest that waits on him."""
    st = state.get(day) or {"energy": "low", "dismiss": set(), "tick": {}}
    ends = _run_ends(day) if any(e.get("run") for e in plan_for(plan, day)) else {}
    goals = _hand_goals(hand, day) + _plan_goals(plan, day, st, ends, reads)
    goals = [g for g in goals if g["id"] not in st["dismiss"]]
    full = st["energy"] == "full"
    for g in goals:
        if g.get("heavy") and g["st"] != "done" and not full:
            g.update(st="tray", why="put off")
    live = [g for g in goals if g["st"] != "tray"]
    pick = sorted((g for g in live if g["st"] == "plan" and g.get("need") == "you"),
                  key=lambda g: ((not g.get("heavy")) if full else bool(g.get("heavy")), g.get("at") or 0))      # full energy takes a heavy goal first, low a light one
    nxt = pick[0] if pick else None
    if nxt:
        nxt["st"] = "next"
    rank = {"done": 0, "run": 1, "next": 2, "plan": 3, "tray": 4}
    goals.sort(key=lambda g: (rank[g["st"]], g.get("at") or 0))
    d, n = sum(1 for g in live if g["st"] == "done"), len(live)
    closed = n > 0 and d == n
    ticks = sorted(({"id": g["id"], "at": g["at"]} for g in live if g["st"] == "done"), key=lambda x: x["at"])
    out = {"day": day, "d": d, "n": n, "closed": closed, "energy": st["energy"], "chain": chain_of([x["at"] for x in ticks], closed),
           "next": {"id": nxt["id"], "t": nxt["t"], "heavy": bool(nxt.get("heavy"))} if nxt else None,
           "goals": [{k: g[k] for k in ("id", "src", "t", "st", "at", "end", "why", "carried", "heavy", "timed", "need", "auto", "by", "sent") if g.get(k) not in (None, "", 0, False)} for g in goals],
           "ticks": ticks[-12:], "t": now}
    out["rev"] = hashlib.md5(json.dumps({k: v for k, v in out.items() if k != "t"}, sort_keys=True).encode()).hexdigest()[:10]
    return out


def state(now=None):
    """The pill's payload for today, read from the live records."""
    from panes import today as T
    now = time.time() if now is None else now
    day = _day_of(now)
    hand = []
    today = dt.date.fromtimestamp(now)
    for back in range(CARRY_DAYS + 1):
        d = (today - dt.timedelta(days=back)).isoformat()   # calendar days: now - 86400 skipped one after a 23-hour day
        hand += T.day(d)["items"]                          # _hand_goals keeps an earlier day's goal that is not ticked, or was ticked today: a carried goal he ticks stays and rewards
    plan = _read_plan()
    reads = {"radar": _radar_state(day)} if any(e.get("read") == "radar" for e in plan_for(plan, day)) else {}
    return compute(day, now, hand, plan, _fold(_read_cached(_state_path())), reads)


def glance():
    """What /api/head/now carries: the same payload, kept CACHE_S seconds. Never raises."""
    now = time.time()
    day = _day_of(now)
    with _LOCK:
        if _CACHE["v"] is not None and now - _CACHE["at"] < CACHE_S and _CACHE["day"] == day:
            return _CACHE["v"]
    try:
        v = state(now)
    except Exception as e:                                 # noqa: BLE001
        with _LOCK:
            v = _CACHE["v"] or {"error": str(e)[:120]}
    with _LOCK:
        _CACHE.update(at=now, day=day, v=v)
    return v


# ── routes ────────────────────────────────────────────────────────────
def _fresh():
    with _LOCK:
        _CACHE["at"] = 0.0
    return state()


def _find(key):
    return next((g for g in state()["goals"] if g["id"] == key), None)


def _tick(q, body):
    b = body if isinstance(body, dict) else {}
    key, undo = str(b.get("id") or ""), bool(b.get("undo"))
    if key.startswith("hand:"):
        from panes import today as T
        r = T._run(T._apply_set, id_=key[5:], done=not undo)
        if "error" in r:
            return r
    elif key.startswith("plan:"):
        _put(_day_of(time.time()), "tick", key, not undo)
    else:
        return {"error": f"no goal {key!r} to tick"}
    return _fresh()


def _rm(q, body):
    b = body if isinstance(body, dict) else {}
    key = str(b.get("id") or "")
    if key.startswith("hand:"):
        from panes import today as T
        r = T._run(T._apply_rm, id_=key[5:])
        if "error" in r:
            return r
    elif key and (b.get("undo") or _find(key)):
        _put(_day_of(time.time()), "dismiss", key, not b.get("undo"))
    else:
        return {"error": f"no goal {key!r} today"}
    return _fresh()


_LEAD = re.compile(r"^\s*(?:(\d{1,2}:\d{2})|(!))(?=\s|$)")


def parse_add(text):
    """(title, "HH:MM" or "", heavy) of what he typed in the pill's Add box: a leading time and a leading ! (heavy) are read, in either order: "15:05 ! call <contact>"."""
    at, heavy, text = "", False, str(text or "")
    while True:
        m = _LEAD.match(text)
        if not m:
            return text.strip(), at, heavy
        if m.group(1) and not at:
            at = m.group(1)
        elif m.group(2):
            heavy = True
        else:
            return text.strip(), at, heavy
        text = text[m.end():]


def _add(q, body):
    """Route and CLI. `by` is who set it ("tin" from the pill, which sends none)."""
    from panes import today as T
    b = body if isinstance(body, dict) else {}
    title, at, heavy = parse_add(b.get("text", ""))
    r = T._run(T._apply_add, text=title, kind="goal", day="", at=b.get("at") or at, heavy=bool(b.get("heavy")) or heavy,
               by=str(b.get("by") or "tin"), sent=b.get("_who"))
    return r if "error" in r else _fresh()


def _energy(q, body):
    b = body if isinstance(body, dict) else {}
    v = str(b.get("v") or "")
    if v not in ENERGIES:
        return {"error": f"energy is one of {ENERGIES}"}
    _put(_day_of(time.time()), "energy", "", v)
    return _fresh()


def _show(q):
    return state()


ROUTES = {"/api/goals/state": _show, "/api/goals/tick": _tick, "/api/goals/rm": _rm, "/api/goals/add": _add, "/api/goals/energy": _energy}


# ── CLI ───────────────────────────────────────────────────────────────
def _who(by):
    return by or os.environ.get("WB_AGENT_KEY") or "agent"


def _pick(words):
    """(goal, "") for an id or the one goal whose title holds the words; (None, why) otherwise."""
    goals = state()["goals"]
    hit = [g for g in goals if g["id"] == words] or [g for g in goals if words.lower() in g["t"].lower()]
    if len(hit) == 1:
        return hit[0], ""
    return None, (f"no goal matches {words!r} today" if not hit else f"{len(hit)} goals match {words!r}: " + "; ".join(g["id"] for g in hit))


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="goals.py", description="Today's goals, the pill in the top header.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    p = sub.add_parser("add", help="set a goal for today (agents: only when told to)")
    p.add_argument("title")
    p.add_argument("--at", default="")
    p.add_argument("--heavy", action="store_true")
    p.add_argument("--by", default="", help="who sets it (default: this pane's key, else 'agent')")
    for name in ("tick", "rm"):
        p = sub.add_parser(name)
        p.add_argument("goal", help="the goal's id, or words of its title")
        if name == "tick":
            p.add_argument("--undo", action="store_true")
    p = sub.add_parser("plan")
    p.add_argument("title")
    p.add_argument("--at", required=True)
    p.add_argument("--days", default="daily", help="daily | weekdays | mon,wed | YYYY-MM-DD")
    p.add_argument("--heavy", action="store_true")
    p.add_argument("--run", default="")
    p.add_argument("--read", default="", choices=["", "radar"], help="ticks when his read marks cover today's radar")
    p.add_argument("--by", default="")
    a = ap.parse_args(argv)
    if a.cmd == "show":
        s = state()
        print(f"{s['day']}  {s['d']}/{s['n']} ticked  chain x{s['chain']}  energy {s['energy']}")
        for g in s["goals"]:
            when = time.strftime("%H:%M", time.localtime(g["at"])) if g.get("at") else "     "
            print(f"  {g['st']:<5} {when}  {g['t']}   [{g['id']}]")
        return 0
    if a.cmd == "add":
        r = _add({}, {"text": a.title, "at": a.at, "heavy": a.heavy, "by": _who(a.by)})
        print(r.get("error") or "added")
        return 1 if r.get("error") else 0
    if a.cmd in ("tick", "rm"):
        g, err = _pick(a.goal)
        if err:
            print(err)
            return 1
        r = _tick({}, {"id": g["id"], "undo": a.undo}) if a.cmd == "tick" else _rm({}, {"id": g["id"]})
        print(r.get("error") or f"{a.cmd}: {g['t']}")
        return 1 if r.get("error") else 0
    days = a.days if a.days in ("daily", "weekdays") or re.fullmatch(r"\d{4}-\d\d-\d\d", a.days) else [x.strip().lower() for x in a.days.split(",")]
    try:
        entries = _read_plan(strict=True)
    except _GoalError as e:
        print(e)
        return 1
    entries.append({"id": re.sub(r"[^a-z0-9]+", "-", a.title.lower()).strip("-")[:30] or uuid.uuid4().hex[:6], "title": a.title, "at": a.at, "days": days,
                    **({"heavy": True} if a.heavy else {}), **({"run": a.run} if a.run else {}), **({"read": a.read} if a.read else {}), "by": _who(a.by)})
    _write_plan(entries)
    print("planned", a.title, a.at, a.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
