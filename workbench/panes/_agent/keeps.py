"""Conclusions that survive compaction: Gist lines, aged summary terms, pinned role assignments, and open asks.

Pure functions (no Workbench imports): shared by `_agent/context.py` `_kept_text` and `tools/compaction_audit.py`.
"""
import hashlib
import re

LAST = 10                 # Gists before a boundary that are checked
CAP = 1500                # bytes of carried Gists in one block
GIST_MAX = 400            # characters of one Gist line
HEAD = "[Kept conclusions]"
BLOCK = (HEAD + " Your conclusions before the compaction. The summary above dropped "
         "these; they still stand unless the conversation since says otherwise. "
         "Newest first:")

DRIFT_AGE = 4             # summaries in a row a term must have held before its loss counts
DRIFT_CAP = 1200          # bytes of carried summary lines in one block
LINE_MAX = 300            # characters of one carried summary line
DRIFT = ("From earlier summaries: these lines stood through several compactions and the "
         "newest summary dropped them. They may be out of date; where they disagree with "
         "the summary or the conversation since, those win:")

# The owner's open asks (REPORT 24-10 F5): the summary is written per segment, so a worker's 'The owner's words' from an earlier
# segment were gone after the 07:09 compaction (it held only "continue"); `asks_block` puts them back every time
PIN_CAP = 2 * GIST_MAX    # bytes of carried pins: their own budget, never evicted by CAP
PINS = ("Pinned by the owner: roles and ownership he gave you in this chat, verbatim. They stand after "
        "every compaction until he changes them:")
_YOU = r"(?:you|u|ya)"
_ARE = r"(?:you\s*['’]?re|youre|ur|u\s*r|" + _YOU + r"\s+are)"
_ROLE = (r"orchestrator|owner|lead|coordinator|supervisor|manager|fixer|builder|reviewer|auditor|judge|"
         r"writer|maintainer|driver|curator|captain|boss|planner|tester|architect|editor|dispatcher|"
         r"gatekeeper|steward|watcher|operator|point\s+person|decider|referee|scout")
# conservative on purpose: a false pin costs a line, a missed one costs an hour under the wrong role
_ASSIGN = re.compile("|".join((
    _ARE + r"\s+(?:now\s+|still\s+|also\s+|not\s+)?(?:the|my|our|his|its|this|a|an)?\s*(?:[\w-]+\s+){0,2}?(?:" + _ROLE + r")s?\b",
    r"\b(?:named|made|making|make|appoint(?:ed|ing)?|put|putting|assign(?:ed|ing)?)\s+(?:\w+ly\s+)?" + _YOU
    + r"\s+(?:as\s+)?(?:the\s+)?(?:[\w-]+\s+){0,2}?(?:" + _ROLE + r"|in\s+charge)",
    r"\b" + _YOU + r"\s+(?:now\s+|also\s+)?own(?:s)?\b",
    _ARE + r"\s+(?:now\s+)?(?:in\s+charge|responsible)\b",
    r"\b" + _YOU + r"\s+(?:are\s+)?(?:in\s+charge|responsible)\s+(?:of|for)\b",
    r"\b(?:it\s*['’]?s|its|thats|that\s*['’]?s)\s+(?:your|ur|yr)\s+(?:job|call|role|responsibility|area|decision)\b",
    r"\b(?:your|ur|yr)\s+(?:job|role|task|responsibility)\s+(?:is|now\s+is|from\s+now)\b",
    r"\b" + _YOU + r"\s+(?:pick|choose|decide)\s+and\s+(?:fix|do|run|build|ship|merge|act)\b",
    r"\b(?:" + _YOU + r"\s+)?report\s+(?:back\s+)?to\s+(?:me|tin)\b",
    r"\bfrom\s+now\s+on\s*,?\s+" + _YOU + r"\b",
)), re.I)
_SENT = re.compile(r"(?<=[.!?])\s+|\n+")

ASKS_HEAD = "[The owner's open asks]"
ASKS = (ASKS_HEAD + " What the owner asked of each worker still open, verbatim from its brief. They stand after this "
        "compaction: check every relay and every send against them, and widen none of them without a quote of his:")
