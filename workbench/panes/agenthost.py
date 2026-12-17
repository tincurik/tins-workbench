"""The process that owns a claude CLI, so the server does not have to.

WHY THIS EXISTS (2026-09-06)
----------------------------
Until today `agent.py` spawned `claude -p --input-format stream-json` with its
stdin and stdout as pipes owned by the SERVER. Restart the server and the pipes
die, so the CLI dies, and the only way back is `--resume`: rebuild the
conversation from the transcript and send it to the model as fresh, uncached
input. The prefix is never byte-identical after a resume (new timestamps, new
git status), so the cache always misses. 24 handovers in one day, each one
re-buying the whole context. The user: "they reset your cache on server so i
pay more".

So the CLI now belongs to THIS process instead -- one host per session, spawned
detached, in its own process group, breakaway from any job. It holds the pipes
and serves them over a loopback socket. The server CONNECTS. Server restarts,
server reconnects, the CLI never noticed: no kill, no resume, no wake-up prompt,
no re-paid context. Same model as tmux for a shell.

WIRED IN 2026-10-05. The session that wrote this file on 2026-09-06 was cut
off by an API safeguard false positive right after the probe passed, before
the Session surgery, and nothing called it for a month. Claude sessions now
start here (panes/_agent/keeper.py; ClaudeProcess._spawn, Session.restore ->
_reattach); the end-to-end proof is workbench/test/test_keeper_restart.py.
Codex app-servers and agy CLIs run here too since the same night (their bridge
clients read a Proxy through `follow`; agy's spec asks for a hidden console,
see `launch_settings`). Local-model turns are server threads and still die.

THE PROTOCOL
------------
Newline-delimited JSON over one TCP connection on 127.0.0.1, one client at a
time. Every frame from the host carries a sequence number.

    client -> host   {"t":"hi","token":..,"since":N}   authenticate; replay after N
                     {"t":"in","d":"..."}             a line for the CLI's stdin
                     {"t":"kill"}                      end the CLI (and this host)
    host -> client   {"t":"hello","pid":..,"cli_pid":..,"init_seen":bool,"seq":N,
                      "gap":bool}                      accepted; gap = replay lost lines
                     {"t":"out","seq":N,"d":line}      one stdout line
                     {"t":"err","seq":N,"d":line}      one stderr line
                     {"t":"exit","seq":N,"rc":int}     the CLI ended; host follows

`since` is what makes a reconnect exact: the host keeps every frame after the
last one the client says it has (bounded -- see BUFFER_FRAMES -- and it says so
with `gap` when the bound was hit), so a server that comes back after a minute
gets the minute it missed, once, in order.

AUTHENTICATION
--------------
The socket is loopback-only and the first frame must carry the token from the
registry file, which lives under ~/.claude (user-only). A CLI running with
--dangerously-skip-permissions is a shell with the user's rights; nothing on
this machine other than the user's own workbench may write to it. A second
valid client replaces the first: exactly one server is the invariant, and a
half-open socket from a server that was force-killed must not block the next.

THE REGISTRY
------------
One JSON file per session key, under a folder per CHECKOUT:
`STATE_DIR/hosts/<root slug>/<key>.host.json`. The live Workbench, the twin and
every scratch server share one home folder, and the same pane key can exist in
all of them; the per-root folder is what stops one server adopting (or
killing) another checkout's agents. A file from before 2026-10-05 sits at
`STATE_DIR/<key>.host.json` with no root and belongs to the live checkout.

The server writes the launch spec into it (argv, cwd, env delta, token, the
pane's project); the host adds pid, port and cli_pid once it is listening; the
host removes it when the CLI has ended and the exit has been delivered (or ten
minutes have passed with nobody to deliver it to). A replacement host for the
same key writes a new token, and an old host never touches a file whose token
is not its own. "Is there a live host for this key" is: the file exists and
the pid in it is alive and its command line names this script and this file.

ORPHANS
-------
A host nobody has attached to for ORPHAN_AFTER seconds, whose CLI has printed
nothing in that time either, ends the CLI and goes. A restart takes seconds; a
server that has been gone for hours is not coming back for this session.
"""
import argparse
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

