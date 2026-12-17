"""Claude discovery, process ownership and stale-process cleanup."""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import time

from .. import agent as A, agenthost


def _register(p, key):
    with A._PLOCK:
        A._PROCS[p.pid] = (p, key)


def _kill_tree(p):
    """Kill a claude process AND its children.

    terminate() only kills the .CMD shim on Windows; the node child underneath
    keeps running, keeps its tools, and keeps streaming. /T is the whole point,
    and POSIX needs the same: p.kill() alone orphaned the CLI's Bash commands
    and MCP servers (agenthost._sigkill_tree lists the tree before the kill).

    A host-kept CLI (keeper.py) is asked through its host, which runs the same
    /T kill, reports the exit and then goes; the host's own tree is the
    fallback when it does not answer.
    """
    try:
        if p.poll() is not None:
            return True
        if A._is_keeper(p):
            p.kill()
            try:
                p.wait(timeout=8)
            except Exception:
                pass
            if p.poll() is None:
                p.hard_kill()
            return True
        agenthost._kill_pid_tree(p.pid)    # unreaped, so its pid cannot have been recycled
        try:
            p.wait(timeout=8)
        except Exception:
            pass
        return True
    except Exception:
        return False


def kill_all(key=None):
    """Kill every tracked process (optionally only one session's). Returns count."""
    n = 0
    with A._PLOCK:
        items = [(pid, p, k) for pid, (p, k) in A._PROCS.items()
                 if key is None or k == key]
    for pid, p, _k in items:
        if p.poll() is None and A._kill_tree(p):
            n += 1
        with A._PLOCK:
            A._PROCS.pop(pid, None)
    return n


