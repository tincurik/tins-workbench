"""Buttons under the question a pane puts to the owner in its own message ("these questions u have for me should be yes/no in chat or smth so i dont have to type it out"; then
"the yes no buttons are overcrowding me, i need better explanations and not to have them stacked like this you have to present them to me yourself in chat and i click yes/no on max a
couple of them if they are simple or 1 by 1 for complex"; "why are these past decisions now cluttering my view").

Then "the question should be bundled with the yes no kinda like cc codex permissions work ... and then i can expand the question like i would expand a gist".

How a pane asks: it explains in its own message, and one line of that message carries the marker. A pick names its choices in brackets. That line is the title of one card, with its buttons
beside it; the text above the line (`asked_in`) is what the card opens, and the chat does not show it loose (static/question.js).

    QUESTION FOR USER: Merge it?; RECOMMEND: yes, it only touches the reader; DEFAULT: no
    QUESTION FOR USER: Which host? [the server | laptop]; RECOMMEND: laptop; DEFAULT: the server

RECOMMEND is what the agent would do, DEFAULT what happens with no answer; they can differ ("i need to see your recommendation also, u decide the thing u just asked me"). The card
shows it closed and opened and fills the button it names; a line without one, and a row from before 05-11, still reads.

`heard` reads the marker in a pane he talks to. A worker or the loop posts no card: its question goes to the front pane as mail (panes/mate.py), and that pane asks him in its own words.
A card comes from that line and nothing else; a question in plain words stays plain words, and he answers it in the composer.

`_pending` lists every open question of the pane, oldest first; static/question.js puts each under the message that asks, and a small "N open questions" chip above the composer lists them all, so
an older one is found without scrolling ("why can we only have one question at a time? What the fuck?"; before, a later message that asked ended the earlier cards on their defaults and
`_turn_of` held all but one or two back). An answered card is gone: his answer stands as his own line in the flow, and the message that asked keeps its line and the text above it, marked with
the answer (`_answered`; "I still want to be able to read it in chat"). A card stays until he answers or drops it, the pane withdraws it (a line `QUESTION WITHDRAWN: <its words>`, `withdraw`), it
is asked again (one card), or ASK_MAX_S passes.

    GET  /api/agent/question/pending?key=<pane key>   {items: [{id, text, options: [{label, default}], note, why}] (all open, oldest first), elsewhere: [the same, from the owner's other live panes, each with pane, pane_key], waiting: 0, held: [] (kept for old pages), answered: [{text, choice, via}]}
    GET  /api/agent/question/pending?all=1            every open card of every live pane of his, each with pane and pane_key (what waits on him, wherever it was asked)
    POST /api/agent/question/click                    {token, id, choice: <an option's label> | "dismiss"}  -> {ok, ...} | {error}

The click is the form post of static/grantcard.js: the same proof that it is his browser and his gesture (panes/human.py). A click answers only its own row: the label must be one
that question offers. It reaches the pane as a turn of its own, marked `relay` (panes/prompt_from.py): the chat shows it as his, and it never enters tin-typed.jsonl or his
words for a guard, so no click here can sign off a task, grant a vault read or approve an action; those keep their own doors. What he types in the composer still goes to the
pane as ever; a typed yes, no or choice with one question showing also closes that card (`typed`).

His reply in words on the card ("i cant reply to the yes nos in chat"): Reply on the card arms the composer as on any message, and the send carries the question's id (`tied`). It reaches the
pane as his reply to that question and, like a click, as a `relay`: the chat shows it as his, and it stays out of his typed ledger (human.record), so it cannot sign off a task or open a guard's door. It closes
that card whatever it says, a question back included (`replied`; 20-11). A brief may still quote it (brief_schema.said_on_cards): he typed those words, and a brief decides nothing.

Store: questions.jsonl in the agent state folder, through jsonledger. Tests: test/test_question.py; the browser half is test/probe_question_click.py.
"""
import re
import sender
import time
import uuid

from jsonledger import mutate, read_all, read_cached

from . import human as H

