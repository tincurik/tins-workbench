"""Every agy call on this machine, counted from agy's own conversation files (2026-10-10), and an
ESTIMATE of the account's Gemini quota calibrated against the real `/usage` readings.

Why (The owner: "a makeshift usage tracker for ag ... count every agy turn"): the measured ledger in
gemini_usage.py only sees turns run through Workbench panes. A headless `agy -p` by a worker, a
benchmark, a burn lane or the CLI by hand never reaches it. agy writes every model call it makes to
~/.gemini/antigravity-cli/conversations/<id>.db (sqlite: one `steps` row per step; the step's
metadata protobuf carries the call's token usage and its completion time). Reading those files
counts everything, with nothing wrapped and nothing hooked; it also backfills history.

Field map, decoded 2026-10-10 by matching 5 steps against the ledger's own rows (in, out, thinking
agreed to the token): usage message = {2: input incl. cached, 3: output incl. thinking,
5: cache read, 7: request id, 9: thinking, 10: visible output}; step metadata {7: {1: epoch s,
2: ns}} is the call's completion time. Fresh input = field 2 - field 5. Weights are the ledger's
(gemini_usage._W) so the two compare. No private endpoint and no token is touched: local files, read-only.

Google publishes NO numeric limit (antigravity.google/docs/plans: "a high, generous quota,
refreshed every five hours until the weekly limit is reached"; docs/cli/commands/usage gives none),
so the ceiling is learnt: each quota reading (gemini-quota.jsonl, a row whenever a bucket moves)
says "x % of the window used" and the counted weighted tokens since that window opened give
weighted-tokens-per-100%. The estimate is the last official reading plus what was counted since,
over that ceiling: a nowcast between polls and labelled estimate. The official number stays primary.
Counted covers THIS machine only; use by another machine on the account shows as the estimate
running below the official reading and is corrected at the next reading.

Bench use (before/after weekly usage around a run):
    python workbench/panes/gemini_history.py snap before
    ... run the benchmark ...
    python workbench/panes/gemini_history.py snap after
    python workbench/panes/gemini_history.py delta before after
"""
import bisect
import glob
import json
import os
import sqlite3
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from panes._live import keep

HOME = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
STATE = Path.home() / ".claude" / "workbench-agent"
SNAPS = STATE / "gemini-snaps"
_W = {"in": 1.0, "cr": 0.1, "out": 5.0}      # gemini_usage._W without the cache-write term (agy reports none)
_WINDOW_S = {"5h": 5 * 3600, "weekly": 7 * 86400}
MIN_USED = 0.01          # a reading below 1 % of a window says too little to fit a ceiling on
MAX_FITS = 12            # newest readings the ceiling is fitted from
_CACHE = keep(globals(), "_CACHE", dict)     # db path -> (signature, rows)
# The ceiling fit added up the counted tokens since each quota reading's window opened, once per reading and bucket, each a pass
# over every call: 2,774 passes over all rows, 4.2 s a call (WAVE11). A reading's sum covers calls up to its own time, so it
# stays the same until a call at or before that time changes; _FITS keeps those sums with the rows they were taken from.
_FITS = keep(globals(), "_FITS", dict)       # idx: an _Index of the rows summed last time, sums: (group, t0, t1) -> total()
_FITS_LOCK = keep(globals(), "_FITS_LOCK", threading.Lock)       # two Usage polls at once must not extend one index twice
_TURNS = keep(globals(), "_TURNS", dict)     # last: ((path, id of its rows) of every file, what turns() answered, those rows)


# ── a protobuf reader, only as much as the usage fields need ────────────
def _varint(b, i):
    r = s = 0
    while True:
        x = b[i]
        i += 1
        r |= (x & 127) << s
        s += 7
        if x < 128:
            return r, i


