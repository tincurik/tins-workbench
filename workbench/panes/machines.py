"""Machines — the Ops tab with one card per computer ("a realtime pc temperature power etc
screen on phone workbench and on pc workbench ... where i see all of my computers").

Read-only. This host is read live; every other host comes from tailscale (online or last seen) plus an
optional heartbeat (`tools/machine_agent.py` POSTs /api/machines/beat). Nothing here polls NVML for temps or
power: the GPU watchdog (tools/gpu_watchdog) already reads them every 5 s into ~/ai/logs/gpu-watchdog/
(status.json, samples-DAY.jsonl), so this pane reads those files (GPU_WATCHDOG_DIR overrides the folder).
What the watchdog lacks (CPU, RAM, disk, Slurm, the 8080 server, GPU processes) is read here, cached a few
seconds because every open page polls.

    hosts      = this host + tailscale peers (not phones) + workbench/machines.json + heartbeats
    heartbeat  = ~/.claude/workbench-agent/machines/<name>.json, fresh for BEAT_FRESH_S
    sparklines = GPU temp/power from the watchdog's samples (last HIST_S), CPU temp from a 5 s sampler here
"""
import calendar
import json
import os
import atomic
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import core
from . import _live

PANE = {"id": "machines", "hideFromNav": True, "title": "Machines", "order": 93, "scope": "workspace",
        "hint": "Every computer: temperatures, power, load, what is running"}

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
HERE = Path(__file__).resolve().parent.parent
HOME = Path.home()
BEATS = HOME / ".claude" / "workbench-agent" / "machines"
KNOWN = HERE / "machines.json"
WATCHDOG_STALE_S = 20          # status.json older than this = the watchdog is not running
BEAT_FRESH_S = 90
HIST_S = 600                   # sparklines: the last 10 minutes
HIST_POINTS = 60
LOCAL_MODEL = ("127.0.0.1", 8080)
MAX_BEAT = 16384

_lock = _live.keep(globals(), "_lock", threading.Lock)
_cpu_hist = _live.keep(globals(), "_cpu_hist", list)        # [(t, temp, load)]
_cache = _live.keep(globals(), "_cache", dict)              # name -> (t, value)
_temp_file = _live.keep(globals(), "_temp_file", dict)      # {"path": the one sysfs file _cpu_temp reads}


def _cached(name, ttl, make):
    now = time.time()
    with _lock:
        hit = _cache.get(name)
        if hit and now - hit[0] < ttl:
            return hit[1]
    try:
        val = make()
    except Exception:
        val = None
    with _lock:
        _cache[name] = (time.time(), val)
    return val


def _wd_dir():
    return Path(os.environ.get("GPU_WATCHDOG_DIR") or HOME / "ai/logs/gpu-watchdog")


def _read_json(p):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ── this host ────────────────────────────────────────────────────────────────

CPU_CHIPS = ("k10temp", "coretemp", "cpu_thermal", "zenpower")
CPU_LABELS = ("Tctl", "Package id 0", "Tdie")
HWMON = "/sys/class/hwmon"


def _sysfs_temp(path):
    with open(path, "rb") as f:
        return float(f.read()) / 1000.0


def _temp_source(chip, label, value):
    """The sysfs file psutil's reading of (chip, label) came from, in psutil's own order, or None. Kept only when it reads the same value now."""
    import glob
    for base in sorted(x[:-len("_input")] for x in glob.glob(HWMON + "/hwmon*/temp*_input")):
        try:
            if Path(base).with_name("name").read_text().strip() != chip:
                continue
            if label and Path(base + "_label").read_text().strip() != label:
                continue
            return base + "_input" if _sysfs_temp(base + "_input") == value else None
        except (OSError, ValueError):
            continue
    return None


def _cpu_temp():
    """The CPU's heat. psutil reads every sensor of every chip to give it (470 sysfs files on the server, 2.6 ms of each header poll, 01-12): the
    one file it came from is found once and read alone after that; a read that fails asks psutil again."""
    f = _temp_file.get("path")
    if f:
        try:
            return round(_sysfs_temp(f), 1)
        except (OSError, ValueError):
            _temp_file.clear()
    try:
        import psutil
        t = psutil.sensors_temperatures()
    except Exception:
        return None
    for name in CPU_CHIPS:
        rows = t.get(name)
        if rows:
            hot = [r for r in rows if r.label in CPU_LABELS] or [rows[0]]
            src = _temp_source(name, hot[0].label, hot[0].current)
            if src:
                _temp_file["path"] = src
            return round(hot[0].current, 1)
    return None


