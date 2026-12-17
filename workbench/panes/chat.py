"""Friends list and live chat between the people of the Workbench ("make it so we can message each other through the workbench somehow in real time like in video games how
you have like a friends list"; "the guest can ping me"). A service, not a pane: routes only. The button and the panel are static/chat.js.

    GET  /api/chat/state ?since=N&wait=S   (no `since`: the history, at once) {me, friends[{id,name,c,online,unread}], msgs[after N, mine only], n}. With `wait` (at most 20 s) the call holds until a message for the asker
                                           arrives, so a message shows in under a second with no timer on the page: that is the real-time channel (a long poll, the same one the phone uses)
    POST /api/chat/send  {to, text, ping}  one message to one friend; a ping is the same with the phone push and the ring on the other side
    POST /api/chat/read  {with}            the asker has read everything from that friend (the unread badge goes)

WHO. The asker is whoever the door says: the guest door sets guestctx (workbench/guestctx.py), every other door is the owner. The body never says who sends, so nobody can write as someone else. A guest sees
The owner only (not the other guests); the owner sees every guest of workbench/guests.py. Presence: a person is online while one of his pages has a state call in the last 50 s (the page keeps one open).

PRIVATE. The text lives in `.workbench/chat/messages.jsonl` (gitignored, 0600). Nothing here is read by an agent, goes into a prompt, the action log or the transcript archive: the routes answer to
people only (the guest allowlist lists them, no agent tool does), and the only copy outside the file is the push notification on the recipient's own phone. Colours: the slot of the sender
(The owner 0, the guest 1, others 2-3, the same rule as workbench/sender.py), drawn with the Workbench's --who-N tokens.
"""
import json
import os
import sys
import threading
import time
import zlib
from pathlib import Path

import guestctx
from panes._live import keep

TEXT_MAX = 2000
HISTORY = 400                 # messages of a person the first call returns
KEEP_MEM = 5000
WAIT_MAX = 20
ONLINE_S = 50
SEND_PER_MIN = 40
PING_GAP_S = 6                # a ping inside this of the last one still lands in the chat but sends no second push
FIXED = {"tin": 0, "guest": 1}

_cv = keep(globals(), "_cv", threading.Condition)
_S = keep(globals(), "_S", lambda: {"msgs": [], "n": 0, "loaded": None, "seen": {}, "read": {}, "sent": {}, "pinged": {}})


def _dir():
    return Path(os.environ.get("WB_CHAT_DIR") or Path(__file__).resolve().parents[2] / ".workbench" / "chat")      # this checkout's own (a test copy has its own thread, never the live one)


def _size(d):
    try:
        return (d / "messages.jsonl").stat().st_size
    except OSError:
        return 0


def _load():
    """Read the file once, and again whenever its size is not what this process last wrote (a seed or a second server appended to it)."""
    d = _dir()
    if _S["loaded"] == str(d) and _S.get("size") == _size(d):
        return
    _S["msgs"], _S["n"], _S["read"] = [], 0, {}
    try:
        for ln in (d / "messages.jsonl").read_text(encoding="utf-8").splitlines():
            try: m = json.loads(ln)
            except ValueError: continue
            if not isinstance(m, dict) or not {"from", "to", "n", "t"}.issubset(m) or isinstance(m["n"], bool): continue
            try: mn = int(m["n"])
            except (TypeError, ValueError, OverflowError): continue
            _S["msgs"].append(m); _S["n"] = max(_S["n"], mn)
        _S["msgs"] = _S["msgs"][-KEEP_MEM:]
    except OSError: pass
    try:
        rd = json.loads((d / "read.json").read_text(encoding="utf-8"))
        if isinstance(rd, dict): _S["read"] = {k: v for k, v in rd.items() if isinstance(v, dict)}
    except (OSError, ValueError): pass
    _S["loaded"], _S["size"] = str(d), _size(d)


