"""Todo — feature-idea inbox and build tracker over `registry/todo.jsonl`.

One JSONL ledger holds both inbox ideas and active builds:
  id, created, updated, version   — optimistic-lock token bumped on each mutation
  title, body, project, area, tags, due (YYYY-MM-DD), owner, wanted (The owner's stamp)
  status (inbox/next/doing/done/dropped), stage (queued..committed while doing), rank
  agents [{agent_id, started, ended, model}], log [{when, note, commit}], not_built [sha]

Mutations lock per-file + cross-process (`jsonledger.mutate`) and write atomically via
temp file + fsync + `os.replace`. Build-tracker token counts come from CLI subagent
transcripts under `~/.claude/projects/<encoded-cwd>/**/subagents/agent-<id>.jsonl`,
cached by (mtime, size). Weighted score is a list-price yardstick, not a bill.
"""
import json
import os
import random
import re
import sys
import threading
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:                # so `python todo.py ...` works
    sys.path.insert(0, str(_HERE.parent))
import core                                                    # noqa: E402
from jsonledger import read_all as _read_all, mutate as _mutate  # noqa: E402
from panes import _todo_flags                                  # noqa: E402


PANE = {"id": "todo", "title": "Todo", "order": 60, "hideFromNav": True, "scope": "project",
        "hint": "Feature-idea inbox and build tracker — tokens spent per item"}

LEDGER_REL = "registry/todo.jsonl"

STATUSES = ("inbox", "next", "doing", "done", "dropped")
STATUS_ORDER = {s: i for i, s in enumerate(STATUSES)}
STAGES = ("", "queued", "building", "verifying", "landed", "committed")

MAX_TITLE, MAX_BODY, MAX_AREA, MAX_TAG, MAX_NOTE, MAX_COMMIT, MAX_OWNER = \
    200, 4000, 60, 40, 2000, 64, 40
MAX_WANTED = 300
MAX_NOT_BUILT = 20
LF = chr(10)
RANK_GAP = 10
MAX_TAGS = 12

# A transcript that wrote in the last two minutes is PROBABLY still running.
# That is an inference from a file timestamp, never a fact — every place this
# is shown says "last wrote Ns ago", never "running", unless the CLI itself
# recorded an `ended` stamp.
LIVE_WINDOW_S = 120

# List-price yardstick, USD per million tokens, used ONLY to make four kinds
# of token comparable to each other as one number. Never shown as a dollar
# figure — the pane's own header says why.
PRICE_PER_M = {"in": 15.0, "out": 75.0, "cache_write": 18.75, "cache_read": 1.5}
PRICING_NOTE = ("Weighted score = a relative share using list API prices per "
                 "million tokens (in \u00d715, out \u00d775, cache-write "
                 "\u00d718.75, cache-read \u00d71.5) as a common yardstick "
                 "across token types. It is NOT a bill \u2014 you're on a "
                 "subscription, and no dollar figure here is real money.")


# ── ids, timestamps, cleaning ───────────────────────────────────────────
_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n, width):
    if n <= 0:
        return "0".rjust(width, "0")
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = _ID_ALPHABET[r] + s
    return s.rjust(width, "0")


def _new_id():
    """Short and sortable: an 8-char base-36 millisecond timestamp (stable
    width until the year 2059) plus 3 random chars so two ids born in the
    same millisecond never collide."""
    ms = int(time.time() * 1000)
    suffix = "".join(random.choice(_ID_ALPHABET) for _ in range(3))
    return _b36(ms, 8) + suffix


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _clean(s, limit):
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(s or ""))
    return re.sub(r"[ \t]+", " ", s).strip()[:limit]


def _clean_multiline(s, limit):
    s = str(s or "").replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)   # keep \n
    return s.strip()[:limit]


def _clean_due(s):
    """A date or nothing. A half-typed date is not a date: anything that is not
    exactly YYYY-MM-DD is stored as empty rather than kept as prose, because the
    month view sorts on this field and a string it cannot parse would sort
    somewhere arbitrary and look like a real day."""
    s = _clean(s, 10)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return ""
    try:
        time.strptime(s, "%Y-%m-%d")
    except ValueError:
        return ""
    return s


