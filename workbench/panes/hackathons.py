"""Hackathons: the owner's hackathon dashboard (map, timeline, list, deadlines, plan) for the in-person Europe sweep in
analysis/hackathons-2026-10/, with his marks kept server-side so the phone and the laptop share them.

The page is built on every serve by analysis/hackathons-2026-10/dash.py (loaded by path, reloaded when it changes) from
that folder's dashboard.json, which the sweep and the weekly re-sweep (refresh.py, timer fleet-hackathons) write.
Unlike the board's html files the page is served same-origin, so its script calls the routes below itself (with the
X-Workbench header the cross-site guard asks for). Every string from a scraped page is escaped in the browser and only
http(s) links are rendered.

The marks live in registry/hackathons/marks.json:
    events      {event key (its url): {status, note, tin, friend, ts}}
                status: "" | interested | applied | accepted | rejected | going | skip
                tin / friend: who of the pair wants to go
    friend      the friend's label in the page ("Friend")
    last_visit  when the page was last opened; prev_visit is the visit before the latest one more than an hour
                earlier, and an event first seen after it carries the "new" badge

Routes:
    GET  /api/hackathons/page      the dashboard (?share=1: a read-only copy with the marks baked in, as a download)
    GET  /api/hackathons/marks     the marks
    POST /api/hackathons/mark      {key, status?, note?, tin?, friend?}
    POST /api/hackathons/visit     stamps the visit, answers {prev_visit}
    POST /api/hackathons/settings  {friend}
The page's "Mine" tab (events the owner goes to / went to, past ones with their facts.json result) is built by analysis/hackathons-2026-10/my.py
from my_seed.json, registry/hackathons/my.json and these marks; a past event stays there although the list hides ended ones.
The page itself never submits any application form: Apply buttons only open the organiser's page in a new tab.
"""
import importlib.util
import json
import atomic
import threading
import time

import core
from panes._live import keep

DIR = core.WS / "analysis" / "hackathons-2026-10"
MARKS = core.WS / "registry" / "hackathons" / "marks.json"
STATUSES = ("", "interested", "applied", "accepted", "rejected", "going", "skip")
VISIT_GAP = 3600
NOTE_MAX = 4000
_lock = keep(globals(), "_lock", threading.Lock)
_mod_lock = keep(globals(), "_mod_lock", threading.Lock)
_mod = keep(globals(), "_mod", dict)


def _load_mod(name, path, key):
    with _mod_lock:
        stamp = path.stat().st_mtime
        if _mod.get(key + "_s") != stamp:
            spec = importlib.util.spec_from_file_location(name, path)
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            _mod[key + "_s"], _mod[key] = stamp, m
        return _mod[key]


def _file_lock():
    """The cross-process lock on marks.json (my.py's hourly extractor writes it too); analysis/.../marks_lock.py, loaded by path."""
    return _load_mod("hackathons_marks_lock", DIR / "marks_lock.py", "lock").hold(str(MARKS))


def _dash():
    return _load_mod("hackathons_dash", DIR / "dash.py", "m")


def _load():
    try:
        d = json.loads(MARKS.read_text(encoding="utf-8"))
        if not isinstance(d, dict): raise ValueError("marks file is not an object")
    except FileNotFoundError: d = {}
    except ValueError:                                # a corrupt file is kept aside, never silently overwritten
        try: MARKS.replace(MARKS.with_name(f"marks.bad-{int(time.time())}.json"))
        except OSError: pass
        d = {}
    ev = d.get("events")
    return {"events": {k: v for k, v in ev.items() if isinstance(v, dict)} if isinstance(ev, dict) else {},
            "friend": d.get("friend") or "Friend", "last_visit": d.get("last_visit"), "prev_visit": d.get("prev_visit")}


def _save(d):
    MARKS.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(MARKS, json.dumps(d, indent=1, ensure_ascii=False) + "\n")


def _page(q):
    share = (q.get("share") or [""])[0] == "1"
    marks = _load()
    if share and (q.get("notes") or [""])[0] != "1":
        marks = {**marks, "events": {k: {**v, "note": ""} for k, v in marks["events"].items()}}
    text = _dash().render(marks, readonly=share)
    headers = {"Cache-Control": "no-store"}
    if share:
        headers["Content-Disposition"] = f'attachment; filename="hackathon-plan-{time.strftime("%Y-%m-%d")}.html"'
    return (200, "text/html; charset=utf-8", text.encode("utf-8"), headers)


def _marks(q):
    return _load()


def _mark(q, body):
    body = body if isinstance(body, dict) else {}
    key = str(body.get("key") or "")
    if not key or len(key) > 500:
        return {"error": "key is required"}
    with _lock, _file_lock():
        d = _load()
        ev = dict(d["events"].get(key) or {})
        if "status" in body:
            if body["status"] not in STATUSES:
                return {"error": f"status must be one of {STATUSES}"}
            ev["status"] = body["status"]
        if "note" in body:
            ev["note"] = str(body["note"] or "")[:NOTE_MAX]
        for who in ("tin", "friend"):
            if who in body:
                ev[who] = bool(body[who])
        ev["ts"] = time.time()
        if any(ev.get(k) for k in ("status", "note", "tin", "friend")):
            d["events"][key] = ev
        else:
            d["events"].pop(key, None)
        _save(d)
    return {"ok": True, "key": key, "mark": d["events"].get(key) or {}}


def _visit(q, body):
    now = time.time()
    with _lock, _file_lock():
        d = _load()
        lv = d["last_visit"]
        if not isinstance(lv, (int, float)) or isinstance(lv, bool) or now - lv > VISIT_GAP:
            d["prev_visit"] = lv if isinstance(lv, (int, float)) and not isinstance(lv, bool) else None
        d["last_visit"] = now
        _save(d)
    return {"ok": True, "prev_visit": d["prev_visit"], "last_visit": now}


def _settings(q, body):
    body = body if isinstance(body, dict) else {}
    name = str(body.get("friend") or "").strip()[:40]
    if not name:
        return {"error": "friend is required"}
    with _lock, _file_lock():
        d = _load()
        d["friend"] = name
        _save(d)
    return {"ok": True, "friend": name}


ROUTES = {"/api/hackathons/page": _page, "/api/hackathons/marks": _marks, "/api/hackathons/mark": _mark,
          "/api/hackathons/visit": _visit, "/api/hackathons/settings": _settings}
