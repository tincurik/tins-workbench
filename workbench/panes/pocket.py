"""Pocket mode, server side — the hands-free loop that keeps going while the phone sleeps in the owner's pocket.

Before this the loop lived in the page (static/voice.js), so when Chrome froze the page the reply was lost and
nothing could be said later. Here the page is only a microphone and a loudspeaker (PHONE.md §1.3): it posts what
it heard, long-polls for what to say, and acks each item once spoken. Everything with state is on the server:
one pocket per device, which chat is active, and a queue of spoken items that waits for the phone to come back.

  hear   text or a clip -> voicecmd.parse -> a command runs here, or the words go to the active chat through
         the composer's own route (_agent/routes.py _send), so they queue behind a running turn like a typed one
  watch  session.LISTENERS: every live session's events; a result queues the reply's Gist (active chat) or a
         "<title> finished." notice (any other chat of the owner's: child panes and round-table seats stay quiet; so
         does a quiet automatic turn, a check-up or report the agent did not address to @user);
         a permission, error or stop queues its own item
  next   long-poll; items stay until acked, ids only grow, `after` skips what the page already has

State is in memory: a server restart ends pocket mode and drops the queue. No subprocess is spawned here; the
only child process involved is the existing speech worker behind panes/stt.py.
ROUTES and no PANE: a service, not a pane.
"""
import math
import re
import threading
import time
import uuid

from . import agent as A, providers
from . import voicecmd
from ._agent import session as _session
from ._live import keep

AWAY_S = 40               # no long-poll for this long: the page is frozen or gone (nothing is dropped)
WAIT_MAX = 25             # long-poll cap, seconds
QUEUE_MAX = 200           # spoken items per device; the oldest go first
IDLE_S = 12 * 3600        # a pocket nobody touched for this long is removed
CAP = 1200                # characters of a reply with no Gist line before "say read the full reply"
MORE = "… say read the full reply for the rest."
FULL_CAP = 20000
QUIET_S = 60              # a stop the pocket asked for is not announced again as "stopped"
ARM_S = 10                # "stop" with subagents alive asks once; a second "stop" this soon stops

clock = time.time         # tests replace it; long-poll waits use real time regardless

# All survive a reload: a phone may be long-polling on _CHANGED right now.
_LOCK = keep(globals(), "_LOCK", threading.RLock)
_CHANGED = keep(globals(), "_CHANGED", lambda: threading.Condition(_LOCK))
_POCKETS = keep(globals(), "_POCKETS", dict)    # device -> pocket dict
_REPLY = keep(globals(), "_REPLY", dict)        # session key -> last top-level text of the current turn (voice.js keeps the same)
_QUIET = keep(globals(), "_QUIET", dict)        # session key -> when the pocket itself interrupted it
_ARMED = keep(globals(), "_ARMED", dict)         # session key -> when "stop" was said with subagents alive

_DEVICE = re.compile(r"[A-Za-z0-9_.:-]{4,80}")
_KEY = re.compile(r"[A-Za-z0-9_.:-]{4,80}")
_GIST = re.compile(r"^[ \t]*(?:\*\*Gist(?::\*\*|\*\*:)|Gist:)[ \t]*", re.M)
COMMANDS = {"next", "previous", "goto", "chat", "list", "where", "stop", "repeat", "full", "status",
            "new", "approve", "deny", "runs", "pause", "resume", "off", "deliver", "unknown"}
_WORDS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
          "sixteen seventeen eighteen nineteen twenty").split()


# ── words for the ear ──────────────────────────────────────────────────
def gist(text):
    """The text after the last Gist line, else all of it — static/voice.js gist(), same regex."""
    text = str(text or "")
    m = list(_GIST.finditer(text))
    return text[m[-1].end():].strip() if m else text


