"""The Usage pane's Delegation card: metrics, no worker rows.

"the delegation page in ops/usage is still cluttered to shit i dont want to see all delegated workers
theres gonna be hundreds", then "i dont wanna see them at all id rather see useful info regarding delegation some
metrics". The live workers are in the agent panes. This card answers six questions that change a decision, each a
chart whose size does not grow with the number of workers:

- load: workers per day and worked hours per day (all time, capped at `DAYS` points);
- where the weekly meter goes: share by model and by kind over the window;
- what a task costs: median euros and % of the week per finished task, by kind;
- ETA accuracy over time: per week, actual / estimate (median) and the share inside the p80, from the clean worked time;
- send-back rate: share of finished workers that got a scope-changing message after their brief, by model and by kind
  (feeds ROUTING.md);
- wall clock against worked time, and the time lost waiting at usage limits.

The header carries counts only (running, needing a look), never names. `history` pages and searches the whole ledger on the
server, `limit` rows at a time, for the one who wants a worker back.

The numbers come from the existing modules (children.json rows, `delegation_cost.report` for tokens and % of the week,
`delegate_eta.history` for kind, model, estimate, sends and the clean worked time); nothing is measured here.
"""
import threading
import time
from datetime import datetime, timedelta

try:
    from . import _swr as S, delegate_eta as E, delegation_cost as C, realcost as R, signoff
    from ._live import keep
    from .child_agents import active
except ImportError:                       # run as a script
    import _swr as S, delegate_eta as E, delegation_cost as C, realcost as R, signoff
    from _live import keep
    from child_agents import active

WINDOWS = {"today": "today", "7d": "the last 7 days", "30d": "the last 30 days", "all": "at any time"}
PAGE = 20
MAX_PAGE = 50
RUNNING = ("running", "limited")
STALL_S = 15 * 60                         # delegation.WORKER_STALL: busy this long with no progress
DAYS = 90                                 # daily points sent at most
WEEKS = 26
MIN_RATE_N = 5                            # a send-back rate needs this many finished workers
FAMILIES = ("opus", "sonnet", "haiku", "fable", "gemini", "gpt")
_SWR = keep(globals(), "_SWR", dict)     # the live rows, served stale while a thread rebuilds them
TTL = 600.0                              # 10 min on-demand cache; no 60 s background warm loop


def family(model):
    m = str(model or "").lower()
    for f in FAMILIES:
        if f in m:
            return f
    return "default" if not m else "other"


def _since(window, now):
    if window == "today":
        return datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return {"7d": now - 7 * 86400, "30d": now - 30 * 86400}.get(window, 0.0)


def _last_line(text):
    return next((x.strip() for x in reversed(str(text or "").splitlines()) if x.strip()), "")


def _load(now, children_file=None, eta_rows=None, light=False, span="7d"):
    """(every delegated worker as one flat row, the ETA guard's problems, week share): ledger status, clean worked time,
    estimate, cost. The live answer is stale-while-revalidate (`_swr`), built on demand with a 10-minute TTL and
    defaulting to a 7-day token walk (`span="7d"`) unless `span="all"` is explicitly requested. `children_file` /
    `eta_rows` stand in for the live ledger in tests (built inline, not cached). `light`: no token cost, built inline
    and uncached."""
    scope = "all" if span == "all" else "7d"
    if light:
        return _build(now, children_file, eta_rows, tokens=False)
    if children_file is None and eta_rows is None:
        key = "rows" if scope == "7d" else "rows:all"
        build = (lambda: _build(time.time())) if scope == "7d" else (lambda: _build(time.time(), span="all"))
        got = S.serve(_SWR, key, TTL, build)[0]
        # None: a cold first build outlasted serve's 15 s wait, or it failed (17-11 TypeError on
        # /api/quota/delegation/view). Answer with the light rows until the full ones land.
        return got if got is not None else _build(now, tokens=False)
    if scope == "7d":
        return _build(now, children_file, eta_rows)
    return _build(now, children_file, eta_rows, span="all")


def _refresh():
    if threading.current_thread().name == "deleg-warm":
        raise SystemExit                  # retire any pre-reload 60 s keep-warm thread on its next wake
    S.warm(_SWR, "rows", lambda: _build(time.time()))


