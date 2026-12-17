"""Code changes go live by themselves (2026-10-05).

"why does every little change always need a full restart
thats the most annoying bottleneck ever ... Completely remove that pain point
from my life". The server now watches its own source and, about two seconds
after the last write, lands the change itself:

  static JS/CSS  open pages ask GET /api/autoreload every few seconds and see
                 which assets moved: a stylesheet is swapped in place, a pane
                 is remounted in its cells, a shell file reloads the page after
                 every cell has written its draft and scroll down (app.js).
  pane Python    server.reload_panes(changed) re-executes the changed modules
                 IN PLACE, every module that binds names from them after them,
                 and moves live objects onto the new classes (swap_classes).
                 The agent pane included: its live tables survive through
                 panes/_live.py keep(), so sessions and their CLIs never notice.
  core Python    server.py, core.py, tools/remote_access.py and anything else
                 the server imported outside panes/: the server restarts
                 itself on the same command line. The replacement loads
                 everything first and only then says it is ready; the old one
                 lets go of the ports, detaches its agent hosts and leaves; the
                 replacement binds (exclusively, retrying until the port is
                 free) and reattaches the hosts. Claude, Codex and Gemini turns
                 keep running in their keeper the whole time (panes/agenthost.py).

Nothing is applied before it passes a check in a separate interpreter:
compile every changed file, then import the modules about to be re-executed.
A broken edit leaves the old code serving and a notice in the UI naming the
file and the error. That file waits on its own (2026-10-06): the rest of its
batch and every later save are applied without it, and a file that waits is
imported by those checks as the server still runs it, so a pane saved while
core.py is broken still reloads. Waiting files are retried after any save
that lands Python, and the save that fixes one applies it. Only a restart
waits for a broken file the server has loaded, because a restart reads every
file from disk.

A project's own module (projects/*/tools/*.py: my-project's `results`, `pg`)
needs neither: its panes import it afresh on each use, so an edit only drops
it from sys.modules (a syntax error still shows). Test code (workbench/test/)
is never source, even when a scratch server imported its harness. A rewrite
with identical bytes (git merge --abort) is no change, and neither is a module
first imported after start.
A restart also waits while a session that would NOT survive it (a local
model, a session whose host failed to start) is mid-turn.
So does it while the owner dictates (2026-10-10, panes/stt.py `dictating`): the page beats
while it records or transcribes push-to-talk, and the restart lands as soon as it stops,
or 60 s after a page stops beating.

WB_AUTORELOAD=0 turns the watcher off. Ops shows on/off and the last apply.
"""
import ast
import atexit
import enum
import gc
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
import uuid
from pathlib import Path

import atomic

HERE = Path(__file__).resolve().parent              # workbench/
WS = HERE.parent
STATIC = HERE / "static"
PROJECTS = WS / "projects"
TESTS = HERE / "test"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# DETACHED | NEW_PROCESS_GROUP | BREAKAWAY_FROM_JOB, as handover.py starts a server;
# the second for a job that forbids breakaway
DETACHED = (0x00000008 | 0x00000200 | 0x01000000 | NO_WINDOW) if os.name == "nt" else 0
DETACHED_IN_JOB = (0x00000008 | 0x00000200 | NO_WINDOW) if os.name == "nt" else 0

DEBOUNCE = float(os.environ.get("WB_AUTORELOAD_DEBOUNCE") or 2.0)   # quiet seconds after the last write
TICK = 0.5                       # seconds between scans (~8 ms each)
LIST_EVERY = 5.0                 # seconds between directory walks; stat-only in between
CHECK_TIMEOUT = 60
READY_TIMEOUT = 120              # a replacement renewing its TLS cert can take a while
BIND_TIMEOUT = 60
# Never source: tests, logs, vendored assets, design mockups, reference copies.
SKIP_DIRS = {"__pycache__", "test", "_logs", "mockups", "reference", "static", "node_modules"}

_CWD = os.getcwd()               # where this server was started, for its replacement

# A replacement learns about the handover through these, and they are removed
# at once so nothing it spawns later (an agent host, its own replacement)
# inherits a stale one.
_HANDOFF = {k: os.environ.pop(k) for k in
            ("WB_RESTART_OF", "WB_RESTART_READY", "WB_RESTART_EXPECT", "WB_RESTART_LAST")
            if k in os.environ}

STATE = {"on": False, "boot": uuid.uuid4().hex[:12], "pid": os.getpid(), "rev": "",
         "notice": None, "last": None, "waiting": None}
_ASSETS = {}                     # static rel path -> "mtime-size"
_LOCK = threading.Lock()
_HANDOVER = threading.Event()    # set while this process hands its ports to a replacement
_HOOKS = {}                      # filled by start(): reload, servers, expect
_WAIT = []                       # [py, why] of a checked restart held back by busy sessions or dictation
_RUNNING = {}                    # loaded .py path -> the bytes the server runs (see _land)


def enabled():
    return os.environ.get("WB_AUTORELOAD", "1") != "0"


def _say(msg):
    print(f"[autoreload] {msg}", flush=True)


def _rel(path):
    try:
        return Path(path).resolve().relative_to(WS).as_posix()
    except ValueError:
        return str(path)


def _norm(path):
    return os.path.normcase(os.path.abspath(str(path)))


def _under(path, folder):
    return _norm(path).startswith(_norm(folder) + os.sep)