def _num(v):
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) else float(v)


def _sample_cpu():
    import psutil
    pt = (time.time(), _cpu_temp(), psutil.cpu_percent(interval=None))
    cut = pt[0] - HIST_S - 30
    with _lock:
        _cpu_hist.append(pt)
        while _cpu_hist and _cpu_hist[0][0] < cut:
            _cpu_hist.pop(0)


def _sampler():
    while True:
        time.sleep(5)
        try:
            _tick()
        except Exception:
            pass


def _tick():
    _sample_cpu()


_live.once(globals(), "_sampler_started", lambda: threading.Thread(target=_sampler, daemon=True).start())


def _thin(vals, n=HIST_POINTS):
    if len(vals) <= n:
        return vals
    step = len(vals) / n
    return [vals[min(len(vals) - 1, int(i * step))] for i in range(n)]


def _nvme_temp():
    import psutil
    rows = psutil.sensors_temperatures().get("nvme")
    return round(rows[0].current, 1) if rows else None


def _system():
    import psutil
    vm = psutil.virtual_memory()
    du = psutil.disk_usage("/")
    cut = time.time() - HIST_S
    with _lock:
        pts = [p for p in _cpu_hist if p[0] > cut]
    nvme = _cached("nvme_temp", 15, _nvme_temp)
    try:
        load = round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        load = None
    return {"cpu": {"temp": _cpu_temp(), "load": psutil.cpu_percent(interval=None), "load1": load,
                    "cores": psutil.cpu_count(), "nvme_temp": nvme,
                    "hist": {"temp": _thin([p[1] for p in pts]), "load": _thin([p[2] for p in pts])}},
            "ram": {"used": vm.used, "total": vm.total},
            "disk": {"used": du.used, "total": du.total},
            "uptime": int(time.time() - psutil.boot_time())}


def _watchdog():
    """Latest readings and alert state as the GPU watchdog wrote them, and whether it is still alive."""
    st = _read_json(_wd_dir() / "status.json")
    if not isinstance(st, dict) or not st:
        return None
    age = time.time() - (_num(st.get("t")) or 0.0)
    ladder = st.get("ladder")
    return {"alive": age < WATCHDOG_STALE_S, "age": round(age, 1),
            "gpus": st["gpus"] if isinstance(st.get("gpus"), list) else [],
            "alerts": st["active_alerts"] if isinstance(st.get("active_alerts"), list) else [],
            "last_alert": st.get("last_alert"),
            "kernel_log": bool(st.get("kernel_log_follower")), "started": st.get("started"),
            "ladder": (ladder.get("state") if isinstance(ladder, dict) else None) or "ok"}


def _tail_samples():
    """The watchdog's samples of the last HIST_S seconds, newest file only (a day roll loses at most the
    start of the window). Reads the last 160 KB, cached by file size."""
    files = sorted(_wd_dir().glob("samples-*.jsonl"))
    if not files:
        return []
    p = files[-1]
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            start = max(0, size - 160_000)
            f.seek(start)
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    out, cut = [], time.time() - HIST_S
    for line in data.splitlines()[1 if start else 0:]:       # a mid-file start begins inside a line
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (_num(row.get("t")) or 0.0) >= cut:
            out.append(row)
    return out


def _gpu_hist():
    rows = _cached("samples", 4, _tail_samples) or []
    hist = {}
    for r in rows:
        for g in (r.get("gpus") if isinstance(r.get("gpus"), list) else ()):
            if not isinstance(g, dict):
                continue
            h = hist.setdefault(g.get("i"), {"temp": [], "power": []})
            if g.get("temp") is not None:
                h["temp"].append(g["temp"])
            if g.get("power") is not None:
                h["power"].append(g["power"])
    return {i: {k: _thin(v) for k, v in h.items()} for i, h in hist.items()}