# bytes of the whole block. 2000 held about 10 asks: the 25-10 10:59 compaction (e81228d2) carried 11 of 15 and cut
# the oldest four (burn 2026-10-25 compaction-drops-asks). Asks are kept whole and shared ones listed once, so this
# is room for ~25 distinct asks; past it the rest are named, never silently gone.
ASKS_CAP = 6000
ASKS_OPEN_S = 12 * 3600   # a worker that stopped this recently may not have been relayed yet
_OPEN = ("registered", "running", "stalled", "limited", "unreachable")

# same marker as static/panes/agent/streaming.js `_gist` and pocket.py `_GIST`
_GIST = re.compile(r"^[ \t]*(?:\*\*Gist(?::\*\*|\*\*:)|Gist:)[ \t]*", re.M)
_TICK = re.compile(r"`([^`\n]{2,80})`")
_FILE = re.compile(r"[\w.-]*\w\.(?:py|js|ts|css|html|md|json|jsonl|csv|txt|yaml|yml|toml|ps1|cmd|"
                   r"vbs|pdf|png|ipynb|parquet|log|sh)\b", re.I)
_NUM = re.compile(r"(?<![\w.])\d+(?:[.,:]\d+)*")
_WORD = re.compile(r"[A-Za-z][\w'-]*")
# Names in nearly every summary here: finding them proves nothing.
_COMMON = {"tin", "gist", "claude", "i", "the", "a", "an", "it", "this", "that", "yes", "no",
           "ok", "done", "not", "and", "but", "so", "if", "on", "in", "for", "to", "of", "with",
           "we", "you", "he", "she", "they", "my", "your", "all", "one", "two", "now", "then"}
_STOP = _COMMON | {"about", "after", "again", "before", "being", "between", "could", "every",
                   "first", "from", "have", "here", "into", "just", "later", "least", "might",
                   "more", "most", "needs", "never", "only", "other", "still", "their", "there",
                   "these", "thing", "things", "those", "through", "until", "what", "when",
                   "where", "which", "while", "would", "should", "already", "nothing", "something",
                   "because", "without", "doesn't", "isn't", "there's", "that's", "won't"}


def gist(text):
    """The reply's Gist line: the text after its last Gist marker, one line, or None."""
    text = str(text or "")
    m = list(_GIST.finditer(text))
    if not m:
        return None
    g = " ".join(text[m[-1].end():].split())
    return g[:GIST_MAX] or None


def terms(g):
    """The distinctive terms of a Gist, lower-cased: numbers, file names, `code`,
    identifiers and capitalised names. Falls back to its longer content words."""
    s = str(g or "")
    out = []
    for t in _TICK.findall(s):
        t = t.strip().lower()
        out.append(t.replace("\\", "/").rsplit("/", 1)[-1] if "/" in t or "\\" in t else t)
    s = _TICK.sub(" ", s)
    for f in _FILE.findall(s):
        out.append(f.lower())
    s = _FILE.sub(" ", s)
    for n in _NUM.findall(s):
        n = n.replace(",", "")
        if len(n) >= 2:
            out.append(n)
    plain = re.sub(r"[*_#>\[\]()]", " ", s)
    for sent in re.split(r"(?<=[.!?:;])\s+|\s+-\s+|\n", plain):
        words = _WORD.findall(sent)
        for i, w in enumerate(words):
            low = w.lower()
            if low in _COMMON or len(w) < 2:
                continue
            ident = "_" in w or re.search(r"[a-z][A-Z]|\d", w) or (w.isupper() and len(w) >= 2)
            named = i > 0 and w[0].isupper() and len(w) >= 3
            if ident or named:
                out.append(low)
    seen, uniq = set(), []
    for t in out:
        # commas only (`, ` in backticks) is no term: score strips commas, and an empty term crashed `_found`
        if t.replace(",", "") and t not in seen:
            seen.add(t)
            uniq.append(t)
    if uniq:
        return uniq
    words = [w.lower() for w in _WORD.findall(plain)]
    return list(dict.fromkeys(w for w in words if len(w) >= 5 and w not in _STOP))


def _found(term, low):
    if not term:
        return False
    if term[0].isdigit():
        return re.search(r"(?<![\d.])" + re.escape(term) + r"(?![\d])", low) is not None
    return term in low


def score(g, context):
    """(kept, missing terms). Kept: at least half of the Gist's terms are in `context`."""
    ts = terms(g)
    if not ts:
        return True, []
    low = str(context or "").lower().replace(",", "")
    missing = [t for t in ts if not _found(t.replace(",", ""), low)]
    return len(missing) * 2 <= len(ts), missing


