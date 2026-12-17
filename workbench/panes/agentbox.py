"""Agents outside the server's memory box ("my whole workbench crashed and was unusable").

Until 02-11 the server and every agent shared fleet-workbench.service. At the box's limit the kernel stalled all of them in
reclaim, and systemd-oomd's kill took the unit, because the unit was one leaf cgroup. Now each agent runs in its own scope
under wbagents.slice: a sibling of app.slice, so a stall in one box does not reach the other, and oomd's candidates are the
single agents.

    wrap(argv, key)    systemd-run --user --scope ... -- argv. A scope execs its command: pid, pipes, cwd and environment are
                       the caller's. Returns argv unchanged when off, or when the slice could not be set up.
    wrap(.., front=True)  the owner's own panes (the front and local roles, panes/roles.py) go to wbfront.slice instead: no MemoryHigh,
                       so a worker's memory pressure never throttles or stalls them (12-11 18:55: a message to his front pane
                       sat 632 s while wbagents.slice was over its limit), capped at 12 G (6 G per pane, MemoryLow=0, no swap)
                       so one rogue command cannot OOM the host. Workers stay in wbagents.slice. memgate counts both slices, so the 24 GiB
                       where agents stop starting is unchanged. Takes effect when a pane's host is next started.

The slice's limits: swap 4 G, no MemoryHigh (crash audit 24-11 P0.4); its MemoryMax is fleetd's (P1.1). `set-property` writes them as a persistent
drop-in and needs no daemon-reload. No dash in the slice's name: a dash nests parent slices.

    popen(argv, key)   The same for a process with no host to report back: the Ask engine, a radar question, a briefing.
                       Waits for the exec; a scope that fails or hangs gets the plain command.
    stop_scopes(key)   Ends every scope of a key, with what its agent detached there (a worker's cancel, panes/_agent/children.py).
                       Unlike wrap and popen it runs whenever the scopes exist, so a test copy cannot leave one behind either.
    sweep()            Moves what started in the server's box into scopes of its own, as memqueue.tick runs: agent hosts with
                       their children, and detached jobs whose parent is gone (a library sweep, bg.py, a preview server). What
                       stays is the server and the children it still has. New pages go to the scope at once and the process
                       notices nothing. Pages it already has stay charged to the server's box until it frees them (kernel
                       cgroup-v2 doc, "Memory Ownership").
    ensure_sweeper()   A timer in app.slice that runs sweep every SWEEPER_EVERY seconds (box_sweep.py). A thread in a full box
                       cannot rescue it: its busctl starts in the stalled box (blind review, 02-11: 1 of 8 moved in 135 s). The
                       timer is started once while the box is healthy, and the server only sweeps from its own thread where
                       the timer cannot run. It does not make the box less full: see the charging note above.

A process that started plainly because its scope failed (`popen`) is listed in a file for the next sweep, whoever its parent.

    sandbox_argv(argv, key, grant, worktree)   OPT-IN file and network sandbox for one job, from a frozen TurnGrant
                       (workbench/turn_grant.py): `srt` (domain allowlist; about 0.4 s to start, measured 08-12), else bwrap (no
                       allowlist, so an isolated grant gets no network). `wrap`/`popen` take it as sandbox={...}; with none they
                       behave as before. No agent host uses it yet.

On only in the live server, as the outbox loop (panes/agent.py), or with WB_AGENTBOX=1 (the pressure proof): unit tests,
scratch servers and burn twins make no scopes. WB_AGENTBOX=0 is off. A host that cannot do any of it spawns plainly.
Measured: test_agentbox.py, test/probe_agentbox_pressure.py.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

from ._live import keep
from .memgate import front_slice_name, slice_name

# Crash audit 24-11. P0.4: no MemoryHigh; MemoryMax kills a hog in seconds, a MemoryHigh under it parked agents in D state (20-11).
# P0.5: systemd-oomd kills the agent with the most reclaim when this slice's memory pressure stays over 40 % for 15 s; it
# watches this slice and the Slurm scope only (tools/gpuq/slurm-scope-oomd.conf), never the Workbench or the owner's desktop.
# P1.1: this slice is the fleet ceiling (agents, wbagents-jobs.slice, remote ssh); its MemoryMax has ONE writer, fleetd
# (tools/fleetd/broker.py: 30 G with the owner at the server, 38 G away); the 33 G drop-in set on 02-11 holds while fleetd is down.
LIMITS = ("MemoryHigh=infinity", "MemorySwapMax=4G",
          "ManagedOOMMemoryPressure=kill", "ManagedOOMMemoryPressureLimit=40%", "ManagedOOMMemoryPressureDurationSec=15s")
FRONT_LIMITS = ("MemoryHigh=infinity", "MemoryLow=0", "MemoryMax=12G", "MemorySwapMax=0")       # no throttle; hard stop fits 12+ panes, never swaps/OOMs host
BWRAP = "/usr/bin/bwrap"
RETRY_S = 60
SWEEP_LIMIT = 5                 # trees moved per queue tick
MOVE_TRIES = 3                  # one still here after this many accepted moves is left alone
SERVER_SCRIPTS = ("server.py", "handover.py", "scratch_server.py")     # a replacement server must be born in the unit, not in a scope
SWEEPER_EVERY = 10              # seconds between the timer's sweeps
SWEEPER_LIMIT = 50              # trees per timer run: a move from outside the box takes 0.01 s
SWEEPER_CHECK_S = 300           # how often the server makes sure the timer exists; a run reads the code anew each time
SWEEPER_SCRIPT = Path(__file__).resolve().parents[1] / "box_sweep.py"
MOVED_PREFIX = "fleet-moved-"
PROC, CGROUPS = Path("/proc"), Path("/sys/fs/cgroup")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_S = keep(globals(), "_S", dict)        # {"slice": name set up, "failed": when the set-up last failed}


def enabled():
    if not sys.platform.startswith("linux"):
        return False
    flag = os.environ.get("WB_AGENTBOX")
    if flag in ("0", "1"):
        return flag == "1"
    main = Path(getattr(sys.modules.get("__main__"), "__file__", "") or "")
    return main.name == "server.py" and main.resolve().parent == Path(__file__).resolve().parent.parent


def ensure_slice(front=False):
    """The slice exists with its limits. Once per process and slice; a failure is retried after RETRY_S."""
    name, tag = (front_slice_name(), "front") if front else (slice_name(), "")
    if _S.get(tag + "slice") == name:
        return True
    if time.time() - _S.get(tag + "failed", 0) < RETRY_S:
        return False
    try:
        limits = FRONT_LIMITS if front else (os.environ.get("WB_AGENTBOX_LIMITS", "").split() or LIMITS)     # the proof's small box
        r = subprocess.run(["systemctl", "--user", "set-property", name, *limits], capture_output=True, timeout=5,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        ok = r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if ok:
        _S[tag + "slice"] = name
    else:
        _S[tag + "failed"] = time.time()
    return ok


def is_front_key(key):
    """A host key of one of the owner's own panes: not a delegated worker, a round-table seat or a radar ask. An unreadable registry
    counts as a worker here (the capped slice is what every pane had until now), the reverse of roles.of_session."""
    try:
        from . import delegation
        from .roles import ASK_PREFIX
        k = str(key)
        return not (k.startswith("discuss-") or k.startswith(ASK_PREFIX) or delegation.is_worker(k))
    except Exception:
        return False


def unit_name(key, hid=None):
    """Random part: an earlier scope of this key may linger while a background child of its agent still runs."""
    clean = re.sub(r"[^A-Za-z0-9_-]", "-", str(key))[:60]
    return f"fleet-agent-{clean}-{hid or os.urandom(6).hex()}"


TMP_ROOT = Path(os.environ.get("WB_AGENT_TMP_ROOT") or "/var/tmp/wbagents-tmp")


def agent_tmp(key):
    """An agent's TMPDIR, on disk (crash audit 24-11 P2.5: agents had none, so their temp files filled /tmp, the 6 GB RAM disk
    every agent and the owner's desktop share). One folder per agent key, reused by its next start."""
    d = TMP_ROOT / re.sub(r"[^A-Za-z0-9_-]", "-", str(key))[:60]
    try:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return d
    except OSError:
        return None


