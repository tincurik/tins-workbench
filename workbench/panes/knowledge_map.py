"""The knowledge map: the owner's one-click corrections of what the model thinks he knows (study/knowledge/v2/build.py).

A service (routes, no nav button). The page is study/knowledge/v2/map.html, built by study/knowledge/v2/build.py; it needs
its own same-origin route because /api/board/file serves HTML in a sandbox with no origin, where a POST cannot carry the
X-Workbench header. Clicks append to study/knowledge/v2/corrections.jsonl, and the last line per concept wins, over any
inference, in every later build.

Routes:
    GET  /api/knowledge-map/page     the map, with the current corrections
    GET  /api/knowledge-map/marks    {concept id: {level, note, ts}}
    POST /api/knowledge-map/mark     {concept, level: "knows" | "working" | "shaky" | "none" | "", note?}; "" takes the correction back
"""
import json
import threading
import time

import core
from panes._live import keep

DIR = core.WS / "study" / "knowledge" / "v2"
LEVELS = ("knows", "working", "shaky", "none", "")
NOTE_MAX = 2000
_lock = keep(globals(), "_lock", threading.Lock)


def _ids():
    try:
        return {c["id"] for c in json.loads((DIR / "concepts.json").read_text(encoding="utf-8"))["concepts"]}
    except (OSError, ValueError, KeyError):
        return set()


def load():
    """The latest correction per concept; a taken-back one is gone. A broken line is skipped, the rest stands."""
    out = {}
    try:
        lines = (DIR / "corrections.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(r, dict) or not r.get("concept"):
            continue
        if r.get("level"):
            out[r["concept"]] = {"level": r["level"], "note": r.get("note") or "", "ts": r.get("ts")}
        else:
            out.pop(r["concept"], None)
    return out


def _page(q):
    p = DIR / "map.html"
    if not p.is_file():
        return (404, "text/plain; charset=utf-8", b"map not built: python study/knowledge/v2/build.py")
    return (200, "text/html; charset=utf-8", p.read_bytes(), {"Cache-Control": "no-store"})


def _marks(q):
    return load()


def _mark(q, body):
    concept, level = str(body.get("concept") or ""), body.get("level")
    if level not in LEVELS:
        return {"error": f"level must be one of {LEVELS}"}
    if concept not in _ids():
        return {"error": f"no such concept: {concept[:80]}"}
    row = {"concept": concept, "level": level, "note": str(body.get("note") or "")[:NOTE_MAX], "ts": round(time.time(), 3)}
    with _lock:
        with open(DIR / "corrections.jsonl", "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return {"ok": True, "concept": concept, "mark": load().get(concept) or {}}


ROUTES = {"/api/knowledge-map/page": _page, "/api/knowledge-map/marks": _marks, "/api/knowledge-map/mark": _mark}
