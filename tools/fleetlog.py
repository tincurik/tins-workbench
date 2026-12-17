#!/usr/bin/env python3
"""fleetlog: one append-only log row for everything the fleet spends or does, and one query that answers "who did X".

23-10-2026, after local Qwen loaded both GPUs for a 32k-token chat request and nobody could say who sent it for
20 minutes: "how in the fuck do we not have logs on that type of thing".

Standard: every service, timer and job that spends a resource (GPU, an LLM, a network host, a Slurm slot) writes JSONL rows
through this module, so "who asked, for what, how long, with what result" is one command, not a journal hunt.

    import fleetlog                                    # tools/ is on sys.path in every fleet script
    fleetlog.log("gpuq", "submit", res="gpu,slurm", target="job 214 shard:2", detail="purpose ...")
    with fleetlog.span("ytgist", "summarize", res="llm", target="local-model") as s:
        ...; s.set(tokens_in=31800, tokens_out=640)    # seconds and ok/fail are filled in; an exception is outcome=fail
    fleetlog.heartbeat("gpuq", every=300)              # a daemon says it is alive (at most one row per `every` s per process)
    fleetlog.net(host, method)                         # called by tools/outbound_gate.py for every outbound http(s) request

    fleetlog.py who --resource gpu --since 00:30       # who used the GPUs since 00:30 (table; --json; --service X; --now)
    fleetlog.py tail [-n 30] [--service X]              fleetlog.py running      (timers/daemons mid-run)
    fleetlog.py inventory                               every registered service: logs?, caller?, retention, last row
    fleetlog.py install-units [--check]                 the systemd drop-ins that give every fleet-*.service a run row
    fleetlog.py log SERVICE EVENT [--res R --target T --outcome O --detail D]   (shell scripts)

Rows (one JSON object per line, `.workbench/logs/fleet/<service>.jsonl`; FLEETLOG_DIR overrides):
    ts, t (local ISO), service, event, outcome (ok|fail|skip|refused|...), seconds, res (comma list: gpu llm net slurm unit file mem),
    target (model / host / job), tokens_in, tokens_out, n, detail (one line, 300 chars), caller, plus any extra keys.
    caller = who did it: pid, cmd, systemd unit, parent chain, and the agent pane / session / project from the environment
    (WB_AGENT_TITLE, WB_AGENT_KEY, CLAUDE_CODE_SESSION_ID, WB_PROJECT). A service that serves someone passes that client as `caller=`.
Retention: a file rolls at 4 MB (3 rolls kept) and rolled files older than 30 days are deleted. Redaction: a row holding any
vault value (tools/vault.py, the same detector as tools/outbound_gate.py) is rewritten with the value replaced; if that is not
enough the free-text fields are dropped. Tests write nothing to the real log: a test process, a child of one (a hook a test
pipes a fake attack into; its parents' command lines are read) and FLEETLOG_SYNTHETIC=1 are dropped unless FLEETLOG_DIR points
elsewhere. Nothing here raises: a full disk must never break the service that logs.

Older ledgers are read in place by the query (ADAPTERS): the gate's .workbench/logs/qwen_requests.jsonl, memguard's kill list.
Registry of services and how each is covered: tools/fleetlog_services.py. Guards: tools/test_fleetlog.py, the watcher
invariant `fleetlog`. Standard stdlib only: it runs in a bare interpreter and from systemd ExecStartPre.
"""
import atexit
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:                                     # Windows: rolls stay unlocked
    fcntl = None

REPO = Path(__file__).resolve().parent.parent


def live_root():
    """The live checkout (~/fun of the real user): what every systemd unit and drop-in must name, whichever checkout (a test copy, a
    scratch worktree) ran the install. A unit that names a throwaway tree fails with 203/EXEC once the tree is removed (fleet-collab-watch,
    09-11). With no ~/fun (another machine) it is the checkout that ran."""
    sys.path.insert(0, str(REPO / "tools"))
    try:
        import live_guard
    finally:
        sys.path.remove(str(REPO / "tools"))
    live = live_guard._real_home() / "fun"                   # the password database: tests patch Path.home
    return live if (live / "tools" / "fleetlog.py").is_file() else REPO


LOG_MAX = 4 * 1024 * 1024
ROLLS = 3
KEEP_DAYS = 30
DETAIL_MAX = 300
FREE_TEXT = ("detail", "cmd", "chain", "target")
_CACHE = {}


