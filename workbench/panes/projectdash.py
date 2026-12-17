"""Project dashboard route: the Apps tile "Project dashboard" opens /api/projectdash/page?project=htgf and the page is rebuilt from live
state on every open ("i need a dashboard of the project like i had for seawarden"; at MAIN Summit he asked for status 46 times in 21 h).

The build is tools/projectdash.py run as a child process (0.2 s), so reading the 24 MB delegate registry and the gpuq jobs never runs inside the
server (the my-project board's in-process render once starved the completion loop). The child reads this server's own API (GET only) for what waits on
The owner. Only the owner's index.html is served; share.html, the partner copy, is not routed anywhere (partners are disconnected until the next competition).
A service module: no PANE, routes only. Tests: workbench/test/test_projectdash_route.py.
"""
import re
import subprocess
import sys
import threading
import time

import core

BURST_S = 8                                           # opens within this window share one build
TIMEOUT_S = 40
_LOCK = threading.Lock()
_BUILT = {}                                           # project -> time of the last build
OUTDIR = core.WS / "analysis" / "projectdash"           # <project>/index.html and share.html; the tests point it at a temp folder


def _projects():
    d = core.WS / "registry" / "projectdash"
    return sorted(p.stem for p in d.glob("*.json")) if d.is_dir() else []


def _page(q):
    project = (q.get("project") or [""])[0]
    if not re.fullmatch(r"[a-z0-9_\-]{1,40}", project) or project not in _projects():
        return (404, "text/plain; charset=utf-8", f"no project {project!r}; projects: {', '.join(_projects()) or 'none'}".encode("utf-8"))
    out = OUTDIR / project / "index.html"
    with _LOCK:
        if time.time() - _BUILT.get(project, 0) > BURST_S or not out.is_file():
            py = core.WS / ".venv" / "bin" / "python"
            try:
                r = subprocess.run([str(py) if py.exists() else sys.executable, str(core.WS / "tools" / "projectdash.py"), project, "--live", "--out", str(out)],
                                   capture_output=True, text=True, timeout=TIMEOUT_S, cwd=str(core.WS), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (subprocess.TimeoutExpired, OSError) as e:
                return (500, "text/plain; charset=utf-8", (f"projectdash timed out after {TIMEOUT_S}s" if isinstance(e, subprocess.TimeoutExpired) else f"projectdash error: {e}").encode("utf-8"))
            if r.returncode != 0:
                return (500, "text/plain; charset=utf-8", ("projectdash failed:\n" + (r.stderr or r.stdout)[-1500:]).encode("utf-8"))
            _BUILT[project] = time.time()
    try: return (200, "text/html; charset=utf-8", out.read_bytes(), {"Cache-Control": "no-store"})
    except OSError as e: return (500, "text/plain; charset=utf-8", f"projectdash missing output: {e}".encode("utf-8"))


ROUTES = {"/api/projectdash/page": _page}
