"""Calls that leave no transcript: `claude -p --no-session-persistence` (the deep dive found them 19-43% of Ultra's dollars).

realcost and meterwatch read transcripts, so these calls are invisible to them and a window's meter points were shared out over too
little spend. The only trace is the fleet log (`.workbench/logs/fleet`, one `res=llm` row per call). This module prices those rows as an
ESTIMATE, the way analysis/ultra-weekly-2026-11/step5b_hidden.py does (that script is the reference; the parts, in order):

  1. rows: every `res=llm` row since 26-09 00:00 UTC, except the services in SKIP (not a call, or a session that has a transcript);
     the model family comes from the row's `target`; failed rows (`outcome=fail`, `event=step_failed`) are dropped.
  2. rows with tokens: `mid` (the likely price) = tokens_in at the 1-hour write price (2x input, what a blind one-shot call pays) + tokens_out
     at list. A row that logs its turns (computer-use `n`) pays the 1-hour write once for the context it ends with (2 x tokens_in / (n + 1), the
     context grows by a step per turn) and the cache-read price for the rest: a multi-turn call is not 2x on every turn. A row that logs its own
     `$` (backward) is priced at that amount. `lo` is NOT a cache-read floor (every one of backward's 66 logged calls cost 1.2 to 30 times that):
     it is `mid` times the lowest logged/priced ratio the logged calls show (LOW_FRAC, 0.50 in the 04-11 data), so no real call falls under it.
  3. elite `read_person` rows: the CLI's own `_usd` kept in knowledge/elite/*/raw/_read, averaged over those rows (lo = mid, it is measured).
     Other elite rows (synth): output at list times (1 + the read rows' input-to-output dollar ratio); lo = that times LOW_FRAC.
  4. voice-lab rows: the mean `usd` of ~/private/voice-mail/cache/*.json per logged row (only that field is read).
  5. rows whose detail text holds `$x` (openmic, handheld) and logged no tokens: that amount.
  6. rows still unpriced: the mean of the same service and family where known, else FALLBACK for the family.
  7. kind split of every price: output side at list, the rest counts as input and writes, with the cache-read share of a multi-turn row as
     reads; rows with no token split are half and half (what library's Opus calls show, 0.46).
  8. backward logs its own `$` next to its tokens: `calibration()` compares that to the priced rows.
Step 5b's last part (tagging a row with a Max or Ultra stretch) is not needed here: windows are cut by time.

From 04-11 the going-forward count is exact (The owner: "go fix the way we count the usage time"): the `claude` shim on PATH turns on the CLI's own
OpenTelemetry log export to tools/meterwatch/otlp_sink.py, whose `api_request` event carries each call's model and tokens by kind. Those rows
(`exact`) replace the fleet-log estimate for the calls they match; the estimate stays for calls before the sink began and for any call the
sink missed (a fleet row with no exact row beside it). Only time, model, tokens, a request id, a session id and the calling script's name are
kept; no prompt, answer, e-mail or account id is ever written.

The fleet log starts 23-10 (`covered_since()`), the estimate's SINCE says 26-09: before the log's first row nothing is known, so a window that starts
earlier has a lower bound only, and realcost says so.

Everything it returns for past or unmatched calls is an estimate: callers say so on the page. Rows come out as dicts and as quota-style rows so a window's units and
the meterwatch spend include them. Nothing here raises: a missing log is no rows.
"""
import bisect
import glob
import json
import os
import atomic
import re
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROOT = Path(os.environ.get("WB_FLEET_ROOT") or REPO)        # a scratch checkout points this at the live one (its logs and knowledge)
SINCE = datetime(2026, 9, 26, 0, 0, tzinfo=timezone.utc).timestamp()
SKIP = {"radar-adopt", "meter-hunt-ab", "kgmon-agents"}
P = {"opus": (4.0, 0.20, 20.0), "sonnet": (2.0, 0.10, 10.0), "haiku": (0.50, 0.05, 2.50), "fable": (10.0, 0.25, 50.0)}   # input, read, output $/MTok
FALLBACK = {"opus": 0.05, "sonnet": 0.01, "haiku": 0.002, "fable": 0.1}
MODEL_ID = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5", "fable": "claude-fable-5-1"}
TTL_S = 300.0
LOW_FRAC = 0.5          # fallback for `lo` = LOW_FRAC x mid when no logged call is there to measure it (see _low_frac)
TURNS = {("computer-use", "model_run")}        # the rows whose `n` is the number of model turns inside the call
_CACHE = {"at": 0.0, "events": [], "files": {}}


