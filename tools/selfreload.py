"""Long-lived scripts pick up their own code changes (2026-10-06).

"why does every little change always need a full restart
thats the most annoying bottleneck ever". workbench/autoreload.py does it for
the Workbench server. Two more processes outlive any edit: the runs dashboard
(dashboard/server.py) and the maintenance worker (python -m workbench.maintenance
run). Each one starts a Watcher:

  what     every .py file the process imported from this checkout (sys.modules,
           not a list), polled every second; a change counts 2 s after the
           last write.
  check    a fresh interpreter compiles each changed file, then imports the
           entry module and every changed one. A broken edit keeps the old code
           running and leaves a notice in .workbench/reload/<name>.json; the
           Workbench shows it beside its own autoreload notice, and Ops shows
           each daemon's last restart. The save that fixes it applies.
  restart  the daemon picks the moment (the dashboard at once, the worker only
           between jobs) and calls spawn(): the same command line, cwd and
           environment, hidden. The replacement says `ready` once it has
           loaded, takes what the old one gives it (the dashboard's listening
           socket) or what it lets go of (the worker's lock), and says `up`.
           Only then does the old one leave. If the replacement dies first,
           the old one carries on and says why.

Kept apart from workbench/autoreload.py on purpose: that one is the server's
(pane reloads, agent hosts, static assets; its check imports the server's own
modules) and lives in workbench/. This one is stdlib only, so the dashboard can
use it without loading any of the server.

WB_AUTORELOAD=0 turns it off, like the server's.

Restart loops (24-10-2026). On 23-10 the dashboard re-executed itself every 2 s
for ~20 h and nothing said so (analysis/burn-2026-10-24, issue watcher-fp-fn).
On POSIX the dashboard re-executes in place: same pid, so the same process
create time, and its first scan took the file that caused the restart for one
written after it started, every time. Three guards now:
  cutoff   a replacement counts as started when the handover began, not when
           the pid was created.
  content  a file whose stat changes but whose bytes do not (a touch, a
           rewrite of the same text) is not a change.
  loop     every restart is kept in the status file; LOOP_MAX restarts within
           LOOP_WINDOW s hold restarts for LOOP_HOLD s and leave a `loop`
           record and notice naming the daemon, its unit and the cadence. The
           watcher's `selfreload-loop` check pages on it.
"""
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# DETACHED | NEW_PROCESS_GROUP | BREAKAWAY_FROM_JOB, as autoreload starts the
# server's replacement; the second for a job that forbids breakaway
DETACHED = (0x00000008 | 0x00000200 | 0x01000000 | NO_WINDOW) if os.name == "nt" else 0
DETACHED_IN_JOB = (0x00000008 | 0x00000200 | NO_WINDOW) if os.name == "nt" else 0

TICK = 1.0                       # seconds between scans
DEBOUNCE = float(os.environ.get("WB_AUTORELOAD_DEBOUNCE") or 2.0)
CHECK_TIMEOUT = 60
READY_TIMEOUT = 60               # replacement loaded
UP_TIMEOUT = 30                  # replacement serving / holding the lock
LOOP_WINDOW = 120                # restarts counted over this many seconds
LOOP_MAX = 12                    # this many within the window is a loop: one every 10 s or faster
LOOP_HOLD = 600                  # a loop holds restarts this long, then one more try is allowed
RESTARTS_KEPT = 60

_CWD = os.getcwd()               # where this process was started, for its replacement
_T0 = time.time()
# A replacement learns about its predecessor through these. They are removed
# at once, so nothing it spawns later (its own replacement) inherits them.
_HANDOFF = {k: os.environ.pop(k) for k in ("WB_SELFRELOAD_OF", "WB_SELFRELOAD_DIR")
            if k in os.environ}


def enabled():
    return os.environ.get("WB_AUTORELOAD", "1") != "0"


def _norm(path):
    return os.path.normcase(os.path.abspath(str(path)))


