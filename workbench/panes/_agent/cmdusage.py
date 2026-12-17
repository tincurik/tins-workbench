"""Which items of the agent pane's "/" command menu the owner actually uses (2026-10-10).

The owner: "Use my usage on what I click ... make it prettier, and it shouldn't be so textural". The menu
(`static/panes/agent/menus.js` `_cmdItems`) counts a click per item here, and the menu orders itself by it:
  * pinned    what the owner reaches for most ("based on my usage and frequency ... minimalise always visible
              surface"): model and effort, the switches as tiles, the loop's rows, auto-compact. A fixed place, never folded;
  * main      anything else used about weekly: most used first, tiles beside the switches;
  * more      the rest, one level down behind "More". Nothing is ever removed: More is one tap, and the filter
              searches it too.
Used = a decayed click score of at least MAIN_MIN (each click is 1, halving every HALF_LIFE_DAYS: one click a week
settles near 6, so a one-off click does not earn a place and an item left alone folds again). Until the menu has
seen COLD clicks there is nothing to prune by, so the HOME items stand in main.

The record is one JSON file in the agent state dir (`cmd-usage.json`, local, no network). The layout rides
every state/settings answer as `cmdmenu` (`catalogue._catalogue`), so the menu needs no fetch of its own;
`POST /api/agent/cmdmenu {item}` adds a click.
"""
import json
import os
import threading
import time
from pathlib import Path

from .. import agent as A

HALF_LIFE_DAYS = 30.0
MAIN_MIN = 5.0        # about five clicks this month
MAIN_MAX = 4          # beside the switches; a fifth used item waits in More
COLD = 20             # clicks the menu must have seen before an unclicked HOME item may fold

TOP = ("model", "harness", "speed", "effort")
SWITCHES = ("loop", "thinking", "delegation")
BELOW = ("loop_goal", "loop_every", "loop_state", "autocompact")
PINNED = TOP + SWITCHES + BELOW
HOME = ("focus", "clear", "resume", "end")
NEVER_MAIN = ("mode",)     # the composer's pill is always on screen, and its clicks and Shift+Tab count here: a row would only repeat it
REST = ("continue_at", "ghost", "mode", "usage", "attach", "fork", "rename", "popout", "quietwakes", "remove_msgs", "artifacts", "context",
        "allowed", "disallowed", "add_dirs", "budget", "voice_read", "voice_loop", "whisper", "whisper_keep", "whisper_unload")
IDS = PINNED + HOME + REST            # the order is the tie-break: the menu's own, top to bottom

_LOCK = threading.Lock()


def path():
    return Path(os.environ.get("WB_CMDUSAGE_FILE") or A.STATE_DIR / "cmd-usage.json")


def load():
    try:
        d = json.loads(path().read_text(encoding="utf-8"))
        items = d.get("items")
        return {"items": items if isinstance(items, dict) else {}}
    except (OSError, ValueError, AttributeError):
        return {"items": {}}


def _save(d):
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(d, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def score(rec, now):
    """The click count with each click's weight halved per HALF_LIFE_DAYS since the last update."""
    if not isinstance(rec, dict):
        return 0.0
    age = max(0.0, now - float(rec.get("at") or now)) / 86400.0
    return float(rec.get("score") or 0.0) * 0.5 ** (age / HALF_LIFE_DAYS)


def bump(item, now=None):
    """One click on `item`. An id the menu does not have is ignored (the file stays bounded)."""
    if item not in IDS:
        return False
    now = time.time() if now is None else now
    with _LOCK:
        d = load()
        r = d["items"].get(item) if isinstance(d["items"].get(item), dict) else {}
        d["items"][item] = {"n": int(r.get("n") or 0) + 1, "score": round(score(r, now) + 1.0, 4),
                            "at": now, "first": r.get("first") or now}
        _save(d)
    return True


def layout(data=None, now=None):
    now = time.time() if now is None else now
    items = (load() if data is None else data)["items"]
    sc = {i: score(items.get(i), now) for i in IDS}
    n = {i: int((items.get(i) or {}).get("n") or 0) for i in IDS if isinstance(items.get(i), dict)}
    total = sum(n.values())
    cold = total < COLD
    rest = [i for i in IDS if i not in PINNED]
    tucked = [i for i in rest if i in NEVER_MAIN]
    rest = [i for i in rest if i not in NEVER_MAIN]
    order = lambda i: (-sc[i], IDS.index(i))
    used = sorted((i for i in rest if sc[i] >= MAIN_MIN or (cold and i in HOME)), key=order)
    main, over = used[:MAIN_MAX], used[MAIN_MAX:]
    more = sorted([i for i in rest if i not in used] + over + tucked, key=order)
    return {"pinned": list(PINNED), "switches": list(SWITCHES), "below": list(BELOW), "main": main, "more": more, "counts": n, "total": total, "cold": cold}