def srt_tools():
    """(srt, ripgrep) when srt can run here, else None. $WB_SRT_HOME holds the local install; WB_SRT=0 forces bwrap."""
    if os.environ.get("WB_SRT") == "0":
        return None
    home = Path(os.environ.get("WB_SRT_HOME") or Path.home() / ".local/share/workbench/srt")
    srt = next((str(p) for p in (home / "node_modules/.bin/srt",) if p.exists()), None) or shutil.which("srt")
    rg = shutil.which("rg") or next((str(p) for p in (home / "rg/usr/bin/rg",) if p.exists()), None)
    return (srt, rg) if srt and rg and all(shutil.which(x) for x in ("node", "socat", "bwrap")) else None


def bwrap_argv(argv, profile, cwd, no_net):
    """The profile's file rules as bwrap mounts. Parents are mounted before children, so the deeper rule wins."""
    fs = profile["filesystem"]
    mounts = {}
    for rule, how in (("allowRead", "--ro-bind"), ("allowWrite", "--bind"), ("denyWrite", "--ro-bind"), ("denyRead", "hide")):
        mounts.update({p: how for p in fs[rule]})
    out = [BWRAP, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--die-with-parent", "--new-session", "--unshare-pid",
           "--unshare-ipc", *(["--unshare-net"] if no_net else [])]
    for path, how in sorted(mounts.items(), key=lambda kv: len(Path(kv[0]).parts)):
        if not os.path.exists(path):
            continue
        if how != "hide":
            out += [how, path, path]
        else:
            out += ["--tmpfs", path] if os.path.isdir(path) else ["--ro-bind", "/dev/null", path]
    return [*out, "--chdir", str(cwd), "--", *argv]


