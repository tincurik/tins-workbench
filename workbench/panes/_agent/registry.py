"""Live sessions: replacement, restoration, reaping and shutdown."""
from pathlib import Path
import atexit
import core
import json
import time

from .. import agent as A, completion_outbox
from .._live import once


def _swap(key, factory):
    """Retire whatever is under `key` and install what `factory` returns."""
    # an armed continue belongs to the conversation being replaced; the pane's
    # sticky toggle stays on and watches for the next reset
    A._resume_at.release(key)
    with A._SWAP:
        with A._SLOCK:
            old = A._SESSIONS.pop(key, None)
        if old is not None:
            old.close()                       # retires it: no later spawn
        try:
            s = factory(old)
        except Exception:
            # A failed provider start/resume must leave the prior conversation
            # available. Its process can resume lazily; its identity stays put.
            if old is not None:
                old.retired = False
                old._rewrite_log()
                old.save_meta()
                with A._SLOCK:
                    A._SESSIONS[key] = old
            raise
        with A._SLOCK:
            A._SESSIONS[key] = s
        if old is not None and getattr(old, "ghost", False):
            # a ghost chat ends here (panes/ghost.py); a new ghost under the same key already owns the files
            from .. import ghost
            ghost.wipe(old, files=not (getattr(s, "ghost", False) and s.key == old.key))
        return s


def _reap():
    """Two clocks: `touched` (unviewed for IDLE_REAP -> close session) and `active` (idle for HIBERNATE -> kill CLI only)."""
    while True:
        time.sleep(A.REAP_TICK)
        try:
            _reap_pass()      # looked up each pass, so a reload's version runs
        except Exception:
            pass


def _safe(fn, default=False):
    try:
        return bool(fn())
    except Exception:
        return default


def _reap_pass():
    now = time.time()
    try:
        from .. import ghost
        ghost.sweep(now)
    except Exception:
        ghost = None
    with A._SLOCK:
        sessions = list(A._SESSIONS.items())
    for k, s in sessions:
        if s.busy or s.perms:
            continue
        if hasattr(s, "sync_profile_if_idle"):
            try: s.sync_profile_if_idle()
            except Exception: pass
        if getattr(s, "ghost", False):
            if ghost is not None and now - s.touched > ghost.GHOST_IDLE:
                with A._SLOCK:
                    evicted = A._SESSIONS.get(k) is s and not s.busy and not s.perms and now - s.touched > ghost.GHOST_IDLE
                    if evicted:
                        A._SESSIONS.pop(k, None)
                if evicted:
                    try: s.close(); ghost.wipe(s)
                    except Exception: pass
            continue
        from . import needed, precold
        outbox_held = _safe(lambda: completion_outbox.holds(s))
        precold_held = _safe(lambda: precold.holds(s, now))
        kept = _safe(lambda: needed.reason(s, safe=True))
        if now - s.touched > A.IDLE_REAP and not kept and not outbox_held and not precold_held:
            with A._SLOCK:
                evicted = A._SESSIONS.get(k) is s and not s.busy and not s.perms and now - s.touched > A.IDLE_REAP
                if evicted:
                    A._SESSIONS.pop(k, None)
            if evicted:
                try: s.close()
                except Exception: pass
            continue
        def _cli_held():
            from .. import leases, shellwake
            return bool(getattr(s, "sid", None) and s.sid in shellwake.LIVE) or bool(leases.holds(s))
        if precold_held or _safe(_cli_held, True) or getattr(s, "hibernated", False):
            continue
        is_worker = _safe(lambda: __import__("panes.delegation", fromlist=["is_worker"]).is_worker(s) or not __import__("panes.delegation", fromlist=["surface"]).surface(s))
        idle_for = now - s.active
        cache_at, cache_ttl = getattr(s, "cache_at", None) or 0, getattr(s, "cache_ttl", None) or 0
        compacted = bool(cache_at and getattr(s, "_precold_for", None) == cache_at)
        cache_expired = bool(cache_at and cache_ttl and now > cache_at + cache_ttl + 60)
        if ((is_worker and not kept and idle_for > A.WORKER_HIBERNATE)
                or (not (is_worker and not kept) and (idle_for > A.HIBERNATE or (not is_worker and (compacted or cache_expired) and idle_for > A.WORKER_HIBERNATE)))):
            try:
                if outbox_held:
                    s._wake_hibernated = True
                s.hibernate()
            except Exception:
                pass