def _clean_tags(tags):
    if isinstance(tags, str):
        tags = re.split(r"[,\n]+", tags)
    elif not isinstance(tags, (list, tuple, set)):
        return []
    out = []
    for t in tags:
        t = _clean(t, MAX_TAG).lower()
        if t and t not in out:
            out.append(t)
    return out[:MAX_TAGS]


# ── errors ────────────────────────────────────────────────────────────
class _TodoError(Exception):
    pass


class _Stale(Exception):
    """Raised when a write names a version that no longer matches the item on
    disk. Carries the fresh item so the caller can show what actually changed
    instead of a bare failure."""
    def __init__(self, item):
        super().__init__("stale write")
        self.item = item


# ── the ledger: read whole, write whole, never truncate in place ───────
def _resolve(pid):
    root = core.proot(pid)
    return root, core.safe(root, LEDGER_REL)


def _stamp(path):
    """Cheap change fingerprint, same recipe as runs.py's ledger stamp."""
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""



def _find(items, id_):
    for i, it in enumerate(items):
        if it.get("id") == id_:
            return i, it
    return None, None


def _int(v, default=0):
    if isinstance(v, bool) or v is None:
        return default
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _list_field(it, key):
    v = it.get(key)
    if not isinstance(v, list):
        v = []
        it[key] = v
    return v


def _check_version(it, v):
    if v is None:
        return
    if isinstance(v, bool):
        raise _Stale(it)
    try:
        ok = _int(it.get("version"), 1) == int(v)
    except (TypeError, ValueError, OverflowError):
        ok = False
    if not ok:
        raise _Stale(it)


def _bump(it):
    it["updated"] = _now()
    it["version"] = _int(it.get("version"), 1) + 1


def _stamp_ended(it):
    agents = it.get("agents")
    if isinstance(agents, list) and agents and isinstance(agents[-1], dict) and not agents[-1].get("ended"):
        agents[-1]["ended"] = _now()


def _sort_items(items):
    """Newest first within each status bucket (created desc, then status asc)."""
    items.sort(key=lambda it: str(it.get("created") or ""), reverse=True)
    items.sort(key=lambda it: STATUS_ORDER.get(it.get("status"), 9))
    return items


# ── mutations (shared by the HTTP routes and the CLI) ───────────────────
def _apply_add(items, title, body, project, area, tags, due="", owner="", wanted="", sent=None):
    raw = _clean(title, 10 ** 6)
    title, spill = raw, ''
    if len(raw) > MAX_TITLE:
        cut = raw.rfind(' ', 0, MAX_TITLE)
        cut = cut if cut > MAX_TITLE // 2 else MAX_TITLE
        title, spill = raw[:cut].rstrip(), raw[cut:].strip()
    body = _clean_multiline(body, MAX_BODY)
    if spill:
        body = _clean_multiline(spill + (LF + LF + body) if body else spill, MAX_BODY)
    if not title:
        raise _TodoError("title is empty")
    bucket = [_int(x.get("rank"), 0) for x in items if x.get("status") == "inbox"]
    now = _now()
    it = {"id": _new_id(), "created": now, "updated": now, "version": 1,
          "title": title, "body": body,
          "project": project or "workspace", "area": _clean(area or "", MAX_AREA),
          "status": "inbox", "stage": "",
          "due": _clean_due(due), "owner": _clean(owner or "", MAX_OWNER),
          "wanted": _clean(wanted or "", MAX_WANTED),
          "rank": (max(bucket) if bucket else 0) + RANK_GAP,
          "tags": _clean_tags(tags), "agents": [], "log": []}
    if isinstance(sent, dict) and sent.get("name"):
        it["sent"] = {"name": _clean(sent.get("name"), 40), "dev": _clean(sent.get("dev"), 40), "c": _int(sent.get("c"), 0)}
    items.append(it)
    return items, {"ok": True, "item": it}