# ── what the browser loaded ───────────────────────────────────────────────
def _assets():
    """Tag of every shell and pane asset. Vendored libraries never change under a page."""
    out = {}
    for root, dirs, files in os.walk(STATIC):
        dirs[:] = [d for d in dirs if d != "vendor"]
        for f in files:
            if f.endswith((".js", ".css", ".html")):
                p = os.path.join(root, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out[Path(p).relative_to(STATIC).as_posix()] = "%x-%x" % (st.st_mtime_ns, st.st_size)
    return out


def _set_assets(assets):
    _ASSETS.clear()
    _ASSETS.update(assets)
    blob = json.dumps(sorted(assets.items())).encode()
    STATE["rev"] = hashlib.blake2b(blob, digest_size=6).hexdigest()


def route(q):
    """GET /api/autoreload?rev=R — status for the shell and Ops. The asset map
    only travels when the page's `rev` is not the current one."""
    out = {k: STATE[k] for k in ("on", "boot", "pid", "rev", "notice", "last", "waiting")}
    if STATE["on"] and (q.get("rev") or [""])[0] != STATE["rev"]:
        out["assets"] = dict(_ASSETS)
    return out


# ── what the server is running ────────────────────────────────────────────
def _loaded():
    """path -> module name, for every module of this workspace in sys.modules.
    A pane file maps to its `panes.` name, not to the bare alias some keep."""
    out = {}
    root = _norm(WS) + os.sep
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None)
        if not f:
            continue
        p = _norm(f)
        if not p.startswith(root):
            continue
        if p not in out or name.startswith("panes"):
            out[p] = name
    return out


def _sources():
    """(files, imported): every file a change could matter in, and the part of
    it listed only because the server imported it from elsewhere in the
    workspace (tools/remote_access.py, dashboard/progress.py, a project's
    tools/results.py, ...). The rest is workbench's Python and static assets."""
    files = set()
    for root, dirs, names in os.walk(HERE):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        files.update(os.path.join(root, n) for n in names if n.endswith(".py"))
    for root, dirs, names in os.walk(STATIC):
        dirs[:] = [d for d in dirs if d != "vendor"]
        files.update(os.path.join(root, n) for n in names if n.endswith((".js", ".css", ".html")))
    files = {_norm(f) for f in files}
    # Test code is never what the server serves, even when a scratch server
    # imported its harness (maintenance/scratch_server.py) to boot.
    imported = {p for p in _loaded() if p.endswith(".py") and not _under(p, TESTS)} - files
    return files | imported, imported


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
        return hashlib.blake2b(Path(path).read_bytes(), digest_size=16).digest()
    except OSError:
        return None


def _baseline(paths):
    """The stat and bytes of `paths` to compare later ticks with. A save landing between the two reads would leave the old stat
    beside the new bytes: the next tick sees the stat move, finds the bytes equal and drops the file, so the old code keeps
    running with no restart and no log (bughunt Q1-47). Reordering only swallows it the other way round, so a re-stat confirms
    and a moved file's digest is voided: at worst one spurious reload, never a missed one."""
    seen = _stat(paths)
    sums = {p: _digest(p) for p in paths}
    for p, v in _stat(paths).items():
        if v != seen[p]:
            sums[p] = None
    return seen, sums


def _rewritten(moved, sums):
    """The files of `moved` whose bytes changed since `sums` last saw them.
    A rewrite with identical bytes (git merge --abort, a checkout of the same
    commit, an editor saving unchanged) moves the mtime and is not a change."""
    out = set()
    for p in moved:
        d = _digest(p)
        if p not in sums or d is None or d != sums[p]:
            out.add(p)
        sums[p] = d
    return out


# ── reload order ──────────────────────────────────────────────────────────
_DEPS = {}                       # path -> (mtime_ns, set of module names bound at import); one entry per file


class _ImportTime(ast.NodeVisitor):
    """Which panes modules a module READS while it is being executed.

    `from X import name` copies X's object at import, and so does any use of a
    module alias outside a function body (`class Session(A.Session)`,
    `globals().update(getattr(_shots, n) ...)`). Those modules must be
    re-executed after X. A module alias used only inside functions (the
    `A._SESSIONS` everywhere in panes/_agent/) reads the live module at call
    time and needs nothing."""

    def __init__(self, package, known):
        self.package, self.known = package, known
        self.aliases, self.deps = {}, set()

    def _resolve(self, name, level):
        try:
            return importlib.util.resolve_name("." * level + (name or ""), self.package) if level else name
        except (ImportError, ValueError):
            return None

    def visit_Import(self, node):
        for a in node.names:
            if a.asname and a.name in self.known:
                self.aliases[a.asname] = a.name

    def visit_ImportFrom(self, node):
        base = self._resolve(node.module, node.level)
        if not base:
            return
        for a in node.names:
            sub = f"{base}.{a.name}"
            if sub in self.known:                       # a module binding
                self.aliases[a.asname or a.name] = sub
            elif base in self.known:                    # an object copied out of `base`
                self.deps.add(base)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load) and node.id in self.aliases:
            self.deps.add(self.aliases[node.id])

    def _signature(self, node):
        for d in node.decorator_list:
            self.visit(d)
        for d in node.args.defaults + [k for k in node.args.kw_defaults if k is not None]:
            self.visit(d)

    def visit_FunctionDef(self, node):
        self._signature(node)                           # the body runs later, at call time

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        for d in node.args.defaults + [k for k in node.args.kw_defaults if k is not None]:
            self.visit(d)


