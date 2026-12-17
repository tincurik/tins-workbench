"""Compact subscription cost and meter-unit math (Wave W9: trimmed from 892 L)."""
import bisect, json, math, threading, time
from datetime import datetime, timezone
from pathlib import Path
from . import _swr
from ._live import keep

STATE = Path.home() / ".claude" / "workbench-agent"
FIT_FILE, POWER_FILE, GPU_LOGS = STATE / "realcost-fit.json", STATE / "realcost-power.json", Path.home() / "ai" / "logs" / "gpu-watchdog"
MONTH_S = 365.25 / 12 * 86400
WEEKS_PER_MONTH = MONTH_S / (7 * 86400)
RESET_TOL_S, DROP_PTS, MIN_RATE_PTS, CHUNK_POINTS = 600, 2, 10, 5
FIRST_TOKENS = datetime(2026, 9, 26, 13, 2, tzinfo=timezone.utc).timestamp()
ULTRA_AT = datetime(2026, 11, 2, 9, 9, tzinfo=timezone.utc).timestamp()
USD_PER_EUR, KWH_EUR, UNITS_PER_USD = 1.1216, 0.331, 1.38
METER_KIND = {"i": 1.29, "w": 1.29, "r": 0.51, "o": 2.08}
METER_FAMILY = {"opus": 1.0, "sonnet": 1.53, "fable": 2.06, "haiku": 1.0}
PLANS = (("Max", 0, ULTRA_AT, 100.0, "Max 100 EUR"), ("Ultra", ULTRA_AT, None, 200.0, "Ultra 200 EUR"))
FIT_DEFAULT = {"Max": {"usd_per_pct": 10.5, "lo": 10.0, "hi": 11.5}, "Ultra": {"usd_per_pct": 12.4, "lo": 11.0, "hi": 15.4}, "day_error": 0.25}
FLAT = (
    ("google", "Google AI Pro", "2026-09-09", None, 21.99, 0.0, "one.google.com"),
    ("google", "Google AI Ultra", "2026-11-25", None, 230.0, 0.0, "25-11"),
    ("openai", "OpenAI plan", "2026-09-06", "2026-10-24", 100.0 / USD_PER_EUR, 0.0, "03-10"),
    ("openai", "ChatGPT Go", "2026-10-20", None, 0.0, 0.0, "20-10"),
    ("api", "API credits", "2026-10-23", "2026-10-24", None, 100.0 / USD_PER_EUR, "$100 prepaid"),
    ("cloud", "Cloud session credit", "2026-10-23", None, 0.0, 0.0, "Anthropic credit"),
)
OPENAI_PLAN = ("2026-09-06", "2026-10-24", 100.0 / USD_PER_EUR)
_SWR = keep(globals(), "_SWR", dict)
_RATE_LOCK = keep(globals(), "_RATE_LOCK", threading.Lock)
_RATE_CACHE = keep(globals(), "_RATE_CACHE", lambda: {"at": 0.0, "data": None, "busy": False, "fails": 0, "next": 0.0})
STATE_TTL_S, SUMMARY_TTL_S, RATE_TTL_S = 120.0, 60.0, 60.0

def family(model):
    m = str(model or "").lower()
    for f in ("fable", "mythos", "sonnet", "haiku"):
        if f in m: return "fable" if f == "mythos" else f
    return "opus"

def meter_units(row, model):
    from . import quota as Q
    pin, pcr, pout = Q.price(model)
    w1 = row[6] if len(row) > 6 else 0
    k = METER_KIND
    usd = (k["i"] * row[0] * pin + k["w"] * (max(0, row[1] - w1) * pin * 1.25 + w1 * pin * 2.0) + k["r"] * row[2] * pcr + k["o"] * row[3] * pout) / 1e6
    return usd * METER_FAMILY[family(model)]

def _epoch(day): return datetime.fromisoformat(day).timestamp()
def plan_at(t): return next((p for p in PLANS if p[1] <= t and (p[2] is None or t < p[2])), PLANS[0])
def week_money(t): return plan_at(t)[3] / WEEKS_PER_MONTH
def eur_per_point(t): return week_money(t) / 100.0

def paid_between(a, b):
    return sum((min(b, b if hi is None else hi) - max(a, lo)) / MONTH_S * monthly for _n, lo, hi, monthly, _s in PLANS if min(b, b if hi is None else hi) > max(a, lo))