def plain(text):
    """Markdown to words a voice can read: code blocks become "code block", links keep their text,
    tables become "a table", markup and bare URLs go."""
    t = str(text or "").replace("\r\n", "\n")
    t = re.sub(r"```.*?(?:```|$)", "\ncode block.\n", t, flags=re.S)
    t = re.sub(r"~~~.*?(?:~~~|$)", "\ncode block.\n", t, flags=re.S)
    out, table = [], False
    for ln in t.split("\n"):
        s = ln.strip()
        if s.startswith("|") or re.fullmatch(r"[\s|:-]{3,}", s or "x"):
            if not table:
                out.append("a table.")
            table = True
            continue
        table = False
        s = re.sub(r"^#{1,6}\s+", "", s)                     # headings
        s = re.sub(r"^(?:>\s*)+", "", s)                     # quotes
        s = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", s)          # list markers
        s = re.sub(r"^[-*_]{3,}$", "", s)                    # rules
        if s:
            out.append(s)
    # a line break is a pause to the eye; to the ear it needs a full stop (the last line keeps its own)
    t = " ".join(x if j == len(out) - 1 or x[-1] in ".!?:;," else x + "." for j, x in enumerate(out))
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", t)          # images keep their alt text
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)            # links keep their text
    t = re.sub(r"https?://\S+", "a link", t)
    t = re.sub(r"<[^>\n]{1,200}>", "", t)                    # html tags
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"(\*\*|__)(.+?)\1", r"\2", t)
    t = re.sub(r"(?<![\w*])[*_](\S(?:.*?\S)?)[*_](?![\w*])", r"\1", t)
    t = t.replace("**", "").replace("~~", "")
    return re.sub(r"\s+", " ", t).strip()


