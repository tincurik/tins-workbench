"""What delegation costs: workers, the surface's hand-off and wake turns, re-read context.

"agents that I interact with myself shouldn't be the same
agents that implement; we need to track though how this increases token usage
and all the logistics regarding that." He budgets in % of the weekly meter.

No accounting of its own. Every number comes from what quota.py already keeps:

- worker totals: quota's transcript cache (token-usage.json), the files whose
  session id is the worker's (`child_sid` in children.json, plus the pane's
  current sid), subagents included, each billed message once;
- turn-level numbers (the delegate.py start turn, wake turns, the worker's
  first turn, re-read files): the same transcripts read per API call, with
  quota's rule (one message id, one tally) and its row shape;
- % of the weekly meter: weighted tokens (quota.WEIGHT) over the week cap
  quota.py inferred from the meter's own readings (quota-caps.json, "week").

Pieces:
  worker      everything the worker pane spent.
  handoff     the surface's turn that ran `delegate.py start`, from the call
              that wrote the brief (or ran the command) to the end of the turn.
  start_turn  that whole turn, triage before the hand-off included.
  wakes       surface turns started by a worker report (the completion
              outbox's wake prompt names `delegate.py send <worker>`); a wake
              carrying several reports is split evenly between them.
  checkups    surface turns started by a check-up while workers run
              (delegation.tick, prompt "[Delegation check-up]"), split evenly
              between the workers it lists. Counted in the overhead.
  reread      the worker's context built from files the surface had already
              read before it delegated: the fresh tokens (input + cache write)
              of the API call right after each such read, shared evenly among
              the tool results that call took in. Matched by path, so a read
              by `cat`/`sed` counts when the command names the file.
  first_turn  fresh tokens of the worker's first turn: brief, system prompt
              not served from cache, and everything it read to get going.

Claude panes only: Codex and Gemini workers are listed with no tokens.
"""
import json
import os
import atomic
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import _live
from . import quota as Q
from . import realcost as R
from .delegation import CHECKUP

STATE = Q.STATE
CHILDREN = STATE / "children.json"

START_RE = re.compile(r"delegate\.py(?:\s+--\S+(?:\s+[^\s-]\S*)?)*\s+start\b")
WAKE_RE = re.compile(r"delegate\.py send (wb-[0-9a-z]+)")
KEY_RE = re.compile(r"\b(wb-[0-9a-z]+)\b")
WORKER_RE = re.compile(r'"worker":\s*"([^"]+)"')
PATH_RE = re.compile(r"[\w.\-/\\:~]+\.(?:py|js|mjs|ts|md|json|jsonl|css|html|txt|toml|ya?ml|ps1|cmd|csv|ipynb)\b",
                     re.I)
READ_TOOLS = {"Read", "NotebookRead"}
SHELL_TOOLS = {"Bash", "PowerShell"}
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

# What the report reads from a transcript, and nothing more: a tool call's paths and command, the worker
# a `delegate.py start` result names, and a prompt's text only when it wakes or checks up on workers.
# Whole file contents (Write, Edit) and tool output stay on disk: 150 MB held in memory otherwise.
INPUT_KEYS = ("file_path", "notebook_path", "command")
# path -> {size, mtime, off, items, calls}; transcripts are append-only. A stopped worker's transcript keeps only its fold:
# {size, mtime, off, fold} (_reads). Kept across a reload: a save of this file dropped all 1 957 and read the parse file back (02-12).
_PARSED = _live.keep(globals(), "_PARSED", dict)
_PLOCK = _live.keep(globals(), "_PLOCK", threading.Lock)
STOPPED = ("dead", "cancelled")   # a worker whose pane is stopped (child_archive._quiet): its transcript stops growing


# ── transcripts, per API call ──────────────────────────────────────────

def _epoch(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _row(u):
    """quota._scan_file's row: [in, cw, cr, out, think, msgs, cw1h]."""
    cc = u.get("cache_creation") or {}
    cw1h = int(cc.get("ephemeral_1h_input_tokens") or 0)
    cw = max(int(u.get("cache_creation_input_tokens") or 0),
             cw1h + int(cc.get("ephemeral_5m_input_tokens") or 0))
    think = (u.get("output_tokens_details") or {}).get("thinking_tokens") or 0
    return [int(u.get("input_tokens") or 0), cw, int(u.get("cache_read_input_tokens") or 0),
            int(u.get("output_tokens") or 0), int(think), 1, min(cw1h, cw)]


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text(x.get("text") if x.get("type") == "text" else x.get("content"))
                         for x in content if isinstance(x, dict))
    return ""


