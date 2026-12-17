"""Thin pre-limit & weekly-reserve facade delegating recovery scheduling to `limit_recovery.py` (Wave W9)."""
import os, threading, time
from .. import agent as A, prelimit_rule as R, providers
from . import limit_recovery as LR

TICK_S, INTERRUPT_WAIT_S, HOLD_PCT, WEEKLY_PAUSE_PCT = 20, 12, 95, 98
CONTINUE = ("[Workbench] Your turn was paused at a moment no tool was running and this conversation was compacted, "
            "because a usage limit is close (panes/_agent/prelimit.py). Nothing you started was stopped. Carry on from where you were.")
HOLD_CONTINUE = ("[Workbench] The 5-hour usage window has reset. Your turn was held at {pct}% of the meter "
                 "(panes/_agent/prelimit.py). Check what finished meanwhile, then carry on from where you were.")
WEEKLY_RESUME_CONTINUE = ("[Workbench] The {provider} weekly usage limit has reset. Your turn was paused at {pct:.1f}% "
                          "of the weekly limit to reserve usage for essential chat (panes/_agent/prelimit.py). "
                          "Check what finished meanwhile, then carry on from where you were.")
API_CONTINUE = ("[Workbench] Your turn was paused at a moment no tool was running (panes/_agent/prelimit.py). You run "
                "on API credits, so the subscription's usage limit does not stop you. Carry on from where you were.")

def ledger(): return R.path(A.STATE_DIR)

def meters(now, lim=None, samples=None):
    from .. import quota as Q
    if lim is None:
        lim = Q._limits(); Q._load_samples(); samples = list(Q._samples["rows"])
    if not isinstance(lim, dict) or (lim.get("error") and not lim.get("session")): return []
    samples, out = [r for r in (samples or []) if isinstance(r, dict) and "t" in r], []
    for name, key, rkey in (("session", "s", "sr"), ("week", "w", "wr")):
        m = lim.get(name) if isinstance(lim.get(name), dict) else {}; reset = m.get("resets_at")
        pts = [(r["t"], r.get(key)) for r in samples if reset and abs((r.get(rkey) or 0) - reset) < 300]
        pts.append((lim.get("fetched") or now, m.get("pct")))
        out.append({"name": name, "pct": m.get("pct"), "reset": reset, "rate": R.slope(pts, now), "ppu": R.pct_per_usd(name), "family": None})
    for x in lim.get("scoped") or []:
        if not isinstance(x, dict): continue
        kind_s = "scoped:" + str(x.get("name")).lower()
        pts = [(r["t"], (r.get("sc") or {}).get(x.get("name"))) for r in samples if isinstance(r.get("sc") or {}, dict)] + [(lim.get("fetched") or now, x.get("pct"))]
        out.append({"name": kind_s, "pct": x.get("pct"), "reset": x.get("resets_at"), "rate": R.slope(pts, now), "ppu": R.pct_per_usd(kind_s), "family": Q._family(x.get("name"))})
    return out

def kind(s):
    if str(getattr(s, "key", "")).startswith("discuss-"): return "seat"
    try:
        from .. import delegation
        return "surface" if delegation.surface(s) else ("worker" if delegation.is_worker(s.key) else "child")
    except Exception: return "surface"

def on_api(s): return getattr(s, "billing", "sub") == "api"

def _cfg_pct(env_var, cfg_key, default):
    if os.environ.get(env_var) == "0": return None
    try:
        from . import pacer
        v = pacer.config().get(cfg_key, default)
    except Exception: v = default
    if v in (None, False, 0): return None
    try: f = float(v); return f if f > 0 else None
    except (TypeError, ValueError): return float(default)

def hold_pct(): return _cfg_pct("WB_PRELIMIT_HOLD", "hold_pct", HOLD_PCT)
def weekly_pause_pct(): return _cfg_pct("WB_WEEKLY_PAUSE", "weekly_pause_pct", WEEKLY_PAUSE_PCT)

def _owner():
    try: return A._resume_at._own()
    except Exception: return False

