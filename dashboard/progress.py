"""Dashboard progress reporting. Any long-running script calls report() and the
run appears on the localhost dashboard (http://127.0.0.1:8377) within 2s.

    from dashboard.progress import register_artifact, report
    attempt = report("my-run", "human title", done=3, total=10,
                     detail="seed 3 fold 2")
    ...
    register_artifact("my-run", attempt, "results/predictions.csv",
                      role="predictions", step="predict")
    report("my-run", "human title", done=10, total=10, outcome="success",
           attempt_id=attempt)

done may be fractional (e.g. seed + fold/n_folds) or a numpy scalar. Same run
name overwrites the same card; each attempt keeps its own terminal receipt.
report() never raises: a dashboard problem must not end a run.
"""
import hashlib
import json
import math
import os
import socket
import sys
import time
import uuid
from pathlib import Path

try:                       # dashboard runs under pythonw; see workbench/noconsole.py
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from workbench import noconsole
    noconsole.install()
except Exception:
    pass

from workbench import jsonledger

STATUS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "status")

_server_checked = False
_attempts = {}
OUTCOMES = {"success", "failure", "cancelled", "unknown"}


def _process_info(pid):
    """Process adapter: absence is evidence; access errors are not an exit."""
    try:
        import psutil
    except ImportError:
        return "unknown", None
    try:
        p = psutil.Process(pid)
        if p.status() == psutil.STATUS_ZOMBIE:
            return "exited", None
        return "alive", p.create_time()
    except psutil.NoSuchProcess:
        return "exited", None
    except (psutil.Error, OSError, ValueError, OverflowError):
        return "unknown", None


def process_state(card):
    """Check this host AND birth identity, never just a recycled PID."""
    # Transport provenance wins even when two machines have the same hostname.
    if card.get("remote_host_id") or card.get("remote"):
        return "remote"
    host = card.get("host")
    if host and host != socket.gethostname():
        return "remote"
    pid, birth = card.get("pid"), card.get("process_started")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return "unknown"
    if not host:
        # A card from before host/birth were recorded: a missing pid is still an exit, and a process born after
        # the card's last report cannot be the one that wrote it. Without this a dead run sat in the chat strip
        # as "stalled" for hours ("make sure that never happens again").
        state, actual = _process_info(pid)
        updated = card.get("updated")
        if state == "alive" and actual is not None and isinstance(updated, (int, float)) and actual > updated + 2:
            return "reused"
        return "exited" if state == "exited" else "unknown"
    if not isinstance(birth, (int, float)) or not math.isfinite(birth):
        return "unknown"
    state, actual = _process_info(pid)
    if state == "alive":
        if actual is None:
            return "unknown"
        return "alive" if actual == birth else "reused"
    return state


# ── run liveness from evidence (2026-10-05) ─────────────────────────────
# The card's pid is whoever reported first, often a one-shot launcher. On
# 10-04 a `python -c` launcher exited at once and the owner was mailed "unknown"
# while three auditors worked for 18 more minutes. A run counts as exited
# only when nothing that belongs to it is alive and its last report is older
# than its own cadence allows.

GRACE_FLOOR = 60        # s: launcher exit to a worker's first report
GRACE_CEILING = 900     # s: the longest a dead run can still read as alive
_KEEP = 8               # reporters/owners kept per attempt; beats keep 12
# A one-liner's owner is the first ancestor that is not one of these.
_SHELLS = {"bash", "sh", "zsh", "dash", "fish", "cmd", "powershell", "pwsh",
           "conhost", "env", "nohup", "timeout", "winpty", "py"}
# Reaching one of these means a person typed it: no process owns the run.
_HOSTS = {"explorer", "windowsterminal", "openconsole", "code", "cursor",
          "services", "svchost", "wininit", "winlogon", "system", "init",
          "systemd", "launchd", "sshd", "login", "tmux", "screen"}
