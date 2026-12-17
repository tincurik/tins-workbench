"""When to compact before a usage limit, and the ledger of what it saved (The owner, 2026-10-07).

The owner: "We should definitely smart compact before hitting a limit so that we don't spend a lot on the next opening of
the limit." A session cut by the 5-hour or weekly limit waits for the reset; by then its prompt cache is cold, so the
first turn after the reset writes its whole context again (1.25x input on a 5 min cache, 2x on a 1 h one) on the new
window. The 10-05/06 burn measured window-tail resumes at 29% of its spend (analysis/burn-2026-10-05/RETRO.md). A
/compact while the cache is warm reads the context at the cache-read rate and leaves a summary, so the resume
re-caches the summary. A limited session cannot compact (that needs the model): it has to happen before.

The rule, no hand-set lead (The owner: tune the system, not the knobs). For each meter (5-hour, weekly, a per-model weekly):
    rate  = least-squares slope of the meter's readings over the last RECENT_S (%/h)
    need  = compactions' cost in meter % + rate x lead time + one meter step
    fire when 100 - pct <= need, and the limit at that rate comes before the meter's reset.
The compactions' cost is each eligible session's context at its cache-read price plus the summary's output, turned
into meter % with the window's fitted $ cap (panes/quota.py writes quota-caps.json). The lead time is the measured
latency of the path that fires (meter staleness + tick + the median compaction time in this ledger, a prior until
there are MIN_MEASURED). A meter that has no fitted cap counts its compactions as free and says so in the row.

The ledger is `<agent state>/prelimit.jsonl`, the row format of panes/precold_ledger.py plus "trigger": "prelimit":
    arm    a meter's limit is close enough: meter, pct, rate, reset, predicted limit time, need, lead
    fire   a /compact went out: key or unit, model, ctx, ttl, the meter window it is for (`reset`)
    done   it finished: summary tokens, context left, estimated saving (precold_ledger.estimate)
    back   the session's first turn after the meter reset: the saving is realised
    cold   a big session the limit caught without one, and why (busy through it, ...), with its cold cost
    skip   a big session left out on purpose, once per window: finished, precold, finishing (fresh-start until 28-10)
    hit    the meter reached 100% in an armed window (no hit: the firing was a false alarm)
    disarm an armed window's meter no longer meets the rule (it fell inside its window, or the window is gone)
    fail   the /compact could not be sent or did not finish
    resume a paused worker's continue went out after its compaction (ok), or the limit came first (not ok)
    slow   a paused worker's compaction has run past STUCK_S; its continue still follows it
A paused worker's fire row has "how": "pause" and "waited" (seconds to its tool-free moment); a pause that did not
happen (the turn ended on its own, the CLI refused the interrupt) is a done row with ok false and why.
No server imports: tools/burn/prelimit.py and tools/token_audit.py read it too.
"""
import json
import os
import time
from pathlib import Path

from panes import precold_ledger as PL

NAME = "prelimit.jsonl"
TRIGGER = "prelimit"
RECENT_S = 1800            # the slope's window: the burn supervisor paces on the same 30 min (cburn.pace)
MIN_SPAN_S = 600           # ...and needs readings spanning this much of it
STEP_PCT = 1.0             # the endpoint reports whole percent: one step of slack
MIN_MEASURED = 3           # measured compactions before the ledger's median replaces the prior
PRIOR_COMPACT_S = 90.0     # a compaction's wall time until measured (a 26k Haiku one took 12 s, 2026-10-07)
PRIOR_SUMMARY = 6000       # summary tokens until measured
# precold.py's size floor, the same variable: the burn supervisor cannot import the server side
MIN_CTX = int(os.environ.get("WB_PRECOLD_MIN_CTX") or 150_000)
GONE_S = 86400             # a firing with no turn this long after its reset: the session never came back
CAPS = Path.home() / ".claude" / "workbench-agent" / "quota-caps.json"


def path(state_dir=None):
    return PL.path(state_dir).with_name(NAME)


def append(p, row):
    return PL.append(p, {"trigger": TRIGGER, **row})


rows = PL.rows


# ── the meters ──────────────────────────────────────────────────────────
def slope(points, now, span=RECENT_S):
    """%/h by least squares over (t, pct) points in the last `span`; None if too few or too short."""
    pts = [(t, p) for t, p in points if p is not None and now - span <= t <= now]
    if len(pts) < 3 or pts[-1][0] - pts[0][0] < MIN_SPAN_S:
        return None
    n = len(pts)
    mx, my = sum(t for t, _ in pts) / n, sum(p for _, p in pts) / n
    vx = sum((t - mx) ** 2 for t, _ in pts)
    if vx <= 0:
        return None
    return sum((t - mx) * (p - my) for t, p in pts) / vx * 3600.0


