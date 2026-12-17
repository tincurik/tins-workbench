"""Is there room for one more agent? Measured memory, not a count of workers ("my whole workbench crashed").

The night of 02-11: about 30 agents in one 20 G box hit 960 MB/s of page-ins with 91 % memory pressure, and systemd-oomd
killed the whole unit. A worker start or a resume waits while this module says there is no room, and starts by itself when
room returns (panes/memqueue.py).

20-11 (The owner: "that bottleneck needs to be dynamic, well made and precise we cant have stopped workers hogging critical infra"): the
gate used to be a fixed 18 GiB of "hard" memory summed over three cgroups. Seven starts waited 10-20 minutes while 13-14 GB was
available, because idle workers filled the sum. It is now the machine's own headroom:

    room      MemAvailable - FLOOR - what the starts of the last 2 minutes still have to grow by (their kind's expected size minus
              what their scope holds now). FLOOR is the owner's: 15 GB stay free for his own use (lesson ssh-jobs-escape-agent-caps).
              The kernel counts reclaimable cache as available, so agents' file cache never closes the gate.
    size      what one agent of this kind is expected to reach, measured from the agents before it (panes/memsize.py: the 80th
              percentile of their peaks; a resume uses that agent's own peak). `fit` walks a list of starts in order and says how
              many fit the room.
    slots     floor(room / the worker size): kept for callers that count; the decision is `fit`.
    box       the agents' slice's own memory.high (nolag sets it; the kernel throttles at it) must also hold the start: its
              hard memory plus the growth still to come stays under it.
    closed    some avg10 >= 20 % on any box or the machine (the kill on 02-11 was at full 50 %, the night read 93), and the
              governor's lag hold (tools/lagctl.py).

`used` (hard memory of the server's unit, the agents' slice and the front panes' slice: memory.current - active_file -
inactive_file - slab_reclaimable) and `limit` stay in the reading for the watcher and the displays; `stop` is where the gate
ends up closing at the current load: used + room.

Anything unreadable, and any host without these cgroups, leaves the gate open: `slots` is None. Stdlib only: delegate.py,
the server and the watcher all import it.
"""
import math
import os
import re
import time
from pathlib import Path

GIB = 1024 ** 3
LIMIT_DEFAULT = 30 * GIB    # a host whose slices carry no memory.high: only for the display of `limit`
WARN_FRAC = 0.70            # the watcher's early warning of `used` against `limit` (tools/watcher/invariants.py)
FLOOR = 15 * GIB            # "Keep ~15 GB RAM free" for his own use; his, not ours to tune (WB_MEMGATE_FLOOR_GIB: tests)
RECENT_S = 120              # a start grows to its size inside this; its scope's age
PSI_STOP = 20.0
AVAIL_STOP = 6 * GIB        # the floor under which Slurm jobs may not take memory either (tools/gpuq/reserve.py, the watcher's box-avail)
UNIT = "app.slice/fleet-workbench.service"


def slice_name():
    return os.environ.get("WB_AGENTBOX_SLICE") or "wbagents.slice"


def front_slice_name():
    """wbfront.slice; a probe's own slice name gets its own front slice beside it. No dash: a dash nests parent slices."""
    env = os.environ.get("WB_AGENTBOX_FRONT_SLICE")
    if env:
        return env
    name = slice_name()
    return "wbfront.slice" if name == "wbagents.slice" else name.removesuffix(".slice") + "front.slice"


def root():
    env = os.environ.get("WB_MEMGATE_ROOT")
    if env:
        return Path(env)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service")


def boxes():
    return [root() / UNIT, root() / slice_name(), root() / front_slice_name()]


def _stat(box):
    out = {}
    for line in (box / "memory.stat").read_text().splitlines():
        k, _, v = line.partition(" ")
        if k in ("active_file", "inactive_file", "slab_reclaimable"):
            out[k] = int(v)
    return out


def hard_bytes(box):
    """What cannot be reclaimed by dropping file cache; None when the box is not there."""
    try:
        cur = int((box / "memory.current").read_text())
        st = _stat(box)
    except (OSError, ValueError):
        return None
    return max(0, cur - sum(st.values()))


def _high(box):
    """The box's own limit: memory.high where set, else memory.max, the fleet ceiling fleetd writes on wbagents.slice (crash
    audit 24-11 P0.4/P1.1: no MemoryHigh any more; 30 G with the owner at the server, 38 G away). None = unlimited or unread."""
    for f in ("memory.high", "memory.max"):
        try:
            v = (box / f).read_text().strip()
        except OSError:
            continue
        if v != "max":
            try:
                return int(v)
            except ValueError:
                return None
    return None


