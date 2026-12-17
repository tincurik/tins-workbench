"""Agents: every agent the owner has, as trees, and what each one is doing right now.

"going into ops/agents is also long should maybe have the agents pane along the other main headers and it
needs tons of improvements so i can perfectly see what my agents are doing in trees of orchestration etc with beautiful
visuals". Ops › Agents keeps its restart, drop and stop controls; this page only reads.

Facts come from where they live, never from a stored summary while the agent is running:

    the session's event stream   latest step, open tool, tool ticks, turn spans (panes/_agent/session.py)
    children.json (Monitor)      who started whom, status history, estimate, worked time
    runs._state                  run cards and GPU jobs, hung off the session that started them
    _workers scan                headless CLIs (cburn units) and other agent processes this server does not host
    transcripts                  cost and % of the week (panes/delegation_cost.py), on a background thread

A record's `dead` does not mean dead: 180 of the 181 such records at 02-11 went idle -> dead, a worker that finished and was
reaped later. Here a worker is dead only when its process ended on its own (`session.death`) or its session vanished while
it was working.
"""
import json, os, re, threading, time

import core
from . import providers

try:
    from . import brief_schema, delegation_cost as C, leases, quota as Q, realcost as R, signoff, swarm_sentence
    from . import _swr
    from ._live import keep, once
    from .child_agents import active as worked_s
except ImportError:                       # run as a script
    import brief_schema, delegation_cost as C, leases, quota as Q, realcost as R, swarm_sentence
    import _swr
    from _live import keep, once
    from child_agents import active as worked_s

PANE = {"id": "swarm", "title": "Agents", "order": 12, "scope": "workspace",
        "hint": "Every agent, its workers and what each is doing now"}

WINDOW_S = 24 * 3600          # a finished worker stays listed this long; older ones are only counted
TOOL_WAIT_S = 20              # a tool call open this long reads as waiting on the tool, not as working
STALL_S = 15 * 60             # delegation.WORKER_STALL: busy this long with no new event
MAX_TICKS = 240               # tool-call marks per node; the time axis cannot show more
RUN_DONE_KEEP_S = 2 * 3600    # a finished run stays under its agent this long
FRESH_S = 1.0                 # the tree is rebuilt at most once a second, however many pages poll

WORKING = ("working", "tool", "stalled")     # the agent itself is busy
ATTENTION = ("stalled", "dead", "limit")     # worth a look
WAITED_ON = ("working", "tool", "stalled", "child", "limit")   # a parent with one of these below it is waiting, not idle
_SKIP = {"notice", "stderr", "proc", "init", "restored", "patch", "permission", "permission_done", "compact",
         "compact_text", "compact_keep", "tool_result", "limit", "death"}

PROC_STALE_S = 1800           # a one-shot headless call lives minutes; past this, an open process is no wait anyone is in
COST_TAIL = 400               # calls kept per session for the turn still running; the longest turns measured run about 100
HOLDING = "waiting for an answer"
REVIEWING = "in review"
REVIEW_STATES = ("wait_review", "review")   # mate.py's loop: the blind review is queued or running on this worker's report
DEAD_LOUD_S = 3600            # a death counts as worth a look this long, then it is history
_NOT_A_STEP = re.compile(r"\[quiet\]$|ETA: ", re.I)     # a worker's protocol lines (delegation rules), never what it did
_HOMES = re.compile(r"(?:/home/[^/\s]+|/var/tmp)/fun(?:-burn/[^/\s]+/[^/\s]+)?/")   # the checkout says nothing: paths read from its root

_SHARED = keep(globals(), "_SHARED", lambda: {"at": 0.0, "data": None})
_LOCK = keep(globals(), "_LOCK", threading.Lock)
_DIGESTS = {}                 # session key -> (event count, digest); a pure cache
_COST = keep(globals(), "_COST", dict)       # session id -> {"usd", "w", "at", "tail"}
_COST_WANT = keep(globals(), "_COST_WANT", dict)   # session id -> asked at
def _first_line(text, n=200):
    for line in str(text or "").splitlines():
        line = line.strip().lstrip("#*> ").replace("**", "").replace("`", "").strip()
        if line and not _NOT_A_STEP.match(line):
            return line[:n]
    return ""
def digest(events):
    """What a session's event stream says now: the latest step, the open tool calls, tool times, turn spans, subagents."""
    step, step_at, last_at, ticks, result_at = None, None, None, [], None
    open_tools, spans, turn_from = {}, [], None
    subs, sub_step = {}, {}
    for e in events:
        if not isinstance(e, dict) or e.get("ephemeral"):
            continue
        kind, t, sub = e.get("kind"), e.get("t"), e.get("parent")
        if t and kind not in ("notice", "restored", "stderr", "init", "proc"):
            last_at = t
        # a wake's own prompt draws no user event (session._put), so its first output opens the turn
        if kind in ("user", "text", "thinking", "tool") and not sub and turn_from is None:
            turn_from = t
        if kind == "result" and not sub:
            result_at = t
        if kind in ("result", "death", "stopped") and not sub:
            if turn_from is not None and t:
                spans.append([turn_from, t])
            turn_from, open_tools = None, {}
        if kind == "tool":
            if t:
                ticks.append(t)
            if e.get("spawns") and e.get("id"):
                subs[e["id"]] = {"id": e["id"], "name": e.get("summary") or e.get("agent") or "subagent",
                                 "agent": e.get("agent") or "", "created": t, "ended": None}
            if sub in subs or sub in sub_step:
                sub_step[sub] = (e, t)
                continue
            if not sub and e.get("id"):
                open_tools[e["id"]] = {"name": e.get("name") or "tool", "summary": e.get("summary") or "", "t": t,
                                       "spawns": bool(e.get("spawns"))}
        elif kind == "tool_result":
            tid = e.get("id")
            open_tools.pop(tid, None)
            if tid in subs:
                subs[tid]["ended"] = t
        elif sub and kind == "text" and sub in subs:
            sub_step[sub] = (e, t)
        if sub or kind in _SKIP or kind is None:
            if kind in ("death", "limit") and not sub:
                step, step_at = e, t
            continue
        if kind == "tool" or _step_of(e):
            step, step_at = e, t
    for sid, s in subs.items():
        got = sub_step.get(sid)
        s["step"], s["step_at"] = (_step_of(got[0]), got[1]) if got else ("", s["created"])
    return {"step": _step_of(step) if step else "", "step_at": step_at, "last_at": last_at, "result_at": result_at, "ticks": ticks[-MAX_TICKS:],
            "open": open_tools, "spans": spans[-200:], "turn_from": turn_from, "subs": list(subs.values())[-24:]}
def _said(e):
    """A tool call in the words the agent gave it: the Bash tool's `description` is one short plain line."""
    raw = e.get("input")
    if not raw:
        return ""
    try:
        got = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:                # a long input is cut short before it reaches the event
        m = re.search(r'"description":\s*"((?:[^"\\\\]|\\\\.)*)"', raw)
        return m.group(1) if m else ""
    return str(got.get("description") or "") if isinstance(got, dict) else ""
def _step_of(e):
    kind = e.get("kind")
    if kind == "tool":
        said = _first_line(_said(e))
        if said:
            return said
        name = e.get("name") or "tool"
        s = _HOMES.sub("", str(e.get("summary") or ""))
        s = re.sub(r"^cd \S*\s*(?:&&|;)\s*", "", s).strip()
        return f"{name}: {s}" if s else str(name)
    if kind == "thinking":
        return "thinking"
    if kind == "user":
        return "reading a new message"
    if kind in ("text", "result", "stopped", "error", "death", "limit"):
        return _first_line(e.get("text"))
    return ""
def _dur(s):
    s = max(0, int(s or 0))
    return f"{s}s" if s < 90 else f"{round(s / 60)}m" if s < 5400 else f"{s / 3600:.1f}h"
def _holding(d, now):
    """It stopped on a question its sender has not answered (delegation._note_holding), on the same clock as a lease on a person: finite, so a forgotten question cannot pin the Agents pill for good.
    What waits on his ledger is left out by the caller: the sign-off pill already shows it. A signed-off report, a helper and a stopped worker read other words and never get here.
    Nor while the loop has its report (review, its queue, a send, a landing): nobody owes it an answer yet, and the question reaches him only when the loop brings it ("why are they waiting for answer when my ledger is empty"; telescope read so from 17:10 to 21:49 while its report sat in wait_review)."""
    at = d.get("holding_at")
    return bool(at) and now - float(at) < leases.PERSON and (d.get("mate") or {}).get("state") not in leases.LOOP_STATES
def _reviewing(d):
    """The loop's blind review of this worker's report is queued or running (mate state wait_review / review): the worker's turn is over, its work is not.
    Not once the owner judged it (dropped, signed off): that row is his, or history."""
    return (d.get("mate") or {}).get("state") in REVIEW_STATES and bool(d.get("ready_at")) and not d.get("dropped") and not d.get("signoff")