def pct_per_usd(kind, caps_file=None):
    """Meter % per list-price dollar for a meter ("session", "week", "scoped:fable"), from the fitted $ cap; None if
    there is none yet."""
    try:
        caps = json.loads(Path(caps_file or CAPS).read_text(encoding="utf-8"))
        cap = (caps.get("usd-v1:" + kind) or {}).get("cap")
    except (OSError, ValueError):
        return None
    return 100.0 / (cap / 1e6) if cap else None


def window_id(meter):
    """One id per meter window: the reset stamp jitters by a fraction of a second between reads."""
    return f"{meter['name']}@{int(round((meter.get('reset') or 0) / 60.0))}"


def forecast(meter, now):
    """When the meter reaches 100% at its rate, if before its reset; else None."""
    pct, rate, reset = meter.get("pct"), meter.get("rate"), meter.get("reset")
    if pct is None or not rate or rate <= 0 or not reset:
        return None
    t = now + max(0.0, 100.0 - pct) / rate * 3600.0
    return t if t < reset else None


def need_pct(meter, compact_usd, lead_s):
    """Meter % that must still be left when the compactions start: their own cost, the meter the sessions burn
    while they run, one step of the meter's resolution."""
    ppu = meter.get("ppu") or 0.0
    return compact_usd * ppu + (meter.get("rate") or 0.0) * lead_s / 3600.0 + STEP_PCT


def due(meter, compact_usd, lead_s, now):
    """The arm row for this meter if its limit is close enough to compact now, else None."""
    t_lim = forecast(meter, now)
    if t_lim is None:
        return None
    need = need_pct(meter, compact_usd, lead_s)
    left = 100.0 - meter["pct"]
    if left > need:
        return None
    return {"meter": meter["name"], "window": window_id(meter), "pct": meter["pct"],
            "rate": round(meter["rate"], 2), "reset": meter["reset"], "limit_at": round(t_lim, 1),
            "need": round(need, 2), "left": round(left, 2), "lead_s": round(lead_s), "compact_usd": round(compact_usd, 4),
            "ppu": meter.get("ppu"), "family": meter.get("family")}


def lapsed(arm, meter, compact_usd, lead_s, now):
    """True when an armed window's meter no longer meets the arm rule. A meter only climbs inside its window, so a reading
    more than a step under the window's peak means the limit itself moved (a plan change, a credit: 02-11, armed at 99 %,
    Ultra then read 1 % with the same reset, and workers were still paused for a limit a week of work away). A meter
    merely slowing down is no reason: its slope comes back with the next burst, and the limit is still that close."""
    pct = meter.get("pct")
    if pct is None or pct >= max(arm.get("peak") or 0, arm.get("pct") or 0) - STEP_PCT:
        return False
    return due(meter, compact_usd, lead_s, now) is None


def applies(meter, model):
    """A per-model weekly meter limits only that model's sessions."""
    fam = meter.get("family")
    return not fam or fam in str(model or "").lower()


# ── measured latencies, from the ledger itself ───────────────────────────
def _median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def compact_secs(rs, where=None):
    """Median wall time of finished compactions (ok rows), the prior until MIN_MEASURED."""
    xs = [r["secs"] for r in rs if r.get("ev") == "done" and r.get("ok") and isinstance(r.get("secs"), (int, float))
          and (where is None or r.get("where") == where)]
    return _median(xs) if len(xs) >= MIN_MEASURED else PRIOR_COMPACT_S


def summary_tokens(rs):
    xs = [r["post"] for r in rs if r.get("ev") == "done" and r.get("ok") and isinstance(r.get("post"), int)]
    return _median(xs) if len(xs) >= MIN_MEASURED else PRIOR_SUMMARY


def wait_secs(rs, where=None):
    """Median wait for a tool-free moment (a burn unit's or a paused worker's fire row carries `waited`), 0 until
    measured."""
    xs = [r["waited"] for r in rs if r.get("ev") == "fire" and isinstance(r.get("waited"), (int, float))
          and (where is None or r.get("where") == where)]
    return _median(xs) if len(xs) >= MIN_MEASURED else 0.0


def compact_usd(model, ctx, summary):
    """What one compaction costs in this window: the context at the cache-read price, the summary's output."""
    pin, pcr, pout = PL._price(model)
    return (ctx * pcr + summary * pout) / 1e6