STORE = "questions.jsonl"
WITHDRAWN = re.compile(r"^[ \t>*_-]*QUESTION WITHDRAWN\s*:\s*(\S.*)$", re.I | re.M)
MARK = re.compile(r"^[ \t>*_-]*QUESTION FOR\s+(OWNER_KEY|[A-Za-z][\w-]{1,30})\s*:\s*(\S.*)$", re.I | re.M)       # OWNER_KEY, or a guest ("discord ping him when his decisions are needed")
ANY_MARK = re.compile(r"QUESTION FOR\s+\w", re.I)
FENCE = re.compile(r"^[ \t]*```.*?^[ \t]*```[ \t]*$", re.M | re.S)
DEFAULT = re.compile(r"[\s;,.]*\bDEFAULT\s*:\s*(.*)$", re.I)
RECOMMEND = re.compile(r"[\s;,.]*\bRECOMMEND(?:S|ED)?\s*:\s*(.*?)(?=[\s;,.]*\bDEFAULT\s*:|$)", re.I)
CARD_ID = re.compile(r"[0-9a-f]{6,32}")
PICK = re.compile(r"\s*\[([^\[\]|]+(?:\|[^\[\]|]+)+)\]\s*[?.]?\s*$")
WH = re.compile(r"^(who|whom|whose|what|which|where|when|why|how)\b", re.I)
OR = re.compile(r"\s+or\s+", re.I)
SENTENCE = re.compile(r"^(.+?[.;!?])(?:\s|$)")
FIRM = {"yes": ("yes", "y", "yep", "ja"), "no": ("no", "n", "nope", "nee")}      # may open a longer reply
BARE = {"yes": ("ok", "okay", "sure"), "no": ()}                                 # count only as the whole reply: "ok now look at the hackathons page" answers nothing
YES_OR_NO = re.compile(r"\byes or no\b", re.I)                                    # names its own two buttons, however long the sentence
LOST = re.compile(r"^(no (idea|clue)|not sure)\b|\?")                             # his 03-11 line "no idea what that means", or a question back: no answer, whatever it opens with
THE_DEFAULT = "The default"
ASK_MAX_S = 24 * 3600        # by then the asker went on with its default
OVERDUE_S = 30 * 60          # nobody answered in this long while the owner is awake: the asking agent decides it itself ("if neither of us answers in a reasonable time just decide urself if its blocking work"; the time is my call)
OVERDUE_ASLEEP_S = 8 * 3600  # while he sleeps (tools/sleep.py) "by morning": a night's length
SWEEP_S = 60
MAX_PER_SWEEP = 3
CLICKED_S = 1800             # the same question repeated this soon after his click is an echo: no new card. After his words it is the pane asking again
KEEP_S = 30 * 86400
TEXT_MAX, LABEL_MAX = 400, 60
WHY_MAX = 8000
ADVICE_MAX = 160
ANSWERED_SHOWN = 40       # his latest answers the chat marks; older messages show their line unmarked


def _path():
    return H._state(STORE)


OFF = "questions.off"     # the switch: while this file is in the state folder no card is made or shown ("turn off the questions thing for now")


def cards_on():
    """False while the owner has the question cards off: a QUESTION line then stays a line in the chat and his typed words answer it. Vault grant cards are another door and stay."""
    return not H._state(OFF).exists()


def switch(on):
    """Turn the cards on or off for every pane; returns the new state."""
    f = H._state(OFF)
    if on:
        f.unlink(missing_ok=True)
    else:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(time.strftime("%Y-%m-%d %H:%M") + " off\n", encoding="utf-8")
    return cards_on()


def _word(s):
    return str(s).strip(" \t*_`.;:,").strip()


def _short_pick(q):
    """["Cut", "Keep"] of `Cut or keep?`, after a lead-in; None when a side is more than a few words, which no button can carry."""
    sides = OR.split(re.split(r":\s+", q)[-1].rstrip("? "))
    if len(sides) != 2 or not all(1 <= len(x.split()) <= 4 for x in sides):
        return None
    return [x[:1].upper() + x[1:] for x in map(_word, sides)]


def _off_advice(asked):
    """The line without its RECOMMEND, and what that says: its first sentence, as with a default."""
    got = RECOMMEND.search(str(asked))
    if not got:
        return str(asked), ""
    said = got.group(1).strip()
    first = SENTENCE.match(said)
    return str(asked)[:got.start()] + str(asked)[got.end():], _word(first.group(1) if first else said)[:ADVICE_MAX]


def advice(asked):
    return _off_advice(asked)[1]


def _named(labels, low):
    """The button these words name: all of it, or words opening with that very label. Guessing from other words would mark the opposite of what they mean."""
    if not low:
        return None
    return next((x for x in labels if low == x.lower()), None) or next((x for x in labels if re.match(re.escape(x.lower()) + r"(?![\w-])", low)), None)


