"""Plan meters, org usage pool & transcript spend cache (Wave W9: lean facade over org_pool + accounts)."""
from datetime import datetime, timedelta, timezone
import json, math, os, shutil, subprocess, threading, time
from pathlib import Path

import accounts, atomic, org_pool
from . import _live, _meter, realcost as _real

_fetch_limits, _append_sample = _meter.fetch_limits, _meter.append_sample

PANE = {"id": "quota", "hideFromNav": True, "title": "Usage", "order": 91, "scope": "workspace",
        "hint": "Plan meters, when they run out, and where the tokens went"}

HOME = Path.home() / ".claude"
PROJECTS, STATE = HOME / "projects", HOME / "workbench-agent"
CACHE, SAMPLES, CAPS_FILE, LABELS_FILE = STATE / "token-usage.json", _meter.samples_path(), STATE / "quota-caps.json", STATE / "usage-labels.json"

LIMITS_TTL, SAMPLE_EVERY, SAMPLE_KEEP_S = 60.0, _meter.SAMPLE_EVERY, 35 * 86400
SCAN_TTL, HISTORY_DAYS, LIMITS_WAIT_AFTER, AUTH_TTL = 90.0, 35, 300.0, 120.0
WEIGHT = {"in": 1.0, "cw": 1.25, "cr": 0.1, "out": 5.0}
SCOPED_WEIGHT = {"in": 1.0, "cw": 1.0, "cr": 0.0, "out": 1.0}
BANDS = ((0.85, "room"), (1.15, "track"), (1.5, "over"))
MIN_PCT, MIN_POINTS, MAX_POINTS, MIN_SPAN, MIN_R2, DROP_PCT = 4.0, 3, 60, 6.0, 0.75, 5

PRICE = {
    "fable-5-1": (10.0, 0.25, 50.0), "mythos-5-1": (10.0, 0.25, 50.0), "fable": (10.0, 1.00, 50.0), "mythos": (10.0, 1.00, 50.0),
    "opus-5-5": (4.0, 0.20, 20.0), "opus": (5.0, 0.50, 25.0),
    "sonnet-5-5": (2.0, 0.10, 10.0), "sonnet-4-6": (3.0, 0.30, 15.0), "sonnet": (2.0, 0.20, 10.0),
    "haiku-5-5": (0.50, 0.05, 2.50), "haiku": (1.0, 0.10, 5.0),
}
PRICE_DEFAULT = PRICE["opus"]

_lim = _live.keep(globals(), "_lim", lambda: {"at": 0.0, "data": None})
_samples = {"loaded": False, "rows": [], "last_write": 0.0, "pos": 0, "path": None}
_capmem = {"mtime": None, "rows": {}}
_L, _LB, _WALK = _live.keep(globals(), "_L", threading.Lock), _live.keep(globals(), "_LB", threading.Lock), _live.keep(globals(), "_WALK", threading.Lock)
_SAMPLES_LOCK = _live.keep(globals(), "_SAMPLES_LOCK", threading.Lock)
_STATE_AGG = _live.keep(globals(), "_STATE_AGG", lambda: {"key": None, "data": None, "busy": False, "at": 0.0})
_STATE_AGG_LOCK = _live.keep(globals(), "_STATE_AGG_LOCK", threading.Lock)
_DISK_LIM = _live.keep(globals(), "_DISK_LIM", lambda: {"sig": None, "data": None, "at": 0.0})
_scan = {"cache": None, "at": 0.0, "busy": False, "err": None, "ms": 0, "dirty": False}
_LABELS, _LABELS_LOCK = {"at": 0.0, "map": None, "disk": False}, threading.Lock()
_auth_cache = _live.keep(globals(), "_auth_cache", lambda: {"at": 0.0, "val": None, "busy": False})
_AUTH_LOCK = _live.keep(globals(), "_AUTH_LOCK", threading.Lock)
_LOGIN_PROC = _live.keep(globals(), "_LOGIN_PROC", lambda: {"proc": None, "at": 0.0})

def price(model):
    m = str(model or "").lower()
    for k in ("fable-5-1", "mythos-5-1", "opus-5-5", "sonnet-5-5", "sonnet-4-6", "haiku-5-5", "fable", "mythos", "opus", "sonnet", "haiku"):
        if k in m: return PRICE[k]
    return PRICE_DEFAULT

def cost(row, model):
    pin, pcr, pout = price(model)
    cw1h = row[6] if len(row) > 6 else 0
    return (row[0] * pin + max(0, row[1] - cw1h) * pin * 1.25 + cw1h * pin * 2.0 + row[2] * pcr + row[3] * pout) / 1e6

