"""Background-refreshed live context cache for Walk Mode (panes/walk.py).

Keeps a compact, spoken-ready snapshot of active project NOW.md highlights, running and recently
completed delegated workers, GPU/Slurm state, vitals, and sign-off counts warm in memory so a
walk turn reads it in <1 ms with zero blocking I/O (no synchronous squeue/nvidia-smi/disk walks).
Per-brain recent replies are pulled directly from the in-memory session event deque (<0.1 ms).

Strictly bounded (default MAX_CHARS = 1600, ~350-400 tokens) and stamped with snapshot age so
Walk Mode can answer status / "what finished?" / "what are the new findings?" questions in one
zero-tool turn while knowing when a snapshot is stale. Never injected into non-voice text turns.
"""
import contextlib
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from ._live import keep

ROOT = Path(__file__).resolve().parents[2]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

REFRESH_S = 20.0            # background refresh cadence (squeue, GPUs, projects, workers)
SLOW_REFRESH_S = 120.0      # slower checks (vitals, sign-off tray)
STALE_S = 60.0              # past this age the header flags the snapshot as stale
RECENT_WORKER_S = 2 * 3600  # recently completed workers kept in the snapshot
MAX_CHARS = 1600            # hard cap on the preloaded context block (~350-400 tokens)
MAX_PROJECTS = 4
MAX_RUNNING = 4
MAX_RECENT = 4
MAX_BRAIN_REPLIES = 2

_LOCK = keep(globals(), "_LOCK", threading.RLock)
_WAKE = keep(globals(), "_WAKE", threading.Event)
_FORCE_WAKE = keep(globals(), "_FORCE_WAKE", threading.Event)
_CTX_THREAD = keep(globals(), "_CTX_THREAD", lambda: {"thread": None})
_CACHE = keep(globals(), "_CACHE", lambda: {
    "built_at": 0.0, "slow_at": 0.0, "refresh_ms": 0.0,
    "projects": [], "workers_run": [], "workers_done": [],
    "gpus": "", "slurm": None, "vitals": [], "tray": None,
})


def _short(text, n=140):
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:max(1, n - 1)].rsplit(" ", 1)[0] + "…"


def _spoken(text, n=140):
    try:
        from . import pocket
        t = pocket.spoken_reply(text)
    except Exception:                               # noqa: BLE001
        t = str(text or "")
    return _short(t, n)