# Long-lived helpers an agent session leaves behind that are not its work:
# a background job named or launched like one never wakes the session
# (workbench/panes/shellwake.py). MCP servers the CLI starts itself are its
# own children and are skipped by ancestry; these catch the ones that are not.
_HELPERS = {"claude", "conhost", "git-credential-manager", "ssh-agent", "gpg-agent",
            "keyboxd", "dirmngr", "crashpad_handler", "mspdbsrv", "vctip"}
_HELPER_MARKS = ("mcp-server", "mcp_server", "@modelcontextprotocol", "@playwright/mcp",
                 "agenthost.py")
_table = (0.0, {})


def _is_server(cmdline):
    """A Workbench or dashboard server outlives every run it ever touched."""
    line = " ".join(cmdline or ()).replace("\\", "/").lower()
    return any(m in line for m in ("workbench/server.py", "dashboard/server.py",
                                   "scratch_server.py"))


def _one_liner():
    return not sys.argv or sys.argv[0] in ("-c", "-", "")


def _owner():
    """A `python -c` or stdin one-liner reports for whoever ran it: the agent
    session or launcher script above its shells. That process belongs to the run."""
    if not _one_liner():
        return None
    try:
        import psutil
        p = psutil.Process().parent()
        for _ in range(8):
            if p is None:
                return None
            name = p.name().lower().removesuffix(".exe")
            if name in _SHELLS:
                p = p.parent()
                continue
            if name in _HOSTS or _is_server(p.cmdline()):
                return None
            return [p.pid, p.create_time()]
    except Exception:
        return None
    return None


def _merge(old, new, keep):
    out = [x for x in (old or []) if isinstance(x, list) and x not in (new or [])]
    return (out + list(new or []))[-keep:]


def grace_window(card):
    """Seconds a run may go silent with no live process: 3x its median report
    gap, clamped to [GRACE_FLOOR, GRACE_CEILING]."""
    beats = sorted(b for b in card.get("beats") or ()
                   if isinstance(b, (int, float)) and math.isfinite(b))
    gaps = [b - a for a, b in zip(beats, beats[1:]) if b > a]
    if not gaps:
        return GRACE_FLOOR
    gaps.sort()
    mid = len(gaps) // 2
    median = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2
    return min(GRACE_CEILING, max(GRACE_FLOOR, 3 * median))


def _proc_scan(root="/proc"):
    """Linux: the same table read straight from /proc/<pid>/stat, ~5x cheaper than psutil's scan (17 ms -> 3 ms
    for 740 processes, 02-12) with psutil's own arithmetic, so a birth here equals psutil's create_time()."""
    ticks = os.sysconf("SC_CLK_TCK")
    with open(root + "/stat", "rb") as f:
        boot = next(float(line.split()[1]) for line in f if line.startswith(b"btime"))
    table = {}
    for name in os.listdir(root):
        if not name.isdigit():
            continue
        try:
            fd = os.open(f"{root}/{name}/stat", os.O_RDONLY)
            try:
                data = os.read(fd, 4096)
            finally:
                os.close(fd)
        except OSError:
            continue              # ended since the listing
        rp = data.rfind(b")")
        if rp < 0:
            continue
        fields = data[rp + 2:].split(None, 20)    # the name may hold spaces and parentheses
        if len(fields) < 20 or fields[0] == b"Z":
            continue              # zombie: ended, only its parent has not collected it yet
        try:
            table[int(name)] = (int(fields[1]), float(fields[19]) / ticks + boot)
        except ValueError:
            continue
    return table