def _get(items, id_, v=None, require_v=False):
    idx, it = _find(items, id_)
    if it is None:
        raise _TodoError(f"no such item: {id_}")
    if require_v and v is None:
        raise _TodoError("item version is required")
    _check_version(it, v)
    return idx, it


def _apply_delete(items, id_, v):
    idx, _it = _get(items, id_, v, require_v=True)
    items.pop(idx)
    return items, {"ok": True, "deleted": id_}


def _apply_edit(items, id_, v, patch):
    _idx, it = _get(items, id_, v)
    if "title" in patch and (t := _clean(patch["title"], MAX_TITLE)):
        it["title"] = t
    for k, fn, lim in (("body", _clean_multiline, MAX_BODY), ("area", _clean, MAX_AREA),
                       ("owner", _clean, MAX_OWNER), ("wanted", _clean, MAX_WANTED)):
        if k in patch:
            it[k] = fn(patch[k], lim)
    if "tags" in patch:
        it["tags"] = _clean_tags(patch["tags"])
    if "due" in patch:
        it["due"] = _clean_due(patch["due"])
    _bump(it)
    return items, {"ok": True, "item": it}


def _apply_status(items, id_, v, status, note="", commit=""):
    if status not in STATUSES:
        raise _TodoError(f"bad status: {status}")
    _idx, it = _get(items, id_, v)
    it["status"] = status
    it["stage"] = (it.get("stage") or "queued") if status == "doing" else ""
    note, commit = _clean(note, MAX_NOTE), _clean(commit, MAX_COMMIT)
    if status in ("done", "dropped") and (note or commit):
        _list_field(it, "log").append({"when": _now(), "note": note, "commit": commit})
    if status == "done":
        _stamp_ended(it)
    _bump(it)
    return items, {"ok": True, "item": it}


def _apply_stage(items, id_, v, stage):
    if stage not in STAGES or stage == "":
        raise _TodoError(f"bad stage: {stage}")
    _idx, it = _get(items, id_, v)
    it["status"] = "doing"
    it["stage"] = stage
    _bump(it)
    return items, {"ok": True, "item": it}


def _apply_start(items, id_, agent_id, model):
    agent_id = _clean(agent_id, 64)
    if not agent_id:
        raise _TodoError("no agent id given")
    _idx, it = _get(items, id_)
    _list_field(it, "agents").append({"agent_id": agent_id, "started": _now(), "ended": None, "model": _clean(model or "", 60)})
    it["status"], it["stage"] = "doing", "building"
    _bump(it)
    return items, {"ok": True, "item": it}


def _apply_note(items, id_, v, note, commit):
    _idx, it = _get(items, id_, v)
    note, commit = _clean(note, MAX_NOTE), _clean(commit, MAX_COMMIT)
    if not note and not commit:
        raise _TodoError("nothing to log")
    _list_field(it, "log").append({"when": _now(), "note": note, "commit": commit})
    _bump(it)
    return items, {"ok": True, "item": it}


def _apply_not_built(items, id_, v, commit):
    commit = _clean(commit, MAX_COMMIT).lower()
    if not re.fullmatch(r"[0-9a-f]{7,64}", commit):
        raise _TodoError("not a commit sha")
    _idx, it = _get(items, id_, v)
    seen = _list_field(it, "not_built")
    if commit not in seen:
        seen.append(commit)
        del seen[:-MAX_NOT_BUILT]
    _bump(it)
    return items, {"ok": True, "item": it}


def _apply_move(items, id_, direction):
    _idx, it = _get(items, id_)
    bucket = sorted((x for x in items if x.get("status") == it.get("status")),
                    key=lambda x: (_int(x.get("rank"), 0), str(x.get("created") or "")))
    pos = next(i for i, x in enumerate(bucket) if x is it)
    nb_pos = pos - 1 if direction == "up" else pos + 1
    if not (0 <= nb_pos < len(bucket)):
        return items, {"ok": True, "moved": False}
    nb = bucket[nb_pos]
    it["rank"], nb["rank"] = _int(nb.get("rank"), 0), _int(it.get("rank"), 0)
    return items, {"ok": True, "moved": True}


