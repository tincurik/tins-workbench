# -*- coding: utf-8 -*-
"""Dispatch batch orchestrator: a Python state machine, not a model.

    python workbench/dispatch/orchestrator.py run    registry/dispatch/<batch>.json
    python workbench/dispatch/orchestrator.py status registry/dispatch/<batch>.json
    python workbench/dispatch/orchestrator.py pause  registry/dispatch/<batch>.json [--now]
    python workbench/dispatch/orchestrator.py resume registry/dispatch/<batch>.json
    python workbench/dispatch/orchestrator.py start  registry/dispatch/<batch>.json   (validate, then run detached)
    python workbench/dispatch/orchestrator.py answer registry/dispatch/<batch>.json <task> "<the owner's answer>"

Per task: plan (fable) -> spec gate (luna) -> build (opus 4.8 high, own
worktree + branch) -> review (luna: executable checks, then judgement) ->
one repair -> re-review -> integrate (merge into the repo, re-run the
reviewer's checks and the task's acceptance commands there) -> completed.
Replan under budget when the gate or the re-review fails.

Every model call goes through tools/dispatch_run.py --seat (hard timeout,
heartbeat, tree kill, Anthropic meter gate, model evidence). Status lives in
the state file (workbench/dispatch/STATE.md), never in an exit code. A quota
hold schedules the wake hook and exits; pause/resume are file flags.

The coordinator pane: a batch started from an agent pane carries
`notify: {key, project}` (filled from WB_AGENT_KEY by `start`). Every event
that needs a human or a coordinator -- hold, pause, question, task failed,
batch finished -- is POSTed to that pane through /api/agent/send, the same
path the handover script uses to wake a session; mid-turn it queues. A planner
that cannot resolve a choice writes QUESTION.json instead of PLAN.md; the task
waits (`asking`), other tasks continue, and `answer` re-plans with the answer.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

WS = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WS))
sys.path.insert(0, str(WS / "workbench"))

import psutil                                    # noqa: E402
import atomic                                    # noqa: E402
from panes import providers                    # noqa: E402
import dispatch_seats                            # noqa: E402

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0)      # Windows-only; POSIX detaches by a new session
RUNNER = WS / "tools" / "dispatch_run.py"
QUOTA_REFUSED_EXIT, KILL_FAILED_EXIT = 4, 3
DEFAULT_SEATS = {"planner": "fable", "gate": "luna", "builder": "opus", "reviewer": "luna"}
DEFAULT_BUDGETS = {"plan_s": 600, "gate_s": 600, "build_s": 2400, "review_s": 1500,
                   "repair_s": 1800, "check_s": 600, "plan_turns": 12, "gate_turns": 30,
                   "build_turns": 80, "review_turns": 60, "repair_turns": 60,
                   "max_plans": 2, "max_repairs": 1, "restarts": 1,
                   "max_session_pct": 85, "max_week_pct": None, "provider_retry_s": 1800}
STEPS = ("plan", "gate", "build", "review", "repair", "integrate")
INTEGRATE_TRIES = 3       # merges checked before giving up when the repo's branch keeps moving under them
RATE_LIMIT = re.compile(r"rate.?limit|too many requests|\b429\b|usage limit|quota|RESOURCE_EXHAUSTED|insufficient_quota",
                        re.I)
TERMINAL = ("completed", "failed")


def _log(st, msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    st.setdefault("log", []).append(line)
    st["log"] = st["log"][-400:]
    print(line, flush=True)


LOCK_BYTE = 4096     # past the pid text: Windows byte locks are mandatory and would block reading the owner


def _oslock(fd, wait=False):
    """Exclusive lock on one byte; raises OSError when another process holds it (with `wait`, waits for it instead)."""
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, LOCK_BYTE, 0)
        msvcrt.locking(fd, msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
        os.lseek(fd, 0, 0)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)


def _osunlock(fd):
    if os.name == "nt":
        import msvcrt
        os.lseek(fd, LOCK_BYTE, 0)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


class Batch:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self._progress = None
        self.load()

    def load(self):
        """(Re)read the state file. Called again after the ownership lock is won."""
        self.st = json.loads(self.path.read_text(encoding="utf-8"))
        st = self.st
        st.setdefault("batch", self.path.stem)
        st.setdefault("repo", str(WS))
        st.setdefault("status", "queued")
        st.setdefault("seats", {})
        st.setdefault("budgets", {})
        st.setdefault("meters", [])
        st.setdefault("control", {})
        for t in st["tasks"]:
            t.setdefault("status", "queued")
            t.setdefault("step", "plan")
            t.setdefault("plans", 0); t.setdefault("repairs", 0); t.setdefault("reviews", 0)
            t.setdefault("restarts", 0)
            t.setdefault("rounds", [])
        self.repo = Path(st["repo"]).resolve()
        self.wt_root = self.repo.parent / (self.repo.name + "-dispatch")
        self.rounds_dir = self.path.parent / (self.path.stem + ".rounds")
        self.run_id = "dispatch-" + st["batch"]
        self.status_dir = st.get("status_dir")       # tests: isolated cards

    # ── persistence ─────────────────────────────────────────────────
    @property
    def lock_path(self):
        return self.path.with_suffix(".lock")

    def acquire(self):
        """Ownership is an OS-held byte lock on <batch>.lock, taken before the pid is written.

        The OS grants the lock to exactly one process; there is no create-then-write gap
        for another process to misread, and a dead owner's lock is released by the OS,
        so nothing is ever reclaimed by deleting a file. The handle stays open for the
        whole run. Returns None on success, else the owning pid (0 when unknown)."""
        try:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT)
        except OSError:
            return 0
        try:
            _oslock(fd)
        except OSError:
            os.close(fd)
            try:
                owner = int(self.lock_path.read_text(encoding="utf-8").split()[0])
            except (OSError, ValueError, IndexError):
                owner = 0
            return owner
        os.lseek(fd, 0, 0)
        os.ftruncate(fd, 0)
        os.write(fd, ("%d %s" % (os.getpid(), time.time())).encode("utf-8"))
        os.fsync(fd)
        self._lock_fd = fd
        return None

    def release(self):
        fd = getattr(self, "_lock_fd", None)
        if fd is None:
            return
        self._lock_fd = None
        try:
            os.lseek(fd, 0, 0)
            os.ftruncate(fd, 0)          # readers see "unknown", never a stale pid
            _osunlock(fd)
        except OSError:
            pass
        os.close(fd)

    def save(self):
        atomic.write_text(self.path, json.dumps(self.st, indent=1))     # a tmp per writer: a shared one lost saves

    @property
    def control_path(self):
        # A sidecar, so `pause` can never be clobbered by the orchestrator's own saves.
        return self.path.with_suffix(".control.json")

    def reload_control(self):
        try:
            self.st["control"] = json.loads(self.control_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.st["control"] = {}
        return self.st["control"]

    @property
    def answers_path(self):
        # Answers are queued in a sidecar and applied only by the lock holder, so an
        # `answer` typed while another task runs can never overwrite the coordinator's state.
        return self.path.with_suffix(".answers.json")

    def _answers_locked(self, fn):
        """fn() holding <batch>.answers.lock: two `answer` commands at once each read the sidecar and the later write
        dropped the other's answer; the claim's rename waits for a write under way."""
        fd = os.open(self.answers_path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT)
        try:
            _oslock(fd, wait=True)
            try:
                return fn()
            finally:
                _osunlock(fd)
        finally:
            os.close(fd)

    def queue_answer(self, task_id, text):
        def add():
            try:
                q = json.loads(self.answers_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                q = []
            q = q if isinstance(q, list) else []
            q.append({"task": task_id, "text": text, "at": time.time()})
            atomic.write_text(self.answers_path, json.dumps(q, indent=1))
        self._answers_locked(add)

    def apply_answers(self):
        """Consume the sidecar (lock held). Returns the number of tasks re-queued. The file is claimed by a rename
        first, so an answer queued meanwhile lands in a new sidecar for the next pass instead of being unlinked.
        A claim a pass left when it died between the rename and the unlink is applied first, before a new rename
        would overwrite it."""
        claimed = self.answers_path.with_suffix(".claimed")
        q = []
        for fresh in (False, True):
            try:
                if fresh:
                    self._answers_locked(lambda: os.replace(self.answers_path, claimed))
                got = json.loads(claimed.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                got = []
            q += [a for a in (got if isinstance(got, list) else []) if isinstance(a, dict)]
            try:
                claimed.unlink()
            except OSError:
                pass
        n = 0
        for a in q:
            task = next((t for t in self.st["tasks"] if t["id"] == a.get("task")), None)
            if task is None or task["status"] != "asking":
                _log(self.st, f"answer for {a.get('task')} ignored: not waiting")
                continue
            task["answer"] = str(a.get("text") or "").strip()
            task.setdefault("question", {})["answered"] = a.get("at") or time.time()
            task.update(status="queued", step="plan")
            _log(self.st, f"task {task['id']}: the owner answered: {task['answer']}")
            n += 1
        if n and self.st["status"] == "waiting":
            self.st.update(status="queued", reason=None)
        return n

    def budget(self, task, key):
        return (task.get("budgets") or {}).get(key, self.st["budgets"].get(key, DEFAULT_BUDGETS[key]))

    def seat(self, task, role):
        return (task.get("seats") or {}).get(role, self.st["seats"].get(role, DEFAULT_SEATS[role]))

    # ── dashboard ───────────────────────────────────────────────────
    def report(self, detail, finished=False, outcome=None):
        if self._progress is None:
            from dashboard import progress
            if self.status_dir:
                progress.isolate(self.status_dir)
            self._progress = progress
        tasks = self.st["tasks"]
        total = max(1, 6 * len(tasks))
        done = sum(6 if t["status"] in TERMINAL else min(5, STEPS.index(t["step"])) for t in tasks)
        self._progress.report(self.run_id, "dispatch: " + self.st["batch"], min(done, total - (0 if finished else 1)),
                              total, detail, finished=finished, outcome=outcome,
                              purpose="Does every task reach an integrated, reviewer-accepted change?")

    # ── git ─────────────────────────────────────────────────────────
    def git(self, args, cwd=None, check=False):
        r = subprocess.run(["git"] + list(args), cwd=str(cwd or self.repo), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        if check and r.returncode != 0:
            raise RuntimeError("git %s: %s" % (" ".join(args), (r.stderr or r.stdout).strip()[-800:]))
        return r

    def head(self, cwd=None):
        return self.git(["rev-parse", "HEAD"], cwd, check=True).stdout.strip()

    def dirty(self, cwd=None, untracked=False):
        args = ["status", "--porcelain"] + ([] if untracked else ["--untracked-files=no"])
        return [l for l in self.git(args, cwd).stdout.splitlines() if l.strip()]

    def ensure_worktrees(self, task):
        self.wt_root.mkdir(parents=True, exist_ok=True)
        branch = f"dispatch/{self.st['batch']}-{task['id']}"
        wt = self.wt_root / f"{self.st['batch']}-{task['id']}"
        rv = self.wt_root / f"{self.st['batch']}-{task['id']}-review"
        if not task.get("worktree"):
            base = self.head()
            if self.git(["rev-parse", "--verify", "-q", branch]).returncode == 0:
                self.git(["worktree", "add", str(wt), branch], check=True)
            else:
                self.git(["worktree", "add", "-b", branch, str(wt), base], check=True)
            task.update(branch=branch, worktree=str(wt), base=base)
        elif not Path(task["worktree"]).is_dir():
            self.git(["worktree", "prune"])
            self.git(["worktree", "add", str(wt), branch], check=True)
        if not task.get("review_worktree"):
            self.git(["worktree", "add", "--detach", str(rv), task["base"]], check=True)
            task["review_worktree"] = str(rv)
        elif not Path(task["review_worktree"]).is_dir():
            self.git(["worktree", "prune"])
            self.git(["worktree", "add", "--detach", str(rv), task["base"]], check=True)
        self.save()

    def point_review_tree(self, task, sha):
        # Untracked files (the reviewer's probes) survive a detached checkout.
        self.git(["checkout", "--detach", sha], cwd=task["review_worktree"], check=True)

    def drop_worktrees(self, task):
        for key in ("worktree", "review_worktree"):
            p = task.get(key)
            if p and Path(p).is_dir():
                self.git(["worktree", "remove", "--force", p])
        self.git(["worktree", "prune"])

    # ── workers ─────────────────────────────────────────────────────
    def round_dir(self, task):
        d = self.rounds_dir / task["id"]
        d.mkdir(parents=True, exist_ok=True)
        return d

    def run_worker(self, task, step, seat, brief, cwd, timeout, turns):
        """Spawn the runner for one round; returns (rc, record). Overridable in tests."""
        resolved = dispatch_seats.resolve(seat)
        n = len(task["rounds"]) + 1
        rd = self.round_dir(task)
        brief_path = rd / f"{n:02d}-{step}.md"
        brief_path.write_text(brief, encoding="utf-8")
        out = rd / f"{n:02d}-{step}.json"
        label = f"{task['id']}-{step}{n}"
        argv = [sys.executable, str(RUNNER), "--seat", resolved.name,
                "--model", resolved.model, "--effort", resolved.effort, "--brief", str(brief_path), "--cwd", str(cwd),
                "--out", str(out), "--timeout", str(timeout), "--turns", str(turns), "--label", label,
                "--run-id", f"{self.run_id}-{label}"]
        if self.status_dir:
            argv += ["--status-dir", self.status_dir]
        if providers.get_adapter(resolved.provider).caps.supports_meter_reset:
            if self.budget(task, "max_session_pct") is not None:
                argv += ["--max-session-pct", str(self.budget(task, "max_session_pct"))]
            if self.budget(task, "max_week_pct") is not None:
                argv += ["--max-week-pct", str(self.budget(task, "max_week_pct"))]
        rnd = {"n": n, "step": step, "seat": seat, "status": "running", "brief": str(brief_path),
               "record": str(out), "started": time.time()}
        task["rounds"].append(rnd)
        self.save()
        return self.spawn(task, step, seat, argv, out, cwd)

    def spawn(self, task, step, seat, argv, out, cwd):
        """Run the runner process to completion; returns (rc, record). Tests fake this."""
        rnd = task["rounds"][-1]
        proc = subprocess.Popen(argv, cwd=str(self.repo), creationflags=NO_WINDOW,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.st.setdefault("lock", {})["runner_pid"] = proc.pid
        self.save()
        aborted = False
        while proc.poll() is None:
            time.sleep(2)
            mins = int((time.time() - rnd["started"]) // 60)
            self.report(f"task {task['id']}: {step} round {rnd['n']} ({seat}) {mins} min")
            ctl = self.reload_control()
            if ctl.get("pause") and ctl.get("now"):
                from panes.dispatch import kill_tree
                kill_tree(proc)
                aborted = True
                break
        self.st.setdefault("lock", {}).pop("runner_pid", None)
        rec = {}
        try:
            rec = json.loads(Path(out).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        rc = -1 if aborted else proc.returncode
        return rc, rec

    def finish_round(self, task, rc, rec, status, outcome):
        rnd = task["rounds"][-1]
        ev = rec.get("provider_evidence") or {}
        rnd.update(status=status, outcome=outcome, exit=rc, ended=time.time(),
                   seconds=rec.get("seconds"), cost_usd=rec.get("cost_usd"), turns=rec.get("num_turns"),
                   requested_model=(rec.get("requested") or {}).get("model") or rec.get("model"),
                   observed_models=ev.get("observed_models", []),
                   model_verified=ev.get("model_verified", rec.get("status") == "ok" and "provider_evidence" not in rec))
        self.save()

    def worker(self, task, step, seat, brief, cwd, timeout, turns):
        """One round. Returns 'ok' | 'failed' | 'hold' | 'fatal' | 'aborted'."""
        left = self.launches_left()
        if left is not None and left <= 0:
            self.fail_batch("max_worker_launches exhausted before %s of task %s" % (step, task["id"]))
            return "fatal"
        left = self.active_left()
        if left is not None and left <= 0:
            self.fail_batch("max_run_active_seconds exhausted before %s of task %s" % (step, task["id"]))
            return "fatal"
        if left is not None:
            timeout = min(timeout, left)
        rc, rec = self.run_worker(task, step, seat, brief, cwd, timeout, turns)
        if rc == -1:
            self.finish_round(task, rc, rec, "aborted", "paused by the owner")
            return "aborted"
        if rc == QUOTA_REFUSED_EXIT:
            self.finish_round(task, rc, rec, "refused", rec.get("outcome", "quota gate"))
            self.hold(rec, "anthropic meter over the admission gate: " + str(rec.get("outcome")))
            return "hold"
        if rc == KILL_FAILED_EXIT:
            self.finish_round(task, rc, rec, "error", rec.get("outcome", "kill refused"))
            self.fail_batch("worker kill refused; surviving pids " + str(rec.get("surviving_pids")))
            return "fatal"
        if rec.get("status") != "ok":
            text = " ".join(str(x) for x in ((rec.get("provider_evidence") or {}).get("errors", []),
                                                rec.get("outcome"), (rec.get("raw_output") or "")[-2000:]))
            if providers.get_adapter(rec.get("provider")).caps.supports_rate_limit_hold and RATE_LIMIT.search(text):
                self.finish_round(task, rc, rec, "refused", "provider rate limit: " + str(rec.get("outcome")))
                self.hold(rec, f"{rec.get('provider')} rate limit", retry=self.budget(task, "provider_retry_s"))
                return "hold"
            self.finish_round(task, rc, rec, "timeout" if "killed" in str(rec.get("outcome")) else "failed",
                              str(rec.get("outcome") or "worker did not finish"))
            return "failed"
        self.finish_round(task, rc, rec, "ok", "done")
        return "ok"

    # ── batch-level outcomes ────────────────────────────────────────
    def meter(self, point, rec=None):
        q = (rec or {}).get("quota_after") or (rec or {}).get("quota_before") or {}
        self.st["meters"].append({"point": point, "t": time.time(), "session_pct": q.get("session_pct"),
                                  "week_pct": q.get("week_pct")})

    def hold(self, rec, reason, retry=None):
        q = rec.get("quota_before") or {}
        at = time.time() + retry if retry else (q.get("session_resets_at") or time.time() + 3600)
        self.st.update(status="held", reason=reason, resume_at=at)
        self.meter("hold", rec)
        _log(self.st, f"HELD: {reason}; resume at {time.strftime('%H:%M', time.localtime(at))}")
        self.save()
        try:
            import dispatch_wake
            dispatch_wake.schedule(str(self.path), at=at)
        except Exception as exc:                          # noqa: BLE001 - recorded, not hidden
            _log(self.st, "wake hook NOT scheduled: %s: %s" % (exc.__class__.__name__, exc))
            self.st["wake_error"] = str(exc)
            self.save()
        self.notify(f"held: {reason}; resumes at {time.strftime('%Y-%m-%d %H:%M', time.localtime(at))}"
                    + ("" if not self.st.get("wake_error") else f" (wake NOT scheduled: {self.st['wake_error']})"))

    def fail_batch(self, reason):
        self.st.update(status="failed", reason=reason)
        _log(self.st, "BATCH FAILED: " + reason)
        self.save()

    def fail_task(self, task, reason):
        task.update(status="failed", reason=reason)
        _log(self.st, f"task {task['id']} FAILED: {reason}")
        self.save()
        self.notify(f"task {task['id']} failed: {reason}")

    NOTIFY_PORTS = (8380, 8390)

    def notify(self, text):
        """Tell the coordinator pane. Never raises; a failure is recorded in the state."""
        n = self.st.get("notify") or {}
        if not n.get("key"):
            return False
        prompt = (f"[Dispatch] batch {self.st['batch']}: {text}\nState: {self.path}\n"
                  f"Read it with: python workbench/dispatch/orchestrator.py status {self.path}")
        err = None
        for port in n.get("ports") or self.NOTIFY_PORTS:
            try:
                r = self._pane_post(port, n["key"], n.get("project") or "workspace", prompt)
            except Exception as exc:                      # noqa: BLE001 - recorded below
                err = f"{port}: {exc.__class__.__name__}: {exc}"
                continue
            if r.get("ok"):
                self.st.pop("notify_error", None)
                _log(self.st, f"notified pane {n['key']} via {port}")
                self.save()
                return True
            err = f"{port}: {r.get('error')}"
        self.st["notify_error"] = err
        _log(self.st, "pane NOT notified: " + str(err))
        self.save()
        return False

    @staticmethod
    def _pane_post(port, key, project, prompt, quiet=False):
        import urllib.parse
        import urllib.request
        auth = ""
        try:
            t = (WS / "workbench" / ".remote-token").read_text(encoding="utf-8").strip()
            auth = "&token=" + urllib.parse.quote(t) if t else ""
        except OSError:
            pass
        base = f"http://127.0.0.1:{port}"
        req = urllib.request.Request(f"{base}/api/agent/state?project={project}{auth}",     # keyless: the token alone, not the pane's whole state
                                     headers={"X-Workbench": "1"})
        with urllib.request.urlopen(req, timeout=5) as r:
            token = json.loads(r.read()).get("token") or ""
        body = json.dumps({"key": key, "token": token, "prompt": prompt, **({"quiet": True} if quiet else {})}).encode()
        req = urllib.request.Request(f"{base}/api/agent/send?project={project}&key={key}{auth}", data=body,
                                     method="POST", headers={"Content-Type": "application/json", "X-Workbench": "1"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    # ── briefs ──────────────────────────────────────────────────────
    def _ctx(self, task):
        parts = [f"Task {task['id']}: {task.get('title', '')}",
                 "Request, verbatim from the owner:\n" + task["request"].strip()]
        if task.get("constraints"):
            parts.append("Constraints:\n" + "\n".join("- " + c for c in task["constraints"]))
        if task.get("acceptance"):
            parts.append("Acceptance commands (must exit 0 from the repository root after integration):\n"
                         + "\n".join("- " + c for c in self._acceptance_cmds(task)))
        if task.get("context"):
            parts.append("Read first: " + ", ".join(task["context"]))
        return "\n\n".join(parts)

    def _read(self, cwd, name):
        p = Path(cwd) / name
        return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""

    def plan_brief(self, task):
        prev = ""
        if task.get("gate", {}).get("verdict") == "fail":
            prev = "The previous plan was REJECTED by the specification gate. Objections:\n" + \
                   json.dumps(task["gate"].get("objections"), indent=1)
        if task.get("review", {}).get("verdict") == "reject":
            prev = "The previous build was REJECTED after its repair. Findings:\n" + \
                   json.dumps(task["review"].get("findings"), indent=1) + \
                   "\nThe builder's branch keeps that attempt; plan how to get to an accepted change from here."
        asked = ""
        if task.get("answer"):
            asked = ("You asked the owner: %s\nTin answered: %s\nPlan according to that answer; do not ask again."
                     % (task["question"].get("question"), task["answer"]))
        elif not task.get("question"):
            asked = ("If, and only if, the request leaves a choice you cannot resolve from the request, its "
                     "constraints and the code, and the choice changes the outcome the owner would get, write QUESTION.json "
                     "instead of PLAN.md: {\"question\": \"...\", \"options\": [\"...\"], \"impact\": \"...\"}. "
                     "One concrete question, with the alternatives. Routine engineering choices are yours.")
        return f"""You are the planner for one task of a dispatch batch. This directory is a read-only checkout of the repository. Do NOT modify tracked files. The only file you write is PLAN.md at the root of this directory.