def _ended(rec, records, state="ended"):
    """(state, words) of a worker that has stopped working. Only the owner signs off ("nothing is done until i sign off on it"),
    so no row says done: signoff.shown speaks first, and what is still its orchestrator's to review reads "reported" on this page."""
    d = (rec or {}).get("delegate")
    said = signoff.shown({"child_key": "", **rec}, records or {}) if d else None
    if said == signoff.DROPPED:
        return "stopped", said
    if said == signoff.AWAITING:
        return "awaiting", said if state == "ended" else f"{state} · {said}"
    if state != "ended":
        return state, state
    return "ended", said or ("reported" if d and d.get("ready_at") else "ended")
def _jobs_of(f):
    """The jobs the worker itself left running (panes/shellwake.left_jobs, and its Slurm jobs): `f["jobs"]` is the list or a function that reads it, so only the
    rows that would otherwise read stalled or ended pay for the process scan. [] when unknown."""
    got = (f or {}).get("jobs")
    try:
        got = got() if callable(got) else got
    except Exception:              # noqa: BLE001 - the state falls back to what it read before
        return []
    return list(got or [])
def waiting_words(jobs, runs, now):
    """A worker whose own background job is alive waits on it; it is not stalled ("Why is my-project Yudva stalled? That doesn't look good").
    The ETA is its report() card's own when it has one, else how long the job has been up."""
    live = [r for r in runs or () if r.get("live")]
    cards = {r.get("run") for r in live}
    others = [j for j in jobs or () if j.get("run") not in cards]
    n = len(live) + len(others)
    if not n:
        return ""
    etas = [r["eta_s"] for r in live if r.get("eta_s")]
    births = [now - float(j["birth"]) for j in others if j.get("birth")]
    what = "waiting on its job" if n == 1 else f"waiting on {n} jobs"
    if etas:
        return f"{what} · ETA {_dur(max(etas))}"
    if births:
        return f"{what} · up {_dur(max(births))}"
    if live and live[0].get("elapsed_s"):
        return f"{what} · up {_dur(max(r.get('elapsed_s') or 0 for r in live))}"
    return what
def classify(f, rec, now, below, records=None, runs=()):
    """(state, the state in words) for one agent. `f`: its session facts or None; `rec`: its children.json record or None;
    `below`: how many agents under it are working now; `records`: every record, for sign-off; `runs`: its run cards.
    A worker with a live job of its own reads child ("waiting on its job · ETA"), never stalled or ended; a real stall (busy, silent, nothing of its own running) still reads stalled.
    States: working, tool, child, stalled, dead, limit, idle, awaiting, ended, stopped."""
    worker = bool(rec)
    if f is None:
        return _classify_record(rec, below, records)
    busy, alive, dg = f.get("busy"), f.get("alive"), f.get("digest") or {}
    if rec and rec.get("cancelled") and not busy:
        return _ended(rec, records, "stopped")
    limit = f.get("limit")
    if limit and not (alive and busy):
        when = limit.get("reset") if isinstance(limit, dict) else None
        if isinstance(when, (int, float)) and when > now:
            return "limit", f"hit a limit · back in {_dur(when - now)}"
        return "limit", "hit a limit"
    if f.get("death") and not alive and not busy:
        code = f["death"].get("code") if isinstance(f["death"], dict) else None
        return "dead", "dead" + (f" · exit {code}" if code not in (None, 0) else "")
    if busy or f.get("starting"):
        if f.get("perms"):
            return "tool", "waiting for permission"
        stall = float((rec or {}).get("stall_seconds") or STALL_S)
        marks = [t for t in (dg.get("last_at"), (rec or {}).get("last_progress"), f.get("started_turn")) if t]
        quiet = now - max(marks) if marks else 0
        tools = dg.get("open") or {}
        if any(t.get("spawns") for t in tools.values()) and below:
            return "child", f"waiting on {below} below"
        if quiet >= stall:
            wait = waiting_words(_jobs_of(f), runs, now) if worker else ""
            if wait:
                return "child", wait
            return "stalled", f"stalled · {_dur(quiet)} silent"
        started = [t["t"] for t in tools.values() if t.get("t")]
        if started and now - min(started) >= TOOL_WAIT_S:
            return "tool", f"waiting on a tool · {_dur(now - min(started))}"   # never its name (The owner passed it, 03-11: "not which tool it called")
        return "working", "working"
    if below:
        kids = below - sum(1 for r in runs or () if r.get("live"))
        wait = waiting_words([], runs, now) if worker and kids <= 0 else ""
        return "child", wait or f"waiting on {below} below"
    if f.get("queued"):
        return "working", f"{f['queued']} queued"
    if worker or f.get("hibernated"):
        got = _ended(rec, records)
        wait = waiting_words(_jobs_of(f), runs, now) if worker and got[0] == "ended" else ""
        return ("child", wait) if wait else got
    return "idle", "idle"
def _classify_record(rec, below, records=None):
    """No session in memory: only the record is left, and its `dead` usually means a finished worker that was reaped."""
    if below:
        return "child", f"waiting on {below} below"
    if rec.get("cancelled") or rec.get("status") == "cancelled":
        return _ended(rec, records, "stopped")
    status = rec.get("status")
    if status == "limited":
        return "limit", "hit a limit"
    if status in ("running", "registered", "stalled"):
        return "dead", "dead · session gone"
    if status == "dead":
        before = [e.get("status") for e in (rec.get("events") or [])[:-1]]
        was = next((s for s in reversed(before) if s != "dead"), "")
        reported = (rec.get("delegate") or {}).get("ready_at")   # it stopped and reported, then its session was reaped
        return ("dead", "dead · session gone") if was in ("running", "registered", "stalled") and not reported else _ended(rec, records)
    if status == "unreachable":
        return "stalled", "out of sight"
    return _ended(rec, records)
def strip_of(rec, now, since):
    """A worker's status history as [start, end, state] segments inside the time axis."""
    out, cur, start = [], None, None
    for e in (rec.get("events") or []):
        t, status = e.get("since") or e.get("at"), e.get("status")
        if not t:
            continue
        band = {"registered": "working", "running": "working", "stalled": "stalled", "limited": "limit"}.get(status)
        if cur and band != cur:
            out.append([start, t, cur])
        if band != cur:
            cur, start = band, t
    if cur:
        out.append([start, now, cur])
    return [s for s in out if s[1] >= since]
def _spans_strip(dg, busy, now, since):
    out = [[a, b, "working"] for a, b in (dg.get("spans") or []) if b >= since]
    if busy and dg.get("turn_from"):
        out.append([dg["turn_from"], now, "working"])
    return out
def _plain(name):
    return re.sub(r"^worker:\s*", "", str(name or "")).strip()
def cost_now(f, got):
    """(dollars so far, the part from the turn still running). The CLI's own figure is exact but moves only when a turn ends, so
    the calls after the last result come from the transcript at list price. The transcript alone wins when it is higher: a turn
    killed before its result never reaches the CLI's figure."""
    done = (f or {}).get("cost") or 0
    at = ((f or {}).get("digest") or {}).get("result_at")
    running = sum(usd for t, usd in (got.get("tail") or ()) if t > at) if at else 0
    return max(done + running, got.get("usd") or 0), running
def _round4(v):
    return None if v is None else round(v, 4)
def eur_now(f, got, usd):
    """Real euros of a session: its transcript's own euros, scaled to `usd` when the CLI's figure is higher. Codex, Gemini and local
    sessions run on flat plans: a turn of theirs moves no bill."""
    prov = (f or {}).get("provider")
    if prov is not None and not providers.get_adapter(prov).caps.supports_claude_cost:
        return 0.0 if usd else None
    if not usd:
        return None
    have, base = got.get("eur"), got.get("usd")
    return usd * have / base if have and base else R.eur(usd)
def _node(key, f, rec, now, since, costs):
    d = (rec or {}).get("delegate") or {}
    dg = (f or {}).get("digest") or {}
    ghost = bool((f or {}).get("ghost"))
    name = "Ghost chat" if ghost else (_plain((f or {}).get("name")) or _plain(d.get("name")) or _plain((f or {}).get("title"))
                                       or ("New session" if f else ""))
    sid = (f or {}).get("sid") or (rec or {}).get("child_sid") or ""
    got = costs.get(sid) or {}
    usd, turn_usd = cost_now(f, got)
    step, step_at = dg.get("step"), dg.get("step_at")
    if not step and rec:
        step, step_at = _first_line(rec.get("last_text")), rec.get("changed")
    created = (rec or {}).get("created") or (f or {}).get("created")
    n = {"key": key, "kind": "worker" if rec else "pane", "name": name or key, "project": (f or rec or {}).get("project") or "",
         "parent": (rec or {}).get("parent_key"), "live": f is not None, "sid": sid,
         "step": "" if ghost else (step or ""), "step_at": step_at, "created": created,
         "provider": (f or {}).get("provider") or providers.infer_provider_from_model((f or {}).get("model") or d.get("model") or ""),
         "model": _short_model((f or {}).get("model") or d.get("model") or ""), "effort": d.get("effort") or "",
         "usd": round(usd, 4) if usd else None, "turn_usd": round(turn_usd, 4) if turn_usd else None, "w": got.get("w"),
         "eur": _round4(eur_now(f, got, usd)), "turn_eur": _round4(eur_now(f, got, turn_usd)),
         "worked_s": worked_s(rec, now) if rec else None, "wall_s": round(now - created) if created else None,
         "estimate": d.get("estimate"), "estimate_p80": d.get("estimate_p80"),
         "queued": (f or {}).get("queued") or 0, "url": (rec or {}).get("url") or "",
         "brief": _first_line(_brief_goal(d.get("brief")), 240) if d.get("brief") else "",
         "ticks": [round(t) for t in dg.get("ticks") or [] if t >= since],
         "strip": strip_of(rec, now, since) if rec else _spans_strip(dg, (f or {}).get("busy"), now, since),
         "touched": (f or {}).get("touched") or (rec or {}).get("changed") or created or 0,
         "kids": [], "runs": [], "earlier": 0}
    if ghost:
        n["ticks"], n["brief"] = [], ""
    return n
