"""Worked time of a delegated worker, read from its own transcript: the time the model was generating or its tools ran.

"the one that ran over is obviously usage cutting off in the middle dont have that spoiling my metrics ffs".
The ledger in `child_agents` (running/limited/idle/dead events, debounced and capped at 100) is what `worked` came from.
It trusts the pane's status, so every stall the status did not show counted as work: a tool call or permission request
left open overnight (three burn workers read ~800 min), a limit whose event was missed, a process that died mid-turn.
The transcript has a timestamp on every record, so the time is rebuilt from it:

- the time between two consecutive records counts as work when the model was generating (no tool open, under `GEN_S`)
  or a tool was running (under `SILENT_S`); it is left out, by reason, when it is
  `idle` (a turn ended in a `result` or at a limit, or nothing was written for `GEN_S` with no tool open: waiting on the owner,
  for a held run or a wake, and the wake-up turns' own gaps),
  `limit` (inside a usage window: from the CLI's synthetic "You've hit your session limit" to the reset it names, the
  account-wide union of every worker's windows, so a worker whose own limit text was never logged is covered too),
  `compaction` (the interval that ends in a `compact` record), `permission` (a tool awaiting the owner's approval, or an
  AskUserQuestion), `restart` (a gap of over a minute that ends in a new process: dead or hibernated),
  `silent` (a tool call open over `SILENT_S`: hibernate or a hung call) or
  `auto turn` (a cache-warm, "reply with exactly" or shutdown heads-up turn: not the task).

`scan()` returns the seconds counted, every exclusion by reason, the limit windows seen, and the counted spans (what the
guard checks against the limit windows). `audit()` flags the samples that would still skew an estimate. Transcripts
without timestamps (the tests' made-up ones, very old workers) are not scanned: the caller keeps the ledger and says so.
"""
import json
import os
import re
import time
from pathlib import Path

SILENT_S = 1800                  # a tool call open this long: tools time out at 10 min, so it is hibernate or a hung call
GEN_S = 300                      # no record for this long with no tool running: not generating (99.9% of such gaps are under 130 s)
RESTART_S = 60                   # a gap ending in a new process: shorter is a quick respawn, longer is dead or hibernated time
MERGE_S = 90                     # counted spans closer than this are merged (the cache stays small)
AUTO_TURN_RE = re.compile(r"\A\s*(cache warm|reply with exactly|heads-up: tin is shutting)", re.I)
LIMIT_RE = re.compile(r"hit your (?:session|weekly|usage|\w+) limit", re.I)
RESET_RE = re.compile(r"resets\s+(\d{1,2})(?::(\d\d))?\s*(am|pm)", re.I)
ASK_TOOLS = ("AskUserQuestion",)
FLAG_RATIO = 5.0                 # audit: a sample this many times the median of its kind (and over FLAG_MIN_S) is looked at
FLAG_MIN_S = 3600
FLAG_DIFF = 1.5                  # audit: the ledger says this many times the transcript (and over DIFF_MIN_S more)
DIFF_MIN_S = 900
_END_T_RE = re.compile(rb",\s*\"t\":\s*(-?\d+(?:\.\d+)?)\}\r?\n?$")
_TOOL_RE = re.compile(rb'^\{"kind":\s*"tool",\s*"id":\s*"([^"\\]*)",\s*"name":\s*"([^"\\]*)"')
_TRES_RE = re.compile(rb'^\{"kind":\s*"tool_result",\s*"id":\s*"([^"\\]*)"')
_SIMPLE_RE = re.compile(rb'^\{"kind":\s*"(thinking|compact_text|notice|init|patch|text)"')


def _records(path):
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if isinstance(o, dict) and isinstance(o.get("t"), (int, float)) and o.get("kind"):
                    out.append(o)
    except OSError:
        return None
    return out


def _reset_at(text, hit):
    """Epoch seconds of the reset named in "resets 3:30am (Europe/Amsterdam)", the next such wall time after `hit` (local clock)."""
    m = RESET_RE.search(str(text or ""))
    if not m: return None
    hr, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    if hr > 23 or mi > 59: return None
    h = hr % 12 + (12 if ap == "pm" else 0)
    try:
        lt = time.localtime(hit)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, 0, 0, 0, -1))
    except (ValueError, OverflowError, OSError): return None
    return t if t > hit else t + 86400