def _fields(b):
    """{field: value} of one message (the last of a repeated field wins); {} if it is not one."""
    i, out = 0, {}
    try:
        while i < len(b):
            k, i = _varint(b, i)
            f, w = k >> 3, k & 7
            if w == 0:
                v, i = _varint(b, i)
            elif w == 1:
                v, i = int.from_bytes(b[i:i + 8], "little"), i + 8
            elif w == 5:
                v, i = int.from_bytes(b[i:i + 4], "little"), i + 4
            elif w == 2:
                n, i = _varint(b, i)
                if i + n > len(b):
                    return {}
                v, i = bytes(b[i:i + n]), i + n
            else:
                return {}
            out[f] = v
    except (IndexError, ValueError):
        return {}
    return out


def _turns_of(path):
    """The model calls recorded in one conversation file."""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    try:
        models = {}                       # request id -> model name, from the generation records
        for (data,) in c.execute("select data from gen_metadata"):
            g = _fields(_fields(data).get(1, b""))
            rid = _fields(g.get(4, b"")).get(7)
            if rid and isinstance(g.get(19), bytes):
                models[rid] = g[19].decode("utf-8", "replace")
        rows = []
        for (meta,) in c.execute("select metadata from steps where metadata is not null"):
            m = _fields(meta)
            u = _fields(m.get(9, b"")) if isinstance(m.get(9), bytes) else {}
            rid = u.get(7)
            if not u or not rid or not isinstance(u.get(2), int):
                continue
            tm = _fields(m.get(7) or m.get(6) or m.get(1) or b"")
            if not tm.get(1):
                continue
            tin, cr = u.get(2, 0), u.get(5, 0) if isinstance(u.get(5), int) else 0
            think = u.get(9, 0) if isinstance(u.get(9), int) else 0
            out = u.get(3, 0) if isinstance(u.get(3), int) else 0
            rows.append({"t": tm[1] + tm.get(2, 0) / 1e9, "id": rid.decode("utf-8", "replace"),
                         "model": models.get(rid, f"model-{u.get(1, '?')}"),
                         "in": max(0, tin - cr), "cr": cr, "out": out, "think": think})
        return rows
    finally:
        c.close()


def _sig(p):
    sig = []
    for suffix in ("", "-wal"):
        try:
            st = os.stat(p + suffix)
            sig += [st.st_mtime_ns, st.st_size]
        except OSError:
            sig += [0, 0]
    return tuple(sig)


def group(model):
    """The quota pool a model draws from: agy's Gemini pool, or its Claude and GPT pool."""
    return "Gemini Models" if str(model).lower().startswith(("gemini", "model-")) else "Claude and GPT models"


def weight(r):
    return r["in"] * _W["in"] + r["cr"] * _W["cr"] + r["out"] * _W["out"]


def profile_dirs(gemini_root=None):
    """{account: conversations_dir} across ~/.gemini/antigravity-cli and antigravity-cli-* profiles."""
    base = Path(gemini_root) if gemini_root is not None else (Path.home() / ".gemini")
    out = {}
    if not base.is_dir():
        return out
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return out
    for d in entries:
        if not d.is_dir():
            continue
        name = d.name
        if name == "antigravity-cli":
            acct = "default"
        elif name.startswith("antigravity-cli-"):
            acct = name[len("antigravity-cli-"):].strip().lower()
            if not acct:
                continue
        else:
            continue
        conv = d / "conversations"
        if conv.is_dir():
            out[acct] = conv
    return out


def turns_all_profiles(gemini_root=None):
    """All agy conversation turns across the owner's default profile and every guest `antigravity-cli-*` profile,
    each tagged with `account`."""
    rows = []
    for acct, cdir in profile_dirs(gemini_root=gemini_root).items():
        for r in turns(root=cdir):
            item = dict(r)
            item["account"] = acct
            rows.append(item)
    rows.sort(key=lambda r: r["t"])
    return rows