def _private(path, data, mode="a"):
    """Append, or (mode "w") replace whole: a temp file swapped in, so a failed write keeps the old read marks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    dst, path = path, (path if mode == "a" else path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"))
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | (os.O_APPEND if mode == "a" else os.O_TRUNC), 0o600)
    try:
        try: f = os.fdopen(fd, "a" if mode == "a" else "w", encoding="utf-8")
        except Exception: os.close(fd); raise
        with f: f.write(data)
        if path != dst: os.replace(path, dst)
    finally:
        if path != dst: path.unlink(missing_ok=True)


def colour(pid):
    return FIXED.get(pid, 2 + zlib.crc32(pid.encode()) % 2)


def _people():
    """Everyone with a place in the list: the owner first, then the guests of the store."""
    out = [{"id": "tin", "name": "The owner", "c": 0}]
    try:
        import guests
        for gid, g in sorted((guests.load().get("guests") or {}).items()):
            if g.get("revoked"):
                continue
            out.append({"id": gid, "name": str(g.get("name") or gid.capitalize())[:40], "c": colour(gid)})
    except Exception:                                      # noqa: BLE001 - the list still has the owner
        pass
    return out


def _me():
    return guestctx.current() or "tin"


def _friends_of(me):
    ppl = _people()
    if me != "tin":
        return [p for p in ppl if p["id"] == "tin"]        # a guest sees the owner only
    return [p for p in ppl if p["id"] != "tin"]


def _self(me):
    return next((p for p in _people() if p["id"] == me), {"id": me, "name": me.capitalize(), "c": colour(me)})


def _mine(m, me):
    return m["from"] == me or m["to"] == me


def _unread(me, fid):
    mark = (_S["read"].get(me) or {}).get(fid, 0)
    return sum(1 for m in _S["msgs"] if m["from"] == fid and m["to"] == me and m["n"] > mark)


def _int(v, d=0):
    if isinstance(v, bool): return d
    try: return int(float(v))
    except (TypeError, ValueError, OverflowError): return d


def _first(v):
    return v[0] if isinstance(v, list) and v else v


def _view(me, since):
    friends = []
    now = time.time()
    for p in _friends_of(me):
        last = next((m for m in reversed(_S["msgs"]) if _mine(m, me) and (m["from"] == p["id"] or m["to"] == p["id"])), None)
        friends.append({**p, "online": now - _S["seen"].get(p["id"], 0) < ONLINE_S, "unread": _unread(me, p["id"]), "last": last["t"] if last else 0})
    allowed = {p["id"] for p in friends}
    msgs = [m for m in _S["msgs"] if m["n"] > since and _mine(m, me) and (m["to"] if m["from"] == me else m["from"]) in allowed]
    msgs = msgs[-HISTORY:]
    return {"me": _self(me), "friends": friends, "msgs": msgs, "n": _S["n"]}


def _state(q):
    me = _me()
    first = _first(q.get("since")) in (None, "")           # no `since`: the page's first call, answered at once with the history; any `since` (0 too) may hold
    since, wait = _int(_first(q.get("since"))), min(max(_int(_first(q.get("wait"))), 0), WAIT_MAX)
    deadline = time.time() + wait
    with _cv:
        _load()
        while True:
            _S["seen"][me] = time.time()
            out = _view(me, since)
            if out["msgs"] or first or time.time() >= deadline:
                return out
            _cv.wait(timeout=min(2.0, max(0.05, deadline - time.time())))


def _push(frm, to, text, ping):
    """The phone push for the other side (panes/push.py): the owner's devices for a message to the owner, the guest's own for a message to him. Never raises, never blocks the send."""
    def run():
        try:
            from panes import push
            who = _self(frm)["name"]
            title = f"{who} pinged you" if ping else f"{who} wrote"
            body = text if text else "Open the Workbench"
            push.notify(title, body, url="/?friend=" + frm, priority="normal", source="ping" if ping else "chat", key=f"chat:{frm}:{to}:{time.time():.3f}",
                        group=None, guest=None if to == "tin" else to)
        except Exception:                                  # noqa: BLE001
            pass
    threading.Thread(target=run, daemon=True).start()


def _send(q, body):
    body = body if isinstance(body, dict) else {}
    me = _me()
    to = str(body.get("to") or "").strip().lower()
    text = str(body.get("text") or "").strip()[:TEXT_MAX]
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")      # half an emoji (a page cut the text) cannot be written as UTF-8: it becomes U+FFFD
    ping = bool(body.get("ping"))
    with _cv:
        _load()
        if to not in {p["id"] for p in _friends_of(me)}:
            return {"error": "no such friend"}
        if not text and not ping:
            return {"error": "empty"}
        now = time.time()
        recent = [t for t in _S["sent"].get(me, []) if now - t < 60]
        if len(recent) >= SEND_PER_MIN:
            return {"error": "slow down"}
        _S["sent"][me] = recent + [now]
        _S["n"] += 1
        m = {"n": _S["n"], "t": round(now, 2), "from": me, "to": to, "text": text, "ping": ping}
        _S["msgs"].append(m)
        del _S["msgs"][:-KEEP_MEM]
        try:
            _private(_dir() / "messages.jsonl", json.dumps(m, ensure_ascii=False) + "\n")
            _S["size"] = _size(_dir())
        except OSError as e:
            _S["msgs"].remove(m)
            return {"error": f"could not save: {e}"}
        _S["read"].setdefault(me, {})[to] = m["n"]          # what you just wrote, you have seen the thread up to
        quiet = ping and now - _S["pinged"].get((me, to), 0) < PING_GAP_S
        if ping:
            _S["pinged"][(me, to)] = now
        _cv.notify_all()
    if (pm := sys.modules.get("panes.pulse")) and hasattr(pm, "bump"): pm.bump("chat")
    if not quiet:
        _push(me, to, text, ping)
    return {"ok": True, "msg": m, "n": m["n"]}


def _read(q, body):
    body = body if isinstance(body, dict) else {}
    me = _me()
    fid = str(body.get("with") or "").strip().lower()
    with _cv:
        _load()
        if fid not in {p["id"] for p in _friends_of(me)}:
            return {"error": "no such friend"}
        top = max([m["n"] for m in _S["msgs"] if m["from"] == fid and m["to"] == me] or [0])
        mark = _S["read"].setdefault(me, {})
        if top > mark.get(fid, 0):
            mark[fid] = top
            try:
                _private(_dir() / "read.json", json.dumps(_S["read"]), mode="w")
            except OSError:
                pass
            if (pm := sys.modules.get("panes.pulse")) and hasattr(pm, "bump"): pm.bump("chat")
        return {"ok": True, "unread": _unread(me, fid)}


ROUTES = {"/api/chat/state": _state, "/api/chat/send": _send, "/api/chat/read": _read}