def parse(asked):
    """(question, options, note) of `<question> [a | b]; DEFAULT: <default>`. Options are his buttons, the default marked. Yes and No only on a question they answer: a who, which or what,
    or a long either-or, has no options of its own, so its default is its one button, "The default" when it is too long to read on one, and a click takes that default. A default that is none
    of a question's options is no button: clicking it would decide nothing (03-11: "nothing is built until you pick (default)" stood beside the two options). Yes or No is marked only when the default opens with that very word: guessing
    from its other words marked Yes on "Stop Luma?; DEFAULT: Luma keeps running", where a click does the opposite. Any other default marks neither. `note` is the default's text when no
    button says all of it; the card shows it. Only its first sentence counts: what follows on the line is the report going on."""
    q, rec = _off_advice(str(asked).strip())
    default = ""
    got = DEFAULT.search(q)
    if got:
        q, default = q[:got.start()], got.group(1).strip()
        said = SENTENCE.match(default)
        default = _word(said.group(1) if said else default)
    got = PICK.search(q)
    if got:
        q, labels = q[:got.start()], [_word(x)[:LABEL_MAX] for x in got.group(1).split("|")]
    else:
        q = _word(q)
        labels = ["Yes", "No"] if YES_OR_NO.search(q) else _short_pick(q) or ([] if WH.match(q) or OR.search(q) else ["Yes", "No"])
    q = _word(q)[:TEXT_MAX]
    labels = [x for i, x in enumerate(labels) if x and x not in labels[:i]]
    low, note = default.lower(), ""
    mark = _named(labels, low)
    if low and mark and low != mark.lower():
        note = default
    if low and not mark:
        note = default
        if not labels:
            mark, note = (default, "") if len(default) <= LABEL_MAX else (THE_DEFAULT, default)
            labels.append(mark)
    named = _named(labels, rec.lower())
    return q, [{"label": x, "default": x == mark, **({"recommend": True} if x == named else {})} for x in labels], note[:TEXT_MAX]


def post(key, asked, project="workspace", now=None, why="", who="tin"):
    """One card in pane `key`, unless that same question is open or was just answered there. Returns the row, None when nothing could be clicked: his words in the composer answer that one."""
    if not cards_on():
        return None
    now = time.time() if now is None else now
    text, options, note = parse(asked)
    if not text or not options:
        return None
    rec = advice(asked)
    row = {"id": uuid.uuid4().hex[:12], "key": str(key), "project": str(project or "workspace"), "text": text, "options": options, "asked": now, "answer": None,
           **({"note": note} if note else {}), **({"why": why} if why else {}), **({"recommend": rec} if rec else {}),
           **({"for": who} if who != "tin" else {})}

    def add(items):
        items = [x for x in items if now - float(x.get("asked") or 0) < KEEP_S]
        for x in items:
            if (x.get("key"), x.get("text"), x.get("for")) == (row["key"], text, row.get("for")) and _showing(x, now):
                if why and not x.get("answer"): x["why"] = why                # asked again in fuller words: the card opens those
                if rec and not x.get("answer"): x["recommend"], x["options"] = rec, options
                return items, x
        return items + [row], row
    return mutate(_path(), add)


def _showing(it, now):
    a = it.get("answer")
    if a:
        return a.get("via") == "click" and now - float(a.get("t") or 0) < CLICKED_S
    return now - float(it.get("asked") or 0) < ASK_MAX_S


def _plain(s):
    return re.sub(r"[\s*_`]+", "", str(s)).lower()


def withdraw(key, words):
    """The pane takes back an open question of its own: the one whose text starts with (or is) `words`. It goes with no answer and no turn. Returns how many went."""
    want, now = _plain(re.split(r"[;]\s*(?:RECOMMEND|DEFAULT)", str(words), flags=re.I)[0]).rstrip("?."), time.time()
    if len(want) < 4 or not _path().exists():
        return 0
    gone = []

    def retire(items):
        for x in items:
            if x.get("key") == key and not x.get("answer") and _plain(x.get("text") or "").rstrip("?.").startswith(want):
                x["answer"] = {"choice": "", "via": "withdrawn", "t": now}
                gone.append(x["id"])
        return items, None
    mutate(_path(), retire)
    return len(gone)


