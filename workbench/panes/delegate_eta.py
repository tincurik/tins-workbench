"""Worker history for the time and cost estimates: one row per delegated worker, its time WORKING read from its own transcript.

"we need better time estimates these ones are shit". The estimate itself is panes/eta.py (v2 Addendum 2, 24-11:
a €0 TF-IDF neighbour predictor with recency weighting that refits itself; it replaced the ridge fit, its Haiku reader
delegate_eta_sem.py and delegate_eta_eval.py that lived here). This module keeps what eta.py and the pages read:

- `history()`: one row per delegated worker. Target = time the worker spent WORKING, read from its own transcript
  (`delegate_clean.scan`, 22-10: the model generating or a tool running; no usage-limit wait, dead or hibernated gap,
  tool call left open overnight, permission wait on the owner, compaction, idle wait between wakes or cache-warm ping; the
  account-wide limit windows are taken out of every worker). The status ledger (`child_agents.active`) trusted the pane's
  status and counted three overnight idlers as ~800 min each; it stays in the row as `worked_ledger`, and is the fallback
  for a transcript without timestamps. Kept per row: kind, model, effort, the orchestrator's estimate, the estimate really
  issued, brief features and text, sends-back, usage-limit pauses, dollars. Read from the transcripts once and cached; a worker
  that was cancelled or died mid-work, or is still running, is not a finished sample.
- `sample_flags` / `delegate_eta.py audit`: the guard (outlier against its kind's median, counted time inside a limit window,
  ledger-only time); `delegate.py start` warns once per flagged sample (`unseen`).
- `eta_line_health`, `history_health`: the guards `delegate.py start` prints when the history or the worker ETA line is lost.
- `self_calibrated`: a worker's own `ETA: N min` line, calibrated on the workers that wrote one.
- `calibration(items)`: how truthful a set of estimates was (delegation_view's page).
"""
import json
import math
import os
import atomic
import re
import sys
import threading
import time
from pathlib import Path

if __package__:                                   # inside the server (panes/) or `from panes import delegate_eta`
    from . import model_routing
    from .child_agents import ledger
    from . import delegate_clean
else:                                             # python workbench/panes/delegate_eta.py report
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from panes import model_routing  # noqa: E402
    from panes.child_agents import ledger  # noqa: E402
    from panes import delegate_clean  # noqa: E402

STATE = Path(os.environ.get("WB_DELEGATE_STATE") or Path.home() / ".claude" / "workbench-agent")
CHILDREN = STATE / "children.json"
CACHE = STATE / "delegate-eta.json"          # per-worker brief features and sends-back, read from transcripts once
MIN_SECONDS = 60.0                           # a worker that "took" 5 s still took a minute of somebody's attention
TEXT_CHARS = 3000                            # the head of each brief kept for the text side (panes/eta.py)
MIN_FIT = 8                                  # the history guard's unit (HISTORY_LOST_AFTER)
PATH_RE = re.compile(r"[\w./\\-]+\.(?:py|js|css|html|md|json|jsonl|sh|toml|ya?ml|txt|ipynb|cmd)\b", re.I)
GPU_RE = re.compile(r"\b(gpuq|slurm|sbatch|cuda|vram|fine-?tun\w*|benchmarks?|training run|tok/s)\b", re.I)
PROBE_RE = re.compile(r"\b(probe|playwright|screenshot|scratch|phone|headless|browser)\b", re.I)
TEST_RE = re.compile(r"\b(unittest|pytest|tests?)\b", re.I)
STEP_RE = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+\S", re.M)
PREAMBLE_RE = re.compile(r"\A.*?on (?:the owner's|his) behalf\.\s*", re.S)
# A message to a worker that is not part of its task: a wake, a status ping, a cache warm, a "continue", a one-word reply.
AUTO_SEND_RE = re.compile(r"\A\s*(\[|/compact|continue|cache warm|the workbench server was restarted|heads-up: tin is "
                          r"shutting|the server is back|new rule \(tin\): if a wake|reply with exactly|<)", re.I)