def _run(path, fn, **kw):
    """fn -> the pane's {error:...} shape on failure, its result on success."""
    try:
        out = _mutate(path, fn, **kw)
        if (pm := sys.modules.get("panes.pulse")) and hasattr(pm, "bump"): pm.bump("todo")
        return out
    except _Stale as e:
        return {"error": "stale write refused \u2014 this item changed "
                          "elsewhere since you loaded it; reload it and try "
                          "again", "item": e.item}
    except _TodoError as e:
        return {"error": str(e)}


# ── build-tracker: transcripts on disk, cached by (mtime, size) ────────
def _claude_project_dir():
    """~/.claude/projects/<encoded workspace path>, derived from the same
    encoding the CLI itself uses (lowercase, path separators and ':' -> '-'),
    so this keeps working if the workspace ever moves drive or folder."""
    enc = re.sub(r"[\\/:]", "-", str(core.WS)).lower()
    return Path.home() / ".claude" / "projects" / enc


_path_cache = {}     # agent_id -> (Path|None, last_checked_at)
_usage_cache = {}     # str(path) -> ((mtime, size), result)
_tx_index = {"ts": 0.0, "base": "", "map": {}, "busy": False}
_tx_lock = threading.Lock()
_TX_TTL_S = 60.0
_NOT_FOUND_RETRY_S = 20
_MAX_TX_CACHE = 512


def _refresh_tx_index(base):
    found = {}
    try:
        with os.scandir(base) as sessions:
            for s in sessions:
                if not s.is_dir(follow_symlinks=False):
                    continue
                sub = Path(s.path) / "subagents"
                if not sub.is_dir():
                    continue
                try:
                    with os.scandir(sub) as files:
                        for f in files:
                            name = f.name
                            if name.startswith("agent-") and name.endswith(".jsonl"):
                                found[name[6:-6]] = Path(f.path)
                except OSError:
                    continue
    except OSError:
        pass
    finally:
        with _tx_lock:
            _tx_index.update(map=found, base=str(base), ts=time.time(), busy=False)


def _find_transcript(agent_id):
    if not agent_id:
        return None
    now = time.time()
    with _tx_lock:
        hit = _path_cache.get(agent_id)
        if hit is not None:
            p, checked = hit
            if p is not None:
                return p
            if now - checked < _NOT_FOUND_RETRY_S:
                return None
    base = _claude_project_dir()
    with _tx_lock:
        same_base = _tx_index["base"] == str(base)
        stale = (not same_base) or (now - _tx_index["ts"] > _TX_TTL_S)
        found = _tx_index["map"].get(agent_id) if same_base else None
        launch = stale and not _tx_index["busy"] and base.is_dir()
        if launch:
            _tx_index["busy"] = True
        if found is not None:
            if len(_path_cache) >= _MAX_TX_CACHE:
                _path_cache.clear()
            _path_cache[agent_id] = (found, now)
    if launch:
        try:
            threading.Thread(target=_refresh_tx_index, args=(base,), daemon=True, name="todo-tx-scan").start()
        except RuntimeError:
            with _tx_lock:
                _tx_index["busy"] = False
    return found


