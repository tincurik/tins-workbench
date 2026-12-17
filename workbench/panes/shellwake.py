"""Wake an agent when a background job it left running ends, report() or not.

auto-wake wakes a session when a run that calls report() ends, and the CLI
starts a turn of its own when one of its run_in_background tasks ends. Neither
sees a job the agent detached (`&`, nohup, Start-Process, a detached Popen).
Its shell exits, and on Windows the job keeps the dead shell's pid as its
parent, so no live ancestry leads back to the CLI. The job still carries the
session id its CLI put in its environment, and that is what this module
matches on (IDS: Claude's, Codex's thread, agy's conversation). A process with
no provider id at all matches on the pane key the Workbench gives Codex and agy
at spawn (spawn_env), which their children inherit.

While a session is idle, a process with its id whose live ancestry does not
reach the session's own process (the CLI's tool shells, its MCP servers) is a
job. Jobs found in the same idle stretch are one batch. When the last job of a
batch ends, the session gets one completion through the outbox. A job shorter
than AGE, a job that reported to a run card (auto-wake mails that one), and a
closed session get none. A job whose run card went to another session or to
none (an agy job, if agy never hands its id down) is named with the run's
outcome and reason instead of "exit code unknown".

Exit codes (burn 2026-10-19, wake-exit-codes): the Workbench cannot wait on a
process it did not start, so a plain `&` job ends "exit code unknown". A job
started with `workbench/bg.py` leaves an exit file in EXITS that the wake quotes.
A Slurm batch job (`.../slurmd/jobN/slurm_script`, the agent's environment
propagated by sbatch) is dropped when gpuq reports job N to this session (its
run wake already says how it ended), else named with scontrol's state and exit
code (slurmctld keeps a finished job for MinJobAge, 1 h on the server).

The same sweep mails "still open: <run>" once per attempt when a session has
been idle OPEN_AFTER seconds and its own run was only ever reported by
one-liners that are gone: nothing will ever close it but the agent.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from ._live import keep

# Where a session's id sits in its children's environment. Claude's CLI and
# codex (0.154: every tool shell, measured) set theirs; agy's binary formats
# ANTIGRAVITY_CONVERSATION_ID=%s for commands, not yet seen in a tool shell.
IDS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID")
KEY = "WB_AGENT_KEY"
SCRATCH = "WB_SCRATCH_TOKEN"     # a scratch server's own processes carry its token; a twin fixture's carry another
AGE = float(os.environ.get("WB_SHELL_WAKE_AGE") or 120)
OPEN_AFTER = float(os.environ.get("WB_OPEN_RUN_AFTER") or 30)
HOLD_MAX = 6 * 3600       # s: a forgotten server stops holding its session from the reaper
# A job started with workbench/bg.py is a deliberate wait whose end someone must read: hold its session longer.
# 30-10: the PRC results watch (started 18:17 to run until 17:00 next day) stopped holding at 00:17, the reaper stopped
# the pane at 00:17:48, and its 09:51 exit fell on a pane that could not wake: a notice nobody read for six hours.
BG_HOLD_MAX = 48 * 3600
BG_RUNNER = re.compile(r"\bbg\.py\b.*\s--runner\b")


def _hold_max(job):
    return BG_HOLD_MAX if BG_RUNNER.search(job.get("cmd") or "") else HOLD_MAX
# Exit files written by workbench/bg.py (EXITS there); read files go, unread ones after EXIT_KEEP.
EXITS = Path(os.environ.get("WB_SHELL_EXITS") or Path.home() / ".claude/workbench-agent/shell-exits")
EXIT_KEEP = 3 * 86400     # s; bg.py's default logs in the same directory are kept LOG_KEEP
LOG_KEEP = 14 * 86400
SLURM_SCRIPT = re.compile(r"/slurmd/job0*(\d+)/slurm_script\b")
GPUQ_JOBS = Path(os.environ.get("GPUQ_HOME") or Path.home() / ".local/state/gpuq") / "jobs"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_CARDS = keep(globals(), "_CARDS", dict)  # journal path -> ((inode, mtime_ns, size), [(card, current)]): see _cards
_PROCS = keep(globals(), "_PROCS", dict)  # (pid, birth) -> (name, {var: id}, command line)
_JOBS = keep(globals(), "_JOBS", dict)    # session key -> {root (pid, birth): job}
_IDLE = keep(globals(), "_IDLE", dict)    # session key -> [turns, idle since, open runs checked]
# Session ids with a counted job alive: the reaper keeps them, as for RUNNING.
LIVE = keep(globals(), "LIVE", frozenset)


def spawn_env(session, own):
    """Environment additions for a Codex app-server or agy: the pane key, which
    its children keep, and the other providers' ids blanked. A server started
    from an agent's shell inherits that agent's id; every job of this session
    would carry it too and wake that agent. `own`: the variable this CLI sets."""
    env = {var: "" for var in IDS if var != own}
    env.update({KEY: session.key, "WB_AGENT_TITLE": (session.name or session.title or "")[:80]})
    try:
        from . import delegation        # where workbench/delegate.py finds this server
        env.update(delegation.spawn_env(session))
    except Exception:
        pass
    return env


def _ours(ids, session):
    """A process is the session's when it carries its id; one that carries no
    provider id is the session's whose pane key it carries."""
    # A scratch server sees only its own: a test copy rebuilt in place runs two fixtures whose fake workers share their keys (tools/testcopy.py, 06-11)
    if os.environ.get(SCRATCH) and ids.get(SCRATCH) != os.environ[SCRATCH]:
        return False
    named = [ids[var] for var in IDS if ids.get(var)]
    return session.sid in named if named else bool(session.key) and ids.get(KEY) == session.key


