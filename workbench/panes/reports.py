"""Reports: the visual reports agents built for the owner, one page, newest first ("in apps tile do reports
and thats where we can store these reports"). A service, not a pane: the Apps pane's Reports tile opens
/api/reports/page in a new tab, on the Workbench's own origin (8380 at the desk, 8390 over the tailnet, each behind
its own login). Each entry opens the report through /api/board/file, which serves the HTML sandboxed and refuses
secrets. The list is registry/reports/reports.jsonl, written by `python tools/reports.py add ...` (tools/reports.py
says how); a line whose file is missing is hidden, so a report can be listed before its build ends.

    GET /api/reports/page    the list (HTML, light/dark switch in the top bar)
    GET /api/reports/list    the same entries as JSON
"""
import os
import stat
import sys
import threading
from html import escape
from pathlib import Path
from urllib.parse import quote

import core
from panes._live import keep

_TOOLS = str(Path(__file__).resolve().parents[2] / "tools")      # this checkout's tools/, never core.WS (a worktree would import live main's)
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)
import reports as lib      # noqa: E402
import themeswitch         # noqa: E402


# The Apps pane asks for the list every 5 s while it is open (apps.js); each answer resolved and checked every listed path,
# 10 ms on 244 lines (WAVE11: 32 MB in 2 days). Kept here: the manifest's lines by its stat, and the answer by the stat of
# each listed path, so an unchanged poll costs one stat per line and a file that appears or goes still shows at once.
_MEMO = keep(globals(), "_MEMO", dict)
_LOCK = keep(globals(), "_LOCK", threading.Lock)


def _stat(p):
    try:
        st = os.stat(p)
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino, stat.S_ISREG(st.st_mode), st.st_mtime_ns, st.st_size


def _safe_visible(fileview, root, rel):
    try: return not fileview.secret((root / rel).resolve().relative_to(root))
    except (OSError, ValueError): return False

def _entries():
    from panes import fileview
    root, man = core.WS.resolve(), Path(lib.MANIFEST)
    key = (str(root), str(man), _stat(man))
    with _LOCK:
        man_kept = _MEMO.get("man")
        if not man_kept or man_kept[0] != key: man_kept = _MEMO["man"] = (key, lib._read(man))
        paths, out_kept = (key, tuple(_stat(root / e["path"]) for e in man_kept[1])), _MEMO.get("out")
        if not out_kept or out_kept[0] != paths:
            out_kept = _MEMO["out"] = (paths, [e for e in lib.listed(man, root) if _safe_visible(fileview, root, e["path"])])
        return list(out_kept[1])


def _list(q):
    return {"reports": _entries()}


def _list_http(q):
    """The list as bytes: the server gives bytes from a pane an ETag of their hash and answers an unchanged poll's
    If-None-Match with a 304 and no body (the Apps pane asks every 5 s; WAVE11 counted 32 MB in 2 days of full replies)."""
    return 200, "application/json", core.dumps(_list(q))


def _row(e):
    href = "/api/board/file?rel=" + quote(e["path"], safe="/")
    return (f'<li><a href="{escape(href, quote=True)}"><span class="t">{escape(e["title"])}</span>'
            f'<span class="d">{lib.shown_date(e["date"])}</span>'
            f'<span class="w">{escape(e["what"])}</span></a></li>')


def render(entries):
    rows = "\n".join(_row(e) for e in entries) or '<li class="none">No reports yet.</li>'
    return PAGE.replace("<!--ROWS-->", rows)


def _page(q):
    """The list page, on the Workbench's own origin so his saved light/dark choice survives (workbench/CLAUDE.md: a switched setting stays switched; the Board's
    sandbox header takes the origin and with it the stored theme, review 4, 03-11). It serves no agent html: titles and descriptions are escaped (`_row`,
    test_chat_grant, test_reports) and each report opens through /api/board/file, which sandboxes it."""
    return (200, "text/html; charset=utf-8", themeswitch.inject(render(_entries())).encode("utf-8"), {"Cache-Control": "no-store"})


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Reports</title>
<style>
:root{--bg:#f9f9f7;--ink:#0b0b0b;--sec:#52514e;--line:#e1e0d9;--hover:#f1f0ea;--link:#1a5fb4}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0d0d0d;--ink:#f0efec;--sec:#c3c2b7;--line:#2c2c2a;--hover:#1a1a19;--link:#7db3f5}}
:root[data-theme=dark]{--bg:#0d0d0d;--ink:#f0efec;--sec:#c3c2b7;--line:#2c2c2a;--hover:#1a1a19;--link:#7db3f5}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;align-items:center;justify-content:space-between;gap:12px;max-width:820px;margin:0 auto;padding:18px 16px 10px}
h1{margin:0;font-size:22px;font-weight:650}
main{max-width:820px;margin:0 auto;padding:0 16px 40px}
ul{list-style:none;margin:0;padding:0;border-top:1px solid var(--line)}
li{border-bottom:1px solid var(--line)}
li a{display:grid;grid-template-columns:1fr auto;gap:2px 16px;padding:12px 8px;color:inherit;text-decoration:none}
li a:hover,li a:focus-visible{background:var(--hover)}
.t{font-weight:600;color:var(--link)}
.d{color:var(--sec);font-variant-numeric:tabular-nums;text-align:right}
.w{grid-column:1/-1;color:var(--sec);font-size:14.5px}
.none{padding:16px 8px;color:var(--sec)}
@media (max-width:520px){h1{font-size:20px}li a{padding:14px 4px}}
</style></head>
<body>
<header><h1>Reports</h1><!--tsw:btn--><!--/tsw:btn--></header>
<main><ul>
<!--ROWS-->
</ul></main>
</body></html>
"""

ROUTES = {"/api/reports/page": _page, "/api/reports/list": _list_http}
