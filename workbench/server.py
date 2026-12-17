"""Workbench server — the shell. Panes do the work.

    python workbench/server.py        ->  http://127.0.0.1:8380

Discovers every module in workbench/panes/ that exports PANE and ROUTES, and
mounts it. Serves workbench/static/ plus one auto-generated bootstrap that
tells the browser which panes exist. Adding a pane means adding two files;
nothing here needs editing, and nobody restarts anything: workbench/autoreload.py
watches the source, reloads panes in place, and restarts the server itself for
a change to this file or the other core modules.

BINDS 127.0.0.1 BY DEFAULT, and that default is load-bearing (see core.py).

There is exactly one way past it, and it is explicit:

    python workbench/server.py --remote               (agent pane OFF)
    python workbench/server.py --remote --remote-agent

`--remote` binds the network AND demands a shared secret on every request —
API, static files, the manifest, all of it. It refuses to start if no secret
can be established, and it never falls back to open. `--host` alone cannot
widen the bind; without `--remote` a non-loopback --host is an error. See
tools/remote_access.py for the mechanism.

    --tls-cert F --tls-key F [--tls-domain NAME]

puts TLS on the remote door only. The loopback door stays plain http, because
127.0.0.1 is already a secure context to a browser and wrapping it would only
cost a certificate nobody can issue for it. See _tls() for why the phone needs
this at all: it is not privacy, it is that http:// to a bare address is not a
secure context, so the clipboard, the camera and installing to the home screen
are all switched off by the browser however trusted the network is.
"""
import gzip
import hashlib
import importlib
import inspect
import mimetypes
import os
import pkgutil
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import core                                                    # noqa: E402
import autoreload                                              # noqa: E402
from tools import remote_access                                # noqa: E402
from tools import selfreload                                   # noqa: E402
import noconsole                                               # noqa: E402
noconsole.install()          # pythonw parent: children must not open consoles
import childcare                                               # noqa: E402
childcare.install()          # children start at nice 0 (the server runs at -5) and the dead ones get reaped
import errlog                                                  # noqa: E402
import filebody                                                # noqa: E402
import guestctx                                                # noqa: E402
import actionlog                                               # noqa: E402

PORT = 8380
STATIC = HERE / "static"
PANES = []
ROUTES = {}
# Routes a pane module mounted. reload_panes() rebuilds exactly these; the
# shell's own (/api/reload, /api/autoreload, a test's) are left alone.
_PANE_ROUTES = set()
# Called after every reload, for whoever patches pane modules from outside
# (maintenance/scratch_server.py re-applies its fixture overrides here).
RELOAD_HOOKS = []
_RELOAD_LOCK = threading.Lock()
# Every page asks this every few seconds. Mounted here, not in main(): a fixture
# server serves H without main(), and its pages must not log a 404 for it.
# With no watcher running it answers {"on": false} and pages do nothing.
# It also carries when the newest server error happened (errlog.py), so the
# shell can put a dot on Ops without a poll of its own.
def _live(q):
    out = autoreload.route(q)
    try:
        out["errors"] = errlog.latest()
    except Exception:                   # noqa: BLE001 - the poll must answer
        pass
    # The runs dashboard and the maintenance worker restart themselves too
    # (tools/selfreload.py): Ops shows each one's last restart beside this
    # server's, and a broken edit to either shows in the same notice bar.
    try:
        out["daemons"] = selfreload.read_all()
        if not out.get("notice"):
            out["notice"] = next((d["notice"] for d in out["daemons"] if d.get("notice")), None)
    except Exception:                   # noqa: BLE001
        pass
    # The study cue's stamp (panes/rehearse.py CUE): a page fetches /api/rehearse/cue only when it moves.
    try:
        out["cue"] = (core.WS / "study" / ".rehearse_cue.json").stat().st_mtime_ns
    except OSError:
        out["cue"] = None
    return out


ROUTES["/api/autoreload"] = _live

# Routes that DO something rather than answer something. Filled in by
# load_panes() from each handler's arity: by the pane contract a two-parameter
# handler takes (q, body) and is therefore a mutating POST route. A pane that
# adds one is guarded the day it lands, with nothing to remember here.
GUARDED = {"/api/open"}

# Routes that take his click as a form post into a hidden frame (_refuse_cross_site, panes/human.py `clicked`).
CLICK_FORMS = {"/api/agent/grant/click", "/api/agent/question/click"}

# ── the cross-site guard ─────────────────────────────────────────────────
# "It binds 127.0.0.1, so nothing else can reach it" is true of the network and
# FALSE of a browser. Any page the user visits can fire a cross-origin POST at
# http://127.0.0.1:8380/api/agent/send. With a simple content type the request
# is never preflighted, so CORS does not stop it going out — the attacker
# cannot read the reply, but the side effect has already happened. The agent
# pane runs with permissions bypassed, which makes that side effect arbitrary
# code execution on this machine from a drive-by page.
#
# Three independent locks, because each one alone has a gap:
#   1. Sec-Fetch-Site — Chrome and Edge always send it and a page cannot forge
#      it. Absent is allowed so curl and the test suite still work; a browser
#      never omits it.
#   2. X-Workbench: 1 — a custom header makes the request non-simple, so a
#      cross-origin caller must preflight, and do_OPTIONS refuses. This is the
#      lock that holds in a browser that sends no Sec-Fetch metadata.
#   3. Origin allow-list, when the header is present at all.
# Plus: POSTs must be application/json, which no simple cross-origin form,
# beacon or multipart upload can be.
#
# There are deliberately NO Access-Control-Allow-* headers anywhere in this
# file. Adding one would hand back exactly what these three locks take away.
ALLOWED_ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}

# ── remote access ────────────────────────────────────────────────────────
# OFF unless the command line asks. A disabled Remote's authenticate() returns
# True on the first line, so with no flags every path below behaves exactly as
# it did before this existed — same bind, same locks, no secret, no cookie.
#
# Remote mode does NOT replace the three cross-site locks above; it adds a
# shared secret underneath them. The locks answer "did this come from the
# workbench page"; the secret answers "are you the person who owns this
# machine", which is the question a network can ask and a browser cannot.
# The only thing remote mode widens is the Origin allow-list, and only to the
# authority the client actually used to reach us (see _refuse_cross_site).
REMOTE = remote_access.Remote(service="workbench", port=PORT)

# Windows' registry has no idea what a .webmanifest is, and a manifest served as
# application/octet-stream is ignored — no install, no standalone window.
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("font/woff2", ".woff2")   # KaTeX fonts; Windows' registry does not know the type

# ── caching policy ───────────────────────────────────────────────────────
# The shell's own source changes under the user's hands all day. A max-age on
# app.js would serve yesterday's shell after an edit, which is the single worst
# bug to debug — so those revalidate every load and get a 1-byte 304 when they
# have not moved. Everything else static (icons, the vendored pdf.js, fonts,
# cmaps) is effectively immutable and may be cached hard.
REVALIDATE = {".html", ".js", ".css", ".webmanifest", ".json", ".map"}
LONG_CACHE = "public, max-age=86400"

