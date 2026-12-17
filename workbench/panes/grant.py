"""Yes / No buttons in the asking pane's chat for a vault grant or an action approval ("a click yes/no in chat so that agents can [not] mistake my
writing for an accept").

    POST /api/agent/grant/ask      {token, kind: "vault"|"action", fields | command, why, who}  -> {id}   a tool asks (tools/vault.py, tools/githooks/approval.py)
    POST /api/agent/grant/verify   {token, letter, kind, fields | command, consume}              -> {ok, why}   a tool asks whether he said yes
    GET  /api/agent/grant/pending?key=<pane key>&page=<id>   the open requests of that pane: {items: [{id, kind, who, fields, why, command, minutes, asked, left_s}], elsewhere: [the same plus pane, pane_key: other live panes'
                                                             requests, listed only to a pane he talks to, so a worker's buttons are where he is (22-11)]}
    POST /api/agent/grant/click    {token, letter, choice: "yes"|"no", page}                     -> {ok, choice} | {error}   his click

Everything that counts lives in this server's memory and was put there by this file (blind review 03-11, leads 1 and 2: a letter posted from a shell with the same
text, and a row written into a file, both made a grant). So:

  * the server posts the letter itself and remembers it in `ASKS` with the pane it came from, which it reads from the kernel (`human.pane_behind` of the process
    behind the socket), never from the request body or $WB_AGENT_KEY. A letter anyone else posts, whatever it says, has no entry: no card, no grant;
  * the card and the grant read the same entry: the fields (one parser, `fields_in`: exactly one `[fields: ...]` block, plain names) or the exact command, whole;
  * only a click makes a click: a form posted into a hidden frame (static/grantcard.js, the same door as Unfinished). A browser marks a form navigation a person's
    gesture started with `Sec-Fetch-User` and nothing a script on his page does carries it, and panes/human.py proves by the kernel who is behind the socket (a browser
    on his desktop; or his phone with the page's cookie, see "Phone"). Anything else is refused and logged in signoff-log.jsonl. A client-supplied `_human` or `_peer`
    is stripped by server.py before `mark` sets them. What he types, says or pastes never reaches this file;
  * the click is one entry in `human._MEM` (no file, no signature: nothing to forge, nothing for an agent's shell to write). `verify` is the only way to read it, and
    it answers only the pane the request came from, for the fields or the command asked, within the window (vault 60 min, an action 30 min from the click), once.
    `consume` makes the use; the server counts it, not a file an agent can edit. A server restart forgets requests and clicks: the agent asks again.

Stranger library admissions (pip/npm/clone) NEVER use this route or pop Yes / No cards onto the owner's chat (02-12; agents/CONSTITUTION.md):
`tools/strangers/admit.py` handles them with its deterministic scan, blind reader and tool-free agent security audit. `ask()` refuses `kind: "stranger"`,
and `_open()` / `_pending()` exclude it even if a stale entry remained in `ASKS` across reload.

Phone. A click from another device proves: the request came from a device holding the remote cookie (an HMAC of the remote token), with the headers a browser sets
(same-origin, a form navigation, `Sec-Fetch-User`), from a page that was showing that very card within the last half minute (its own `page` id, which the poll gives
the server first). It does NOT prove a person: anyone holding the remote token can mint the cookie, set those headers and poll first. Same-machine forgery of a phone
is closed (every address of this machine goes through the kernel check). What stands: the remote token is the phone's trust.

What stands for all of it: agents run as the same user as the server. A process that reads this server's memory (ptrace, /proc/<pid>/mem), starts its own browser
outside the agent cgroups, or uses sudo, defeats any such check; every click and refusal is logged with who was behind the socket so a forgery shows.
Tests: workbench/test/test_chat_grant.py, workbench/test/probe_grant_click.py (a real browser).
"""
import hashlib
import re
import threading
import time

from . import _live
from . import human as H