def parse(path):
    """The transcript as an ordered list of items:
    {"kind": "prompt", "t", "text"}
    {"kind": "call", "t", "id", "model", "row", "tools": [{"id", "name", "input"}]}
    {"kind": "result", "t", "tool_use_id", "text"}
    One call per message id: its content blocks arrive on several lines that
    all carry the same usage (quota._scan_file).
    Transcripts are append-only: a file that grew is read from where the last
    pass stopped (whole lines only); one that shrank or was rewritten in place
    is read again from the start."""
    try:
        st = os.stat(path)
    except OSError:
        return []
    with _PLOCK:
        if not _DISK["loaded"]:
            _load_parsed()
        hit = _PARSED.get(path)
        if hit and "fold" in hit:
            hit = None                       # a stopped worker's fold holds no items: read it whole again
        if hit and hit["size"] == st.st_size and hit["mtime"] == st.st_mtime:
            return hit["items"]
        if not hit or st.st_size < hit["off"] or st.st_size == hit["size"]:
            hit = {"off": 0, "items": [], "calls": {}}
        items, calls = list(hit["items"]), hit["calls"]
        try:
            with open(path, "rb") as f:
                f.seek(hit["off"])
                data = f.read()
        except OSError:
            return []
        end = data.rfind(b"\n") + 1          # a line still being written waits for the next pass
        for n, raw in enumerate(data[:end].splitlines()):
            _parse_line(raw, items, calls)
            if n % 1000 == 999:
                time.sleep(0.001)            # let the requests this pass would hold up through
        _PARSED[path] = {"size": st.st_size, "mtime": st.st_mtime, "off": hit["off"] + end,
                         "items": items, "calls": calls}
        _DISK["dirty"] = True
        return items


# ── the parse kept on disk ─────────────────────────────────────────────
# After a restart every surface was parsed again: 4 s of CPU on 200 MB, and every other request (an
# agent pane opening, "took 2 seconds to give the real full info") waited behind it.
PARSE_FILE = STATE / "delegation-parse.jsonl"   # a header line, then one [path, entry] line per transcript
PARSE_V = 1                                     # bump when what _parse_line keeps changes
SAVE_EVERY = 600.0
STALE_TMP_S = 3600.0                            # orphaned atomic._tmp files older than 1 h are swept
_TMP_SUFFIX = ".tmp"
_DISK = _live.keep(globals(), "_DISK", lambda: {"loaded": False, "dirty": False, "saved": 0.0})
_SLOCK = _live.keep(globals(), "_SLOCK", threading.Lock)   # a save thread releases the lock it took, across a reload too


def _sweep_stale_tmps(max_age=STALE_TMP_S, now=None, exclude=None):
    """Remove orphaned PARSE_FILE.*.tmp files older than `max_age` seconds (e.g. daemon save killed on restart)."""
    now = time.time() if now is None else now
    prefix = PARSE_FILE.name + "."
    skip = os.fspath(exclude) if exclude else None
    removed = 0
    try:
        with os.scandir(PARSE_FILE.parent) as it:
            entries = [e for e in it if e.name.startswith(prefix) and e.name.endswith(_TMP_SUFFIX)]
    except OSError:
        return 0
    for e in entries:
        if skip and e.path == skip:
            continue
        try:
            st = e.stat(follow_symlinks=False)
            if now - st.st_mtime >= max_age:
                os.unlink(e.path)
                removed += 1
        except OSError:
            pass
    return removed


def _load_parsed():
    """_PARSED as the last server left it; parse() checks each entry against its file. Under _PLOCK."""
    _DISK["loaded"] = True
    _sweep_stale_tmps()
    try:
        with open(PARSE_FILE, encoding="utf-8") as f:
            try:
                if json.loads(f.readline() or "{}").get("v") != PARSE_V:
                    return
            except (ValueError, AttributeError):
                return
            for n, line in enumerate(f):
                try:
                    path, rec = json.loads(line)
                    if "fold" in rec:
                        fold, canon = rec["fold"], {}
                        _PARSED.setdefault(path, {"size": rec["size"], "mtime": rec["mtime"], "off": rec["off"], "fold": {
                            "first_turn": fold["first_turn"], "startup": fold["startup"],
                            "reads": [(share, _canon(tails, canon)) for share, tails in fold["reads"]]}})
                        continue
                    rec = {"size": rec["size"], "mtime": rec["mtime"], "off": rec["off"], "items": rec["items"]}
                    rec["calls"] = {it["id"]: it for it in rec["items"] if it["kind"] == "call"}
                    for c in rec["calls"].values():
                        for t in c["tools"]:
                            if "_tails" in t:
                                t["_tails"] = set(t["_tails"]) or _NO_TAILS
                            _slim(t)              # a file an older server saved still carries every command
                except (ValueError, KeyError, TypeError):
                    continue
                _PARSED.setdefault(path, rec)
                if n % 4 == 3:
                    time.sleep(0.001)
    except OSError:
        return


def _save_soon():
    """The parse to disk once it changed: at once the first time, then at most every SAVE_EVERY."""
    if not _DISK["dirty"] or (_DISK["saved"] and time.time() - _DISK["saved"] < SAVE_EVERY):
        return
    if _SLOCK.acquire(blocking=False):
        try:
            threading.Thread(target=_save_parsed, daemon=True, name="delegation-save").start()
        except RuntimeError:
            _SLOCK.release()


