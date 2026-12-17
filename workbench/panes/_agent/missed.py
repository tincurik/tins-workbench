"""Tracks `@user` / `QUESTION FOR USER` replies that the owner went past without reacting (`Ledger`, fed by `replyline.Tracker`).

A message becomes missed once the owner sends another message >= GRACE_S later without answering it (reply tag, card click,
ledger verdict, or manual tick in `missed.json`); entries older than HORIZON_S drop out of the count.
"""
import json
import re
import threading

from .._live import keep
from .mention import mentions_owner

GRACE_S = 10 * 60             # my call, from the 11-11 replay of the front chat: at 5 min two messages flashed that he answered 7 and 8 min later; 10 removes them, 20 and 30 change nothing more
HORIZON_S = 3 * 24 * 3600     # my call: the sketch's real case was 34 h; older than 3 days is not something he missed
KEEP = 60                     # entries held per pane
FULL_MAX = 6000               # the part of a message kept for matching a task's name
HEAD_MAX = 160
NOTICES_MAX = 4096           # ledger notice ids remembered per pane
_QUIET = re.compile(r"^\s*\[quiet\b|^\s*No response requested\.?\s*$|^\s*API Error\b|^\s*Prompt is too long\b|^\s*You've hit your\b", re.I)
_STATUS = re.compile(r"^\s*(?:\*\*)?Status\b(?:\*\*)?\s*[:\u2014-]", re.I)   # a status line mentions him, it does not wait on him
_GIST = re.compile(r"\*\*Gist:\*\*\s*(.+)")
_CLICK = re.compile(r'^\s*The owner clicked ".*?" on your question: "(.+)"[ \t]*$', re.M)   # the question runs to the last quote of its line: it may hold quotes of its own
_VERDICT = re.compile(r"\*\*(?:Signed off by the owner|Failed by the owner|Dropped by the owner|Later, the owner says):\*\*\s*\[([^\]\n]+)\]")
from .mention import OWNER                                                    # noqa: E402  OWNER_KEY, USER or the host config owner
_MARK = re.compile(rf"^[ \t>*_-]*QUESTION FOR (?:{OWNER})\s*:\s*(\S.*)$", re.I | re.M)
_SLASH = re.compile(r"^/\w+\s*$")
_WS = re.compile(r"\s+")
LEDGER_ID = "signoff:"
_KEY = re.compile(r"^signoff:([^:]+):")      # signoff._notice: signoff:<worker key>:<time>


def _path(link):
    """A link without its host: what a message of the agent and a task's record both hold the same way."""
    link = re.sub(r"^https?://[^/\s]+", "", str(link or "").strip())
    return link if link.startswith("/") and len(link) >= 8 else ""


def task_links(key):
    """The pages a task's record names for its work (the test copy, the report): the agent's message about the task links to them, in words that are not the task's name."""
    try:
        from .. import agent as A
        d = (A._children().get(key) or {}).get("delegate") or {}
    except Exception:                                  # noqa: BLE001 - no record (a pane outside the server): the name is what is left
        return []
    out = [d.get("ready_link"), d.get("ready_copy"), *(d.get("ready_links") or ()), *(d.get("ready_pages") or ())]
    return [p for p in dict.fromkeys(_path(x) for x in out if isinstance(x, str)) if p]


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _norm(s):
    return _WS.sub(" ", re.sub(r"[^\w]+", " ", str(s).lower())).strip()


def _asks(text):
    """The questions a reply puts on cards: the words after each QUESTION FOR USER marker, up to its RECOMMEND/DEFAULT."""
    out = []
    for m in _MARK.finditer(text):
        q = re.split(r"[\s;,.]*\b(?:RECOMMEND(?:S|ED)?|DEFAULT)\s*:", m.group(1), maxsplit=1, flags=re.I)[0]
        q = re.sub(r"\s*\[[^\[\]|]+(?:\|[^\[\]|]+)+\]\s*[?.]?\s*$", "", q).strip()
        if q:
            out.append(q)
    return out


def counts(text):
    """Does this reply wait on him? (@user outside code, or a marked question)."""
    text = str(text or "")
    if not text.strip() or _QUIET.match(text) or _STATUS.match(text):
        return False
    return mentions_owner(text) or bool(_asks(text))


def head(text):
    """The line the list shows: the Gist when the reply has one, else its first words with the @user and markdown off."""
    text = str(text or "")
    g = _GIST.findall(text)
    line = g[-1] if g else next((ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith(("```", "#", "|", "---"))), "")
    line = re.sub(r"(?<![\w@])@user\b[:,]?", "", line, flags=re.I)
    line = re.sub(r"[*_`>]+", "", line)
    line = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)
    line = _WS.sub(" ", line).strip(" -:")
    if not line:
        qs = _asks(text)
        line = qs[0] if qs else text.strip()[:HEAD_MAX]
    return line[:HEAD_MAX]