def proc_table(fresh=False):
    """[(pid, name, command line)] for every process on this machine.

    Cached for a few seconds: restore() and the resume guard both want it in
    the same breath, and starting PowerShell costs the better part of a second.
    The COMMAND LINE is the point — see reap_stale for what reading only the
    image name cost us.
    """
    now = time.time()
    if not fresh and now - A._PTABLE["at"] < A._PTABLE_TTL:
        return A._PTABLE["rows"]
    rows = []
    try:
        import psutil
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            info = getattr(p, "info", None)
            if isinstance(info, dict):
                name = info.get("name") or ""
                cmd = " ".join(info.get("cmdline") or [])
            else:
                try:
                    name = p.name()
                    cmd = " ".join(p.cmdline() or [])
                except psutil.Error:
                    continue
            rows.append((p.pid, name, cmd))
        A._PTABLE["at"], A._PTABLE["rows"] = now, rows
        return rows
    except Exception:
        pass
    if os.name == "nt":
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | "
              "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, text=True, timeout=45, startupinfo=si,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            got = json.loads(out or "[]")
            for r in (got if isinstance(got, list) else [got]):
                rows.append((int(r.get("ProcessId") or 0), str(r.get("Name") or ""),
                             str(r.get("CommandLine") or "")))
        except (OSError, ValueError, subprocess.SubprocessError):
            return A._PTABLE["rows"]        # keep the last good answer
    else:
        try:
            out = subprocess.run(["ps", "-eo", "pid=,comm=,args="],
                                 capture_output=True, text=True, timeout=20,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            for ln in out.splitlines():
                p, _, rest = ln.strip().partition(" ")
                name, _, args = rest.strip().partition(" ")
                rows.append((int(p), name, args))
        except (OSError, ValueError, subprocess.SubprocessError):
            return A._PTABLE["rows"]
    A._PTABLE["at"], A._PTABLE["rows"] = now, rows
    return rows


def procs_for_sid(sid, table=None):
    """Every live CLI process running THIS claude session id, whoever started it.

    The session id on the command line is the only handle that crosses a server
    boundary: pids are per-server bookkeeping and another server has none.
    """
    sid = str(sid or "")
    if len(sid) < 8:
        return []
    pat = re.compile(r"--(?:resume|session-id)[=\s]+\"?" + re.escape(sid), re.I)
    return [(pid, name) for pid, name, cl in (table or A.proc_table())
            if pid and name.lower() in A._CLI_NAMES and pat.search(cl)]


def reap_stale(pids):
    """Kill agents left behind by a server that died without running atexit.

    PIDs are recycled, so a bare kill could hit an innocent process. Each one is
    therefore confirmed to still be part of a claude session before it is
    touched — BY ITS COMMAND LINE, not its image name. `claude` on Windows is
    launched through a cmd.exe shim, so the pid recorded in the sidecar is the
    shim's and an image-name test for "claude" never matched: this function
    silently killed nothing for its entire life. Four orphaned agents holding
    1.1 GB were found alive on one session id on 2026-09-06, one of them nine
    hours old, each a hot reload that had emptied `_SESSIONS` while the process
    it stood for went on running.
    """
    if not pids:
        return []
    killed = []
    table = A.proc_table()
    known = {pid: (name, cl) for pid, name, cl in table}
    for pid in pids[:16]:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        if pid in A._PROCS:
            continue                      # ours already, and tracked
        name, cl = known.get(pid, ("", ""))
        if not cl:
            continue                      # gone
        low = (name + " " + cl).lower()
        if "claude" not in low:
            continue                      # a recycled pid: leave it alone
        if "agenthost.py" in low:
            continue                      # a host is reattached, never reaped
        A._kill_pid(pid)
        killed.append(pid)
    return killed


def _kill_pid(pid):
    return agenthost._kill_pid_tree(pid)      # a stale CLI's tools go with it, as on Windows


def sid_holders(sid, mine=()):
    """[(pid, name, command line)] of every live process, other than `mine`
    and this server, whose command line runs claude session `sid`.

    Read-only, from a fresh table. A takeover used to kill what it found, and
    that is how the first CLI died when a second one started on its id
    (LESSONS 2026-10-04). The spawn guard asks this instead and refuses.
    A `--fork-session` names the id it branched from, but writes a new one."""
    mine = {int(x) for x in mine if x} | {os.getpid()}
    table = A.proc_table(fresh=True)
    rows = {pid: cl for pid, _name, cl in table}
    return [(pid, name, rows.get(pid, "")[:400])
            for pid, name in A.procs_for_sid(sid, table)
            if pid not in mine and "--fork-session" not in rows.get(pid, "")]


def live_sid_holders(sid, mine=()):
    """sid_holders, plus each live CLI the CLI's own registry (~/.claude/sessions/<pid>.json) says holds `sid`: a
    terminal `claude` that switched onto the id inside its session carries no `--resume <sid>` on its command line, and
    the CLI refuses a second start on it ("Session ID <id> is already in use"). A registry pid that no longer runs a CLI
    is a stale lock (_drop_cli_locks), not a holder. [(pid, name, command line)]."""
    mine = {int(x) for x in mine if x} | {os.getpid()}
    held = list(A.sid_holders(sid, mine))
    seen = {pid for pid, _n, _c in held}
    table = {pid: (name, cl) for pid, name, cl in A.proc_table()}
    try:
        entries = list(A._CLI_SESSIONS.glob("*.json"))
    except OSError:
        entries = []
    for f in entries:
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
            pid = int(m.get("pid") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if (str(m.get("sessionId") or "") != str(sid) or pid in mine or pid in seen or pid not in table
                or table[pid][0].lower() not in A._CLI_NAMES):
            continue
        held.append((pid, table[pid][0], table[pid][1][:400]))
        seen.add(pid)
    return held


def _drop_cli_locks(sid, live_pids):
    """Drop the CLI's registry entries for THIS session held by dead pids.

    Deliberately timid: the file must parse, name this very session id, agree
    with its own filename, and belong to a pid that is not running. Anything
    else — a format that has changed under us, another session, a process that
    is genuinely alive — is left alone, so the worst case is the stale-lock
    delay we already know how to survive rather than a lock broken under a
    conversation that was using it.
    """
    dropped = []
    try:
        entries = list(A._CLI_SESSIONS.glob("*.json"))
    except OSError:
        return dropped
    for f in entries:
        try:
            pid = int(f.stem)
        except ValueError:
            continue
        if pid in live_pids:
            continue                      # the lock is doing its job
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
            if str(m.get("sessionId") or "") != str(sid) or int(m.get("pid") or 0) != pid:
                continue
            f.unlink()
            dropped.append(pid)
            for k in A._CLI_SESSIONS.glob(f"{pid}.*.key"):
                k.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            continue
    return dropped


def live_procs(key=None):
    with A._PLOCK:
        return [pid for pid, (p, k) in A._PROCS.items()
                if p.poll() is None and (key is None or k == key)]


def find_cli():
    """Where the `claude` binary is. A HIT is cached for the life of the
    process; a MISS is never cached for more than _CLI_RETRY seconds.

    That asymmetry is the whole point (2026-09-06): npm deletes the shims
    before it rewrites them, so an upgrade leaves a second or two in which
    nothing named `claude` exists. `ccupdate.py` runs off server startup, so
    that window overlaps the first /state poll almost exactly — and a cached
    miss used to be permanent, leaving every pane saying "claude CLI not
    found" against a perfectly good install until someone restarted the
    server. A miss is now just a reading, and we take it again."""
    hit = A._CLI["path"]
    if hit and Path(hit).exists():
        return hit
    if not hit and A._CLI["checked"] and time.time() - A._CLI["checked"] < A._CLI_RETRY:
        return None
    tried = []
    w_exe = shutil.which("claude.exe")
    found = None
    if w_exe:
        found = w_exe
        tried.append(f"PATH exe: {w_exe}")
    if not found:
        for c in cli_candidates():
            tried.append(c)
            if Path(c).exists():
                found = c
                break
    if not found:
        w = shutil.which("claude") or shutil.which("claude.cmd")
        tried.append(f"PATH: {w or 'not on PATH'}")
        if w:
            if Path(w).suffix.lower() in (".cmd", ".ps1"):
                native = Path(w).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
                if native.exists():
                    found = str(native)
                else:
                    found = w
            else:
                found = w
    if not found:                     # the bare binary last: PATH's `claude` is the strangers-gate wrapper when there is one
        for c in cli_bare():
            tried.append(c)
            if Path(c).exists():
                found = c
                break
    A._CLI.update(path=found, checked=time.time(), tried=tried)
    if found:
        A._CLI.update(hit_at=time.time(), last_hit=found)
    return found


def _homes():
    """$HOME and the account's own home: a test copy runs under a fake HOME, a service under a bare one (18-11-2026)."""
    out = [Path.home()]
    try:
        import pwd
        out.append(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except (ImportError, KeyError, OSError):
        pass
    return list(dict.fromkeys(out))


def cli_candidates():
    """Every place a claude install lives, independent of PATH and $HOME. On the server npm's prefix is ~/.npm-global, whose
    bin/claude is the strangers-gate wrapper (tools/strangers/install_runtime.py): it comes before the bare binary. A
    systemd user unit (a test copy) has neither that bin on PATH nor the real $HOME, which is how test copies said
    "Claude CLI not found" before /usr/local/bin/claude existed (18-11-2026)."""
    out = list(A.CANDIDATES)
    prefix = os.environ.get("NPM_CONFIG_PREFIX") or os.environ.get("npm_config_prefix")
    if prefix:
        out.append(str(Path(prefix) / "bin/claude"))
    homes = _homes()
    for h in homes:
        out += [str(h / ".npm-global/bin/claude"), str(h / ".local/bin/claude"), str(h / ".claude/local/claude")]
    out.append("/usr/bin/claude")
    return list(dict.fromkeys(out))


def cli_bare():
    """npm's bare binary under each home: tried after PATH, since it skips the strangers-gate wrapper."""
    return list(dict.fromkeys(str(h / ".npm-global/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe") for h in _homes()))