try:
    import atomic
except ImportError:                      # run as the host's own script: workbench/ is not on the path
    sys.path.append(str(Path(__file__).resolve().parents[1]))
    import atomic

STATE_DIR = Path.home() / ".claude" / "workbench-agent"
ROOT = Path(__file__).resolve().parents[2]           # the checkout this file is in
LIVE_ROOT = Path(__file__).resolve().parents[2]       # owner of legacy registry files
BUFFER_FRAMES = 20000            # ~ a long turn of token deltas; gap beyond it
LINGER_AFTER_EXIT = 600          # seconds to wait for a client to take the exit
DRAIN_S = 5.0                    # most a CLI's exit waits for its last stdout/stderr lines
ORPHAN_AFTER = int(os.environ.get("WB_AGENTHOST_ORPHAN") or 2 * 3600)
DETACHED = (0x00000008 | 0x00000200 | 0x01000000) if os.name == "nt" else 0     # DETACHED | NEW_GROUP | BREAKAWAY
BREAKAWAY = 0x01000000 if os.name == "nt" else 0
NEW_SESSION = os.name != "nt"          # POSIX: its own session, so it is not a child of the server's terminal/group
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _reap(proc):
    """POSIX: a host that ends while this server lives stays a zombie until someone waits on it, and a zombie
    still passes `is_running()`. Windows has no zombies."""
    if os.name != "nt":
        threading.Thread(target=proc.wait, daemon=True, name="host-reap").start()
    return proc


def _norm(p):
    return os.path.normcase(os.path.abspath(str(p)))


def _slug(root):
    return hashlib.sha1(_norm(root).encode("utf-8")).hexdigest()[:12]


def registry(key, root=None, state=None):
    """Where this checkout's host for `key` is registered."""
    return Path(state or STATE_DIR) / "hosts" / _slug(root or ROOT) / f"{key}.host.json"


def _legacy(key, root=None, state=None):
    """The pre-scoping file, honoured only for the live checkout."""
    if _norm(root or ROOT) != _norm(LIVE_ROOT):
        return None
    return Path(state or STATE_DIR) / f"{key}.host.json"


def _close(*hs):
    for h in hs:
        if h is not None:
            try: h.close()
            except OSError: pass


def _read_json(p):
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(p, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(p, json.dumps(obj))       # a tmp per pid+thread: the server and the host write this file at once


def _names(cmd, reg):
    """The command line runs this script, for this registry file when known.
    A scoped host carries `--reg <file>`, so its root folder and key are on it."""
    if "agenthost.py" not in cmd:
        return False
    if reg is None or reg.parent.parent.name != "hosts":
        return True
    return reg.parent.name in cmd and reg.name in cmd


def _pid_is_host(pid, reg=None):
    """Alive AND running this script -- a recycled pid must not pass."""
    if not pid:
        return False
    try:
        import psutil
    except ImportError:
        psutil = None
    if psutil is not None:
        # psutil's answer is final: a gone pid is not worth a PowerShell call
        try:
            return _names(" ".join(psutil.Process(int(pid)).cmdline() or []), reg)
        except (psutil.Error, ValueError, TypeError, OSError):
            return False
    try:
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                capture_output=True, text=True, timeout=20, startupinfo=si, creationflags=NO_WINDOW)
            return _names(r.stdout or "", reg)
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


# ── the server side: launch, find, and a Popen-shaped proxy ───────────────

def _kill_pid_tree(pid):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))],
                           capture_output=True, creationflags=NO_WINDOW)
        else:
            _sigkill_tree(pid)
        return True
    except Exception:
        return False