def fleet_dir():
    return Path(os.environ.get("FLEETLOG_DIR") or REPO / ".workbench" / "logs" / "fleet")


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ── who is calling ───────────────────────────────────────────────────────────

def _cmd(pid, n=160):
    s = _read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()
    return s[:n]


def _ppid(pid):
    m = re.search(r"^PPid:\s*(\d+)", _read(f"/proc/{pid}/status"), re.M)
    return int(m.group(1)) if m else 0


def unit_of(pid):
    """The systemd user unit a process runs in (fleet-radar.service), or ''."""
    m = re.findall(r"/([\w@.\-]+\.(?:service|scope))(?=/|$)", _read(f"/proc/{pid}/cgroup"))
    return m[-1] if m else ""


def caller(pid=None, depth=3):
    """{pid, cmd, unit, chain, agent, key, sid, project}: the process `pid` (default: this one), its parents, and the agent
    pane it runs for (environment of that process; for another pid the environment is not readable, so only this process)."""
    own = pid is None or pid == os.getpid()
    pid = os.getpid() if pid is None else int(pid)
    if own and "caller" in _CACHE:
        return dict(_CACHE["caller"])
    chain, p = [], _ppid(pid)
    for _ in range(depth):
        if p <= 1:
            break
        c = _cmd(p, 70)
        if c:
            chain.append(f"{c.split(' ')[0].rsplit('/', 1)[-1]}:{p}")
        p = _ppid(p)
    c = {"pid": pid, "cmd": _cmd(pid) or (" ".join(sys.argv)[:160] if own else ""), "unit": unit_of(pid), "chain": " < ".join(chain)}
    if own:
        for k, env in (("agent", "WB_AGENT_TITLE"), ("key", "WB_AGENT_KEY"), ("project", "WB_PROJECT")):
            if os.environ.get(env):
                c[k] = os.environ[env][:80]
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID") or ""
        if sid:
            c["sid"] = sid[:8]
        _CACHE["caller"] = dict(c)
    return c


# ── redaction ────────────────────────────────────────────────────────────────

def _vault():
    try:
        if "owner_vault" not in sys.modules:
            import importlib.util
            spec = importlib.util.spec_from_file_location("owner_vault", REPO / "tools" / "vault.py")
            m = importlib.util.module_from_spec(spec)
            sys.modules["owner_vault"] = m
            spec.loader.exec_module(m)
        return sys.modules["owner_vault"]
    except Exception:                                   # noqa: BLE001
        sys.modules.pop("owner_vault", None)
        return None


def _personal(text):
    try:
        v = _vault()
        return bool(v and (v.match(text))) or bool(_gate() and _gate().found(text))
    except Exception:                                   # noqa: BLE001
        return False


def _gate():
    try:
        if "outbound_gate" not in sys.modules:
            sys.path.insert(0, str(REPO / "tools"))
            try:
                import outbound_gate  # noqa: F401
            finally:
                sys.path.remove(str(REPO / "tools"))
        return sys.modules["outbound_gate"]
    except Exception:                                   # noqa: BLE001
        return None


def redact(row):
    """The row with the owner's personal info out of it: values replaced, and the free-text fields dropped if any trace is left."""
    text = json.dumps(row, ensure_ascii=False, default=str)
    if not _personal(text):
        return row
    v = _vault()
    try:
        parsed = json.loads(v.redact(text)) if v else dict(row)
        out = parsed if isinstance(parsed, dict) else dict(row)
    except Exception:                                   # noqa: BLE001
        out = dict(row)
    if _personal(json.dumps(out, ensure_ascii=False, default=str)):
        for k in FREE_TEXT:
            if k in out:
                out[k] = "[redacted]"
        if isinstance(out.get("caller"), dict):
            out["caller"] = {k: ("[redacted]" if k in FREE_TEXT else x) for k, x in out["caller"].items()}
    out["redacted"] = True
    return out


# ── writing ──────────────────────────────────────────────────────────────────

def _safe(name):
    return re.sub(r"[^\w.\-]", "_", str(name))[:60] or "unnamed"