def _entry_line(p, r):
    """One transcript's line of PARSE_FILE. Under _PLOCK: a later pass may add tools to a call that is still arriving."""
    key = "fold" if "fold" in r else "items"
    return json.dumps([p, {"size": r["size"], "mtime": r["mtime"], "off": r["off"], key: r[key]}],
                      default=sorted) + "\n"           # a tool's _tails set goes down as a sorted list


def _save_parsed():
    """Streamed a transcript at a time. Copying every entry and joining one string first held 740 MB more for each save,
    every SAVE_EVERY on a busy day, and took 5.5 s of CPU (02-12: 1 956 transcripts, a 206 MB file)."""
    tmp = None
    try:
        with _PLOCK:
            paths = list(_PARSED)
            _DISK["dirty"] = False
        PARSE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = atomic._tmp(PARSE_FILE)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({"v": PARSE_V}) + "\n")
            for p in paths:
                if not os.path.exists(p):
                    continue
                with _PLOCK:
                    r = _PARSED.get(p)
                    line = r and _entry_line(p, r)
                if line:
                    f.write(line)
                time.sleep(0)
        atomic._replace(tmp, os.fspath(PARSE_FILE))
        _DISK["saved"] = time.time()
    except (OSError, ValueError, TypeError):
        _DISK["dirty"] = True
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass
        _sweep_stale_tmps()
        _SLOCK.release()


def _parse_line(raw, items, calls):
    try:
        d = json.loads(raw)
    except ValueError:
        return
    if not isinstance(d, dict):
        return
    kind = d.get("type")
    m = d.get("message") if isinstance(d.get("message"), dict) else {}
    if kind == "assistant" and isinstance(m.get("usage"), dict):
        mid = m.get("id") or d.get("requestId") or id(d)
        model = str(m.get("model") or "?")
        if model.startswith("<"): return
        c = calls.get(mid)
        if c is None:
            c = calls[mid] = {"kind": "call", "t": _epoch(d.get("timestamp")), "id": mid,
                              "model": model, "row": _row(m["usage"]), "tools": []}
            items.append(c)
        for b in (m.get("content") if isinstance(m.get("content"), list) else ()):
            if isinstance(b, dict) and b.get("type") == "tool_use":
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                c["tools"].append(_slim({"id": b.get("id"), "name": b.get("name"),
                                         "input": {k: inp[k] for k in INPUT_KEYS if k in inp}}))
    elif kind == "user" and not d.get("isMeta") and not d.get("isSidechain"):
        content = m.get("content")
        t = _epoch(d.get("timestamp"))
        results = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"] \
            if isinstance(content, list) else []
        if results:
            for b in results:
                w = WORKER_RE.search(_text(b.get("content"))[:4000])
                items.append({"kind": "result", "t": t, "tool_use_id": b.get("tool_use_id"),
                              "text": w.group(0) if w else ""})
        else:
            text = _text(content)
            if text.strip():
                keep = WAKE_RE.search(text) or CHECKUP in text
                items.append({"kind": "prompt", "t": t, "text": text if keep else ""})


def turns(items):
    """[[prompt, item, item, ...], ...]; items before the first prompt are dropped."""
    out = []
    for it in items:
        if it["kind"] == "prompt":
            out.append([it])
        elif out:
            out[-1].append(it)
    return out


def _sum(calls):
    tot = [0] * 7
    for c in calls:
        for i, v in enumerate(c["row"]):
            tot[i] += v
    return tot


def _fresh(row):
    return row[0] + row[1]


# ── where a session's transcripts are ──────────────────────────────────

def _by_sid():
    """{sid: [paths]} over quota's cache, built once per report."""
    out = {}
    for key in (Q._load_cache().get("files") or {}):
        out.setdefault(Q._sid_of(key), []).append(key)
    return out


def transcripts(sids, by_sid=None):
    """{sid: [paths]} for each session id: its own file and its subagents',
    from quota's cache when it has them, else a glob over ~/.claude/projects."""
    want = {s for s in sids if s}
    by_sid = _by_sid() if by_sid is None else by_sid
    out = {s: list(by_sid.get(s, ())) for s in want}
    now = time.monotonic()
    for s in want:
        if not out[s]:
            with _LISTING_LOCK:
                if now - _MISS.get(s, -MISS_S) < MISS_S:
                    continue                     # looked for a moment ago and not there
            idx = _listing(now)
            out[s] = list(idx["files"].get(s, ()))
            for d in idx["dirs"].get(s, ()):
                try:
                    with os.scandir(os.path.join(d, "subagents")) as it:
                        out[s] += sorted(e.path for e in it if e.name.endswith(".jsonl"))
                except OSError:
                    pass
            with _LISTING_LOCK:
                if out[s]: _MISS.pop(s, None)
                else:
                    if len(_MISS) >= 4096:
                        for k in [k for k, t in _MISS.items() if now - t >= MISS_S] or list(_MISS)[:1024]: _MISS.pop(k, None)
                    _MISS[s] = now
    return out


