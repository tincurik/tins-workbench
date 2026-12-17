"""Pairs replies to the owner's messages via explicit `[re: ...]` tags or transcript causality (user turn, worker wake, bg task).

Also handles the owner's reply tags (`his_tag` / `take_his` / `his_event`). `Tracker` consumes events in order (from `scan`
or live `Session._put`) and stamps top-level text events with `reply`:
    {"row": his row id or None, "late": bool, "sent": reply ts, "text": his words, "at": quote offset, "t": his ts, "more": int}
(`text`, `at`, `t`, `more` only on late replies; early replies carry `row`, `late`, `sent`).
"""
import collections
import copy
import json
import os
import re
import threading

import sender
from .._live import keep
from .mention import CODE_RE, mentions_owner
from . import missed

WORDS_MAX = 400          # his words in a stamp: the line clamps to one row, an opened quote can hold a few
SEND_MAX = 2             # a turn that sends to more workers than this is telling everyone a rule, not asking one for more
QUOTE_WORDS = 6          # a run this long of his words in a brief is a quote of that message
SCANS_MAX = 12           # transcripts kept scanned; each holds a stamp per reply
WORDS_MIN = 3            # "continue", "okay perfect": above a reply they say nothing
WORDS_MANY = 3           # a rule's line: this many of his words in the reply's first line or Gist, `_sure`
WORDS_SHARED = 2         # or this many if they are a third of what he said; and this many of them rare:
WORD_RARE = 3            # in at most this many of his messages so far
TAG_WORDS = 3            # a tag shorter than this fits too much, unless it is his whole message
TAG_CHARS = 120
_TAG = re.compile(r"^[ \t]*\[re:[ \t]*([^\]\n]{1,%d})\][ \t]*\n*" % TAG_CHARS, re.I | re.M)
_TAG_OPEN = re.compile(r"(?:^|(?<=\n))[ \t]*\[(?:r(?:e(?::[^\]\n]{0,%d})?)?)?\Z" % TAG_CHARS, re.I)   # the end of a live text that may yet be a tag
_QUIET = re.compile(r"^\s*\[quiet\b|^\s*No response requested\.?\s*$|^\s*API Error\b|^\s*Prompt is too long\b|^\s*You've hit your\b", re.I)
HIS_WORDS_MAX = 160      # the agent's words in his reply's tag: the line clamps to one row
_HIS_TAG = re.compile(r'(?:^|(?<=\n\n))[ \t]*\[reply to your message: "([^\n]{1,%d}?)"(?: row=([\w-]{1,64}))?(?: t=(\d{1,12}))?(?: question=([0-9a-f]{6,32})[^\]\n]*)?\][ \t]*(?:\n+|\Z)' % (HIS_WORDS_MAX + 2))
ON_CARD = "his reply in words to that question. It answers that question and nothing else: it signs off no task and opens no vault read or approval."   # no ] or line break: it rides inside the tag
_MACHINE = ("agent", "server", "cli")
FED = ("user", "notice", "text", "tool", "tool_result", "patch")   # the kinds a Tracker reads

