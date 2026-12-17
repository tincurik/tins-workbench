"""Whose ledger a task is on: the owner's, a guest's (the guest), or both ("send gabes ledgers to him and mine to mine and with a shared optionality").

The sign-off ledger (panes/signoff.py) lists the tasks that wait for a verdict. Until now there was one ledger and one judge. Now every task has an OWNER (whose it is, so whose ledger
it lands on and who signs it off) and may be SHARED (both see it, both must pass it). Nothing here judges anything: signoff.py asks these functions who may see a row, who still has to
pass it, and records a pass that is not the last one.

  owner      a guest's task is one he started: from the guest door (a `gw:<guest>:<project>:<task>` row, below), by his Discord agent (a worker under a `wb-guest-*` pane whose owner is not the owner), or
             one the bot tagged (`ledgers.py owner <worker> <guest>`). Everything else is the owner's: a row with no mark is the owner's, so the ledger he has today does not move.
  shared     the OWNER marks a row shared (the toggle on the row, `delegate.py share`, the guest door's own toggle). Both ledgers list it; it counts as signed off only when both have passed it
             (my call, "with a shared optionality"); one Fail sends it back and clears the other's pass; each side sees who has passed. Unsharing clears every pass.
  private    a row of a guest that is not shared is not on the owner's ledger and `delegate.py signoff` cannot resolve it ("he can't have access to my confidential information, obviously, and I can't
             do his", 17-11); a row of the owner's that is not shared never reaches the guest.
  passes     a pass is only good for the report it was given on: a new report (a new report id) voids it, as a click from before it is stale.

Rows of delegation (children.json) keep their own record; this file (`.workbench/ledger-rows.json`, `WB_LEDGER_FILE`) holds only what is new: owner, shared, the passes of a shared row that
are not the last one, and the whole record of a DOOR WORKER, a task the guest sent from the guest door. Those live in his own sandbox (tools/guestbox/guestd.py, a chat on a git copy), not in
delegation: their row is the chat, finished when its turn has ended, and the verdict is written here.

    python workbench/panes/ledgers.py list                       every row with an owner mark, shared or passed
    python workbench/panes/ledgers.py owner <worker> <who>       tag a delegation row as <who>'s (the Discord bot does it when it starts a worker for him)
"""
import fcntl
import hashlib
import json
import os
import atomic
import re
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = Path(os.environ.get("WB_LEDGER_FILE") or ROOT / ".workbench" / "ledger-rows.json")
OWNER_KEY = "tin"
DEFAULT_GUEST = "guest"
GUEST_PANE = "wb-guest-"                        # the Discord bridge's panes (tools/ideabot/panebridge.py PREFIX)
BRIDGE_STATE = Path(os.environ.get("IDEABOT_HOME") or Path.home() / ".config" / "ideabot") / "panes.json"
DOOR = "gw:"                                     # a door worker row: gw:<guest>:<project>:<task>
UNDO_S = 30


# ── the store ────────────────────────────────────────────────────────────────

@contextmanager
def _locked():
    STORE.parent.mkdir(parents=True, exist_ok=True)
    with open(STORE.with_suffix(".lock"), "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        yield


_SEEN = {}                                       # file stamp -> parsed: a ledger poll asks this for every row
_SEEN_LOCK = threading.Lock()


def _parsed():
    """The store as parsed, shared by every reader and parsed once per change of the file. Read-only: load() and row() copy."""
    try:
        st = STORE.stat()
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)     # the inode too: two saves in one mtime tick with one size kept the older parse (each save is a new file)
        with _SEEN_LOCK:
            if _SEEN.get("stamp") != stamp:
                d = json.loads(STORE.read_text(encoding="utf-8"))
                _SEEN.update(stamp=stamp, d=d if isinstance(d, dict) else {})
            return _SEEN["d"]
    except (OSError, ValueError): return {}


def load():
    d = json.loads(json.dumps(_parsed()))                    # a copy: a caller edits what it gets
    d.setdefault("rows", {})
    return d