def asked_of(text):
    """[(who, the marker's words, the text above it)] of a reply, an earlier marker's line being where the next text starts; who is "tin" or what follows FOR (a guest's id or first name, lower case).
    Fenced code is an example, not a question."""
    text, out, at = str(text or ""), [], 0
    for got in MARK.finditer(FENCE.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)):
        from ._agent.mention import is_owner                               # QUESTION FOR USER: / <owner>: is a card of the owner's like OWNER_KEY
        who = "tin" if is_owner(got.group(1)) else got.group(1).lower()
        out.append((who, got.group(2), text[at:got.start()].strip()[:WHY_MAX]))
        at = got.end()
    return out


def asked_in(text):
    """[(the marker's words, the text above it)] of the questions for the owner: his cards. A question for a guest is his (`for_guest`), never a card of the owner's."""
    return [(w, why) for who, w, why in asked_of(text) if who == "tin"]


def heard(s, ev):
    """The marker in a reply of a pane he talks to, from session._put. A worker's own report goes up as mail (panes/mate.py); fenced code is an example, not a question."""
    text = str(ev.get("text") or "")
    up = text.upper()
    if (not ANY_MARK.search(text) and "QUESTION WITHDRAWN" not in up) or ev.get("parent") or ev.get("model") == "<synthetic>":
        return
    from . import delegation
    if delegation.surface(s):
        masked = FENCE.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
        for got in WITHDRAWN.finditer(masked):
            withdraw(s.key, got.group(1))
        for who, words, why in asked_of(text):
            if who == "tin":
                post(s.key, words, project=s.pid, why=why)
            else:
                gid = guest_of(who)
                if gid:                                                 # a name that is no guest's is nobody's card
                    post(s.key, words, project=s.pid, why=why, who=gid)


def typed(key, text):
    """He typed in this pane. A reply that opens with yes, no or one of the choices of exactly one open question answers that one, unless it says he is lost (`LOST`)."""
    now, words = time.time(), str(text or "").strip().lower()

    def hit(it):
        if LOST.search(words):
            return False
        if it.get("note") and words.startswith(it["note"].lower()):
            return True
        for o in it["options"]:
            low = o["label"].lower()
            if re.match(re.escape(low) + r"\b", words) or any(re.match(re.escape(w) + r"\b", words) for w in FIRM.get(low, ())) or words.rstrip(" .!") in BARE.get(low, ()):
                return True
        return False

    def close(items):
        mine = [x for x in items if x.get("key") == key and not x.get("for") and not x.get("answer") and _showing(x, now) and hit(x)]
        if len(mine) != 1:                  # a yes that two open cards could take answers neither
            return items, None
        mine[0]["answer"] = {"choice": str(text).strip()[:200], "via": "typed", "t": now}
        return items, mine[0]
    return mutate(_path(), close) if words and _path().exists() else None


def tied(key, reply_to):
    """What his reply on a card replies to, with the card's own words; None when it names no card. A card of another pane lends none: the words stay the page's."""
    r = reply_to if isinstance(reply_to, dict) else {}
    id_ = str(r.get("question") or "")
    if not CARD_ID.fullmatch(id_):
        return None
    it = next((x for x in read_all(_path()) if x.get("id") == id_ and x.get("key") == key and not x.get("for")), None) if _path().exists() else None
    return {**r, "text": it["text"] if it else r.get("text")}


def replied(key, id_, text):
    """His words on that card close it, whatever they say ("I just answered that question by replying. You have to start treating that as an answer."; his reply ended in a question of his own and the
    card stayed open). `LOST` no longer applies here: it guards only `typed`, where his words are not tied to a card. If he is lost the agent explains and asks again, which is a new card."""
    now, words = time.time(), str(text or "").strip()

    def close(items):
        it = next((x for x in items if x.get("id") == id_ and x.get("key") == key and not x.get("for") and not x.get("answer")), None)
        if it is None:
            return items, None
        it["answer"] = {"choice": words[:200], "via": "replied", "t": now}
        return items, it
    return mutate(_path(), close) if words and _path().exists() else None


def relayed(id_, words, by=""):
    """His typed words, passed on by the front pane, answer an open card of another pane (`delegate.py answer`; 17-11: the front pane relayed the owner's yes by hand and the card stayed open in the pane that asked).
    Closes it like a reply in words, via `relayed`; returns the row, None when it is no open card of his. It only closes the card: the pane is told by the caller."""
    words = str(words or "").strip()

    def close(items):
        it = next((x for x in items if x.get("id") == id_ and not x.get("for") and not x.get("answer")), None)
        if it is None:
            return items, None
        it["answer"] = {"choice": words[:200], "via": "relayed", "t": time.time(), **({"by": str(by)[:80]} if by else {})}
        return items, dict(it)
    return mutate(_path(), close) if words and _path().exists() else None