def _load_capmem():
    try: m = CAPS_FILE.stat().st_mtime
    except OSError: m = None
    if m is None: _capmem.update(mtime=None, rows={})
    elif m != _capmem["mtime"]:
        try:
            d = json.loads(CAPS_FILE.read_text(encoding="utf-8"))
            _capmem["rows"] = d if isinstance(d, dict) else {}
        except (OSError, ValueError): _capmem["rows"] = {}
        _capmem["mtime"] = m
    return _capmem["rows"]

def _remember_cap(kind, out):
    if not out or out.get("cap") is None or out.get("method") == "carried": return
    mem, rank = _load_capmem(), {"fit": 2, "rough": 1}
    if rank.get(out.get("method"), 0) < rank.get((mem.get(kind) or {}).get("method"), 0): return
    mem[kind] = {k: out.get(k) for k in ("cap", "method", "n", "r2", "span")} | {"at": time.time()}
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        atomic.write_text(CAPS_FILE, json.dumps(mem, indent=1))
        _capmem["mtime"] = CAPS_FILE.stat().st_mtime
    except OSError: pass

def _carry(kind, out, pct):
    mem = (_load_capmem() or {}).get(kind)
    if not mem or not mem.get("cap"): return out
    live, have = out.get("method"), mem.get("method")
    if live is not None and not (live == "rough" and have == "fit"): return out
    cap = mem["cap"]; spent = round(cap * pct / 100.0)
    return dict(out, cap=cap, method="carried", carried_from=have, carried_at=mem.get("at"),
                at_pct=round(cap / 100.0), spent=spent, left=max(0, round(cap - spent)))

def _load_samples():
    with _SAMPLES_LOCK:
        if _samples["path"] != str(SAMPLES): _samples.update(rows=[], pos=0, path=str(SAMPLES))
        rows = _samples["rows"]
        try:
            with open(SAMPLES, "rb") as f:
                f.seek(0, 2)
                if f.tell() < _samples["pos"]: rows.clear(); _samples["pos"] = 0
                f.seek(_samples["pos"]); data = f.read()
        except OSError: data = b""
        end = data.rfind(b"\n") + 1
        for line in data[:end].splitlines():
            try: row = json.loads(line.decode("utf-8").strip("\x00"))
            except ValueError: continue
            if isinstance(row, dict) and isinstance(row.get("t"), (int, float)) and not isinstance(row.get("t"), bool) and math.isfinite(row["t"]) and not _meter.from_future(row["t"]):
                rows.append(row)
        _samples["pos"] += end
        cut = time.time() - SAMPLE_KEEP_S
        if rows and rows[0].get("t", 0) < cut: rows[:] = [r for r in rows if r.get("t", 0) >= cut]
        _samples["loaded"] = True

def _record_sample(lim):
    if lim and not lim.get("error") and not lim.get("stale"): _append_sample(lim); _load_samples()

def _disk_limits():
    try:
        st = _meter.RAW_CACHE.stat(); sig = (str(_meter.RAW_CACHE), st.st_mtime_ns, st.st_size)
    except OSError: return None, 0.0
    if _DISK_LIM["sig"] != sig:
        disk, at = _meter.cached_limits(max_age_s=None)
        _DISK_LIM.update(sig=sig, data=disk, at=at or 0.0)
    return _DISK_LIM["data"], _DISK_LIM["at"]

def _plan_changed(d):
    if not isinstance(d, dict) or d.get("error") or d.get("pending"): return False
    lp, lt = _meter._creds_plan_sig(); op, ot = str(d.get("plan") or ""), str(d.get("tier") or "")
    return bool((op and lp and op != lp) or (ot and lt and ot != lt))

def reset_plan_cache():
    _meter.invalidate_plan_cache(); _lim.update(at=0.0, data=None); _DISK_LIM.update(sig=None, data=None, at=0.0)
    with _AUTH_LOCK: _auth_cache.update(at=0.0, val=None, busy=False)

def _sync_org_cache(d, now):
    if isinstance(d, dict) and not d.get("error") and not d.get("pending"):
        ss, wk = d.get("session") or {}, d.get("week") or {}
        org_pool.CACHE.put("claude:default", {"ok": True, "five": {"used_pct": ss.get("pct"), "resets_at": ss.get("resets_at")},
                                              "week": {"used_pct": wk.get("pct"), "resets_at": wk.get("resets_at")},
                                              "plan": d.get("plan"), "tier": d.get("tier")}, now=now)