def _save(d):
    atomic.write_text(STORE, json.dumps(d, indent=1))


def mutate(fn):
    with _locked():
        try: d = json.loads(STORE.read_text(encoding="utf-8"))      # the file, not the poll's cache: a stale parse saved back loses the last write
        except (OSError, ValueError): d = {}
        if not isinstance(d, dict): d = {}
        d.setdefault("rows", {})
        out = fn(d); _save(d)
        return out


def row(key):
    """One row, a copy. Not load(): that copies the whole store (rows, opinions, decisions), and a ledger poll asks for ~1,500 rows
    (24-11: 36 of the 43 ms of CPU of each signoff/waiting, and the same in every swarm tree; wave 5 review B1)."""
    r = (_parsed().get("rows") or {}).get(key)
    return json.loads(json.dumps(r)) if r else {}


# ── who ──────────────────────────────────────────────────────────────────────

def _guests():
    sys.path[:0] = [p for p in (str(ROOT / "workbench"),) if p not in sys.path]
    try:
        import guests
        return {gid: g for gid, g in guests.load()["guests"].items() if not g.get("revoked")}
    except Exception:                                   # noqa: BLE001 - no guest store: only the owner
        return {}


def guest_ids():
    return list(_guests())


LOOPBACK = re.compile(r"^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?", re.I)
LOOP_ANY = re.compile(r"https?://(?:127\.0\.0\.1|localhost)(?::\d+)?", re.I)


def door_origin():
    """Where the guest's door is reached from outside (guests.py `door`), "" when none is set."""
    sys.path[:0] = [p for p in (str(ROOT / "workbench"),) if p not in sys.path]
    import guests
    try:
        return str(guests.load().get("door", {}).get("origin") or guests.DEFAULT_ORIGIN).rstrip("/")      # the same address guests.link hands out
    except Exception:                                   # noqa: BLE001
        return ""


def door_link(link):
    """A report's address on this machine -> the same report through the guest's door ("" when it cannot be mapped). "he needs full reports so he can have all functionalities of
    my reports": the page opens in the Workbench's own shell (comments, Pass/Fail, chat), not as a picture. The mapping is the door's own (guests.door_link: loopback and tailnet hosts, the owner's
    token dropped) onto door_origin(); what comes back must be a page of the door that is not an agent route, so a link on another site, a relative name or //host is no door link."""
    sys.path[:0] = [p for p in (str(ROOT / "workbench"),) if p not in sys.path]
    import guests
    origin, link = door_origin(), str(link or "").strip()
    if not origin or not link.startswith(("http://", "https://", "/")) or link.startswith("//"):
        return ""
    got = ""
    fn = getattr(guests, "door_link", None)
    if callable(fn):
        try:
            got = fn(link, {"door": {"origin": origin}, "guests": {}})
        except Exception:                               # noqa: BLE001
            got = ""
    if not got:
        path = LOOPBACK.sub("", link).strip()
        got = origin + path if path.startswith("/") and not path.startswith("//") else ""
    rest = got[len(origin):] if got.startswith(origin + "/") else ""
    if not rest or rest.startswith("/api/agent") or rest.startswith("//"):
        return ""
    _hand(rest)
    return got


def _hand(rest):
    """A report link mapped for the guest asking now (his ledger, a row he opened): its file joins what his door lets him read (guest_policy.file_problem allowlist, audit 23-11 P0 #2)."""
    try:
        import guestctx
        import guest_policy
        from urllib.parse import parse_qs, urlsplit
        gid = guestctx.current()
        u = urlsplit(rest)
        rel = (parse_qs(u.query).get("rel") or [""])[0]
        if gid and u.path == "/api/board/file" and rel:
            guest_policy.hand(gid, rel)
        name = (parse_qs(u.query).get("name") or [""])[0]
        if gid and u.path == "/api/testcopy/open" and name:
            guest_policy.hand_copy(gid, name)
    except Exception:                                   # noqa: BLE001 - a link that is not remembered is refused at the door, never a broken ledger
        pass