def _info(pid, birth):
    """(name, {variable: id}, command line) of one process, read once per life."""
    key = (pid, birth)
    if key not in _PROCS:
        name = cmd = ""
        ids = {}
        try:
            import psutil
            p = psutil.Process(pid)
            if p.create_time() == birth:
                name = p.name().lower().removesuffix(".exe")
                try:
                    env = p.environ()
                    ids = {var: env[var] for var in IDS + (KEY, SCRATCH) if env.get(var)}
                except psutil.Error:
                    pass          # denied: never proof that it is ours
                try:
                    cmd = subprocess.list2cmdline(p.cmdline())
                except psutil.Error:
                    cmd = name
        except Exception:
            pass
        _PROCS[key] = (name, ids, cmd)
    return _PROCS[key]


def _excluded(name, cmd, progress):
    line = cmd.replace("\\", "/").lower()
    return (not name or name in progress._SHELLS or name in progress._HOSTS
            or name in progress._HELPERS or any(m in line for m in progress._HELPER_MARKS)
            or progress._is_server([cmd]))


def _chain(pid, birth, table):
    """Live ancestors of a process, nearest first. A parent born after its
    child is a reused pid: the chain ends there, as at a dead one."""
    out = []
    for _ in range(64):
        ppid = table.get(pid, (None, None))[0]
        parent = table.get(ppid)
        if ppid is None or parent is None or parent[1] > birth or ppid == pid:
            return out
        pid, birth = ppid, parent[1]
        out.append((pid, birth))
    return out


_BOOT_TICKS = None   # Linux (btime, SC_CLK_TCK), read once for _member_alive