def _fleetd_waits_for_mem(reason, hold, after_ok, gpus=0, vram_gb=0.0):
    """True only when a PENDING fleetd job is blocked on RAM (or fresh/unknown with zero GPU ask), not GPU/VRAM/CPU/hold/dep."""
    if hold or after_ok:
        return False
    r = (reason or "").strip()
    rl = r.lower()
    if rl.startswith("resources: memory") or rl == "resources":
        return True
    if rl.startswith(("paused", "dependency", "jobheld", "licenses", "host:", "priority")):
        return False
    if any(tok in rl for tok in ("no card", "vram", "gres", "gpu", "cpus >")):
        return False
    if r in ("", "None", "node rebooted: requeued"):
        return not (gpus or 0) and not (vram_gb or 0)
    return False


def fleetd_waiting(path=None):
    """squeue-shaped lines ("id|fleet|<mem>M|<reason>") of the jobs waiting in fleetd for RAM (P1.4: memgate is fleetd's client,
    so ML still goes first after gpuq's backend moved there). GPU/VRAM-, CPU-, hold-, pause-, or dependency-blocked jobs claim nothing."""
    import sqlite3
    db = path or os.environ.get("WB_MEMGATE_FLEETD_DB")
    if not db:
        if os.environ.get("WB_MEMGATE_ROOT"):
            return []                                               # a test's fake machine has no live fleetd
        db = str(Path(os.environ.get("FLEETD_HOME") or Path.home() / ".local" / "state" / "fleetd") / "fleet.db")
    if not Path(db).exists():
        return []
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)").fetchall()}
            gpu_col = "gpus" if "gpus" in cols else "0"
            vram_col = "vram_gb" if "vram_gb" in cols else "0.0"
            rows = c.execute(
                f"SELECT id, mem_mb, reason, hold, after_ok, {gpu_col}, {vram_col} FROM jobs WHERE state='PENDING'"
            ).fetchall()
        finally:
            c.close()
    except sqlite3.Error:
        return []
    out = []
    for jid, mem, reason, hold, after, gpus, vram_gb in rows:
        waits_for_room = _fleetd_waits_for_mem(reason, hold, after, gpus, vram_gb)
        out.append(f"{jid}|fleet|{mem}M|{'Resources' if waits_for_room else 'Dependency'}")
    return out


def pressure(box):
    """{"some": {"avg10": .., "avg60": ..}, "full": {...}} of one box, {} when unreadable."""
    out = {}
    try:
        for line in (box / "memory.pressure").read_text().splitlines():
            kind, *rest = line.split()
            out[kind] = {k: float(v) for k, v in (x.split("=") for x in rest)}
    except (OSError, ValueError):
        return {}
    return out