def sandbox_argv(argv, key, grant, worktree, cwd=None, read=(), write=()):
    """`argv` inside the sandbox of `grant`. Raises when no sandbox can be built: a job that asked for one never runs without."""
    import turn_grant
    argv = [str(a) for a in argv]
    scratch = agent_tmp(key)
    if scratch is None:
        raise RuntimeError("sandbox: no scratch folder")
    profile = turn_grant.sandbox_profile(grant, worktree, scratch, read=read, write=write)
    isolated, tools = grant.transcripts_isolated, srt_tools()
    # an isolated job inherits nothing from the server's environment (tokens, agent sockets)
    env = (["env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", f"HOME={scratch}", "LANG=C.UTF-8", f"TMPDIR={scratch}"] if isolated
           else ["env", f"TMPDIR={scratch}"])
    if not tools:
        if not os.path.exists(BWRAP):
            raise RuntimeError("sandbox: neither srt nor bwrap is installed")
        return [*env, *bwrap_argv(argv, profile, cwd or worktree, no_net=isolated)]
    srt, rg = tools
    profile["ripgrep"] = {"command": rg}
    store = TMP_ROOT / "sandbox-profiles"                      # outside every job's writable space
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings = store / (scratch.name + ".json")
    settings.write_text(json.dumps(profile, indent=1), encoding="utf-8")
    return [*env, srt, "--settings", str(settings), "--", *argv]


def wrap(argv, key, hid=None, front=False, sandbox=None):
    argv = [str(a) for a in argv]
    if sandbox:
        argv = sandbox_argv(argv, key, **sandbox)
    if not enabled():
        return argv
    # a front pane whose own slice cannot be had falls back to the workers' slice, as every pane ran until now
    front = front and ensure_slice(True)
    if not (front or ensure_slice()):
        return argv
    tmp = agent_tmp(key)
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit", unit_name(key, hid),
            "--slice", front_slice_name() if front else slice_name(), "-p", "OOMPolicy=continue",
            *(("-p", "MemoryMax=6G") if front else ()), "--", *(["env", f"TMPDIR={tmp}"] if tmp else []), *argv]