def _roll(path):
    try:
        if path.exists() and path.stat().st_size > LOG_MAX:
            # Two writers past 4 MB at once both shifted the chain and one old roll was lost: roll under a lock on the
            # directory and look at the size again inside it, so the second writer sees the fresh file and leaves it.
            lock = os.open(path.parent, os.O_RDONLY) if fcntl else None
            try:
                if lock is not None:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                if path.exists() and path.stat().st_size > LOG_MAX:
                    for i in range(ROLLS, 0, -1):
                        a = path.with_name(f"{path.name}.{i}")
                        b = path if i == 1 else path.with_name(f"{path.name}.{i - 1}")
                        if b.exists():
                            os.replace(b, a)
            finally:
                if lock is not None:
                    os.close(lock)
        cutoff = time.time() - KEEP_DAYS * 86400
        for old in path.parent.glob(path.name + ".*"):
            try:
                if old.stat().st_mtime < cutoff:
                    old.unlink()
            except OSError:
                pass
    except OSError:
        pass


_TEST_RUNNER = re.compile(r"(?:^|[\s/])(?:unittest|pytest|py\.test)\b|(?:^|[\s/])test_[\w-]+\.py\b")


def _test_ancestor(depth=8):
    """True when a parent of this process is a test runner (`python -m unittest`, pytest, a `test_x.py` script). A hook a
    test pipes a fake attack into is a child with its own argv, so _under_test's argv check misses it: burn 2026-10-24, the
    watcher's 6-hourly canary suite wrote ~22 fake rows (evil.example, /scratch/sol) into the live exfil-guard, untrusted
    and net logs each run, and guard-blocks / injection-flags alerted on them."""
    if "test_ancestor" not in _CACHE:
        hit, p = False, _ppid(os.getpid())
        for _ in range(depth):
            if p <= 1:
                break
            if _TEST_RUNNER.search(_cmd(p, 400)):
                hit = True
                break
            p = _ppid(p)
        _CACHE["test_ancestor"] = hit
    return _CACHE["test_ancestor"]


def _under_test():
    a0 = sys.argv[0] if sys.argv else ""
    # `python3 tools/x/test_y.py` runs unittest.main() with neither word in argv[0]: 23-10 a test script wrote 8 rows into the real log
    return ("unittest" in a0 or "pytest" in a0 or os.path.basename(a0).startswith("test_") or bool(os.environ.get("PYTEST_CURRENT_TEST"))
            or bool(os.environ.get("FLEETLOG_SYNTHETIC")) or _test_ancestor())


def write(row, path=None):
    """Append one finished row. Never raises. Returns the row written (redacted) or None."""
    try:
        if _under_test() and not path and not os.environ.get("FLEETLOG_DIR"):
            return None                                 # a test run must not write rows into the real log
        row = redact(row)
        path = Path(path) if path else fleet_dir() / (_safe(row["service"]) + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        _roll(path)
        line = (json.dumps(row, ensure_ascii=False, default=str) + "\n").encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o664)
        try:
            if os.geteuid() == 0:                       # root (the Slurm epilog) must not leave a file the user cannot append to
                st = os.stat(path.parent)
                os.fchown(fd, st.st_uid, st.st_gid)
            os.write(fd, line)                          # one write: rows from different processes never interleave
        finally:
            os.close(fd)
        return row
    except Exception:                                   # noqa: BLE001
        return None


def log(service, event, res="", target="", outcome="ok", seconds=None, detail="", tokens_in=None, tokens_out=None, n=None,
        caller=None, ts=None, **extra):
    """One row. `res` is a comma list of kinds (gpu, llm, net, slurm, unit, file, mem). `caller` is a dict or text naming
    the client; by default this process. Extra keyword arguments become extra columns."""
    ts = time.time() if ts is None else float(ts)
    row = {"ts": round(ts, 3), "t": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts)), "service": service,
           "event": event, "outcome": outcome}
    for k, val in (("seconds", None if seconds is None else round(float(seconds), 2)), ("res", res), ("target", str(target)[:200]),
                   ("tokens_in", tokens_in), ("tokens_out", tokens_out), ("n", n), ("detail", str(detail).replace("\n", " ")[:DETAIL_MAX])):
        if val not in (None, ""):
            row[k] = val
    row["caller"] = caller if caller is not None else globals()["caller"]()
    row.update({k: v for k, v in extra.items() if v is not None})
    return write(row)