def _brief_goal(brief):
    """The brief's first real line, past its title and the verbatim block."""
    lines = [ln.strip() for ln in str(brief or "").splitlines() if ln.strip()]
    for ln in lines:
        if ln.startswith("# "):
            return ln[2:]
    return lines[0] if lines else ""
def _short_model(m):
    m = re.sub(r"^claude-|\[[^\]]*\]$", "", str(m or ""))
    m = re.sub(r"-(\d)-(\d)(-\d{8})?$", r" \1.\2", m)
    return m
def _rank(n):
    """Who comes first among siblings: what needs the owner (The owner passed it, 03-11: "Agents leads with what needs you"), whatever is at work, what needs a look, what waits below, the rest."""
    s = n.get("sub") or {}
    return (-1 if s.get("need") else 0 if s.get("working") else 1 if s.get("attention") else 2 if n.get("state") in WAITED_ON or any(r.get("live") for r in n.get("runs") or ())
            else 3 if n.get("state") == "awaiting" else 4)
def build(sessions, records, runs=(), procs=(), now=None, costs=None, cap=None, week_pct=None):
    """The forest. `sessions`: {key: facts}; `records`: {child key: children.json record}; `runs`: run cards; `procs`: the
    process rows ops._others makes. Pure: every state rule is tested through this."""
    now = time.time() if now is None else now
    costs = costs or {}
    records = {k: {"child_key": k, **r} for k, r in records.items()}
    since = now - WINDOW_S
    nodes, earlier = {}, {}
    for key, rec in records.items():
        f = sessions.get(key)
        last = max([t for t in (rec.get("changed"), rec.get("last_progress"), rec.get("created")) if t] or [0])
        if f is None and last < since:
            earlier[rec.get("parent_key")] = earlier.get(rec.get("parent_key"), 0) + 1
            continue
        nodes[key] = _node(key, f, rec, now, since, costs)
    for key, f in sessions.items():
        if key in nodes:
            continue
        if f.get("turns") or f.get("busy") or f.get("starting"):
            nodes[key] = _node(key, f, None, now, since, costs)
    # a parent no longer in memory, and an empty pane that has workers: the tree still needs them
    for n in list(nodes.values()):
        p = n["parent"]
        while p and p not in nodes:
            rec = records.get(p)
            f = sessions.get(p)
            nodes[p] = _node(p, f, rec, now, since, costs)
            if not f and not rec:
                nodes[p].update(name=_gone_name(p), kind="pane", gone=True)
            p = nodes[p]["parent"]
    # subagents the CLI runs inside a session (its Agent tool): running, or ended inside the hour
    for key, f in sessions.items():
        for s in ((f.get("digest") or {}).get("subs") or []) if key in nodes else ():
            running = s["id"] in (f.get("spawns") or ())
            if not running and (s.get("ended") or s.get("created") or 0) < now - 3600:
                continue
            sub = f"{key}/{s['id']}"
            nodes[sub] = {"key": sub, "kind": "subagent", "name": s["name"], "project": f.get("project") or "", "parent": key,
                          "owner": key, "live": running, "sid": "", "step": s.get("step") or "", "step_at": s.get("step_at"),
                          "created": s.get("created"), "model": s.get("agent") or "", "effort": "", "usd": None, "w": None,
                          "worked_s": None, "wall_s": round((s.get("ended") or now) - s["created"]) if s.get("created") else None,
                          "estimate": None, "estimate_p80": None, "queued": 0, "url": "", "brief": "", "ticks": [],
                          "strip": [[s["created"], s.get("ended") or now, "working"]] if s.get("created") else [],
                          "touched": s.get("ended") or now, "kids": [], "runs": [], "earlier": 0,
                          "state": "working" if running else "ended", "word": "working" if running else "ended"}
    for key, n in earlier.items():
        if key in nodes:
            nodes[key]["earlier"] = n
    # parents that loop back (A->B->A in a damaged registry): the node the loop closes on heads its tree, else all vanish
    for key, n in nodes.items():
        path, p = {key}, n.get("parent")
        while p in nodes and p not in path:
            path.add(p)
            p = nodes[p].get("parent")
        if p == key:
            n["parent"] = None
    roots = []
    for key, n in nodes.items():
        p = n.get("parent")
        (nodes[p]["kids"] if p in nodes else roots).append(n)
    stray = _attach_runs(nodes, sessions, records, runs, now)
    groups = _attach_procs(nodes, roots, sessions, procs, now)
    # a live run nobody here started still uses the machine; a finished one has no reason to be on this page
    stray = [r for r in stray if r["live"] or r["off"]]
    seen = set()
    on_ledger = {x["key"] for x in signoff.items(records)}       # his ledger's own rows: a row he put off for later, or took up himself, is awaiting here but not on it
    def settle(n):
        """Post-order: a node's state needs how many below it are working."""
        if n["key"] in seen:              # a cycle in a damaged registry must not hang the page
            return
        seen.add(n["key"])
        for k in n["kids"]:
            settle(k)
        n["kids"].sort(key=lambda k: (_rank(k), k.get("created") or 0))
        below = (sum(1 for k in n["kids"] if k.get("state") in WAITED_ON or k.get("waited"))
                 + sum(1 for r in n["runs"] if r.get("live")))
        if "state" not in n:
            f, rec = sessions.get(n["key"]), records.get(n["key"])
            if n.get("gone"):
                n["state"], n["word"] = ("child", f"waiting on {below} below") if below else ("idle", "closed")
            else:
                n["state"], n["word"] = classify(f, rec, now, below, records, n["runs"])
        if n["state"] == "dead" and "dead_at" not in n:
            f, rec = sessions.get(n["key"]) or {}, records.get(n["key"]) or {}
            death = f.get("death") if isinstance(f.get("death"), dict) else {}
            n["dead_at"] = death.get("t") or rec.get("changed")
        sub = {"usd": n.get("usd") or 0, "eur": n.get("eur") or 0, "w": n.get("w") or 0, "agents": 0 if n["kind"] in ("process", "family", "group") else 1,
               "working": 0, "attention": 0, "need": 0}
        if n["state"] == "awaiting" and n["key"] not in on_ledger:
            n["off_ledger"] = True        # the tree's "N awaiting" chip counts the rest only, as the header does (the chip stops counting what he put off)
            d = (records.get(n["key"]) or {}).get("delegate") or {}
            n["word"] = "put off" if brief_schema.put_off(d) else "with you"      # not "awaiting sign-off": it is not on his ledger ("yes", put-off rows read "put off" in plain ink)
        if n["state"] == "ended" and n["word"] in ("reported", "ended") and _holding((records.get(n["key"]) or {}).get("delegate") or {}, now):
            n["holding"], n["word"] = True, HOLDING
        if n["state"] == "ended" and n["word"] in ("reported", "ended") and not n.get("holding") and _reviewing((records.get(n["key"]) or {}).get("delegate") or {}):
            n["reviewing"], n["word"] = True, REVIEWING     # The owner, todo mwh12oojn1j: still part of working, so the Agents pill keeps it, with its own icon
        n["need"] = n.get("word") == "waiting for permission"     # only live permission asks (sign-off ledger retired 08-12)
        sub["need"] += int(n["need"])
        if n["state"] in WORKING:
            sub["working"] += 1
        n["old"] = n["state"] == "dead" and now - (n.get("dead_at") or 0) > DEAD_LOUD_S
        if n["state"] in ATTENTION and not n["old"]:
            sub["attention"] += 1
        for k in n["kids"]:
            for field in sub:
                sub[field] += k["sub"][field]
        sub["usd"] = round(sub["usd"], 4)
        sub["eur"] = round(sub["eur"], 4)
        n["sub"] = sub

    for r in roots:
        settle(r)
    roots.sort(key=lambda r: (_rank(r), -(r.get("created") or 0)))
    if stray:
        group = _group("runs", "Runs no agent here started", now)
        group["runs"] = stray
        groups.insert(0, group)
    for group in groups:
        settle(group)
        group["word"] = str(len(group["kids"]) + len(group["runs"]))
    roots.extend(groups)
    counts = {}
    def count(n):
        if n["kind"] not in ("group", "family") and not n.get("old"):
            counts[n["state"]] = counts.get(n["state"], 0) + 1
        for k in n["kids"]:
            count(k)

    for r in roots:
        count(r)
    # Sign-off ledger retired (08-12): only live permission prompts count as needing the owner.
    counts.pop("awaiting", None)
    known = [r["sub"]["usd"] for r in roots]
    perms = [0]
    def asking(n):
        perms[0] += int(n.get("word") == "waiting for permission")
        for k in n["kids"]:
            asking(k)

    for r in roots:
        asking(r)
    need = {"signoff": 0, "back": 0, "permission": perms[0]}
    need["total"] = perms[0]
    ws = _weekly_spend(records, now=now)
    own_m, dept_m = ws["own"], ws["dept"]
    for n in nodes.values():
        k = n["key"]
        pw = own_m.get(k)
        if pw is None and cap and n.get("w"):
            pw = round(100.0 * float(n["w"]) / float(cap), 2)
        n["pct_week"] = round(pw, 1) if pw else 0.0
        dp = dept_m.get(k)
        if dp is None and cap and (n.get("sub") or {}).get("w"):
            dp = round(100.0 * float(n["sub"]["w"]) / float(cap), 2)
        n["dept_pct_week"] = round(max(dp or 0.0, n["pct_week"]), 1)
        n["kids_pct_week"] = round(max(0.0, n["dept_pct_week"] - n["pct_week"]), 1)
    depts = []
    for r in roots:
        if r.get("kind") in ("group", "family") or r.get("ghost"):
            continue
        dp = r.get("dept_pct_week") or 0.0
        if dp >= 0.1:
            depts.append({"key": r["key"], "name": r["name"], "project": r.get("project") or "workspace",
                          "pct_week": dp, "self_pct_week": r.get("pct_week") or 0.0, "kids_pct_week": r.get("kids_pct_week") or 0.0})
    depts.sort(key=lambda x: -x["pct_week"])
    return {"now": now, "since": since, "roots": roots, "counts": counts, "need_you": need, "total_usd": round(sum(known), 2),
            "total_eur": round(sum(r["sub"]["eur"] for r in roots), 2),
            "week_pct": week_pct, "gemini_week_pct": ws["week_pct"], "depts": depts[:12], "cap": cap}