def _sigkill_tree(pid):
    """POSIX's taskkill /F /T: `pid` and every process under it (the CLI's Bash commands, its MCP servers). The tree is
    listed before the kill, which reparents it out of reach; the root goes first so it cannot start another."""
    try:
        import psutil
        from panes._procs import owned_descendants        # workbench/ is on the path in the server and in this script
        tree = owned_descendants(psutil.Process(int(pid)))
    except Exception:
        tree = []
    os.kill(int(pid), 9)
    for p in tree:
        try:
            p.kill()
        except Exception:
            pass


CREDENTIALS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# Agents never reach the owner's sound server (tools/streamguard.NO_OWNER_AUDIO, 24-11): their Playwright browsers opened an output stream on his
# PipeWire per page with a ping, and every new stream reset his Discord Go Live's bandwidth estimate to 600 kb/s (31 of 46 resets in
# 14 min). A pane whose spec env names these keys gets its own value; a voice worker runs `env -u PULSE_SERVER -u PIPEWIRE_REMOTE <cmd>`.
NO_OWNER_AUDIO = {"PULSE_SERVER": "unix:/nonexistent/pulse", "PIPEWIRE_REMOTE": "/nonexistent/pipewire"}


def child_env(base, delta):
    """The CLI's environment: `base` WITHOUT an inherited Anthropic credential, plus `delta` (API
    credits only where a pane asks for them, panes/apibilling.py). A delta naming WB_APIKEY_FILE gets the key read from
    that file now, so the spec file on disk holds the path, never the key. A file with no key raises: a process labelled
    api must not quietly run on something else. The local model's own key comes in the delta and is kept. NO_OWNER_AUDIO
    replaces the sound server the server's environment names."""
    env = {k: v for k, v in dict(base).items() if k not in CREDENTIALS}
    env.update(NO_OWNER_AUDIO)
    env.update({k: str(v) for k, v in (delta or {}).items()})
    f = env.pop("WB_APIKEY_FILE", None)
    if f:
        try:
            k = Path(f).read_text(encoding="utf-8").strip()
        except OSError:
            k = ""
        if not k:
            raise RuntimeError("api billing asked for, but the API key file is empty or missing")
        env["ANTHROPIC_API_KEY"] = k
    return env


def child_nice(front):
    """preexec_fn: a background CLI starts at nice 19 (autonice renices a host too late for `agy`); None for the owner's own."""
    if front or not hasattr(os, "setpriority"):
        return None
    return lambda: os.setpriority(os.PRIO_PROCESS, 0, 19)


def launch(key, argv, cwd, env, wait=15.0, state=None, extra=None, front=False):
    """Start a host for `key` running `argv`; return its registry entry once
    it is listening. Raises RuntimeError if it does not come up in `wait` s.

    `env` is ADDED to the environment the host inherits from this process;
    only that delta is written to disk. `extra` rides in the entry (the pane's
    project, so a restarted server can rebuild the session). `front`: one of the owner's own panes, which runs in
    wbfront.slice instead of the workers' capped one (panes/agentbox.py)."""
    old = find(key, state=state)
    if old:
        stop(old)                    # one host per key: never orphan a live CLI
    reg = registry(key, state=state)
    spec = {"key": key, "root": str(ROOT), "hid": secrets.token_hex(6),
            "argv": [str(a) for a in argv], "cwd": str(cwd),
            "env": {k: str(v) for k, v in (env or {}).items()},
            "token": secrets.token_urlsafe(32), "created": time.time(), "front": bool(front),
            **(extra or {})}
    _write_json(reg, spec)
    log = reg.with_suffix(".log")
    pyw = Path(sys.executable)
    # pythonw when we have it: a console python would flash a window
    cand = pyw.with_name("pythonw.exe")
    exe = str(cand if cand.exists() else pyw)
    cmd = [exe, str(Path(__file__).resolve()), "serve", "--key", key, "--reg", str(reg)]

    def spawn(argv):
        with open(log, "a", encoding="utf-8") as lf:
            try:
                return _reap(subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                                              creationflags=DETACHED | NO_WINDOW, close_fds=True,
                                              start_new_session=NEW_SESSION))
            except OSError:
                # A job that forbids breakaway refuses the whole spawn. Without it
                # the host still outlives a killed server; only that job's own
                # teardown would take it down.
                return _reap(subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=lf, stderr=lf,
                                              creationflags=(DETACHED & ~BREAKAWAY) | NO_WINDOW, close_fds=True,
                                              start_new_session=NEW_SESSION))
    from . import agentbox               # here: this file also runs as the host's own script
    boxed = agentbox.wrap(cmd, key, spec["hid"], front=front)      # outside the server's memory box (panes/agentbox.py)
    proc, since = spawn(boxed), time.time()
    end = since + wait
    while time.time() < end:
        m = _read_json(reg)
        if m and m.get("token") == spec["token"] and m.get("port") and m.get("pid"):
            return dict(m, reg=str(reg))
        if m and m.get("error"):
            raise RuntimeError(f"agent host failed: {m['error']}")
        if agentbox.wrapped(boxed) and _box_failed(proc, since):
            boxed = cmd                  # no scope to be had: a plain start beats no agent
            proc = spawn(cmd)
        time.sleep(0.1)
    _reap_late(reg, spec["token"], proc)
    raise RuntimeError(f"agent host for {key} did not come up in {wait:.0f}s "
                       f"(see {log})")