def turns(root=None):
    """Every model call agy has recorded here, oldest first, each once. A file is re-read only when it
    (or its WAL) changed; a file that cannot be read now is skipped and tried again next time."""
    seen, out, bad, picked = set(), [], 0, []
    for p in sorted(glob.glob(str(root or HOME) + "/*.db")):
        sig = _sig(p)
        hit = _CACHE.get(p)
        if hit and hit[0] == sig:
            rows = hit[1]
        else:
            try:
                rows = _turns_of(p)
            except (sqlite3.Error, OSError):
                bad += 1
                rows = hit[1] if hit else []
            else:
                _CACHE[p] = (sig, rows)
        picked.append((p, rows))
    key, last = [(p, id(rows)) for p, rows in picked], _TURNS.get("last")
    if last and last[0] == key:                  # no file changed: the same calls, merged the same way
        _CACHE["_bad"] = bad
        return list(last[1])
    for _p, rows in picked:
        for r in rows:
            if r["id"] not in seen:
                seen.add(r["id"])
                out.append(r)
    out.sort(key=lambda r: r["t"])
    _CACHE["_bad"] = bad
    _TURNS["last"] = (key, out, [rows for _p, rows in picked])   # holds each file's list, so none of those id()s is reused
    return list(out)


def total(rows, t0=0.0, t1=None, grp=None):
    """Counted tokens in (t0, t1] for one pool (or all)."""
    t1 = time.time() + 1 if t1 is None else t1
    return _sum([r for r in rows if t0 < r["t"] <= t1 and (grp is None or group(r["model"]) == grp)])


class _Index:
    """total() over one list of rows, in O(log N) via per-group prefix sums when the rows are in time order
    (turns() sorts them). Kept between calls (_FITS) and only extended by the rows added at the end."""

    def __init__(self):
        self.rows, self.ts, self.groups, self.ordered = [], [], [], True
        self.by_grp = {}                          # grp (or None for all) -> (ts, pin, pcr, pout, pth)

    def _append_grp(self, grp, t, r):
        b = self.by_grp.get(grp)
        if b is None:
            b = ([], [0], [0], [0], [0])
            self.by_grp[grp] = b
        ts, pin, pcr, pout, pth = b
        ts.append(t)
        pin.append(pin[-1] + r["in"])
        pcr.append(pcr[-1] + r["cr"])
        pout.append(pout[-1] + r["out"])
        pth.append(pth[-1] + r["think"])

    def add(self, rows):
        ts = [r["t"] for r in rows]
        self.ordered = self.ordered and ts == sorted(ts) and not (self.ts and ts and ts[0] < self.ts[-1])
        named = {}
        for r in rows:
            m = r["model"]
            g = named.get(m)
            if g is None:
                g = named[m] = group(m)
            self.groups.append(g)
            if self.ordered:
                t = r["t"]
                self._append_grp(g, t, r)
                self._append_grp(None, t, r)
        self.rows += rows
        self.ts += ts
        return self

    def total(self, t0, t1, grp=None):
        if not self.ordered:
            return total(self.rows, t0, t1, grp)
        b = self.by_grp.get(grp)
        if not b:
            return {"in": 0, "cr": 0, "out": 0, "think": 0, "weighted": 0, "turns": 0}
        ts, pin, pcr, pout, pth = b
        lo, hi = bisect.bisect_right(ts, t0), bisect.bisect_right(ts, t1)
        di, dc, do, dt = pin[hi] - pin[lo], pcr[hi] - pcr[lo], pout[hi] - pout[lo], pth[hi] - pth[lo]
        return {"in": di, "cr": dc, "out": do, "think": dt,
                "weighted": round(di * _W["in"] + dc * _W["cr"] + do * _W["out"]),
                "turns": hi - lo}


def _kept(rows):
    """(index, sums) carried over from the last call for `rows`. The rows equal last time's up to some point; a sum still holds when
    every row past that point, then or now, is later than its end; the index holds when nothing before the end changed."""
    prev, sums = _FITS.pop("idx", None), _FITS.pop("sums", None) or {}     # taken out: a call that fails leaves nothing half-updated
    if prev is None:
        return _Index().add(rows), {}
    old = prev.rows
    if len(rows) >= len(old) and rows[:len(old)] == old:
        k = len(old)
    else:
        k = next((i for i, (a, b) in enumerate(zip(old, rows)) if a != b), min(len(old), len(rows)))
    later = min((r["t"] for part in (old[k:], rows[k:]) for r in part), default=float("inf"))
    sums = {key: v for key, v in sums.items() if key[2] < later}
    return (prev.add(rows[k:]) if k == len(old) else _Index().add(rows)), sums


