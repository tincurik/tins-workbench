"""Voice commands for pocket mode — which spoken lines run on the server instead of going to the agent.

Pure: no imports from panes, no I/O, no clock. panes/pocket.py calls parse() on every transcription.
Rule (PHONE.md §1.6): an utterance is a command only if the WHOLE utterance matches, after lowercasing and
stripping punctuation and filler, and it has at most 8 words. "stop" is a command; "stop the training run and
check the logs" is a prompt. "workbench …" forces command mode; "tell it …" / "say …" forces a prompt.

Commands, as {"cmd", "arg"}:
  next, previous            move the active chat            arg None
  goto                      fuzzy chat name                 arg the spoken name
  chat                      chat by number, 1-based         arg int
  list, where, status, runs, stop, repeat, full, pause, resume, off
  deliver                   interrupt the running turn so the queued message goes now (/api/agent/deliver)
  new                       new chat, optionally in a project   arg project words or ""
  approve, deny             only while a permission is pending (or forced with "workbench")
  unknown                   "workbench …" that matched nothing
"""
import difflib
import re

MAX_WORDS = 8
FILLER = {"please", "hey", "okay", "ok", "um", "umm", "uh", "uhm", "erm", "hmm"}
NUMBERS = {"one": 1, "won": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4, "for": 4,
           "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
           "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6,
           "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10, "last": -1}
FUZZ = 0.6

# Whole-utterance patterns over the normalised text. Order matters only where two could match.
_FIXED = [
    ("next", r"(?:go to |switch to )?(?:the )?next(?: chat| one)?"),
    ("previous", r"(?:go to |switch to |go back to )?(?:the )?(?:previous|prev|prior)(?: chat| one)?"
                 r"|go back a chat"),
    ("list", r"(?:list|show|name)(?: me)?(?: the| all| my)?(?: open)? chats"
             r"|(?:which|what) chats(?: are (?:there|open))?|how many chats"),
    ("where", r"which chat(?: am i (?:in|on)| is this)?|where am i|what chat(?: am i (?:in|on)| is this)"),
    ("stop", r"stop(?: it| that| now| the agent| talking)?|cancel(?: it| that)?|interrupt(?: it)?"),
    ("repeat", r"read (?:it |that )?again|repeat(?: that| it| the (?:last )?reply)?"),
    ("full", r"read (?:it|them) all|read (?:the )?(?:full|whole|entire) (?:reply|answer|thing)"
             r"|read (?:the )?rest|read all(?: of it)?"),
    ("status", r"what are you doing|status|whats (?:the )?status|whats happening|what is happening"
               r"|how is it going|hows it going|are you (?:done|working|still working)"),
    ("runs", r"any runs|how are (?:the |my )?runs(?: going| doing)?|runs? status|(?:check|show) (?:the |my )?runs"
             r"|what runs are (?:going|running)"),
    ("deliver", r"deliver(?: it| that| (?:my |the )?message)?(?: now)?|(?:interrupt|stop) and (?:deliver|send)(?: it)?"),
    ("pause", r"pause(?: listening)?|stand ?by|go to standby"),
    ("resume", r"resume(?: listening)?|start listening|keep listening|wake up"),
    ("off", r"pocket(?: mode)? off|stop listening|(?:exit|end|leave|turn off) pocket mode"),
]
_FIXED = [(c, re.compile(r"(?:%s)" % p)) for c, p in _FIXED]
_YES = re.compile(r"approve(?: it| that)?|allow(?: it| that)?|yes(?: approve| allow| go ahead)?|go ahead|do it")
_NO = re.compile(r"deny(?: it| that)?|no(?: deny)?|reject(?: it)?|dont allow(?: it)?|do not allow(?: it)?")
_NEW = re.compile(r"(?:start |open |make |create )?(?:a )?new (?:chat|conversation|session)"
                  r"(?: (?:in|for|on|about)(?: the)? (?P<p>.+?)(?: project)?)?")
_CHAT_N = re.compile(r"(?:(?:go to|switch to|open) )?(?:the )?(?:chat (?:number )?(?P<a>\w+)"
                     r"|(?P<b>\w+) chat)")
_GOTO = re.compile(r"(?:go to|switch to|open|jump to|back to|go back to) (?:the )?(?P<n>.+?)(?P<c> (?:chat|session))?")
_ARTICLES = re.compile(r"^(?:the|my|a) ")


def norm(text):
    """Lowercase, apostrophes dropped ("what's" -> "whats"), other punctuation to spaces, filler out."""
    t = str(text or "").lower().replace("'", "").replace("’", "")
    t = re.sub(r"[^\w\s]", " ", t).replace("_", " ")
    return " ".join(w for w in t.split() if w not in FILLER)


def _number(word):
    if word.isdigit():
        return int(word)
    return NUMBERS.get(word)


def forced_prompt(text):
    """The prompt left after a leading "tell it" / "say", or None when the utterance has no such prefix.

    Filler before the prefix goes with it; the rest keeps the owner's own wording and punctuation."""
    m = re.match(r"^\W*(?:(?:please|hey|okay|ok|um|uh|so)\W+)*(?:tell (?:it|him|her|them|claude)|say)\b[\s,:.-]*(.*)$",
                 str(text or ""), re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else None


def parse(text, chats=(), pending_permission=False):
    """{"cmd", "arg"} when the whole utterance is a command, else None (send it to the agent).

    `chats` are dicts with at least title/project (and touched for ties); a bare "go to X" is only a command
    when X names one of them, so "go to the logs folder and check" stays a prompt."""
    if forced_prompt(text) is not None:
        return None
    t = norm(text)
    forced = False
    if t == "workbench" or t.startswith("workbench "):
        forced, t = True, t[len("workbench"):].strip()
    if not t:
        return {"cmd": "unknown", "arg": None} if forced else None
    miss = {"cmd": "unknown", "arg": None} if forced else None
    if len(t.split()) > MAX_WORDS:
        return miss
    if pending_permission or forced:
        if _YES.fullmatch(t):
            return {"cmd": "approve", "arg": None}
        if _NO.fullmatch(t):
            return {"cmd": "deny", "arg": None}
    for cmd, rx in _FIXED:
        if rx.fullmatch(t):
            return {"cmd": cmd, "arg": None}
    m = _NEW.fullmatch(t)
    if m:
        return {"cmd": "new", "arg": (m.group("p") or "").strip()}
    m = _CHAT_N.fullmatch(t)
    if m:
        n = _number(m.group("a") or m.group("b") or "")
        if n is not None:
            return {"cmd": "chat", "arg": n}
    m = _GOTO.fullmatch(t)
    if m:
        name = _ARTICLES.sub("", m.group("n")).strip()
        # "… chat" at the end says the owner meant a chat even if none matches ("No chat like that");
        # without it, only a real match makes this a command.
        if name and (m.group("c") or forced or match_chat(name, chats) is not None):
            return {"cmd": "goto", "arg": name}
    return miss


def _squash(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _words(s):
    # camelCase splits too, so "my-project fix" offers "pheno", "geno", "my-project" and "fix"
    s = str(s or "")
    parts = re.sub(r"([a-z])([A-Z])", r"\1 \2", s).lower()
    return set(norm(s).split()) | set(norm(parts).split())


def match_chat(name, chats):
    """The chat a spoken name means, or None below the bar.

    Exact title, then title words, then project, then difflib ratio >= 0.6 over the squashed strings (so
    Whisper's "pheno geno" / "fino geno" / "auto haplo" / "work space" land). Ties go to the most recently
    touched chat."""
    want = _squash(name)
    if not want:
        return None
    words = set(norm(name).split())
    chats = [c for c in chats or () if isinstance(c, dict)]
    newest = lambda found: max(found, key=lambda c: c.get("touched") or 0) if found else None

    def title(c):
        return c.get("title") or ""

    found = [c for c in chats if title(c) and _squash(title(c)) == want]
    if found:
        return newest(found)
    found = [c for c in chats if title(c) and (words <= _words(title(c)) or want in {_squash(w) for w in _words(title(c))})]
    if found:
        return newest(found)
    found = [c for c in chats if _squash(c.get("project")) == want]
    if found:
        return newest(found)
    best, found = FUZZ, []
    for c in chats:
        cands = [_squash(title(c)), _squash(c.get("project"))] + [_squash(w) for w in _words(title(c))]
        r = max((difflib.SequenceMatcher(None, want, x).ratio() for x in cands if x), default=0)
        if r > best + 1e-9:
            best, found = r, [c]
        elif abs(r - best) <= 1e-9 and r >= FUZZ:
            found.append(c)
    return newest(found)
