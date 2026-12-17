#!/usr/bin/env python
"""A pane change reaches the owner as a test copy on his ledger; his Pass merges it ("stuff shouldnt be tested in my
live agent pane"; "we for a reason have a sign off process and that change itself should go through it").

    python tools/testcopy.py up <branch> [--seed workbench/test/x.py]     the worker's one command
    python tools/testcopy.py stop|list ...                                          stop one, list them

`up` records the branch's sha and prints the link to put in the report: /api/testcopy/open?name=<name>, which goes through
the loop and onto the ledger like any report page. He clicks it and lands in the copy, from the laptop and the phone
(tools/testcopy_door.py); there is no port to type and no login.

What he sees is what the merge would make: the tree of `git merge-tree --write-tree main <sha>`, rebuilt each start, served
by a fixture Workbench (workbench/test/fixture_probe.py serve) with a scripted CLI and a fake home. When main has moved so that the
branch conflicts, his click still opens: the branch as it stands, the pill saying so, and its worker told to merge main and bring it again
("the test copies are frequently broken in the ledgers"; a sibling's Pass broke "report chat status" that way the same hour).

Kept warm ("i dont see why test copy needs 13s to open? i want it instant"). Every copy on his ledger is kept: the live server's keeper
(panes/testcopy.py keep_ledger) marks it every KEEP_EVERY_S and starts it when it is down, so his click lands on a copy that is already up. A kept copy
has no idle stop and no hard limit and is never evicted; when main moves under it, or it has run HARD_S, it rebuilds in place when nobody has used it for
IN_USE_S: the new fixture comes up beside the old one and the door switches to it, so the door never closes. A mark lapses KEEP_S after the keeper last
saw the row: off his ledger, or no live server to keep it, a copy goes back to the rules below. Measured 06-11: 210-330 MB a copy, so 6 on his ledger are 1.5 GB.
A copy whose record has "memory" {high, max} gets that cap instead of MEMORY_HIGH/MAX: the showcase runs two servers at once while it rebuilds (1.3 GB measured, 06-11), and systemd-oomd killed it at 833M against 768M.

Lifecycle. A copy is a transient systemd service of its own (no session's child, so the loop does not read it as a job the
worker left running, and it outlives the worker), at most MEMORY_MAX. Measured 03-11: 2 s to ready, 120 MB, about 40 MB per
open chat. It stops IDLE_S after the last real use, AFTER_VERDICT_S after his Pass, Fail or Later, or at HARD_S; his next click
on the link starts it again, on a fresh fake home. Several may run; past MAX_RUNNING the least recently used one stops, unless it was used in the
last IN_USE_S, and under MIN_AVAIL_GIB free none starts (the machine has 44 GB and was overloaded on 02-11). A held copy (up --hold) has no idle stop, no hard
limit and is never the one evicted: for a link no server can restart yet, the copy of this very tool before its merge. It stops on a
verdict on its record or on `stop`; a reboot or the kernel's OOM killer can still end it, and only another `up` brings it back.
"""
import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

LINK = "/api/testcopy/open?name="
LAND = "#workspace/home"
AUTO = "auto-reviewed"            # a blind review on the copy, for a change with nothing for him to see (panes/signoff.py _cleared); tools/githooks/pane_pass.py reads it
PORTS = range(8900, 9000)         # the top of the scratch range (workbench/test/scratch_harness.py allows 8500-8999)
MAX_RUNNING = 8                    # 8 at the 1 GB cap is under what MIN_AVAIL_GIB keeps free on this 44 GB machine. It was 4: five workers' copies were up on 05-11, so each cold click stopped someone's
IN_USE_S = 10 * 60                # a copy he or its worker touched this recently is not the one evicted: that is the tab he is reading
UNIT_TRIES = 8
PLACEHOLDER_S = 30                # how long start()'s own line stands for a supervisor that has not written its own
MIN_AVAIL_GIB = 6                 # the machine's own stop line (panes/memgate.py AVAIL_STOP)
MEMORY_HIGH, MEMORY_MAX = "768M", "1G"     # 120 MB + 40 MB per chat, so about 15 chats before it slows and 20 before it is killed
READY_S = 45
SEED_S = 120                      # a seed's own limit: the door opens only after it, so he never lands on a half-seeded copy
NO_MERGE = "it no longer merges into main: "
NO_SEED = "on the merge with main "
KEEP_DAYS = 7                     # a judged copy's record, then it goes
IDLE_S = 30 * 60
AFTER_VERDICT_S = 5 * 60
HARD_S = 4 * 3600
HELD_MAX_S = 10 * 365 * 86400    # the fixture server insists on a limit; a held copy's is none in practice
KEEP_S = 10 * 60                  # a keep mark lasts this long after the keeper last saw the row on his ledger
KEEP_RETRY_S = 120                # the keeper tries a copy that will not start again only after this
REFRESH_CHECK_S = 60              # how often a kept copy asks whether main moved under it
FIXTURE_MAX_S = 6 * HARD_S        # the fixture's own limit: the supervisor's rules stop it long before, a kept one rebuilds before
PANE_TREES = ("workbench", "tools", "dashboard", "reading-bridge")
SESSION_ENV = ("WB_AGENT_KEY", "WB_AGENT_TITLE", "WB_PROJECT", "WB_SERVER", "WB_HOST_CONFIG", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
               "CODEX_THREAD_ID", "GEMINI_SESSION_ID", "WB_SCRATCH_TOKEN", "WB_SCRATCH_ROOT", "WB_TESTCOPY", "INVOCATION_ID", "JOURNAL_STREAM")


def _env_s(name, default):
    return float(os.environ.get(name) or default)


def main_ref():
    """What a copy merges with: main; a scratch check of this tool may name its own branch (tools/testcopy_clicks.py)."""
    return os.environ.get("WB_TESTCOPY_MAIN") or "main"