def for_door(text):
    """A report's words for the guest: an address on this machine (http://127.0.0.1:8380/x) reads as the same address on his door, or as the bare path when none is set: a link to the owner's loopback is dead for him."""
    origin = door_origin()
    return LOOP_ANY.sub(lambda m: origin, str(text or ""))


def guest_id():
    """The guest a Discord collaborator is: the only live guest, else the default."""
    got = list(_guests())
    return got[0] if len(got) == 1 else DEFAULT_GUEST


def person(who):
    if who == OWNER_KEY:
        return "The owner"
    g = _guests().get(who) or {}
    return g.get("name") or str(who).title()


def _bridge_owner(pane_key):
    """The role of whoever started a Discord bridge pane (panebridge.py state), "" when unknown."""
    try:
        d = json.loads(BRIDGE_STATE.read_text(encoding="utf-8"))
        return (d.get(pane_key) or {}).get("owner") or "" if isinstance(d, dict) else ""
    except (OSError, ValueError):
        return ""


def owner_of(key, rec=None, records=None):
    """Whose task: the mark (`owner` here), else the pane that started the task (a Discord pane of the collaborator), else the owner."""
    mark = row(key).get("owner")
    if mark:
        return mark
    if key.startswith(DOOR):
        return key.split(":")[1]
    if rec is not None:
        top, seen = rec, set()
        while records and top and top.get("child_key") not in seen:       # up to the task the worker rolls up into
            seen.add(top.get("child_key"))
            up = records.get(top.get("parent_key"))
            if not up or not up.get("delegate"):
                break
            top = up
        pane = (top or rec).get("parent_key") or ""
        if pane.startswith(GUEST_PANE) and _bridge_owner(pane) not in ("", "tin"):
            return guest_id()
    return OWNER_KEY


def is_shared(key):
    return bool(row(key).get("shared"))


def required(key, rec=None, records=None):
    """Who has to pass it: its owner; both the owner and the guest when it is shared."""
    owner = owner_of(key, rec, records)
    if is_shared(key):
        return [OWNER_KEY, guest_id()] if owner == OWNER_KEY else sorted({OWNER_KEY, owner}, key=lambda w: (w != OWNER_KEY, w))     # shared: the owner and the other side
    return [owner]


def visible(key, who, rec=None, records=None):
    return who in required(key, rec, records)


def passes(key, report):
    """{who: {at, by, note}} of the passes still good: given on this report."""
    return {w: p for w, p in (row(key).get("passes") or {}).items() if isinstance(p, dict) and p.get("report") == report}


def needs(key, who, report, rec=None, records=None):
    """Whether this row waits for `who`'s verdict: his to judge and not yet passed on this report."""
    return who in required(key, rec, records) and who not in passes(key, report)


def tags(key, who, report, rec=None, records=None):
    """What a ledger row says of ownership: the page draws it. `who` is the ledger it is drawn on."""
    owner = owner_of(key, rec, records)
    need, got = required(key, rec, records), passes(key, report)
    return {"ledger_owner": owner, "ledger_owner_name": person(owner), "shared": is_shared(key), "guest_name": person(guest_id()), "mine_owner": owner == who, "can_share": owner == who,
            "need": need, "need_names": [person(w) for w in need], "passed": {w: p.get("at") for w, p in got.items()},
            "passed_names": [person(w) for w in need if w in got], "i_passed": who in got,
            "waiting_for": [person(w) for w in need if w not in got]}


# ── verdicts ─────────────────────────────────────────────────────────────────

def record_pass(key, who, report, by, peer=None, note="", rec=None, records=None):
    """Write `who`'s pass. -> (complete, passes): complete when every required judge has passed this report. A row only its owner judges is complete at once and leaves no trace here."""
    need = required(key, rec, records)
    if who not in need:
        raise PermissionError(f"{person(who)} does not judge this task")
    if need == [who]:
        return True, {who: {"at": time.time(), "by": by, "report": report}}
    now = time.time()

    def f(d):
        r = d["rows"].setdefault(key, {})
        mine = {w: p for w, p in (r.get("passes") or {}).items() if p.get("report") == report}
        mine[who] = {"at": now, "by": by, "report": report, **({"note": note} if note else {})}
        r["passes"] = mine
        return mine
    got = mutate(f)
    return all(w in got for w in need), got