def _rel(path, root=ROOT):
    try:
        return Path(path).resolve().relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _created():
    """When this process started: a file written after that may not be what it loaded."""
    try:
        import psutil
        return psutil.Process().create_time()
    except Exception:                         # noqa: BLE001 — psutil missing
        return _T0


# ── status, read by the Workbench (server.py _live, Ops) ──────────────────
def status_path(name, root=ROOT):
    return Path(root) / ".workbench" / "reload" / f"{name}.json"


def _read(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    for _ in range(40):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:               # a reader has it open (Windows)
            time.sleep(0.05)


def _alive(pid, started):
    try:
        import psutil
        return abs(psutil.Process(pid).create_time() - started) < 2
    except ImportError:
        return True
    except Exception:                         # noqa: BLE001 — gone
        return False


def read_all(root=ROOT):
    """Every daemon's status, with `running` checked against its pid."""
    out = []
    for p in sorted((Path(root) / ".workbench" / "reload").glob("*.json")):
        d = _read(p)
        if d.get("name"):
            d["running"] = bool(d.get("pid")) and _alive(d["pid"], d.get("started") or 0)
            out.append(d)
    return out


# ── what the process is running ───────────────────────────────────────────
def _module_name(name, mod, root):
    """`__main__` under the name a fresh interpreter can import it by."""
    if name != "__main__":
        return name
    spec = getattr(mod, "__spec__", None)
    if spec and spec.name:
        return spec.name                      # python -m workbench.maintenance
    return ".".join(Path(_rel(mod.__file__, root)).with_suffix("").parts)


def loaded(root=ROOT):
    """path -> module name, for every .py module of this checkout in sys.modules."""
    out = {}
    base = _norm(root) + os.sep
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if not f or not f.endswith(".py"):
            continue
        p = _norm(f)
        if p.startswith(base) and (p not in out or name == "__main__"):
            out[p] = _module_name(name, mod, root)
    return out


def _stat(paths):
    out = {}
    for p in paths:
        try:
            st = os.stat(p)
            out[p] = (st.st_mtime_ns, st.st_size)
        except OSError:
            out[p] = None                     # gone: a deletion is a change too
    return out


def _digest(path):
    try:
        return hashlib.blake2b(Path(path).read_bytes(), digest_size=16).hexdigest()
    except OSError:
        return None


def _unit():
    """The systemd unit this process runs in (fleet-dashboard.service), or ""."""
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            last = line.rsplit("/", 1)[-1]
            if last.endswith(".service"):
                return last
    except OSError:
        pass
    return ""


def _drop_bytecode(path):
    """A same-second, same-size edit would otherwise load the stale .pyc."""
    try:
        os.remove(importlib.util.cache_from_source(path))
    except (OSError, ValueError, NotImplementedError):
        pass


# ── the check, in its own interpreter ─────────────────────────────────────
def _where(exc, files, root):
    """(file, line): the changed file the failure passes through, else the
    deepest frame in this checkout."""
    if isinstance(exc, SyntaxError) and exc.filename:
        return _rel(exc.filename, root), exc.lineno
    frames = traceback.extract_tb(exc.__traceback__)
    want = {_norm(f) for f in files}
    for fr in reversed(frames):
        if _norm(fr.filename) in want:
            return _rel(fr.filename, root), fr.lineno
    for fr in reversed(frames):
        if _norm(fr.filename).startswith(_norm(root)):
            return _rel(fr.filename, root), fr.lineno
    return (_rel(files[0], root) if files else ""), None


def _check(root, paths, files, modules):
    """Run in a fresh interpreter: compile `files`, then import `modules`."""
    for f in files:
        if not os.path.exists(f):
            continue
        try:
            compile(Path(f).read_bytes(), f, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            file, line = _where(e, files, root) if isinstance(e, SyntaxError) else (_rel(f, root), None)
            return {"ok": False, "file": file, "line": line,
                    "error": f"{type(e).__name__}: {getattr(e, 'msg', None) or e}"}
    sys.path[:] = [p for p in sys.path if _norm(p) != _norm(Path(__file__).parent)]
    sys.path[:0] = paths
    for m in modules:
        try:
            importlib.import_module(m)
        except BaseException as e:            # noqa: BLE001 — SystemExit at import is a failure too
            file, line = _where(e, files, root)
            return {"ok": False, "file": file, "line": line, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True}


def validate(files, modules, root=ROOT):
    """The check, run as `python selfreload.py check`. -> {"ok", "file", "line", "error"}."""
    paths = []
    for p in sys.path:
        p = _norm(p or _CWD)
        if (p == _norm(root) or p.startswith(_norm(root) + os.sep)) and p not in paths:
            paths.append(p)
    spec = {"root": str(root), "paths": paths or [str(root)], "files": list(files), "modules": list(modules)}
    argv = [sys.executable, str(Path(__file__).resolve()), "check", json.dumps(spec)]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    first = _rel(files[0], root) if files else ""
    try:
        r = subprocess.run(argv, cwd=_CWD, env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=CHECK_TIMEOUT,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {"ok": False, "file": first, "line": None,
                "error": f"the check did not finish in {CHECK_TIMEOUT} s"}
    except OSError as e:
        return {"ok": False, "file": "", "line": None, "error": f"could not run the check: {e}"}
    for line in reversed((r.stdout or "").splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                break
    return {"ok": False, "file": first, "line": None,
            "error": ((r.stderr or r.stdout or "").strip().splitlines() or ["the check failed"])[-1][:300]}


# ── restarting on the same command line ───────────────────────────────────
def _out(stream):
    """The replacement writes where this process writes, if that is a real file."""
    try:
        stream.flush()
        return stream.fileno()
    except (AttributeError, OSError, ValueError):
        return subprocess.DEVNULL


def _put(folder, name, data=b""):
    tmp = folder / f".{name}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, folder / name)


class Replacement:
    """The old process's side of a handover."""

    def __init__(self, child, folder):
        self.child, self.folder, self.pid, self.why = child, folder, child.pid, ""

    def wait(self, name, timeout=None):
        """Until the replacement says `name`. False if it exits or stalls first."""
        timeout = timeout or (READY_TIMEOUT if name == "ready" else UP_TIMEOUT)
        end = time.monotonic() + timeout
        while not (self.folder / name).exists():
            code = self.child.poll()
            if code is not None:
                self.why = f"the replacement exited with code {code} before it was {name}"
                return False
            if time.monotonic() > end:
                self.why = f"the replacement was not {name} in {timeout:.0f} s"
                return False
            time.sleep(0.02)
        return True

    def send(self, name, data):
        _put(self.folder, name, data)

    def close(self, kill=False):
        if kill and self.child.poll() is None:
            self.child.kill()
        shutil.rmtree(self.folder, ignore_errors=True)


class Predecessor:
    """The replacement's side: the process it replaces."""

    def __init__(self, pid, folder):
        self.pid, self.folder = pid, Path(folder)

    def say(self, name):
        try:
            _put(self.folder, name)
        except OSError:                       # it gave up and cleared the folder
            pass

    def take(self, name, timeout=UP_TIMEOUT):
        """What the old process sends, or None once it is gone without sending."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                return (self.folder / name).read_bytes()
            except OSError:
                pass
            if not _pid_alive(self.pid):
                return None
            time.sleep(0.02)
        return None

    def gone(self, timeout=UP_TIMEOUT):
        end = time.monotonic() + timeout
        while _pid_alive(self.pid) and time.monotonic() < end:
            time.sleep(0.02)
        return not _pid_alive(self.pid)


def _pid_alive(pid):
    try:
        import psutil
        return psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except ImportError:
        return True
    except Exception:                         # noqa: BLE001 — gone between the two calls
        return False


_PRED = []


def predecessor():
    """The process this one replaces, once; None for an ordinary start."""
    if _PRED:
        return None
    _PRED.append(True)
    try:
        return Predecessor(int(_HANDOFF["WB_SELFRELOAD_OF"]), _HANDOFF["WB_SELFRELOAD_DIR"])
    except (KeyError, ValueError):
        return None


def parent_runs(script):
    """True when this process's parent is `python <script>`: a supervisor that
    starts it again when it exits (the maintenance launcher)."""
    try:
        import psutil
        p = psutil.Process().parent()
        return p is not None and any(_norm(a) == _norm(script) for a in p.cmdline()[1:])
    except Exception:                         # noqa: BLE001 — psutil missing, parent gone
        return False


# ── the watcher ───────────────────────────────────────────────────────────
class Watcher:
    """One per daemon process. `ready` is set while a checked change waits for
    the daemon's safe moment; `files` are the changed files it covers."""

    def __init__(self, name, label, root=ROOT):
        self.name, self.label, self.root = name, label, Path(root)
        self.path = status_path(name, root)
        self.ready = threading.Event()
        self.files = []
        self.hold = ""                        # why the daemon cannot restart right now
        self._seen = {}                       # stat of every loaded file when the check began
        self._lock = threading.Lock()
        self.state = {}
        self.clock, self.mono = time.time, time.monotonic    # tests drive these
        self.watched = lambda: loaded(self.root)              # path -> module name
        self._cutoff = None                   # a file written after this may not be what this process loaded
        self._handed = {}                     # rel path -> digest the predecessor checked before handing over
        self._digests = {}                    # path -> digest of the bytes last seen
        self._seen_digests = {}               # path -> digest when the check began

    def _save(self, **changes):
        with self._lock:
            self.state.update(changes, at=time.time())
            _write(self.path, self.state)

    def start(self, on_ready=None, thread=True):
        """Begin watching. on_ready() runs in the watcher thread after a change
        passes the check; without it the daemon polls `ready` itself."""
        prev = _read(self.path)
        now = self.clock()
        loop = prev.get("loop") if (prev.get("loop") or {}).get("until", 0) > now else None
        self.state = {"name": self.name, "label": self.label, "unit": _unit() or prev.get("unit") or "",
                      "on": enabled(), "pid": os.getpid(), "started": _created(), "last": prev.get("last"),
                      "notice": None, "waiting": None, "handing": None, "loop": loop,
                      "restarts": [t for t in prev.get("restarts") or [] if now - t < 3600][-RESTARTS_KEPT:]}
        h = prev.get("handing") or {}
        self._cutoff = self.state["started"]
        if now - (h.get("t0") or 0) < 600:
            # this process is the restart its predecessor began
            ms = round((now - h["t0"]) * 1000)
            self.state["last"] = {"at": now, "kind": "restart", "files": h.get("files") or [],
                                  "outcome": "ok", "detail": f"pid {h.get('pid')} -> {os.getpid()}", "ms": ms}
            self.state["restarts"] = (self.state["restarts"] + [round(now, 3)])[-RESTARTS_KEPT:]
            # an in-place re-exec keeps the pid and so its create time: what was
            # written before the handover began was checked and is what loaded
            self._cutoff = max(self._cutoff, h["t0"])
            self._handed = h.get("digests") or {}
        if loop:
            self.state["notice"] = self._loop_notice(loop)
        self._save()
        if self.state["on"] and thread:
            threading.Thread(target=self._watch, args=(on_ready,), daemon=True,
                             name=f"selfreload-{self.name}").start()

    def _watch(self, on_ready):
        self.begin()
        while True:
            try:
                self.scan(on_ready)
            except Exception:                 # noqa: BLE001 — the watcher must not die
                print(f"[selfreload] {self.name} watcher error:\n{traceback.format_exc()}", flush=True)
            time.sleep(TICK)

    def begin(self):
        self._scan = {"seen": {}, "dirty": set(), "first": True, "last_change": 0.0, "checked": None,
                      "cutoff": self._cutoff if self._cutoff is not None else _created(), "now_s": self.clock()}

    def _same_bytes(self, p, want):
        """The stat changed but the bytes are `want`: a touch, not an edit."""
        got = _digest(p)
        if got is not None:
            self._digests[p] = got
        return got is not None and got == want

    def scan(self, on_ready=None):
        """One poll: note what changed, and check it once it has been quiet for DEBOUNCE."""
        sc = self._scan
        seen, dirty = sc["seen"], sc["dirty"]
        for p, v in _stat(self.watched()).items():
            if p not in seen:
                seen[p] = v
                if v:
                    self._digests[p] = _digest(p)
                # written after this process started and before it got
                # here: it may have loaded the old version
                if (sc["first"] and v and sc["cutoff"] < v[0] / 1e9 <= sc["now_s"]
                        and self._handed.get(_rel(p, self.root)) != self._digests.get(p)):
                    dirty.add(p)
                    sc["last_change"] = self.mono()
            elif seen[p] != v:
                seen[p] = v
                if v and p not in dirty and self._same_bytes(p, self._digests.get(p)):
                    continue
                if v:
                    self._digests[p] = _digest(p)
                dirty.add(p)
                sc["last_change"] = self.mono()
                self.ready.clear()
        sc["first"] = False
        snap = {p: seen.get(p) for p in dirty}
        if dirty and snap != sc["checked"] and self.mono() - sc["last_change"] >= DEBOUNCE:
            sc["checked"] = snap
            self._check(sorted(dirty), dict(seen), on_ready)

    # ── restart loops ─────────────────────────────────────────────────────
    def _loop_notice(self, loop):
        who = self.label + (f" ({loop.get('unit')})" if loop.get("unit") else "")
        text = (f"{who} restarted itself {loop['n']} times in {loop['window']} s, one every {loop['every_s']} s; "
                f"restarts held until {time.strftime('%H:%M', time.localtime(loop['until']))}")
        return {"id": hashlib.blake2b(f"loop:{loop['since']}".encode(), digest_size=5).hexdigest(),
                "kind": "loop", "daemon": self.label, "file": (loop.get("files") or [""])[0], "line": None,
                "error": text + (f"; files: {', '.join(loop['files'][:4])}" if loop.get("files") else ""),
                "at": loop["since"]}

    def looping(self, files=()):
        """The active loop record, or a new one when the last LOOP_WINDOW s hold LOOP_MAX restarts; None otherwise."""
        now = self.clock()
        loop = self.state.get("loop")
        if loop and loop.get("until", 0) > now:
            return loop
        recent = [t for t in self.state.get("restarts") or [] if now - t <= LOOP_WINDOW]
        if len(recent) < LOOP_MAX:
            if loop:
                self._save(loop=None)
            return None
        every = round((recent[-1] - recent[0]) / (len(recent) - 1), 1)
        loop = {"since": now, "until": now + LOOP_HOLD, "n": len(recent), "window": LOOP_WINDOW, "every_s": every,
                "unit": self.state.get("unit") or "", "files": [_rel(f, self.root) for f in files][:12]}
        self._save(loop=loop, notice=self._loop_notice(loop))
        print(f"[selfreload] {self.name}: RESTART LOOP: {self._loop_notice(loop)['error']}", flush=True)
        return loop

    def _check(self, files, seen, on_ready):
        names = loaded(self.root)
        main = sys.modules.get("__main__")
        entry = [_module_name("__main__", main, self.root)] if getattr(main, "__file__", None) else []
        modules = entry + [names[p] for p in files if p in names and names[p] not in entry and os.path.exists(p)]
        for f in files:
            _drop_bytecode(f)
        res = validate([f for f in files if os.path.exists(f)], modules, self.root)
        rel = [_rel(f, self.root) for f in files][:12]
        if not res.get("ok"):
            text = f"{res.get('file')}:{res.get('line')}:{res.get('error')}"
            self._save(notice={"id": hashlib.blake2b(text.encode(), digest_size=5).hexdigest(),
                               "kind": "check", "daemon": self.label, "file": res.get("file") or rel[0],
                               "line": res.get("line"), "error": res.get("error") or "", "at": time.time()},
                       last={"at": time.time(), "kind": "restart", "files": rel, "outcome": "failed",
                             "detail": res.get("error") or "", "ms": None},
                       waiting=None)
            print(f"[selfreload] {self.name}: NOT applied ({res.get('file')}:{res.get('line')}): "
                  f"{res.get('error')}", flush=True)
            return
        self.files, self._seen = files, seen
        self._seen_digests = {p: self._digests.get(p) for p in seen}
        loop = self.looping(files)
        if loop:
            self._save(waiting={"since": time.time(), "files": rel,
                                "why": f"held: restart loop, one every {loop['every_s']} s"})
            return
        self._save(notice=None, waiting={"since": time.time(), "files": rel,
                                         "why": self.hold or "restarting"})
        self.ready.set()
        if on_ready:
            on_ready()

    def still_good(self):
        """Nothing this process loaded was written since the check began, the
        files it checked or any other (the watcher sees a new write only on
        its next scan). Clears `ready` if something was."""
        now = _stat(list(self._seen))
        moved = [p for p, v in now.items() if v != self._seen.get(p)]
        if all(v and _digest(p) == self._seen_digests.get(p) for p, v in ((p, now[p]) for p in moved)):
            self._seen.update(now)            # touched, not edited
            return True
        self.ready.clear()
        return False

    def handing(self):
        """The restart begins: whichever process starts next records how it went."""
        self._save(waiting=None, handing={"t0": self.clock(), "pid": os.getpid(),
                                          "files": [_rel(f, self.root) for f in self.files][:12],
                                          "digests": {_rel(f, self.root): self._digests.get(f) or _digest(f)
                                                      for f in self.files[:50]}})

    def spawn(self):
        """Start the replacement on this process's command line, hidden.
        -> Replacement, or None if it could not start (recorded)."""
        self.handing()
        folder = Path(tempfile.mkdtemp(prefix=f"selfreload-{self.name}-"))
        env = dict(os.environ, WB_SELFRELOAD_OF=str(os.getpid()), WB_SELFRELOAD_DIR=str(folder))
        # sys.orig_argv is the command line this interpreter was given, flags
        # and all: a hand-built one is how a server comes back without --remote.
        argv = [sys.executable, *sys.orig_argv[1:]]
        kw = dict(cwd=_CWD, env=env, stdin=subprocess.DEVNULL,
                  stdout=_out(sys.stdout), stderr=_out(sys.stderr), close_fds=True)
        try:
            try:
                child = subprocess.Popen(argv, creationflags=DETACHED, **kw)
            except OSError:
                # a job that forbids breakaway refuses the whole spawn
                child = subprocess.Popen(argv, creationflags=DETACHED_IN_JOB, **kw)
        except OSError as e:
            shutil.rmtree(folder, ignore_errors=True)
            self.failed(None, f"could not start the replacement: {e}")
            return None
        print(f"[selfreload] {self.name}: restarting as pid {child.pid} for "
              f"{', '.join(_rel(f, self.root) for f in self.files[:4])}", flush=True)
        return Replacement(child, folder)

    def failed(self, rep, why=""):
        """The replacement did not take over: this process carries on, and says so."""
        why = why or (rep.why if rep else "") or "the replacement did not take over"
        if rep:
            rep.close(kill=True)
        rel = [_rel(f, self.root) for f in self.files][:12]
        text = f"restart:{why}"
        self._save(handing=None, waiting=None,
                   notice={"id": hashlib.blake2b(text.encode(), digest_size=5).hexdigest(),
                           "kind": "restart", "daemon": self.label, "file": rel[0] if rel else "",
                           "line": None, "error": why + "; the old code keeps running", "at": time.time()},
                   last={"at": time.time(), "kind": "restart", "files": rel, "outcome": "failed",
                         "detail": why, "ms": None})
        self.ready.clear()
        print(f"[selfreload] {self.name}: restart failed: {why}", flush=True)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "check":
    spec = json.loads(sys.argv[2])
    print(json.dumps(_check(spec["root"], spec["paths"], spec.get("files") or [],
                            spec.get("modules") or [])), flush=True)
    os._exit(0)                               # no atexit hooks, no daemon threads