def _member_alive(pid, birth):
    """Is (pid, birth) still alive right now, without waiting for progress._process_table()'s 5 s cache to expire?"""
    global _BOOT_TICKS
    if os.name != "nt" and os.path.exists("/proc/self/stat"):
        try:
            if _BOOT_TICKS is None:
                ticks = os.sysconf("SC_CLK_TCK")
                with open("/proc/stat", "rb") as f:
                    boot = next(float(line.split()[1]) for line in f if line.startswith(b"btime"))
                _BOOT_TICKS = (boot, ticks)
            fd = os.open(f"/proc/{pid}/stat", os.O_RDONLY)
            try:
                data = os.read(fd, 4096)
            finally:
                os.close(fd)
            fields = data[data.rfind(b")") + 2:].split(None, 20)
            if len(fields) < 20 or fields[0] == b"Z":
                return False
            boot, ticks = _BOOT_TICKS
            return abs((float(fields[19]) / ticks + boot) - birth) < 0.05
        except OSError:
            return False
        except Exception:
            pass
    try:
        import psutil
        p = psutil.Process(pid)
        if os.name != "nt" and p.status() == psutil.STATUS_ZOMBIE:
            return False
        return abs(p.create_time() - birth) < 0.05
    except Exception:
        return False


def _discover(session, table, progress, now, live_check=False):
    proc = getattr(session, "proc", None)
    if proc is None:
        root = None           # a local pane: no CLI between turns; its turn's own tools die with the turn
    elif proc.pid not in table:
        return                # too new for the cached table: its MCP servers would count
    else:
        root = (proc.pid, table[proc.pid][1])
    jobs = _JOBS.setdefault(session.key, {})
    members = {m: r for r, j in jobs.items() for m in j["members"]}
    for pid, (_ppid, birth) in table.items():
        if (pid, birth) in members or (pid, birth) == root:
            continue          # the root: a CLI spawned directly carries the pane key too
        name, ids, cmd = _info(pid, birth)
        if not _ours(ids, session) or _excluded(name, cmd, progress):
            continue
        chain = _chain(pid, birth, table)
        if root in chain:
            continue          # a tool shell, a run_in_background task or an MCP server
        top = (pid, birth)
        for anc in chain:     # the job is its topmost counted ancestor
            if anc in members:
                top = members[anc]
                break
            a_name, a_ids, a_cmd = _info(*anc)
            if _ours(a_ids, session) and not _excluded(a_name, a_cmd, progress):
                top = anc
        job = jobs.get(top)
        if job is None:
            if session.busy or (live_check and not _member_alive(*top)):
                continue      # a job is what is left running when a turn ends
            job = jobs[top] = {"cmd": _info(*top)[2] or name, "born": top[1],
                               "batch": session.turns, "members": {top}, "ended": None}
        job["members"].add((pid, birth))
        members[(pid, birth)] = top


CARDS_MEMO_S = 5.0
_CARDS_MEMO = keep(globals(), "_CARDS_MEMO", dict)   # directory -> (monotonic time, [(card, current)])


def _cards(directory):
    """_cards_walk, read at most once per CARDS_MEMO_S per directory. 20-11 (bottleneck doctor): the lease sweep calls this once per
    worker row, and each call still stat'ed all ~4 900 journals: a server sample found the sweep thread in that walk in 738 of
    1067 passes (31 % of a core). One reading serves the whole sweep."""
    key, now = str(Path(directory)), time.monotonic()
    got = _CARDS_MEMO.get(key)
    if got is None or now - got[0] >= CARDS_MEMO_S:
        got = _CARDS_MEMO[key] = (now, list(_cards_walk(directory)))
    return iter(got[1])


def _cards_walk(directory):
    """Every attempt card in the journals, with whether it is current. A journal is parsed again only when its inode, size or mtime changed: the lease sweep asks once per
    worker row, and re-reading all 4 800 journals (25 MB) each time was ~180 000 file reads a minute, the server's biggest CPU user on 19-11. Callers only read the cards."""
    seen = set()
    for path in Path(directory).glob("*.json"):
        key = str(path)
        try:
            st = path.stat()
            got = _CARDS.get(key)
            if got is None or got[0] != (st.st_ino, st.st_mtime_ns, st.st_size):
                state = json.loads(path.read_text(encoding="utf-8"))
                got = ((st.st_ino, st.st_mtime_ns, st.st_size),
                       [(card, state.get("current") == attempt) for attempt, card in state.get("attempts", {}).items() if isinstance(card, dict)])
                _CARDS[key] = got
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        seen.add(key)
        yield from got[1]
    for key in [k for k in list(_CARDS) if k.startswith(str(Path(directory)) + os.sep) and k not in seen]:
        _CARDS.pop(key, None)        # a journal gone (pruned): its cards go too