def undo_pass(key, who, within=UNDO_S):
    """Take back `who`'s pass of a shared row that is not complete yet. True when there was one inside the undo window."""
    def f(d):
        r = d["rows"].get(key) or {}
        p = (r.get("passes") or {}).get(who)
        if not p or time.time() - float(p.get("at") or 0) > within:
            return False
        r["passes"].pop(who)
        return True
    return mutate(f)


def clear_passes(key):
    """A fail, an unshare or a new verdict starts the row's passes over."""
    def f(d):
        if key in d["rows"]:
            d["rows"][key].pop("passes", None)
    mutate(f)


def set_owner(key, who):
    def f(d):
        d["rows"].setdefault(key, {})["owner"] = who
    mutate(f)


def set_shared(key, on, by):
    """The owner's toggle. Turning it off (or on) starts the passes over: what was passed by one of two is no longer that."""
    def f(d):
        r = d["rows"].setdefault(key, {})
        if bool(r.get("shared")) != bool(on):
            r.pop("passes", None)
        r["shared"] = bool(on)
        r["shared_by"], r["shared_at"] = by, time.time()
    mutate(f)


# ── opinions: what the owner passed unseen, or the ledger accepted, goes to the guest to look at afterwards ─────────────────────────────────────────────────────────────────────────
# "btw im insta passing finance stuff route that to the guest when i auto pass without looking"; before that (17-11): "get his opinion on every ledger but dont be limited by it /
# he can give his opinion after something was done too". An opinion row is no verdict: the work was accepted already and nothing waits on it. His answer ("fine" or a concern with his
# words) is recorded; a concern goes to the pane that owns the task (signoff._opinion_answer), which may reopen the work.

def opinion_id(key, report):
    return "O" + hashlib.sha1(f"{key}|{report}".encode()).hexdigest()[:10]


def add_opinion(key, name, project, line, link, report, why, accepted_by, report_at=None, quiet=False):
    """One opinion row per task report. -> the row, or None when it is there already or no guest exists to ask. A newer report of the same task takes the place of an
    older row he has not answered: he gives his opinion on what the task is now, once. `quiet`: his ledger only, no Discord message (the backfill, signoff.finance_sweep)."""
    gid = guest_id()
    if gid not in _guests():
        return None
    oid = opinion_id(key, report)

    def f(d):
        rows = d.setdefault("opinions", {})
        if oid in rows:
            return None
        for old in [k for k, r in rows.items() if r.get("key") == key and not r.get("answer")]:
            rows.pop(old)
        rows[oid] = {"id": oid, "key": key, "name": name, "project": project, "line": str(line or "")[:600], "link": link, "report": report, "why": why, "accepted_by": accepted_by,
                     "at": time.time(), "report_at": report_at, "quiet": bool(quiet), "for": gid, "answer": None}
        return rows[oid]
    return mutate(f)


def opinions_for(gid, open_only=True, loud_only=False):
    """The opinion rows asked of this guest, oldest first; each carries the report through his door, never the owner's address. loud_only: not the quiet backfill (the Discord bot asks so)."""
    out = [r for r in (load().get("opinions") or {}).values() if r.get("for") == gid and (not open_only or not r.get("answer")) and not (loud_only and r.get("quiet"))]
    out.sort(key=lambda r: r.get("report_at") or r.get("at") or 0)
    return [{**{k: v for k, v in r.items() if k != "link"}, "line": for_door(r.get("line")), "door_link": door_link(r.get("link") or "")} for r in out]


