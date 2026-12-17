"""Grants: the owner's grant finder page (grants, accelerators, compute and API credits, prizes, vouchers, loans, tax schemes) for a
company he and his collaborator might found in NL, LU, CH, HR or another EU country, from analysis/grants-2026-11/.

The page is built on every serve by analysis/grants-2026-11/dash.py (loaded by path, reloaded when it changes) from that
folder's grants.json and coverage.json, which build.py and the weekly re-sweep (timer fleet-grants) write. Read-only: no
marks, no forms; every link opens the programme's own page in a new tab. A service (ROUTES, no PANE): it lives on the Apps tab.

Routes:
    GET  /api/grants/page    the dashboard
"""
import importlib.util
import threading

import core
from panes._live import keep

DIR = core.WS / "analysis" / "grants-2026-11"
_mod = keep(globals(), "_mod", dict)
_LOCK = keep(globals(), "_LOCK", threading.Lock)


def _dash():
    path = DIR / "dash.py"
    stamp = (path.stat().st_mtime, (DIR / "dash_template.html").stat().st_mtime)
    with _LOCK:
        if _mod.get("stamp") != stamp:
            spec = importlib.util.spec_from_file_location("grants_dash", path)
            if not spec or not spec.loader: raise RuntimeError("grants dash unavailable")
            m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); _mod.update(stamp=stamp, m=m)
        return _mod["m"]


def _page(q):
    text = _dash().render()
    return (200, "text/html; charset=utf-8", text.encode("utf-8"), {"Cache-Control": "no-store"})


ROUTES = {"/api/grants/page": _page}