# ── the report ───────────────────────────────────────────────────────────
def summary(p, t0, t1, week_usd=None, now=None):
    """Firings in [t0, t1) and what they saved.

    realised = compactions whose session's first turn came after the meter reset (estimated saving counted);
    lost = compactions whose session never came back within GONE_S of the reset, or whose window never hit the
    limit (false alarm), at their compaction cost; waiting = the rest. Misses: big sessions the limit caught
    uncompacted, by why."""
    now = now or time.time()
    rs = rows(p, since=t0 - 2 * 86400)
    fire = {r["id"]: r for r in rs if r.get("ev") == "fire" and t0 <= r.get("t", 0) < t1}
    done = {r["id"]: r for r in rs if r.get("ev") == "done" and r.get("id") in fire}
    back = {}
    for r in rs:
        if r.get("ev") == "back" and r.get("id") in fire:
            back.setdefault(r["id"], r)
    hit = {r.get("window") for r in rs if r.get("ev") == "hit"}
    realised = lost = potential = 0.0
    n_back = n_gone = n_false = n_fail = n_wait = 0
    for i, f in fire.items():
        d = done.get(i)
        if not d or not d.get("ok", True):
            n_fail += 1 if d or now - f.get("t", now) > 3600 else 0
            n_wait += 0 if d or now - f.get("t", now) > 3600 else 1
            continue
        est = d.get("est") or {}
        reset = f.get("reset") or 0
        if back.get(i):
            n_back += 1
            realised += est.get("save_usd", 0)
        elif now > reset and f.get("window") not in hit:
            n_false += 1
            lost += est.get("compact_usd", 0)
        elif now > reset + GONE_S:
            n_gone += 1
            lost += est.get("compact_usd", 0)
        else:
            n_wait += 1
            potential += est.get("save_usd", 0)
    n_fail += sum(1 for r in rs if r.get("ev") == "fail" and r.get("id") not in fire and t0 <= r.get("t", 0) < t1)
    cold = [r for r in rs if r.get("ev") == "cold" and t0 <= r.get("t", 0) < t1]
    why = {}
    for r in cold:
        w = why.setdefault(r.get("why") or "?", {"n": 0, "usd": 0.0})
        w["n"] += 1
        w["usd"] = round(w["usd"] + (r.get("cold_usd") or 0), 3)
    skips = {}
    for r in rs:
        if r.get("ev") == "skip" and t0 <= r.get("t", 0) < t1:
            skips[r.get("why") or "?"] = skips.get(r.get("why") or "?", 0) + 1
    pct = (lambda usd: round(100 * usd / week_usd, 3) if week_usd else None)
    net = realised - lost
    cold_usd = sum(w["usd"] for w in why.values())
    return {"armed": len({r.get("window") for r in rs if r.get("ev") == "arm" and t0 <= r.get("t", 0) < t1}),
            "t0": t0, "t1": t1, "fired": len(fire), "back": n_back, "gone": n_gone, "false_alarm": n_false, "failed": n_fail,
            "waiting": n_wait, "realised_usd": round(net, 3), "realised_pct": pct(net), "lost_usd": round(lost, 3),
            "potential_usd": round(potential, 3), "potential_pct": pct(potential),
            "cold": len(cold), "cold_usd": round(cold_usd, 3), "cold_pct": pct(cold_usd),
            "cold_why": dict(sorted(why.items(), key=lambda kv: -kv[1]["n"])), "skips": skips,
            "paused": sum(1 for f in fire.values() if f.get("how") == "pause"),
            "carried_on": sum(1 for r in rs if r.get("ev") == "resume" and r.get("ok") and not r.get("again")
                               and r.get("id") in fire)}


def line(s):
    """One line for the audit report, next to the pre-cold one."""
    if not s or not (s.get("armed") or s.get("fired") or s.get("cold")):
        return "Pre-limit compaction: no meter limit came close enough to fire in this window"
    from . import realcost as R
    eur = lambda v: R.avg_text(v, s.get("t0"), s.get("t1"))             # noqa: E731
    pct = lambda v: "" if v is None else f" = {v}% of a week"           # noqa: E731
    out = (f"Pre-limit compaction: {s['armed']} limit windows armed, {s['fired']} compactions, {s['back']} resumed "
           f"after the reset: saved {eur(s['realised_usd'])}{pct(s['realised_pct'])} (realised")
    lost = [f"{s[k]} {label}" for k, label in (("gone", "never came back"), ("false_alarm", "false alarm")) if s.get(k)]
    if lost:
        out += f", after {eur(s['lost_usd'])} lost on " + ", ".join(lost)
    out += f"); {eur(s['potential_usd'])}{pct(s['potential_pct'])} more if the other {s['waiting']} resume"
    if s.get("paused"):
        out += f"; {s['paused']} busy workers paused for it, {s.get('carried_on', 0)} carried on"
    if s.get("failed"):
        out += f"; {s['failed']} failed"
    if s.get("cold"):
        out += (f". {s['cold']} big sessions hit the limit uncompacted ({eur(s['cold_usd'])}{pct(s['cold_pct'])}): "
                + ", ".join(f"{k} {v['n']}" for k, v in s["cold_why"].items()))
    if s.get("skips"):
        out += ". Left out on purpose: " + ", ".join(f"{k} {v}" for k, v in s["skips"].items())
    return out