LATE_S = 180.0      # how long a host that missed `launch`'s wait is watched for


def _reap_late(reg, token, proc, patience=LATE_S, poll=0.5):
    """A host that missed `launch`'s wait is given up on, and the pane starts its CLI directly. One that comes up after
    all would run a second CLI on the same session id (12-11 19:17: the front pane's host came up at 15.3 s under memory
    pressure, its TUI idle beside the direct one for the rest of the evening). Stopped as soon as it registers; a
    newer launch for the key (another token) is left alone. Runs in a thread: the pane does not wait on it."""
    def watch():
        end = time.time() + patience
        while time.time() < end:
            m = _read_json(reg)
            if m and m.get("token") != token:
                return
            if m and m.get("port") and m.get("pid"):
                stop(dict(m, reg=str(reg)))
                return
            if proc.poll() is not None and not (m and m.get("pid")):
                return
            time.sleep(poll)
        if proc.poll() is None:                     # still not up: it never will be
            _kill_pid_tree(proc.pid)
    threading.Thread(target=watch, daemon=True, name="agenthost-late").start()


def _box_failed(proc, since, patience=5.0):
    """systemd-run ended without a host, or still hangs on the user manager after `patience` s. A scope execs its
    command, so past that point this process is the host and its `comm` says so."""
    if proc.poll() is not None:
        return True
    if time.time() - since < patience:
        return False
    try:
        stuck = Path(f"/proc/{proc.pid}/comm").read_text(encoding="utf-8").strip() == "systemd-run"
    except OSError:
        return False
    if stuck:
        proc.kill()
    return stuck


def stop(entry, wait=8.0):
    """End a live host's CLI, and with it the host. Falls back to the tree."""
    reg = Path(entry["reg"]) if entry.get("reg") else None
    p = None
    try:
        p = Proxy(entry["key"], entry, since=1 << 62)
        p.kill()
        p.wait(timeout=wait)
    except Exception:
        pass
    finally:
        if p is not None:
            p.detach()
    if _pid_is_host(entry.get("pid"), reg):
        _kill_pid_tree(entry["pid"])


def find(key, root=None, state=None):
    """The registry entry of a LIVE host for `key` in this checkout, else None."""
    for reg in (registry(key, root, state), _legacy(key, root, state)):
        if reg is None:
            continue
        m = _read_json(reg)
        if not m or not m.get("port") or not m.get("token"):
            continue                    # absent, or a launch still starting up
        if _pid_is_host(m.get("pid"), reg):
            return dict(m, key=m.get("key") or key, reg=str(reg))
        try:
            reg.unlink()                # its host was killed outright (Stop, a crash)
        except OSError:
            pass
    return None


