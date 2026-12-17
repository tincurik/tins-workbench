"""Task state machine & risk-based blind-review triggers for delegated work (panes/task.py).

    queued -> running -> reported -> verified -> landed  (any -> failed)

  bucket(d)         brief's `Bucket: taste | money | external | asked-for` (or legacy Taste/Ledger)
  review_reason(d, diff)  auto blind-review trigger: explicit `--care careful` / `Work: careful|taste|ml|security`,
                    or risky diff (core/security, deleted/renamed code, >=3 code files, >=250L code, >=100L UI,
                    >=40L ML/quant, or >=20L unchecked code). `--care standard` opts out.
  check_of(brief)   brief's `Check:` command re-run mechanically by `verify()`.
  spawn_refusal     1-hop delegation gate: workers cannot delegate.
"""
import os
import re
import shlex
import subprocess
import time

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

STATES = ("queued", "running", "reported", "verified", "landed", "failed")
NEXT = {"queued": {"running", "failed"}, "running": {"reported", "failed"}, "reported": {"verified", "running", "failed"},
        "verified": {"landed", "running", "failed"}, "landed": {"running"}, "failed": {"running"}}
BUCKETS = ("taste", "money", "external", "asked-for")
REVIEW_WORK = frozenset({"careful", "taste", "ml", "security"})
WAKE_KINDS = frozenset({"reported", "failed"})
STALL_NUDGES = 3                       # sends that try to move a stalled worker before its parent hears it failed
AT_WORK = ("running", "starting", "queued")
CHECK_TIMEOUT = 1800                   # s: a check that runs longer is no check, it is a job (and the brief should say so)

_BUCKET = re.compile(r"^\W*Bucket\s*:\s*([a-z][a-z-]*)", re.I | re.M)
_CHECK = re.compile(r"^\W*Check\s*:\s*`?([^`\n]+?)`?\s*$", re.I | re.M)
_WORK = re.compile(r"^\W*Work\s*:\s*([a-z][a-z-]*)\b", re.I | re.M)
_TASTE = re.compile(r"^\W*Taste\s*:\s*yes\b", re.I | re.M)
_LEDGER = re.compile(r"^\W*Ledger\s*:\s*yes\b", re.I | re.M)
_TICK = re.compile(r"^\s*(?:[-*+]\s*)?\**\[(done|open|why-not)\]\**\s*(.+?)\s*$", re.I | re.M)      # `- [done] x`, `- **[done]** x`


def _brief(d):
    return str((d or {}).get("brief") or "")


def bucket(d):
    if (d or {}).get("bucket_said") in BUCKETS: return d["bucket_said"]
    brief = _brief(d)
    got = _BUCKET.search(brief)
    if got:
        word = got.group(1).lower()
        return word if word in BUCKETS else None
    if (d or {}).get("taste_said") == "yes" or _TASTE.search(brief): return "taste"
    if (d or {}).get("ledger_said") == "yes" or _LEDGER.search(brief): return "asked-for"
    return None

GATES = frozenset({"money", "external"})
def tray(d): return "gate" if bucket(d) in GATES else "look"
def bucket_problem(brief):
    got = _BUCKET.search(str(brief or ""))
    return f"`Bucket: {got.group(1)}` is none of {', '.join(BUCKETS)} (or none)" if got and got.group(1).lower() not in BUCKETS + ("none",) else ""
def work(d): return str((d or {}).get("work_said") or (_WORK.search(_brief(d)) or [None, None])[1] or "").lower()

CODE_EXTS = (".py", ".js", ".ts", ".jsx", ".tsx", ".css", ".html", ".sh", ".sql", ".c", ".cpp", ".h", ".rs", ".go")
UI_EXTS = (".js", ".ts", ".jsx", ".tsx", ".css", ".html")
_HIGH_RISK = re.compile(
    r"(^|/)(?:server|core|delegate|agent|agentbox|human|grant|mate|task|memqueue|providers|model_routing|swarm|guest\w*|safe_merge)\.py$"
    r"|^workbench/panes/_agent/|^tools/(?:githooks|watcher|collab)/"
    r"|(?:^|[/_-])(?:auth|security|sandbox|grant|guest|vault|trading|exec|order|wallet|billing|payment)(?:[/_.-]|$)", re.I)
_ML_PROJ = re.compile(r"^projects/(?:my-project|my-project|my-project|my-project|my-project|forecaster)/", re.I)

def _is_test_path(p):
    s = str(p or "").lower()
    return "/test/" in s or "/tests/" in s or s.startswith("test_") or "/test_" in s or s.endswith("_test.py")