def _gone_name(key):
    try:
        m = C._meta(key)
        return _plain(m.get("name") or m.get("title")) or key
    except Exception:              # noqa: BLE001 - only a label
        return key
def _same(a, b):
    return bool(a and b) and (a == b or (len(b) >= 8 and a.startswith(b)) or (len(a) >= 8 and b.startswith(a)))
def _attach_runs(nodes, sessions, records, cards, now):
    """Each run under the agent that started it: its session id, or the nearest visible agent above that one.
    Returns the runs with no such agent: a cron job, a terminal, a session long gone."""
    by_sid = {}
    for key, n in nodes.items():
        for s in (n.get("sid"), (sessions.get(key) or {}).get("sid"), (records.get(key) or {}).get("child_sid")):
            if s:
                by_sid[s] = key
    by_child = {}
    for key, r in records.items():
        if r.get("child_sid"):
            by_child[r["child_sid"]] = key
    stray = []
    for c in cards:
        sid = str(c.get("sid") or "")
        owner = by_sid.get(sid) or next((k for s, k in by_sid.items() if _same(s, sid)), None) if sid else None
        if not owner and sid:
            up = next((k for s, k in by_child.items() if _same(s, sid)), None)
            for _ in range(16):
                if not up or up in nodes:
                    break
                up = (records.get(up) or {}).get("parent_key")
            owner = up if up in nodes else None
        if owner:
            nodes[owner]["runs"].append(_run_row(c, now))
        else:
            stray.append(_run_row(c, now))
    return stray
def _run_row(c, now):
    state = c.get("state") or ("done" if c.get("finished") else "")
    outcome = c.get("outcome")
    live = state in ("running", "reporting", "queued")
    updated = c.get("updated") or now
    started = c.get("started") or (updated - c["elapsed_s"] if c.get("elapsed_s") else updated)
    return {"run": c.get("run"), "name": c.get("name") or c.get("title") or c.get("run"), "title": c.get("title") or "",
            "state": state, "outcome": outcome, "live": live, "off": state in ("stale", "unverified", "disconnected", "exited"), "done": c.get("done"), "total": c.get("total"),
            "detail": _plain_detail(c.get("detail") or c.get("reason")), "elapsed_s": c.get("elapsed_s"),
            "eta_s": c.get("eta_s"), "job": c.get("slurm_job"), "started": started, "updated": updated,
            "project": c.get("project") or ""}
def _plain_detail(detail):
    """A run's status line in words. Some scripts report a JSON dump or a Python dict; one level of it reads as counts."""
    line = _first_line(detail, 400)
    if "{" not in line:
        return line[:160]
    try:
        got = json.loads(line)
    except ValueError:
        return re.sub(r"[{}'\"]", "", line)[:160]
    if not isinstance(got, dict):
        return line[:160]
    sums = {}
    for k, v in got.items():
        for kk, vv in (v.items() if isinstance(v, dict) else ((k, v),)):
            sums[kk] = sums[kk] + vv if isinstance(vv, (int, float)) and isinstance(sums.get(kk), (int, float)) else vv
    return ", ".join(f"{v} {k}" for k, v in sums.items())[:160]
def _attach_procs(nodes, roots, sessions, procs, now):
    """Headless CLIs and other agent processes: alive, which says nothing about working, so they count apart. One an agent here
    started hangs under it (its pid chain, or the WB_AGENT_KEY it or its launcher carries). The rest share a group that says so:
    headless open, terminals and other checkouts shut. A script's many calls are one row."""
    by_pid = {}
    for key, f in sessions.items():
        for pid in f.get("pids") or ():
            by_pid[pid] = key
    groups, families = {}, {}
    for p in procs:
        kind, label, unit = p.get("kind"), p.get("label") or p.get("unit") or f"pid {p.get('pid')}", p.get("unit") or ""
        n = _group(f"pid:{p.get('pid')}", label, now)
        n.update(kind="process", sid=p.get("sid") or "", step=" · ".join(x for x in (p.get("where"), unit if unit != label else "") if x),
                 created=p.get("started"), model=_short_model(p.get("model") or ""), effort=p.get("effort") or "", wall_s=p.get("age_s"),
                 brief=" · ".join(str(x) for x in (f"pid {p.get('pid')}", p.get("cwd"), p.get("launcher")) if x),
                 strip=[[p["started"], now, "alive"]] if p.get("started") else [], state="process", word=kind or "process")
        stale = (p.get("age_s") or 0) >= PROC_STALE_S
        n["stale"] = stale
        n["waited"] = kind == "headless" and not stale         # a terminal, or a call hung for an hour, is nothing to wait on
        if stale:
            n["word"] = f"stale · {_dur(p.get('age_s'))}"
        host = next((k for k in (p.get("owner"), by_pid.get(p.get("via"))) if k and k in nodes), None)
        if host:
            where = nodes[host]
        else:
            which = ("headless", "Headless, no owner found") if kind == "headless" else ("processes", "Other agent processes, no owner found")
            if p.get("owner"):
                n["brief"] += f" · started by {p['owner']}, no longer listed"
            if which[0] not in groups:
                groups[which[0]] = _group(which[0], which[1], now)
            where = groups[which[0]]
        script = p.get("launcher") if kind == "headless" else None
        if not script:
            where["kids"].append(n)
            continue
        fam = families.get((where["key"], script))
        if not fam:
            fam = families[(where["key"], script)] = _group(f"{where['key']}/{script}", script, now)
            fam.update(kind="family", state="process", model=n["model"], effort=n["effort"])
            where["kids"].append(fam)
        fam["kids"].append(n)
        fam["created"] = min(x for x in (fam["created"], n["created"]) if x) if n["created"] or fam["created"] else None
        fam["wall_s"] = max(fam["wall_s"] or 0, n["wall_s"] or 0)
        fam["word"] = f"{len(fam['kids'])} headless"
        fam["waited"] = any(k.get("waited") for k in fam["kids"])
        fam["stale"] = all(k.get("stale") for k in fam["kids"])
        fam["strip"] = [[fam["created"], now, "alive"]] if fam["created"] else []
    return list(groups.values())
def _group(key, name, now=None):
    return {"key": key, "kind": "group", "name": name, "project": "", "parent": None, "live": True, "sid": "", "step": "",
            "step_at": None, "created": None, "model": "", "effort": "", "usd": None, "w": None, "worked_s": None, "wall_s": None,
            "estimate": None, "estimate_p80": None, "queued": 0, "url": "", "brief": "", "ticks": [], "strip": [],
            "touched": now or time.time(), "kids": [], "runs": [], "earlier": 0, "state": "idle", "word": ""}