def limit_windows(recs):
    """[(hit, end)] of the usage limits this transcript recorded: the CLI's synthetic limit text to the reset it names
    (else to the first user record after it, else just the hit's own turn)."""
    out = []
    for i, o in enumerate(recs):
        if o["kind"] == "text" and o.get("model") == "<synthetic>" and LIMIT_RE.search(str(o.get("text") or "")):
            hit = o["t"]
            end = _reset_at(str(o.get("text") or ""), hit)
            if end is None:
                end = next((p["t"] for p in recs[i + 1:] if p["kind"] == "user"), hit)
            out.append((hit, max(end, hit)))
    return out


def merge(windows):
    out = []
    for a, b in sorted(windows):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _outside(a, b, windows):
    """(seconds of [a, b] inside the windows, the pieces of it outside them)."""
    inside, parts, cur = 0.0, [], a
    for w0, w1 in windows:
        if w1 <= cur or w0 >= b:
            continue
        if w0 > cur:
            parts.append((cur, w0))
        inside += min(b, w1) - max(cur, w0)
        cur = max(cur, w1)
        if cur >= b:
            break
    if cur < b:
        parts.append((cur, b))
    return inside, parts


def _stream_events(path):
    """Stream `path` into compact `(t, kind, arg, flag)` tuples plus `(own_limits)` without retaining full JSON records in memory.
    Fast-extracts heavy `tool_result`/`tool`/`thinking`/`text` lines in bytes when canonical; falls back to `json.loads` otherwise."""
    events, own, pending = [], [], []
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                n = len(raw)
                m_t = _END_T_RE.search(raw, max(0, n - 64))
                if m_t is not None:
                    head = raw[:256]
                    m = _TRES_RE.match(head)
                    if m is not None:
                        events.append((float(m_t.group(1)), "tool_result", m.group(1).decode("ascii", "replace"), False))
                        continue
                    m = _TOOL_RE.match(head)
                    if m is not None:
                        name = m.group(2).decode("ascii", "replace")
                        events.append((float(m_t.group(1)), "tool", m.group(1).decode("ascii", "replace"), name in ASK_TOOLS))
                        continue
                    m = _SIMPLE_RE.match(head)
                    if m is not None:
                        k = m.group(1).decode("ascii")
                        if k != "text" or (b"<synthetic>" not in raw and b"\\u003csynthetic" not in raw):
                            events.append((float(m_t.group(1)), k, None, False))
                            continue
                try:
                    o = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    try:
                        o = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                if not isinstance(o, dict):
                    continue
                t, k = o.get("t"), o.get("kind")
                if not (isinstance(t, (int, float)) and k):
                    continue
                if k == "user":
                    if pending:
                        for hit in pending:
                            own.append((hit, max(t, hit)))
                        pending.clear()
                    events.append((t, "user", None, bool(AUTO_TURN_RE.match(str(o.get("text") or "")))))
                elif k == "text":
                    is_lim = o.get("model") == "<synthetic>" and bool(LIMIT_RE.search(str(o.get("text") or "")))
                    if is_lim:
                        end = _reset_at(str(o.get("text") or ""), t)
                        if end is not None:
                            own.append((t, max(end, t)))
                        else:
                            pending.append(t)
                    events.append((t, "text", None, is_lim))
                elif k == "tool":
                    tid = o.get("id")
                    tid = tid if isinstance(tid, (str, int, type(None))) else False
                    events.append((t, "tool", tid, o.get("name") in ASK_TOOLS))
                elif k == "tool_result":
                    tid = o.get("id")
                    tid = tid if isinstance(tid, (str, int, type(None))) else False
                    events.append((t, "tool_result", tid, False))
                else:
                    events.append((t, k, None, False))
    except OSError:
        return None, []
    for hit in pending:
        own.append((hit, hit))
    return events, own