def _view(it):
    return {"id": it["id"], "text": it["text"], "options": it["options"], "note": it.get("note", ""), "why": it.get("why", ""), "recommend": it.get("recommend", "")}


def _open(now, key=None):
    """Open cards for the owner, oldest first: those of pane `key`, or (key None) of every live pane of his (not a ghost chat, not a guest's pane): a card whose pane is gone has nobody to answer, and a click on it would open a fresh pane."""
    from . import agent as A
    with A._SLOCK:
        live = {k: s for k, s in A._SESSIONS.items() if not getattr(s, "ghost", False) and not getattr(s, "guest", None)}
    if not cards_on():
        return [], live
    rows = [x for x in read_cached(_path()) if not x.get("for") and not x.get("answer") and _showing(x, now) and (x.get("key") == key if key else x.get("key") in live)]
    rows.sort(key=lambda x: x.get("asked") or 0)
    return rows, live


def _label(s, key):
    return str(getattr(s, "title", "") or getattr(s, "name", "") or key)[:60]


def _pending(q):
    """`key=<pane>`: that pane's cards in `items`, and in `elsewhere` the open cards of the owner's other panes, each with `pane` (its title) and `pane_key`: his front pane lists them beside its own, so a card raised in the Finance pane
    is no longer seen only by someone who opens that pane (17-11: the front pane saw none, the guest kept asking). A click on one answers it and reaches the pane that asked (`_click`: the id decides, not the pane the page is in).
    `all=1` (no key): every open card of every live pane of his, in `items`, for an agent that looks for what waits on him."""
    key = (q.get("key") or [""])[0]
    everyone = (q.get("all") or [""])[0] in ("1", "true") and not key
    if (not key and not everyone) or not _path().exists():
        return {"items": [], "elsewhere": [], "waiting": 0, "held": [], "answered": []}
    now = time.time()
    if everyone:
        rows, live = _open(now)
        return {"items": [{**_view(x), "pane": _label(live[x["key"]], x["key"]), "pane_key": x["key"]} for x in rows], "elsewhere": [], "waiting": 0, "held": [], "answered": []}
    waiting, _ = _open(now, key)
    other, live = _open(now)
    return {"items": [_view(x) for x in waiting], "waiting": 0, "held": [], "answered": _answered(key),
            "elsewhere": [{**_view(x), "pane": _label(live[x["key"]], x["key"]), "pane_key": x["key"]} for x in other if x["key"] != key]}


def _answered(key):
    """What he answered in this pane, oldest first: the question and his answer. The chat keeps the message that asked and marks its line with this (static/question.js); a dropped card says nothing."""
    done = [x for x in read_cached(_path()) if x.get("key") == key and not x.get("for") and isinstance(x.get("answer"), dict) and x["answer"].get("via") != "dismissed" and x["answer"].get("choice")]
    done.sort(key=lambda x: x["answer"].get("t") or 0)
    return [{"text": x.get("text", ""), "choice": x["answer"]["choice"], "via": x["answer"].get("via") or ""} for x in done[-ANSWERED_SHOWN:]]


def _claim(items, id_, answer):
    it = next((x for x in items if x.get("id") == id_), None)
    if it is None:
        return items, ({"error": f"{id_!r} is no question", "stale": True}, None)
    if it.get("answer"):
        return items, ({"error": "he already answered it", "stale": True}, None)
    if time.time() - float(it.get("asked") or 0) > ASK_MAX_S:
        return items, ({"error": "that question is too old: the agent asks again", "stale": True}, None)
    it["answer"] = answer
    return items, (None, dict(it))


def _release(items, id_):
    for x in items:
        if x.get("id") == id_:
            x["answer"] = None
    return items, None


def _prompt(it, label):
    return f'The owner clicked "{label}" on your question: "{it["text"]}"\nIt answers that question and nothing else: it signs off no task and opens no vault read or approval.'


