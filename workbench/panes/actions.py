"""The browser's half of the action log (workbench/actionlog.py): static/actions.js posts its rows here. A service: routes and no pane.

A batch that failed comes again (the browser keeps it until this answers), so a row id seen before is skipped. The time of a row is the browser's clock corrected by the smallest gap ever seen between
its clock and ours for that window: the smallest is the one with the least network in it, so a phone's slow flush cannot put its click after the server's row for it.
"""
import math
import threading
import time

import actionlog

from ._live import keep

MAX_ROWS = 400
SEEN_MAX = 40_000
_SEEN = keep(globals(), "_SEEN", dict)          # row id -> None, in insertion order
_GAP = keep(globals(), "_GAP", dict)            # window -> smallest (our time - its clock)
_LOCK = keep(globals(), "_LOCK", threading.Lock)


def _fresh(ids):
    with _LOCK:
        out = []
        for i in ids:
            if i is None or i not in _SEEN:
                out.append(True)
                if i is not None:
                    _SEEN[i] = None
            else:
                out.append(False)
        while len(_SEEN) > SEEN_MAX:
            _SEEN.pop(next(iter(_SEEN)))
    return out


def _skew(win, sent):
    now = time.time()
    if isinstance(sent, bool) or not isinstance(sent, (int, float)) or not math.isfinite(sent):   # NaN/bool would corrupt the smallest gap
        return 0.0
    gap = now - sent / 1000
    with _LOCK:
        if win not in _GAP or gap < _GAP[win]:
            _GAP[win] = gap
        if len(_GAP) > 2000:
            _GAP.clear()
        return _GAP.get(win, gap)


def _flush(q, body):
    b = body if isinstance(body, dict) else {}
    rows = b.get("rows")
    if not isinstance(rows, list):
        return {"error": "rows must be a list"}
    win = str(b.get("win") or "")[:32]
    base = {"win": win or None, "page": str(b.get("page") or "")[:120] or None, "dev": str(b.get("dev") or "")[:12] or None}
    if not b.get("_ui"):
        base["not_page"] = True                 # not the page's own origin: a program posted it, so no row of it is his
    skew = _skew(win, b.get("now"))
    rows = [r for r in rows[:MAX_ROWS] if isinstance(r, dict)]
    for row, fresh in zip(rows, _fresh([r.get("id") if isinstance(r.get("id"), str) else None for r in rows])):
        if not fresh:
            continue
        ts, ev, fields = actionlog.clean_browser_row(row, {k: v for k, v in base.items() if v is not None}, skew)
        if ev == "msg" and actionlog.clean_id(fields.get("mid")) is None:
            continue
        fields["src"] = "browser"
        actionlog.act(ev, ts=ts, **fields)
    return {"ok": True, "n": len(rows)}


ROUTES = {"/api/actions/flush": _flush}