def scan(path, windows=()):
    """{worked_s, excl: {reason: s}, limits: [(hit, end)], spans: [[a, b]], turns, records} for one worker transcript, or None
    when it has no timestamped records. `windows`: the account-wide limit windows (`merge` of every worker's own)."""
    events, own = _stream_events(path)
    if not events:
        return None
    windows = merge(list(windows) + own)
    excl, spans = {}, []
    idle_next = True                           # the gap before the next record is a wait (a turn just ended, or none began)
    auto = False                               # inside a cache-warm style turn
    pend = {}                                  # tool id -> True, the calls awaiting a result
    asked = False                              # a permission or question awaits the owner
    turns = 0

    def count(a, b):
        inside, parts = _outside(a, b, windows)
        if inside:
            excl["limit"] = excl.get("limit", 0.0) + inside
        for p0, p1 in parts:
            if spans and p0 - spans[-1][1] <= MERGE_S:
                spans[-1][1] = p1
            else:
                spans.append([p0, p1])

    prev = None
    for t, k, arg, flag in events:
        if prev is not None and t > prev:
            gap = t - prev
            reason = None
            if k == "compact":
                reason = "compaction"
            elif k == "proc" and gap > RESTART_S:
                reason = "restart"
            elif asked:
                reason = "permission"
            elif idle_next:
                reason = "idle"
            elif auto:
                reason = "auto turn"
            elif gap > (SILENT_S if pend else GEN_S):
                reason = "silent" if pend else "idle"
            if reason:
                excl[reason] = excl.get(reason, 0.0) + gap
            else:
                count(prev, t)
        # state after this record
        idle_next = False
        if k == "user":
            auto, asked = flag, False
            turns += 1
        elif k == "result":
            idle_next, auto, asked = True, False, False
            pend.clear()
        elif k == "proc":
            pend.clear()
            asked = False
        elif k == "text":
            auto = False
            if flag:
                idle_next = True               # the turn is over whatever follows
        elif k == "tool":
            if arg is not False:
                pend[arg] = True
            asked = flag
        elif k == "tool_result":
            if arg is not False:
                pend.pop(arg, None)
            asked = False
        elif k == "permission":
            asked = True
        elif k == "permission_done":
            asked = False
        prev = t
    worked = sum(b - a for a, b in spans)
    return {"worked_s": round(worked, 1), "excl": {k: round(v, 1) for k, v in excl.items()},
            "limits": own, "spans": [[round(a, 1), round(b, 1)] for a, b in spans], "turns": turns,
            "records": len(events)}


def apply(sc, windows):
    """`sc` (a `scan`) with the account-wide limit `windows` taken out of its counted spans, as a new dict."""
    if not sc or not windows:
        return sc
    spans, took = [], 0.0
    for a, b in sc["spans"]:
        inside, parts = _outside(a, b, windows)
        took += inside
        spans += [[p0, p1] for p0, p1 in parts]
    if took < 1:
        return sc
    excl = dict(sc["excl"])
    excl["limit"] = round(excl.get("limit", 0.0) + took, 1)
    return dict(sc, spans=spans, excl=excl, worked_s=round(sum(b - a for a, b in spans), 1))


def _has_synthetic(fh):
    """Fast bounded-RAM chunked scan: True if the file contains a `<synthetic>` marker anywhere."""
    tail = b""
    while True:
        chunk = fh.read(262144)
        if not chunk:
            return False
        buf = tail + chunk
        if b"synthetic" in buf and (b"<synthetic>" in buf or b"\\u003csynthetic" in buf):
            return True
        tail = chunk[-16:]