# Text crosses the phone's link gzipped (2026-10-05). The phone's first chat pulled
# 1.2 MB of uncompressed JS and CSS and a 320 KB transcript over Tailscale; gzip cuts both to about a
# quarter. Only when the client asks, only whole 200s (a Range slice is never compressed, so pdf.js and
# If-Range keep their strong validators), never a held SSE stream. A compressed body carries the weak form
# of its ETag, as nginx does. A body with a validator compresses once and is kept here.
GZIP_MIN = 1024
GZIP_TYPES = ("text/", "application/javascript", "application/json", "application/manifest+json",
              "image/svg+xml")
_GZ = {}                            # (etag, len) -> gzip bytes; every ETag here names its bytes
_GZ_MAX = 64
_GZ_ITEM = 2 << 20

# One slot holding the last LARGE bytes response, so a ranged download does not
# re-run the pane and re-read the file for every slice: pdf.js pulls a 29 MB
# book in ~64 KB chunks, and without this each chunk costs a whole book. Only a
# Range continuation of the exact same URL is answered from here — a plain GET
# always re-runs the pane, so a file that was just regenerated is never stale.
# A single name rebound atomically, because ThreadingHTTPServer means concurrent
# readers and a half-updated dict would hand out one response's bytes under
# another's ETag.
_BIG = [None]                       # (who, url, etag, ctype, body, when) | None; who = guestctx.current(), None for the owner
_BIG_MIN = 1 << 20                  # only bodies worth not rebuilding
_BIG_TTL = 180.0                    # seconds; a download's lifetime, not a cache
# A file on disk goes out in STREAM_CHUNK pieces (H._send_file), never read whole; only a small text file
# (up to _WHOLE_MAX) is read whole, so it can be gzipped. A pane hands over a file by returning a Path in
# place of its bytes: (200, ctype, Path[, headers]).
STREAM_CHUNK = 256 << 10
_WHOLE_MAX = 8 << 20


def load_panes():
    """Import workbench/panes/*.py and mount whatever they expose.

    The new tables are built aside and swapped in, so a request that arrives
    during a reload finds the old route or the new one, never a 404."""
    found, routes, guarded = _collect()
    GUARDED.update(guarded)                     # locks go on before the routes do
    ROUTES.update(routes)
    for path in _PANE_ROUTES - set(routes):
        ROUTES.pop(path, None)
    GUARDED.difference_update((_PANE_ROUTES | set(routes)) - guarded)
    _PANE_ROUTES.clear()
    _PANE_ROUTES.update(routes)
    PANES[:] = found
    print(f"panes: {', '.join(p['id'] for p in PANES)}")


def _collect():
    """(pane specs, routes, guarded routes) from every module in panes/."""
    import panes
    PANES, ROUTES, GUARDED = [], {}, set()      # local tables, swapped in by load_panes
    for mod in pkgutil.iter_modules(panes.__path__):
        if mod.name.startswith("_"):
            continue
        try:
            m = importlib.import_module(f"panes.{mod.name}")
            spec = getattr(m, "PANE", None)
            routes = getattr(m, "ROUTES", None) or {}
            if not spec and not routes:
                continue
            # ROUTES and no PANE == a SERVICE, not a pane: the routes mount and
            # nothing lands in the nav. panes/ask.py is one — the ask bar is
            # chrome, and a nav button called "Ask" would be a destination.
            if spec:
                spec = dict(spec)
                spec.setdefault("id", mod.name)
                spec.setdefault("title", mod.name.title())
                spec.setdefault("order", 500)
                spec.setdefault("scope", "project")
                spec["module"] = mod.name
                PANES.append(spec)
            for path, fn in routes.items():
                ROUTES[path] = fn
                # (q, body) == a mutating route; guard it, whichever verb asks
                try:
                    n = len(inspect.signature(fn).parameters)
                except (TypeError, ValueError):
                    n = 2                       # unreadable signature: assume the worst
                if n >= 2:
                    GUARDED.add(path)
        except Exception as e:
            # A broken pane must not take the workbench down with it — the
            # shell reports it in the UI instead, and Ops > Errors keeps it
            # (record() writes the traceback to server.log).
            PANES.append({"id": mod.name, "title": mod.name, "order": 900,
                          "scope": "project", "broken": traceback.format_exc()[-900:]})
            print(f"[pane {mod.name}] FAILED TO LOAD: {type(e).__name__}: {e}")
            errlog.record(f"pane {mod.name}", e)
    PANES.sort(key=lambda p: (p["order"], p["id"]))
    return PANES, ROUTES, GUARDED


def _needs_body(fn):
    """A (q, body) route with no default for body: it answers POST only."""
    try:
        ps = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return False
    return len(ps) >= 2 and ps[1].default is inspect.Parameter.empty


def _takes_body(fn):
    """False for a (q) route: it answers GET only, a POST has nowhere to go."""
    try:
        ps = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return True
    return len(ps) >= 2 or any(p.kind is p.VAR_POSITIONAL for p in ps)


def reload_panes(changed=None):
    """Re-execute pane modules in place and rebuild the tables.

    Restarting the server to pick up a Python change used to kill the `claude`
    processes it hosted — every agent the user had running, mid-turn (VISION.md
    §8; five restarts on 2026-09-05 alone). Nothing about a pane needs the
    process to die: `load_panes()` only fills three module-level tables, so
    re-executing the modules and refilling them lands the change against the
    SAME process, the same agent children and the same prompt caches.

    `changed` names the modules that moved (workbench/autoreload.py passes
    them on every save); None means every pane module (POST /api/reload).
    autoreload.plan() adds each module that copies names out of a changed one
    at import and puts dependencies first: `panes._agent.*`, then
    `panes.agent`, then the provider sessions built on its Session. The batch
    is all or nothing, and afterwards every live instance of a reloaded class
    (agent sessions, provider clients, held streams) is moved onto the new
    class, so the next turn runs the new code on the same process.

    That covers the agent pane, which used to opt out: its tables of running
    sessions now survive through panes/_live.py keep(). A module that still
    declares RELOAD_SAFE = False is skipped here; the watcher restarts the
    server for a change to one. `core`, `server` and `tools/` are never
    re-executed in place — live objects everywhere hold references into them —
    and a change to them restarts the server instead.

    Returns (ok, report). A failed batch leaves every module as it was.
    """
    import panes
    with _RELOAD_LOCK:
        before = {p["id"] for p in PANES}
        broken_before = {p["id"] for p in PANES if p.get("broken")}
        order, skipped = autoreload.plan(changed)
        ok, err, (swapped, refused) = autoreload.reload_modules(order)
        if changed is None:
            importlib.reload(panes)
        load_panes()
        for hook in RELOAD_HOOKS:
            try:
                hook()
            except Exception as e:              # noqa: BLE001
                print(f"[reload] hook failed: {type(e).__name__}: {e}")
                errlog.record(f"reload hook {getattr(hook, '__qualname__', '?')}", e)
        after = {p["id"] for p in PANES}
        mine = {m.split(".")[1] for m in (changed or ())}
        # a pane that was already broken does not fail an unrelated change
        broken = [p["id"] for p in PANES if p.get("broken")
                  and (p["id"] not in broken_before or p["id"] in mine)]
        return (ok and not broken,
                {"panes": len(PANES), "added": sorted(after - before), "gone": sorted(before - after),
                 "broken": broken, "failed": [err] if err else [],
                 "skipped": [n.split(".")[-1] for n in skipped],
                 "reloaded": order if ok else [], "swapped": swapped, "refused": refused})


