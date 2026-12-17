"""The fixer's trigger: a new kind of server error starts one Opus 5.5 fixer (2026-10-06).

"when something breaks it should alert a maintainer/fixer agent and have him fix it
not go to me", and "it should be a single opus 5.5 that has ability to spawn helpers when needed".
This replaced the red dot on Ops; Ops > Errors stays as the record and shows what the fixer did.

completion_outbox.tick (every 2 s) calls tick(), which reads errors.jsonl at most every CHECK_S. An
error's kind is key_of(group): where, type, and the files and functions of its frames; no line
numbers, message, pid or time, so the same fault after an edit or a restart is still one kind.
A kind gets one fixer (tools/fixer.py run), and one more only if it comes back after the first fix
went live. One fixer at a time, at most DAILY a day; the rest wait their turn. Errors from before
the watcher first ran are left alone.

Only the live checkout runs it: a twin or side checkout is a linked worktree (its `.git` is a file)
and a scratch server runs no outbox loop. WB_FIXER=0 turns it off, WB_FIXER=1 on anywhere (tests).
tools/fixer.py writes <checkout>/.workbench/fixer/state.json; this module only reads it, and keeps
its own `since` in watch.json.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from ._live import keep

ROOT = Path(__file__).resolve().parents[2]
CHECK_S = 15
DAILY = 4                     # fixers started in any 24 h; a storm of new errors waits
RETRY_AFTER_LIVE = 2          # attempts per kind: the first, and one if it comes back after going live
MAX_TRIES, RETRY_WAIT = 3, 3600   # after a usage limit or a runner failure
LAUNCH_GRACE = 120            # a launched runner has this long to write running.json
NO_WINDOW = 0x08000000
DETACHED = 0x00000008
NEW_GROUP = 0x00000200
BREAKAWAY = 0x01000000

_last = keep(globals(), "_last", lambda: [0.0])
_launched = keep(globals(), "_launched", dict)        # key -> times it was spawned by this server
MAX_SPAWNS = 3                # runners that die before closing their entry are not started forever


def fixer_dir():
    return Path(os.environ.get("WB_FIXER_DIR") or ROOT / ".workbench" / "fixer")


def enabled():
    flag = os.environ.get("WB_FIXER")
    if flag in ("0", "1"):
        return flag == "1"
    return (ROOT / ".git").is_dir()


def key_of(g):
    where = re.sub(r"\d+", "#", str(g.get("where") or ""))
    frames = [(f.get("file"), f.get("fn")) for f in g.get("frames") or []]
    return hashlib.blake2b(json.dumps([where, g.get("type"), frames]).encode(),
                           digest_size=6).hexdigest()


def _read(name):
    try: d = json.loads((fixer_dir() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError): return {}
    return d if isinstance(d, dict) else {}


def state():
    return _read("state.json")


def running():
    """The runner's running.json while its pid lives, else None."""
    r = _read("running.json")
    pid = r.get("pid")
    if not pid:
        return None
    try:
        import psutil
        p = psutil.Process(int(pid))
        if p.is_running() and p.status() != psutil.STATUS_ZOMBIE and \
                abs(p.create_time() - float(r.get("created") or p.create_time())) < 2:
            return r
    except Exception:                                        # noqa: BLE001 - gone, or no psutil
        return None
    return None


def _due(g, kinds, now):
    st = kinds.get(key_of(g))
    if st is None:
        return True
    n = st.get("attempts") or 0
    if st.get("status") == "live":
        return (g.get("last") or 0) > (st.get("landed_at") or 0) and n < RETRY_AFTER_LIVE
    # a usage limit, the runner failing or dying mid-fix (tick() only gets here with none running)
    # say nothing about the error: try again later
    return (st.get("status") in ("waiting_limit", "error", "fixing") and n < MAX_TRIES
            and now - (st.get("ended") or st.get("started") or 0) > RETRY_WAIT)


STALE_AFTER_S, MAX_REDOS = 6 * 3600, 1     # tools/fixer.py's own: a fix held off main by a conflict this long goes back to the fixer, once


