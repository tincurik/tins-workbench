"""Apps: tools that run beside the Workbench on the server and open inside it ("it needs to be like an app here
in workbench that i can open right in the workbench you can make the app openable in a new pane called apps and call
this one brain-surgery").

An app is its own web server on its own port, so its page is a different origin from the Workbench and its script
cannot call the Workbench's API (brain-surgery is a stranger's code: lyra's neuron explorer). The pane frames it:
http on loopback for the desk, https with the server's Tailscale cert on the tailnet for the laptop and phone, where the
app itself asks for the Workbench login cookie (patch in the app's explorer/server.py). Start and Stop go through
the GPU queue (gpuq, which logs every job to the fleet log); the state comes from the app's own status route and
Slurm.

TOOLS are the other kind: a page the Workbench already serves, one click on its tile opens it in a new browser tab
("click the app and just get a new Chrome tab with that tool ... so I don't have to ask agents to give me
links every time"). The address is always a path on the Workbench's own origin, so it works from wherever the Workbench
page is open: 8380 at the desk, 8390 over the tailnet from the laptop and phone, each with its own login.
"""
import http.client
import json
import subprocess
import sys
import threading
import time
import urllib.request

import core

PANE = {"id": "apps", "title": "Apps", "order": 48, "scope": "workspace",
        "hint": "Reader, Figures, Board, Diss, Flow and the theme (since 28-10), tools that open inside the Workbench: brain-surgery, "
                "and dashboards that open in a new tab"}

GPUQ = str(core.WS / "tools" / "gpuq" / "gpuq.py")
PY = str(core.WS / ".venv" / "bin" / "python")
RUN = ""
APPS = []
_BY_ID = {a["id"]: a for a in APPS}
LIST_TTL_S = 4        # one squeue fork and health probe per app this often, however many tabs poll /api/apps/list (each every 5 s)
_LIST = {}            # app id -> (monotonic time, card); Start and Stop put the card they read after acting, so a click shows at once
_LIST_LOCK = threading.RLock()

# A dashboard worth reopening: add one entry here and nothing else. test_apps.py fails when an entry has no page behind it,
# when its page lacks the light/dark switch, or when its address could not work from the laptop or could change.
#   url   a path on the Workbench's own origin, never http://127.0.0.1:port. A pane's route ("/api/x/page"), or a static
#         page under the workspace: "/api/board/file?rel=<path>" (the path must stay put, so no date in a new one).
#   icon  optional: the inside of a 24x24 stroke SVG; without one the tile shows a generic page icon.
TOOLS = []


def _run(args, timeout=30):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _jobs(name):
    """[(job id, Slurm state)] of the app's queued or running jobs."""
    try:
        r = _run(["squeue", "-h", "-n", name, "-o", "%i %T"], timeout=10)
    except Exception:                 # no Slurm here, or a fixture's guard refused it: the tiles still show
        return []
    return [tuple(line.split()[:2]) for line in r.stdout.splitlines() if len(line.split()) >= 2]


