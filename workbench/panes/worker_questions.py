"""A worker's QUESTION FOR USER stays on record until it reached him (The owner's Yes 05-11 on Kun's held questions).

panes/question.py keeps the cards of the panes he talks to. A worker posts no card: panes/mate.py mails its question to the front pane, once, and nothing checked that the front pane asked.
05-11: of 40 such lines since 03-11, 18 matched a card, 3 the front pane's text, 19 nothing (analysis/kun-whats-missed).

    hold(r, text)     mate.py, on every question it mails: one row per worker and question
    is_open(w, text)  mate._mail: this question of this worker is on record and unasked, so the front pane has it and is not mailed it again
    sweep(monitor)    mate.tick, at most every CHECK_S: a row whose question the front pane asked closes; one still unasked after REMIND_S gets one more mail; after GIVE_UP_S its default stands

Nothing here reaches the owner: he hears only what the front pane asks, and an old default does not come back to his view ("why are these past decisions now cluttering my view").
Store: worker_questions.jsonl in the agent state folder. Read or close by hand: tools/worker_questions.py. recap reads open(). Tests: test/test_worker_questions.py.
"""
import hashlib
import re
import time

from jsonledger import mutate, read_all

from . import human as H

STORE = "worker_questions.jsonl"
REMIND_S = 6 * 3600
GIVE_UP_S = 7 * 86400
CHECK_S = 300
MATCH = 0.5                 # card: share of the question's content words, at least CARD_MIN of them
CARD_MIN = 2
SAID_MATCH = 0.7            # words: a long message can mention a few of them without asking it, so more of them, and at least SAID_MIN
SAID_MIN = 3
# Words every question has. Counted, "was the Pass on Map yours?" closed on "pass, the, was" in a message about something else (05-11 blind review).
STOP = frozenset("""the was and for you your yours are that this with from have has not but can should would could will yes did does its our his her then when what which
where who how why any all one out now new use via per too may into been being there them they their than also still tin default question next first more some only each both
make made take took need needs want wants done does ask asked say said let lets get got see put set run ran""".split())
_WORD = re.compile(r"[a-z0-9_]{3,}")
_ASKS = re.compile(r"\?|QUESTION FOR USER", re.I)    # speech that puts a question to him asks it: a "?" or the marker line
_MARK = re.compile(r"^\W*QUESTION FOR USER\s*:\s*|\bDEFAULT\s*:.*$", re.I | re.M)
_LAST = {"t": 0.0}


def _path():
    return H._state(STORE)


def _words(text):
    return set(_WORD.findall(_MARK.sub("", str(text)).lower())) - STOP


def same(question, text, said=False):
    """Does this text carry the question? A front pane rewords, so a share of its content words, not the string.
    `said`: the text is free speech, not a card made for this question, so the bar is higher: it must ask something at all (a "?" or the QUESTION FOR USER line:
    05-11 "should what he types in the agent pane about a report also show in that report's chat?" closed on a bug-fix message with 5 of its 7 words), and a short question never
    closes on speech (one more mail is the safe error). Replay of the 47 questions held 03-11 to 05-11: 11 close on words, all 11 asked."""
    q = _words(question)
    hit = len(q & _words(text))
    if said:
        return bool(_ASKS.search(str(text))) and hit >= SAID_MIN and hit / len(q) >= SAID_MATCH
    return hit >= min(CARD_MIN, len(q)) and bool(q) and hit / len(q) >= MATCH


def qid(worker, text):
    """One id per worker and question, whatever its wording order: hold's row id, and Home's check that it asked this one already (homepane.route)."""
    return hashlib.blake2b(f"{worker}\n{' '.join(sorted(_words(str(text).strip()[:400])))}".encode(), digest_size=6).hexdigest()