def review_reason(d, diff=None):
    """Trigger reason for blind review, or '' to skip (`--care auto` default, `careful` always, `standard` skip)."""
    care = str((d or {}).get("care") or "").lower()
    if care == "standard": return ""
    if care == "careful": return "care=careful"
    if work(d) in REVIEW_WORK: return f"Work:{work(d)}"
    if not diff: return ""
    files = diff.get("files") or {}
    deleted = [f for f in (diff.get("deleted") or ()) if f.endswith(CODE_EXTS) and not _is_test_path(f)]
    prod = {f: int(n) for f, n in files.items() if f.endswith(CODE_EXTS) and not _is_test_path(f)}
    if not prod and not deleted: return ""
    reasons = []
    risky = [f for f in prod if _HIGH_RISK.search(f)]
    if risky: reasons.append(f"core/security ({risky[0]})")
    if deleted: reasons.append(f"deleted/renamed ({deleted[0]})")
    lines = sum(prod.values())
    if len(prod) >= 3: reasons.append(f"{len(prod)} code files")
    if lines >= 250: reasons.append(f"{lines}L code")
    ui = sum(n for f, n in prod.items() if f.endswith(UI_EXTS) or f.startswith("workbench/static/"))
    if ui >= 100: reasons.append(f"UI ({ui}L)")
    ml = sum(n for f, n in prod.items() if _ML_PROJ.search(f))
    if ml >= 40: reasons.append(f"ML/quant ({ml}L)")
    if not check_of(d) and lines >= 20: reasons.append(f"unchecked code ({lines}L)")
    return "; ".join(reasons)

def needs_review(d, diff=None): return bool(review_reason(d, diff))

def check_of(d_or_brief):
    if isinstance(d_or_brief, dict) and d_or_brief.get("check_said"): return str(d_or_brief["check_said"]).strip()
    got = _CHECK.search(d_or_brief if isinstance(d_or_brief, str) else _brief(d_or_brief))
    return got.group(1).strip() if got else ""

def state(r):
    d = (r or {}).get("delegate") or {}
    if d.get("dropped"): return "failed"
    if d.get("signoff") or d.get("auto_reviewed"): return "landed"
    if (r or {}).get("status") in AT_WORK and not (r or {}).get("cancelled"): return "running"
    if d.get("ready_at"):
        v = d.get("verified") or {}
        if v.get("ok") and float(v.get("at") or 0) >= float(d.get("ready_at") or 0): return "verified"
        if (d.get("mate") or {}).get("state") in ("landing", "landed", "cleared"): return "verified"
        return "reported"
    if (r or {}).get("cancelled") or (r or {}).get("status") in ("dead", "cancelled"): return "failed"
    if (r or {}).get("status") in ("idle", "limited", "stalled", "dead"): return "running"
    return "queued"

def may(src, dst): return dst in NEXT.get(src, ())
def ledger_ok(r): return state(r) in ("reported", "verified") and bucket((r or {}).get("delegate")) is not None
def kind_of(status, report="", nudges=0, has_ticks=None):
    return "reported" if status == "idle" else ("failed" if status == "dead" or (status == "stalled" and nudges >= STALL_NUDGES) else None)
def wakes(kind): return kind in WAKE_KINDS


def ticks(report):
    """[(status, item, note)] for each `[done|open|why-not] <item>: <note>` line of a report; item and note split at the first
    ': ' (no colon: the whole line is the item)."""
    out = []
    for status, rest in _TICK.findall(str(report or "")):
        item, _, note = rest.partition(": ")
        out.append((status.lower(), item.strip().strip("`*"), note.strip()))
    return out


_REL_VENV = re.compile(r"(^|[\s;&|=(`'\"])(?:\./)?\.venv/bin/")


def _git_roots(cwd):
    """(worktree_root, main_root) for `cwd`, or (None, None) outside a git repo."""
    try:
        p = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel", "--git-common-dir"],
                           capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW)
    except Exception:                               # noqa: BLE001 - no answer is no second place to try
        return None, None
    lines = [ln.strip() for ln in (p.stdout or "").splitlines() if ln.strip()]
    if p.returncode != 0 or len(lines) < 2:
        return None, None
    top = lines[0]
    common = os.path.realpath(os.path.join(str(cwd), lines[1]))
    main_root = os.path.dirname(common) if os.path.basename(common) == ".git" else None
    return top, main_root


def _toplevel(cwd):
    """The git checkout that holds `cwd`, None outside one or when git cannot say."""
    return _git_roots(cwd)[0]


def _venv_bin(where, top=None, main_root=None):
    """First existing `.venv/bin` directory among `where`, the worktree root `top`, and the main checkout `main_root`."""
    for base in dict.fromkeys(p for p in (where, top, main_root) if p):
        candidate = os.path.join(str(base), ".venv", "bin")
        if os.path.isdir(candidate):
            return os.path.realpath(candidate)
    return None