def _deps_of(name, mod, known):
    f = getattr(mod, "__file__", None)
    try:
        mtime = os.stat(f).st_mtime_ns
    except (OSError, TypeError):
        return set()
    if _DEPS.get(f, (None,))[0] != mtime:     # keyed by (path, mtime) it kept a set per save for ever
        try:
            tree = ast.parse(Path(f).read_bytes(), f)
        except (OSError, SyntaxError, ValueError):
            return set()
        v = _ImportTime(mod.__package__ or name.rpartition(".")[0], known)
        v.visit(tree)
        _DEPS[f] = (mtime, v.deps - {name})
    return _DEPS[f][1] & known


def plan(changed=None):
    """(order, blocked): the pane modules to re-execute, dependencies first.

    `changed` None means every loaded pane module (POST /api/reload). Otherwise
    the changed modules plus, transitively, every module that copies names out
    of one of them at import. `blocked` names modules that still declare
    RELOAD_SAFE = False: they cannot be re-executed, so the caller restarts."""
    mods = {n: m for n, m in list(sys.modules.items())
            if n.startswith("panes.") and m is not None and getattr(m, "__file__", None)}
    known = set(mods)
    deps = {n: _deps_of(n, m, known) for n, m in mods.items()}
    if changed is None:
        want = set(mods)
    else:
        want = {c for c in changed if c in mods}
        grew = True
        while grew:
            grew = False
            for n, d in deps.items():
                if n not in want and d & want:
                    want.add(n)
                    grew = True
    blocked = sorted(n for n in want if getattr(mods[n], "RELOAD_SAFE", True) is False)
    position = {n: i for i, n in enumerate(mods)}       # import order breaks ties
    order, left = [], set(want) - set(blocked)
    while left:
        ready = sorted((n for n in left if not (deps[n] & left)), key=position.get)
        if not ready:                                   # a cycle of import-time reads
            ready = sorted(left, key=position.get)
            _say(f"import-time cycle among {ready}; reloading in import order")
        order.extend(ready)
        left -= set(ready)
    return order, blocked


def _drop_bytecode(path):
    """A same-size edit inside one second can otherwise reuse a stale .pyc."""
    try:
        os.remove(importlib.util.cache_from_source(str(path)))
    except (OSError, ValueError, NotImplementedError):
        pass


def swap_classes(mapping):
    """Move every live instance of an old class onto its reloaded version.

    Sessions, provider clients, held streams and agent-host proxies are created
    once and live on; without this they would keep the old methods for ever.
    Session's mixins are covered because the new Session is built from the new
    mixins. Returns (swapped, refused)."""
    if not mapping:
        return 0, 0
    swapped = refused = 0
    for o in gc.get_objects():
        new = mapping.get(type(o))
        if new is None:
            continue
        try:
            object.__setattr__(o, "__class__", new)
            swapped += 1
        except (TypeError, AttributeError):   # a layout change (__slots__, base type) or immutable type
            refused += 1
    return swapped, refused


def reload_modules(order):
    """Re-execute `order` in place, all or nothing. -> (ok, error, swapped)."""
    snap, classes = {}, {}
    for n in order:
        m = sys.modules[n]
        snap[n] = dict(m.__dict__)
        classes[n] = {k: v for k, v in vars(m).items()
                      if isinstance(v, type) and v.__module__ == n and not issubclass(v, enum.Enum)}
    importlib.invalidate_caches()
    for n in order:
        try:
            _drop_bytecode(sys.modules[n].__file__)
            importlib.reload(sys.modules[n])
        except Exception as e:                # noqa: BLE001
            # Half-applied is worse than stale: every module of the batch goes
            # back to exactly what it was, and no instance has been swapped yet.
            for k in order:
                m = sys.modules.get(k)
                if m is not None:
                    m.__dict__.clear()
                    m.__dict__.update(snap[k])
            return False, f"{n}: {type(e).__name__}: {e}", (0, 0)
    mapping = {}
    for n in order:
        for k, old in classes[n].items():
            new = getattr(sys.modules[n], k, None)
            if isinstance(new, type) and new is not old:
                mapping[old] = new
    return True, None, swap_classes(mapping)


# ── the check, in its own interpreter ─────────────────────────────────────
def _where(exc, files):
    """(file, line) of a failure: the changed file if the traceback passes
    through one, else the deepest frame inside this workspace."""
    if isinstance(exc, SyntaxError) and exc.filename:
        return _rel(exc.filename), exc.lineno
    # "<frozen importlib._bootstrap>" is no file, though abspath puts it under the cwd
    frames = [fr for fr in traceback.extract_tb(exc.__traceback__) if not fr.filename.startswith("<")]
    want = {_norm(f) for f in files}
    for fr in reversed(frames):
        if _norm(fr.filename) in want:
            return _rel(fr.filename), fr.lineno
    for fr in reversed(frames):
        if _norm(fr.filename).startswith(_norm(WS)):
            return _rel(fr.filename), fr.lineno
    return (_rel(files[0]) if files else ""), None