def key(g):
    """A stable id for one Gist, so a carried one is never carried twice."""
    return hashlib.sha1(" ".join(str(g).lower().split()).encode("utf-8")).hexdigest()[:12]


def dropped(gists, summary, carried=(), preserved=()):
    """The Gists (oldest first, as given) a compaction lost and nobody carried yet.

    `gists` are (gist, row) pairs; `row` in `preserved` means the CLI kept that
    message verbatim. `summary` None means the provider shows no summary (Codex):
    nothing can be scored, so every Gist not yet carried counts as dropped.
    """
    carried, preserved = set(carried), set(preserved)
    out = []
    for g, row in gists:
        if key(g) in carried or (row and row in preserved):
            continue
        if summary is not None and score(g, summary)[0]:
            continue
        out.append(g)
    return out


def _fit(items, cap, header):
    """Take items in order while `header` + `\\n- item` lines stay within `cap` bytes (always keeping at least one)."""
    used, size = [], len(header.encode("utf-8"))
    for x in items:
        n = len(("\n- " + x).encode("utf-8"))
        if size + n > cap and used:
            break
        used.append(x)
        size += n
    return used


def block(lost):
    """(block text, the Gists it holds) for these dropped Gists, newest first, at most CAP bytes."""
    used = _fit(reversed(lost), CAP, BLOCK)
    return (BLOCK + "".join("\n- " + g for g in used), used) if used else (None, [])


_PLAIN = re.compile(r"^[\w.+-]{2,30}$")
_BULLET = re.compile(r"^(?:[-*+>#]+|\d+\.)\s+")


def summary_terms(summary):
    """The distinctive terms of a summary that can stand alone: names, file names
    and numbers of three or more characters. Code fragments, commands and
    regexes are left out; they change wording from one summary to the next."""
    out = []
    for t in terms(summary):
        t = t.replace(",", "")
        if _PLAIN.match(t) and not (t[0].isdigit() and len(t) < 3):
            out.append(t)
    return list(dict.fromkeys(out))


def ledger(summary, before=None):
    """The ledger after `summary`: {"ages": {term: summaries in a row that held
    it}, "lines": [...], "at": {term: index into lines}}. Lines are kept only for
    terms old enough to be carried if the next summary drops them."""
    before = before or {}
    old = before.get("ages") or {}
    text = str(summary or "")
    low = text.lower().replace(",", "")
    ages = {t: a + 1 for t, a in old.items() if _found(t, low)}
    for t in summary_terms(text):
        ages.setdefault(t, 1)
    rows = [r.lower().replace(",", "") for r in text.splitlines()]
    row = {}                                   # term -> the first summary row holding it
    for t, a in ages.items():
        if a >= DRIFT_AGE:
            i = next((i for i, lr in enumerate(rows) if lr.strip() and _found(t, lr)), None)
            if i is not None:
                row[t] = i
    lines, line_idx, at, raw = [], {}, {}, text.splitlines()
    for i in sorted(set(row.values())):        # in the summary's own order
        r = _BULLET.sub("", " ".join(raw[i].split()))[:LINE_MAX]
        idx = line_idx.setdefault(r, len(lines))
        if idx == len(lines):
            lines.append(r)
        for t in (t for t, j in row.items() if j == i):
            at[t] = idx
    return {"ages": ages, "lines": lines, "at": at}


def drifted(before, summary, carried=()):
    """The previous summary's lines (in its order) holding a term at least
    DRIFT_AGE summaries old that `summary` lacks; none already carried."""
    if not isinstance(before, dict) or summary is None:
        return []
    low = str(summary).lower().replace(",", "")
    lines, carried = before.get("lines") or [], set(carried)
    at = before.get("at") if isinstance(before.get("at"), dict) else {}
    ages = before.get("ages") if isinstance(before.get("ages"), dict) else {}
    idx = sorted({i for t, i in at.items()
                  if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(lines)
                  and ages.get(t, 0) >= DRIFT_AGE and not _found(t, low)})
    return [lines[i] for i in idx if key(lines[i]) not in carried]