class span:
    """with span(service, event, res=..., target=...) as s: ...  Writes one row on exit with seconds; an exception is
    outcome=fail with its type (and is re-raised). s.set(key=value) adds columns, s.outcome = "refused" overrides."""
    def __init__(self, service, event, **kw):
        self.service, self.event, self.kw, self.t0 = service, event, kw, 0.0
        self.outcome = "ok"

    def set(self, **kw):
        self.kw.update(kw)

    def __enter__(self):
        self.t0 = time.time()
        return self

    def __exit__(self, et, ev, tb):
        kw = dict(self.kw)
        if et:
            self.outcome = "fail"
            kw["detail"] = f"{et.__name__}: {ev}"[:DETAIL_MAX] + (" | " + str(kw["detail"]) if kw.get("detail") else "")
        log(self.service, self.event, outcome=self.outcome, seconds=time.time() - self.t0, ts=self.t0, **kw)
        return False


_BEAT = {}


def heartbeat(service, every=300, **fields):
    """A daemon's "alive" row, at most one per `every` seconds per process. Returns True when it wrote."""
    now = time.time()
    if now - _BEAT.get(service, 0) < every:
        return False
    _BEAT[service] = now
    log(service, "heartbeat", **fields)
    return True


# ── network: one aggregated row per host and minute ──────────────────────────

_NET = {}
_NET_FLUSH_S = 60
_NET_STATE = {"last": 0.0, "hooked": False}
_NET_LOCK = threading.Lock()


def net(host, method=""):
    """Count one outbound request to `host` (called from outbound_gate's patched send, for every http/https request except to
    this machine). Flushed as one row per host when 60 s have passed since the last flush, and at exit."""
    try:
        now = time.time()
        host = str(host or "?").lower()[:100]
        should_flush = False
        with _NET_LOCK:
            e = _NET.setdefault(host, {"n": 0, "first": now, "methods": {}})
            e["n"] += 1
            e["last"] = now
            if method:
                e["methods"][method] = e["methods"].get(method, 0) + 1
            if not _NET_STATE["hooked"]:
                _NET_STATE["hooked"] = True
                _NET_STATE["last"] = now
                atexit.register(flush_net)
            elif now - _NET_STATE["last"] >= _NET_FLUSH_S:
                should_flush = True
        if should_flush:
            flush_net()
    except Exception:                                   # noqa: BLE001
        pass


def flush_net():
    try:
        with _NET_LOCK:
            _NET_STATE["last"] = time.time()
            items = list(_NET.items())
            _NET.clear()
        for host, e in items:
            log("net", "requests", res="net", target=host, n=e["n"], ts=e["first"], seconds=e["last"] - e["first"],
                detail=" ".join(f"{m}={c}" for m, c in e["methods"].items()))
    except Exception:                                   # noqa: BLE001
        pass


# ── systemd unit rows (ExecStartPre / ExecStopPost drop-ins) ─────────────────

def _runs_dir():
    return fleet_dir() / ".runs"


def unit_start(unit, kind="oneshot"):
    """ExecStartPre: remember the start of this invocation. A daemon also gets a visible "start" row."""
    name = unit.replace(".service", "")
    t0 = time.time()
    inv = os.environ.get("INVOCATION_ID", "")
    trig = os.environ.get("TRIGGER_UNIT") or ""
    try:
        _runs_dir().mkdir(parents=True, exist_ok=True)
        (_runs_dir() / (_safe(name) + ".json")).write_text(json.dumps({"t0": t0, "inv": inv, "kind": kind, "trigger": trig}), encoding="utf-8")
    except OSError:
        pass
    if kind == "daemon":
        log(_short(name), "start", res="unit", target=unit, caller={"unit": unit, "trigger": trig or "systemd", "inv": inv[:8]})


def unit_end(unit, kind="oneshot"):
    """ExecStopPost: one row with the run's duration and systemd's verdict ($SERVICE_RESULT, $EXIT_CODE, $EXIT_STATUS)."""
    name = unit.replace(".service", "")
    inv = os.environ.get("INVOCATION_ID", "")
    t0, trig = time.time(), os.environ.get("TRIGGER_UNIT") or ""
    try:
        st = json.loads(_read(_runs_dir() / (_safe(name) + ".json")) or "{}")
        if isinstance(st, dict) and st.get("inv") == inv and isinstance(st.get("t0"), (int, float)):
            t0, trig = float(st["t0"]), st.get("trigger") or trig
        (_runs_dir() / (_safe(name) + ".json")).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
    result = os.environ.get("SERVICE_RESULT", "")
    ok = result in ("", "success")
    outcome = "ok" if ok else "skip" if result == "exec-condition" else "fail"      # lagctl's "not now" is a skip (watcher does the same)
    log(_short(name), "run" if kind == "oneshot" else "stop", res="unit", target=unit, outcome=outcome,
        seconds=time.time() - t0, ts=t0, detail="" if ok else f"{result} ({os.environ.get('EXIT_CODE', '?')} {os.environ.get('EXIT_STATUS', '')})".replace(" )", ")"),
        caller={"unit": unit, "trigger": trig or "manual/systemd", "inv": inv[:8]})