# 20-11 (bottleneck doctor): the delegation rows rebuild every 8 s and globbed every project dir for each session quota's cache
# lacks (laptop workers, old sids): a server sample found that thread in the glob in 1046 of 1067 passes. A miss waits MISS_S.
MISS_S = 120.0
_MISS = {}
# 21-11 (bottleneck doctor, round 4): 491 sessions miss quota's cache and each miss cost two globs over ~21 000 project dirs
# (~160 ms), so every MISS_S the rows thread and swarm-costs globbed for ~78 s (still 38 % of a server core, 95 % of their
# samples in the glob). One listing of the tree takes 0.1 s and answers every miss: it is reused for LISTING_S.
# 21-11 (server pegged, Home): 491 misses come due at staggered times, so with 5 s some miss was always due and the listing
# was rebuilt every 5 s (~0.1-0.3 s each; swarm-costs sat in it 193 of 214 samples). A transcript found up to a minute late is fine.
LISTING_S = 60.0
_LISTING = {"at": None, "files": {}, "dirs": {}}
_LISTING_LOCK = threading.Lock()


def _listing(now):
    """{"files": {sid: [~/.claude/projects/*/<sid>.jsonl]}, "dirs": {sid: [~/.claude/projects/*/<sid>]}}, at most LISTING_S old."""
    with _LISTING_LOCK:
        if _LISTING["at"] is not None and 0 <= now - _LISTING["at"] < LISTING_S:
            return _LISTING
        files, dirs = {}, {}
        try:
            with os.scandir(Q.PROJECTS) as it:
                projects = list(it)
        except OSError:
            projects = []
        for p in projects:
            try:
                if not p.is_dir():
                    continue
                with os.scandir(p.path) as sub:
                    for e in sub:
                        if e.name.endswith(".jsonl"):
                            files.setdefault(e.name[:-6], []).append(e.path)
                        elif e.is_dir(follow_symlinks=False):
                            dirs.setdefault(e.name, []).append(e.path)
            except OSError:
                continue
        _LISTING.update(at=now, files=files, dirs=dirs)
        return dict(_LISTING)


def _main(paths):
    """The session's own transcript (not a subagent's)."""
    return [p for p in paths if "subagents" not in p.replace("\\", "/").split("/")]