{self._ctx(task)}

{prev}

{asked}

Read CLAUDE.md and workbench/REVIEW.md for the rules that apply. Write PLAN.md with these sections: Scope (what changes, which files, cite existing code as path:line); Out of scope; Steps for the builder; Verification (exact commands the builder must run green, and what the reviewer should probe, including a mutation that must turn a test red); Risks. Under 600 words. Do not implement anything."""

    def gate_brief(self, task):
        return f"""You are the specification gate. Compare PLAN.md in this directory against the request below. Pass only if the plan, executed as written, would satisfy the request literally, respect every constraint, and its verification would detect a failure of the acceptance criteria. Missing scope, silently narrowed scope, or verification that cannot fail are reasons to fail it.

{self._ctx(task)}

Write GATE.json at the root of this directory: {{"verdict": "pass" | "fail", "objections": ["..."], "notes": "..."}}. Do not edit anything else and do not implement."""

    def build_brief(self, task, repair=False):
        plan = self._read(task["review_worktree"], "PLAN.md")
        extra = ""
        if repair:
            extra = ("REPAIR ROUND. The reviewer rejected the previous commit. Findings:\n"
                     + json.dumps(task["review"].get("findings"), indent=1)
                     + "\nAddress every finding, or state in BUILD.md why it is wrong with evidence. "
                       "The reviewer's probe files are copied into review_probes/ here (untracked; do not commit them). "
                       "Re-run the reviewer's checks listed here and make them pass:\n"
                     + json.dumps(task["review"].get("checks"), indent=1))
        prior = [r for r in task["rounds"] if r["step"] in ("build", "repair") and r["status"] != "ok"]
        if prior:
            extra += f"\nA previous attempt ({prior[-1]['status']}: {prior[-1].get('outcome')}) may have left uncommitted work in this directory; keep what is good, discard the rest, and commit."
        return f"""You are the builder. This directory is your own git worktree on branch {task['branch']} (base {task['base'][:10]}). Implement PLAN.md (below) for the request.

