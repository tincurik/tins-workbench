"""Workbench Claude panes on the interactive CLI instead of `claude -p` (25-10-2026).

The owner: "can we switch all of workbench panes from headless to headed or is that impossible?" and "set it up, we switch onto
headed and then a couple days later we see how much it burns, simple".

WHY  Cross-account evidence (analysis/meter-hunt-2026-10/REPORT.md) says the headless entrypoint (`sdk-cli`) moves the
     5-hour meter about 1.5x as far per unit of work as the interactive one (`cli`). Our own A/B was stopped at
     kappa_I/kappa_H 0.74 [0.33, 1.05]: not conclusive. This switch runs every pane headed, then
     analysis/meter-hunt-2026-10/headed_compare.py compares the burn before and after.

HOW  A pane's argv is wrapped: the agent host starts `_agent/headed_shim.py` where it started `claude -p`; the shim runs
     the real TUI in a hidden PTY and speaks the same stream-json on its stdin/stdout (its docstring has the mapping and the
     list of what is not at parity). The keeper, ClaudeEvents, interrupt, resume and restart survival do not change.

PATHS THAT STAY HEADLESS (each spawn's mode and reason is logged in SPAWNS; the watcher pages on a headless spawn with a
reason that is not in KEPT_HEADLESS, and on a headed spawn whose transcript says `sdk-cli`):
  local-model  the local Qwen server speaks to a headless CLI only
  ghost        --no-session-persistence is print-only, and a TUI session always writes a transcript
  api          the owner's prepaid API credits (panes/apibilling.py): the key helper and the credit ledger are per -p process
  windows      the shim needs a POSIX pty
  non-pane     one-shot `claude -p` jobs (proof.py, headless jobs, fleet timers) are not panes and never come here

REVERT (one step, takes effect at each pane's next process start; running turns are never touched):
    python workbench/panes/headed.py off        # panes start headless again
    python workbench/panes/headed.py on         # and back
    python workbench/panes/headed.py status
    python workbench/panes/headed.py pilot <pane key>    # one pane headed while the switch is off
  or WB_HEADED=0 in the server's environment (wins over the file).

STATE  ~/.claude/workbench-agent/headed/state.json  {"enabled": bool, "since": ISO, "since_ts": float, "log": [...]}
       ~/.claude/workbench-agent/headed/spawns.jsonl   one line per pane process start

STARTUP DIALOGS (25-10 15:53: a my-project pane died on "Allow external CLAUDE.md file imports?", 90 s after the owner's message)
  The TUI asks per folder what -p never asked. `preapprove` sets the two ~/.claude.json flags for a pane's folder before a
  headed start (the folder must be this repo or a nested repo of ours); the shim answers the dialog when it still shows,
  fails within seconds on a dialog it does not know, and the pane answers that turn headless (claude_process
  `_headed_fallback`, a spawns row with reason 'shim-failed'; the watcher pages on both: headed-fallback, headed-startup).
"""
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

HOME = Path(os.environ.get("WB_HEADED_HOME") or Path.home() / ".claude" / "workbench-agent" / "headed")
STATE = HOME / "state.json"
SPAWNS = HOME / "spawns.jsonl"
SHIM = Path(__file__).resolve().parent / "_agent" / "headed_shim.py"
KEPT_HEADLESS = ("local-model", "ghost", "api", "windows", "not-onboarded")
LOGIN_HINT = "Run 'claude' once in a terminal to sign in, then send again."
FAIL_LIMIT = 2                    # shim start failures for one session before it stays headless (and the watcher pages)
ROOT = Path(__file__).resolve().parents[2]          # this checkout's repo root
CLAUDE_JSON = Path(os.environ.get("WB_CLAUDE_JSON") or Path.home() / ".claude.json")
EXT_FLAGS = ("hasClaudeMdExternalIncludesApproved", "hasClaudeMdExternalIncludesWarningShown")
OWN_REMOTES = ()
_APPROVED = set()                 # config keys already found approved by this process
_LOCK = threading.RLock()         # pane threads read-modify-write state.json (note_failure, log_spawn's first switch)


