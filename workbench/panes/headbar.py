"""The numbers behind the top bar and the agents' wires ("okay its all decided now build the whole thing").

NOT A PANE. ROUTES and no PANE, so the shell mounts the routes and puts nothing in the nav (PANE_CONTRACT.md).

  /api/head/now      the machine this second: threads busy, CPU heat, each card's watts and memory, RAM, the burn, the
                     internet line's down and up rate and, while it is busy, the processes pulling (net_read)
  /api/head/hours    the 6 hours behind the bar, five-minute lanes, the panel the burn opens
  /api/head/wires    one pane's tree in the wires' units: what each run holds, tokens per agent, predicted totals, and who
                     uses the CPU and GPUs now: per agent, what belongs to none as lines of its own (cpuwho.py)
  /api/head/thumb    a picture of the report a sign-off row names, cached by file and mtime
  /api/head/pic      the finished picture a ledger row's `pic` names (pic_for), kept by the browser for good

All of it is read from what the machine already writes; nothing here starts a job or spends a token. Slow reads (a
transcript, the worker history, a report's screenshot) run on one background thread each, so a poll answers from
memory at once: a young answer simply lacks a number the next poll has.

Tokens come per message from Claude's own transcripts, not the pane's `result` lines, which arrive at a turn's end
(blind review, 04-11: one pane read 11M when it had used 68.6M). The burn scales the token ledger's shape to what the
weekly meter actually moved, because the meter itself moves in steps too coarse to draw.
"""
import contextlib
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import core
from . import _live, delegate_eta, machines
from ._procs import owned_descendants

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BIN = 300
N = 72                      # six hours of five-minute bins
BURN_NOW_BINS = 3           # "now" is the mean of the last 15 minutes: one bin is too jumpy to read (my call, 04-11)
TAIL = 512 * 1024           # the ledger and the meter samples grow about 150 KB a day: this covers the window many times over
PRIOR_S = 1800
WANT_S = 180                # a pane nobody has asked about for this long stops being read
TICK_S = 10
SID_RETRY_S = 600           # a session with no transcript yet: asked again this often
HIST_S = 300
THUMB_RETRY_S = 3600
THUMB_WIDTH = 296
# $ per Mtok by token kind (fresh input, 5 min write, 1 h write, read, output): only the ratios matter, the meter sets the scale
PRICE = {"opus": (5, 6.25, 10, .5, 25), "sonnet": (3, 3.75, 6, .3, 15), "haiku": (1, 1.25, 2, .1, 5), "fable": (5, 6.25, 10, .5, 25)}
TOKEN_KINDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")

_WANT = _live.keep(globals(), "_WANT", dict)            # pane key -> when it was last asked about
_PANES = _live.keep(globals(), "_PANES", dict)          # pane key -> {off, sids}
_SID_DIRS = _live.keep(globals(), "_SID_DIRS", dict)    # session id -> (its project folder or "", when asked)
_FILES = _live.keep(globals(), "_FILES", dict)          # transcript path -> {off, seen: {message id: (t, tokens)}}
_HIST = _live.keep(globals(), "_HIST", dict)            # {t, done, usd_s}
_WAKE = _live.keep(globals(), "_WAKE", threading.Event)
_CACHE = _live.keep(globals(), "_CACHE", dict)
_CPU = _live.keep(globals(), "_CPU", dict)              # the last whole-machine CPU reading
_PROC = _live.keep(globals(), "_PROC", dict)            # (pid, started) -> (cpu seconds, at)
_NET = _live.keep(globals(), "_NET", dict)              # the last interface counters, the busiest five minutes per bin, the last socket sample
_THUMBS = _live.keep(globals(), "_THUMBS", dict)        # key -> {"state": "queued"|"failed", "at": t, ...}
_THUMB_WAKE = _live.keep(globals(), "_THUMB_WAKE", threading.Event)
_LOGS = _live.keep(globals(), "_LOGS", dict)            # log path -> {ino, start, end, last, rows}: what _rows parsed of it


def _home():
    return Path.home()


CACHE_MAX = 256


def _cached(name, ttl, make):
    hit = _CACHE.get(name)
    now = time.time()
    if hit and now - hit[0] < ttl:
        return hit[1]
    value = make()
    _CACHE[name] = (now, value)
    while len(_CACHE) > CACHE_MAX:                  # distinct keys (a wires root per pane) must not pile up for the server's life
        _CACHE.pop(next(iter(_CACHE)), None)
    return value


GUARD = 64                  # bytes before the last read end that must still be there for a log to count as only appended to


def _rows(path, size=TAIL):
    """The JSON object rows of the whole lines in the last `size` bytes of a log, parsed once: a later call parses only the lines
    appended since (the burn parsed 4.5 MB of logs a minute, 44 ms of CPU, 01-12). Another inode, a shorter file, other bytes before
    the old end, or a kept part grown past twice `size` read the tail anew. A line not ended yet waits for its newline. The rows are
    shared: read them, never change them."""
    key = str(path)
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            hit = _LOGS.get(key)
            if hit and hit["ino"] == st.st_ino and hit["end"] <= st.st_size and st.st_size - hit["start"] <= 2 * size:
                fh.seek(hit["end"] - len(hit["last"]))
                raw = fh.read()
                if not raw.startswith(hit["last"]):
                    hit = None
            else:
                hit = None
            if hit:
                start, rows, pos, raw = hit["start"], hit["rows"], hit["end"], raw[len(hit["last"]):]
            else:
                start = max(0, st.st_size - size)
                fh.seek(start)
                raw = fh.read()
                if start:                               # the first line is cut short
                    cut = raw.find(b"\n") + 1 or len(raw)
                    start, raw = start + cut, raw[cut:]
                rows, pos = [], start
    except OSError:
        _LOGS.pop(key, None)
        return []
    done = raw.rfind(b"\n") + 1
    if done:
        rows = rows + _loads(raw[:done].decode("utf-8", "replace").splitlines())
    last = ((hit["last"] if hit else b"") + raw[:done])[-GUARD:]
    _LOGS[key] = {"ino": st.st_ino, "start": start, "end": pos + done, "last": last, "rows": rows}
    return rows


# ---- the burn ----------------------------------------------------------------------------------------------------

def _weight(r):
    p = next((v for k, v in PRICE.items() if k in str(r["mo"]).lower()), PRICE["sonnet"])
    return (r["i"] * p[0] + r["w5"] * p[1] + r["w1"] * p[2] + r["r"] * p[3] + r["o"] * p[4]) / 1e6


