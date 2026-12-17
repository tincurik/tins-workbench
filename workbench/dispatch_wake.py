# -*- coding: utf-8 -*-
"""Wake-up hook for a quota-held dispatch batch.

    python workbench/dispatch_wake.py schedule <manifest> [auto|<epoch>|HH:MM]   # before exiting on hold
    python workbench/dispatch_wake.py fire <manifest>                  # what the task runs

`schedule` registers a one-shot Windows scheduled task (on Linux a transient
systemd user timer) that runs `fire` at the given local time (tomorrow if already past). `fire` relaunches the launcher
unless a coordinator is already running. No sleeping process, no lock file:
the task scheduler is the owner of the wait.
"""
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import psutil

WS = Path(__file__).resolve().parent.parent
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COORD_MARK = "--max-turns 200"


def _coordinator_running(manifest=None):
    """A legacy `claude -p` coordinator, or a Python orchestrator for this batch."""
    stem = Path(manifest).stem if manifest else None
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            cmd = " ".join(p.info["cmdline"] or [])
            name = (p.info["name"] or "").lower()
            if "claude" in name and COORD_MARK in cmd:
                return p.pid
            if "python" in name and "orchestrator.py" in cmd and " run " in cmd and (not stem or stem in cmd):
                return p.pid
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return None


def _reset_epoch():
    """The 5-hour window's reset time straight from the meter (epoch seconds)."""
    sys.path.insert(0, str(WS / "workbench"))
    from panes.quota import _limits as limits
    lim = limits()
    return (lim.get("session") or {}).get("resets_at")


def schedule(manifest, at="auto"):
    """`at` is 'auto' (ask the meter), epoch seconds, or HH:MM local."""
    if at == "auto":
        at = _reset_epoch()
        if not at:
            print("meter gave no reset time; nothing scheduled"); return 2
    if ":" in str(at):
        try:
            h, m = (int(x) for x in str(at).split(":"))
            when = datetime.now().replace(hour=h, minute=m, second=0)
        except ValueError:
            raise ValueError(f"bad time {at!r}: want HH:MM (24 h, local)") from None
        if when <= datetime.now():
            when += timedelta(days=1)
    else:
        when = datetime.fromtimestamp(float(at))
    when += timedelta(minutes=5)  # 5-minute safety buffer past meter reset
    name = "workbench-dispatch-wake"
    if os.name != "nt":
        return _schedule_systemd(name, when, manifest)
    cmd = f'"{sys.executable}" "{WS / "workbench" / "dispatch_wake.py"}" fire "{Path(manifest).resolve()}"'
    args = ["schtasks", "/Create", "/F", "/TN", name, "/SC", "ONCE",
            "/SD", when.strftime("%d/%m/%Y"), "/ST", when.strftime("%H:%M"), "/TR", cmd]
    r = subprocess.run(args, capture_output=True, text=True, creationflags=NO_WINDOW)
    print(f"wake scheduled {when:%Y-%m-%d %H:%M} rc={r.returncode} {r.stdout.strip()}{r.stderr.strip()}")
    return r.returncode


def _schedule_systemd(name, when, manifest):
    """Linux: a transient one-shot user timer (systemd-run), replacing an earlier one of the same name, as /F does."""
    for unit in (name + ".timer", name + ".service"):
        subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, creationflags=NO_WINDOW)
    subprocess.run(["systemctl", "--user", "reset-failed", name + ".service"], capture_output=True,
                   creationflags=NO_WINDOW)
    args = ["systemd-run", "--user", "--unit", name, "--collect", "--quiet",
            "--on-calendar", when.strftime("%Y-%m-%d %H:%M:00"), "--working-directory", str(WS),
            sys.executable, str(WS / "workbench" / "dispatch_wake.py"), "fire", str(Path(manifest).resolve())]
    try:
        r = subprocess.run(args, capture_output=True, text=True, creationflags=NO_WINDOW)
    except OSError as e:
        print(f"wake NOT scheduled: {e}")
        return 1
    print(f"wake scheduled {when:%Y-%m-%d %H:%M} rc={r.returncode} {r.stdout.strip()}{r.stderr.strip()}")
    return r.returncode


def fire(manifest):
    pid = _coordinator_running(manifest)
    if pid:
        print(f"coordinator already running pid={pid}; not relaunching")
        return 0
    if str(manifest).lower().endswith(".json"):      # schema-v2 batch state: the Python orchestrator
        argv = [sys.executable, str(WS / "workbench" / "dispatch" / "orchestrator.py"), "run", str(manifest)]
    else:                                             # legacy markdown manifest: the claude -p coordinator
        argv = [sys.executable, str(WS / "workbench" / "launch_batch.py"), manifest]
    how = _launch(argv)
    print(f"launcher started: {Path(argv[1]).name} ({how})")
    return 0


def _launch(argv):
    """Start the launcher so it outlives this process; returns how. Windows: a detached process. Linux: its own
    transient systemd scope. `fire` runs as the timer's service, and when that service's main process (this one)
    exits, systemd kills what is left in its cgroup (KillMode=control-group), a new session included, so the
    launcher died with it (burn 19-10, cburn-linux REPORT). A scope has no main process: it ends when its last
    process does, so the launcher and the workers it starts live on. No usable systemd: a new session."""
    if os.name == "nt":
        subprocess.Popen(argv, cwd=str(WS), creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0))
        return "detached"
    have = (os.environ.get("PATH") or "").split(os.pathsep)     # a timer service has the user manager's bare PATH
    env = dict(os.environ, PATH=os.pathsep.join(dict.fromkeys([x for x in have if x] + [
        str(Path.home() / ".npm-global" / "bin"), str(Path.home() / ".local" / "bin"), "/usr/local/bin", "/usr/bin",
        "/bin"])))
    if _scope_ok():
        unit = f"workbench-dispatch-run-{os.getpid()}-{int(time.time())}"
        p = subprocess.Popen(["systemd-run", "--user", "--scope", "--unit", unit, "--collect", "--quiet", *argv],
                             cwd=str(WS), env=env, stdin=subprocess.DEVNULL, start_new_session=True,
                             creationflags=NO_WINDOW)
        _wait_moved(p, unit + ".scope")      # until it has left this service's cgroup, or `fire` exiting kills it
        return unit + ".scope"
    subprocess.Popen(argv, cwd=str(WS), env=env, stdin=subprocess.DEVNULL, start_new_session=True,
                     creationflags=NO_WINDOW)
    return "session"


def _wait_moved(p, scope, timeout=15):
    """Wait until process `p` sits in `scope` (systemd-run moves itself there, then execs the launcher)."""
    end = time.time() + timeout
    while time.time() < end and p.poll() is None:
        try:
            if scope in Path(f"/proc/{p.pid}/cgroup").read_text():
                return True
        except OSError:
            return False
        time.sleep(0.05)
    return False


def _scope_ok():
    """Can this process start a user scope? (No systemd-run, or no user bus: a container, a plain ssh shell.)"""
    if not shutil.which("systemd-run"):
        return False
    try:
        r = subprocess.run(["systemd-run", "--user", "--scope", "--collect", "--quiet", "true"],
                           capture_output=True, timeout=15, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


if __name__ == "__main__":
    import noconsole; noconsole.install()
    op = sys.argv[1]
    sys.exit(schedule(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "auto") if op == "schedule" else fire(sys.argv[2]))