def _click(q, body):
    from . import agent as A
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    peer = body.get("_peer") or {}
    id_, choice = str(body.get("id") or ""), str(body.get("choice") or "")
    if body.get("_human") is not True or peer.get("clicked") is not True:
        why = peer.get("why") or ("no click: a script on the page" if body.get("_human") is True else "not his")
        H.log("refused question " + choice[:40], {"child_key": id_}, "not his browser", "", {**peer, "why": why}, ok=False)
        return A._forbid("this is his click, from his browser (" + str(why) + ")")
    it = next((x for x in read_all(_path()) if x.get("id") == id_), None) if _path().exists() else None
    if it is None or it.get("for"):                                                    # a question for a guest is his to answer (`answer_guest`)
        return {"error": f"{id_!r} is no question", "stale": True}
    if choice != "dismiss" and choice not in [o["label"] for o in it["options"]]:
        return {"error": "that is no answer to this question"}
    answer = {"choice": "" if choice == "dismiss" else choice, "via": "dismissed" if choice == "dismiss" else "click", "t": time.time(), "proof": H.proof(peer)}
    refused, it = mutate(_path(), _claim, id_=id_, answer=answer)
    if refused:
        return refused
    try:
        from . import pulse
        pulse.bump("questions")
    except Exception:
        pass
    if choice == "dismiss":
        return {"ok": True, "id": id_}
    try:                 # `_program` + `owner_line` is a relay: shown as his, never his for a guard or a quote. No `_human`: it stays out of tin-typed.jsonl
        sent = A._send({"project": [it.get("project") or "workspace"]},
                       {"token": A.TOKEN, "key": it["key"], "prompt": _prompt(it, choice), "_program": True, "owner_line": f'{choice} · {it["text"]}',
                        "_who": sender.current()})          # his click, labelled with the device it came from (sender.py)
    except Exception as e:                                                             # noqa: BLE001 - his click is not lost: the card comes back
        sent = {"error": f"could not reach the pane: {type(e).__name__}: {e}"}
    if not isinstance(sent, dict) or not sent.get("ok"):
        mutate(_path(), _release, id_=id_)
        return {"error": str((sent or {}).get("error") if isinstance(sent, dict) else "the pane refused it")[:300]}
    return {"ok": True, "id": id_, "choice": choice}


# ── no answer in time: the asker decides ("and if neither of us answers in a reasonable time just decide urself if its blocking work") ────────────────────────────────
# A card for the owner or for a guest that nobody answered for OVERDUE_S (OVERDUE_ASLEEP_S while the owner sleeps) is closed as `via: timeout` and its pane gets one turn: decide it with your RECOMMEND (or the DEFAULT)
# when it blocks work, as your own call, never as his answer. It is no answer of his: it signs off nothing, opens no vault read or approval and applies no TASKS/VERDICT of the card.

def overdue_after(asleep=None):
    if asleep is None:
        try:
            from tools import sleep
            asleep = sleep.asleep() is True
        except Exception:                                  # noqa: BLE001 - no sleep state: awake
            asleep = False
    return OVERDUE_ASLEEP_S if asleep else OVERDUE_S


# What stays his whatever the clock says (core rule "Not yours to decide"): money, compute he has not approved, a history rewrite, his personal data. A late card of these kinds is never decided by
# its asker: the pane goes on with the DEFAULT and the card stays open, his (blind review wb-example123, a card asking to buy cloud credits: the sweep told the pane to buy).
RESERVED = (
    ("money", re.compile(r"\b(?:buy|bought|purchas\w*|subscri\w*|credits?|paid|paying|pay|pricing|billing|invoice|budget|spend|refund|donat\w*)\b|[\u20ac$\u00a3]\s?\d|\d\s?(?:eur|euros?|usd|dollars?|gbp)\b", re.I)),
    ("compute", re.compile(r"\b(?:gpu[- ]?hours?|compute (?:cycle|hours?|budget)|\d+\s?(?:h|hours?)\s+(?:of\s+)?(?:gpu|compute|cpu|training|run)|(?:gpu|cpu|training|compute)\s+(?:run|job)s?\s+(?:of|for)\s+\d+\s?(?:h|hours?)|\d+\s?(?:h|hours?)|campaigns?|\d+\s?gpus?)\b", re.I)),
    ("history rewrite", re.compile(r"\b(?:rebase|force[- ]?push|reset\s+--hard|filter-branch|filter-repo|amend|rewrite\w*\s+(?:main|history|the history|git)|history rewrite|squash(?:ing)? main)\b", re.I)),
    ("personal data", re.compile(r"\b(?:bsn|iban|passport|id number|phone number|home address|his address|vault|personal (?:data|info\w*)|credit card|ssn|date of birth)\b", re.I)),
)