def _call_rows(frm, to):
    """The live record of every billed call (meterwatch/otlp_sink.py): the ledger behind it is only rewritten by a
    scan, an hour or more late, and would read the last hour as zero. Streaming repeats an id; the last one counts."""
    base = delegate_eta.STATE / "meterwatch"
    rows, files = {}, [base / f"calls-{day:%Y-%m}.jsonl" for day in _days(frm, to)]
    for k in [k for k in _LOGS if Path(k).parent == base and Path(k).name.startswith("calls-") and Path(k) not in files]:
        _LOGS.pop(k, None)                          # last month's file, out of the window for good
    for f in files:
        for r in _rows(f, TAIL * 8):
            try:
                if frm <= r["t"] < to:
                    rows[r.get("id") or (r["t"], r.get("sid"))] = r
            except (KeyError, TypeError):
                continue
    return list(rows.values())


def _loads(lines):
    out = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue                # a row a crash cut short
        if isinstance(r, dict):
            out.append(r)
    return out


def _monotonic_quota(pts, reset_drop=5.0):
    """Per-reset-window high-water mark over sorted (t, used_pct, resets_at) points: suppresses replica jitter."""
    out, peak, prev_r = [], None, 0.0
    for t, u, r in pts:
        new_win = (prev_r and r and abs(r - prev_r) > 60) or (not (prev_r and r) and peak is not None and u < peak - reset_drop)
        peak = u if (peak is None or new_win) else max(peak, u)
        out.append((t, peak, r))
        if new_win or r:
            prev_r = r
    return out