def _reporters(card):
    out = {(card.get("pid"), card.get("process_started"))}
    out.update(tuple(x[:2]) for x in card.get("reporters") or () if isinstance(x, list) and len(x) >= 2)
    return out


def _age(seconds):
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}h {m}m" if h else f"{m}m {s}s" if m else f"{s}s"


def _exits():
    """Exit records bg.py left, each with its file; stale files and old default logs pruned."""
    out = []
    now = time.time()
    try:
        files = list(EXITS.iterdir())
    except OSError:
        return out
    for path in files:
        try:
            age = now - path.stat().st_mtime
            if (path.suffix == ".json" and age > EXIT_KEEP) or (path.suffix == ".log" and age > LOG_KEEP):
                path.unlink()
            elif path.suffix == ".json":
                rec = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(rec, dict) and isinstance(rec.get("code"), int) and not isinstance(rec.get("code"), bool):
                    out.append((path, rec))
        except (OSError, ValueError):
            continue
    return out


def _exit_of(job, exits):
    """The exit record whose runner or command is one of the job's processes."""
    for path, rec in exits:
        child = rec.get("child")
        for pair in ([rec.get("pid"), rec.get("birth")], child if isinstance(child, (list, tuple)) else [None, None]):
            pid, birth = (list(pair) + [None, None])[:2]
            if birth is not None and (isinstance(birth, bool) or not isinstance(birth, (int, float))):
                continue
            if any(pid == m[0] and (birth is None or abs(birth - m[1]) < 0.01) for m in job["members"]):
                return path, rec
    return None


