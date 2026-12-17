"""Every agent CLI on this machine, whoever started it (Ops › Agents, 2026-10-05).

"I cant see it in ops/agents ?". The Agents tab listed only
the sessions this server holds in memory, so a `claude -p` worker, a `codex
exec`, a grader or a whole overnight burn spent his meter out of sight. This
module finds them: every `claude` / `codex` / `agy` process, what started it,
where it runs, how long, what it costs the machine.

One scan reads the process table by NAME (about 25 ms once psutil is warm; the
first call in a process is ~3 s), then the command lines of the few processes
that can be a CLI or a launcher. It runs on a background thread and the routes
read the last result, so a request never waits for it.

A row is the TOP of a CLI chain: `cmd /c claude` → `node cli.js` is one agent,
and so is `node codex.js` → `codex.exe`. Its kind comes from its ancestors:

    here      under this server's pid, one of its agent hosts, or one of its
              session ids. Already listed above; never stoppable from here.
    elsewhere under another Workbench (`server.py`, `scratch_server.py`, an
              `agenthost.py`), labelled with that checkout and port.
    headless  `claude -p`, `codex exec`, `agy -p` that no Workbench hosts.
    terminal  anything else: an interactive CLI in a terminal.

"Here" is decided when the routes read the scan, not inside it, because the
set of this server's sessions changes between scans.
"""
import json
import os
import re
import threading
import time
from pathlib import Path

from panes._live import keep
from panes._procs import owned_descendants

TTL = 3.0                     # a scan older than this is redone on the next read
_STEMS = {"claude": "anthropic", "codex": "openai", "agy": "google", "antigravity": "google"}
# images whose FIRST script argument says what they are
_INTERP = {"node", "python", "pythonw", "bun", "deno", "cmd"}
# never a launcher worth naming: walk past them to whatever started them
_PASS = {"cmd", "bash", "sh", "conhost", "openconsole", "node", "uv", "uvx", "npx", "env", "timeout"}
_TERMINALS = {"windowsterminal": "Windows Terminal", "powershell": "PowerShell", "pwsh": "PowerShell",
              "code": "VS Code", "explorer": "Explorer", "wezterm-gui": "WezTerm",
              "alacritty": "Alacritty", "cursor": "Cursor"}
_EXT = (".exe", ".cmd", ".bat", ".ps1", ".js", ".mjs", ".cjs", ".py", ".pyw")

_STATE = keep(globals(), "_STATE", lambda: {"at": 0.0, "rows": None, "ms": None, "busy": False,
                                            "cpu": {}, "error": None})
_LOCK = keep(globals(), "_LOCK", threading.Lock)
_DONE = keep(globals(), "_DONE", threading.Event)


