"""Ghost mode: an incognito agent pane ("a slider with a cool ghost icon - when its
turned on and transcript isnt visible by other agents and doesnt get saved its basically like incognito
mode").

A ghost conversation keeps its working copy where nothing that reads chat history looks, and that copy
is deleted when the conversation ends: the pane's ring log and sidecar live in STATE_DIR/ghost/ (every
reader of STATE_DIR globs `*.jsonl` / `*.meta.json` non-recursively), and per-conversation scratch (the
Claude memory copy, OpenCode and Pi session stores) in STATE_DIR/ghost/<conversation_id>/. It survives a
page reload and a server self-restart like any pane (the CLI keeps running under its agent host), and is
wiped by `wipe()` when it ends: ghost switched off, a new session, End, a resume, or GHOST_IDLE with
nobody viewing it (the reaper, and `sweep()` for a server that died first).

Per provider, what stays off disk:
  anthropic  `--no-session-persistence` (no transcript), auto-memory pointed at a throwaway copy,
             `autoUploadSessions: false`; the CLI's per-session dirs are deleted at the end.
  openai     the Codex thread starts `ephemeral` (no rollout, no session index or sqlite row).
  google     agy has no such switch: its conversation files and summary row exist while the chat
             is open and are deleted at the end.
  local      no history record; OpenCode and Pi keep their sessions in the ghost dir.
The providers' servers still see the traffic, and usage meters still count it.
"""
from contextlib import closing
from pathlib import Path
import json
import os
import re
import shutil
import sqlite3
import time

from . import agent as A

# Unviewed this long, a ghost chat ends and is wiped (a closed tab cannot be told from a reload, so
# this is what "closing" a ghost pane means). Overridable for tests.
GHOST_IDLE = int(os.environ.get("WB_GHOST_IDLE") or 12 * 3600)

TITLE = "Ghost chat"

# A session or conversation id names files to delete, so it must be one plain name: "..", "/" or "" would reach a parent
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")

# Rides the system prompt of a ghost conversation, every provider.
SYSTEM = ("GHOST MODE (incognito): the owner turned on ghost mode for this chat. Its transcript is not saved and "
          "other agents cannot see it. Keep it that way: do not write memories, notes, todos, letters, "
          "Board items, commits or files that record or summarise this conversation, and do not delegate "
          "or message other agents about it, unless the owner asks for that explicitly. Work you are asked to "
          "do (files, runs) is real and stays.")

LOST = ("ghost chat: the agent process had to start again, and nothing was saved to resume from, so the "
        "model no longer has the earlier messages (they are still shown here)")


def root():
    return A.STATE_DIR / "ghost"


def paths(key):
    """(ring log, sidecar) of the ghost conversation under pane `key`."""
    return root() / f"{key}.jsonl", root() / f"{key}.meta.json"


def is_ghost(key):
    return paths(key)[1].exists()