def weekly_reserve_status(provider, now=None, ms=None, model=None):
    cap = weekly_pause_pct()
    if cap is None: return None
    try: return providers.get_adapter((provider or "").lower()).weekly_reserve_status(cap, time.time() if now is None else now, ms=ms, model=model)
    except Exception: return None

def _interrupt_weekly_session(s):
    try: providers.get_adapter(getattr(s, "provider", "")).interrupt_session(s, wait=INTERRUPT_WAIT_S)
    except Exception: pass

def _weekly_reserve_tick(sessions, ms, now):
    active = {}
    for adapter in providers.all_adapters():
        base = adapter.weekly_reserve_bucket()
        if st := weekly_reserve_status(adapter.name, now=now, ms=ms): active[base] = st
        alt = adapter.weekly_reserve_bucket("claude")
        if alt != base and (st3p := weekly_reserve_status(adapter.name, now=now, ms=ms, model="claude")): active[alt] = st3p
    if not active: return []
    paused = []
    for k, s in sessions:
        if getattr(s, "guest", None): continue
        prov = str(getattr(s, "provider", "") or "").lower()
        st = active.get(providers.get_adapter(prov).weekly_reserve_bucket(getattr(s, "model", None)))
        if not st or kind(s) == "surface" or on_api(s) or getattr(s, "retired", False): continue
        try:
            with s.life:
                lim = s.limit if isinstance(s.limit, dict) else {}
                if lim.get("weekly_reserve") and lim.get("reset") == st["reset"]: continue
                if not getattr(s, "in_flight", False) and not getattr(s, "pending", None): continue
                res, pct = st["reset"], st["pct"]
                prompt = WEEKLY_RESUME_CONTINUE.format(provider=prov, pct=pct)
                s.limit = {"text": f"Paused at {pct:.1f}% of the {prov} weekly limit ({st['cap']:.0f}% reserve; resets {time.strftime('%d-%m %H:%M', time.localtime(res))}).",
                           "reset": res, "t": round(now, 1), "armed": 1, "hold": True, "weekly_reserve": True, "pct": pct}
                LR.RECOVERY.arm(s.key, f"weekly-{int(now)}", int(res * 1000), now_ms=int(now * 1000), metadata={"pid": s.pid, "cwd": str(s.cwd), "prompt": prompt})
                try: A._resume_at.arm(s.key, s.pid, s.cwd, res, prompt=prompt)
                except OSError: s.limit["armed"] = 0
                try: __import__("panes.memqueue", fromlist=["cancel"]).cancel(s.key, s)
                except Exception: pass
                try: s.save_meta()
                except Exception: pass
            R.append(ledger(), {"ev": "weekly_pause", "key": k, "provider": prov, "pct": pct, "cap": st["cap"], "reset": res})
            threading.Thread(target=_interrupt_weekly_session, args=(s,), daemon=True, name="prelimit-weekly-pause").start()
            paused.append(k)
        except Exception: pass
    return paused

def on_event(s, ev):
    if getattr(s, "retired", False): LR.RECOVERY.disarm(getattr(s, "key", ""))

def tick(now=None, ms=None):
    now = time.time() if now is None else float(now)
    if not _owner(): return []
    with A._SLOCK:
        sessions = list(A._SESSIONS.items())
    sess_map = dict(sessions)
    paused = _weekly_reserve_tick(sessions, meters(now) if ms is None else ms, now)
    for item in LR.RECOVERY.due(int(now * 1000), is_archived=lambda k: k not in sess_map or getattr(sess_map[k], "retired", False),
                                is_settled=lambda k: k in sess_map and not getattr(sess_map[k], "limit", None)):
        s, meta = sess_map.get(item["pane_key"]), item.get("metadata") or {}
        if s is not None and meta.get("prompt"):
            try: A._resume_at.arm(s.key, s.pid, s.cwd, now, prompt=meta["prompt"])
            except Exception: pass
    return paused

def loop():
    while True:
        try: tick()
        except Exception: pass  # noqa: BLE001
        time.sleep(TICK_S)
