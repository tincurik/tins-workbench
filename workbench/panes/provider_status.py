"""Provider-agnostic subscription health & auto-detection (google, anthropic, openai).

Classifies each configured provider as `active`, `stale`, `paused`, or `error` from live
auth, meter samples, backoff state, and live panes — zero hardcoded vendor flags.

Consumers:
  - Header (`app.js`, `headbar.js`, `headbar.py`): hides `paused` subscriptions automatically
    and re-shows them the instant they become active/renewed.
  - Usage pane (`quota.js`): renders active subscriptions in the top strip and moves paused
    subscriptions to a clean collapsed drawer instead of HTTP 429/403 error walls.
  - Watcher (`tools/watcher/invariants.py` `quota-meter`): monitors only active providers and
    stops permanent `page` spam for expired/paused subscriptions.
  - Background LLM callers (`tools/llm_chain.py` consumers): builds active-first chains.
"""
import json
import os
import re
import threading
import time
from pathlib import Path

try:
    from ._live import keep
except ImportError:  # standalone import (watcher / tests)
    def keep(_ns, _name, factory):
        return factory()

STATE = Path.home() / ".claude" / "workbench-agent"
REPO = Path(__file__).resolve().parents[2]
PROVIDER_AUTH = REPO / ".workbench" / "provider_auth.json"

ACTIVE_SAMPLE_MAX_AGE_S = 6 * 3600.0     # meter answered within 6h -> subscription is live
CLAUDE_STALE_S = 15 * 60.0               # active Claude meter stale threshold
GEMINI_STALE_S = 60 * 60.0               # active Gemini meter stale threshold
RECENT_USAGE_S = 24 * 3600.0

_PAUSED_ERR_RE = re.compile(
    r"\b(401|403|429)\b|past.?due|payment|unsub|no.?plan|not.?signed|not.?logged|revoked|expired"
    r"|oauth_org_not_allowed|billing_error|can't use your claude subscription|organization has disabled claude subscription",
    re.I,
)

_CACHE = keep(globals(), "_CACHE", lambda: {"at": 0.0, "val": None})
_LOCK = keep(globals(), "_LOCK", threading.Lock)
CACHE_TTL_S = 10.0


def _f(v, d=0.0):
    try:
        return d if isinstance(v, bool) or v is None else float(v)
    except (TypeError, ValueError):
        return d


def _i(v, d=0):
    try:
        return d if isinstance(v, bool) or v is None else int(v)
    except (TypeError, ValueError):
        return d


def _row(provider, label, status, show, monitor, panes, last_ok, age_s, err, reason):
    return {
        "provider": provider, "label": label, "status": status,
        "show_in_header": bool(show), "monitor_meter": bool(monitor), "live_panes": int(panes),
        "last_ok": last_ok or None, "age_s": round(age_s, 1) if age_s is not None else None,
        "error": err, "reason": reason,
    }


def _fmt_dm(ts):
    if not ts:
        return ""
    try:
        return time.strftime("%d-%m", time.localtime(float(ts)))
    except (OSError, ValueError, OverflowError):
        return ""


def _mtime(path):
    try:
        st = Path(path).stat()
        return st.st_mtime if st.st_size > 0 else 0.0
    except OSError:
        return 0.0


