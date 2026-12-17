"""CLI availability status for `/api/agent/state` (`cli`, `cli_missing`, `cli_why`, `cli_tried`, `cli_updating`).

Distinguishes real misses from in-flight ccupdate.py updates, brief npm swap races, guest sandbox paths, and agy
session-0 login locks; starts background Claude repair at most once per REPAIR_GAP.
"""
import os
import threading
import time
from pathlib import Path

from .. import agent as A
from .._live import keep

REPAIR_GAP = 1800          # seconds between two repair installs started from here
RELOOK = (0.25, 0.5, 1.0)  # waits before a miss right after a hit counts (the npm swap without a lock)
RECENT_HIT = 300           # a hit this recent makes a miss worth the re-look

_repair = keep(globals(), "_repair", lambda: {"at": 0.0, "running": False, "last": None})
_REPAIR_LOCK = keep(globals(), "_REPAIR_LOCK", threading.Lock)   # concurrent state requests each started an install


def _updating(cli="claude"):
    """True while ccupdate.py holds its install lock (a fresh one: a stale lock is a crashed run)."""
    try:
        import ccupdate
        return time.time() - ccupdate.LOCK.stat().st_mtime < ccupdate.LOCK_STALE
    except Exception:                          # noqa: BLE001 - no updater module or no lock
        return False


def _start_repair():
    """Install the CLI again in the background (one this server had: ccupdate.update(install=True)). Once per REPAIR_GAP."""
    r = _repair
    with _REPAIR_LOCK:
        if r["running"] or time.time() - r["at"] < REPAIR_GAP or os.environ.get("WB_CLI_NO_REPAIR"):
            return False
        r.update(at=time.time(), running=True)

    def go():
        last = None
        try:
            import ccupdate
            last = ccupdate.update(cli="claude", install=True).get("action")
        except Exception as e:                 # noqa: BLE001
            last = f"crashed: {e!r}"
        finally:
            with _REPAIR_LOCK:
                r.update(last=last, running=False)
            A._CLI.update(path=None, checked=0.0)   # the next state looks again at once
    try:
        threading.Thread(target=go, daemon=True, name="cli-repair").start()
    except RuntimeError:
        with _REPAIR_LOCK:
            r["running"] = False
        return False
    return True


def _res(cli, missing=False, why="", tried=(), updating=False):
    return {"cli": cli, "cli_missing": missing, "cli_why": why, "cli_tried": list(tried), "cli_updating": updating}


def _claude():
    hit_before, hit_at = A._CLI.get("path"), A._CLI.get("hit_at") or 0.0
    path = A.find_cli()
    if not path and (hit_before or time.time() - hit_at < RECENT_HIT) and not _updating():
        for w in RELOOK:                       # a binary that was there a moment ago: npm is swapping it
            time.sleep(w)
            A._CLI["checked"] = 0.0
            if (path := A.find_cli()):
                break
    tried = list(A._CLI.get("tried") or [])
    if path:
        return _res(path, tried=tried)
    if _updating():
        return _res(hit_before or A._CLI.get("last_hit") or "claude", updating=True, tried=tried,
                    why="Claude Code is being updated (ccupdate.py, a few minutes); a running chat goes on, a new start waits up to 2 min for it.")
    try:                                        # repair only a CLI this server had (ccupdate's stamp); never install one for a stranger
        import ccupdate
        had = bool(ccupdate.stamp("claude").get("installed"))
    except Exception:                          # noqa: BLE001
        had = False
    if not had:
        return _res(None, missing=True, tried=tried, why="Claude Code is not installed on this server: "
                    "`npm i -g @anthropic-ai/claude-code`, run `claude` once in a terminal to sign in, then send again.")
    started = _start_repair()
    with _REPAIR_LOCK:
        running, last_msg = bool(_repair["running"]), _repair["last"]
    why = ("Claude Code is not installed on this server. " +
           ("Reinstalling it now (ccupdate.py); this note goes away by itself." if started or running
            else f"The last reinstall said: {last_msg or 'nothing yet'}; the next try is automatic."))
    return _res(None, missing=True, why=why, tried=tried, updating=running)


def _guest(s):
    from .. import guestwall
    need = [("claude", guestwall.GUEST_CLAUDE), ("guest daemon", guestwall.GUESTD)]
    tried = [p for _, p in need]
    gone = [f"{n} {p}" for n, p in need if not os.access(p, os.X_OK if n == "claude" else os.R_OK)]
    if not gone:
        return _res("guest sandbox", tried=tried)
    return _res(None, missing=True, tried=tried,
                why="The guest sandbox is not installed on this server (missing: " + ", ".join(gone) +
                    "). The owner's agent installs it with: python tools/guestbox/setup.py install")


def _codex():
    from .. import openai_bridge
    path = openai_bridge.find_cli()
    tried = [f"WB_CODEX_CLI: {os.environ.get('WB_CODEX_CLI') or 'unset'}", "PATH: codex",
             str(Path.home() / "AppData/Local/OpenAI/Codex/bin")]
    if path:
        return _res(path, tried=tried)
    if _updating("codex"):
        return _res("codex", updating=True, tried=tried, why="Codex is being updated (ccupdate.py).")
    return _res(None, missing=True, tried=tried,
                why="Codex is not installed on this server: python workbench/ccupdate.py --cli codex update installs it.")


def _agy():
    from .. import gemini_bridge as B
    tried = [str(p) for p in B.cli_candidates() if p]
    if B.login_locked():
        return _res(None, missing=True, tried=tried,
                    why="Antigravity is installed but its login cannot be read from this server's session (session 0): "
                        "start the server from the signed-in desktop session, or set WB_AGY_ALLOW_SESSION0.")
    if (path := B.find_cli()):
        return _res(path, tried=tried)
    return _res(None, missing=True, tried=tried, why="The Antigravity CLI (agy) is not installed on this server.")


def status(s=None, provider=None):
    """The CLI fields of /api/agent/state for session `s` (or a bare provider when there is no session yet)."""
    from .. import providers
    provider = provider or getattr(s, "provider", None) or A._default_provider()
    return providers.get_adapter(provider).cli_health(s)


def wait_for_update(limit=120, step=2.0):
    """The claude path once an update in progress puts it back, or None at once when nothing is updating. A start can run on
    a send's HTTP thread (routes ensure), so the wait is bounded; past it the error names the update, not a missing CLI."""
    end = time.time() + limit
    while _updating() and time.time() < end:
        time.sleep(step)
        A._CLI["checked"] = 0.0
        path = A.find_cli()
        if path:
            return path
    A._CLI["checked"] = 0.0
    path = A.find_cli()
    if not path and _updating():
        raise RuntimeError("Claude Code is being updated (ccupdate.py); send again in a minute")
    return path