def _stem(path):
    name = str(path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()
    for ext in _EXT:
        if name.endswith(ext):
            name = name[:-len(ext)]
            break
    # Linux names the process after the executed file: python3, python3.13 (a venv's `python` hides this)
    return re.sub(r"^(pythonw?)3(\.\d+)?$", r"\1", name)


def provider_of(name, argv):
    """(provider, the CLI's own arguments) when this process IS an agent CLI, else None.

    By the image (`claude.exe`) or, for an interpreter, by the script it runs
    (`node …/claude-code/cli.js`, `node …/@openai/codex/bin/codex.js`,
    `python <dir>/claude`). The Claude desktop app is also `claude.exe`; its
    Electron children carry `--type=` and its install lives under WindowsApps."""
    argv = list(argv or [])
    stem = _stem(name or (argv[0] if argv else ""))
    exe = (argv[0] if argv else "").lower()
    if stem in _STEMS:
        if "\\windowsapps\\" in exe or "/windowsapps/" in exe or any(a.startswith("--type=") for a in argv):
            return None
        return _STEMS[stem], argv[1:]
    if stem not in _INTERP:
        return None
    rest = argv[1:]
    if stem == "cmd":
        low = [a.lower() for a in rest]
        cut = next((i for i, a in enumerate(low) if a in ("/c", "/k")), None)
        if cut is None:
            return None
        rest = rest[cut + 1:]
        if len(rest) == 1 and " " in rest[0]:     # cmd /s /c "claude -p ..." arrives as one token
            rest = rest[0].strip('"').split()
    i = 0
    while i < len(rest) and rest[i].startswith("-"):  # interpreter flags: -u, -X utf8, --no-warnings
        i += 2 if rest[i] in ("-X", "-W", "-r", "--require") else 1
    if i >= len(rest):
        return None
    prog = rest[i].replace("\\", "/").lower()
    ps = _stem(prog)
    if "/claude-code/" in prog or ps == "claude":
        return "anthropic", rest[i + 1:]
    if "/@openai/codex/" in prog or ps == "codex":
        return "openai", rest[i + 1:]
    if ps in ("agy", "antigravity"):
        return "google", rest[i + 1:]
    return None


def _opt(args, *names):
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                return args[i + 1]
            if a.startswith(n + "="):
                return a[len(n) + 1:]
    return ""


def parse(provider, args):
    """What the command line says: model, effort, session id, and whether it
    runs one prompt and exits (headless) or holds a conversation."""
    from . import providers
    return providers.get_adapter(provider).parse_cli_model_effort(args)


def _cli_record(home, pid):
    """The Claude CLI's own registry entry for a pid (~/.claude/sessions/<pid>.json):
    session id, cwd, name and status, for workers that never put an id on the
    command line."""
    try:
        m = json.loads((Path(home) / ".claude" / "sessions" / f"{int(pid)}.json").read_text(encoding="utf-8"))
        return m if isinstance(m, dict) and int(m.get("pid") or 0) == int(pid) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _server_of(argv, cwd):
    """(checkout, port) when this python command line is a Workbench server, else None.

    `server.py` run from a `workbench` directory (the live server is started
    bare, so its cwd says which checkout), or `scratch_server.py <checkout>
    <home> <port>`. The runs dashboard is also a server.py; it lives in
    `dashboard/`, so the parent-directory test keeps it out."""
    for i, a in enumerate(argv[1:], 1):
        low = a.replace("\\", "/").lower()
        if low.endswith("scratch_server.py"):
            rest = argv[i + 1:]
            return (rest[0] if rest else "?"), (rest[2] if len(rest) > 2 else _opt(argv, "--port"))
        if low.endswith("server.py"):
            path = Path(a) if os.path.isabs(a) else Path(cwd or ".") / a
            if path.parent.name.lower() != "workbench":
                return None
            return str(path.parent.parent), _opt(argv, "--port")
    return None


def _host_of(argv):
    """The checkout an `agenthost.py serve` belongs to, else None."""
    for a in argv[1:]:
        low = a.replace("\\", "/").lower()
        if low.endswith("panes/agenthost.py"):
            p = Path(a).resolve()
            return str(p.parents[2]) if os.path.isabs(a) and len(p.parents) > 2 else "?"
    return None


def _script(argv):
    """The .py a python process runs, or `-m module`."""
    for i, a in enumerate(argv[1:], 1):
        if a == "-m" and i + 1 < len(argv):
            return argv[i + 1]
        if a.lower().endswith((".py", ".pyw")):
            return Path(a.replace("\\", "/")).name
        if not a.startswith("-"):
            return None
    return None


def _agent_key(pids, procs):
    """The agent pane behind a process: the WB_AGENT_KEY in its environment or, where a launcher dropped that for its children
    (a burn), the nearest ancestor's. Read during the scan: a one-shot call is often gone by the time anyone reads the row."""
    import psutil
    for x in pids:
        try:
            key = procs[x][3].environ().get("WB_AGENT_KEY")
        except (psutil.Error, KeyError, OSError):
            continue
        if key:
            return key
    return ""


def scan(home=None):
    """One reading of the machine: a list of raw agent rows, sorted oldest first.

    Raw, because "is it this server's?" is answered later by `classify`. Each
    row carries `chain`, the ancestor pids up to where the walk stopped, and
    `via`, the CLI it was started from (a pane session's Bash tool, a
    coordinator agent), so the reader can decide."""
    import psutil
    home = home or Path.home()
    procs = {}
    for p in psutil.process_iter(["pid", "ppid", "name", "create_time"]):
        i = p.info
        procs[i["pid"]] = (i["ppid"], i["name"] or "", i["create_time"] or 0.0, p)
    argvs = {}

    def argv_of(pid):
        if pid not in argvs:
            try:
                argvs[pid] = procs[pid][3].cmdline() or []
            except (psutil.Error, KeyError, OSError):
                argvs[pid] = []
        return argvs[pid]

    def cwd_of(pid):
        try:
            return procs[pid][3].cwd()
        except (psutil.Error, KeyError, OSError):
            return ""

    clis = {}
    for pid, (_pp, name, _ct, _p) in procs.items():
        stem = _stem(name)
        if stem not in _STEMS and stem not in _INTERP:
            continue
        hit = provider_of(name, argv_of(pid))
        if hit:
            clis[pid] = hit

    def parent(pid):
        """The live parent, or None. A recycled pid that was born after its
        'child' is not its parent."""
        pp = procs.get(pid, (None,))[0]
        if not pp or pp == pid or pp not in procs:
            return None
        return pp if procs[pp][2] <= procs[pid][2] + 1 else None

    def top(pid):
        """The topmost process of the CLI chain `pid` belongs to."""
        seen = {pid}
        while (pp := parent(pid)) is not None and pp not in seen and pp in clis and clis[pp][0] == clis[pid][0]:
            seen.add(pp); pid = pp
        return pid

    rows, me = [], psutil.Process()
    try:
        user = me.username()
    except psutil.Error:
        user = ""
    children = {}
    for pid, (pp, *_r) in procs.items():
        children.setdefault(pp, []).append(pid)

    def tree(pid):
        out, todo, seen = [], [pid], {pid}
        while todo:
            x = todo.pop(); out.append(x)
            nxt = [c for c in children.get(x, ()) if c not in seen and procs[c][2] + 1 >= procs[x][2]]
            seen.update(nxt); todo.extend(nxt)
            if len(out) > 400: break
        return out

    now, cpu_prev, cpu_now = time.time(), _STATE["cpu"], {}
    for pid in sorted({top(p) for p in clis}):
        prov, args = clis[pid]
        info = parse(prov, args)
        _pp, name, created, proc = procs[pid]
        members = [x for x in tree(pid)]
        cli_pids = [x for x in members if x in clis]
        rec = {}
        from . import providers
        if providers.get_adapter(prov).caps.supports_cli_session_registry:
            for x in cli_pids:
                rec = _cli_record(home, x)
                if rec:
                    break
        sid = info["sid"] or str(rec.get("sessionId") or "")
        cwd = cwd_of(pid) or str(rec.get("cwd") or "")
        # walk up: who started it
        chain, via, launcher, where, x = [], None, "", None, pid
        for _ in range(12):
            pp = parent(x)
            if pp is None:
                gone = procs.get(x, (None,))[0]
                launcher = launcher or (f"parent gone (pid {gone})" if gone else "no parent")
                break
            if pp in clis:
                via = top(pp)          # not in `chain`: being its child is not being hosted
                break
            chain.append(pp)
            pname = _stem(procs[pp][1])
            pargv = argv_of(pp)
            if pname in ("python", "pythonw"):
                srv = _server_of(pargv, cwd_of(pp))
                if srv:
                    where = {"checkout": srv[0], "port": str(srv[1] or ""), "pid": pp, "what": "server"}
                    break
                host = _host_of(pargv)
                if host:
                    where = {"checkout": host, "port": "", "pid": pp, "what": "agent host",
                             "key": _opt(pargv, "--key")}
                    break
                launcher = launcher or (_script(pargv) or "python")
                continue           # keep walking: a launcher may itself run under a Workbench
            if pname == "svchost" and "Schedule" in pargv:
                launcher = launcher or "scheduled task"
                break
            if pname in _TERMINALS:
                launcher = launcher or _TERMINALS[pname]
                break
            if pname in _PASS:
                continue
            launcher = launcher or procs[pp][1]
        rss, cpu_s = 0, 0.0
        for m in members:
            try:
                p = procs[m][3]
                rss += p.memory_info().rss
                t = p.cpu_times()
                cpu_s += t.user + t.system
            except (psutil.Error, OSError):
                pass
        k = (pid, round(created, 2))
        cpu_now[k] = (cpu_s, now)
        prev = cpu_prev.get(k)
        cpu_pct = None
        if prev and now > prev[1]:
            cpu_pct = round(max(0.0, cpu_s - prev[0]) / (now - prev[1]) / (psutil.cpu_count() or 1) * 100, 1)
        try:
            owner = proc.username()
        except psutil.Error:
            owner = ""
        rows.append({"pid": pid, "started": created, "provider": prov, "image": name,
                     "cli_pids": cli_pids, "members": len(members),
                     "model": info["model"], "effort": info["effort"], "how": info["how"],
                     "once": info["once"], "sid": sid, "name": str(rec.get("name") or ""),
                     "status": str(rec.get("status") or ""), "cwd": cwd,
                     "chain": chain, "via": via, "launcher": launcher, "where": where,
                     "agent_key": _agent_key([pid, *chain], procs),
                     "rss": rss, "cpu_s": round(cpu_s, 1), "cpu": cpu_pct,
                     "mine": bool(user) and owner == user})
    _STATE["cpu"] = cpu_now
    return rows


def _refresh(home):
    t = time.perf_counter()
    try:
        rows, err = scan(home), None
    except Exception as e:                      # psutil missing, a Windows API refusing
        rows, err = None, f"{type(e).__name__}: {e}"
    with _LOCK:
        if rows is not None:
            _STATE["rows"] = rows
        _STATE["error"] = err
        _STATE["ms"] = round((time.perf_counter() - t) * 1000)
        _STATE["at"] = time.time()
        _STATE["busy"] = False
    _DONE.set()


def latest(home=None, wait=0.0):
    """(rows or None, age in seconds, scan ms, error). Starts a background
    scan when the last one is older than TTL; returns at once unless `wait`."""
    with _LOCK:
        stale = time.time() - _STATE["at"] >= TTL
        need_wait = wait and (_STATE["rows"] is None or stale)
        if stale and not _STATE["busy"]:
            _STATE["busy"] = True; _DONE.clear()
            try: threading.Thread(target=_refresh, args=(home,), daemon=True, name="ops-workers-scan").start()
            except BaseException: _STATE["busy"] = False; _DONE.set(); raise
    if need_wait: _DONE.wait(wait)
    with _LOCK: return _STATE["rows"], time.time() - _STATE["at"], _STATE["ms"], _STATE["error"]


def invalidate(gone=None):
    """Rescan on the next read; a stopped pid leaves the cached rows now, so
    the page does not show it again while that scan runs."""
    with _LOCK:
        _STATE["at"] = 0.0
        if gone is not None and _STATE["rows"]:
            _STATE["rows"] = [r for r in _STATE["rows"] if r["pid"] != gone]


def classify(rows, me, hosted_pids=(), hosted_sids=()):
    """Split raw rows by who holds them. Adds `kind` and, for a row started
    from another CLI, `via_kind` ("here" when a session of this server ran it
    through its Bash tool)."""
    hosted = set(int(x) for x in hosted_pids if x) | {int(me)}
    sids = {str(s) for s in hosted_sids if s}
    by_pid = {}
    for r in rows:
        if hosted & ({r["pid"], *r["cli_pids"]} | set(r["chain"])) or (r["sid"] and r["sid"] in sids):
            kind = "here"
        elif r["where"]:
            kind = "elsewhere"
        elif r["via"] is None and not r["once"]:
            kind = "terminal"
        else:
            kind = "headless"
        r = dict(r, kind=kind)
        by_pid[r["pid"]] = r
    for r in by_pid.values():
        if r["via"] is not None:
            # a worker an agent spawned inherits WHERE from it, never "here":
            # it is not a session of this server, so it is listed and stoppable
            v = by_pid.get(r["via"])
            r["via_kind"] = v["kind"] if v else ""
            if v and r["kind"] == "terminal":
                r["kind"] = "headless"
    return list(by_pid.values())


def kill_tree(pid):
    """Kill `pid` and every process under it. True when `pid` is gone after.

    psutil, not taskkill: nothing is spawned, so no console can flash and the
    scratch harness (which refuses foreign executables) runs it too. The root
    goes first so it cannot start anything new, then what was under it, then
    one more sweep for a child that started while the first list was taken."""
    import psutil
    try:
        root = psutil.Process(int(pid))
        tree = owned_descendants(root)
    except psutil.NoSuchProcess:
        return True
    except (psutil.Error, ValueError, TypeError):
        return False
    for _ in range(2):
        for p in [root, *tree]:
            try:
                p.kill()
            except psutil.Error:
                pass
        late = []
        for p in tree:
            try:
                late += owned_descendants(p)
            except psutil.Error:
                pass
        tree = [p for p in late if p.is_running()]
        if not tree:
            break
    try:
        root.wait(timeout=5)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        try:                              # POSIX: a killed process whose parent has not reaped it yet is a zombie: gone
            return root.status() == psutil.STATUS_ZOMBIE
        except psutil.Error:
            return True
    except psutil.Error:
        return False
    return True