def _avail():
    try:
        for line in Path(os.environ.get("WB_MEMGATE_MEMINFO") or "/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


HACKATHON_FLOOR = 12 * GIB         # 20-11 17:4x, his Yes on Home's card: "Lower your the server free-memory floor from 15 to 12 GB
HACKATHON_UNTIL = 1795273200       # until the hackathon ends?" -> 12 GiB until Sat 21-11 16:00 CET, then FLOOR again by itself


def floor(now=None):
    env = os.environ.get("WB_MEMGATE_FLOOR_GIB")
    base = HACKATHON_FLOOR if (time.time() if now is None else now) < HACKATHON_UNTIL else FLOOR
    try:
        return int(float(env) * GIB) if env else base
    except ValueError:
        return base


def born(d):
    """When a scope was created. Its directory's mtime is not that: the kernel bumps it whenever a process moves in or out and
    on 20-11 22:07 all 16 scopes of the slice, three of them 4-8 hours old, read 65 s "young" at once, so the gate counted 21.7 GiB
    of growth that was already in MemAvailable and held every start with 17 GiB free. A cgroup's read-only cgroup.controllers
    keeps its creation time."""
    try:
        return (d / "cgroup.controllers").stat().st_mtime
    except OSError:
        return d.stat().st_mtime


ML_REASONS = ("Resources", "Priority", "ReqNodeNotAvail", "None")     # waiting for room, not for a hold, a dependency or a start time
ML_TTL_S = 15
_ml_cache = {"t": 0.0, "v": (0, 0)}


def _mem_bytes(text):
    """squeue's %m ("4G", "512M", "4000M", "1T"; a trailing c = per CPU, counted once) -> bytes; 0 when unreadable."""
    m = re.match(r"^\s*([\d.]+)\s*([KMGT]?)", str(text or ""), re.I)
    if not m:
        return 0
    return int(float(m.group(1)) * 1024 ** "KMGT".index((m.group(2) or "M").upper()) * 1024)


def ml_waiting(now=None, lines=None):
    """(bytes, jobs) of memory that ML jobs WAITING in Slurm for room have asked for (--mem), the reserve's own chunks left out.
    ML goes first ("agents were completely incapable of managing ml, agents, my computer use at the same time
    ... ml runs were stalling"): MAIN Summit 20-21 11, 16 gpuq jobs waited over 10 min (9.1 h in all, the worst 67 min) while the
    reserve held a median 22.6 GB for agents. So a waiting job's memory comes off the agents' room first, and agents queue behind
    it. `lines`: squeue output for tests. WB_MEMGATE_ML=0 turns it off. Cached ML_TTL_S."""
    if os.environ.get("WB_MEMGATE_ML", "1") == "0":
        return 0, 0
    now = time.time() if now is None else now
    fake = os.environ.get("WB_MEMGATE_SQUEUE_FILE")                 # tests and probes: squeue's lines from a file
    if lines is None and not fake and os.environ.get("WB_MEMGATE_ROOT"):
        return 0, 0                                                 # a fake machine (a test's cgroup tree) has no live Slurm queue
    if lines is None and fake:
        try:
            lines = Path(fake).read_text().splitlines()
        except OSError:
            lines = []
    if lines is None:
        if now - _ml_cache["t"] < ML_TTL_S:
            return _ml_cache["v"]
        try:
            import subprocess
            lines = subprocess.run(["squeue", "-h", "-t", "PD", "-o", "%i|%P|%m|%r"], capture_output=True, text=True, timeout=5,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.splitlines()
        except (OSError, ValueError, Exception):          # noqa: BLE001 - no Slurm on this host: nothing waits
            lines = []
    lines = list(lines) + fleetd_waiting()
    total = n = 0
    for ln in lines:
        parts = ln.strip().split("|")
        if len(parts) < 4 or parts[1] == "reserve" or parts[3] not in ML_REASONS:
            continue
        total += _mem_bytes(parts[2])
        n += 1
    v = (total, n)
    _ml_cache.update(t=now, v=v)
    return v


def starting(now=None):
    """[(agent key, kind, hard bytes now)] of the agents started in the last RECENT_S: their scope directories in the slice,
    whichever process started them. A host moved in from the server's box (agentbox.sweep) is no new start: its memory is already
    in the reading. A scope's age is its creation (born), so a long-running agent that is woken or forks a child never counts."""
    from . import memsize
    now = time.time() if now is None else now
    out, kinds = [], memsize.load().get("kind") or {}
    try:
        scopes = list((root() / slice_name()).iterdir())
    except OSError:
        return out
    for d in scopes:
        try:                                # a scope that ended mid-scan is skipped, not the end of the scan
            young = d.name.endswith(".scope") and not d.name.startswith("fleet-moved-") and now - born(d) < RECENT_S
        except OSError:
            continue
        if young:
            key = memsize.key_of(d.name)
            out.append((key, kinds.get(key), hard_bytes(d) or 0))
    return out


def recent(now=None):
    return len(starting(now))


def size(kind="worker", key=None, hist=None, live=None):
    """(bytes, n, basis) one agent of this kind is expected to reach (panes/memsize.py)."""
    from . import memsize
    return memsize.expected(kind or "worker", key, hist, live)


def lag_hold(now=None):
    """Why a start must wait for the owner's sake, or "": the governor (tools/lagctl.py) says his session feels the agents now (his cgroups'
    pressure over its learned threshold) or the agents' budget is spent. "don't start a run if it's gonna lag my
    computer while I'm using it". Memqueue sends such a start to the laptop when it has room, else it waits. Unread = open."""
    import json
    now = time.time() if now is None else now
    try:
        st = json.loads(Path(os.environ.get("WB_LAGCTL_STATE") or Path(__file__).resolve().parents[2] / ".workbench" / "lagctl.json").read_text())
    except (OSError, ValueError):
        return ""
    if now - st.get("saved", 0) > 15 or st.get("full"):
        return ""
    if st.get("shed") or st.get("pain"):
        return f"The owner's session feels the agents now ({st.get('why')})"
    spare = st.get("n", 0) - st.get("agent_cpu", 0)
    if spare < 0.5:
        return f"the agents' share while he works is spent ({st.get('agent_cpu')} of {st.get('n')} threads)"
    return ""


def read(now=None):
    """One reading: {slots, room, avail, floor, pending, starting, sizes, used, limit, stop, some10, some60, full60, recent, why}.
    `slots` None = gate open; `room` is bytes of memory a start may still take (negative: none)."""
    from . import memsize
    try:
        parts = {b: hard_bytes(b) for b in boxes()}
        seen = [v for v in parts.values() if v is not None]
    except OSError:
        seen = []
    if not seen:
        return {"slots": None, "why": "no cgroup readings on this host"}
    used = sum(seen)
    box = boxes()[1]
    high = _high(box)
    limit = next((h for h in (_high(b) for b in reversed(boxes())) if h), LIMIT_DEFAULT)
    psi = [pressure(b) for b in boxes()] + [pressure_machine()]
    level = lambda kind, k: max((p.get(kind, {}).get(k, 0.0) for p in psi), default=0.0)
    some10, some60, full60 = level("some", "avg10"), level("some", "avg60"), level("full", "avg60")
    avail = _avail()
    fl = floor()
    hist = memsize.load()
    live = memsize.scopes(box)
    young = starting(now)
    worker = size("worker", hist=hist, live=live)
    pending = 0
    for key, kind, hard in young:
        pending += max(0, size(kind or "worker", key, hist, live)[0] - hard)
    ml, ml_n = ml_waiting(now)
    if avail is None:
        room = None
    else:
        room = avail - fl - pending - ml
        if high is not None:                     # the agents' own slice is throttled by the kernel at its memory.high
            room = min(room, high - (parts.get(box) or 0) - pending)
    slots = None if room is None else max(0, math.floor(room / worker[0]))
    why, closed = "", False
    if some10 >= PSI_STOP:
        slots, closed, why = 0, True, f"memory pressure {some10:.0f}% (stops at {PSI_STOP:.0f}%)"
    elif slots != 0 and lag_hold(now):
        slots, closed, why = 0, True, lag_hold(now)
    elif slots == 0:
        why = _why(avail, fl, pending, len(young), worker, room, high, parts.get(box))
        if ml:
            why += f"; {ml / GIB:.1f} GiB of it is held for {ml_n} ML job(s) waiting in fleetd (ML goes first, 22-11)"
    return {"slots": slots, "room": room, "closed": closed, "avail": avail, "floor": fl, "pending": pending, "ml_waiting": ml, "ml_jobs": ml_n,
            "starting": len(young), "worker": worker, "used": used, "limit": limit, "stop": used + max(0, room or 0),
            "some10": some10, "some60": some60, "full60": full60, "recent": len(young), "why": why}


def _why(avail, fl, pending, n_young, worker, room, high, agents_hard):
    """The numbers behind a held start, in words."""
    if avail is None:
        return "the machine's MemAvailable cannot be read"
    over = avail - fl
    text = (f"the server has {avail / GIB:.1f} GiB available and the owner's floor is {fl / GIB:.0f} GiB, so {max(0, over) / GIB:.1f} GiB "
            "may go to agents")
    if pending:
        text += f", {pending / GIB:.1f} GiB of it already taken by the {n_young} start(s) of the last {RECENT_S} s that are still growing"
    text += f"; a worker holds about {worker[0] / GIB:.2f} GiB ({worker[2]})"
    if high is not None and room is not None and room < worker[0] and over - pending >= worker[0]:
        text += f"; the agents' box is at {(agents_hard or 0) / GIB:.1f} of its {high / GIB:.0f} GiB limit"
    return text


def pressure_machine():
    """The machine-wide memory pressure ({} where unreadable)."""
    out = {}
    try:
        for ln in Path(os.environ.get("WB_MEMGATE_PSI") or "/proc/pressure/memory").read_text().splitlines():
            kind, *rest = ln.split()
            out[kind] = {k: float(v) for k, v in (x.split("=") for x in rest)}
    except (OSError, ValueError):
        return {}
    return out


def fit(reading, kinds, keys=None):
    """How many of these starts, in order, fit the room now. `kinds`: "mate" | "review" | "worker" each; `keys`: the agent
    of a resume, for its own size. A closed gate (pressure, lag) fits none, an unread one all."""
    if reading.get("slots") is None:
        return len(kinds)
    if reading.get("closed"):
        return 0
    room = reading.get("room") or 0
    hist = None
    n = 0
    for i, kd in enumerate(kinds):
        b = size(kd, (keys or [None] * len(kinds))[i], hist)[0]
        if b > room:
            break
        room, n = room - b, n + 1
    return n


def line(r):
    """One line of a reading, for a refusal or a warning."""
    if r.get("slots") is None:
        return "memory unread"
    if r.get("avail") is None:                  # a closed gate (pressure, lag) with MemAvailable unreadable
        return f"{r.get('why') or 'closed'}; MemAvailable unread, {r['slots']} agent slot(s)"
    return (f"{r['avail'] / GIB:.1f} GiB available, floor {r['floor'] / GIB:.0f}, {max(0, r['room']) / GIB:.1f} GiB for agents, "
            f"pressure {r['some10']:.0f}%, {r['slots']} agent slot(s)")