def _scontrol(jobid):
    """slurmctld's fields for a job it still remembers, or None."""
    if not shutil.which("scontrol"):
        return None
    try:
        r = subprocess.run(["scontrol", "show", "job", "-o", str(jobid)], capture_output=True, text=True,
                           timeout=5, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None
    f = dict(re.findall(r"(\w+)=(\S*)", r.stdout)) if r.returncode == 0 else {}
    return f if f.get("JobState") else None


def _gpuq_sid(jobid, cards):
    """The session gpuq reports Slurm job `jobid` to, from its run card or its own record."""
    for card, _current in cards:
        if card.get("run") == f"gpuq-{jobid}":
            return card.get("sid") or ""
    try:
        return json.loads((GPUQ_JOBS / f"{jobid}.json").read_text(encoding="utf-8")).get("sid")
    except (OSError, ValueError, AttributeError):
        return None


def _slurm_outcome(f):
    """tools/gpuq/gpuq.py outcome_of, short: (outcome, words)."""
    state, code = f.get("JobState", ""), f.get("ExitCode", "")
    words = f"Slurm job {f.get('JobId')} {state}, exit code {code or '?'}"
    if state == "COMPLETED":
        return ("success" if code in ("0:0", "") else "failure"), words
    return {"CANCELLED": "cancelled"}.get(state, "failure"), words


def _how(job):
    """(outcome, words) for how a job ended: its run's outcome, its exit file, Slurm, else unknown."""
    card, rec, slurm = job.get("card"), job.get("exit"), job.get("slurm")
    if card and card.get("outcome"):
        reason = str(card.get("reason") or "").strip()
        return card["outcome"], (f"ended: {card['outcome']}" + (f" ({reason[:200]})" if reason else "")
                                 + f", run {card.get('run')}")
    if rec:
        how = f"exit {rec['code']}" + (f", signal {rec['signal']}" if rec.get("signal") else "")
        if rec.get("stopped_by"):
            return "cancelled", f"stopped ({rec['stopped_by']}, {how})"
        return ("success", f"ended: {how}") if rec["code"] == 0 else ("failure", f"failed: {how}")
    if slurm:
        outcome, words = _slurm_outcome(slurm)
        return outcome, ("ended: " if outcome == "success" else "failed: " if outcome == "failure"
                         else "stopped: ") + words
    return "unknown", "ended (exit code unknown)"


def _ended(job):
    """How a job ended, in words."""
    return _how(job)[1]


def _cmd(job, width):
    rec = job.get("exit")
    text = str(rec["cmd"] if rec and rec.get("cmd") else job["cmd"])[:width]
    return text + (f" (log {rec['log']})" if rec and rec.get("log") else "")


def _summary(jobs):
    jobs = sorted(jobs, key=lambda j: j["born"])
    if len(jobs) == 1:
        j = jobs[0]
        head = f"Background job {_ended(j)} after {_age(j['ended'] - j['born'])}: {_cmd(j, 300)}"
    else:
        head = f"{len(jobs)} background jobs ended:\n" + "\n".join(
            f"- {_ended(j)} after {_age(j['ended'] - j['born'])}: {_cmd(j, 160)}" for j in jobs[:12])
    if any(_how(j)[0] == "unknown" for j in jobs):
        head += ("\nThe Workbench cannot see a plain detached job's exit code; check its output or log."
                 " `python workbench/bg.py -- <command>` starts one whose wake carries it.")
    return head


def _newest(cards):
    """The card that says most about how a job ended: one with an outcome, newest."""
    return max(cards, key=lambda c: (bool(c.get("outcome")), c.get("updated") or 0), default=None)


def _mail_jobs(session, store, cards, now):
    jobs = _JOBS.get(session.key, {})
    # A card with this session's sid is auto-wake's to mail. One with another
    # sid or none goes elsewhere or nowhere: the job's wake quotes it.
    reported, runs = set(), {}
    for card, _current in cards:
        if card.get("sid") == session.sid:
            reported |= _reporters(card)
            continue
        for r in _reporters(card):
            runs.setdefault(r, []).append(card)
    for batch in sorted({j["batch"] for j in jobs.values()}):
        group = {r: j for r, j in jobs.items() if j["batch"] == batch}
        if any(j["ended"] is None for j in group.values()):
            continue
        counted = []
        for j in group.values():
            if j["ended"] - j["born"] < AGE or j["members"] & reported:
                continue
            slurm = SLURM_SCRIPT.search(j["cmd"].replace("\\", "/"))
            if slurm and _gpuq_sid(slurm.group(1), cards) == session.sid:
                continue      # gpuq's run wake for this job reaches the session already
            j["slurm_id"] = slurm and slurm.group(1)
            counted.append(j)
        if not counted:
            for r in group:
                del jobs[r]
            continue
        exits = _exits()
        for j in counted:
            j["card"] = _newest([c for m in j["members"] for c in runs.get(m, ())])
            j["exit"] = j["slurm"] = None
            if not (j["card"] or {}).get("outcome"):
                found = _exit_of(j, exits)
                j["exit_file"], j["exit"] = found or (None, None)
                if not found and j["slurm_id"]:
                    j["slurm"] = _scontrol(j["slurm_id"])
        outcomes = {_how(j)[0] for j in counted}
        outcome = outcomes.pop() if len(outcomes) == 1 else "failure" if "failure" in outcomes else "unknown"
        first = min(counted, key=lambda j: j["born"])
        root = min(r for r, j in group.items() if j is first)
        store.enqueue(project=session.pid, parent_key=session.key, parent_sid=session.sid,
                      attempt_id=f"shell-{root[0]}-{int(root[1] * 1000)}", source=f"shell:{root[0]}",
                      outcome=outcome if outcome in ("success", "failure", "cancelled") else "unknown",
                      summary=_summary(counted))
        for r in group:                       # forgotten once the outbox took it: a busy outbox raises, the next sweep mails it
            del jobs[r]
        for j in counted:
            if j.get("exit_file"):
                try:
                    j["exit_file"].unlink()
                except OSError:
                    pass


def _mail_open(session, store, cards, alive):
    """A run reported only by one-liners that are all gone stays open while
    the session lives (run-liveness): say so once per attempt."""
    for card, current in cards:
        if (card.get("sid") != session.sid or card.get("finished") or not current
                or not card.get("one_liners_only") or not card.get("attempt_id") or not card.get("run")):
            continue
        if _reporters(card) & alive:
            continue
        done, total = card.get("done"), card.get("total")
        last = card.get("updated")
        summary = f"still open: {card.get('run')}"
        if card.get("title"):
            summary += f" ({card['title']}"
            summary += f", {done}/{total})" if total else ")"
        if isinstance(last, (int, float)):
            summary += ", last report " + time.strftime("%H:%M:%S", time.localtime(last))
        summary += ("\nOnly one-liners reported it and none is running, so nothing but you"
                    " will close it. Send report(..., outcome=...) when it is done.")
        identity = [session.pid, session.sid, "open", card["run"], card["attempt_id"]]
        try:
            store.enqueue(project=session.pid, parent_key=session.key, parent_sid=session.sid,
                          attempt_id="open:" + card["attempt_id"], source="open:" + card["run"],
                          outcome="unknown", summary=summary,
                          event_id=hashlib.sha256(json.dumps(identity).encode()).hexdigest())
        except ValueError:
            pass              # mailed before, with an older last-report time


LEFT_SKIP = {"sleep", "tail", "head", "tee", "cat"}   # the waits and pipes around a job, not the job
NOT_WORK = ("_agent/headed_shim.py", "crashpad_handler", "@anthropic-ai/claude-code")   # a pane's wrapper round its CLI, a browser's crash helper that outlives it, the CLI's own version check. The wrapper is on top of every job under the CLI: counted, it hides them (the shadow run of 05-11)


def _cgroup(pid):
    """The cgroup line(s) of a process ('' where there is no /proc, or it is gone or denied)."""
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def left_jobs(session, status_dir=None):
    """What a session that just ended its turn still has running (burn 2026-10-19 retro row 7: a worker reported done
    with its probe still going). Its processes other than the CLI, tool shells and helpers, one per topmost one:
    a run_in_background task under the CLI and a detached job (matched by the session id it carries, as in `_discover`)
    alike. Then its report() runs that are open with a process alive. Each with its identity, for what must tell one job
    from the next (panes/leases.py, mate._job_since): `id` is `p<pid>:<birth>` or `run:<run id>`. `shell` is the shell
    that holds it, so the wait between two steps of a script is not read as its end. Never raises."""
    out = []
    try:
        from dashboard import progress
        table = progress._process_table()
        proc = getattr(session, "proc", None)
        root = (proc.pid, table[proc.pid][1]) if proc is not None and proc.pid in table else None
        # Under a host (panes/agenthost.Proxy) .pid is the host's and the CLI is its child, `cli_pid`: neither is a job
        cli = getattr(proc, "cli_pid", None)
        hosted = root is not None and "agenthost.py" in _info(*root)[2]
        found = {}
        for pid, (ppid, birth) in table.items():
            if (pid, birth) == root or pid == cli or (hosted and ppid == root[0]):
                continue
            chain = _chain(pid, birth, table)
            name, ids, cmd = _info(pid, birth)
            if (not (_ours(ids, session) or (root is not None and root in chain))
                    or _excluded(name, cmd, progress) or name in LEFT_SKIP or any(x in cmd.replace("\\", "/") for x in NOT_WORK) or "/podman-pause-" in _cgroup(pid)):
                continue
            found[(pid, birth)] = (chain, cmd or name)
        tops = sorted((k for k, (chain, _) in found.items() if not any(a in found for a in chain)), key=lambda k: k[1])
        for k in tops:
            chain, cmd = found[k]
            shell = None
            for anc in chain:                            # the topmost of the session's own shells between the job and the CLI
                if anc == root or anc[0] == cli:
                    break
                if (hosted and table.get(anc[0], (None,))[0] == root[0]) or not (_ours(_info(*anc)[1], session) or (root is not None and root in chain)):
                    continue
                shell = anc
            slurm = SLURM_SCRIPT.search(cmd)
            out.append({"id": f"p{k[0]}:{k[1]}", "pid": k[0], "birth": k[1], "line": cmd, "cmd": cmd,
                        "shell": list(shell) if shell else None, "slurm": slurm.group(1) if slurm else None})
        for card, current in _cards(Path(status_dir or progress.STATUS_DIR) / ".attempts"):
            if card.get("sid") != session.sid or card.get("finished") or not current:
                continue
            if progress.liveness(card) != "alive":
                continue
            done, total = card.get("done"), card.get("total")
            line = f"run {card.get('run')}"
            if card.get("title"):
                line += f" ({card['title']}" + (f", {done}/{total})" if total else ")")
            out.append({"id": f"run:{card.get('run')}", "run": card.get("run"), "line": line, "cmd": line, "born": card.get("started")})
    except Exception:
        pass
    return out


def left_running(session, status_dir=None):
    """The same, one line per job: what the worker and the front pane read."""
    return [j["line"] for j in left_jobs(session, status_dir)]


def sweep(store, sessions, now=None, status_dir=None):
    """One pass over every session; called from the outbox tick."""
    global LIVE
    from dashboard import progress
    now = time.time() if now is None else now
    sessions = [s for s in sessions if not s.retired and s.sid]
    keys = {s.key for s in sessions}
    for key in [k for k in _JOBS if k not in keys]:
        del _JOBS[key]        # closed: its jobs never wake anyone
    for key in [k for k in _IDLE if k not in keys]:
        del _IDLE[key]
    table = progress._process_table()
    # Live-probe tracked members only when `table` came from the real 5 s cache (not a unit test's synthetic mock).
    live_check = table is getattr(progress, "_table", (None, None))[1]
    for key in [k for k in list(_PROCS) if k[0] not in table or table[k[0]][1] != k[1]]:
        _PROCS.pop(key, None)
    alive = {(pid, birth) for pid, (_ppid, birth) in table.items()}
    cards, cards_fresh = None, False
    live = set()
    for s in sessions:
        proc = getattr(s, "proc", None)
        if (proc is not None and proc.poll() is None) or getattr(s, "wakes_without_process", False):
            _discover(s, table, progress, now, live_check=live_check)
            if s.busy:
                _IDLE.pop(s.key, None)
            elif _IDLE.get(s.key, [None])[0] != s.turns:
                _IDLE[s.key] = [s.turns, now, False]
        jobs = _JOBS.get(s.key, {})
        for job in jobs.values():
            if job["ended"] is None:
                present = job["members"] & alive
                if not present or (live_check and not any(_member_alive(p, b) for p, b in present)):
                    job["ended"] = now
                elif now - job["born"] < _hold_max(job):
                    live.add(s.sid)
        idle = _IDLE.get(s.key)
        due_open = bool(idle and not idle[2] and now - idle[1] >= OPEN_AFTER)
        ended_any = any(j["ended"] for j in jobs.values())
        if ended_any or due_open:
            cards_dir = Path(status_dir or progress.STATUS_DIR) / ".attempts"
            if ended_any and not cards_fresh:
                # Refresh past the 5 s _CARDS_MEMO when a job just ended so a final report(..., outcome=...) written right before exit is never missed.
                cards = list(_cards_walk(cards_dir))
                _CARDS_MEMO[str(cards_dir)] = (time.monotonic(), cards)
                cards_fresh = True
            elif cards is None:
                cards = list(_cards(cards_dir))
            _mail_jobs(s, store, cards, now)
            if due_open:
                idle[2] = True    # once per idle stretch; the event id makes it once per attempt
                _mail_open(s, store, cards, alive)
    LIVE = frozenset(live)