def stale(kinds, now):
    """The key of a fix that has sat in conflict STALE_AFTER_S: its run drops it when main already passes, else redoes it on current main
    (tools/fixer.py settle). Bug hunt E, 19-11: d358c4f69fba sat 42 h in conflict and the watcher woke Home instead."""
    for k, s in sorted(kinds.items(), key=lambda kv: kv[1].get("ended") or 0 if isinstance(kv[1], dict) else 0):
        if not isinstance(s, dict): continue
        ended = s.get("ended") or s.get("started") or 0
        silent = [t for t in _launched.get(k, ()) if t >= ended]
        wait = RETRY_WAIT if s.get("meter_held") else STALE_AFTER_S          # a redo the meter held comes back in an hour
        if (s.get("status") == "conflict" and (s.get("redos") or 0) < MAX_REDOS and now - ended >= wait
                and len(silent) < MAX_SPAWNS):
            return k
    return None


def spawn(key):
    argv = [sys.executable, str(ROOT / "tools" / "fixer.py"), "run", "--key", key]
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
                        "WORKBENCH_RUN_SID", "WB_AGENT_KEY")}
    kw = dict(cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL, close_fds=True)
    if os.name != "nt":        # creationflags is Windows-only; a new session outlives the server on Linux
        from . import agentbox
        return agentbox.popen(argv, "fixer-" + key, start_new_session=True, **kw)
    try:        # outlive a server restart: out of the server's job when Windows allows it
        return subprocess.Popen(argv, creationflags=NO_WINDOW | DETACHED | NEW_GROUP | BREAKAWAY, **kw)
    except OSError:
        return subprocess.Popen(argv, creationflags=NO_WINDOW | DETACHED | NEW_GROUP, **kw)


def tick(now=None, launch=spawn, groups=None):
    """Start the next fixer if one is due. Returns the key it started, else None."""
    if not enabled():
        return None
    now = time.time() if now is None else now
    if now - _last[0] < CHECK_S:
        return None
    _last[0] = now
    d = fixer_dir()
    watch = _read("watch.json")
    if not watch.get("since"):
        d.mkdir(parents=True, exist_ok=True)
        (d / "watch.json").write_text(json.dumps({"since": now}), encoding="utf-8")
        return None
    if running() or any(now - t < LAUNCH_GRACE for ts in _launched.values() for t in ts):
        return None
    kinds = state().get("kinds")
    kinds = kinds if isinstance(kinds, dict) else {}
    started = [s.get("started") or 0 for s in kinds.values() if isinstance(s, dict)]
    if sum(1 for t in started if now - t < 86400) >= DAILY:
        return None
    if groups is None:
        import errlog
        groups = errlog.recent(200)
    for g in sorted(groups, key=lambda g: g.get("first") or 0):
        if str(g.get("where") or "").startswith("watcher "):
            continue                    # an ops state the watcher (tools/watcher) reports and fixes, not a code bug
        key = key_of(g)
        ended = (kinds.get(key) or {}).get("ended") or 0
        silent = [t for t in _launched.get(key, ()) if t >= ended]      # launches its runner never closed
        if (g.get("first") or 0) < watch["since"] or not _due(g, kinds, now) or len(silent) >= MAX_SPAWNS:
            continue
        pend = d / "pending"
        pend.mkdir(parents=True, exist_ok=True)
        (pend / f"{key}.json").write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")
        _launched[key] = [*_launched.get(key, ()), now]
        launch(key)
        return key
    key = stale(kinds, now)
    if key:
        _launched[key] = [*_launched.get(key, ()), now]
        launch(key)
        return key
    return None


def status_of(g, kinds=None):
    """What the fixer did about this error group, for Ops > Errors; None if nothing yet."""
    kinds = (state().get("kinds") or {}) if kinds is None else kinds
    st = kinds.get(key_of(g))
    if not st:
        return None
    fields = ("status", "summary", "commit", "branch", "started", "ended", "landed_at", "reasons", "run_id")
    out = {"key": key_of(g)} | {k: st[k] for k in fields if k in st}
    if out.get("status") == "fixing" and not running():
        out["status"] = "stopped"                 # its runner died; tick() tries again later
    return out
