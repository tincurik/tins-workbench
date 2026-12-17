"""Pocket probe log — keeps the numbers from static/pocket-test.html, the page that measures what survives
the phone's screen turning off (mic, timers, the keep-alive audio element, Media Session).

The owner wants hands-free conversation with the phone in his pocket. Whether Chrome on Android keeps the mic and the
page alive with the screen off can only be measured on his phone, and a frozen page cannot report its own death.
So the page posts a heartbeat every 2 s and this service stamps each one with the server's own arrival time:
that stamp is the truth when the page freezes. The report is computed here, from the log, not by the page.

One run is one page session (several variants, one trial each, the latest trial wins). Lines go to
<workspace>/.workbench/pocket-probe/<run>.jsonl, already ignored by git. ROUTES and no PANE: a service, not a pane.
"""
import contextlib
import json
import re
import statistics
import threading
import time
from pathlib import Path

import core
from panes._live import keep

DIR = None                         # tests point this at a temp folder; None == <workspace>/.workbench/pocket-probe
RUN_RE = re.compile(r"[a-z0-9-]{6,40}")
MAX_LINES = 2000                   # a 180 s trial is ~95 lines; 2000 is twenty trials
MAX_LINE = 64_000
BEAT_S = 2                         # the page's heartbeat period
FREEZE_S = 6                       # a silence this long is a freeze, not a late beat
VARIANTS = {"A": "Mic only", "B": "Mic + keep-alive tone", "C": "Tone only", "D": "Pocket screen"}
MIC = {"A", "B", "D"}
PRESS = {"play", "pause", "nexttrack", "previoustrack"}

_lock = keep(globals(), "_lock", threading.Lock)   # a reload must not let two appends interleave
_count = keep(globals(), "_count", dict)           # run -> lines written, so the cap does not re-read the file per beat


def _dir():
    return Path(DIR) if DIR else Path(core.WS) / ".workbench" / "pocket-probe"


def _run(value):
    run = str(value or "")
    return run if RUN_RE.fullmatch(run) else None


def _clip(v, depth=0):
    """Bound what a page can make the server store: short strings, short lists, shallow objects."""
    if isinstance(v, str):
        return v[:300]
    if isinstance(v, bool) or v is None or isinstance(v, (int, float)):
        return v
    if depth > 3:
        return None
    if isinstance(v, list):
        return [_clip(x, depth + 1) for x in v[:200]]
    if isinstance(v, dict):
        return {str(k)[:40]: _clip(x, depth + 1) for k, x in list(v.items())[:40]}
    return str(v)[:300]


def log(q, body):
    """POST /api/pocket/probe-log {run, kind: load|start|beat|end, variant, trial, ...} -> {ok, n}."""
    b = body if isinstance(body, dict) else {}
    run = _run(b.get("run"))
    if not run:
        return {"error": "bad run id: want [a-z0-9-]{6,40}"}
    rec = _clip({k: v for k, v in b.items() if k != "run"})
    rec["kind"] = rec.get("kind") if rec.get("kind") in ("load", "start", "beat", "end") else "beat"
    if rec["kind"] != "load" and rec.get("variant") not in VARIANTS:
        return {"error": "bad variant"}
    rec["srv"] = round(time.time(), 3)
    line = json.dumps({"run": run, **rec}, separators=(",", ":"))
    if len(line) > MAX_LINE:
        return {"error": "line too long"}
    folder = _dir()
    path = folder / f"{run}.jsonl"
    with _lock:
        if run not in _count:
            try:
                with path.open(encoding="utf-8") as f:
                    _count[run] = sum(1 for _ in f)
            except OSError:
                _count[run] = 0
            while len(_count) > 256:
                _count.pop(next(iter(_count)))
        if _count[run] >= MAX_LINES:
            return {"error": f"run full ({MAX_LINES} lines): start a new run"}
        folder.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")
        _count[run] += 1
        return {"ok": True, "n": _count[run], "srv": rec["srv"]}