def _health(url):
    """The app's own status ('ready', 'vLLM not up yet', ...) or None when nothing answers."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Host": url.split("/")[2]}), timeout=1.5) as r:
            d = json.loads(r.read() or b"{}")
            return (d.get("status") if isinstance(d, dict) else None) or "up"
    except Exception:
        return None


def state(app, jobs=None, health=None):
    """running | starting | stopped, and the words shown under it. Pure given (jobs, health), for the tests."""
    jobs = _jobs(app["job"]) if jobs is None else jobs
    health = _health(app["health"]) if health is None else health
    if health == "ready":
        return "running", "ready"
    if jobs:
        st = jobs[0][1].lower()
        return "starting", ("waiting for the GPUs" if st == "pending" else
                            "loading the model" if health is None or health == "" else str(health))
    if health:
        return "starting", str(health)
    return "stopped", ""


def _view(app):
    jobs = _jobs(app["job"])
    st, words = state(app, jobs, _health(app["health"]) or "")
    keep = ("id", "name", "what", "source", "local", "remote", "uses")
    return {**{k: app[k] for k in keep}, "state": st, "detail": words, "jobs": [j for j, _ in jobs]}


def _fresh(app):
    v = _view(app)
    with _LIST_LOCK:
        _LIST[app["id"]] = (time.monotonic(), v)
    return v


def _list(q):
    with _LIST_LOCK:          # tabs that poll together wait for the one fork instead of each forking
        hits = [_LIST.get(a["id"]) for a in APPS]
        return {"apps": [h[1] if h and time.monotonic() - h[0] < LIST_TTL_S else _fresh(a) for a, h in zip(APPS, hits)], "tools": TOOLS}


def _app(body):
    ident = (body or {}).get("id")
    app = _BY_ID.get(ident) if isinstance(ident, str) else None      # a list or dict id is unhashable
    if not app:
        raise ValueError("no such app")
    return app


def _start(q, body):
    app = _app(body)
    if _jobs(app["job"]):
        return {"ok": True, "already": True, **_fresh(app)}
    r = _run([PY, GPUQ, "submit", *app["submit"]], timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or "gpuq submit failed")
    out = {"ok": True, "job": r.stdout.strip().splitlines()[-1] if r.stdout.strip() else "", **_fresh(app)}
    if (pm := sys.modules.get("panes.pulse")) and hasattr(pm, "bump"): pm.bump("apps")
    return out


def _stop(q, body):
    app = _app(body)
    done = []
    for job, _ in _jobs(app["job"]):
        r = _run([PY, GPUQ, "cancel", job], timeout=30)
        if r.returncode == 0:
            done.append(job)
    out = {"ok": True, "cancelled": done, **_fresh(app)}
    if (pm := sys.modules.get("panes.pulse")) and hasattr(pm, "bump"): pm.bump("apps")
    return out


def _runs(what):
    """The runs dashboard (dashboard/server.py) through the Workbench's own origin: it binds loopback only, so its port
    cannot be reached from the laptop or phone; here it sits behind the Workbench's login. Its page asks for "data" by a
    relative path, which lands on the second route below. Read-only: a GET of two pages, and a local port costs nothing."""
    url = f"http://127.0.0.1:{core.HOST['ports']['dashboard']}/{what}"
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=8) as r:
            return (200, r.headers.get("Content-Type") or "text/html; charset=utf-8", r.read(), {"Cache-Control": "no-store"})
    except (OSError, http.client.HTTPException) as e:
        return (502, "text/plain; charset=utf-8", f"the runs dashboard on the server is not answering: {e}".encode("utf-8"))


def _runs_page(q):
    return _runs("")


def _runs_data(q):
    return _runs("data")


LIVE_OPEN = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title><!--tsw:head-->
<style>:root{--bg:#fff;--fg:#1b2430;--mu:#5d6b7c}@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#10151c;--fg:#e6ebf2;--mu:#8d9bad}}
:root[data-theme=dark]{--bg:#10151c;--fg:#e6ebf2;--mu:#8d9bad}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif;display:grid;place-content:center;min-height:100vh;gap:10px;text-align:center}
a{color:inherit}p{margin:0;color:var(--mu)}</style></head><body>
<div><!--tsw:btn--><!--/tsw:btn--></div><h1 style="margin:0;font-size:20px">__TITLE__</h1>
<p>Opening <a id="go" href="#">__WHAT__</a>&hellip;</p>
<script>var h=location.hostname,u="http://"+(h&&h!=="localhost"?h:"127.0.0.1")+":__PORT____PATH__";var a=document.getElementById("go");a.href=u;a.textContent=u;location.replace(u)</script>
</body></html>"""


def _open_page(title, what, port, path="/", tls_port=None):
    from pathlib import Path
    tools_dir = str(Path(__file__).resolve().parents[2] / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import themeswitch
    page = LIVE_OPEN
    if tls_port:   # off the desk, an https door: plain http on a tailnet name is no secure context, so no service worker and no install
        page = page.replace('u="http://"+(h&&h!=="localhost"?h:"127.0.0.1")+":__PORT____PATH__"',
                            'u=(h&&h!=="localhost"&&h!=="127.0.0.1")?"https://"+h+":__TLS____PATH__":"http://127.0.0.1:__PORT____PATH__"')
    html = themeswitch.inject(page.replace("__TITLE__", title).replace("__WHAT__", what).replace("__TLS__", str(tls_port or ""))
                              .replace("__PORT__", str(port)).replace("__PATH__", path))
    return (200, "text/html; charset=utf-8", html.encode("utf-8"), {"Cache-Control": "no-store"})




ROUTES = {"/api/apps/list": _list, "/api/apps/start": _start, "/api/apps/stop": _stop,
          "/api/apps/runs/page": _runs_page, "/api/apps/runs/data": _runs_data}
