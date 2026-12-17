"""Per-turn 5-hour usage pacing line and orchestrator work-pull suffix (`_agent/turns.py` `_drain`).

Reads the cached server meter (`quota._lim`) or `quota-samples.jsonl` (never an API call), optionally appends
lanewatch card KPI, cloud-credit pacing, queued/parked items when behind pace, and a `[sleep]` alert when the owner
writes while `tools/sleep.py` reports ASLEEP. Configured by `workbench/pace.json` or `WB_PACE=0`.
"""
import json
import math
import os
import threading
import time
from datetime import datetime
from pathlib import Path


CONFIG = Path(__file__).resolve().parents[2] / "pace.json"
WS = Path(__file__).resolve().parents[3]
DEFAULTS = {"enabled": True, "pull": True, "weekly_hold_pct": 90, "hold": None, "queues": {}}
NAMED = 2                  # queued items the pace line names (the rest is a count)
SAMPLES = Path.home() / ".claude" / "workbench-agent" / "quota-samples.jsonl"
MAX_AGE_S = 10 * 60        # a reading older than this is not shown as the current state
SLACK_PTS = 6              # within this many points of the elapsed share is "on pace"
WINDOW_S = 5 * 3600
KPI = Path(os.environ.get("LANEWATCH_HOME") or Path.home() / "ai" / "logs" / "lane-watch") / "kpi.json"   # tools/lanewatch/kpi.py refresh()
KPI_MAX_AGE_S = 15 * 60    # lanewatch's tick (every 2 min) rewrites it at least every 5; older = the timer is off
_cfg = {"seen": None, "data": dict(DEFAULTS)}
_LOCK = threading.Lock()


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def enabled():
    if os.environ.get("WB_PACE", "").strip() in ("0", "off", "false"):
        return False
    with _LOCK:
        try:
            st = CONFIG.stat()
            seen = (str(CONFIG), st.st_mtime_ns, st.st_size)
            if seen != _cfg["seen"]:
                raw = json.loads(CONFIG.read_text(encoding="utf-8"))
                _cfg["data"] = {**DEFAULTS, **raw} if isinstance(raw, dict) else dict(DEFAULTS)
                _cfg["seen"] = seen
        except (OSError, ValueError):
            _cfg["seen"], _cfg["data"] = None, dict(DEFAULTS)
        return bool(_cfg["data"].get("enabled", True))


def config():
    """pace.json merged over DEFAULTS (refreshed by `enabled`, cached by mtime)."""
    enabled()
    return _cfg["data"]


def _from_server():
    """The meter the server holds, never asking the endpoint: {t, s, sr, w} or None."""
    try:
        from .. import quota as Q
        lim, at = Q._lim.get("data"), Q._lim.get("at") or 0
    except Exception:
        return None
    if not lim or lim.get("error") and not lim.get("session"):
        return None
    ses, wk = lim.get("session") or {}, lim.get("week") or {}
    return {"t": lim.get("fetched") or at, "s": ses.get("pct"), "sr": ses.get("resets_at"), "w": wk.get("pct")}