def _process_table():
    """{pid: (ppid, create_time)} for this host, cached 5 s: the scan costs
    ~20 ms warm and the outbox sweeps every 2 s."""
    global _table
    now = time.monotonic()
    if now < _table[0]:
        return _table[1]
    table = {}
    try:
        if sys.platform.startswith("linux") and os.path.exists("/proc/self/stat"):
            _table = (now + 5, _proc_scan())
            return _table[1]
    except Exception:
        pass                      # an odd /proc: psutil below
    try:
        import psutil
        posix = os.name != "nt"       # Windows has no zombies, and asking for the status there is slow
        for p in psutil.process_iter(["pid", "ppid", "create_time"] + (["status"] if posix else [])):
            if posix and p.info["status"] == psutil.STATUS_ZOMBIE:
                continue          # ended, only its parent has not collected it yet
            if p.info["ppid"] is not None and p.info["create_time"] is not None:
                table[p.info["pid"]] = (p.info["ppid"], p.info["create_time"])
    except Exception:
        table = {}
    _table = (now + 5, table)
    return table


def _members(card):
    """(pid, birth) of every process recorded as belonging to the attempt.
    Owners count only while one-liners did all the reporting: once a script
    reports, its own death must surface even if the session lives on."""
    owners = (card.get("owners") or []) if card.get("one_liners_only") else []
    seen = set()
    for pid, birth in [(card.get("pid"), card.get("process_started"))] + [
            tuple(x[:2]) for x in (card.get("reporters") or []) + owners
            if isinstance(x, list) and len(x) >= 2]:
        if (isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
                and isinstance(birth, (int, float)) and math.isfinite(birth)
                and (pid, birth) not in seen):
            seen.add((pid, birth))
            yield pid, birth


_ENV_VAR = "WB_RUN_ATTEMPTS"      # POSIX: the attempts a process reported, inherited by everything it starts
_ENV_SEEN = {}                    # (pid, birth) -> its attempts (read once per life)


def _mark_attempt(attempt):
    """POSIX re-parents an orphan to init, so a child that outlives its launcher is no longer linked to it by ppid
    (Windows keeps the stale ppid). Children started after a report() inherit this variable instead."""
    if os.name == "nt":
        return
    have = [a for a in os.environ.get(_ENV_VAR, "").split(",") if a]
    if attempt not in have:
        os.environ[_ENV_VAR] = ",".join((have + [attempt])[-8:])


def _env_attempts(pid, birth):
    key = (pid, birth)
    if key not in _ENV_SEEN:
        found = set()
        try:
            import psutil
            p = psutil.Process(pid)
            if p.create_time() == birth:
                found = set(p.environ().get(_ENV_VAR, "").split(","))
        except Exception:
            pass          # gone or denied: never proof
        if len(_ENV_SEEN) > 5000:
            _ENV_SEEN.clear()
        _ENV_SEEN[key] = found
    return _ENV_SEEN[key]


def _descendants(card, members=None):
    """(pid, birth) of each live process started by a member, newest first, servers left out. Windows keeps an
    orphan's parent pid, so the link is the ppid (a child born after the pid's current holder is the holder's);
    POSIX adds the processes that carry this attempt's id in their environment."""
    table = _process_table()
    frontier, seen, out = list(_members(card) if members is None else members), set(), []
    attempt = card.get("attempt_id")
    if attempt and os.name != "nt":
        me = os.getpid()
        for pid, (_ppid, born) in table.items():
            if pid != me and attempt in _env_attempts(pid, born) and (pid, born) not in seen:
                seen.add((pid, born))
                out.append((pid, born))
    by_ppid = {}
    for child, (ppid, born) in table.items():
        by_ppid.setdefault(ppid, []).append((child, born))
    while frontier:
        pid, birth = frontier.pop()
        holder = table.get(pid)
        for child, born in by_ppid.get(pid, ()):
            if (child, born) in seen or born < birth:
                continue
            if holder and holder[1] != birth and born >= holder[1]:
                continue
            seen.add((child, born))
            out.append((child, born))
            frontier.append((child, born))
    live = []
    for child, born in sorted(out, key=lambda x: -x[1]):
        try:
            import psutil
            if _is_server(psutil.Process(child).cmdline()):
                continue
        except Exception:
            continue          # gone or denied since the scan: no proof
        live.append((child, born))
    return live


def _live_descendant(card):
    """A process started by a member outlives it."""
    return bool(_descendants(card))