def answer_opinion(gid, oid, verdict, words, by):
    """-> (row, error). verdict is "fine" or "concern" (a concern needs his words)."""
    words = str(words or "").strip()[:2000]
    if verdict not in ("fine", "concern"):
        return None, "verdict is fine or concern"
    if verdict == "concern" and not words:
        return None, "say what worries you: your words go to the pane that owns the task"

    def f(d):
        r = (d.get("opinions") or {}).get(oid)
        if not r or r.get("for") != gid:
            return None, "that is not your opinion row"
        if r.get("answer"):
            return None, "you gave your opinion on this already"
        r["answer"] = {"verdict": verdict, "words": words, "at": time.time(), "by": by}
        return dict(r), ""
    return mutate(f)


# ── decisions: asks put to the guest by hand (Discord #decisions) now sit on his own ledger too ─────────────────────────────────────────────────────────────────────────────
# 18-11 (the guest's ask through his door: he will not answer decisions in Discord, and saw nothing on his ledger though six waited): the bot (tools/ideabot/decisions.py `manual_tick`) syncs every
# hand-posted decision into this store, with its text and picture; he answers on his ledger (Pass, Fail with words, one of its options, or a note with his Pass) or in Discord, and the first
# answer closes the item on both sides. An answer on the ledger stays undoable for UNDO_S: the bot is told of it (and strikes the Discord message) only after that.

DECISION = "dec:"                                # the ledger key of a decision row
OPINION = "opinion:"                             # the ledger key of an opinion row
IMG_DIR = Path(os.environ.get("WB_DECISION_IMG_DIR") or "/var/tmp/gabledger")       # where the bot keeps the pictures of the decisions it posted


def decision_id(source, title):
    return "D" + hashlib.sha1(f"{source}|{title}".encode()).hexdigest()[:10]


def _img_name(name):
    name = os.path.basename(str(name or ""))
    return name if re.fullmatch(r"[A-Za-z0-9._-]{1,80}\.(?:png|jpe?g|gif|webp)", name) else ""


def sync_decisions(gid, source, items):
    """Upsert the decisions the bot found open in its channel. Never touches an answer. -> {title: id}."""
    now = time.time()

    def f(d):
        rows, out = d.setdefault("decisions", {}), {}
        for it in items:
            title = str(it.get("title") or "").strip()[:160]
            if not title:
                continue
            did = decision_id(source, title)
            r = rows.setdefault(did, {"id": did, "source": source, "title": title, "for": gid, "at": now, "answer": None})
            r.update(text=str(it.get("text") or "")[:1500], image=_img_name(it.get("image")), mid=str(it.get("mid") or ""),
                     options=[str(o)[:60] for o in (it.get("options") or [])][:4])
            out[title] = did
        return out
    return mutate(f)


def decision_rows(gid):
    return [r for r in (load().get("decisions") or {}).values() if r.get("for") == gid]


def decision_items(gid):
    """The open decisions as rows of the guest's ledger (the shape signoff.js draws): the text, its picture, one button per option."""
    out = []
    for r in sorted((r for r in decision_rows(gid) if not r.get("answer")), key=lambda r: (r.get("title") or "", r.get("at") or 0)):
        out.append({"key": DECISION + r["id"], "name": r["title"], "project": "", "parent": None, "url": "", "line": r.get("text") or "", "detail": r.get("text") or "", "link": "",
                    "ready_at": r.get("at"), "later": False, "later_note": "", "report_id": r["id"], "gap": False, "gap_note": "", "stopped": False, "ticks": True, "left": False, "failed": "",
                    "failed_before": "", "helpers_at_work": 0, "helper_gaps": [], "comments": 0, "together": False, "talk": "", "decision": True, "options": r.get("options") or [],
                    "pic": f"/api/agent/signoff/decision-pic?id={r['id']}" if r.get("image") else "", "shared": False, "can_share": False, "mine_owner": True,
                    "need": [gid], "need_names": [person(gid)], "passed": {}, "passed_names": [], "i_passed": False, "waiting_for": [], "ledger_owner": gid, "ledger_owner_name": person(gid),
                    "guest_name": person(gid)})
    return out


