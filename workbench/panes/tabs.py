"""Workbench tabs: named, saved desks (The owner, 2026-10-05 todo muvqm3n68yy, and 2026-10-09).

A tab is one whole Workbench layout: the panes in the row, their widths, which one is in
front, each cell's project, what each cell follows, and which agent conversation each Agent
cell shows (its pane key). It lives here, on the server, so it survives a reload, a logout,
a reboot, a server restart and another browser. The owner's words: "this Workbench is this tab
and it preserves the state ... if I restart my computer and I select that tab, I go back to
that tab and everything is held".

The browser side is static/app.js (the strip right of Home, the "which tab?" chooser, the
binding of one Chrome tab to one Workbench tab through `?wt=<id>` in the address) and
static/phone.js (the phone's compact switcher). Closing a tab only archives it: it can be
reopened from the chooser, and the agent conversations it showed were never part of it.
Archived tabs older than KEEP_DAYS are dropped on the next write.

STORE. One JSONL under the Workbench home, `~/.claude/workbench-agent/tabs.jsonl`
($WB_TABS overrides), one line per tab, written through jsonledger.mutate (thread lock,
file lock, atomic replace). Last write wins: two Chrome tabs showing the same Workbench tab
both save, and each page re-reads the record when it comes back into view, and polls /api/tabs/revs every
few seconds so a layout an agent wrote (`add-agents`) shows without the owner doing anything. A page's
save carries the uids it last synced (`known`), so cells added on the server since are merged in.
"""
import json
import math
import os
import random
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))
from jsonledger import read_all, mutate  # noqa: E402

KEEP_DAYS = 30
NAME_MAX = 40
MAX_CELLS = 12
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


def path():
    return Path(os.environ.get("WB_TABS") or Path.home() / ".claude/workbench-agent/tabs.jsonl")


class TabError(ValueError):
    pass


def _id():
    return "t" + "".join(random.choice(_ALPHABET) for _ in range(7))


def _word(v, limit=80, extra="-_."):
    """An id, a pane or a project: short, no separators the URL or the key format uses."""
    s = str(v or "").strip()[:limit]
    return s if s and all(c.isalnum() or c in extra for c in s) else None


def _clean_layout(lay):
    if not isinstance(lay, dict):
        return {"cells": [], "sizes": None, "active": 0}
    cells = []
    raw = lay.get("cells")
    for c in (raw if isinstance(raw, list) else [])[:MAX_CELLS]:
        if not isinstance(c, dict) or not _word(c.get("pane")):
            continue
        cells.append({"pane": _word(c.get("pane")), "project": _word(c.get("project")),
                      "uid": _word(c.get("uid"), 40), "follow": _word(c.get("follow"), 40),
                      "agent": _word(c.get("agent"), 80, "-_.:")})   # an agent pane key (routes._key)
    sizes = lay.get("sizes")
    try: sizes = [round(float(x), 2) for x in sizes] if isinstance(sizes, list) and not any(isinstance(x, bool) for x in sizes) else None
    except (TypeError, ValueError): sizes = None
    if sizes and (len(sizes) != len(cells) or any(not math.isfinite(x) or x <= 0 for x in sizes)): sizes = None
    raw_active = lay.get("active")
    try: active = 0 if isinstance(raw_active, bool) else max(0, min(int(raw_active or 0), max(0, len(cells) - 1)))
    except (TypeError, ValueError, OverflowError): active = 0
    return {"cells": cells, "sizes": sizes, "active": active}


def _name(s):
    return " ".join(str(s or "").split())[:NAME_MAX]


def _free_name(items):
    taken = {t.get("name") for t in items if not t.get("archived")}
    n = 1
    while f"Tab {n}" in taken:
        n += 1
    return f"Tab {n}"


def _prune(items, now):
    return [t for t in items if isinstance(t, dict) and (not isinstance(t.get("archived"), (int, float)) or isinstance(t.get("archived"), bool) or now - t["archived"] < KEEP_DAYS * 86400)]


def _find(items, tid):
    for t in items:
        if isinstance(t, dict) and t.get("id") == tid:
            return t
    raise TabError(f"no tab {tid}")


# ── the store ────────────────────────────────────────────────────────────────

def all_tabs():
    return read_all(path())


