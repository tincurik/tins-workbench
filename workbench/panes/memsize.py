"""What one agent really holds, measured from past agents of its kind ("that bottleneck needs to be dynamic, well made
and precise"). memgate asks `expected()` for the size a start or a resume will reach; memqueue's tick calls `sample()` to keep
the numbers true.

    sample    every tick: the memory of each agent scope that has a CLI in it (memory.current minus file cache and reclaimable
              slab: what dropping cache cannot give back, as memgate.hard_bytes). One number per agent, its PEAK while observed.
    kinds     "mate" (a second mate, a charter pane), "review" (a helper: `--serves`, a blind review), "worker" (the rest).
              memqueue passes the map key -> kind; a key it cannot place stays unplaced and counts for every kind's pool only.
    expected  the 80th percentile of the peaks of that kind's newest KEEP agents (a start overshoots the median one time in
              two); fewer than MIN_N of them: the pool of all kinds; none at all: the mean of the CLIs running now; nothing
              running: COLD_START. A resume asks with its own key first: what that very agent peaked at is its best size.

Stdlib only (memgate imports it; so do the watcher and the server). A file that cannot be read or written is an empty history,
never an error. State: .workbench/memsize.json (WB_MEMSIZE_FILE).
"""
import json
import math
import os
import atomic
import re
import time
from pathlib import Path

GIB = 1024 ** 3
MIB = 1024 ** 2
KEEP = 40                  # agents of one kind that count: the newest by last sighting
MIN_N = 5                  # fewer of a kind and the pool of all kinds answers
QUANTILE = 0.8
HAS_CLI = 120 * MIB        # a scope holding the host and the shim alone reads ~50 MB; a CLI makes it 250+ (20-11: 53 vs 260-860 MB)
COLD_START = int(0.53 * GIB)   # no measurement yet: the size read after the 02-11 reboot (panes/memgate.py history)
SCOPE = re.compile(r"^fleet-agent-(.+)-[0-9a-f]{12}\.scope$")


def path():
    env = os.environ.get("WB_MEMSIZE_FILE")
    return Path(env) if env else Path(__file__).resolve().parents[2] / ".workbench" / "memsize.json"


def load():
    try:
        d = json.loads(path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("peak"), dict) else {"peak": {}, "kind": {}}
    except (OSError, ValueError):
        return {"peak": {}, "kind": {}}


def _save(d):
    p = path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(p, json.dumps(d))
    except OSError:
        pass


def key_of(scope_name):
    m = SCOPE.match(scope_name)
    return m.group(1) if m else None


def scopes(box):
    """{agent key: hard bytes} of the scopes under one slice, the biggest where an agent has several."""
    from .memgate import hard_bytes
    out = {}
    try:
        for d in Path(box).iterdir():
            k = key_of(d.name)
            if k is None:
                continue
            h = hard_bytes(d)
            if h is not None:
                out[k] = max(h, out.get(k, 0))
    except OSError:
        pass
    return out


def sample(box, kind_of, now=None):
    """Fold the scopes now running into the history. `kind_of(key)` -> "mate" | "review" | "worker" | None (not an agent of ours:
    left out). Returns the history dict."""
    now = time.time() if now is None else now
    d = load()
    peak, kind = d["peak"], d["kind"]
    changed = False
    for k, h in scopes(box).items():
        if h < HAS_CLI:
            continue
        kd = kind_of(k)
        if not kd:
            continue
        old = peak.get(k)
        if old is None or h > old[0] or old[2] != now // 3600:    # a sighting per hour is enough to keep "newest"
            peak[k] = [max(h, old[0] if old else 0), now, now // 3600]
            changed = True
        if kind.get(k) != kd:
            kind[k] = kd
            changed = True
    if changed:
        by = {}
        for k, v in peak.items():
            by.setdefault(kind.get(k), []).append((v[1], k))
        keep = set()
        for _kd, rows in by.items():
            keep.update(k for _t, k in sorted(rows, reverse=True)[:KEEP])
        d["peak"] = {k: v for k, v in peak.items() if k in keep}
        d["kind"] = {k: v for k, v in kind.items() if k in keep}
        d["saved"] = now
        _save(d)
    return d


def _quantile(values, q=QUANTILE):
    v = sorted(values)
    return v[min(len(v) - 1, math.ceil(q * len(v)) - 1)]


def expected(kind="worker", key=None, hist=None, live=None):
    """(bytes, n, basis) one agent of `kind` is expected to reach. `live`: {key: hard bytes} of the CLIs running now, for the
    cold start."""
    d = load() if hist is None else hist
    peak, kinds = d.get("peak") or {}, d.get("kind") or {}
    if key and key in peak:
        return int(peak[key][0]), 1, "its own peak"
    of_kind = [v[0] for k, v in peak.items() if kinds.get(k) == kind]
    if len(of_kind) >= MIN_N:
        return int(_quantile(of_kind)), len(of_kind), f"p80 of {len(of_kind)} past {kind}s"
    pool = [v[0] for v in peak.values()]
    if len(pool) >= MIN_N:
        return int(_quantile(pool)), len(pool), f"p80 of {len(pool)} past agents"
    running = [h for h in (live or {}).values() if h >= HAS_CLI]
    if running:
        return int(sum(running) / len(running)), len(running), f"mean of {len(running)} agents running now"
    return COLD_START, 0, "the size read after the 02-11 reboot (nothing measured yet)"