def liveness_evidence(card, now=None):
    """(state, basis). state is process_state's vocabulary; only a death claim
    ("exited"/"reused") is second-guessed. basis says what kept it alive:
    pid, member, descendant or recent; "" otherwise."""
    state = process_state(card)
    if state not in ("exited", "reused"):
        return state, "pid" if state == "alive" else ""
    states = []
    for pid, birth in _members(card):
        s = process_state(dict(card, pid=pid, process_started=birth))
        if s == "alive":
            return "alive", "member"
        states.append(s)
    if _live_descendant(card):
        return "alive", "descendant"
    now = time.time() if now is None else now
    updated = card.get("updated")
    if isinstance(updated, (int, float)) and now - updated < grace_window(card):
        return "alive", "recent"
    # Denied inspection of any member proves nothing either way.
    return ("unknown" if "unknown" in states else state), ""


def liveness(card, now=None):
    """Is anything that belongs to this run alive? See liveness_evidence."""
    return liveness_evidence(card, now)[0]


def _journal_path(run_id):
    name = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    return Path(STATUS_DIR) / ".attempts" / (name + ".json")


def _publish(card):
    """Serialize attempts, retain tombstones, then mirror the current card.

    The journal survives card cleanup. A terminal snapshot is immutable and
    retried against the ledger even if a previous append failed.
    """
    path = _journal_path(card["run"])
    with jsonledger.lock_for(path), jsonledger._file_lock(path):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or not isinstance(state.get("attempts"), dict):
                raise ValueError("journal is not an attempts object")
        except FileNotFoundError:
            state = {"current": None, "attempts": {}}
        except (ValueError, UnicodeError):
            # Corrupt journal: set it aside (kept, never silently dropped) and start a fresh one. Earlier attempts'
            # tombstones of this run live only in the .bad file, so a late write of an old attempt is no longer
            # recognised as superseded; the alternative was every report of this run failing for good.
            try:
                path.replace(path.with_name(path.name + f".bad-{int(time.time())}"))
            except OSError:
                pass
            state = {"current": None, "attempts": {}}
        attempt = card["attempt_id"]
        old = state["attempts"].get(attempt)
        superseded = old and state["current"] != attempt
        if superseded and not card.get("finished"):
            if old.get("finished"):
                _ledger(old)
            return
        if old and old.get("finished"):
            card = old
        else:
            if old:
                for key in ("started", "host", "pid", "process_started", "script",
                            "project_root", "argv", "script_argv", "sid",
                            "artifact_receipts"):
                    card[key] = old.get(key)
                card["purpose"] = card.get("purpose") or old.get("purpose", "")
                card["next_action"] = card.get("next_action") or old.get("next_action", "")
                card["long_ok"] = card.get("long_ok") or old.get("long_ok", "")
                if card.get("wake") is None:
                    card["wake"] = old.get("wake")
                # Every reporter and one-liner owner stays evidence of life.
                seed = [[old.get("pid"), old.get("process_started")]]
                card["reporters"] = _merge(old.get("reporters") or seed,
                                           card.get("reporters"), _KEEP)
                card["owners"] = _merge(old.get("owners"), card.get("owners"), _KEEP)
                card["one_liners_only"] = bool(card.get("one_liners_only")
                                               and old.get("one_liners_only"))
                card["beats"] = ([b for b in old.get("beats") or ()
                                  if isinstance(b, (int, float))] + (card.get("beats") or []))[-12:]
                if card.get("artifacts") is None:
                    card["artifacts"] = old.get("artifacts")
            if card.get("artifact_receipts"):
                card["artifacts"] = card["artifact_receipts"]
            elif card.get("finished") and card.get("artifacts") is None and card.get("project_root"):
                try:
                    card["artifacts"] = _artifacts(card["project_root"], card["started"], card["updated"])
                except Exception as e:
                    # Missing output metadata must not lose a terminal outcome.
                    card["artifacts"], card["artifact_error"] = [], str(e)
            # Allocate under the journal lock, including cooperating reporters.
            # Remote receivers order by this counter, never by a host's clock.
            card["seq"] = (old.get("seq", 0) if old else 0) + 1
            state["attempts"][attempt] = card
            if not superseded:
                state["current"] = attempt
            _write_card(str(path), state)
        # The attempt journal can replay this enqueue after a crash or full disk.
        # Completion mail must survive even when the card mirror or ledger fails.
        if card.get("finished"):
            _mail(card)
        # The journal goes first: a failed mirror cannot reopen an attempt.
        try:
            if not superseded:
                _write_card(os.path.join(STATUS_DIR, card["run"] + ".json"), card)
        finally:
            if card.get("finished"):
                _ledger(card)


