"""Lean native `agy usage --json` meter + cache facade over `workbench/org_pool.py` (Wave W9)."""
import json
import os
from pathlib import Path
import re
import threading
import time

import atomic
import org_pool
from panes._live import keep

STATE = Path.home() / ".claude" / "workbench-agent"
LEDGER = STATE / "gemini-usage.jsonl"
LIMITS = STATE / "gemini-limits.jsonl"
QUOTA = STATE / "gemini-quota.json"
QUOTA_LOG = STATE / "gemini-quota.jsonl"
SESSION_S, WEEK_S = 5 * 3600, 7 * 86400
_W = {"in": 1.0, "cw": 1.25, "cr": 0.1, "out": 5.0}
QUOTA_TTL_S, NEAR_LIMIT_PCT, NEAR_LIMIT_TTL_S, QUOTA_GAP_S, QUOTA_TIMEOUT_S, BACKOFF_S, BACKOFF_MAX_S = 180, 95.0, 60, 45, 25, 300, 86400
LIMIT_RE = re.compile(r"quota\s+exceeded|resource_exhausted|rate[ _-]?limit|usage\s+limit|credits\s+balance\s+is\s+too\s+low", re.I)

_LOCK = keep(globals(), "_LOCK", threading.Lock)
_Q = keep(globals(), "_Q", lambda: {"loaded": False, "data": None, "sig": None, "tried": 0.0, "busy": False, "error": None, "fails": 0, "next": 0.0})
_ACCT = keep(globals(), "_ACCT", lambda: {"last": None})
_GQ_LOCK = keep(globals(), "_GQ_LOCK", threading.Lock)
_GQ = keep(globals(), "_GQ", dict)


def parse_quota(raw):
    """Parse `agy usage --json` (or legacy /usage) into groups list, delegating to `org_pool.parse_agy_usage_json`."""
    parsed = org_pool.parse_agy_usage_json(raw)
    return parsed["groups"] or None