FIELD_BLOCK = re.compile(r"\[fields:([^\]]*)\]")
NAME = re.compile(r"^[a-z0-9_.]{1,40}$")
ASK_MAX_S = 12 * 3600          # an older request is stale: the agent has long moved on, it asks again
ASK_KEEP_S = 2 * 3600          # an answered request stays known this long past ASK_MAX_S: decide() reads it for the click's own TTL
HUMAN_KINDS = frozenset(("vault", "action"))   # hard API boundary: only vault reads & action/exfil approvals may ever pop a card on the owner
TTL_MIN = {"vault": 60, "action": 30}
SEEN_S = 30                    # a phone's click needs its page to have shown the card this recently
GRANT_PREFIX = "VAULT GRANT"
ACTION_PREFIX = "ACTION"

ASKS = _live.keep(globals(), "ASKS", dict)     # letter id -> what the server was asked, by whom (kernel word), when; memory only
_LOCK = _live.keep(globals(), "_LOCK", threading.RLock)


def fields_in(text):
    """The vault fields a request text names, or None. ONE parser for the card and the grant: exactly one `[fields: a,b]` block of plain names. Two blocks (the
    card could show one and the grant cover the other, blind review 03-11 lead 3), none, or an odd name is None."""
    blocks = FIELD_BLOCK.findall(str(text or ""))
    if len(blocks) != 1:
        return None
    names = [x.strip() for x in blocks[0].split(",")]
    if not names or any(not NAME.match(n) for n in names) or len(set(names)) != len(names):
        return None
    return names


def digest(command):
    """What an action approval is for: the exact command, byte for byte (a changed space inside quotes is a different command). Eight hex chars name it on the letter;
    the server keeps the whole command and compares that."""
    return hashlib.sha256(str(command).encode("utf-8", "surrogateescape")).hexdigest()


def _letters():
    from . import letters
    return letters


def _clean(v, most):
    return re.sub(r"\s+", " ", str(v or "")).strip()[:most]


def _text(kind, who, fields, command, why, L):
    """(letter text, link text): one short question, the whole of it from this server. The card shows the entry, so what the letter cuts is cut only here."""
    tail = "? (buttons in your chat)"
    if kind == "vault":
        head = f"{GRANT_PREFIX}: {who} wants [fields: {','.join(fields)}] once for: "
        why_short = L.fit(why, max(20, L.TEXT_MAX - len(head) - len(tail))).rstrip(".?!")
        link = (f"{who} asks to read {','.join(fields)} from the personal-info vault, once.\n\nWhy: {why}\n\n"
                "The owner clicks Yes (60 min, once) or No in the agent's chat; nothing he types counts.") if why_short != why else ""
        return head + why_short + tail, link
    head, tail = f"{ACTION_PREFIX} #{digest(command)[:8]}: {who} wants to run `", "`? (buttons in your chat)"
    shown = L.fit(re.sub(r"\s+", " ", command), max(20, L.TEXT_MAX - len(head) - len(tail)))
    link = (f"{who} asks to run this once:\n\n{command}\n\nWhy: {why}\n\nThe exfiltration guard refuses it (tools/githooks/exfil_guard.py). The owner's click on Yes in the "
            "agent's chat allows exactly this command once; No or no click refuses. Nothing he types counts.")
    return head + shown + tail, link


