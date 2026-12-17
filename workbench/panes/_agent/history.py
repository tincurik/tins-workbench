"""Saved conversations: names, stars, transcript replay and pruning."""
from datetime import datetime
from pathlib import Path
import atomic
import base64
import bisect
import json
import math
import os
import re
import sys
import time
import uuid

from .. import agent as A
from . import keeps
from .. import prompt_from
from . import replyline

_TOOLS = str(Path(__file__).resolve().parents[3] / "tools")
if _TOOLS not in sys.path:
    sys.path.append(_TOOLS)                   # appended: tools/ must not shadow a workbench module
import injected_text as IT                    # noqa: E402  what the Workbench puts above the owner's words, one list for all


def _content(o):
    """A transcript row's message content, or None: a row or message that is not an object (a stray `1`, a
    `"message": "text"`) used to raise AttributeError and 500 the picker and the replay."""
    m = o.get("message") if isinstance(o, dict) else None
    return m.get("content") if isinstance(m, dict) else None


# ── past sessions, for the resume picker ──────────────────────────────
_PROJ_DIRS = {}          # projects folder -> ((its mtime_ns, the cwd's two manglings), the matching dirs)


def _proj_dirs(cwd):
    """Where the CLI keeps this directory's transcripts.

    It mangles the absolute path (C:\\Users\\x -> C--Users-x) and has used more
    than one capitalisation over time, so match case-insensitively.
    """
    base = Path.home() / ".claude" / "projects"
    try:
        mt = base.stat().st_mtime_ns      # before the listing: a dir made during it changes the next key
    except OSError:
        return []
    # one dash per separator, not per run: C:\Users\x becomes C--Users-x, which
    # is what the CLI writes. Collapsing them would match nothing.
    want = re.sub(r"[\\/:]", "-", str(cwd)).lower().strip("-")
    # the CLI turns every other character into a dash too (/home/x/.cache -> -home-x--cache, a_b -> a-b)
    also = re.sub(r"[^A-Za-z0-9]", "-", str(cwd)).lower().strip("-")
    # 27,000 dirs on the server (02-12): a stat each cost 0.2 s a call. Making, removing or renaming one changes base's mtime
    ck = (mt, want, also)
    hit = _PROJ_DIRS.get(str(base))
    if hit and hit[0] == ck:
        return list(hit[1])
    out = []
    try:
        with os.scandir(base) as entries:
            for d in entries:
                if d.name.lower().strip("-") in (want, also) and d.is_dir():
                    out.append(Path(d.path))
    except OSError:
        return []
    _PROJ_DIRS[str(base)] = (ck, tuple(out))
    return out