def _import(name, file):
    """Import module `name` the way the server loaded it from `file`.

    A module's root directory (where its top-level name is found) goes at the
    front of sys.path for its import and comes off again, as panes/results.py
    does for a project's tools/results.py imported as `results`: neither
    workbench/ nor the workspace can find that name. A module whose name does
    not spell its path is executed straight from its file. A module may take
    its own directory off sys.path as it imports (tools/collab/collab.py does,
    so files planted beside it in a joint repo never shadow the standard
    library): the root comes off only if it is still there."""
    if name == "__main__" or not file:
        return importlib.import_module("server" if name == "__main__" else name)
    parts = name.split(".")
    stem = Path(file)
    stem = stem.parent if stem.stem == "__init__" else stem.with_suffix("")
    spelled = [x.lower() for x in stem.parts[-len(parts):]] == [x.lower() for x in parts]
    root = str(stem.parents[len(parts) - 1] if spelled else Path(file).parent)
    loaded = sys.modules.get(name)
    if loaded is not None and _norm(getattr(loaded, "__file__", "") or "") == _norm(file):
        return loaded
    sys.modules.pop(name, None)
    sys.path.insert(0, root)
    try:
        if spelled:
            return importlib.import_module(name)
        spec = importlib.util.spec_from_file_location(name, file)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if root in sys.path:
            sys.path.remove(root)


def _serve(running):
    """In the check only: import each file of `running` (path -> the bytes
    the server runs) from those bytes, not from the disk."""
    from importlib.machinery import SourceFileLoader
    src = {_norm(k): v for k, v in running.items()}
    get_data, path_stats = SourceFileLoader.get_data, SourceFileLoader.path_stats

    def data(self, path):
        hit = src.get(_norm(path))
        return get_data(self, path) if hit is None else hit

    def stats(self, path):
        if _norm(path) in src:
            raise OSError("no bytecode: the running source is served")
        return path_stats(self, path)
    SourceFileLoader.get_data, SourceFileLoader.path_stats = data, stats


def _facades_first(modules):
    """`modules` with each private package's facade in front of its first
    module there (panes.agent before panes._agent.claude_process), the way
    server.load_panes() reaches them. Imported on its own, such a module runs
    into the facade's circular `from .. import agent` and fails on perfectly
    good code. A restart's check lists only the changed modules, so no
    _check_order() puts the facade there (20-10: a core file saved with
    claude_process.py kept seven files waiting for six hours). Done here, in
    the check's own interpreter, so it holds while the server runs older code."""
    out, seen = [], set()
    for m in modules:
        name = m if isinstance(m, str) else m[0]
        parts = name.split(".")
        if len(parts) > 2 and parts[0] == "panes" and parts[1].startswith("_"):
            facade = "panes." + parts[1][1:]
            if facade not in seen and (HERE / "panes" / f"{parts[1][1:]}.py").exists():
                out.append(facade)
                seen.add(facade)
        out.append(m)
        seen.add(name)
    return out