def _read(run):
    out = []
    with contextlib.suppress(OSError):
        for raw in (_dir() / f"{run}.jsonl").read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                if isinstance(row := json.loads(raw), dict):
                    out.append(row)
    return out


def _num(v, d=0.0):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else d


def _trial(lines, loads, now):
    """One variant's trial -> its row. Heartbeat coverage and gaps use server stamps only."""
    start = next((x for x in lines if x["kind"] == "start"), None)
    beats = [x for x in lines if x["kind"] == "beat"]
    first = start or (beats[0] if beats else lines[0])
    variant = first.get("variant")
    secs = max(1, int(_num(first.get("secs"), 180) or 180)) if start else 180
    t0 = start["srv"] if start else first["srv"] - _num(first.get("t"))
    ended = next((x for x in lines if x["kind"] == "end"), None)
    done = bool(ended) or now - t0 > secs + FREEZE_S
    stopped = int(ended["srv"] - t0) if ended and ended.get("why") == "stopped" else None
    horizon = min(secs, now - t0, *([stopped] if stopped is not None else []))

    arrivals = sorted([0.0] + [x["srv"] - t0 for x in beats if 0 <= x["srv"] - t0 <= secs + BEAT_S])
    covered = set()
    for a in arrivals:                  # each beat vouches for the two seconds before it and its own
        covered.update(s for s in range(int(a) - BEAT_S, int(a) + 1) if 0 <= s < secs)
    edges = arrivals + ([horizon] if done and arrivals[-1] < horizon else [])
    gaps = [(b - a, a, b) for a, b in zip(edges, edges[1:])]
    longest = max(gaps, default=(0.0, 0.0, 0.0))
    froze = back = None
    if longest[0] > FREEZE_S:
        froze = int(longest[1])
        back = int(longest[2]) if longest[2] in arrivals else None

    rows, events = {}, []
    for x in beats:
        for r in (x.get("rows") if isinstance(x.get("rows"), list) else ()):
            if isinstance(r, dict) and isinstance(r.get("s"), int) and not isinstance(r.get("s"), bool) and 0 <= r["s"] < secs:
                rows[r["s"]] = r
    for x in beats + ([ended] if ended else []):
        if isinstance(x.get("events"), list):
            events.extend(e for e in x["events"] if isinstance(e, dict))
    order = sorted(rows)

    def heard(r):
        return _num(r.get("frames")) > 0 and _num(r.get("rms")) > 0

    mic = variant in MIC
    audio = sum(1 for s in order if heard(rows[s])) if mic else None
    frames = sum(int(_num(rows[s].get("frames"))) for s in order) if mic else None
    quiet = None
    if mic and order:
        loud = [s for s in order if heard(rows[s])]
        last = loud[-1] if loud else -1
        tail = [s for s in order if s > last]
        if len(tail) >= 3 and (done or len(tail) >= 5):      # the last second or two may be in flight
            quiet = tail[0]
    ticks = statistics.median([_num(rows[s].get("ticks")) for s in order]) if order else None
    tone = None
    if variant in ("B", "C"):
        tone, prev = 0, None
        for s in order:
            cur = rows[s].get("cur")
            if isinstance(cur, (int, float)) and prev is not None and cur != prev:
                tone += 1
            prev = cur if isinstance(cur, (int, float)) else prev
    presses = sum(1 for e in events if str(e.get("type", "")).startswith("ms:")
                  and str(e["type"])[3:] in PRESS)
    reloaded = next((round(x["srv"] - t0) for x in loads if x["srv"] > t0 + (froze or 0)
                     and x["srv"] - t0 < secs + 600), None) if froze is not None else None

    row = {"variant": variant, "label": VARIANTS.get(variant, variant), "trial": first.get("trial"),
           "started": t0, "secs": secs, "done": done, "beats": len(beats),
           "heartbeat_s": len(covered), "longest_gap_s": round(longest[0], 1),
           "froze_at": froze, "back_at": back, "reloaded_at": reloaded, "stopped_at": stopped,
           "mic": mic, "frames": frames, "audio_s": audio, "mic_quiet_at": quiet,
           "ticks_median": ticks, "tone_s": tone, "presses": presses,
           "battery": first.get("battery"), "events": len(events)}
    row["verdict"] = verdict(row, horizon)
    return row