def _meta(key):
    try:
        d = json.loads((STATE / f"{key}.meta.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def workers(children_file=None):
    """Delegated worker rows from children.json, oldest first."""
    path = Path(children_file or CHILDREN)
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = d.get("children", d) if isinstance(d, dict) else d
    if isinstance(rows, dict) and isinstance(d, dict):          # the registry's shape: settled workers live in children-archive.jsonl beside it
        from .child_agents import history
        rows = history(path)
    rows = rows.values() if isinstance(rows, dict) else (rows if isinstance(rows, list) else ())
    return sorted((r for r in rows if isinstance(r, dict) and r.get("delegate")), key=lambda r: r.get("created", 0))


# The card's list switch ("delegation is being crowded by 0% delegated tasks thats
# just gonna keep growing, make it show tasks that were in the last 24h only or week or all time"):
# a worker is listed by its last activity. Nothing is dropped from children.json; "all" lists every one.
SPANS = {"24h": 86400, "week": 7 * 86400, "all": None}


def activity(r):
    """A worker row's last sign of life: its start, a status change, progress, its newest event."""
    ev = r.get("events") or []
    last = ev[-1].get("at") if ev and isinstance(ev[-1], dict) else None
    return max((t for t in (r.get("created"), r.get("changed"), r.get("last_progress"), last)
                if isinstance(t, (int, float))), default=0)


def span_counts(rows, now):
    """{span: workers listed under it}, from children.json alone (no transcript is read)."""
    acts = [activity(r) for r in rows]
    return {k: sum(1 for a in acts if v is None or a >= now - v) for k, v in SPANS.items()}


# ── the pieces ─────────────────────────────────────────────────────────

def _tail(p):
    """Last two path parts, lower case: how a file read by Read and one named in a
    shell command are matched."""
    parts = [x for x in str(p).replace("\\", "/").lower().split("/") if x and x not in (".", "..")]
    return "/".join(parts[-2:])


def _read_tails(tool):
    """Files a tool call read, as tails."""
    name, inp = tool.get("name"), tool.get("input") or {}
    if name in READ_TOOLS:
        p = inp.get("file_path") or inp.get("notebook_path")
        return {_tail(p)} if p else set()
    if name in SHELL_TOOLS:
        cmd = str(inp.get("command") or "")
        return {_tail(m) for m in PATH_RE.findall(cmd) if not _tail(m).rsplit("/", 1)[-1].startswith(".")}
    return set()


_NO_TAILS = frozenset()   # shared by every call that names no file; nobody adds to a tool's _tails


def _slim(tool):
    """A shell call keeps what the report reads from its command: the files it names (`_tails`), and the command itself
    only for a `delegate.py start` (`_is_start`). The parse of every worker ever is held for the Delegation card's "all":
    02-12, 1 956 transcripts held 531 MB, 119 MB of it command text; 395 MB slimmed."""
    if tool.get("name") in SHELL_TOOLS:
        if tool.get("_tails") is None:
            tool["_tails"] = _read_tails(tool) or _NO_TAILS
        inp = tool.get("input") or {}
        if "command" in inp and not _is_start(tool):
            tool["input"] = {k: v for k, v in inp.items() if k != "command"}
    return tool


def _tails_of(tool):
    """_read_tails, kept on the parsed tool call: parse() hands out the same
    items until the transcript changes, and the path regex is the slow part."""
    t = tool.get("_tails")
    if t is None:
        t = _read_tails(tool)
        if tool:
            with _PLOCK:          # _save_parsed copies these dicts under it in its own thread
                t = tool.setdefault("_tails", t)
    return t


def _seen_index(seen):
    """(file names, bare names) of `seen`, built once for many _overlap calls."""
    names = {s.rsplit("/", 1)[-1] for s in seen}
    return names, {s for s in seen if "/" not in s}


def _overlap(tails, seen, index=None):
    """The tails in `tails` that name a file in `seen`. Two-part tails must
    match whole; a bare file name (a relative read from inside the folder)
    matches any seen file of that name."""
    if not tails:
        return set()
    names, bare = index or _seen_index(seen)
    return {t for t in tails if t in seen or ("/" not in t and t in names)
            or t.rsplit("/", 1)[-1] in bare}


def _is_brief_write(tool):
    from .delegation import _brief_path
    if tool.get("name") in WRITE_TOOLS:
        return _brief_path((tool.get("input") or {}).get("file_path"))
    return False


def _is_start(tool):
    return tool.get("name") in SHELL_TOOLS and bool(START_RE.search(str((tool.get("input") or {}).get("command") or "")))


def surface_side(items):
    """From a surface transcript: {child_key: {"start_turn", "handoff", "t", "read_before"}}
    and {child_key: [wake rows]} where a wake row is {"t", "row", "share"}."""
    results = {it["tool_use_id"]: it["text"] for it in items if it["kind"] == "result"}
    starts, wakes, read = {}, {}, set()
    for turn in turns(items):
        prompt, rest = turn[0], turn[1:]
        calls = [it for it in rest if it["kind"] == "call"]
        keys = sorted(set(WAKE_RE.findall(prompt["text"])))
        checkup = not keys and CHECKUP in prompt["text"]
        if checkup:                   # a check-up lists every running worker, one line each
            keys = sorted(set(KEY_RE.findall(prompt["text"])))
        if keys and calls:
            row = _sum(calls)
            for k in keys:
                wakes.setdefault(k, []).append({"t": prompt["t"], "row": row, "share": 1.0 / len(keys),
                                                "calls": len(calls), "checkup": checkup})
        first_handoff, here = None, []
        for i, c in enumerate(calls):
            for tool in c["tools"]:
                if first_handoff is None and (_is_brief_write(tool) or _is_start(tool)):
                    first_handoff = i
                if _is_start(tool):
                    m = WORKER_RE.search(results.get(tool.get("id"), "") or "")
                    if m and m.group(1) not in starts:
                        here.append(m.group(1))
                        starts[m.group(1)] = {"t": c["t"], "start_turn": _sum(calls),
                                              "handoff": _sum(calls[first_handoff:]),
                                              "read_before": set(read), "calls": len(calls)}
                read |= _tails_of(tool)
        for k in here:            # several workers started in one turn share it
            for f in ("start_turn", "handoff"):
                starts[k][f] = [round(v / len(here)) for v in starts[k][f]]
    return starts, wakes


def _fold(items):
    """All worker_side reads from a worker's transcript: its first turn, its first call's fresh tokens, and for each
    tool result that read a file, in order, the share of the next call's fresh tokens it took in and the files it named."""
    ts = turns(items)
    first = [it for it in (ts[0][1:] if ts else []) if it["kind"] == "call"]
    tool_of = {}
    for it in items:
        if it["kind"] == "call":
            for tool in it["tools"]:
                tool_of[tool.get("id")] = tool
    reads, pending, canon = [], [], {}
    for it in items:
        if it["kind"] == "result":
            pending.append(it)
        elif it["kind"] == "call":
            if pending:
                share = _fresh(it["row"]) / len(pending)
                for res in pending:
                    tails = _tails_of(tool_of.get(res["tool_use_id"]) or {})
                    if tails:
                        reads.append((share, _canon(tails, canon)))
            pending = []
        else:
            pending = []
    return {"first_turn": _sum(first), "startup": _fresh(first[0]["row"]) if first else 0, "reads": reads}


def _canon(tails, canon):
    """One tuple per file set within a fold, its names shared by every fold: a stopped worker's fold is all it keeps."""
    key = tuple(sorted(tails))
    hit = canon.get(key)
    if hit is None:
        hit = canon[key] = tuple(sys.intern(t) for t in key)
    return hit


def worker_side(items, surface_read, fold=None):
    """From the worker's own transcript (or its fold): first-turn fresh tokens,
    the first call's, and the fresh tokens attributable to re-reading surface files."""
    fold = _fold(items) if fold is None else fold
    reread, files = 0.0, set()
    index = _seen_index(surface_read)
    for share, tails in fold["reads"]:
        hit = _overlap(tails, surface_read, index)
        if hit:
            reread += share
            files |= {h.rsplit("/", 1)[-1] for h in hit}
    return {"first_turn": fold["first_turn"], "startup": fold["startup"], "reread": round(reread),
            "reread_files": sorted(files)}


def _reads(path, stopped):
    """_fold of one worker transcript. A stopped worker's keeps only the fold in _PARSED: the Delegation card lists every
    worker ever (report(35, span="all") each minute) and their items were most of the 370 MB held (02-12). One that
    changes after all (a stopped worker resumed) is read whole again by parse()."""
    try:
        st = os.stat(path)
    except OSError:
        return _fold([])
    with _PLOCK:
        hit = _PARSED.get(path)
        if hit and "fold" in hit and hit["size"] == st.st_size and hit["mtime"] == st.st_mtime:
            return hit["fold"]
    items = parse(path)
    fold = _fold(items)
    if stopped:
        with _PLOCK:
            hit = _PARSED.get(path)
            if hit and hit.get("items") is items:
                _PARSED[path] = {"size": hit["size"], "mtime": hit["mtime"], "off": hit["off"], "fold": fold}
                _DISK["dirty"] = True
    return fold


# ── the report ─────────────────────────────────────────────────────────

def week_cap():
    """(cap in quota.WEIGHT units per 100 %, method) from quota's estimate memory."""
    mem = (Q._load_capmem() or {}).get("week") or {}
    return mem.get("cap"), mem.get("method")


def _pct(w, cap):
    return round(100.0 * w / cap, 3) if cap else None


def _tok(row):
    return {"in": row[0], "cw": row[1], "cr": row[2], "out": row[3], "msgs": row[5],
            "w": round(Q._weighted(row))}


def _hourly_by_sid():
    """{sid: [(epoch_hour, model, row)]} over quota's cache."""
    out = {}
    for key, rec in (Q._load_cache().get("files") or {}).items():
        sid = Q._sid_of(key)
        for hk, models in (rec.get("hours") or {}).items():
            t = Q._hk_epoch(hk)
            if t is None:
                continue
            for model, row in models.items():
                out.setdefault(sid, []).append((t, model, row))
    return out


def report(days=7, now=None, children_file=None, week_window=None, span=None):
    """Everything the Usage pane's Delegation card and `delegate.py cost` show.

    span (a SPANS key) lists only the workers active within it; the totals and the
    per-day table are the same whatever it is. None: the workers of the last `days`."""
    now = time.time() if now is None else now
    cap, method = week_cap()
    day0 = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    since = day0.timestamp()
    if week_window is None:
        try:
            wk = (Q._limits() or {}).get("week") or {}
            week_window = (wk["resets_at"] - wk["window_s"], wk.get("pct")) if wk.get("resets_at") else None
        except Exception:
            week_window = None
    if week_window is None:
        # the meter unreachable (rate limit, offline): its last kept reading still knows the window
        try:
            Q._load_samples()
            last = (Q._samples.get("rows") or [])[-1]
            if (last.get("wr") or 0) > now:
                week_window = (last["wr"] - 7 * 86400, last.get("w"))
        except (IndexError, AttributeError, TypeError):
            pass
    by_sid = _hourly_by_sid()
    paths_by_sid = _by_sid()
    rows = []
    parent_sids = {}
    every = workers(children_file)
    span_from = None
    if span in SPANS:
        span_from = 0 if SPANS[span] is None else now - SPANS[span]
    listed = set()
    for r in every:
        ckey, pkey = r.get("child_key"), r.get("parent_key")
        if not ckey or not pkey: continue
        # the totals need every worker of the last `days`; the list only those of the span
        in_days = not (r.get("created", 0) < since - 86400 and (r.get("changed") or 0) < since)
        in_span = span_from is not None and activity(r) >= span_from
        if not (in_days or in_span): continue
        if in_span or span_from is None: listed.add(ckey)
        meta, pmeta = _meta(ckey), _meta(pkey)
        sids = {r.get("child_sid"), meta.get("sid")} - {None, ""}
        psids = {r.get("parent_sid"), pmeta.get("sid")} - {None, ""}
        parent_sids.setdefault(pkey, set()).update(psids)
        del_d = r.get("delegate") if isinstance(r.get("delegate"), dict) else {}
        rows.append({"worker": ckey, "name": del_d.get("name") or ckey, "parent": pkey,
                     "parent_name": pmeta.get("name") or pmeta.get("title") or pkey,
                     "project": r.get("project"), "provider": meta.get("provider") or "anthropic", "model": meta.get("model"),
                     "status": "cancelled" if r.get("cancelled") else r.get("status"),
                     "created": r.get("created"), "sids": sorted(sids), "parent_sids": sorted(psids)})
    # the surface transcripts, once per parent
    starts, wakes, surfaces = {}, {}, set()
    for psids in parent_sids.values():
        for sid, paths in transcripts(psids, paths_by_sid).items():
            for p in _main(paths):
                surfaces.add(p)              # read as a surface too: its items stay
                s, w = surface_side(parse(p))
                for k, v in s.items():
                    starts.setdefault(k, v)
                for k, v in w.items():
                    wakes.setdefault(k, []).extend(v)
    # per worker
    day_keys = [str((day0 + timedelta(days=i)).date()) for i in range(days)]
    daily = {d: {"worker": 0.0, "handoff": 0.0, "wake": 0.0, "checkup": 0.0} for d in day_keys}

    def day_of(t):
        return str(datetime.fromtimestamp(t).date()) if t else None

    week_from = week_window[0] if week_window else now - 7 * 86400
    week = {"worker": 0.0, "handoff": 0.0, "wake": 0.0, "checkup": 0.0, "start_turn": 0.0, "reread": 0.0}
    from . import providers
    for w in rows:
        if not providers.get_adapter(w["provider"]).caps.supports_claude_cost:
            w["tracked"] = False
            continue
        w["tracked"] = True
        hours = [h for s in w["sids"] for h in by_sid.get(s, [])]
        tot = [0] * 7
        for t, _model, row in hours:
            for i, v in enumerate(row):
                tot[i] += v
            d = day_of(t)
            if d in daily:
                daily[d]["worker"] += Q._weighted(row)
            if t + 3600 > week_from:
                week["worker"] += Q._weighted(row) * min(1.0, (t + 3600 - week_from) / 3600.0)
        w["cost"] = round(sum(Q.cost(row, model) for _t, model, row in hours), 2)
        w["eur"] = round(sum(R.eur_tokens(row, model, t) for t, model, row in hours), 2)
        w["tokens"] = _tok(tot)
        w["pct_week"] = _pct(Q._weighted(tot), cap)
        st = starts.get(w["worker"])
        surface_read = st["read_before"] if st else set()
        if st:
            w["start_turn"] = _tok(st["start_turn"])
            w["handoff"] = _tok(st["handoff"])
            w["handoff_pct"] = _pct(Q._weighted(st["handoff"]), cap)
            d = day_of(st["t"])
            if d in daily:
                daily[d]["handoff"] += Q._weighted(st["handoff"])
            if (st["t"] or 0) >= week_from:
                week["handoff"] += Q._weighted(st["handoff"])
                week["start_turn"] += Q._weighted(st["start_turn"])
        for kind, plural, rows_ in (("wake", "wakes", [x for x in wakes.get(w["worker"], []) if not x.get("checkup")]),
                                    ("checkup", "checkups", [x for x in wakes.get(w["worker"], []) if x.get("checkup")])):
            total = sum(Q._weighted(x["row"]) * x["share"] for x in rows_)
            w[plural] = [{"t": x["t"], "w": round(Q._weighted(x["row"]) * x["share"]),
                          "out": round(x["row"][3] * x["share"]), "fresh": round(_fresh(x["row"]) * x["share"]),
                          "calls": x["calls"]} for x in rows_]
            w[kind + "_w"] = round(total)
            w[kind + "_pct"] = _pct(total, cap)
            for x in rows_:
                d = day_of(x["t"])
                if d in daily:
                    daily[d][kind] += Q._weighted(x["row"]) * x["share"]
                if (x["t"] or 0) >= week_from:
                    week[kind] += Q._weighted(x["row"]) * x["share"]
        paths = [p for ps in transcripts(w["sids"], paths_by_sid).values() for p in _main(ps)]
        side = {"first_turn": [0] * 7, "startup": 0, "reread": 0, "reread_files": []}
        for p in paths:
            one = worker_side(None, surface_read, _reads(p, w["status"] in STOPPED and p not in surfaces))
            if not side["startup"]:
                side = one
        w["first_turn"] = _tok(side["first_turn"])
        w["first_turn_fresh"] = _fresh(side["first_turn"])
        w["startup"] = side["startup"]
        w["reread"] = side["reread"]
        w["reread_files"] = side["reread_files"]
        w["reread_pct"] = _pct(side["reread"] * Q.WEIGHT["cw"], cap)
        if (w.get("created") or 0) >= week_from:
            week["reread"] += side["reread"] * Q.WEIGHT["cw"]
    # everything on the meter, for the share
    all_daily = {d: 0.0 for d in day_keys}
    all_week = 0.0
    for hours in by_sid.values():
        for t, _model, row in hours:
            d = day_of(t)
            if d in all_daily:
                all_daily[d] += Q._weighted(row)
            if t + 3600 > week_from:
                all_week += Q._weighted(row) * min(1.0, (t + 3600 - week_from) / 3600.0)
    days_out = []
    for d in day_keys:
        x = daily[d]
        overhead = x["handoff"] + x["wake"] + x["checkup"]
        days_out.append({"day": d, "all_w": round(all_daily[d]), "all_pct": _pct(all_daily[d], cap),
                         "worker_w": round(x["worker"]), "worker_pct": _pct(x["worker"], cap),
                         "overhead_w": round(overhead), "overhead_pct": _pct(overhead, cap),
                         "surface_w": round(all_daily[d] - x["worker"]),
                         "surface_pct": _pct(all_daily[d] - x["worker"], cap)})
    overhead = week["handoff"] + week["wake"] + week["checkup"]
    _save_soon()
    shown = [w for w in rows if w["worker"] in listed]
    return {"now": now, "days": days, "span": span, "spans": span_counts(every, now),
            "cap": cap, "cap_method": method,
            "weights": Q.WEIGHT,
            "week": {"from": week_from, "meter_pct": week_window[1] if week_window else None,
                     "basis": "this meter window" if week_window else "the last 7 days",
                     "all_w": round(all_week), "all_pct": _pct(all_week, cap),
                     "worker_w": round(week["worker"]), "worker_pct": _pct(week["worker"], cap),
                     "handoff_w": round(week["handoff"]), "handoff_pct": _pct(week["handoff"], cap),
                     "start_turn_w": round(week["start_turn"]), "start_turn_pct": _pct(week["start_turn"], cap),
                     "wake_w": round(week["wake"]), "wake_pct": _pct(week["wake"], cap),
                     "checkup_w": round(week["checkup"]), "checkup_pct": _pct(week["checkup"], cap),
                     "overhead_w": round(overhead), "overhead_pct": _pct(overhead, cap),
                     "reread_w": round(week["reread"]), "reread_pct": _pct(week["reread"], cap)},
            "daily": days_out,
            "workers": sorted(shown, key=lambda w: -(w.get("created") or 0))}


def text(rep):
    """The CLI's plain-text view of report()."""
    def pct(v):
        return "?" if v is None else (f"{v:.2f}%" if v < 10 else f"{v:.1f}%")

    def k(n):
        return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(n)
    wk = rep["week"]
    cap = rep["cap"]
    lines = [f"Delegation cost, % of the weekly meter ({wk['basis']}; week cap ≈ {k(cap) if cap else '?'} "
             f"weighted tokens, quota.py {rep['cap_method'] or 'no estimate'})",
             f"  all Claude usage   {pct(wk['all_pct']):>7}" + (f"   (meter reads {wk['meter_pct']}%)" if wk.get("meter_pct") is not None else ""),
             f"  workers            {pct(wk['worker_pct']):>7}",
             f"  surface overhead   {pct(wk['overhead_pct']):>7}   hand-off {pct(wk['handoff_pct'])}, "
             f"wake turns {pct(wk['wake_pct'])}, check-ups {pct(wk.get('checkup_pct'))}; "
             f"whole start turns {pct(wk['start_turn_pct'])}",
             f"  re-read context    {pct(wk['reread_pct']):>7}   (inside the worker figure)", ""]
    lines.append(f"Per day (last {rep['days']}): all / workers / surface overhead")
    for d in rep["daily"]:
        if d["all_w"]:
            lines.append(f"  {d['day']}  {pct(d['all_pct']):>7}  {pct(d['worker_pct']):>7}  {pct(d['overhead_pct']):>7}")
    lines.append("")
    if not rep["workers"]:
        lines.append("No delegated workers in this period.")
    for w in rep["workers"]:
        when = datetime.fromtimestamp(w["created"]).strftime("%m-%d %H:%M") if w.get("created") else "?"
        lines.append(f"{when}  {w['name']}  [{w['worker']}, {w['status']}]  from {w['parent_name'][:40]}")
        if not w.get("tracked"):
            lines.append(f"    {w['provider']} worker: tokens not tracked")
            continue
        t = w["tokens"]
        lines.append(f"    worker   {pct(w['pct_week'])} of week · in {k(t['in'])} · cache write {k(t['cw'])} · "
                     f"cache read {k(t['cr'])} · out {k(t['out'])} · {t['msgs']} calls")
        if w.get("handoff"):
            h = w["handoff"]
            lines.append(f"    hand-off {pct(w['handoff_pct'])} · out {k(h['out'])} · fresh {k(h['in'] + h['cw'])} "
                         f"(start turn {k(w['start_turn']['w'])} weighted)")
        else:
            lines.append("    hand-off not found in the surface transcript")
        lines.append(f"    wakes    {len(w['wakes'])} · {pct(w['wake_pct'])}"
                     + (f" · {k(round(w['wake_w'] / len(w['wakes'])))} weighted per wake" if w["wakes"] else ""))
        lines.append(f"    checkups {len(w.get('checkups') or [])} · {pct(w.get('checkup_pct'))}"
                     + (f" · {k(round(w['checkup_w'] / len(w['checkups'])))} weighted per check-up"
                        if w.get("checkups") else ""))
        lines.append(f"    context  first turn {k(w['first_turn_fresh'])} fresh (first call {k(w['startup'])}); "
                     f"re-read {k(w['reread'])} from {len(w['reread_files'])} files the surface had read")
    return "\n".join(lines)


def _route(q):
    try:
        days = max(1, min(35, int((q.get("days") or ["7"])[0])))
    except (ValueError, TypeError):
        days = 7
    span = (q.get("span") or [None])[0]
    span = span if span in SPANS else None
    # quota.py rescans only while its pane asks; a worker's tokens must not
    # wait for that. Incremental (new bytes only, ~0.3 s) and a no-op inside SCAN_TTL.
    Q._walk()
    return report(days, span=span)


ROUTES = {"/api/quota/delegation": _route}