def reserved(it):
    """The kind of question that stays the owner's ("money", "compute", "history rewrite", "personal data"), or "". Read off the whole card: its words, why and recommend."""
    text = " ".join(str(it.get(k) or "") for k in ("text", "why", "recommend", "note"))
    return next((kind for kind, rx in RESERVED if rx.search(text)), "")


def _reserved_prompt(it, mins, kind):
    default = next((o["label"] for o in it["options"] if o.get("default")), "") or it.get("note") or ""
    return (f'Nobody answered your question in {mins} min: "{it["text"]}"\n'
            f"It is a question about {kind}, and that stays the owner's whatever the time: do NOT decide it with your RECOMMEND. Go on with the DEFAULT ({default or 'the safe side: do nothing that needs his yes'}) "
            "and the card stays open for him. It signs off no task and opens no vault read or approval.")


def _timeout_prompt(it, mins):
    from . import ledgers as L
    whom = L.person(it["for"]) if it.get("for") else "The owner"
    default = next((o["label"] for o in it["options"] if o.get("default")), "") or it.get("note") or ""
    return (f'Nobody answered your question for {whom} in {mins} min: "{it["text"]}"\n'
            f'Your RECOMMEND: {it.get("recommend") or "(you gave none)"}. DEFAULT: {default or "(none)"}.\n'
            "If it blocks your work, decide it yourself now with your RECOMMEND (else the DEFAULT), write it down as your own call (not as an answer from the owner or the guest) and go on. "
            "If it blocks nothing, go on without it. The card is closed; it signs off no task, opens no vault read or approval and applies nothing the card named.")


