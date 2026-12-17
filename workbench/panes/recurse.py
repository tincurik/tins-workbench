"""The conversation tree's store: every recurse tree a chat's agent saved, oldest first (static/panes/agent/tree.js draws them).

A service, not a pane. The agent saves with tools/recurse_save.py (the recurse skill, on the Tree pill's Refresh or a typed
/recurse); this reads .workbench/recurse/<session id>.jsonl, one {"at": epoch, "tree": text} per line.
    GET  /api/recurse/tree?sid=<session id>   -> {"snaps": [{"at", "tree"}, ...]}
    POST /api/recurse/save {sid, tree[, at]}  -> {"ok": true}   (the same append, for a test copy's seed)
"""
import json
import math
from pathlib import Path
import re
import time

import core

SID = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
KEEP = 200                     # refreshes a chat keeps on the arrows; a day of busy use is about 20


def path(sid, ws=None):
    return Path(ws or core.WS) / ".workbench" / "recurse" / f"{sid}.jsonl"


def valid(tree):
    """A tree the pill can draw: some lines, exactly one ← (where the chat is)."""
    lines = [line for line in str(tree or "").splitlines() if line.strip()]
    return bool(lines) and sum(line.split(" || ")[0].split(" | ")[0].count("←") for line in lines) == 1   # marks sit after the title


def save(sid, tree, at=None, ws=None):
    p = path(sid, ws)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        at = float(at or time.time())
        if not math.isfinite(at):
            raise ValueError(at)
    except (ValueError, TypeError, OverflowError):
        at = time.time()                                # a bad stamp from the caller is now, not a 500
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": at, "tree": str(tree).rstrip()}, ensure_ascii=False) + "\n")
    return p


def snaps(sid, ws=None):
    try:
        lines = path(sid, ws).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-KEEP:]:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and valid(d.get("tree")):
            out.append({"at": d.get("at") or 0, "tree": d["tree"]})
    return out


def _tree(q):
    sid = q.get("sid", [""])[0]
    return {"snaps": snaps(sid) if SID.match(sid) else []}


def _save(q, body):
    body = body or {}
    sid, tree = str(body.get("sid") or ""), str(body.get("tree") or "")
    if not SID.match(sid) or not valid(tree):
        return {"error": "needs a session id and a tree with exactly one ←"}
    save(sid, tree, body.get("at"))
    return {"ok": True}


ROUTES = {"/api/recurse/tree": _tree,
          "/api/recurse/save": _save}
