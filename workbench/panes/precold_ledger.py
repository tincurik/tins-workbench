"""The ledger of pre-cold compactions (panes/_agent/precold.py), and what they saved.

"it should record when it fires, yeah, so we can measure the savings". One JSON row per line in
`<agent state>/precold.jsonl`, append-only, rows of one compaction joined by `id`:

    fire   the /compact went out: key, title, model, ctx tokens, cache_ttl, seconds left on the cache
    done   it finished: summary tokens, the context left behind, the estimated saving (below)
    back   the chat's next turn came: `after` = after the cache would have gone cold, so the saving was realised;
           before it, the compaction bought nothing and its cost is a loss
    cold   an interactive chat went cold without one, and `why`: the guard that blocked it, "missed", or, with no
           server watching, "reboot" / "server-down" (`down_from` its last tick, `up_at` the next start) / "no-process"
    fail   the /compact could not be sent
    plan   a delegated worker that is needed later: warm or compact (needed.plan, until 28-10; old rows only)
    warm   a warm-up turn: cachewarm.py's until 28-10, since then prelimit.py's for a held worker (`how` hold)
    hibernate  a worker that is done, idle past its cache: its CLI process closed, no compaction (`idle_s`, `cold_usd`
           = what its context would cost to write again)

Saving per firing, at the model's list price (panes/quota.py, the table tools/token_audit.py prices with):
cold rewrite = ctx x write rate for that TTL (1.25x input for 5 min, 2x for 1 h); compaction = ctx at the
cache-read rate + the summary's output + the context it leaves (summary and system floor) written again later.
No server imports: tools/token_audit.py and the Usage card read it too.
"""
import json
import threading
import time
from pathlib import Path

NAME = "precold.jsonl"
_LOCK = threading.Lock()


def path(state_dir=None):
    if state_dir is None:
        state_dir = Path.home() / ".claude" / "workbench-agent"
    return Path(state_dir) / NAME


def append(p, row):
    row = {"t": round(time.time(), 1), **row}
    with _LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a+b") as f:
            # a write cut short (a kill, a full disk) leaves a last line with no newline; the next row glued onto it
            # and both were unreadable. Start on a fresh line instead.
            f.seek(0, 2)
            lead = b""
            if f.tell():
                f.seek(-1, 2)
                lead = b"" if f.read(1) == b"\n" else b"\n"
            f.write(lead + (json.dumps(row, default=str) + "\n").encode("utf-8"))
    return row


def rows(p, since=0):
    try:
        text = Path(p).read_text(encoding="utf-8", errors="replace")     # one cut \xff byte raised on every start
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        t = r.get("t", 0) if isinstance(r, dict) else None
        if isinstance(t, (int, float)) and not isinstance(t, bool) and t >= since:
            out.append(r)
    return out


def _price(model):
    from panes import quota
    return quota.price(model)                         # (in, cache-read, out) $/MTok


def write_mult(ttl):
    return 2.0 if (ttl or 300) >= 3600 else 1.25


def cold_usd(model, ctx, ttl):
    """What coming back to a cold cache costs: the whole context written again."""
    pin = _price(model)[0]
    return ctx * write_mult(ttl) * pin / 1e6


def estimate(model, ctx, ttl, summary_out, ctx_after):
    """{"cold_usd", "compact_usd", "save_usd"} for one compaction of `ctx` tokens."""
    pin, pcr, pout = _price(model)
    cold = cold_usd(model, ctx, ttl)
    compact = (ctx * pcr + summary_out * pout + ctx_after * write_mult(ttl) * pin) / 1e6
    return {"cold_usd": round(cold, 4), "compact_usd": round(compact, 4), "save_usd": round(cold - compact, 4)}


def _is_agy(r):
    from . import providers
    return providers.get_adapter(r.get("provider")).caps.supports_precold_warm or r.get("how") == "agy"