def _gpu_procs():
    """{gpu index: [{pid, name, mib}]} through NVML's process list (not in the watchdog's file), 10 s cache."""
    def make():
        import pynvml as n
        import psutil
        n.nvmlInit()
        try:
            out = {}
            for i in range(n.nvmlDeviceGetCount()):
                h = n.nvmlDeviceGetHandleByIndex(i)
                rows = []
                for p in n.nvmlDeviceGetComputeRunningProcesses(h):
                    try:
                        cmd = psutil.Process(p.pid).cmdline()
                        name = os.path.basename(cmd[0])
                        if name.startswith("python") and len(cmd) > 1:
                            name = os.path.basename(cmd[-1] if cmd[1] == "-m" else cmd[1])
                    except Exception:
                        name = "pid %d" % p.pid
                    rows.append({"pid": p.pid, "name": name, "mib": round((p.usedGpuMemory or 0) / 1048576)})
                out[i] = sorted(rows, key=lambda r: -r["mib"])[:4]
            return out
        finally:
            try:
                n.nvmlShutdown()
            except Exception:
                pass
    return _cached("gpuprocs", 10, make) or {}


def _gpus(wd, total_mib):
    hist, procs = _gpu_hist(), _gpu_procs()
    out = []
    for g in wd["gpus"]:
        if not isinstance(g, dict):
            continue
        if g.get("error"):
            out.append({"i": g.get("i"), "error": g["error"]})
            continue
        i = g.get("i")
        out.append({
            "i": i, "slot": g.get("slot"), "temp": g.get("temp"), "margin": g.get("margin"),
            "power": g.get("power"), "limit": g.get("limit"), "util": g.get("util"),
            "vram": g.get("vram"), "vram_total": total_mib, "fan": g.get("fan"),
            "sm": g.get("sm"), "gen": g.get("gen"), "width": g.get("width"),
            "thr": g.get("thr_names") or [], "hist": hist.get(i, {}), "procs": procs.get(i, [])})
    return out


def _jobs():
    def make():
        if not shutil.which("squeue"):
            return None
        r = subprocess.run(["squeue", "-h", "-o", "%i|%j|%T|%M|%b|%r"], capture_output=True, text=True,
                           timeout=5, creationflags=NO_WINDOW)
        if r.returncode:
            return None
        rows = []
        for line in r.stdout.splitlines():
            f = line.split("|")
            if len(f) == 6:
                rows.append({"id": f[0], "name": f[1], "state": f[2], "time": f[3],
                             "gres": f[4] if f[4] != "N/A" else "", "why": f[5]})
        return rows
    rows = _cached("squeue", 4, make)
    if rows is None:
        return None
    return {"running": [r for r in rows if r["state"] == "RUNNING"],
            "pending": [r for r in rows if r["state"] == "PENDING"]}


def _local_model():
    """The model server: loaded, or idle (on demand, 14-10-2026: the gate on 8080 loads it at the first chat request).
    Only the gate's own status route is asked: a probe of any other 8080 route must never wake the model."""
    def make():
        try:
            with urllib.request.urlopen("http://%s:%d/__gate/status" % LOCAL_MODEL, timeout=2) as r:
                st = json.loads(r.read())
            return {"up": bool(st.get("loaded")), "idle": not st.get("loaded") and not st.get("loading")
                    and st.get("unit") == "inactive", "loading": bool(st.get("loading")), "idle_s": st.get("idle_s"),
                    "idle_limit_s": st.get("idle_limit_s")}
        except Exception:
            pass
        try:                                                    # no gate (an older setup): the server itself on 8080
            with socket.create_connection(LOCAL_MODEL, timeout=0.5):
                pass
        except OSError:
            return {"up": False}
        try:
            with urllib.request.urlopen("http://%s:%d/health" % LOCAL_MODEL, timeout=1) as r:
                return {"up": r.status == 200}
        except Exception:
            return {"up": True, "health": False}
    return _cached("model8080", 5, make) or {"up": False}


def _workers():
    try:
        from . import agent as A
        rows = A._children().children(slim=True)
    except Exception:
        return None
    return sum(1 for r in rows if r.get("delegate") and not r.get("cancelled")
               and r.get("status") in ("registered", "running", "stalled"))


def _vram_total_mib():
    gp = (core.HOST.get("gpus") or [{}])[0]
    return int(gp.get("vram_gb", 0) * 1024) or None


def _local_live():
    live = _system()
    wd = _watchdog()
    if wd:
        live["gpus"] = _gpus(wd, _vram_total_mib())
        live["watchdog"] = {k: wd[k] for k in ("alive", "age", "alerts", "last_alert", "kernel_log", "started", "ladder")}
    live["jobs"] = _jobs()
    if shutil.which("squeue") or wd:
        live["model"] = _local_model()
    live["workers"] = _workers()
    return live


# ── other hosts ──────────────────────────────────────────────────────────────