MIN_SCOPE_CHARS = 40                         # shorter is "yes", "go", "done?": not a change of scope
SCOPE_MARK = "\n\nScope added later:\n"       # what the expanded spec puts between the brief and the orchestrator's sends
SCOPE_SEND_CHARS, SCOPE_MAX = 800, 6         # kept per send, and how many sends
SELF_ETA_RE = re.compile(r"(?im)^\s*(?:\*\*)?ETA(?:\*\*)?\s*[:=]\s*(?:\*\*)?\s*~?(\d+(?:\.\d+)?)\s*(h|hr|hours?|min|minutes?|m)\b")
SPEC = "brief"                               # the text a worker is judged by: "brief" (what the start estimate can know) or "expanded" (brief + scope sends)
CACHE_VERSION = 2                            # bump to re-read the transcripts for a new field
LIMITS_SAVE_S = 600                          # a cache write for `_limits` alone waits this long after the last one: every live transcript that grew rewrote 12.6 MB a minute (02-12)
_LIMITS = {}                                 # cache file -> its `_limits` as this process last read them, so one not saved yet is not read again
_LIMITS_LOCK = threading.Lock()


# ── the brief, as numbers ────────────────────────────────────────────────

def brief_features(brief):
    """Numbers read from a brief (the same function runs on history and on the brief being started)."""
    text = PREAMBLE_RE.sub("", str(brief or ""), count=1)
    esc = (model_routing.load().get("escalate") or {}).get("match")
    return {"chars": len(text),
            "files": len({p.lower() for p in PATH_RE.findall(text)}),
            "core": int(bool(esc and re.search(esc, text, re.I))),
            "gpu": int(bool(GPU_RE.search(text))),
            "probe": int(bool(PROBE_RE.search(text))),
            "tests": int(bool(TEST_RE.search(text))),
            "steps": len(STEP_RE.findall(text))}


# ── history ──────────────────────────────────────────────────────────────