def summary(p, t0, t1, week_usd=None):
    """Firings in [t0, t1) and what they saved; chats that went cold without one, by the guard that blocked it.

    realised = firings whose chat came back after the cache would have gone cold (saving counted), plus those it
    came back to early (the compaction's cost counted as a loss); potential = done, no next turn yet.
    Claude USD rows only; Antigravity weighted-token metrics are reported by `agy_summary()`."""
    rs = [r for r in rows(p, since=t0 - 86400) if not _is_agy(r)]
    fire = {r["id"]: r for r in rs if r.get("ev") == "fire" and t0 <= r.get("t", 0) < t1}
    done = {r["id"]: r for r in rs if r.get("ev") == "done" and r.get("id") in fire}
    back = {}
    for r in rs:
        if r.get("ev") == "back" and r.get("id") in fire:
            back.setdefault(r["id"], r)
    realised = lost = potential = 0.0
    n_back = n_early = n_fail = 0
    for i, d in done.items():
        est = d.get("est") or {}
        b = back.get(i)
        if not d.get("ok", True):
            n_fail += 1
            continue
        if b and b.get("after"):
            n_back += 1
            realised += est.get("save_usd", 0)
        elif b:
            n_early += 1
            lost += est.get("compact_usd", 0)
        else:
            potential += est.get("save_usd", 0)
    n_fail += sum(1 for r in rs if r.get("ev") == "fail" and t0 <= r.get("t", 0) < t1)
    cold = [r for r in rs if r.get("ev") == "cold" and t0 <= r.get("t", 0) < t1]
    why = {}
    for r in cold:
        w = why.setdefault(r.get("why") or "?", {"n": 0, "usd": 0.0})
        w["n"] += 1
        w["usd"] += r.get("cold_usd") or 0
    for w in why.values():
        w["usd"] = round(w["usd"], 3)
    net = realised - lost
    in_win = lambda ev: [r for r in rs if r.get("ev") == ev and t0 <= r.get("t", 0) < t1]       # noqa: E731
    plan = {}
    for r in in_win("plan"):
        plan[r.get("how")] = plan.get(r.get("how"), 0) + 1
    pct = (lambda usd: round(100 * usd / week_usd, 3) if week_usd else None)
    return {"t0": t0, "t1": t1, "fired": len(fire), "done": len(done), "back": n_back, "early": n_early, "failed": n_fail,
            "waiting": sum(1 for i in fire if i not in back and (done.get(i) or {}).get("ok", True)),
            "realised_usd": round(net, 3), "realised_pct": pct(net), "lost_usd": round(lost, 3),
            "potential_usd": round(potential, 3), "potential_pct": pct(potential),
            "hibernated": len(in_win("hibernate")), "warmed": len(in_win("warm")), "plan": plan,
            "cold": len(cold), "cold_usd": round(sum(w["usd"] for w in why.values()), 3),
            "cold_pct": pct(sum(w["usd"] for w in why.values())),
            "cold_why": dict(sorted(why.items(), key=lambda kv: -kv[1]["n"]))}


def line(s):
    """One line for the audit report and the card."""
    if not s or not (s.get("fired") or s.get("cold") or s.get("hibernated") or s.get("warmed")):
        return "Pre-cold compaction: no firings and no interactive chat went cold in this window"
    from . import realcost as R
    eur = lambda v: R.avg_text(v, s.get("t0"), s.get("t1"))             # noqa: E731
    pct = lambda v: "" if v is None else f" = {v}% of a week"           # noqa: E731
    n = lambda k, word: f"{k} {word}{'' if k == 1 else 's'}"            # noqa: E731
    out = (f"Pre-cold compaction: {n(s['fired'], 'firing')}, {s['back']} came back after the cache would have gone "
           f"cold: saved {eur(s['realised_usd'])}{pct(s['realised_pct'])} (realised")
    if s.get("early"):
        out += f", after {eur(s['lost_usd'])} lost on {s['early']} came back early"
    out += ")"
    if s.get("waiting"):
        out += f"; {eur(s['potential_usd'])}{pct(s['potential_pct'])} more if the other {s['waiting']} come back"
    if s.get("failed"):
        out += f"; {s['failed']} failed"
    if s.get("warmed") or s.get("hibernated"):
        out += (f"; workers: {s.get('warmed', 0)} warmed before a reset, {s.get('hibernated', 0)} done ones hibernated"
                + (" (plans " + ", ".join(f"{k} {v}" for k, v in s["plan"].items()) + ")" if s.get("plan") else ""))
    if s.get("cold"):
        out += (f". {n(s['cold'], 'chat')} went cold uncompacted ({eur(s['cold_usd'])}{pct(s['cold_pct'])}): "
                + ", ".join(f"{k} {v['n']}" for k, v in s["cold_why"].items()))
    return out


# ── Antigravity (`agy`) weighted-token telemetry & readout ───────────────
AGY_W = {"in": 1.0, "cr": 0.1, "out": 5.0}      # matches panes/gemini_usage.py _W (agy has no cache_write)


def agy_weighted(tok_in=0, cr=0, out=0):
    """Weighted token cost for one Antigravity request/turn (matches gemini_usage._W)."""
    return round(float(tok_in or 0) * AGY_W["in"] + float(cr or 0) * AGY_W["cr"] + float(out or 0) * AGY_W["out"])


