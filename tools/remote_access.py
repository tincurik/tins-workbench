"""Opt-in, authenticated remote access for this workspace's two local servers.

Used by workbench/server.py (port 8380) and dashboard/server.py (port 8377).
Both bind 127.0.0.1 and answer anyone who asks; that is safe for exactly one
reason — nothing but this machine can ask. This module is what has to exist
before that sentence stops being true.

WHAT THE EXISTING LOCKS ARE, AND WHAT THEY ARE NOT
--------------------------------------------------
server.py already refuses cross-site requests three ways (Sec-Fetch-Site, a
required X-Workbench header, an Origin allow-list) and the agent pane mints a
per-process capability token. Every one of those stops a *web page* from
driving the console through the user's own browser. NONE of them is
authentication: they say "this request did not come from the workbench page",
never "you are not the owner of this machine". A phone, a laptop, or a
compromised smart bulb on the same wifi does not need a browser — it can send
the correct headers with three lines of curl. The moment the socket leaves
loopback, the three locks are worth nothing on their own and the agent pane is
remote code execution for the whole subnet.

So remote mode is: bind wider AND require a shared secret on every single
request, static assets included. There is no route that answers without it,
and the server refuses to start rather than come up unauthenticated.

DESIGN RULES BAKED IN HERE
--------------------------
  · Default off. A server that is not passed --remote gets an object whose
    .enabled is False and whose authenticate() returns True immediately, so
    the local path keeps today's behaviour to the byte.
  · Refuse, never degrade. No secret -> RemoteConfigError -> the process
    exits. There is no "warn and serve".
  · The token travels in the URL exactly once, then lives in an HttpOnly,
    SameSite=Lax cookie. Query strings end up in history, in screenshots
    and in any proxy log; a cookie does not, and HttpOnly keeps it away from
    any script that manages to run on the page.
  · Secrets are compared with hmac.compare_digest. `==` on a str leaks its
    match length through timing, and this is reachable by anyone on the wire.
  · The Host header is allow-listed too. Authentication alone already defeats
    DNS rebinding (a rebound page is a different origin, so the cookie is not
    sent), but the Origin guard is widened in remote mode to "Origin must
    equal my own Host", and that rule is only sound if Host itself is vetted.
    An IP literal cannot be rebound; a name has to be named on the command
    line with --remote-origin.

WHAT THIS DOES NOT DO: TLS. There is none. Over plain HTTP the token, the
cookie and every byte of your work cross the network in the clear, and anyone
in a position to read them can replay the cookie. Remote mode is meant for a
network that is already encrypted end to end (Tailscale, WireGuard) or a
tunnel that terminates TLS in front of it. It is NOT safe on shared wifi, and
the startup banner says so every time.
"""
import hashlib
import html
import hmac
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

# The query parameter that carries the token on the first visit. Deliberately
# not "k": the workbench already uses ?k= inside its hash fragment for window
# keys, and two things with one name is how a security check gets bypassed by
# accident later.
QUERY_PARAM = "token"

# Long enough that online guessing is hopeless (32 urlsafe bytes ~= 190 bits).
# The minimum is what a hand-written token file is held to.
TOKEN_BYTES = 32
TOKEN_MIN = 24

COOKIE_MAX_AGE = 30 * 24 * 3600     # 30 days: a weekly re-login was tedious (The owner, 2026-10-04); a year was too long for a stolen cookie (audit, 17-12)
# The install files, served without the cookie: Chrome fetches the manifest's
# icons without credentials, got 401s, and so made a plain home-screen shortcut
# that opens in a tab with the toolbar instead of installing the app (The owner,
# 2026-10-05). They hold nothing secret: a name, colours and a logo.
PUBLIC_PATHS = frozenset({"/manifest.webmanifest", "/static/icon-32.png", "/static/icon-192.png",
                          "/static/icon-512.png", "/static/icon-512-maskable.png"})

# Deliberate, small delay on a failed authentication. Not a rate limiter — with
# a 190-bit token there is nothing to rate-limit — but it makes a scanner
# hammering the port cost something and keeps the log readable.
FAIL_DELAY = 0.2


class RemoteConfigError(Exception):
    """Bad or missing remote configuration. Always fatal at startup."""