def pin(text):
    """The sentences of one user message that assign a role or ownership, joined, at most
    GIST_MAX characters, or None. Injected blocks ("[Kept conclusions]", wakes) and slash
    commands are never the owner's assignment."""
    text = str(text or "").strip()
    if not text or text.startswith(("[", "/")):
        return None
    hits = []
    for s in _SENT.split(text):
        s = " ".join(s.split())
        if s and not s.startswith("[") and _ASSIGN.search(s) and s not in hits:
            hits.append(s)
    p = " ".join(hits)[:GIST_MAX]
    return p or None


def pins(user_texts, held=()):
    """The pins after these user messages (oldest first), deduplicated, newest kept under PIN_CAP."""
    out = list(dict.fromkeys(p for p in list(held) + [pin(t) for t in user_texts or ()] if p))
    return _fit(reversed(out), PIN_CAP, PINS)[::-1]


def carry(lost, drift=(), pinned=()):
    """(block text, Gists, drifted summary lines) for the next turn under CAP / DRIFT_CAP / PIN_CAP."""
    text, used = block(lost)
    lines = _fit(drift, DRIFT_CAP, DRIFT)
    if lines:
        part = DRIFT + "".join("\n- " + ln for ln in lines)
        text = text + "\n\n" + part if text else HEAD + " " + part
    held = pins((), pinned)
    if held:
        part = PINS + "".join("\n- " + p for p in reversed(held))
        text = text + "\n\n" + part if text else HEAD + " " + part
    return text, used, lines


def parse_pins(text):
    """The pins back out of a carried block, newest first."""
    text = str(text or "")
    if ASKS_HEAD in text:
        text = text[:text.find(ASKS_HEAD)]
    i = text.find(PINS)
    return [] if i < 0 else [ln[2:] for ln in text[i:].splitlines() if ln.startswith("- ")]


def parse(text):
    """(Gists, summary lines) back out of a carried block, for replay."""
    text = str(text or "")
    if ASKS_HEAD in text:                      # The owner's open asks ride after the kept lines; they are not Gists
        text = text[:text.find(ASKS_HEAD)]
    if PINS in text:                           # so do the pins
        text = text[:text.find(PINS)]
    i = text.find(DRIFT)
    head, tail = (text, "") if i < 0 else (text[:i], text[i:])
    pick = lambda x: [ln[2:] for ln in x.splitlines() if ln.startswith("- ")]
    return pick(head), pick(tail)


def open_asks(rows, now):
    """[(name, status, asks)] of the delegated workers whose ask is still open at `now`: running, kept, or stopped less
    than ASKS_OPEN_S ago (perhaps not yet relayed), never a stopped (cancelled) one. Newest first."""
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    out = []
    for r in sorted((x for x in (rows or ()) if isinstance(x, dict)), key=lambda r: -num(r.get("created"))):
        d = r.get("delegate")
        if not isinstance(d, dict) or r.get("cancelled"):
            continue
        asks = " ".join(str(d.get("asks") or "").split())
        if not asks:
            continue
        status = r.get("status") or ""
        if status in _OPEN or d.get("keep") or now - num(r.get("changed")) < ASKS_OPEN_S:
            out.append((str(d.get("name") or r.get("child_key") or "worker"), status, asks))
    return out


def asks_block(rows, now):
    """The "[The owner's open asks]" block for these registry rows, at most ASKS_CAP bytes, or None.

    Every ask goes in whole (the audit needs each quote verbatim; a cut one is a lost one), newest
    first, and workers with the same asks share one line (a burn hands one ask to many). Asks that no longer fit
    are named on a last line with where to read them."""
    items = open_asks(rows, now)
    if not items:
        return None
    groups = {}
    for name, status, asks in items:
        groups.setdefault(asks, []).append(f"{name} ({status})")
    text, size, over = ASKS, len(ASKS.encode("utf-8")), []
    for asks, who in groups.items():
        line = f"\n- {', '.join(who)}: {asks}"
        n = len(line.encode("utf-8"))
        if over or size + n > ASKS_CAP - 200:
            over += [w.rsplit(" (", 1)[0] for w in who]
            continue
        text += line
        size += n
    if over:
        tail = (f"\n- also open, asks not shown (over {ASKS_CAP} bytes): " + ", ".join(over)
                + ". Read each brief's 'The owner's words' before relaying or sending: python workbench/delegate.py list")
        b = tail.encode("utf-8")
        text += b[:max(0, ASKS_CAP - size)].decode("utf-8", "ignore")
    return text
