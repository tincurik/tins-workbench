"""One conversation about a report, in its chat and in the agent pane ("i started talking to the agent in the agent pane as well as in that one but that
should be normal and they should be synced").

Which pane a message belongs to, in one line: a report's chat belongs to the pane that took its last message there (`took`, from annotate._reach), one pane at a time.

Which of his pane messages are about the report (`belongs`), my call, the owner overrules: a message naming the report (its path, its folder), or anything he types there within
WINDOW_S of his last message on the page. Pane messages do not extend the window by themselves, so talk about something else stops reaching the report. A message naming the
report does, because it says what the talk is about now. A pane that never took the chat of a report mirrors nothing of it: the report has one owner.

Pane to chat, here: `sent` before the send (his browser's words only, routes._send) and `heard` after it put his words in the chat thread, marked `from: "pane"`, with no wake
and nothing pending: the agent has them as its own prompt. `on_event` follows the turn and posts its last reply when the turn ends. Chat to pane: the page's wake and the agent's
`annotate.py reply` are already in the transcript, the pane draws them (transcript.js `_reportRows`).
"""
import json
import atomic
from pathlib import Path
import re
import threading
import time

from ._live import keep

WINDOW_S = 30 * 60
HELD_MAX = 20                   # reports one pane remembers
REPLY_MAX = 20000               # as `annotate.py reply`
PROMPT_HEAD = 300               # enough of a prompt to find it in the turn's text, whatever cut or joined it
SENDS_MAX = 10                  # his messages waiting for their turn, per pane
_LOCK = keep(globals(), "_LOCK", threading.Lock)


def _index():
    from . import annotate
    return annotate._dir() / "panes.index"          # not .json: every .json there is a page's store (annotate._pages)


def _read():
    try:
        got = json.loads(_index().read_text(encoding="utf-8"))
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(d):
    f = _index()
    f.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(f, json.dumps(d))


def took(key, rel):
    """This pane took his message on this report: it holds the report now, and no other pane does."""
    with _LOCK:
        d = _read()
        for k in list(d):
            if not isinstance(d[k], dict): del d[k]; continue
            d[k].pop(rel, None)
            if not d[k]: del d[k]
        held = d.setdefault(key, {})
        held[rel] = time.time()
        d[key] = dict(sorted(held.items(), key=lambda x: x[1])[-HELD_MAX:])
        _write(d)