def _limit_windows_file(path):
    """Stream `path` for synthetic usage-limit windows without parsing non-synthetic lines or loading the file into RAM."""
    out, pending = [], []
    try:
        with open(path, "rb") as fh:
            if not _has_synthetic(fh):
                return []
            fh.seek(0)
            for raw in fh:
                if pending and b'"user"' in raw:
                    try:
                        o = json.loads(raw)
                    except (ValueError, UnicodeDecodeError):
                        try:
                            o = json.loads(raw.decode("utf-8", errors="replace"))
                        except ValueError:
                            o = None
                    if isinstance(o, dict) and isinstance(o.get("t"), (int, float)) and o.get("kind") == "user":
                        t = o["t"]
                        for hit in pending:
                            out.append((hit, max(t, hit)))
                        pending.clear()
                if b"<synthetic>" not in raw and b"\\u003csynthetic" not in raw:
                    continue
                try:
                    o = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    try:
                        o = json.loads(raw.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                if not (isinstance(o, dict) and isinstance(o.get("t"), (int, float)) and o.get("kind") == "text"):
                    continue
                if o.get("model") == "<synthetic>" and LIMIT_RE.search(str(o.get("text") or "")):
                    hit = o["t"]
                    end = _reset_at(str(o.get("text") or ""), hit)
                    if end is not None:
                        out.append((hit, max(end, hit)))
                    else:
                        pending.append(hit)
    except OSError:
        return []
    for hit in pending:
        out.append((hit, hit))
    return out


def all_windows(state, cache=None, since=None):
    """(the account-wide limit windows: every transcript's own, merged; whether `cache` changed). `cache` (a dict, kept by the
    caller) remembers each file's windows by size so a transcript is read once. When `since` is set, uncached transcripts older
    than `since - 2 d` by mtime are skipped so read-only windowed queries stay bounded as history grows."""
    out, changed = [], False
    cutoff = (since - 2 * 86400) if since is not None else None
    try:
        it = os.scandir(state)
    except OSError:
        return [], False
    with it:
        for ent in it:
            name = ent.name
            if not (name.startswith("wb-") and name.endswith(".jsonl")):
                continue
            try:
                st = ent.stat()
            except OSError:
                continue
            size = st.st_size
            hit = cache.get(name) if isinstance(cache, dict) else None
            if not (isinstance(hit, (list, tuple)) and len(hit) == 2 and hit[0] == size and isinstance(hit[1], list)):
                if cutoff is not None and st.st_mtime < cutoff:
                    continue
                hit = (size, [list(w) for w in _limit_windows_file(ent.path)])
                if isinstance(cache, dict):
                    cache[name], changed = hit, True
            for w in hit[1]:
                if isinstance(w, (list, tuple)) and len(w) == 2 and (since is None or w[1] >= since):
                    out.append(tuple(w))
    return merge(out), changed


def audit(rows, windows=()):
    """The finished samples worth a look, as [{key, name, worked, why: [...], problem}]. `problem` is true when the sample as
    it stands would still skew an estimate:
    - outlier: worked over FLAG_RATIO x the median of its kind (and over FLAG_MIN_S);
    - limit: counted working time that overlaps a known usage-limit window (a stall counted as work);
    - ledger-only: the transcript was unreadable or has no timestamps, so a stall the status ledger cannot see goes through;
    and false when the transcript already corrected it (`corrected`: the status ledger said far more, or less, than the
    transcript; the backfill report lists these)."""
    from statistics import median
    done = [r for r in rows if r.get("finished") and r.get("worked")]
    by_kind = {}
    for r in done:
        by_kind.setdefault(r["kind"], []).append(r["worked"])
    med = {k: median(v) for k, v in by_kind.items()}
    out = []
    for r in done:
        why, problem = [], False
        m = med.get(r["kind"]) or 0
        if m and r["worked"] > FLAG_RATIO * m and r["worked"] > FLAG_MIN_S:
            why.append(f"outlier: {r['worked'] / 60:.0f} min is {r['worked'] / m:.1f}x the {r['kind']} median ({m / 60:.0f} min)")
            problem = True
        over = sum(_outside(a, b, windows)[0] for a, b in (r.get("spans") or []))
        if over > 60:
            why.append(f"limit: {over / 60:.0f} min of its working time lies inside a usage-limit window")
            problem = True
        led = r.get("worked_ledger")
        if r.get("worked_src") == "ledger" and r["worked"] > FLAG_MIN_S / 2:
            why.append(f"ledger-only: {r['worked'] / 60:.0f} min from the status ledger, no usable transcript to check it against")
            problem = True
        elif led is not None and abs(led - r["worked"]) > DIFF_MIN_S and max(led, r["worked"]) > FLAG_DIFF * min(led, r["worked"]):
            top = sorted((r.get("excl") or {}).items(), key=lambda x: -x[1])[:3]
            why.append(f"corrected: the status ledger said {led / 60:.0f} min, the transcript {r['worked'] / 60:.0f}"
                       + (f" (left out: {', '.join(f'{k} {v / 60:.0f}' for k, v in top)})" if top else ""))
        if why:
            out.append({"key": r["key"], "name": r.get("name"), "worked": r["worked"], "why": why, "problem": problem})
    return out