def _prepend_env(existing, entries):
    parts = []
    for item in entries:
        if item and item not in parts:
            parts.append(item)
    for item in (existing or "").split(os.pathsep):
        if item and item not in parts:
            parts.append(item)
    return os.pathsep.join(parts)


def _rewrite_venv(cmd, where, venv_bin):
    """Resolve relative `.venv/bin/` calls to `venv_bin` when `where` has no `.venv/bin` (e.g. older worktrees)."""
    if not venv_bin or os.path.isdir(os.path.join(str(where), ".venv", "bin")):
        return cmd
    def repl(m):
        lead = m.group(1)
        prefix = venv_bin if lead in ('"', "'") else shlex.quote(venv_bin)
        return f"{lead}{prefix}/"
    return _REL_VENV.sub(repl, cmd)


def _run_group(argv, timeout=None, **kw):
    """subprocess.run, but on POSIX the command is its own session and a timeout kills the whole group: `sleep 30 & wait` in a `Check:` left its child running.
    The TimeoutExpired carries what it had printed (bytes), as subprocess.run's does; the pipes are closed, not read to their end: a child that left the group may hold them."""
    kw.pop("capture_output", None)
    kw.pop("creationflags", None)
    if os.name == "posix":
        kw["start_new_session"] = True
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=NO_WINDOW, **kw)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(p.pid, 9)
            else:
                p.kill()
        except OSError:
            pass
        p.wait()
        p.stdout.close()
        p.stderr.close()
        raise
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def verify(d, cwd, run=None, timeout=CHECK_TIMEOUT, now=None):
    """Run the brief's `Check:` again in `cwd` (the worker's checkout): {ok, cmd, rc, out, at, secs}; None when the brief
    names no check. The output's tail is kept so whoever reads the row sees why.
    A check that fails in a pane started inside a subfolder runs once more at its checkout's root, where briefs write their
    paths (01-12: a my-project worker's pane sat in projects/my-project, and `pytest projects/my-project/tests/...` from the
    brief came back "file or directory not found" though it passed 8/8 from the root). `cwd` notes where a pass came from."""
    cmd = check_of(d)
    if not cmd:
        return None
    t0 = time.monotonic()
    run = run or _run_group
    top, main_root = _git_roots(cwd)
    def once(where):
        venv_bin = _venv_bin(where, top, main_root)
        real_where = os.path.realpath(str(where))
        py_entries = [real_where]
        if top:
            real_top = os.path.realpath(top)
            if real_top != real_where:
                py_entries.append(real_top)
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPATH": _prepend_env(os.environ.get("PYTHONPATH"), py_entries)}
        if venv_bin:
            env["PATH"] = _prepend_env(os.environ.get("PATH"), [venv_bin])
        actual_cmd = _rewrite_venv(cmd, where, venv_bin)
        try:
            p = run(["bash", "-lc", actual_cmd], cwd=str(where), capture_output=True, text=True, errors="replace", timeout=timeout, env=env,
                    creationflags=NO_WINDOW)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired as e:
            said = "".join(s.decode("utf-8", "replace") if isinstance(s, bytes) else s or "" for s in (e.stdout, e.stderr))
            return 124, (said.rstrip("\n") + "\n" if said else "") + f"timed out after {timeout} s"
        except Exception as e:                      # noqa: BLE001 - any spawn failure is a failed check with its reason, never a dead thread (24-11: the sweep restarted one every 5 s)
            return 127, f"could not run it: {type(e).__name__}: {e}"

    where = cwd
    rc, out = once(cwd)
    if rc not in (0, 124):                          # a timeout is no wrong folder: never pay it twice
        if top and os.path.realpath(top) != os.path.realpath(str(cwd)):
            rc2, out2 = once(top)
            if rc2 == 0:
                where, rc, out = top, rc2, out2
    return {"ok": rc == 0, "cmd": cmd[:300], "rc": rc, "out": out[-1500:], "at": time.time() if now is None else now,
            "secs": round(time.monotonic() - t0, 1), "cwd": str(where)}


def spawn_refusal(parent_state, parent_is_worker=False, serves=False):
    """1-hop delegation gate for `delegate.py start` and `/api/agent/children/register` (v3 Wave 1, 08-12).
    - Spawned workers are strictly 1-hop non-delegating (always refused).
    - Any front-facing pane may spawn workers cleanly whether its Delegation switch is on or off."""
    if parent_is_worker:
        return "a worker cannot delegate: 1-hop delegation only (spawned workers cannot start child workers)."
    return ""