def _tail_title(p, size, window=262_144):
    """The last ai-title in the transcript, read from its tail only."""
    try:
        with open(p, "rb") as f:
            if size > window:
                f.seek(size - window)
                f.readline()            # drop the half line the seek landed in
            blob = f.read()
    except OSError:
        return ""
    for ln in reversed(blob.splitlines()):
        if b'"ai-title"' not in ln:
            continue
        try:
            o = json.loads(ln.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(o, dict) and o.get("type") == "ai-title":
            return str(o.get("aiTitle") or "")[:120]
    return ""


def _describe(p):
    st = p.stat()
    ck = (str(p), st.st_mtime_ns, st.st_size)
    hit = A._SUM_CACHE.get(str(p))
    if hit and hit[0] == ck:
        return hit[1]
    title, first = "", ""
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            for i, ln in enumerate(f):
                if i > 300 or (title and first):
                    break
                if '"ai-title"' not in ln and '"user"' not in ln:
                    continue
                try:
                    o = json.loads(ln)
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                if o.get("type") == "ai-title" and not title:
                    title = str(o.get("aiTitle") or "")[:120]
                elif o.get("type") == "user" and not first:
                    c = _content(o)
                    txt = c if isinstance(c, str) else " ".join(
                        str(b.get("text") or "") for b in (c if isinstance(c, list) else []) if isinstance(b, dict))
                    txt = " ".join(txt.split())
                    if txt and not txt.startswith("<"):
                        first = txt[:160]
    except OSError:
        pass
    # The CLI retitles a conversation as it goes and re-emits the row on every
    # turn, so the FIRST ai-title is only what it guessed off the opening
    # prompt — its own picker shows the LAST one. Reading the tail is what
    # keeps the two pickers agreeing without re-reading a 170 MB transcript.
    title = A._tail_title(p, st.st_size) or title
    out = {"id": p.stem, "title": title or first or p.stem[:8],
           "first": first, "mtime": st.st_mtime, "bytes": st.st_size}
    A._SUM_CACHE[str(p)] = (ck, out)
    return out


def _stars():
    try:
        d = json.loads(A._STARS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(x) for x in d if isinstance(x, (str, int))} if isinstance(d, list) else set()


def _save_stars(st):
    try:
        A.STATE_DIR.mkdir(parents=True, exist_ok=True)
        atomic.write_text(A._STARS, json.dumps(sorted(st)))      # a reader mid-write saw no stars, and its toggle saved only its own
    except OSError:
        pass


def _name_raw():
    """The store as it sits on disk: sid -> {"name": ..., "was": ...}."""
    try:
        d = json.loads(A._NAMES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    out = {}
    for k, v in d.items():
        # the first cut of this file held a bare string per sid
        rec = {"name": v} if isinstance(v, str) else v
        if isinstance(rec, dict) and rec.get("name"):
            out[str(k)] = {"name": str(rec["name"])[:120],
                           "was": str(rec.get("was") or "")[:120]}
    return out


def _name_store():
    return {k: v["name"] for k, v in A._name_raw().items()}


def _remember_name(sid, name, was=""):
    """Pin a rename to the claude session id, not to the cell that made it.

    The cell sidecar is one file per key and its sid moves on: /new in that
    cell, or a fresh session after a handover, and a conversation the user had
    deliberately named silently went back to its ai-title. Keyed by session id
    the name outlives the cell that gave it.
    """
    if not sid:
        return
    st = A._name_raw()
    if name:
        st[str(sid)] = {"name": name[:120], "was": was[:120]}
    else:
        st.pop(str(sid), None)
    try:
        A.STATE_DIR.mkdir(parents=True, exist_ok=True)
        atomic.write_text(A._NAMES, json.dumps(st, sort_keys=True))
    except OSError:
        pass


def _stamp_title(cwd, sid, name):
    """Write a name into the transcript as the CLI's own kind of title row.

    The rename used to be ours alone: `claude --resume` builds its list from
    the ai-title rows in the jsonl and never looked at our sidecar, so a
    conversation the user had deliberately named still showed up there under
    whatever the model had called it. This appends one more ai-title row --
    the CLI's own row type, outside the uuid/parentUuid chain, so it cannot
    break the conversation -- and both pickers then read the same last one.

    Returns the title that was there before, so clearing a name can put the
    CLI's own back instead of leaving ours as the last word.
    """
    f = A.transcript_path(cwd, sid)
    if not f:
        return ""
    try:
        size = f.stat().st_size
        was = A._tail_title(f, size)
        if not name or name == was:
            return was
        # a live session has this file open; appending behind a half-written
        # line would splice our row into the middle of theirs
        with open(f, "rb") as fh:
            if size:
                fh.seek(size - 1)
                if fh.read(1) != b"\n":
                    return was
        row = json.dumps({"type": "ai-title", "aiTitle": name[:120],
                          "sessionId": str(sid)}, ensure_ascii=False)
        with open(f, "a", encoding="utf-8", newline="") as fh:
            fh.write(row + "\n")
    except OSError:
        return ""
    A._SUM_CACHE.pop(str(f), None)
    return was


def _apply_name(cwd, sid, name):
    """Rename a conversation in both pickers, or clear it back to the CLI's.

    Two records because two readers: the sid-keyed store is ours and outlives
    the cell, the ai-title row is what `claude --resume` reads. Clearing puts
    back the title the CLI had chosen before the FIRST rename -- which is why
    `was` is kept from that one and never overwritten by a later rename
    reading our own row back off the tail.
    """
    if not sid:
        return
    rec = A._name_raw().get(str(sid)) or {}
    if name:
        was = A._stamp_title(cwd, sid, name)
        A._remember_name(sid, name, rec.get("was") or was)
    else:
        if rec.get("was"):
            A._stamp_title(cwd, sid, rec["was"])
        A._remember_name(sid, "")


def _named(metas=None):
    """session id -> the name the user gave that conversation.

    A rename is ours, not the CLI's: it goes in our own sidecar and the
    transcript never hears about it. The picker was reading the CLI's ai-title
    straight off the file, so a conversation you had deliberately named came
    back under whatever the model had called it. Newest sidecar wins, in the
    case where a session id has been resumed under more than one key.
    `metas` is a sidecar read the caller already made.
    """
    out = {}
    if metas is None:
        metas = A._NAMED_INDEX.read(A.STATE_DIR)
    for _mtime, m in sorted(metas, key=lambda r: r[0]):
        sid, nm = m.get("sid"), str(m.get("name") or "").strip()
        if sid and nm:
            out[str(sid)] = nm[:120]
    out.update(A._name_store())
    return out


def _past_title(cwd, sid):
    """The title the history list shows for a past Claude chat (`_past`): the
    name it was given, else the transcript's last ai-title, else its first
    prompt. A resume puts it in the header, which otherwise names the chat
    after the first prompt sent since the resume. '' when nothing says."""
    name = A._named().get(str(sid))
    if name:
        return name
    p = A.transcript_path(cwd, sid)
    if p is None:
        return ""
    try:
        d = A._describe(p)
    except OSError:
        return ""
    return d["title"] if d["title"] != p.stem[:8] or d["first"] else ""


_SID_IN_LOG = re.compile(rb'"session_id": ?"([0-9A-Fa-f-]{8,64})"')
_ENTRYPOINT = re.compile(r'"entrypoint": ?"([^"]*)"')


def _log_sids(path):
    """Every session id one cell event log carries (its init events)."""
    with open(path, "rb") as f:
        found = _SID_IN_LOG.findall(f.read())
    return {"sids": sorted({m.decode("ascii") for m in found})}


def _pane_sids(metas=None):
    """Session ids a Workbench pane ran: the sidecars name each cell's
    current one, the event logs every earlier one."""
    out = set()
    if metas is None:
        metas = A._NAMED_INDEX.read(A.STATE_DIR)
    for _mtime, m in metas:
        if m.get("sid"):
            out.add(str(m["sid"]))
    for _mtime, m in A._PANE_LOGS.read(A.STATE_DIR):
        out.update(str(x) for x in (m.get("sids") or ()))
    return out


def _opening(p, st):
    """(entrypoint, opened with a typed prompt) for one transcript.

    The entrypoint is the CLI surface that wrote it: sdk-cli, cli,
    claude-vscode. A fork opens on copied history instead of a prompt."""
    ck = (st.st_mtime_ns, st.st_size)
    hit = A._KIND_CACHE.get(str(p))
    if hit and hit[0] == ck:
        return hit[1]
    entry, prompted = "", False
    with open(p, encoding="utf-8", errors="replace") as f:
        for i, ln in enumerate(f):
            if i > 40:
                break
            if not entry:
                m = _ENTRYPOINT.search(ln)
                entry = m.group(1) if m else ""
            if '"user"' not in ln:
                continue
            try:
                o = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(o, dict) or o.get("type") != "user":
                continue
            c = _content(o)
            prompted = isinstance(c, str) or not any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in (c if isinstance(c, list) else []))
            entry = entry or str(o.get("entrypoint") or "")
            break
    out = (entry, prompted)
    A._KIND_CACHE[str(p)] = (ck, out)
    return out


_WORKER_BRIEF = b"Task delegated to you by"
_WORKER_HEAD = {}        # transcript path -> opens with a delegation brief (a head never changes)


def _worker_sids():
    """Session ids of delegated worker panes (the children registry, no worker panes in the picker)."""
    try:
        recs = A._children().children(slim=True)      # without events (5 of its 7.4 MB): the full copy cost 0.08 s
    except Exception:
        return set()
    return {str(r["child_sid"]) for r in (recs.values() if isinstance(recs, dict) else recs)
            if r.get("delegate") and r.get("child_sid")}


def _worker_head(p):
    """Does the transcript open with a delegation brief? Catches workers the registry lost."""
    key = str(p)
    hit = _WORKER_HEAD.get(key)
    if hit is None:
        try:
            with open(p, "rb") as f:
                hit = _WORKER_BRIEF in f.read(24_000)
        except OSError:
            return False
        _WORKER_HEAD[key] = hit
    return hit


def _kind(p, st, keep, panes, stars=frozenset(), workers=frozenset()):
    """A conversation the owner had ("chat") or a worker run ("auto").

    `entrypoint` alone does not separate them: a pane and `claude -p` both
    write sdk-cli. The Workbench's own record does: a pane conversation's id
    is in a cell sidecar or event log (measured on the fun folder 2026-10-05:
    every pane chat linked; every unlinked sdk-cli file a worker, grader,
    probe or round-table seat). A worker is an sdk run that opens with its
    brief; a fork opens on copied history, and the terminal or VS Code means
    a person typed it. Starred and named are kept. On any doubt, chat:
    hiding a real conversation is the failure this exists to fix.

    A delegated worker pane is the exception to "named is kept": its pane is
    linked and the delegation names it, so it read as a chat and buried the owner's
    own (37 of the newest 60 transcripts, 28-10). The children registry and the
    brief it opens with say it is a worker; only a star keeps it.
    """
    sid = p.stem
    if sid in stars:
        return "chat"
    if sid in workers or _worker_head(p):
        return "auto"
    if sid in keep or sid in panes:
        return "chat"
    try:
        entry, prompted = A._opening(p, st)
    except Exception:
        return "chat"
    return "auto" if entry.startswith("sdk") and prompted else "chat"


# ── what the owner typed: the picker's order ────────────────────────────────
# File age ranks a worker's wake or a pane left open above the chats the owner used. The order is his own activity:
# the last prompt he typed, pushed forward by how many he typed (a 40-prompt conversation outranks a 1-prompt one
# about a day and a half newer). A conversation he never typed in sorts last, by file age.
ACT_FILE = "history-activity.json"
BONUS_S = 6 * 3600                 # per doubling of (1 + typed prompts)
_ACT = {}                          # sid -> [size, offset scanned, typed prompts, last typed epoch]
_ACT_STATE = {"loaded": False, "dirty": False}


def _act_load():
    if _ACT_STATE["loaded"]:
        return
    _ACT_STATE["loaded"] = True
    try:
        d = json.loads((A.STATE_DIR / ACT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    # [size, offset, typed, last] per sid; a hand-edited or foreign row is rescanned, not a TypeError on every open
    _ACT.update({k: v for k, v in d.items() if isinstance(v, list) and len(v) == 4
                 and all(isinstance(x, (int, float)) for x in v)} if isinstance(d, dict) else {})


def _act_save():
    if not _ACT_STATE["dirty"]:
        return
    _ACT_STATE["dirty"] = False
    try:
        tmp = A.STATE_DIR / (ACT_FILE + ".tmp")
        A.STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(_ACT), encoding="utf-8")
        os.replace(tmp, A.STATE_DIR / ACT_FILE)
    except OSError:
        pass


def _iso_epoch(ts):
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _typed(ln):
    """Epoch of a prompt the owner typed on this raw transcript line, else 0: a user message that is not a tool
    result, a slash command, an interruption note or text the Workbench put in front of the prompt."""
    if b'"type":"user"' not in ln or not _is_message(ln):
        return 0.0
    try:
        o = json.loads(ln)
    except ValueError:
        return 0.0
    c = _content(o)
    blocks = [c] if isinstance(c, str) else [b.get("text", "") for b in (c if isinstance(c, list) else [])
                                              if isinstance(b, dict) and b.get("type") == "text"]
    for t in blocks:
        t = IT.strip_injected(str(t))
        if t and not t.startswith("<"):
            return _iso_epoch(o.get("timestamp")) or 1.0
    return 0.0


def _activity(p, st, deadline=None):
    """(typed prompts, last typed epoch) for one transcript, read from where the last look stopped.
    Past `deadline` an unscanned file reads as (0, 0) and the next call carries on."""
    _act_load()
    sid, size = p.stem, st.st_size
    n, last, off = 0, 0.0, 0
    hit = _ACT.get(sid)
    if hit and hit[0] <= size and hit[1] <= size:
        _sz, off, n, last = hit
        if size == _sz:
            return n, last
    if deadline is not None and time.monotonic() > deadline:
        return (n, last) if hit else (0, 0.0)
    try:
        with open(p, "rb") as f:
            f.seek(off)
            while True:
                ln = f.readline()
                if not ln.endswith(b"\n"):          # the line being written: read it next time
                    break
                off += len(ln)
                if b'"type":"user"' in ln:
                    t = _typed(ln)
                    if t:
                        n += 1
                        last = max(last, t)
    except OSError:
        return n, last
    _ACT[sid] = [size, off, n, last]
    _ACT_STATE["dirty"] = True
    return n, last


def _effective(n, last, mtime):
    """The time a conversation ranks at: the owner's last prompt plus the bonus for how much he typed. Conversations
    he never typed in rank by file age, below every one he did."""
    if not n:
        return (0, mtime)
    return (1, last + BONUS_S * math.log2(1 + n))


def _candidates(cwd, auto=False, stats=None, budget=2.0):
    """(file, stat, kind, rank) for every conversation in this directory the picker may list, best first.

    Starred first, then the order of `_effective` (what the owner typed, not file age). Worker runs and delegated
    worker panes (`_kind` == "auto") are left out unless `auto`; `stats["hidden"]` counts them. `budget` bounds
    the first read of the typed prompts (the folder is gigabytes): files not reached rank by file age until the
    next call has read them.
    """
    files = []
    for d in A._proj_dirs(cwd):
        try:
            with os.scandir(d) as entries:
                for f in entries:
                    try:
                        if os.path.normcase(f.name).endswith(".jsonl") and f.is_file():
                            files.append((Path(f.path), f.stat()))
                    except OSError:
                        continue
        except OSError:
            continue
    stars = A._stars()
    files.sort(key=lambda r: -r[1].st_mtime)
    # one sidecar read serves both: each one costs a stat per cell
    metas = A._NAMED_INDEX.read(A.STATE_DIR)
    names = A._named(metas)
    keep = stars | set(names)
    try:
        panes = A._pane_sids(metas)
    except Exception:                    # no record to judge by: hide nothing
        panes, auto = set(), True
    workers = _worker_sids()
    deadline = time.monotonic() + budget
    out, hidden = [], 0
    for f, st in files:
        kind = A._kind(f, st, keep, panes, stars, workers)
        if kind == "auto" and not auto:
            hidden += 1
            continue
        n, last = _activity(f, st, deadline) if kind == "chat" else (0, 0.0)
        out.append((f, st, kind, (f.stem in stars,) + _effective(n, last, st.st_mtime) + (st.st_mtime,), n, last))
    _act_save()
    out.sort(key=lambda r: r[3], reverse=True)
    if stats is not None:
        stats["hidden"] = hidden
        stats["partial"] = time.monotonic() > deadline     # some typed prompts may be unread: the next call reads on
    return out, stars, names


def _row(f, st, kind, rank, n, last, stars, names):
    d = dict(A._describe(f))
    d["starred"] = f.stem in stars
    d["provider"] = "anthropic"
    d["typed"] = n
    d["rank"] = rank[1] * 1e11 + rank[2]        # tier 1 = the owner typed in it; below, file age
    if last:
        d["last_typed"] = last
    if kind == "auto":
        d["auto"] = True
    if names.get(f.stem):
        d["title"] = names[f.stem]
        d["named"] = True
    return d


def _past(cwd, limit=40, auto=False, stats=None):
    """Past conversations for this directory: starred first, then the ones the owner typed in most recently
    (`_candidates`). Worker runs and worker panes are left out unless `auto`."""
    cand, stars, names = A._candidates(cwd, auto=auto, stats=stats)
    out = []
    for f, st, kind, rank, n, last in cand:
        if len(out) >= limit:
            break
        try:
            out.append(A._row(f, st, kind, rank, n, last, stars, names))
        except OSError:                  # another pane may have just archived it
            continue
    return out


# ── find a conversation by what it was about ──────────────────────────
# "we were talking about rockets yesterday": the content words go to the transcript search (transcripts.find, the
# index recall.py uses), the day word narrows by when the owner typed. No model call: the words are the signal.
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _day_hint(text, now=None):
    """(start epoch, end epoch) the words ask for, or None: today, yesterday, last night, this/last week,
    N days ago, last month, a weekday name (the latest one before now)."""
    low = " " + str(text or "").lower() + " "
    now = datetime.fromtimestamp(now) if now else datetime.now()
    sod = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = 86400
    t0 = sod.timestamp()
    m = re.search(r"\b(\d{1,3}|a|two|three|four|five)\s+days?\s+ago\b", low)
    if m:
        n = {"a": 1, "two": 2, "three": 3, "four": 4, "five": 5}.get(m.group(1)) or int(m.group(1))
        return t0 - n * day, t0 - (n - 1) * day
    if re.search(r"\b(yesterday|last night)\b", low):
        return t0 - day, t0
    if re.search(r"\b(today|this morning|tonight)\b", low):
        return t0, t0 + day
    if re.search(r"\blast week\b", low):
        mon = t0 - sod.weekday() * day
        return mon - 7 * day, mon
    if re.search(r"\bthis week\b", low):
        return t0 - sod.weekday() * day, t0 + day
    if re.search(r"\blast month\b", low):
        return t0 - 31 * day, t0
    for i, name in enumerate(_DAYS):
        if re.search(r"\b" + name + r"\b", low):
            back = (sod.weekday() - i) % 7 or 7
            return t0 - back * day, t0 - (back - 1) * day
    return None


def search(cwd, query, auto=False, limit=8):
    """The conversations in this directory that best answer a plain-words query, best first, each row the
    picker's own plus `score` and `snippet`. Only conversations the picker lists (so resumable, no workers).
    """
    import recall                         # tools/, on sys.path from the top of this module
    from panes import transcripts
    cand, stars, names = A._candidates(cwd, auto=auto)
    by = {c[0].stem: c for c in cand}
    hint = _day_hint(query)
    chosen = recall._lead(recall.terms(query), 3)
    score, snip = {}, {}
    for term in chosen:
        try:
            rows = transcripts.find(query=term, read_only=True, search_status={})
        except Exception:
            continue
        rows = [r for r in rows if r.get("sid") in by]
        idf = max(0.3, math.log10((len(by) + 10) / (1 + len(rows))) + 0.3)
        for r in rows:
            ms = r.get("matches") or []
            you = [m for m in ms if m.get("speaker") == "User"]
            sc = (1.3 if " " in term else 1.0) * idf * (1 + math.log1p(len(ms)) + 1.5 * math.log1p(len(you)))
            if r.get("metadata_match"):
                sc += 2
            score[r["sid"]] = score.get(r["sid"], 0) + sc
            if (you or ms) and r["sid"] not in snip:
                snip[r["sid"]] = (you or ms)[0].get("excerpt") or ""
    for sid, (f, st, kind, rank, n, last) in by.items():
        nm = (names.get(sid) or "").lower()
        hit = sum(1 for t in chosen if t in nm)
        if hit:
            score[sid] = score.get(sid, 0) + 2 * hit
    if hint:
        t0, t1 = hint
        for sid, (f, st, kind, rank, n, last) in by.items():
            if t0 <= (last or st.st_mtime) < t1:         # "yesterday" alone lists what the owner used that day
                score[sid] = score.get(sid, 0) + (3 if chosen else 1)
    elif not chosen:
        return []
    order = sorted(score, key=lambda sid: (score[sid], by[sid][3]), reverse=True)[:limit]
    out = []
    for sid in order:
        f, st, kind, rank, n, last = by[sid]
        try:
            d = A._row(f, st, kind, rank, n, last, stars, names)
        except OSError:
            continue
        d["score"] = round(score[sid], 2)
        if snip.get(sid):
            d["snippet"] = " ".join(snip[sid].split())[:200]
        out.append(d)
    return out


def _blocks(row):
    c = _content(row)
    return c if isinstance(c, list) else []


def _pair_map(rows):
    """tool_use id -> uuid of the row issuing it, and of the row answering it."""
    use, res = {}, {}
    for r in rows:
        u = r.get("uuid")
        if not u:
            continue
        for b in A._blocks(r):
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("id"):
                use[b["id"]] = u
            elif b.get("type") == "tool_result" and b.get("tool_use_id"):
                res[b["tool_use_id"]] = u
    return use, res


def _expand(rows, drop):
    """A tool_use without its result is a malformed conversation the API will
    reject, so the two are always dropped together — in both directions."""
    use, res = A._pair_map(rows)
    by = {r.get("uuid"): r for r in rows if r.get("uuid")}
    out, queue = set(), list(drop)
    while queue:
        u = queue.pop()
        if u in out or u not in by:
            continue
        out.add(u)
        for b in A._blocks(by[u]):
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and res.get(b.get("id")):
                queue.append(res[b["id"]])
            elif b.get("type") == "tool_result" and use.get(b.get("tool_use_id")):
                queue.append(use[b["tool_use_id"]])
    return out


def transcript_path(cwd, sid):
    for d in A._proj_dirs(cwd):
        f = d / f"{sid}.jsonl"
        if f.is_file():
            return f
    return None


# ── replay: the transcript read backwards, one page at a time ─────────
# Text the Workbench itself puts in front of a prompt (turns.py) is cut by tools/injected_text.py, the one list every
# reader shares: a live turn shows only what was typed; a replayed one must too. A headed pane stores the pace line and
# the prompt as ONE string ("[pace] ...\n\nwhy is ..."): the old startswith filter here dropped that whole prompt from
# _typed and showed the pace line in the replayed bubble ("this bug ocurred 10 times already").
_CMD = re.compile(r"<command-name>(.*?)</command-name>(?:.*?<command-args>(.*?)</command-args>)?",
                  re.S)


def _lines_back(f, end, stats):
    """(offset, bytes) of every line that ends at or before `end`, newest first.

    Reads REPLAY_CHUNK bytes at a time from `end` towards the start, so a page
    near the end of a 60 MB transcript reads a few hundred KB of it.
    `stats["read"]` counts the bytes read.
    """
    pos, buf = end, b""
    while True:
        j = len(buf)
        while True:
            i = buf.rfind(b"\n", 0, j)
            if i < 0:
                break
            if buf[i + 1:j].strip():
                yield pos + i + 1, buf[i + 1:j]
            j = i
        buf = buf[:j]
        if pos == 0:
            if buf.strip():
                yield 0, buf
            return
        n = min(A.REPLAY_CHUNK, pos)
        pos -= n
        f.seek(pos)
        data = f.read(n)
        stats["read"] += len(data)
        buf = data + buf


def _when(o):
    """A transcript row's ISO time as epoch seconds; None if it has none."""
    try:
        return round(datetime.fromisoformat(str(o["timestamp"]).replace("Z", "+00:00")).timestamp(), 3)
    except (KeyError, ValueError, TypeError):
        return None


def _shot_files(sid):
    """Stored pasted images of this session, by size: {bytes: [name, ...]}."""
    out = {}
    try:
        for f in A.SHOT_DIR.glob(f"{sid[:8]}-*"):
            if A._SHOT_NAME.match(f.name):
                out.setdefault(f.stat().st_size, []).append(f.name)
    except OSError:
        pass
    return out


def _shot_of(block, files):
    """The stored file an image block was sent from, or None.

    The pane writes each pasted image to SHOT_DIR and sends those very bytes,
    so a file of the same size and content is that image. Matched by size
    first; only a candidate is ever decoded and read.
    """
    src = block.get("source")
    if not files or not isinstance(src, dict) or src.get("type") != "base64" or not isinstance(src.get("data"), str):
        return None
    data = src["data"]
    names = files.get(len(data) * 3 // 4 - data[-2:].count("="), ())
    try:
        raw = base64.b64decode(data) if names else b""      # once, not once per same-size candidate
    except ValueError:
        return None
    for name in names:
        try:
            if (A.SHOT_DIR / name).read_bytes() == raw:
                return {"url": "/api/agent/shot?f=" + name, "name": name,
                        "media_type": src.get("media_type") or ""}
        except (OSError, ValueError):
            continue
    return None


def _line_events(o, off, cwd, files):
    """The events a live turn emitted for one transcript line (claude_events.py).

    Returns (events, prompt, uses, results): `prompt` is true for a message
    the user typed, the start of a turn; `uses` and `results` are the ids this
    line opens and answers: tool calls, and a compaction as "cmp" (its summary
    is the next user line, but not always that line's parent; replay_page
    gives it the id of the boundary before it).
    """
    t = o.get("type")
    if t not in ("user", "assistant", "system") or o.get("isSidechain"):
        return [], False, (), ()
    row, when = o.get("uuid"), A._when(o)
    base = {"replayed": True, "off": off, **({"row": row} if row else {}),
            **({"t": when} if when else {})}
    parent = o.get("parent_tool_use_id")
    if t == "system":
        if o.get("subtype") != "compact_boundary" or not row:
            return [], False, (), ()
        cm = o.get("compactMetadata") if isinstance(o.get("compactMetadata"), dict) else {}
        pre, post = cm.get("preTokens"), cm.get("postTokens")
        return [{**base, "kind": "compact", "id": "cmp-" + row,
                 "trigger": cm.get("trigger") or "manual",
                 "pre": pre if isinstance(pre, int) else None,
                 "post": post if isinstance(post, int) else None}], False, ("cmp",), ()
    m = o.get("message") if isinstance(o.get("message"), dict) else {}
    c = m.get("content")
    if t == "assistant":
        out, uses = [], []
        for b in (c if isinstance(c, list) else []):
            if not isinstance(b, dict):
                continue
            k = b.get("type")
            if k == "text" and (said := replyline.take_tag(b.get("text"))[1]).strip():
                out.append({**base, "kind": "text", "text": A.clip_text(said),
                            "parent": parent, "model": m.get("model")})
            elif k == "thinking" and isinstance(b.get("thinking"), str) and b["thinking"].strip():
                out.append({**base, "kind": "thinking", "text": b["thinking"][:A.MAX_TEXT],
                            "parent": parent})
            elif k == "tool_use":
                inp = b.get("input") or {}
                name = b.get("name") or "tool"
                ev = {**base, "kind": "tool", "id": b.get("id"), "name": name,
                      "summary": A._summary(name, inp), "input": A._pretty(inp),
                      "parent": parent, "spawns": name in A.SUBAGENT_TOOLS}
                if name in A.SUBAGENT_TOOLS and isinstance(inp, dict):
                    ev["agent"] = inp.get("subagent_type") or ""
                # An Edit's diff is in its own input. A Write's would be taken
                # against the file as it is today, not what it wrote over.
                d = A._edit_diff(name, inp, cwd) if name == "Edit" else None
                if d:
                    ev["diff"] = d
                out.append(ev)
                if b.get("id"):
                    uses.append(b["id"])
        return out, False, tuple(uses), ()
    # a user line: a typed prompt, tool results, or the CLI talking
    if o.get("isMeta"):
        return [], False, (), ()
    s = c.strip() if isinstance(c, str) else None
    if s is not None and (o.get("isCompactSummary") or s.startswith(A.Session.COMPACT_HEAD)):
        if o.get("isCompactSummary"):
            return [{**base, "kind": "compact_text", "id": None,
                     "text": s[:A.MAX_TEXT]}], False, (), ("cmp",)
        return [{**base, "kind": "notice", "text": s[:600]}], False, (), ()
    if s is not None:
        s = IT.unwrap(s, any_paste=True).strip()     # a headed prompt: the whole turn typed as one paste
        raw = s
        if s.startswith("<command-name>"):
            mm = _CMD.search(s)
            cmd = " ".join(x.strip() for x in (mm.groups() if mm else ()) if x and x.strip())
            if not cmd:
                return [], False, (), ()
            return [{**base, "kind": "user", "text": cmd[:A.MAX_TEXT], **prompt_from.of_row(o, cmd)}], True, (), ()
        if s.startswith("<local-command-stdout>"):
            inner = re.sub(r"</?local-command-stdout>", "", s).strip()
            if not inner or inner.rstrip(".") == "Compacted":
                return [], False, (), ()
            return [{**base, "kind": "notice", "text": inner[:600]}], False, (), ()
        if s.startswith("<"):
            # a paste of his that opens with a tag reads as a notice, but is his: origin says so
            return [{**base, "kind": "notice", "text": s[:600],
                     **({"by": "tin"} if isinstance(o.get("origin"), dict) and o["origin"].get("kind") == "human" else {})}], False, (), ()
        s = IT.strip_injected(s)
        if not s:
            return [], False, (), ()
        return [replyline.his_event({**base, "kind": "user", "text": s[:A.MAX_TEXT], **prompt_from.of_row(o, raw)}, when)], True, (), ()
    out, results, texts, shots, n = [], [], [], [], 0
    src = o.get("sourceToolUseID") or o.get("source_tool_use_id")
    for b in (c if isinstance(c, list) else []):
        if not isinstance(b, dict):
            continue
        k = b.get("type")
        if k == "tool_result":
            out.append({**base, "kind": "tool_result", "id": b.get("tool_use_id"),
                        "is_error": bool(b.get("is_error")), "parent": parent,
                        "text": A._flat(b.get("content"))})
            if b.get("tool_use_id"):
                results.append(b["tool_use_id"])
        elif k == "text":
            x = b.get("text").strip() if isinstance(b.get("text"), str) else ""
            if x.startswith(keeps.HEAD):
                # the Gists a compaction dropped, carried here: back on its row
                gists, drift = keeps.parse(x)
                pins = keeps.parse_pins(x)
                out.append({**base, "kind": "compact_keep", "id": None,
                            "lines": gists, "drift": drift, **({"pins": pins} if pins else {})})
            x = IT.strip_injected(x)
            if x:
                texts.append(x)
        elif k == "image":
            n += 1
            hit = A._shot_of(b, files)
            if hit:
                shots.append(hit)
    if src and texts:
        # a skill's body: it belongs to the call that loaded it
        out.append({**base, "kind": "tool_result", "id": src, "parent": parent,
                    "text": "\n\n".join(texts)[:A.MAX_TEXT]})
        return out, False, (), tuple(results) + (src,)
    if texts or n:
        ev = replyline.his_event({**base, "kind": "user", "text": "\n\n".join(texts)[:A.MAX_TEXT], **prompt_from.of_row(o, "\n\n".join(texts))}, when)
        if shots:
            ev["shots"] = shots
        if n > len(shots):
            ev["shots_n"] = n - len(shots)    # gone from disk: say how many
        out.append(ev)
        return out, True, (), tuple(results)
    return out, False, (), tuple(results)


# the kinds the pane draws as a top-level row of their own (transcript.js `_tail`)
_ROW_KINDS = ("user", "text", "thinking", "tool", "compact", "notice")


def replay_page(path, cwd, sid, before=None, limit=None, chars=None):
    """One page of a transcript, oldest event first, ending just before `before`.

    `before` is a byte offset from an earlier page (None: the end of the file).
    A page holds whole turns: it stops at a typed message once it has `limit`
    rows, and only past three times that at any point where no tool call is
    cut from its result. `cursor` is where the page starts; the next older page
    is `before=cursor`. `earlier` counts the messages above it.
    """
    limit = limit or A.REPLAY_PAGE
    stats, picked = {"read": 0}, []
    rows = used = 0
    open_, cursor, summaries = set(), 0, []
    files = A._shot_files(sid)
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        end = size if before is None else max(0, min(int(before), size))
        for off, raw in A._lines_back(f, end, stats):
            cursor = off
            try:
                o = json.loads(raw)
            except ValueError:
                continue                      # a malformed or half-written line
            if not isinstance(o, dict):
                continue
            evs, prompt, uses, results = A._line_events(o, off, cwd, files)
            open_.update(results)
            open_.difference_update(uses)
            for e in evs:
                if e["kind"] in ("compact_text", "compact_keep"):
                    summaries.append(e)
                elif e["kind"] == "compact":
                    for x in summaries:       # newer, so already seen
                        x["id"] = e["id"]
                    summaries.clear()
            if evs:
                picked.append(evs)
                rows += sum(1 for e in evs if e["kind"] in _ROW_KINDS and not e.get("parent"))
                used += sum(len(e.get("text") or "") for e in evs)
            full = rows >= limit or (chars is not None and used >= chars)
            if full and not open_ and (prompt or rows >= 3 * limit) or rows >= 6 * limit:
                break
        else:
            cursor = 0
    events = replyline.stamp_page([e for evs in reversed(picked) for e in evs], path, cwd, A)
    return {"events": events, "cursor": cursor, "more": cursor > 0,
            "earlier": A._earlier(path, cursor), "read": stats["read"], "rows": rows}


def _is_message(ln):
    """Does this raw line hold a message the pane shows: a typed prompt or a
    reply's text? Bytes only, no parse: a quote inside a string is escaped,
    so `"type":"text"` can only be a real key."""
    if (b'"isSidechain":true' in ln or b'"isMeta":true' in ln
            or not ln.rstrip().endswith(b"}")):        # cut short: the parse skips it too
        return False
    if b'"type":"assistant"' in ln:
        return b'"type":"text"' in ln
    if b'"type":"user"' not in ln:
        return False
    if b'"content":"<' in ln:
        return (b'"content":"<command-name>' in ln     # a slash command is a message
                or b'"content":"<pasted_content' in ln)   # so is a headed pane's prompt: the turn typed as one paste
    return not (b'"type":"tool_result"' in ln or b'"isCompactSummary":true' in ln
                or b'"sourceToolUseID"' in ln or b'[Request interrupted' in ln)


def _earlier(path, cursor):
    """How many messages start before `cursor`.

    The offsets of every message line are indexed once per transcript and
    extended as it grows, so a page after the first is a bisect, not a scan.
    """
    if cursor <= 0:
        return 0
    key = str(path)
    try:
        st = os.stat(path)
    except OSError:
        return 0
    ix = A._REPLAY_INDEX.get(key)
    if ix is None or st.st_size < ix["done"]:
        ix = {"done": 0, "offs": []}         # new, or rewritten shorter
    if ix["done"] < st.st_size:
        with open(path, "rb") as f:
            f.seek(ix["done"])
            pos, carry = ix["done"], b""
            while True:
                data = f.read(4 * 1024 * 1024)
                if not data:
                    break
                data = carry + data
                start = 0
                while True:
                    i = data.find(b"\n", start)
                    if i < 0:
                        break
                    if A._is_message(data[start:i]):
                        ix["offs"].append(pos + start)
                    start = i + 1
                pos += start
                data = data[start:]
                carry = data
            ix["done"] = pos                  # a half-written last line waits
    A._REPLAY_INDEX.pop(key, None)
    A._REPLAY_INDEX[key] = ix                 # newest last; the oldest goes first
    while len(A._REPLAY_INDEX) > 8:
        A._REPLAY_INDEX.pop(next(iter(A._REPLAY_INDEX)))
    return bisect.bisect_left(ix["offs"], cursor)


def _row_offset(path, row):
    """Byte offset of the line whose uuid is `row`, searched from the end."""
    want = b'"uuid":"' + row.encode() + b'"'
    with open(path, "rb") as f:
        end = os.fstat(f.fileno()).st_size
        for off, raw in A._lines_back(f, end, {"read": 0}):
            if want in raw:
                return off
    return None


def replay_transcript(s, cwd, sid):
    """Put a resumed session's newest page into the pane. Returns a report."""
    path = A.transcript_path(cwd, sid)
    if path is None:
        return {"ok": False, "why": "no transcript file found for this session"}
    try:
        page = A.replay_page(path, cwd, sid, limit=A.REPLAY_ROWS, chars=A.REPLAY_CHARS)
    except OSError as e:
        return {"ok": False, "why": f"could not read the transcript ({e})"}
    shown = tools = 0
    for ev in page["events"]:
        if ev["kind"] in ("user", "text") and not ev.get("parent"):
            shown += 1
        elif ev["kind"] == "tool":
            tools += 1
        s._put(ev, persist=False)
    return {"ok": True, "shown": shown, "tools": tools, "earlier": page["earlier"],
            "cursor": page["cursor"]}


def fork_transcript(cwd, sid, drop_rows, new_sid=None):
    """Write a pruned copy under a NEW session id. Returns (new_sid, stats).

    The original is opened READ ONLY and never written, and the copy lands via
    a temp file plus os.replace — so a fork interrupted at any point (the server
    is restarted often, including by other agents) leaves the original intact
    and no half-written file behind the new id.
    """
    src = A.transcript_path(cwd, sid)
    if src is None:
        raise RuntimeError(f"no transcript on disk for session {sid[:8]} — it has "
                           "not been written yet; send a turn first")
    rows = []
    for ln in src.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict):           # a `1` or `[]` line raised on r.get below
            rows.append(r)

    drop = A._expand(rows, {r for r in drop_rows if r})
    if not drop:
        raise RuntimeError("nothing to remove")
    kept_conv = sum(1 for r in rows
                    if r.get("type") in A.CHAIN and r.get("uuid") not in drop)
    if not kept_conv:
        raise RuntimeError("that would remove the whole conversation — "
                           "start a new session instead")

    new_sid = new_sid or str(uuid.uuid4())
    remap, out = {}, []

    def resolve(pu):
        seen = 0
        while pu in remap and seen < 10000:
            pu = remap[pu]
            seen += 1
        return pu

    for r in rows:
        u = r.get("uuid")
        if u and u in drop:
            remap[u] = resolve(r.get("parentUuid"))
            continue
        r = dict(r)
        if r.get("parentUuid"):
            r["parentUuid"] = resolve(r["parentUuid"])
        if r.get("sessionId"):
            r["sessionId"] = new_sid
        out.append(r)

    dst = src.with_name(f"{new_sid}.jsonl")
    tmp = src.with_name(f".{new_sid}.jsonl.part")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for r in out:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)              # atomic: readers see old or new, never half
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return new_sid, {"rows_in": len(rows), "rows_out": len(out),
                     "dropped": len(drop), "asked": len([r for r in drop_rows if r]),
                     "removed": sorted(drop), "file": str(dst)}
