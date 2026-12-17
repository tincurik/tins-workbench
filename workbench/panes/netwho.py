"""Who uses the network now, by cgroup ("i cant see whats using the net on the agent pill").

NOT A PANE. cpuwho.who() calls rates() and puts each unit's bytes a second next to its CPU, so a working agent's row reads its upload and
download, and what belongs to no agent comes as lines of its own ("autosync ↑96 Mb/s", "The owner's Chrome ↓4 Mb/s").

Where the numbers come from: the kernel, not a packet reader. One nftables table (`inet wb_netwho`, counters only, policy accept, nothing
dropped or marked) holds four dynamic sets keyed by the cgroup of the packet's socket, each element with its own byte counter:

    wup / wdown    packets out of / into the Wi-Fi interface (the default route's), by cgroup      (the link the owner's stream shares)
    tup / tdown    the same on tailscale0 (what rides Tailscale, before it is encrypted onto the Wi-Fi or the cable)

A rule per cgroup depth (2..6) adds the packet to the set under its ancestor at that depth, so a system service (depth 2), a login session
or Slurm job (3), a user service and an agent's scope (5) each get their own element without a rule per unit and without a rule to
delete when one dies; an element nobody touches for TTL expires by itself. `update` refreshes the expiry. The cost is a hash update per
packet in the kernel (a few hundred ns); the server reads the counters from the kernel by netwho_dump.py (netlink, 21 ms) every 8 s, nothing
runs per packet in userspace. The kernel's `socket cgroupv2` matches the socket's cgroup at creation, so a socket a process opened before
it moved still counts where it began.

The reading is a step between two counter reads (bytes a second). cpuwho.units() names the units; netwho reports only paths that are
one (the ancestors a rule also fills, `user.slice` and `wbagents.slice`, are not). What the link carries beyond them (the router's ARP,
Tailscale's own encrypted packets are `tailscaled`'s and so named) is "not a program here" in the totals.

The table is installed on first use with `sudo -n nft` (the way tools/streamguard.py does) and stays: counters only, nothing to lift.
`python -m panes.netwho [off]` from workbench/ (a reading, or removes the table). Tests: test/test_netwho.py.
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import _live

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TABLE = "wb_netwho"
DUMP = Path(__file__).with_name("netwho_dump.py")
CG = Path("/sys/fs/cgroup")
TAIL = "tailscale0"
LEVELS = (2, 3, 4, 5, 6)
TTL = "10m"                 # an element nobody sent a packet for in this long goes; the next packet makes it again, counter from 0
SET_SIZE = 2048
MIN_GAP_S = 1.0             # two reads closer than this are one: the wires cache is 8 s, a second pane's call must not make a noise rate
STALE_S = 120               # an older reading is no base for a rate
FLOOR = 64 * 1024           # B/s, up + down: a unit under this does not appear (a keep-alive, a metrics ping); 0.5 Mb/s, my call
SETS = ("wup", "wdown", "tup", "tdown")

_LAST = _live.keep(globals(), "_LAST", dict)      # {"t": when, "c": {set: {path: bytes}}, "link": {iface: (rx, tx)}, "rates": {...}}
_LOCK = _live.keep(globals(), "_LOCK", threading.Lock)


def _run(argv, timeout=10, inp=None):
    try:
        r = subprocess.run(argv, input=inp, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return 255, str(e)


def default_iface(route="/proc/net/route"):
    """The default route's interface: the link every agent's internet goes over."""
    try:
        for line in Path(route).read_text().splitlines()[1:]:
            c = line.split()
            if len(c) > 7 and c[1] == "00000000" and int(c[7], 16) == 0:
                return c[0]
    except (OSError, ValueError):
        pass
    return None


def ruleset(iface, table=TABLE, tail=TAIL, ttl=TTL):
    """The nft script that (re)creates the table: counters per socket cgroup, for packets on `iface` and on `tail`."""
    def sets(names):
        return [f"    set {n} {{ typeof socket cgroupv2 level 2; flags dynamic,timeout; timeout {ttl}; size {SET_SIZE}; counter; }}" for n in names]

    def rules(match, name):
        return [f'        {match} update @{name} {{ socket cgroupv2 level {lv} timeout {ttl} counter }}' for lv in LEVELS]
    return "\n".join([
        f"table inet {table} {{", "}", f"delete table inet {table}", f"table inet {table} {{",
        *sets(SETS),
        "    chain out {", "        type filter hook output priority 0; policy accept;",
        *rules(f'oifname "{iface}"', "wup"), *rules(f'oifname "{tail}"', "tup"), "    }",
        "    chain in {", "        type filter hook input priority 0; policy accept;",
        *rules(f'iifname "{iface}"', "wdown"), *rules(f'iifname "{tail}"', "tdown"), "    }",
        "}", ""])


def install(iface, run=_run, table=TABLE, tail=TAIL):
    """(ok, why). Creates the table, replacing one that counts another interface."""
    rc, out = run(["sudo", "-n", "nft", "-f", "-"], 10, ruleset(iface, table, tail))
    return rc == 0, out.strip()[-200:]


def remove(run=_run, table=TABLE):
    rc, out = run(["sudo", "-n", "nft", "delete", "table", "inet", table], 10)
    return rc == 0 or "No such file" in out, out.strip()[-200:]


def installed_iface(run=_run, table=TABLE):
    """The interface the table counts (read off its output chain), or None when there is no table. Listing a chain resolves no cgroup path."""
    rc, text = run(["sudo", "-n", "nft", "-j", "list", "chain", "inet", table, "out"], 10)
    if rc != 0:
        return None
    try:
        for it in json.loads(text)["nftables"]:
            for x in (it.get("rule") or {}).get("expr") or []:
                m = x.get("match") or {}
                if (m.get("left") or {}).get("meta", {}).get("key") == "oifname" and m.get("right") != TAIL:
                    return m.get("right")
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def read_counters(run=_run, table=TABLE):
    """{set: {cgroup id: bytes}} now, or None: no table, no sudo. Read from the kernel by netwho_dump.py (21 ms): `nft -j list` resolves a path
    per element by walking the cgroup tree, 1.2 s of system time for the same elements."""
    rc, text = run(["sudo", "-n", "/usr/bin/python3", str(DUMP), table, *SETS], 10)
    try: d = json.loads(text)
    except ValueError: return None
    if rc != 0 or not isinstance(d, dict) or "error" in d: return None
    try: return {s: {int(k): v for k, v in (d.get(s) if isinstance(d.get(s), dict) else {}).items()} for s in SETS}
    except (ValueError, TypeError): return None


def inodes(paths, root=None):
    """{cgroup id: path} for the unit paths that exist now: a cgroup's id is its directory's inode number."""
    root = root or CG
    out = {}
    for p in paths:
        try:
            out[os.stat(root / p).st_ino] = p
        except OSError:
            pass
    return out


def _link(path="/proc/net/dev"):
    """{iface: (received, sent)} bytes since boot."""
    out = {}
    try:
        for line in Path(path).read_text().splitlines()[2:]:
            name, _, rest = line.partition(":")
            c = rest.split()
            if len(c) > 8:
                out[name.strip()] = (int(c[0]), int(c[8]))
    except (OSError, ValueError):
        pass
    return out


def sample(now=None, iface=None, read=None, link=None, units=(), ids=None, installer=None, checker=None):
    """{"iface", "link": {"up", "down", "cable_up", "cable_down", "ts_up", "ts_down"}, "units": {unit path: {"u", "d", "tu", "td"}}} in bytes a
    second since the last sample, or None when there is nothing to step from yet (the first reading, or the table was just made).
    `units` are the cgroup paths that are units (cpuwho.units()); the kernel's ancestors (`wbagents.slice`) are not. The keyword
    arguments are the tests' hands."""
    now = time.time() if now is None else now
    iface = iface or default_iface()
    if not iface:
        return None
    with _LOCK:
        if _LAST.get("t") and _LAST.get("iface") == iface and now - _LAST["t"] < MIN_GAP_S:
            return _LAST.get("rates")                       # a second pane asked within the same second
        if _LAST.get("iface") != iface:                     # first read of this process, or the default route moved: is the table the right one?
            if (checker or installed_iface)() != iface:
                (installer or install)(iface)
                _LAST.clear()
                _LAST["iface"] = iface
                return None
        cur = (read or read_counters)()
        lk = (link or _link)()
        prev = dict(_LAST) if _LAST.get("c") is not None and now - _LAST.get("t", 0) < STALE_S else None
        _LAST.clear()
        if cur is None:                                     # no table: made again next time
            return None
        _LAST.update(t=now, iface=iface, c=cur, link=lk)
        if not prev:
            return None
        span = max(now - prev["t"], .1)
        by_id = (ids or inodes)(units)
        keys = {"wup": "u", "wdown": "d", "tup": "tu", "tdown": "td"}
        per = {}
        for s, k in keys.items():
            for i, b in cur[s].items():
                p = by_id.get(i)
                if p is None:
                    continue
                # An element missing from the last read was made after it (an idle one expires after TTL), so all its bytes are this step's: a
                # short push between two reads is not lost. One that is lower than before expired and began again: its bytes are the step too.
                before = prev["c"][s].get(i, 0)
                step_b = b - before if b >= before else b
                if step_b > 0:
                    per.setdefault(p, {"u": 0, "d": 0, "tu": 0, "td": 0})[k] = round(step_b / span)

        def step(name, i):
            a, b = prev["link"].get(name), lk.get(name)
            return round(max(0, b[i] - a[i]) / span) if a and b else 0
        out = {"iface": iface, "units": per,
               "link": {"up": step(iface, 1), "down": step(iface, 0), "cable_up": step("eno1", 1), "cable_down": step("eno1", 0),
                        "ts_up": step(TAIL, 1), "ts_down": step(TAIL, 0)}}
        _LAST["rates"] = out
        return out


def rates(units):
    """cpuwho's hand: sample() for the given unit paths, or None (no sudo, no nft, first reading)."""
    try:
        return sample(units=units)
    except Exception as e:      # noqa: BLE001 - the pill without its network numbers beats no pill
        print(f"netwho: {e}", file=sys.stderr)
        return None


def main(argv):
    if argv[:1] == ["off"]:
        print(remove())
    else:
        iface = default_iface()
        if not iface:
            print("no default route")
            return 1
        from . import cpuwho
        us = set(cpuwho.units())
        sample(iface=iface, units=us)
        time.sleep(3)
        print(json.dumps(sample(iface=iface, units=us), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