def get(tid):
    return _find(all_tabs(), str(tid or ""))


def _mutate(fn):
    out = mutate(path(), fn)
    try:
        from . import pulse
        pulse.bump("tabs")
    except Exception:
        pass
    return out


def new(layout=None, name=None):
    def fn(items):
        now = time.time()
        items = _prune(items, now)
        t = {"id": _id(), "name": _name(name) or _free_name(items), "created": now, "used": now,
             "archived": None, "rev": 1, "layout": _clean_layout(layout)}
        while any(x.get("id") == t["id"] for x in items):
            t["id"] = _id()
        return items + [t], t
    return _mutate(fn)


def _merge(stored, new, known):
    """The page's layout `new`, plus the cells somebody else (an agent through add_agents, another
    Chrome tab) put in the stored layout since the page last synced. `known` is the uids the page
    had at its last sync: a stored cell outside it is new to the page and is kept; a known cell
    missing from `new` was closed by the page and stays closed."""
    have = {c["uid"] for c in new["cells"] if c.get("uid")}
    extra = [c for c in (stored or {}).get("cells") or []
             if c.get("uid") and c["uid"] not in have and c["uid"] not in known]
    if not extra:
        return new
    cells = (new["cells"] + extra)[:MAX_CELLS]
    return {"cells": cells, "sizes": None, "active": new["active"]}


def save(tid, layout, name=None, known=None):
    """The page's layout for this tab. An unknown id is created under that id: a page bound
    to a tab whose record was lost (another home, a wiped file) keeps its address working.
    `known` (the uids the page last synced) makes the save merge: cells added on the server
    since are kept instead of overwritten by a stale page."""
    tid = _word(tid, 20)
    if not tid:
        raise TabError("bad tab id")
    known = {_word(u, 40) for u in known if _word(u, 40)} if isinstance(known, (list, tuple, set)) else None

    def fn(items):
        now = time.time()
        items = _prune(items, now)
        try:
            t = _find(items, tid)
        except TabError:
            t = {"id": tid, "name": _name(name) or _free_name(items), "created": now,
                 "archived": None, "rev": 0}
            items.append(t)
        new = _clean_layout(layout)
        t["layout"] = new if known is None else _merge(t.get("layout"), new, known)
        t["used"] = now
        t["rev"] = int(t.get("rev") or 0) + 1
        return items, t
    return _mutate(fn)


def add_agents(beside, keys, tid=None):
    """Put agent panes (their keys, e.g. wb-abc123) on the open tab that shows the agent pane
    `beside` (or on tab `tid`), after its last cell. A key already on the tab is skipped. An open
    page picks the change up within seconds (static/app.js tabLive). Returns (tab, added keys)."""
    if isinstance(keys, str): keys = [keys]      # one key, not a list: one cell, not one per character
    elif not isinstance(keys, (list, tuple, set)): raise TabError("keys must be a list")
    keys = [k for k in (_word(k, 80, "-_.:") for k in keys) if k]
    added = []

    def fn(items):
        if tid:
            t = _find(items, str(tid))
        else:
            hit = [x for x in items if not x.get("archived")
                   and any(c.get("agent") == beside for c in (x.get("layout") or {}).get("cells") or [])]
            if not hit:
                raise TabError(f"no open tab shows the agent pane {beside}")
            t = max(hit, key=lambda x: x.get("used") or 0)
        lay = t.get("layout") or {}
        cells = list(lay.get("cells") or [])
        have = {c.get("agent") for c in cells}
        project = next((c.get("project") for c in cells if c.get("agent") == beside), None) or "workspace"
        taken = {c.get("uid") for c in cells}
        for k in keys:
            if k in have or len(cells) >= MAX_CELLS:
                continue
            u = "c" + "".join(random.choice(_ALPHABET) for _ in range(7))
            while u in taken:
                u = "c" + "".join(random.choice(_ALPHABET) for _ in range(7))
            taken.add(u)
            cells.append({"pane": "agent", "project": project, "uid": u, "follow": None, "agent": k})
            added.append(k)
        if added:
            t["layout"] = {"cells": cells, "sizes": None, "active": lay.get("active") or 0}
            t["rev"] = int(t.get("rev") or 0) + 1
        return items, t
    return _mutate(fn), added


