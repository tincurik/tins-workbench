"""Who uses the CPU and the GPUs now, by agent ("I can't see what is using my cpu like this your the pill is completely useless").

NOT A PANE. headbar.wires_for() calls who() and the Agents pill (static/wires.js) puts the numbers next to each working agent;
what belongs to no agent comes as lines of its own ("server 136%"), so the top of the machine is always explained.

Where the numbers come from: systemd's cgroups, not a process walk. Every Workbench agent runs in its own scope
(user@.service/wbagents.slice/fleet-agent-<key>-<id>.scope), and everything it starts stays in that scope, a background job or a
`nohup ... &` whose parent died included. A Slurm job is system.slice/*slurmstepd.scope/job_<id>; a laptop worker's command over ssh
is a login session (user-<uid>.slice/session-<n>.scope) whose processes carry SSH_CONNECTION and, from a worker started after 19-11,
LC_WB_RUN=<run> (laptoprun.py run.cmd; sshd accepts LC_*). A unit's cpu.stat usage_usec counts the CPU of everything that ever ran in
it, so a short ffmpeg between two reads is not lost. The rate is that counter's step between two reads: percent of one thread, as top.

    unit                                   goes to
    fleet-agent-<key>-*.scope              that agent (its row in the pill; workers in wbagents.slice, the owner's panes in wbfront.slice);
                                           not in this tree: a line with the agent's name
    job_<id> (Slurm)                       the agent whose run card names the job, else the one whose session submitted it
                                           (gpuq's record), else a line "Slurm job <id> <name>"
    session-<n>.scope from the laptop      the laptop run its LC_WB_RUN names, else the one laptop run running, else the one
                                           agent all running laptop runs belong to, else a line "laptop over ssh"
    fleet-moved-<key>-*.scope              that agent (agentbox swept its host out of the server's box); key "job": the agent its
                                           processes' WB_AGENT_KEY names, else a line "detached job"
    fleet-workbench.service                a line "server"
    wb-testcopy-<name>.service             a line "test copy <name>"
    anything else                          the agent its processes' WB_AGENT_KEY names, else a line by its unit name

GPU: nvidia-smi's compute apps, each pid's memory put on the unit its cgroup names (GB). Tests: test/test_cpuwho.py.
"""
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from . import _live

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
CG = Path("/sys/fs/cgroup")
RESAMPLE_S = 120          # an older reading is no base for a rate: read twice, this far apart
GAP_S = .5
LINE_MIN = 5.0            # % of one thread: a unit under this that is no agent's goes into "the rest"
LINES = 6                 # the other lines shown by name; the rest sum into one
LAPTOP_IPS = ()

_LAST = _live.keep(globals(), "_LAST", dict)          # {"t": when, "use": {unit: usec}}
_LOCK = _live.keep(globals(), "_LOCK", threading.Lock)

AGENT = re.compile(r"fleet-agent-(.+)-[0-9a-f]{12}\.scope$")
MOVED = re.compile(r"fleet-moved-(.+)-\d+-[0-9a-f]{6}\.scope$")      # panes/agentbox.py `_move`: <key>-<host pid>-<6 hex>; key "job" = a detached job
JOB = re.compile(r"job_(\d+)$")
SESSION = re.compile(r"session-\d+\.scope$")


def _usec(d):
    try:
        for line in (d / "cpu.stat").read_text().splitlines():
            if line.startswith("usage_usec "):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def units(root=CG, read=_usec):
    """{unit path relative to the cgroup root: CPU microseconds (or what `read(dir)` gives: panes/lagview.py reads memory with it)}. A slice is walked into, and so are a service that holds slices
    (user@1000.service) and the scope that holds Slurm's jobs; any other scope, service or job is one unit, all its processes in it."""
    out = {}

    def walk(d, depth):
        try:        # scandir's entry type, not a stat per entry: Path.is_dir stat'ed all 23,830 files of the server's tree, ~100 ms a walk (02-12)
            with os.scandir(d) as it:
                subs = [d / e.name for e in it if e.is_dir()]
        except OSError:
            return
        names = [x.name for x in subs]
        into = d == root or d.name.endswith(".slice") or any(n.endswith(".slice") or n.startswith("job_") for n in names)
        if not into or depth > 8:
            u = read(d)
            if u is not None:
                out[str(d.relative_to(root))] = u
            return
        for x in subs:
            walk(x, depth + 1)
    walk(root, 0)
    return out