# ── reading the live server ──────────────────────────────────────────────
def facts_of(s):
    """A session's facts for build(). The digest is redone only when its stream moved."""
    with s.lock:
        total = s.total
        with _LOCK: hit = _DIGESTS.get(s.key)
        if hit and hit[0] == total:
            dg = hit[1]
        else:
            dg = digest(list(s.events))
            with _LOCK:
                if len(_DIGESTS) >= 512: _DIGESTS.pop(next(iter(_DIGESTS)))
                _DIGESTS[s.key] = (total, dg)
        spawns = set(getattr(s, "_spawns", ()) or ()) | set(getattr(s, "_bg_spawns", ()) or ())
    p = s.proc
    uses_native = providers.get_adapter(s.provider).caps.uses_native_snapshot
    native_cost = None
    if uses_native:
        try:
            native_cost = s.snapshot().get("cost")
        except Exception:          # noqa: BLE001 - a provider's snapshot must not take the page down
            native_cost = None
    pids = [x for x in (getattr(p, "pid", None), getattr(p, "cli_pid", None)) if x]
    return {"key": s.key, "name": s.name, "title": s.title, "project": s.pid, "sid": s.sid, "provider": s.provider,
            "model": s.live_model or s.model, "busy": s.busy, "alive": bool(p and p.poll() is None),
            "hibernated": s.hibernated, "starting": getattr(s, "starting", False), "death": getattr(s, "death", None),
            "limit": getattr(s, "limit", None), "perms": len(s.perms), "queued": len(s.pending), "turns": s.turns,
            "created": s.created, "touched": s.touched, "ghost": getattr(s, "ghost", False),
            "started_turn": s.started_turn if s.busy else None, "pids": pids, "spawns": spawns, "digest": dg,
            "cost": native_cost if uses_native else s.cost}
def _read_cards(now):
    try:
        from panes import runs
        d = runs.shared_state(now)
    except Exception:              # noqa: BLE001 - runs are a part of the page, not the page
        return []
    cards = [c for c in d.get("active") or []]
    cards += [c for c in d.get("recent") or [] if (c.get("age") or 0) <= RUN_DONE_KEEP_S]
    return cards

_PROCS = {"at": 0.0, "rows": []}     # the last scan a page asked for; a pure cache
def _read_procs(scan=True):
    """`scan`: only the Agents page starts the machine-wide process scan. An agent pane's strip never shows a process, and every
    open pane polls it, so it takes what the page read lately and otherwise nothing."""
    if not scan:
        return _PROCS["rows"] if time.time() - _PROCS["at"] < 30 else []
    try:
        import panes.agent as agent
        from panes import ops
        rows = (ops._others(agent, time.time()) or {}).get("rows") or []
    except Exception:              # noqa: BLE001
        return []
    rows = [dict(r, owner=r.get("agent_key") or "") for r in rows if r.get("kind") in ("headless", "terminal", "elsewhere") and _alive(r)]
    _PROCS.update(at=time.time(), rows=rows)
    return rows
def _alive(r):
    """The scan is up to half a minute old and a batch's one-shot calls live about that long: a row whose process has ended is
    not a process running now."""
    import psutil
    try:
        return not r.get("started") or abs(psutil.Process(r["pid"]).create_time() - r["started"]) < 2
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:           # another user's, or refused: it is there
        return True
def _read_costs(sids):
    """The last figures, and ask the background pass for the ones not read lately."""
    now = time.time()
    with _LOCK:
        for s in sids:
            if s: _COST_WANT[s] = now
        out = dict(_COST)
    once(globals(), "_swarm_costs", lambda: threading.Thread(target=_cost_loop, daemon=True, name="swarm-costs").start())
    return out
def _cost_of(sid, by_sid=None):
    """Dollars and meter weight from a session's transcripts, its subagents' too; parse() reads only what is new. `tail` keeps the
    latest calls, for the turn still running. `by_sid`: C._by_sid(), built once by the pass that asks for many sessions."""
    usd, w, calls, money = 0.0, 0.0, [], 0.0
    parsed = [(p, C.parse(p)) for paths in C.transcripts({sid}, by_sid).values() for p in paths]
    # 20-11 (bottleneck doctor): re-summing every call of every open session each 20 s took 12 % of a server core. parse() hands
    # back the same list while a file is unchanged, so an unchanged session keeps its sums.
    sig = tuple((p, id(items), len(items)) for p, items in parsed)
    last = _COST_SIG.get(sid)
    if last and last[0] == sig:
        return dict(last[1], at=time.time())
    for _p, items in parsed:
        for it in items:
            if it.get("kind") == "call" and it.get("row"):
                one = Q.cost(it["row"], it.get("model"))
                usd += one
                money += R.eur_tokens(it["row"], it.get("model"), it.get("t"))
                w += Q._weighted(it["row"])
                calls.append((it.get("t") or 0, one))
    got = {"usd": round(usd, 4), "eur": round(money, 4), "w": round(w), "at": time.time(), "tail": sorted(calls)[-COST_TAIL:]}
    if len(_COST_SIG) >= 512: _COST_SIG.pop(next(iter(_COST_SIG)))
    _COST_SIG[sid] = (sig, got)
    return got

_COST_SIG = {}            # sid -> (signature of its parsed transcripts, the sums they gave)
def _cost_pass():
    now = time.time()
    by_sid = None
    with _LOCK: wanted = list(_COST_WANT.items())
    for sid, asked in wanted:
        if now - asked > 120:
            with _LOCK: _COST_WANT.pop(sid, None); _COST.pop(sid, None)
            _COST_SIG.pop(sid, None)
            continue
        with _LOCK: last_at = (_COST.get(sid) or {}).get("at", 0)
        if now - last_at < 20: continue
        try:
            # 02-12: transcripts() built quota's whole sid index (6,667 files) for each session: 97 % of a pass, ~420 ms for 120 sessions.
            by_sid = C._by_sid() if by_sid is None else by_sid
            got = _cost_of(sid, by_sid)
            with _LOCK:
                if len(_COST) >= 512 and sid not in _COST: _COST.pop(next(iter(_COST)))
                _COST[sid] = got
        except Exception:          # noqa: BLE001 - a bad transcript leaves the session's own figure
            continue
def _cost_loop():
    while True:
        time.sleep(3)
        try:
            _cost_pass()
        except Exception:          # noqa: BLE001 - the loop outlives a bad pass
            pass
def _week_cap():
    try:
        return C.week_cap()[0]
    except Exception:              # noqa: BLE001
        return None
def _week_pct(now):
    """The official weekly meter as the header reads it, from what quota already holds: a page poll never asks the endpoint."""
    try:
        got = Q._simple((Q._lim.get("data") or {}).get("week") or {}, now)
    except Exception:              # noqa: BLE001 - a meter is a part of the page, not the page
        return None
    return got.get("pct") if got else None
def snapshot(now=None, scan=True):
    import panes.agent as agent
    now = time.time() if now is None else now
    if agent.DISABLED:
        return {"now": now, "roots": [], "counts": {}, "disabled": agent.DISABLED}
    with agent._SLOCK: sess_snap = list(agent._SESSIONS.items())
    sessions = {}
    for k, s in sess_snap:
        try: sessions[k] = facts_of(s)
        except Exception: continue          # noqa: BLE001 - one bad session must not blank the tree
    mon = agent._children()
    sess_map = dict(sess_snap)
    for k, f in sessions.items():
        f["jobs"] = _jobs_reader(k, sess_map.get(k), now)
    with mon.lock:
        records = {k: {f: r.get(f) for f in ("parent_key", "child_sid", "project", "status", "created", "changed", "last_progress",
                                             "cancelled", "last_text", "url", "stall_seconds", "delegate", "active_s", "active_from",
                                             "events")}
                   for k, r in mon.records.items()}
    cost_sids = [f["sid"] for f in sessions.values()] + [r["child_sid"] for r in records.values()
                                                         if (r.get("changed") or 0) > now - WINDOW_S]
    d = build(sessions, records, runs=_read_cards(now), procs=_read_procs(scan), now=now, costs=_read_costs(cost_sids), cap=_week_cap(), week_pct=_week_pct(now))
    d["external"] = _read_external(now)
    d["machine"] = core.HOST["name"]
    return swarm_sentence.attach(d)

_JOBS = keep(globals(), "_JOBS", dict)       # key -> (read at, jobs): the process scan is heavy, a row asks at most every 30 s
def _jobs_reader(key, session, now):
    """What `classify` calls when a worker would read stalled or ended: the jobs it started and left running (panes/leases.Live.find: its processes, report() cards and Slurm jobs)."""
    def read():
        with _LOCK: hit = _JOBS.get(key)
        if hit and now - hit[0] < 30: return hit[1]
        try:
            from panes import leases
            jobs = leases.Live().find({"child_key": key}, session)
        except Exception:          # noqa: BLE001 - only a label; no jobs read means the old state
            jobs = []
        with _LOCK:
            if len(_JOBS) >= 512 and key not in _JOBS: _JOBS.pop(next(iter(_JOBS)))
            _JOBS[key] = (now, jobs)
        return jobs
    return read
def _bare(n):
    """A node without its time axis: every open agent pane polls this, and the strip draws no bars."""
    return {**n, "ticks": [], "strip": [], "brief": "", "kids": [_bare(k) for k in n["kids"]]}