def _shutdown():
    """No agent may survive the server unattended. The registry is the
    authority, not the session list — a process whose Session was replaced is
    still ours to kill.

    Host-kept CLIs (keeper.py) are the exception by design: they are detached,
    not killed, and the next server reattaches them. A server that never comes
    back leaves them to the host's own orphan timeout."""
    A._DETACHED_ALL[0] = True
    with A._SLOCK:
        sessions = list(A._SESSIONS.values())
    for s in sessions:
        try: s.retired = True
        except Exception: pass
    with A._PLOCK:
        kept = [(pid, p) for pid, (p, _k) in A._PROCS.items() if A._is_keeper(p)]
    for pid, p in kept:
        try: p.detach()
        except Exception: pass
        with A._PLOCK:
            A._PROCS.pop(pid, None)
    A.kill_all()


# registered once per process; the lambda reaches the reloaded _shutdown
once(globals(), "_ATEXIT", lambda: atexit.register(lambda: _shutdown()))


def _default_provider():
    """Default provider for a brand-new agent pane (no saved sidecar yet): Gemini-primary
    from routing.json ('google' -> Gemini 4 Neon high), keeping Claude/OpenAI/Local selectable."""
    try:
        from .. import model_routing, providers
        p = (core.HOST.get("default_model") or "").partition(":")[0] or model_routing.default_provider()   # host config default_model
        if providers.is_known(p):
            return p
    except Exception:
        pass
    return "google"


def _get(pid, key, sub="", make=True, cwd=None, provider=None):
    """`cwd` is only for the server's own callers (an armed continue rebuilding
    the session it recorded); a request's directory comes in as `sub`."""
    with A._SLOCK:
        s = A._SESSIONS.get(key)
        if s is not None:
            s.touched = time.time()
            return s
    if not make:
        return None
    # Stopped workers stay stopped when loaded cold (bug hunt F, 19-11); read tombstone before _SLOCK to avoid lock inversion.
    stopped = A._child_blocked(key)
    explicit_dir = bool(cwd or sub)
    root = core.proot(pid)
    from .. import delegation      # a --worktree worker loads cold (a restart) in its own checkout, as /api/agent/new made it
    wt = None if explicit_dir else ((delegation.record_of(key) or {}).get("delegate") or {}).get("worktree")
    cwd = Path(cwd) if cwd else Path(wt) if wt and Path(wt).is_dir() else core.safe(root, sub or "")   # user-supplied, so: checked
    with A._SLOCK:
        s = A._SESSIONS.get(key)
        if s is None:
            from .. import ghost, providers
            ghost_meta = ghost.paths(key)[1]
            is_ghost = ghost_meta.exists()       # a ghost chat (panes/ghost.py) keeps its sidecar apart
            meta_path = ghost_meta if is_ghost else A.STATE_DIR / f"{key}.meta.json"
            if meta_path.exists():
                try:
                    m = json.loads(meta_path.read_text(encoding="utf-8"))
                    m = m if isinstance(m, dict) else {}
                    prov = m.get("provider") or "anthropic"
                    cwd_dir = m.get("cwd_dir")
                    if not explicit_dir and not wt and pid == "workspace" and m.get("project") and m["project"] != "workspace" and cwd_dir:
                        md = Path(cwd_dir)
                        if md.is_dir() and (Path(core.WS).resolve() / "projects") in md.resolve().parents:
                            pid, cwd = m["project"], md
                except (OSError, ValueError):
                    prov = "anthropic"
            elif providers.is_known(provider):
                prov = provider
            elif not is_ghost and (A.STATE_DIR / f"{key}.jsonl").exists():
                prov = "anthropic"
            else:
                prov = _default_provider()
            cls = providers.get_adapter(prov).session_class()
            s = cls(key, pid, cwd)
            if is_ghost:
                s.make_ghost()
            s.restore()
            s.retired = s.retired or stopped
            A._SESSIONS[key] = s
        return s