def plan_units_per_pct(fit, plan):
    f = fit[plan]; return float(f.get("units_per_pct") or f["usd_per_pct"] * UNITS_PER_USD)

def _pos_num(v): return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0

def load_fit():
    try:
        fit = json.loads(FIT_FILE.read_text(encoding="utf-8"))
        if isinstance(fit, dict) and all(isinstance(fit.get(k), dict) and _pos_num(fit[k].get("usd_per_pct"))
                                         and (fit[k].get("units_per_pct") is None or _pos_num(fit[k].get("units_per_pct")))
                                         for k in ("Ultra", "Max")):
            return fit
    except (OSError, ValueError): pass
    return FIT_DEFAULT

def load_samples():
    from . import quota as Q
    try:
        Q._load_samples()
        with Q._SAMPLES_LOCK: return list(Q._samples.get("rows") or [])
    except Exception: return []

def windows(samples, now=None):
    now = time.time() if now is None else float(now)
    pts = []
    for r in (samples or []):
        if not isinstance(r, dict): continue
        t, w, wr = r.get("t"), r.get("w"), r.get("wr")
        if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in (t, w, wr)) or not t or not wr:
            continue
        pts.append((float(t), float(w), float(wr)))
    pts.sort(key=lambda x: x[0])
    wins, cur = [], None
    for t, w, wr in pts:
        if cur is None or abs(wr - cur["end"]) > RESET_TOL_S or w < cur["last"] - DROP_PTS:
            if cur is not None: cur["closed"] = True
            cur = {"start": wr - 7 * 86400, "end": wr, "plan": plan_at(t)[0], "peak": w, "last": w, "capped": w >= 99.5, "cut": False, "closed": wr <= now}
            wins.append(cur)
        else:
            cur.update(peak=max(cur["peak"], w), last=w, capped=cur["capped"] or w >= 99.5, closed=cur["end"] <= now)
    return wins

def hourly_spend():
    from . import quota as Q
    by_h = {}
    try:
        for rec in list((Q._load_cache().get("files") or {}).values()):
            for hk, models in (list((rec.get("hours") or {}).items()) if isinstance(rec, dict) else ()):
                t = Q._hk_epoch(hk)
                if t is None or not isinstance(models, dict): continue
                for model, row in list(models.items()):
                    u = by_h.setdefault(t, [0.0, 0.0, 0.0]); u[0] += Q.cost(row, model); u[1] += meter_units(row, model)
    except Exception: pass
    return [(t, v[0], v[1], v[2]) for t, v in sorted(by_h.items())]

def _between(spend, a, b, asof):
    tot = units = est = 0.0; i = bisect.bisect_left(spend, (a - 3600,))
    while i < len(spend) and spend[i][0] < b:
        row = spend[i]; t, usd = row[0], row[1]
        span = max(1.0, min(3600.0, asof - t)); lo, hi = max(t, a), min(t + span, b)
        if hi > lo:
            sh = (hi - lo) / span
            tot += usd * sh; units += (row[2] if len(row) > 2 else usd) * sh; est += (row[3] if len(row) > 3 else 0.0) * sh
        i += 1
    return tot, units, est

def price_windows(wins, spend, now, fit=None):
    fit, oldest = fit or load_fit(), (spend[0][0] if spend else now)
    for w in wins:
        pt = eur_per_point(w["start"])
        w.update(week_eur=pt * 100.0, point_eur=pt, paid=paid_between(w["start"], w["end"]),
                 used=w["peak"] * pt, left=0.0 if w["closed"] else max(0.0, 100.0 - w["peak"]) * pt)
        w["sunk"] = max(0.0, w["paid"] - w["used"]) if w["closed"] else 0.0
        w["gift"] = max(0.0, w["used"] - w["paid"])
        w["list_usd"], w["units"], w["hidden_usd"] = _between(spend, w["start"], min(w["end"], now), now)
        if w["start"] >= max(FIRST_TOKENS, oldest - 3600) and w["peak"] >= MIN_RATE_PTS and w["list_usd"] > 0 and w["units"] > 0:
            w["usd_per_pct"], w["units_per_pct"], w["rate_from"] = w["list_usd"] / w["peak"], w["units"] / w["peak"], "window"
        else:
            w["usd_per_pct"], w["units_per_pct"], w["rate_from"] = float(fit[w["plan"]]["usd_per_pct"]), plan_units_per_pct(fit, w["plan"]), "fit"
        w["eur_per_usd"], w["eur_per_unit"] = pt / w["usd_per_pct"], pt / w["units_per_pct"]
    return wins