def _limits_impl(force=False, wait=True):
    now, d = time.time(), _lim["data"]
    if _plan_changed(d): reset_plan_cache(); d, force = None, True
    use_disk = (not wait) or (_fetch_limits is _meter.fetch_limits)
    disk, disk_at = _disk_limits() if use_disk else (None, 0.0)
    sb = _meter.shared_backoff(now) if use_disk and not force else None
    if disk and (not d or d.get("error") or d.get("pending") or disk_at > (d.get("fetched") or 0.0)):
        stale_why = (sb.get("error") or "usage endpoint backing off") if (sb and now - disk_at >= LIMITS_TTL and float(sb.get("at") or disk_at) >= disk_at) else None
        d = dict(disk, stale=stale_why) if stale_why else dict(disk)
        _lim.update(data=d, at=disk_at); _sync_org_cache(d, disk_at or now)
        if not stale_why and _fetch_limits is _meter.fetch_limits: _meter._fails.update(n=0, next=0.0, last="")
    if not wait:
        if force or not d or d.get("pending") or now - _lim["at"] >= LIMITS_TTL:
            if force or not (sb and d and float(sb.get("at") or 0.0) >= (d.get("fetched") or 0.0)): _refresh_limits(force=force)
        return d if (d and not d.get("pending")) else {"pending": True, "stale": True, "refreshing": True}
    if not force and d and not d.get("pending"):
        age = now - _lim["at"]
        if age < LIMITS_TTL: return d
        if age < LIMITS_WAIT_AFTER:
            if not (sb and float(sb.get("at") or 0.0) >= (d.get("fetched") or 0.0)): _refresh_limits()
            return d
    return _ask_limits(force)

def _limits(force=False): return _limits_impl(force=force, wait=True)
_DEFAULT_LIMITS = _limits
def _http_limits(force=False): return _limits_impl(force=force, wait=False) if _limits is _DEFAULT_LIMITS else _limits(force)

def _refresh_limits(force=False):
    if not _LB.acquire(blocking=False): return
    def run():
        try: _ask_limits(force)
        finally: _LB.release()
    try: threading.Thread(target=run, daemon=True, name="quota-limits").start()
    except RuntimeError: _LB.release()

def _ask_limits(force):
    with _L:
        now = time.time()
        if not force and _lim["data"] and not _lim["data"].get("pending") and now - _lim["at"] < LIMITS_TTL:
            return _lim["data"]
        d = _fetch_limits(force=True) if force else _fetch_limits()
        if d.get("error"):
            prev = _lim["data"] if (_lim["data"] and not _lim["data"].get("error") and not _lim["data"].get("pending")) else _disk_limits()[0]
            if prev: d = dict(prev, stale=d["error"])
        _lim.update(data=d, at=now); _sync_org_cache(d, now); _record_sample(d)
        return d

def _load_cache():
    if _scan["cache"] is None:
        try: d = json.loads(CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError): d = None
        ok = isinstance(d, dict) and d.get("v") == 5 and isinstance(d.get("files"), dict)
        _scan["cache"] = d if ok else {"v": 5, "files": {}}
        if not ok: _scan["dirty"] = True
    return _scan["cache"]

def _save_cache():
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        atomic.write_text(CACHE, json.dumps(_scan["cache"], separators=(",", ":"))); _scan["dirty"] = False
    except OSError: pass

def _hour_key(ts):
    try: return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
    except ValueError: return None

def _add(bucket, model, vals):
    cur = bucket.setdefault(model, [0, 0, 0, 0, 0, 0, 0])
    for i, v in enumerate(vals): cur[i] += v