def _build(now, children_file=None, eta_rows=None, tokens=True, span="7d"):
    cost, week = {}, {}
    try:
        if not tokens:
            raise LookupError("light build: no token cost")
        C.Q._walk()
        if span == "all":
            rep = C.report(35, now=now, span="all", children_file=children_file)
        else:
            rep = C.report(7, now=now, span="week", children_file=children_file)
        cost = {w["worker"]: w for w in rep["workers"]}
        week = {k: v for k, v in rep["week"].items() if k.endswith("_pct") or k in ("basis", "meter_pct")}
    except Exception:                 # noqa: BLE001 - the card still shows times and counts without tokens
        pass
    hist = E.history() if eta_rows is None else eta_rows
    eta = {r["key"]: r for r in hist}
    out = []
    every = C.workers(children_file)
    records = {r["child_key"]: r for r in every}
    for r in every:
        key = r["child_key"]
        d = r.get("delegate") if isinstance(r.get("delegate"), dict) else {}
        e = eta.get(key) or {}
        c = cost.get(key) or {}
        status = "cancelled" if r.get("cancelled") else r.get("status")
        running = status in RUNNING
        worked = active(r, now) if running or e.get("worked") is None else e["worked"]
        est = e.get("issued") or e.get("estimate") or d.get("estimate")
        out.append({"key": key, "name": d.get("name") or key, "status": status, "created": r.get("created"),
                    "activity": C.activity(r), "kind": e.get("kind") or (d.get("routed") or {}).get("kind") or "other",
                    "model": family(d.get("model")), "model_id": d.get("model") or "", "worked": round(worked or 0),
                    "est": round(est) if est else None,
                    "p80": round(d["estimate_p80"]) if d.get("estimate_p80") else None,
                    "signoff": signoff.shown(r, records),
                    "finished": bool(e.get("finished")), "sends": e.get("scope_sends") or 0,
                    "limit_s": e.get("limit_s") or 0, "limits": e.get("limits") or 0,
                    "wall": max(0, (e.get("finish") or 0) - (r.get("created") or 0)) if e.get("finished") else None,
                    "usd": c.get("cost") if c.get("tracked") else e.get("usd"),
                    "eur": c.get("eur") if c.get("tracked") else R.eur(e.get("usd"), r.get("created") or now),
                    "pct": c.get("pct_week") if c.get("tracked") else None,
                    "parent": c.get("parent_name") or r.get("parent_key"), "last_text": _last_line(r.get("last_text")),
                    "last_progress": r.get("last_progress") or r.get("changed") or r.get("created"),
                    "stall": r.get("stall_seconds") or STALL_S})
    return out, _flags(hist), week


def _flags(hist):
    """The ETA guard's problems (`delegate_eta.py audit`) among the finished workers."""
    try:
        return [f for f in E.sample_flags([r for r in hist if r.get("y") is not None]) if f["problem"]]
    except Exception:                      # noqa: BLE001 - advice, never an error
        return []


def rows(now=None, **kw):
    return _load(time.time() if now is None else now, **kw)[0]


def attention(live, flagged, now):
    out = []
    for r in live:
        why = []
        if r["status"] == "limited":
            why.append("waiting at a usage limit")
        if r["status"] == "running":
            late = r["p80"] or r["est"]
            if late and r["worked"] > late:
                why.append(f"past its {'p80' if r['p80'] else 'estimate'} ({round(r['worked'] / 60)} of {round(late / 60)} min)")
            if now - (r["last_progress"] or now) >= r["stall"]:
                why.append(f"no progress for {round((now - r['last_progress']) / 60)} min")
        if why:
            out.append({"key": r["key"], "name": r["name"], "why": why, "kind": "live"})
    names = {r["key"]: r["name"] for r in live}
    for f in flagged:
        if f["key"] not in names:
            out.append({"key": f["key"], "name": f.get("name") or f["key"], "why": f["why"][:2], "kind": "audit"})
    return out