def opinion_items(gid):
    """The open opinion rows (a finance task accepted without his eyes) as ledger rows: Looks fine, or a concern with words."""
    out = []
    for r in opinions_for(gid):
        out.append({"key": OPINION + r["id"], "name": r["name"], "project": r.get("project") or "", "parent": None, "url": "", "line": r.get("line") or "", "detail": r.get("line") or "",
                    "link": r.get("door_link") or "", "ready_at": r.get("at"), "later": False, "later_note": "", "report_id": r["id"], "gap": False, "gap_note": "", "stopped": False,
                    "ticks": True, "left": False, "failed": "", "failed_before": "", "helpers_at_work": 0, "helper_gaps": [], "comments": 0, "together": False, "talk": "", "opinion": True,
                    "pass_label": "Looks fine", "fail_label": "Concern", "note": f"Your opinion, no hurry: it is done already ({r.get('why') or 'accepted'}). Nothing waits on you.",
                    "shared": False, "can_share": False, "mine_owner": True, "need": [gid], "need_names": [person(gid)], "passed": {}, "passed_names": [], "i_passed": False, "waiting_for": [],
                    "ledger_owner": gid, "ledger_owner_name": person(gid), "guest_name": person(gid)})
    return out


def answer_decision(gid, did, verdict, words, by, via="ledger"):
    """-> (row, error). verdict: pass, fail (needs words), option (words is one of its options), reply (his words in Discord). The first answer stands."""
    words = str(words or "").strip()[:2000]
    if verdict not in ("pass", "fail", "option", "reply"):
        return None, "verdict is pass, fail, option or reply"
    if verdict in ("fail", "reply") and not words:
        return None, "say why: your words go to the pane that asked"

    def f(d):
        r = (d.get("decisions") or {}).get(did)
        if not r or r.get("for") != gid:
            return None, "that is not your decision"
        if r.get("answer"):
            return None, "this was decided already"
        if verdict == "option" and words not in (r.get("options") or []):
            return None, "that is not one of its options"
        r["answer"] = {"verdict": verdict, "words": words, "at": time.time(), "by": by, "via": via}
        return dict(r), ""
    return mutate(f)


def undo_decision(gid, did, within=UNDO_S):
    def f(d):
        r = (d.get("decisions") or {}).get(did)
        a = (r or {}).get("answer")
        if not r or r.get("for") != gid or not a or a.get("via") != "ledger" or time.time() - float(a.get("at") or 0) > within or r.get("closed"):
            return False
        r["answer"] = None
        return True
    return mutate(f)


def decisions_settled(gid, source, within=UNDO_S):
    """What the bot may close on its side: answered, and past the undo window. [{id, title, verdict, words, by, via, at}]."""
    now = time.time()
    return [{"id": r["id"], "title": r["title"], "verdict": r["answer"]["verdict"], "words": r["answer"].get("words") or "", "by": r["answer"].get("by"), "via": r["answer"].get("via"),
             "at": r["answer"].get("at")} for r in decision_rows(gid) if r.get("source") == source and r.get("answer") and now - float(r["answer"].get("at") or 0) > within]


def decision_image(gid, did):
    """(bytes, content type) of a decision's picture, or None. The file name is the bot's attachment name, looked up in IMG_DIR only."""
    import mimetypes
    r = next((x for x in decision_rows(gid) if x["id"] == did), None)
    name = _img_name((r or {}).get("image"))
    if not name:
        return None
    p = (IMG_DIR / name).resolve()
    if p.parent != IMG_DIR.resolve() or not p.is_file(): return None
    try: return p.read_bytes(), mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    except OSError: return None


# ── door workers: tasks the guest sent from the guest door ─────────────────────────
# The worker is a chat of his own agent service on a git copy (guestd.py); finished when the last event of the chat is `done`. Its record is the guest store's `workers` list; the verdict is here.

_CHAT = {}                                       # chat id -> (read at, summary): a ledger poll every few seconds must not read a chat every time
CHAT_TTL_S = 15