def _scan_file(path, rec, cutoff_key, owner):
    try: size = os.path.getsize(path)
    except OSError: return
    off = rec.get("off", 0)
    if size < off: rec.update(off=0, hours={}, ids={}); off = 0
    hours, ids = rec.setdefault("hours", {}), rec.setdefault("ids", {})
    rec.setdefault("project", Path(path).parent.name)
    try:
        with open(path, "rb") as f: f.seek(off); raw = f.read()
    except OSError: return
    end = raw.rfind(b"\n") + 1
    for line in raw[:end].splitlines():
        if b'"usage"' not in line: continue
        try: row = json.loads(line)
        except ValueError: continue
        if not isinstance(row, dict) or row.get("type") != "assistant": continue
        msg = row.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict): continue
        u, cc = msg["usage"], msg["usage"].get("cache_creation")
        if cc is not None and not isinstance(cc, dict): continue
        hk = _hour_key(row.get("timestamp"))
        if not hk or hk < cutoff_key: continue
        mid = msg.get("id") or row.get("uuid")
        if mid is not None:
            mid = mid if isinstance(mid, str) else json.dumps(mid, sort_keys=True)
            if mid in owner and owner[mid] != path: continue
            owner[mid] = path
            if mid in ids: continue
            ids[mid] = hk
        cc = cc or {}
        try:
            vals = [int(u.get("input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0),
                    int(u.get("cache_read_input_tokens") or 0), int(u.get("output_tokens") or 0), 0, 1,
                    int(cc.get("ephemeral_1h_input_tokens") or 0)]
        except (TypeError, ValueError): continue
        _add(hours.setdefault(hk, {}), str(msg.get("model") or "unknown"), vals)
    rec["off"], rec["size"] = off + end, size

def _walk(force=False):
    now = time.time()
    if _meter.from_future(now) or (not force and now - _scan["at"] < SCAN_TTL) or not _WALK.acquire(blocking=False): return
    _scan["busy"], t0 = True, time.time()
    try:
        files = _load_cache()["files"]
        cutoff = datetime.fromtimestamp(now - HISTORY_DAYS * 86400, timezone.utc).strftime("%Y-%m-%dT%H")
        owner = {mid: p for p, rec in files.items() for mid in (rec.get("ids") or {})}
        seen = set()
        if PROJECTS.is_dir():
            for root, _dirs, names in os.walk(PROJECTS):
                for n in names:
                    if not n.endswith(".jsonl"): continue
                    p = os.path.join(root, n)
                    try: st = os.stat(p)
                    except OSError: continue
                    seen.add(p); rec = files.get(p)
                    if rec and rec.get("size") == st.st_size and rec.get("mtime") == st.st_mtime: continue
                    if st.st_mtime < now - HISTORY_DAYS * 86400 and not rec:
                        files[p], _scan["dirty"] = {"size": st.st_size, "mtime": st.st_mtime, "off": st.st_size, "hours": {}, "ids": {}}, True
                        continue
                    rec = files.setdefault(p, {"off": 0, "hours": {}, "ids": {}})
                    had = (rec.get("off"), rec.get("size"), rec.get("mtime"))
                    _scan_file(p, rec, cutoff, owner); rec["mtime"] = st.st_mtime
                    if (rec.get("off"), rec.get("size"), rec["mtime"]) != had: _scan["dirty"] = True
        for p in [p for p in files if p not in seen]: del files[p]; _scan["dirty"] = True
        for rec in files.values():
            for d in (rec.get("hours") or {}, rec.get("ids") or {}):
                for k in [k for k, v in d.items() if (k if isinstance(v, dict) else v) < cutoff]: del d[k]; _scan["dirty"] = True
        _scan.update(at=time.time(), ms=round((time.time() - t0) * 1000), err=None)
        if _scan.get("dirty", True) or not CACHE.exists(): _save_cache()
    except Exception as e: _scan["err"] = str(e)  # noqa: BLE001
    finally: _scan["busy"] = False; _WALK.release()

def _kick(force=False):
    if not _scan["busy"] and (force or time.time() - _scan["at"] >= SCAN_TTL):
        threading.Thread(target=_walk, args=(force,), daemon=True).start()

def _hk_epoch(hk):
    try: return datetime.strptime(hk, "%Y-%m-%dT%H").replace(tzinfo=timezone.utc).timestamp()
    except ValueError: return None

def _weighted(row, w=WEIGHT): return row[0] * w["in"] + row[1] * w["cw"] + row[2] * w["cr"] + row[3] * w["out"]

def _labels_from_disk():
    try:
        d = json.loads(LABELS_FILE.read_text(encoding="utf-8"))
        return {k: tuple(v) for k, v in d.items() if isinstance(v, list) and len(v) == 2}
    except (OSError, ValueError, AttributeError): return None

def _build_labels(release):
    try:
        from panes import hours as hourslib
        new = hourslib.session_labels()
        if new != _LABELS["map"]:
            try: LABELS_FILE.parent.mkdir(parents=True, exist_ok=True); atomic.write_text(LABELS_FILE, json.dumps(new))
            except OSError: pass
        _LABELS["map"] = new
    except Exception: pass
    finally:
        _LABELS["map"] = _LABELS["map"] if _LABELS["map"] is not None else {}
        _LABELS["at"], _LABELS["disk"] = time.time(), False
        if release: _LABELS_LOCK.release()

def _labels():
    if _LABELS["map"] is not None and time.time() - _LABELS["at"] < SCAN_TTL: return _LABELS["map"]
    if _LABELS["map"] is None:
        kept = _labels_from_disk()
        if kept is not None: _LABELS["map"], _LABELS["disk"] = kept, True
    if _LABELS["map"] is not None:
        if _LABELS_LOCK.acquire(blocking=False):
            try: threading.Thread(target=_build_labels, args=(True,), daemon=True, name="quota-labels").start()
            except RuntimeError: _LABELS_LOCK.release()
        return _LABELS["map"]
    with _LABELS_LOCK:
        if _LABELS["map"] is None: _build_labels(False)
    return _LABELS["map"]

def _sid_of(key):
    parts = str(key).replace("\\", "/").split("/")
    if len(parts) >= 3 and parts[-2] == "subagents": return parts[-3]
    return parts[-1][:-6] if parts[-1].endswith(".jsonl") else parts[-1]

def _project_label(name):
    try: return __import__("panes.hours", fromlist=["project_label"]).project_label(name)
    except Exception: return "workspace"

def _hourly():
    c, lab, out = _load_cache(), _labels(), []
    for key, rec in list((c.get("files") or {}).items()):
        if not isinstance(rec, dict): continue
        hit = lab.get(_sid_of(key))
        proj, cat = (hit[0], hit[1]) if hit else (_project_label(rec.get("project") or "?"), "misc")
        hours = rec.get("hours")
        for hk, models in (list(hours.items()) if isinstance(hours, dict) else ()):
            t = _hk_epoch(hk)
            if t is not None and isinstance(models, dict):
                for model, row in list(models.items()):
                    if isinstance(row, list) and len(row) >= 4: out.append((t, proj, cat, model, row))
    return out

def _agg(rows, t0, t1):
    by_m, by_p, tot, dol, eur_m, wins, tot_c, tot_e = {}, {}, [0] * 7, {}, {}, _real.state(), 0.0, 0.0
    for t, proj, cat, model, row in rows:
        if t < t0 or t >= t1: continue
        m, p = by_m.setdefault(model, [0] * 7), by_p.setdefault(proj, [0] * 7)
        for i, v in enumerate(row[:7]): m[i] += v; p[i] += v; tot[i] += v
        c, e = cost(row, model), _real.eur_tokens(row, model, t, wins)
        tot_c += c; tot_e += e
        for k in (("m", model), ("p", proj), ("c", cat), ("pc", proj, cat)): dol[k] = dol.get(k, 0.0) + c
        for k in (("m", model), ("p", proj), ("c", cat)): eur_m[k] = eur_m.get(k, 0.0) + e
    pack = lambda d, kind: sorted(({"name": k, "in": v[0], "cw": v[1], "cr": v[2], "out": v[3], "think": v[4], "msgs": v[5],
                                    "w": round(_weighted(v)), "cost": round(dol.get((kind, k), 0.0), 2),
                                    "eur": round(eur_m.get((kind, k), 0.0), 2)} for k, v in d.items()), key=lambda r: -r["cost"])
    projs = pack(by_p, "p")
    for r in projs: r["cat"] = max(("study", "rehearse", "projects", "misc"), key=lambda c: dol.get(("pc", r["name"], c), 0.0))
    return {"models": pack(by_m, "m"), "projects": projs,
            "cats": sorted(({"name": c, "cost": round(dol.get(("c", c), 0.0), 2), "eur": round(eur_m.get(("c", c), 0.0), 2)}
                            for c in ("study", "rehearse", "projects", "misc")), key=lambda r: -r["cost"]),
            "cost": round(tot_c, 2), "eur": round(tot_e, 2),
            "total": {"in": tot[0], "cw": tot[1], "cr": tot[2], "out": tot[3], "think": tot[4], "msgs": tot[5], "w": round(_weighted(tot))}}

def _daily(rows, days, now):
    today, out, dol, tot, real, wins = datetime.now().date(), {}, {}, {}, {}, _real.state()
    for t, _p, _c, model, row in rows:
        d = datetime.fromtimestamp(t).date()
        if 0 <= (today - d).days < days:
            k = str(d)
            out.setdefault(k, {})[model] = out.get(k, {}).get(model, 0) + _weighted(row)
            dol.setdefault(k, {})[model] = dol.get(k, {}).get(model, 0.0) + cost(row, model)
            real.setdefault(k, {})[model] = real.get(k, {}).get(model, 0.0) + _real.eur_tokens(row, model, t, wins)
            tt = tot.setdefault(k, [0] * 7)
            for i, v in enumerate(row[:7]): tt[i] += v
    return [{"day": (d := str(today - timedelta(days=i))), "models": {k: round(v) for k, v in (out.get(d) or {}).items()},
             "costs": {k: round(v, 3) for k, v in (dol.get(d) or {}).items()}, "cost": round(sum((dol.get(d) or {}).values()), 2),
             "eurs": {k: round(v, 3) for k, v in (real.get(d) or {}).items()}, "eur": round(sum((real.get(d) or {}).values()), 2),
             "in": (tt := tot.get(d) or [0] * 7)[0], "cw": tt[1], "cr": tt[2], "out": tt[3], "think": tt[4],
             "msgs": tt[5], "cw1h": tt[6], "w": round(_weighted(tt))} for i in range(days - 1, -1, -1)]

def _simple(meter, now):
    pct, reset = meter.get("pct"), meter.get("resets_at")
    if pct is None: return None
    if reset and reset <= now:
        return {"pct": None, "resets_at": None, "start": None, "elapsed_h": None, "left_h": None, "rate": None,
                "end_pct": None, "ratio": None, "status": "unknown", "runout_at": None, "ended_at": reset, "ended_pct": pct,
                "note": "the window that read %g%% reset at %s; the new one has no reading yet" % (pct, datetime.fromtimestamp(reset).strftime("%H:%M"))}
    if not reset:
        return {"pct": pct, "resets_at": None, "start": None, "elapsed_h": 0.0, "left_h": None, "rate": 0.0,
                "end_pct": pct, "ratio": pct / 100.0, "status": "room", "runout_at": None}
    start = reset - meter["window_s"]
    el, left = max((now - start) / 3600.0, 1e-6), max((reset - now) / 3600.0, 0.0)
    rate = pct / el; end_pct = pct + rate * left; ratio = end_pct / 100.0
    status = "room" if pct <= 0 else next((n for cut, n in BANDS if ratio < cut), "hard")
    if el < max(0.5, (meter["window_s"] / 3600.0) * 0.06): status = "early"
    runout = (now + (100 - pct) / rate * 3600) if rate > 0 and end_pct >= 100 and status != "early" else None
    return {"pct": pct, "resets_at": reset, "start": start, "elapsed_h": round(el, 2), "left_h": round(left, 2),
            "rate": round(rate, 3), "end_pct": round(end_pct, 1), "ratio": round(ratio, 3), "status": status, "runout_at": runout}

def _verdicts(lim, now):
    if not lim or ((lim.get("error") or lim.get("pending")) and not lim.get("session")) or not lim.get("session") or not lim.get("week"):
        return None
    return {"session": _simple(lim["session"], now), "week": _simple(lim["week"], now),
            "scoped": [dict(_simple({"pct": s.get("pct"), "resets_at": s.get("resets_at"), "window_s": 7 * 86400}, now) or {}, name=s.get("name", ""))
                       for s in (lim.get("scoped") or []) if isinstance(s, dict)]}

def _w_between(rows, t0, t1, w=WEIGHT, asof=None):
    tot = 0.0
    for t, _p, _c, m, row in rows:
        span = 3600.0 if asof is None else max(1.0, min(3600.0, asof - t))
        lo, hi = max(t, t0), min(t + span, t1)
        if hi > lo: tot += (cost(row, m) * 1e6 if w is None else _weighted(row, w)) * ((hi - lo) / span)
    return tot

def _fit(pts):
    n = len(pts)
    if n < MIN_POINTS: return None
    mx, my = sum(p["pct"] for p in pts) / n, sum(p["w"] for p in pts) / n
    sxx, sxy = sum((p["pct"] - mx) ** 2 for p in pts), sum((p["pct"] - mx) * (p["w"] - my) for p in pts)
    if sxx <= 0 or sxy <= 0: return None
    syy = sum((p["w"] - my) ** 2 for p in pts)
    return {"cap": round((sxy / sxx) * 100), "r2": round((sxy * sxy) / (sxx * syy) if syy > 0 else 1.0, 3),
            "span": round(max(p["pct"] for p in pts) - min(p["pct"] for p in pts), 1)}

def _family(name): return next((f for f in ("fable", "opus", "sonnet", "haiku") if f in str(name or "").lower()), None)

def _cap(meter, key, rows, samples, now, fam=None, kind=None, dollars=False):
    if not dollars:
        tok = _cap(meter, key, rows, samples, now, fam, kind, dollars="tokens")
        usd = _cap(meter, key, rows, samples, now, fam, "usd-v1:" + str(kind), dollars=True)
        if tok is not None and usd is not None:
            tok["api_usd"] = {k: (v / 1e6 if k in ("cap", "used", "spent", "left", "at_pct") and v is not None else v)
                              for k, v in usd.items() if k not in ("weights", "rough")} | {"unit": "usd"}
        return tok
    pct, reset = meter.get("pct"), meter.get("resets_at")
    if pct is None or not reset: return None
    start, rkey, wt = reset - meter["window_s"], ("sr" if key == "s" else "wr"), WEIGHT
    if fam: rows, wt = [r for r in rows if fam in str(r[3]).lower()], SCOPED_WEIGHT
    if dollars is True: wt = None
    def read(r):
        v = (r.get("sc") or {}).get(key) if key not in ("s", "w") else r.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None
    seen = [r for r in samples if isinstance(r.get(rkey), (int, float)) and not isinstance(r.get(rkey), bool) and abs(r[rkey] - reset) < 300 and read(r) is not None]
    for i in range(len(seen) - 1, 0, -1):
        if (read(seen[i]) or 0) < (read(seen[i - 1]) or 0) - DROP_PCT: seen, start = seen[i:], max(start, seen[i]["t"]); break
    pts = [{"t": r["t"], "pct": read(r), "w": round(w), "cap": w / (read(r) / 100.0)}
           for r in [r for r in seen if (read(r) or 0) >= MIN_PCT][-MAX_POINTS:] if (w := _w_between(rows, start, r["t"], wt, asof=now)) > 0]
    out = {"used": round(_w_between(rows, start, now, wt, asof=now)), "pct": pct, "start": start, "n": len(pts), "weights": wt,
           "start_from": "a drop in the reading" if start > reset - meter["window_s"] else "the endpoint's reset stamp"}
    if not pts: out["cap"] = None; return _carry(kind, out, pct)
    caps = sorted(p["cap"] for p in pts); mid = len(caps) // 2
    rough = caps[mid] if len(caps) % 2 else (caps[mid - 1] + caps[mid]) / 2
    fit = _fit(pts)
    out.update(cap=fit["cap"], method="fit", r2=fit["r2"], span=fit["span"]) if (fit and fit["span"] >= MIN_SPAN and fit["r2"] >= MIN_R2) else out.update(cap=round(rough), method="rough")
    cap = out["cap"]; out.update(at_pct=round(cap / 100.0), spent=round(cap * pct / 100.0), left=max(0, round(cap - cap * pct / 100.0)))
    _remember_cap(kind, out); return _carry(kind, out, pct)

def _caps(lim, rows, now):
    if not lim or not lim.get("session") or not lim.get("week"): return None
    _load_samples()
    with _SAMPLES_LOCK: ss = list(_samples["rows"])
    scoped = [dict(_cap({"pct": x.get("pct"), "resets_at": x.get("resets_at"), "window_s": 7 * 86400},
                        x.get("name", ""), rows, ss, now, fam=_family(x.get("name")), kind="scoped:" + str(x.get("name") or "").lower()) or {},
                   name=x.get("name", ""), family=_family(x.get("name"))) for x in (lim.get("scoped") or []) if isinstance(x, dict)]
    return {"session": _cap(lim["session"], "s", rows, ss, now, kind="session"),
            "week": _cap(lim["week"], "w", rows, ss, now, kind="week"), "scoped": scoped, "weights": WEIGHT, "min_points": MIN_POINTS}

def _claude_bin(): return shutil.which("claude.exe") or shutil.which("claude") or shutil.which("claude.cmd")

def _run_auth_status():
    now, exe = time.time(), _claude_bin()
    if not exe: out = {"ok": False, "error": "the claude CLI is not on PATH"}
    else:
        try:
            r = subprocess.run([exe, "auth", "status"], capture_output=True, text=True, timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            txt = (r.stdout or "").strip()
            try: d = json.loads(txt[txt.index("{"):txt.rindex("}") + 1])
            except (ValueError, IndexError): d = {}
            out = {"ok": bool(d.get("loggedIn")), "email": d.get("email"), "method": d.get("authMethod"),
                   "plan": d.get("subscriptionType"), "error": None if d.get("loggedIn") else "the CLI is not signed in"}
        except (subprocess.TimeoutExpired, OSError) as e: out = {"ok": False, "error": f"claude auth status failed: {e}"}
    out["at"] = now
    with _AUTH_LOCK: _auth_cache.update(at=now, val=out, busy=False)
    return out

def _auth_status(force=False):
    now, spawn = time.time(), False
    with _AUTH_LOCK:
        val = _auth_cache.get("val")
        if not force and val is not None:
            if now - _auth_cache.get("at", 0.0) >= AUTH_TTL and not _auth_cache.get("busy"):
                _auth_cache["busy"] = spawn = True
            else: return val
    if spawn:
        try: threading.Thread(target=_run_auth_status, daemon=True, name="quota-auth").start()
        except RuntimeError:
            with _AUTH_LOCK: _auth_cache["busy"] = False
        return val
    return _run_auth_status()

def _auth(q): return _auth_status(q.get("refresh", ["0"])[0] == "1")

def _login(q, body):
    exe = _claude_bin()
    if not exe: return {"error": "the claude CLI is not on PATH"}
    with _AUTH_LOCK:
        cur = _LOGIN_PROC.get("proc")
        if cur is not None and cur.poll() is None: return {"ok": True, "already_running": True, "note": "a sign-in is already open"}
        try: proc = subprocess.Popen([exe, "auth", "login", "--claudeai"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))  # console-ok: interactive CLI auth login
        except OSError as e:
            import errlog; errlog.record("/api/quota/login", e)
            return {"error": f"could not start the sign-in: {e}"}
        _LOGIN_PROC.update(proc=proc, at=time.time())
        _auth_cache["val"] = None
    _lim["at"] = 0.0
    return {"ok": True, "note": "sign-in opened on the workbench machine — finish it there, then hit refresh"}

def _bars(q):
    now, lim, ps = time.time(), _http_limits(q.get("refresh", ["0"])[0] == "1"), None
    try: ps = __import__("panes.provider_status", fromlist=["snapshot"]).snapshot(now=now).get("providers", {}).get("anthropic")
    except Exception: pass
    pending = _LB.locked() or bool(lim and lim.get("pending"))
    return {"now": now, "limits": lim, "simple": _verdicts(lim, now), "pending": pending, "refreshing": pending,
            "stale": bool(not lim or lim.get("pending") or lim.get("stale") or lim.get("error")), "provider_status": ps}

def _build_state_agg(lim, now):
    _load_samples(); rows = _hourly(); agg = {"caps": _caps(lim, rows, now)}
    if lim and not lim.get("error") and not lim.get("pending"):
        for k, ak in (("week", "week_usage"), ("session", "session_usage")):
            m = lim.get(k) or {}
            if m.get("resets_at"): agg[ak] = _agg(rows, m["resets_at"] - m["window_s"], now)
    day0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    agg.update(today=_agg(rows, day0.timestamp(), now), days30=_agg(rows, (day0 - timedelta(days=29)).timestamp(), now), daily=_daily(rows, 30, now))
    return agg

def _get_state_agg(lim, now, force=False):
    key = (datetime.now().strftime("%Y-%m-%d"), _scan["at"], _LABELS["at"],
           (lim.get("fetched"), lim.get("error"), lim.get("stale")) if isinstance(lim, dict) else None)
    with _STATE_AGG_LOCK:
        cached = _STATE_AGG["data"]
        if cached is not None and _STATE_AGG["key"] == key and (now - _STATE_AGG["at"] < 60.0) and not force: return cached, False
        spawn = not _STATE_AGG["busy"]
        if spawn: _STATE_AGG["busy"] = True
    if spawn:
        def _run():
            try:
                t = time.time(); built = _build_state_agg(lim, t)
                with _STATE_AGG_LOCK: _STATE_AGG.update(key=key, data=built, at=t, busy=False)
            except Exception:
                with _STATE_AGG_LOCK: _STATE_AGG["busy"] = False
        try: threading.Thread(target=_run, daemon=True, name="quota-agg").start()
        except RuntimeError:
            with _STATE_AGG_LOCK: _STATE_AGG["busy"] = False
    return (cached, True) if cached is not None else ({"caps": None, "today": None, "days30": None, "daily": []}, True)

def _state(q):
    now, force = time.time(), q.get("refresh", ["0"])[0] == "1"
    lim = _http_limits(force); _kick(force); agg, agg_pending = _get_state_agg(lim, now, force=force)
    out = {"now": now, "limits": lim, "weights": WEIGHT, "simple": _verdicts(lim, now), "agg_pending": agg_pending,
           "pending": _LB.locked() or _LABELS["disk"] or agg_pending or bool(lim and lim.get("pending")),
           "scan": {"busy": _scan["busy"], "at": _scan["at"], "ms": _scan["ms"], "err": _scan["err"], "files": len(_load_cache()["files"])},
           "org_pool": org_pool.org_summary(since=now - 7 * 86400),
           "meters_cache": org_pool.CACHE.snapshot(now=now), "accounts_breaker": accounts.BREAKER.snapshot(now=now)}
    out.update(agg); return out

ROUTES = {"/api/quota/state": _state, "/api/quota/bars": _bars, "/api/quota/auth": _auth, "/api/quota/login": _login}