def _short(name):
    return name[len("fleet-"):] if name.startswith("fleet-") else name


DROPIN = "fleetlog.conf"


def dropin_text(unit, kind):
    live = live_root()
    py = live / ".venv" / "bin" / "python"
    me = live / "tools" / "fleetlog.py"
    return ("# written by tools/fleetlog.py install-units: a run row for this unit in .workbench/logs/fleet (23-10-2026)\n"
            f"[Service]\nExecStartPre=-{py} {me} unit-start {unit} {kind}\nExecStopPost=-{py} {me} unit-end {unit} {kind}\n")


def install_units(check=False):
    """Write a drop-in per registered fleet-*.service that is installed. Returns {unit: 'ok'|'installed'|'missing'|'absent'}.
    Takes effect at each unit's next start (a running daemon is not restarted)."""
    sys.path.insert(0, str(REPO / "tools"))
    try:
        import fleetlog_services as reg
    finally:
        sys.path.remove(str(REPO / "tools"))
    base = Path(os.environ.get("FLEETLOG_UNIT_DIR") or Path.home() / ".config" / "systemd" / "user")
    res, wrote = {}, False
    for name, s in reg.SERVICES.items():
        unit = s.get("unit")
        if not unit or s.get("root"):
            continue
        if not (base / unit).exists():
            res[unit] = "absent"
            continue
        d = base / (unit + ".d")
        want = dropin_text(unit, "daemon" if s["kind"] == "daemon" else "oneshot")
        if _read(d / DROPIN) == want:
            res[unit] = "ok"
        elif check:
            res[unit] = "missing"
        else:
            d.mkdir(parents=True, exist_ok=True)
            (d / DROPIN).write_text(want, encoding="utf-8")
            res[unit] = "installed"
            wrote = True
    if wrote and not os.environ.get("FLEETLOG_UNIT_DIR"):
        import subprocess
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=30,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return res


def audit(services, state, last_rows, now):
    """The guard: every registered unit that ran must have left its fleetlog row. Returns [(key, text, fixable)].
    state[unit] = {"load", "active", "enabled" (the timer's, or the service's for a daemon), "start" (ExecMainStart, unix),
    "enter" (ActiveEnter, unix), "dropin" (bool), "dropin_mtime"}; last_rows(service, event) -> newest row ts or 0, and
    last_rows(service, "ok:" + event) the newest such row with outcome ok. A service's `ok_within` ({event: seconds}) is the
    longest normal gap between successful rows of that event, counted from the drop-in's install at the earliest: a pass
    that fails inside a unit that still exits 0 (fleet-pg-comments' sidebar read) is caught here, not hours later."""
    out = []
    for name, s in services.items():
        unit = s.get("unit")
        st = state.get(unit) if unit and not s.get("root") else None
        if not st or st.get("load") != "loaded" or not st.get("enabled"):
            continue                                     # not installed here, or off on purpose
        if not st.get("dropin"):
            out.append((f"{name}:dropin", f"{name}: no fleetlog drop-in, so its runs leave no row (fleetlog.py install-units)", True))
            continue
        ran = st.get("start") if s["kind"] == "timer" else st.get("enter")
        fresh = st.get("dropin_mtime", 0) < (ran or 0) - 5       # the drop-in was in place when this run started
        if fresh and ran and (s["kind"] == "daemon" or st.get("active") not in ("active", "activating")):
            event = "run" if s["kind"] == "timer" else "start"
            if last_rows(name, event) < ran - 180:
                out.append((f"{name}:silent", f"{name}: ran at {time.strftime('%d-%m %H:%M', time.localtime(ran))} "
                            f"but wrote no '{event}' row (is the ExecStartPre/ExecStopPost hook failing?)", False))
        for event, within in (s.get("ok_within") or {}).items():
            last = last_rows(name, "ok:" + event)
            if now - max(last, st.get("dropin_mtime", 0)) > within:
                when = time.strftime("%d-%m %H:%M", time.localtime(last)) if last else "never"
                out.append((f"{name}:stale-{event}", f"{name}: no successful '{event}' since {when} (normal: every "
                            f"{within // 60} min at most; see `fleetlog.py tail --service {name}`)", False))
        if s["kind"] == "daemon" and s.get("beat_s") and st.get("active") == "active":
            if now - max(last_rows(name, "heartbeat"), ran or 0) > 3 * s["beat_s"] + 60:
                out.append((f"{name}:beat", f"{name}: no heartbeat row for over {3 * s['beat_s'] // 60} min", False))
    return out