def _agg(items, keyf):
    groups = {}
    for r in items:
        g = groups.setdefault(keyf(r), {"n": 0, "worked_s": 0, "usd": 0.0, "eur": 0.0, "pct": 0.0})
        g["n"] += 1
        g["worked_s"] += r["worked"] or 0
        g["usd"] += r["usd"] or 0
        g["eur"] += r.get("eur") or 0
        g["pct"] += r["pct"] or 0
    return sorted(({"k": k, **{a: (round(b, 2) if isinstance(b, float) else b) for a, b in g.items()}}
                   for k, g in groups.items()), key=lambda x: (-x["pct"], -x["usd"], -x["worked_s"], -x["n"]))


def _med(v):
    v = sorted(x for x in v if x is not None)
    if not v:
        return None
    m = len(v) // 2
    return v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2


def _local_day(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d")


def _monday(t):
    d = datetime.fromtimestamp(t).replace(hour=0, minute=0, second=0, microsecond=0)
    return (d.timestamp() - d.weekday() * 86400), d.weekday()


def load_series(every, now):
    """Workers started and hours worked per local day, newest `DAYS` days with any work, gaps filled with zeros."""
    by = {}
    for r in every:
        if r["created"]:
            g = by.setdefault(_local_day(r["created"]), {"n": 0, "h": 0.0, "usd": 0.0, "eur": 0.0})
            g["n"] += 1
            g["h"] += (r["worked"] or 0) / 3600
            g["usd"] += r["usd"] or 0
            g["eur"] += r.get("eur") or 0
    if not by:
        return []
    first = datetime.strptime(min(by), "%Y-%m-%d")
    last = datetime.fromtimestamp(now)
    days, d = [], max(first, datetime(last.year, last.month, last.day) - timedelta(days=DAYS - 1))
    while d <= last:
        key = d.strftime("%Y-%m-%d")
        g = by.get(key) or {"n": 0, "h": 0.0, "usd": 0.0, "eur": 0.0}
        days.append({"day": key, "n": g["n"], "h": round(g["h"], 2), "usd": round(g["usd"], 2), "eur": round(g["eur"], 2)})
        d += timedelta(days=1)
    return days


def eta_weekly(every):
    """Per week (by creation): finished workers with an estimate, median actual / estimate, share inside the p80, share
    inside the estimate. Above 1 = took longer than said."""
    by = {}
    for r in every:
        if r["finished"] and r["est"] and r["worked"] and r["created"]:
            by.setdefault(_monday(r["created"])[0], []).append(r)
    out = []
    for w in sorted(by)[-WEEKS:]:
        rs = by[w]
        p80s = [r for r in rs if r["p80"]]
        out.append({"week": datetime.fromtimestamp(w).strftime("%Y-%m-%d"), "n": len(rs),
                    "ratio": round(_med([r["worked"] / r["est"] for r in rs]), 2),
                    "in_p80": round(sum(1 for r in p80s if r["worked"] <= r["p80"]) / len(p80s), 2) if len(p80s) >= 3 else None})
    return out


def send_back(inside, keyf):
    """Per group: finished workers, how many got a scope-changing message after the brief, the rate (None under
    `MIN_RATE_N` workers: a rate from three workers would read as a finding)."""
    groups = {}
    for r in inside:
        if r["finished"]:
            g = groups.setdefault(keyf(r), [0, 0, 0])
            g[0] += 1
            g[1] += 1 if r["sends"] else 0
            g[2] += r["sends"]
    return sorted(({"k": k, "n": n, "sent": s, "msgs": m, "rate": round(s / n, 3) if n >= MIN_RATE_N else None}
                   for k, (n, s, m) in groups.items()), key=lambda x: (-(x["rate"] or -1), -x["n"]))


def per_task(inside):
    """Median euros, % of the week and worked / wall minutes per finished task, by kind."""
    groups = {}
    for r in inside:
        if r["finished"]:
            groups.setdefault(r["kind"], []).append(r)
    out = []
    for k, rs in groups.items():
        out.append({"k": k, "n": len(rs), "usd": _round(_med([r["usd"] for r in rs if r["usd"] is not None]), 2),
                    "eur": _round(_med([r["eur"] for r in rs if r.get("eur") is not None]), 2),
                    "pct": _round(_med([r["pct"] for r in rs if r["pct"] is not None]), 3),
                    "worked_s": round(_med([r["worked"] for r in rs]) or 0),
                    "wall_s": round(_med([r["wall"] for r in rs if r["wall"] is not None]) or 0)})
    return sorted(out, key=lambda x: -x["n"])


def _round(v, nd):
    return None if v is None else round(v, nd)


def stalls(inside):
    hit = [r for r in inside if r["limits"]]
    return {"workers": len(hit), "of": len(inside), "lost_s": round(sum(r["limit_s"] for r in hit)),
            "waits": sum(r["limits"] for r in hit)}


def view(window="7d", now=None, **kw):
    """Everything the card draws: aggregates and series, small whatever the number of workers."""
    now = time.time() if now is None else now
    window = window if window in WINDOWS else "7d"
    if "span" not in kw and window == "all":
        kw = {**kw, "span": "all"}
    every, flags, week = _load(now, **kw)
    live = [r for r in every if r["status"] in RUNNING]
    since = _since(window, now)
    inside = [r for r in every if (r["created"] or 0) >= since]
    keys = {r["key"] for r in inside}
    att = attention(live, [f for f in flags if f["key"] in keys], now)
    waiting = [r for r in every if r["status"] == "idle" and now - r["activity"] < 86400]
    att += [{"key": r["key"], "name": r["name"], "why": ["stopped on a question"], "kind": "question"}
            for r in waiting if r["last_text"].endswith("?")]
    done = [r for r in inside if r["finished"] and r["est"] and r["worked"]]
    cal = E.calibration([(r["worked"], r["est"], r["p80"]) for r in done])
    return {"now": now, "window": window, "windows": WINDOWS, "since": since, "total": len(every), "week": week,
            "live": {"running": sum(1 for r in live if r["status"] == "running"),
                     "limited": sum(1 for r in live if r["status"] == "limited"), "attention": len(att)},
            "totals": {"n": len(inside), "finished": sum(1 for r in inside if r["finished"]),
                       "worked_s": sum(r["worked"] for r in inside),
                       "usd": round(sum(r["usd"] or 0 for r in inside), 2),
                       "eur": round(sum(r.get("eur") or 0 for r in inside), 2),
                       "pct": round(sum(r["pct"] or 0 for r in inside), 3),
                       "untracked": sum(1 for r in inside if r["pct"] is None)},
            "by_kind": _agg(inside, lambda r: r["kind"]), "by_model": _agg(inside, lambda r: r["model"]),
            "load": load_series(every, now), "eta_weekly": eta_weekly(every), "eta": {"cal": cal, "n": len(done)},
            "send_back": {"by_model": send_back(inside, lambda r: r["model"]), "by_kind": send_back(inside, lambda r: r["kind"]),
                          "min_n": MIN_RATE_N},
            "per_task": per_task(inside), "stalls": stalls(inside)}


def history(q="", offset=0, limit=PAGE, window="all", now=None, **kw):
    """One page of the ledger, newest first, filtered on the server: the browser never holds more than `limit` rows."""
    now = time.time() if now is None else now
    limit = max(1, min(MAX_PAGE, limit))
    since = _since(window, now) if window in WINDOWS else 0.0
    words = str(q or "").lower().split()
    sel = []
    for r in sorted(rows(now, **kw), key=lambda r: -(r["created"] or 0)):
        if (r["created"] or 0) < since:
            continue
        hay = " ".join(str(x or "") for x in (r["name"], r["key"], r.get("signoff") or r["status"], r["kind"], r["model_id"], r["model"], r["parent"])).lower()
        if all(w in hay for w in words):
            sel.append(r)
    offset = max(0, min(offset, max(0, len(sel) - 1)))
    page = sel[offset:offset + limit]
    return {"total": len(sel), "offset": offset, "limit": limit, "q": q, "window": window,
            "rows": [{**{k: r[k] for k in ("key", "name", "status", "kind", "model", "worked", "est", "usd", "eur", "pct", "parent",
                                           "created")}, "status": r.get("signoff") or r["status"]} for r in page]}


def _int(q, key, default):
    try:
        return int((q.get(key) or [default])[0])
    except (TypeError, ValueError):
        return default


def _view_route(q):
    return view((q.get("window") or ["7d"])[0])


def _history_route(q):
    return history((q.get("q") or [""])[0][:100], _int(q, "offset", 0), _int(q, "limit", PAGE),
                   (q.get("window") or ["all"])[0])


ROUTES = {"/api/quota/delegation/view": _view_route, "/api/quota/delegation/history": _history_route}