def _cap(text, n):
    if len(text) <= n:
        return text
    cut = text[:n]
    sp = cut.rfind(" ")
    return (cut[:sp] if sp > n // 2 else cut).rstrip(" ,;:")


def spoken_reply(text):
    """What a finished turn says: the Gist if the reply has one, else the reply capped at CAP."""
    g = plain(gist(text))
    if len(g) <= CAP:
        return g
    return _cap(g, CAP) + " " + MORE


def _n(n):
    return _WORDS[n] if 0 <= n < len(_WORDS) else str(n)


def _dur(secs):
    secs = int(max(0, secs or 0))
    if secs < 60:
        return f"{secs} seconds"
    h, m = divmod(secs // 60, 60)
    if not h:
        return "1 minute" if m == 1 else f"{m} minutes"
    return ("1 hour" if h == 1 else f"{h} hours") + (f" {m} minutes" if m else "")


def _title(s):
    """A chat's name as spoken: its name, else its first prompt, else its project."""
    t = plain(getattr(s, "name", "") or getattr(s, "title", "") or "") or f"New chat in {s.pid}"
    return _cap(t, 60)


# ── chats ──────────────────────────────────────────────────────────────
def _owners(s):
    """A chat the owner opened, not one an agent started for its own work: a child pane an agent registered
    (children.json; its parent's pane reports on it) or a round-table seat (the table speaks for it).
    Dispatch and burn workers are `claude -p` processes, never sessions here, so they never reach the hook."""
    from . import delegation
    return delegation.surface(s)


def _sessions():
    out = [s for s in list(A._SESSIONS.values()) if not getattr(s, "retired", False) and _owners(s)]
    out.sort(key=lambda s: getattr(s, "created", 0) or 0)
    return out


def _restore(p):
    """The active chat's session. Pocket mode is a view of it, so like a page mount it brings a reaped
    session back from its transcript; a chat that was closed for good falls back to the newest one."""
    key = p.get("active")
    if key:
        s = A._SESSIONS.get(key)
        if s is not None and not getattr(s, "retired", False):
            return s
        try:
            # only a reaped chat is on disk: a closed one lost its meta and transcript (routes._close), and _get would
            # make it again, empty, back in the deck
            if s is None and any((A.STATE_DIR / f"{key}{x}").exists() for x in (".meta.json", ".jsonl")):
                s = A._get(p.get("project") or "workspace", key)
                if not getattr(s, "retired", False):
                    return s
        except Exception:
            pass
    live = _sessions()
    if not live:
        return None
    s = max(live, key=lambda x: getattr(x, "touched", 0) or 0)
    p["active"], p["project"] = s.key, s.pid
    return s


def _chats(p):
    """(sessions in display order, the active one): the deck's order, oldest first, like _live_list."""
    active = _restore(p)
    live = _sessions()
    if active is not None and active not in live:
        live.append(active)
    return live, active


def _row(s, items):
    return {"key": s.key, "title": _title(s), "project": s.pid, "running": bool(s.busy),
            "waiting": len(getattr(s, "perms", {}) or {}),
            "unread": sum(1 for it in items if it["key"] == s.key)}


def _state(p):
    if p is None:
        return {"on": False, "away": False, "cursor": 0, "active": None, "chats": [], "listening": False}
    live, active, now = *_chats(p), clock()
    with _LOCK:
        items, on, polling, polled, seq, listening = list(p["items"]), p["on"], p["polling"], p["polled"], p["seq"], p["listening"]
    a = None
    if active is not None:
        started = getattr(active, "started_turn", None)
        a = {"key": active.key, "title": _title(active), "project": active.pid, "running": bool(active.busy),
             "waiting": len(getattr(active, "perms", {}) or {}),
             "elapsed": round(time.time() - started, 1) if (active.busy and started) else None}
    return {"on": on, "away": bool(on and not polling and now - polled > AWAY_S), "cursor": seq, "active": a,
            "chats": [_row(s, items) for s in live], "listening": listening}


# ── the queue ──────────────────────────────────────────────────────────
def _queue(p, kind, text, s=None, **extra):
    """Append one spoken item. Caller holds _LOCK."""
    p["seq"] += 1
    item = {"id": p["seq"], "kind": kind, "text": text, "key": s.key if s is not None else None,
            "title": _title(s) if s is not None else None, "at": round(clock(), 3), **extra}
    p["items"].append(item)
    if len(p["items"]) > QUEUE_MAX:
        del p["items"][:len(p["items"]) - QUEUE_MAX]
    _CHANGED.notify_all()
    return item


def _on_event(s, ev):
    """session.LISTENERS hook: runs on the session's own thread after each event. Quick, never re-enters
    the session, and session.py swallows anything it raises."""
    if ev.get("parent") or ev.get("ephemeral"):
        return
    kind, key = ev.get("kind"), s.key
    if kind == "user":
        with _LOCK:
            _REPLY.pop(key, None)
        return
    if kind == "text":
        with _LOCK:
            _REPLY[key] = str(ev.get("text") or "")
        return
    if kind not in ("result", "permission", "permission_done", "error", "stopped"):
        return
    with _LOCK:
        pockets = [p for p in _POCKETS.values() if p["on"]]
        if kind == "permission_done":
            for p in pockets:
                p["items"] = [it for it in p["items"] if it.get("perm") != ev.get("id")]
            return
        title, mine = _title(s), None
        for p in pockets:
            here = p["active"] == key
            if not here:
                mine = _owners(s) if mine is None else mine
                if not mine:
                    continue                       # a child or a seat: only spoken when the owner is on it
            if kind == "result":
                if ev.get("interrupted"):
                    continue                       # the "stopped" event speaks for it
                if ev.get("is_error"):
                    _queue(p, "error", f"{title}: the turn failed. {_cap(plain(ev.get('text')), 200)}".strip(), s)
                elif getattr(s, "quiet", False):
                    continue                       # an automatic turn without @user pings nobody (session._heed)
                elif here:
                    text = _REPLY.get(key, "")
                    _queue(p, "reply", spoken_reply(text) if text else "Finished, with no reply text.", s)
                else:
                    _queue(p, "notice", f"{title} finished.", s)
            elif kind == "permission":
                what = ", ".join(x for x in (plain(ev.get("display") or ev.get("tool")),
                                             _cap(plain(ev.get("summary")), 160)) if x)
                text = (f"Permission: {what}. Say approve or deny." if here
                        else f"{title} wants permission: {what}.")
                _queue(p, "permission", text, s, perm=ev.get("id"))
            elif kind == "stopped":
                if clock() - _QUIET.get(key, -1e9) < QUIET_S:
                    continue
                _queue(p, "error", f"{title} stopped.", s)
            else:
                _queue(p, "error", f"{title}: {_cap(plain(ev.get('text')), 200)}", s)


_session.LISTENERS["pocket"] = _on_event


def _events(s):
    with s.lock:
        return list(s.events)


def _last_reply(s):
    """The newest finished reply in the ring: the last top-level text before the newest result."""
    seen_result = False
    for ev in reversed(_events(s)):
        if ev.get("parent"):
            continue
        k = ev.get("kind")
        if k == "result":
            seen_result = True
        elif k == "text" and seen_result:
            return str(ev.get("text") or "")
        elif k == "user" and seen_result:
            return ""
    with _LOCK:
        return _REPLY.get(s.key, "")


def _last_tool(s):
    for ev in reversed(_events(s)):
        if ev.get("parent"):
            continue
        if ev.get("kind") == "user":
            return ""
        if ev.get("kind") == "tool":
            return _cap(plain(ev.get("summary") or ev.get("name") or ""), 100)
    return ""


def _open_tool(s):
    """The oldest top-level tool call of this turn with no result yet, as (name, started) — what a queued
    message waits behind. The composer's waiting row reads the same events (static/panes/agent/status.js
    _clock)."""
    opened = {}
    for ev in _events(s):
        if ev.get("parent"):
            continue
        k = ev.get("kind")
        if k in ("user", "result", "stopped"):
            opened.clear()
        elif k == "tool" and ev.get("id"):
            opened[ev["id"]] = (str(ev.get("name") or ""), ev.get("t"))
        elif k == "tool_result":
            opened.pop(ev.get("id"), None)
    return min(opened.values(), key=lambda x: x[1] or 0) if opened else None


def _call(name):
    """A tool call as spoken: "a Bash command", "a subagent", "a WebFetch call"."""
    name = plain(name) or "tool"
    if name in ("Bash", "PowerShell"):
        return f"a {name} command"
    if name in ("Agent", "Task"):
        return "a subagent"
    return f"an {name} call" if name[0].lower() in "aeiou" else f"a {name} call"


# ── doing things, through the agent's own routes ───────────────────────
def _q(s):
    return {"project": [s.pid]}


def _auth(s, **body):
    return {"token": A.TOKEN, "key": s.key, **body}


def _send_prompt(p, text):
    """-> (error or None, what to say: "Queued behind …" when it waits behind a running turn, else "")."""
    s = _restore(p)
    if s is None:
        s = A._get("workspace", "wb-pocket-" + uuid.uuid4().hex[:12])
        with _LOCK:
            p["active"], p["project"] = s.key, s.pid
    behind = bool(getattr(s, "in_flight", False))
    try:
        out = A._send(_q(s), _auth(s, prompt=text))
    except Exception as e:                   # the composer gets the same raise as an error reply
        return str(e) or type(e).__name__, ""
    if isinstance(out, tuple):
        return "refused", ""
    if out.get("error"):
        return out["error"], ""
    return None, ("Q" + _behind(s)[1:] if behind and s.pending else "")


def _move(p, live, i):
    s = live[i]
    with _LOCK:
        p["active"], p["project"] = s.key, s.pid
    now, _ = _chats(p)                       # a child chat counts only while active: leaving one drops it
    if s in now:
        live, i = now, now.index(s)
    say = f"Chat {_n(i + 1)} of {_n(len(live))}. {_title(s)}."
    if getattr(s, "perms", None):
        say += " Waiting for permission."
    elif s.busy:
        say += " Working."
    return say


def _behind(s):
    """ "queued behind a Bash command, 4 minutes. Say deliver now to interrupt." — what a message typed or
    said mid-turn waits for, and the way through (talk-midturn's deliver, never automatic)."""
    say = "queued"
    what = _open_tool(s)
    if what:
        say += f" behind {_call(what[0])}" + (f", {_dur(time.time() - what[1])}" if what[1] else "")
    return say + ("." if not providers.get_adapter(s.provider).caps.supports_deliver_now else ". Say deliver now to interrupt.")


def _status(s):
    if s is None:
        return "No chat open. Say new chat."
    perms = sorted((getattr(s, "perms", {}) or {}).values(), key=lambda x: x.get("at") or 0)
    if perms:
        x = perms[0]
        return f"Waiting for your permission: {plain(x.get('display') or x.get('tool'))}, {_cap(plain(x.get('summary')), 160)}."
    if s.busy:
        started = getattr(s, "started_turn", None)
        say = f"Working for {_dur(time.time() - started)}." if started else "Starting."
        tool = _last_tool(s)
        if tool:
            say += f" Last step: {tool}."
        queued = len(s.pending) - (0 if getattr(s, "in_flight", False) else 1)
        if queued > 0:
            say += f" {_n(queued).capitalize()} message{'s' if queued > 1 else ''} " + _behind(s)
        return say
    say = "Idle."
    last = getattr(s, "active", None)
    if isinstance(last, (int, float)) and last > 0 and getattr(s, "turns", 0):
        ago = time.time() - last
        say += " Last reply just now." if ago < 10 else f" Last reply {_dur(ago)} ago."
    return say


def _runs():
    from . import runs
    st = runs._state({"project": ["workspace"]})
    act = [r for r in st.get("active") or [] if r.get("state") in ("running", "reporting", "stale", "unverified")]
    if not act:
        return "No runs going."
    parts = []
    for r in act[:5]:
        t = _cap(plain(r.get("title") or r.get("run")), 60)
        if r.get("total"):
            t += f", {r.get('done', 0)} of {r['total']}"
        if r.get("state") == "stale":
            t += ", stalled"
        parts.append(t + ".")
    head = "One run." if len(act) == 1 else f"{_n(len(act)).capitalize()} runs."
    more = f" And {len(act) - 5} more." if len(act) > 5 else ""
    return " ".join([head] + parts) + more


def _new_chat(p, arg):
    pid, pname = None, None
    if arg:
        try:
            import core
            projs = core.projects()
        except Exception:
            projs = []
        hit = voicecmd.match_chat(arg, [{"title": x.get("name") or x["id"], "project": x["id"]} for x in projs])
        if hit is None:
            return "No project like that."
        pid, pname = hit["project"], hit["title"]
    if pid is None:
        cur = _restore(p)
        pid = cur.pid if cur is not None else "workspace"
        pname = pid
    s = A._get(pid, "wb-pocket-" + uuid.uuid4().hex[:12])
    with _LOCK:
        p["active"], p["project"] = s.key, s.pid
    return f"New chat in {pname}."


def _quiet_call(s, fn):
    with _LOCK:
        _QUIET[s.key] = clock()
    try:
        fn(_q(s), _auth(s))
    except Exception:
        pass


def _arm_subagents(s, key, prompt):
    n = s._subagents() if hasattr(s, "_subagents") else len(getattr(s, "_spawns", ()))
    with _LOCK:
        if n and clock() - _ARMED.get(key, -1e9) > ARM_S:
            _ARMED[key] = clock()
            return f"That also ends {_n(n)} subagent{'s' if n != 1 else ''}. {prompt}"
        _ARMED.pop(key, None)
    return None


def run(p, cmd, arg=None, speaking=False):
    """Run one command for this pocket; returns what to say ("" = earcon only, None = an item is queued)."""
    if cmd in ("next", "previous", "chat", "goto", "list", "where"):
        live, active = _chats(p)
        if not live:
            return "No chats open. Say new chat."
        i = live.index(active) if active in live else 0
        if cmd == "next":
            return _move(p, live, (i + 1) % len(live))
        if cmd == "previous":
            return _move(p, live, (i - 1) % len(live))
        if cmd == "chat":
            try:
                n = int(arg)
            except (TypeError, ValueError):
                return "No chat like that."
            n = len(live) if n == -1 else n
            return _move(p, live, n - 1) if 1 <= n <= len(live) else f"There are {_n(len(live))} chats."
        if cmd == "goto":
            rows = [dict(title=_title(s), project=s.pid, touched=getattr(s, "touched", 0), s=s) for s in live]
            hit = voicecmd.match_chat(str(arg or ""), rows)
            return _move(p, live, live.index(hit["s"])) if hit else "No chat like that."
        if cmd == "list":
            parts = [f"{_n(len(live)).capitalize()} chat{'s' if len(live) != 1 else ''}."]
            for j, s in enumerate(live[:10]):
                st = ", waiting for permission" if getattr(s, "perms", None) else ", working" if s.busy else ""
                parts.append(f"{_n(j + 1).capitalize()}: {_title(s)}{st}.")
            if len(live) > 10:
                parts.append(f"And {len(live) - 10} more.")
            parts.append(f"You are on {_n(i + 1)}.")
            return " ".join(parts)
        s = live[i]
        return f"Chat {_n(i + 1)} of {_n(len(live))}: {_title(s)}, in {s.pid}. " + _status(s)
    s = _restore(p)
    def send_quiet(s, fn):
        threading.Thread(target=_quiet_call, args=(s, fn), daemon=True).start()

    if cmd == "stop":
        if speaking:
            return "Stopped."              # the page silences itself; the agent keeps working
        if s is not None and s.busy:
            if (warn := _arm_subagents(s, s.key, "Say stop again to stop.")):
                return warn
            send_quiet(s, A._interrupt)
            return "Stopping."
        return "Nothing running."
    if cmd == "deliver":
        if s is None or not s.pending:
            return "Nothing queued."
        if not getattr(s, "in_flight", False):     # the turn just ended: deliver_now sends the queue as usual
            send_quiet(s, A._deliver)
            return "Sending it now."
        if not providers.get_adapter(s.provider).caps.supports_deliver_now:
            return "This chat can't deliver early. Say stop."
        if (warn := _arm_subagents(s, s.key + ":deliver", "Say deliver now again.")):
            return warn
        send_quiet(s, A._deliver)
        return "Interrupting to deliver."
    if cmd in ("repeat", "full"):
        text = _last_reply(s) if s is not None else ""
        if not text:
            return "No reply yet."
        with _LOCK:
            _queue(p, "reply", spoken_reply(text) if cmd == "repeat" else _cap(plain(text), FULL_CAP), s)
        return None
    if cmd == "status":
        return _status(s)
    if cmd == "new":
        return _new_chat(p, str(arg or "").strip())
    if cmd in ("approve", "deny"):
        perms = sorted((getattr(s, "perms", {}) or {}).values(), key=lambda x: x.get("at") or 0) if s else []
        if not perms:
            return "Nothing waiting for approval."
        rid = perms[0]["id"]
        behavior = "allow" if cmd == "approve" else "deny"
        out = A._permission(_q(s), _auth(s, id=rid, behavior=behavior))
        if not isinstance(out, dict) or not out.get("ok"):
            return "That permission was already answered."
        with _LOCK:
            p["items"] = [it for it in p["items"] if it.get("perm") != rid]
        return "Approved." if cmd == "approve" else "Denied."
    if cmd == "runs":
        try:
            return _runs()
        except Exception:
            return "Couldn't read the runs."
    if cmd in ("pause", "resume"):
        with _LOCK:
            p["listening"] = cmd == "resume"
        return ""
    if cmd == "off":
        with _LOCK:
            _POCKETS.pop(p["device"], None)
            p["on"] = False
            _CHANGED.notify_all()
        return "Pocket mode off."
    return "Didn't catch that command."


# ── routes ─────────────────────────────────────────────────────────────
def _device(v):
    d = str(v or "")
    if not _DEVICE.fullmatch(d):
        raise ValueError("bad device id")
    return d


def _sweep(now):
    """Pockets idle for IDLE_S go. Runs on every request; there is no thread to forget about."""
    for d, p in list(_POCKETS.items()):
        if now - p["used"] > IDLE_S and not p["polling"]:
            _POCKETS.pop(d, None)
    for tbl, lim in ((_QUIET, QUIET_S), (_ARMED, ARM_S)):
        for k, t in list(tbl.items()):
            if now - t >= lim:
                tbl.pop(k, None)
    for k in [k for k in _REPLY if k not in A._SESSIONS]:
        _REPLY.pop(k, None)


def _pocket(device):
    with _LOCK:
        _sweep(clock())
        p = _POCKETS.get(device)
        if p is not None:
            p["used"] = clock()
        return p


def _req(body, need_on=True):
    """Validate auth + device on a POST route -> (b, device, pocket, err_response)."""
    if not A._authed(body):
        return None, None, None, A._forbid("this request did not come from the workbench page")
    b = body if isinstance(body, dict) else {}
    try:
        dev = _device(b.get("device"))
    except ValueError as e:
        return b, None, None, {"error": str(e)}
    p = _pocket(dev) if need_on is not None else None
    if need_on and (p is None or not p["on"]):
        return b, dev, None, {"error": "pocket mode is off", "state": _state(None)}
    return b, dev, p, None


def start(q, body):
    """POST /api/pocket/start {device, key?, project?} -> {ok, cursor, state}.

    `cursor` is just below the oldest unacked item, so next?after=cursor hands a page coming back from a
    freeze everything it missed."""
    b, device, _, err = _req(body, need_on=None)
    if err:
        return err
    now = clock()
    with _LOCK:
        _sweep(now)
        p = _POCKETS.get(device)
        if p is None:
            p = _POCKETS[device] = {"device": device, "on": True, "seq": 0, "items": [], "active": None,
                                    "project": None, "polled": now, "used": now, "polling": 0,
                                    "listening": True}
        p.update(on=True, polled=now, used=now, listening=True)
    key = str(b.get("key") or "")
    if _KEY.fullmatch(key):
        live = A._SESSIONS.get(key)
        pid = str(b.get("project") or (live.pid if live is not None else "") or "")
        if live is not None or pid:
            with _LOCK:
                p["active"], p["project"] = key, pid or "workspace"
    with _LOCK:
        cursor = (p["items"][0]["id"] - 1) if p["items"] else p["seq"]
    return {"ok": True, "cursor": cursor, "state": _state(p)}


def hear(q, body):
    """POST /api/pocket/hear {device, audio, mime} | {device, text, speaking?}
    -> {heard, action: sent|command|ignored, cmd?, say?, state}."""
    b, _, p, err = _req(body)
    if err:
        return err
    if b.get("text") is not None:
        text = str(b.get("text") or "")
    else:
        from . import stt
        try:
            res = stt.transcribe(q, {"audio": b.get("audio"), "mime": b.get("mime")})
        except Exception as e:
            res = {"error": str(e) or type(e).__name__}
        if not isinstance(res, dict) or res.get("error"):
            return {"heard": "", "action": "ignored", "error": (res.get("error") if isinstance(res, dict) else None) or "speech error",
                    "say": "Speech service is down.", "state": _state(p)}
        text = str(res.get("text") or "")
    text = text.strip()
    if not text:
        return {"heard": "", "action": "ignored", "state": _state(p)}
    prompt = voicecmd.forced_prompt(text)
    if prompt is None:
        live, active = _chats(p)
        rows = [{"title": _title(s), "project": s.pid, "touched": getattr(s, "touched", 0)} for s in live]
        c = voicecmd.parse(text, rows, bool(active is not None and getattr(active, "perms", None)))
        if c is not None and c["cmd"] == "deliver" and not (active is not None and active.pending):
            c = None                           # nothing queued: "deliver it" is an answer for the agent
        if c is not None:
            say = run(p, c["cmd"], c.get("arg"), bool(b.get("speaking")))
            return {"heard": text, "action": "command", "cmd": c["cmd"], "say": say, "state": _state(p)}
        prompt = text
    if not prompt:
        return {"heard": text, "action": "ignored", "state": _state(p)}
    err, queued = _send_prompt(p, prompt)
    if err:
        return {"heard": text, "action": "ignored", "error": err, "say": f"Couldn't send. {err.rstrip(' ;:,.')}.",
                "state": _state(p)}
    out = {"heard": text, "action": "sent", "state": _state(p)}
    if queued:
        out["say"] = queued
    return out


def next_items(q):
    """GET /api/pocket/next?device=&after=N&wait=25 -> {items, state}. Returns the moment an item above
    `after` exists, else after `wait` seconds (capped at 25)."""
    q = q or {}
    try:
        device = _device(q.get("device", [""])[0])
        after = int(q.get("after", ["0"])[0] or 0)
        wait = float(q.get("wait", [str(WAIT_MAX)])[0] or 0)
        if not math.isfinite(wait):
            raise ValueError("bad wait")
        wait = min(wait, WAIT_MAX)
    except ValueError as e:
        return {"error": str(e)}
    p = _pocket(device)
    if p is None or not p["on"]:
        return {"items": [], "state": _state(None)}
    s = A._SESSIONS.get(p["active"] or "")
    if s is not None:
        s.touched = time.time()           # the pocket is a view of its chat: keep it from being reaped
    deadline = time.monotonic() + max(0.0, wait)
    with _CHANGED:
        p["polled"], p["polling"] = clock(), p["polling"] + 1
        try:
            while True:
                items = [dict(it) for it in p["items"] if it["id"] > after]
                left = deadline - time.monotonic()
                if items or left <= 0 or not p["on"]:
                    break
                _CHANGED.wait(min(left, 1.0))
        finally:
            p["polling"] -= 1
            p["polled"] = clock()
    return {"items": items, "state": _state(p if p["on"] else None)}


def ack(q, body):
    """POST /api/pocket/ack {device, id} -> {ok}. The item is spoken; drop it."""
    b, _, p, err = _req(body, need_on=False)
    if err:
        return err
    try:
        raw = b.get("id")
        if isinstance(raw, bool):
            raise ValueError("id must be a number")
        iid = int(raw)
    except (TypeError, ValueError, OverflowError) as e:
        return {"error": str(e)}
    if p is None:
        return {"ok": False}
    with _LOCK:
        n = len(p["items"])
        p["items"] = [it for it in p["items"] if it["id"] != iid]
        return {"ok": len(p["items"]) < n}


def cmd(q, body):
    """POST /api/pocket/cmd {device, cmd, arg?, speaking?} -> {say, state}. Buttons and media keys."""
    b, _, p, err = _req(body)
    if err:
        return err
    c = str(b.get("cmd") or "")
    if c not in COMMANDS:
        return {"error": f"unknown command {c[:40]}", "state": _state(p)}
    say = run(p, c, b.get("arg"), bool(b.get("speaking")))
    return {"say": say, "state": _state(p if p["on"] else None)}


def stop(q, body):
    """POST /api/pocket/stop {device} -> {ok}. Pocket mode off; the queue goes with it."""
    _, device, _, err = _req(body, need_on=None)
    if err:
        return err
    with _LOCK:
        p = _POCKETS.pop(device, None)
        if p is not None:
            p["on"] = False
        _CHANGED.notify_all()
    return {"ok": True}


def state(q):
    """GET /api/pocket/state?device= -> state."""
    try:
        return _state(_pocket(_device(q.get("device", [""])[0])))
    except ValueError as e:
        return {"error": str(e)}


ROUTES = {"/api/pocket/start": start, "/api/pocket/hear": hear, "/api/pocket/next": next_items,
          "/api/pocket/ack": ack, "/api/pocket/cmd": cmd, "/api/pocket/stop": stop,
          "/api/pocket/state": state}