def door_key(gid, project, task):
    return f"{DOOR}{gid}:{project}:{task}"


def _daemon(method, path, body=None, sock=None):
    sys.path[:0] = [p for p in (str(ROOT / "workbench"),) if p not in sys.path]
    from panes import guestdoor
    return guestdoor.daemon(method, path, body, sock=sock)


def _chat(chat_id, now=None):
    """{running, done, text, at}: the chat's state from its events, cached CHAT_TTL_S."""
    now = now or time.time()
    hit = _CHAT.get(chat_id)
    if hit and now - hit[0] < CHAT_TTL_S:
        return hit[1]
    since, done, text, at, running = 0, 0, "", 0.0, False
    for _ in range(12):
        out = _daemon("GET", f"/chat/poll?id={chat_id}&since={since}")
        if out.get("error"):
            return hit[1] if hit else {"error": out["error"]}
        evs = out.get("events") or []
        for ev in evs:
            if ev.get("k") == "done":
                done, at = done + 1, float(ev.get("t") or 0)
            elif ev.get("k") == "batch":
                for it in ev.get("items") or []:
                    if it.get("k") == "text" and it.get("text", "").strip():
                        text = it["text"].strip()
        running = bool(out.get("running"))
        nxt = out.get("next") or since
        if len(evs) < 400 or nxt <= since:
            break
        since = nxt
    got = {"running": running, "done": done, "text": text, "at": at}
    with _SEEN_LOCK:
        if len(_CHAT) >= 256:
            for k in [k for k, v in _CHAT.items() if now - v[0] >= CHAT_TTL_S]: del _CHAT[k]
            if len(_CHAT) >= 256: _CHAT.clear()
        _CHAT[chat_id] = (now, got)
    return got


def _one_line(text, n=200):
    return " ".join(str(text or "").split())[:n]


def door_report_id(chat_id, done):
    return hashlib.sha1(f"{chat_id}|{done}".encode()).hexdigest()[:12]


def door_items(gid, who):
    """The door workers of `gid` that `who` judges, finished and not judged yet, as ledger rows: the open ones and (`i_passed`) the shared ones he passed that wait for the other judge."""
    sys.path[:0] = [p for p in (str(ROOT / "workbench"),) if p not in sys.path]
    import guests
    out = []
    for w in guests.load()["guests"].get(gid, {}).get("workers", []):
        key = door_key(gid, w.get("project"), w.get("task"))
        if who not in required(key):
            continue
        st = _chat(w.get("chat"))
        if st.get("error") or st.get("running") or not st.get("done"):
            continue
        rid = door_report_id(w["chat"], st["done"])
        r = row(key)
        if (r.get("signoff") or {}).get("report") == rid or r.get("failed_report") == rid:
            continue                                    # judged: signed off, or sent back and not reported again yet
        out.append({"key": key, "name": f"{w.get('project')}: {w.get('task')}", "project": w.get("project"), "parent": None, "url": None,
                    "line": _one_line(st["text"]) or "finished; nothing said", "link": "", "ready_at": st["at"] or w.get("started"), "later": False, "later_note": "", "report_id": rid,
                    "gap": False, "gap_note": "", "stopped": False, "ticks": True, "kind": "door", "left": False, "failed": "", "failed_before": "", "helpers_at_work": 0,
                    "helper_gaps": [], "comments": 0, "together": False, "talk": "", "door": True, "branch": w.get("branch"), "door_link": (door_origin() + "/") if door_origin() else "",
                    **tags(key, who, rid)})
    return out


def door_items_for(who):
    """Every door row on `who`'s ledger, open or passed: the guest's own, or (for the owner) the ones a guest shared."""
    sys.path[:0] = [p for p in (str(ROOT / "workbench"),) if p not in sys.path]
    import guests
    out = []
    for gid, g in guests.load()["guests"].items():
        if g.get("revoked") or not g.get("workers") or who not in (OWNER_KEY, gid):
            continue
        try:
            out += door_items(gid, who)
        except Exception:                               # noqa: BLE001 - a guest service that does not answer never hides the owner's own ledger
            continue
    return out