def ask(body, key):
    """The letter for a request, posted by this server and remembered with `key`, the pane the kernel found behind the socket. {id, ...} or {error}."""
    body = body if isinstance(body, dict) else {}
    kind = body.get("kind")
    if kind == "stranger":
        return {"error": "kind='stranger' is refused: library/plumbing admissions never pop up on the owner's chat; run agent-side security audit (python3 tools/strangers/admit.py read|audit)"}
    if kind not in HUMAN_KINDS:
        return {"error": "kind must be in HUMAN_KINDS (vault or action)"}
    if not key:
        return {"error": "no pane behind this request: only an agent pane can ask (the buttons appear in its chat)"}
    L = _letters()
    who = L.fit(_clean(body.get("who"), 60) or "an agent", 30 if kind == "vault" else 28)
    why = _clean(body.get("why"), 2000)
    fields, command = [], ""
    if kind == "vault":
        raw_fields = body.get("fields")
        fields = [str(f).strip() for f in raw_fields] if isinstance(raw_fields, (list, tuple)) else []
        if not fields or "[fields" in why.lower():
            return {"error": "name the fields to read, and keep `[fields` out of the reason"}
        if fields_in("[fields: " + ",".join(fields) + "]") != fields:
            return {"error": "fields are plain names (a-z, 0-9, _ and .), each once"}
    else:
        command = str(body.get("command") or "")                  # exactly as given: the tools pass the one the shell will run, marker removed
        if not command.strip():
            return {"error": "give the exact command"}
    text, link = _text(kind, who, fields, command, why, L)
    if kind == "vault" and fields_in(text) != fields:            # the same parser the card and the grant use, over the text the letter will carry
        return {"error": "the request does not read back as the fields asked"}
    default = "refused: go on without it, use <agent-email>" if kind == "vault" else "refused: do not run it, go on without it"
    link = L.spill(f"{kind} {who}", link) if link else ""
    it = L.post(text, who, link, default, str(body.get("project") or ""), key, str(body.get("session") or ""))
    with _LOCK:
        for k in [k for k, v in ASKS.items() if time.time() - float(v.get("created") or 0) > ASK_MAX_S + ASK_KEEP_S]:
            del ASKS[k]
        ASKS[it["id"]] = {"id": it["id"], "kind": kind, "key": key, "who": who, "fields": fields, "command": command, "digest": digest(command) if command else "",
                          "why": why, "created": float(it.get("created") or time.time()), "used": 0.0, "pages": {}, "project": str(body.get("project") or "")}
    try:
        from . import pulse
        pulse.bump("grants")
    except Exception:
        pass
    return {"id": it["id"], "letter": it}


def _subject(a):
    return (a["kind"], a["key"], tuple(sorted(a["fields"])) if a["kind"] == "vault" else a["digest"])


def _view(a, now):
    return {"id": a["id"], "kind": a["kind"], "who": a["who"], "fields": list(a["fields"]), "why": a["why"], "command": a["command"],
            "minutes": TTL_MIN[a["kind"]], "asked": a["created"], "left_s": max(0, int(ASK_MAX_S - (now - a["created"])))}


def _open(now):
    """The requests still waiting for his click: asked, in time, no click yet and the letter still pending, the newest of each subject (a request asked twice shows
    one card; once he answered it, an older one does not come back: 03-11, not two cards)."""
    L = _letters()
    answered = {r["letter"] for r in H.clicks()}
    with _LOCK:
        asks = list(ASKS.values())
    newest = {}
    for a in sorted(asks, key=lambda x: x["created"]):
        if a.get("kind") in HUMAN_KINDS and now - a["created"] <= ASK_MAX_S:
            newest[_subject(a)] = a
    out = []
    for a in newest.values():
        try:
            it = L.get(a["id"])
        except L.LetterError:                                # a leftover card approval id (q...) is no letter
            continue
        if a["id"] not in answered and it and it.get("state") in L.PENDING:
            out.append(a)
    return sorted(out, key=lambda x: x["created"])


def _label(key):
    from . import agent as A
    with A._SLOCK:
        s = A._SESSIONS.get(key)
    return str(getattr(s, "title", "") or getattr(s, "name", "") or key)[:60]


def _front(key):
    """Is `key` a pane the owner talks to (not a worker, helper, ghost chat or guest's pane)?"""
    from . import agent as A, delegation
    with A._SLOCK:
        s = A._SESSIONS.get(key)
    return bool(s is not None and not getattr(s, "ghost", False) and not getattr(s, "guest", None) and delegation.surface(s))


def _live(key):
    from . import agent as A
    with A._SLOCK:
        s = A._SESSIONS.get(key)
    return bool(s is not None and not getattr(s, "ghost", False) and not getattr(s, "guest", None))