def rates(read=units, now=None, wait=time.sleep):
    """{unit: % of one thread} over the time since the last read; a first or stale read waits GAP_S for a second one.
    `wait` may return the seconds it took, when it did something in them that ran over."""
    now = time.time() if now is None else now
    cur = read()
    with _LOCK:
        last, t0 = _LAST.get("use"), _LAST.get("t", 0)
    if not last or now - t0 > RESAMPLE_S:
        last, t0 = cur, now
        took = wait(GAP_S) or GAP_S
        now, cur = now + took, read()
    with _LOCK:
        _LAST.update(t=now, use=cur)
    span = max(now - t0, .1)
    return {u: round((v - last[u]) / 1e4 / span, 1) for u, v in cur.items() if u in last and v >= last[u]}


def label(unit):
    """What a unit is: {kind, id, name}. kind: agent, job, session, server, testcopy, moved, other."""
    leaf = unit.rsplit("/", 1)[-1]
    m = AGENT.search(leaf) or MOVED.search(leaf)
    if m and m.group(1) != "job" and ("/wbagents.slice/" in unit or "/wbfront.slice/" in unit):     # workers, and the owner's own panes (agentbox front)
        return {"kind": "agent", "id": m.group(1), "name": m.group(1)}
    if m:
        return {"kind": "moved", "id": leaf, "name": "detached job"}     # started in the server's box, its parent gone, swept into a scope
    m = JOB.match(leaf)
    if m:
        return {"kind": "job", "id": m.group(1), "name": "Slurm job " + m.group(1)}
    if SESSION.match(leaf):
        return {"kind": "session", "id": leaf, "name": "login session"}
    if leaf == "fleet-workbench.service":
        return {"kind": "server", "id": leaf, "name": "server"}
    if leaf.startswith("wb-testcopy-") and leaf.endswith(".service"):
        return {"kind": "testcopy", "id": leaf, "name": "test copy " + leaf[len("wb-testcopy-"):-len(".service")]}
    try: name = leaf.encode().decode("unicode_escape") if "\\x" in leaf else leaf
    except UnicodeDecodeError: name = leaf
    name = re.sub(r"\.(service|scope)$", "", name)
    name = re.sub(r"^app-(gnome-)?", "", name)
    name = re.sub(r"-\d+$", "", name)
    name = re.sub(r"^fleet-agent-", "agent ", name)
    name = re.sub(r"^(fleet|com\.google|org\.gnome)[-.]", "", name)
    if name.startswith("Shell@") or name == "gnome-shell":
        name = "desktop (gnome-shell)"
    return {"kind": "other", "id": leaf, "name": name or leaf}


def _procs(unit, root=CG):
    try:
        return [int(x) for x in (root / unit / "cgroup.procs").read_text().split()]
    except (OSError, ValueError):
        return []


def _env(pid, names):
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    out = {}
    for part in raw.split(b"\0"):
        k, _, v = part.partition(b"=")
        k = k.decode("utf-8", "replace")
        if k in names:
            out[k] = v.decode("utf-8", "replace")
    return out


def _busiest(pids):
    """The name of the process in the unit with the most CPU time per second of its life: what the line is mostly doing."""
    best, name = -1.0, ""
    tick = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    try:
        boot = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError):
        boot = 0
    for pid in pids[:200]:
        try:
            st = Path(f"/proc/{pid}/stat").read_text()
            comm, rest = st[st.index("(") + 1:st.rindex(")")], st[st.rindex(")") + 2:].split()
            cpu, age = (int(rest[11]) + int(rest[12])) / tick, boot - int(rest[19]) / tick
            rate = cpu / max(age, 1)
            if comm == "python" or comm.startswith("python3"):
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                script = next((a.decode("utf-8", "replace") for a in argv[1:] if a.endswith(b".py")), "")
                comm = Path(script).name if script else comm
        except (OSError, ValueError, IndexError):
            continue
        if rate > best:
            best, name = rate, comm
    return name


def owner_of(unit, root=CG):
    """The agent whose CLI started what runs in this unit: WB_AGENT_KEY, which every Workbench agent CLI carries and its children inherit."""
    for pid in _procs(unit, root)[:50]:
        key = _env(pid, ("WB_AGENT_KEY",)).get("WB_AGENT_KEY")
        if key:
            return key
    return ""


def session_of(unit, root=CG):
    """A login session: the laptop run it names (LC_WB_RUN / WB_LAPTOP_RUN), whether it came from the laptop, what it runs."""
    pids = _procs(unit, root)
    run, laptop = "", False
    for pid in pids[:50]:
        e = _env(pid, ("LC_WB_RUN", "WB_LAPTOP_RUN", "SSH_CONNECTION"))
        run = run or e.get("LC_WB_RUN") or e.get("WB_LAPTOP_RUN") or ""
        ip = (e.get("SSH_CONNECTION") or "").split(" ")[0]
        laptop = laptop or ip in LAPTOP_IPS
    return {"run": run, "laptop": laptop, "what": _busiest(pids)}