_NAME = r'"([^"\n]+)"'
_WORKER_LINE = re.compile(r'^Worker ' + _NAME + r' (?:stopped|hit a usage limit|has shown no progress|died)', re.M)
_ABOUT = re.compile(r'^(?:The loop cannot settle |The blind review of |Blind review of )?' + _NAME)   # a wake that names its worker in other words
_WAKE_KEY = re.compile(r'· key (wb-[0-9a-z]+)')
_COMPLETION = re.compile(r'^\s*\[Completion [^\]\n]*\]\s*')
_PART = re.compile(r"\n+|(?<=[.?!])\s+|\s+(?=(?:btw|also|anyway|oh and|and also)\b)", re.I)   # where one thing he asks ends and the next starts
_TASK_ID = re.compile(r'<tool-use-id>([^<\s]+)</tool-use-id>')
_TASK = re.compile(r'<task-notification>|^\s*\[SYSTEM NOTIFICATION')
_DELEGATE = re.compile(r'delegate\.py\b[^\n;|&]*?\s(start|send|pickup|unpark)\b')
_FLAG_NAME = re.compile(r'--name[ =](?:"([^"\n]+)"|\'([^\'\n]+)\'|(\S+))')
_RESULT = re.compile(r'"worker":\s*"(wb-[0-9a-z]+)",\s*"name":\s*"([^"\n]+)"')
_JSON_NAME = re.compile(r'"name"\s*:\s*"([^"\n]+)"')
_SEND_TO = re.compile(r'delegate\.py\b[^\n;|&]*?\s(?:send|pickup)\s+(?:--\S+\s+(?:"[^"]*"\s+)?)*"?(wb-[0-9a-z]+|[^\s"\']+)')
_REVIEW_OF = re.compile(r'^(?:blind )?review\d*:? ', re.I)
_PATH = re.compile(r'[\w./~-]+\.(?:md|txt|json)\b')
_SLASH = re.compile(r"^/\w+\s*$")
_HIS_WORDS = re.compile(r"The owner'?s words[^\n]*\n([\s\S]*?)(?=\n#+ |\Z)")
_GIST = re.compile(r"\*\*Gist:\*\*\s*(.+)")
_URL = re.compile(r"https?://[^\s)]+")
_COMMON = frozenset("agent agents pane page review study report reports fix new old the and run workers worker work site tool".split())
_BG_TOOLS = ("Bash", "Agent", "Task", "Monitor")
# Word starts too common in this chat to link a reply to a message: the commonest in 3 470 real replies, topic words (radar, qwen,
# phone, paper) kept out so they can link, and his own filler.
_STOP = frozenset("""the and gist that for with worke you now your one from check are its only about still what can has every not this
which test start nothi each first run was when agent after all but runni real new befor then them two quiet back own they alrea out
again same page repor live also fix off runs have chang code read both minut file work commi build becau pane there since would into
right tin more open next api get once other will time tests done say per finis min yes throu how gets never wheth list plus witho
those until last switc their any use pass inste than yet today were limit shows numbe too most compa left answe anyth like count
doesn resul where fixed serve measu job stays just files small shoul estim cost don full passe watch three isn goes http could why
old needs over while itsel data rule works under readi sent close analy call comes queue keep thing had built cut top our found
block cover need here windo sessi come task secon point turn revie show confi waiti hour click wrong panes defau reads rel write set
tell 2026 recor does step says part way stay copy didn actua costs week far went stop been got conte exact sourc repla brief inclu
stopp free send day short text link added used exist messa reset these want maybe make look think reall good know going gonna lets
some much very even dont youre okay yeah pleas see also some shit fuck idk lol hmm sure yea conti perfe great fine nice cool somet him his""".split())


def _strip_tags(pat, text, extract):
    code = [m.span() for m in CODE_RE.finditer(text)]
    tags = []

    def take(m):
        if any(a <= m.start() < b for a, b in code):
            return m.group(0)
        tags.append(extract(m))
        return ""
    return tags, pat.sub(take, text)


def take_tag(text):
    """A finished reply's tags and the words he sees: (["his first words"], rest), outside code."""
    text = str(text or "")
    if "[" not in text:
        return [], text
    tags, rest = _strip_tags(_TAG, text, lambda m: m.group(1).strip())
    return (tags, rest.lstrip() if tags else text)


def shown(live):
    """A reply still arriving, as he may see it: no tag, and nothing that may yet become one. Only ever grows, as the live transport needs."""
    live = str(live or "")
    if "[" not in live:
        return live
    rest = take_tag(live)[1]
    return rest[:m.start()] if (m := _TAG_OPEN.search(rest)) else rest


def his_tag(reply_to, prompt):
    """His message as the agent gets it: the words of what he replies to, then his own. Nothing that names no words is a reply."""
    r = reply_to if isinstance(reply_to, dict) else {}
    words = " ".join(str(r.get("text") or "").split())[:HIS_WORDS_MAX]
    if not words:
        return prompt
    row, t = str(r.get("row") or ""), r.get("t")
    tag = f'[reply to your message: "{words}"'
    if re.fullmatch(r"[\w-]{1,64}", row):
        tag += f" row={row}"
    if isinstance(t, (int, float)) and not isinstance(t, bool) and 0 < t < 1e12:
        tag += f" t={int(t)}"
    card = str(r.get("question") or "")
    if re.fullmatch(r"[0-9a-f]{6,32}", card):
        tag += f" question={card}: {ON_CARD}"
    return tag + "]\n" + str(prompt or "")


