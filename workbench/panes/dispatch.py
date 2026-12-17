"""Dispatch: one attended worker from the discussion table (2026-09-09).

The human at the table types

    dispatch: <what to do> accept="<done when ...>" [todo=<id>]
              [model=opus|fable|haiku|<id>] [effort=low|medium|high]
              [turns=40] [minutes=30] [tree=worktree]

Acceptance criteria are a required, separate field (Astra review 2026-09-09):
`accept="..."` (quote it), or a linked todo whose body carries a line that
starts with "accept", "acceptance", "done when" or "acceptance criteria".
The parser refuses a dispatch without them; the criteria go to the worker as a
"Done when" section and stay in the run record and the posted report.

and exactly one top-level `claude -p` worker starts. Only the human's message
can do this: `discuss._say` is the sole caller of `launch`, and a seat quoting
a dispatch line in its own reply is just text.

Why a separate python runner process, not a thread in the server: the runs
pane stops a run by the pid in its status file with `taskkill /T`, and refuses
any pid that is not a python process inside this workspace. The runner is that
python process; the claude worker is its child and dies with it. The server
only watches the runner and posts its result back to the table.

Why a top-level `claude -p` and not the Agent tool: measured 2026-09-03,
Agent-tool subagents get a 5-minute prompt cache, top-level sessions an hour.

Isolation: `tree=worktree` (default) checks out HEAD into
`<WS>/../fun-dispatch/<run>`; the worker never touches the live tree and its
diff is left there for a seat to inspect. `tree=live` exists in the code but is
refused by the parser until real confinement exists (a live worker can only be
reported on, not confined). A worktree is the committed HEAD, not the live
tree's uncommitted edits.

Evidence: `registry/dispatch/<run>.json` (spec, meter, exit, paths) and
`registry/dispatch/<run>.md` (the worker's final message). Progress goes to
the dashboard under the run id, so Runs shows and can stop it.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import threading
import time
import uuid
import psutil

if str(Path(__file__).resolve().parent.parent) not in sys.path:     # a reload runs this again
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import atomic  # noqa: E402
import core  # noqa: E402
from panes._live import keep  # noqa: E402
from panes._procs import owned_descendants  # noqa: E402

DISPATCH_DIR = core.WS / "registry" / "dispatch"
WT_ROOT = core.WS.parent / "fun-dispatch"
DEFAULTS = {"model": "opus", "effort": "medium", "turns": 40, "minutes": 30, "tree": "worktree"}
LIMITS = {"turns": (1, 200), "minutes": (1, 240)}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
_KEY_RE = re.compile(r"^(todo|model|effort|turns|minutes|tree|accept)=(.+)$", re.I | re.S)
_ACCEPT_RE = re.compile(r"^\s*(?:acceptance(?:\s+criteria)?|accept|done\s+when)\s*[:\-]\s*(.+)$", re.I)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ── parsing ───────────────────────────────────────────────────────────
def parse(text):
    """`dispatch: ...` -> spec dict, or None when the text is not a dispatch.
    Raises ValueError for a malformed one so the table sees why."""
    m = re.match(r"^\s*dispatch\s*:\s*(.*)$", text or "", re.S | re.I)
    if not m:
        return None
    body = m.group(1).strip()
    spec = dict(DEFAULTS)
    task = []
    try:
        tokens = shlex.split(body)
    except ValueError:
        tokens = body.split()
    for tok in tokens:
        k = _KEY_RE.match(tok)
        if k:
            key, val = k.group(1).lower(), k.group(2)
            if key in ("turns", "minutes"):
                try:
                    val = int(val)
                except ValueError:
                    raise ValueError(f"{key} must be a number")
                lo, hi = LIMITS[key]
                if not lo <= val <= hi:
                    raise ValueError(f"{key} must be between {lo} and {hi}")
            elif key == "model" and not _known_model(val):
                raise ValueError("model must be one of " + ", ".join(_model_names()) + ", or a claude-* id")
            elif key == "effort" and val.lower() not in EFFORTS:
                raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
            elif key == "tree" and val.lower() != "worktree":
                # tree=live is disabled (Astra review, 2026-09-09): the runner
                # can only report what a live worker dirtied, not confine it,
                # and it misses edits to files that were already dirty. The
                # code path stays for when real confinement exists.
                raise ValueError("tree=live is disabled until artifact confinement exists; every dispatch runs in its own worktree")
            spec[key] = val.lower() if key in ("effort", "tree") else val
        else:
            task.append(tok)
    spec["task"] = " ".join(task).strip()
    if spec.get("todo"):
        item = _todo_item(spec["todo"])
        if item is None:
            raise ValueError(f"no such todo: {spec['todo']}")
        spec["todo_title"] = item.get("title", "")
        if not spec["task"]:
            spec["task"] = (item.get("title", "") + "\n\n" + (item.get("body") or "")).strip()
        if not spec.get("accept"):
            spec["accept"] = _todo_accept(item)
    if not spec["task"]:
        raise ValueError("dispatch needs a task: `dispatch: <what to do>` or `dispatch: todo=<id>`")
    spec["accept"] = (spec.get("accept") or "").strip()
    if not spec["accept"]:
        raise ValueError('dispatch needs acceptance criteria: accept="<done when ...>", '
                         'or a todo whose body has a line starting "done when:" or "acceptance:"')
    return spec


def _todo_accept(item):
    """Criteria stated in the todo body, or '' when the body does not state any.
    A body that merely describes the wish is not a criterion; the parser then
    asks for an explicit accept=."""
    found = []
    for line in (item.get("body") or "").splitlines():
        m = _ACCEPT_RE.match(line)
        if m:
            found.append(m.group(1).strip())
    return "; ".join(found)


def _model_names():
    try:
        from panes.agent import MODELS
        return [m for m in MODELS if m != "default"]
    except Exception:
        return ["opus", "fable", "haiku"]


def _known_model(name):
    return name in _model_names() or name.startswith("claude-")


def _todo_item(id_):
    from jsonledger import read_all
    for it in read_all(core.WS / "registry" / "todo.jsonl"):
        if it.get("id") == id_:
            return it
    return None


# ── the prompt the worker gets ────────────────────────────────────────
def _prompt(spec, run_id, cwd):
    tree = ("You are working in an isolated git worktree checked out from HEAD at\n"
            f"{cwd}\non the branch dispatch/{run_id}. Nothing you change reaches the live\n"
            "tree. When you are done, COMMIT your work on that branch (git add the files\n"
            "you changed, git commit with a descriptive message); the reviewer merges the\n"
            "branch, not a loose diff. Say in your final message which files changed and\n"
            "the commit hash.")
    return (f"# Dispatched task {run_id}\n\n"
            "You are a single top-level worker started from the company's discussion table.\n"
            "Read CLAUDE.md and workbench/REVIEW.md before changing anything. Do the task\n"
            "below and nothing beyond it. Verify what you did (run the relevant probe or a\n"
            "focused test) and report evidence, not claims.\n\n"
            f"{tree}\n\n"
            f"Limits: at most {spec['turns']} tool turns and {spec['minutes']} minutes; the run\n"
            "is killed past either, so checkpoint work in files as you go.\n\n"
            "Your FINAL message is posted verbatim to the table. Keep it under 250 words:\n"
            "what you did, what you verified (command and result), what is left, files changed.\n\n"
            f"## Task\n\n{spec['task']}\n\n"
            f"## Done when\n\n{spec.get('accept') or '(none stated; report what you verified)'}\n\n"
            "Your final message must say, per criterion, whether it is met and what shows it.\n")


# ── launch (server side) ──────────────────────────────────────────────
_ACTIVE = keep(globals(), "_ACTIVE", dict)   # survives a reload; run_id -> {"proc": Popen, "spec": ..., "did": ...}


def launch(spec, did, on_done):
    """Start the runner process for `spec`. Returns (run_id, path) and calls
    `on_done(run_id, text)` from a watcher thread when the runner exits."""
    DISPATCH_DIR.mkdir(parents=True, exist_ok=True)
    run_id = "dispatch-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    spec = dict(spec, run=run_id, did=did, started=time.time())
    spec_path = DISPATCH_DIR / f"{run_id}.json"
    atomic.write_text(spec_path, json.dumps(spec, indent=1))
    from panes import agentbox
    proc = agentbox.popen([sys.executable, str(Path(__file__).resolve()), "run", str(spec_path)], run_id,
                          cwd=str(core.WS), stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _ACTIVE[run_id] = {"proc": proc, "spec": spec, "did": did}

    def _watch():
        proc.wait()
        _ACTIVE.pop(run_id, None)
        try:
            rec = json.loads(spec_path.read_text(encoding="utf-8"))
            if not isinstance(rec, dict):
                rec = spec
        except (OSError, ValueError):
            rec = spec
        if not rec.get("outcome"):
            # The runner died before writing its outcome: a stop from the runs
            # pane kills the runner first, so its status file carries the why.
            try:
                st = json.loads((core.WS / "dashboard" / "status" / f"{run_id}.json").read_text(encoding="utf-8"))
                if isinstance(st, dict) and st.get("stopped"):
                    rec["outcome"] = "stopped from the runs pane"
            except (OSError, ValueError):
                pass
        md = DISPATCH_DIR / f"{run_id}.md"
        try: text = md.read_text(encoding="utf-8")
        except OSError: text = ""
        on_done(run_id, _report(rec, text, proc.returncode))
        mark_posted(run_id)
    threading.Thread(target=_watch, daemon=True, name=f"dispatch-watch-{run_id}").start()
    return run_id, spec_path


def _report(rec, text, code):
    meter = rec.get("meter") or {}
    head = [f"**{rec['run']}** finished: {rec.get('outcome') or ('exit ' + str(code))}"]
    if meter:
        head.append(f"{meter.get('model')} / {meter.get('effort')}, {meter.get('turns')} turns, "
                    f"{meter.get('seconds')}s, fresh in {meter.get('fresh_in')}, out {meter.get('out')}")
    if rec.get("worktree"):
        head.append(f"worktree: `{rec['worktree']}`, branch `dispatch/{rec['run']}`"
                    + (f", {rec['commits']} commit(s) ahead of {rec.get('base', 'HEAD')[:8]}"
                       if rec.get("commits") is not None else "")
                    + (" -- UNCOMMITTED changes left in the worktree" if rec.get("changed") else ""))
    if rec.get("accept"):
        head.append(f"done when: {rec['accept']}")
    head.append(f"evidence: `registry/dispatch/{rec['run']}.json`")
    return "\n".join(head) + "\n\n" + (text.strip() or "_(the worker left no final message)_")


def mark_posted(run_id):
    """The table has seen this run's report. Written into the record so a
    server restart between the runner ending and the post cannot lose it."""
    path = DISPATCH_DIR / f"{run_id}.json"
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(rec, dict):
            return
        rec["posted"] = time.time()
        atomic.write_text(path, json.dumps(rec, indent=1))   # a temp per pid and thread: a fixed .posted.tmp was shared by two markers
    except (OSError, ValueError):
        pass


def unposted(did):
    """Finished runs for this discussion whose report never reached the table
    (the server restarted while the runner was out, so the watcher thread
    died). Returns [(run_id, report)], oldest first; the caller posts and
    marks each."""
    out = []
    for path in sorted(DISPATCH_DIR.glob("dispatch-*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or not rec.get("run"):  # a sidecar (dispatch-x.answers.json is a list), not a run
            continue
        if rec.get("did") != did or rec.get("posted") or rec["run"] in _ACTIVE:
            continue
        if not rec.get("ended"):
            continue
        try: text = path.with_suffix(".md").read_text(encoding="utf-8")
        except OSError: text = ""
        out.append((rec["run"], _report(rec, text, rec.get("exit"))))
    return out


def active():
    return {k: {"spec": v["spec"], "pid": v["proc"].pid} for k, v in list(_ACTIVE.items())}


# ── kill and meter (shared with tools/dispatch_run.py) ────────────────
KILL_CONFIRM_S = 5      # how long a killed tree gets to actually be gone
KILL_FAILED_EXIT = 3    # distinct exit code: the worker tree refused to die
QUOTA_REFUSED_EXIT = 4  # distinct exit code: the meter refused the launch


def kill_tree(proc, timeout=None):
    """Kill `proc` and every descendant, wait for confirmed exit, and return
    the pids that are STILL ALIVE afterwards -- [] when the tree is gone.

    Never raises, never swallows. A refused kill comes back as a list of pids
    the caller is obliged to record, not as an exception somebody wraps in
    `except Exception: pass`; that suppression is what this repair is for.

    Descendants are collected BEFORE the parent is killed -- afterwards they
    are reparented and unfindable -- and children are killed before the parent
    so the parent cannot spawn more while it dies. psutil only: no taskkill,
    no WMI, no shell out to the OS at all (REVIEW.md rule 1).

    Liveness is decided by psutil.wait_procs, not by Popen.poll(): a killed
    child that no thread has reaped yet still polls None, and treating that as
    a survivor would invent failures.
    """
    if timeout is None:
        timeout = KILL_CONFIRM_S
    try:
        parent = psutil.Process(proc.pid)
    except psutil.Error:
        return []                       # already gone, nothing was spawned
    try:
        targets = owned_descendants(parent)
    except psutil.Error:
        targets = []
    targets.append(parent)
    for target in reversed(targets):
        try:
            target.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error:
            pass                        # AccessDenied is not a reason to stop
    _, alive = psutil.wait_procs(targets, timeout=timeout)
    return [p.pid for p in alive]


BORROW_URL = "http://127.0.0.1:8380/api/quota/bars"
BORROW_MAX_AGE_S = 300


def _borrow_meter():
    """The live workbench's own cached reading, or None. Localhost only, short
    timeout, never raises: this is a fallback for a rate-limited direct read."""
    import urllib.request
    if os.environ.get("WB_DISPATCH_NO_BORROW"):   # offline tests
        return None
    try:
        with urllib.request.urlopen(BORROW_URL, timeout=3) as r:
            lim = (json.loads(r.read().decode("utf-8")) or {}).get("limits") or {}
    except Exception:                              # noqa: BLE001 - fallback only
        return None
    fetched = lim.get("fetched")
    if not isinstance(fetched, (int, float)) or time.time() - fetched > BORROW_MAX_AGE_S:
        return None
    return lim if (lim.get("session") or lim.get("week")) else None


def read_meter(when):
    """One durable reading of the plan meters, for the run record.

    Always a dict, never an exception and never a guess: a meter that cannot
    be read is `session_pct`/`week_pct` None with a non-empty `error`, so the
    record can never be mistaken for a healthy reading or quietly omit one.
    """
    rec = {"when": when, "at": time.time(), "session_pct": None, "week_pct": None,
           "session_resets_at": None, "week_resets_at": None, "plan": None,
           "fetched": None, "error": None}
    try:
        from panes import quota                    # imported late: it is heavy
        data = quota._fetch_limits()
    except Exception as exc:                       # noqa: BLE001 - never kill a run
        rec["error"] = f"meter unreadable: {exc.__class__.__name__}: {exc}"
        return rec
    if not isinstance(data, dict) or data.get("error"):
        # The endpoint is uncached here and rate-limits (HTTP 429) a caller that
        # asks too often -- two runners reading either side of every worker do.
        # The live workbench polls the same endpoint on a 60s TTL, so borrow its
        # reading rather than add load. Recorded with its own source and age;
        # a borrowed reading older than BORROW_MAX_AGE_S is not used.
        rec["error"] = (data or {}).get("error") if isinstance(data, dict) else "meter returned no data"
        rec["error"] = rec["error"] or "meter returned no data"
        borrowed = _borrow_meter()
        if borrowed:
            data, rec["source"], rec["direct_error"] = borrowed, "workbench cache", rec["error"]
            rec["error"] = None
        else:
            return rec
    session, week = data.get("session") or {}, data.get("week") or {}
    rec.update(session_pct=session.get("pct"), week_pct=week.get("pct"),
               session_resets_at=session.get("resets_at"), week_resets_at=week.get("resets_at"),
               plan=data.get("plan"), fetched=data.get("fetched"))
    if rec["session_pct"] is None and rec["week_pct"] is None:
        rec["error"] = "meter answered without any utilization figure"
    return rec


# ── the runner (its own process) ──────────────────────────────────────


def _run(spec_path):
    import noconsole
    noconsole.install()
    sys.path.insert(0, str(core.WS))
    from dashboard import progress
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    run_id = spec["run"]
    title = "dispatch: " + (spec.get("todo_title") or spec["task"].splitlines()[0])[:80]
    total = spec["minutes"] * 60
    purpose = spec["task"].splitlines()[0][:200]

    def save(**kw):
        spec.update(kw)
        atomic.write_text(spec_path, json.dumps(spec, indent=1))

    progress.report(run_id, title, 0, total, "starting", purpose=purpose)
    cwd = core.WS
    if spec["tree"] == "worktree":
        WT_ROOT.mkdir(parents=True, exist_ok=True)
        cwd = WT_ROOT / run_id
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(core.WS), capture_output=True,
                              text=True, creationflags=_NO_WINDOW).stdout.strip()
        r = subprocess.run(["git", "worktree", "add", "-b", f"dispatch/{run_id}", str(cwd), "HEAD"],
                           cwd=str(core.WS), capture_output=True, text=True, creationflags=_NO_WINDOW)
        if r.returncode != 0:
            save(outcome="failed: could not create worktree", status="failed", stderr=r.stderr[-1000:])
            progress.report(run_id, title, total, total, "worktree failed", finished=True, outcome="failure")
            return 2
        save(worktree=str(cwd), branch=f"dispatch/{run_id}", base=base)
    if spec.get("todo"):
        _todo(["start", spec["todo"], "--agent", run_id, "--model", spec["model"]])

    prompt = _prompt(spec, run_id, cwd)
    (DISPATCH_DIR / f"{run_id}.prompt.md").write_text(prompt, encoding="utf-8")
    try:
        from panes.agent import find_cli
        claude_bin = find_cli() or "claude"
    except Exception:
        claude_bin = "claude"
    is_shim = claude_bin.lower().endswith((".cmd", ".bat", ".ps1"))
    fake = os.environ.get("WB_DISPATCH_FAKE_CLI")   # tests: a stand-in for claude
    cmd = ([sys.executable, fake] if fake else [claude_bin]) + ["-p", "--model", spec["model"], "--effort", spec["effort"],
           "--output-format", "json", "--max-turns", str(spec["turns"]),
           "--permission-mode", "bypassPermissions", "--no-session-persistence"]
    from panes import roles
    cmd += roles.cli_args("worker")      # a builder: agents/roles/worker.md, no front rules or memory
    # Both meter readings are persisted, so what this worker cost the plan
    # survives the runner process (durable quota before AND after).
    save(quota_before=read_meter("before"))
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(cwd), shell=(os.name == "nt" and is_shim), creationflags=_NO_WINDOW)
    save(worker_pid=proc.pid, runner_pid=os.getpid())
    out, err, outcome = b"", b"", "done"
    survivors = []
    reader = {}

    def _drain():
        try:
            # communicate owns stdin: closing it before this call makes its
            # initial flush raise ValueError and can leave the worker running.
            reader["out"], reader["err"] = proc.communicate(input=prompt.encode("utf-8"))
        except Exception as exc:
            reader["error"] = str(exc)
    th = threading.Thread(target=_drain, daemon=True)
    th.start()
    deadline = time.monotonic() + total
    while th.is_alive() or proc.poll() is None:
        remaining = deadline - time.monotonic()
        th.join(max(0, min(1, remaining)))
        elapsed = int(time.time() - t0)
        progress.report(run_id, title, min(elapsed, total - 1), total, f"working, {elapsed // 60} min")
        if reader.get("error") or time.monotonic() >= deadline:
            outcome = f"killed: past {spec['minutes']} minutes"
            if reader.get("error"):
                outcome = "error: worker transport: " + reader["error"]
            survivors = kill_tree(proc)
            save(kill_exit=1 if survivors else 0, surviving_pids=survivors)
            if survivors:
                # A refused kill is a failure, loudly: this run is NOT ok and
                # the pids still holding the machine are named in the record.
                outcome = ("error: worker termination failed; surviving pids "
                           + ", ".join(str(pid) for pid in survivors))
            th.join(2 if survivors else 10)
            break
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe:
            try: pipe.close()
            except OSError: pass
    out, err = reader.get("out", b""), reader.get("err", b"")
    text, meter = "", {}
    try:
        d = json.loads(out.decode("utf-8", "replace"))
        if not isinstance(d, dict): raise ValueError("non-dict JSON")
        u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        meter = {"model": spec["model"], "effort": spec["effort"], "turns": d.get("num_turns"),
                 "fresh_in": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0),
                 "cache_read": u.get("cache_read_input_tokens", 0), "out": u.get("output_tokens", 0),
                 "list_usd": round(d.get("total_cost_usd") or 0, 3), "seconds": int(time.time() - t0)}
        text = d.get("result") or ""
        if outcome == "done" and (d.get("is_error") or d.get("subtype") not in (None, "success")
                                   or proc.returncode != 0):
            outcome = f"error: {d.get('subtype')}"
    except ValueError:
        if outcome == "done":
            outcome = f"error: claude returned no JSON (exit {proc.returncode})"
        text = out.decode("utf-8", "replace")[-3000:] + "\n" + err.decode("utf-8", "replace")[-1500:]
    (DISPATCH_DIR / f"{run_id}.md").write_text(text, encoding="utf-8")
    after = _status_lines(cwd)
    if spec.get("branch"):
        n = subprocess.run(["git", "rev-list", "--count", f"{spec['base']}..HEAD"], cwd=str(cwd),
                           capture_output=True, text=True, creationflags=_NO_WINDOW).stdout.strip()
        save(commits=int(n) if n.isdigit() else None)
    changed = "\n".join(after)
    status = "ok" if outcome == "done" else ("kill-failed" if survivors else "failed")
    save(outcome=outcome, status=status, meter=meter, exit=proc.returncode, changed=changed,
         quota_after=read_meter("after"), ended=time.time())
    if spec.get("todo"):
        _todo(["note", spec["todo"], "--note",
               f"{run_id}: {outcome}; evidence registry/dispatch/{run_id}.json"])
    progress.report(run_id, title, total, total, outcome, finished=True,
                    outcome="success" if outcome == "done" else "failure")
    if survivors:
        return KILL_FAILED_EXIT
    return 0 if outcome == "done" else 1


def _status_lines(cwd):
    try:
        r = subprocess.run(["git", "status", "--short"], cwd=str(cwd), capture_output=True, text=True,
                           creationflags=_NO_WINDOW, timeout=60)
        return [l for l in r.stdout.splitlines() if l.strip()]
    except Exception:
        return []


def _todo(args):
    try:
        subprocess.run([sys.executable, str(core.WS / "workbench" / "panes" / "todo.py")] + args,
                       cwd=str(core.WS), capture_output=True, timeout=30, creationflags=_NO_WINDOW)
    except Exception:
        pass


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "run":
        raise SystemExit(_run(sys.argv[2]))
    if len(sys.argv) >= 3 and sys.argv[1] == "parse":
        print(json.dumps(parse("dispatch: " + " ".join(sys.argv[2:])), indent=1))
    else:
        print(__doc__)