def scoped(data, key, everyone=False):
    """One pane and everything under it, for its workers strip (static/swarmtree.js Strip). None when it is not in the forest.
    `everyone`, asked of Home only (panes/homepane.py): the same top with the other orchestrators beside its own workers."""
    stack, seen = list(data.get("roots") or []), set()
    while stack:
        n = stack.pop()
        if n["key"] == key:
            return {"now": data["now"], "top": _everyone(_bare(n), data) if everyone else _bare(n)}
        if n["key"] not in seen:
            seen.add(n["key"])
            stack.extend(n["kids"])
    return {"now": data.get("now"), "top": None}
def _everyone(top, data):
    """Home's picture: `top` is Home with its own workers, and its kids gain one `orch` node for every other front pane the owner talks to,
    each with the workers under it (1-hop delegation). A ghost chat stays out."""
    def clean(n):
        return {**n, "kids": [clean(k) for k in n["kids"]]}

    top = clean(top)
    orch = []
    for r in data.get("roots") or []:
        if r["key"] == top["key"] or r.get("kind") != "pane" or r.get("old") or r.get("ghost") or r.get("name") == "Ghost chat":
            continue
        orch.append(clean(_bare(r)))
    top["kids"] = top["kids"] + [{**o, "orch": True} for o in orch]
    top["everyone"] = True
    return top

_SNAP = keep(globals(), "_SNAP", dict)       # the stale-while-revalidate entries for the full and the lite tree
def _built(which, data):
    with _LOCK:
        if which == "full":
            _SHARED.update(at=time.time(), data=data)
        else:
            _SHARED.update(lite_at=time.time(), lite=data)
    return data
def _tree(q):
    now = time.time()
    root = (q.get("root") or [None])[0]
    if (q.get("words") or [None])[0]:         # the Agents page itself is on screen: the rows get their sentences (panes/swarm_sentence.py)
        swarm_sentence.want(lambda: _SHARED.get("data"), now)
    # v2 wave 5 (24-11, click lag): a poll never waits on a rebuild once there is an answer; the old one is served and one
    # daemon thread rebuilds it (panes/_swr.py). Before, every tree poll queued on _LOCK behind the one rebuilding.
    if _SHARED["data"] is not None and now - _SHARED["at"] < FRESH_S:
        data = _SHARED["data"]
    elif root and _SHARED.get("lite") is not None and now - _SHARED.get("lite_at", 0) < FRESH_S:
        data = _SHARED["lite"]
    elif root:
        data, _ = _swr.serve(_SNAP, "lite", FRESH_S, lambda: _built("lite", snapshot(time.time(), scan=False)))
    else:
        data, _ = _swr.serve(_SNAP, "full", FRESH_S, lambda: _built("full", snapshot(time.time())))
    if data is None:     # the first build (just after a restart) outlasted _swr's wait: every caller keeps its last picture on `error`
        return {"error": "the agent tree is still being built", "now": now}
    if not root and (q.get("all") or [""])[0] == "1":
        orch = [{**r, "orch": True} for r in (data.get("roots") or [])
                if r.get("kind") == "pane" and not r.get("old") and not r.get("ghost") and r.get("name") != "Ghost chat"]
        top = {"key": "__global__", "name": "All agents", "kind": "pane", "everyone": True, "state": "idle", "kids": orch, "runs": []}
        return {**data, "top": top}
    return scoped(data, root, everyone=False) if root else data