def _scan_transcript(p):
    """Sum every usage object in one transcript (message.usage, then top-level usage)."""
    tok_in = tok_out = cache_read = cache_write = turns = 0
    last_ts, models = None, {}
    with open(p, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            ts = o.get("timestamp")
            if ts:
                last_ts = ts                 # file is append-order: last wins
            msg = o.get("message")
            msg = msg if isinstance(msg, dict) else {}
            u = msg.get("usage") or o.get("usage")
            if not isinstance(u, dict):
                continue
            tok_in += _int(u.get("input_tokens"))
            tok_out += _int(u.get("output_tokens"))
            cache_read += _int(u.get("cache_read_input_tokens"))
            cache_write += _int(u.get("cache_creation_input_tokens"))
            turns += 1
            m = msg.get("model")
            if isinstance(m, str) and m and m != "<synthetic>":
                models[m] = models.get(m, 0) + 1
    return {"tok_in": tok_in, "tok_out": tok_out, "cache_read": cache_read,
            "cache_write": cache_write, "turns": turns, "last_ts": last_ts,
            "model": max(models, key=models.get) if models else ""}


def _empty_usage(note):
    return {"found": False, "tok_in": 0, "tok_out": 0, "cache_read": 0, "cache_write": 0,
            "turns": 0, "model": "", "last_ts": None, "maybe_running": None, "note": note}


def _agent_usage(agent_id):
    p = _find_transcript(agent_id)
    if p is None:
        return _empty_usage("no transcript found for this agent yet")
    try:
        st = p.stat()
    except OSError as e:
        with _tx_lock:
            _path_cache.pop(agent_id, None)
        return _empty_usage(f"transcript unreadable: {e}")
    key = (st.st_mtime, st.st_size)
    with _tx_lock:
        hit = _usage_cache.get(str(p))
    if hit and hit[0] == key:
        out = dict(hit[1])
    else:
        try:
            out = _scan_transcript(p)
        except OSError as e:
            return _empty_usage(f"transcript unreadable: {e}")
        with _tx_lock:
            if len(_usage_cache) >= _MAX_TX_CACHE:
                _usage_cache.clear()
            _usage_cache[str(p)] = (key, out)
    out = dict(out, found=True, mtime=st.st_mtime)
    age = max(0.0, time.time() - st.st_mtime)
    out["age_s"] = round(age)
    out["maybe_running"] = age < LIVE_WINDOW_S
    out["note"] = f"last wrote {round(age)}s ago"
    return out


def _weighted(tot):
    return round((tot.get("tok_in", 0) * PRICE_PER_M["in"] +
                  tot.get("tok_out", 0) * PRICE_PER_M["out"] +
                  tot.get("cache_write", 0) * PRICE_PER_M["cache_write"] +
                  tot.get("cache_read", 0) * PRICE_PER_M["cache_read"])
                 / 1_000_000, 4)


def _with_usage(items):
    """Attach computed transcript numbers to items that name an agent. Cheap
    in practice: the number of items with agents linked is a handful, and
    _agent_usage is cached by (mtime, size), so an unmoved transcript costs
    one stat() call, not a re-parse."""
    out = []
    for it in items:
        agents = it.get("agents")
        if not isinstance(agents, list) or not agents:
            out.append(it)
            continue
        it = dict(it)
        tot = {"tok_in": 0, "tok_out": 0, "cache_read": 0, "cache_write": 0,
               "turns": 0}
        au, running, any_ended = [], False, False
        for a in agents:
            if not isinstance(a, dict):
                continue
            u = _agent_usage(a.get("agent_id", ""))
            if a.get("ended"):
                any_ended = True
            elif u.get("maybe_running"):
                running = True
            for k in ("tok_in", "tok_out", "cache_read", "cache_write", "turns"):
                tot[k] += u.get(k, 0)
            au.append(dict(a, usage=u))
        tot["weighted"] = _weighted(tot)
        it["agents"] = au
        it["usage"] = tot
        it["maybe_running"] = running and not any_ended
        out.append(it)
    return out


# ── HTTP routes ───────────────────────────────────────────────────────
def _flags(items, root):
    """Attach the read-only flags (needs a sentence / built / maybe built)
    to the items being sent. Stale-while-revalidate so /api/todo/list stays <50 ms."""
    try:
        return _todo_flags.annotate_async(items, root)
    except Exception as e:
        return {"needs_sentence": 0, "built": 0, "maybe_built": 0, "error": str(e)[:200]}


def _pid(q, body=None):
    """Ledger project id: body.ledger overrides query project (Home edits across projects)."""
    return _clean(str((body or {}).get("ledger") or
                      (q.get("project") or ["workspace"])[0]), 60) or "workspace"


def _list(q):
    pid = _pid(q)
    root, path = _resolve(pid)
    items = _read_all(path)
    everything = (q.get("all") or [""])[0] in ("1", "true")
    hidden = 0 if everything else sum(1 for it in items if not it.get("wanted"))
    if not everything:
        items = [it for it in items if it.get("wanted")]
    _sort_items(items)
    items = _with_usage(items)
    counts = {s: 0 for s in STATUSES}
    for it in items:
        st = it.get("status")
        if isinstance(st, str):
            counts[st] = counts.get(st, 0) + 1
    return {"items": items, "counts": counts, "project": pid, "unstamped": hidden,
            "flag_counts": _flags(items, root),
            "file": LEDGER_REL, "exists": path.exists(), "stamp": _stamp(path),
            "statuses": list(STATUSES), "stages": [s for s in STAGES if s],
            "pricing_note": PRICING_NOTE}


def _route_run(q, b, fn, /, **kw):
    _root, path = _resolve(_pid(q, b))
    res = _run(path, fn, **kw)
    if "error" not in res:
        res["stamp"] = _stamp(path)
    return res


def _route_add(q, body):
    b = body or {}
    return _route_run(q, b, _apply_add, title=b.get("title", ""), body=b.get("body", ""),
                      project=_pid(q, b), area=b.get("area", ""), tags=b.get("tags", []),
                      due=b.get("due", ""), owner=b.get("owner", ""), wanted=b.get("wanted", ""), sent=b.get("_who"))


def _route_delete(q, body):
    b = body or {}
    return _route_run(q, b, _apply_delete, id_=str(b.get("id") or ""), v=b.get("v"))


def _route_edit(q, body):
    b = body or {}
    patch = {k: b[k] for k in ("title", "body", "area", "tags", "due", "owner", "wanted") if k in b}
    return _route_run(q, b, _apply_edit, id_=str(b.get("id") or ""), v=b.get("v"), patch=patch)


def _route_status(q, body):
    b = body or {}
    _root, path = _resolve(_pid(q, b))
    if str(b.get("status") or "") == "done" and "_human" in b and b["_human"] is not True:
        # "nothing is done until i sign off on it". Non-browser callers land the item; the owner closes it.
        res = _run(path, _apply_stage, id_=str(b.get("id") or ""), v=b.get("v"), stage="landed")
        if "error" not in res and (b.get("note") or b.get("commit")):
            res = _run(path, _apply_note, id_=str(b.get("id") or ""), v=None, note=b.get("note", ""), commit=b.get("commit", ""))
        if "error" not in res:
            res.update(landed=True, stamp=_stamp(path), message="landed: awaiting the owner's sign-off, he closes it on the Todo page")
        return res
    return _route_run(q, b, _apply_status, id_=str(b.get("id") or ""), v=b.get("v"),
                      status=str(b.get("status") or ""), note=b.get("note", ""), commit=b.get("commit", ""))


def _route_stage(q, body):
    b = body or {}
    return _route_run(q, b, _apply_stage, id_=str(b.get("id") or ""), v=b.get("v"), stage=str(b.get("stage") or ""))


def _route_start(q, body):
    b = body or {}
    return _route_run(q, b, _apply_start, id_=str(b.get("id") or ""), agent_id=str(b.get("agent_id") or ""), model=str(b.get("model") or ""))


def _route_note(q, body):
    b = body or {}
    return _route_run(q, b, _apply_note, id_=str(b.get("id") or ""), v=b.get("v"), note=b.get("note", ""), commit=b.get("commit", ""))


def _route_not_built(q, body):
    b = body or {}
    return _route_run(q, b, _apply_not_built, id_=str(b.get("id") or ""), v=b.get("v"), commit=str(b.get("commit") or ""))


def _route_move(q, body):
    b = body or {}
    direction = str(b.get("dir") or "")
    if direction not in ("up", "down"):
        return {"error": "dir must be up or down"}
    return _route_run(q, b, _apply_move, id_=str(b.get("id") or ""), direction=direction)


ROUTES = {
    "/api/todo/list": _list,
    "/api/todo/add": _route_add,
    "/api/todo/delete": _route_delete,
    "/api/todo/edit": _route_edit,
    "/api/todo/status": _route_status,
    "/api/todo/stage": _route_stage,
    "/api/todo/start": _route_start,
    "/api/todo/note": _route_note,
    "/api/todo/move": _route_move,
    "/api/todo/not-built": _route_not_built,
}


# ── CLI: how an orchestrating session reads and closes out the queue ────
def _cli_path(project):
    root, path = _resolve(project or "workspace")
    return path


def _fmt_item(it, verbose=False):
    stage = f"/{it['stage']}" if it.get("stage") else ""
    tags = (" #" + " #".join(it.get("tags", []))) if it.get("tags") else ""
    area = it.get("area") or "-"
    line = (f"{it['id']}  [{it['status']}{stage}]  {it['title']}"
            f"   ({area} - {it.get('project', 'workspace')}){tags}")
    print(line)
    if verbose and it.get("body"):
        print("    " + it["body"].replace("\n", "\n    "))
    if verbose and it.get("agents"):
        for a in it["agents"]:
            end = f"ended {a['ended']}" if a.get("ended") else "not ended"
            print(f"    agent {a.get('agent_id', '?')}"
                  f"  ({a.get('model') or 'model unknown'})  {end}")
    if verbose and it.get("log"):
        for l in it["log"]:
            commit = f"  commit {l['commit']}" if l.get("commit") else ""
            print(f"    log {l.get('when', '')}: {l.get('note', '')}{commit}")


def _cli_list(args):
    items = _read_all(_cli_path(args.project))
    if not args.all:
        items = [i for i in items if i.get("wanted")]
    if args.status:
        items = [i for i in items if i.get("status") == args.status]
    if args.area:
        items = [i for i in items if i.get("area") == args.area]
    _sort_items(items)
    if not items:
        print("(nothing)")
        return
    for it in items:
        _fmt_item(it, args.verbose)


def _cli_add(args):
    path = _cli_path(args.project)
    # Same first-line-is-the-title rule the composer uses, so a multi-line
    # argument from a shell lands identically to typing it into the pane.
    # Without this the whole blob became one enormous title and the list
    # view was unreadable.
    title, body = args.title, args.body
    if body is None and chr(10) in (title or ''):
        title, _, body = title.partition(chr(10))
        title, body = title.strip(), body.strip() or None
    res = _run(path, _apply_add, title=title, body=body,
               project=args.project or "workspace", area=args.area,
               tags=args.tags, due=args.due, owner=args.owner, wanted=args.wanted)
    if "error" in res:
        print("error:", res["error"])
        return
    if args.due and not res["item"]["due"]:
        print("note: --due ignored, not a YYYY-MM-DD date:", args.due)
    print("added", res["item"]["id"])


def _cli_set(args):
    path = _cli_path(args.project)
    patch = {}
    if args.due is not None:
        patch["due"] = args.due
    if args.owner is not None:
        patch["owner"] = args.owner
    if getattr(args, "wanted", None) is not None:
        patch["wanted"] = args.wanted
    if not patch:
        print("nothing to set: pass --due, --owner and/or --wanted")
        return
    res = _run(path, _apply_edit, id_=args.id, v=None, patch=patch)
    if "error" in res:
        print("error:", res["error"])
        return
    it = res["item"]
    if args.due and not it["due"]:
        print("note: --due ignored, not a YYYY-MM-DD date:", args.due)
    print(f"{it['id']}  due={it.get('due') or '-'}  owner={it.get('owner') or '-'}  wanted={it.get('wanted') or '-'}")


def _cli_want(args):
    args.due = args.owner = None
    _cli_set(args)


def _cli_done(args):
    path = _cli_path(args.project)
    if os.environ.get("WB_AGENT_KEY"):
        # "nothing is done until i sign off on it". An agent's `done` records the work and leaves the item open at stage `landed`; he closes it.
        res = _run(path, _apply_stage, id_=args.id, v=None, stage="landed")
        if "error" in res:
            print("error:", res["error"])
            return
        if args.note or args.commit:
            _run(path, _apply_note, id_=args.id, v=None, note=args.note or "", commit=args.commit or "")
        print(f"landed {args.id}: awaiting the owner's sign-off, he closes it on the Todo page")
        return
    res = _run(path, _apply_status, id_=args.id, v=None, status="done",
               note=args.note, commit=args.commit)
    if "error" in res:
        print("error:", res["error"])
        return
    print("done", args.id)


def _cli_run(args, fn, ok_msg, **kw):
    res = _run(_cli_path(args.project), fn, **kw)
    print("error: " + res["error"] if "error" in res else ok_msg)


def _cli_note(args):
    _cli_run(args, _apply_note, f"noted {args.id}", id_=args.id, v=None, note=args.note, commit=args.commit)


def _cli_drop(args):
    _cli_run(args, _apply_status, f"dropped {args.id}", id_=args.id, v=None, status="dropped", note=args.note, commit="")


def _cli_start(args):
    _cli_run(args, _apply_start, f"started {args.id} -> agent {args.agent}", id_=args.id, agent_id=args.agent, model=args.model)


def _cli_stage(args):
    _cli_run(args, _apply_stage, f"{args.id} -> {args.stage}", id_=args.id, v=None, stage=args.stage)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(
        prog="todo.py",
        description="Feature-idea inbox / build tracker \u2014 read and close "
                     "out the queue from a script or an orchestrating session.")
    ap.add_argument("--project", default="workspace",
                     help="project id, or 'workspace' for the workspace-wide "
                          "queue (default)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="print the queue (The owner's stamped items; --all for every item)")
    p.add_argument("--all", action="store_true", help="also the items the owner never stamped")
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--area")
    p.add_argument("-v", "--verbose", action="store_true",
                    help="also print body, linked agents and the log")

    p = sub.add_parser("add", help="file a new item straight into inbox")
    p.add_argument("title")
    p.add_argument("--body", default="")
    p.add_argument("--area", default="")
    p.add_argument("--tags", default="")
    p.add_argument("--due", default="", help="target date, YYYY-MM-DD")
    p.add_argument("--owner", default="", help="who holds this item")
    p.add_argument("--wanted", default="", help="The owner's stamp, only on his word: 'The owner, dd-mm: <his words>'")

    p = sub.add_parser("want", help="stamp an item as the owner's ('The owner, dd-mm: <his words>'); '' removes the stamp")
    p.add_argument("id")
    p.add_argument("wanted")

    p = sub.add_parser("set", help="set an item's due date and/or owner")
    p.add_argument("id")
    p.add_argument("--due", help="YYYY-MM-DD, or '' to clear")
    p.add_argument("--owner", help="name, or '' to clear")
    p.add_argument("--wanted", help="The owner's stamp, or '' to clear")

    p = sub.add_parser("start", help="link an agent to an item; -> doing/building")
    p.add_argument("id")
    p.add_argument("--agent", required=True, help="the agent's id")
    p.add_argument("--model", default="")

    p = sub.add_parser("stage", help="move an in-flight item's fine-grained stage")
    p.add_argument("id")
    p.add_argument("stage", choices=[s for s in STAGES if s])

    p = sub.add_parser("done", help="close an item out; -> done")
    p.add_argument("id")
    p.add_argument("--note", default="")
    p.add_argument("--commit", default="")

    p = sub.add_parser("drop", help="close an item without building it; -> dropped")
    p.add_argument("id")
    p.add_argument("--note", default="")

    p = sub.add_parser("note", help="append a log line to an item (2026-09-09, for dispatch evidence)")
    p.add_argument("id")
    p.add_argument("--note", default="")
    p.add_argument("--commit", default="")

    args = ap.parse_args(argv)
    {"list": _cli_list, "add": _cli_add, "set": _cli_set, "want": _cli_want, "start": _cli_start,
     "stage": _cli_stage, "done": _cli_done, "drop": _cli_drop,
     "note": _cli_note}[args.cmd](args)


if __name__ == "__main__":
    main()