def _from_samples():
    """The last sampled reading, from the tail of the samples file."""
    try:
        with open(SAMPLES, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    ahead = datetime.now().timestamp() + 60      # the real clock: a row dated past it is a test's and would win forever
    for ln in reversed(tail):
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        t = _num(row.get("t")) if isinstance(row, dict) else None
        if t is not None and t <= ahead:
            return row
    return None


def reading(now):
    """The freshest usable meter reading ({t, s, sr, w}) or None; starts a background refresh if all are stale."""
    best, best_t = None, -1.0
    for src in (_from_server, _from_samples):
        r = src()
        rt = _num(r.get("t")) if isinstance(r, dict) else None
        if r and _num(r.get("s")) is not None and _num(r.get("sr")) and (best is None or (rt or 0) > best_t):
            best, best_t = r, rt or 0.0
    if best is None or now - best_t > MAX_AGE_S:
        try:
            from .. import quota as Q
            Q._refresh_limits()
        except Exception:
            pass
        return best if best and now - best_t <= MAX_AGE_S else None
    return best


def verdict(used, elapsed):
    d = used - elapsed
    if d > SLACK_PTS:
        return f"ahead by {d:.0f} pts: slow down"
    if d < -SLACK_PTS:
        return f"behind by {-d:.0f} pts: room to run more"
    return "on pace"


def _window(r, now):
    used, sr = (_num(r.get("s")), _num(r.get("sr"))) if isinstance(r, dict) else (None, None)
    if used is None or not sr:
        return None
    left = sr - now
    if not (0 < left <= WINDOW_S + 300):
        return None
    return used, sr, left, min(100.0, max(0.0, (WINDOW_S - left) / WINDOW_S * 100))


def line(now=None, r=None):
    """The one-line pace note, or None when there is no current meter reading."""
    now = time.time() if now is None else now
    r = r if r is not None else reading(now)
    w = _window(r, now)
    if not w:
        return None
    used, sr, left, elapsed = w
    out = (f"[pace] 5h {used:.0f}% used, resets {time.strftime('%H:%M', time.localtime(sr))} "
           f"({left / 60:.0f} min), {elapsed:.0f}% of window elapsed -> {verdict(used, elapsed)}")
    wk = _num(r.get("w"))
    return out + f" | weekly {wk:.0f}%" if wk is not None else out


def cards_field(now=None):
    """`cards: 61% useful today (0.7 card-h failed)` while a lane campaign is active, else ""."""
    now = time.time() if now is None else now
    try:
        k = json.loads(KPI.read_text(encoding="utf-8"))
        if not isinstance(k, dict) or not k.get("active") or now - float(k.get("t") or 0) > KPI_MAX_AGE_S or k.get("useful_pct") is None:
            return ""
        if k.get("day") != time.strftime("%Y-%m-%d", time.localtime(now)):
            return ""
        return f"cards: {float(k['useful_pct']):.0f}% useful today ({float(k.get('failed_h') or 0):.1f} card-h failed)"
    except (OSError, ValueError, TypeError):
        return ""


def behind(r, now):
    """Points the 5-hour meter runs behind the window's elapsed share (> SLACK_PTS: room to run), else 0."""
    w = _window(r, now)
    if not w:
        return 0
    d = w[3] - w[0]
    return round(d) if d > SLACK_PTS else 0


# ── queued work and what holds it ───────────────────────────────────────────
def orchestrator(s):
    """A pane that starts workers: a surface with Delegation on, not a local model."""
    from .. import providers
    if s is None or not providers.get_adapter(getattr(s, "provider", "")).caps.supports_delegation:
        return False
    try:
        from .. import delegation
        return bool(delegation.surface(s) and delegation.enabled(s))
    except Exception:
        return False


def _parked(s):
    from .. import parked
    return [{"id": p["id"], "name": p["name"], "source": "parked", "gpu": bool(p.get("gpu")),
             "launch": f"python workbench/delegate.py start --parked {p['id']}"}
            for p in parked.items(parent=getattr(s, "key", None), project=getattr(s, "pid", None))]


def _dir_items(q):
    """Items of one configured queue source: JSON files in its dirs, best first (expqueue._ranked's order)."""
    rows = []
    for d in q.get("dirs") or []:
        p = Path(d) if Path(d).is_absolute() else WS / d
        try:
            files = list(p.glob("*.json"))
        except OSError:
            continue
        for f in files:
            try:
                x = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(x, dict) or any(x.get(k) for k in q.get("skip") or ()):
                continue
            rows.append(x | {"_id": x.get("id") or f.stem})
    rows.sort(key=lambda x: (x.get("rank") if isinstance(x.get("rank"), (int, float)) else 1e9, str(x.get("proposed", ""))))
    label = q.get("label") or "queue"
    return [{"id": x["_id"], "name": f"{label} {x['_id']}", "source": label, "gpu": bool(x.get("gpu", q.get("gpu"))),
             "launch": q.get("launch") or ""} for x in rows]


def _busy(x):
    from .. import agentchildren, delegation, shellwake
    sid = getattr(x, "sid", None)
    return bool(delegation.live_workers(x) or (sid and (sid in agentchildren.RUNNING or sid in shellwake.LIVE)))


def owns_queues(s):
    """One pane per project pulls its configured queues, so two orchestrators never start the same FLOW item: of the
    project's live orchestrator panes, one with workers or runs going, then the one active last."""
    from .. import agent as A
    from ..agentloop import last_active
    with A._SLOCK:                       # only the copy under the lock: `_drain` holds the pane's `life` already
        sessions = list(A._SESSIONS.values())
    peers = [x for x in sessions if getattr(x, "pid", None) == getattr(s, "pid", None)
             and not x.retired and x.proc and x.proc.poll() is None and orchestrator(x)]
    if len(peers) <= 1:
        return True
    best = max(peers, key=lambda x: (_busy(x), last_active(x) or 0, x.key))
    return best.key == s.key


def queued(s):
    """What this pane could start next: its parked briefs, then its project's configured queues (only for the pane that
    owns them, `owns_queues`). Never raises."""
    out = []
    try:
        out += _parked(s)
    except Exception:
        pass
    qmap = config().get("queues")
    raw_qs = qmap.get(getattr(s, "pid", "") or "", []) if isinstance(qmap, dict) else []
    qs = [q for q in (raw_qs if isinstance(raw_qs, list) else []) if isinstance(q, dict) and q.get("enabled") is not False]
    try:
        mine = bool(qs) and owns_queues(s)
    except Exception:
        mine = False
    for q in qs if mine else []:
        try:
            out += _dir_items(q)
        except Exception:
            continue
    return out


def _load_tool(name, *parts):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, WS.joinpath(*parts))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def quiet_hours():
    """Why the GPU queue is paused right now (tools/gpuq/quiet.py), or None."""
    try:
        paused, why = _load_tool("_gpuq_quiet", "tools", "gpuq", "quiet.py").effective()
        return (why or "GPU queue paused") if paused else None
    except Exception:
        return None