_EXT_CACHE = keep(globals(), "_EXT_CACHE", dict)
_WK_CACHE = keep(globals(), "_WK_CACHE", dict)
def _weekly_spend(records=None, now=None):
    """Mtime-cached % of the active weekly meter spent by each pane_key and rolled up per root dept."""
    now = time.time() if now is None else float(now)
    own, dept, wk_pct = {}, {}, None
    try:
        from . import gemini_usage as GU
        wk = (GU.bar(GU.quota(force=False, wait=False), now=now) or {}).get("week") or {}
        wk_pct = float(wk["used_pct"]) if wk.get("used_pct") is not None else None
        wk_start = float(wk.get("resets_at") or (now + 7 * 86400)) - 7 * 86400
        try:
            st = GU.LEDGER.stat()
            sig = (str(GU.LEDGER), st.st_mtime_ns, st.st_size, int(wk_start // 60), round(wk_pct or 0, 2))
        except OSError:
            sig = None
        hit = _WK_CACHE.get("gem")
        if hit and hit[0] == sig:
            by_key, total = hit[1], hit[2]
        else:
            by_key, total = {}, 0.0
            for r in GU._load():
                w = float(r.get("weighted") or 0)
                if float(r.get("t") or 0) < wk_start or w <= 0: continue
                k = r.get("pane_key") or ""
                if k: by_key[k] = by_key.get(k, 0.0) + w
                total += w
            _WK_CACHE["gem"] = (sig, by_key, total)
        if total > 0 and wk_pct:
            own = {k: round(w / total * wk_pct, 2) for k, w in by_key.items()}
    except Exception: pass
    if records is None:
        try:
            import panes.agent as _ag
            mon = _ag._children()
            with mon.lock: records = {k: {"parent_key": r.get("parent_key")} for k, r in mon.records.items()}
        except Exception: records = {}
    p_of = {ck: r.get("parent_key") for ck, r in (records or {}).items() if isinstance(r, dict) and r.get("parent_key")}
    for k, pct in own.items():
        cur, seen = k, set()
        while cur and cur not in seen:
            seen.add(cur); dept[cur] = round(dept.get(cur, 0.0) + pct, 2); cur = p_of.get(cur)
    return {"own": own, "dept": dept, "week_pct": round(wk_pct, 1) if wk_pct is not None else None}
def weekly_spend_for(key, now=None):
    """O(1) cached weekly % spend for one chat key and its dept (self + all descendants)."""
    ws = _weekly_spend(now=now)
    own = round(ws["own"].get(key, 0.0), 1)
    dept = round(max(ws["dept"].get(key, 0.0), own), 1)
    return {"pct_week": own, "dept_pct_week": dept, "kids_pct_week": round(max(0.0, dept - own), 1), "meter_week_pct": ws["week_pct"]}
def _swarm_prefix(name):
    toks = [t for t in re.split(r"[-_\s]+", str(name or "").strip().lower()) if t]
    return "-".join(toks[:2]) if len(toks) >= 2 and len("-".join(toks[:2])) >= 4 else ""
def _read_jsonl_cached(cache_key, path, parse_fn):
    try: st = path.stat(); sig = (str(path), st.st_mtime_ns, st.st_size)
    except OSError: _EXT_CACHE[cache_key] = (None, {}); return {}
    hit = _EXT_CACHE.get(cache_key)
    if hit and hit[0] == sig: return hit[1]
    val = parse_fn(); _EXT_CACHE[cache_key] = (sig, val); return val
def _read_external(now=None):
    """Mtime-cached active cloud runs, laptop runs, and memqueue-queued workers (<1 ms)."""
    now = time.time() if now is None else float(now)
    cloud_active, cloud_recent, laptop_active, queued = [], [], [], []
    try:
        import cloudrun
        for r in _read_jsonl_cached("cloud", cloudrun.RUNS, cloudrun.runs).values():
            st, t0 = str(r.get("state") or ""), float(r.get("t") or 0)
            last_t = max(t0, float(r.get("waiter_t") or 0))
            if st == "running" and (not last_t or now - last_t <= cloudrun.LOST_S): cloud_active.append(r)
            elif st in ("done", "merged"):
                td = float(r.get("t_done") or r.get("t_merged") or t0 or 0)
                if td and now - td <= 1800: cloud_recent.append(r)
    except Exception: pass
    try:
        from . import memqueue, parked
        pdir = parked.root()
        try: psig = (str(pdir), pdir.stat().st_mtime_ns)
        except OSError: psig = None
        hit = _EXT_CACHE.get("queued")
        if hit and hit[0] == psig and now - hit[2] < 3.0: queued = hit[1]
        else: queued = list(memqueue.waiting()); _EXT_CACHE["queued"] = (psig, queued, now)
    except Exception: pass
    try:
        import laptoprun
        for r in _read_jsonl_cached("laptop", laptoprun.RUNS, laptoprun.runs).values():
            if r.get("state") in ("running", "starting", "copying") and now - float(r.get("t") or 0) <= 7200: laptop_active.append(r)
    except Exception: pass
    return {"cloud": cloud_active, "cloud_recent": cloud_recent, "queued": queued, "laptop": laptop_active}
def _global_row(n, parent_key="", now=None, finished=False):
    now = time.time() if now is None else float(now)
    prov = str(n.get("provider") or providers.infer_provider_from_model(n.get("model") or ""))
    ad = providers.get_adapter(prov)
    worked = n.get("worked_s")
    if worked is None:
        base_t = n.get("step_at") or n.get("touched") or n.get("created")
        worked = max(0, int(now - float(base_t))) if base_t else 0
    is_w, key, proj = n.get("kind") == "worker", n.get("key") or "", n.get("project") or "workspace"
    st = "review" if n.get("reviewing") else (n.get("state") or "idle")
    return {"key": key, "parent_key": parent_key, "name": n.get("name") or key or "untitled", "project": proj,
            "provider": ad.name, "provider_label": ad.display_name, "model": n.get("model") or "",
            "model_label": ad.short_model_label(n.get("model") or ""), "state": st, "word": n.get("word") or st,
            "lane": "local", "elapsed_s": int(worked or 0), "step": str(n.get("step") or n.get("sentence") or "")[:140],
            "url": n.get("url") or f"/#{proj}/agent?ch={key}", "is_worker": is_w, "finished": bool(finished),
            "pct_week": round(float(n.get("pct_week") or 0.0), 1),
            "dept_pct_week": round(float(n.get("dept_pct_week") or n.get("pct_week") or 0.0), 1),
            "kids_pct_week": round(float(n.get("kids_pct_week") or 0.0), 1),
            "cancel_kind": "worker" if (is_w and not finished) else "", "cancel_id": key if (is_w and not finished) else ""}
def _ext_cloud_row(r, parent_key, now, finished=False):
    ad = providers.get_adapter("anthropic")
    mdl = str(r.get("model") or "opus")
    ml = ad.short_model_label(mdl) or mdl.title()
    t0, td, st = float(r.get("t") or now), float(r.get("t_done") or r.get("t_merged") or now), str(r.get("state") or "running")
    step = f"Cloud run {st} · {r.get('branch') or r.get('run')}" if finished else f"Running on Claude Cloud ({ml}) · {r.get('branch') or r.get('run')}"
    return {"key": "cloud:" + str(r.get("run") or ""), "parent_key": parent_key, "name": r.get("name") or r.get("run") or "cloud run",
            "project": r.get("project") or "workspace", "provider": "anthropic", "provider_label": "Claude Cloud", "model": mdl, "model_label": ml,
            "state": "done" if finished else "cloud", "word": st if finished else "Claude Cloud", "lane": "cloud",
            "elapsed_s": max(0, int((td if finished else now) - t0)), "step": step[:140],
            "url": f"/#{r.get('project') or 'workspace'}/agent?ch={parent_key}" if parent_key else "", "ext_url": r.get("url") or "",
            "is_worker": True, "finished": bool(finished), "cancel_kind": "" if finished else "cloud", "cancel_id": "" if finished else str(r.get("run") or "")}
def _ext_queued_row(item, pos, now):
    mdl = str((item.get("job") or {}).get("model") or "")
    ad = providers.get_adapter(providers.infer_provider_from_model(mdl) if mdl else "google")
    pkey, proj = str(item.get("parent") or ""), str(item.get("project") or "workspace")
    return {"key": "queued:" + str(item.get("id") or ""), "parent_key": pkey, "name": item.get("name") or item.get("id") or "queued worker",
            "project": proj, "provider": ad.name, "provider_label": ad.display_name, "model": mdl,
            "model_label": ad.short_model_label(mdl) if mdl else "Auto", "state": "queued", "word": f"queued #{pos} (RAM)",
            "lane": "queued", "queue_pos": pos, "elapsed_s": max(0, int(now - float(item.get("created") or now))),
            "step": f"Waiting in RAM queue (#{pos}) · starts automatically when a slot opens",
            "url": f"/#{proj}/agent?ch={pkey}" if pkey else "", "is_worker": True, "cancel_kind": "queued", "cancel_id": str(item.get("id") or "")}
def _ext_laptop_row(r, now):
    mdl = str(r.get("model") or "sonnet")
    ad = providers.get_adapter(providers.infer_provider_from_model(mdl))
    pkey, proj = str(r.get("parent") or ""), str(r.get("project") or "workspace")
    return {"key": "laptop:" + str(r.get("run") or ""), "parent_key": pkey, "name": r.get("name") or r.get("run") or "laptop run",
            "project": proj, "provider": ad.name, "provider_label": ad.display_name, "model": mdl,
            "model_label": ad.short_model_label(mdl) or mdl.title(), "state": "working", "word": "laptop", "lane": "laptop",
            "elapsed_s": max(0, int(now - float(r.get("t") or now))), "step": f"Running on laptop · {r.get('branch') or r.get('run')}"[:140],
            "url": f"/#{proj}/agent?ch={pkey}" if pkey else "", "is_worker": True, "cancel_kind": "", "cancel_id": ""}
def _is_active_node(n):
    if not isinstance(n, dict) or n.get("kind") in ("process", "family") or n.get("ghost") or n.get("old"):
        return False
    if n.get("state") in WAITED_ON or n.get("reviewing"):
        return True
    return any(r.get("state") in ("running", "reporting") for r in (n.get("runs") or []))
def _node_ts(n): return float(n.get("step_at") or n.get("touched") or n.get("created") or 0)
def global_agents(now=None):
    """Truthful global fleet (active, cloud, laptop, queued, idle & recent) across ALL tabs & providers."""
    now = time.time() if now is None else float(now)
    data = _SHARED.get("data")
    if data is None or now - float(_SHARED.get("at") or 0) > FRESH_S * 3:
        data, _ = _swr.serve(_SNAP, "full", FRESH_S, lambda: _built("full", snapshot(now)))
    if data is None: data = snapshot(now, scan=False)
    ext = data.get("external") if isinstance(data.get("external"), dict) else {}
    groups_by_key, standalone, idle_by_key = {}, [], {}
    working_keys, worker_keys, root_by_key, prefix_parent, past_by_root = set(), set(), {}, {}, {}
    for r in (data.get("roots") or []):
        if r.get("kind") not in ("pane", "worker") or r.get("old") or r.get("ghost") or r.get("name") == "Ghost chat": continue
        rk = r.get("key") or ""
        if rk: root_by_key[rk] = r
        active_kids, past_kids = [], []
        def _collect(node, pkey):
            for k in (node.get("kids") or []):
                pf = _swarm_prefix(k.get("name"))
                if pf and pkey: prefix_parent.setdefault(pf, pkey)
                if _is_active_node(k):
                    active_kids.append(_global_row(k, parent_key=pkey, now=now))
                    working_keys.add(k.get("key") or "")
                    if k.get("kind") == "worker": worker_keys.add(k.get("key") or "")
                elif k.get("kind") in ("worker", "pane") and not k.get("ghost") and not k.get("old"):
                    past_kids.append((_node_ts(k), _global_row(k, parent_key=pkey, now=now, finished=True)))
                _collect(k, k.get("key") or pkey)
        _collect(r, rk)
        past_sorted = [row for _, row in sorted(past_kids, key=lambda x: x[0], reverse=True)]
        if rk: past_by_root[rk] = past_sorted
        root_active = _is_active_node(r)
        if root_active:
            working_keys.add(rk)
            if r.get("kind") == "worker": worker_keys.add(rk)
        if root_active or active_kids:
            row = _global_row(r, now=now); row["past_workers"] = past_sorted
            if active_kids: row["workers"] = active_kids; groups_by_key[rk] = row
            else: standalone.append(row)
        else:
            row = _global_row(r, now=now, finished=False); row["past_workers"] = past_sorted; row["live"] = bool(r.get("live"))
            idle_by_key[rk] = (_node_ts(r), row)
    for it in (ext.get("queued") or []):
        pf, pk = _swarm_prefix(it.get("name")), str(it.get("parent") or "")
        if pf and pk: prefix_parent[pf] = pk
    for cr in (ext.get("cloud") or []) + (ext.get("cloud_recent") or []):
        pf, pk = _swarm_prefix(cr.get("name")), str(cr.get("parent") or "")
        if pf and pk: prefix_parent.setdefault(pf, pk)
    def _ensure_group(pkey, fallback_key, fallback_name, fallback_prov="anthropic"):
        if pkey and pkey in groups_by_key: return groups_by_key[pkey]
        if pkey and pkey in root_by_key:
            standalone[:] = [s for s in standalone if s.get("key") != pkey]; idle_by_key.pop(pkey, None)
            row = _global_row(root_by_key[pkey], now=now)
            if row["state"] == "idle": row["state"] = "child"
            row["workers"], row["past_workers"] = [], past_by_root.get(pkey, [])
            groups_by_key[pkey] = row; return row
        if fallback_key not in groups_by_key:
            ad = providers.get_adapter(fallback_prov)
            groups_by_key[fallback_key] = {"key": fallback_key, "parent_key": "", "name": fallback_name, "project": "workspace",
                "provider": ad.name, "provider_label": ad.display_name, "model": "", "model_label": "",
                "state": "cloud" if fallback_key == "__cloud__" else "child", "word": fallback_name,
                "lane": "cloud" if fallback_key == "__cloud__" else "local", "elapsed_s": 0, "step": "",
                "url": "", "is_worker": False, "synthetic": True, "workers": [], "past_workers": []}
        return groups_by_key[fallback_key]
    cloud_n = laptop_n = queued_n = 0
    active_parents = set(groups_by_key.keys())
    for cr in (ext.get("cloud") or []):
        cloud_n += 1; pk = str(cr.get("parent") or "") or prefix_parent.get(_swarm_prefix(cr.get("name")), "")
        grp = _ensure_group(pk, "__cloud__", "Claude Cloud", "anthropic")
        grp["workers"].append(_ext_cloud_row(cr, pk if pk in root_by_key else "", now, finished=False)); active_parents.add(grp["key"])
    for lr in (ext.get("laptop") or []):
        laptop_n += 1; pk = str(lr.get("parent") or "") or prefix_parent.get(_swarm_prefix(lr.get("name")), "")
        grp = _ensure_group(pk, "__laptop__", "Laptop workers", "anthropic")
        grp["workers"].append(_ext_laptop_row(lr, now)); active_parents.add(grp["key"])
    for idx, it in enumerate(ext.get("queued") or [], start=1):
        queued_n += 1; pk = str(it.get("parent") or "")
        grp = _ensure_group(pk, "__queued__", "Queued workers", "google")
        grp["workers"].append(_ext_queued_row(it, idx, now)); active_parents.add(grp["key"])
    for cr in (ext.get("cloud_recent") or []):
        pk = str(cr.get("parent") or "") or prefix_parent.get(_swarm_prefix(cr.get("name")), "")
        if pk and pk in active_parents and pk in groups_by_key: groups_by_key[pk]["workers"].append(_ext_cloud_row(cr, pk, now, finished=True))
    groups = list(groups_by_key.values())
    for g in groups:
        ws = g.get("workers") or []
        g["summary"] = {"local": sum(1 for w in ws if w.get("lane") == "local" and not w.get("finished")),
            "cloud": sum(1 for w in ws if w.get("lane") == "cloud" and not w.get("finished")),
            "laptop": sum(1 for w in ws if w.get("lane") == "laptop" and not w.get("finished")),
            "queued": sum(1 for w in ws if w.get("lane") == "queued"), "done": sum(1 for w in ws if w.get("finished"))}
    idle = [row for _, row in sorted(idle_by_key.values(), key=lambda x: (not x[1].get("live"), -x[0]))]
    try:
        from . import project_choke as PC
        for row in (*groups, *standalone, *idle):
            if row.get("synthetic"): continue
            cs = PC.summary_for(row.get("key"), title=row.get("name"), project=row.get("project"), now=now)
            if cs: row["choke"] = cs
    except Exception: pass
    past_total = sum(len(x.get("past_workers") or ()) for x in (*groups, *standalone, *idle))
    bg_runs, prov_badges = 0, []
    try:
        from . import runs as R_mod
        rd = R_mod.shared_state(now)
        if isinstance(rd, dict):
            rc = rd.get("counts") if isinstance(rd.get("counts"), dict) else {}
            bg_runs = int(rc.get("live") or 0) + int(rc.get("stalled") or 0)
    except Exception: pass
    try:
        prov_badges = [{k: p[k] for k in ("provider", "label", "status", "pct_used", "pct_5h", "pct_week", "reset_in", "burn_rate")}
                       for p in (providers.health_all(now).get("providers") or []) if p.get("active")]
    except Exception: pass
    local_working = len(working_keys)
    return {"now": round(now, 1), "counts": {
        "working": local_working + cloud_n + laptop_n, "local_working": local_working, "cloud_running": cloud_n,
        "laptop_running": laptop_n, "queued": queued_n, "workers_running": len(worker_keys) + cloud_n + laptop_n,
        "front_working": max(0, local_working - len(worker_keys)), "background_runs": bg_runs,
        "idle_panes": len(idle), "past_workers": past_total, "total_panes": len(groups) + len(standalone) + len(idle)},
        "providers": prov_badges, "load": _fleet_load(now), "groups": groups, "standalone": standalone, "idle": idle}

_LOAD_CACHE = keep(globals(), "_LOAD_CACHE", lambda: {"at": 0.0, "data": None})
def _psi_some(kind):
    try:
        with open(f"/proc/pressure/{kind}", encoding="utf-8") as fh:
            for ln in fh:
                if ln.startswith("some "):
                    kv = dict(p.split("=", 1) for p in ln.split()[1:] if "=" in p)
                    return float(kv.get("avg10", 0)), float(kv.get("avg60", 0))
    except OSError: pass
    return 0.0, 0.0
def _fleet_load(now=None):
    """Real measured tool-call slowdown & bloat metrics from Linux PSI, loadavg, RAM & local agent RSS (5s cache)."""
    now = time.time() if now is None else float(now)
    if _LOAD_CACHE["data"] is not None and now - float(_LOAD_CACHE["at"] or 0) < 5.0: return _LOAD_CACHE["data"]
    cpu_w, mem_w, io_w = (round(max(_psi_some(k)), 1) for k in ("cpu", "memory", "io"))
    slow_x = max(1.0, round(1.0 / (1.0 - min(85.0, cpu_w + mem_w + io_w) / 100.0), 1))
    load1, ncpu = 0.0, os.cpu_count() or 1
    try:
        with open("/proc/loadavg", encoding="utf-8") as fh: load1 = round(float(fh.read().split()[0]), 1)
    except Exception: pass
    ram_tot = ram_used = ram_pct = 0.0
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            mi = {k: int(v.split()[0]) / 1048576.0 for k, v in (ln.split(":", 1) for ln in fh if ":" in ln) if k in ("MemTotal", "MemAvailable")}
        ram_tot = round(mi.get("MemTotal", 0.0), 1)
        ram_used = round(max(0.0, ram_tot - mi.get("MemAvailable", 0.0)), 1)
        ram_pct = round(100.0 * ram_used / ram_tot, 1) if ram_tot > 0 else 0.0
    except Exception: pass
    ag_procs, ag_rss = 0, 0
    try:
        import psutil
        for pr in psutil.process_iter(["name", "memory_info"]):
            nm = (pr.info.get("name") or "").lower()
            if nm in ("agy.real", "agy", "claude", "claude.exe", "codex") or nm.startswith("agenthost"):
                ag_procs += 1; ag_rss += getattr(pr.info.get("memory_info"), "rss", 0) or 0
    except Exception: pass
    st = "hot" if (slow_x >= 1.8 or ram_pct >= 90) else ("warn" if (slow_x >= 1.2 or ram_pct >= 80) else "ok")
    out = {"slowdown_x": slow_x, "status": st, "cpu_wait_pct": cpu_w, "mem_wait_pct": mem_w, "io_wait_pct": io_w,
           "load1": load1, "ncpu": ncpu, "ram_used_gb": ram_used, "ram_total_gb": ram_tot, "ram_pct": ram_pct,
           "agent_procs": ag_procs, "agent_rss_gb": round(ag_rss / (1024 ** 3), 1)}
    _LOAD_CACHE.update(at=now, data=out); return out
def _global_route(q):
    return global_agents()
def _cancel_route(q, body):
    b = body if isinstance(body, dict) else {}
    kind = str(b.get("kind") or "worker")
    cid = str(b.get("id") or b.get("key") or "").strip()
    if not cid:
        return {"ok": False, "error": "missing id"}
    ok = False
    if kind == "queued":
        from . import parked
        ok = bool(parked.remove(cid))
    elif kind == "cloud":
        import cloudrun
        ok = bool(cloudrun.cancel(cid))
    elif kind == "worker":
        from . import agent
        rec = agent._children().get(cid) or {}
        res = agent._child_cancel({"project": [rec.get("project") or "workspace"]}, {"key": cid, "token": agent.TOKEN})
        ok = isinstance(res, dict) and not res.get("error")      # a 403 comes back as a (status, type, body) tuple
    else:
        return {"ok": False, "error": f"unknown kind {kind}"}
    _EXT_CACHE.clear()
    _SHARED["at"] = 0.0
    try:
        from . import pulse
        pulse.bump("agents")
    except Exception:
        pass
    return {"ok": ok, "kind": kind, "id": cid}
def _choke_route(q, body=None):
    from . import project_choke as PC
    if body is None:
        return PC.all_status()
    try:
        import guestctx
        if guestctx.current():
            return {"ok": False, "error": "guests cannot edit choke policies"}
    except Exception: pass
    b = body if isinstance(body, dict) else {}
    key = str(b.get("key") or b.get("pane_key") or "").strip()
    if not key:
        return {"ok": False, "error": "missing key"}
    action = str(b.get("action") or ("delete" if b.get("delete") else "set")).lower()
    if action == "delete":
        removed = PC.delete_rule(key)
        _SHARED["at"] = 0.0
        try:
            from . import pulse
            pulse.bump("agents")
        except Exception: pass
        return {**PC.all_status(), "deleted": removed}
    pol = b.get("policy") if isinstance(b.get("policy"), dict) else {k: v for k, v in b.items() if k not in ("key", "pane_key", "action", "_ui", "_human", "_peer", "_who", "_ip")}
    PC.set_rule(key, pol)
    _SHARED["at"] = 0.0
    try:
        from . import pulse
        pulse.bump("agents")
    except Exception: pass
    return PC.all_status()

ROUTES = {"/api/swarm/tree": _tree, "/api/agents/global": _global_route, "/api/agents/cancel": _cancel_route, "/api/agents/choke": _choke_route}