def take_his(text):
    """His tags and his words: ([{"row", "text", "t"}], rest), outside code."""
    text = sender.take(text)[1]                          # strip sender header (sender.py)
    if "[reply to your message" not in text:
        return [], text
    tags, rest = _strip_tags(_HIS_TAG, text, lambda m: {
        "row": m.group(2), "text": m.group(1), "t": int(m.group(3)) if m.group(3) else None,
        **({"question": m.group(4)} if m.group(4) else {})})
    return (tags, rest.strip()) if tags else ([], text)


def his_event(ev, when=None):
    """A message of his on its way to the page: the tag off its text, the line's facts on `reply_to`. `when` he sent it: a resumed pane stamps a replayed event with the resume."""
    ev = sender.event(ev)                                # who sent it and from where: the header lifted onto `who` (sender.py)
    tags, rest = take_his(ev.get("text"))
    if not tags:
        return ev
    out = dict(ev, text=rest, reply_to=[dict(t, sent=when) for t in tags])
    if out.get("shown"):
        out["shown"] = take_his(out["shown"])[1]
    return out


def _norm(s):
    return " " + re.sub(r"[\W_]+", " ", str(s).lower()).strip() + " "


def is_machine(ev):
    """A user or notice event no person typed: the same line the page draws (transcript.js `_autoOf`)."""
    by = ev.get("by")
    if ev.get("unseen") or by in _MACHINE:
        return True
    t = str(ev.get("text") or "")
    if by in ("tin", "relay"):                    # a turn that joined his words to a wake carries them in `shown`
        return bool(_COMPLETION.match(t)) and not ev.get("shown")
    return bool(_COMPLETION.match(t) or _TASK.search(t[:400]) or ev.get("completion_id"))


def _words(text):
    return {w[:5] for w in _norm(text).split() if len(w) >= 3 and not w.isdigit() and w[:5] not in _STOP}


def _head(text):
    """What a reply is about: its first line and its Gist, without link addresses ("html", "index", "paper1" say nothing)."""
    return _URL.sub(" ", text.strip().split("\n", 1)[0] + " " + " ".join(_GIST.findall(text)))


def _part(text, said):
    """Where the part of his message that holds the most of the reply's words starts: 0 unless a later part holds more than the first."""
    starts = [0] + [m.end() for m in _PART.finditer(text)]
    best, at = 0, 0
    for s, e in zip(starts, starts[1:] + [len(text)]):
        n = len(_words(text[s:e]) & said)
        if n > best:
            best, at = n, s
    return at if len(text[:at].split()) >= WORDS_MIN else 0   # "1. yes and": what stands before is no part of its own