def _names(words, rel):
    """Does this message name the report: its path, or the folder an index.html stands for, else the file's name?"""
    p = Path(rel)
    name = p.parent.name if p.stem == "index" else p.stem
    return any(n and re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", words, re.I) for n in (rel, name if len(name) >= 6 else ""))


def belongs(key, words):
    """The report this message of his, in this pane, is about, or None."""
    from . import annotate
    words = str(words or "")
    if not words.strip():
        return None
    with _LOCK:
        raw = _read().get(key)
        held = dict(raw) if isinstance(raw, dict) else {}
    named = [r for r in held if _names(words, r)]
    rel = max(named or held, key=held.get, default=None)
    if rel is None or (not named and time.time() - held[rel] >= WINDOW_S):
        return None
    try:
        p, rel, _ = annotate._page(rel)
    except (ValueError, OSError):
        return None
    if annotate._load(p).get("round_of"):       # an old report stays as it was
        return None
    if named:
        took(key, rel)
    return rel


def _turns():
    from . import annotate
    return annotate._dir() / "panes.turns"          # on disk: a saved core file restarts the server while the turn runs on


def _state(key):
    try: got = json.loads(_turns().read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError): got = None
    return ({"sends": got["sends"] if isinstance(got.get("sends"), list) else [],
             "turn": got["turn"] if isinstance(got.get("turn"), dict) else None}
            if isinstance(got, dict) else {"sends": [], "turn": None})


def _save(key, state):
    try:
        d = json.loads(_turns().read_text(encoding="utf-8"))
        d = d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        d = {}
    if state["sends"] or state["turn"]:
        d[key] = state
    else:
        d.pop(key, None)
    f = _turns()
    f.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(f, json.dumps(d))


def _head(prompt):
    return str(prompt)[:PROMPT_HEAD]


def sent(s, prompt, rel):
    """Before the send: his message may start its turn while the send still runs (session.quiet_sent does the same). `prompt` as the agent gets it."""
    with _LOCK:
        st = _state(s.key)
        st["sends"] = st["sends"][-SENDS_MAX:] + [[_head(prompt), rel, None]]
        _save(s.key, st)


def unsent(s, prompt):
    with _LOCK:
        st = _state(s.key)
        st["sends"] = [x for x in st["sends"] if x[0] != _head(prompt)]
        _save(s.key, st)


def heard(s, prompt, rel, words):
    """After the send: his words in the report's chat, no wake, nothing pending. Its thread goes where the turn's reply goes."""
    from . import annotate
    p, rel, _ = annotate._page(rel)
    with annotate._locked(p) as d:
        annotate._keep_seen(p, d)
        t = next((t for t in d["threads"] if t.get("chat") and t.get("kind") != "note" and not t.get("resolved")), None)
        if t is None:
            t = annotate.chat_thread()
            d["threads"].append(t)
        text = annotate._clip(words, "text").strip()
        t["messages"].append({"who": "tin", "text": text, "at": annotate._now(), "kind": "ask", "his": annotate._stamp(rel, t["id"], text), "from": "pane"})
        tid = t["id"]
    with _LOCK:
        st = _state(s.key)
        for x in st["sends"]:
            if x[0] == _head(prompt) and x[2] is None:
                x[2] = tid
        if st["turn"] and st["turn"]["prompt"] == _head(prompt):
            st["turn"]["tid"] = tid
        _save(s.key, st)


def on_event(s, ev):
    """Follow a turn his mirrored message started or joined; when it ends, its last reply goes to the report's chat. Called before session._heed, so `_turn_open` still says
    whether this user event opens a turn. Never raises: this is the pane's event path."""
    try:
        kind = ev.get("kind")
        if ev.get("parent") or kind not in ("user", "text", "result"):
            return
        with _LOCK:
            st = _state(s.key)
            if not st["sends"] and not st["turn"]:
                return
            done = None
            if kind == "user":
                text = str(ev.get("text") or "")
                hits = [x for x in st["sends"] if x[0] in text]
                if hits:
                    st["sends"] = [x for x in st["sends"] if x not in hits]
                    st["turn"] = {"prompt": hits[-1][0], "rel": hits[-1][1], "tid": hits[-1][2], "text": ""}
                elif not getattr(s, "_turn_open", False):
                    st["turn"] = None           # a new turn of something else: one that died with no result has no answer coming
            elif st["turn"] and kind == "text":
                said = str(ev.get("text") or "").strip()
                if not said or said == "[quiet]":
                    return
                st["turn"]["text"] = said[:REPLY_MAX]
            elif st["turn"] and not ev.get("ephemeral"):
                done, st["turn"] = st["turn"], None
            else:
                return
            _save(s.key, st)
        if done and done["text"]:
            answered(done["rel"], done["tid"], done["text"])
    except Exception as e:      # noqa: BLE001 - a report's chat left behind must not touch the pane
        print(f"[report_sync] {e}")


def answered(rel, tid, text):
    from . import annotate
    p, rel, _ = annotate._page(rel)
    with annotate._locked(p) as d:
        t = next((t for t in d["threads"] if t.get("id") == tid), None)
        if t is None:
            t = next((t for t in d["threads"] if t.get("chat") and t.get("kind") != "note" and not t.get("resolved")), None)
        if t is None:
            return
        text = text[:REPLY_MAX]
        if any(m.get("who") == "agent" and m.get("text") == text for m in t["messages"][-3:]):     # the turn also answered with `annotate.py reply`
            return
        t["messages"].append({"who": "agent", "text": text, "at": annotate._now(), "from": "pane"})
        t["unread"] = True