def held(r, now=None):
    """Why nothing should be started now (a budget hold), or None."""
    cfg = config()
    h = cfg.get("hold")
    if h:
        until = _num(h.get("until")) if isinstance(h, dict) else None
        if not until or (time.time() if now is None else now) < until:
            return "hold: " + (h.get("why") if isinstance(h, dict) and h.get("why") else "pace.json")
    cap, wk = _num(cfg.get("weekly_hold_pct")), _num(r.get("w")) if isinstance(r, dict) else None
    if cap is not None and wk is not None and wk >= cap:
        return f"weekly {wk:.0f}% >= {cap:.0f}% hold"
    return None


def pull(s, now=None, r=None):
    """{behind, items, held, waiting} when an orchestrator runs behind with work queued, else None.
    `items`: what may start now; `waiting`: GPU items held by quiet hours; `held`: why nothing starts (a budget hold or quiet hours)."""
    now = time.time() if now is None else now
    if not config().get("pull", True) or not orchestrator(s):
        return None
    r = r if r is not None else reading(now)
    pts = behind(r, now)
    if not pts:
        return None
    items = queued(s)
    if not items:
        return None
    why = held(r, now)
    if why:
        return {"behind": pts, "items": [], "held": why, "waiting": items}
    quiet = quiet_hours() if any(i["gpu"] for i in items) else None
    ok = [i for i in items if not (quiet and i["gpu"])]
    return {"behind": pts, "items": ok, "held": None if ok else quiet, "waiting": [i for i in items if quiet and i["gpu"]],
            "quiet": quiet}