class Tracker:
    """The chat so far, as far as pairing needs it. Holds no text but his messages' first words."""

    def __init__(self):
        self.count = self.next_id = 0
        self.msgs, self.workers, self.tools, self.by_i, self.sent, self.briefs = {}, {}, {}, {}, {}, {}
        self.turn, self.cand, self.seen = [], [], set()
        self.turn_started = self.mine = self.tagged = False
        self.used = collections.Counter()
        self.missed = missed.Ledger()

    def _close_turn(self):
        """One or two workers sent more work: their next report answers this. A send to many is a rule he gave everyone, whose reports still answer what started them."""
        if len(self.sent) <= SEND_MAX:
            self.workers.update(self.sent)
        self.sent = {}

    # his message
    def _his(self, ev):
        self._close_turn()
        self.count += 1
        if _SLASH.match(str(ev.get("shown") or ev.get("text") or "")):   # a command, not a message anything answers
            self.turn, self.cand, self.mine = [], [], False
            self.turn_started = False
            return
        self.next_id += 1
        i = self.next_id
        self.msgs[i] = {"pos": self.count, "text": str(ev.get("shown") or ev.get("text") or "").strip()[:WORDS_MAX],
                        "t": ev.get("t"), "row": ev.get("row")}
        self.msgs[i]["words"] = _words(self.msgs[i]["text"])
        self.used.update(self.msgs[i]["words"])
        if ev.get("i") is not None:
            self.by_i[ev["i"]] = i
        self.cand = []
        self.turn = [i]
        self.turn_started = False
        self.tagged = False
        self.mine = True

    def _wake(self, text):
        """A machine's message opens a turn: it answers what started the thing that woke it."""
        self._close_turn()
        body = _COMPLETION.sub("", text, count=1)
        cand = []
        if _TASK.search(text[:400]):
            for tid in _TASK_ID.findall(text):
                cand.append(("", self.tools.get(tid, [])))
        else:
            keys = _WAKE_KEY.findall(body)
            for n, name in enumerate(_WORKER_LINE.findall(body)):
                cand.append((name, self._origin(name, keys[n] if n < len(keys) else None)))
            if not cand:
                m = _ABOUT.match(body)
                if m:
                    cand.append((m.group(1), self._origin(m.group(1), None)))
        self.cand = [c for c in cand if c[1]]
        self.turn = []
        self.turn_started = False
        self.tagged = False
        self.mine = False

    def _origin(self, name, key):
        hit = self.workers.get(key) if key else None
        if hit is None:
            hit = self.workers.get(name)
        if hit is None:                               # the loop's own review of a worker it started
            hit = self.workers.get(_REVIEW_OF.sub("", name))
        return hit or []

    def _pick(self, text):
        """Of the workers that woke this turn, the ones this reply names; a wake of one needs no naming."""
        if len(self.cand) == 1:
            return self.cand[0][1]
        gist = _GIST.findall(text)                    # the line the reply is about: a name in passing says nothing
        low = _norm(gist[-1] if gist else text)
        names = [_norm(_REVIEW_OF.sub("", c[0])).split() for c in self.cand]
        out = []
        for c, w in zip(self.cand, names):
            rare = [x for x in w if len(x) >= 3 and x not in _COMMON and not any(x in o for o in names if o is not w)]
            if w and (" " + " ".join(w) + " " in low or any(" " + x + " " in low for x in rare)):
                out += c[1][:1]
        return out

    # who started what
    def _quoted(self, text):
        """His messages this text quotes (a brief must carry his words, brief_schema.py), first quoted first. Any run of QUOTE_WORDS words, or a whole shorter message."""
        words = _norm(text).split()
        if len(words) < 3:
            return []
        joined = " " + " ".join(words) + " "
        hits = []
        for i, m in self.msgs.items():
            w = m.setdefault("w", _norm(m["text"]).split())
            if len(w) < 3:
                continue
            at = joined.find(" " + " ".join(w[:QUOTE_WORDS]) + " ")
            k = 1
            while at < 0 and k + QUOTE_WORDS <= len(w):
                at = joined.find(" " + " ".join(w[k:k + QUOTE_WORDS]) + " ")
                k += 1
            if at >= 0:
                hits.append((at, i))
        return [i for _, i in sorted(hits)]

    def _own_first(self, q):
        """What a brief quotes, the turn's own message first: a worker started on it answers it, even if the brief carries older words too."""
        own = [i for i in self.turn if i in q]
        return own + [i for i in q if i not in own]

    def _tool(self, ev):
        name, inp, tid = ev.get("name"), str(ev.get("input") or ""), ev.get("id")
        inp = inp.replace("\\n", "\n").replace('\\"', '"')    # a scan's input is JSON, a live one may be plain
        if tid and name in _BG_TOOLS and "run_in_background" in inp:
            self.tools[tid] = list(self.turn)
        words = _HIS_WORDS.search(inp) if "The owner" in inp else None                # a brief: only the section with his ask, not the standing rules under Constraints
        q = self._own_first(self._quoted(words.group(1))) if words else None
        if words and (name == "Write" or "<<" in inp):
            for path in _PATH.findall(inp):
                self.briefs[path] = q
        if q and (name == "Write" or "<<" in inp):
            for n in _JSON_NAME.findall(inp):         # a batch file names its workers
                self.workers.setdefault(n, q)
        if "delegate.py" not in inp:
            return
        for m in _DELEGATE.finditer(inp):
            if m.group(1) in ("start", "unpark"):
                origin = q if q is not None else next((self.briefs[p] for p in _PATH.findall(inp) if p in self.briefs), None)
                if origin is None:                    # no brief to read: all we know is the turn it ran in
                    origin = list(self.turn)
                for g in _FLAG_NAME.findall(inp):
                    self.workers[next(x for x in g if x)] = origin
                if "--batch" in inp:
                    for n in _JSON_NAME.findall(inp):
                        self.workers.setdefault(n, origin)
            elif self.mine:
                own = [i for i in self.turn if i in self._quoted(inp)]
                if own:                               # he asked for more and the send carries his words
                    for who in _SEND_TO.findall(inp):
                        self.sent[who] = own

    def _result(self, ev):
        text = str(ev.get("text") or "")
        if '"worker"' not in text:
            return
        for key, name in _RESULT.findall(text):
            if name in self.workers:
                self.workers[key] = self.workers[name]
            else:                                     # started with no --name we could read
                self.workers[key] = self.workers[name] = list(self.turn)

    # a reply
    def _sure(self, his_words, about):
        """A rule's line: what the reply is about says three of his words, or two that are a third of what he said ("and where is dark mode its late"), and two of them are rare."""
        hit = his_words & about
        return (len(hit) >= WORDS_MANY or (len(hit) >= WORDS_SHARED and len(hit) * 3 >= len(his_words))) \
            and sum(self.used[w] <= WORD_RARE for w in hit) >= WORDS_SHARED

    def _fits(self, tags):
        """The message each tag's words fit, when they fit exactly one. The newest copy of a message he sent twice."""
        out = []
        for tag in tags:
            w = _norm(tag).split()
            hits = [i for i, m in self.msgs.items() if " " + " ".join(w) + " " in _norm(m["text"])] if w else []
            if len(w) < TAG_WORDS:
                hits = [i for i in hits if _norm(self.msgs[i]["text"]).split() == w]
            if len({_norm(self.msgs[i]["text"]) for i in hits}) == 1 and hits[-1] not in out:
                out.append(hits[-1])
        return out

    def _reply(self, ev):
        text = str(ev.get("text") or "")
        fit = self._fits(ev["re"]) if ev.get("re") else None
        if fit:
            self.turn, self.cand, self.tagged = fit, [], True
        if not text.strip():                          # a block that was only the tag: nothing on screen, the turn's next text carries it
            return None
        if _QUIET.match(text):
            return None
        if not self.turn_started:
            self.turn_started = True
            self.count += 1
        if self.cand:
            hit = self._pick(text)
            if hit:
                self.turn = list(dict.fromkeys(hit))
        if not self.turn:
            return None
        turn = [i for i in self.turn if i in self.msgs]
        if not turn:
            return None
        late = [i for i in turn if self.count - 1 - self.msgs[i]["pos"] > 0]
        if not late:
            return {"row": self.msgs[turn[0]].get("row"), "late": False, "sent": ev.get("t")}
        said = _words(text)
        about = _words(_head(text))
        to_him = mentions_owner(text)                   # a note mid-work ("Committing the fixes now") is on the topic and answers nothing
        late = [i for i in late if len(_norm(self.msgs[i]["text"]).split()) >= WORDS_MIN
                and (self.tagged or (to_him and self._sure(self.msgs[i]["words"], about)))]
        if not late:
            return None
        m = self.msgs[late[0]]
        return {"row": m.get("row"), "late": True, "sent": ev.get("t"), "text": m["text"], "at": _part(m["text"], said), "t": m["t"], "more": len(late) - 1}

    def feed(self, ev):
        """One event, in order. Returns the stamp for a reply, else None."""
        if not isinstance(ev, dict):
            return None
        kind = ev.get("kind")
        if ev.get("parent"):
            if kind == "text" and ev.get("child_event_id"):   # a ledger verdict of his, told to this pane (signoff._notice)
                self.missed.notice(ev)
            return None
        row = ev.get("row")
        if kind == "patch":
            i = self.by_i.pop(ev.get("target"), None)
            if i and row and i in self.msgs:
                self.msgs[i]["row"] = row
                self.seen.add(row)
            return None
        if kind in ("user", "notice"):
            if row and row in self.seen:
                return None
            # A wake's receipt (a notice with `completion_id`) lands when the mail does, maybe mid-turn: only the prompt opens a turn (`wake`).
            if ev.get("completion_id"):
                return None
            if row:
                self.seen.add(row)
            if not is_machine(ev):
                if kind == "user":
                    self._his(ev)
                    self.missed.his(ev)
            elif kind == "user" or _TASK.search(str(ev.get("text") or "")[:400]):
                self._wake(str(ev.get("text") or ""))
            return None
        if kind == "tool":
            self._tool(ev)
        elif kind == "tool_result":
            self._result(ev)
        elif kind == "text":
            if row:
                if row in self.seen:                  # a pane back after a restart: the scan read it already
                    return None
                self.seen.add(row)
            self.missed.said(ev)
            return self._reply(ev)
        return None


