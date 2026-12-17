"""The server's own log, and its errors as records Ops can show (2026-10-05).

"I don't want to be the one who notices what the fuck is
going wrong". Until this module the server ran under pythonw with stdout and
stderr sent to nowhere (launch.pyw used DEVNULL), so every traceback on the
live server was lost and a failing route was only ever a dead button.

Two files per checkout, in `<checkout>/.workbench/logs/` (gitignored):

    server.log     everything the process prints, each line time-stamped,
                   rotated by size: server.log + .1 .. .4, 2 MB each
    errors.jsonl   one JSON line per unhandled exception: when, where (the
                   route or the thread), type, message, the last 8 frames.
                   The same error repeated within a minute is one group with
                   a count: later lines carry the group id and the new count.

`install()` runs first thing in server.main(), so it holds however the server
was started: launch.pyw, the scheduled task, a terminal, or the self-restart
autoreload.py does on `sys.orig_argv`. A scratch or twin server writes into its
own checkout, never the live one. `WB_LOG_DIR` moves both files.

Each write opens, appends and closes. Two processes share the files during a
self-restart, and Windows will not rename a file another process holds open,
so a handle kept open would stop rotation for good.

Never logged: request bodies, cookies, headers, query strings (the remote door
takes its secret as `?t=`). A record names the route by its path only, and any
cookie, header or body value that turns up in a message or a frame is replaced
before it is written.
"""
import hashlib
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import unquote_plus

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                      # the checkout this server runs from
MAX_BYTES = 2 * 1024 * 1024
KEEP = 5                                # server.log and four older ones
WINDOW_S = 60                           # identical errors within this collapse
FRAMES = 8
FLUSH_S = 1.0                           # how soon a repeat count reaches disk
ERRORS_MAX_BYTES = 2 * 1024 * 1024      # errors.jsonl rotates once, to .1
MIN_SECRET = 6                          # shorter values are too common to scrub
LONG_TEXT = 24                          # a body string this long (a prompt) is scrubbed anywhere
SENSITIVE = ("cookie", "auth", "token", "secret", "key", "session", "password")

_LOCK = threading.RLock()
_DIR = None
_GROUPS = {}                            # signature -> live group dict
_DIRTY = set()
_TIMER = [None]
_LOCAL = threading.local()
_SECRETS = set()                        # scrubbed from every line (secret())
_PROBE = threading.local()              # set while this thread serves the red-team walk (probing())


def log_dir():
    return _DIR or Path(os.environ.get("WB_LOG_DIR") or ROOT / ".workbench" / "logs")


def _rotate(path, keep):
    """path -> path.1 -> ... -> path.<keep-1>; the oldest falls off. A rename
    another process blocks is retried on the next write."""
    try:
        for i in range(keep - 1, 0, -1):
            src = path.with_name(f"{path.name}.{i - 1}") if i > 1 else path
            dst = path.with_name(f"{path.name}.{i}")
            if src.exists():
                src.replace(dst)            # replace() overwrites dst on Windows too
    except OSError:
        pass


def _append(path, text, max_bytes, keep):
    with _LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size + len(text) > max_bytes:
                _rotate(path, keep)
            with open(path, "a", encoding="utf-8", errors="replace") as f:
                f.write(text)
        except OSError:
            pass


def secret(*values):
    """Values never to reach either file: the remote door's token and the
    cookie it becomes. server.main() prints both in its banner."""
    _SECRETS.update(v for v in values if isinstance(v, str) and len(v) >= MIN_SECRET)