def _read():
    try:
        d = json.loads(STATE.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(d):
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_name(f"{STATE.name}.{os.getpid()}.{threading.get_ident()}.tmp")   # a shared tmp tore the switch
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    os.replace(tmp, STATE)


def enabled():
    """(on, why). The default is ON; the file or WB_HEADED=0 turns it off."""
    env = os.environ.get("WB_HEADED")
    if env is not None:
        return env.strip().lower() not in ("0", "off", "false", "no", ""), "WB_HEADED=" + env
    st = _read()
    if st.get("enabled") is False:
        return False, "switched off " + str(st.get("off_at") or "")
    return True, "default on"


def set_enabled(on, why=""):
    with _LOCK:
        return _set_enabled(on, why)


def _set_enabled(on, why):
    st = _read()
    now = time.time()
    st["enabled"] = bool(on)
    log = list(st.get("log") or [])[-19:]
    log.append({"t": now, "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
                "enabled": bool(on), "why": why})
    st["log"] = log
    if on:
        st.pop("off_at", None)
        if not st.get("since_ts"):                 # first switch-over; a later off/on keeps the original instant
            st["since_ts"], st["since"] = now, log[-1]["iso"]
    else:
        st["off_at"] = log[-1]["iso"]
    _write(st)
    return st


def pilot(key):
    """Run one pane headed while the switch is off (a single throwaway pane for a live check)."""
    with _LOCK:
        st = _read()
        st["pilot"] = sorted(set(st.get("pilot") or []) | {key})
        _write(st)


def since():
    """The switch-over instant (epoch seconds), or None when no pane has been started headed yet."""
    return _read().get("since_ts")


def _failures(sid):
    return int((_read().get("failed") or {}).get(sid or "", 0))


def note_failure(sid):
    """A headed process for this session ended before it spoke: after FAIL_LIMIT the session stays headless."""
    with _LOCK:
        st = _read()
        f = dict(st.get("failed") or {})
        f[sid] = int(f.get(sid, 0)) + 1
        st["failed"] = dict(list(f.items())[-200:])
        _write(st)


def config_key(cwd):
    """The key the CLI files a folder's settings under in ~/.claude.json: the git toplevel at or above it, a worktree's
    main repo (its `.git` file -> gitdir -> commondir), else the folder itself (claude.exe 2.x getProjectPathForConfig,
    measured 25-10: a projects/my-project pane and a ~/scratch worktree of the repo both read the <workspace> entry)."""
    d = Path(os.path.realpath(cwd))
    for x in (d, *d.parents):
        g = x / ".git"
        if g.is_file():
            try:
                gitdir = Path(g.read_text("utf-8").split("gitdir:", 1)[1].strip())
                gitdir = gitdir if gitdir.is_absolute() else (x / gitdir)
                common = (gitdir / (gitdir / "commondir").read_text("utf-8").strip()).resolve()
                return common.parent if common.name == ".git" else x
            except (OSError, IndexError):
                return x
        if g.exists():
            return x
    return d


def own_repo(top, root=None):
    """The workspace itself, or a repo nested in it whose remotes are all local paths (the /tmp bundles) or the owner's GitHub.
    A clone of a stranger's repo (udba, a vendored project) is not: its CLAUDE.md imports are never pre-approved."""
    root = config_key(root or ROOT)
    if top == root:
        return True
    if not top.is_relative_to(root) or not (top / ".git").is_dir():
        return False
    try:
        cfg = (top / ".git" / "config").read_text("utf-8", "replace")
    except OSError:
        return False
    urls = re.findall(r"^\s*url\s*=\s*(\S+)", cfg, re.M)
    return all(u.startswith("/") or any(o in u for o in OWN_REMOTES) for u in urls)


def preapprove(cwd, path=None, root=None, wait_s=2.0):
    """Set hasClaudeMdExternalIncludesApproved/-WarningShown for the folder a headed pane starts in, so its TUI never shows
    "Allow external CLAUDE.md file imports?". Read-modify-write under the CLI's own lock (proper-lockfile: the directory
    `~/.claude.json.lock`), written to a temp file and renamed over it. Returns what it did: 'set', 'already', 'outside'
    (not in this repo), 'foreign' (a stranger's nested repo), 'busy' (the CLI held the lock past wait_s), 'missing' or
    'error'. Never raises: the shim's dialog answer is the backstop."""
    try:
        root = config_key(root or ROOT)               # a scratch worktree's root is the main repo, as for the CLI
        top = config_key(cwd)
        if not top.is_relative_to(root):
            return "outside"
        if not own_repo(top, root):
            return "foreign"
        path = Path(path or CLAUDE_JSON)
        key = str(top)
        if (str(path), key) in _APPROVED:
            return "already"

        def done(d):
            e = (d.get("projects") or {}).get(key) if isinstance(d, dict) else None
            return isinstance(e, dict) and all(e.get(f) is True for f in EXT_FLAGS)

        def load():
            for _ in range(5):                       # a writer that does not take the lock can leave it half-written
                try:
                    return json.loads(path.read_text("utf-8"))
                except ValueError:
                    time.sleep(0.1)
            raise ValueError("unreadable")

        if not path.exists():
            return "missing"
        if done(load()):
            _APPROVED.add((str(path), key))
            return "already"
        lock = Path(str(path) + ".lock")
        t_end = time.time() + wait_s
        while True:
            try:
                os.mkdir(lock)
                break
            except FileExistsError:
                if time.time() > t_end:
                    return "busy"
                time.sleep(0.05)
        try:
            raw = path.read_text("utf-8")
            d = load()
            if not isinstance(d, dict):
                return "error"
            if done(d):
                _APPROVED.add((str(path), key))
                return "already"
            projects = d.setdefault("projects", {})
            entry = projects.setdefault(key, {})
            if not isinstance(projects, dict) or not isinstance(entry, dict):
                return "error"
            for f in EXT_FLAGS:
                entry[f] = True
            tmp = path.with_name(f".{path.name}.wb-{os.getpid()}.tmp")
            tmp.write_text(json.dumps(d, indent=2, ensure_ascii=False) + ("\n" if raw.endswith("\n") else ""),
                           encoding="utf-8")
            os.chmod(tmp, path.stat().st_mode & 0o777)
            os.replace(tmp, path)
            _APPROVED.add((str(path), key))
            return "set"
        finally:
            try:
                os.rmdir(lock)
            except OSError:
                pass
    except Exception:
        return "error"


def onboarded(path=None):
    """Has `claude` been run and signed in here? A first-run TUI sits on its theme picker and the shim waited 60 s for a
    prompt that never came (audit 17-12 P1-2): no hasCompletedOnboarding, or no credentials (file, env; macOS keeps them in
    the Keychain), and the pane starts headless, whose refusal becomes LOGIN_HINT."""
    try:
        if json.loads(Path(path or CLAUDE_JSON).read_text("utf-8")).get("hasCompletedOnboarding") is not True:
            return False
    except (OSError, ValueError, AttributeError):
        return False
    return (sys.platform == "darwin" or (Path(path or CLAUDE_JSON).parent / ".claude" / ".credentials.json").exists()
            or any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")))


def decide(s):
    """(headed, reason) for a pane about to start a process. `reason` is a KEPT_HEADLESS word, 'switched-off',
    'shim-failed' or 'unsupported' when headless; 'headed' otherwise."""
    from ._agent import localclaude
    if localclaude.is_local(getattr(s, "model", "")):
        return False, "local-model"
    if getattr(s, "ghost", False):
        return False, "ghost"
    if getattr(s, "billing", "sub") == "api":
        return False, "api"
    if os.name == "nt":
        return False, "windows"
    on, _ = enabled()
    if not on and getattr(s, "key", None) not in (_read().get("pilot") or []):
        return False, "switched-off"
    if not SHIM.exists():
        return False, "unsupported"
    if _failures(getattr(s, "sid", None)) >= FAIL_LIMIT:
        return False, "shim-failed"
    if not onboarded():
        return False, "not-onboarded"
    return True, "headed"


def wrap(argv, cli, state_dir):
    """The headed command line for a headless `argv` ([cli, '-p', ...])."""
    return [sys.executable, str(SHIM), "--claude", cli, "--state", str(state_dir), "--", *argv[1:]]


def log_spawn(s, mode, reason, resumed, **extra):
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        if mode == "headed" and enabled()[0] and not since():      # a pilot pane is not the switch-over
            set_enabled(True, "first headed pane start")
        row = {"t": time.time(), "sid": getattr(s, "sid", None), "key": getattr(s, "key", None),
               "mode": mode, "reason": reason, "resumed": bool(resumed), "model": getattr(s, "model", None),
               "role": getattr(s, "role", None), **extra}
        with open(SPAWNS, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def spawns(since_ts=0.0):
    out = []
    try:
        for ln in SPAWNS.read_text("utf-8").splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("t", 0) >= since_ts:
                out.append(r)
    except OSError:
        pass
    return out


def main(argv):
    cmd = argv[0] if argv else "status"
    if cmd == "pilot" and len(argv) > 1:
        pilot(argv[1])
    if cmd in ("on", "off"):
        st = set_enabled(cmd == "on", " ".join(argv[1:]) or "by hand")
        print(f"headed panes {cmd}; since={st.get('since')}")
    on, why = enabled()
    st = _read()
    sp = spawns(st.get("since_ts") or 0.0)
    modes = {}
    for r in sp:
        k = r["mode"] + (":" + r["reason"] if r["mode"] != "headed" else "")
        modes[k] = modes.get(k, 0) + 1
    print(json.dumps({"enabled": on, "why": why, "since": st.get("since"), "spawns_since": modes}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