def find_all(root=None, state=None):
    out = {}
    dirs = [registry("x", root, state).parent]
    leg = _legacy("x", root, state)
    if leg is not None:
        dirs.append(leg.parent)
    for d in dirs:
        for p in (d.glob("*.host.json") if d.exists() else []):
            key = p.name[:-len(".host.json")]
            m = out.get(key) or find(key, root, state)
            if m:
                out[key] = m
    return out


class _Stdin:
    def __init__(self, proxy):
        self._p = proxy

    def write(self, s):
        # A pipe to a dead process raises; so must this, or a prompt written
        # into a closed socket vanishes with nothing on screen to say so.
        if not self._p._send({"t": "in", "d": s}):
            raise OSError("the agent host connection is closed")
        return len(s)

    def flush(self):
        pass

    def close(self):
        pass


class _Lines:
    """An iterable of lines, fed from a queue, ending on the exit frame.

    `last_seq` is the host sequence number of the line most recently handed
    out, so a consumer can record exactly how far it has got."""
    def __init__(self):
        self.q = deque()
        self.cv = threading.Condition()
        self.done = False
        self.last_seq = 0

    def put(self, line, seq=0):
        with self.cv:
            self.q.append((seq, line))
            self.cv.notify()

    def end(self):
        with self.cv:
            self.done = True
            self.cv.notify_all()

    def __iter__(self):
        while True:
            with self.cv:
                while not self.q and not self.done:
                    self.cv.wait(1.0)
                if self.q:
                    self.last_seq, line = self.q.popleft()
                else:
                    return
            # A consumer can pause indefinitely between next() calls. Holding
            # cv across yield blocks the socket pump, including its exit frame.
            yield line


class Proxy:
    """Looks enough like a subprocess.Popen for agent.py to not know.

    .pid is the HOST's pid on purpose: `taskkill /T` on it takes the CLI tree
    with it, which is what every kill path in agent.py already does with the
    pid it has. `keeper` lets the few places that must behave differently (a
    server shutting down detaches instead of killing) tell the two apart.
    """
    keeper = True

    def __init__(self, key, entry, since=0, on_gap=None):
        self.key = key
        self.entry = entry
        self.reg = Path(entry["reg"]) if entry.get("reg") else None
        self.hid = entry.get("hid") or ""
        self.pid = int(entry["pid"])
        self.cli_pid = entry.get("cli_pid")
        self.returncode = None
        self.seq = int(since or 0)          # last frame seq we have consumed
        self.init_seen = False
        self.gap = False
        self.stdin = _Stdin(self)
        self.stdout = _Lines()
        self.stderr = _Lines()
        self._exit = threading.Event()
        self._wl = threading.Lock()
        self._sock = socket.create_connection(("127.0.0.1", int(entry["port"])), timeout=10)
        self._f = None
        try:
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._f = self._sock.makefile("rwb", buffering=0)
            self._send({"t": "hi", "token": entry["token"], "since": self.seq})
            hello = json.loads(self._f.readline().decode("utf-8", "replace") or "{}")
            if not isinstance(hello, dict) or hello.get("t") != "hello":
                raise RuntimeError(f"agent host refused: {hello.get('error') if isinstance(hello, dict) else hello}")
            self.init_seen = bool(hello.get("init_seen"))
            self.cli_pid = hello.get("cli_pid", self.cli_pid)
            self.gap = bool(hello.get("gap"))
            if self.gap and on_gap:
                on_gap(hello)
            self._sock.settimeout(None)
        except BaseException:
            _close(self._f, self._sock)
            raise
        threading.Thread(target=self._pump, daemon=True,
                         name=f"agenthost-proxy-{key}").start()

    def _send(self, obj):
        data = (json.dumps(obj) + "\n").encode("utf-8")
        with self._wl:
            try:
                self._f.write(data)
                return True
            except (OSError, ValueError):       # ValueError: the file is closed
                return False

    def _pump(self):
        try:
            for raw in self._f:
                try:
                    fr = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(fr, dict):
                    continue
                t = fr.get("t")
                if "seq" in fr:
                    try:
                        self.seq = int(fr["seq"])
                    except (ValueError, TypeError):
                        pass
                if t == "out":
                    self.stdout.put(fr.get("d", ""), self.seq)
                elif t == "err":
                    self.stderr.put(fr.get("d", ""), self.seq)
                elif t == "exit":
                    self.returncode = fr.get("rc")
                    if self.returncode is None:
                        self.returncode = -1
                    break
        except OSError:
            pass
        finally:
            # A dropped socket with no exit frame is NOT the CLI dying: the
            # host still has it. poll() stays None and agent.py's reader
            # threads end; a reattach builds a new Proxy from the registry.
            self.stdout.end()
            self.stderr.end()
            self._exit.set()
            _close(self._f, self._sock)

    # ── the Popen face ──
    def host_alive(self):
        return _pid_is_host(self.pid, self.reg)

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if self._exit.is_set() and not self.host_alive():
            self.returncode = -1            # host gone without telling us
        return self.returncode

    def wait(self, timeout=None):
        self._exit.wait(timeout)
        if self.returncode is None and timeout is not None and not self._exit.is_set():
            raise subprocess.TimeoutExpired("agenthost", timeout)
        return self.poll()

    def kill(self):
        if not self._send({"t": "kill"}):
            self.hard_kill()                # no socket: take the tree instead

    terminate = kill

    def hard_kill(self):
        """The host and its CLI tree, without asking. A kill frame is better
        (the exit is reported); this is for when nobody can hear one."""
        if self.host_alive():
            _kill_pid_tree(self.pid)

    def detach(self):
        """Close our end and leave the CLI running under its host."""
        try: self._sock.shutdown(socket.SHUT_RDWR)
        except OSError: pass
        _close(self._sock)