def hold(r, text, now=None, home=""):
    """One row per worker and question. The same line mailed twice (the loop reads one report in several places) stays one row.
    `home`: Home's key when Home put it to him (homepane.route, the owner away from the pane): a card or words of Home's close it too."""
    now = time.time() if now is None else now
    text = str(text).strip()[:400]
    id_ = qid(r.get("child_key"), text)

    def add(rows):
        hit = [x for x in rows if isinstance(x, dict) and x.get("id") == id_]
        if not hit:
            d = r.get("delegate") if isinstance(r.get("delegate"), dict) else {}
            rows.append({"id": id_, "t": now, "state": "open", "text": text, "worker": r.get("child_key"), "name": d.get("name") or "",
                         "pane": r.get("parent_key"), "project": r.get("project"), "parent_sid": r.get("parent_sid") or "", "reminded": None, "home": home or ""})
        elif home and not hit[0].get("home"):
            hit[0]["home"] = home
        return rows, None
    mutate(_path(), add)
    return id_


def is_open(worker, text):
    """The front pane already has this question of this worker, and has not put it to him yet. 26-11 `accept-google-one-family`: each send-back
    (a dead link, a failed check) brought a new report with the same question, and each report's key mailed it again. A row Home holds (`home`) is not the
    front pane's: homepane.route already keeps Home to one line and heads the pane's copy so it pings nobody (18-11, test_homepane Gaps)."""
    id_ = qid(worker, text)
    return any(x.get("id") == id_ and x.get("state") == "open" and not x.get("home") for x in rows())


def rows():
    return read_all(_path())


def open_rows():
    return [x for x in rows() if x.get("state") == "open"]


def close(id_, why, now=None):
    now = time.time() if now is None else now
    done = []

    def set_it(all_rows):
        for x in all_rows:
            if x.get("id") == id_ and x.get("state") == "open":
                x.update(state="closed", closed=now, why=str(why)[:200])
                done.append(x)
        return all_rows, None
    mutate(_path(), set_it)
    return bool(done)


def _cards(pane, since):
    """What the pane put to him as a card since this question was held, any state."""
    try:
        from . import question as Q
        out = []
        for x in read_all(Q._path()):
            try:
                if isinstance(x, dict) and x.get("key") == pane and float(x.get("asked") or 0) >= since - 60: out.append(str(x.get("text") or ""))
            except (ValueError, TypeError): continue
        return out
    except Exception:       # noqa: BLE001 - a store that cannot be read reads as no card: one more mail, never a lost question
        return []


def _said(pane, since):
    """The pane's own words since then: a question put in plain words is put too."""
    try:
        from . import agent as A
        with A._SLOCK:
            s = A._SESSIONS.get(pane)
        return [str(e.get("text") or "") for e in list(s.events) if e.get("kind") == "text" and not e.get("parent") and float(e.get("t") or 0) >= since]
    except Exception:       # noqa: BLE001
        return []


def sweep(mail, now=None):
    """`mail(row)` sends the second mail. Returns what it did, for the log."""
    now = time.time() if now is None else now
    did = []
    for x in open_rows():
        if not isinstance(x, dict) or not x.get("id") or not isinstance(x.get("t"), (int, float)):
            continue
        panes = [p for p in (x.get("pane"), x.get("home")) if p]        # Home put it to him for a pane he was away from (homepane.route)
        qtext = x.get("text") or ""
        if any(same(qtext, t) for p in panes for t in _cards(p, x["t"])):
            close(x["id"], "the front pane put it to him as a card", now)
            did.append(("card", x["id"]))
        elif any(same(qtext, t, said=True) for p in panes for t in _said(p, x["t"])):
            close(x["id"], "the front pane put it to him in words", now)
            did.append(("words", x["id"]))
        elif now - x["t"] >= GIVE_UP_S:
            close(x["id"], "never asked: its default stood", now)
            did.append(("default", x["id"]))
        elif now - x["t"] >= REMIND_S and not x.get("reminded"):
            mail(x)

            def mark(all_rows, id_=x["id"]):
                for y in all_rows:
                    if isinstance(y, dict) and y.get("id") == id_:
                        y["reminded"] = now
                return all_rows, None
            mutate(_path(), mark)
            did.append(("mail", x["id"]))
    return did


def due(now=None):
    """Cheap: mate.tick calls this each pass of the child monitor."""
    now = time.time() if now is None else now
    if now - _LAST["t"] < CHECK_S:
        return False
    _LAST["t"] = now
    return True