def sweep(now=None, asleep=None):
    """Close every card nobody answered in time and tell its pane. -> the ids closed. A pane that cannot be reached leaves the card open for the next sweep."""
    from . import agent as A
    now = time.time() if now is None else now
    if not _path().exists():
        return []
    limit = overdue_after(asleep)
    late = [x for x in read_cached(_path()) if not x.get("answer") and now - float(x.get("asked") or 0) >= limit and _showing(x, now) and not x.get("late_told")][:MAX_PER_SWEEP]      # a first pass never wakes every pane at once
    done = []
    for it in late:
        kind = reserved(it)
        if kind:                                            # his: the pane goes on with the DEFAULT, once; the card stays open and answerable
            mins = int((now - float(it.get("asked") or now)) // 60)
            try:
                sent = A._send({"project": [it.get("project") or "workspace"]}, {"token": A.TOKEN, "key": it["key"], "prompt": _reserved_prompt(it, mins, kind), "_program": True,
                                                                                 "owner_line": f'No answer in {mins} min, stays yours ({kind}) · {it["text"]}'})
            except Exception as e:                          # noqa: BLE001
                sent = {"error": f"{type(e).__name__}: {e}"}
            if isinstance(sent, dict) and sent.get("ok"):
                mutate(_path(), _mark_told, id_=it["id"])
                H.log("question late, stays his (" + kind + ")", {"child_key": it["id"]}, "timeout", it["text"], None)
            continue
        answer = {"choice": "", "via": "timeout", "t": now, "proof": "no answer in time"}
        refused, got = mutate(_path(), _claim, id_=it["id"], answer=answer)
        if refused or got is None:
            continue
        mins = int((now - float(got.get("asked") or now)) // 60)
        try:
            sent = A._send({"project": [got.get("project") or "workspace"]}, {"token": A.TOKEN, "key": got["key"], "prompt": _timeout_prompt(got, mins), "_program": True,
                                                                             "owner_line": f'No answer in {mins} min · {got["text"]}'})
        except Exception as e:                             # noqa: BLE001
            sent = {"error": f"{type(e).__name__}: {e}"}
        if not isinstance(sent, dict) or not sent.get("ok"):
            mutate(_path(), _release, id_=got["id"])
            continue
        H.log("question timed out", {"child_key": got["id"]}, "timeout", got["text"], None)
        done.append(got["id"])
    return done


def _mark_told(items, id_):
    for x in items:
        if x.get("id") == id_:
            x["late_told"] = True
    return items, None


def sweep_loop():
    while True:
        time.sleep(SWEEP_S)
        try:
            sweep()
        except Exception as e:                             # noqa: BLE001 - a bad row never stops the sweep
            print(f"[question] sweep: {type(e).__name__}: {e}")


# ── a question for a guest ("i want u to discord ping him when his decisions are needed ... so he can quick reply") ─────────────────────────────────────────────────────────
# The same line, `QUESTION FOR GUEST: <question> [a | b]; DEFAULT: ...`, in a pane the owner does not talk to as well as in one he does. The row carries `for: <guest id>`, so it is on no card of the owner's, and the Discord
# bot (tools/ideabot/decisions.py) asks the guest from `for_guest`. His click or his words come back through `answer_guest`, recorded with his identity, and reach the pane as a relay like the owner's click.

def guest_of(name):
    """The guest id a QUESTION FOR <name> means: his id or the first word of his name, or None."""
    from . import ledgers as L
    low = str(name or "").strip().lower()
    for gid in L.guest_ids():
        first = (L.person(gid).split() or [""])[0].lower()
        if low in (gid, first):
            return gid
    return None


def for_guest(gid, now=None):
    """The open questions asked of this guest, oldest first: [{id, key, project, text, options, note, why, recommend, asked}]."""
    now = time.time() if now is None else now
    if not _path().exists():
        return []
    rows = sorted((x for x in read_all(_path()) if x.get("for") == gid and not x.get("answer") and _showing(x, now)), key=lambda x: x.get("asked") or 0)
    from . import ledgers as L
    door = (L.door_origin() + "/") if L.door_origin() else ""                       # the pane is in his door: the question's context is there, with every function of the page
    return [{**_view(x), "key": x["key"], "project": x.get("project") or "workspace", "asked": x.get("asked"), "door_link": door} for x in rows]


def answer_guest(gid, id_, choice=None, words=None, peer=None, by="", deliver=True):
    """His answer to a question asked of him: a button (`choice`, a label the question offers) or his words. -> {ok, id, prompt, key} | {error}. Recorded with who he is and how we know; with deliver the pane
    hears it as a relay (shown as his, never as words of the owner's for a guard); the Discord bot passes deliver=False for its own panes and follows the turn itself (panebridge)."""
    from . import agent as A, ledgers as L
    it = next((x for x in read_all(_path()) if x.get("id") == id_), None) if _path().exists() else None
    if it is None or it.get("for") != gid:
        return {"error": "that question is not yours", "stale": True}
    words, choice = str(words or "").strip()[:2000], str(choice or "")
    if choice and choice not in [o["label"] for o in it["options"]]:
        return {"error": "that is no answer to this question"}
    if not choice and not words:
        return {"error": "pick an answer or say it in words"}
    who = L.person(gid)
    answer = {"choice": choice or words[:200], "via": "click" if choice else "replied", "t": time.time(), "who": gid, "proof": H.proof(peer or {}), "by": by}
    refused, it = mutate(_path(), _claim, id_=id_, answer=answer)
    if refused:
        return refused
    prompt = (f'{who} (a guest, not the owner) clicked "{choice}" on your question: "{it["text"]}"\nIt answers that question and nothing else.' if choice else
              f'{who} (a guest, not the owner) answers your question "{it["text"]}" in words: "{words}"\nIt answers that question and nothing else.')
    H.log("question answered by " + gid, {"child_key": id_}, by, choice or words, peer)
    if deliver:
        try:
            sent = A._send({"project": [it.get("project") or "workspace"]}, {"token": A.TOKEN, "key": it["key"], "prompt": prompt, "_program": True, "owner_line": f'{who}: {choice or words} · {it["text"]}'})
        except Exception as e:                                                         # noqa: BLE001 - his answer is not lost: the question comes back
            sent = {"error": f"could not reach the pane: {type(e).__name__}: {e}"}
        if not isinstance(sent, dict) or not sent.get("ok"):
            mutate(_path(), _release, id_=id_)
            return {"error": str((sent or {}).get("error") if isinstance(sent, dict) else "the pane refused it")[:300]}
    return {"ok": True, "id": id_, "key": it["key"], "prompt": prompt, "choice": choice or words}


def release_guest(gid, id_):
    """The bot could not hand his answer to the pane: the question is open again."""
    it = next((x for x in read_all(_path()) if x.get("id") == id_), None) if _path().exists() else None
    if it is None or it.get("for") != gid:
        return {"error": "that question is not yours"}
    mutate(_path(), _release, id_=id_)
    return {"ok": True}


def _replay(q, body):
    """Retired legacy unfinished-card replay endpoint."""
    from . import agent as A
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    return {"error": "unfinished ledger replay is retired"}


ROUTES = {"/api/agent/question/pending": _pending, "/api/agent/question/click": _click, "/api/agent/question/replay": _replay}