def follow(owner):
    """(line, frame) for each stdout line of `owner.proc`, for a bridge client
    (Codex, Gemini) that reads its process itself.

    `frame` is (hid, seq) of the host frame the line came from, or None for a
    process of its own. A host-kept process whose socket dropped while its
    host lives is not an exit: `owner.reconnect(proxy)` gives a new Proxy from
    the last frame read, or None to give up, and reading goes on there. The
    owner's stderr drain (`owner._stderr`) is restarted on the new proxy."""
    while True:
        p = owner.proc
        kept = getattr(p, "keeper", False) is True
        for line in p.stdout:
            yield line, ((p.hid, p.stdout.last_seq) if kept else None)
        if not kept or owner.closed or p.returncode is not None or not owner.reconnect:
            return
        q = owner.reconnect(p)
        if q is None:
            return
        owner.proc = q
        threading.Thread(target=owner._stderr, daemon=True).start()


# ── the host itself ────────────────────────────────────────────────────────

def launch_settings(spec):
    """STARTUPINFO and extra creation flags for the CLI a spec describes.

    Every CLI starts hidden. A spec with `"console": "hidden"` (agy, see
    gemini_bridge._hidden_startup) also gets a NEW console, started SW_HIDE,
    so the PowerShell/cmd its updater starts inherit it instead of opening a
    visible one."""
    if os.name != "nt":
        return None, 0
    si = subprocess.STARTUPINFO()
    si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
    si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    if spec.get("console") == "hidden":
        # console-ok: deliberately hidden; descendants inherit it instead of flashing one.
        return si, getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    return si, 0