def agy_compact_estimate(ctx, summary_out, ctx_after, tok_in=2500):
    """Weighted-token saving estimate for one agy pre-cold compaction of `ctx` tokens."""
    cold_w = round(float(ctx or 0) * AGY_W["in"])
    comp_w = agy_weighted(tok_in=tok_in, cr=ctx or 0, out=summary_out or 0)
    after_w = round(float(ctx_after or 0) * AGY_W["in"])
    return {"cold_w": cold_w, "compact_w": comp_w, "after_w": after_w, "save_w": cold_w - comp_w - after_w}


def agy_summary(p, t0, t1):
    """Measured Antigravity prompt-cache warming, pre-cold compaction, hit rates, and net weighted-token savings."""
    rs = [r for r in rows(p, since=t0 - 86400) if _is_agy(r) or r.get("ev") in ("warm_done", "agy_turn")]
    in_win = [r for r in rs if t0 <= r.get("t", 0) < t1]

    warms = [r for r in in_win if r.get("ev") == "warm" and r.get("how") == "agy"]
    warm_done = [r for r in in_win if r.get("ev") == "warm_done" and r.get("how") == "agy"]
    warm_fail = [r for r in in_win if r.get("ev") == "warm-fail" and r.get("how") == "agy"]

    w_hits = sum(1 for r in warm_done if r.get("hit"))
    w_misses = sum(1 for r in warm_done if r.get("ok", True) and not r.get("hit"))
    w_err = sum(1 for r in warm_done if not r.get("ok", True))
    w_cost = sum(int(r.get("weighted_cost") or agy_weighted(r.get("in"), r.get("cr"), r.get("out"))) for r in warm_done)

    # Pre-cold compactions for google/agy
    fire = {r["id"]: r for r in in_win if r.get("ev") == "fire" and _is_agy(r)}
    done = {r["id"]: r for r in rs if r.get("ev") == "done" and r.get("id") in fire}
    back = {}
    for r in rs:
        if r.get("ev") == "back" and r.get("id") in fire:
            back.setdefault(r["id"], r)

    c_back = c_early = c_fail = c_wait = 0
    c_cost_w = c_realised_w = c_potential_w = 0
    for i, f in fire.items():
        d = done.get(i)
        if not d:
            c_wait += 1
            continue
        if not d.get("ok", True):
            c_fail += 1
            continue
        est = d.get("est_w") or agy_compact_estimate(
            d.get("pre") or f.get("ctx") or 0, d.get("post") or 0, d.get("ctx_after") or 0, d.get("tok_in") or 2500
        )
        c_cost_w += int(est.get("compact_w") or 0)
        b = back.get(i)
        if b and b.get("after"):
            c_back += 1
            c_realised_w += int(est.get("save_w") or 0)
        elif b:
            c_early += 1
            c_realised_w -= int(est.get("compact_w") or 0)
        else:
            c_wait += 1
            c_potential_w += int(est.get("save_w") or 0)

    # Subsequent real turns (empirical hit curve + measured warm-ping savings)
    turns = [r for r in in_win if r.get("ev") == "agy_turn"]
    warm_saved_turns = sum(1 for r in turns if (r.get("warm_saved_w") or 0) > 0)
    warm_saved_w = sum(int(r.get("warm_saved_w") or 0) for r in turns)
    warm_net_w = warm_saved_w - w_cost
    net_saved_w = warm_net_w + c_realised_w

    by_role = {}
    for r in warm_done:
        rl = by_role.setdefault(r.get("role") or "unknown", {"pings": 0, "hits": 0, "misses": 0, "warm_cost_w": 0,
                                                             "warm_saved_w": 0, "compacts": 0, "compact_net_w": 0})
        rl["pings"] += 1
        if r.get("hit"):
            rl["hits"] += 1
        elif r.get("ok", True):
            rl["misses"] += 1
        rl["warm_cost_w"] += int(r.get("weighted_cost") or 0)
    for r in turns:
        if r.get("warm_saved_w"):
            rl = by_role.setdefault(r.get("role") or "unknown", {"pings": 0, "hits": 0, "misses": 0, "warm_cost_w": 0,
                                                                 "warm_saved_w": 0, "compacts": 0, "compact_net_w": 0})
            rl["warm_saved_w"] += int(r.get("warm_saved_w") or 0)
    for i, f in fire.items():
        rl = by_role.setdefault(f.get("role") or "unknown", {"pings": 0, "hits": 0, "misses": 0, "warm_cost_w": 0,
                                                             "warm_saved_w": 0, "compacts": 0, "compact_net_w": 0})
        rl["compacts"] += 1
        d, b = done.get(i), back.get(i)
        if d and d.get("ok", True) and b:
            est = d.get("est_w") or agy_compact_estimate(
                d.get("pre") or f.get("ctx") or 0, d.get("post") or 0, d.get("ctx_after") or 0, d.get("tok_in") or 2500
            )
            rl["compact_net_w"] += int(est["save_w"] if b.get("after") else -est["compact_w"])

    # Empirical cache survival by model & un-warmed idle-gap bucket
    by_model = {}
    for r in turns:
        if r.get("warmed") or r.get("compacted"):
            continue
        gap = float(r.get("gap_s") or 0)
        bkt = "<5m" if gap < 300 else "5-15m" if gap < 900 else "15-40m" if gap < 2400 else "40m+"
        m = by_model.setdefault(str(r.get("model") or "unknown"), {})
        st = m.setdefault(bkt, {"hits": 0, "total": 0})
        st["total"] += 1
        if r.get("hit"):
            st["hits"] += 1

    hit_denom = w_hits + w_misses
    return {
        "t0": t0, "t1": t1,
        "warm_sent": len(warms), "warm_done": len(warm_done), "warm_fail": len(warm_fail) + w_err,
        "warm_hits": w_hits, "warm_misses": w_misses,
        "warm_hit_rate": round(w_hits / hit_denom, 4) if hit_denom else None,
        "warm_cost_w": w_cost, "warm_saved_turns": warm_saved_turns, "warm_saved_w": warm_saved_w,
        "warm_net_w": warm_net_w,
        "compact_fired": len(fire), "compact_back": c_back, "compact_early": c_early,
        "compact_waiting": c_wait, "compact_failed": c_fail,
        "compact_cost_w": c_cost_w, "compact_realised_w": c_realised_w, "compact_potential_w": c_potential_w,
        "net_saved_w": net_saved_w,
        "turns_logged": len(turns),
        "by_role": by_role,
        "by_model": by_model,
    }