def gpu_by_pid(run=subprocess.run):
    """{pid: GB} of every process on a card now; {} with no nvidia-smi."""
    try:
        r = run(["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"], capture_output=True, text=True,
                timeout=5, creationflags=NO_WINDOW)
    except Exception:              # noqa: BLE001 - no card, no driver, or a scratch server's guard: the CPU numbers still stand
        return {}
    out = {}
    for line in (r.stdout or "").splitlines():
        try:
            pid, mib = (int(x.strip()) for x in line.split(","))
        except ValueError:
            continue
        out[pid] = out.get(pid, 0) + mib / 1024
    return out


def unit_of(pid):
    try:
        return Path(f"/proc/{pid}/cgroup").read_text().strip().split("::", 1)[-1].lstrip("/")
    except OSError:
        return None


def _gpu_units(by_pid, known):
    """{unit: GB}: a pid's cgroup may sit below a unit (a Slurm job's step): it goes to the unit that holds it."""
    out = {}
    for pid, gb in by_pid.items():
        cg = unit_of(pid)
        if not cg:
            continue
        u = next((k for k in known if cg == k or cg.startswith(k + "/")), None)
        if u:
            out[u] = out.get(u, 0) + gb
    return out


def _walk(n, out):
    out.append(n)
    for k in n.get("kids") or []:
        _walk(k, out)
    return out


def gpuq_sid(job):
    try:
        import json
        return json.loads((_home() / ".local/state/gpuq/jobs" / f"{job}.json").read_text()).get("sid") or ""
    except (OSError, ValueError, AttributeError):
        return ""


def mine(unit):
    """The owner's own apps (his Chrome, Discord, the desktop): a desktop app's scope or a unit of his session. Agents and our services are not."""
    return "/app.slice/app-" in unit or "/session.slice/" in unit


def attribute(top, cpu, gpu, session=session_of, sid_of=gpuq_sid, names=None, what=lambda u: _busiest(_procs(u)), owner=owner_of, net=None):
    """The tree's agents and this reading -> {"agents": {key: {c, g}}, "other": [{name, c, g, what}], "total": c}.
    `cpu` {unit: %}, `gpu` {unit: GB}; `names` {agent key: its name} for an agent this tree does not hold. `net` {unit: {u, d, tu, td}}
    bytes a second (panes/netwho.py): up and down on the Wi-Fi, up and down inside Tailscale. A unit under netwho.FLOOR is no use worth a row;
    a row and a line then also carry nu, nd, tu, td (only when there is some), and an idle agent's row can exist for them alone."""
    nodes = [n for n in _walk(top, []) if n.get("key") and n.get("kind") not in ("process", "family", "group")]
    keys = {n["key"] for n in nodes}
    by_job, by_sid, laptops = {}, {}, {}
    for n in nodes:
        if n.get("sid"):
            by_sid[n["sid"]] = n["key"]
        for r in n.get("runs") or []:
            if r.get("job"):
                by_job[str(r["job"])] = n["key"]
            if str(r.get("run") or "").startswith("laptop-") and r.get("state") in ("running", "reporting"):
                laptops[r["run"]] = n["key"]
    agents, other = {}, {}
    from . import netwho
    net = {u: v for u, v in (net or {}).items() if v["u"] + v["d"] >= netwho.FLOOR or v["tu"] + v["td"] >= netwho.FLOOR}

    def put(key, c, g, n=None):
        a = agents.setdefault(key, {"c": 0.0, "g": 0.0})
        a["c"] += c
        a["g"] += g
        for k, v in ((k, v) for k, v in (n or {}).items() if v):
            a["n" + k if k in "ud" else k] = a.get("n" + k if k in "ud" else k, 0) + v

    def line(name, c, g, what="", n=None):
        o = other.setdefault(name, {"name": name, "c": 0.0, "g": 0.0, "what": what})
        o["c"] += c
        o["g"] += g
        for k, v in ((k, v) for k, v in (n or {}).items() if v):
            o["n" + k if k in "ud" else k] = o.get("n" + k if k in "ud" else k, 0) + v
    for u in set(cpu) | set(gpu) | set(net):
        c, g, n = cpu.get(u, 0.0), gpu.get(u, 0.0), net.get(u)
        if c < .5 and g <= 0 and not n:
            continue
        L = label(u)
        if L["kind"] == "agent":
            if L["id"] in keys:
                put(L["id"], c, g, n)
            else:
                line((names or {}).get(L["id"]) or ("agent " + L["id"]), c, g, "", n)
        elif L["kind"] == "job":
            key = by_job.get(L["id"]) or by_sid.get(sid_of(L["id"]) or "-")
            if key:
                put(key, c, g, n)
            else:
                line(L["name"], c, g, "", n)
        elif L["kind"] == "session":
            s = session(u)
            # the run it names; else the one laptop run running; else the one agent all the running laptop runs belong to
            heads = set(laptops.values())
            run = s["run"] if s["run"] in laptops else (next(iter(laptops)) if s["laptop"] and len(laptops) == 1 else
                                                         (next(iter(heads)) if s["laptop"] and len(heads) == 1 else ""))
            if run:
                put(run, c, g, n)
            else:
                line("laptop over ssh" if s["laptop"] else "login session", c, g, s["what"], n)
        elif L["kind"] in ("moved", "other") and (c >= 1 or n) and (own := owner(u)) in keys:
            put(own, c, g, n)              # a detached job or a unit of its own that an agent here started
        else:
            name = "The owner's " + {"google-chrome": "Chrome", "desktop (gnome-shell)": "desktop"}.get(L["name"], L["name"]) if L["kind"] == "other" and mine(u) else L["name"]
            line(name, c, g, what(u) if L["kind"] != "server" and c >= LINE_MIN else "", n)

    def nbytes(o):
        return o.get("nu", 0) + o.get("nd", 0) + o.get("tu", 0) + o.get("td", 0)
    big = sorted((o for o in other.values() if o["c"] >= LINE_MIN or o["g"] >= .1 or nbytes(o) >= netwho.FLOOR), key=lambda o: (-o["c"], -o["g"], -nbytes(o)))
    loud = sorted((o for o in big if nbytes(o) >= netwho.FLOOR), key=lambda o: -nbytes(o))[:LINES]       # a line that is quiet on the CPU but loud on the net stays
    keep = [o for o in big if o in big[:LINES] or o in loud]
    rest = [o for o in other.values() if o not in keep]
    out = [{**o, "c": round(o["c"]), "g": round(o["g"], 1), **{k: round(v) for k, v in o.items() if k in ("nu", "nd", "tu", "td")}} for o in keep]
    left = sum(o["c"] for o in rest)
    if left >= LINE_MIN:
        out.append({"name": "the rest", "c": round(left), "g": round(sum(o["g"] for o in rest), 1), "what": f"{len(rest)} small"})
    return {"agents": {k: {"c": round(v["c"]), "g": round(v["g"], 1), **{n: round(x) for n, x in v.items() if n in ("nu", "nd", "tu", "td")}} for k, v in agents.items()},
            "other": out, "total": round(sum(cpu.values()))}