def _sum(sel):
    a = {k: sum(r[k] for r in sel) for k in ("in", "cr", "out", "think")}
    a["weighted"] = round(a["in"] * _W["in"] + a["cr"] * _W["cr"] + a["out"] * _W["out"])
    a["turns"] = len(sel)
    return a


# ── the estimate ────────────────────────────────────────────────────────
def _readings(acct=None):
    """[(t, {"<group>|<window>": [remaining, resets_at]})] from the quota history, oldest first; only the rows of one
    account (gemini_usage.account_tag; untagged rows predate 25-11 and count as None), so another plan's readings never
    calibrate this one's ceiling."""
    from panes import gemini_usage as U
    out = []
    try:
        for ln in U.QUOTA_LOG.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(ln)
                if row.get("acct") != acct:
                    continue
                out.append((float(row["t"]), row["b"]))
            except (ValueError, KeyError, TypeError):
                continue
    except OSError:
        pass
    return out


def _ceiling(rows, grp, win, readings, idx=None, kept=None, sums=None):
    """(weighted tokens per 100 % of the window, n readings fitted, spread) or (None, n, None). estimate's `idx`, `kept` and
    `sums` only make it faster: the same rows summed by bisection, an earlier call's sums that still hold, this call's sums."""
    fits = {}
    for t, b in readings:
        v = b.get(f"{grp}|{win}")
        if not v or len(v) < 2 or v[0] is None or v[1] is None:
            continue
        used, resets = 1 - v[0], v[1]
        start = resets - _WINDOW_S[win]
        if used >= MIN_USED and t > start:
            key = (grp, start, t)
            got = (sums or {}).get(key) or (kept or {}).get(key) or (idx.total(start, t, grp) if idx else total(rows, start, t, grp))
            if sums is not None:
                sums[key] = got
            w = got["weighted"]
            if w > 0:
                fits[(start, w)] = (t, w / used)       # the same counted total read again is one fit, the newest
    fits = [c for _, c in sorted(fits.values())[-MAX_FITS:]]
    if not fits:
        return None, 0, None
    med = statistics.median(fits)
    spread = round((max(fits) - min(fits)) / med, 2) if len(fits) > 1 and med else 0.0
    return round(med), len(fits), spread


def estimate(now=None, rows=None, quota=None):
    """One entry per quota bucket: the official reading, what was counted since it, and the
    estimate now. {"ok", "note", "buckets": [...]}. Uses the cached /usage reading; runs nothing."""
    from panes import gemini_usage as U
    now = time.time() if now is None else now
    rows = turns() if rows is None else rows
    q = quota if quota is not None else U.quota()
    if not q.get("ok"):
        return {"ok": False, "error": q.get("error"), "counted_turns": len(rows)}
    readings = _readings(q.get("acct"))
    with _FITS_LOCK:
        out = _buckets(rows, q, readings, now)
    return {"ok": True, "now": now, "counted_turns": len(rows), "unreadable_files": _CACHE.get("_bad", 0),
            "published_limits": None,
            "note": "Google publishes no numeric limit (antigravity.google/docs/plans); the ceiling is fitted "
                    "from /usage readings. Counted covers this machine only.", "buckets": out}


def _buckets(rows, q, readings, now):
    out, sums = [], {}
    idx, kept = _kept(rows)
    for g in q["groups"]:
        for b in g["buckets"]:
            win = b["window"]
            resets = b.get("resets_at")
            ceil, n, spread = _ceiling(rows, g["name"], win, readings, idx, kept, sums)
            counted = idx.total(resets - _WINDOW_S[win], now, g["name"]) if resets is not None else _sum([])
            since = idx.total(q["t"], now, g["name"])
            est = None
            if ceil and b.get("used_pct") is not None:
                est = b["used_pct"] + 100 * since["weighted"] / ceil
                est = round(max(b["used_pct"], min(100.0, est)), 1)
            out.append({"group": g["name"], "window": win, "official_pct": b["used_pct"], "read_at": q["t"],
                        "resets_at": b["resets_at"], "counted": counted, "since_reading": since,
                        "ceiling": ceil, "fits": n, "spread": spread, "estimate_pct": est,
                        "reliable": bool(ceil) and n >= 3 and (spread or 0) <= 0.5})
    _FITS.update(idx=idx, sums=sums)            # only the sums this call used: the memo never outgrows the readings
    return out