class Ledger:
    def __init__(self):
        self.open = {}            # row -> {"id", "t", "text", "full", "asks"}, oldest first
        self.hidden = {}          # row -> when: ticked by hand (the store), whichever order the tick and the message arrive in
        self.notices = {}         # ledger notices already read (a dict for its order: the oldest go at NOTICES_MAX)
        self.loaded = False       # the store's ticks are in `hidden`

    # the agent's reply
    def said(self, ev):
        if ev.get("parent") or ev.get("model") == "<synthetic>":
            return
        row, text = ev.get("row"), str(ev.get("text") or "")
        if not row or row in self.open or row in self.hidden or not counts(text):
            return
        self.open[row] = {"id": row, "t": ev.get("t"), "text": head(text), "full": _norm(text)[:FULL_MAX], "raw": text[:FULL_MAX], "asks": [_norm(q) for q in _asks(text)], "read": False, "past": False}
        while len(self.open) > KEEP:
            self.open.pop(next(iter(self.open)))

    # a message of his
    def his(self, ev):
        text = str(ev.get("shown") or ev.get("text") or "").strip()
        if _SLASH.match(text):
            return
        now = ev.get("t")
        click = _CLICK.match(str(ev.get("text") or ""))
        if click:                                              # a card: the message that asked it, once every card of it is answered
            q = _norm(click.group(1))
            self._went_past(now)
            for row in [r for r, e in self.open.items() if q and q in e["asks"]]:
                e = self.open[row]
                e["asks"].remove(q)
                if not e["asks"]:
                    self.open.pop(row, None)
                else:                                          # one of two answered: it stays open for the other card, and no free message of his closes it; it is missed by the same grace as the rest
                    e["read"] = True
            return
        tags = ev.get("reply_to") or []
        if tags:                                               # a reply: that message and nothing else
            for tag in tags:
                row = self._find(tag)
                if row:
                    self.open.pop(row, None)
        else:                                                  # his next message: the newest, unless he already answered one of its cards (then his words are about something else)
            for row in reversed(list(self.open)):
                if not self.open[row]["read"]:
                    self.open.pop(row)
                    break
        self._went_past(now)

    def _went_past(self, now):
        """A message of his at `now`: what is still open and is older than GRACE_S has been gone past (a message with one card answered gets no shorter grace: he is on it). A time missing on either side counts it (the old rule)."""
        for e in self.open.values():
            if not e["past"] and not (_num(now) and _num(e["t"]) and now - e["t"] < GRACE_S):
                e["past"] = True

    def _find(self, tag):
        if not isinstance(tag, dict):
            return None
        row = str(tag.get("row") or "")
        if row in self.open:
            return row
        words = _norm(tag.get("text") or "")[:80]
        if len(words.split()) >= 3:                            # no row (a message that never had one): his quoted words, newest copy
            for r in reversed(list(self.open)):
                if words in self.open[r]["full"]:
                    return r
        return None

    # the ledger
    def notice(self, ev):
        cid = str(ev.get("child_event_id") or "")
        if not cid.startswith(LEDGER_ID) or cid in self.notices:
            return []
        self.notices[cid] = True
        while len(self.notices) > NOTICES_MAX:
            self.notices.pop(next(iter(self.notices)))
        m = _VERDICT.search(str(ev.get("text") or ""))
        name = _norm(m.group(1)) if m else ""
        if not m:
            return []
        k = _KEY.match(cid)
        key = k.group(1) if k else ""
        links = [re.compile(re.escape(p) + r"(?![\w-])") for p in task_links(key)] if key else []
        when = ev.get("t")

        def names(e):                                      # the task's pages, its worker's key, or (a message that says it in plain words) its name
            return any(r.search(e["raw"]) for r in links) or (key and key in e["raw"]) or (len(name) >= 4 and name in e["full"])
        gone = [r for r, e in self.open.items() if names(e) and (not _num(when) or not _num(e["t"]) or e["t"] <= when)]   # a report written after the verdict is a new one
        for r in gone:
            self.open.pop(r, None)
        return gone

    def tick(self, row, now):
        self.hidden[row] = now
        while len(self.hidden) > KEEP_HIDDEN:
            self.hidden.pop(next(iter(self.hidden)))
        return self.open.pop(row, None) is not None

    def waiting(self, now):
        """Every open message inside the horizon, oldest first: what waits on him, gone past or not."""
        return [e for e in self.open.values() if e["id"] not in self.hidden and not (_num(e["t"]) and now - e["t"] > HORIZON_S)]

    def view(self, now):
        """The missed ones, oldest first: the open messages he has gone past."""
        return [{"id": e["id"], "t": e["t"], "text": e["text"]} for e in self.waiting(now) if e["past"]]


# What the transcript cannot say: ticks, per pane. A ledger verdict is in the session's own log, which a restored pane reads again.
_LOCK = keep(globals(), "_LOCK", threading.Lock)
KEEP_HIDDEN = 200


def _file(state_dir):
    return state_dir / "missed.json"


def _read_store(state_dir):
    try:
        d = json.loads(_file(state_dir).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def stored(state_dir, key):
    entry = _read_store(state_dir).get(key)
    h = entry.get("hidden") if isinstance(entry, dict) else None
    return dict(h) if isinstance(h, dict) else {}


def store(state_dir, key, hidden):
    import atomic
    with _LOCK:
        d = _read_store(state_dir)
        d[key] = {"hidden": dict(sorted(hidden.items(), key=lambda kv: kv[1] if _num(kv[1]) else 0)[-KEEP_HIDDEN:])}
        state_dir.mkdir(parents=True, exist_ok=True)
        atomic.write_bytes(_file(state_dir), json.dumps(d, separators=(",", ":")).encode("utf-8"))