def _is_ip(host):
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def tailnet(host):
    """A Tailscale address (100.64.0.0/10, fd7a:115c:a1e0::/48): the link is WireGuard, so plain HTTP is not cleartext on it."""
    try:
        ip = ipaddress.ip_address((host or "").strip("[]"))
    except ValueError:
        return False
    return any(ip in ipaddress.ip_network(n) for n in ("100.64.0.0/10", "fd7a:115c:a1e0::/48") if ip.version == ipaddress.ip_network(n).version)


def _split_netloc(netloc):
    """('192.168.1.5:8380') -> ('192.168.1.5', '8380'). IPv6-aware."""
    s = (netloc or "").strip().lower()
    if s.startswith("["):                       # [::1]:8380
        host, _, rest = s.partition("]")
        return host + "]", rest.lstrip(":")
    host, sep, port = s.partition(":")
    return host, (port if sep else "")


def local_ips():
    """Every IPv4 address this machine answers on, loopback excluded.

    Two sources because neither is complete: the hostname lookup misses
    interfaces the resolver does not know about, and the UDP trick (which
    sends nothing — connect() on a datagram socket only picks a route) finds
    only the one facing the default gateway.
    """
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except (OSError, socket.gaierror):
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    return sorted(i for i in ips if not i.startswith("127."))


def _harden(path):
    """Best effort: make the token file readable by this user only.

    os.open's mode is close to meaningless on Windows (it sets the read-only
    attribute, not an ACL), so on nt the real work is icacls: drop inherited
    permissions, grant this user full control, nobody else anything. Failure
    is not fatal — the file is still no more exposed than the rest of the
    profile — but it is reported so it is not silently assumed.
    """
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            return "could not chmod 600"
        return ""
    user = os.environ.get("USERNAME") or ""
    if not user:
        return "no USERNAME; ACL left as inherited"
    try:
        r = subprocess.run(["icacls", str(path), "/inheritance:r",
                            "/grant:r", f"{user}:F"],
                           capture_output=True, timeout=20, shell=False,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return "" if r.returncode == 0 else "icacls failed; ACL left as inherited"
    except (OSError, subprocess.SubprocessError):
        return "icacls unavailable; ACL left as inherited"


def load_token(token_path, env_name):
    """The shared secret, or an exception. Never a weak default.

    Order: environment, then the file, then generate one. A file that exists
    but holds something too short is an ERROR, not a reason to regenerate:
    the user may have written it by hand on both ends, and quietly replacing
    it would lock the phone out while looking like it worked.
    """
    env = os.environ.get(env_name)
    if env is not None:
        env = env.strip()
        if len(env) < TOKEN_MIN:
            raise RemoteConfigError(
                f"{env_name} is set but is shorter than {TOKEN_MIN} characters. "
                "Refusing to start: a short secret is not a secret.")
        return env, f"{env_name} (environment)", ""
    p = Path(token_path)
    if p.exists():
        try:
            got = p.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise RemoteConfigError(f"cannot read {p}: {e}")
        if len(got) < TOKEN_MIN:
            raise RemoteConfigError(
                f"{p} exists but holds no usable secret "
                f"({len(got)} chars, need {TOKEN_MIN}+). Refusing to start. "
                "Delete the file to have a fresh token generated, or write a "
                "long random string into it.")
        return got, str(p), ""
    tok = secrets.token_urlsafe(TOKEN_BYTES)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok + "\n")
    except OSError as e:
        raise RemoteConfigError(
            f"cannot create the token file {p}: {e}. Refusing to start "
            "rather than serve the network with no authentication.")
    return tok, str(p) + " (created)", _harden(p)