# ── before / after, for a benchmark ─────────────────────────────────────
def snap(label=None, fresh=True):
    """The weekly and 5 h official numbers right now (a real `/usage` unless fresh=False), and the
    counted totals of every agy call to this moment. Saved under gemini-snaps/<label>.json."""
    from panes import gemini_usage as U
    q = U.quota(force=fresh, wait=True) if fresh else U.quota()
    rows = turns()
    s = {"t": round(time.time(), 3), "label": label, "official": [], "counted_all": {},
         "quota_error": None if q.get("ok") else q.get("error")}
    if q.get("ok"):
        s["official_t"] = q["t"]
        s["acct"] = q.get("acct")
        s["stale"] = q.get("stale", False)
        for g in q["groups"]:
            for b in g["buckets"]:
                s["official"].append({"group": g["name"], "window": b["window"], "used_pct": b["used_pct"],
                                      "remaining": b["remaining"], "resets_at": b["resets_at"]})
    for g in ("Gemini Models", "Claude and GPT models"):
        s["counted_all"][g] = total(rows, 0, None, g)
    if label:
        SNAPS.mkdir(parents=True, exist_ok=True)
        (SNAPS / f"{label}.json").write_text(json.dumps(s, indent=1), encoding="utf-8")
    return s


def _load_snap(x):
    if isinstance(x, dict):
        return x
    p = Path(x)
    return json.loads((p if p.exists() else SNAPS / f"{x}.json").read_text(encoding="utf-8"))


def delta(a, b, rows=None):
    """After minus before: the official used-% change per bucket, and every agy call counted between
    the two snapshots (all callers on this machine). `reset_between` marks a bucket whose window
    rolled over or whose account changed between the snapshots, where the % change does not measure the use."""
    a, b = _load_snap(a), _load_snap(b)
    rows = turns() if rows is None else rows
    before = {(o["group"], o["window"]): o for o in a.get("official", [])}
    out = {"seconds": round(b["t"] - a["t"]), "buckets": [], "counted": {}}
    for o in b.get("official", []):
        p = before.get((o["group"], o["window"]))
        if not p:
            continue
        out["buckets"].append({"group": o["group"], "window": o["window"], "before_pct": p["used_pct"],
                               "after_pct": o["used_pct"], "delta_pct": round(o["used_pct"] - p["used_pct"], 2),
                               "reset_between": abs(o["resets_at"] - p["resets_at"]) > 60 or a.get("acct") != b.get("acct")})
    for g in ("Gemini Models", "Claude and GPT models"):
        out["counted"][g] = total(rows, a["t"], b["t"], g)
    gw = out["counted"]["Gemini Models"]["weighted"]
    wk = next((x for x in out["buckets"] if x["group"] == "Gemini Models" and x["window"] == "weekly"), None)
    if wk and gw and wk["delta_pct"] > 0 and not wk["reset_between"]:
        out["weekly_pct_per_million_weighted"] = round(wk["delta_pct"] / gw * 1e6, 3)
    out["note"] = ("official % moves in ~0.1 % steps: a short run may read 0.0; compare counted tokens, "
                   "and take snap 'after' only once every agy process of the run has ended")
    return out


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "estimate"
    if cmd == "snap":
        print(json.dumps(snap(argv[2] if len(argv) > 2 else None), indent=1))
    elif cmd == "delta" and len(argv) > 3:
        print(json.dumps(delta(argv[2], argv[3]), indent=1))
    elif cmd == "estimate":
        print(json.dumps(estimate(), indent=1))
    elif cmd == "turns":
        rows = turns()
        print(json.dumps(total(rows), indent=1), len(rows), "calls,", _CACHE.get("_bad", 0), "unreadable files")
    else:
        print("usage: gemini_history.py snap [label] | delta <before> <after> | estimate | turns")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