def _read_json(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_active_pane(a, provider):
    if not isinstance(a, dict):
        return False
    p = (a.get("provider") or "anthropic").strip().lower()
    if p != provider:
        return False
    if a.get("alive", True) is False or a.get("hibernated"):
        return False
    if str(a.get("model") or "").strip().lower() == "<synthetic>":
        return False
    return True


def _is_working_pane(a, now=None):
    """True only when a live pane shows actual active/recent work rather than an idle
    billing-rejected zombie (not busy/running, ctx_used == 0, stale activity, or auth/billing error)."""
    if not isinstance(a, dict):
        return False
    last_text = str(a.get("last_text") or "").strip()
    if last_text and _PAUSED_ERR_RE.search(last_text):
        return False
    if a.get("busy") or a.get("running"):
        return True
    try:
        ctx_used = int(a.get("ctx_used") or 0)
    except (TypeError, ValueError):
        ctx_used = 0
    if ctx_used <= 0:
        return False
    act = a.get("active")
    if act is not None and now is not None:
        try:
            if (float(now) - float(act)) > ACTIVE_SAMPLE_MAX_AGE_S:
                return False
        except (TypeError, ValueError):
            pass
    return True


def classify_anthropic(*, now=None, sample_mtime=None, backoff=None, live_agents=None,
                       auth_row=None, limits=None):
    """Classify direct Anthropic Claude subscription status."""
    now = time.time() if now is None else float(now)
    mt = float(sample_mtime or 0.0)
    bf = backoff if isinstance(backoff, dict) else {}
    lim = limits if isinstance(limits, dict) else {}
    ar = auth_row if isinstance(auth_row, dict) else {}

    live_panes = [a for a in (live_agents or ()) if _is_active_pane(a, "anthropic")]

    # Effective last good reading timestamp
    fetched = _f(lim.get("fetched")) if not lim.get("error") else 0.0
    last_ok = max(mt, fetched)
    age_s = (now - last_ok) if last_ok > 0 else None
    fresh = age_s is not None and age_s <= ACTIVE_SAMPLE_MAX_AGE_S

    err = str(bf.get("error") or lim.get("stale") or lim.get("error") or "").strip()
    bf_at = _f(bf.get("at"))
    bf_n = _i(bf.get("n"))
    err_after_ok = bool(err) and (last_ok <= 0 or bf_at > last_ok or bool(lim.get("stale")) or bool(lim.get("error")))
    persistent_dead = err_after_ok and bool(_PAUSED_ERR_RE.search(err)) and (bf_n >= 3 or not fresh)

    if ar and ar.get("ok") is False and ar.get("kind") in ("auth", "quota") and not fresh:
        persistent_dead = True
        if not err:
            err = str(ar.get("kind") or "auth")

    # When the subscription is persistently dead and stale (no good sample within ACTIVE_SAMPLE_MAX_AGE_S),
    # idle/zero-context zombie Claude panes must not force header visibility or meter paging; only a
    # genuinely working Claude pane overrides persistent_dead.
    if persistent_dead and not fresh:
        live_panes = [a for a in live_panes if _is_working_pane(a, now=now)]

    if live_panes:
        if last_ok > 0 and age_s <= CLAUDE_STALE_S and not (err_after_ok and bf_n >= 3):
            status, reason = "active", "live"
        else:
            status = "stale"
            reason = err or (f"last reading {_fmt_dm(last_ok)}" if last_ok else "no meter reading")
        return _row("anthropic", "Claude", status, True, True, len(live_panes), last_ok, age_s, err if err_after_ok else "", reason)

    # No live non-synthetic Claude panes: show in header if meter recently answered 200 without persistent failure,
    # or if only a transient local OAuth token expiry happened within the fresh window (not a canceled/paused plan).
    if fresh and not persistent_dead:
        return _row("anthropic", "Claude", "active", True, False, 0, last_ok, age_s, "", "live")
    if fresh and "oauth token expired" in err.lower():
        return _row("anthropic", "Claude", "stale", True, False, 0, last_ok, age_s, err, err[:80])

    # Paused / expired / unsubscribed: hide from header and stop permanent 429 watcher spam.
    # Auto-resumes the instant a new 200 reading lands or a live Claude pane opens.
    parts = ["paused"]
    if last_ok > 0:
        parts.append(f"last reading {_fmt_dm(last_ok)}")
    if err:
        parts.append(err[:80])
    return _row("anthropic", "Claude", "paused", False, False, 0, last_ok, age_s, err, " · ".join(parts))


def classify_google(*, now=None, quota_data=None, token_mtime=0.0, usage_mtime=0.0, live_agents=None):
    """Classify Google / Antigravity Gemini subscription status."""
    now = time.time() if now is None else float(now)
    qd = quota_data if isinstance(quota_data, dict) else {}
    live_panes = [a for a in (live_agents or ()) if _is_active_pane(a, "google")]
    has_live = bool(live_panes)

    qt = _f(qd.get("t")) if (qd.get("groups") or qd.get("ok")) else 0.0
    age_s = (now - qt) if qt > 0 else None
    fresh_6h = age_s is not None and age_s <= ACTIVE_SAMPLE_MAX_AGE_S
    recent_use = bool(usage_mtime and (now - _f(usage_mtime)) <= RECENT_USAGE_S)
    has_tok = _f(token_mtime) > 0.0
    err = str(qd.get("error") or "").strip()

    if fresh_6h:
        stale = has_live and age_s > GEMINI_STALE_S
        return _row("google", "Gemini", "stale" if stale else "active", True, True, len(live_panes),
                    qt, age_s, err, f"reading {int(age_s // 60)}m old" if stale else "live")

    if has_live or (has_tok and recent_use):
        status = "stale" if (qt <= 0 or age_s > GEMINI_STALE_S) else "active"
        reason = err or (f"last reading {_fmt_dm(qt)}" if qt else "awaiting /usage reading")
        return _row("google", "Gemini", status, True, True, len(live_panes), qt, age_s, err, reason)

    if has_tok and qt > 0:
        return _row("google", "Gemini", "active", True, False, 0, qt, age_s, err, f"signed in · last reading {_fmt_dm(qt)}")

    return _row("google", "Gemini", "paused", False, False, 0, qt, age_s, err, "agy not signed in" if not has_tok else "paused")


def classify_openai(*, now=None, meter=None, auth_exists=False, live_agents=None):
    """Classify OpenAI / Codex subscription status."""
    now = time.time() if now is None else float(now)
    m = meter if isinstance(meter, dict) else {}
    live_panes = [a for a in (live_agents or ()) if _is_active_pane(a, "openai")]

    raw_wins = m.get("windows") if isinstance(m.get("windows"), list) else ()
    wins = [w for w in raw_wins if isinstance(w, dict) and not re.search(r"spark", f"{w.get('id', '')} {w.get('label', '')}", re.I)]
    at = _f(m.get("at"))
    age_s = (now - at) if at > 0 else None
    fresh = bool(wins) and not m.get("off") and not m.get("unavailable") and (age_s is None or age_s <= ACTIVE_SAMPLE_MAX_AGE_S)
    err = str(m.get("error") or "").strip()

    if fresh and not (err and m.get("stale")):
        return _row("openai", "OpenAI", "active", True, True, len(live_panes), at, age_s, "",
                    f"live ({m.get('plan')})" if m.get("plan") else "live")

    if live_panes:
        return _row("openai", "OpenAI", "stale" if err else "active", bool(wins), bool(wins), len(live_panes),
                    at, age_s, err, err or "active panes")

    reason = "paused"
    if m.get("unavailable"):
        reason = "paused · allowance unavailable on current plan"
    elif err:
        reason = f"paused · {err[:80]}"
    elif not auth_exists:
        reason = "paused · not signed in"
    elif m.get("plan"):
        reason = f"paused · {m.get('plan')}"
    return _row("openai", "OpenAI", "paused", False, False, 0, at, age_s, err, reason)


def _live_agents_from_server():
    """Read live agents from the running server's session table; [] outside the server."""
    import sys
    mod = sys.modules.get("panes.agent")
    if mod is None:
        return []
    try:
        lock = getattr(mod, "_SLOCK", None)
        if lock is not None:
            with lock:
                items = list((getattr(mod, "_SESSIONS", None) or {}).items())
        else:
            items = list((getattr(mod, "_SESSIONS", None) or {}).items())
        out = []
        for k, s in items:
            p = getattr(s, "proc", None)
            evs = list(getattr(s, "events", None) or ())
            last = evs[-1] if evs and isinstance(evs[-1], dict) else {}
            out.append({
                "key": k,
                "provider": getattr(s, "provider", "anthropic"),
                "alive": bool(p and p.poll() is None),
                "hibernated": bool(getattr(s, "hibernated", False)),
                "running": bool(getattr(s, "busy", False)),
                "model": getattr(s, "live_model", None) or getattr(s, "model", ""),
                "ctx_used": _i(getattr(s, "ctx_used", 0)),
                "active": getattr(s, "active", None),
                "last_text": str(last.get("text") or last.get("summary") or "")[:120],
            })
        return out
    except Exception:
        return []


def _cached_openai_meter():
    try:
        from . import openai_bridge
        u = getattr(openai_bridge, "_USAGE", None)
        if isinstance(u, dict) and u.get("val"):
            return u["val"]
    except Exception:
        pass
    return _read_json(STATE / "openai-usage-cache.json")


def _cached_claude_limits():
    try:
        from . import quota
        lim = getattr(quota, "_lim", None)
        if isinstance(lim, dict) and lim.get("val"):
            return lim["val"]
    except Exception:
        pass
    return {}


def pick_primary(providers):
    """Choose the primary active provider (google preferred when active, else anthropic, else openai)."""
    # Prefer an active provider with live panes first, breaking ties google > anthropic > openai.
    order = ("google", "anthropic", "openai")
    live_active = [p for p in order if (providers.get(p) or {}).get("status") in ("active", "stale")
                   and (providers.get(p) or {}).get("live_panes", 0) > 0]
    if live_active:
        return live_active[0]
    active = [p for p in order if (providers.get(p) or {}).get("status") in ("active", "stale")]
    if active:
        return active[0]
    return "google"


def snapshot(now=None, *, state_dir=None, live_agents=None, force=False):
    """Live provider status snapshot for header, Usage pane, watcher, and LLM chain."""
    now = time.time() if now is None else float(now)
    use_cache = state_dir is None and live_agents is None and not force
    if use_cache:
        with _LOCK:
            if _CACHE["val"] is not None and (now - _CACHE["at"]) < CACHE_TTL_S:
                return _CACHE["val"]

    sdir = Path(state_dir) if state_dir is not None else STATE
    agents = _live_agents_from_server() if live_agents is None else live_agents
    auth_map = _read_json(PROVIDER_AUTH)

    # Google / Gemini
    q_data = _read_json(sdir / "gemini-quota.json")
    tok_mt = _mtime(Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token")
    use_mt = _mtime(sdir / "gemini-usage.jsonl")
    google = classify_google(now=now, quota_data=q_data, token_mtime=tok_mt,
                             usage_mtime=use_mt, live_agents=agents)

    # Anthropic / Claude
    cl_mt = _mtime(sdir / "quota-samples.jsonl")
    cl_bf = _read_json(sdir / "usage-backoff.json")
    cl_lim = _cached_claude_limits() if state_dir is None else {}
    anthropic = classify_anthropic(now=now, sample_mtime=cl_mt, backoff=cl_bf,
                                   live_agents=agents, auth_row=auth_map.get("claude"),
                                   limits=cl_lim)

    # OpenAI / Codex
    oa_meter = _cached_openai_meter() if state_dir is None else {}
    oa_auth = (Path.home() / ".codex" / "auth.json").exists()
    openai = classify_openai(now=now, meter=oa_meter, auth_exists=oa_auth, live_agents=agents)

    providers = {"google": google, "anthropic": anthropic, "openai": openai}
    primary = pick_primary(providers)
    active = [k for k in ("google", "anthropic", "openai") if providers[k]["status"] in ("active", "stale")]
    paused = [k for k in ("google", "anthropic", "openai") if providers[k]["status"] == "paused"]

    out = {
        "ok": True,
        "now": round(now, 1),
        "primary": primary,
        "active": active,
        "paused": paused,
        "providers": providers,
    }
    if use_cache:
        with _LOCK:
            _CACHE["at"] = now
            _CACHE["val"] = out
    return out


def active_llm_chain(tier="fast", *, now=None, state_dir=None):
    """Dynamic [(provider, model), ...] chain for tools/llm_chain.py, ordered with active subscriptions first.
    tier='fast' (editorial, sentences, extraction) or tier='strong' (audits, deep checks)."""
    snap = snapshot(now=now, state_dir=state_dir)
    provs = snap.get("providers") or {}
    g_active = (provs.get("google") or {}).get("status") in ("active", "stale")
    a_active = (provs.get("anthropic") or {}).get("status") in ("active", "stale")

    if tier == "strong":
        g_steps = [("agy", "gemini-4-neon-high")]
        a_steps = [("claude", "claude-opus-5-5"), ("claude", "claude-sonnet-5-5")]
    else:
        g_steps = [("agy", "gemini-4-neon-low"), ("agy", "gemini-4-neon-high")]
        a_steps = [("claude", "claude-haiku-5-5"), ("claude", "claude-sonnet-5-5")]

    chain = []
    if g_active:
        chain.extend(g_steps)
    if a_active:
        chain.extend(a_steps)
    # Never return empty: fall back to Gemini-primary + Claude secondary if detection is uncertain.
    if not chain:
        chain = g_steps + a_steps
    elif not a_active:
        # Keep Claude as last-resort fallback in case Gemini hits a transient quota wall and Claude recovers.
        chain.append(a_steps[0])
    elif not g_active:
        chain.append(g_steps[0])
    return chain


def _route(q):
    force = (q.get("refresh") or ["0"])[0] == "1"
    return snapshot(force=force)


ROUTES = {"/api/provider_status/state": _route}