def _pending(q):
    """`key`: the open requests of that pane in `items`; and when it is a pane he talks to, in `elsewhere` those of his other live panes (each with `pane` and `pane_key`): a worker's request
    shows its buttons where he is, and his click answers it all the same (the click names the letter, not the pane). "i didnt get it i dont have letters wtf"; todo mwkqccns4tg."""
    key = (q.get("key") or [""])[0]
    page = ((q.get("page") or [""])[0])[:64]
    if not key:
        return {"items": []}
    now = time.time()
    # Hard allowlist: only HUMAN_KINDS (vault, action) may ever appear in the owner's chat (02-12).
    rows = [a for a in _open(now) if a.get("kind") in HUMAN_KINDS]
    items = [a for a in rows if a["key"] == key]
    away = [a for a in rows if a["key"] != key and _live(a["key"])] if _front(key) else []
    if page:
        with _LOCK:
            for a in items + away:                           # this page is showing the card now: a phone's click needs that (see Phone)
                pgs = a["pages"]
                pgs.setdefault(page, [now, now])[1] = now
                if len(pgs) > 64:
                    for k in [k for k, v in pgs.items() if now - v[1] > SEEN_S * 4]: del pgs[k]
    return {"items": [_view(a, now) for a in items], "elsewhere": [{**_view(a, now), "pane": _label(a["key"]), "pane_key": a["key"]} for a in away]}


def _page_showed(a, page, now):
    """This page polled for the card at least a second ago and again within SEEN_S: it is open and showing it."""
    with _LOCK:
        seen = a["pages"].get(page)
    return bool(page and seen and now - seen[1] <= SEEN_S and now - seen[0] >= 1.0)


def _click(q, body):
    from . import agent as A
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    peer = body.get("_peer") or {}
    letter_id, choice = str(body.get("letter") or ""), body.get("choice")
    if body.get("_human") is not True or peer.get("clicked") is not True:
        why = peer.get("why") or ("no click: a script on the page" if body.get("_human") is True else "not his")
        H.log("refused grant " + str(choice), {"child_key": letter_id}, "not his browser", "", {**peer, "why": why}, ok=False)
        return A._forbid("this is his click, from his browser (" + str(why) + "); an agent cannot answer it, and neither can words in a chat")
    if choice not in ("yes", "no"):
        return {"error": "choice is yes or no"}
    now = time.time()
    with _LOCK:
        a = ASKS.get(letter_id)
    if not a:
        return {"error": "the Workbench does not know that request (it restarted, or it was not asked through vault.py / approval.py): the agent asks again", "stale": True}
    if a.get("kind") not in HUMAN_KINDS:
        return {"error": "only vault and action requests can be clicked on the owner's chat", "stale": True}
    if a["id"] not in {x["id"] for x in _open(now)}:
        return {"error": "it is already answered or replaced by a newer request", "stale": True}
    if not peer.get("local") and not _page_showed(a, str(body.get("page") or "")[:64], now):
        H.log("refused grant " + choice, {"child_key": a["key"]}, "phone: the page was not showing that card", "", {**peer, "why": "no card shown to that page"}, ok=False)
        return A._forbid("this page was not showing that request: reload it and click the card")
    row, why = H.click_record({"id": a["id"], "key": a["key"]}, choice, peer)
    if not row:
        return {"error": why, "stale": True}
    H.log("grant " + choice, {"child_key": a["key"]}, "browser", (a["command"] or ",".join(a["fields"]))[:200], peer)
    try:                                    # close the letter so the card goes; the grant itself is the click entry, never this
        _letters().answer(letter_id, choice + " (clicked)", via="click")
    except Exception:                       # noqa: BLE001 - a closed letter must not undo a recorded click
        pass
    try:
        from . import pulse
        pulse.bump("grants")
    except Exception:
        pass
    return {"ok": True, "choice": choice, "letter": letter_id, "told": _tell(a, choice)}