def agy_line(s):
    """One compact summary line for CLI / Usage readouts."""
    if not s or not (s.get("warm_sent") or s.get("compact_fired") or s.get("turns_logged")):
        return "Antigravity cache policy: no warm pings, pre-cold compactions, or measured idle turns in this window"
    hr = f"{100 * s['warm_hit_rate']:.0f}%" if s.get("warm_hit_rate") is not None else "n/a"
    return (
        f"Antigravity cache: {s['warm_sent']} warm ping(s) (hit rate {hr}: {s['warm_hits']} hit / {s['warm_misses']} miss, "
        f"cost {s['warm_cost_w']:,}w, saved {s['warm_saved_w']:,}w on {s['warm_saved_turns']} turn(s)); "
        f"{s['compact_fired']} pre-cold compact(s) ({s['compact_back']} realised, {s['compact_early']} early, {s['compact_waiting']} waiting, "
        f"realised {s['compact_realised_w']:+,}w); net {s['net_saved_w']:+,} weighted tok"
    )


def main(argv=None):
    import argparse
    import sys
    ap = argparse.ArgumentParser(description="Inspect the pre-cold / Antigravity cache ledger.")
    ap.add_argument("cmd", nargs="?", default="agy", choices=("agy", "claude"))
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--path", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    now = time.time()
    p = Path(args.path) if args.path else path()
    if args.cmd == "agy":
        s = agy_summary(p, now - args.days * 86400, now)
        if args.json:
            print(json.dumps(s, indent=2))
        else:
            print(agy_line(s))
            if s["by_role"]:
                print("By role:")
                for role, r in sorted(s["by_role"].items()):
                    print(f"  {role:20s} pings={r['pings']} (hit={r['hits']}/miss={r['misses']}) "
                          f"warm_net={r['warm_saved_w'] - r['warm_cost_w']:+,}w  compacts={r['compacts']} comp_net={r['compact_net_w']:+,}w")
            if s["by_model"]:
                print("Empirical un-warmed cache survival:")
                for m, bkts in sorted(s["by_model"].items()):
                    parts = [f"{b}:{v['hits']}/{v['total']}" for b, v in bkts.items()]
                    print(f"  {m:24s} " + "  ".join(parts))
    else:
        s = summary(p, now - args.days * 86400, now)
        print(json.dumps(s, indent=2) if args.json else line(s))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
