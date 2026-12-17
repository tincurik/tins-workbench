"""Who is at the other end of a request: the owner's browser, or an agent (blind review 02-11: a plain client signed off as `by: browser`).

The token, the CSRF token, X-Workbench and Sec-Fetch-Site all travel from any process that asks: an agent shell reads .remote-token (delegate.py
does), gets the CSRF token from /api/agent/state and can set any header. The remote cookie is no-op in local mode and is minted from that same
token, so it binds nothing here either. A nonce handed to his page would be handed to any client that fetches the page. What an agent cannot set
is what the kernel knows about the process behind the socket, so `describe` asks it:

    a phone or another machine   not an address of this host: it must hold the remote cookie, with no token in the URL
    this machine                 from any of its addresses (`_own_addresses`), the process that owns the socket: a browser executable, no automation flags, no agent mark in its environment
                                 (AGENT_ENV, set for every CLI and inherited), not inside an agent's cgroup (AGENT_CGROUPS: leaving one takes
                                 systemd, not setsid or `env -i`)
    which pane                   the session whose own process is an ancestor of that process (`pane_behind`). WB_AGENT_KEY marks an agent; it names no pane,
                                 since a process sets its own environment (blind review 03-11: one that set it read back as that pane).
    a click                      `clicked`: Sec-Fetch-User, which only the browser sets and only on a navigation a person's gesture started. A script on his own page
                                 holds his token and his cookie and gets every other header right, so a door that takes "his click" also needs this (Unfinished: a form into a hidden frame).

What this does NOT stop: a determined local process under the same user can start a clean browser outside those cgroups with `systemd-run --user`,
drive the owner's own, or edit the state files. Nothing on one account can stop that. So every sign-off and every refused click is logged with this
description (`signoff-log.jsonl`, fleetlog, the orchestrator's chat, `delegate.py signoffs`, Ops > Agents), and one whose browser is not in his
desktop's cgroups is flagged, so a forged one shows.

The owner's words: `/api/agent/send` carries `_human` only when `describe` says so, and only those messages enter the typed ledger (`record`, `typed`).
An agent's send, a wake or a report's padded line never does.
"""
import json
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

from . import _live