def _tell(a, choice):
    """The click goes back to the pane that asked, as a turn of its own marked relay (as question.py `_click` does): shown as his, never in his typed ledger, so it grants nothing by itself.
    What grants is the recorded click, which the tool reads from the server. A pane that is gone or refuses leaves the click standing. True when the pane got it."""
    import sender
    from . import agent as A
    what = a["command"] if a["kind"] == "action" else ",".join(a["fields"])
    if choice == "yes":
        nxt = (f"Run the same command now as:  EXFIL_APPROVED={a['id']} {a['command']}" if a["kind"] == "action"
               else f"Run:  python tools/vault.py get {what} --grant {a['id']}  (once, within {TTL_MIN['vault']} min)")
    else:
        nxt = "Do not run it; go on without it."
    try:
        sent = A._send({"project": [a.get("project") or "workspace"]},
                       {"token": A.TOKEN, "key": a["key"], "_program": True, "owner_line": f"{choice.title()} \u00b7 {a['who']}: {what[:120]}",
                        "prompt": f'The owner clicked {choice.title()} on your {"approval" if a["kind"] == "action" else "vault grant"} request {a["id"]}: {what[:300]}\n{nxt}',
                        "_who": sender.current()})
        return bool(isinstance(sent, dict) and sent.get("ok"))
    except Exception:                       # noqa: BLE001 - his click is recorded whether or not the pane could be told
        return False


def decide(letter_id, key, kind, fields=None, command="", consume=False, now=None):
    """(ok, why) for a tool that wants to use his answer: `key` is the pane the kernel found behind the asking process. Every condition is checked here, so a refusal
    says which. `consume` makes the one use."""
    if kind == "stranger":
        return False, "kind='stranger' is refused: library/plumbing admissions use agent-side security audit (tools/strangers/admit.py), never the owner's chat click"
    if kind not in HUMAN_KINDS:
        return False, "kind must be in HUMAN_KINDS (vault or action)"
    now = time.time() if now is None else now
    with _LOCK:
        a = ASKS.get(letter_id)
        if not a or a["kind"] != kind:
            return False, ("that is not a vault grant request" if kind == "vault" else "that is not an action approval") + \
                          " the Workbench made for you (it restarted, or the letter was posted another way): ask again with the tool"
        if not key or a["key"] != key:
            return False, "the " + ("grant" if kind == "vault" else "approval") + " belongs to another agent pane"
        text, at, how, why = H.chat_answer({"id": a["id"], "key": a["key"], "created": a["created"]})
        if not how:
            return False, why
        if text != "yes":
            return False, "The owner clicked No" if text == "no" else "The owner did not click Yes"
        if now - at > TTL_MIN[kind] * 60:
            return False, f"the {'grant' if kind == 'vault' else 'approval'} expired ({TTL_MIN[kind]} min after his click)"
        if kind == "vault":
            extra = [f for f in (fields or []) if f not in a["fields"]]           # exactly the fields asked: a grant on a.b is not a grant on a.c, nor on a
            if extra:
                return False, f"the grant covers {', '.join(a['fields'])}, not {', '.join(extra)}"
        elif a["digest"] != digest(command):
            return False, "the approval was asked for a different command"
        if a["used"]:
            return False, f"the {'grant' if kind == 'vault' else 'approval'} was already used once"
        if consume:
            a["used"] = now
    return True, ""


def _key_of(body):
    return str((body.get("_peer") or {}).get("agent_key") or "")


def _ask(q, body):
    from . import agent as A
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    return ask(body, _key_of(body))


def _verify(q, body):
    from . import agent as A
    if not A._authed(body):
        return A._forbid("this request did not come from the workbench page")
    raw_fields = body.get("fields")
    fields = [str(f) for f in raw_fields] if isinstance(raw_fields, (list, tuple)) else []
    ok, why = decide(str(body.get("letter") or ""), _key_of(body), str(body.get("kind") or ""), fields,
                     str(body.get("command") or ""), bool(body.get("consume")))
    return {"ok": ok, "why": why}


ROUTES = {"/api/agent/grant/pending": _pending, "/api/agent/grant/click": _click, "/api/agent/grant/ask": _ask, "/api/agent/grant/verify": _verify}