def _tailscale():
    def make():
        exe = shutil.which("tailscale")
        if not exe:
            return None
        r = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=8,
                           creationflags=NO_WINDOW)
        d = json.loads(r.stdout)
        rows = {}
        for p in [d.get("Self") or {}] + list((d.get("Peer") or {}).values()):
            if (p.get("OS") or "").lower() in ("android", "ios") or not p.get("HostName"):
                continue
            seen = p.get("LastSeen") or ""
            t = None
            if seen and not seen.startswith("0001"):
                try:
                    t = calendar.timegm(time.strptime(seen[:19], "%Y-%m-%dT%H:%M:%S"))
                except ValueError:
                    pass
            rows[p["HostName"].lower()] = {"online": bool(p.get("Online")), "seen": t, "os": p.get("OS")}
        return rows
    return _cached("tailscale", 30, make) or {}


def _beats():
    out = {}
    try:
        files = list(BEATS.glob("*.json"))
    except OSError:
        files = []
    for p in files:
        b = _read_json(p)
        if isinstance(b, dict) and b.get("name"):
            out[str(b["name"]).lower()] = b
    return out


def _beat(q, body):
    """POST from tools/machine_agent.py: {name, cpu, ram, disk, uptime, gpus?}. Only known keys are kept."""
    body = body if isinstance(body, dict) else {}
    name = re.sub(r"[^a-z0-9._-]", "", str(body.get("name", "")).lower()).lstrip(".")[:60]
    if not name:
        return {"error": "name required"}
    keep = {k: body[k] for k in ("cpu", "ram", "disk", "uptime", "gpus", "os") if k in body}
    if len(json.dumps(keep)) > MAX_BEAT:
        return {"error": "too large"}
    BEATS.mkdir(parents=True, exist_ok=True)
    rec = dict(keep, name=name, at=time.time())
    atomic.write_text(BEATS / (name + ".json"), json.dumps(rec))
    return {"ok": True}


def _known():
    d = _read_json(KNOWN)
    return {k.lower(): v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}


# ── the answer ───────────────────────────────────────────────────────────────

_pool_box = _live.keep(globals(), "_pool_box", lambda: {"v": None, "t": 0.0, "busy": False})
_fill_box = _live.keep(globals(), "_fill_box", lambda: {"v": None, "t": 0.0, "busy": False})


def _async_box(box, ttl, fetch, on_err):
    """Refresh `box` in one background thread at most every `ttl` seconds; return the value held before launch."""
    with _lock:
        shown = box["v"]
        if box["busy"] or time.time() - box["t"] <= ttl:
            return shown
        box["busy"] = True

    def work():
        try:
            box["v"] = fetch()
        except Exception as e:                                          # noqa: BLE001
            box["v"] = on_err(e, box["v"])
        finally:
            with _lock:
                box["t"], box["busy"] = time.time(), False
    threading.Thread(target=work, daemon=True).start()
    return shown


def _pool():
    """The compute pool (tools/pool/pool.py), refreshed in a background thread every 30 s: a laptop that is off makes each reading wait
    out an ssh timeout, so a page never waits for it. None until the first reading."""
    def fetch():
        import sys
        tp = str(HERE.parent / "tools" / "pool")
        if tp not in sys.path:
            sys.path.insert(0, tp)
        import pool
        return pool.snapshot()
    return _async_box(_pool_box, 30, fetch, lambda e, prev: {"error": str(e)[:200]} if prev is None else prev)


def _laptop_fill():
    """How full the laptop is for agent work (workbench/laptoprun.py room(): live free RAM, CPU, workers). Read in a background thread every 30 s."""
    def fetch():
        lr = _laptoprun()
        r = lr.room(fresh=0)
        keep = ("fill", "slots", "workers", "cap", "per_worker_mb", "cpu", "free_mb", "total_mb", "cores", "claude_mb", "why", "route")
        return dict({k: r[k] for k in keep if k in r}, host=lr.NAME, at=time.time(), switch=lr.switch_on(),
                    inflight=len(lr._inflight()))
    return _async_box(_fill_box, 30, fetch, lambda e, _prev: {"error": str(e)[:160], "at": time.time(), "host": "laptop"})


def _load_quota():
    import importlib.util
    spec = importlib.util.spec_from_file_location("security_quota", HERE.parent / "tools" / "security" / "quota.py")
    q = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(q)
    return q