def _build_state():
    now = time.time(); return price_windows(windows(load_samples(), now), hourly_spend(), now)

def state(now=None, samples=None, spend=None, fit=None):
    if samples is None and spend is None and fit is None and now is None:
        return _swr.serve(_SWR, "wins", STATE_TTL_S, _build_state)[0]
    now = time.time() if now is None else now
    return price_windows(windows(load_samples() if samples is None else samples, now), hourly_spend() if spend is None else spend, now, fit)

def window_at(t, wins=None):
    wins = state() if wins is None else wins
    return wins[max(0, bisect.bisect_right([w["start"] for w in wins], t) - 1)] if wins else None

def eur_per_usd(t=None, wins=None):
    t = time.time() if t is None else t; w = window_at(t, wins)
    return w["eur_per_usd"] if (w is not None and w["start"] <= t < w["end"]) else (eur_per_point(t) / float(load_fit()[plan_at(t)[0]]["usd_per_pct"]))

def eur(usd, t=None, wins=None): return None if usd is None else float(usd) * eur_per_usd(t, wins)

def eur_per_unit(t=None, wins=None):
    t = time.time() if t is None else t; w = window_at(t, wins)
    return w["eur_per_unit"] if (w is not None and w["start"] <= t < w["end"]) else (eur_per_point(t) / plan_units_per_pct(load_fit(), plan_at(t)[0]))

def eur_tokens(row, model, t=None, wins=None): return meter_units(row, model) * eur_per_unit(t, wins)
def forward_eur_per_usd(now=None):
    now = time.time() if now is None else now; return eur_per_point(now) / float(load_fit()[plan_at(now)[0]]["usd_per_pct"])
def eur_estimate(usd, now=None): return None if usd is None else float(usd) * forward_eur_per_usd(now)

def text(v):
    if v is None: return "EUR ?"
    v = float(v)
    if v == 0: return "€0"
    if abs(v) < 0.01: return "<€0.01"
    return "€" + (f"{v:,.0f}" if abs(v) >= 100 else f"{v:.1f}".removesuffix(".0") if abs(v) >= 10 else f"{v:.2f}")

def usd_text(usd, t=None): return text(eur(usd, t))

def avg_rate(a=None, b=None):
    now = time.time()
    if a is None and b is None: return eur_per_usd(now)
    a, b = 0.0 if a is None else float(a), now if b is None else float(b)
    if b <= a: return eur_per_usd(a)
    es = us = 0.0
    for w in state() or []:
        lived, inside = min(w["end"], now) - w["start"], min(b, w["end"], now) - max(a, w["start"])
        if inside > 0 and lived > 0 and w["peak"] > 0:
            pts = w["peak"] * inside / lived; es += pts * w["point_eur"]; us += pts * w["usd_per_pct"]
    return es / us if us else eur_per_usd(a)

def avg_text(usd, a=None, b=None):
    try: return text(float(usd) * avg_rate(a, b))
    except (TypeError, ValueError): return str(usd)

def file_time(path):
    try: return Path(path).stat().st_mtime
    except OSError: return None

def real_text(usd): return text(float(usd) / USD_PER_EUR)

def flat_between(a, b, now=None):
    now, out = time.time() if now is None else now, {}
    for key, label, lo, hi, monthly, once, _s in FLAT:
        x, y = max(a, _epoch(lo)), min(b, _epoch(hi) if hi else b, now)
        amt = ((y - x) / MONTH_S * monthly if monthly and y > x else 0.0) + (once if a <= _epoch(lo) < min(b, now) else 0.0)
        if amt > 0:
            e = out.setdefault(key, {"label": label, "eur": 0.0}); e["eur"] = round(e["eur"] + amt, 2)
    return out

def read_power(logs=None, today=None):
    if logs is None:
        try: d = json.loads(POWER_FILE.read_text(encoding="utf-8")); return d if isinstance(d, dict) else {}
        except (OSError, ValueError): return {}
    days = {}
    for p in sorted(Path(logs).glob("samples-*.jsonl")):
        day, lo, hi = p.stem[8:], {}, {}
        if today and day >= today: continue
        try: lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError: continue
        for ln in lines:
            try: row = json.loads(ln)
            except ValueError: continue
            for g in (row.get("gpus") if isinstance(row, dict) and isinstance(row.get("gpus"), list) else ()):
                if not isinstance(g, dict): continue
                idx, e = g.get("i"), g.get("energy")
                if isinstance(idx, (int, str)) and isinstance(e, (int, float)) and not isinstance(e, bool):
                    lo[idx], hi[idx] = (e if idx not in lo else min(lo[idx], e)), (e if idx not in hi else max(hi[idx], e))
        kwh = sum(max(0.0, hi[i] - lo[i]) for i in lo) / 3.6e9
        if kwh > 0: days[day] = round(kwh, 6)
    return days