def _light(o, off, cwd, A):
    """A transcript line as the events the tracker reads. A user line through the pane's own reader, so a message means here what it
    means on screen; an assistant line by hand, because the pane's reader takes each Edit's diff off the disk."""
    t = o.get("type")
    if t == "user":
        return A._line_events(o, off, cwd, {})[0]
    if t != "assistant" or o.get("isSidechain") or o.get("parent_tool_use_id"):
        return []
    out = []
    m = o.get("message")
    if not isinstance(m, dict):
        return out
    for b in m.get("content") or []:
        if not isinstance(b, dict):
            continue
        k = b.get("type")
        if k == "text" and isinstance(b.get("text"), str) and b["text"].strip():
            tags, said = take_tag(b["text"])
            out.append({"kind": "text", "text": said, "re": tags, "row": o.get("uuid"), "t": A._when(o)})
        elif k == "tool_use":
            out.append({"kind": "tool", "id": b.get("id"), "name": b.get("name"), "input": json.dumps(b.get("input") or {}, ensure_ascii=False)})
    return out


class Scan:
    """A transcript read to its end once, then from where the last reading stopped."""

    def __init__(self, path, cwd):
        self.path, self.cwd, self.at = path, cwd, 0
        self.tracker = Tracker()
        self.stamps = {}
        self.lock = threading.Lock()

    def advance(self, A):
        with self.lock:
            try:
                with open(self.path, "rb") as f:
                    if os.fstat(f.fileno()).st_size < self.at:     # cut or rewritten in place: read it again from its start
                        self.at, self.tracker, self.stamps = 0, Tracker(), {}
                    f.seek(self.at)
                    for raw in f:
                        if not raw.endswith(b"\n"):      # a half-written last line waits
                            break
                        off, self.at = self.at, self.at + len(raw)
                        try:
                            o = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(o, dict):
                            continue
                        for ev in _light(o, off, self.cwd, A):
                            st = self.tracker.feed(ev)
                            if st and ev.get("row"):
                                self.stamps[ev["row"]] = st
            except OSError:
                pass
        return self


