"""Lean opt-in pre-cold facade delegating mid-thread transitions & recovery to `limit_recovery.py` (Wave W9)."""
import json, math, os, time
from pathlib import Path
from .. import agent as A, providers
from . import limit_recovery as LR

MIN_CTX, VIEW_S, TICK_S, GRACE_S = 40_000, 300, float(os.environ.get("WB_PRECOLD_TICK_S") or 20), 120
AGY_TTL_S, AGY_NEON_TTL_S, AGY_STALE_LEFT_S = 300, 1800, 120
AGY_WARM_LEAD_5M_S, AGY_WARM_LEAD_30M_S, AGY_MAX_PINGS_CAP = 60, 180, 12
AGY_WARMUP = "Cache warm-up before the usage reset. Reply with exactly: [quiet] ok"
AGY_POLICY_FILE, AGY_POLICY_HISTORY = "agy-cache-policy.json", "agy-cache-policy-history.jsonl"
AGY_NO_WARM_ROLES = frozenset({"worker_busy", "worker_done", "skip"})
AGY_BOUNDS = {"ttl_s": (300, 3600), "min_ctx_warm": (50_000, 200_000), "min_ctx_compact": (80_000, 400_000),
              "away_s": (900, 7200), "ping_interval_5m": (180, 270), "ping_interval_30m": (900, 1740)}
_CANON_ROLES = {"solo": "front_solo", "front": "front_solo", "orchestrator": "front_orch", "worker": "worker_busy"}

def _norm_model(model): m = str(model or "").strip().lower(); return m.split(":", 1)[1] if ":" in m else m
def _clamp(val, lo, hi):
    if isinstance(val, bool): raise TypeError("bool")
    return max(lo, min(hi, int(val)))
def _opt_clamp(val, bounds, default=None):
    if val is None: return default
    try: return _clamp(val, *bounds)
    except (TypeError, ValueError): return default

def wilson(hits, n, z=1.96):
    if n <= 0: return (0.0, 1.0)
    p, d = hits / n, 1.0 + z * z / n
    c, m = (p + z * z / (2 * n)) / d, (z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / d
    return (max(0.0, c - m), min(1.0, c + m))

def ttl_verdict(prior_s, m5_h, m5_n, m30_h, m30_n):
    if prior_s >= 900:
        return (AGY_TTL_S, "demote") if (m5_n >= 6 and wilson(m5_h, m5_n)[1] < 0.50) else (prior_s, "keep")
    return (AGY_NEON_TTL_S, "promote") if (m30_n >= 6 and wilson(m30_h, m30_n)[0] >= 0.50) else (prior_s, "keep")

def clamp_role_policy(role, cfg, ttl_s):
    role, long_ttl = _CANON_ROLES.get(role, role), (ttl_s or AGY_TTL_S) >= 900
    d_int = (AGY_NEON_TTL_S - AGY_WARM_LEAD_30M_S) if long_ttl else (AGY_TTL_S - AGY_WARM_LEAD_5M_S)
    cfg = cfg if isinstance(cfg, dict) else {}
    if role in AGY_NO_WARM_ROLES:
        return {"min_ctx_warm": None, "max_pings": 0, "away_s": None, "min_ctx_compact": None, "ping_interval_s": d_int}
    max_p = _opt_clamp(cfg.get("max_pings"), (0, AGY_MAX_PINGS_CAP), 4 if role == "front_solo" else 2)
    min_w = None if max_p == 0 else _opt_clamp(cfg.get("min_ctx_warm", 80_000), AGY_BOUNDS["min_ctx_warm"])
    min_c = _opt_clamp(cfg.get("min_ctx_compact"), AGY_BOUNDS["min_ctx_compact"])
    away_s = _opt_clamp(cfg.get("away_s", 3600 if role == "front_solo" else None), AGY_BOUNDS["away_s"])
    bounds = AGY_BOUNDS["ping_interval_30m"] if long_ttl else AGY_BOUNDS["ping_interval_5m"]
    ping_int = _opt_clamp(cfg.get("ping_interval_s", d_int), bounds, _clamp(d_int, *bounds))
    return {"min_ctx_warm": min_w, "max_pings": max_p, "away_s": away_s, "min_ctx_compact": min_c, "ping_interval_s": ping_int}

def _load_policy():
    try:
        d = json.loads((Path(A.STATE_DIR) / AGY_POLICY_FILE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError): return {}

def agy_ttl(model, now=None):
    raw = os.environ.get("WB_AGY_TTL_S")
    if raw:
        try:
            if int(raw) > 0: return int(raw)
        except ValueError: pass
    m = _norm_model(model)
    prior = AGY_NEON_TTL_S if "neon" in m else AGY_TTL_S
    models = _load_policy().get("models")
    pol_m = models.get(m) if isinstance(models, dict) else None
    if isinstance(pol_m, dict) and pol_m.get("ttl_s") is not None:
        prior = _opt_clamp(pol_m["ttl_s"], AGY_BOUNDS["ttl_s"], prior)
    return prior

def _viewed(s, now):
    v = getattr(s, "viewers", None)
    if not isinstance(v, dict): return False
    lock = getattr(s, "lock", None)
    try:
        if lock is not None:
            with lock: vals = list(v.values())
        else:
            vals = list(v.values())
    except RuntimeError:
        return False
    return any(isinstance(t, (int, float)) and not isinstance(t, bool) and now - t < VIEW_S for t in vals)

def interactive(s, now):
    if _viewed(s, now): return True
    try: return __import__("panes.delegation", fromlist=["surface"]).surface(s)
    except Exception: return True

def _alive(s):
    p = getattr(s, "proc", None)
    try: return p is not None and p.poll() is None
    except Exception: return False

def _model(s): return getattr(s, "live_model", None) or getattr(s, "model", None) or ""
def breaker_open(now=None): return os.environ.get("WB_PRECOLD_ENABLED") != "1"

def holds(s, now=None):
    if breaker_open(now): return False
    now = time.time() if now is None else float(now)
    try:
        caps = providers.get_adapter(getattr(s, "provider", "")).caps
        if not (caps.supports_precold_warm or caps.supports_precold_claude): return False
        if getattr(s, "retired", False) or not getattr(s, "cache_at", 0) or (getattr(s, "ctx_used", 0) or 0) < MIN_CTX: return False
        ttl = getattr(s, "cache_ttl", None) or (agy_ttl(_model(s), now) if caps.supports_precold_warm else 300)
        return now < s.cache_at + ttl + GRACE_S and interactive(s, now)
    except Exception: return False

def on_event(s, ev):
    if getattr(s, "retired", False): LR.RECOVERY.disarm(getattr(s, "key", ""))

def tick(now=None):
    from . import needed as N
    N.sweep(now)
    return []

def loop():
    while True:
        time.sleep(TICK_S)
        try: tick()
        except Exception: pass  # noqa: BLE001