def _home():
    """The account's own home: a test copy runs with a fake $HOME, and the names it shows are the real agents'."""
    try:
        import pwd
        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        return Path.home()


def _names(keys):
    """{agent key: its name}: from this server's sessions, else the agent's meta file (another server's agent, a test copy's view)."""
    out = {}
    try:
        from . import agent
        out = {k: (getattr(s, "name", "") or getattr(s, "title", "")) for k, s in list(agent._SESSIONS.items()) if k in keys}
    except Exception:              # noqa: BLE001 - a name is a nicety
        pass
    import json
    for k in keys:
        if not out.get(k):
            try:
                out[k] = json.loads((_home() / ".claude/workbench-agent" / f"{k}.meta.json").read_text()).get("name") or ""
            except (OSError, ValueError, AttributeError):
                pass
    return {k: v for k, v in out.items() if v}


def who(top):
    """The whole reading for one tree. Only on Linux with cgroup v2; elsewhere None (the pill then shows no numbers)."""
    if not (CG / "cgroup.controllers").exists():
        return None
    cards = []

    def wait(s):                # a stale read waits anyway: nvidia-smi (30-50 ms) runs in that time, not after it
        t = time.monotonic()
        cards.append(gpu_by_pid())
        time.sleep(max(0, s - (time.monotonic() - t)))
        return time.monotonic() - t
    cpu = rates(wait=wait)
    gpu = _gpu_units(cards[0] if cards else gpu_by_pid(), list(cpu))
    keys = {label(u)["id"] for u in cpu if label(u)["kind"] == "agent"}
    from . import netwho
    nr = netwho.rates(cpu)
    out = attribute(top, cpu, gpu, names=_names(keys), net=nr["units"] if nr else None)
    if nr:
        # what the link carries against what the units account for: the rest is no program here (the router's chatter, Tailscale's own packets are tailscaled's)
        up = sum(v["u"] for v in nr["units"].values())
        down = sum(v["d"] for v in nr["units"].values())
        out["net"] = {"iface": nr["iface"], **nr["link"], "units_up": up, "units_down": down}
    return out