def _reload(q, body):
    """POST /api/reload — a (q, body) handler, so the cross-site guard covers it."""
    ok, report = reload_panes()
    return {"ok": ok, **report}


class _Server(ThreadingHTTPServer):
    """socketserver prints whatever escapes a handler to stderr, which is now
    the log. A client that hung up mid-response is routine, not an error; the
    rest is recorded like any other (errlog.py)."""

    # The stdlib listen queue is 5: a burst of agents' hooks and CLI calls, or a tailnet proxy opening a connection per request, overflowed it
    # (19-11: 2 809 ListenOverflows in the first 28 min after the reboot) and each dropped SYN waited out a 1/3/7 s retry. The guest door has the same (guestdoor.BACKLOG).
    request_queue_size = 128

    def server_bind(self):
        # The remote door binds the Tailscale address, which tailscaled adds
        # only once it is up. At boot the service can start first (2026-10-10:
        # EADDRNOTAVAIL, a crash, systemd's restart 5 s later). IP_FREEBIND
        # (Linux) binds the address before it exists; connections arrive as
        # soon as it does, and the loopback door is not held up meanwhile.
        host = self.server_address[0]
        if (self.address_family == socket.AF_INET and hasattr(socket, "IP_FREEBIND")
                and host not in ("", "0.0.0.0") and not host.startswith("127.")):
            self.socket.setsockopt(socket.IPPROTO_IP, socket.IP_FREEBIND, 1)
        super().server_bind()

    # The TLS handshake runs here, on the request's own thread, with a deadline. It used to run inside accept() on
    # the one serve_forever thread with none (28-11: the phone slept mid-handshake, read() waited on it for hours,
    # the 128 queue filled with 106 dead connections and the laptop and phone got timeouts until that socket was cut).
    TLS_HANDSHAKE_S = 10

    def enable_tls(self, ctx):
        self.socket = ctx.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def finish_request(self, request, client_address):
        if isinstance(request, ssl.SSLSocket):
            try:
                prior = request.gettimeout()
                request.settimeout(self.TLS_HANDSHAKE_S)
                request.do_handshake()
                request.settimeout(prior)
            except (OSError, TimeoutError, ssl.SSLError):
                return
        super().finish_request(request, client_address)

    def handle_error(self, request, client_address):
        e = sys.exc_info()[1]
        if isinstance(e, (ConnectionError, TimeoutError, ssl.SSLError)):
            return
        errlog.record("http server", e)