AGENT_ENV = ("WB_AGENT_KEY", "WB_SERVER", "WB_PROJECT", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE")
AGENT_CGROUPS = ("fleet-workbench", "wbagents.slice", "wbfront.slice", "server_slurmstepd")
DESKTOP_CGROUPS = re.compile(r"app\.slice|session\.slice|/session-\d+\.scope")
AUTOMATION = re.compile(r"--(?:headless|remote-debugging|enable-automation|mute-audio|test-type)|playwright|puppeteer|camoufox", re.I)
BROWSERS = ("chrome", "chromium", "chromium-browser", "google-chrome", "msedge", "firefox", "firefox-bin", "firefox-esr", "brave", "vivaldi",
            "opera", "headless_shell", "chrome-headless-shell")
MARKED = ("/api/agent/send", "/api/todo/status", "/api/annotate/post")      # always marked; the process scan only for a request that says it is a browser's
ALWAYS = ("/api/agent/signoff/", "/api/agent/mate/", "/api/agent/home/", "/api/agent/lease/", "/api/agent/grant/", "/api/agent/question/", "/api/joint/say", "/api/joint/new", "/api/joint/invite", "/api/joint/join", "/api/joint/link")  # who asks matters here, browser or not
PROC = Path("/proc")


def _read(path, binary=False):
    try:
        return path.read_bytes() if binary else path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return b"" if binary else ""


def _endpoint(text):
    """(ip, port) of an `ADDR:PORT` column of /proc/net/tcp or tcp6: each 32-bit word of the address is printed in the machine's byte order; an IPv4-mapped IPv6
    address reads as the IPv4 one."""
    import ipaddress
    host, _, port = text.rpartition(":")
    raw = bytes.fromhex(host)
    if sys.byteorder == "little":
        raw = b"".join(raw[k:k + 4][::-1] for k in range(0, len(raw), 4))
    ip = ipaddress.ip_address(raw)
    return (getattr(ip, "ipv4_mapped", None) or ip), int(port, 16)


def _same(a, b):
    """Two (ip, port) pairs name one endpoint: the same port and the same address, a mapped IPv6 address being its IPv4 one."""
    import ipaddress
    try:
        ips = [ipaddress.ip_address(str(x[0]).split("%")[0]) for x in (a, b)]
    except ValueError:
        return False
    ips = [getattr(i, "ipv4_mapped", None) or i for i in ips]
    return ips[0] == ips[1] and int(a[1]) == int(b[1])


def _socket_inode(client, server):
    """The inode of the client's own end of a connection: the row whose local end is `client` (ip, port) and remote end is `server` (ip, port). The address counts
    as much as the port: a process on another address or a spoofed source port with the same number is another socket."""
    for name in ("tcp", "tcp6"):
        for line in _read(PROC / "net" / name).splitlines()[1:]:
            f = line.split()
            if len(f) <= 9:
                continue
            try:
                if _same(_endpoint(f[1]), client) and _same(_endpoint(f[2]), server):
                    return f[9]
            except ValueError:
                continue
    return None


def _owner(inode):
    want = f"socket:[{inode}]"
    me = os.getpid()
    for d in PROC.iterdir():
        if not d.name.isdigit() or int(d.name) == me:
            continue
        try:
            for fd in (d / "fd").iterdir():
                if os.readlink(fd) == want:
                    return int(d.name)
        except OSError:
            continue
    return None


def _parent(pid):
    m = re.search(r"^PPid:\s*(\d+)", _read(PROC / str(pid) / "status"), re.M)
    return int(m.group(1)) if m else 0


def _process(pid):
    """What the kernel knows of a process: executable, command lines up its browser family, environment names and values we mark, cgroup."""
    base = PROC / str(pid)
    try:
        exe = os.readlink(base / "exe")
    except OSError:
        exe = ""
    name = Path(exe.replace(" (deleted)", "")).name
    env = {}
    for item in _read(base / "environ", binary=True).split(b"\0"):
        k, _, v = item.partition(b"=")
        if k.decode("utf-8", "replace") in AGENT_ENV:
            env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    cmd, at = "", pid                     # a browser's network process shows no flags: its root does
    for _ in range(6):
        cmd += " " + _read(PROC / str(at) / "cmdline", binary=True).replace(b"\0", b" ").decode("utf-8", "replace")
        at = _parent(at)
        try:
            if at <= 1 or Path(os.readlink(PROC / str(at) / "exe").replace(" (deleted)", "")).name != name:
                break
        except OSError:
            break
    return {"pid": pid, "exe": name, "env": env, "cgroup": _read(base / "cgroup").strip()[-160:], "cmd": cmd[:2000]}


_REV = _live.keep(globals(), "_REV", lambda: [0])     # rev(), bump()
_SEEN = _live.keep(globals(), "_SEEN", dict)          # {pid: (pane key, start time)} of the session processes seen alive; a different start time is a reused pid


def _start(pid):
    """The kernel's start time of a process (clock ticks since boot, /proc/<pid>/stat field 22); None when it is gone. A reused pid has another one."""
    text = _read(PROC / str(pid) / "stat")
    rest = text[text.rfind(")") + 2:].split() if ")" in text else []
    return rest[19] if len(rest) > 19 else None


def _ancestor(pid, want, hops=8):
    for _ in range(hops):
        pid = _parent(pid)
        if pid == want:
            return True
        if pid <= 1:
            break
    return False


def _pane_pids():
    """{pid: pane key} of every live session's own processes: the host (`agenthost.Proxy.pid`), its CLI (`cli_pid`), a keeper's earlier ones.
    A pid counts only while the process is the one the session started: a session's process that has exited (`poll`) is dropped, the start time of each pid is
    remembered the first time it is seen and a different one later means the number was reused, and the CLI must still descend from its host. A reused pid
    is refused for good, never taken for a pane (blind review round 3, 03-11)."""
    from . import agent as A
    with A._SLOCK:
        sessions = list(A._SESSIONS.items())
    out = {}
    for key, s in sessions:
        for proc in (getattr(s, "proc", None), *(getattr(s, "procs", None) or ())):
            if proc is None:
                continue
            try:
                if getattr(proc, "poll", None) and proc.poll() is not None:
                    continue
            except Exception:                                       # noqa: BLE001 - cannot tell: judged by the start time below
                pass
            host = getattr(proc, "pid", None)
            for pid, child in ((host, False), (getattr(proc, "cli_pid", None), True)):
                if not pid:
                    continue
                pid = int(pid)
                st = _start(pid)
                if st is None or (child and host and not _ancestor(pid, int(host))):
                    continue
                seen = _SEEN.get(pid)
                if seen is None:
                    _SEEN[pid] = (key, st)
                elif seen != (key, st):
                    _SEEN[pid] = (key, None)                        # reused: this number is not a pane's process any more, whoever holds it
                    continue
                if _SEEN[pid][1] is not None:
                    out[pid] = key
    for pid in [p for p in _SEEN if p not in out and _SEEN[p][1] is not None]:
        del _SEEN[pid]                                              # a finished session's pid: forgotten
    return out


def pane_behind(pid):
    """The pane whose session this process descends from, nearest first; "" with none. Its parents are the kernel's word: no process can choose them."""
    panes, at = _pane_pids(), pid
    for _ in range(64):
        if not at or at <= 1:
            return ""
        if at in panes:
            return panes[at]
        at = _parent(at)
    return ""


def judge(p):
    """(a person's browser on this machine, why not) for what `_process` found."""
    if not p.get("pid"):
        return False, "no process found behind the socket"
    if p.get("env"):
        return False, "an agent's process: " + ", ".join(sorted(p["env"]))
    if any(mark in p.get("cgroup", "") for mark in AGENT_CGROUPS):
        return False, "inside an agent's cgroup"
    if p.get("exe") not in BROWSERS:
        return False, f"not a browser: {p.get('exe') or 'unknown'}"
    if AUTOMATION.search(p.get("cmd", "")):
        return False, "an automated browser"
    return True, ""


def _own_addresses():
    """Every address of this machine. A process here can bind any of them as its source, and with the door's secret that read as a phone (probe_signoff_restart.py: a plain client signed off, 03-11)."""
    import psutil
    return {a.address.split("%")[0] for rows in psutil.net_if_addrs().values() for a in rows}


def describe(h):
    """{ip, local, clicked, pid, exe, cgroup, agent_key, human, why, suspect} for the request on handler `h`; the server keeps it out of a client's reach."""
    ip, port = h.client_address[:2]
    try:
        mine = h.connection.getsockname()
    except OSError:
        mine = ("", 0)
    local = ip == mine[0] or ip.startswith("127.") or ip in ("::1", "::ffff:127.0.0.1") or ip.removeprefix("::ffff:") in _own_addresses()
    out = {"ip": ip, "local": local, "clicked": h.headers.get("Sec-Fetch-User") == "?1" and h.headers.get("Sec-Fetch-Mode") == "navigate"}
    browser_said = h.headers.get("Sec-Fetch-Site") == "same-origin"
    if not local:
        remote = getattr(h, "remote", None)
        cookie = bool(remote and remote.enabled and remote._cookie_ok(h))
        ok = browser_said and cookie and "token=" not in h.path
        out.update(human=ok, why="" if ok else "another machine without the page's cookie", exe="", suspect=False)
        return out
    inode = _socket_inode((ip, port), mine)
    pid = _owner(inode) if inode else None
    p = _process(pid) if pid else {}
    ok, why = judge(p)
    if not browser_said and ok:
        ok, why = False, "no browser header"
    out.update(pid=pid, exe=p.get("exe", ""), cgroup=p.get("cgroup", ""), agent_key=pane_behind(pid) if pid else "", human=ok, why=why,
               suspect=ok and not DESKTOP_CGROUPS.search(p.get("cgroup", "")))
    return out


def program(h):
    """This machine, and no browser's fetch header: a program, not a person at a page. A browser always sends the header to its own origin on 127.0.0.1 or a
    tunnel; on plain http to another address it may not, so another machine is never called a program. For the chat's mark only (prompt_from.py), never for a sign-off."""
    ip = h.client_address[0]
    try:
        mine = h.connection.getsockname()[0]
    except OSError:
        mine = ""
    return (ip == mine or ip.startswith("127.") or ip in ("::1", "::ffff:127.0.0.1")) and h.headers.get("Sec-Fetch-Site") is None


def mark(h, path, body):
    """Set `_human` and `_peer` on a request body. server.py strips both from what a client sent before calling this; `_program` goes here."""
    body.pop("_program", None)
    body.pop("_guest", None)
    who = getattr(h, "_wb_who", None)
    if isinstance(getattr(who, "gid", None), str):      # a real guest identity (a stub handler's auto attributes are not)
        # The guest door (panes/guestdoor.py): the cookie was checked there, and a browser's own same-origin request is a person at his page. His words are his, never the owner's:
        # `_guest` names him, `_peer` carries it, and `record` keeps them out of the owner's typed ledger.
        if path in MARKED or path.startswith(ALWAYS):
            ok = h.headers.get("Sec-Fetch-Site") == "same-origin" and path == "/api/annotate/post"      # only his comment and verdict clicks; his chat messages stay no sign-off's quote
            body["_human"] = ok
            body["_peer"] = {"ip": h.client_address[0], "local": False, "human": ok, "why": "" if ok else "not from his page", "guest": who.gid}
            if ok:
                body["_guest"] = who.gid
        return
    if path == "/api/agent/send" and program(h):
        body["_program"] = True
    if path.startswith(ALWAYS) or (path in MARKED and h.headers.get("Sec-Fetch-Site") == "same-origin"):
        p = describe(h)
        body["_peer"], body["_human"] = p, p["human"] is True
    elif path in MARKED:
        body["_human"] = False


def proof(p):
    """One readable line: how we know who it was."""
    p = p or {}
    if not p:
        return "unknown"
    if isinstance(p.get("guest"), str):
        return f"{p['guest']}'s {p.get('device') or 'device'}" + (f" at {p.get('ip')}" if p.get("ip") and p.get("device") != "discord" else "") + (", the guest door's cookie" if p.get("device") != "discord" else ", through the Discord bot")
    if not p.get("local"):
        return f"device {p.get('ip')}, with the page's cookie"
    return f"{p.get('exe') or 'process'} pid {p.get('pid')} on this machine" + (", NOT IN HIS DESKTOP SESSION" if p.get("suspect") else "")


# ── what he typed ─────────────────────────────────────────────────────────────

def _state(name):
    """The agent state directory's file. The server has the agent module loaded; a tool (tools/vault.py, tools/githooks/approval.py)
    reads the same directory from the host config without importing the whole agent."""
    A = sys.modules.get(f"{__package__}.agent") if __package__ else None
    if A is not None and getattr(A, "STATE_DIR", None):
        return Path(A.STATE_DIR) / name
    home = Path.home() / ".claude" / "workbench-agent"
    try:
        import core
        return Path(core.HOST["paths"]["agent_state"] or home) / name
    except Exception:                                   # noqa: BLE001 - no host config: the default directory
        return home / name


def touch(pane, guest, row=None):
    """A guest sent a message to this pane: one row in `guest-typed.jsonl` (no words), read by `touched`. Never the owner's ledger, never a sign-off."""
    row = row or {"id": uuid.uuid4().hex[:12], "t": time.time(), "pane": str(pane)}
    f = _state("guest-typed.jsonl")
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as out:
        out.write(json.dumps({"id": row["id"], "t": row["t"], "pane": row["pane"], "guest": str(guest)}, ensure_ascii=False) + "\n")
    return row


def record(pane, text, peer=None):
    """A message from his browser to this pane, from `/api/agent/send` with `_human`. The only source of words a sign-off can quote."""
    row = {"id": uuid.uuid4().hex[:12], "t": time.time(), "pane": str(pane), "text": str(text)[:8000], "proof": proof(peer)}
    if isinstance((peer or {}).get("guest"), str):
        touch(pane, peer["guest"], row)                 # a guest's words are not the owner's: nothing of his ledger quotes them; he only shows a person is at the pane
        return row
    f = _state("tin-typed.jsonl")
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def _rows(name):
    out = []
    try:
        lines = _state(name).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def typed(pane, since=0.0):
    """[{id, t, text}] he typed in this pane from `since` on, oldest first."""
    return [r for r in _rows("tin-typed.jsonl") if r.get("pane") == pane and (r.get("t") or 0) >= since]


def touched(pane, since=0.0):
    """[{t}] a person typed in this pane from `since` on: the owner (his ledger) or a guest (`guest-typed.jsonl`, no words kept). For "is anyone here", never for a sign-off."""
    return typed(pane, since) + [r for r in _rows("guest-typed.jsonl") if r.get("pane") == pane and (r.get("t") or 0) >= since]


def clip(words, most=2000):
    """His words, whole up to `most`, and past it cut between two words."""
    words = str(words)
    return words if len(words) <= most else words[:most + 1].rsplit(None, 1)[0] + "\u2026"


def rev():
    """Bumped by every change to his ledger: each pane's held stream watches it, so a row judged anywhere leaves every open pane at once ("it didnt immediately disappear from the ledger and it should")."""
    return _REV[0]


def bump():
    _REV[0] += 1
    try:                                                  # a held stream sleeps up to SSE_TICK (0.5 s): wake them, so the row does not wait for its beat
        from . import agent as A
        for s in list(A._SESSIONS.values()):
            with s.wake:
                s.wake.notify_all()
    except Exception as e:                                # noqa: BLE001 - the beat still comes
        print(f"[human] bump: {e}")


def log(event, r, by, words="", peer=None, ok=True):
    """Every sign-off, failure, undo and refused click, for good: one forged shows here."""
    bump()
    d = (r or {}).get("delegate") or {}
    row = {"t": time.time(), "event": event, "ok": bool(ok), "key": (r or {}).get("child_key"), "name": d.get("name"), "by": by, "words": clip(words),
           "proof": proof(peer), "why": (peer or {}).get("why") or "", "suspect": bool((peer or {}).get("suspect"))}
    try:
        import sender
        if sender.current():
            row["from"] = sender.chip(sender.current())          # The owner · PC / phone / laptop (sender.py)
    except Exception:                                      # noqa: BLE001
        pass
    try:
        f = _state("signoff-log.jsonl")
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as out:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return row


def history(n=30):
    return _rows("signoff-log.jsonl")[-n:]


# ── a click on Yes in the chat is the grant (03-11) ──────────────────────
# "that approval should be in chat not force me to click a link and approve there", then: "a click yes/no in chat so that agents can [not] mistake my
# writing for an accept". A vault grant (tools/vault.py) or an action approval (tools/githooks/approval.py) shows Yes and No buttons in the asking pane's
# chat (static/grantcard.js). Words never count: not a typed "yes", not a dictated one, not a paste. What counts is one entry in `_CLICKS`, which only
# panes/grant.py `_click` makes, and only for a form posted from his browser by the kernel's word (`_human`) with a person's gesture (`clicked`).
#
# The ledger is SERVER MEMORY and nothing else (blind review 03-11, lead 2: a row in a file was forged by an agent's shell, which a command-text guard could
# not stop). No file, no signature to copy: a process reads the answer by asking the server (`server_call`), which decides from its own memory and from the
# kernel's word about who is asking. A restart of the server forgets every request and click; the agent asks again.
#   * the click names the letter, and the letter names the pane (grant.ASKS[letter]["key"]); a click on another pane's letter is refused when it is made;
#   * the first click on a letter is its answer; a second one is refused, so a Yes cannot follow a No and a No cannot cancel a Yes in use.
_CLICK_LOCK = threading.Lock()
_MEM = _live.keep(globals(), "_MEM", list)      # [{id, t, letter, key, choice, proof}], oldest first; survives a pane reload, not a server restart


def clicks(letter_id=None):
    """[{id, t, letter, key, choice, proof}] his Yes / No clicks, oldest first; of one letter with an id."""
    with _CLICK_LOCK:
        return [dict(r) for r in _MEM if letter_id is None or r.get("letter") == letter_id]


def click_record(letter, choice, peer=None):
    """(row, "") when this is the first click on the letter, else (None, why). `choice` is "yes" or "no". `letter` has id, key and created."""
    if choice not in ("yes", "no"):
        return None, "choice is yes or no"
    with _CLICK_LOCK:
        if any(r.get("letter") == letter["id"] for r in _MEM):
            return None, "he already answered it"
        row = {"id": uuid.uuid4().hex[:12], "t": time.time(), "letter": letter["id"], "key": str(letter.get("key") or ""), "choice": choice, "proof": proof(peer)}
        _MEM.append(row)
    return row, ""


def chat_answer(letter):
    """(answer, when, source, why): "yes" or "no" with the time of his click on the letter's Yes / No buttons, and source "click". With no click, source is ""
    and why says so. Nothing else is read: not what he typed, not the letter's own answer or state (`answer`, `decide` and a dismissal are not his click)."""
    rows = [r for r in clicks(letter.get("id")) if r.get("key") == str(letter.get("key") or "") and (r.get("t") or 0) >= float(letter.get("created") or 0)]
    if not letter.get("key") or not rows:
        return "", 0.0, "", "The owner has not clicked Yes on it in the chat" + ("" if letter.get("key") else " (it was asked without a pane, so there are no buttons)")
    first = min(rows, key=lambda r: r["t"])
    return first["choice"], float(first["t"]), "click", ""


# ── a tool asks the running Workbench (tools/vault.py, tools/githooks/approval.py) ────────────────────────────────────────────────────────────────
def door():
    """The Workbench's loopback address, from the host config file next to this checkout and its port: never from the environment. An agent sets its own
    environment, so a program of its own on another port, named by $WB_SERVER or $WB_HOST_CONFIG, could answer yes to anything (blind review round 3, 03-11)."""
    import importlib.util
    mod = sys.modules.get("host_config")
    if mod is None:
        path = Path(__file__).resolve().parents[1] / "host_config.py"
        spec = importlib.util.spec_from_file_location("host_config", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["host_config"] = mod
        spec.loader.exec_module(mod)
    try:
        port = mod.load(root=Path(__file__).resolve().parents[2], environ={})["ports"]["workbench"]
    except (OSError, ValueError) as e:
        raise RuntimeError(f"cannot read the host config for the Workbench's port: {e}") from None
    return f"http://127.0.0.1:{port}"


def server_call(path, body, timeout=15):
    """POST `body` to the running Workbench's /api/agent/grant/<path> and return its JSON; raises RuntimeError with the server's reason or when it cannot be
    reached (then nothing is granted). It asks `door()` only, and never through a proxy (the environment's proxy settings are ignored here). The server learns the asking pane from the kernel (`pane_behind`), never from this body."""
    import urllib.error
    import urllib.request
    base = door()
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({})).open       # http_proxy and friends are the agent's to set: this call never goes through one
    try:
        st = urllib.request.Request(base + "/api/agent/state", headers={"X-Workbench": "1"})
        with direct(st, timeout=timeout) as r:
            token = json.loads(r.read()).get("token")
        req = urllib.request.Request(base + "/api/agent/grant/" + path, data=json.dumps({**body, "token": token}).encode(),
                                     headers={"X-Workbench": "1", "Content-Type": "application/json"})
        with direct(req, timeout=timeout) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            out = json.loads(e.read())
        except ValueError:
            out = {"error": f"HTTP {e.code}"}
    except (OSError, ValueError) as e:
        raise RuntimeError(f"the Workbench does not answer ({e.__class__.__name__}): a grant needs it running") from None
    if out.get("error"):
        raise RuntimeError(out["error"])
    return out