def _strip_md_line(raw):
    t = re.sub(r"<!--.*?-->", "", str(raw or ""), flags=re.S)
    lines = []
    for ln in t.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("---") or s.startswith("|"):
            continue
        s = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
        s = re.sub(r"`([^`]+)`", r"\1", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
        if s:
            lines.append(s)
        if len(lines) >= 2:
            break
    return _short(" ".join(lines), 120)


def _scan_projects(root=None):
    """Top recently modified projects/*/NOW.md highlights, newest first."""
    base = Path(root or ROOT) / "projects"
    if not base.is_dir():
        return []
    found = []
    try:
        for p in base.iterdir():
            if not p.is_dir():
                continue
            now_md = p / "NOW.md"
            try:
                st, summary = now_md.stat(), _strip_md_line(now_md.read_text(encoding="utf-8")[:2500])
            except OSError:
                continue
            if summary:
                found.append({"id": p.name, "summary": summary, "mtime": st.st_mtime})
    except OSError:
        return []
    found.sort(key=lambda r: r["mtime"], reverse=True)
    return found[:MAX_PROJECTS]


def _scan_gpus():
    """One-line GPU memory/util summary, or empty string if nvidia-smi is absent."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,memory.free,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=2, creationflags=NO_WINDOW,
        )
        if r.returncode != 0:
            return ""
        parts = []
        for ln in r.stdout.strip().splitlines():
            cols = [c.strip() for c in ln.split(",")]
            if len(cols) >= 4:
                try:
                    free_g, tot_g = float(cols[1]) / 1024.0, float(cols[2]) / 1024.0
                    parts.append(f"GPU{cols[0]} {free_g:.1f}/{tot_g:.0f}G free {cols[3]}%")
                except ValueError:
                    continue
        return ", ".join(parts)
    except Exception:                               # noqa: BLE001
        return ""


def _scan_slurm():
    """Slurm queue rows, or None if squeue is unavailable."""
    try:
        r = subprocess.run(
            ["squeue", "-h", "-o", "%j|%T|%M"],
            capture_output=True, text=True, timeout=2, creationflags=NO_WINDOW,
        )
        if r.returncode != 0:
            return None
        rows = [ln.split("|") for ln in r.stdout.splitlines() if ln.count("|") == 2]
        return [{"name": x[0], "state": x[1].lower(), "time": x[2]} for x in rows]
    except Exception:                               # noqa: BLE001
        return None


def _scan_workers(now=None):
    """(running, recently_completed) from delegated children + live sessions."""
    now = now or time.time()
    running, done = [], []
    seen = set()
    try:
        from . import agent as A
        children = A._children()
        # Monitor exposes .children(); support mocked dicts cleanly too.
        if hasattr(children, "children"):
            records = children.children()
        elif isinstance(children, dict):
            records = children
        else:
            records = {}
    except Exception:                               # noqa: BLE001
        records = {}
    if isinstance(records, dict):
        items = list(records.items())
    else:
        items = [(r.get("child_key") or r.get("pane_key") or "", r) for r in (records or []) if isinstance(r, dict)]

    # Newest activity first
    def _num(v, d=0.0):
        try:
            return float(v) if v is not None else d
        except (TypeError, ValueError):
            return d

    items.sort(key=lambda kv: _num(kv[1].get("changed") or kv[1].get("created")) if isinstance(kv[1], dict) else 0.0, reverse=True)
    seen_names = set()
    for key, rec in items:
        if not isinstance(rec, dict):
            continue
        del_info = rec.get("delegate") if isinstance(rec.get("delegate"), dict) else None
        if not del_info:
            continue
        name = str(del_info.get("name") or rec.get("name") or key)[:50]
        if (name.startswith("blind review:") or name.startswith("film critic:")
                or name.lower() == "paused worker" or name in seen_names):
            continue                                # internal verifier / duplicate noise
        status = str(rec.get("status") or "").lower()
        proj = str(rec.get("project") or "")
        last_txt = str(rec.get("last_text") or "").strip()
        if last_txt in ("[quiet]", "oauth_org_not_allowed"):
            last_txt = ""
        note = _spoken(last_txt, 85) if last_txt else ""
        created = _num(rec.get("created"), now)
        changed = _num(rec.get("changed"), created)
        if status in ("running", "registered", "queued"):
            if len(running) < MAX_RUNNING:
                seen.add(key); seen_names.add(name)
                running.append({"name": name, "project": proj, "elapsed_min": max(0, round((now - created) / 60)), "note": note})
        elif now - changed <= RECENT_WORKER_S and note and status != "failed":
            if len(done) < MAX_RECENT:
                seen.add(key); seen_names.add(name)
                done.append({"name": name, "project": proj, "ago_min": max(0, round((now - changed) / 60)), "note": note})
        if len(running) >= MAX_RUNNING and len(done) >= MAX_RECENT:
            break

    # Include any live busy sessions not already listed via children
    try:
        from . import agent as A, pocket
        for s in list(A._SESSIONS.values()):
            if getattr(s, "retired", False) or not getattr(s, "busy", False) or s.key in seen:
                continue
            started = getattr(s, "started_turn", None)
            running.append({"name": pocket._title(s), "project": getattr(s, "pid", ""),
                            "elapsed_min": max(0, round((now - started) / 60)) if started else 0, "note": ""})
            seen.add(s.key)
            if len(running) >= MAX_RUNNING:
                break
    except Exception:                               # noqa: BLE001
        pass

    return running[:MAX_RUNNING], done[:MAX_RECENT]


def _scan_slow(root=None):
    """Red vitals + sign-off tray count."""
    vit, tray = [], None
    tools_dir = str(Path(root or ROOT) / "tools")
    if tools_dir not in sys.path:
        sys.path.append(tools_dir)
    try:
        import vitals
        vit = [f"{row['name']} ({row.get('metric')}: {row.get('value')})"
               for row in vitals.check() if not row.get("ok") and row.get("used", True)]
    except Exception:                               # noqa: BLE001
        pass
    try:
        from . import signoff
        tray = signoff._waiting({}).get("count")
    except Exception:                               # noqa: BLE001
        pass
    return vit, tray


def refresh_now(force_slow=False, root=None):
    """Run one synchronous refresh of the in-memory cache (called by the background thread or tests)."""
    if threading.current_thread().name == "walk-ctx-refresh":
        raise SystemExit                            # retire pre-reload unconditional 20 s polling thread on next wake
    t0 = time.perf_counter()
    now = time.time()
    projects = _scan_projects(root)
    workers_run, workers_done = _scan_workers(now)
    gpus = _scan_gpus()
    slurm = _scan_slurm()
    with _LOCK:
        need_slow = force_slow or _CACHE["slow_at"] == 0.0 or (now - _CACHE["slow_at"] >= SLOW_REFRESH_S)
        vit, tray = _CACHE["vitals"], _CACHE["tray"]
    if need_slow:
        vit, tray = _scan_slow(root)
    ms = round((time.perf_counter() - t0) * 1000.0, 2)
    with _LOCK:
        _CACHE.update(built_at=time.time(), slow_at=time.time() if need_slow else _CACHE["slow_at"],
                      refresh_ms=ms, projects=projects, workers_run=workers_run, workers_done=workers_done,
                      gpus=gpus, slurm=slurm, vitals=vit, tray=tray)
    return ms


def _walk_active():
    """True while at least one non-ended Walk call or unexpired walk ticket exists."""
    try:
        from . import walk as W
        now = time.time()
        with W._LOCK:
            if any(not getattr(w, "ended", False) for w in W._WALKS.values()):
                return True
            return any(exp >= now for exp, _ in W._TICKETS.values())
    except Exception:                               # noqa: BLE001
        return False


def trigger():
    """Request an asynchronous cache refresh without blocking the caller."""
    _FORCE_WAKE.set()
    _WAKE.set()


def _loop():
    while True:
        if not _walk_active() and not _FORCE_WAKE.is_set():
            _WAKE.wait()                            # idle at 0 % CPU when no Walk call is active
            _WAKE.clear()
            continue
        _FORCE_WAKE.clear()
        _WAKE.clear()
        try:
            refresh_now()
        except Exception:                           # noqa: BLE001
            pass
        if _walk_active():
            _WAKE.wait(REFRESH_S)
            _WAKE.clear()


def ensure_started(force=False):
    """Start the background refresh daemon once per process (idles at 0 % CPU until a walk is active or triggered)."""
    if not force and ("unittest" in sys.modules or "pytest" in sys.modules):
        return
    with _LOCK:
        t = _CTX_THREAD.get("thread")
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=_loop, daemon=True, name="walk-ctx")
        _CTX_THREAD["thread"] = t
        t.start()


def brain_recent(brain_key, limit=MAX_BRAIN_REPLIES):
    """Last `limit` spoken-plain assistant replies from the chosen brain session (pure in-memory, <0.1 ms)."""
    if not brain_key:
        return []
    try:
        from . import agent as A
        s = A._SESSIONS.get(brain_key)
    except Exception:                               # noqa: BLE001
        return []
    if s is None:
        return []
    with (getattr(s, "lock", None) or contextlib.nullcontext()):
        events = list(getattr(s, "events", ()) or ())
    replies = []
    cur_text = ""
    for ev in events:
        if not isinstance(ev, dict) or ev.get("parent") or ev.get("ephemeral"):
            continue
        k = ev.get("kind")
        if k == "user":
            cur_text = ""
        elif k == "text":
            cur_text = str(ev.get("text") or "")
        elif k == "result" and cur_text.strip() and cur_text.strip() != "[quiet]":
            replies.append(_spoken(cur_text, 150))
            cur_text = ""
    if cur_text.strip() and cur_text.strip() != "[quiet]":
        replies.append(_spoken(cur_text, 150))
    return replies[-limit:]


def cached_slurm():
    """Cached Slurm rows (or None if unavailable / not yet built)."""
    with _LOCK:
        return list(_CACHE["slurm"]) if _CACHE["slurm"] is not None else None


def cached_slow():
    """(vitals, tray) from cache."""
    with _LOCK:
        return list(_CACHE["vitals"]), _CACHE["tray"]


def render(brain_key=None, max_chars=MAX_CHARS, now=None):
    """Return (text, meta) from the in-memory cache in <1 ms with zero blocking I/O.

    Strictly bounded to `max_chars` and stamped with age_s and staleness.
    """
    t0 = time.perf_counter()
    now = now or time.time()
    with _LOCK:
        built_at = _CACHE["built_at"]
        projects = list(_CACHE["projects"])
        w_run = list(_CACHE["workers_run"])
        w_done = list(_CACHE["workers_done"])
        gpus = _CACHE["gpus"]
        slurm = list(_CACHE["slurm"]) if _CACHE["slurm"] is not None else None
        vitals = list(_CACHE["vitals"])
        tray = _CACHE["tray"]

    age_s = round(max(0.0, now - built_at)) if built_at > 0 else None
    stale = built_at == 0.0 or (age_s is not None and age_s > STALE_S)
    stamp = datetime.fromtimestamp(now).strftime("%d-%m %H:%M")
    if built_at == 0.0:
        header = f"Preloaded live context (warming, {stamp} — call workbench_status if empty):"
    elif stale:
        header = f"Preloaded live context (age {age_s}s, STALE, {stamp} — call workbench_status for fresh state):"
    else:
        header = f"Preloaded live context (age {age_s}s, {stamp}):"

    lines = [header]

    # 1. Recent brain replies (highest immediate value for "what are the new findings?")
    recent_brain = brain_recent(brain_key)
    if recent_brain:
        lines.append("Brain latest: " + " | ".join(recent_brain))

    # 2. Recently completed workers (findings ready right now)
    if w_done:
        parts = [f"{w['name']} ({w['ago_min']}m ago): {w['note']}" for w in w_done]
        lines.append("Recently finished: " + "; ".join(parts))

    # 3. Active / running workers
    if w_run:
        parts = [
            f"{w['name']} ({w['elapsed_min']}m)" + (f": {w['note']}" if w.get("note") else "")
            for w in w_run
        ]
        lines.append(f"Running ({len(w_run)}): " + "; ".join(parts))
    else:
        lines.append("Running: none.")

    # 4. Active project NOW.md highlights
    if projects:
        parts = [f"{p['id']}: {p['summary']}" for p in projects]
        lines.append("Projects: " + " | ".join(parts))

    # 5. GPU / Slurm / system health (1 crisp line) — reserve room so System never gets truncated away
    sys_line = ""
    sys_bits = []
    if gpus:
        sys_bits.append(gpus)
    if slurm is not None:
        run_j = [j for j in slurm if j["state"] == "running"]
        pend_j = [j for j in slurm if j["state"] == "pending"]
        s_txt = f"Slurm {len(run_j)} run" + (f" ({', '.join(j['name'] for j in run_j[:3])})" if run_j else "") + f", {len(pend_j)} pend"
        sys_bits.append(s_txt)
    if tray is not None:
        sys_bits.append(f"Sign-off: {tray}")
    if vitals:
        sys_bits.append("Red vitals: " + "; ".join(vitals[:3]))
    if sys_bits:
        sys_line = _short("System: " + " | ".join(sys_bits), 220)

    # Strictly bound total length to max_chars while preserving the System line
    budget = max_chars - (len(sys_line) + 1 if sys_line else 0)
    out = []
    used = 0
    for ln in lines:
        add = ln if not out else "\n" + ln
        if used + len(add) <= budget:
            out.append(ln)
            used += len(add)
        else:
            rem = budget - used - (1 if out else 0)
            if rem > 24:
                out.append(_short(ln, rem))
            break
    if sys_line:
        out.append(sys_line)
    text = "\n".join(out)[:max_chars]
    meta = {"ctx_ms": round((time.perf_counter() - t0) * 1000.0, 3), "age_s": age_s, "stale": stale,
            "chars": len(text), "est_tokens": len(text) // 4}
    return text, meta