def write(text):
    """Append lines to server.log, each stamped with the local time."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    text = _scrub(text, ())
    lines = text.splitlines() or [""]
    _append(log_dir() / "server.log",
            "".join(f"{stamp} {ln}\n" for ln in lines), MAX_BYTES, KEEP)


class _Stream:
    """sys.stdout / sys.stderr: whole lines go to server.log (a print() is two
    writes, and threads interleave, so each thread keeps its own partial line),
    and on to the original stream when there was one: a terminal, or the pipe
    a scratch harness reads."""
    encoding = "utf-8"
    errors = "replace"

    def __init__(self, name, orig):
        self.name, self.orig = name, orig

    def write(self, s):
        if not isinstance(s, str):
            s = str(s)
        if self.orig is not None:
            try:
                self.orig.write(s)
            except Exception:           # noqa: BLE001 - a closed pipe must not stop the log
                pass
        buf = getattr(_LOCAL, self.name, "") + s
        if "\n" in buf:
            done, buf = buf.rsplit("\n", 1)
            write(done)
        if len(buf) > 65536:            # a progress bar's \r updates never end the line: flush, never hoard
            write(buf)
            buf = ""
        setattr(_LOCAL, self.name, buf)
        return len(s)

    def flush(self):
        buf = getattr(_LOCAL, self.name, "")
        if buf:
            setattr(_LOCAL, self.name, "")
            write(buf)
        if self.orig is not None:
            try:
                self.orig.flush()
            except Exception:           # noqa: BLE001
                pass

    def isatty(self):
        return False

    def writable(self):
        return True


def _git_head():
    """The commit this checkout is on, read from .git without a subprocess."""
    try:
        g = ROOT / ".git"
        if g.is_file():                 # a worktree: "gitdir: <path>"
            g = Path(g.read_text(encoding="utf-8").split(":", 1)[1].strip())
        head = (g / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head[:10]
        ref = head[5:]
        common = g
        if (g / "commondir").is_file():
            common = (g / (g / "commondir").read_text(encoding="utf-8").strip()).resolve()
        for base in (g, common):
            if (base / ref).is_file():
                return f"{(base / ref).read_text(encoding='utf-8').strip()[:10]} ({ref.rsplit('/', 1)[-1]})"
        packed = common / "packed-refs"
        if packed.is_file():
            for ln in packed.read_text(encoding="utf-8").splitlines():
                if ln.endswith(" " + ref):
                    return f"{ln[:10]} ({ref.rsplit('/', 1)[-1]})"
    except (OSError, IndexError):
        pass
    return "?"


def install(directory=None):
    """Point stdout, stderr and both excepthooks at the log, and write the
    startup line: pid, argv, git head, python. Safe to call twice."""
    global _DIR
    if directory is not None:
        _DIR = Path(directory)
    if not isinstance(sys.stdout, _Stream):
        sys.stdout = _Stream("out", sys.stdout)
    if not isinstance(sys.stderr, _Stream):
        sys.stderr = _Stream("err", sys.stderr)
    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook
    try:                                # a hard crash (no Python traceback) too
        import faulthandler
        log_dir().mkdir(parents=True, exist_ok=True)
        faulthandler.enable(open(log_dir() / "fault.log", "a", encoding="utf-8"))
    except (OSError, RuntimeError, ValueError):
        pass
    write(f"=== start pid {os.getpid()} | argv {json.dumps(sys.argv)} | git {_git_head()} "
          f"| python {sys.version.split()[0]} ({Path(sys.executable).name})")


def _echo(t, e, tb):
    """The traceback for a terminal, if there is one; record() already put it
    in server.log, so it does not go through the log stream twice."""
    err = sys.stderr.orig if isinstance(sys.stderr, _Stream) else sys.stderr
    if err is not None:
        try:
            traceback.print_exception(t, e, tb, file=err)
        except Exception:               # noqa: BLE001
            pass


def _sys_hook(t, e, tb):
    record("main", e, tb)
    _echo(t, e, tb)


def _thread_hook(args):
    if args.exc_type is SystemExit:
        return
    name = getattr(args.thread, "name", None) or "?"
    record(f"thread {name}", args.exc_value, args.exc_traceback)
    _echo(args.exc_type, args.exc_value, args.exc_traceback)


# ── error records ─────────────────────────────────────────────────────────
def _sensitive(name):
    return any(w in str(name).lower() for w in SENSITIVE)


def secrets_of(handler=None, body=None):
    """The values a request carried that must never reach a file: cookies and
    any header, query or body field named like a credential, plus every long
    body string (a prompt). Short ordinary values (a project name) stay, so a
    message still reads."""
    out = set()
    if handler is not None:
        try:
            for k, v in (handler.headers or {}).items():
                if not _sensitive(k):
                    continue
                out.add(v)
                for part in v.split(";"):
                    out.add(part.strip())
                    out.add(part.split("=", 1)[-1].strip())
        except Exception:               # noqa: BLE001
            pass
        q = str(getattr(handler, "path", "") or "").partition("?")[2]
        for part in q.split("&"):
            k, _, v = part.partition("=")
            if _sensitive(k) or k == "t" or len(v) >= LONG_TEXT:
                out.update((v, unquote_plus(v)))   # a route sees the decoded value, so a message holds that one

    def walk(v, k=""):
        if isinstance(v, str):
            if _sensitive(k) or len(v) >= LONG_TEXT:
                out.add(v)
        elif isinstance(v, dict):
            for kk, x in v.items():
                walk(x, kk)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x, k)
    walk(body)
    return sorted((s for s in out if isinstance(s, str) and len(s) >= MIN_SECRET),
                  key=len, reverse=True)


def _scrub(text, secrets):
    for s in (*secrets, *_SECRETS):
        if s in text:
            text = text.replace(s, "[redacted]")
    return text


def _rel(path):
    """Checkout files relative to it; anything else (the standard library)
    by its last two parts, which is all a reader needs to place it."""
    try:
        return Path(path).resolve().relative_to(ROOT).as_posix()
    except (ValueError, OSError):
        return "/".join(Path(path).parts[-2:])


def probing(on):
    """The request in this thread comes from the red-team walk's throwaway device (guests.add_device probe=True, set by the guest door). Its bare and
    bent requests are refused on purpose, so a ValueError (a route turning down its input) is a log line, not an error group: 13 of them at 16:27
    on 18-11 woke the errors-spike watcher and the fixer. Any other exception type it meets is still recorded."""
    _PROBE.on = bool(on)


def record(where, exc, tb=None, secrets=()):
    """One unhandled exception. Writes a JSON line for a new group at once; a
    repeat within WINDOW_S only bumps the count, which reaches disk within
    FLUSH_S. Never raises."""
    if getattr(_PROBE, "on", False) and isinstance(exc, ValueError):
        try:
            write(f"[probe] {str(where)[:200]}: {type(exc).__name__}: {_scrub(str(exc), secrets)[:200]} (red-team walk, refused on purpose)\n")
        except Exception:               # noqa: BLE001
            pass
        return None
    try:
        tb = tb if tb is not None else getattr(exc, "__traceback__", None)
        frames = [{"file": _rel(f.filename), "line": f.lineno, "fn": f.name,
                   "code": _scrub((f.line or "").strip(), secrets)[:200]}
                  for f in traceback.extract_tb(tb)[-FRAMES:]]
        etype = type(exc).__name__
        msg = _scrub(str(exc), secrets)[:500]
        where = str(where)[:200]
        sig = hashlib.blake2b(json.dumps(
            [where, etype, msg, [(f["file"], f["line"], f["fn"]) for f in frames]]).encode(),
            digest_size=8).hexdigest()
        now = time.time()
        with _LOCK:
            g = _GROUPS.get(sig)
            if g and now - g["first"] < WINDOW_S:
                g["count"] += 1
                g["last"] = now
                _DIRTY.add(sig)
                _arm()
                return g["id"]
            g = {"id": f"{sig}-{os.getpid()}-{time.perf_counter_ns()}", "first": now, "last": now, "count": 1,
                 "where": where, "type": etype, "message": msg, "frames": frames,
                 "pid": os.getpid()}
            _GROUPS[sig] = g
            for k in [k for k, v in _GROUPS.items() if now - v["first"] >= WINDOW_S]:
                if k not in _DIRTY:
                    _GROUPS.pop(k, None)
            _line(g)
        text = "".join(traceback.format_exception(type(exc), exc, tb))
        write(f"ERROR {where}: {etype}: {msg}\n{_scrub(text, secrets)}")
        return g["id"]
    except Exception:                   # noqa: BLE001 - the logger never takes the server down
        return None


def _line(g):
    _append(log_dir() / "errors.jsonl", json.dumps(g, ensure_ascii=False) + "\n",
            ERRORS_MAX_BYTES, 2)


def _arm():
    if _TIMER[0] is None:
        t = threading.Timer(FLUSH_S, flush)
        t.daemon = True
        t.name = "errlog-flush"
        _TIMER[0] = t
        t.start()


def flush():
    """Write the current count of every group that repeated since its last line."""
    with _LOCK:
        _TIMER[0] = None
        for sig in list(_DIRTY):
            g = _GROUPS.get(sig)
            if g:
                _line(g)
        _DIRTY.clear()


def recent(n=50):
    """The newest n groups, newest first, from disk (so they survive a
    restart) merged with this process's live counts."""
    flush()
    groups = {}
    d = log_dir()
    for p in (d / "errors.jsonl.1", d / "errors.jsonl"):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                for ln in f:
                    try:
                        g = json.loads(ln)
                        groups[g["id"]] = g
                    except (ValueError, KeyError, TypeError):
                        continue
        except OSError:
            continue
    out = sorted(groups.values(), reverse=True,
                 key=lambda g: g["last"] if isinstance(g.get("last"), (int, float)) and not isinstance(g.get("last"), bool) else 0)
    return out[:n]


def latest():
    """For the shell's 3 s poll: when the newest error happened, and how many
    groups there are. Cheap: the file is only read when it changed."""
    p = log_dir() / "errors.jsonl"
    try:
        st = p.stat()
    except OSError:
        return {"last": 0, "groups": 0}
    key = (st.st_mtime_ns, st.st_size)
    if _LATEST[0] != key:
        rows = recent(1000)
        last = rows[0].get("last") if rows else 0
        if not isinstance(last, (int, float)) or isinstance(last, bool):
            last = 0                                # as recent() sorts it
        _LATEST[0], _LATEST[1] = key, {"last": last, "groups": len(rows)}
    return _LATEST[1]


_LATEST = [None, None]