def _git(repo, *args, check=True, env=None, input=None):
    r = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace",
                       **({"input": input} if input is not None else {"stdin": subprocess.DEVNULL}), env=env, creationflags=NO_WINDOW)
    if check and r.returncode:
        raise RuntimeError(f"git {args[0]}: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip() if check else r


_ROOTS = {}


def repo_root():
    """The main checkout, from any linked worktree: every worktree shares one list of copies. Read once: a ledger poll reads records."""
    if os.environ.get("WB_TESTCOPY_REPO"):
        return Path(os.environ["WB_TESTCOPY_REPO"])
    if HERE not in _ROOTS:
        _ROOTS[HERE] = Path(_git(HERE.parent, "rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    return _ROOTS[HERE]


def home():
    if os.environ.get("WB_TESTCOPY_HOME"):
        got = Path(os.environ["WB_TESTCOPY_HOME"])
    else:
        got = repo_root() / ".workbench/testcopies"
    got.mkdir(parents=True, exist_ok=True)
    return got


def work():
    return Path(os.environ.get("WB_TESTCOPY_WORK") or "/var/tmp/testcopies")      # never /tmp: a RAM disk (workbench/CLAUDE.md)


def passes_file():
    if os.environ.get("WB_TESTCOPY_PASSES"):
        return Path(os.environ["WB_TESTCOPY_PASSES"])
    return repo_root() / "registry/testcopy/passes.jsonl"


def slug(branch):
    return re.sub(r"[^a-z0-9]+", "-", branch.lower()).strip("-")[:48].rstrip("-") or "copy"


def valid(name):
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", name or ""))


def _record_path(name):
    return home() / f"{name}.json"


def _run_path(name):
    return home() / f"{name}.run.json"


def _use_path(name):
    return home() / f"{name}.use"


def _open_path(name):
    return home() / f"{name}.opened"


def _keep_path(name):
    return home() / f"{name}.keep"


def kept(name, now=None):
    """On his ledger as the keeper last saw it, within KEEP_S."""
    return (time.time() if now is None else now) - _mtime(_keep_path(name)) < _env_s("WB_TESTCOPY_KEEP_S", KEEP_S)


def keep(names, now=None):
    """The keeper's call: these copies are on his ledger. Each is marked kept and started when it is down; one whose last start failed waits for his click,
    which says why and tells its worker (panes/testcopy.py _open). The names it started."""
    now = time.time() if now is None else now
    started = []
    for name in dict.fromkeys(names):
        record = read(name)
        if not record or (record.get("verdict") or {}).get("kind") in ("pass", "fail", "drop", AUTO):
            continue
        path = _keep_path(name)
        try:
            tried = float(path.read_text(encoding="utf-8") or 0)
        except (OSError, ValueError):
            tried = 0.0
        if running(name) or error_of(name) or now - tried < KEEP_RETRY_S:
            os.utime(path, (now, now)) if path.exists() else path.write_text(str(tried), encoding="utf-8")
            continue
        path.write_text(str(now), encoding="utf-8")
        if not start(name).get("error"):
            started.append(name)
            _log(name, "kept: started for his ledger")
    return started


def _start_s_path(name):
    return home() / f"{name}.start_s"


def last_start_s(name):
    """How long its last start took, 0 when it has none: what the waiting page tells him to expect."""
    try:
        return float(_start_s_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0.0


def _lock():
    import fcntl          # Linux only: panes/signoff.py imports this file on every host, and only the server starts copies
    f = open(home() / ".lock", "w", encoding="utf-8")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def read(name):
    """The copy's record, {} when there is none."""
    if not valid(name):
        return {}
    try:
        return json.loads(_record_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(name, record):
    path = _record_path(name)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # it holds the door's token
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(record, f, indent=1)
    os.replace(tmp, path)


def _run(name):
    try:
        return json.loads(_run_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _alive(pid):
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    try:
        return Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def running(name):
    """Its run record while its supervisor lives, {} otherwise. `ready` says the door answers. start()'s own line holds a pid that may be the server's, so it stands only until the supervisor should have written its own."""
    run = _run(name)
    if run.get("unit") and not run.get("own") and time.time() - float(run.get("started") or 0) > PLACEHOLDER_S:
        return {}
    return run if run and _alive(run.get("pid")) else {}


def door_answers(port, timeout=1.0):
    """The door takes a connection right now. A record says ready for a moment longer than a dying door does."""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except (OSError, ValueError, TypeError):
        return False


def names():
    return sorted(p.stem for p in home().glob("*.json") if not p.name.endswith(".run.json"))


def _port_free(port):
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _free_port(avoid=()):
    taken = {read(n).get("door") for n in names()} | {running(n).get(k) for n in names() for k in ("port", "next_port")} | set(avoid)
    for port in PORTS:
        if port not in taken and _port_free(port):
            return port
    raise RuntimeError(f"no free port in {PORTS.start}-{PORTS.stop - 1}")


def _hold_port(port):
    """A listening socket on the door's port, so nobody takes it in the minute a seed runs (05-11: "Address already in use" after 77 s). None if it is taken. It answers nobody: no click lands before the run says ready."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.listen(1)
        return s
    except OSError:
        s.close()
        return None


def mem_available_gib():
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 2 ** 20
    except OSError:
        pass
    return 1e9


# --- the tree -------------------------------------------------------------------------------------------------------
def merged_tree(repo, sha):
    """The tree the merge into main would make. RuntimeError naming the files when it conflicts."""
    r = _git(repo, "merge-tree", "--write-tree", "--name-only", main_ref(), sha, check=False)
    lines = r.stdout.strip().splitlines()
    if r.returncode or not lines:
        files = [x for x in lines[1:] if x and not x.startswith(("Auto-merging", "CONFLICT"))]
        raise RuntimeError(NO_MERGE + (", ".join(files[:6]) or (r.stderr or "").strip()[:200]))
    return lines[0]


def merge_problem(name):
    """In words, why this copy's commit does not merge into main now; "" when it does, or when git cannot say (that is for its start to find)."""
    record = read(name)
    try:
        merged_tree(repo_root(), record.get("sha") or "")
    except RuntimeError as e:
        return str(e) if str(e).startswith(NO_MERGE) else ""
    return ""


def tree_to_show(repo, sha):
    """(the tree, "" or why it is not the merge). A branch main has overtaken still opens as it stands: he can judge it, and the words say what is wrong with it."""
    try:
        return merged_tree(repo, sha), ""
    except RuntimeError as e:
        if not str(e).startswith(NO_MERGE):
            raise
        return _git(repo, "rev-parse", "--verify", sha + "^{tree}"), str(e)


def build_tree(repo, tree, target):
    """Export the merged code to `target`, only the folders a scratch server copies."""
    target = Path(target)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    have = _git(repo, "ls-tree", "--name-only", tree).splitlines()
    paths = [p for p in PANE_TREES if p in have]
    archive = subprocess.Popen(["git", "archive", "--format=tar", tree, *paths], cwd=str(repo), stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    unpack = subprocess.run(["tar", "-x", "-C", str(target)], stdin=archive.stdout, capture_output=True, creationflags=NO_WINDOW)
    archive.stdout.close()
    if archive.wait() or unpack.returncode:
        raise RuntimeError(f"git archive failed: {unpack.stderr.decode(errors='replace')[:200]}")
    return target


# --- bring and start ------------------------------------------------------------------------------------------------
def up(branch, *, name="", seed="", task="", start_now=True, hold=False, memory=None):
    repo = repo_root()
    sha = _git(repo, "rev-parse", "--verify", branch + "^{commit}")
    merged_tree(repo, sha)        # says at once when it does not merge, before anything reaches a ledger
    name = name or slug(branch)
    if not valid(name):
        raise RuntimeError(f"bad name {name!r}")
    if seed and _git(repo, "cat-file", "-t", f"{sha}:{seed}", check=False).returncode:
        raise RuntimeError(f"no seed {seed} on {branch}")
    with _lock():
        old = read(name)
        record = {"name": name, "branch": branch, "sha": sha, "seed": seed, "task": task or old.get("task", ""), "worker": os.environ.get("WB_AGENT_KEY") or old.get("worker", ""),
                  "token": old.get("token") or secrets.token_urlsafe(24), "door": old.get("door") or _free_port(),
                  "created": old.get("created") or time.time(), "brought": old.get("brought") if old.get("brought") and old.get("sha") == sha else time.time(), "verdict": None, "hold": bool(hold or old.get("hold"))}
        if memory or old.get("memory"):      # a copy that runs two servers at once while it rebuilds (the showcase) asks for more than an ordinary copy's cap
            record["memory"] = memory or old["memory"]
        _write(name, record)
    stale = old and old.get("sha") != sha
    if stale:
        stop(name)
    if start_now:
        start(name)
        wait_ready(name, READY_S + (SEED_S if seed else 0))
    gc()
    return read(name)


def _copy_env(repo, record, door):
    """What a copy's own server and seed get from its supervisor; own_list makes the rest of it inside their fake home."""
    from testcopy_door import tail_config
    host, tail, cert, key = tail_config(repo)
    remote = {"enabled": True, "host": host, "origin": f"https://{tail}", "tls_cert": cert, "tls_key": key} if cert else {}
    return {"WB_TESTCOPY": "1", "WB_TESTCOPY_DOOR": str(door), "WB_TESTCOPY_TOKEN": record["token"], "WB_TESTCOPY_TAIL": json.dumps(remote), "WB_GUEST_NO_LISTENER": "1"}


def own_list(fake_home):
    """A copy's own server and seed read their own list of copies, inside the copy's fake home: a Pass clicked in a copy never reaches the record the check on main reads."""
    inner = Path(fake_home) / "testcopies"
    (inner / "repo/workbench").mkdir(parents=True, exist_ok=True)
    remote = json.loads(os.environ.get("WB_TESTCOPY_TAIL") or "{}")
    if remote:          # a row in the copy opens on the door his browser came in by, as on the live server
        (inner / "repo/workbench/host.config.json").write_text(json.dumps({"remote": remote}), encoding="utf-8")
    os.environ.update(WB_TESTCOPY_REPO=str(inner / "repo"), WB_TESTCOPY_HOME=str(inner / "home"), WB_TESTCOPY_WORK=str(inner / "work"), WB_TESTCOPY_PASSES=str(inner / "passes.jsonl"))


# A copy's fixtures and their browsers never reach the owner's sound server: each new stream there reset his Discord stream's bandwidth
# estimate to 600 kb/s (tools/streamguard.NO_OWNER_AUDIO, 24-11).
NO_OWNER_AUDIO = {"PULSE_SERVER": "unix:/nonexistent/pulse", "PIPEWIRE_REMOTE": "/nonexistent/pipewire"}


def _supervisor_env():
    env = {k: v for k, v in os.environ.items() if k not in SESSION_ENV}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(NO_OWNER_AUDIO)
    return env


def _spawn(name):
    """The supervisor, as a service of its own: no session's child, out of any pane's cgroup, under a memory ceiling."""
    script = str(HERE / "testcopy.py")
    plain = os.environ.get("WB_TESTCOPY_SPAWN") == "plain" or os.environ.get("WB_SCRATCH_TOKEN") or not shutil.which("systemd-run")
    if plain:       # a scratch server's audit allows only its own Python on a script inside its copy, and refuses systemd-run
        proc = subprocess.Popen([sys.executable, script, "_serve", name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                cwd=str(home()), env=_supervisor_env(), start_new_session=True, creationflags=NO_WINDOW)
        return "plain", proc.pid
    unit = f"wb-testcopy-{name}"
    memory = read(name).get("memory") or {}
    venv = repo_root() / ".venv/bin/python"          # whichever python ran this, the fixture needs the venv's packages
    python = str(venv) if venv.is_file() else sys.executable
    keep =[f"--setenv={k}={os.environ[k]}" for k in ("WB_TESTCOPY_HOME", "WB_TESTCOPY_WORK", "WB_TESTCOPY_REPO", "WB_TESTCOPY_PASSES", "WB_TESTCOPY_IDLE_S",
                                                      "WB_TESTCOPY_VERDICT_S", "WB_TESTCOPY_HARD_S", "WB_TESTCOPY_MAIN",
                                                      "WB_TESTCOPY_KEEP_S", "WB_TESTCOPY_REFRESH_S", "WB_TESTCOPY_IN_USE_S") if os.environ.get(k)]
    keep += [f"--setenv={k}={v}" for k, v in NO_OWNER_AUDIO.items()]
    subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    for attempt in range(UNIT_TRIES):
        r = subprocess.run(["systemd-run", "--user", f"--unit={unit}", "--collect", "--quiet", "--slice=wbtestcopy.slice", f"--working-directory={home()}",
                            "-p", f"MemoryHigh={memory.get('high') or MEMORY_HIGH}", "-p", f"MemoryMax={memory.get('max') or MEMORY_MAX}", "-p", "MemorySwapMax=0", "-p", "OOMScoreAdjust=1000",
                            "-p", "KillMode=mixed", "-p", "TimeoutStopSec=40", *keep, python, script, "_serve", name],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        if r.returncode == 0 or "already" not in (r.stderr or "") or attempt == UNIT_TRIES - 1:     # the last start's service is still going away: the record is gone a moment before the unit
            break
        time.sleep(1)
    if r.returncode:
        raise RuntimeError(f"systemd-run: {(r.stderr or r.stdout).strip()[:300]}")
    got = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value", unit], capture_output=True, text=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW).stdout.strip()
    return unit, int(got) if got.isdigit() and got != "0" else os.getpid()      # this process, for the moment before the service has its pid


def _evict(but):
    """Past MAX_RUNNING the copy touched longest ago stops, and its log says for whom. One in use right now stays: the limit bends before a tab he is reading goes dead."""
    up_now = [n for n in names() if n != but and not read(n).get("hold") and not kept(n) and running(n)]
    up_now.sort(key=lambda n: _mtime(_use_path(n)))
    over = max(0, len(up_now) + 1 - MAX_RUNNING)
    idle = [n for n in up_now if time.time() - _mtime(_use_path(n)) >= IN_USE_S]
    for n in idle[:over]:
        _log(n, f"evicted: {but} started and {MAX_RUNNING} were up")
        stop(n, wait=False)


def start(name):
    """Start it if it is down; does not wait. {} when it runs or is starting, {"error": why} when it cannot."""
    record = read(name)
    if not record:
        return {"error": f"no test copy named {name}"}
    with _lock():
        if running(name):
            return {}
        if mem_available_gib() < MIN_AVAIL_GIB:
            return {"error": f"the machine has under {MIN_AVAIL_GIB} GB free, so no test copy starts now"}
        dead = _run(name)
        if dead.get("unit") and not dead.get("own") and not running(name):     # the service ended before its supervisor wrote a line: another click would only do the same, for ever
            _run_path(name).unlink(missing_ok=True)
            return {"error": "its service ended before it began: " + _journal_tail(dead["unit"])}
        _use_path(name).touch()
        _run_path(name).unlink(missing_ok=True)
        (home() / f"{name}.error").unlink(missing_ok=True)
        _evict(name)
        try:
            unit, pid = _spawn(name)
        except RuntimeError as e:
            return {"error": str(e)}
        if not _run_path(name).exists():      # until the supervisor writes its own line, so a second click does not start a second one
            _write_run(name, {"pid": pid, "ready": False, "started": time.time(), "unit": unit})
    return {}


def _journal_tail(unit):
    r = subprocess.run(["journalctl", "--user", "-u", unit, "-n", "6", "--no-pager", "-o", "cat"], capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    return " ".join(r.stdout.split())[-300:] or "the journal says nothing"


def _write_run(name, run):
    path = _run_path(name)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(run), encoding="utf-8")
    os.replace(tmp, path)


def wait_ready(name, timeout=READY_S):
    """Wait until its door answers. True, or False with the reason in error_of()."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        run = _run(name)
        if run.get("ready") and _alive(run.get("pid")):
            return True
        if error_of(name):
            return False
        time.sleep(.2)
    return False


def error_of(name):
    try:
        return (home() / f"{name}.error").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def stop(name, wait=True):
    """Ask its supervisor to stop it: it stops the fixture cleanly, then removes its tree. True when it is down."""
    run = _run(name)
    pid = run.get("pid")
    if run.get("unit") not in (None, "plain") and not run.get("own"):     # start()'s own line: its pid may be the caller's, the live server's (panes/mate.py _page_check)
        try:
            r = subprocess.run(["systemctl", "--user", "stop", *([] if wait else ["--no-block"]), run["unit"]], capture_output=True, stdin=subprocess.DEVNULL, timeout=60, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return False
        if not _run(name).get("own"):
            _run_path(name).unlink(missing_ok=True)
        return wait and r.returncode == 0
    if not _alive(pid):
        _run_path(name).unlink(missing_ok=True)
        return True
    try:
        os.kill(int(pid), signal.SIGTERM)
    except OSError:
        pass
    end = time.monotonic() + (45 if wait else 0)
    while time.monotonic() < end and _alive(pid):
        time.sleep(.2)
    return not _alive(pid)


def touch_use(name):
    try:
        _use_path(name).touch()
    except OSError:
        pass


def opened(name):
    """He (or anyone) followed the link: a look now counts for more than the verdict before it."""
    try:
        _open_path(name).touch()
        _use_path(name).touch()
    except OSError:
        pass


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def stop_reason(name, now, started):
    """Why this copy should stop now, "" if it should not (the rules in this file's docstring)."""
    record = read(name)
    if not record:
        return "its record is gone"
    idle = now - max(_mtime(_use_path(name)), started)
    verdict = record.get("verdict") or {}
    keep_it = kept(name, now)
    if verdict and verdict.get("at", 0) >= _mtime(_open_path(name)) and idle >= _env_s("WB_TESTCOPY_VERDICT_S", AFTER_VERDICT_S) and not (keep_it and verdict.get("kind") == "later"):
        return "its auto review" if verdict.get("kind") == AUTO else f"his {verdict.get('kind')}"      # Later keeps his row, so a kept one stays up
    if record.get("hold") or keep_it:
        return ""
    if idle >= _env_s("WB_TESTCOPY_IDLE_S", IDLE_S):
        return "idle"
    if now - started >= _env_s("WB_TESTCOPY_HARD_S", HARD_S):
        return "its hard limit"
    return ""


# --- what he can see: the files decide, not a review's wording ("that shouldn't even get a test copy") -------------
HE_SEES_RE = re.compile(r"(?:^|/)(?:static|analysis|site|docs)/|\.(?:html?|css|js|svg|png|md)$", re.I)
QUIET_DOC_RE = re.compile(r"^(?:(?:workbench|tools|agents|\.claude|registry/lessons)/(?!static/)|CLAUDE\.md$).*\.md$|(?:^|/)(?:CLAUDE|AGENTS)\.md$", re.I)     # rules and notes for agents, skills among them (.claude/skills/*/SKILL.md): no view draws them
# registry/lessons/*.md and AGENTS.md too (24-11): lessons reach briefs and tool calls, never his screen; reading them as "a doc he looks at" kept every worker that filed a lesson on his ledger


# A result's raw files (calls, predictions, logs, a report's numbers) draw nothing: the answer is the front pane's to give him in chat ("i want that type of thing reported
# to me by u not a ledger blob of text"). They stay his only when a page sits beside them, since that page draws them.
DATA_RE = re.compile(r"^analysis/.*\.(?:jsonl?|ndjson|log|txt|csv|tsv|parquet|npy|npz|pkl|pickle|pt|py)$", re.I)     # analysis/ only: a json under static/ or docs/ is read by a page
PAGE_RE = re.compile(r"\.(?:html?|svg|png|jpe?g|gif|webp|pdf|md)$", re.I)


def _page_beside(f, files):
    """Does a page, picture or doc sit in this file's folder: in this change, or already in the repo?"""
    folder = f.rpartition("/")[0]
    if any(PAGE_RE.search(x) and x.rpartition("/")[0] == folder for x in files):
        return True
    try:
        return any(PAGE_RE.search(x.name) for x in (repo_root() / folder).iterdir())
    except OSError:
        return False


def he_sees(files):
    """The files of these that he could see on a screen, a page, a picture or a doc. Python, tests, tools and agents' rule files are not among them, nor the raw data of a result
    with no page beside it."""
    files = list(files)
    return [f for f in files if HE_SEES_RE.search(f) and not QUIET_DOC_RE.search(f) and not (DATA_RE.search(f) and not _page_beside(f, files))]


def branch_files(branch):
    """The files this branch changes against main (git's own three-dot diff), or None when git cannot say."""
    r = _git(repo_root(), "diff", "--name-only", f"{main_ref()}...{branch}", check=False)
    return [f for f in r.stdout.split() if f] if r.returncode == 0 else None


PENDING_PREFIX = "refs/wb-pending/"
_PENDING_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _pending_ref(child_key):
    key = str(child_key or "").strip()
    return PENDING_PREFIX + key if key and _PENDING_KEY_RE.match(key) else ""


def pin_pending(child_key, sha, repo=None):
    """Pin `refs/wb-pending/<child_key>` to `sha` while main lacks it so GC/worktree deletion cannot strand cleared or reported commits.
    If main already has `sha`, removes any existing pending ref for `child_key`. Returns the pinned ref name or ''."""
    ref = _pending_ref(child_key)
    if not ref or not sha:
        return ""
    repo = repo or repo_root()
    r = _git(repo, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}", check=False)
    if r.returncode != 0 or not r.stdout.strip():
        return ""
    full = r.stdout.strip()
    if _git(repo, "merge-base", "--is-ancestor", full, main_ref(), check=False).returncode == 0:
        _git(repo, "update-ref", "-d", ref, check=False)
        return ""
    if _git(repo, "update-ref", ref, full, check=False).returncode != 0:
        return ""
    return ref


def prune_pending(child_key=None, repo=None):
    """Delete `refs/wb-pending/*` refs whose commits are already on main. Returns deleted ref names."""
    repo = repo or repo_root()
    main = main_ref()
    target = _pending_ref(child_key) if child_key is not None else PENDING_PREFIX.rstrip("/")
    if not target:
        return []
    removed = []
    for line in _git(repo, "for-each-ref", "--format=%(objectname) %(refname)", target, check=False).stdout.splitlines():
        sha, _, ref = line.partition(" ")
        if sha and ref and _git(repo, "merge-base", "--is-ancestor", sha, main, check=False).returncode == 0:
            if _git(repo, "update-ref", "-d", ref, check=False).returncode == 0:
                removed.append(ref)
    return removed


def pin_pending_shas(child_key, shas, repo=None):
    """Pin `refs/wb-pending/<child_key>` to the unmerged tip carrying `shas` (or the newest unmerged sha if no branch/worktree holds it)."""
    ref = _pending_ref(child_key)
    if not ref or not shas:
        return ""
    repo = Path(repo) if repo else repo_root()
    main = main_ref()
    real = []
    for s in dict.fromkeys(shas):
        r = _git(repo, "rev-parse", "--verify", "-q", f"{s}^{{commit}}", check=False)
        if r.returncode == 0 and r.stdout.strip():
            real.append(r.stdout.strip())
    if not real:
        return ""
    unmerged = [s for s in real if _git(repo, "merge-base", "--is-ancestor", s, main, check=False).returncode != 0]
    if not unmerged:
        prune_pending(child_key, repo=repo)
        return ""
    tip = ""
    try:
        if repo.resolve() == repo_root().resolve():
            tip = branch_of(unmerged)[0]
    except (OSError, RuntimeError):
        tip = ""
    if not tip:
        def _ct(s):
            r = _git(repo, "show", "-s", "--format=%ct", s, check=False)
            return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else 0
        tip = max(unmerged, key=_ct)
    return pin_pending(child_key, tip, repo=repo)


def branch_of(shas):
    """(tip, name) of the branch or worktree head that carries all of these commits and that main does not have yet; ("", "") when none does. Of several, the closest:
    fewest commits past the named ones, the newest on a tie. Never simply the newest (24-11: smart-ledger-routing's reviewed 9fc25801e sits on ledger-smart, and review-tiers,
    another task's branch built on it, was put on record instead: an auto review of one commit would have cleared another task's unreviewed work). A worker sits in the live checkout
    and builds in a worktree of its own, so its session's directory says nothing about its commits: git does, from the commits its report names (blind review of 07-11)."""
    repo = repo_root()
    main = _git(repo, "rev-parse", main_ref())
    shas = [x for x in dict.fromkeys(shas or ()) if _git(repo, "merge-base", "--is-ancestor", x, main_ref(), check=False).returncode != 0]
    if not shas:
        return "", ""
    tips = {}
    for line in _git(repo, "for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads", check=False).stdout.splitlines():
        sha, _, name = line.partition(" ")
        tips.setdefault(sha, name)
    head, branch = "", ""
    for line in _git(repo, "worktree", "list", "--porcelain", check=False).stdout.splitlines() + [""]:
        if line.startswith("HEAD "):
            head = line[5:]
        elif line.startswith("branch "):
            branch = line[7:].removeprefix("refs/heads/")
        elif not line and head:
            tips.setdefault(head, branch or "(detached)")
            head, branch = "", ""
    for line in _git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/wb-pending", check=False).stdout.splitlines():
        sha, _, ref = line.partition(" ")
        if not sha or not ref:
            continue
        if sha == main or _git(repo, "merge-base", "--is-ancestor", sha, main_ref(), check=False).returncode == 0:
            _git(repo, "update-ref", "-d", ref, check=False)
            continue
        tips.setdefault(sha, ref)
    tips.pop(main, None)
    got = _carriers(repo, main, shas, tips)
    if got is not None:
        return got
    best = []                                       # git could not walk them in one go: one tip at a time, the closest first, as _carriers
    for tip, name in tips.items():
        if tip == main or any(_git(repo, "merge-base", "--is-ancestor", x, tip, check=False).returncode != 0 for x in shas):
            continue
        past = max(int(_git(repo, "rev-list", "--count", f"{x}..{tip}", check=False).stdout.strip() or 0) for x in shas)
        best.append((past, -int(_git(repo, "log", "-1", "--format=%ct", tip, check=False).stdout.strip() or 0), tip, name))
    best.sort()
    return (best[0][2], best[0][3]) if best else ("", "")


def _carriers(repo, main, shas, tips):
    """branch_of's answer from one `git log` of every tip against main, None when git cannot give it. A merge-base per tip forked ~750 gits on 19-11 (660 branches, 91 worktrees):
    60 s a call in the loaded server, twice per `delegate.py cleared` and under the children lock, so /api/agent/live and every hook waited behind it. Enough to walk: a commit main
    lacks, every commit between it and a tip that has it lacks too (else main would have it), so the commits main lacks are the whole path."""
    full = []
    for x in shas:                                   # git's own reading of each: an abbreviation, an unknown or an ambiguous one
        r = _git(repo, "rev-parse", "--verify", "-q", f"{x}^{{commit}}", check=False)
        if r.returncode:
            return "", ""                            # no commit by that name: no tip carries it
        full.append(r.stdout.strip())
    r = _git(repo, "log", "--stdin", "--format=%H %ct %P", f"^{main}", check=False, input="\n".join(tips) + "\n")
    if r.returncode:
        return None
    when, kids = {}, {}
    for line in r.stdout.splitlines():
        sha, ct, *parents = line.split()
        when[sha] = int(ct)
        for p in parents:
            kids.setdefault(p, []).append(sha)
    far = None                                       # each carrier tip: the most commits it sits past any named one (breadth first over children)
    for x in full:
        dist, todo = {x: 0}, [x]
        for c in todo:
            for k in kids.get(c, ()):
                if k not in dist:
                    dist[k] = dist[c] + 1
                    todo.append(k)
        far = dist if far is None else {t: max(d, dist[t]) for t, d in far.items() if t in dist}
    best = min(((far[t], -when[t], t) for t in tips if t in when and t in far), default=None)
    return (best[2], tips[best[2]]) if best else ("", "")


def nothing_to_see(files):
    """True when none of these files can change what he sees. Browser code is never settled here: only a pixel diff of its copy can say it draws the same
    (tools/sees_diff.py), so a branch with any gets its copy. None (git could not say) is a doubt, and a doubt is his."""
    return files is not None and not he_sees(files)


def verdict(name, kind):
    """His Pass, Fail or Later on this copy, or its auto review: it stops soon after. Undone with kind="" ."""
    with _lock():
        record = read(name)
        if not record:
            return {}
        record["verdict"] = {"kind": kind, "at": time.time()} if kind else None
        _write(name, record)
    return record


def gc():
    """Records judged long ago, with what they left behind. A Pass on record stays: that is passes.jsonl."""
    now = time.time()
    for name in names():
        record = read(name)
        verdict_now = record.get("verdict") or {}
        at = verdict_now.get("at") or 0
        if verdict_now.get("kind") == "later":          # Later keeps its row on his ledger: the link has to go on opening
            continue
        if at and now - at > KEEP_DAYS * 86400 and not running(name):
            for path in (_record_path(name), _use_path(name), _open_path(name), _run_path(name), _start_s_path(name), _keep_path(name), home() / f"{name}.error", home() / f"{name}.log"):
                path.unlink(missing_ok=True)
            shutil.rmtree(work() / name, ignore_errors=True)


# --- the record of his Pass, what tools/githooks/pane_pass.py reads ----------------------------------------------------
def refuse_real_gate_in_tests():
    """A test run must never write the record main's pane check reads (07-11: a test of the copy-less auto review put fake rows for real shas in the live registry/testcopy/passes.jsonl).
    Under unittest or pytest with no store of its own (WB_TESTCOPY_PASSES, or a repo of its own, WB_TESTCOPY_REPO) it refuses."""
    if os.environ.get("WB_TESTCOPY_PASSES") or os.environ.get("WB_TESTCOPY_REPO"):
        return
    if re.search(r"(?:^|[\s\\/])(?:unittest|pytest|py\.test)(?:[\s\\/.]|$)", " ".join(sys.argv[:2])):      # `python -m unittest` names itself that way in argv[0]
        raise RuntimeError("a test run would write the real gate record: set WB_TESTCOPY_PASSES to a temp file")


def record_pass(record, *, task="", worker="", proof=None, kind="pass"):
    refuse_real_gate_in_tests()
    path = passes_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": time.time(), "kind": kind, "branch": record.get("branch", ""), "sha": record.get("sha", ""), "task": task, "worker": worker, "proof": proof or {}}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return row


def unrecord_pass(record, *, task="", worker=""):
    """His undo: the latest row for a sha decides."""
    return record_pass(record, task=task, worker=worker, kind="undone")


# --- the link -------------------------------------------------------------------------------------------------------
def name_of(href):
    """The copy a link names, on whatever host it was written; "" if it is not a test-copy link."""
    from urllib.parse import parse_qs, urlsplit
    url = urlsplit(str(href or ""))
    if url.path != LINK.split("?")[0]:
        return ""
    got = (parse_qs(url.query).get("name") or [""])[0]
    return got if valid(got) else ""


def door_urls(record):
    """(the door on this machine, the door from another machine: with the token, "" when this host has no tailnet door)."""
    from testcopy_door import QUERY, tail_config
    port = record.get("door")
    _, tail, _, _ = tail_config(repo_root())
    # A route in the address: without one, a copy that already has a tab (the loop's page check leaves one) stops his first click on "Which tab?" (app.js tabsBoot).
    land = record.get("land") or "/" + LAND          # a seed may name what he should open on (_land_of)
    keep = land[2:] if land.startswith("/?") else ""
    far = f"https://{tail}:{port}/?{QUERY}={record.get('token', '')}" + (f"&{keep}" if keep else land[1:])
    if not land.startswith(("/?", "/#")):                  # a page of its own (a report): the token goes on that address, and the door keeps the rest of it
        page, _, route = land.partition("#")
        far = f"https://{tail}:{port}{page}{'&' if '?' in page else '?'}{QUERY}={record.get('token', '')}#{route}"
    return f"http://127.0.0.1:{port}{land}", far if tail else ""


def _land_of(seed_output):
    """A seed's last `LAND /<address>` line: where the copy opens, so he lands on what it seeded. Must carry a route: without one the chooser is back (door_urls)."""
    found = re.findall(r"^LAND (/\S*#\S+)$", seed_output or "", re.M)
    return found[-1] if found else ""


# --- the supervisor -------------------------------------------------------------------------------------------------
class SeedFailed(RuntimeError):
    """The fixture came up and the copy's own seed did not get it ready."""


def _log(name, words):
    try:
        with open(home() / f"{name}.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {words}\n")
    except OSError:
        pass


def _fleet(name, event, **kw):
    try:
        import fleetlog
        fleetlog.log("testcopy", event, target=name, **kw)
    except Exception:
        pass


class _Fixture:
    """One fixture server on a tree of its own, with its seed run: what the door forwards to. A kept copy brings a second one beside it to rebuild in place."""

    def __init__(self, name, record, repo, folder, port, env, inner, stopping):
        self.name, self.record, self.repo, self.folder, self.port = name, record, repo, Path(folder), port
        self.env, self.inner, self.stopping = dict(env), dict(inner), stopping
        self.proc = self.home = None
        self.land = ""
        self.at = time.time()

    def bring(self, shown):
        """The tree, its fixture and its seed. A failed seed is SeedFailed, with this fixture still to stop."""
        record = self.record
        self.folder.mkdir(parents=True, exist_ok=True)
        tree = build_tree(self.repo, shown, self.folder / "tree")
        log_path = self.folder / "serve.log"
        # A seed with `def install(server)` also cans routes inside the copy's server. This has to be here, in the tools his click runs: on a branch's own tools it worked for its worker and failed for him (agent pane head, 05-11)
        if record.get("seed") and re.search(r"^def install\(", (tree / record["seed"]).read_text(encoding="utf-8"), re.M):
            self.inner["WB_SCRATCH_SEED_ROUTES"] = self.env["WB_SCRATCH_SEED_ROUTES"] = str(tree / record["seed"])
        with open(log_path, "w", encoding="utf-8") as log:
            self.proc = subprocess.Popen([sys.executable, str(tree / "workbench/test/fixture_probe.py"), "serve", "--port", str(self.port)], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                         cwd=str(tree), env=self.env, creationflags=NO_WINDOW)
        end = time.monotonic() + READY_S
        while time.monotonic() < end and not self.stopping["now"]:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            if "SERVE READY" in text:
                m = re.search(r"^SCRATCH root=.* home=(.*) port=\d+$", text, re.M)
                self.home = Path(m.group(1)) if m else None
                break
            if self.proc.poll() is not None:
                raise RuntimeError("the fixture server died at start: " + text[-400:])
            time.sleep(.1)
        else:
            if not self.stopping["now"]:
                raise RuntimeError(f"the fixture server was not ready in {READY_S} s")
        if self.stopping["now"] or not record.get("seed"):
            return
        try:
            r = subprocess.run([sys.executable, str(tree / record["seed"]), f"http://127.0.0.1:{self.port}", str(self.home or "")], capture_output=True, text=True, timeout=SEED_S, stdin=subprocess.DEVNULL,
                               cwd=str(tree), env={**_supervisor_env(), **self.inner}, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise SeedFailed(f"its seed took over {SEED_S} s") from None
        if r.returncode:
            raise SeedFailed(f"its seed failed: {(r.stderr or r.stdout)[-400:]}")
        _log(self.name, "seed: " + r.stdout[-600:].strip())
        self.land = _land_of(r.stdout)

    def alive(self):
        return bool(self.proc) and self.proc.poll() is None

    def stop(self, remove=True):
        proc = self.proc
        if proc and proc.poll() is None:
            if self.home:
                try:
                    (self.home / "serve.stop").touch()
                except OSError:
                    pass
            try:
                proc.wait(timeout=25)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        self.proc = self.home = None
        if remove:
            shutil.rmtree(self.folder, ignore_errors=True)


def _bring_best(make, repo, record):
    """(the fixture, the tree it was asked to show, "" or why that is not what it shows): the merge with main when it works, else the branch as it
    stands. The tree is the merge's either way: serve() rebuilds when main asks for another one. It was the branch's own after a fallback, which never
    matched the merge again, so a copy whose seed fails on main rebuilt every minute for good (the showcase, 24-11 to 02-12: half a core, 02-12)."""
    shown, no_merge = tree_to_show(repo, record["sha"])
    fx = make()
    try:
        fx.bring(shown)
        return fx, shown, no_merge
    except SeedFailed as e:
        fx.stop()
        if no_merge:                 # already the branch as it stands: nothing left to try
            raise
        alone = _git(repo, "rev-parse", "--verify", record["sha"] + "^{tree}")
        if alone == shown:           # main adds nothing: the seed is the fault
            raise
        no_merge = f"{NO_SEED}{e}"   # a change on main can break a seed that worked: the branch alone still opens
        _log(record["name"], f"not the merge: {no_merge}")
        fx = make()
        try:
            fx.bring(alone)
        except BaseException:
            fx.stop()
            raise
        return fx, shown, no_merge
    except BaseException:
        fx.stop()
        raise


def pane_trees(repo, tree):
    """What a copy's own code is: the folders it exports. Main moving elsewhere (data, reports) does not rebuild a kept copy."""
    have = dict(line.split("\t")[::-1] for line in _git(repo, "ls-tree", tree).splitlines() if "\t" in line)
    return tuple(have.get(p, "") for p in PANE_TREES)


def _bar(record, no_merge):
    return f"Test copy: {record['branch']} {record['sha'][:8]}, fake data" + (f". Not merged with main: {no_merge.removeprefix(NO_MERGE)[:80]}" if no_merge else "")


def serve(name):
    """The one process that owns a running copy: tree, fixture, door, stop rules, the rebuild in place of a kept one, and the cleaning up after them."""
    record = read(name)
    if not record:
        return 2
    from testcopy_door import Door, live_origins, tail_config
    held = _run(name)
    if held.get("own") and held.get("pid") != os.getpid() and _alive(held.get("pid")):     # two clicks at once: the first one owns it
        return 0
    stopping = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stopping.update(now=True))
    signal.signal(signal.SIGINT, lambda *_: stopping.update(now=True))
    started = time.time()
    own = {"pid": os.getpid(), "ready": False, "started": started, "own": True, "port": 0, "door": record["door"]}
    _write_run(name, own)
    target = work() / name
    door = hold = None
    fixtures = []
    why = ""
    try:
        repo = repo_root()
        with _lock():      # the port goes on the run line at once: two copies starting together took the same one (06-11, "Address already in use")
            port = _free_port(avoid=[record["door"]])
            own["port"] = port
            _write_run(name, own)
        door_port = record["door"]
        hold = _hold_port(door_port)
        if not hold:
            door_port = _free_port(avoid=[port])
            hold = _hold_port(door_port)
            with _lock():
                fresh = read(name)
                fresh["door"] = door_port
                _write(name, fresh)
        own["door"] = door_port
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True, exist_ok=True)
        env = _supervisor_env()
        inner = _copy_env(repo, record, door_port)
        env.update(inner, WB_SERVE_MAX_S=str(HELD_MAX_S if record.get("hold") else int(_env_s("WB_TESTCOPY_HARD_S", HARD_S)) * 6 + 120))
        slots = iter(range(1, 1 << 30))

        def make(at_port):
            fx = _Fixture(name, record, repo, target / f"f{next(slots)}", at_port, env, inner, stopping)
            fixtures.append(fx)
            return fx

        fx, shown, no_merge = _bring_best(lambda: make(port), repo, record)
        if stopping["now"]:
            return 0
        with _lock():
            _write(name, {**read(name), "land": fx.land})
        if no_merge and not no_merge.startswith(NO_SEED):
            _log(name, f"not the merge: {no_merge}")
        tail_host, tail_name, cert, key = tail_config(repo)
        near, far = live_origins(repo)
        if hold:
            hold.close()
            hold = None
        door = Door(door_port, port, record["token"], bar=_bar(record, no_merge), tail_host=tail_host, tail_name=tail_name, cert=cert, key=key, on_use=lambda: touch_use(name),
                    back=(near + LINK + name, far + LINK + name if far else "")).start()
        own.update(ready=True, port=port, door=door_port)
        _write_run(name, {**own, **({"no_merge": no_merge} if no_merge else {})})
        try:
            _start_s_path(name).write_text(f"{time.time() - started:.1f}", encoding="utf-8")
        except OSError:
            pass
        _log(name, f"up: {record['branch']} {record['sha'][:8]} door {door_port} fixture {port}")
        _fleet(name, "start", res="network", detail=f"door {door_port}")
        code_now, checked, failed = pane_trees(repo, shown), time.time(), None
        while not stopping["now"]:
            time.sleep(1)
            why = stop_reason(name, time.time(), started)
            if why:
                break
            if not fx.alive():
                why = f"the fixture server exited ({fx.proc.returncode if fx.proc else '?'})"
                break
            now = time.time()
            if not (read(name).get("hold") or kept(name, now)) or now - checked < _env_s("WB_TESTCOPY_REFRESH_S", REFRESH_CHECK_S):
                continue
            checked = now
            if now - _mtime(_use_path(name)) < _env_s("WB_TESTCOPY_IN_USE_S", IN_USE_S):       # the tab he is reading is never rebuilt under him
                continue
            try:
                wanted = pane_trees(repo, tree_to_show(repo, record["sha"])[0])
            except RuntimeError:
                continue
            aged = now - fx.at >= _env_s("WB_TESTCOPY_HARD_S", HARD_S)
            if (wanted == code_now or wanted == failed) and not aged:
                continue
            with _lock():
                new_port = _free_port(avoid=[door_port, port])
                own["next_port"] = new_port
                _write_run(name, {**own, **({"no_merge": no_merge} if no_merge else {})})
            try:
                new, shown_new, no_merge_new = _bring_best(lambda: make(new_port), repo, record)
            except Exception as e:      # the copy he can open stays as it was; this tree is not tried again until main moves on
                _log(name, f"rebuild failed, the old one stays: {type(e).__name__}: {str(e)[:300]}")
                failed, fx.at = wanted, now
                own.pop("next_port", None)
                _write_run(name, {**own, **({"no_merge": no_merge} if no_merge else {})})
                fixtures[:] = [f for f in fixtures if f.alive()]
                continue
            if stopping["now"]:
                break
            old, fx, port, no_merge, code_now, failed = fx, new, new_port, no_merge_new, pane_trees(repo, shown_new), None
            door.retarget(port, _bar(record, no_merge))
            with _lock():
                _write(name, {**read(name), "land": fx.land})
            own.pop("next_port", None)
            own["port"] = port
            _write_run(name, {**own, **({"no_merge": no_merge} if no_merge else {})})
            _log(name, f"rebuilt in place: {'its hard limit' if aged else 'main moved'}; fixture {port}")
            old.stop()
            fixtures.remove(old)
        return 0
    except Exception as e:
        why = f"{type(e).__name__}: {e}"
        (home() / f"{name}.error").write_text(str(e), encoding="utf-8")
        return 1
    finally:
        _log(name, f"down: {why or 'asked to stop'}")
        _write_run(name, {**own, "ready": False, "stopping": True})     # before the door shuts: a click now waits for the next start, and never goes to a closed port
        if hold:
            hold.close()
        if door:
            door.stop()
        for f in fixtures:
            f.stop(remove=False)
        shutil.rmtree(target, ignore_errors=True)
        _run_path(name).unlink(missing_ok=True)
        _fleet(name, "stop", detail=why or "asked to stop")


# --- the command line -------------------------------------------------------------------------------------------------
def describe(record, ready):
    local, _ = door_urls(record)
    return (f"test copy {record['name']}: {record['branch']} {record['sha'][:8]}, " + ("up" if ready else "NOT up: " + (error_of(record["name"]) or "still starting")) + "\n"
            f"Check it yourself: {local}\n"
            f"Put this link in your report; it reaches his ledger and opens the copy from the laptop and the phone:\n"
            f"http://127.0.0.1:8380{LINK}{record['name']}\n"
            f"His Pass names {record['sha'][:8]} to the front pane. A new commit needs `testcopy` again: a Pass holds for this sha only.\n"
            f"Browser code with nothing for him to see: still report this link; tools/sees_diff.py draws it against main, and a blind review plus a same-as-main diff clears it instead of his Pass.")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("up", help="record a branch's copy, start it, print the link for the report")
    p.add_argument("branch")
    p.add_argument("--name", default="")
    p.add_argument("--seed", default="", help="a script on the branch, run as <python> <script> <base url> <fake home> once the copy is up, so it opens on what he should look at")
    p.add_argument("--task", default="", help="the task this is for")
    p.add_argument("--memory", default="", help="HIGH:MAX, e.g. 1500M:2G: a cap of its own for a copy that runs more than an ordinary one (the showcase's seed is 560 MB)")
    p.add_argument("--hold", action="store_true", help="no idle stop, no hard limit, never evicted, until a verdict or `stop`: for a link nothing can restart yet")
    p.add_argument("--force", action="store_true", help="a copy of a branch that changes nothing he sees (Python, tests, tools, agents' rule files), which is refused: auto review instead")
    p = sub.add_parser("stop", help="stop a copy; the link still starts it again")
    p.add_argument("name")
    sub.add_parser("list", help="every copy, up or down")
    p = sub.add_parser("_serve")
    p.add_argument("name")
    a = ap.parse_args(argv)
    if a.cmd == "_serve":
        try:
            return serve(a.name)
        except Exception as e:      # before serve's own try: said, or his click waits on nothing
            (home() / f"{a.name}.error").write_text(f"its supervisor failed: {type(e).__name__}: {e}"[:400], encoding="utf-8")
            return 1
    if a.cmd == "up":
        if not a.force and a.branch != main_ref() and nothing_to_see(branch_files(a.branch)):
            print(f"testcopy: {a.branch} changes nothing he sees: auto review instead. No test copy, no link: your report says the commit, the blind review reads the branch diff and runs its tests, "
                  f"and its clean verdict is the record main's pane check reads. (--force only when the front pane asks for a copy.)", file=sys.stderr)
            return 3
        try:
            high, _, top = a.memory.partition(":")
            record = up(a.branch, name=a.name, seed=a.seed, task=a.task, hold=a.hold, memory={"high": high, "max": top or high} if high else None)
        except RuntimeError as e:
            print(f"testcopy: {e}", file=sys.stderr)
            return 1
        ready = bool(running(record["name"]).get("ready"))
        print(describe(record, ready))
        return 0 if ready else 1
    if a.cmd == "stop":
        return 0 if stop(a.name) else 1
    for name in names():
        record, run = read(name), running(name)
        print(f"{name}  {record.get('branch')} {str(record.get('sha'))[:8]}  " + (f"up, door {run.get('door')}" if run.get("ready") else "starting" if run else "down")
              + (f"  {record['verdict']['kind']}" if record.get("verdict") else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