Rules: commit your work on this branch; uncommitted work is discarded and counts as a failed round. Never push. Never touch files outside this directory. Every subprocess spawn uses CREATE_NO_WINDOW and nothing may open a console window (workbench/REVIEW.md rule 1). Run the verification commands from PLAN.md and make them pass. Write BUILD.md at the root but do NOT commit it (it is your report to the reviewer, not part of the change; leave it untracked): what changed, every command you ran with its result, known gaps. Claim nothing you did not verify.

{self._ctx(task)}

{extra}

PLAN.md:
{plan}"""

    def review_brief(self, task):
        prev = ""
        if task.get("review"):
            prev = ("RE-REVIEW. Your previous verdict and findings:\n" + json.dumps(task["review"], indent=1)
                    + "\nConfirm each previous finding is resolved with evidence, then review the rest again.")
        return f"""You are the reviewer. This directory is a checkout of the builder's branch at {task['head'][:10]} (base {task['base'][:10]}); see `git diff {task['base'][:10]}..HEAD`; BUILD.md at the root is the builder's untracked report, not part of the change. First write executable checks (tests, probes, and at least one mutation of the change that must make a test fail) under review_probes/ in this directory and run them; then judge what cannot be executed. Accept only if the change satisfies the request literally, the acceptance criteria, the constraints, and workbench/REVIEW.md.