def verdict(r, horizon=None):
    """One line of plain words for one trial."""
    secs = r["secs"]
    if not r["done"]:
        return f"Running: {int(horizon or 0)} of {secs} s"
    if r.get("stopped_at") is not None:
        return f"Stopped at {r['stopped_at']} s. " + verdict(dict(r, stopped_at=None), horizon)
    if r["froze_at"] is not None:
        page = f"Page froze at {r['froze_at']} s"
        if r["back_at"] is not None:
            page += f", back at {r['back_at']} s"
        elif r.get("reloaded_at") is not None:
            page += f"; Chrome reloaded the tab at {r['reloaded_at']} s"
        else:
            page += " and never came back"
        if r["mic"]:
            if r["mic_quiet_at"] is not None:
                page += f"; mic died at {r['mic_quiet_at']} s"
            else:
                page += f"; mic had audio {r['audio_s']} of {secs} s"
        return page
    if r["mic"]:
        if r["audio_s"] == 0:
            return "Mic gave no audio; page kept running"
        if r["mic_quiet_at"] is not None:
            return f"Mic died at {r['mic_quiet_at']} s; page kept running"
        tone = f"; tone played {r['tone_s']} s" if r.get("tone_s") is not None else ""
        return f"Mic survived {r['audio_s']} of {secs} s{tone}"
    return f"Page ran {r['heartbeat_s']} of {secs} s; tone played {r['tone_s'] or 0} s"


def summarize(lines, now=None):
    """All lines of one run -> one row per variant, its latest trial."""
    now = time.time() if now is None else now
    good = [x for x in lines if isinstance(x, dict) and isinstance(x.get("srv"), (int, float)) and not isinstance(x.get("srv"), bool)]
    loads = [x for x in good if x.get("kind") == "load"]
    trials = {}
    for x in good:
        if x.get("kind") in ("start", "beat", "end") and x.get("variant") in VARIANTS:
            trials.setdefault((x["variant"], x.get("trial")), []).append(x)
    latest = {}
    for (variant, _), group in trials.items():
        if variant not in latest or group[0]["srv"] > latest[variant][0]["srv"]:
            latest[variant] = group
    return [_trial(latest[v], loads, now) for v in sorted(latest)]


def report(q):
    """GET /api/pocket/probe-report?run= -> {run, rows: one per variant}."""
    run = _run(((q or {}).get("run") or [""])[0])
    if not run:
        return {"error": "bad run id: want [a-z0-9-]{6,40}"}
    lines = _read(run)
    if not lines:
        return {"error": f"no such run: {run}"}
    return {"run": run, "lines": len(lines), "rows": summarize(lines)}


def runs(q):
    """GET /api/pocket/probe-runs -> {runs: [{run, mtime, lines, variants}]}, newest first."""
    folder, found = _dir(), []
    if folder.is_dir():
        for p in folder.glob("*.jsonl"):
            if RUN_RE.fullmatch(p.stem):
                with contextlib.suppress(OSError):
                    found.append((p.stat().st_mtime, p))
    out = []
    for mt, p in sorted(found, reverse=True)[:30]:
        lines = _read(p.stem)
        out.append({"run": p.stem, "mtime": round(mt), "lines": len(lines),
                    "variants": sorted({x.get("variant") for x in lines if x.get("variant") in VARIANTS})})
    return {"runs": out}


ROUTES = {"/api/pocket/probe-log": log, "/api/pocket/probe-report": report, "/api/pocket/probe-runs": runs}