class Host:
    def __init__(self, key, reg=None):
        self.key = key
        self.reg = Path(reg) if reg else registry(key)
        if not reg and not self.reg.exists():
            leg = _legacy(key)
            if leg is not None and leg.exists():
                self.reg = leg
        self.spec = _read_json(self.reg) or {}
        if not self.spec.get("argv"):
            raise SystemExit(f"no launch spec in {self.reg}")
        self.token = self.spec["token"]
        self.seq = 0
        self.buf = deque(maxlen=BUFFER_FRAMES)   # frames, each with its seq
        self.dropped = 0
        self.lock = threading.RLock()
        self.client = None                      # (sock, wfile)
        self.init_seen = False
        self.exit_rc = None
        self.exit_taken = threading.Event()
        self.proc = None
        self.last_client = self.last_out = time.time()

    def log(self, msg):
        print(time.strftime("%H:%M:%S"), msg, flush=True)

    # ── frames out ──
    def emit(self, fr):
        with self.lock:
            self.last_out = time.time()
            self.seq += 1
            fr["seq"] = self.seq
            if len(self.buf) == self.buf.maxlen:
                self.dropped += 1
            self.buf.append(fr)
            c = self.client
            if c:
                self._write(c, fr)

    def _write(self, c, fr):
        try:
            c[0].sendall((json.dumps(fr) + "\n").encode("utf-8"))
            if fr.get("t") == "exit":
                self.exit_taken.set()
        except OSError:
            self._drop_client(c)

    def _drop_client(self, c):
        with self.lock:
            if self.client is c:
                self.client = None
                self.last_client = time.time()
        try: c[0].shutdown(socket.SHUT_RDWR)
        except OSError: pass
        _close(c[1], c[0])

    # ── the CLI ──
    def start_cli(self):
        env = child_env(os.environ, self.spec.get("env") or {})
        si, console = launch_settings(self.spec)
        self.proc = subprocess.Popen(
            self.spec["argv"], cwd=self.spec.get("cwd") or None,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
            startupinfo=si, preexec_fn=child_nice(self.spec.get("front")),
            creationflags=NO_WINDOW | console)  # console-ok: only a "hidden" spec, started SW_HIDE
        self.readers = [threading.Thread(target=self._read, args=(kind, f), daemon=True)
                        for kind, f in (("out", self.proc.stdout), ("err", self.proc.stderr))]
        for t in self.readers:
            t.start()
        threading.Thread(target=self._waitexit, daemon=True).start()

    def _read(self, kind, f):
        try:
            for line in f:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                if kind == "out" and not self.init_seen and line.startswith("{"):
                    self.init_seen = True
                    self._update_reg(init_seen=True)
                self.emit({"t": kind, "d": line})
        except (OSError, ValueError):
            pass

    def _waitexit(self):
        rc = self.proc.wait()
        # The readers drain first: a line framed after `exit` is never read (Proxy._pump stops there), and a fixed 0.3 s lost
        # the CLI's last lines (its result, the stderr that says why it died) on a loaded machine. Bounded: a process the
        # CLI left behind may hold its pipes open.
        for t in getattr(self, "readers", ()):
            t.join(DRAIN_S)
        self.exit_rc = rc
        self._update_reg(exit_rc=rc, exited=time.time())
        self.emit({"t": "exit", "rc": rc})
        self.log(f"cli exited rc={rc}")
        # linger for a client to take the exit, then clean up and go
        t0 = time.time()
        while time.time() - t0 < LINGER_AFTER_EXIT and not self.exit_taken.is_set():
            time.sleep(0.5)
        with self.lock:
            m = _read_json(self.reg)
            # a replacement host may already own this key's file
            if not m or m.get("token") == self.token:
                try:
                    self.reg.unlink()
                except OSError:
                    pass
            if self.client:
                self._drop_client(self.client)
        os._exit(0)

    def _orphan_watch(self):
        """End a CLI nobody has attached to, or heard from, in ORPHAN_AFTER."""
        while self.exit_rc is None:
            time.sleep(min(30, ORPHAN_AFTER))
            with self.lock:
                attached = self.client is not None
                quiet = time.time() - max(self.last_client, self.last_out)
            if not attached and quiet > ORPHAN_AFTER and self.exit_rc is None:
                self.log(f"no server for {quiet:.0f}s and no output: ending the CLI")
                self._kill_cli()
                return

    def _update_reg(self, **kw):
        # Early stdout and listener startup can publish at the same time.
        # Keep either update from replacing the other's registry fields.
        with self.lock:
            m = _read_json(self.reg) or dict(self.spec)
            if m.get("token") not in (None, self.token):
                return                          # replaced: not ours to write
            m.update(kw)
            try:
                _write_json(self.reg, m)
            except OSError:
                pass

    # ── clients ──
    def serve(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]
        self.start_cli()
        self._update_reg(pid=os.getpid(), port=port, cli_pid=self.proc.pid,
                         started=time.time())
        self.log(f"listening on {port}, cli pid {self.proc.pid}")
        threading.Thread(target=self._orphan_watch, daemon=True).start()
        while True:
            s, _ = srv.accept()
            threading.Thread(target=self._client, args=(s,), daemon=True).start()

    def _client(self, s):
        s.settimeout(15)
        rf = wf = None
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            rf = s.makefile("rb", buffering=0)
            wf = s.makefile("wb", buffering=0)
            hi = json.loads(rf.readline().decode("utf-8", "replace") or "{}")
            if not isinstance(hi, dict):
                raise ValueError("non-dict hi")
            since = int(hi.get("since") or 0)
        except (OSError, ValueError, TypeError):
            _close(rf, wf, s)
            return
        if hi.get("t") != "hi" or not secrets.compare_digest(
                str(hi.get("token", "")), self.token):
            try: wf.write(b'{"t":"no","error":"bad token"}\n')
            except OSError: pass
            _close(rf, wf, s)
            self.log("rejected a client: bad token")
            return
        s.settimeout(None)
        c = (s, wf)
        with self.lock:
            old, self.client = self.client, c
            self.last_client = time.time()
            replay = [fr for fr in self.buf if fr["seq"] > since]
            oldest = self.buf[0]["seq"] if self.buf else self.seq + 1
            gap = since + 1 < oldest and since < self.seq
            hello = {"t": "hello", "pid": os.getpid(), "cli_pid": self.proc.pid,
                     "init_seen": self.init_seen, "seq": self.seq, "gap": gap,
                     "dropped": self.dropped}
            # Keep hello/replay and live frames in one sequence on the wire.
            self._write(c, hello)
            for fr in replay:
                self._write(c, fr)
        if old:
            self._drop_client(old)
        self.log(f"client attached since={since} replayed={len(replay)} gap={gap}")
        try:
            for raw in rf:
                try:
                    fr = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(fr, dict):
                    continue
                t = fr.get("t")
                if t == "in":
                    try:
                        self.proc.stdin.write(fr.get("d", ""))
                        self.proc.stdin.flush()
                    except (OSError, ValueError):
                        pass
                elif t == "kill":
                    self.log("kill requested")
                    self._kill_cli()
        except OSError:
            pass
        finally:
            rf.close()
            self._drop_client(c)
            self.log("client detached")

    def _kill_cli(self):
        p = self.proc
        if p and p.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                               capture_output=True, creationflags=NO_WINDOW)
            else:
                try:
                    _sigkill_tree(p.pid)
                except OSError:
                    pass                        # it ended between poll() and the kill


def _main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--key", required=True)
    s.add_argument("--reg", default="", help="registry file (scoped hosts always pass it)")
    sub.add_parser("list")
    k = sub.add_parser("kill"); k.add_argument("key")
    a = ap.parse_args()
    if a.cmd == "serve":
        Host(a.key, a.reg or None).serve()
        return 0
    if a.cmd == "list":
        for key, m in sorted(find_all().items()):
            print(f"{key:24} host {m.get('pid'):>6}  cli {m.get('cli_pid'):>6}  "
                  f"port {m.get('port')}  init={m.get('init_seen', False)}")
        return 0
    if a.cmd == "kill":
        m = find(a.key)
        if not m:
            print("no live host for", a.key)
            return 1
        stop(m)
        print("stopped")
        return 0


if __name__ == "__main__":
    sys.exit(_main())
