"""Today — the day's goals and its little todo list. The goals are the pill in the top bar (panes/goals.py); Home's Today box left on 08-11 (his Pass on the sketch).

A SERVICE, NOT A PANE, like events.py: ROUTES and no PANE. Home renders it in
the space Commitments and Recent changes used to take ("I have
my agenda and then the commitments and recent changes do nothing").

WHY NOT THE TODO QUEUE. todo.jsonl is the build queue agents read to decide
what to build; "email <contact> the plots" or "goal: finish the varQTL section" is a
day's intention, not executable work, and filing it there would put rows in
front of the maintenance service that it can never work through.

STORAGE: `registry/today.jsonl` in the workspace, one row per line:
  id, day (YYYY-MM-DD), kind (goal | task), text, done (bool), created, updated
Every day's rows stay in the file, so a past day is still readable; Home shows
only today's. Writes go through jsonledger.mutate (lock, re-read, write whole).

CLI (the goals pill lists only goals that were set, by him or by an agent told to: `goal` is that door, with the setter recorded; see panes/goals.py):
  python workbench/panes/today.py show [--day 2026-10-02]
  python workbench/panes/today.py goal "Ship the today box"
  python workbench/panes/today.py add "Reply to <contact>"
  python workbench/panes/today.py done <id> [--undo]
  python workbench/panes/today.py rm <id>
"""
import os
import random
import re
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:                # so `python today.py ...` works
    sys.path.insert(0, str(_HERE.parent))
import core                                                    # noqa: E402
from jsonledger import read_all as _read_all, read_cached as _read_cached, mutate as _mutate  # noqa: E402,F401 - _read_all: tests and tools read the ledger through it

LEDGER_REL = "registry/today.jsonl"
KINDS = ("goal", "task")
MAX_TEXT = 300
_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


class _TodayError(Exception):
    pass


def _path():
    return core.safe(core.WS, LEDGER_REL)


def _today():
    return time.strftime("%Y-%m-%d")


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _new_id():
    ms, s = int(time.time() * 1000), ""
    while ms:
        ms, r = divmod(ms, 36)
        s = _ID_ALPHABET[r] + s
    return s + "".join(random.choice(_ID_ALPHABET) for _ in range(3))


def _clean(s, limit):
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(s or ""))
    return re.sub(r"[ \t]+", " ", s).strip()[:limit]


def _clean_day(s):
    s = _clean(s, 10) or _today()
    try:
        return time.strftime("%Y-%m-%d", time.strptime(s, "%Y-%m-%d"))   # strptime takes 2026-12-2; the rows are read by 2026-12-02
    except ValueError:
        raise _TodayError(f"day must be YYYY-MM-DD, got {s!r}")


def _find(items, id_):
    for it in items:
        if it.get("id") == id_:
            return it
    raise _TodayError(f"no item {id_!r}")


# ── the one write path ─────────────────────────────────────────────────
def _clock(s):
    """A planned time as HH:MM, or "" for none."""
    s = _clean(s, 5)
    if not s:
        return ""
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", s)
    if not m:
        raise _TodayError(f"time must be HH:MM, got {s!r}")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _apply_add(items, text, kind, day, at="", heavy=False, by="", sent=None):
    text = _clean(text, MAX_TEXT)
    if not text:
        raise _TodayError("empty item")
    if kind not in KINDS:
        raise _TodayError(f"kind must be one of {KINDS}")
    it = {"id": _new_id(), "day": _clean_day(day), "kind": kind, "text": text,
          "done": False, "created": _now(), "updated": _now()}
    if kind == "goal" and (at or heavy):        # the goals pill (panes/goals.py): when it is planned, and whether it waits for full energy
        it.update(at=_clock(at), heavy=bool(heavy))
    if kind == "goal" and by:                   # who set the goal: "tin" from the pill, an agent's key or name from the command
        it["by"] = _clean(by, 80)
    if kind == "goal" and isinstance(sent, dict) and sent.get("name"):      # and from which device (sender.py)
        try: c = int(sent.get("c") or 0)
        except (TypeError, ValueError): c = 0
        it["sent"] = {"name": _clean(sent.get("name"), 40), "dev": _clean(sent.get("dev"), 40), "c": c}
    items.append(it)
    return items, {"item": it}