class Remote:
    """The remote-access decision for one server process.

    Disabled is the normal case and costs one attribute lookup per request.
    """

    def __init__(self, *, service, port, host="127.0.0.1", enabled=False,
                 agent=False, token="", token_source="", token_note="",
                 extra_origins=()):
        self.service = service
        self.port = int(port)
        self.host = host
        self.enabled = bool(enabled)
        self.agent = bool(agent)
        self.token = token
        self.token_source = token_source
        self.token_note = token_note
        self.extra_origins = {o.rstrip("/").lower() for o in extra_origins}
        # Set by the server when it wraps this listener's socket. HTTPS cookies
        # must not travel over a later plain-HTTP visit to the same host.
        self.tls = False
        # netlocs we will answer to. Loopback always; the bind address when it
        # is a concrete one; every --remote-origin's authority.
        self.allow_netlocs = {f"127.0.0.1:{self.port}", f"localhost:{self.port}",
                              f"[::1]:{self.port}", "127.0.0.1", "localhost"}
        if host and host not in ("0.0.0.0", "::", ""):
            self.allow_netlocs.add(f"{host.lower()}:{self.port}")
            self.allow_netlocs.add(host.lower())
        for o in self.extra_origins:
            netloc = urlsplit(o).netloc.lower()
            if netloc:
                self.allow_netlocs.add(netloc)
                self.allow_netlocs.add(_split_netloc(netloc)[0])

    # ── identity of the cookie ───────────────────────────────────────────
    @property
    def cookie_name(self):
        return f"{self.service}_remote"

    @property
    def cookie_value(self):
        """Derived from the token, not the token itself.

        Same strength (it is a MAC of a 190-bit secret) but the value sitting
        in the browser jar is not the string the user typed into their phone,
        so a leaked cookie cannot be read back off a screen and reused as a
        URL, and the printed token can be rotated independently later.
        """
        return hmac.new(self.token.encode(), b"cookie-v1",
                        hashlib.sha256).hexdigest()

    # ── allow-lists ──────────────────────────────────────────────────────
    def host_allowed(self, host_header):
        """Is this Host header one we are willing to be called by?

        An IP literal is always fine on our own port: DNS rebinding needs a
        NAME, and a raw address is only in a Host header because the user
        typed it. A name must have been named on the command line.
        """
        h = (host_header or "").strip().lower()
        if not h:
            return False
        if h in self.allow_netlocs:
            return True
        name, port = _split_netloc(h)
        if _is_ip(name):
            return port in ("", str(self.port))
        return False

    def origin_allowed(self, origin, host_header):
        """Widen the cross-site guard by exactly one rule: an Origin that IS
        the authority the client used to reach us. A page cannot forge Origin,
        and Host is vetted above, so this stays a same-origin test — it is not
        a wildcard and it is not CORS."""
        o = (origin or "").strip().rstrip("/").lower()
        if not o:
            return False
        if o in self.extra_origins:
            return True
        h = (host_header or "").strip().lower()
        if h and self.host_allowed(h):
            return o in (f"http://{h}", f"https://{h}")
        return False

    # ── the actual gate ──────────────────────────────────────────────────
    def _respond(self, h, code, ctype, body, extra=None):
        h.send_response(code)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Cache-Control", "no-store")
        h.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            h.send_header(k, v)
        h.end_headers()
        if h.command == "HEAD":
            return
        try:
            h.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, OSError):
            pass

    def _cookie_ok(self, h):
        raw = h.headers.get("Cookie") or ""
        want = self.cookie_value
        for part in raw.split(";"):
            name, _, val = part.strip().partition("=")
            if name == self.cookie_name and hmac.compare_digest(
                    val.strip().strip('"').encode(), want.encode()):
                return True
        return False

    def _refuse(self, h, why, code=401):
        client = h.client_address[0] if h.client_address else "?"
        print(f"[remote] {code} {client} {h.command} {h.path.split('?')[0]} — {why}")
        time.sleep(FAIL_DELAY)
        if urlsplit(h.path).path.startswith('/api/'):
            body = json.dumps({
                'error': ('Phone sign-in expired or missing. Open the phone link again.'
                          if code == 401 else 'Address not allowed. Use the configured phone link.'),
                'auth_required': code == 401,
            }).encode()
            self._respond(h, code, 'application/json; charset=utf-8', body)
            return False
        service = html.escape(self.service)
        hint = ("Open Ops → Agents → phone on the desktop and scan the QR link."
                if self.service == "workbench" else "Open the link printed in the server console.")
        form = ('<form method="get"><label for="token">Or paste the access token</label>'
                '<input id="token" name="token" type="password" required '
                'autocomplete="off" autocapitalize="none" spellcheck="false">'
                f'<button type="submit">Open {service}</button></form>' if code == 401 else '')
        body = (f'<!doctype html><html lang="en"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>{service} — sign in</title><style>'
                'body{font:16px/1.5 system-ui;margin:24px auto;padding:0 20px;max-width:32rem;'
                'color-scheme:light dark}h1{font-size:22px}form{display:grid;gap:12px}'
                'input,button{font:inherit;box-sizing:border-box;width:100%;min-height:48px;'
                'padding:10px;border:1px solid #888;border-radius:8px}'
                '</style><body>'
                f'<h1>{"Open " + service if code == 401 else "Address not allowed"}</h1>'
                f'<p>{hint if code == 401 else "Use the configured phone link from the desktop."}</p>'
                + ('<p role="alert">Token not recognized. Try the current phone link.</p>'
                   if why == 'wrong token' else '') +
                f'{form}</body></html>').encode()
        self._respond(h, code, "text/html; charset=utf-8", body)
        return False

    def authenticate(self, h):
        """True -> carry on. False -> a response has already been sent.

        Call this FIRST in every verb handler, before routing, before static
        files, before anything reads a body. In local mode it is a no-op.
        """
        if not self.enabled:
            return True
        if not self.host_allowed(h.headers.get("Host")):
            return self._refuse(
                h, f"Host not allowed: {h.headers.get('Host')!r} "
                   "(pass --remote-origin http://name:port to allow a hostname)",
                code=403)
        u = urlsplit(h.path)
        if h.command in ("GET", "HEAD") and u.path in PUBLIC_PATHS and not u.query:
            return True
        cookie_ok = self._cookie_ok(h)
        pairs = parse_qsl(u.query, keep_blank_values=True)
        supplied = [v for k, v in pairs if k == QUERY_PARAM]
        if cookie_ok and not supplied:
            return True
        if not supplied:
            return self._refuse(h, "no token")
        if not cookie_ok and not any(hmac.compare_digest(v.encode(), self.token.encode())
                                     for v in supplied):
            return self._refuse(h, "wrong token")
        cookie = (f"{self.cookie_name}={self.cookie_value}; Path=/; "
                  f"Max-Age={COOKIE_MAX_AGE}; HttpOnly; SameSite=Lax")
        # Lax, not Strict: a QR scan opens this from the camera app, a
        # cross-site navigation, and Strict withheld the cookie on the 303's
        # follow-up, so the phone landed on the sign-in page again (The owner,
        # 2026-10-05). Writes still need Origin == Host, so Lax opens no CSRF.
        # Keep the supported plain-HTTP/Tailscale flow, but mark native TLS
        # cookies Secure. Reopening the QR always removes the URL token, even
        # if a previous visit already left a valid cookie.
        if self.tls:
            cookie += "; Secure"
        if h.command in ("GET", "HEAD"):
            rest = [(k, v) for k, v in pairs if k != QUERY_PARAM]
            clean = "/" + (u.path or "").lstrip("/\\") + (("?" + urlencode(rest)) if rest else "")
            client = h.client_address[0] if h.client_address else "?"
            print(f"[remote] authenticated {client} — cookie issued")
            self._respond(h, 303, "text/plain; charset=utf-8",
                          b"authenticated\n",
                          {"Location": clean, "Set-Cookie": cookie})
            return False        # the redirect IS the response
        # A non-navigation carrying a valid token is honoured, but gets no
        # cookie: Set-Cookie would have to be threaded through each server's
        # own response writer, and the browser flow always starts with a GET.
        return True

    # ── what the console prints ──────────────────────────────────────────
    def urls(self):
        out = []
        if self.host in ("0.0.0.0", "::", ""):
            hosts = local_ips()
        else:
            hosts = [self.host]
        for o in sorted(self.extra_origins):
            out.append(f"{o}/?{QUERY_PARAM}={self.token}")
        scheme = "https" if self.tls else "http"
        for ip in hosts:
            out.append(f"{scheme}://{ip}:{self.port}/?{QUERY_PARAM}={self.token}")
        return out

    def banner(self):
        if not self.enabled:
            return ""
        L = ["", "=" * 72,
             f"  REMOTE MODE - this {self.service} is reachable from the network.",
             "",
             f"  token   : {self.token}",
             f"  secret  : {self.token_source}"]
        if self.token_note:
            L.append(f"  WARNING : {self.token_note}")
        L += ["", "  open one of these on the phone (the token is swapped for a",
              "  cookie on arrival, so it leaves the address bar immediately):"]
        for u in self.urls() or ["  (no non-loopback address found — pass --host)"]:
            L.append(f"     {u}")
        if self.tls:
            L += ["",
                  "  TLS is on (--tls-cert). The token, the cookie it becomes and",
                  "  every byte you read are encrypted end to end, so the link no",
                  "  longer has to be a trusted one — and the browser now counts",
                  "  the page as a secure context, which is what unlocks the",
                  "  clipboard, the camera and installing to the home screen.",
                  ""]
        else:
            L += ["",
                  "  THERE IS NO TLS. Plain HTTP: this token, the cookie it becomes,",
                  "  and every byte you read cross the network in the clear, and",
                  "  anyone who can see them can replay them.",
                  "     safe   : Tailscale / WireGuard / any already-encrypted link",
                  "     NOT safe: shared or public wifi, a hotel, a coffee shop",
                  ""]
        L.append("  agent pane: " + ("ENABLED (--remote-agent) — remote callers "
                                     "can run code on this machine"
                                     if self.agent else
                                     "OFF (pass --remote-agent to enable)"))
        L += ["=" * 72, ""]
        return "\n".join(L)