class _Exclusive(_Server):
    """A listener that cannot share its port.

    ThreadingHTTPServer sets SO_REUSEADDR, and on Windows that lets a second
    process bind a port another one is still LISTENING on (measured
    2026-10-05: both binds succeed). A self-restart's replacement binds
    through this instead: SO_EXCLUSIVEADDRUSE refuses until the old server has
    closed its listener, TIME_WAIT connections or not, so autoreload.bind()
    can simply retry."""
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # The action log (actionlog.py): one row for every request, whichever way it ends. The line that opens a request is where its clock starts: a keep-alive socket sits in
    # handle_one_request between requests, and that wait is nobody's. send_response is the one door every status goes through.
    def parse_request(self):
        ok = super().parse_request()
        actionlog.begin(self)
        return ok

    def send_response(self, code, message=None):
        self._act_status = code
        super().send_response(code, message)

    def send_header(self, keyword, value):
        if keyword == "Content-Length":
            self._act_bytes = int(value) if str(value).isdigit() else None
        super().send_header(keyword, value)

    def handle_one_request(self):
        # What escapes a route's own catch in _dispatch (a static file, an SSE
        # stream, the guards) used to go to socketserver's handle_error and so
        # to a stderr nobody kept. Record it with its path; a client that hung
        # up is not an error.
        failed = None
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError, ssl.SSLError) as e:
            failed = e
            self.close_connection = True
        except Exception as e:          # noqa: BLE001
            failed = e
            path = urlparse(str(getattr(self, "path", "") or "")).path
            errlog.record(f"{getattr(self, 'command', None) or '?'} {path}", e,
                          secrets=errlog.secrets_of(self))
            self.close_connection = True
            if getattr(self, "_act_status", 0) is None:     # nothing sent yet (actionlog.begin): a 500, not a dropped socket
                try:
                    self._send(500, "application/json", core.dumps({"error": f"server error: {type(e).__name__}"}))
                except Exception:       # noqa: BLE001 - the client may be gone too
                    pass
        finally:
            actionlog.end(self, failed)

    def finish(self):
        # The last flush, to a browser that already dropped its keep-alive or
        # SSE socket. A plain ThreadingHTTPServer (fixture_probe.py) would print
        # its traceback; _Server's handle_error only hides it.
        try:
            super().finish()
        except (ConnectionError, TimeoutError, ssl.SSLError):
            pass

    def _gzip(self, code, ctype, body, extra):
        """(body, extra) gzipped when the client takes it and it is worth it; see GZIP_MIN."""
        if (code != 200 or len(body) < GZIP_MIN or not ctype.startswith(GZIP_TYPES)
                or "gzip" not in (self.headers.get("Accept-Encoding") or "")
                or any(k.lower() in ("content-range", "content-encoding") for k in extra)):
            return body, extra
        etag = extra.get("ETag")
        hit = _GZ.get((etag, len(body))) if etag else None
        if hit is None:
            hit = gzip.compress(body, compresslevel=5, mtime=0)
            if etag and len(body) <= _GZ_ITEM:
                if len(_GZ) >= _GZ_MAX:
                    _GZ.clear()             # threads share it; a refill is a few ms
                _GZ[(etag, len(body))] = hit
        extra = dict(extra, **{"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        if etag and not etag.startswith("W/"):
            extra["ETag"] = "W/" + etag
        return hit, extra

    def _send(self, code, ctype, body, extra=None):
        """A complete response. Honours HEAD; everything else writes the body."""
        extra = extra or {}
        body, extra = self._gzip(code, ctype, body, extra)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if not any(k.lower() == "cache-control" for k in extra):
            self.send_header("Cache-Control", "no-store")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError):
            pass

    # ── which listener answered this? ────────────────────────────────────
    # One process serves both ports (see main()), so the security posture is a
    # property of the SOCKET, never of the process: the loopback listener
    # authenticates nobody because nothing off this machine can reach it, and
    # the remote listener demands the shared secret on every byte. Everything
    # BEHIND them is shared — the panes, the board, and above all the agent
    # pane's `_SESSIONS` — which is the entire point. Two processes each had
    # their own session table, so the phone could not see a conversation the
    # desktop was holding; it could only start a second `claude` on the same
    # session id and corrupt the transcript from both ends (2026-09-01).
    @property
    def remote(self):
        return getattr(self.server, "wb_remote", REMOTE)

    @property
    def origins(self):
        return getattr(self.server, "wb_origins", ALLOWED_ORIGINS)

    @property
    def port(self):
        try:
            return self.server.server_address[1]
        except (AttributeError, IndexError, TypeError):
            return PORT

    # ── the cross-site guard (see the note at the top of this file) ──────
    def _refuse_cross_site(self, post, path=""):
        """None when the request came from the workbench itself; otherwise a
        reason. Applied to every mutating route, whichever verb asks for it."""
        site = self.headers.get("Sec-Fetch-Site")
        if site and site != "same-origin":
            return f"cross-site request refused (Sec-Fetch-Site: {site})"
        origin = self.headers.get("Origin")
        # In remote mode the phone's origin is not knowable in advance (a LAN
        # address, a Tailscale name, a tunnel host), so the allow-list gains
        # ONE rule: an Origin that equals the authority this very request was
        # addressed to. A page cannot forge Origin and remote_access vets the
        # Host header separately, so that stays a same-origin test — it is not
        # a wildcard, and there are still no Access-Control-Allow-* headers.
        if (origin and origin not in self.origins
                and not self.remote.origin_allowed(origin, self.headers.get("Host"))):
            return f"origin not allowed: {origin}"
        # A door that takes his click is posted by a form, the one request a browser marks as a person's (panes/human.py `clicked`), and a form cannot set
        # the two headers below. The browser's own same-origin navigation mark stands in for them; the route still checks the token and who is behind the socket.
        if (path in CLICK_FORMS and site == "same-origin" and self.headers.get("Sec-Fetch-Mode") == "navigate"
                and self.headers.get("Sec-Fetch-User") == "?1"):
            return None
        # Benign same-origin GETs (sub-apps, links, iframes) never flash a raw "missing X-Workbench" 403;
        # mutating POST/PUT/DELETE routes and /api/open still strictly enforce X-Workbench: 1.
        if not post and path != "/api/open" and site == "same-origin":
            return None
        if self.headers.get("X-Workbench") != "1":
            return "missing X-Workbench: 1 header"
        if post:
            ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ct != "application/json":
                return f"content-type must be application/json, not {ct or 'none'}"
        return None

    def _guard(self, path, post):
        """True when the request was refused and the response already sent."""
        if not post and path not in GUARDED:
            return False                        # a read is a read
        why = self._refuse_cross_site(post, path)
        if not why:
            return False
        self._send(403, "application/json", core.dumps({
            "error": "refused: " + why,
            "hint": "the workbench only answers its own page on "
                    f"http://127.0.0.1:{self.port} — see README.md"}))
        return True

    def _bad_host(self):
        """DNS rebinding: a page whose name rebinds to 127.0.0.1 is same-origin, so GETs (_guard: "a read is a read") answered
        it. Loopback names on any port (an ssh tunnel), IP literals and --remote-origin names pass; the rest gets 403."""
        h = (self.headers.get("Host") or "").strip()
        if not h or remote_access._split_netloc(h)[0] in ("127.0.0.1", "localhost", "[::1]") or self.remote.host_allowed(h):
            return False
        self._send(403, "application/json", core.dumps({"error": f"refused: Host not allowed: {h[:80]!r}"}))
        return True

    # ── the agent pane's own switch ──────────────────────────────────────
    def _agent_off(self, path):
        """True when this is an agent route that remote mode has switched off.

        WHY THIS ONE PANE GETS A SECOND OPT-IN. Every other pane reads files,
        renders figures and lists runs: if the shared secret leaks, an attacker
        reads the user's research. The agent pane spawns `claude` with
        `--permission-mode bypassPermissions` in the project directory, so if
        the secret leaks there, an attacker runs arbitrary code as the user —
        a different category of loss, and an irreversible one. Authentication
        is one secret; one secret is one mistake away from being public (a
        screenshot, a shoulder, a proxy log, a phone someone else picks up).
        So the pane is off by default in remote mode and needs a second,
        deliberate flag, chosen at the moment the user decides they want a
        remote shell rather than remote read access.

        /api/agent/state is deliberately still answered: the pane calls it
        first, and the module (told to disable itself in main()) returns a
        "why this is off" payload so the pane can say so instead of looking
        broken. It creates no session and starts no process.
        """
        if not (self.remote.enabled and not self.remote.agent):
            return False
        if not path.startswith("/api/agent/") or path == "/api/agent/state":
            return False
        self._send(403, "application/json", core.dumps({
            "error": "agent: disabled in remote mode",
            "hint": "the server was started with --remote but without "
                    "--remote-agent, so this pane cannot run anything"}))
        return True

    def do_OPTIONS(self):
        """A preflight is by definition cross-origin, and there is no answer
        that would make one succeed. Refusing it is what makes the custom
        header a lock instead of a decoration."""
        self._send(403, "text/plain", b"no cross-origin access")

    # ── conditional requests and byte ranges ─────────────────────────────
    def _range(self, total):
        """Parse `Range: bytes=…`.

        -> (start, end) inclusive · None (no range, or one we decline to
        honour) · False (unsatisfiable). Only single ranges: a multi-range
        request gets the whole body, which is legal and is exactly what pdf.js
        falls back to.
        """
        h = (self.headers.get("Range") or "").strip()
        if not h or not total:
            return None
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", h)
        if not m:
            return None
        a, b = m.group(1), m.group(2)
        if not a and not b:
            return None
        if a and b and len(a) < 4300 and len(b) < 4300 and int(b) < int(a):
            return None                             # RFC 9110 14.1.2: last-pos before first-pos is invalid, so the header is ignored (200, whole body)
        try:                                        # int() refuses over 4300 digits: unsatisfiable, not a dead socket
            if not a:                               # bytes=-N -> the last N
                n = int(b)
                if n <= 0:
                    return False
                start, end = max(0, total - n), total - 1
            else:
                start = int(a)
                if start >= total:
                    return False
                end = min(int(b), total - 1) if b else total - 1
        except ValueError:
            return False
        return (start, end) if start <= end else False

    def _resource(self, ctype, *, body=None, path=None, etag=None,
                  cache="no-store", extra=None):
        """A byte resource, with ETag revalidation and Range support.

        `path` is seeked and sliced, so a range never reads more than the bytes
        asked for. `body` is an in-memory response — what a pane hands back.
        Both advertise `Accept-Ranges`, which is what makes pdf.js stream a
        book instead of pulling all 29 MB before the first page appears.
        """
        if path is not None and not isinstance(path, filebody.FileBody):
            path = filebody.FileBody(path)
        total = len(body) if body is not None else path.size
        hdr = {"Accept-Ranges": "bytes", "Cache-Control": cache}
        if etag:
            hdr["ETag"] = etag
        hdr.update(extra or {})

        inm = self.headers.get("If-None-Match")
        # weak comparison (RFC 9110 13.1.2): a gzipped copy came back as W/"..."
        if etag and inm and (inm.strip() == "*" or
                             etag in [t.strip().removeprefix("W/") for t in inm.split(",")]):
            self.send_response(304)
            for k, v in hdr.items():
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        rng = self._range(total)
        ifr = (self.headers.get("If-Range") or "").strip()
        if rng is not None and ifr and etag and ifr != etag:
            rng = None                  # representation moved: send it whole, even for a range it could not satisfy (RFC 9110 13.1.5)
        if rng is False:
            return self._send(416, "text/plain", b"range not satisfiable",
                              dict(hdr, **{"Content-Range": f"bytes */{total}"}))
        if rng:
            start, end = rng
            hdr["Content-Range"] = f"bytes {start}-{end}/{total}"
            if body is None:
                return self._send_file(206, ctype, path, start, end - start + 1, hdr)
            return self._send(206, ctype, body[start:end + 1], hdr)
        if body is not None:
            return self._send(200, ctype, body, hdr)
        if total <= _WHOLE_MAX and ctype.startswith(GZIP_TYPES):
            return self._send(200, ctype, path.read_bytes(), hdr)   # small text: read whole so it can go gzipped
        self._send_file(200, ctype, path, 0, total, hdr)

    def _send_file(self, code, ctype, path, start, length, extra):
        """`length` bytes of `path` (a filebody.FileBody) from `start`, read and written in STREAM_CHUNK pieces: the memory a
        request costs is one chunk whatever the file's size. A video player opens a 239 MB master with
        `bytes=0-` and several ranges at once; a whole-file read per request took the server to 10.7 GB
        (19-11). Same headers as _send, never gzipped."""
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        if not any(k.lower() == "cache-control" for k in extra):
            self.send_header("Cache-Control", "no-store")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD" or not length:
            return
        try:
            sent = 0
            for chunk in path.pieces(start, length, STREAM_CHUNK):
                self.wfile.write(chunk)
                sent += len(chunk)
            if sent < length:               # the file shrank under us: the client sees a short body
                self.close_connection = True
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.close_connection = True

    def _static(self, rel):
        try:
            p = core.safe(STATIC, rel)      # every user-supplied path, no exceptions
        except ValueError:
            return self._send(403, "text/plain", b"forbidden")
        if not p.is_file():
            return self._send(404, "text/plain", b"not found")
        ct = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        if ct.startswith("text/") or ct.endswith(("javascript", "json")):
            ct += "; charset=utf-8"
        if p == STATIC / "panes" / "agent.js":
            from pane_bundle import bundle
            source, modified = bundle(p)
            body = source.encode("utf-8")
            etag = '"%s"' % hashlib.blake2b(body, digest_size=10).hexdigest()
            return self._resource(ct, body=body, etag=etag, cache="no-cache",
                                  extra={"Last-Modified": formatdate(modified, usegmt=True)})
        st = p.stat()
        # mtime+size, not a content hash: a strong validator that costs no read
        etag = '"%x-%x"' % (st.st_mtime_ns, st.st_size)
        is_vendor = "vendor" in p.relative_to(STATIC).parts
        cache_hdr = ("public, max-age=604800, immutable" if is_vendor
                     else "no-cache" if p.suffix.lower() in REVALIDATE else LONG_CACHE)
        self._resource(ct, path=p, etag=etag, cache=cache_hdr,
                       extra={"Last-Modified": formatdate(st.st_mtime, usegmt=True)})

    def _ranged_replay(self, url):
        """Answer a Range continuation from the big-response slot, if it fits.

        Deliberately narrow: only a request that CARRIES a Range, only for the
        exact URL that produced the bytes, for the same caller (a guest never
        gets the owner's bytes, nor the owner a guest's), only inside the TTL. A plain GET
        never lands here, so nothing a pane regenerates is ever served stale.
        """
        if not self.headers.get("Range"):
            return False
        c = _BIG[0]
        if not c or c[0] != guestctx.current() or c[1] != url or time.time() - c[5] > _BIG_TTL:
            return False
        self._resource(c[3], body=c[4], etag=c[2], cache="no-cache")
        return True

    def _resolve(self, path):
        fn = ROUTES.get(path)
        if fn:
            return fn
        if path.startswith("/api/providers/"):
            p = sys.modules.get("panes.providers")
            return p.resolve_route(path) if p and hasattr(p, "resolve_route") else None
        return None

    def _dispatch(self, path, query, body=None, url=None):
        fn = self._resolve(path)
        if not fn:
            return self._send(404, "application/json",
                              core.dumps({"error": f"no route {path}"}))
        began = time.perf_counter()
        try:
            out = fn(query, body) if body is not None else fn(query)
            self._act_route_ms = round((time.perf_counter() - began) * 1000, 1)
        except Exception as e:
            self._act_route_ms = round((time.perf_counter() - began) * 1000, 1)
            # On disk with its route and frames, for Ops > Errors and for the
            # next agent asked what broke (errlog.py). Never the body.
            errlog.record(path, e, secrets=errlog.secrets_of(self, body))
            self._act_out = {"error": f"{type(e).__name__}: {e}"}
            return self._send(200, "application/json", core.dumps(
                {"error": f"{type(e).__name__}: {e}",
                 "trace": traceback.format_exc()[-1200:]}))
        # A HELD response: a pane returns an object with `.sse(handler)` and
        # owns the socket until it returns — headers, framing, close. This is
        # the one shape that cannot be a value, because the whole point is
        # that the bytes are not all known yet (see panes/agent.py's _Stream:
        # server-sent events replacing a 140ms poll). It stays duck-typed so
        # no shared class has to exist between the shell and a pane, and it
        # runs on this request's own thread — which ThreadingHTTPServer
        # already gives one per connection.
        if callable(getattr(out, "sse", None)):
            actionlog.stream_open(self)
            try:
                return out.sse(self)
            except (BrokenPipeError, ConnectionAbortedError,
                    ConnectionResetError):
                self.close_connection = True
                return
        if isinstance(out, tuple) and len(out) in (3, 4):  # (code, ctype, bytes[, headers])
            code, ctype, raw = out[:3]
            hdr = dict(out[3]) if len(out) == 4 else None
            if code == 200 and isinstance(raw, (Path, filebody.FileBody)):   # a file: streamed by range, never read whole
                fb = raw if isinstance(raw, filebody.FileBody) else filebody.FileBody(raw)
                script = self._action_log_script(path, ctype, hdr)
                if script:
                    fb = fb.with_insert(fb.file_size, script)
                return self._resource(ctype, path=fb, etag=fb.etag(), cache="no-cache", extra=hdr)
            if code != 200 or not isinstance(raw, (bytes, bytearray)):
                return self._send(code, ctype, raw, hdr)
            raw = bytes(raw) + (self._action_log_script(path, ctype, hdr) or b"")   # a page opened at the top of a tab: the action log's script, inline
            # a pane hands back bytes with no idea what version they are, so the
            # validator has to come from the bytes themselves. blake2b runs at
            # memory speed; the 29 MB book costs ~30 ms and then never crosses
            # the socket again until it actually changes.
            etag = '"%s"' % hashlib.blake2b(raw, digest_size=10).hexdigest()
            if url and len(raw) >= _BIG_MIN and not hdr:   # the replay slot keeps no headers
                _BIG[0] = (guestctx.current(), url, etag, ctype, raw, time.time())
            return self._resource(ctype, body=raw, etag=etag, cache="no-cache", extra=hdr)
        self._act_out = out
        self._send(200, "application/json", core.dumps(out))

    def _action_log_script(self, path, ctype, hdr):
        """The action log's inline script for a page opened at the top of a tab, else None. Never the vault's form, never a frame (a sandboxed
        report), never a page whose policy allows no inline script (its pinned hash stands)."""
        if self.headers.get("Sec-Fetch-Dest") != "document" or not ctype.startswith("text/html") or path.startswith(actionlog.VAULT_PATH):
            return None
        policy = next((v for k, v in (hdr or {}).items() if k.lower() == "content-security-policy"), None)
        if policy and "'unsafe-inline'" not in policy:
            return None
        try:
            return b"\n<script>" + (STATIC / "actions.js").read_bytes() + b"</script>\n"
        except OSError:
            return None

    def do_GET(self):
        # A GET or HEAD body is never read: left in a keep-alive socket it was parsed as the next request (a smuggled second request
        # behind this one, 01-12-2026). The answer goes out, then the socket closes with the body unread.
        if self.headers.get("Transfer-Encoding") or (self.headers.get("Content-Length") or "0").strip() != "0":
            self.close_connection = True
        if self._bad_host():
            return
        # Before routing, before static files, before anything: in remote mode
        # nothing is answered without the secret. A no-op when it is off.
        if not self.remote.authenticate(self):
            return
        u = urlparse(self.path)
        path, q = unquote(u.path), parse_qs(u.query)
        if path in ("/", "/index.html"):
            return self._static("index.html")
        # Served from the root on purpose: a manifest's scope defaults to its
        # own directory, and the app must own "/" to be installable as one.
        if path == "/manifest.webmanifest":
            return self._static("manifest.webmanifest")
        # Root scope for the push service worker (static/sw.js, panes/push.py): a worker only controls
        # what is under its own URL path, so /static/sw.js could not own the app.
        if path == "/sw.js":
            return self._static("sw.js")
        if path == "/favicon.ico":
            return self._static("icon-32.png")
        if path == "/api/boot":
            return self._send(200, "application/json", core.dumps({
                "host": core.host_config.public(core.HOST) | {"can_restart": os.name == "nt"},
                "projects": core.projects(),
                "archived": core.archived_projects(),
                "panes": [{k: v for k, v in p.items() if k != "broken"}
                          | ({"broken": True} if p.get("broken") else {})
                          for p in PANES],
                "routes": sorted(r for r in ROUTES if r.startswith("/api/"))}))     # chrome scripts skip a stripped pane's routes (WB.hasRoute)
        if path.startswith("/static/"):
            return self._static(path[8:])
        if path.startswith("/api/"):
            if self._guard(path, post=False):
                return
            if self._agent_off(path):
                return
            if _needs_body(self._resolve(path)):     # a GET has no body to give it
                return self._send(405, "application/json", core.dumps(
                    {"error": f"{path} takes POST"}), extra={"Allow": "POST"})
            if self._ranged_replay(self.path):
                return
            if path in ("/api/board/file", "/api/annotate/doc"):     # a page opened at the top of a tab gets the comments shell (panes/annotate.py wants_shell)
                q["_fetch"] = [self.headers.get("Sec-Fetch-Dest") or "", self.headers.get("User-Agent") or "", self.headers.get("Sec-Fetch-Site") or "", self.headers.get("Accept") or ""]
            return self._dispatch(path, q, url=self.path)
        self._send(404, "text/plain", b"not found")

    # pdf.js probes with HEAD before it decides whether to stream; _send drops
    # the body for us, so the two verbs share one code path and cannot drift.
    do_HEAD = do_GET

    def _skip_body(self, n):
        """Read and drop a refused request's body in pieces, so the keep-alive socket stays in step and nothing is held."""
        while n > 0:
            chunk = self.rfile.read(min(n, STREAM_CHUNK))
            if not chunk:
                break
            n -= len(chunk)

    def do_POST(self):
        u = urlparse(self.path)
        path = unquote(u.path)
        import sender
        sender.clear()
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0:                       # read(-1) would read to the end of the socket
            self.close_connection = True
            return self._send(400, "application/json", core.dumps({"error": "bad Content-Length"}))
        # A chunked body was never decoded: the route ran on `{}` and the chunks were parsed as the next request (01-12-2026).
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return self._send(411, "application/json", core.dumps({"error": "send the body with a Content-Length"}))
        # The secret and the locks come before the body (remote_access.authenticate: "before anything reads a body"):
        # read(n) took whatever a caller declared, so a stranger on the remote door or a drive-by page was buffered whole.
        fn = self._resolve(path)
        if (self._bad_host() or not self.remote.authenticate(self) or self._guard(path, post=True)
                or self._agent_off(path)):
            return self._skip_body(n)
        if fn and not _takes_body(fn):     # a POST body it cannot take
            self._send(405, "application/json", core.dumps(
                {"error": f"{path} takes GET"}), extra={"Allow": "GET"})
            return self._skip_body(n)
        raw = self.rfile.read(n) if n else b"{}"
        actionlog.body_read(self)
        try:
            import json as _j
            body = _j.loads(raw or b"{}")
        except (ValueError, RecursionError):     # `[[[[...` 100 000 deep raised past this and dropped the socket
            body = {}
        if body is None:                # `null` went to a (q, body) route as fn(q): TypeError in Ops > Errors
            body = {}
        if not isinstance(body, dict):   # [1], "x", 123: no route takes one; each raised AttributeError in body.get (01-12-2026)
            return self._send(400, "application/json", core.dumps({"error": "JSON body must be an object"}))
        # Provenance for answers that open something (letters.py via, tools/vault.py): only a browser's own same-origin
        # request counts as the page; the client cannot set it in the body (22-10-2026).
        for k in ("_ip", "_ui", "_human", "_peer", "_who"):
            body.pop(k, None)
        if path.startswith("/api/openmic/") or path == "/api/stt/hold":   # which machine a page mic is on (panes/callrec.py: only the server's open a Chrome stream here; panes/_callmute.py: only his PC's press mutes the call)
            body["_ip"] = self.client_address[0]
        if self.headers.get("Sec-Fetch-Site") == "same-origin":
            body["_ui"] = True
        # Who is behind the socket, for the owner's words and his sign-off (panes/human.py). A failure counts as not his.
        try:
            importlib.import_module("panes.human").mark(self, path, body)
        except Exception as e:
            body["_human"] = False
            print(f"[human] {e}")
        # Who sent it and from which device (sender.py): the owner's PC, phone or laptop, a guest by his cookie, a Discord relay; a program has none
        try:
            who = sender.of_request(self, body)
            if who:
                body["_who"] = who
                self._act_who = sender.text(who)
        except Exception as e:                          # noqa: BLE001 - an unlabelled message is still delivered
            print(f"[sender] {e}")
        self._act_body, self._act_names = actionlog.body_fields(path, body)
        self._dispatch(path, parse_qs(u.query), body)


def _flag_int(argv, flag):
    """`--flag N` or `--flag=N`, else None. No argparse: remote_access parses
    this same argv for its own flags and must not fight over the rest."""
    for i, a in enumerate(argv):
        v = None
        if a == flag and i + 1 < len(argv):
            v = argv[i + 1]
        elif a.startswith(flag + "="):
            v = a[len(flag) + 1:]
        if v is not None:
            try:
                return int(v)
            except ValueError:
                raise SystemExit(f"workbench: {flag} wants a port number, got {v!r}")
    return None


def _flag_str(argv, flag):
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(flag + "="):
            return a[len(flag) + 1:]
    return None


# Tailscale issues 90-day Let's Encrypt certs. Renew well before the edge:
# the door this protects is the phone's, and nobody is sitting in front of it
# when it breaks — the first symptom would be a browser refusing to connect
# from another room.
CERT_MAX_AGE_DAYS = 45


def _issue(cert, key, domain):
    """(Re)issue the Tailscale cert when it is missing or getting old.

    `tailscale cert` is idempotent and answers from its own store when the
    certificate is still good, so the age gate here is only about not paying
    a network round trip on every logon.
    """
    fresh = (cert.exists() and key.exists()
             and time.time() - cert.stat().st_mtime < CERT_MAX_AGE_DAYS * 86400)
    if fresh:
        return
    ts = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    cert.parent.mkdir(parents=True, exist_ok=True)
    try:                                # no tailscale binary or a hung one is a failed renewal, not a crash at boot
        r = subprocess.run([ts, "cert", "--cert-file", str(cert), "--key-file", str(key), domain],
                           capture_output=True, text=True, timeout=180,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        why = "" if not r.returncode else (r.stderr or r.stdout or "").strip()[:400] or f"exit {r.returncode}"
    except (OSError, subprocess.SubprocessError) as e:
        why = str(e)[:400]
    if why:
        # Not fatal WHEN we still hold a usable file: an expiring cert beats no
        # phone at all. Fatal when there is nothing to fall back to, because
        # binding TLS without a certificate cannot work and a silent downgrade
        # to plain http is exactly what --tls-cert was asked to prevent.
        if cert.exists() and key.exists():
            print(f"[tls] renewal failed, using the cert on disk: {why}", flush=True)
        else:
            raise SystemExit(f"workbench: cannot issue a certificate for "
                             f"{domain} — {why}")
    else:
        print(f"[tls] certificate issued for {domain}", flush=True)


def _tls(argv):
    """The SSLContext for the remote door, or None when TLS was not asked for.

    Why the phone needs this and the desktop does not: a browser grants
    `navigator.clipboard`, `getUserMedia` and installing to the home screen
    only in a SECURE CONTEXT, and it counts exactly two — https, and loopback.
    Tailscale is already an encrypted link, so this buys no privacy the
    WireGuard tunnel did not already provide; what it buys is the browser
    agreeing that the page is allowed to have features.
    """
    cert = _flag_str(argv, "--tls-cert")
    key = _flag_str(argv, "--tls-key")
    if not cert and not key:
        return None
    if not (cert and key):
        raise SystemExit("workbench: --tls-cert and --tls-key go together")
    cert, key = Path(cert), Path(key)
    if not cert.is_absolute():
        cert = HERE / cert
    if not key.is_absolute():
        key = HERE / key
    domain = _flag_str(argv, "--tls-domain")
    if domain:
        _issue(cert, key, domain)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


def _say_secret(text):
    """The remote token goes to a real terminal only: the logged stdout (server.log, or journald under systemd) gets it redacted."""
    secrets = [x for x in (REMOTE.token, REMOTE.cookie_value) if REMOTE.enabled and x]
    red = text
    for x in secrets:
        red = red.replace(x, "<redacted: the token file>")
    tty = sys.__stdout__
    if red != text and tty is not None and tty.isatty():
        tty.write(text + "\n"); tty.flush()
        errlog.write(red)
    else:
        print(red, flush=True)


def stop_agent_hosts():
    """End every agent host this checkout started (panes/agenthost.py): the CLIs would otherwise outlive a ctrl-C."""
    try:
        import panes.agent as A
        from panes import agenthost
        for entry in agenthost.find_all(state=A.STATE_DIR).values():
            agenthost.stop(entry, wait=3.0)
    except Exception as e:      # noqa: BLE001
        print(f"[agent] could not stop agent hosts: {e}")


def main():
    global PORT, ALLOWED_ORIGINS, REMOTE
    # First: stdout, stderr and uncaught exceptions to <checkout>/.workbench/logs,
    # with a startup line. Here rather than in a launcher, so it holds for every
    # way the server starts, autoreload's self-restart included.
    errlog.install()
    sys.argv = core.host_config.server_argv(core.HOST, sys.argv)
    try:
        REMOTE = remote_access.from_argv(
            sys.argv, service="workbench", port=PORT,
            token_path=HERE / ".remote-token",
            env_name="WORKBENCH_REMOTE_TOKEN", agent_flag=True)
    except remote_access.RemoteConfigError as e:
        # Refuse, never degrade: a misconfigured remote server must not come
        # up serving the network with no authentication.
        #
        # One exception, and it is not a degradation: when --local-port asked
        # for a loopback door in this same process, come up behind THAT alone
        # rather than not at all. Before the two servers were merged, a bad
        # remote config cost the phone; after the merge the same failure would
        # take the desktop console down with it, which is a strictly worse
        # trade than serving 127.0.0.1 to the machine that is already trusted.
        lp = _flag_int(sys.argv, "--local-port")
        if not lp:
            raise SystemExit(f"workbench: refusing to start — {e}")
        print(f"workbench: REMOTE MODE IS OFF — {e}\n"
              f"           the phone cannot reach this server; "
              f"serving 127.0.0.1:{lp} only", flush=True)
        REMOTE = remote_access.Remote(service="workbench", port=lp)
    PORT = REMOTE.port
    if REMOTE.enabled:                  # printed below; never into the log
        errlog.secret(REMOTE.token, REMOTE.cookie_value)
    ALLOWED_ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}
    load_panes()
    # the shell's own routes; a reload rebuilds pane routes only
    ROUTES["/api/reload"] = _reload
    GUARDED.add("/api/reload")
    # ── the listeners ────────────────────────────────────────────────────
    # `--local-port N` adds a SECOND socket, bound to loopback and open, beside
    # whatever --remote asked for. One process, two doors, one set of panes.
    #
    # It used to be two processes (start.cmd started 8380 and 8390 separately)
    # and that was the bug behind "why is my phone a different process": the
    # agent pane keeps its running conversations in a module-level dict, so a
    # second process cannot see them, cannot stream them, and the only thing it
    # can do with a session id is resume it into a rival `claude`. Sharing the
    # interpreter is what makes the phone a viewer of the desktop's panes
    # rather than a competitor for them.
    listeners = [(REMOTE, REMOTE.host, PORT)]
    lp = _flag_int(sys.argv, "--local-port")
    if lp and lp != PORT:
        listeners.append((remote_access.Remote(service="workbench", port=lp),
                          "127.0.0.1", lp))
    # The pane-wide "off" switch only makes sense when NO door would let the
    # agent through. With a loopback listener in the same process there is one
    # that does, and disabling the module would break it too.
    if all(r.enabled and not r.agent for r, _h, _p in listeners):
        # Tell the pane itself, so it renders "off, and here is why" instead of
        # a console whose every button 403s. _agent_off() above is the lock;
        # this is only the explanation.
        try:
            import panes.agent as _agent
            _agent.disable("remote mode: this server was started with --remote "
                           "but without --remote-agent, so the agent cannot be "
                           "run from another machine")
        except Exception as e:                       # a broken pane is not fatal
            print(f"[remote] could not mark the agent pane disabled: {e}")
    # TLS goes on the REMOTE door and only there. listeners[0] is that door;
    # anything --local-port added is loopback, which the browser already counts
    # as a secure context and for which no CA will ever issue a certificate.
    tls = _tls(sys.argv)
    # A self-restart (workbench/autoreload.py) comes up exactly like the server
    # it replaces, or not at all: the old one keeps serving if this differs.
    expect = {"remote": REMOTE.enabled, "agent": bool(REMOTE.enabled and REMOTE.agent),
              "tls": bool(tls), "ports": [p for _r, _h, p in listeners]}
    handoff = autoreload.handoff()
    if handoff:
        autoreload.expect_same(expect)
        print(f"workbench: replacing pid {handoff}; binding once it lets go", flush=True)
        autoreload.ready()          # everything is loaded: the old server can let go
    servers = []
    for i, (rem, host, port) in enumerate(listeners):
        s = (autoreload.bind(lambda h, p: _Exclusive((h, p), H), host, port) if handoff
             else _Server((host, port), H))
        s.daemon_threads = True
        s.wb_remote = rem
        scheme = "https" if (tls and i == 0) else "http"
        if tls and i == 0:
            s.enable_tls(tls)
            rem.tls = True
        s.wb_origins = {f"{scheme}://127.0.0.1:{port}", f"{scheme}://localhost:{port}"}
        servers.append(s)
    srv = servers[0]
    scheme = "https" if tls else "http"
    url = f"{scheme}://127.0.0.1:{PORT}" + (
        f"/?{remote_access.QUERY_PARAM}={REMOTE.token}" if REMOTE.enabled else "")
    _say_secret(f"workbench -> {url}   (ctrl-C to stop)")
    for _r, _h, p in listeners[1:]:
        print(f"workbench -> http://127.0.0.1:{p}   (loopback, same process)")
    if REMOTE.enabled:
        _say_secret(REMOTE.banner())
    # Opt-in, never automatic. The server gets restarted constantly -- by a
    # scheduled task, by a code change, by an agent -- and each restart used to
    # throw a tab into whatever browser the user was working in. A dev server
    # does not get to steal focus.
    if "--open" in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    # Agent CLIs that outlived the previous server under their hosts (panes/_agent/keeper.py): reconnect them now, so output made while no
    # server listened is taken in before any pane asks. A self-restart first waits for the old server to exit (it holds the host sockets).
    try:
        import panes.agent as _agent_hosts

        def _reattach():
            autoreload.wait_old()
            _agent_hosts.reattach_hosts()
        threading.Thread(target=_reattach, daemon=True, name="agent-reattach").start()
        from panes import annotate                      # report comments that waited on a timer when the last server went down, once the panes are back
        back = threading.Timer(25, annotate.boot); back.daemon = True; back.start()
    except Exception as e:      # noqa: BLE001
        print(f"[agent] reattach skipped: {e}")
    # Code changes land by themselves from here on (WB_AUTORELOAD=0: off).
    autoreload.start(lambda mods: reload_panes(mods), servers, expect)
    # Keep the CLI every agent cell is spawned from current. Startup is the one
    # moment it is safe -- at logon no claude.exe holds the bundle open -- and
    # ccupdate refuses to act if a cell IS running. Backgrounded, cooldown-gated
    # and locked against the other server, so restarts cost nothing.
    # Update-only (never installs a CLI the user lacks); WB_CLI_AUTOUPDATE=0 or host config cli_autoupdate=false turns it off.
    try:
        import ccupdate
        if os.environ.get("WB_CLI_AUTOUPDATE") == "1" or core.HOST.get("cli_autoupdate", False) or (core.HOST.get("updates") or {}).get("cli_autoupdate"):
            ccupdate.start_background()
        else:
            print("[ccupdate] off: the standalone Workbench never installs or updates CLIs unless cli_autoupdate is set")
    except Exception as e:      # noqa: BLE001
        print(f"[ccupdate] skipped: {e}")
    # Every extra listener runs in a daemon thread; the first one keeps the
    # main thread, so ctrl-C still stops everything.
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
        if os.environ.get("WB_KEEP_AGENTS") != "1":     # ctrl-C leaves no orphaned CLIs; WB_KEEP_AGENTS=1 keeps them to reattach
            stop_agent_hosts()
    autoreload.park()               # a self-restart owns the exit from here


if __name__ == "__main__":
    main()
