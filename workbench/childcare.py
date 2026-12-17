"""The Workbench server's children: they start at nice 0, and the dead ones get reaped.

Two holes this closes, both measured 17-11:

1. Priority leak. autonice runs the server at nice -5 so the owner's pane stays snappy. Linux hands a
   child the nice of the thread that forked it, so every claude.exe, hook, crawler and helper the
   server started ran at -5 too, above the owner's music player ("my whole pc is lagging i
   cant listen to music"). autonice only fixes a process on its next 5 s tick, so short-lived
   hooks lived their whole life at -5. install() patches subprocess.Popen so a child forked from a
   thread below nice 0 resets itself to 0 before exec. autonice raises agent work to 19 and puts
   the STT/TTS workers back at -5.

2. Zombie leak. A Popen object that someone keeps alive but never waits on leaves a zombie
   behind when the child exits (56 under the server on 17-11). Python only reaps Popens that were
   garbage collected. install() remembers every Popen in a WeakSet, and a daemon thread polls the
   live ones every REAP_EVERY seconds. Popen.poll() stores the exit code on the object, so an owner
   that calls wait() later still gets the right status; its _waitpid_lock keeps the two threads
   apart.

3. Orphan leak (bug hunt E, 19-11: 52 zombie pane hosts under the server, the oldest 4 h). autoreload restarts the server with
   os.execve, in place: the pid stays, the Popen objects of the old image do not. A pane host that image started outlives the
   restart and stays this pid's child; when it ends nobody waits on it. `reap_orphans` takes a dead child no live Popen owns
   once it has been seen dead for ORPHAN_AFTER seconds (an owner that waits by pid, pty.fork's, does so at once).

Linux only; does nothing on other OSes. Idempotent, like noconsole.install().
"""
import os
import subprocess
import sys
import threading
import time
import weakref

REAP_EVERY = 10.0
ORPHAN_AFTER = 60.0     # a dead child no Popen owns, seen dead this long, is nobody's to wait on

_live = weakref.WeakSet()
_lock = threading.Lock()
_state = {"installed": False, "reaped": 0, "orphans": 0}
_dead_since = {}        # pid -> when reap_orphans first saw it dead and unowned


def _to_zero():
    """In the forked child, before exec: a negative nice becomes 0. Raising nice needs no privilege."""
    try:
        if os.getpriority(os.PRIO_PROCESS, 0) < 0:
            os.setpriority(os.PRIO_PROCESS, 0, 0)
    except OSError:
        pass


def _thread_nice():
    try:
        return os.getpriority(os.PRIO_PROCESS, 0)   # Linux: PRIO_PROCESS 0 is the calling thread
    except OSError:
        return 0


def reap():
    """Poll every remembered Popen that has no exit code yet; the dead ones get reaped. Returns how many."""
    with _lock:
        procs = list(_live)
    n = 0
    for p in procs:
        if p.returncode is not None:
            continue
        try:
            if p.poll() is not None:
                n += 1
        except Exception:   # noqa: BLE001 - a broken Popen must not stop the reaper
            pass
    _state["reaped"] += n
    return n


def _children():
    """This process's child pids (every thread's: a child belongs to the thread that forked it)."""
    out = set()
    try:
        tasks = os.listdir("/proc/self/task")
    except OSError:
        return out
    for t in tasks:
        try:
            with open(f"/proc/self/task/{t}/children", encoding="ascii") as f:
                out.update(int(x) for x in f.read().split())
        except (OSError, ValueError):
            pass
    return out


def _dead(pid):
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as f:
            s = f.read()
        return s[s.rfind(")") + 2] == "Z"
    except (OSError, IndexError):
        return False


def reap_orphans(now=None):
    """Wait on the dead children no live Popen owns, once each has been dead ORPHAN_AFTER s. Returns how many."""
    now = time.time() if now is None else now
    with _lock:
        owned = {p.pid for p in _live if p.returncode is None}
    owned |= {p.pid for p in (getattr(subprocess, "_active", None) or ()) if getattr(p, "returncode", 0) is None}
    dead = {pid for pid in _children() if pid not in owned and _dead(pid)}
    for pid in list(_dead_since):
        if pid not in dead:
            _dead_since.pop(pid, None)
    n = 0
    for pid in dead:
        if now - _dead_since.setdefault(pid, now) < ORPHAN_AFTER:
            continue
        try:
            got, _ = os.waitpid(pid, os.WNOHANG)
            n += bool(got)
        except ChildProcessError:
            pass
        _dead_since.pop(pid, None)
    _state["orphans"] += n
    return n


def _reaper():
    ev = threading.Event()
    while True:
        ev.wait(REAP_EVERY)
        for fn in (reap, reap_orphans):
            try:
                fn()
            except Exception:   # noqa: BLE001 - the reaper never dies
                pass


def install():
    """Patch subprocess.Popen in this process (nice reset + remembered for reaping) and start the reaper thread."""
    if sys.platform != "linux" or getattr(subprocess.Popen.__init__, "_childcare", False):
        return
    orig = subprocess.Popen.__init__

    def __init__(self, *args, **kw):
        if kw.get("preexec_fn") is None and len(args) < 7 and _thread_nice() < 0:
            kw["preexec_fn"] = _to_zero
        orig(self, *args, **kw)
        with _lock:
            _live.add(self)

    __init__.__wrapped__ = orig
    __init__._childcare = True
    subprocess.Popen.__init__ = __init__
    _state["installed"] = True
    threading.Thread(target=_reaper, name="childcare-reaper", daemon=True).start()


def installed():
    return _state["installed"]