def _check(files, modules, running=None):
    """Run in a fresh interpreter: compile `files`, then import `modules`,
    each a name or [name, file of the module the server is running].
    `running` maps a file to a copy of the bytes the server runs for it."""
    for f in files:
        if not os.path.exists(f):
            continue
        try:
            compile(Path(f).read_bytes(), f, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            file, line = _where(e, files) if isinstance(e, SyntaxError) else (_rel(f), None)
            return {"ok": False, "file": file, "line": line,
                    "error": f"{type(e).__name__}: {getattr(e, 'msg', None) or e}"}
    sys.path[:0] = [str(HERE), str(WS)]
    for f in files:
        _drop_bytecode(f)
    if running:
        _serve({k: Path(v).read_bytes() for k, v in running.items()})
    for m in _facades_first(modules):
        name, file = (m, None) if isinstance(m, str) else m
        try:
            _import(name, file)
        except BaseException as e:            # noqa: BLE001 — SystemExit at import is a failure too
            file, line = _where(e, files)
            return {"ok": False, "file": file, "line": line, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True}


def _check_order(modules):
    """Import order for a fresh interpreter: the one server.load_panes() uses
    (top-level panes alphabetically), then the submodules they pulled in.
    Not reload order: `panes._agent.turns` imported first runs into the
    facade's circular `from .. import agent` and fails on perfectly good code."""
    top = sorted(m for m in modules if m.count(".") == 1 and not m.split(".")[1].startswith("_"))
    done = {n: i for i, n in enumerate(list(sys.modules))}
    return top + sorted((m for m in modules if m not in top), key=lambda m: done.get(m, 1 << 30))


def validate(files, modules, running=None):
    """The check, run as `python autoreload.py check`. -> {"ok", "file", "line", "error"}.
    `running` (path -> bytes): import those files as the server runs them."""
    modules = [[m, getattr(sys.modules.get(m), "__file__", None)] for m in modules]
    copies = tempfile.mkdtemp(prefix="wb-autoreload-") if running else None
    spec = {"files": list(files), "modules": modules, "running": {}}
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    try:                                      # the copies inside it too: a full /tmp (EDQUOT) left the folder behind
        for i, (path, data) in enumerate((running or {}).items()):
            spec["running"][path] = os.path.join(copies, f"{i}.py")   # a command line holds 32 K chars
            Path(spec["running"][path]).write_bytes(data)
        argv = [sys.executable, str(Path(__file__).resolve()), "check", json.dumps(spec)]
        r = subprocess.run(argv, cwd=str(HERE), env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=CHECK_TIMEOUT,
                           stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return {"ok": False, "file": _rel(files[0]) if files else "", "line": None,
                "error": f"the check did not finish in {CHECK_TIMEOUT} s"}
    except OSError as e:
        return {"ok": False, "file": "", "line": None, "error": f"could not run the check: {e}"}
    finally:
        if copies:
            shutil.rmtree(copies, ignore_errors=True)
    for line in reversed((r.stdout or "").splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                break
    return {"ok": False, "file": _rel(files[0]) if files else "", "line": None,
            "error": ((r.stderr or r.stdout or "").strip().splitlines() or ["the check failed"])[-1][:300]}


# ── deciding what a change needs ──────────────────────────────────────────
def classify(paths):
    """("none" | "reload" | "restart", modules, restart_reasons) for changed .py paths."""
    loaded = _loaded()
    mods, core_files = [], []
    for p in paths:
        if _under(p, PROJECTS):
            # A project's own module (my-project's tools/results.py as `results`,
            # tools/pg.py as `pg`): its panes import it afresh on every use
            # (results.py _mod, figures.py _lane_lookup, overview.py _pg), and
            # apply() forgets it so the modules it imports are read again too.
            continue
        name = loaded.get(_norm(p))
        exists = os.path.exists(p)
        if name is None:
            # Never imported: nothing runs it, except a NEW pane, which mounts
            # on the next reload. A worker script spawned per use (_stt_worker)
            # picks its change up on the next spawn by itself.
            q = Path(p)
            if exists and q.parent == HERE / "panes" and not q.name.startswith("_"):
                mods.append("panes." + q.stem)
            continue
        if exists and name.startswith("panes."):
            mods.append(name)
        else:
            core_files.append(_rel(p))        # core module, or a loaded module deleted
    if core_files:
        return "restart", mods, core_files
    if not mods:
        return "none", [], []
    _order, blocked = plan(mods)
    if blocked:
        return "restart", mods, [f"{b} (RELOAD_SAFE = False)" for b in blocked]
    return "reload", mods, []


def _busy():
    """Sessions a restart would cut short: mid-turn and not held by an agent host. A permission question counts only
    while its process lives: the question of a process that ended can never be answered, and on 23-10 one left on a
    cancelled child (wb-example123) held every core reload for over 25 minutes."""
    try:
        import panes.agent as A
        rows = A._live_list() if not A.DISABLED else []
    except Exception:                         # noqa: BLE001
        return []
    return [r for r in rows if not r.get("keeper")
            and (r.get("running") or r.get("queued") or (r.get("waiting") and r.get("alive")))]


def _dictating():
    """Dictations a restart would cut off (panes/stt.py `dictating`): a page recording or transcribing push-to-talk,
    or a transcription running here. his dictation was cut off by a hot reload."""
    try:
        import panes.stt as S
        return S.dictating()
    except Exception:                         # noqa: BLE001
        return 0


def _held():
    """Why a checked restart must wait now, or "" (the watcher re-asks until it clears)."""
    busy, talk = _busy(), _dictating()
    return "; ".join(filter(None, [busy and f"{len(busy)} session(s) mid-turn that a restart would end",
                                   talk and f"{talk} dictation(s) in progress"]))


def _failure(files, res, kind="check"):
    """Why a file waits: the failure that held it back, and when."""
    return {"kind": kind, "file": res.get("file") or (_rel(files[0]) if files else ""),
            "line": res.get("line"), "error": res.get("error") or "", "at": time.time()}


def _show(waiting):
    """The notice: the newest failure among the files that wait, and every
    file that waits (`waits`). None once nothing does."""
    if not waiting:
        STATE["notice"] = None
        return
    f = max(waiting.values(), key=lambda r: r["at"])
    waits = sorted({_rel(p) for p in waiting})
    text = f"{f['file']}:{f['line'] or ''}:{f['error']}:{','.join(waits)}"
    STATE["notice"] = dict(f, waits=waits, id=hashlib.blake2b(text.encode(), digest_size=5).hexdigest())


def _notice(files, res, kind="check"):
    _show({p: _failure(files, res, kind) for p in files})


def _record(kind, files, outcome, detail="", t0=None):
    STATE["last"] = {"at": time.time(), "kind": kind, "files": [_rel(f) for f in files][:12],
                     "outcome": outcome, "detail": detail,
                     "ms": round((time.monotonic() - t0) * 1000) if t0 else None}


def _forget(paths):
    """Drop a project's changed modules so their next import reads the file,
    and say which no longer compile. Compiling runs nothing. -> {path: failure}."""
    want = {_norm(p) for p in paths}
    for name, mod in list(sys.modules.items()):
        if _norm(getattr(mod, "__file__", None) or "") in want:
            sys.modules.pop(name, None)
    out = {}
    for p in paths:
        try:
            compile(Path(p).read_bytes(), p, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            out[p] = _failure([p], {"file": _rel(p), "line": getattr(e, "lineno", None),
                                    "error": f"{type(e).__name__}: {getattr(e, 'msg', None) or e}"})
        except OSError:                       # deleted: nothing left to import
            pass
    return out


def apply(paths, waiting=()):
    """Land a settled batch of changed files. -> {path: failure} for the .py
    files that wait. A file that fails its check waits on its own and the rest
    of the batch is applied without it; a later save that fixes it applies it.

    `waiting` holds files already waiting from earlier batches. A restart
    loads every file from disk, so it waits too while a module the server has
    loaded is among them: the new server would come up with the broken code."""
    t0 = time.monotonic()
    static = [p for p in paths if _norm(p).startswith(_norm(STATIC) + os.sep)]
    py = [p for p in paths if p.endswith(".py")]
    if static:
        _set_assets(_assets())
        _record("static", static, "ok", "open pages pick it up", t0)
        _say(f"static: {', '.join(_rel(p) for p in static[:6])}")
    projects = [p for p in py if _under(p, PROJECTS)]
    waits = _forget(projects) if projects else {}
    if projects:
        _record("reload", projects, "failed" if waits else "ok",
                "a project's module: its panes import it again on next use", t0)
    py = [p for p in py if p not in projects]
    while py:
        res = _land(py, set(waiting) | set(waits), t0)
        if res is None:
            break
        culprit = next((p for p in py if _rel(p) == res["file"]), None)
        if culprit is None or len(py) == 1:
            waits.update((p, res) for p in py)
            break
        waits[culprit] = res                  # the rest go on without it
        py.remove(culprit)
    return waits


def _land(py, waiting, t0):
    """Reload or restart for `py`. -> None when applied (or held for busy
    sessions, which the watcher re-asks), else the failure."""
    kind, mods, why = classify(py)
    if kind == "none":
        return None
    files = [p for p in py if os.path.exists(p)]
    if kind == "restart":
        # what a restart imports first: server.py, then everything changed,
        # and every loaded module that still waits (see apply)
        held = why_modules([p for p in waiting if p not in py and not _under(p, PROJECTS)])
        modules = ["__main__"] + _check_order([m for m in why_modules(py) + held if m != "__main__"])
        running = None
    else:
        # everything about to be re-executed, and any new pane about to mount.
        # A file that waits is still the old code in this server, and that is
        # what the reloaded modules will import: the check imports it the same
        # way (a pane saved while core.py is broken still reloads).
        order = plan(mods)[0]
        modules = _check_order(order + [m for m in mods if m not in sys.modules])
        loaded = _loaded()
        running = {p: _RUNNING[p] for p in waiting
                   if p not in py and p in _RUNNING and loaded.get(p) not in order}
    check = validate(files, modules, running)
    if not check.get("ok"):
        _record(kind, py, "failed", check.get("error", ""), t0)
        _say(f"NOT applied ({check.get('file')}:{check.get('line')}): {check.get('error')}")
        return _failure(py, check)
    if kind == "reload":
        ok, report = _HOOKS["reload"](mods)
        if not ok:
            _record("reload", py, "failed", "; ".join(report.get("failed") or report.get("broken") or []), t0)
            return _failure(py, {"file": _rel(py[0]), "line": None,
                                 "error": "; ".join(report.get("failed") or []) or
                                          f"pane failed to load: {', '.join(report.get('broken') or [])}"},
                            kind="reload")
        detail = (f"{len(report.get('reloaded') or [])} modules, "
                  f"{report.get('swapped', 0)} live objects moved to the new code")
        _record("reload", py, "ok", detail, t0)
        _remember(py)
        _say(f"reloaded {', '.join(report.get('reloaded') or [])} ({detail})")
        return None
    left = restart(py, why, t0)
    if not left or _WAIT:
        return None
    return _failure(py, STATE["notice"] or {}, "restart")     # restart() put why in the notice


def settle(batch, waiting):
    """One settled batch, as the watcher lands it. `waiting` (path -> failure)
    is updated in place and shown as the notice. A file that waits gets
    another go once other Python has landed: what it failed on may have been
    one of them (a name it imports from a pane saved after it)."""
    for p in batch:
        waiting.pop(p, None)
    waiting.update(apply(batch, waiting))
    retry = sorted(set(waiting) - set(batch))
    if retry and any(p.endswith(".py") and p not in waiting for p in batch):
        last = STATE["last"]
        for p in retry:
            waiting.pop(p)
        waiting.update(apply(retry, waiting))
        if set(retry) <= set(waiting):        # nothing more landed: Ops keeps this save's line
            STATE["last"] = last
    _show(waiting)


def why_modules(paths):
    """Module names of changed files the server imported (for the restart check)."""
    loaded = _loaded()
    return [loaded[_norm(p)] for p in paths if _norm(p) in loaded and os.path.exists(p)]


# ── restarting on the same command line ───────────────────────────────────
def _out(stream):
    """The replacement writes where this server writes, if that is a real file."""
    try:
        stream.flush()
        return stream.fileno()
    except (AttributeError, OSError, ValueError):
        return subprocess.DEVNULL


def _managed():
    """True when a service manager owns this pid (systemd sets INVOCATION_ID for every unit it starts): a spawned
    replacement would die with the unit's cgroup, so the restart re-executes in place. By hand, in a test or on
    Windows the replacement is spawned and the old server hands over to it."""
    return os.name != "nt" and bool(os.environ.get("INVOCATION_ID"))


def _spawn(argv, env):
    kw = dict(cwd=_CWD, env=env, stdin=subprocess.DEVNULL,
              stdout=_out(sys.stdout), stderr=_out(sys.stderr), close_fds=True)
    if os.name != "nt":
        kw["start_new_session"] = True        # the replacement outlives this process and its terminal
    try:
        return subprocess.Popen(argv, creationflags=DETACHED, **kw)
    except OSError:
        # a job that forbids breakaway refuses the whole spawn (keeper, 2026-10-05)
        return subprocess.Popen(argv, creationflags=DETACHED_IN_JOB, **kw)


def _listening(port, timeout=0.3):
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def restart(py, why, t0):
    """Hand this server to a replacement on the same command line. Returns the
    .py paths still unapplied (all of them unless the handover happened, in
    which case this process is gone before it returns)."""
    held = _held()
    if held:
        # already checked: the watcher only re-asks _held() until this clears
        if _WAIT:                             # one restart lands both
            py = sorted(set(py) | set(_WAIT[0]))
            why = list(dict.fromkeys(list(why) + list(_WAIT[1])))
        _WAIT[:] = [py, why]
        STATE["waiting"] = {"since": (STATE["waiting"] or {}).get("since") or time.time(),
                            "why": held,
                            "files": [_rel(p) for p in py]}
        return py
    _WAIT.clear()
    STATE["waiting"] = None
    ready = Path(tempfile.gettempdir()) / f"wb-restart-{os.getpid()}-{uuid.uuid4().hex[:8]}.ready"
    record = {"at": time.time(), "kind": "restart", "files": [_rel(p) for p in py][:12],
              "outcome": "ok", "detail": f"{', '.join(why[:3])} changed; server pid {os.getpid()}",
              "ms": None, "t0": time.time()}
    env = dict(os.environ, WB_RESTART_OF=str(os.getpid()), WB_RESTART_READY=str(ready),
               WB_RESTART_EXPECT=json.dumps(_HOOKS.get("expect") or {}),
               WB_RESTART_LAST=json.dumps(record))
    # sys.orig_argv is the command line this interpreter was given, flags and
    # all: the one record of how this server was started. A hand-built one is
    # how a phone server comes back without --remote (handover.py, 2026-09-06).
    argv = [sys.executable, *sys.orig_argv[1:]]
    _say(f"restarting for {', '.join(why[:4])}: {' '.join(argv[1:])}")
    if _managed():
        return _exec_in_place(argv, env, py, why, t0)
    try:
        child = _spawn(argv, env)
    except OSError as e:
        _notice(py, {"file": why[0] if why else "", "error": f"could not start the replacement: {e}"}, "restart")
        _record("restart", py, "failed", str(e), t0)
        return py
    end = time.monotonic() + READY_TIMEOUT
    while not ready.exists():
        code = child.poll()
        if code is not None or time.monotonic() > end:
            if code is None:
                child.kill()
            err = (f"the replacement exited with code {code} before it was ready"
                   if code is not None else f"the replacement was not ready in {READY_TIMEOUT} s")
            _notice(py, {"file": why[0] if why else "", "error": err + "; the old server keeps serving"},
                    "restart")
            _record("restart", py, "failed", err, t0)
            _say(err)
            return py
        time.sleep(0.05)
    _handover(child)
    return py                                 # not reached


def _exec_in_place(argv, env, py, why, t0):
    """Under a service manager (_managed): it owns this pid and its cgroup, so a spawned replacement would die with the old process
    (systemd KillMode) and the unit would show stopped. Re-execute in place instead: same pid, same cgroup, the agent
    hosts untouched. The files were compiled and imported in a separate interpreter before this point, so a broken edit
    never gets here. Python sockets are close-on-exec, so the listeners close with the exec; the replacement's bind()
    retries until they are free. The "old pid" it is told about is one no process has, so wait_old() returns at once."""
    _HANDOVER.set()
    for s in _HOOKS.get("servers") or []:
        t = threading.Thread(target=s.shutdown, daemon=True)
        t.start()
        t.join(5)
        try:
            s.server_close()
        except OSError:
            pass
    env = dict(env, WB_RESTART_OF="2147483646", WB_RESTART_READY="")
    _say("re-executing in place")
    try:
        atexit._run_exitfuncs()               # the agent pane detaches its hosts here
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (AttributeError, OSError, ValueError):
            pass
    try:
        os.execve(sys.executable, argv, env)
    except OSError as e:
        _say(f"re-exec failed ({e}); exiting so the service manager restarts the server")
        os._exit(1)


def _handover(child):
    """Let go of the ports and the agent hosts, then leave. The replacement is
    already loaded; it binds the moment the listeners close."""
    _HANDOVER.set()
    for s in _HOOKS.get("servers") or []:
        t = threading.Thread(target=s.shutdown, daemon=True)
        t.start()
        t.join(5)                             # serve_forever polls every 0.5 s
        try:
            s.server_close()
        except OSError:
            pass
    ports = [s.server_address[1] for s in _HOOKS.get("servers") or []]
    end = time.monotonic() + 20
    while time.monotonic() < end and child.poll() is None and not all(_listening(p) for p in ports):
        time.sleep(0.05)
    _say(f"handed over to pid {child.pid}")
    try:
        atexit._run_exitfuncs()               # the agent pane detaches its hosts here
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (AttributeError, OSError, ValueError):
            pass
        os._exit(0)


def park():
    """main() calls this after serve_forever returns: during a handover the
    exit belongs to _handover(), not to the main thread."""
    while _HANDOVER.is_set():
        time.sleep(3600)


# ── the replacement's side ────────────────────────────────────────────────
def handoff():
    """The old server's pid when this process is its replacement, else None."""
    try:
        return int(_HANDOFF["WB_RESTART_OF"])
    except (KeyError, ValueError):
        return None


def expect_same(expect):
    """Refuse to come up different from the server being replaced. The old one
    keeps serving and shows why; it never comes back without --remote or TLS."""
    try:
        was = json.loads(_HANDOFF.get("WB_RESTART_EXPECT") or "{}")
    except ValueError:
        was = {}
    diff = {k: (was[k], expect.get(k)) for k in was if was[k] != expect.get(k)}
    if diff:
        raise SystemExit(f"workbench: restart refused, the replacement would differ: {diff}")


def ready():
    """Loaded and checked: tell the old server it may let go of the ports."""
    p = _HANDOFF.get("WB_RESTART_READY")
    if p:
        Path(p).write_text(str(os.getpid()), encoding="utf-8")


def bind(make, host, port):
    """make(host, port) -> server, retried until the old server has released
    the port. Exclusive, so a port still listening refuses instead of being
    shared (see server.py _Exclusive)."""
    end = time.monotonic() + BIND_TIMEOUT
    while True:
        try:
            return make(host, port)
        except OSError:
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


def wait_old(timeout=30):
    """Until the old server has exited, so its agent hosts are free to reattach."""
    pid = handoff()
    if not pid:
        return
    try:
        import psutil
        proc = psutil.Process(pid)
        if os.name == "nt":
            proc.wait(timeout)
        else:                                 # an unreaped zombie is gone: its parent just has not waited yet
            end = time.monotonic() + timeout
            while time.monotonic() < end and proc.status() != psutil.STATUS_ZOMBIE:
                time.sleep(0.05)
    except Exception:                         # noqa: BLE001 — gone already, or psutil missing
        pass
    try:
        last = json.loads(_HANDOFF.get("WB_RESTART_LAST") or "{}")
    except ValueError:
        last = {}
    if last:
        t0 = last.pop("t0", None)
        last.update(at=time.time(), detail=f"{last.get('detail', '')} -> {os.getpid()}",
                    ms=round((time.time() - t0) * 1000) if t0 else None)
        STATE["last"] = last
        _say(f"took over from pid {pid}")
    p = _HANDOFF.get("WB_RESTART_READY")
    if p:
        try:
            os.remove(p)
        except OSError:
            pass


# ── the watcher ───────────────────────────────────────────────────────────
def _warm_deps():
    """Pre-parse loaded pane modules into _DEPS after boot so the first pane reload does not pay ~2 s to parse all panes."""
    try:
        plan([])
    except Exception:                         # noqa: BLE001 — warm-up is best-effort; plan() parses on demand
        pass


def start(reload, servers, expect):
    """Begin watching. `reload(modules)` is server.reload_panes."""
    _HOOKS.update(reload=reload, servers=servers, expect=expect)
    if not enabled():
        _say("off (WB_AUTORELOAD=0)")
        return
    STATE["on"] = True
    _set_assets(_assets())
    files, _imported = _sources()
    _publish_core()
    initial = (files, *_baseline(files))
    threading.Thread(target=_watch, args=(initial,), daemon=True, name="autoreload").start()
    threading.Thread(target=_warm_deps, daemon=True, name="autoreload-deps").start()


def _remember(paths):
    """Keep the bytes the server now runs for each loaded file of `paths`."""
    loaded = _loaded()
    for p in paths:
        if p in loaded and p.endswith(".py"):
            try:
                _RUNNING[p] = Path(p).read_bytes()
            except OSError:
                pass


CORE_LIST = WS / ".workbench" / "autoreload-core.json"


def core_files():
    """Workspace paths of the loaded modules a save restarts the server for (classify's "restart": not a pane, not a
    project's module, not test code)."""
    panes = HERE / "panes"
    return sorted(_rel(p) for p in _loaded() if p.endswith(".py")
                  and not (_under(p, panes) or _under(p, PROJECTS) or _under(p, TESTS)))


def _publish_core(last=[None]):
    """Write core_files() to CORE_LIST when it changed, for the agents' pre-save syntax gate
    (tools/githooks/core_syntax.py): a save there that does not compile is refused before it reaches this watcher
    (burn 2026-10-24, autoreload-path-issues: five "NOT applied" in one evening). Never raises."""
    try:
        files = core_files()
        if files == last[0]:
            return
        CORE_LIST.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(CORE_LIST, json.dumps({"at": time.time(), "pid": os.getpid(), "files": files}))     # a tmp per writer
        last[0] = files
    except Exception:                         # noqa: BLE001 — the list is a convenience, the watcher must not care
        pass


def _watch(initial=None):
    if initial is not None:
        files, seen, sums = initial
    else:
        files, _imported = _sources()
        _publish_core()
        seen, sums = _baseline(files)            # sums: bytes last seen, so a same-bytes rewrite is no change
    _remember(files)
    listed = time.monotonic()
    pending, last_change, waiting = set(), 0.0, {}
    while not _HANDOVER.is_set():
        time.sleep(TICK)
        try:
            if time.monotonic() - listed > LIST_EVERY:
                files, imported = _sources()
                files |= {p for p, v in seen.items() if v is not None}
                listed = time.monotonic()
                _publish_core()
                # Imported since the last walk (the results pane loads a
                # project's tools/results.py on first use): the server runs
                # what is on disk now, so that is where it starts, not a change.
                for p in imported - set(seen):
                    stat, digest = _baseline([p])
                    seen.update(stat)
                    sums.update(digest)
                    _remember([p])
            now = _stat(files)                # None marks a file that is gone
            moved = _rewritten({p for p, v in now.items() if seen.get(p) != v}, sums)
            seen = now
            if moved:
                pending |= moved
                last_change = time.monotonic()
            if pending and time.monotonic() - last_change >= DEBOUNCE:
                batch = sorted(pending)       # never the files that wait: they wait on their own
                pending = set()
                with _LOCK:
                    settle(batch, waiting)
            elif _WAIT and not _held():
                # checked again: a save during the hold can have broken a held file, and under systemd
                # restart() re-executes in place, so an unchecked broken file took the server down
                with _LOCK:
                    batch = _WAIT[0]
                    _WAIT.clear()
                    STATE["waiting"] = None
                    settle(batch, waiting)
        except Exception:                     # noqa: BLE001 — the watcher must not die
            _say("watcher error:\n" + traceback.format_exc())


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "check":
    spec = json.loads(sys.argv[2])
    print(json.dumps(_check(spec.get("files") or [], spec.get("modules") or [], spec.get("running"))),
          flush=True)
    os._exit(0)                               # no atexit hooks, no daemon threads