def state_dir():
    return Path(os.environ.get("WB_METERWATCH_HOME") or Path.home() / ".claude" / "workbench-agent" / "meterwatch")


def calls_file():
    """The sink's base file; it writes `calls-YYYY-MM.jsonl` beside it (one file per month, so retention drops a whole file and never rewrites one
    the sink is appending to). Rows: {t, mo, i, w5, w1, r, o, id, sid, caller}."""
    return Path(os.environ.get("WB_OTLP_CALLS") or state_dir() / "calls.jsonl")


def month_file(t=None, base=None):
    base = Path(base or calls_file())
    return base.with_name(f"{base.stem}-{time.strftime('%Y-%m', time.gmtime(time.time() if t is None else t))}{base.suffix}")


def call_files(base=None):
    base = Path(base or calls_file())
    return sorted(glob.glob(str(base.with_name(base.stem + "*" + base.suffix))))


def prune_calls(now=None, keep_days=75, base=None):
    """Delete the month files whose last day is older than `keep_days`. The ledger (tools/meterwatch/ledger.py) calls this after it wrote the minutes
    it absorbed, so a row is never dropped before it is in the ledger; a whole file goes, never part of one. Returns the files removed."""
    now = time.time() if now is None else now
    gone = []
    for f in call_files(base):
        m = re.search(r"-(\d{4})-(\d{2})[.][^.]+$", f)
        if not m:
            continue                                               # the legacy single file stays
        y, mo = int(m.group(1)), int(m.group(2))
        end = datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=timezone.utc).timestamp()
        if end < now - keep_days * 86400:
            try:
                os.remove(f)
                gone.append(f)
            except OSError:
                pass
    return gone


def projects_dir():
    return Path(os.environ.get("WB_METERWATCH_PROJECTS") or Path.home() / ".claude" / "projects")


def fleet_dir():
    return Path(os.environ.get("FLEETLOG_DIR") or ROOT / ".workbench" / "logs" / "fleet")


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float("inf") and v >= 0 else None          # nan, inf and negatives are not a count