def _edit(tid, change):
    def fn(items):
        t = _find(items, str(tid or ""))
        change(t)
        return _prune(items, time.time()), t
    return _mutate(fn)


def rename(tid, name):
    name = _name(name)
    if not name:
        raise TabError("a tab needs a name")
    return _edit(tid, lambda t: t.update(name=name))


def close(tid):
    return _edit(tid, lambda t: t.update(archived=time.time()))


def reopen(tid):
    return _edit(tid, lambda t: t.update(archived=None, used=time.time()))


def touch(tid):
    return _edit(tid, lambda t: t.update(used=time.time()))


# ── what the chooser shows: a glance at each tab ────────────────────────────

def _agent_title(key):
    """The chat's own name (given name, else title) from its sidecar, or ''."""
    if not key:
        return ""
    try:
        from . import agent as A
        d = json.loads((A.STATE_DIR / f"{key}.meta.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a glance, never an error
        return ""
    return str(d.get("name") or d.get("title") or "")[:80]


def _public(t, titles=True):
    lay = t.get("layout") or {}
    cells = [dict(c, title=_agent_title(c.get("agent")) if titles and c.get("pane") == "agent" else "")
             for c in lay.get("cells") or []]
    return {"id": t["id"], "name": t.get("name") or "", "created": t.get("created"),
            "used": t.get("used"), "archived": t.get("archived"), "rev": t.get("rev", 0),
            "layout": {**lay, "cells": cells}}


# ── routes ──────────────────────────────────────────────────────────────────

def _q(q, k):
    return str((q.get(k) or [""])[0])


def _list(q):
    items = all_tabs()
    return {"tabs": [_public(t) for t in sorted(items, key=lambda t: t.get("created") or 0)]}


def _revs(q):
    """Every open tab's revision: the page's light poll (static/app.js tabLive)."""
    return {"revs": {t["id"]: t.get("rev", 0) for t in all_tabs() if isinstance(t, dict) and t.get("id") and not t.get("archived")}}


def _get(q):
    try:
        return {"tab": _public(get(_q(q, "id")), titles=False)}
    except TabError as e:
        return {"tab": None, "missing": str(e)}


def _route(fn):
    def route(q, body):
        try:
            return {"ok": True, "tab": _public(fn(body if isinstance(body, dict) else {}), titles=False)}
        except TabError as e:
            return {"error": str(e)}
    return route


ROUTES = {
    "/api/tabs/list": _list,
    "/api/tabs/get": _get,
    "/api/tabs/new": _route(lambda b: new(b.get("layout"), b.get("name"))),
    "/api/tabs/save": _route(lambda b: save(b.get("id"), b.get("layout"), b.get("name"), b.get("known"))),
    "/api/tabs/revs": _revs,
    "/api/tabs/add-agents": _route(lambda b: add_agents(b.get("beside"), b.get("keys") or [], b.get("id"))[0]),
    "/api/tabs/rename": _route(lambda b: rename(b.get("id"), b.get("name"))),
    "/api/tabs/close": _route(lambda b: close(b.get("id"))),
    "/api/tabs/reopen": _route(lambda b: reopen(b.get("id"))),
    "/api/tabs/open": _route(lambda b: touch(b.get("id"))),
}


def _main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="Workbench tabs helper")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-agents", help="add agent panes to the tab that shows --beside")
    a.add_argument("--beside", required=True, help="agent pane key already on the tab (e.g. wb-abc123)")
    a.add_argument("--tab", help="tab id instead of finding it by --beside")
    a.add_argument("keys", nargs="+", help="agent pane keys to add")
    sub.add_parser("list", help="open tabs and their agent panes")
    args = ap.parse_args(argv)
    if args.cmd == "list":
        for t in all_tabs():
            if not t.get("archived"):
                print(t["id"], t.get("name"), "rev", t.get("rev"),
                      [c.get("agent") or c["pane"] for c in (t.get("layout") or {}).get("cells") or []])
        return 0
    try:
        t, added = add_agents(args.beside, args.keys, args.tab)
    except TabError as e:
        print("error:", e)
        return 1
    print(f"tab {t['id']} ({t.get('name')}) rev {t.get('rev')}: added {added or 'nothing (already there)'}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
