"""Who sent it, and from which device ("label messages so we know if i sent it from pc or i from phone or the guest from his phone"; "for the whole workbench";
"and different colors make it nice").

One helper for every surface a person sends from. `server.do_POST` calls `of_request` once per request, after the door has said who is behind the socket, and puts the answer on the body as
`_who` (a client cannot set it: the server pops it first) and on this thread (`current()`), so a route that sends or records something on a person's behalf reads one place and a new
surface gets the label for free.

    who = {"name": "The owner", "dev": "phone", "c": 0}      name: the owner, or the guest's id capitalised (the guest); dev: PC, phone, laptop, or the guest's own device name (phone, laptop 2), Discord
    c    the colour slot of the person: 0 the owner, 1 the guest, 2-3 anyone else (`colour`), 4 a Discord relay. app.css `--who-N` (the Workbench's own tokens, light and dark)

An agent that gets the message reads it too: `header(who)` is one line in front of the prompt, `[from the guest · phone]`, and `take` lifts it off again before a page draws the words, so the transcript
(which keeps the header) draws the same label after a reload and a resume (panes/_agent/replyline.his_event). Programs (a worker's send, a wake) carry no header: the heads of their texts are what
injected_text.py reads them by.

Not here: a device's name for the owner beyond PC / phone / laptop (the user agent says phone; a tailscale address of a host named laptop* says laptop). Nothing in this module raises.
"""
import json
import re
import shutil
import subprocess
import threading
import time
import zlib

SEP = " · "
_L = threading.local()
FAKE = re.compile(r"\[from ([^\]\n·]{1,40}) · ([^\]\n]{1,40})\]")      # a label anywhere in a person's words: it is neutralised wherever it stands, `take` lifts only the anchored one
HEAD = re.compile(r"(?:\A|(?<=\n\n))\[from ([^\]\n·]{1,40}) · ([^\]\n]{1,40})\][ \t]*\n?")
FIXED = {"tin": 0, "guest": 1}                 # the people the owner named; anyone else hashes into 2-3 (colour())
SLOTS = 5
PHONE = re.compile(r"Android|iPhone|iPad|Mobile", re.I)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_HOSTS = {"at": 0.0, "by_ip": {}}
HOSTS_TTL_S = 600


def colour(name, dev=""):
    """The colour slot of a person: the owner 0, the guest 1, a Discord relay 4, anyone else 2 or 3 by his name (the same on every reload: it comes from the name alone)."""
    n = str(name or "").strip().lower()
    if str(dev).lower() == "discord":
        return 4
    return FIXED.get(n, 2 + zlib.crc32(n.encode()) % 2)


def make(name, dev):
    name, dev = str(name or "").strip()[:40], str(dev or "").strip()[:40]
    return {"name": name, "dev": dev, "c": colour(name, dev)}


def text(who):
    return f"{who.get('name')}{SEP}{who.get('dev')}" if isinstance(who, dict) and who.get("name") and who.get("dev") else ""


def header(who):
    """The line the agent reads in front of a person's message."""
    t = text(who)
    return f"[from {t}]\n" if t else ""


def neutralise(words):
    """A person's own words may not pose as the header: a leading `[from the owner · PC]` he typed turns into parentheses, so only the server's line is a label."""
    return FAKE.sub(lambda m: "(" + m.group(0)[1:-1] + ")", str(words or ""))


def take(text_):
    """([who, ...], the text without its header lines). Every header of a joined message is lifted; a text with none comes back as it was."""
    t = str(text_ or "")
    if "[from " not in t:
        return [], t
    found = []

    def one(m):
        found.append(make(m.group(1), m.group(2)))
        return ""
    rest = HEAD.sub(one, t)
    return (found, rest.strip()) if found else ([], t)


def event(ev):
    """A user event with its header lifted onto `who` (the first sender; `who_all` when a joined message holds more than one person)."""
    if not isinstance(ev, dict):
        return ev
    found, rest = take(ev.get("text"))
    if not found:
        return ev
    out = dict(ev, text=rest, who=found[0])
    uniq = [w for i, w in enumerate(found) if w not in found[:i]]
    if len(uniq) > 1:
        out["who_all"] = uniq
    if out.get("shown"):
        out["shown"] = take(out["shown"])[1]
    return out


# ── who is behind a request ──────────────────────────────────────────────────
def _tailscale_hosts():
    """{ip: host name} of this tailnet, read at most every ten minutes: only a request from another address and not a phone asks."""
    if time.time() - _HOSTS["at"] < HOSTS_TTL_S:
        return _HOSTS["by_ip"]
    _HOSTS["at"] = time.time()
    try:
        exe = shutil.which("tailscale")
        if exe:
            r = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=5, creationflags=NO_WINDOW)
            d = json.loads(r.stdout) if r.returncode == 0 else None
            if isinstance(d, dict):
                out = {}
                for p in [d.get("Self") or {}] + list((d.get("Peer") or {}).values()):
                    if isinstance(p, dict):
                        for ip in p.get("TailscaleIPs") or ():
                            out[ip] = str(p.get("HostName") or "").lower()
                _HOSTS["by_ip"] = out
    except Exception:                                   # noqa: BLE001 - an unlabelled laptop reads as PC, a send never waits on it
        pass
    return _HOSTS["by_ip"]


def owner_device(headers, ip):
    ua = (headers.get("User-Agent") if hasattr(headers, "get") else "") or ""
    if PHONE.search(ua):
        return "phone"
    if ip and ip not in ("127.0.0.1", "::1") and not str(ip).startswith("::ffff:127."):
        if _tailscale_hosts().get(str(ip).replace("::ffff:", ""), "").startswith("laptop"):
            return "laptop"
    return "PC"


def guest_device(guest, did):
    devs = guest.get("devices") if isinstance(guest, dict) else None
    d = devs.get(did) if isinstance(devs, dict) else None
    return str((d.get("label") if isinstance(d, dict) else None) or did or "device")


def of_request(h, body=None):
    """The who of this request, or None when it is a program's. Set on this thread too (`current`)."""
    who = None
    try:
        body = body if isinstance(body, dict) else {}
        ident = getattr(h, "_wb_ident", None)
        who_ = getattr(h, "_wb_who", None)
        if ident and who_ is not None:                    # the guest door: his cookie says who and which device
            gid, did = ident
            who = make(gid.capitalize(), guest_device(who_.guest, did))
        elif body.get("_human") is True:
            who = make("The owner", owner_device(getattr(h, "headers", None), (getattr(h, "client_address", None) or ("",))[0]))
        elif body.get("_program") and isinstance(body.get("via"), dict) and str(body["via"].get("dev", "")).lower() == "discord":
            who = make(str(body["via"].get("name") or "Discord"), "Discord")       # the bridge says who spoke in Discord; it can never claim to be the owner or a guest
            if who["name"].strip().lower() == "tin":
                who["name"] = "Discord"                  # only the owner is blocked: a bridge says "the guest · Discord", a Discord colour (4) all the same
    except Exception:                                   # noqa: BLE001
        who = None
    _L.who = who
    return who


def current():
    return getattr(_L, "who", None)


def clear():
    _L.who = None


def chip(who):
    """Short words for a row that is not a chat bubble: `The owner · phone`."""
    return text(who) if who else ""