def _read_file(path):
    """The res=llm rows of one fleet file that name a Claude family; cached by (mtime, size): the files are 47 MB together."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (st.st_mtime, st.st_size)
    got = _CACHE["files"].get(path)
    if got and got[0] == key:
        return got[1]
    rows = []
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if '"llm"' not in line:
                    continue
                try:                                   # one bad line costs that line (04-11 review), never the file
                    o = json.loads(line)
                    if o.get("res") != "llm" or (o.get("ts") or 0) < SINCE or o.get("service") in SKIP:
                        continue
                    target = str(o.get("target")).lower()
                    fam = next((k for k in P if k in target), None)
                    if not fam or o.get("outcome") == "fail" or o.get("event") == "step_failed":
                        continue
                    caller = o.get("caller") if isinstance(o.get("caller"), dict) else {}
                    rows.append({"t": float(o["ts"]), "service": str(o["service"]), "event": o.get("event"), "fam": fam,
                                 "seconds": _num(o.get("seconds")) or 0.0, "tin": _num(o.get("tokens_in")), "tout": _num(o.get("tokens_out")),
                                 "n": _num(o.get("n")), "detail": str(o.get("detail") or "")[:40], "cmd": str(caller.get("cmd") or "")[:120]})
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
    except OSError:
        return []
    _CACHE["files"][path] = (key, rows)
    return rows


def covered_since():
    """The time of the first row in the fleet log (every service): before it nothing is known about the calls, so an estimate for an earlier window
    is a lower bound (SINCE says 26-09, the log's first row was 23-10)."""
    first = None
    for p in sorted(glob.glob(str(fleet_dir() / "*.jsonl*"))):
        try:
            with open(p, errors="replace") as f:
                for line in f:
                    try:
                        t = float(json.loads(line)["ts"])
                    except (ValueError, KeyError, TypeError):
                        continue
                    first = t if first is None else min(first, t)
                    break
        except OSError:
            continue
    return first


def _usd_in(detail):
    """The `$x` in a row's free-text detail, or None: text like "$." or "$1.2.3" used to raise and take the whole estimate with it."""
    m = re.match(r"\$([0-9]+(?:[.][0-9]+)?)", str(detail)) or re.search(r"\$([0-9]+(?:[.][0-9]+)?)", str(detail))
    try:
        v = float(m.group(1)) if m else None
    except ValueError:
        return None
    return v if v is not None and v < 1000 else None            # one call never cost a thousand dollars: free text


def _own_usd(pattern, field):
    tot, n = 0.0, 0
    for p in glob.glob(pattern):
        try:
            with open(p, encoding="utf-8") as f:
                u = json.load(f).get(field)
        except (ValueError, OSError, AttributeError):
            continue
        if u:
            tot += float(u)
            n += 1
    return tot, n


def _low_frac(rows):
    """`lo` as a share of `mid`: the lowest logged/priced ratio of the calls that log their own `$` (backward: 66 calls, 0.50 in the 04-11 data),
    capped to [0.2, 1]. A low that a real call undercuts is not a low (04-11 review: real $0.064 against lo $0.003)."""
    ratios = [d / r["mid"] for r in rows if (d := _usd_in(r["detail"])) is not None and r["detail"].startswith("$") and r.get("mid")
              and r["src"] == "tokens"]
    return min(1.0, max(0.2, min(ratios))) if len(ratios) >= 5 else LOW_FRAC


def _price(rows):
    """Add lo, mid, ho (output side of mid), hlo (output side of lo), rs (the cache-read share of the input side) and src to each row, in list
    dollars. A row that cannot be priced costs that row, never the estimate."""
    for r in rows:
        pin, pcr, pou = P[r["fam"]]
        r["rs"] = 0.0
        if r["tin"] is not None and r["tout"] is not None:
            tin, tout = r["tin"], r["tout"]
            turns = int(r["n"]) if (r["service"], r.get("event")) in TURNS and r.get("n") and r["n"] >= 1 else 1
            written = tin if turns == 1 else min(tin, 2.0 * tin / (turns + 1))     # a context that grows by a step per turn is written once
            r["mid"] = (written * pin * 2.0 + (tin - written) * pcr + tout * pou) / 1e6
            r["rs"] = (tin - written) * pcr / max(r["mid"] * 1e6 - tout * pou, 1e-9) if turns > 1 else 0.0
            r["lo"] = None                              # set below, once the logged calls have measured it
            r["src"] = "tokens"
        else:
            r["lo"] = r["mid"] = None
            r["src"] = "none"
    frac = _CACHE["frac"] = _low_frac(rows)
    for r in rows:                                      # a call that logs its own dollars is priced at them
        if r["src"] == "tokens" and r["detail"].startswith("$") and (d := _usd_in(r["detail"])) is not None:
            r["mid_tok"], r["mid"], r["src"] = r["mid"], d, "own usd"
    elite_read = [r for r in rows if r["service"] == "elite" and "read_person" in r["cmd"]]
    elite_synth = [r for r in rows if r["service"] == "elite" and "read_person" not in r["cmd"]]
    tot, _n = _own_usd(str(ROOT / "knowledge" / "elite" / "*" / "raw" / "_read" / "*.json"), "_usd")
    out_read = sum(r["tout"] or 0 for r in elite_read) * 20 / 1e6
    ratio = max(tot / max(out_read, 1e-9) - 1, 0) if tot else 0.0
    for r in elite_read:
        r["mid"] = tot / len(elite_read) if tot else r["mid"]
        r["lo"] = r["mid"]                              # measured by the CLI itself
        r["src"] = "own usd + ratio"
    for r in elite_synth:
        out = (r["tout"] or 0) * 20 / 1e6
        r["mid"], r["lo"], r["src"] = out * (1 + ratio), out * (1 + ratio) * frac, "own usd + ratio"
    voice = [r for r in rows if r["service"] == "voice-lab"]
    vt, _vn = _own_usd(os.path.expanduser("~/private/voice-mail/cache/*.json"), "usd")
    if voice and vt:
        for r in voice:
            r["lo"] = r["mid"] = vt / len(voice)
            r["src"] = "own usd mean"
    for r in rows:
        if r["src"] == "none" and (d := _usd_in(r["detail"])) is not None:
            r["lo"] = r["mid"] = d
            r["src"] = "own usd"
    by = {}
    for r in rows:
        if r["src"] != "none":
            by.setdefault((r["service"], r["fam"]), []).append(r)
    for r in rows:
        if r["src"] == "tokens":
            r["lo"] = r["mid"] * frac
        elif r["src"] == "own usd" and r["lo"] is None:
            r["lo"] = r["mid"]
    for r in rows:
        if r["src"] == "none":
            known = by.get((r["service"], r["fam"]))
            if known:
                r["lo"] = sum(k["lo"] for k in known) / len(known)
                r["mid"] = sum(k["mid"] for k in known) / len(known)
            else:
                r["lo"] = r["mid"] = FALLBACK[r["fam"]]
            r["src"] = "fallback"
    for r in rows:
        pou = P[r["fam"]][2]
        out = (r["tout"] or 0) * pou / 1e6
        no_split = r["tout"] is None or r["tout"] == 0
        r["ho"] = r["mid"] * 0.5 if no_split else min(out, r["mid"])
        r["hlo"] = r["lo"] * 0.5 if no_split else min(out, r["lo"])
    return rows


# ---- exact rows: the CLI's own telemetry (tools/meterwatch/otlp_sink.py) ----

def _attrs(lst):
    out = {}
    for a in lst or []:
        v = a.get("value") or {}
        out[a.get("key")] = next(iter(v.values()), None) if v else None
    return out


def _int(v):
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0


MAX_TOK = 2_000_000          # one call cannot bill more of one kind than a context window holds; a row above it is forged or garbled (04-11 review)


def parse_otlp(body, stats=None):
    """The billed calls in one OTLP/JSON logs body: `api_request` events only, reduced to time, model, tokens by kind, request id, session id and
    the caller's name. Nothing else of the body is kept (no prompt, answer, e-mail, account or organisation id).
    A row with no tokens at all (an attribute the CLI renamed reads as 0) or one kind above MAX_TOK is dropped; `stats`, when given, counts
    "api" (api_request events seen), "bad" (of them dropped) and "err" (api_error events: a call that failed and billed nothing, e.g. every call
    while the weekly limit is hit, 01-12), so the sink can tell a quiet day from a CLI it no longer understands."""
    stats = stats if stats is not None else {}
    stats.setdefault("api", 0)
    stats.setdefault("bad", 0)
    stats.setdefault("err", 0)
    try:
        doc = json.loads(body)
    except (TypeError, ValueError):
        stats["unreadable"] = stats.get("unreadable", 0) + 1
        return []
    out = []
    for rl in (doc.get("resourceLogs") or []) if isinstance(doc, dict) else []:
        res = _attrs((rl.get("resource") or {}).get("attributes"))
        for sl in rl.get("scopeLogs") or []:
            for lr in sl.get("logRecords") or []:
                a = _attrs(lr.get("attributes"))
                if a.get("event.name") == "api_error":
                    stats["err"] += 1
                if a.get("event.name") != "api_request":
                    continue
                stats["api"] += 1
                if not a.get("model"):
                    stats["bad"] += 1
                    continue
                try:
                    t = datetime.fromisoformat(str(a.get("event.timestamp")).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    t = int(lr.get("timeUnixNano") or 0) / 1e9
                cw = _int(a.get("cache_creation_tokens"))
                w1, w5 = _int(a.get("cache_creation_1h_tokens")), _int(a.get("cache_creation_5m_tokens"))
                if w1 + w5 < cw:                       # a total with no split: the CLI writes the one-hour kind
                    w1 += cw - (w1 + w5)
                row = {"t": t, "mo": str(a["model"])[:80], "i": _int(a.get("input_tokens")), "w5": w5, "w1": w1,
                       "r": _int(a.get("cache_read_tokens")), "o": _int(a.get("output_tokens")),
                       "id": str(a.get("request_id") or a.get("client_request_id") or "")[:80], "sid": str(a.get("session.id") or "")[:80],
                       "caller": str(res.get("wb.caller") or "")[:60]}
                kinds = [row[k] for k in ("i", "w5", "w1", "r", "o")]
                if not any(kinds) or max(kinds) > MAX_TOK:
                    stats["bad"] += 1
                    continue
                out.append(row)
    return out


def _clean_call(r):
    """A sink row with the right shape and sane numbers, or None: one bad line costs that line, never the ledger refresh (04-11 review)."""
    if not isinstance(r, dict):
        return None
    try:
        t = float(r["t"])
        if not (t == t and 1e9 < t < 4e9):
            return None
        out = {"t": t, "mo": str(r["mo"])[:80], "id": str(r.get("id") or "")[:80], "sid": str(r.get("sid") or "")[:80],
               "caller": str(r.get("caller") or "")[:60]}
        for k in ("i", "w5", "w1", "r", "o"):
            out[k] = _int(r.get(k))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    kinds_ = [out[k] for k in ("i", "w5", "w1", "r", "o")]
    return out if any(kinds_) and max(kinds_) <= MAX_TOK else None          # no tokens, or a forged amount: not a call


def read_calls(path=None):
    """{request id: row} from the sink's files (every month file beside the base; an explicit `path` reads just that file); a damaged or absurd
    line is skipped, a repeated id keeps its first row."""
    got = {}
    for p in ([str(path)] if path else call_files()):
        try:
            with open(p, encoding="utf-8") as f:
                for n, line in enumerate(f):
                    try:
                        r = _clean_call(json.loads(line))
                    except ValueError:
                        continue
                    if r:
                        got.setdefault(r["id"] or f"{os.path.basename(p)}:{n}", r)
        except OSError:
            continue
    return got


def transcript_sessions(root=None, remember=False):
    """Session ids that have a transcript: the file stems under projects/ and the folders of subagent files; plus every id seen before, kept in
    `sessions-seen.json` when `remember` (the ledger's refresh) so a transcript Claude Code deletes later does not turn its calls into hidden ones."""
    root = Path(root or projects_dir())
    ids = set()
    try:
        for proj in root.iterdir():
            for p in proj.iterdir():
                ids.add(p.stem if p.is_file() else p.name)
    except OSError:
        pass
    seen_path = state_dir() / "sessions-seen.json"
    try:
        with open(seen_path, encoding="utf-8") as f:
            seen = set(json.load(f))
    except (OSError, ValueError):
        seen = set()
    if remember and not ids <= seen:
        try:
            seen_path.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_text(seen_path, json.dumps(sorted(seen | ids)))
        except OSError:
            pass
    return ids | seen


def hidden_rows(calls=None, root=None, remember=False, min_age_s=0.0, now=None):
    """The sink's calls whose session left no transcript (`--no-session-persistence`), oldest first. A call newer than `min_age_s` waits (a
    session's transcript may not be on disk yet)."""
    calls = read_calls() if calls is None else calls
    if not calls:
        return []
    ids = transcript_sessions(root, remember)
    now = time.time() if now is None else now
    clean = (c for c in map(_clean_call, calls.values()) if c)
    return sorted((r for r in clean if r["sid"] not in ids and r["t"] <= now - min_age_s), key=lambda r: r["t"])


def _exact_event(r):
    fam = next((k for k in P if k in str(r.get("mo")).lower()), None)
    if not fam or not any(r.get(k) for k in ("i", "w5", "w1", "r", "o")):        # no such family, or a row with no tokens: not a call
        return None
    pin, pcr, pou = P[fam]
    out = r["o"] * pou / 1e6
    total = (r["i"] * pin + r["w5"] * pin * 1.25 + r["w1"] * pin * 2.0 + r["r"] * pcr) / 1e6 + out
    return {"t": float(r["t"]), "service": r.get("caller") or "unattributed", "event": "call", "fam": fam, "seconds": 0.0, "tin": None,
            "tout": float(r["o"]), "detail": "", "cmd": "", "lo": total, "mid": total, "ho": out, "hlo": out, "src": "otlp", "exact": True,
            "caller": r.get("caller") or "", "mo": r["mo"], "tok": {k: r[k] for k in ("i", "w5", "w1", "r", "o")}}


def _stem(text):
    return re.sub(r"[^a-z0-9]", "", re.sub(r"[.](py|sh|js|mjs)$", "", str(text).lower()))


def _same_service(ev, e):
    """May the exact row `e` stand for the fleet row `ev`? When the wrapper named its caller (the script's base name), that name must be the
    fleet row's service or appear in its command: another service's call never cancels this one's estimate (04-11 review). A caller it could
    not name ("unattributed", "unknown") matches by time and model alone."""
    c = _stem(e.get("caller") or "")
    if c in ("", "unattributed", "unknown"):
        return True
    sv = _stem(ev["service"])
    return c in sv or sv in c or c in _stem(ev.get("cmd") or "")


def _join(est, exact):
    """Drop the estimated rows an exact row stands for: same family and service, within the call's own seconds (+20 s, at most 2 min) of the fleet
    row, one exact row for one estimate. The exact row takes the fleet row's service name when the shim could not name its caller. Fleet rows from
    before the sink began are all kept. Linear: the exact rows are sorted once and each estimate bisects its window (60k rows took 79 s when this
    scanned all exact rows per estimate)."""
    exact = [e for e in exact if e]
    if not exact:
        return est
    start = min(e["t"] for e in exact)
    by_fam = {}
    for e in sorted(exact, key=lambda e: e["t"]):
        by_fam.setdefault(e["fam"], ([], []))
        by_fam[e["fam"]][0].append(e["t"])
        by_fam[e["fam"]][1].append(e)
    keep = []
    for ev in est:
        if ev["t"] < start - 60 or ev["fam"] not in by_fam:
            keep.append(ev)
            continue
        pad = min(max(ev["seconds"], 5.0) + 20.0, 120.0)
        times, items = by_fam[ev["fam"]]
        i, hit = bisect.bisect_left(times, ev["t"] - pad), None
        while i < len(times) and times[i] <= ev["t"] + pad:
            if not items[i].get("matched") and _same_service(ev, items[i]):
                hit = items[i]
                break
            i += 1
        if hit is None:
            keep.append(ev)
        else:
            hit["matched"] = True
            if hit["service"] == "unattributed":
                hit["service"] = ev["service"]
    return keep


def events(now=None, refresh=False):
    """The priced no-transcript rows, oldest first. Cached for TTL_S; each file is re-read only when it changed."""
    now = time.time() if now is None else now
    if not refresh and now - _CACHE["at"] < TTL_S and _CACHE["events"]:
        return _CACHE["events"]
    rows = []
    try:
        for p in sorted(glob.glob(str(fleet_dir() / "*.jsonl*"))):
            rows += [dict(r) for r in _read_file(p)]
        rows = _price(sorted(rows, key=lambda r: r["t"]))
        exact = [e for e in map(_exact_event, hidden_rows()) if e]
        rows = sorted(_join(rows, exact) + exact, key=lambda r: r["t"])
    except Exception:                            # noqa: BLE001 - an estimate must never break the page
        rows = []
    _CACHE["at"], _CACHE["events"] = now, rows
    return rows


def kinds(ev, scenario="mid"):
    """{kind: list dollars} of one row. 'mid' is the likely price, 'lo' the low one. Kinds: w (input and writes), r (cache reads), o (output)."""
    if ev.get("exact"):                                  # the CLI's own tokens: no scenario
        pin, pcr, pou = P[ev["fam"]]
        k = ev["tok"]
        return {"o": k["o"] * pou / 1e6, "r": k["r"] * pcr / 1e6, "w": (k["i"] * pin + k["w5"] * pin * 1.25 + k["w1"] * pin * 2.0) / 1e6}
    total = ev["mid"] if scenario == "mid" else ev["lo"]
    out = ev["ho"] if scenario == "mid" else ev["hlo"]
    rest = max(total - out, 0.0)
    rs = ev.get("rs") or 0.0                             # the cache-read share of a multi-turn row's input side
    return {"o": out, "r": rest * rs, "w": rest * (1.0 - rs)}


def usd(ev, scenario="mid"):
    return ev["mid"] if scenario == "mid" else ev["lo"]


def units(ev, scenario, kind_w, family_w):
    """Meter units of one row: its kinds' dollars at the meter's weights (panes/realcost.METER_KIND and METER_FAMILY)."""
    return sum(kind_w[k] * v for k, v in kinds(ev, scenario).items()) * family_w[ev["fam"]]


def quota_row(ev, scenario="mid"):
    """(model id, [in, cw, cr, out, think, msgs, cw1h]) with the same list dollars and kinds, to price like a transcript call."""
    if ev.get("exact"):
        k = ev["tok"]
        return ev["mo"], [k["i"], k["w5"] + k["w1"], k["r"], k["o"], 0, 1, k["w1"]]
    pin, pcr, pou = P[ev["fam"]]
    k = kinds(ev, scenario)
    w1 = round(k["w"] / (pin * 2.0) * 1e6)
    return MODEL_ID[ev["fam"]], [0, w1, round(k["r"] / pcr * 1e6), round(k["o"] / pou * 1e6), 0, 1, w1]


def _pick(evs, which):
    return [e for e in (events() if evs is None else evs) if which == "all" or (which == "exact") == bool(e.get("exact"))]


def rows(scenario="mid", evs=None, which="all"):
    """The events as Q._hourly() rows (t, project, category, model, row): the project is the service, so the card names who spent them.
    `which`: "all", "exact" (the CLI's own tokens) or "est" (the fleet-log estimate)."""
    out = []
    for ev in _pick(evs, which):
        model, row = quota_row(ev, scenario)
        out.append((ev["t"], "no transcript: " + ev["service"], "hidden", model, row))
    return out


def ledger_rows(scenario="mid", evs=None, which="est"):
    """The events as meterwatch ledger rows ({t, d, mo, i, w5, w1, r, o}), so intervals.Spend counts them with the transcripts. The ledger file
    already holds the exact ones (ledger.refresh merges them), so the default adds only the estimate: "all" or "exact" would count them twice and
    must be asked for by name."""
    out = []
    for ev in _pick(evs, which):
        model, row = quota_row(ev, scenario)
        if ev.get("exact"):
            k = ev["tok"]
            out.append({"t": ev["t"], "d": 60, "mo": model, "i": k["i"], "w5": k["w5"], "w1": k["w1"], "r": k["r"], "o": k["o"]})
        else:
            out.append({"t": ev["t"], "d": 60, "mo": model, "i": 0, "w5": 0, "w1": row[6], "r": row[2], "o": row[3]})
    return out


def summary(a, b, evs=None):
    """What the estimate is, for the page: rows and list dollars (low and likely) in [a, b), and the top services."""
    got = [e for e in (events() if evs is None else evs) if a <= e["t"] < b]
    by = {}
    for e in got:
        by[e["service"]] = by.get(e["service"], 0.0) + e["mid"]
    ex = [e for e in got if e.get("exact")]
    return {"n": len(got), "usd_lo": round(sum(e["lo"] for e in got), 1), "usd_mid": round(sum(e["mid"] for e in got), 1),
            "exact_n": len(ex), "exact_usd": round(sum(e["mid"] for e in ex), 1), "est_n": len(got) - len(ex),
            "est_usd_lo": round(sum(e["lo"] for e in got if not e.get("exact")), 1),
            "est_usd_mid": round(sum(e["mid"] for e in got if not e.get("exact")), 1), "exact_since": min((e["t"] for e in ex), default=None),
            "services": [{"service": k, "usd_mid": round(v, 1)} for k, v in sorted(by.items(), key=lambda kv: -kv[1])[:5]]}


def calibration(evs=None):
    """backward logs its own `$` next to its tokens: (rows, logged $, priced mid, priced lo). The check that the token price is right."""
    got = [e for e in (events() if evs is None else evs) if e["service"] == "backward" and e["detail"].startswith("$") and "mid_tok" in e]
    logged = sum(_usd_in(e["detail"]) or 0.0 for e in got)
    return len(got), logged, sum(e["mid_tok"] for e in got), sum(e["mid_tok"] * _CACHE.get("frac", LOW_FRAC) for e in got)