def _load(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def scope_send(text):
    """True for a message that changes or adds to the task (an orchestrator's or the owner's instruction), not a wake or a ping."""
    t = str(text or "").strip()
    return len(t) >= MIN_SCOPE_CHARS and not AUTO_SEND_RE.match(t)


def _num(v, cast):
    """A transcript's number, 0 when it is not one (a result line with `"cost": "n/a"` must not drop the whole history)."""
    try:
        return cast(v or 0)
    except (TypeError, ValueError, OverflowError):
        return cast(0)


def _read_transcript(key, state):
    """Everything the fit reads from a worker's own transcript, in one pass: the brief, how many messages followed it, the
    ones that changed its scope, what it cost (the `result` event of every turn), the ETA lines it wrote. None when gone."""
    path = Path(state) / f"{key}.jsonl"
    out = {"brief": None, "users": 0, "scope": [], "usd": 0.0, "tok_out": 0, "tok_in": 0, "cache_read": 0, "cache_write": 0,
           "turns": 0, "eta": []}
    try:
        with open(path, "rb") as fh:
            for line in fh:
                head = line[:24]
                if b'"kind": "user"' in head or b'"kind":"user"' in head:
                    kind = "user"
                elif b'"kind": "result"' in head or b'"kind":"result"' in head:
                    kind = "result"
                elif (b'"kind": "text"' in head or b'"kind":"text"' in head) and b"ETA" in line:
                    kind = "text"
                else:
                    continue
                try:
                    o = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    try:
                        o = json.loads(line.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                if not isinstance(o, dict): continue
                if kind == "user":
                    out["users"] += 1
                    text = str(o.get("text") or "")
                    if out["brief"] is None:
                        out["brief"] = text
                    elif scope_send(text) and len(out["scope"]) < SCOPE_MAX:
                        out["scope"].append(text.strip()[:SCOPE_SEND_CHARS])
                elif kind == "result":
                    out["usd"] += _num(o.get("cost"), float)
                    out["turns"] += _num(o.get("num_turns"), int)
                    for a, b in (("tok_out", "tok_out"), ("tok_in", "tok_in"), ("cache_read", "cache_read"),
                                 ("cache_write", "cache_write")):
                        out[a] += _num(o.get(b), int)
                else:
                    for m in SELF_ETA_RE.finditer(str(o.get("text") or "")):
                        unit = m.group(2).lower()
                        mult = 3600 if unit.startswith("h") else 60
                        out["eta"].append((o.get("t"), float(m.group(1)) * mult))
    except OSError:
        return None
    return out


def expanded_text(text, scope):
    """The spec with every later scope message appended: what the worker was really asked to do."""
    return text + SCOPE_MARK + "\n---\n".join(scope) if scope else text


def _tail(ev):
    """Where the trailing `dead` / `cancelled` events start. A cancel after the worker had stopped is a tidy-up, not an
    interruption (27-10: a cleanup cancelled ~475 workers that had reported long before, and the fit lost all of them)."""
    i = len(ev)
    while i and isinstance(ev[i - 1], dict) and ev[i - 1].get("status") in ("dead", "cancelled"):
        i -= 1
    return i


def _finished(r):
    """A worker whose last real event before any trailing reap or cancel is an idle stop: it reported. Cancelled while
    running, still running, or killed mid-work is not."""
    ev = r.get("events") or []
    i = _tail(ev)
    if (r.get("cancelled") or r.get("status") == "cancelled") and not any(isinstance(e, dict) and e.get("status") == "cancelled" for e in ev[i:]):
        return False                                 # a cancel with no event to place it: keep it out, as before
    return i > 0 and isinstance(ev[i - 1], dict) and ev[i - 1].get("status") == "idle"


def guess_of(d):
    """The orchestrator's own guess for a worker (seconds), or None. Rows from before 2026-10-09 kept it as
    `estimate`; since then `estimate` is the fitted median and the guess, if given, is `guess`."""
    g = d.get("guess") if "estimate_p80" in d else d.get("estimate")
    return g if isinstance(g, (int, float)) and g > 0 else None


def finish_at(r):
    """When a worker stopped working: its last event, not counting the reaper's `dead` or a cancel that follows an idle or
    limit (a finished pane is reaped and tidied long after it reported; `took` used to run on to that)."""
    ev = r.get("events") or []
    if not ev:
        return None
    i = _tail(ev)
    if i == len(ev):
        return ev[-1]["at"]
    if i and ev[i - 1]["status"] in ("idle", "limited"):
        return ev[i - 1]["at"]
    return ev[i]["at"]                               # stopped mid-work: when it died or was cancelled, whichever came first


def _spans(r):
    """(limit pauses, seconds spent in them) from the events."""
    n, secs, since = 0, 0.0, None
    for e in r.get("events") or ():
        if not isinstance(e, dict): continue
        t = e.get("since", e.get("at"))
        if not isinstance(t, (int, float)): continue
        if e.get("status") == "limited" and since is None: n, since = n + 1, t
        elif e.get("status") != "limited" and since is not None: secs, since = secs + max(0, t - since), None
    return n, round(secs)


def _clean(key, state, c):
    """(the transcript scan (`delegate_clean.scan`, own limit windows only) of a finished worker, whether `c` changed). Kept in
    its cache entry and redone when the transcript has grown since (a worker that was resumed and finished again)."""
    path = Path(state) / f"{key}.jsonl"
    try:
        size = path.stat().st_size
    except OSError:
        return None, False
    old = c.get("clean")
    if old is not None and old.get("size") == size:
        return old.get("scan"), False
    c["clean"] = {"size": size, "scan": delegate_clean.scan(path)}
    return c["clean"]["scan"], True


def _mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _size(key, state):
    try:
        return (Path(state) / f"{key}.jsonl").stat().st_size
    except OSError:
        return None


def _children_all(path, since=None):
    """The live registry plus the archive beside it (child_agents.history); a file that is not a registry reads as {}."""
    raw = _load(path, {})
    live = raw.get("children") if isinstance(raw, dict) and isinstance(raw.get("children"), dict) else {}
    try:
        if __package__: from .child_agents import history
        else: from child_agents import history
        return history(path, since=since, live_rows=live) if live else live
    except Exception:                                       # noqa: BLE001 - the live rows alone are a smaller fit, not a failure
        return {k: v for k, v in live.items() if isinstance(v, dict) and (since is None or (v.get("created") or 0) >= since)}


def history(children_path=None, state=None, cache_path=None, write_cache=True, spec=None, since=None, features=True):
    """Every delegated worker as a row; `finished` marks the ones that can be fitted. `spec` "expanded" (`SPEC` is "brief": the
    ways of handling them scored within noise of each other, REPORT.md): a worker whose scope grew by later messages is described by its brief plus those messages (`text`, `feat`), the way the owner
    reads a task that kept growing (20-10: "including the full expanded task as the spec"); "brief": the first message only.
    `scope_sends` counts those messages either way."""
    spec, state = spec or SPEC, Path(state or STATE)
    ch = _children_all(children_path or CHILDREN, since=since)
    cache_file = Path(cache_path or CACHE)
    raw_cache = _load(cache_file, {})
    cache = raw_cache if isinstance(raw_cache, dict) else {}
    wcache = cache["_limits"] = cache.get("_limits") if isinstance(cache.get("_limits"), dict) else {}
    with _LIMITS_LOCK: wcache.update(_LIMITS.get(str(cache_file), {}))
    windows, moved = delegate_clean.all_windows(state, wcache, since=since)
    with _LIMITS_LOCK: _LIMITS[str(cache_file)] = dict(wcache)
    dirty, rows = False, []
    for key, r in ch.items():
        d = r.get("delegate") if isinstance(r, dict) else None
        if not isinstance(d, dict): continue
        fin = _finished(r)
        c = cache.get(key) if isinstance(cache.get(key), dict) else None
        size = _size(key, state) if c is None or "stopped" in c else None
        if c is None or ((fin or "stopped" in c) and c.get("v") != CACHE_VERSION) or ("stopped" in c and c["stopped"] != size):
            t = _read_transcript(key, state)
            brief = t["brief"] if t else None
            body = PREAMBLE_RE.sub("", str(brief if brief is not None else d.get("brief") or ""), count=1)
            scope = t["scope"] if t else []
            need_feat = features or write_cache
            feat = brief_features(body) if need_feat else None
            feat_x = (brief_features(expanded_text(body, scope)) if scope else feat) if need_feat else None
            c = {"v": CACHE_VERSION, "feat": feat, "feat_x": feat_x,
                 "sends": max(0, t["users"] - 1) if t else None, "full": brief is not None, "text": body[:TEXT_CHARS],
                 "scope": scope, "usd": round(t["usd"], 4) if t else None,
                 "tok": {k: t[k] for k in ("tok_out", "tok_in", "cache_read", "cache_write", "turns")} if t else None,
                 "eta": t["eta"] if t else []}
            if not fin and (r.get("cancelled") or r.get("status") in ("dead", "cancelled")):
                c["stopped"] = size                  # never reported: kept while its transcript stays this long (240 of them, 77 MB, were read on every pass)
            if fin or "stopped" in c:                # a running worker's transcript is still growing
                cache[key], dirty = c, True
        scope = c.get("scope") or []
        grown = spec == "expanded" and bool(scope)
        led = ledger(r)[0]
        sc = None
        if fin:                                      # worked time from the transcript (panes/delegate_clean.py); the ledger when it has no timestamps
            sc, changed = _clean(key, state, c)
            if changed:
                cache[key], dirty = c, True
            sc = delegate_clean.apply(sc, windows)
        worked = sc["worked_s"] if sc else led
        routed = d.get("routed") or {}
        brief_for_kind = d.get("brief") or ""
        kind = routed.get("kind") or model_routing.classify(brief_for_kind)
        model = d.get("model") or ""
        limits, limit_s = _spans(r)
        rows.append({"key": key, "name": d.get("name"), "created": r.get("created"), "kind": kind, "model": model,
                     "effort": d.get("effort"), "serves": d.get("serves"), "board": d.get("board"), "estimate": guess_of(d), "issued": d.get("estimate_p80") and d.get("estimate"),
                     "issued_p80": d.get("estimate_p80"), "worked": worked,
                     "worked_ledger": led, "excl": sc["excl"] if sc else None, "spans": sc["spans"] if sc else None,
                     "worked_src": "transcript" if sc else "ledger",
                     "took": d.get("took"), "limits": limits, "limit_s": limit_s, "sends": c.get("sends"),
                     "feat": c["feat_x"] if grown else c["feat"],
                     "text": expanded_text(c.get("text") or "", [x[:SCOPE_SEND_CHARS] for x in scope])[:TEXT_CHARS + 1800] if grown else c.get("text"),
                     "scope_sends": len(scope), "spec": "expanded" if grown else "brief",
                     "usd": c.get("usd") if fin else None, "tok": c.get("tok"),
                     "self_eta": c["eta"][0][1] if c.get("eta") else None, "self_eta_at": c["eta"][0][0] if c.get("eta") else None,
                     "finish": finish_at(r) or ((r.get("created") or 0) + worked), "finished": fin and worked > 0,
                     "y": math.log(max(worked, MIN_SECONDS)) if fin and worked > 0 else None})
    if write_cache and (dirty or moved and time.time() - _mtime(cache_file) >= LIMITS_SAVE_S):
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_text(cache_file, json.dumps(cache))
        except OSError:
            pass
    rows.sort(key=lambda r: r["created"] or 0)
    return rows


# ── quantiles ───────────────────────────────────────────────────────────

def quantile(v, q):
    v = sorted(v)
    if not v:
        return 0.0
    pos = q * (len(v) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def finished_rows(**kw):
    """The finished workers (a time to learn from)."""
    return [r for r in history(**kw) if r.get("y") is not None]


def sample_flags(rows, state=None, problems_only=True):
    """The guard (panes/delegate_clean.audit) over the samples a fit trains on: [{key, name, worked, why, problem}], the ones
    that would skew an estimate (a worked time far above its kind's median, or counted time inside a usage-limit window, or
    a time nothing could check against a transcript). `problems_only=False` adds the ones the transcript already corrected."""
    try:
        windows, _ = delegate_clean.all_windows(Path(state or STATE), _load(CACHE, {}).get("_limits"))
    except Exception:                                # noqa: BLE001 - the guard is advice
        windows = []
    return [f for f in delegate_clean.audit(rows, windows) if f["problem"] or not problems_only]


FLAGS_SEEN = STATE / "delegate-eta-flags.json"   # {worker key: when the guard first flagged it}: `start` warns once per sample


def unseen(flags, path=None, mark=True):
    """The flags the guard has not shown before; marks them seen (`mark`), so `delegate.py start` warns once per sample, not on every start."""
    path = Path(path or FLAGS_SEEN)
    raw = _load(path, {})
    seen = raw if isinstance(raw, dict) else {}
    new = [f for f in flags if f["key"] not in seen]
    if new and mark:
        now = time.time()
        seen.update({f["key"]: now for f in new})
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_text(path, json.dumps(seen))
        except OSError:
            pass
    return new


# ── the worker's own ETA line ────────────────────────────────────────────────
# have the agent that is doing the work state its ETA once oriented, and calibrate that. The preamble asks for
# `ETA: <N> min` (panes/delegation.py WORKER); history() parses the first such line into `self_eta`. Calibrated like any
# other predictor (slope + bias in log space, then the p50/p80 offsets of its own forward errors) once SELF_MIN workers have
# one; before that the time fit stands. No worker had written one when this was built, so the first numbers come later:
# `delegate_eta.py report --full` adds its row as soon as there are enough.

SELF_MIN = 30
ETA_ASKED_SINCE = 1792527917.0  # the preamble asked for an ETA line from this moment
ETA_BROKEN_AFTER = 10                        # this many workers since then and none wrote a parseable line: the instruction is lost


def eta_line_health(rows=None, **kw):
    """{started, with_line, broken}: of the workers started since the preamble asks for the line, how many wrote one that
    `SELF_ETA_RE` reads. `broken` when ETA_BROKEN_AFTER of them finished and none did: the instruction or the parse is lost
    and the calibration would wait forever (`delegate.py start` warns, `report` prints it)."""
    rs = history(**kw) if rows is None else rows
    new = [r for r in rs if (r.get("created") or 0) >= ETA_ASKED_SINCE and r.get("finished")]
    got = [r for r in new if r.get("self_eta")]
    return {"started": len(new), "with_line": len(got), "broken": len(new) >= ETA_BROKEN_AFTER and not got}


HISTORY_LOST_AFTER = 5 * MIN_FIT             # this many delegated workers and under a quarter of them count as finished: the history is lost


def history_health(rows=None, **kw):
    """{workers, finished, broken}: `broken` when HISTORY_LOST_AFTER workers are on record and under a quarter count as finished
    (about 85% normally). 27-10: a cleanup cancelled ~475 workers that had long reported, `_finished` dropped them, the fit
    saw 4 and every `delegate.py start` said "no estimate" with nothing to say why (`delegate.py start` now warns)."""
    rs = history(**kw) if rows is None else rows
    done = sum(1 for r in rs if r.get("finished"))
    return {"workers": len(rs), "finished": done, "broken": len(rs) >= HISTORY_LOST_AFTER and done * 4 < len(rs)}


def self_calibrated(stated_s, kind="build", rows=None, **kw):
    """The worker's stated ETA (seconds) as {median, p80, n}: its stated time moved by the median and 80th percentile of
    log(actual / stated) over the newest workers that wrote one; {"n": samples, "need": SELF_MIN, "median": None} while there are
    too few."""
    rs = finished_rows(**kw) if rows is None else [r for r in rows if r.get("y") is not None]
    rs = sorted([r for r in rs if r.get("self_eta")], key=lambda r: r.get("created") or 0)
    if len(rs) < SELF_MIN:
        return {"n": len(rs), "need": SELF_MIN, "median": None, "p80": None}
    res = [r["y"] - math.log(max(MIN_SECONDS, r["self_eta"])) for r in rs[-200:]]
    mid = stated_s * math.exp(quantile(res, 0.5))
    return {"n": len(rs), "need": SELF_MIN, "median": mid, "p80": max(mid, stated_s * math.exp(quantile(res, 0.8)))}



def calibration(items):
    """items: (actual seconds, median, p80 or None) -> how truthful they are. `under_median` should be ~50, `under_p80`
    ~80; `ratio` = median of actual / predicted (1.0 = unbiased, <1 = the estimates run long); `factor` = typical
    error (median of max(actual/pred, pred/actual))."""
    items = [(max(a, MIN_SECONDS), m, p) for a, m, p in items if m and m > 0]
    if not items:
        return None
    logs = [math.log(a / m) for a, m, _ in items]
    p80 = [a <= p for a, _, p in items if p]
    return {"n": len(items), "under_median": round(100 * sum(1 for e in logs if e <= 0) / len(logs)),
            "under_p80": round(100 * sum(p80) / len(p80)) if p80 else None,
            "ratio": round(math.exp(quantile(logs, 0.5)), 2), "factor": round(math.exp(quantile([abs(e) for e in logs], 0.5)), 2)}


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="delegate_eta.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    au = sub.add_parser("audit", help="samples whose worked time looks polluted (a limit wait, a dead or hibernated gap, an "
                                      "overnight idler) or was corrected from the transcript; exit 1 on a problem")
    au.add_argument("--json", action="store_true")
    au.add_argument("--ack", action="store_true", help="mark every flagged sample as seen (`delegate.py start` warns about new ones only)")
    sub.add_parser("report", help="the estimate's forward truth (panes/eta.py report)")
    args = ap.parse_args(argv)
    if args.cmd == "report":
        try:
            from . import eta
        except ImportError:
            from panes import eta
        return eta.main(["report"])
    rows = finished_rows(write_cache=False)
    flags = sample_flags(rows, problems_only=False)
    if args.ack:
        print(f"acknowledged {len(unseen([f for f in flags if f['problem']]))} flagged samples")
        return
    if args.json:
        print(json.dumps(flags, indent=1))
    else:
        for f in flags:
            print(f"{'PROBLEM' if f['problem'] else 'fixed  '} {f['key']} {str(f['name'])[:34]:<34} " + "; ".join(f["why"]))
        print(f"{len(rows)} finished samples, {sum(f['problem'] for f in flags)} problems, "
              f"{sum(not f['problem'] for f in flags)} corrected from the transcript")
    sys.exit(1 if any(f["problem"] for f in flags) else 0)


if __name__ == "__main__":
    main()