# ── command line ─────────────────────────────────────────────────────────
def _values(argv, flag):
    """Every `--flag value` occurrence, in order."""
    out = []
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            out.append(argv[i + 1])
        elif a.startswith(flag + "="):
            out.append(a.split("=", 1)[1])
    return out


def from_argv(argv, *, service, port, token_path, env_name, agent_flag=False):
    """Parse the remote flags. Returns a Remote; raises RemoteConfigError.

    Flags:
      --remote                 bind beyond loopback (default 0.0.0.0)
      --host ADDR              bind address; beyond loopback needs --remote
      --port N                 override the default port
      --remote-agent           workbench only: also allow the agent routes
                               (needs TLS, a loopback/Tailscale --host, or --allow-insecure-http)
      --remote-origin URL      extra origin/authority to trust (repeatable)
      --remote-token-file PATH where the shared secret lives
    """
    known = {"--remote", "--remote-origin", "--remote-token-file"}
    if agent_flag:
        known.add("--remote-agent")
    for a in argv[1:]:
        name = a.split("=", 1)[0]
        if name.startswith("--remote") and name not in known:
            raise RemoteConfigError(f"unknown flag {name}")

    ports = _values(argv, "--port")
    if ports:
        try:
            port = int(ports[-1])
        except ValueError:
            raise RemoteConfigError(f"--port {ports[-1]!r} is not a number")
        if not 1 <= port <= 65535:
            raise RemoteConfigError(f"--port {port} out of range")

    enabled = "--remote" in argv
    hosts = _values(argv, "--host")
    host = hosts[-1] if hosts else ("0.0.0.0" if enabled else "127.0.0.1")
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if not enabled:
        if not loopback:
            # The whole point of the opt-in: nobody widens the bind by
            # accident, and --host alone never does it.
            raise RemoteConfigError(
                f"--host {host} would bind beyond loopback. That needs "
                "--remote, which also requires a secret. Refusing.")
        return Remote(service=service, port=port, host=host, enabled=False)

    agent = agent_flag and "--remote-agent" in argv
    # --remote-agent is a shell for whoever holds the token: never over cleartext (a cafe wifi sniffer gets RCE).
    if agent and not (_values(argv, "--tls-cert") or loopback or tailnet(host) or "--allow-insecure-http" in argv):
        raise RemoteConfigError(
            f"--remote-agent on {host} over plain HTTP would send a code-running token in the clear. "
            "Add --tls-cert/--tls-key, bind a Tailscale address with --host 100.x.y.z, "
            "or pass --allow-insecure-http if this link is already encrypted.")
    token, source, note = load_token(
        (_values(argv, "--remote-token-file") or [str(token_path)])[-1], env_name)
    origins = []
    for o in _values(argv, "--remote-origin"):
        u = urlsplit(o if "//" in o else "http://" + o)
        if u.scheme not in ("http", "https") or not u.netloc:
            raise RemoteConfigError(f"--remote-origin {o!r} is not a URL")
        origins.append(f"{u.scheme}://{u.netloc}")
    return Remote(service=service, port=port, host=host, enabled=True,
                  agent=agent, token=token, token_source=source,
                  token_note=note, extra_origins=origins)