_SCANS = keep(globals(), "_SCANS", dict)
_SCANS_LOCK = keep(globals(), "_SCANS_LOCK", threading.Lock)


def scan(path, cwd, A):
    with _SCANS_LOCK:
        key = str(path)
        s = _SCANS.pop(key, None) or Scan(path, cwd)
        _SCANS[key] = s                               # newest last
        while len(_SCANS) > SCANS_MAX:
            _SCANS.pop(next(iter(_SCANS)))
    return s.advance(A)


# The session's side: every call here is a chat feature, so a fault loses the line and never the event.
def fill(session, A):
    """A pane restored from its log, or a resumed one: stamp what it holds from the transcript, and go on live from where the transcript ends."""
    tracker = None
    try:
        from .. import providers
        path = A.transcript_path(session.cwd, session.sid) if session.sid and providers.get_adapter(getattr(session, "provider", "anthropic")).caps.supports_replay_page else None
        if path is None:
            return Tracker()
        got = scan(path, session.cwd, A)
        with got.lock:
            tracker = copy.deepcopy(got.tracker)
            stamps = dict(got.stamps)
        with session.lock:
            for ev in session.events:
                if ev.get("kind") == "text" and "reply" not in ev and ev.get("row") in stamps:
                    ev["reply"] = stamps[ev["row"]]
    except Exception:                                 # noqa: BLE001
        pass
    return tracker or Tracker()


def mark(tracker, ev):
    """Stamp an event going to the feed. Events a replayed page brought are stamped by `stamp_page`, not counted again."""
    try:
        if ev.get("replayed") or tracker is None:
            return
        st = tracker.feed(ev)
        if st:
            ev["reply"] = st
    except Exception:                                 # noqa: BLE001
        pass


def stamp_page(events, path, cwd, A):
    """A page of a transcript (`replay_page`)."""
    try:
        got = scan(path, cwd, A)
        with got.lock:
            stamps = dict(got.stamps)
        for ev in events:
            if ev.get("kind") == "text" and ev.get("row") in stamps:
                ev["reply"] = stamps[ev["row"]]
    except Exception:                                 # noqa: BLE001
        pass
    return events