def scopes_of(key):
    """The live scope units of this key's agent (unit_name above): the host's own, and older ones a background job keeps."""
    clean = re.sub(r"[^A-Za-z0-9_-]", "-", str(key))[:60]
    mine = re.compile(rf"fleet-agent-{re.escape(clean)}-[0-9a-f]{{12}}\.scope")
    try:
        r = subprocess.run(["systemctl", "--user", "list-units", "--type=scope", "--plain", "--no-legend", "fleet-agent-*"],
                           capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return []
    return [u for u in (line.split()[0] for line in r.stdout.splitlines() if line.strip()) if mine.fullmatch(u)]


def stop_scopes(key):
    """A stopped worker stays stopped (bug hunt F, 19-11): `delegate.py stop` killed the CLI tree, but a job the worker had
    detached with nohup lived on in its scope and ran its next step 5 min later (round.sh: social.py, then distil.py for 15 min
    on the server). Stopping the scope ends every process in it, a detached one too. --no-block: systemd sends SIGTERM now and
    SIGKILL after the stop timeout; the cancel does not wait for that. Returns the units it asked to stop."""
    if not sys.platform.startswith("linux"):
        return []
    units = scopes_of(key)
    if units:
        try:
            subprocess.run(["systemctl", "--user", "stop", "--no-block", *units], capture_output=True, timeout=10,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return []
    return units


def wrapped(argv):
    return bool(argv) and argv[0] == "systemd-run"


def popen(argv, key, patience=5.0, sandbox=None, **kw):
    """subprocess.Popen in the process's own scope. The plain command when the scope fails or hangs: a plain start beats none."""
    kw.pop("creationflags", None)
    if sandbox:                                    # before the scope, so the plain fallback below is sandboxed too
        argv = sandbox_argv(argv, key, **{"cwd": kw.get("cwd"), **sandbox})
    boxed = wrap(argv, key)
    proc = subprocess.Popen(boxed, creationflags=NO_WINDOW, **kw)
    if wrapped(boxed):
        if _execed(proc, patience):
            return proc
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                pipe.close()
        proc = subprocess.Popen([str(a) for a in argv], creationflags=NO_WINDOW, **kw)
    if enabled():
        _remember_plain(proc.pid, key)
    return proc


def _execed(proc, patience):
    """A scope execs its command, so `comm` stops saying systemd-run when the command runs. A zombie keeps its last name, so a
    command that ended at once counts as started and is not run twice. False: systemd-run failed, or hung and was killed."""
    end = time.monotonic() + patience
    while True:
        try:
            if (PROC / str(proc.pid) / "comm").read_text(encoding="utf-8").strip() != "systemd-run":
                return True
        except OSError:
            pass
        if proc.poll() is not None:
            return False
        if time.monotonic() > end:
            proc.kill()
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired: pass
            return False
        time.sleep(.005)


def _own_box():
    try:
        for line in (PROC / "self/cgroup").read_text(encoding="utf-8").splitlines():
            if line.startswith("0::"):
                return CGROUPS / line[3:].strip().lstrip("/")
    except OSError: pass
    return None


def _tasks(box):
    """{pid: (ppid, argv)} of the processes directly in this cgroup. One that ended while being read is left out."""
    out = {}
    try: pids = (box / "cgroup.procs").read_text(encoding="utf-8").split()
    except OSError: return out
    for pid in pids:
        try:
            stat = (PROC / pid / "stat").read_text(encoding="utf-8", errors="replace")
            argv = (PROC / pid / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
            out[int(pid)] = (int(stat.rsplit(")", 1)[1].split()[1]), argv)
        except (OSError, IndexError, ValueError):
            pass
    return out


def _roots(tasks, plain=()):
    """[(pid, key, front)] of the trees to move: agent hosts and plain starts ({pid: key}), whoever their parent is, then processes whose
    parent is outside this cgroup, which a detached job's is once its parent has gone. The server and its other children stay."""
    me = str(Path(__file__).resolve().with_name("agenthost.py"))
    hosts, jobs = [], []
    for pid, (ppid, a) in sorted(tasks.items()):
        # no argv: a zombie, or a process caught in exec, which may be the server. Run from outside, os.getpid() is not it.
        if pid == os.getpid() or not a[0] or any(Path(x).name in SERVER_SCRIPTS for x in a[1:3]):
            continue
        if pid in plain:
            hosts.append((pid, plain[pid], False))
        elif me in a and "serve" in a and "--key" in a[:-1]:
            key = a[a.index("--key") + 1]
            hosts.append((pid, key, is_front_key(key)))        # a front pane's host started plainly goes to its own slice
        elif ppid not in tasks:
            jobs.append((pid, "job", False))
    return hosts + jobs


def _tree(pid, tasks):
    """The host and its descendants that are in this cgroup. A child already in a scope of its own stays there."""
    tree, seen, visited = [], {pid}, {pid}
    while seen:
        tree.extend(sorted(seen))
        seen = {p for p, (ppid, _) in tasks.items() if ppid in seen and p not in visited}
        visited |= seen
    return tree


def _bus_env():
    """The user bus by its socket. A service's environment may not name it, and a scratch server's says "disabled:"."""
    run = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return dict(os.environ, DBUS_SESSION_BUS_ADDRESS=f"unix:path={run}/bus")


def _move(key, host, pids, front=False):
    """One transient scope around running processes, the supported way (a non-delegated unit refuses AttachProcessesToUnit). One
    dead pid fails the whole call, so it runs once more with the living. False: the bus refused it."""
    for attempt in (1, 2):
        unit = f"{MOVED_PREFIX}{re.sub(r'[^A-Za-z0-9_-]', '-', str(key))[:60]}-{host}-{os.urandom(3).hex()}.scope"
        argv = ["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail", "4",
                "PIDs", "au", str(len(pids)), *map(str, pids), "Slice", "s", front_slice_name() if front else slice_name(),
                "CollectMode", "s", "inactive-or-failed", "OOMPolicy", "s", "continue", "0"]
        try:
            ok = subprocess.run(argv, capture_output=True, timeout=5, stdin=subprocess.DEVNULL, env=_bus_env(),
                                creationflags=NO_WINDOW).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
        if ok:
            return True
        living = [p for p in pids if (PROC / str(p)).exists()]
        if not living:
            return True
        if len(living) == len(pids):
            return False
        pids = living
    return False


def _runtime(suffix):
    """A small file in the user's tmpfs, named for this slice's timer so a probe never reads the live one's."""
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}") / (sweeper_unit() + suffix)


def _remember_plain(pid, key):
    try:
        with open(_runtime(".plain"), "a", encoding="utf-8") as f:
            f.write(f"{pid} {re.sub(r'[^A-Za-z0-9_-]', '-', str(key))[:60]}\n")
    except OSError:
        pass


def _plain(tasks):
    """{pid: key} of plain starts still in this cgroup. One that has left it, or ended, drops off the list."""
    path, out = _runtime(".plain"), {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        pid, _, key = line.partition(" ")
        if pid.isdigit() and int(pid) in tasks:
            out[int(pid)] = key
    if len(out) < len(lines):
        try:
            path.write_text("".join(f"{p} {k}\n" for p, k in out.items()), encoding="utf-8")
        except OSError:
            pass
    return out


def sweep(limit=SWEEP_LIMIT, box=None):
    """What is still in `box`, by default this process's cgroup, moves out, at most `limit` trees per call. Returns how many moved. An
    agent that starts in a scope is never in this list, and neither are its jobs, so past the first minutes it is one read of a
    short file and no process starts."""
    if not enabled() or time.time() - _S.get("sweep_failed", 0) < RETRY_S:
        return 0
    box = box or _own_box()
    if box is None:
        return 0
    tasks = _tasks(box)
    tries = _S.setdefault("moves", {})
    for dead in [k for k in tries if k not in tasks]:
        tries.pop(dead, None)
    todo = [(host, key, front) for host, key, front in _roots(tasks, _plain(tasks)) if tries.get(host, 0) < MOVE_TRIES]
    if not todo:
        return 0
    todo = [t for t in todo if ensure_slice(t[2])]      # a slice that cannot be set up leaves its trees where they are
    if not todo:
        return 0
    moved = 0
    for host, key, front in todo[:limit]:
        if not _move(key, host, _tree(host, tasks), front):
            _S["sweep_failed"] = time.time()
            break
        tries[host] = tries.get(host, 0) + 1
        moved += 1
    return moved


def sweeper_unit():
    return slice_name().removesuffix(".slice") + "sweep"


def sweeper_argv(box):
    """The timer, run by the user manager in app.slice, a sibling of the server's unit with no limit of its own. Its name comes
    from the slice, so a probe's timer never meets the live one."""
    env = {"WB_AGENTBOX": "1", "WB_AGENTBOX_SLICE": slice_name(), "WB_AGENTBOX_LIMITS": os.environ.get("WB_AGENTBOX_LIMITS", "")}
    return ["systemd-run", "--user", "--quiet", "--unit", sweeper_unit(), "--slice", "app.slice", "--on-active=1",
            f"--on-unit-active={SWEEPER_EVERY}", "--timer-property=AccuracySec=1s", "-p", "LogLevelMax=warning",
            "--working-directory", str(SWEEPER_SCRIPT.parent), *(f"--setenv={k}={v}" for k, v in env.items() if v),
            "--", sys.executable, str(SWEEPER_SCRIPT), str(box)]


def ensure_sweeper():
    """True while the timer exists. Asked every SWEEPER_CHECK_S from the server's thread, which is why it starts while the box is
    healthy; a timer already there refuses the start, and that counts as running."""
    if not enabled():
        return False
    now = time.time()
    if now - _S.get("sweeper_at", 0) < SWEEPER_CHECK_S:
        return bool(_S.get("sweeper"))
    box, ok = _own_box(), False
    if box is not None:
        try:
            r = subprocess.run(sweeper_argv(box), capture_output=True, timeout=5, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            ok = r.returncode == 0 or b"already" in (r.stderr or b"")
        except (OSError, subprocess.SubprocessError):
            pass
    _S.update(sweeper=ok, sweeper_at=now if ok else now - SWEEPER_CHECK_S + RETRY_S)
    return ok


def sweep_outside(box):
    """One timer run. Each run is a new process, so the tries of MOVE_TRIES live in a file."""
    path = _runtime(".tries")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict): _S["moves"] = {int(k): v for k, v in raw.items() if (PROC / str(k)).exists()}
    except (OSError, ValueError): pass
    moved = sweep(SWEEPER_LIMIT, Path(box))
    if moved:
        try: path.write_text(json.dumps(_S["moves"]), encoding="utf-8")
        except OSError: pass
    return moved