def door_row(key):
    """(guest id, worker record, "") or (None, None, why) for a door row key."""
    sys.path[:0] = [p for p in (str(ROOT / "workbench"),) if p not in sys.path]
    import guests
    m = re.fullmatch(r"gw:([a-z][a-z0-9_-]{1,30}):([A-Za-z0-9._-]{1,60}):([a-z0-9-]{1,41})", key or "")
    if not m:
        return None, None, "not a door task"
    gid, project, task = m.groups()
    w = next((x for x in guests.load()["guests"].get(gid, {}).get("workers", []) if x.get("project") == project and x.get("task") == task), None)
    return (gid, w, "") if w else (None, None, "no such door task")


def door_act(who, key, choice, report, why="", by="browser", peer=None):
    """A verdict on a door row: pass, fail (words go to the worker's chat), or undo. Whoever judges it must be one of the row's judges. -> dict for the page."""
    gid, w, bad = door_row(key)
    if not w:
        return {"error": bad}
    if who not in required(key):
        return {"error": "that task is not on your ledger"}
    st = _chat(w["chat"])
    rid = door_report_id(w["chat"], st.get("done") or 0)
    name = f"{w['project']}: {w['task']}"
    now = time.time()
    if choice == "undo":
        r = row(key)
        sg = r.get("signoff") or {}
        if sg.get("by_who") == who and now - float(sg.get("at") or 0) <= UNDO_S:
            mutate(lambda d: (d["rows"].get(key) or {}).pop("signoff", None))
            return {"ok": True, "state": "open", "name": name}
        if undo_pass(key, who):
            return {"ok": True, "state": "open", "name": name}
        return {"error": "too late to undo that"}
    if report != rid or st.get("running"):
        return {"error": "that task changed since you read it: look again", "stale": True}
    if choice == "pass":
        done, got = record_pass(key, who, rid, by, peer)
        if not done:
            return {"ok": True, "state": "passed", "name": name, "waiting": [person(w) for w in required(key) if w not in got]}
        mutate(lambda d: d["rows"].setdefault(key, {}).update(signoff={"at": now, "report": rid, "by": by, "by_who": who, "passes": {k: {"at": p.get("at"), "by": p.get("by")} for k, p in got.items()}}, passes={}))
        return {"ok": True, "state": "signed off", "name": name}
    if choice == "fail":
        words = str(why or "").strip()
        if not words:
            return {"error": "say why: your words go to the worker"}
        who_name = person(who)
        sent = _daemon("POST", "/chat/send", {"id": w["chat"], "prompt": f"{who_name} failed this task: {words}\n\nIt stays open. Fix it and say what you changed."})
        if sent.get("error"):
            return {"error": f"could not reach the worker: {sent['error']}"}
        _CHAT.pop(w["chat"], None)
        mutate(lambda d: d["rows"].setdefault(key, {}).update(failed_report=rid, failed_by=who, failed_words=words[:2000], failed_at=now, passes={}))
        return {"ok": True, "state": "sent back", "name": name, "sent": "worker"}
    return {"error": "choice is pass, fail or undo"}


def main(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="ledgers.py")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("list")
    o = sp.add_parser("owner")
    o.add_argument("worker")
    o.add_argument("who")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        for k, r in sorted(load()["rows"].items()):
            print(f"{k}  owner={r.get('owner') or owner_of(k)}  shared={bool(r.get('shared'))}  passed={','.join((r.get('passes') or {}))}")
        return 0
    if a.cmd == "owner":
        if not re.fullmatch(r"[a-z][a-z0-9_-]{1,30}|tin", a.who) or not re.fullmatch(r"wb-[\w]+", a.worker):
            print("ledgers: owner <worker wb-...> <tin|guest id>", file=sys.stderr)
            return 2
        set_owner(a.worker, a.who)
        print(f"{a.worker}: {person(a.who)}'s ledger")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