def burn_bins(frm, to, n=N, ledger=None, samples=None, calls=None):
    """Weekly-meter points per hour in n bins from frm: the shape from the tokens, scaled to what the meter moved."""
    state = delegate_eta.STATE
    calls = _call_rows(frm, to) if calls is None else calls
    ledger = _rows(state / "meterwatch" / "ledger.jsonl") if ledger is None else _loads(ledger)
    samples = _rows(state / "quota-samples.jsonl") if samples is None else _loads(samples)
    width = (to - frm) / n
    w = [0.0] * n
    since = min((r["t"] for r in calls), default=to)     # from here on the live record says it, before that the ledger
    for r in calls:
        try:
            w[int((r["t"] - frm) // width)] += _weight(r)
        except (KeyError, TypeError, IndexError):
            continue
    for r in ledger:
        try:
            if frm <= r["t"] < since:
                w[int((r["t"] - frm) // width)] += _weight(r)
        except (KeyError, TypeError, IndexError):
            continue
    meter = _monotonic_quota(sorted(((r.get("t", 0), r["w"], r.get("wr") or 0) for r in samples if frm <= r.get("t", 0) <= to and r.get("w") is not None), key=lambda x: x[0]))
    moved = sum(max(0, b[1] - a[1]) for a, b in zip(meter, meter[1:]) if not (a[2] and b[2] and abs(b[2] - a[2]) > 60))
    total = sum(w)
    scale = moved / total if total else 0
    return [x * scale * 3600 / width for x in w]


def _extract_gemini_quota_pt(r, bucket):
    """Extract (t, used_pct, resets_at) from either legacy `b` or Wave-W9 `groups` quota log rows."""
    try:
        t = float(r.get("t") or 0)
    except (TypeError, ValueError):
        return None
    if not t:
        return None
    suffix = "|weekly" if bucket == "weekly" else "|5h"
    b = r.get("b")
    if isinstance(b, dict):
        for k, v in b.items():
            kl = str(k).lower()
            if kl.startswith("gemini") and kl.endswith(suffix) and isinstance(v, (list, tuple)) and len(v) >= 2:
                used = 100.0 * (1.0 - max(0.0, min(1.0, float(v[0]))))
                res = float(v[1] or 0)
                if res and res < t - 86400:
                    return None
                return (t, used, res)
    groups = r.get("groups")
    if isinstance(groups, list):
        want_win = "weekly" if bucket == "weekly" else "5h"
        for g in groups:
            if not isinstance(g, dict) or not str(g.get("name") or "").lower().startswith("gemini"):
                continue
            for bk in g.get("buckets") or ():
                if isinstance(bk, dict) and bk.get("window") == want_win and bk.get("used_pct") is not None:
                    res = float(bk.get("resets_at") or 0)
                    if res and res < t - 86400:
                        return None
                    return (t, max(0.0, min(100.0, float(bk["used_pct"]))), res)
    return None


_GEMINI_3P_MODELS = ("claude", "opus", "sonnet", "haiku", "gpt")
_GEMINI_SEG_S = 1800


def gemini_burn_bins(frm, to, n=N, usage=None, quota_rows=None, bucket="weekly"):
    """Gemini meter points per hour in n bins from frm.

    Calibrates over >=30m macro segments within each reset window so delayed server
    meter batches don't explode into single-bin spikes, while preserving exact measured
    quota deltas across each window and shaping with Gemini-only turns."""
    state = delegate_eta.STATE
    u_rows = _rows(state / "gemini-usage.jsonl", TAIL * 4) if usage is None else _loads(usage)
    q_rows = _rows(state / "gemini-quota.jsonl", TAIL * 2) if quota_rows is None else _loads(quota_rows)
    width = (to - frm) / n
    turns = []
    for r in u_rows:
        try:
            t = float(r.get("t") or 0)
            if not (frm - 3600 <= t < to):
                continue
            if str(r.get("account") or "tin").strip().lower() != "tin":
                continue
            mo = str(r.get("model") or r.get("mo") or "").lower()
            if any(k in mo for k in _GEMINI_3P_MODELS):
                continue
            wt = float(r.get("weighted") or 0.0)
            if wt > 0:
                turns.append((t, wt))
        except (TypeError, ValueError):
            continue
    q_pts = _monotonic_quota(sorted((p for r in q_rows for p in [_extract_gemini_quota_pt(r, bucket)] if p and frm - 3600 <= p[0] <= to), key=lambda x: x[0]))
    prev_before = [p for p in q_pts if p[0] < frm]
    seq = ([prev_before[-1]] if prev_before else []) + [p for p in q_pts if p[0] >= frm]
    if len(seq) < 2:
        return [0.0] * n
    spans = []
    for p in seq:
        if spans and not (spans[-1][-1][2] and p[2] and abs(p[2] - spans[-1][-1][2]) > 60) and p[1] >= spans[-1][-1][1]:
            spans[-1].append(p)
        else:
            spans.append([p])
    segs = []
    for sp in spans:
        if len(sp) < 2:
            continue
        start = sp[0]
        for i in range(1, len(sp) - 1):
            if sp[i][0] - start[0] >= _GEMINI_SEG_S and sp[-1][0] - sp[i][0] >= _GEMINI_SEG_S:
                segs.append((start, sp[i]))
                start = sp[i]
        segs.append((start, sp[-1]))
    bins = [0.0] * n
    tot_du = tot_w = 0.0
    for (t0, u0, _), (t1, u1, _) in segs:
        if t1 <= t0:
            continue
        du = max(0.0, u1 - u0)
        if du <= 0:
            continue
        seg_turns = [(t, wt) for t, wt in turns if t0 <= t < t1]
        seg_w = sum(wt for _, wt in seg_turns)
        if seg_w > 0:
            scale = du / seg_w
            tot_du += du
            tot_w += seg_w
            for t, wt in seg_turns:
                if frm <= t < to:
                    idx = min(n - 1, max(0, int((t - frm) // width)))
                    bins[idx] += wt * scale * 3600 / width
        else:
            rate_h = du * 3600 / (t1 - t0)
            b0 = max(0, int((max(frm, t0) - frm) // width))
            b1 = min(n - 1, int((min(to - 1e-6, t1) - frm) // width))
            for idx in range(b0, b1 + 1):
                ov = max(0.0, min(t1, frm + (idx + 1) * width) - max(t0, frm + idx * width))
                if ov > 0:
                    bins[idx] += rate_h * (ov / width)
    last_scale = (tot_du / tot_w) if tot_w > 0 else 0.0
    t_last = seq[-1][0]
    if last_scale > 0 and t_last < to:
        for t, wt in turns:
            if max(frm, t_last) <= t < to:
                idx = min(n - 1, max(0, int((t - frm) // width)))
                bins[idx] += wt * last_scale * 3600 / width
    return bins


def gemini_recent_meter_rate(to=None, bucket="weekly", window_s=1800, quota_rows=None):
    """Direct meter-to-meter %/h over the most recent ~30m interval in gemini-quota.jsonl (same reset window)."""
    to = to or time.time()
    q_rows = _rows(delegate_eta.STATE / "gemini-quota.jsonl", TAIL * 2) if quota_rows is None else _loads(quota_rows)
    pts = _monotonic_quota(sorted((p for r in q_rows for p in [_extract_gemini_quota_pt(r, bucket)] if p and to - 7200 <= p[0] <= to), key=lambda x: x[0]))
    if len(pts) < 2:
        return None
    t1, u1, r1 = pts[-1]
    if to - t1 > 2400:
        return None
    win, prev_u = [], u1
    for p in reversed(pts[:-1]):
        if (r1 and p[2] and abs(p[2] - r1) > 60) or p[1] > prev_u:
            break
        prev_u = p[1]
        if t1 - p[0] >= 180:
            win.append(p)
    if not win:
        return None
    max_span = max(5400, window_s * 1.5)
    wide = [p for p in win if window_s * 0.5 <= t1 - p[0] <= max_span]
    pool = wide or [p for p in win if t1 - p[0] <= max_span]
    if not pool:
        return None
    target = t1 - window_s
    t0, u0, _ = min(pool, key=lambda p: abs(p[0] - target))
    return max(0.0, (u1 - u0) * 3600.0 / (t1 - t0))


def _active_provider_info():
    try:
        from . import provider_status as PS
        snap = PS.snapshot()
        provs = snap.get("providers") or {}
        return {
            "primary": snap.get("primary") or "google",
            "active": snap.get("active") or [],
            "paused": snap.get("paused") or [],
            "show": {k: bool((provs.get(k) or {}).get("show_in_header")) for k in ("google", "anthropic", "openai")},
        }
    except Exception:
        return {"primary": "google", "active": ["google"], "paused": [], "show": {"google": True, "anthropic": False, "openai": False}}


def primary_burn_bins(frm, to, n=N):
    """(provider, bins) for whichever provider is currently primary."""
    from . import providers
    prov = _active_provider_info()["primary"]
    bar = providers.get_adapter(prov).usage_bar(frm, to, n=n)
    return bar["provider"], bar["bins"]


def burn_now():
    def make():
        from . import providers
        to = time.time()
        prov = _active_provider_info()["primary"]
        bar = providers.get_adapter(prov).usage_bar(to - N * BIN, to, n=N)
        return {"rate": bar["rate"], "provider": bar["provider"], "burn_5h": bar["burn_5h"]}
    res = _cached("burn_now", 60, make)
    return res["rate"] if isinstance(res, dict) else float(res or 0.0)


def burn_meta():
    """{rate, provider, burn_5h} from the cached burn_now reading."""
    burn_now()
    hit = _CACHE.get("burn_now")
    val = hit[1] if hit else None
    if isinstance(val, dict):
        return val
    return {"rate": float(val or 0.0), "provider": "anthropic", "burn_5h": None}


# ---- the machine now ---------------------------------------------------------------------------------------------

def _threads_busy():
    """Threads busy since the last reading. psutil.cpu_percent(None) remembers per calling thread, and every request is a
    new thread here, so it would read 0 each time: this keeps its own reading."""
    import psutil
    t = psutil.cpu_times()
    idle = t.idle + getattr(t, "iowait", 0)
    total = sum(t) - getattr(t, "guest", 0) - getattr(t, "guest_nice", 0)
    cores = psutil.cpu_count() or 1
    last = _CPU.get("last")
    _CPU["last"] = (total, idle)
    if not last or total <= last[0]:
        try:
            return round(min(cores, os.getloadavg()[0]), 1), cores
        except (OSError, AttributeError):
            return 0, cores
    return round(cores * (1 - (idle - last[1]) / (total - last[0])), 1), cores


# ---- the internet line ("I also need a Internet bandwidth thing") ---------------------------------------
# The rate is the interface counters in /proc/net/dev read twice (the default route's interface, so loopback and the
# tailnet stay out). Who is pulling is `ss -tinp`, which ships with the OS: per TCP socket bytes received and sent,
# with the owning pid for our own processes. UDP and other users' sockets show in the rate but have no name.
NET_BUSY = 256 * 1024       # B/s: below this nobody is asked "who" (an ss call is 30 ms of system time); my call
NET_FLOOR = 12.5e6          # B/s, a 100 Mbit line: the ring never reads full on a trickle. The wifi link states no speed, so the ring is
NET_PEAK_S = 6 * 3600       # against the busiest five minutes of the last six hours, not a guess at capacity
NET_TOP = 4
NET_NOISE = 10 * 1024       # B/s: a process under this is a keep-alive, not a pull; my call
NET_LOCAL = ("127.", "[::1]", "::1")


def _default_iface(route="/proc/net/route"):
    try:
        for line in Path(route).read_text().splitlines()[1:]:
            c = line.split()
            if len(c) > 7 and c[1] == "00000000" and int(c[7], 16) == 0:
                return c[0]
    except (OSError, ValueError):
        pass
    return None


def _iface_bytes(iface, path="/proc/net/dev"):
    """(received, sent) bytes since boot, or None."""
    try:
        for line in Path(path).read_text().splitlines():
            name, _, rest = line.partition(":")
            if name.strip() == iface:
                c = rest.split()
                return int(c[0]), int(c[8])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _ss_sockets(text):
    """{(pid, local, peer): (received, sent)} for each established TCP socket with a named owner and a peer outside this machine.
    `ss -tinHp state established` prints a socket on two lines: queues, endpoints and owner (no state column), then the tcp_info with the byte counters."""
    out, head = {}, None
    for line in text.splitlines():
        if line[:1] not in (" ", "\t"):
            c = line.split()
            m = re.search(r"pid=(\d+)", line)
            head = (int(m.group(1)), c[-3], c[-2]) if len(c) >= 5 and m and not c[-2].startswith(NET_LOCAL) else None
        elif head:
            rx, tx = re.search(r"\bbytes_received:(\d+)", line), re.search(r"\bbytes_sent:(\d+)", line)
            if rx or tx:
                out[head] = (int(rx.group(1)) if rx else 0, int(tx.group(1)) if tx else 0)
            head = None
    return out


def _who(pid):
    """What a pid is: its command, and the Slurm job it runs in when its environment says so (our own processes only)."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        cmd = " ".join(a.decode("utf-8", "replace") for a in argv if a)[:90]
        name = Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return {"name": f"pid {pid}", "cmd": ""}
    job = None
    try:
        m = re.search(rb"(?:^|\0)SLURM_JOB_ID=(\d+)", Path(f"/proc/{pid}/environ").read_bytes())
        job = m.group(1).decode() if m else None
    except OSError:
        pass
    return {"name": name, "cmd": cmd, "job": job}


def _net_top(now, prev, cur):
    """Per process the bytes a second between two socket samples, busiest first. A socket in only one sample (new or closed)
    counts nothing: its first reading would be its whole life."""
    dt_s = max(now - prev[0], .5)
    by = {}
    for k, (rx, tx) in cur.items():
        if k in prev[1]:
            a = by.setdefault(k[0], [0, 0])
            a[0] += max(0, rx - prev[1][k][0]) / dt_s
            a[1] += max(0, tx - prev[1][k][1]) / dt_s
    rows = [{"pid": p, "down": round(d), "up": round(u)} for p, (d, u) in by.items() if d + u >= NET_NOISE]
    return sorted(rows, key=lambda r: -(r["down"] + r["up"]))[:NET_TOP]


def _ss_read():
    if not shutil.which("ss"):
        return {}
    try:
        r = subprocess.run(["ss", "-tinHp", "state", "established"], capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW)
        return _ss_sockets(r.stdout)
    except Exception:
        return {}


def net_read(now=None, iface=None, counters=None, sockets=None, who=None):
    """{iface, down, up, ref, top}: bytes a second over the time since the last read (the 2 s cache of /api/head/now spaces them), the
    reference the ring fills against, and the processes pulling. None until a second read exists. The keyword arguments are the tests' hands."""
    now = time.time() if now is None else now
    iface = iface or _default_iface()
    cur = (counters or _iface_bytes)(iface) if iface else None
    if cur is None:
        return None
    last = _NET.get("last")
    _NET["last"] = (now, iface, cur)
    if not last or last[1] != iface or now - last[0] < .5 or cur[0] < last[2][0] or cur[1] < last[2][1]:
        return None                                 # first read, a new interface, a counter that wrapped: no rate yet
    span = now - last[0]
    down, up = (cur[0] - last[2][0]) / span, (cur[1] - last[2][1]) / span
    peaks = _NET.setdefault("peaks", {})
    b = int(now // BIN)
    peaks[b] = max(peaks.get(b, 0), down, up)
    for k in [k for k in peaks if k < b - NET_PEAK_S // BIN]:
        del peaks[k]
    top, mine = [], None
    if down + up >= NET_BUSY:
        mine = (sockets or _ss_read)()
        if _NET.get("ss"):
            top = _net_top(now, _NET["ss"], mine)
        for r in top:
            r.update((who or _who)(r["pid"]))
    _NET["ss"] = (now, mine) if mine is not None else None
    return {"iface": iface, "down": round(down), "up": round(up), "ref": round(max(NET_FLOOR, *peaks.values())), "top": top}


def _now_read():
    import psutil
    vm = psutil.virtual_memory()
    busy, cores = _threads_busy()
    wd = machines._watchdog()
    total = machines._vram_total_mib() or 0
    gpus = []
    for g in (wd or {}).get("gpus") or []:
        if not g.get("error"):
            gpus.append({"i": g.get("i"), "w": g.get("power"), "limit": g.get("limit"), "temp": g.get("temp"),
                         "util": g.get("util"), "vram_gb": round((g.get("vram") or 0) / 1024, 1)})
    bm = burn_meta()
    return {"t": time.time(), "cpu": {"busy": busy, "threads": cores, "temp": machines._cpu_temp()},
            "gpus": gpus, "vram_gb": round(total / 1024) if total else None, "gpu_alive": bool(wd and wd.get("alive")),
            "ram": {"used_gb": round(vm.used / 2**30, 1), "total_gb": round(vm.total / 2**30)},
            "burn": round(bm["rate"], 2), "burn_provider": bm["provider"], "burn_5h": bm["burn_5h"],
            "providers": _active_provider_info(), "net": net_read()}


def _now(q):
    """The machine this second, and today's goals for the pill beside it: one poll feeds both (panes/goals.py keeps its own 3 s cache)."""
    from . import goals, joint
    return {**_cached("now", 2, _now_read), "goals": goals.glance(), "joint": joint.glance()}


# ---- the six hours -----------------------------------------------------------------------------------------------

def _sar(flag, day, frm, to, want):
    if not shutil.which("sar"):
        return []
    env = dict(os.environ, LC_ALL="C", S_TIME_FORMAT="ISO")
    try:
        out = subprocess.run(["sar", flag, "-f", f"/var/log/sysstat/sa{day:%d}"], env=env, capture_output=True, text=True,
                             timeout=10, creationflags=NO_WINDOW).stdout
    except Exception:           # any failure (missing log, a refused tool) empties the CPU/RAM lanes, never the whole six hours
        return []
    head, rows = None, []
    for line in out.splitlines():
        c = line.split()
        if len(c) < 3 or c[0].startswith("Average") or ":" not in c[0]:
            continue
        if want in c:
            head = c
            continue
        if head and len(c) == len(head):
            try:
                t = dt.datetime.combine(day, dt.time.fromisoformat(c[0])).timestamp()
                if frm - 900 <= t <= to:
                    rows.append((t, float(c[head.index(want)])))
            except ValueError:
                continue
    return rows


def _days(frm, to):
    a, b = dt.date.fromtimestamp(frm), dt.date.fromtimestamp(to)
    return [a] if a == b else [a, b]


def _held(rows, frm):
    """A sar reading covers the ten minutes up to it: each bin takes the first reading at or after its end."""
    rows = sorted(rows)
    out = []
    for i in range(N):
        end = frm + (i + 1) * BIN
        later = next((v for t, v in rows if t >= end), None)
        out.append(later if later is not None else (rows[-1][1] if rows else None))
    return out


def _watchdog_lanes(frm, to):
    bins = [[] for _ in range(N)]
    base = machines._wd_dir()
    for day in _days(frm, to):
        plain, gz = base / f"samples-{day}.jsonl", base / f"samples-{day}.jsonl.gz"
        try:
            fh = open(plain, "rt", encoding="utf-8", errors="replace") if plain.exists() else gzip.open(gz, "rt", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            try:
                for line in fh:
                    try:
                        r = json.loads(line)
                        if not frm <= r["t"] < to:
                            continue
                        g = r["gpus"]
                        tctl = next((h["temp"] for h in r.get("hwmon", []) if h.get("label") == "Tctl"), None)
                        a, b = g[0], g[1] if len(g) > 1 else {}
                        bins[int((r["t"] - frm) // BIN)].append((tctl, a.get("util"), b.get("util"), a.get("power"), b.get("power"),
                                                                 (a.get("vram") or 0) / 1024, (b.get("vram") or 0) / 1024, a.get("temp"), b.get("temp")))
                    except (ValueError, KeyError, TypeError, IndexError):
                        continue
            except (OSError, EOFError):    # today's gz is still being written
                pass

    def mean(v):
        v = [x for x in v if x is not None]
        return sum(v) / len(v) if v else None
    return [[mean([x[k] for x in b]) for b in bins] for k in range(9)]


def _hours_read():
    import psutil
    to = time.time()
    frm = to - N * BIN
    days = _days(frm, to)
    cpu = [(t, 100 - v) for day in days for t, v in _sar("-u", day, frm, to, "%idle")]
    mem = [row for day in days for row in _sar("-r", day, frm, to, "%memused")]
    temp, g0, g1, p0, p1, v0, v1, t0, t1 = _watchdog_lanes(frm, to)
    rnd = lambda v, n=1: [None if x is None else round(x, n) for x in v]    # noqa: E731
    total = machines._vram_total_mib() or 0
    b_prov, b_bins = primary_burn_bins(frm, to)
    return {"from": frm, "to": to, "bin": BIN, "cpu": rnd(_held(cpu, frm)), "mem": rnd(_held(mem, frm)), "temp": rnd(temp, 0),
            "g0": rnd(g0), "g1": rnd(g1), "p0": rnd(p0, 0), "p1": rnd(p1, 0), "v0": rnd(v0), "v1": rnd(v1), "t0": rnd(t0, 0), "t1": rnd(t1, 0),
            "burn": rnd(b_bins, 2), "burn_provider": b_prov, "threads": psutil.cpu_count() or 1, "ram_gb": round(psutil.virtual_memory().total / 2**30),
            "vram_gb": round(total / 1024) if total else 16, "watt_max": 300}


def _hours(q):
    return _cached("hours", 300, _hours_read)


# ---- tokens, per message -----------------------------------------------------------------------------------------

def _read_new(path, st):
    """Lines added since the last read, whole ones only: the offset stays before a line still being written."""
    try:
        size = os.path.getsize(path)
        if size < st["off"]:        # rewritten: start over
            st["off"] = 0
            st["seen"] = {}
        if size == st["off"]:
            return []
        with open(path, "rb") as fh:
            fh.seek(st["off"])
            raw = fh.read()
    except OSError:
        return []
    end = raw.rfind(b"\n") + 1
    st["off"] += end
    return raw[:end].splitlines()


def tokens_of(path):
    """Add a transcript's new messages. Streaming repeats a message, so the last line of each id counts."""
    st = _FILES.setdefault(str(path), {"off": 0, "seen": {}})
    for n, line in enumerate(_read_new(path, st)):
        if n % 2000 == 1999:
            time.sleep(0)           # a large first read must not hold the server
        if b'"usage"' not in line:
            continue
        try:
            o = json.loads(line)
            if o.get("type") != "assistant":
                continue
            t = dt.datetime.fromisoformat(o["timestamp"].replace("Z", "+00:00")).timestamp()
            m = o["message"]
            u = m.get("usage") or {}
            st["seen"][m.get("id") or o.get("uuid")] = (t, sum(int(u.get(k) or 0) for k in TOKEN_KINDS))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return st["seen"]


def _project_of(sid, home):
    """The project folder holding a session. Asked directly, never by a glob: ~/.claude/projects holds 9,307 folders, and a glob per session cost 6 to 10 s of the server's Python a minute (05-11)."""
    known = _SID_DIRS.get(sid)
    now = time.time()
    if known and (known[0] or now - known[1] < SID_RETRY_S):
        return known[0]
    found = ""
    try:
        names = [e.name for e in os.scandir(home)]
    except OSError:
        names = []
    for name in [*{v[0] for v in _SID_DIRS.values() if v[0]}, *names]:    # the folders that held the others first
        base = os.path.join(home, name, sid)
        if os.path.exists(base + ".jsonl") or os.path.isdir(base):
            found = name
            break
    _SID_DIRS[sid] = (found, now)
    return found


def _session_files(sid, home):
    """A session's transcript and its subagents."""
    name = _project_of(sid, home)
    if not name:
        return []
    folder = home / name
    main = folder / f"{sid}.jsonl"
    return ([main] if main.exists() else []) + list((folder / sid / "subagents").glob("*.jsonl"))


def _pane_files(key):
    """The transcripts of a pane: every session its log named, each with its subagents."""
    st = _PANES.setdefault(key, {"off": 0, "seen": {}, "sids": [], "files": [], "at": 0})
    for line in _read_new(delegate_eta.STATE / f"{key}.jsonl", st):
        if line.startswith((b'{"kind": "init"', b'{"kind":"init"')):
            try:
                sid = json.loads(line).get("session_id")
            except ValueError:
                continue
            if sid and sid not in st["sids"]:
                st["sids"].append(sid)
                st["at"] = 0
    now = time.time()
    if now - st["at"] > 60:         # a new subagent shows up within a minute
        home = _home() / ".claude" / "projects"
        st["files"] = [p for sid in st["sids"] for p in _session_files(sid, home)]
        st["at"] = now
    return st["files"]


_GEM_USAGE = _live.keep(globals(), "_GEM_USAGE", lambda: {"off": 0, "seen": {}, "by_pane": {}})


def _gemini_tokens_tick():
    """Incrementally read new rows of gemini-usage.jsonl so /api/head/wires shows live Gemini pane tokens."""
    path = delegate_eta.STATE / "gemini-usage.jsonl"
    st = _GEM_USAGE
    prev_off = st["off"]
    lines = _read_new(path, st)
    if st["off"] < prev_off:
        st["by_pane"] = {}
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        pk = r.get("pane_key")
        if not pk:
            continue
        t = float(r.get("t") or 0.0)
        n = int(r.get("raw") or 0) or (int(r.get("in") or 0) + int(r.get("cr") or 0) + int(r.get("out") or 0))
        if n > 0:
            st["by_pane"].setdefault(pk, []).append((t, n))


def _tokens_tick():
    now = time.time()
    _gemini_tokens_tick()
    for key, at in list(_WANT.items()):
        if now - at > WANT_S:
            _WANT.pop(key, None)
            continue
        for path in _pane_files(key):
            tokens_of(path)


def tokens_for(key, now=None):
    """(total, last 30 min) across Claude transcripts and Gemini usage ledger; (0, 0) before read."""
    now = now or time.time()
    total = recent = 0
    for path in (_PANES.get(key) or {}).get("files") or []:
        for t, n in list((_FILES.get(str(path)) or {}).get("seen", {}).values()):
            total += n
            if t > now - 1800:
                recent += n
    for t, n in list((_GEM_USAGE.get("by_pane") or {}).get(key) or ()):
        total += n
        if t > now - 1800:
            recent += n
    return total, recent


def _history_tick():
    if time.time() - _HIST.get("t", 0) < HIST_S:
        return
    rows = delegate_eta.history(write_cache=False)
    done = [float(r["worked"]) for r in rows if r.get("worked") and r.get("kind") != "review"]
    rates = [float(r["usd"]) / float(r["worked"]) for r in rows
             if r.get("usd") and r.get("worked") and float(r["worked"]) > 60 and r.get("kind") != "review"]
    _HIST.update(t=time.time(), done=done, usd_s=round(statistics.median(rates), 6) if rates else None)


def _loop():
    while True:
        _WAKE.wait(TICK_S)
        _WAKE.clear()
        if not _WANT:
            continue
        for tick in (_tokens_tick, _history_tick):
            try:
                tick()
            except Exception as e:      # a bad file must not end the thread: the wires only lack a number
                print(f"headbar: {tick.__name__}: {e}", file=sys.stderr)


_live.once(globals(), "_LOOP_STARTED", lambda: threading.Thread(target=_loop, daemon=True, name="headbar-tokens").start())


# ---- what a run holds --------------------------------------------------------------------------------------------

def job_amount(job):
    """A queue job's booking, from gpuq's record of the arguments it was submitted with."""
    try:
        args = " ".join(json.loads((_home() / ".local/state/gpuq/jobs" / f"{job}.json").read_text()).get("args") or [])
    except (OSError, ValueError, AttributeError):
        return None
    cpu = re.search(r"--cpus-per-task[= ](\d+)", args)
    mem = re.search(r"--mem[= ](\d+)G", args)
    shard = re.search(r"--gres=shard:(\d+)", args)
    card = re.search(r"--gres=gpu:(\d+)", args)
    return {"c": int(cpu.group(1)) if cpu else 1, "m": int(mem.group(1)) if mem else 1.5,
            "g": round(int(shard.group(1)) * 0.16, 1) if shard else int(card.group(1)) * 16 if card else 0}


def proc_amount(run):
    """A task outside the queue: its status card holds pid and start time; what its process tree uses, only if the start
    still matches (pids are reused). Threads from the CPU seconds since the last look; lifetime average on the first."""
    import psutil
    try:
        card = json.loads((core.WS / "dashboard" / "status" / f"{run}.json").read_text())
        proc = psutil.Process(int(card["pid"]))
        started = proc.create_time()
        if abs(started - float(card["process_started"])) > 5:
            return None
        tree = [proc, *owned_descendants(proc)]   # children(recursive=True) adopts other trees' orphans
        secs = rss = 0
        for p in tree:
            try:
                c = p.cpu_times()
                secs += c.user + c.system
                rss += p.memory_info().rss
            except psutil.Error:
                continue
    except (OSError, KeyError, TypeError, ValueError, psutil.Error):
        return None
    now, key = time.time(), f"{card['pid']}:{started}"
    last = _PROC.get(key)
    _PROC[key] = (secs, now)
    busy = (secs - last[0]) / (now - last[1]) if last and now > last[1] and secs >= last[0] else secs / max(1, now - started)
    return {"c": round(busy, 1), "m": round(rss / 2**30, 1), "g": 0, "src": "proc"}


def _job_ram():
    def make():
        try:
            return int(re.search(r"RealMemory=(\d+)", Path("/etc/slurm/slurm.conf").read_text()).group(1)) // 1024
        except (OSError, AttributeError, ValueError):
            import psutil
            return round(psutil.virtual_memory().total / 2**30)
    return _cached("job_ram", 600, make)


def predict(node, done):
    """A live agent's expected total time: its estimate while inside it; past it, the median of finished workers that ran
    longer, and no total at all with under five of them (a guess nobody could check)."""
    w, est = node.get("worked_s"), node.get("estimate")
    if not w or not est or node.get("state") in ("ended", "stopped", "idle", "process"):
        return None
    if w <= est:
        return {"total": round(est), "over": False}
    longer = [x for x in done if x > w]
    return {"total": round(statistics.median(longer)) if len(longer) >= 5 else None, "over": True}


def _walk(n, out):
    out.append(n)
    for c in n.get("kids") or []:
        _walk(c, out)
    return out


def wires_for(top):
    """The tree's agents and runs in the wires' units."""
    import psutil
    agents, runs, tok, tok30, pred = _walk(top, []), {}, {}, {}, {}
    done = _HIST.get("done") or []
    for n in agents:
        key = n.get("key")
        if not key or n.get("kind") in ("process", "family", "group"):
            continue
        _WANT[key] = time.time()
        total, recent = tokens_for(key)
        if total:
            tok[key], tok30[key] = total, recent
        p = predict(n, done)
        if p:
            pred[key] = p
        for r in n.get("runs") or []:
            amount = job_amount(r["job"]) if r.get("job") else None
            if not amount and r.get("state") != "queued":
                amount = proc_amount(r.get("run"))
            if amount:
                runs[r["run"]] = amount
    _WAKE.set()
    try:
        from . import realcost
        rate = realcost.forward_eur_per_usd()
    except Exception:           # no plan fit on this machine: the wires show no euros rather than wrong ones
        rate = None
    card_mib = machines._vram_total_mib() or 0
    cards = len((machines._watchdog() or {}).get("gpus") or []) or 1
    try:
        from . import cpuwho
        who = cpuwho.who(top)
    except Exception as e:      # noqa: BLE001 - the pill without its CPU numbers beats no pill
        print(f"headbar: cpuwho: {e}", file=sys.stderr)
        who = None
    try:
        from . import memqueue
        memq = memqueue.pill()
    except Exception as e:      # noqa: BLE001 - the pill without its memory line beats no pill
        print(f"headbar: memqueue.pill: {e}", file=sys.stderr)
        memq = None
    return {"rate": rate, "usd_s": _HIST.get("usd_s"), "job_ram_gb": _job_ram(), "threads": psutil.cpu_count() or 1, "memq": memq,
            "vram_gb": round(card_mib / 1024) * cards if card_mib else None,
            "tok": tok, "tok30": tok30, "runs": runs, "agents": pred, "prior_s": PRIOR_S, "who": who}


def _wires(q):
    from . import swarm
    root = (q.get("root") or [""])[0]
    if not root:
        return {"error": "which pane?"}

    every = (q.get("all") or [""])[0] == "1"

    def make():
        d = swarm._tree({"root": [root], "all": ["1"] if every else []})
        return wires_for(d["top"]) if isinstance(d, dict) and d.get("top") else {"error": "no tree"}
    return _cached("wires:" + root + (":all" if every else ""), 8, make)


# ---- a picture of a report ---------------------------------------------------------------------------------------

def report_file(link):
    """The report file a sign-off link opens, or None for anything but a local report page. A test copy, a pane or a
    stranger's address gets no picture, and no browser is ever pointed at it."""
    u = urllib.parse.urlparse(link or "")
    if u.path != "/api/board/file" or (u.hostname and u.hostname not in ("127.0.0.1", "localhost")):
        return None
    rel = (urllib.parse.parse_qs(u.query).get("rel") or [""])[0]
    if not rel.lower().endswith((".html", ".htm")):
        return None
    from panes import fileview
    try:
        p = core.safe(core.WS, rel)
        if not p.is_file() or fileview.secret(p.relative_to(core.WS.resolve())):
            return None
    except ValueError:
        return None
    return p


def _thumb_dir():
    return delegate_eta.STATE / "head-thumbs"


def _thumb_loop():
    while True:
        _THUMB_WAKE.wait(30)
        _THUMB_WAKE.clear()
        try:
            _thumb_tick()
        except Exception as e:
            print(f"headbar: thumbs: {e}", file=sys.stderr)


def _shot_python():
    for rel in (".venv/bin/python", ".venv/Scripts/python.exe"):
        if (core.WS / rel).exists():
            return str(core.WS / rel)
    return sys.executable


def _thumb_tick():
    """One browser at a time, never more: the queue is drained in series by this one thread."""
    for key, item in list(_THUMBS.items()):
        if item.get("state") != "queued":
            continue
        out = _thumb_dir() / f"{key}.jpg"
        out.parent.mkdir(parents=True, exist_ok=True)
        try:
            r = subprocess.run([_shot_python(), str(Path(__file__).resolve().parents[2] / "tools" / "head_thumb.py"), str(item["path"]), str(out), str(THUMB_WIDTH)],
                               capture_output=True, timeout=90, creationflags=NO_WINDOW)
            ok = r.returncode == 0 and out.is_file()
        except (OSError, subprocess.SubprocessError):
            ok = False
        if ok:
            _THUMBS.pop(key, None)
        else:
            _THUMBS[key] = {"state": "failed", "at": time.time()}


_live.once(globals(), "_THUMB_STARTED", lambda: threading.Thread(target=_thumb_loop, daemon=True, name="headbar-thumbs").start())


def _thumb(q):
    p = report_file((q.get("link") or [""])[0])
    if not p:
        return (404, "text/plain; charset=utf-8", b"no picture for this link")
    st = p.stat()
    key = hashlib.sha1(f"{p}|{st.st_mtime_ns}".encode()).hexdigest()
    jpg = _thumb_dir() / f"{key}.jpg"
    if jpg.is_file():
        return (200, "image/jpeg", jpg.read_bytes(), {"Cache-Control": "max-age=3600"})
    item = _THUMBS.get(key)
    if not item or (item["state"] == "failed" and time.time() - item["at"] > THUMB_RETRY_S):
        _THUMBS[key] = {"state": "queued", "path": p}
        _THUMB_WAKE.set()
    return (404, "text/plain; charset=utf-8", b"being drawn")


def _shot_jpg(shot):
    """The small picture of a screenshot the first mate already took of the row's page or copy: no browser, one resize (about 40 ms), kept by file and mtime. None if it cannot be made."""
    p = Path(str(shot or ""))
    try:
        st = p.stat()
    except OSError:
        return None
    key = hashlib.sha1(f"{p}|{st.st_mtime_ns}|shot".encode()).hexdigest()
    jpg = _thumb_dir() / f"{key}.jpg"
    if jpg.is_file():
        return key
    try:
        from PIL import Image
        jpg.parent.mkdir(parents=True, exist_ok=True)
        tmp = jpg.with_suffix(f".{threading.get_ident()}.part.jpg")    # the desktop's and the phone's ledger polls draw the same shot at once
        with Image.open(p) as im:
            im.convert("RGB").resize((THUMB_WIDTH, max(1, round(im.height * THUMB_WIDTH / im.width))), Image.LANCZOS).save(tmp, quality=80)
        tmp.replace(jpg)
        return key
    except (OSError, ValueError, ImportError):
        return None


def _report_key(link):
    """(key, file) of the report page a link opens, the key of its finished picture; (None, None) for a link with no page of ours behind it."""
    p = report_file(link)
    if not p:
        return None, None
    return hashlib.sha1(f"{p}|{p.stat().st_mtime_ns}".encode()).hexdigest(), p


def pic_for(link, shot=""):
    """The address of this ledger row's picture when it is on disk NOW, else "" and the row shows no frame ("it takes too long for images in the ledger to load and some items have
    no image making me think why is there an image frame there at all"). The picture comes from the first mate's screenshot when it has one, else from the report page, queued for the one browser
    that draws them (the next poll, five seconds on, finds it). A row's address never changes under a picture: it names the file and its mtime, so a browser keeps it for good."""
    key = _shot_jpg(shot)
    if key:
        return "/api/head/pic?k=" + key
    key, p = _report_key(link)
    if not key:
        return ""
    if (_thumb_dir() / f"{key}.jpg").is_file():
        return "/api/head/pic?k=" + key
    item = _THUMBS.get(key)
    if not item or (item["state"] == "failed" and time.time() - item["at"] > THUMB_RETRY_S):
        _THUMBS[key] = {"state": "queued", "path": p}
        _THUMB_WAKE.set()
    return ""


def _pic(q):
    k = (q.get("k") or [""])[0]
    jpg = _thumb_dir() / f"{k}.jpg"
    if not re.fullmatch(r"[0-9a-f]{40}", k) or not jpg.is_file():
        return (404, "text/plain; charset=utf-8", b"no such picture")
    return (200, "image/jpeg", jpg.read_bytes(), {"Cache-Control": "max-age=31536000, immutable"})


# ---- the Compute rows (crash audit 24-11 P1.9): where the owner is, CPU mode, GPU power, cards for work. fleetd is their one writer
# (tools/fleetd/broker.py `control`); every click is a fleetlog row there. ------------------------------------------------------

def _broker():
    import sys
    tools = str(Path(__file__).resolve().parents[2] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from fleetd import broker
    return broker


def _stopwork():
    _broker()
    from fleetd import stopwork
    return stopwork


def _lights_state():
    try:
        from panes import providers
        return providers.desk_lights_state()
    except Exception:                                               # noqa: BLE001
        return None


def _compute(q):
    """What each Compute row reads now, and the stop buttons' state (Stop GPU work shows only while GPU work runs)."""
    try:
        B = _broker()
        dbp = B.HOME / "fleet.db"
        if not dbp.is_file():
            return {"available": False}
        with contextlib.closing(sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=5)) as c:     # a poll only reads: no schema write, no wait on fleetd's lock, no handle left open
            c.row_factory = sqlite3.Row
            d = B.controls(c)
            try:
                d["stop"] = _stopwork().state(c)
            except Exception as e:                              # noqa: BLE001 - the rows stay without the buttons
                d["stop"] = {"error": f"{type(e).__name__}: {e}"}
            ls = _lights_state()
            if ls is not None:
                d["lights"] = ls
                d["choices"] = {**(d.get("choices") or {}), "lights": ["on", "off"]}
            return d
    except Exception as e:                                      # noqa: BLE001 - no fleetd on this host: the rows hide
        return {"error": f"{type(e).__name__}: {e}"}


def _compute_set(q, body):
    """One click: {row, value}. -> {ok, said, state}."""
    b = body if isinstance(body, dict) else {}
    who = b.get("_who") if isinstance(b.get("_who"), dict) else None
    if who and str(who.get("name", "")).lower() != "tin":
        return {"ok": False, "said": "only the owner sets the server's machine controls"}         # a guest sees the rows, never sets them
    row, val = str(b.get("row", "")), str(b.get("value", ""))
    if row == "lights":
        try:
            from panes import providers
            res = providers.desk_lights(val)
            ok = bool(res.get("ok"))
            said = f"KB+M lights {res.get('state', val)}." if ok else str(res.get("error") or "lights toggle failed")
            return {"ok": ok, "said": said, "state": _compute(q)}
        except Exception as e:                                  # noqa: BLE001
            return {"ok": False, "said": f"{type(e).__name__}: {e}"}
    try:
        B = _broker()
        by = "workbench" + (f" ({who.get('name')} · {who.get('dev')})" if who else "")
        with contextlib.closing(B.db()) as c:
            ok, said = B.control(c, row, val, by=by)
        return {"ok": ok, "said": said, "state": _compute(q)}           # the whole state: the stop buttons stay after a row click
    except Exception as e:                                      # noqa: BLE001
        return {"ok": False, "said": f"{type(e).__name__}: {e}"}


def _compute_stop(q, body):
    """A stop button (24-11 13:13): {what: stop_gpu | resume_gpu | stop_all | resume_all}. -> {ok, said, state}."""
    who = body.get("_who") if isinstance(body.get("_who"), dict) else None
    if who and str(who.get("name", "")).lower() != "tin":
        return {"ok": False, "said": "only the owner stops the server's compute"}
    try:
        B = _broker()
        by = "workbench" + (f" ({who.get('name')} · {who.get('dev')})" if who else "")
        with contextlib.closing(B.db()) as c:
            ok, said = _stopwork().act(c, str(body.get("what", "")), by=by)
        return {"ok": ok, "said": said, "state": _compute(q)}
    except Exception as e:                                      # noqa: BLE001
        return {"ok": False, "said": f"{type(e).__name__}: {e}"}


ROUTES = {"/api/head/now": _now, "/api/head/hours": _hours, "/api/head/wires": _wires, "/api/head/thumb": _thumb, "/api/head/pic": _pic,
          "/api/compute/state": _compute, "/api/compute/set": _compute_set,
          "/api/compute/stop": _compute_stop}