def home(s):
    """Per-conversation scratch: Claude's memory copy, OpenCode and Pi data."""
    d = root() / str(s.conversation_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _git_root(cwd):
    p = Path(cwd).resolve()
    for d in (p, *p.parents):
        if (d / ".git").exists():
            return d
    return p


def memory_dir(s):
    """A throwaway copy of the project's auto memory: the agent still reads what it knows about the owner,
    and anything it writes there goes when the chat does."""
    d = home(s) / "memory"
    if not d.exists():
        src = None
        for c in (_git_root(s.cwd), s.cwd):
            for p in A._proj_dirs(c):
                if (p / "memory").is_dir():
                    src = p / "memory"
                    break
            if src:
                break
        try:
            if src:
                shutil.copytree(src, d)
            else:
                d.mkdir(parents=True, exist_ok=True)
        except OSError:
            d.mkdir(parents=True, exist_ok=True)
    return d


def _rm(p):
    try:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        elif p.exists() or p.is_symlink():
            p.unlink()
    except OSError:
        pass


def _claude_files(sid):
    """What Claude Code keeps per session id outside its transcript (and the transcript itself, should one
    exist: a ghost never writes it, this is belt and braces)."""
    base = Path.home() / ".claude"
    out = []
    proj = base / "projects"
    if proj.is_dir():
        for d in proj.iterdir():
            if d.is_dir():
                out += [d / f"{sid}.jsonl", d / sid]
    out += [base / "session-env" / sid, base / "file-history" / sid, base / "tasks" / sid]
    for sub in ("todos", "debug"):
        if (base / sub).is_dir():
            out += list((base / sub).glob(f"{sid}*"))
    return out


def _codex_files(sid):
    from .openai_session import HISTORY
    out = [HISTORY / f"{sid}.json"]
    sessions = HISTORY.parent / "sessions"
    if sessions.is_dir():
        out += list(sessions.rglob(f"*{sid}*.jsonl"))
    return out


def agy_dir():
    return Path.home() / ".gemini" / "antigravity-cli"


def _agy_wipe(cid):
    """agy cannot be told not to save, so its conversation (and any subagent conversation under it) is
    deleted: the conversation db, annotations, brain, presence lock and its summary row."""
    base = agy_dir()
    ids = {cid}
    db = base / "conversation_summaries.db"
    if db.exists():
        try:
            with closing(sqlite3.connect(str(db), timeout=5)) as c:
                with c:
                    ids |= {r[0] for r in c.execute(
                        "SELECT conversation_id FROM conversation_summaries WHERE parent_conversation_id=?", (cid,))}
                    c.executemany("DELETE FROM conversation_summaries WHERE conversation_id=?", [(i,) for i in ids])
        except sqlite3.Error:
            pass
    for i in ids:
        if not _ID.fullmatch(str(i)):
            continue
        for p in (base / "conversations" / f"{i}.db", base / "conversations" / f"{i}.db-wal",
                  base / "conversations" / f"{i}.db-shm", base / "annotations" / f"{i}.pbtxt",
                  base / "brain" / i, base / "presence" / f"{i}.lock"):
            _rm(p)


def _shots(*prefixes):
    try:
        d = A.SHOT_DIR
        return [p for x in prefixes if x for p in d.glob(f"{str(x)[:8]}-*")]
    except Exception:
        return []


def wipe_record(key, provider, sid="", conversation_id="", cid="", files=True):
    """Delete everything a ghost conversation left, from what its sidecar says. `files=False` leaves
    the pane's ring log and sidecar: a new ghost chat under the same key already owns them."""
    log, meta = paths(key)
    for p in (log, meta, log.with_suffix(".jsonl.part")) if files else ():
        _rm(p)
    sid, conversation_id, cid = (str(x or "") if _ID.fullmatch(str(x or "")) else "" for x in (sid, conversation_id, cid))
    if conversation_id:
        _rm(root() / conversation_id)
    try:
        from . import providers
        providers.get_adapter(provider).wipe_ghost(sid=sid, cid=cid)
    except Exception:
        pass
    for p in _shots(sid, conversation_id):
        _rm(p)


def wipe(s, files=True):
    """End-of-conversation delete for a live session object, once. Its process must already be stopped."""
    if not getattr(s, "ghost", False) or getattr(s, "_ghost_wiped", False):
        return
    s._ghost_wiped = True
    s.log = s.meta = None             # nothing it does after this lands on disk
    wipe_record(s.key, s.provider, getattr(s, "sid", ""), getattr(s, "conversation_id", ""),
                getattr(s, "cid", ""), files=files)


def _stop_host(key, sid):
    """A ghost CLI still running under its agent host after its server went away."""
    try:
        e = A._keeper_find(key)
        if e and sid and sid in [str(a) for a in e.get("argv") or []]:
            from . import agenthost
            agenthost.stop(e)
    except Exception:
        pass


def sweep(now=None):
    """Wipe ghost leftovers nobody holds: a sidecar unviewed for GHOST_IDLE whose pane is not live
    (a server that died before the reaper got there), and orphan scratch dirs."""
    now = now or time.time()
    d = root()
    if not d.is_dir():
        return 0
    with A._SLOCK:
        snap = [(k, s) for k, s in A._SESSIONS.items() if getattr(s, "ghost", False)]
    live = {k for k, _ in snap}
    held = {str(getattr(s, "conversation_id", "")) for _, s in snap}
    n = 0
    for m in d.glob("*.meta.json"):
        key = m.name[:-len(".meta.json")]
        if key in live:
            continue
        log = m.with_name(key + ".jsonl")
        try: seen = m.stat().st_mtime
        except OSError: continue
        try: seen = max(seen, log.stat().st_mtime)
        except OSError: pass
        if now - seen < GHOST_IDLE:
            continue
        try:
            rec = json.loads(m.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = {}
        if not isinstance(rec, dict):
            rec = {}
        held.discard(str(rec.get("conversation_id") or ""))
        _stop_host(key, str(rec.get("sid") or ""))
        wipe_record(key, rec.get("provider") or "anthropic", rec.get("sid") or "",
                    rec.get("conversation_id") or "", rec.get("cid") or "")
        n += 1
    keep = set(held)
    for m in d.glob("*.meta.json"):
        try:
            keep.add(str(json.loads(m.read_text(encoding="utf-8")).get("conversation_id") or ""))
        except (OSError, ValueError, AttributeError):
            pass
    for x in d.iterdir():
        if x.is_dir() and x.name not in keep:
            try:
                if now - x.stat().st_mtime >= GHOST_IDLE:
                    _rm(x)
                    n += 1
            except OSError:
                pass
    for x in d.glob("*.jsonl"):           # a ring log whose sidecar is gone
        if not x.with_name(x.name[:-len(".jsonl")] + ".meta.json").exists():
            try:
                if now - x.stat().st_mtime >= GHOST_IDLE:
                    _rm(x)
            except OSError:
                pass
    return n