def _quotas():
    """Each operator's share of the shared resources (security team 18-11). A guest at his door sees only his own rows (guestctx), the owner sees everyone's. Never raises: the card just lacks the block."""
    try:
        import sys
        if str(HERE.parent) not in sys.path:
            sys.path.insert(0, str(HERE.parent))
        import guestcap
        import guestctx
        viewer = guestctx.current()
        rows = guestcap.quota_rows(viewer=viewer)
        try:
            import guestlaptop
            q = _cached("quota-mod", 3600, _load_quota)
            rows += q.card_rows(_cached("quota-status", 15, q.status) or [], guestlaptop.running(), viewer, guestlaptop.running_panes())       # Slurm licenses and the agent unit's cgroup are read at most every 15 s
        except Exception:                                                # noqa: BLE001 - the Claude share stays when the rest cannot be read
            pass
        return rows
    except Exception:                                                    # noqa: BLE001
        return []


FILL_PUBLIC = ("fill", "slots", "workers", "cap", "cpu", "free_mb", "total_mb", "cores", "host", "at", "switch", "inflight")


def _guest_fill(fill):
    """The laptop's fill as a guest sees it: the numbers, never the text. `why` and `error` carry the tail of an ssh or PowerShell answer (the tailnet address, the key's path, a Windows
    profile folder) that tells a guest where the owner's laptop and its login are (red-team walk of the laptop side, 18-11)."""
    try:
        import guestctx
        if not fill or not guestctx.current():
            return fill
    except Exception:                                                    # noqa: BLE001
        return fill
    out = {k: v for k, v in fill.items() if k in FILL_PUBLIC}
    if fill.get("error"):
        out["error"] = "no reading"
    return out


def _state(q):
    now = time.time()
    me = str(core.HOST.get("name") or socket.gethostname()).lower()
    ts, beats, known = _tailscale(), _beats(), _known()
    names = [me] + sorted((set(ts) | set(beats) | set(known)) - {me})
    hosts = []
    for n in names:
        k, t, b = known.get(n, {}), ts.get(n, {}), beats.get(n)
        h = {"name": n, "label": k.get("label") or n, "note": k.get("note", ""), "self": n == me,
             "os": t.get("os") or (b or {}).get("os") or ("Linux" if n == me else ""), "seen": t.get("seen")}
        b_at = _num(b.get("at")) if isinstance(b, dict) else None
        if n == me:
            h.update(state="live", live=_local_live(), seen=now)
        elif b and b_at is not None and now - b_at < BEAT_FRESH_S:
            h.update(state="live", live={k2: b[k2] for k2 in ("cpu", "ram", "disk", "uptime", "gpus") if k2 in b},
                     seen=b_at)
        else:
            seen = max([x for x in (_num(t.get("seen")), b_at) if x] or [0]) or None
            h.update(state="up" if t.get("online") else "offline", seen=seen,
                     live=({k2: b[k2] for k2 in ("cpu", "ram", "disk", "uptime", "gpus") if k2 in b} if b else None),
                     stale=bool(b))
        hosts.append(h)
    return {"now": now, "hosts": hosts, "hist_s": HIST_S, "pool": _pool(), "laptop_fill": _guest_fill(_with_cockpit(_laptop_fill())), "quotas": _quotas()}


def _laptoprun():
    import sys
    if str(HERE.parent) not in sys.path:
        sys.path.insert(0, str(HERE.parent))
    import laptoprun
    return laptoprun


def _with_cockpit(fill):
    """The fill reading with the cockpit state read now (a file, not ssh): the chip shows a click at once, not 30 s later."""
    if not fill:
        return fill
    try:
        lr = _laptoprun()
        on, _ = lr.cockpit()
        return dict(fill, cockpit=on, switch=lr.switch_on())
    except Exception:                                                    # noqa: BLE001
        return fill


def _cockpit(q, body):
    """POST {mode: on|off|auto}: the laptop is the owner's cockpit (no background work there) or a worker host again (laptoprun.cockpit). The owner only."""
    try:
        import guestctx
        if guestctx.current():
            return {"error": "not yours"}
    except Exception:                                                    # noqa: BLE001
        pass
    mode = str((body if isinstance(body, dict) else {}).get("mode") or "")
    if mode not in ("on", "off", "auto"):
        return {"error": "mode must be on, off or auto"}
    lr = _laptoprun()
    on, why = lr.set_cockpit(mode)
    return {"cockpit": on, "switch": lr.switch_on(), "why": why}


ROUTES = {"/api/machines/state": _state, "/api/machines/beat": _beat, "/api/machines/cockpit": _cockpit}