# ── reading ──────────────────────────────────────────────────────────────────

def parse_when(s, now=None):
    """'00:30' (today, or yesterday when that is still ahead), '2h', '30m', '1d', '2026-10-23T00:30', '23-10 00:30', epoch."""
    now = time.time() if now is None else now
    s = str(s).strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd])", s)
    if m:
        return now - float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if m:
        lt = time.localtime(now)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), 0, 0, -1))
        return t - 86400 if t > now else t
    m = re.fullmatch(r"(\d{1,2})-(\d{2})[ T](\d{1,2}):(\d{2})", s)     # dd-mm HH:MM, the way the owner writes dates
    if m:
        lt = time.localtime(now)
        t = time.mktime((lt.tm_year, int(m.group(2)), int(m.group(1)), int(m.group(3)), int(m.group(4)), 0, 0, 0, -1))
        return t if t <= now else time.mktime((lt.tm_year - 1, int(m.group(2)), int(m.group(1)), int(m.group(3)), int(m.group(4)), 0, 0, 0, -1))
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            continue
    try:
        return float(s)
    except ValueError:
        raise SystemExit(f"cannot read the time {s!r}: try 00:30, 2h, 30m, 23-10 00:30 or 2026-10-23T00:30")


def _tail_rows(path, since):
    """Rows of one JSONL file with ts >= since, reading backwards in blocks and stopping at the first older block."""
    rows = []
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            pos, buf = size, b""
            while pos > 0:
                step = min(262144, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
                lines = buf.split(b"\n")
                if pos > 0:
                    buf, lines = lines[0], lines[1:]
                else:
                    buf = b""
                got = []
                for ln in lines:
                    try:
                        obj = json.loads(ln)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        got.append(obj)
                rows = got + rows
                if got and min(_ts(r) for r in got) < since - 120:
                    break
    except OSError:
        return []
    return [r for r in rows if _ts(r) >= since]


def _ts(r):
    try:
        return float(r.get("ts") or r.get("end") or 0)
    except (TypeError, ValueError):
        return 0.0


def _adapt_qwen(r):
    """The gate's own ledger row, in fleetlog's shape. The model sits in the GPUs while it runs, so a request that loaded it is a gpu row too."""
    who = {"pid": r.get("pid"), "cmd": r.get("proc", ""), "unit": r.get("unit", ""), "agent": r.get("caller", "")}
    loaded = bool(r.get("loaded_it"))
    return {"ts": r.get("ts"), "t": r.get("t"), "service": "local-gate", "event": f"{r.get('method', '')} {r.get('path', '')}".strip(),
            "outcome": r.get("outcome"), "seconds": r.get("seconds"), "res": "llm,gpu" if loaded else "llm",
            "target": r.get("model") or "local-model", "tokens_in": r.get("prompt_tokens"), "tokens_out": r.get("output_tokens"),
            "detail": ("loaded the model; " if loaded else "") + f"status {r.get('status')}", "caller": who, "source": "qwen_requests.jsonl"}


def _adapt_memguard(r):
    return {"ts": r.get("t") or r.get("ts"), "service": "memguard", "event": "kill", "outcome": "ok", "res": "mem",
            "target": str(r.get("tier", "")), "detail": json.dumps({k: r[k] for k in list(r)[:6]})[:200],
            "caller": {"cmd": str(r.get("cmd") or r.get("comm") or ""), "pid": r.get("pid")}, "source": "memguard_kills.jsonl"}


ADAPTERS = [   # (path, adapter): older ledgers the query reads in place, rolled file included
    (lambda: Path(os.environ.get("LOCAL_GATE_LEDGER") or REPO / ".workbench" / "logs" / "qwen_requests.jsonl"), _adapt_qwen),
    (lambda: Path(os.environ.get("MEMGUARD_KILLS") or "/var/lib/gpuq/memguard_kills.jsonl"), _adapt_memguard),
]


def rows_since(since, until=None, service=None, res=None, limit=None):
    """Every row in [since, until] across the fleet files and the adapters, oldest first. Reads the tail of each file only."""
    d = fleet_dir()
    out = []
    files = [p for p in d.glob("*.jsonl*") if p.is_file()] if d.is_dir() else []
    if service:
        files = [p for p in files if p.name.split(".jsonl")[0] == _safe(service)]
    for p in files:
        try:
            if p.stat().st_mtime < since - 120:         # its newest row is older than the window: skip the read (canary: 187 ms)
                continue
        except OSError:
            continue
        out += _tail_rows(p, since)
    if not service or service in ("local-gate", "memguard"):
        for path_fn, fn in ADAPTERS:
            p = path_fn()
            for q in (p, p.with_name(p.name + ".1")):
                for r in _tail_rows(q, since):
                    a = fn(r)
                    if not service or a["service"] == service:
                        out.append(a)
    if until:
        out = [r for r in out if _ts(r) <= until]
    if res:
        want = {x.strip() for x in res.split(",")}
        out = [r for r in out if want & set(str(r.get("res", "")).split(","))]
    out.sort(key=_ts)
    if limit is not None:
        return out[-limit:] if limit > 0 else []
    return out


def who_text(c):
    """One line for a caller: agent pane first, else the process, with its unit."""
    if isinstance(c, str):
        return c
    if not isinstance(c, dict):
        return str(c) if c else "?"
    bits = []
    if c.get("agent") and c.get("cmd"):
        bits.append(f"{c['agent']} ({c['cmd'][:60]})")
    elif c.get("agent") or c.get("cmd"):
        bits.append((c.get("agent") or c.get("cmd"))[:70])
    if c.get("unit"):
        bits.append(c["unit"])
    if c.get("trigger") and c["trigger"] != "manual/systemd":
        bits.append("by " + c["trigger"])
    if c.get("pid"):
        bits.append(f"pid {c['pid']}")
    if c.get("sid"):
        bits.append(f"sid {c['sid']}")
    return " · ".join(bits) or "?"


def gpu_now():
    """Live GPU holders (nvidia-smi), as pseudo rows: who holds the cards this second."""
    import subprocess
    rows = []
    try:
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory,gpu_uuid", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        for ln in out.splitlines():
            bits = [b.strip() for b in ln.split(",")]
            if len(bits) >= 2 and bits[0].isdigit():
                c = caller(int(bits[0]))
                rows.append({"ts": time.time(), "service": "gpu", "event": "holding now", "res": "gpu", "outcome": "ok",
                             "target": f"{bits[1]} MiB", "caller": c})
    except Exception:                                   # noqa: BLE001
        pass
    return rows


def _fmt_row(r):
    t = time.strftime("%m-%d %H:%M:%S", time.localtime(_ts(r))) if _ts(r) else "?"
    tok = f" {r.get('tokens_in')}/{r.get('tokens_out')} tok" if r.get("tokens_in") or r.get("tokens_out") else ""
    sec = f" {r['seconds']:.0f}s" if isinstance(r.get("seconds"), (int, float)) and r["seconds"] >= 1 else ""
    n = f" x{r['n']}" if r.get("n") else ""
    tail = f" — {r['detail']}" if r.get("detail") else ""
    return (f"{t}  {r.get('service', '?'):<12} {str(r.get('event', ''))[:30]:<30} {r.get('outcome', ''):<7} {str(r.get('target', ''))[:28]:<28}"
            f"{tok}{sec}{n}  ← {who_text(r.get('caller'))}{tail}")


def cmd_who(a):
    t0 = time.time()
    since = parse_when(a.since or "1h")
    rows = rows_since(since, parse_when(a.until) if a.until else None, a.service, a.resource)
    if a.resource and "gpu" in a.resource.split(",") and not a.no_live:
        rows += gpu_now()
    if a.json:
        for r in rows:
            r["who"] = who_text(r.get("caller"))
        print(json.dumps(rows, ensure_ascii=False))
        return 0
    for r in (rows[-a.limit:] if a.limit > 0 else []):
        print(_fmt_row(r))
    kinds = {}
    for r in rows:
        kinds[r.get("service", "?")] = kinds.get(r.get("service", "?"), 0) + 1
    print(f"-- {len(rows)} rows since {time.strftime('%m-%d %H:%M', time.localtime(since))}"
          + (f" ({', '.join(f'{k} {v}' for k, v in sorted(kinds.items(), key=lambda x: -x[1])[:6])})" if rows else "")
          + f" in {time.time() - t0:.2f}s", file=sys.stderr)
    return 0


def last_row(service):
    """Newest row of a service's own file, or None."""
    p = fleet_dir() / (_safe(service) + ".jsonl")
    for q in (p,) + tuple(p.with_name(f"{p.name}.{i}") for i in range(1, ROLLS + 1)):
        try:
            sz = q.stat().st_size
        except OSError:
            continue
        rows = _tail_rows(q, 0 if sz < 400000 else time.time() - 86400 * 2)
        if rows:
            return max(rows, key=_ts)
    return None


def cmd_inventory(a):
    sys.path.insert(0, str(REPO / "tools"))
    import fleetlog_services as reg
    print(f"{'service':<16} {'kind':<7} {'resources':<14} {'logs':<9} {'caller':<7} {'last row':<14} where the owner sees it")
    for name, s in reg.SERVICES.items():
        lr = last_row(name) if s.get("via", "fleetlog") == "fleetlog" else None
        ago = "-"
        if lr:
            sec = time.time() - _ts(lr)
            ago = f"{sec / 60:.0f} min" if sec < 7200 else f"{sec / 3600:.0f} h" if sec < 172800 else f"{sec / 86400:.0f} d"
        print(f"{name:<16} {s['kind']:<7} {s.get('res', '-'):<14} {s.get('logs', 'fleetlog'):<9} {s.get('caller', 'yes'):<7} {ago:<14} {s.get('seen', 'Ops › Log')}")
    return 0


def cmd_running(a):
    for p in sorted(_runs_dir().glob("*.json")) if _runs_dir().is_dir() else []:
        try:
            st = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(st, dict):
            continue
        t0 = st.get("t0") if isinstance(st.get("t0"), (int, float)) else time.time()
        print(f"{p.stem:<22} {str(st.get('kind') or ''):<8} running {(time.time() - t0) / 60:.1f} min  {st.get('trigger') or 'manual'}")
    return 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("who", help="who/what did X since T")
    w.add_argument("--resource", "-r", help="gpu | llm | net | slurm | unit | mem (comma list)")
    w.add_argument("--since", "-s", help="00:30 | 2h | 30m | 23-10 00:30 (default 1h)")
    w.add_argument("--until")
    w.add_argument("--service", "-S")
    w.add_argument("--limit", "-n", type=int, default=200)
    w.add_argument("--json", action="store_true")
    w.add_argument("--no-live", action="store_true", help="with -r gpu: skip the nvidia-smi 'holding now' rows")
    t = sub.add_parser("tail")
    t.add_argument("-n", type=int, default=30)
    t.add_argument("--service", "-S")
    sub.add_parser("inventory")
    sub.add_parser("running")
    i = sub.add_parser("install-units")
    i.add_argument("--check", action="store_true")
    for nm in ("unit-start", "unit-end"):
        u = sub.add_parser(nm)
        u.add_argument("unit")
        u.add_argument("kind", nargs="?", default="oneshot")
    lg = sub.add_parser("log")
    lg.add_argument("service")
    lg.add_argument("event")
    for k in ("res", "target", "outcome", "detail"):
        lg.add_argument("--" + k, default="" if k != "outcome" else "ok")
    a = ap.parse_args(argv)
    if a.cmd == "who":
        return cmd_who(a)
    if a.cmd == "tail":
        for r in rows_since(time.time() - 86400 * 7, service=a.service, limit=a.n):
            print(_fmt_row(r))
        return 0
    if a.cmd == "inventory":
        return cmd_inventory(a)
    if a.cmd == "running":
        return cmd_running(a)
    if a.cmd == "install-units":
        res = install_units(check=a.check)
        for u, s in res.items():
            print(f"{s:10} {u}")
        return 1 if a.check and any(s == "missing" for s in res.values()) else 0
    if a.cmd == "unit-start":
        unit_start(a.unit, a.kind)
    elif a.cmd == "unit-end":
        unit_end(a.unit, a.kind)
    elif a.cmd == "log":
        log(a.service, a.event, res=a.res, target=a.target, outcome=a.outcome, detail=a.detail)
    return 0


if __name__ == "__main__":
    sys.exit(main())