{self._ctx(task)}

{prev}

Write REVIEW.json at the root of this directory:
{{"verdict": "accept" | "reject",
  "findings": [{{"severity": "blocker" | "major" | "minor", "where": "path:line", "what": "...", "evidence": "..."}}],
  "checks": [{{"cmd": "exact command, runnable from the repository root", "passed": true, "note": "..."}}]}}
Every check cmd is re-run from the repository root after integration with review_probes/ copied there, so keep them self-contained. Reject on any blocker. Do not modify tracked files."""

    # ── steps ───────────────────────────────────────────────────────
    def step_plan(self, task):
        self.point_review_tree(task, task.get("head") or task["base"])
        self.rm(task["review_worktree"], "PLAN.md"); self.rm(task["review_worktree"], "GATE.json")
        self.rm(task["review_worktree"], "QUESTION.json")
        r = self.worker(task, "plan", self.seat(task, "planner"), self.plan_brief(task),
                        task["review_worktree"], self.budget(task, "plan_s"), self.budget(task, "plan_turns"))
        if r != "ok":
            return r
        qtext = self._read(task["review_worktree"], "QUESTION.json").strip()
        if qtext:
            try:
                q = json.loads(qtext)
                assert isinstance(q, dict) and str(q.get("question", "")).strip()
            except (ValueError, AssertionError):
                task["rounds"][-1].update(status="failed", outcome="QUESTION.json is not {question, options, impact}")
                return "failed"
            if task.get("question"):
                task["rounds"][-1].update(status="failed", outcome="planner asked a second question")
                return "failed"
            shutil.copy(Path(task["review_worktree"]) / "QUESTION.json",
                        self.round_dir(task) / f"{len(task['rounds']):02d}-question.json")
            task["question"] = {"question": q["question"], "options": q.get("options") or [],
                                "impact": q.get("impact") or "", "asked": time.time()}
            task["step"] = "plan"
            _log(self.st, f"task {task['id']}: question for the user: {q['question']}")
            return "asking"
        if not self._read(task["review_worktree"], "PLAN.md").strip():
            task["rounds"][-1].update(status="failed", outcome="no PLAN.md written")
            return "failed"
        task["plans"] += 1
        task["step"] = "gate"
        return "ok"

    def step_gate(self, task):
        r = self.worker(task, "gate", self.seat(task, "gate"), self.gate_brief(task),
                        task["review_worktree"], self.budget(task, "gate_s"), self.budget(task, "gate_turns"))
        if r != "ok":
            return r
        v = self._verdict(task, "GATE.json", ("pass", "fail"))
        if v is None:
            return "failed"
        task["gate"] = v
        if v["verdict"] == "pass":
            task["step"] = "build"
            return "ok"
        if task["plans"] < self.budget(task, "max_plans"):
            _log(self.st, f"task {task['id']}: gate failed, replanning")
            task["step"] = "plan"
            return "ok"
        self.fail_task(task, "specification gate failed twice: " + "; ".join(v.get("objections") or []))
        return "failed_task"

    def step_build(self, task, repair=False):
        step = "repair" if repair else "build"
        before = task.get("head") or task["base"]     # commits from an interrupted round still count
        probes_src = Path(task["review_worktree"]) / "review_probes"
        probes_dst = Path(task["worktree"]) / "review_probes"
        if repair and probes_src.is_dir():             # the reviewer's checks, untracked, so the builder can re-run them
            shutil.rmtree(probes_dst, ignore_errors=True)
            shutil.copytree(probes_src, probes_dst)
        r = self.worker(task, step, self.seat(task, "builder"), self.build_brief(task, repair),
                        task["worktree"], self.budget(task, f"{step}_s"), self.budget(task, f"{step}_turns"))
        if r != "ok":
            return r
        build_md = Path(task["worktree"]) / "BUILD.md"
        if build_md.exists():                      # the builder's report: archived, shown to the reviewer, never merged
            shutil.copy(build_md, self.round_dir(task) / f"{len(task['rounds']):02d}-BUILD.md")
        left = [l for l in self.dirty(task["worktree"], untracked=True)
                if not l.endswith("BUILD.md") and "__pycache__" not in l and not l.endswith(".pyc")
                and "review_probes/" not in l]
        if left:
            task["rounds"][-1].update(status="failed", outcome="worker left uncommitted changes: " + "; ".join(left)[:300])
            return "failed"
        head = self.head(task["worktree"])
        if head == before:
            task["rounds"][-1].update(status="failed", outcome="worker made no commit")
            return "failed"
        task["head"] = head
        if repair:
            task["repairs"] += 1
        task["step"] = "review"
        return "ok"

    def step_review(self, task):
        self.rm(task["review_worktree"], "BUILD.md")   # untracked copy from the previous review, if any
        self.point_review_tree(task, task["head"])
        self.rm(task["review_worktree"], "REVIEW.json")
        build_md, rv_md = Path(task["worktree"]) / "BUILD.md", Path(task["review_worktree"]) / "BUILD.md"
        if build_md.exists() and not rv_md.exists():     # the builder's untracked report, shown to the reviewer
            shutil.copy(build_md, rv_md)
        r = self.worker(task, "review", self.seat(task, "reviewer"), self.review_brief(task),
                        task["review_worktree"], self.budget(task, "review_s"), self.budget(task, "review_turns"))
        if r != "ok":
            return r
        v = self._verdict(task, "REVIEW.json", ("accept", "reject"))
        if v is None:
            return "failed"
        v["head"] = task["head"]                   # the commit this verdict is about
        task["review"] = v
        task["reviews"] += 1
        if v["verdict"] == "accept":
            task["step"] = "integrate"
            return "ok"
        if task["repairs"] < self.budget(task, "max_repairs"):
            task["step"] = "repair"
            return "ok"
        if task["plans"] < self.budget(task, "max_plans"):
            _log(self.st, f"task {task['id']}: rejected after repair, replanning")
            task["repairs"] = 0
            task["step"] = "plan"
            return "ok"
        self.fail_task(task, "rejected by the reviewer after repair; budget exhausted")
        return "failed_task"

    def step_integrate(self, task):
        review = task.get("review") or {}
        if review.get("verdict") != "accept" or review.get("head") != task.get("head"):
            self.fail_task(task, "integration refused: no accepted review for commit %s" % str(task.get("head"))[:10])
            return "failed_task"
        tip = self.git(["rev-parse", task["branch"]]).stdout.strip()
        if tip and tip != task["head"]:
            self.fail_task(task, "integration refused: branch tip %s is not the reviewed commit %s" % (tip[:10], task["head"][:10]))
            return "failed_task"
        cmds = [{"cmd": c["cmd"], "expected_exit": 0} for c in (review.get("checks") or []) if c.get("cmd")] + self._checks(task)
        if not cmds:
            self.fail_task(task, "integration refused: no executable acceptance checks")
            return "failed_task"
        if task.get("allowed_paths"):
            import fnmatch
            changed = self.git(["diff", "--name-only", f"{task['base']}..{task['head']}"]).stdout.split()
            outside = [f for f in changed if not any(fnmatch.fnmatch(f, pat) or f.startswith(pat.rstrip("/") + "/") or f == pat
                                                     for pat in task["allowed_paths"])]
            if outside:
                self.fail_task(task, "integration refused: diff touches paths outside allowed_paths: " + ", ".join(outside[:10]))
                return "failed_task"
        if self.dirty():
            self.fail_task(task, "repository has uncommitted tracked changes; integration refused")
            return "failed_task"
        # The merge and its checks happen on a temporary branch in a temporary worktree, and the repo's branch only
        # fast-forwards onto it once every check passed (2026-10-07). It never holds an unchecked merge, so nothing has to
        # be rolled back: other workers commit on top of that branch in this checkout, and a reset would uncommit them.
        pre = self.head()
        ibranch = f"dispatch-integrate/{self.st['batch']}-{task['id']}"
        iwt = self.wt_root / f"{self.st['batch']}-{task['id']}-integrate"
        self.wt_root.mkdir(parents=True, exist_ok=True)
        self.drop_integration(ibranch, iwt)                    # leftovers of a run that died here
        self.git(["worktree", "add", "-b", ibranch, str(iwt), pre], check=True)
        try:
            return self._integrate_on(task, cmds, pre, ibranch, iwt)
        finally:
            self.drop_integration(ibranch, iwt)

    def drop_integration(self, ibranch, iwt):
        """Remove this task's temporary integration worktree and branch."""
        if iwt.exists():
            self.git(["worktree", "remove", "--force", str(iwt)])
        self.git(["worktree", "prune"])
        shutil.rmtree(iwt, ignore_errors=True)
        if self.git(["rev-parse", "--verify", "-q", "refs/heads/" + ibranch]).returncode == 0:
            self.git(["branch", "-D", ibranch])

    def _integrate_on(self, task, cmds, pre, ibranch, iwt):
        m = self.git(["merge", "--no-ff", "--no-edit", task["branch"], "-m",
                      f"dispatch {self.st['batch']}: {task['id']} {task.get('title', '')}".strip()], cwd=iwt)
        if m.returncode != 0:
            self.git(["merge", "--abort"], cwd=iwt)
            self.fail_task(task, "merge conflict: " + (m.stdout + m.stderr).strip()[-600:])
            return "failed_task"
        probes_src = Path(task["review_worktree"]) / "review_probes"
        probes_dst = iwt / "review_probes"
        results, ok = [], True
        for attempt in range(1, INTEGRATE_TRIES + 1):
            results, ok = [], True
            if probes_src.is_dir() and not probes_dst.exists():
                shutil.copytree(probes_src, probes_dst)
            for c in cmds:
                results.append(self._run_check(task, c, iwt))
                self.report(f"task {task['id']}: integration check {len(results)}/{len(cmds)}")
                if not results[-1]["passed"]:
                    ok = False
                    break
            shutil.rmtree(probes_dst, ignore_errors=True)
            if not ok:
                break
            ff = self.git(["merge", "--ff-only", ibranch])
            if ff.returncode == 0:
                break
            if self.git(["merge-base", "--is-ancestor", self.head(), ibranch]).returncode == 0:
                # not a moved branch: git refused (uncommitted edits to the same files here, a held index lock)
                self.fail_task(task, "integration refused: the repo's branch could not fast-forward onto the checked "
                                     "merge: " + (ff.stdout + ff.stderr).strip()[-300:])
                return "failed_task"
            # Someone committed on the branch while the checks ran: take their commits into the merge and check again.
            c = self.git(["merge", "--no-edit", "-m", f"dispatch {self.st['batch']}: {task['id']} catch up", self.head()],
                         cwd=iwt)
            if c.returncode != 0:
                self.git(["merge", "--abort"], cwd=iwt)
                self.fail_task(task, "the branch moved during the checks and the merge no longer applies on top of it: "
                                     + (c.stdout + c.stderr).strip()[-300:])
                return "failed_task"
            ok = False
        merged = self.head() if ok else self.git(["rev-parse", ibranch]).stdout.strip()
        task["integration"] = {"checks": results, "passed": ok, "pre": pre, "merge": merged}
        if not ok:
            if results and not results[-1]["passed"]:
                why = (f"integration check failed: {results[-1]['cmd']} rc={results[-1]['rc']} "
                       f"(expected {results[-1]['expected_exit']})")
            else:
                why = f"the branch kept moving: {INTEGRATE_TRIES} merges checked, none could fast-forward"
            self.fail_task(task, why)
            return "failed_task"
        task.update(merged=merged, status="completed", step="integrate")
        _log(self.st, f"task {task['id']} COMPLETED, merged {merged[:10]}")
        self.drop_worktrees(task)
        self.save()
        return "ok"

    ACCEPT_KEYS = {"id", "requirement", "kind", "argv", "cmd", "expected_exit", "expected_observation",
                   "integration_required", "metadata"}

    @staticmethod
    def _checks(task):
        """Executable checks: {argv|cmd, expected_exit, label}. argv runs without a shell."""
        out = []
        for a in task.get("acceptance") or []:
            if isinstance(a, str):
                out.append({"cmd": a, "expected_exit": 0, "label": a})
            elif isinstance(a, dict) and (a.get("argv") or a.get("cmd")):
                c = {"expected_exit": int(a.get("expected_exit", 0)), "label": a.get("id") or a.get("requirement") or ""}
                if a.get("argv"):
                    c["argv"] = [str(x) for x in a["argv"]]
                else:
                    c["cmd"] = a["cmd"]
                c["label"] = c["label"] or (a.get("cmd") or " ".join(c.get("argv", [])))
                out.append(c)
        return out

    @classmethod
    def _acceptance_cmds(cls, task):
        return [c.get("cmd") or subprocess.list2cmdline(c["argv"]) for c in cls._checks(task)]

    def _run_check(self, task, c, cwd=None):
        t0 = time.time()
        cwd = str(cwd or self.repo)
        try:
            proc = subprocess.Popen(c["argv"] if c.get("argv") else c["cmd"], shell=not c.get("argv"), cwd=cwd,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                    errors="replace", creationflags=NO_WINDOW)
        except OSError as exc:
            rc, tail = 124, str(exc)[-300:]
        else:
            try:
                out, err = proc.communicate(timeout=self.budget(task, "check_s"))
                rc, tail = proc.returncode, (out + err)[-1500:]
            except subprocess.TimeoutExpired as exc:
                # subprocess.run killed only the shell: what the check started ran on past its time (and on Windows its
                # open pipes hung the run). The whole tree goes, then the pipes close.
                from panes.dispatch import kill_tree
                kill_tree(proc)
                try:
                    proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                rc, tail = 124, str(exc)[-300:]
        return {"cmd": c.get("cmd") or subprocess.list2cmdline(c["argv"]), "rc": rc, "expected_exit": c["expected_exit"],
                "passed": rc == c["expected_exit"], "seconds": int(time.time() - t0), "tail": tail}

    def _verdict(self, task, name, allowed):
        raw = self._read(task["review_worktree"], name)
        try:
            v = json.loads(raw)
            if not isinstance(v, dict):             # `["accept"]` or `"accept"`: a bad round, never a crashed batch
                raise ValueError("not a JSON object")
            if v.get("verdict") not in allowed:
                raise ValueError("verdict must be one of " + "/".join(allowed))
        except ValueError as exc:
            task["rounds"][-1].update(status="failed", outcome=f"no usable {name}: {exc}")
            return None
        shutil.copy(Path(task["review_worktree"]) / name, self.round_dir(task) / f"{len(task['rounds']):02d}-verdict-{name.lower()}")
        return v

    @staticmethod
    def rm(cwd, name):
        try:
            (Path(cwd) / name).unlink()
        except OSError:
            pass

    # ── the loop ────────────────────────────────────────────────────
    def run_task(self, task):
        """Drive one task to a terminal state, or return 'hold'/'paused'/'fatal'."""
        task["status"] = "running"
        self.ensure_worktrees(task)
        while task["status"] == "running":
            if self.reload_control().get("pause"):
                task["status"] = "paused"
                return "paused"
            step = task["step"]
            _log(self.st, f"task {task['id']}: {step}")
            self.report(f"task {task['id']}: {step}")
            self.save()
            fn = {"plan": self.step_plan, "gate": self.step_gate, "build": self.step_build,
                  "review": self.step_review, "integrate": self.step_integrate,
                  "repair": lambda t: self.step_build(t, repair=True)}[step]
            r = fn(task)
            if r in ("hold", "fatal"):
                task["status"] = "held" if r == "hold" else "failed"
                self.save()
                return r
            if r == "aborted" or r == "paused":
                task["status"] = "paused"
                self.save()
                return "paused"
            if r == "asking":
                task["status"] = "asking"
                self.save()
                self.notify(f"task {task['id']} needs the owner's answer: {task['question']['question']}"
                            + (f" Options: {task['question']['options']}" if task['question'].get('options') else "")
                            + f"\nAnswer with: python workbench/dispatch/orchestrator.py answer {self.path} {task['id']} \"<answer>\"")
                return "asking"
            if r == "failed":
                if task["restarts"] < self.budget(task, "restarts"):
                    task["restarts"] += 1
                    _log(self.st, f"task {task['id']}: {step} round failed ({task['rounds'][-1].get('outcome')}); re-running")
                    self.save()
                    continue
                self.fail_task(task, f"{step} failed twice: {task['rounds'][-1].get('outcome')}")
                return "failed"
            if r == "failed_task":
                return "failed"
            self.save()
        return task["status"]

    def run(self):
        owner = self.acquire()
        if owner is not None:
            print(f"orchestrator already running pid={owner}"); return 0
        try:
            self.load()                                # the previous owner may have written since we loaded
            return self._run()
        finally:
            self.release()

    def _run(self):
        st = self.st
        if st["status"] in TERMINAL:
            print(f"batch is {st['status']}; nothing to do"); return 0
        problems = self.validate()
        if problems:
            st.update(status="failed", reason="manifest rejected: " + "; ".join(problems))
            _log(st, st["reason"]); self.save(); return 2
        if st["status"] == "held" and st.get("resume_at") and time.time() < st["resume_at"] - 60:
            print("batch is held until %s; not starting" % time.strftime("%H:%M", time.localtime(st["resume_at"])))
            return 0
        if self.reload_control().get("pause"):
            print("pause flag is set; `resume` clears it"); return 0
        st["lock"] = {"pid": os.getpid(), "started": time.time()}
        st.update(status="running", reason=None, resume_at=None)
        _log(st, "orchestrator start pid=%d" % os.getpid())
        self.save()
        self.report("starting")
        try:
            while True:
                self.apply_answers()                       # answers queued while we own the lock
                # a task whose prerequisite still waits on the owner's answer waits with it (deps are earlier tasks)
                open_ = {t["id"] for t in st["tasks"] if t["status"] not in TERMINAL}
                task = next((t for t in st["tasks"] if t["status"] not in TERMINAL and t["status"] != "asking"
                             and not open_ & set(t.get("depends_on") or [])), None)
                if task is None:
                    break
                missing = self.deps_ok(task)
                if missing:
                    self.fail_task(task, "dependency not completed: " + ", ".join(missing))
                    continue
                if task["status"] in ("running", "held", "paused"):
                    _log(st, f"task {task['id']}: resuming at step {task['step']}")
                r = self.run_task(task)
                if r in ("hold", "fatal"):
                    self.report(st["reason"] or r)
                    st["lock"] = {}
                    self.save()
                    return 0
                if r == "paused":
                    st.update(status="paused", reason="paused by the owner")
                    st["lock"] = {}
                    _log(st, "paused")
                    self.report("paused by the owner")
                    self.save()
                    self.notify("paused; `resume` continues at the same step")
                    return 0
            asking = [t["id"] for t in st["tasks"] if t["status"] == "asking"]
            if asking:
                st.update(status="waiting", reason="waiting for the owner's answer on " + ", ".join(asking))
                st["lock"] = {}
                _log(st, st["reason"])
                self.report(st["reason"])
                self.save()
                return 0
            st["status"] = "failed" if any(t["status"] == "failed" for t in st["tasks"]) else "completed"
            st["reason"] = ", ".join(f"{t['id']}: {t['status']}" for t in st["tasks"])
            st["lock"] = {}
            self.write_report()
            _log(st, f"batch {st['status']}: {st['reason']}")
            self.save()
            self.report(st["reason"], finished=True,
                        outcome="failure" if st["status"] == "failed" else "success")
            self.notify(f"{st['status']}: {st['reason']}. Report: {st.get('report')}")
            return 0
        except Exception as exc:                          # noqa: BLE001 - recorded in the state, then re-raised
            st.update(status="failed", reason="orchestrator crashed: %s: %s" % (exc.__class__.__name__, exc))
            st["lock"] = {}
            self.save()
            self.report(st["reason"], finished=True, outcome="failure")
            self.notify(st["reason"])
            raise

    SUPPORTED_CONTRACTS = (None, 1)
    BATCH_KEYS = {"batch", "repo", "status", "reason", "resume_at", "lock", "control", "budgets", "seats", "tasks",
                  "meters", "report", "log", "wake_error", "contract_version", "launch_enabled", "run_id", "request",
                  "integration", "metadata", "status_dir", "started", "notify", "notify_error"}
    TASK_KEYS = {"id", "title", "request", "request_excerpt", "constraints", "acceptance", "context", "budgets", "seats",
                 "depends_on", "scope", "allowed_paths", "metadata",
                 "status", "step", "reason", "plans", "repairs", "reviews", "restarts", "branch", "worktree",
                 "review_worktree", "base", "head", "rounds", "gate", "review", "merged", "integration",
                 "question", "answer"}
    SEAT_KEYS = {"seat", "provider", "model", "effort", "metadata"}
    QUOTA_KEYS = {"session_ceiling_pct", "week_ceiling_pct", "metadata"}
    BUDGET_KEYS = set(DEFAULT_BUDGETS) | {"quota", "worker_timeout_seconds", "max_repair_rounds", "max_replans",
                                          "max_worker_launches", "max_run_active_seconds"}

    def validate(self):
        """Enforce every control the manifest promises; reject what is not supported."""
        st, bad = self.st, []
        bad += ["unknown batch key %s" % k for k in st if k not in self.BATCH_KEYS]
        for t in st["tasks"]:
            bad += ["task %s: unknown key %s" % (t.get("id"), k) for k in t if k not in self.TASK_KEYS]
            for a in t.get("acceptance") or []:
                if isinstance(a, dict):
                    bad += ["task %s: unknown acceptance key %s" % (t.get("id"), k) for k in a if k not in self.ACCEPT_KEYS]
                    if a.get("kind", "executable") != "executable":
                        bad.append("task %s: acceptance kind %r is not executable" % (t.get("id"), a.get("kind")))
                    if not (a.get("argv") or a.get("cmd")):
                        bad.append("task %s: acceptance %s has no argv" % (t.get("id"), a.get("id")))
            bad += ["task %s: unknown budget key %s" % (t.get("id"), k) for k in (t.get("budgets") or {}) if k not in self.BUDGET_KEYS]
        b = st["budgets"]
        bad += ["unknown budget key %s" % k for k in b if k not in self.BUDGET_KEYS]
        # template names -> orchestrator names; the same code enforces both
        if "worker_timeout_seconds" in b:
            for k in ("plan_s", "gate_s", "build_s", "review_s", "repair_s"):
                b[k] = min(b.get(k, DEFAULT_BUDGETS[k]), int(b["worker_timeout_seconds"]))
        if "max_repair_rounds" in b:
            b["max_repairs"] = int(b["max_repair_rounds"])
        if "max_replans" in b:
            b["max_plans"] = int(b["max_replans"]) + 1
        # Resolve at validation time: local model IDs belong to this host, not an
        # import-time catalogue. Task overrides obey the same contract as batch seats.
        for owner in [st, *st["tasks"]]:
            prefix = "" if owner is st else "task %s: " % owner["id"]
            for role, spec in list((owner.get("seats") or {}).items()):
                before = len(bad)
                if role not in DEFAULT_SEATS and not (owner is st and role in ("coordinator", "retrieval")):
                    bad.append(prefix + "unknown seat role %s" % role)
                name = spec.get("seat") if isinstance(spec, dict) else spec
                try:
                    pinned = dispatch_seats.resolve(name)
                except ValueError as exc:
                    bad.append(prefix + "seat %s: %s" % (role, exc))
                    continue
                if isinstance(spec, dict):
                    bad += [prefix + "seat %s: unknown key %s" % (role, k) for k in spec if k not in self.SEAT_KEYS]
                    for k in ("provider", "model", "effort"):
                        if spec.get(k) is not None and spec[k] != getattr(pinned, k):
                            bad.append(prefix + "seat %s: %s %r conflicts with pinned seat %s (%s)"
                                       % (role, k, spec[k], pinned.name, getattr(pinned, k)))
                if len(bad) == before:
                    if owner is st and role in ("coordinator", "retrieval"):
                        owner["seats"].pop(role)
                    else:
                        owner["seats"][role] = pinned.name
        if st.get("contract_version") not in self.SUPPORTED_CONTRACTS:
            bad.append("unsupported contract_version %r" % st.get("contract_version"))
        if "launch_enabled" in st and not st["launch_enabled"]:
            bad.append("launch_enabled is false")
        q = (st.get("budgets") or {}).get("quota") or {}
        for prov, lim in q.items():
            if not isinstance(lim, dict):
                bad.append("quota.%s must be an object" % prov); continue
            bad += ["unknown quota key %s.%s" % (prov, k) for k in lim if k not in self.QUOTA_KEYS]
            if providers.get_adapter(prov).caps.supports_meter_reset:
                if lim.get("session_ceiling_pct") is not None:
                    st["budgets"]["max_session_pct"] = lim["session_ceiling_pct"]
                if lim.get("week_ceiling_pct") is not None:
                    st["budgets"]["max_week_pct"] = lim["week_ceiling_pct"]
            elif any(v is not None for v in lim.values()):
                bad.append("%s quota ceilings are not enforceable (no readable meter)" % prov)
        ids = [t["id"] for t in st["tasks"]]
        for t in st["tasks"]:
            for d in t.get("depends_on") or []:
                if d not in ids[:ids.index(t["id"])]:
                    bad.append("task %s depends_on %s which is not an earlier task" % (t["id"], d))
        return bad

    def launches_left(self):
        cap = self.st["budgets"].get("max_worker_launches")
        used = sum(len(t["rounds"]) for t in self.st["tasks"])
        return None if cap is None else int(cap) - used

    def active_left(self):
        cap = self.st["budgets"].get("max_run_active_seconds")
        if cap is None:
            return None
        used = sum((r.get("seconds") or 0) for t in self.st["tasks"] for r in t["rounds"])
        return int(cap) - used

    def deps_ok(self, task):
        done = {t["id"] for t in self.st["tasks"] if t["status"] == "completed"}
        return [d for d in (task.get("depends_on") or []) if d not in done]

    def write_report(self):
        st = self.st
        lines = [f"# Dispatch batch {st['batch']} ({time.strftime('%Y-%m-%d %H:%M')})", "",
                 "| task | status | plans | repairs | reviews | rounds | merged | reason |", "|---|---|---|---|---|---|---|---|"]
        for t in st["tasks"]:
            lines.append(f"| {t['id']} {t.get('title', '')} | {t['status']} | {t['plans']} | {t['repairs']} | {t['reviews']} | "
                         f"{len(t['rounds'])} | {(t.get('merged') or '')[:10]} | {t.get('reason') or ''} |")
        lines += ["", "## Rounds", "", "| task | n | step | seat | status | model verified | observed | s | $ | outcome |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        for t in st["tasks"]:
            for r in t["rounds"]:
                lines.append(f"| {t['id']} | {r['n']} | {r['step']} | {r['seat']} | {r['status']} | {r.get('model_verified')} | "
                             f"{','.join(r.get('observed_models') or [])} | {r.get('seconds') or ''} | {r.get('cost_usd') or ''} | "
                             f"{str(r.get('outcome') or '')[:80]} |")
        path = self.rounds_dir / "report.md"
        self.rounds_dir.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        st["report"] = str(path)


# ── CLI ─────────────────────────────────────────────────────────────
def _is_runner(b, pid):
    """Is `pid` still one of this batch's runners? A pid left in the state by an orchestrator that died mid-round
    may belong to anyone by now."""
    try:
        argv = psutil.Process(pid).cmdline()
    except psutil.Error:
        return False
    return any(a.startswith(str(b.rounds_dir) + os.sep) for a in argv)          # its --brief/--out are this batch's rounds


def _pause(path, now):
    b = Batch(path)
    b.control_path.write_text(json.dumps({"pause": True, "now": bool(now), "at": time.time()}), encoding="utf-8")
    if now:
        pid = (b.st.get("lock") or {}).get("runner_pid")
        if pid and _is_runner(b, pid):
            from panes.dispatch import kill_tree
            class _P: pass
            p = _P(); p.pid = pid
            left = kill_tree(p)
            print("runner tree killed" + (f"; survivors {left}" if left else ""))
    print("pause requested" + (" now" if now else " after the current round"))
    return 0


def _start(path, launch=True):
    """Validate, link the coordinator pane, then run detached. Nothing launches on a bad manifest."""
    b = Batch(path)
    if b.st["status"] != "queued":
        print(f"batch is {b.st['status']}; use resume/answer"); return 2
    key = os.environ.get("WB_AGENT_KEY")
    if key and not (b.st.get("notify") or {}).get("key"):
        b.st["notify"] = {"key": key, "project": os.environ.get("WB_PROJECT") or "workspace"}
    problems = b.validate()
    if problems:
        print("manifest rejected: " + "; ".join(problems)); return 2
    b.save()
    return _resume(path, launch)


def _answer(path, task_id, text, launch=True):
    """Queue the owner's answer; apply it only while holding the ownership lock.

    A live coordinator (another task still building) consumes the sidecar between tasks;
    otherwise this process applies it under the lock and, unless the owner paused, runs detached."""
    b = Batch(path)
    task = next((t for t in b.st["tasks"] if t["id"] == task_id), None)
    if task is None or task["status"] != "asking":
        print(f"task {task_id} is not waiting for an answer"); return 2
    if not text.strip():
        print("empty answer"); return 2
    b.queue_answer(task_id, text.strip())
    owner = b.acquire()
    deadline = time.time() + 3
    while owner is not None and time.time() < deadline:   # the coordinator may be exiting right now
        time.sleep(0.2)
        owner = b.acquire()
    if owner is not None:
        print(f"answer queued; the running orchestrator (pid {owner}) applies it after the current round")
        return 0
    try:
        b.load()
        b.apply_answers()
        b.save()
    finally:
        b.release()
    if b.reload_control().get("pause"):
        print("answer recorded; the batch stays paused until `resume`"); return 0
    if not launch:
        return 0
    return _launch(b)


def _launch(b):
    subprocess.Popen([sys.executable, __file__, "run", str(b.path)], cwd=str(WS),
                     creationflags=NO_WINDOW | DETACHED, start_new_session=(os.name != "nt"),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("orchestrator started detached")
    return 0


def _resume(path, launch=True):
    b = Batch(path)
    try:
        b.control_path.unlink()
    except OSError:
        pass
    if b.st["status"] in ("paused", "held", "waiting"):
        b.st["status"] = "queued"
    b.save()
    if not launch:
        return 0
    return _launch(b)


def _status(path):
    b = Batch(path)
    st = b.st
    lock = st.get("lock") or {}
    alive = bool(lock.get("pid")) and psutil.pid_exists(lock["pid"])
    print(f"batch {st['batch']}: {st['status']}" + (f" ({st['reason']})" if st.get("reason") else "")
          + (f" orchestrator pid {lock['pid']} alive" if alive else ""))
    if st.get("resume_at"):
        print("resume at", time.strftime("%Y-%m-%d %H:%M", time.localtime(st["resume_at"])))
    for t in st["tasks"]:
        last = t["rounds"][-1] if t["rounds"] else {}
        print(f"  {t['id']:<10} {t['status']:<10} step={t['step']:<9} plans={t['plans']} repairs={t['repairs']} "
              f"rounds={len(t['rounds'])} last={last.get('step', '-')}/{last.get('status', '-')} "
              f"{(t.get('merged') or '')[:10]} {t.get('reason') or ''}")
        if t["status"] == "asking":
            print(f"    QUESTION for the user: {t['question']['question']}  options={t['question'].get('options')}")
    if b.answers_path.exists():
        print("  answers queued for the coordinator:", b.answers_path)
    for line in (st.get("log") or [])[-5:]:
        print("  " + line)
    return 0


def main(argv):
    if len(argv) < 2:
        print(__doc__); return 2
    op, path = argv[0], argv[1]
    if op == "run":
        import noconsole; noconsole.install()
        return Batch(path).run()
    if op == "pause":
        return _pause(path, "--now" in argv)
    if op == "resume":
        return _resume(path)
    if op == "start":
        return _start(path)
    if op == "answer" and len(argv) >= 4:
        return _answer(path, argv[2], " ".join(argv[3:]))
    if op == "status":
        return _status(path)
    print(__doc__); return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