def power_days(): d = read_power(); return d["days"] if isinstance(d.get("days"), dict) else d
def power_eur(a, b):
    tot = 0.0
    for d, v in power_days().items():
        try:
            if not isinstance(v, bool) and a <= _epoch(d) < b: tot += float(v or 0) * KWH_EUR
        except (TypeError, ValueError): continue
    return round(tot, 2)
def openai_rate(events=None):
    if isinstance(events, (int, float)): return OPENAI_PLAN[2] / float(events) if float(events) > 0 else 0.0
    if not events: return 0.0
    lo, hi = _epoch(OPENAI_PLAN[0]), _epoch(OPENAI_PLAN[1])
    total = sum(usd or 0 for t, usd in events if lo <= t < hi)
    return (OPENAI_PLAN[2] * (hi - lo) / MONTH_S) / total if total else 0.0
def openai_in_plan(t): return (_epoch(OPENAI_PLAN[0]) <= t < _epoch(OPENAI_PLAN[1])) if isinstance(t, (int, float)) else (OPENAI_PLAN[0] <= str(t) < OPENAI_PLAN[1])
def switch_verdict(wins=None, now=None): return {"ok": True, "plan": plan_at(time.time() if now is None else now)[0], "verdict": "stay"}
def switch_text(v=None): return f"Plan: {(v or switch_verdict()).get('plan', 'Ultra')}"

def summary(now=None):
    now = time.time() if now is None else now; wins = state(now)
    return {"now": now, "plan": plan_at(now)[0], "eur_per_usd": round(eur_per_usd(now, wins), 4),
            "forward_eur_per_usd": round(forward_eur_per_usd(now), 4), "usd_per_eur": USD_PER_EUR,
            "windows": [{k: w.get(k) for k in ("start", "end", "plan", "peak", "paid", "used", "eur_per_usd")} for w in wins[-12:]],
            "flat": flat_between(now - 30 * 86400, now, now)}

def _route(q): return _swr.serve(_SWR, "summary", SUMMARY_TTL_S, summary)[0]

def _refresh_rate():
    try:
        now = time.time(); wins = state(now)
        snap = {"now": now, "eur_per_usd": eur_per_usd(now, wins), "forward": forward_eur_per_usd(now),
                "plan": plan_at(now)[0], "usd_per_eur": USD_PER_EUR, "windows": [[w["start"], w["end"], w["eur_per_usd"]] for w in wins]}
        with _RATE_LOCK: _RATE_CACHE.update(at=time.time(), data=snap, fails=0, next=0.0)
    except Exception:
        with _RATE_LOCK: _RATE_CACHE["fails"] += 1; _RATE_CACHE["next"] = time.time() + min(30.0 * (2 ** (_RATE_CACHE["fails"] - 1)), 600.0)
    finally:
        with _RATE_LOCK: _RATE_CACHE["busy"] = False

def _rate_route(q):
    now, spawn = time.time(), False
    with _RATE_LOCK:
        cached = _RATE_CACHE["data"]; fresh = cached is not None and (now - _RATE_CACHE["at"] < RATE_TTL_S)
        if not fresh and not _RATE_CACHE["busy"] and now >= _RATE_CACHE["next"]: _RATE_CACHE["busy"] = spawn = True
        busy = _RATE_CACHE["busy"]
    if spawn:
        try: threading.Thread(target=_refresh_rate, daemon=True, name="realcost-rate").start()
        except RuntimeError:
            with _RATE_LOCK: _RATE_CACHE["busy"] = False
    if cached is not None: return dict(cached, now=now, stale=not fresh, refreshing=busy)
    fwd = forward_eur_per_usd(now)
    return {"now": now, "eur_per_usd": fwd, "forward": fwd, "plan": plan_at(now)[0], "usd_per_eur": USD_PER_EUR, "windows": [], "stale": True, "refreshing": True}

ROUTES = {"/api/realcost/summary": _route, "/api/realcost/rate": _rate_route}
