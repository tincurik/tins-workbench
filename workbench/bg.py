"""Start a detached job whose wake carries its exit code (burn 2026-10-19, wake-exit-codes).

    python workbench/bg.py [--log FILE] [--cwd DIR] -- COMMAND [ARGS...]
    python workbench/bg.py --log copy.log -- bash -c 'scp big.tar server:/data && ssh the server "tar xf /data/big.tar"'

It returns at once and prints the job's pid and log. The job runs under a small
runner that outlives the agent's shell, waits for it and writes its exit code to
EXITS (`<runner pid>-<birth ms>.json`). When the job ends, the shell wake
(panes/shellwake.py) finds the file by the runner's or the command's pid and
says "ended: exit 0" or "failed: exit 3" instead of "exit code unknown". A plain
`&` or nohup job still wakes the agent, but the Workbench cannot see its exit code.
stdout and stderr go to the log (default: next to the exit files).
"""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import noconsole  # noqa: E402

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# panes/shellwake.py reads the same directory (EXITS there).
EXITS = Path(os.environ.get("WB_SHELL_EXITS") or Path.home() / ".claude/workbench-agent/shell-exits")


def _birth(pid):
    try:
        import psutil
        return psutil.Process(pid).create_time()
    except Exception:
        return None


def run(cmd, log, cwd=None):
    """The runner: start `cmd`, wait, write the exit file, exit with its code."""
    me = os.getpid()
    stopped, job = [], []

    def forward(signum, _frame):
        stopped.append(signal.Signals(signum).name)
        try:
            job and job[0].send_signal(signum)
        except OSError:
            pass

    # first: a stop before the job exists must still end in an exit file, and reach the job once it starts
    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), forward)
    born = _birth(me)
    started = time.time()
    with open(log, "ab", buffering=0) as out:
        try:
            child = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                     creationflags=NO_WINDOW)
        except OSError as e:          # not found, not executable: the shell's 127
            out.write(f"bg: cannot start {cmd[0]}: {e}\n".encode())
            child = SimpleNamespace(pid=None, wait=lambda: 127, send_signal=lambda _s: None)
    job.append(child)
    if stopped:                       # it came while the job started: pass it on now
        try:
            child.send_signal(getattr(signal, stopped[0]))
        except OSError:
            pass
    child_born = _birth(child.pid) if child.pid else None
    code = child.wait()
    rec = {"pid": me, "birth": born, "child": [child.pid, child_born], "cmd": subprocess.list2cmdline(cmd),
           "code": code if code >= 0 else 128 - code, "signal": -code if code < 0 else None,
           "stopped_by": stopped[0] if stopped else None, "started": started, "ended": time.time(),
           "log": str(log)}
    EXITS.mkdir(parents=True, exist_ok=True)
    path = EXITS / f"{me}-{int((born or started) * 1000)}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec), encoding="utf-8")
    os.replace(tmp, path)
    return rec["code"]


def start(cmd, log=None, cwd=None):
    """Start the runner detached from this shell; return (runner pid, log path)."""
    if log is None:
        EXITS.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", Path(cmd[0]).name)[:40] or "job"
        log = EXITS / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}.log"
    log = Path(log).resolve()
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, str(Path(__file__).resolve()), "--runner", "--log", str(log)]
    if cwd:
        argv += ["--cwd", str(cwd)]
    p = subprocess.Popen(argv + ["--"] + list(cmd), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=os.name != "nt", creationflags=NO_WINDOW)
    return p.pid, log


def main(argv=None):
    noconsole.install()
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    cut = argv.index("--")
    ap = argparse.ArgumentParser(prog="bg.py")
    ap.add_argument("--log")
    ap.add_argument("--cwd")
    ap.add_argument("--runner", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv[:cut])
    cmd = argv[cut + 1:]
    if not cmd:
        ap.error("no command after --")
    if a.runner:
        return run(cmd, a.log, a.cwd)
    pid, log = start(cmd, a.log, a.cwd)
    print(f"bg: started pid {pid}; log {log}. Its wake will carry the exit code.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