def _mail(card):
    """Wake the agent session that started the run with its outcome."""
    from workbench.panes.agentchildren import from_card
    try:
        from_card(card)
    except ValueError:
        # The monitor already mailed this attempt as "exited, outcome
        # unknown" (its reporter was a short-lived process). That mail
        # stands; the card and ledger must still get the real outcome,
        # which this exception used to drop silently (2026-10-04).
        pass


_REAL = {}                        # the ledger and mail functions before isolate() replaced them (filled at import end)


def isolate(status_dir):
    """An isolated run (a test, a dispatch probe): its cards go to status_dir, the
    dashboard server is not started, no line goes to the permanent run ledger and no
    completion mail wakes the agent that launched it. The mail used to go out: an
    agent running the dispatch tests was woken by every fake batch, 129 in one
    evening (2026-10-08)."""
    global STATUS_DIR, _server_checked, _ledger, _mail
    os.makedirs(status_dir, exist_ok=True)
    STATUS_DIR = str(status_dir)
    _server_checked = True
    _ledger = _mail = lambda *a, **k: None


def _ensure_server():
    """Self-heal: if the dashboard server isn't listening, spawn it detached.
    Probed once per process (first report() call); must never raise."""
    global _server_checked
    if _server_checked:
        return
    _server_checked = True
    if os.environ.get("WB_SCRATCH_ROOT"):
        # a scratch checkout's dashboard would take the host's real port and outlive the test (the server, 2026-10-08:
        # one held 8377, so the fleet-dashboard unit could not bind)
        return
    import socket
    try:
        from workbench import host_config
        port = host_config.load()["ports"]["dashboard"]
    except (ImportError, ValueError, OSError):
        return
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
        return
    except OSError:
        pass
    import subprocess
    import sys
    server = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "server.py")
    pyw = sys.executable.replace("python.exe", "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    try:
        subprocess.Popen(
            [pyw, server, "--port", str(port)],
            creationflags=(0x00000008 | 0x00000200 if os.name == "nt" else 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True)
    except OSError:
        pass


def _plain(v):
    """done/total as a JSON-safe number. A numpy scalar (np.int64 from a
    len() of an array, np.float32 from a mean) made json.dump raise TypeError
    inside the run; a NaN went out as bare NaN, which JSON.parse rejects."""
    try:
        v = v.item() if hasattr(v, "item") else v
        v = float(v) if not isinstance(v, int) or isinstance(v, bool) else v
    except (TypeError, ValueError):
        return 0
    return v if isinstance(v, int) or math.isfinite(v) else 0


def ledger_ts(now):
    """Ledger time with its UTC offset ("2026-10-06T07:48:05+03:00"), so a
    row imported from a host in another timezone reads the right age. Older
    rows carry no offset and mean the source host's local time."""
    import datetime
    return datetime.datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds")


def report(run_id, title, done, total, detail="", finished=False,
           purpose="", *, attempt_id=None, outcome=None, reason="", artifacts=None,
           next_action="", wake=None, long_ok=""):
    """Report progress and return the attempt id (None on reporting failure).

    outcome: success, failure, cancelled or unknown; any outcome ends the
    attempt. finished=True alone means unknown, never inferred success.
    Omit attempt_id for one attempt per run name per reporting process. To
    rerun in the same process, pass a fresh uuid.uuid4().hex on every call
    for that new attempt. Cooperating reporters must share that id.
    Terminal reports are immutable; a late heartbeat cannot reopen them.
    purpose is inherited within an attempt when omitted on later calls.
    artifacts optionally names output paths or metadata dicts (path/uri,
    size_bytes, sha256, etc.). These references travel with remote receipts;
    their contents are never transferred. Omission inherits the prior list.
    register_artifact() receipts take precedence over supplied references.
    The agent session that started the run is woken once when it ends;
    next_action is the line that wake carries, and wake=False opts the
    attempt out (its notice still shows). Both are inherited when omitted.
    long_ok is the owner's approval of a long run in his words ('"..."'), also inherited: without it the watcher wakes
    the owner of a run that stops moving or would take over 24 h (tools/watcher/runpace.py).
    """
    try:
        _ensure_server()
        run_id = str(run_id)
        if not run_id or any(c in run_id for c in '/\\:') or run_id in ('.', '..'):
            return None
        if outcome is not None and outcome not in OUTCOMES:
            return None
        if artifacts is not None and (not isinstance(artifacts, list) or
                any(not isinstance(ref, (str, dict)) for ref in artifacts)):
            return None
        pid = os.getpid()
        host = socket.gethostname()
        _, birth = _process_info(pid)
        # A temporarily unavailable process probe must not create a new attempt.
        # A new OS process has a fresh map; forks differ by pid.
        key = (os.path.abspath(STATUS_DIR), run_id, host, pid)
        attempt = str(attempt_id) if attempt_id is not None else _attempts.setdefault(
            key, uuid.uuid4().hex)
        if not attempt:
            return None
        _mark_attempt(attempt)
        now = time.time()
        terminal = bool(finished) or outcome is not None
        script = os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else ""
        _publish({
            "run": run_id, "attempt_id": attempt, "title": title,
            "done": _plain(done), "total": _plain(total), "detail": detail,
            "finished": terminal, "outcome": (outcome or "unknown") if terminal else None,
            "reason": str(reason), "purpose": purpose, "started": now, "updated": now,
            "next_action": str(next_action)[:300], "wake": None if wake is None else bool(wake),
            "long_ok": str(long_ok)[:300] if long_ok else "",
            "artifacts": artifacts,
            "pid": pid, "host": host, "process_started": birth,
            "reporters": [[pid, birth]], "owners": [o for o in [_owner()] if o],
            "one_liners_only": _one_liner(),
            "beats": [now], "script": script, "project_root": _project_root(script or os.getcwd()),
            "argv": " ".join(sys.argv)[:300], "script_argv": sys.argv[1:][:20],
            "sid": _launcher_sid()})
        return attempt
    except Exception:              # reporting must never end the experiment
        return None


def _artifact_snapshot(root, path, role, step):
    """Return one stable, project-relative file receipt, or None.

    The two fstat calls keep a file that is actively being written from
    acquiring a size from one instant and a hash from another. Retrying is
    deliberately bounded: artifact bookkeeping must not hold up a run.
    """
    root = Path(root).resolve()
    candidate = Path(path)
    candidate = candidate if candidate.is_absolute() else root / candidate
    try:
        candidate = candidate.resolve(strict=True)
        candidate.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    if not candidate.is_file():
        return None
    for _ in range(3):
        try:
            digest = hashlib.sha256()
            with candidate.open("rb") as f:
                before = os.fstat(f.fileno())
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    digest.update(chunk)
                after = os.fstat(f.fileno())
            identity = lambda s: (s.st_size, s.st_mtime_ns)
            if identity(before) != identity(after):
                continue
            return {
                "path": candidate.relative_to(root).as_posix(),
                "size": after.st_size,
                "sha256": digest.hexdigest(),
                "role": str(role or "output"),
                "step": str(step or ""),
                "provenance": "explicit",
            }
        except OSError:
            return None
    return None


def register_artifact(run_id, attempt_id, path, *, role="output", step=""):
    """Attach a file receipt to one reported attempt.

    ``report()`` must have created the attempt first. The file must exist
    inside that attempt's project root. Re-registering a path replaces its
    receipt, which lets a producer register a completed file after an earlier
    partial checkpoint without adding duplicate manifest rows. Returns False
    on invalid input or persistence failure and never interrupts the run.
    """
    try:
        run_id, attempt_id = str(run_id), str(attempt_id or "")
        if (not run_id or not attempt_id or any(c in run_id for c in '/\\:')
                or run_id in ('.', '..')):
            return False
        journal = _journal_path(run_id)
        with jsonledger.lock_for(journal), jsonledger._file_lock(journal):
            try:
                state = json.loads(journal.read_text(encoding="utf-8"))
            except (FileNotFoundError, ValueError, UnicodeError):
                return False
            card = state.get("attempts", {}).get(attempt_id)
            if not isinstance(card, dict) or card.get("finished"):
                return False
            receipt = _artifact_snapshot(card.get("project_root"), path, role, step)
            if receipt is None:
                return False
            by_path = {
                str(a.get("path")): a for a in (card.get("artifact_receipts") or [])
                if isinstance(a, dict) and a.get("path")
            }
            by_path[receipt["path"]] = receipt
            card["artifact_receipts"] = sorted(
                by_path.values(), key=lambda a: (a["path"], a.get("role", ""),
                                                 a.get("step", "")))
            card["artifacts"] = card["artifact_receipts"]
            # Registration changes the remote snapshot just like a heartbeat.
            card["seq"] = card.get("seq", 0) + 1
            state["attempts"][attempt_id] = card
            _write_card(str(journal), state)
            if state.get("current") == attempt_id:
                _write_card(os.path.join(STATUS_DIR, run_id + ".json"), card)
        return True
    except Exception:              # artifact reporting must never end the experiment
        return False


def _launcher_sid():
    """Claude Code and Codex both hand their session id to every child process
    (agy's binary carries ANTIGRAVITY_CONVERSATION_ID; not yet seen in a child).
    A lanes job (LANE_ID set) wakes nobody: its holder inherited the session that started it, so every stage
    of every job woke that pane; the lane's own end ping (wbnotify to the adder's WB_AGENT_KEY) is the wake (12-10)."""
    if os.environ.get("LANE_ID"):
        return ""
    return (os.environ.get("WORKBENCH_RUN_SID") or os.environ.get("CLAUDE_CODE_SESSION_ID")
            or os.environ.get("CODEX_THREAD_ID") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or "")


def _write_card(path, card):
    # default=str: a Path title or a numpy detail is shown, not a TypeError
    body = json.dumps(card, default=str)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # per process: two reporters sharing a run id (a wrapper and its child)
    # must not write into, or rename away, each other's temp file
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        # os.replace can transiently fail on Windows while the dashboard (or AV)
        # has the destination open; progress reporting must never kill a run.
        for attempt in range(3):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.2 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ── durable run ledger (added 2026-08-30) ──────────────────────────────
# The dashboard card is ephemeral: the server hides finished runs after a
# day and a rerun overwrites the same file. Every finished run therefore
# also appends ONE immutable line to <project>/registry/runs.jsonl, where
# <project> is the nearest ancestor of the running script holding a
# CLAUDE.md (scoped maps can declare `ledger-root: inherit`). Scripts need no
# edit — they already call report(). Explicit registration is optional.
# Exact registrations become immutable artifact receipts. Runs without them
# keep the watched-directory fallback, visibly labeled as inferred.
#
# Like every other line in this module, this must never kill a run.

_WATCH_DEFAULT = ("results", "qc/results", "figures", "qc/figures")


def _project_root(start):
    p = os.path.abspath(start)
    p = p if os.path.isdir(p) else os.path.dirname(p)
    while True:
        marker = os.path.join(p, "CLAUDE.md")
        if os.path.exists(marker):
            # A scoped instruction map isn't necessarily a research project.
            # Workbench and Study runs still belong in the workspace ledger.
            try:
                with open(marker, encoding="utf-8-sig") as f:
                    inherit = "<!-- ledger-root: inherit -->" in f.read(2048)
            except (OSError, UnicodeError):
                inherit = False
            if not inherit:
                return p
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent


def _git(root):
    import subprocess
    try:
        env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
        run = lambda *a: subprocess.run(
            ["git", "-C", root, *a], capture_output=True, text=True,
            timeout=10, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        return run("rev-parse", "--short", "HEAD"), bool(run("status", "--porcelain"))
    except Exception:
        return "", False


def _artifacts(root, since, until):
    """Files in watched dirs written during the run, explicitly inferred."""
    out = []
    for rel in _WATCH_DEFAULT:
        base = os.path.join(root, rel.replace("/", os.sep))
        if not os.path.isdir(base):
            continue
        for dirpath, _, names in os.walk(base):
            for nm in names:
                fp = os.path.join(dirpath, nm)
                try:
                    m = os.path.getmtime(fp)
                except OSError:
                    continue
                if since - 2 <= m <= until + 2:
                    out.append({
                        "path": os.path.relpath(fp, root).replace(os.sep, "/"),
                        "provenance": "inferred",
                    })
        if len(out) > 400:            # runaway guard; never block a run
            break
    return sorted(out, key=lambda a: a["path"])[:400]


def _ledger(card):
    """Append once per (run, attempt), sharing the lock with Runs verdicts."""
    root = card.get("project_root")
    if not root:
        return
    path = Path(root) / "registry" / "runs.jsonl"
    with jsonledger.lock_for(path), jsonledger._file_lock(path):
        raw = path.read_bytes() if path.exists() else b""
        for line in raw.splitlines():
            try:
                old = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if (isinstance(old, dict) and old.get("run") == card["run"]
                    and old.get("attempt_id") == card["attempt_id"]
                    and old.get("outcome") in OUTCOMES):
                return
        now, started = card["updated"], card["started"]
        script = card.get("script")
        sha, dirty = _git(root)
        refs = (card.get("artifact_receipts") or
                (card.get("artifacts") if card.get("artifacts") is not None
                 else _artifacts(root, started, now)))
        rec = {
            "ts": ledger_ts(now),
            "run": card["run"], "attempt_id": card["attempt_id"],
            "seq": card.get("seq"),
            "outcome": card["outcome"], "reason": card.get("reason", ""),
            "host": card.get("host"), "pid": card.get("pid"),
            "process_started": card.get("process_started"),
            "started": started, "updated": now,
            "title": card["title"], "purpose": card["purpose"],
            "script": (os.path.relpath(script, root).replace(os.sep, "/")
                       if script else ""),
            "argv": card.get("script_argv", []), "sha": sha, "dirty": dirty,
            "seconds": round(max(0.0, now - started), 1),
            # Keep the ledger's historical path-list contract for other readers.
            "artifacts": [a if isinstance(a, str) else str(a.get("path") or a.get("uri") or "")
                          for a in refs], "verdict": "",
        }
        if any(isinstance(a, dict) for a in refs):
            rec["artifact_manifest"] = refs
        path.parent.mkdir(parents=True, exist_ok=True)
        lead = b"" if not raw or raw.endswith(b"\n") else b"\n"
        with open(path, "ab") as f:
            f.write(lead + json.dumps(rec, ensure_ascii=False, default=str).encode("utf-8") + b"\n")
            f.flush()
            os.fsync(f.fileno())


# isolate() rebinds _ledger and _mail for the rest of the process. A process that runs many runs (the unit test suite: the
# dispatch orchestrator isolates in-process) takes the real ones back from here (test_run_outcomes.Fixture, 24-10-2026).
_REAL.update(ledger=_ledger, mail=_mail)