def record(model, tok, pane_key=None, worker_name=None, project=None, account=None, app_data_dir=None, lent_to=None, now=None):
    t = time.time() if now is None else float(now)
    row = {"t": round(t, 3), "model": str(model), "in": int(tok.get("tok_in") or 0),
           "out": int(tok.get("tok_out") or 0), "cr": int(tok.get("cache_read") or 0),
           "cw": int(tok.get("cache_write") or 0), "think": int(tok.get("reasoning_out") or 0)}
    if not any(row[k] for k in ("in", "out", "cr", "think")):
        return
    row["weighted"] = round(row["in"] * _W["in"] + row["cr"] * _W["cr"] + row["out"] * _W["out"] + row["cw"] * _W["cw"])
    row["raw"] = row["in"] + row["out"] + row["cr"] + row["cw"]
    for k, v, cap in (("pane_key", pane_key, 80), ("worker_name", worker_name, 80), ("project", project, 60),
                      ("account", account, 40), ("app_data_dir", app_data_dir, 60), ("lent_to", lent_to, 40)):
        if v:
            row[k] = str(v).strip()[:cap]
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with _LOCK, open(LEDGER, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass
    try:
        org_pool.record_usage(account or "default", project or "workspace", app_data_dir or "default", "google",
                              in_tok=row["in"], cache_read_tok=row["cr"], out_tok=row["out"], model=row["model"], ts=t)
    except OSError:
        pass


def _load(path=None):
    out = []
    try: lines = Path(path or LEDGER).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError: return out
    for ln in lines:
        if ln.strip().startswith("{"):
            try:
                row = json.loads(ln)
                if isinstance(row, dict): out.append(row)
            except ValueError: pass
    return out


def limit_hit(model, text="", now=None):
    t = time.time() if now is None else float(now)
    row = {"t": round(t, 3), "model": str(model or ""), "text": str(text or "")[:200], "acct": current_account()}
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with _LOCK, open(LIMITS, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass
    return row


def _load_slot(st, path, cache_key, now):
    try:
        os_st = os.stat(path)
        sig = (str(path), os_st.st_mtime_ns, os_st.st_size)
    except OSError:
        sig = None
    if not st["loaded"] or st["data"] is None or (sig and sig != st.get("sig")):
        st["loaded"] = True
        if sig:
            try:
                fresh = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(fresh, dict):
                    prev_t, new_t = float((st.get("data") or {}).get("t") or 0.0), float(fresh.get("t") or 0.0)
                    st["sig"] = sig
                    if st.get("data") is None or new_t >= prev_t:
                        st["data"] = fresh
                        org_pool.CACHE.put(cache_key, {"ok": True, "groups": fresh.get("groups") or []}, now=new_t or now)
                    if new_t > prev_t:
                        st.update(error=None, fails=0, next=0.0)
            except (OSError, ValueError, TypeError):
                pass


def current_account():
    with _GQ_LOCK:
        _load_slot(_Q, QUOTA, "agy:default", time.time())
        return (_Q.get("data") or {}).get("acct") or _ACCT.get("last")


def _fetch_quota(app_data_dir=None):
    try:
        from panes import gemini_bridge as B
        agy = B.find_cli() or "agy"
    except Exception:
        agy = "agy"
    res = org_pool.fetch_agy_meter("default" if not app_data_dir else str(app_data_dir),
                                   app_data_dir=app_data_dir, agy_bin=agy, timeout_s=QUOTA_TIMEOUT_S)
    return (res.get("groups") or [], None) if res.get("ok") else (None, res.get("error") or "agy usage failed")


def _num(v):
    try: return None if v is None or isinstance(v, bool) else float(v)
    except (ValueError, TypeError): return None


def _near_weekly_limit(data, now):
    return any(b.get("window") == "weekly" and (_num(b.get("used_pct")) or 0) >= NEAR_LIMIT_PCT
               and ((r := _num(b.get("resets_at"))) is None or r > now)
               for g in ((data or {}).get("groups") or []) if isinstance(g, dict)
               for b in (g.get("buckets") or []) if isinstance(b, dict))


def _log_quota(groups, now):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with _LOCK, open(QUOTA_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": round(now, 1), "acct": _ACCT.get("last"), "groups": groups}) + "\n")
    except OSError:
        pass


def _refresh_slot(st, path, cache_key, app_data_dir=None, log=False):
    try:
        groups, err = _fetch_quota(app_data_dir=app_data_dir) if app_data_dir else _fetch_quota()
        now = time.time()
        if groups:
            data = {"t": now, "groups": groups, **({"app_data_dir": app_data_dir} if app_data_dir else {"acct": _ACCT.get("last")})}
            sig = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                atomic.write_text(path, json.dumps(data))
                os_st = os.stat(path)
                sig = (str(path), os_st.st_mtime_ns, os_st.st_size)
            except OSError: pass
            with _GQ_LOCK:
                st.update(data=data, sig=sig, error=None, fails=0, next=0.0, loaded=True)
            org_pool.CACHE.put(cache_key, {"ok": True, "groups": groups}, now=now)
            if log: _log_quota(groups, now)
        else:
            with _GQ_LOCK:
                fails = int(st.get("fails", 0)) + 1
                st.update(error=err, fails=fails, next=now + min(BACKOFF_S * (2 ** (fails - 1)), BACKOFF_MAX_S))
    finally:
        with _GQ_LOCK: st["busy"] = False


def _summarize_buckets(groups, now):
    valid = [x for x in (groups or []) if isinstance(x, dict)]
    g = next((x for x in valid if str(x.get("name", "")).lower().startswith("gemini")), valid[0] if valid else None)
    out = {"five": None, "week": None}
    for b in (g or {}).get("buckets") or []:
        k = isinstance(b, dict) and {"5h": "five", "weekly": "week"}.get(b.get("window"))
        if k:
            r = _num(b.get("resets_at"))
            rolled = r is not None and r <= now
            out[k] = {"used_pct": None if rolled else b.get("used_pct"), "resets_at": b.get("resets_at"), "rolled": rolled}
    return out


def _quota_slot(st, path, cache_key, app_data_dir=None, force=False, wait=False, now=None, log=False, name="gemini-quota"):
    now, t = time.time() if now is None else float(now), None
    with _GQ_LOCK:
        _load_slot(st, path, cache_key, now)
        d = st.get("data")
        age = now - (_num((d or {}).get("t")) or 0.0) if d else 1e9
        ttl = NEAR_LIMIT_TTL_S if _near_weekly_limit(d, now) else QUOTA_TTL_S
        rolled = any((r := _num(b.get("resets_at"))) is not None and r <= now
                     for g in ((d or {}).get("groups") or []) if isinstance(g, dict)
                     for b in (g.get("buckets") or []) if isinstance(b, dict))
        due = force or ((age > ttl or rolled) and now >= st.get("next", 0.0) and now - st.get("tried", 0.0) > QUOTA_GAP_S)
        if due and not st.get("busy"):
            st["busy"], st["tried"] = True, now
            t = threading.Thread(target=_refresh_slot, args=(st, path, cache_key, app_data_dir, log), daemon=True, name=name)
            t.start()
    if t and wait: t.join(QUOTA_TIMEOUT_S + 2)
    with _GQ_LOCK:
        d, err, busy = st.get("data"), st.get("error"), bool(st.get("busy"))
    if not d:
        out = {"ok": False, "error": err or ("reading…" if busy else "no reading yet"), "busy": busy}
        return dict(out, app_data_dir=app_data_dir) if app_data_dir else out
    age = max(0.0, now - (_num(d.get("t")) or now))
    groups = [dict(g, buckets=[dict(b, rolled=(r := _num(b.get("resets_at"))) is not None and r <= now)
                               for b in (g.get("buckets") or []) if isinstance(b, dict)])
              for g in (d.get("groups") or []) if isinstance(g, dict)]
    extra = {"app_data_dir": app_data_dir} if app_data_dir else {"acct": d.get("acct")}
    return {"ok": True, "t": d.get("t"), "age": round(age), "stale": age > 2 * QUOTA_TTL_S or bool(err),
            "error": err, "busy": busy, **extra, "groups": groups, **_summarize_buckets(groups, now)}


def quota(force=False, wait=False, now=None):
    return _quota_slot(_Q, QUOTA, "agy:default", force=force, wait=wait, now=now, log=True)


def bar(q=None, now=None):
    q = quota() if q is None else q
    now = time.time() if now is None else float(now)
    if not q.get("ok"):
        out = {"ok": False, "error": q.get("error")}
        if q.get("busy"):
            out["busy"] = True
        return out
    groups = [x for x in (q.get("groups") or []) if isinstance(x, dict)]
    g = next((x for x in groups if str(x.get("name", "")).lower().startswith("gemini")), groups[0] if groups else None)
    out = {"ok": bool(g), "stale": bool(q.get("stale")), "age": q.get("age"), "error": q.get("error"),
           "group": g and g.get("name"), "source": "agy usage --json", "t": q.get("t")}
    if q.get("busy"):
        out["busy"] = out["refreshing"] = True
    out.update({k: v for k, v in _summarize_buckets(groups, now).items() if v is not None})
    return out


def _guest_home():
    try:
        from panes import gemini_session as GS
        return Path(GS.GEMINI_HOME)
    except Exception:
        return Path.home() / ".gemini"


def _guest_quota(gid, force=False, wait=False, now=None):
    safe = "".join(c for c in str(gid or "") if c.isalnum() or c in "-_")[:40]
    p = _guest_home() / f"antigravity-cli-{safe}"
    if not (safe and p.is_dir()):
        return None
    with _GQ_LOCK:
        st = _GQ.setdefault(safe, {"loaded": False, "data": None, "sig": None, "tried": 0.0, "busy": False, "error": None, "fails": 0, "next": 0.0})
    return _quota_slot(st, STATE / f"gemini-quota-{safe}.json", f"agy:{p.name}", app_data_dir=p.name,
                       force=force, wait=wait, now=now, name=f"gemini-quota-{safe}")


def guest_quotas(force=False, wait=False, now=None):
    out = {}
    try:
        for p in sorted(_guest_home().glob("antigravity-cli-*")):
            if p.is_dir():
                gid = p.name[len("antigravity-cli-"):]
                q = _guest_quota(gid, force=force, wait=wait, now=now)
                if q is not None:
                    out[gid] = q
    except OSError:
        pass
    return out


def guest_bar(gid, force=False, now=None):
    now = time.time() if now is None else float(now)
    gq = _guest_quota(gid, force=force, now=now)
    out = dict(bar(q=gq, now=now), scope="own") if gq is not None else {"ok": False, "empty": True, "error": None, "scope": "own"}
    try:
        import guests
        lend = guests.gemini_lend_active(gid, now=now)
    except Exception:
        lend = None
    if isinstance(lend, dict):
        lent = dict(bar(now=now), indefinite=bool(lend.get("indefinite")))
        for k in ("until_ts", "remaining_s"):
            if lend.get(k) is not None:
                lent[k] = lend[k]
        out["lent"] = lent
    return out


def state(q=None):
    now = time.time()
    rows = [r for r in _load() if (_num(r.get("t")) or 0) >= now - 14 * 86400]
    sess = [r for r in rows if (_num(r.get("t")) or 0) >= now - SESSION_S]
    wk = [r for r in rows if (_num(r.get("t")) or 0) >= now - WEEK_S]
    def _tot(rs):
        return {k: sum(r.get(k) or 0 for r in rs if isinstance(r.get(k), (int, float)))
                for k in ("weighted", "raw", "in", "out", "cr")} | {"turns": len(rs)}
    return {"ok": True, "measured": True, "now": now, "provider_mode": os.environ.get("WB_PROVIDER_MODE") or "multi",
            "active_providers": {"google": True, "anthropic": True, "openai": True}, "session": _tot(sess), "week": _tot(wk),
            "limit_hit": (_load(LIMITS) or [None])[-1], "daily": [], "hourly": [], "models": [],
            "by_pane": [], "by_project": [], "by_model": [], "by_account": [], "by_lent_to": []}


def _route(q):
    force = (q.get("refresh") or ["0"])[0] == "1"
    out = state()
    out["quota"] = dict(quota(force=force, now=out["now"]), app_data_dir="antigravity-cli", guests=guest_quotas(force=force))
    out.update(quota_series=[], burn_pct_per_hr=None, eta_empty_h=None)
    return out


def _bar_route(q):
    force = (q.get("refresh") or ["0"])[0] == "1"
    try:
        import guestctx
        gid = guestctx.current()
    except ImportError:
        gid = None
    return guest_bar(gid, force=force) if gid else bar(q=quota(force=force))


ROUTES = {"/api/gemini_usage/state": _route, "/api/gemini_usage/bar": _bar_route}