def _apply_set(items, id_, done=None, text=None):
    it = _find(items, id_)
    if done is not None:
        it["done"] = bool(done)
        if done:
            it["done_at"] = _now()             # the tick time the goals pill shows and chains
        else:
            it.pop("done_at", None)
    if text is not None:
        t = _clean(text, MAX_TEXT)
        if not t:
            raise _TodayError("empty item")
        it["text"] = t
    it["updated"] = _now()
    return items, {"item": it}


def _apply_rm(items, id_):
    it = _find(items, id_)
    return [x for x in items if x is not it], {"item": it}


def _run(fn, **kw):
    try:
        return _mutate(_path(), fn, **kw)
    except _TodayError as e:
        return {"error": str(e)}


def day(d=""):
    """One day's rows, goals first, then tasks, each in the order added."""
    d = _clean_day(d)
    rows = [r for r in _read_cached(_path()) if r.get("day") == d]    # goals.state() asks four days per poll: one parse per change
    rows.sort(key=lambda r: (KINDS.index(r.get("kind")) if r.get("kind") in KINDS
                             else 9, r.get("created", "")))
    return {"day": d, "items": rows}


# ── routes ────────────────────────────────────────────────────────────
def _list(q):
    try:
        return day((q.get("day") or [""])[0])
    except _TodayError as e:
        return {"error": str(e)}


def _route_add(q, body):
    b = body if isinstance(body, dict) else {}
    return _run(_apply_add, text=b.get("text", ""), kind=b.get("kind", "task"), day=b.get("day", ""), at=b.get("at", ""), heavy=b.get("heavy", False))


def _route_set(q, body):
    b = body if isinstance(body, dict) else {}
    return _run(_apply_set, id_=str(b.get("id") or ""), done=b.get("done"), text=b.get("text"))


def _route_rm(q, body):
    return _run(_apply_rm, id_=str((body if isinstance(body, dict) else {}).get("id") or ""))


ROUTES = {
    "/api/today/list": _list,
    "/api/today/add": _route_add,
    "/api/today/set": _route_set,
    "/api/today/rm": _route_rm,
}


# ── CLI ────────────────────────────────────────────────────────────────
def _fmt(it):
    box = "[x]" if it.get("done") else "[ ]"
    return f"{it['id']}  {it['kind']:<4}  {box}  {it['text']}"


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="today.py",
                                 description="Today's goals and todo, shown on Home.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("show")
    p.add_argument("--day", default="")
    for name in ("goal", "add"):
        p = sub.add_parser(name)
        p.add_argument("text")
        p.add_argument("--day", default="")
    p = sub.add_parser("done")
    p.add_argument("id")
    p.add_argument("--undo", action="store_true")
    p = sub.add_parser("rm")
    p.add_argument("id")
    a = ap.parse_args(argv)

    if a.cmd == "show":
        d = day(a.day)
        print(d["day"])
        for it in d["items"]:
            print(_fmt(it))
        return 0
    if a.cmd in ("goal", "add"):
        res = _run(_apply_add, text=a.text, kind="goal" if a.cmd == "goal" else "task",
                   day=a.day, by=os.environ.get("WB_AGENT_KEY", "agent") if a.cmd == "goal" else "")
    elif a.cmd == "done":
        res = _run(_apply_set, id_=a.id, done=not a.undo)
    else:
        res = _run(_apply_rm, id_=a.id)
    print(res["error"] if "error" in res else _fmt(res["item"]))
    return 1 if "error" in res else 0


if __name__ == "__main__":
    sys.exit(main())