def suffix(p):
    """The pace line's tail for a pull: the next items by name, or why they wait."""
    if not p:
        return ""
    if not p["items"]:
        return f" | queued {len(p['waiting'])}, held: {p['held']}"
    names = [f'"{i["name"]}"' if i["source"] == "parked" else i["name"] for i in p["items"][:NAMED]]
    more = len(p["items"]) - NAMED
    return f" | queued: {', '.join(names)}" + (f" (+{more})" if more > 0 else "") + ": start them"


_SLEEP_NOTED = {}         # session key -> the sleep period (epoch `since`) it was already told about


def sleep_note(session, now=None):
    """The `[sleep]` line for a front pane whose the owner-typed turn arrives while tools/sleep.py says he is asleep (25-10-2026:
    quiet hours follow his bed/awake word and nothing flips them on a clock, so his first message while asleep is the
    cue that he may be up). Once per sleep period per pane; also records the activity for the watcher check `sleep-state`.
    None for a quiet (automatic) turn, a child pane or when he is awake."""
    try:
        if session is None or getattr(session, "quiet", False):
            return None
        from .. import delegation
        if not delegation.surface(session):
            return None
        mod = _load_tool("_owner_sleep", "tools", "sleep.py")
        if not mod.asleep():
            return None
        st = mod.state()
        mod.note_active(getattr(session, "key", "") or "pane", now)
        from .. import agent as A
        with A._SLOCK:
            live = set(A._SESSIONS)
        with _LOCK:
            if _SLEEP_NOTED.get(session.key) == st["since"]:
                return None
            for k in [k for k in _SLEEP_NOTED if k not in live and k != session.key]:
                _SLEEP_NOTED.pop(k, None)
            _SLEEP_NOTED[session.key] = st["since"]
        when = time.strftime("%d-%m %H:%M", time.localtime(st["since"]))
        return (f"[sleep] the owner's sleep state is ASLEEP since {when} ({st['source']}), yet he just wrote to you. Quiet hours "
                f"(letters, phone, GPU queue) follow that state, not the clock. If his message shows he is awake, or you ask and "
                f"he says so, run: python tools/sleep.py awake --source \"The owner, dd-mm: <his words>\"")
    except Exception:
        return None


def text(session=None, now=None, r=None):
    """What `_drain` inserts above a turn, or None; never raises: the [pace] line, then the [sleep] note."""
    out = _pace_text(session, now, r)
    note = sleep_note(session, now)
    return "\n".join(x for x in (out, note) if x) or None


def _with_cloud(out):
    """The cloud-credit pacing field (workbench/cloudrun.py pace_field), placed before `| weekly` so the line still ends at
    the weekly meter (tools/injected_text.py PACE_LINES). Nothing when the credit is used up, expired or unreadable."""
    try:
        try:
            import cloudrun
        except ImportError:
            import sys
            sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
            import cloudrun
        field = cloudrun.pace_field()
        sync = cloudrun.sync_line(short=True)            # only while constant: `sync: constant (2 cloud runs live, last push 07:58)`
        field = " | ".join(x for x in (field, sync) if x)
    except Exception:
        return out
    if not field:
        return out
    head, sep, tail = out.partition(" | weekly")
    return f"{head} | {field}{sep}{tail}"


def _pace_text(session=None, now=None, r=None):
    """The [pace] line (and the orchestrator pull suffix), or None."""
    try:
        if not enabled():
            return None
        now = time.time() if now is None else now
        r = r if r is not None else reading(now)
        out = line(now, r) if r else None
        cards = cards_field(now) if out and (session is None or orchestrator(session)) else ""
        out += f" | {cards}" if cards else ""
        if out and (session is None or orchestrator(session)):
            out = _with_cloud(out)
        if out and session is not None:
            try:
                out += suffix(pull(session, now, r))
            except Exception:
                pass
        return out
    except Exception:
        return None
