"""Minimal worker status, Check verification, and Guestdoor ledger bridge."""
import hashlib, math, re, threading, time
from pathlib import Path
from urllib.parse import parse_qs, quote as urlquote, unquote, urlsplit
import actionlog
from . import brief_schema as B, human as H, ledgers as L, task as task_mod
from ._live import keep

AWAITING, REVIEW, SIGNED, AUTO = "awaiting sign-off", "to review", "signed off", "auto reviewed"
TOLD, STOPPED, DROPPED = "told in chat", "stopped", "dropped"
LOOP_OPEN = ("send", "held", "job", "gates", "verifying", "wait_review", "review", "limited", "landing")
AT_WORK = ("registered", "running", "stalled", "limited")
ROOT = Path(__file__).resolve().parents[2]
LOOPBACK = re.compile(r"^https?://(?:127\.0\.0\.1|localhost):8380(?=/)")
_MD_LINK = re.compile(r"\]\((https?://[^)\s]+|file://[^)\s]+\.(?:html|png|jpe?g|svg|md|pdf)(?:#[^)\s]*)?|[^)\s]+\.(?:html|png|jpe?g|svg|md|pdf))\)", re.I)
_URL = re.compile(r"https?://[^\s)>\]\"'`,]+")
_CODE_FENCE, _CODE_INLINE = re.compile(r"```.*?```", re.S), re.compile(r"`[^`\n]+`")
_OUR_PORTS, UNDO_S, PAGES_KEPT = frozenset((8377, 8380, 8390)), 30, 8
_PATH = re.compile(r"(?<![\w/.:-])(/?[\w.-]+(?:/[\w.-]+)+\.(?:html|png|jpe?g|svg|md|pdf))\b", re.I)
_TICK = re.compile(r"^\s*(?:[-*+]\s*)?\[(?:done|open|why-not)\]", re.I)
_TICKS = re.compile(r"^\s*(?:[-*+]\s*)?\[(?:done|open|why-not)\]", re.I | re.M)
CLEAN_VERDICT = "no material problems"
_VERDICT_LINE = re.compile(r"^[\s>#*+-]*verdict\s*[:\u2013\u2014-]\s*(.+?)[\s.!]*$", re.I)
_SAYS_NO = re.compile(r"\bnot ready\b|\b(?:don'?t|do not) ship\b", re.I)
_NO_PROBLEM = re.compile(r"\b(?:no|without|zero)\s+(?:any\s+)?(?:material\s+|known\s+|impactful\s+)?(?:problems?|issues?|impactful)\b|\bnothing\s+(?:impactful|material)\b", re.I)
_SAYS_PROBLEM = re.compile(r"\bimpactful\b|\bproblems?\b|\bnot\s+ready\b|\b(?:don'?t|do\s+not)\s+ship\b|\bblockers?\b|\bmixed\b|\bnot\s+clean\b", re.I)
FINANCE = re.compile(r"finance|my-project|first light", re.I)
OPINION_SINCE = time.mktime((2026, 11, 17, 0, 0, 0, 0, 0, -1))
SWEEP_LOUD_FROM = time.mktime((2026, 11, 19, 14, 0, 0, 0, 0, -1))
SWEEP_TTL, IDEABOT_UNIT = 20, "fleet-ideabot.service"
_SWEPT = keep(globals(), "_SWEPT", lambda: {"at": 0.0})

def _records():
    from . import agent as A
    m = A._children()
    return m, m.records

def _gate(body):
    from . import agent as A
    return None if A._authed(body) else A._forbid("this request did not come from the workbench page")

def _pane_of(body):
    from . import agent as A, delegation
    pane, peer = str(body.get("pane") or ""), body.get("_peer") or {}
    if not peer.get("agent_key") or peer["agent_key"] != pane:
        return None, "only a pane the owner talks to can do this, from itself"
    with A._SLOCK:
        s = A._SESSIONS.get(pane)
    if s is None:
        return None, f"no live pane {pane!r}"
    return (s, "") if delegation.surface(s) else (None, "only a pane the owner talks to can do this; a worker, a helper or a review cannot")

def owns(me, task, records):
    return task.get("parent_key") == me.key

def task_key(r, records):
    seen = {r["child_key"]}
    while True:
        d, parent = r.get("delegate") or {}, records.get(r.get("parent_key"))
        up = d.get("serves") or (r.get("parent_key") if parent and parent.get("delegate") else None)
        if not up or up in seen or up not in records:
            return r["child_key"]
        seen.add(up)
        r = records[up]

def word(r, records):
    d = r.get("delegate") or {}
    if d.get("dropped"):
        return DROPPED
    if not d or (r.get("status") in AT_WORK and not r.get("cancelled")):
        return None
    top = task_key(r, records)
    if top != r["child_key"]:
        return "helper of " + str((records[top].get("delegate") or {}).get("name") or top)
    if d.get("signoff"):
        return SIGNED if d.get("ready_at") else None
    if not d.get("ready_at"):
        return None
    if d.get("auto_reviewed"):
        return AUTO
    if d.get("brought_at"):
        return AWAITING
    told = d.get("answered") or {}
    if told.get("told") and float(told.get("at") or 0) >= float(d.get("ready_at") or 0) and not (d.get("rejects") or d.get("rework")):
        return TOLD
    if r.get("cancelled") and not d.get("laptop_run") and not (d.get("rejects") or d.get("rework")) and (d.get("mate") or {}).get("state") not in LOOP_OPEN:
        return STOPPED
    return REVIEW

def shown(r, records):
    got = word(r, records)
    return None if got == REVIEW else got

def annotate(rows):
    m, recs = _records()
    with m.lock:
        for r in rows:
            r["signoff"] = word(recs.get(r["child_key"]) or r, recs)
    return rows

def has_ticks(report): return bool(_TICKS.search(str(report or "")))

def is_clean_word(verdict):
    m = re.match(r"(?:clean|no\s+material\s+problems)(?![-\w])(.*)$", str(verdict or "").strip(), re.I | re.S)
    return bool(m and not _SAYS_PROBLEM.search(_NO_PROBLEM.sub(" ", m.group(1))))

def verdict_of(report):
    text = re.sub(r"[*_`]", "", str(report or ""))
    raw = [m.group(1).strip().lower() for m in map(_VERDICT_LINE.match, text.splitlines()) if m]
    said = {(CLEAN_VERDICT if is_clean_word(w) else w) for w in raw}
    got = "mixed" if len(said) > 1 else next(iter(said), "")
    if got == CLEAN_VERDICT and all(re.match(r"clean(?![-\w])", w) for w in raw):
        got = "clean"
    return "mixed" if got in (CLEAN_VERDICT, "clean") and _SAYS_NO.search(text) else got

def _ours(href):
    if not href.lower().startswith("http"):
        return True
    u = urlsplit(href)
    host = u.hostname or ""
    if host.endswith(".ts.net"):
        return True
    try:
        return host in ("127.0.0.1", "localhost", "::1") and (u.port in _OUR_PORTS or (u.port is not None and 8500 <= u.port <= 8999))
    except ValueError:
        return False

def _file_path(target):
    return re.sub(r"^/([A-Za-z]:/)", r"\1", unquote(urlsplit(str(target)).path)) if str(target or "").lower().startswith("file://") else None

def _href(target):
    if target.lower().startswith("http"):
        return LOOPBACK.sub("", target)
    target, root = _file_path(target) or target, str(ROOT).replace("\\", "/") + "/"
    if target.startswith(root):
        target = target[len(root):]
    elif target.startswith("/"):
        return target
    return "/api/board/file?rel=" + urlquote(target, safe="/")

def links(report, mine=None, film_raw=False):
    text, root = str(report or ""), str(ROOT).replace("\\", "/") + "/"
    out = [m.group(1).rstrip(".;:") for m in _MD_LINK.finditer(text) if not ((_file_path(m.group(1)) and not _file_path(m.group(1)).startswith(root)) or m.group(1).startswith(("/var/tmp/", "/tmp/")))]
    out += [m.group(0).rstrip(".;:") for m in _URL.finditer(_CODE_INLINE.sub(" ", _CODE_FENCE.sub(" ", text)))]
    out += [m.group(1) for m in _PATH.finditer(text) if not (m.group(1)[len(root):] if m.group(1).startswith(root) else m.group(1)).startswith("/") and (ROOT / (m.group(1)[len(root):] if m.group(1).startswith(root) else m.group(1))).is_file()]
    return list(dict.fromkeys(_href(t) for t in out if _ours(_href(t))))[:8]

def _is_page(href):
    got = urlsplit(str(href or ""))
    return ((parse_qs(got.query).get("rel") or [""])[0] or got.path).lower().endswith((".html", ".htm"))

def pages_kept(delegate, hrefs):
    from . import annotate as ann
    out = list(delegate.get("ready_pages") or ())
    for href in [delegate.get("ready_link") or "", *(delegate.get("ready_links") or ()), *hrefs]:
        rel = ann._rel_of(href or "")
        if rel:
            out = [x for x in out if x != rel] + [rel]
    return out[-PAGES_KEPT:]

def row_link(report, d):
    pages, earlier = list(d.get("pages") or ()), d.get("ready_link") or ""
    if _is_page(earlier) and earlier not in pages:
        pages.append(earlier)
    named = links(report)
    for h in reversed([x for x in named if _is_page(x)]):
        pages = [x for x in pages if x != h] + [h]
    return (pages[-1] if pages else (named[0] if named else earlier)), pages[-PAGES_KEPT:]

def about(report):
    line = next((s[:200] for raw in str(report or "").splitlines()
                 for s in [re.sub(r"\[([^\]\n]*)\]\([^)\s]*\)", r"\1", raw).strip().lstrip("#*>-+ ").replace("**", "").replace("`", "").strip()]
                 if s and not _TICK.match(raw) and not s.startswith("ETA:")), "")
    got = links(report)
    return line, got[0] if got else ""

def report_id(d): return hashlib.sha1("|".join(str(d.get(k) or "") for k in ("reported", "brought_at", "ready_line", "ready_link")).encode("utf-8", "replace")).hexdigest()[:12]
def with_him(r): return bool((r.get("delegate") or {}).get("together")) and not r.get("cancelled")
def on_ledger(r, records, who=L.OWNER_KEY): return word(r, records) == AWAITING and not with_him(r) and not B.put_off(r["delegate"]) and L.needs(r["child_key"], who, report_id(r["delegate"]), r, records)
def passed_waiting(r, records, who=L.OWNER_KEY):
    k = r["child_key"]
    return word(r, records) == AWAITING and L.is_shared(k) and L.visible(k, who, r, records) and who in L.passes(k, report_id(r["delegate"])) and not with_him(r) and not B.put_off(r["delegate"])

def item(r, records, who=L.OWNER_KEY):
    from . import annotate as ann
    d = r["delegate"]
    return {"key": r["child_key"], "name": d.get("name") or r["child_key"], "project": r.get("project"), "parent": r.get("parent_key"),
            "url": r.get("url"), "line": d.get("ready_line") or " ".join(str(r.get("last_text") or "").split())[:200],
            "link": ann.canonical_link(d.get("ready_link") or ""), "ready_at": d.get("ready_at"), "later": B.put_off(d),
            "report_id": report_id(d), "stopped": bool(r.get("cancelled")), "tray": task_mod.tray(d), "bucket": task_mod.bucket(d),
            **L.tags(r["child_key"], who, report_id(d), r, records)}

def items(records, who=L.OWNER_KEY): return sorted((item(r, records, who) for r in records.values() if on_ledger(r, records, who)), key=lambda x: (x["later"], x["ready_at"] or 0))
def passed_items(records, who=L.OWNER_KEY): return sorted((item(r, records, who) for r in records.values() if passed_waiting(r, records, who)), key=lambda x: x["ready_at"] or 0)

def _notice(r, text):
    from . import agent as A, prompt_from
    with A._SLOCK:
        parent = A._SESSIONS.get(r.get("parent_key"))
    if parent is not None:
        parent._put(prompt_from.ledger_row(parent, {"kind": "text", "parent": "workbench-child-monitor", "text": text, "child_event_id": f"{prompt_from.LEDGER_ID}{r['child_key']}:{time.time()}"}))
        parent._ledger_hear(text)

def _to_worker(r, text):
    from . import agent as A
    try:
        got = A._send({"project": [r["project"]], "key": [r["child_key"]]}, {"token": A.TOKEN, "priority": True, "keep_report": True, "prompt": text})
    except Exception as e:
        return str(e) or "not sent"
    return str(got.get("error") or "") if isinstance(got, dict) else ""

def _waiting(q):
    m, recs = _records()
    with m.lock:
        got, waits = items(recs), passed_items(recs)
    door = L.door_items_for(L.OWNER_KEY)
    return {"items": got + [x for x in door if not x["i_passed"]], "count": len(got) + sum(1 for x in door if not x["i_passed"]),
            "rework": [], "passed": waits + [x for x in door if x["i_passed"]]}

def _verify(q, body):
    from . import agent as A, mate
    no = _gate(body)
    if no: return no
    me, why = _pane_of(body)
    if me is None: return {"error": why}
    m, recs, ref = *_records(), str(body.get("worker") or "").strip()
    with m.lock:
        r = recs.get(ref)
        if r is None:
            hit = [x for x in recs.values() if x.get("delegate") and ref and ref.lower() in str(x["delegate"].get("name")).lower() and owns(me, x, recs)]
            if len(hit) != 1: return {"error": f"{'no' if not hit else 'more than one'} worker of this pane matches {ref!r}"}
            r = hit[0]
        if not r.get("delegate"): return {"error": f"{ref!r} is not a worker of this pane"}
        r = dict(r)
    name, d, key = r["delegate"].get("name") or r["child_key"], r["delegate"], r["child_key"]
    if not owns(me, r, recs): return {"error": f"{name} is not a worker of this pane"}
    if not task_mod.check_of(d): return {"error": f"{name}: its brief names no `Check:` line, so there is nothing to run again"}
    raw_wait = body.get("wait")
    try:
        if isinstance(raw_wait, bool): raise TypeError
        wait = float(100 if raw_wait in (None, "") else raw_wait)
        if not math.isfinite(wait): raise ValueError
    except (TypeError, ValueError): return {"error": "wait is a number of seconds"}
    with A._SLOCK: child = A._SESSIONS.get(key)
    cwd = mate.check_dir(str(r.get("last_text") or ""), getattr(child, "cwd", None) or ROOT, r)
    if not getattr(child, "cwd", None) and Path(cwd).resolve() == ROOT.resolve():
        return {"error": f"{name}: its pane is gone and its report names no worktree"}
    with mate._VERIFY_L:
        th = mate._VERIFYING.get(key)
        if not (th and th.is_alive()):
            th = threading.Thread(target=lambda: m.note(key, verified=task_mod.verify(d, cwd)), daemon=True, name=f"verify-{key}")
            mate._VERIFYING[key] = th
            th.start()
    th.join(max(1.0, min(wait, 100)))
    if th.is_alive(): return {"running": True, "name": name}
    with m.lock:
        return {"ok": True, "name": name, "verified": ((m.records.get(key) or {}).get("delegate") or {}).get("verified")}

def _log(q): return {"items": H.history()}

# ── Guestdoor / Discord guest ledger bridge ─────────────────────────────────
def is_finance(r):
    d = r.get("delegate") or {}
    return bool(FINANCE.search(f"{r.get('project') or ''} {d.get('name') or ''} {d.get('ready_line') or ''} {str(d.get('brief') or '')[:200]}"))

def _opinion_answer(gid, body, peer, by):
    row, err = L.answer_opinion(gid, str(body.get("id") or ""), body.get("verdict"), body.get("words"), by)
    if err:
        return {"error": err}
    m, recs = _records()
    with m.lock: r = recs.get(row["key"])
    if row["answer"]["verdict"] == "concern" and r is not None:
        _notice(r, f"**{L.person(gid)} has a concern about [{row['name']}]({r.get('url')})**: \"{H.clip(row['answer']['words'], 600)}\".")
    H.log("opinion " + row["answer"]["verdict"], r or {"child_key": row["key"]}, by, row["answer"]["words"], peer)
    return {"ok": True, "id": row["id"], "verdict": row["answer"]["verdict"]}

def finance_sweep(force=False, now=None):
    now = now or time.time()
    if (not force and now - _SWEPT["at"] < SWEEP_TTL) or L.guest_id() not in L.guest_ids():
        return []
    _SWEPT["at"] = now
    m, recs = _records()
    with m.lock:
        rows = [dict(r) for r in recs.values() if r.get("delegate") and task_key(r, recs) == r["child_key"] and is_finance(r)]
    made = []
    for r in rows:
        d, at = r["delegate"], float((r.get("delegate") or {}).get("ready_at") or 0)
        if d.get("dropped") or at < OPINION_SINCE or (r.get("status") in AT_WORK and not r.get("cancelled")) or d.get("rework"):
            continue
        so, ar = d.get("signoff") or {}, d.get("auto_reviewed") or {}
        by = "The owner" if so else ar.get("ledger_off") or ("accepted, no bucket" if ar else "not signed off yet")
        why = "The owner passed it" if so else "accepted with no bucket for him" if ar else "its report is in"
        try:
            got = L.add_opinion(r["child_key"], d.get("name") or r["child_key"], r.get("project") or "",
                                d.get("ready_line") or " ".join(str(r.get("last_text") or "").split())[:600],
                                d.get("ready_link") or "", report_id(d), why, by, report_at=at, quiet=at < SWEEP_LOUD_FROM)
            if got:
                made.append(got)
        except Exception as e:
            actionlog.act("opinion-failed", key=r.get("child_key"), why=f"{type(e).__name__}: {e}")
    return made

def _is_ideabot(peer):
    return bool(peer and peer.get("local") and not peer.get("agent_key") and str(peer.get("cgroup") or "").rstrip("/").endswith("/" + IDEABOT_UNIT))

def _guest_pass(r, by, peer, note, who):
    from . import agent as A
    key, name, note = r["child_key"], r["delegate"].get("name") or r["child_key"], H.clip(str(note or "").strip())
    m, recs = _records()
    with m.lock:
        done, got = L.record_pass(key, who, report_id(r["delegate"]), by, peer, note, r, recs)
        left = [] if done else [L.person(w) for w in L.required(key, r, recs) if w not in got]
    if not done:
        H.log("passed, waiting for " + " and ".join(left), r, by, note, peer)
        return {"ok": True, "state": "passed", "name": name, "waiting": left}
    sign = {"at": time.time(), "quote": "", "by": by, "proof": H.proof(peer), "who": who, "passes": {w: {"at": p.get("at"), "by": p.get("by")} for w, p in got.items()}, **({"note": note} if note else {})}
    A._children().note(key, signoff=sign, **B.later_fields(r["delegate"], None), rework=None, together=None)
    H.log("signed off", r, by, note, peer)
    return {"ok": True, "state": SIGNED, "name": name}

def _guest_fail(r, words, by, peer, who):
    from . import agent as A
    from .completion_outbox import Outbox
    key, now, name, words, P = r["child_key"], time.time(), r["delegate"].get("name") or r["child_key"], str(words).strip(), L.person(who)
    rejects = list(r["delegate"].get("rejects") or [])[-19:] + [{"at": now, "words": words[:2000], "by": by, "to": "orchestrator" if r.get("cancelled") else "worker", "who": who}]
    H.log("failed", r, by, words, peer)
    if r.get("cancelled"):
        L.clear_passes(key)
        A._children().note(key, rejects=rejects, **B.later_fields(r["delegate"], None))
        Outbox().enqueue(project=r["project"], parent_key=r["parent_key"], parent_sid=r.get("parent_sid") or "", attempt_id=f"{key}:fail:{int(now)}", outcome="failure", source="delegate:" + key, summary=f'{P} failed "{name}", whose worker was stopped, in their words: "{words}" ({key}).', wake=True)
        return {"ok": True, "state": AWAITING, "name": name, "sent": "orchestrator"}
    sent = A._send({"project": [r["project"]], "key": [key]}, {"token": A.TOKEN, "priority": True, "prompt": f'{P} failed this task, in their words: "{words}"\n\nFix it and report again.'})
    if isinstance(sent, dict) and sent.get("error"):
        return {"error": f"could not reach the worker: {sent['error']}"}
    L.clear_passes(key)
    A._children().note(key, rejects=rejects, rework={"at": now, "words": words[:300], "by": by, "his": True}, together=None)
    return {"ok": True, "state": "sent back", "name": name, "sent": "worker"}

def guest_ledger(gid):
    m, recs = _records()
    with m.lock:
        got, waits = items(recs, gid), passed_items(recs, gid)
        text = {x["key"]: " ".join(str(recs[x["key"]].get("last_text") or "").split())[:1500] for x in got + waits}
    clean = lambda x: {**{k: v for k, v in x.items() if k not in ("parent", "url", "link", "later")}, "line": L.for_door(x.get("line")), "detail": L.for_door(text.get(x["key"]) or x.get("line") or ""), "door_link": L.door_link(x.get("link") or "")}
    door = L.door_items_for(gid)
    return {"items": [clean(x) for x in got] + [x for x in door if not x["i_passed"]], "passed": [clean(x) for x in waits] + [x for x in door if x["i_passed"]], "count": len(got) + sum(1 for x in door if not x["i_passed"])}

def guest_ledger_door(gid):
    try:
        finance_sweep()
    except Exception as e:
        actionlog.act("opinion-failed", key="sweep", why=f"{type(e).__name__}: {e}")
    out, extra = guest_ledger(gid), L.decision_items(gid) + L.opinion_items(gid)
    return {**out, "items": out["items"] + extra, "count": out["count"] + len(extra)}

def guest_explain(gid, key):
    from . import annotate as ann
    led = guest_ledger_door(gid)
    it = next((x for x in led["items"] + led["passed"] if x.get("key") == key), None)
    if it is None:
        return {"error": "that is not on your ledger"}
    out = {"key": key, "name": it.get("name") or key, "asked": "", "gist": "", "story": [], "unfinished": [], "checked": [], "pages": [], "url": "", "at": it.get("ready_at"), "stopped": False, "talk": [], "talk_state": ""}
    detail = str(it.get("detail") or it.get("line") or "")
    if key.startswith(L.DECISION):
        opts = it.get("options") or []
        return {**out, "gist": detail, "story": ["Pick one: " + " or ".join(opts) + ", or fail with your words."] if opts else ["Pass, or fail with your words."], "pages": [{"href": it["pic"], "label": "Its picture, full size"}] if it.get("pic") else []}
    r = None
    if not key.startswith((L.OPINION, L.DOOR)):
        m, recs = _records()
        with m.lock:
            r = dict(recs[key]) if (recs.get(key) or {}).get("delegate") else None
    if r is None:
        link = it.get("door_link") or (it.get("link") if key.startswith(L.OPINION) else "")
        return {**out, "gist": detail, "story": [it["note"]] if it.get("note") else [], "pages": [{"href": link, "label": "Its report"}] if link else []}
    d, door = r["delegate"], L.for_door
    asked = str(d.get("asks") or "").strip() or (str(d.get("brief") or "").splitlines()[0] if d.get("brief") else "")
    link = L.door_link(ann.canonical_link(d.get("ready_link") or "")) if d.get("ready_link") else ""
    return {**out, "asked": door(asked[:800]), "gist": door(detail), "story": [door(str(r.get("last_text") or "")[:1500])] if r.get("last_text") else [], "pages": [{"href": link, "label": "Its report"}] if link else [], "stopped": bool(r.get("cancelled"))}

def _decision_click(gid, key, choice, body, peer, by):
    why = str(body.get("why") or "").strip()
    if key.startswith(L.OPINION):
        return _opinion_answer(gid, {"id": key[len(L.OPINION):], "verdict": "fine" if choice == "pass" else "concern", "words": why}, peer, by) if choice in ("pass", "fail") else {"error": "an opinion is Looks fine or a concern with your words"}
    did = key[len(L.DECISION):]
    if choice == "undo":
        return {"ok": True, "state": "open"} if L.undo_decision(gid, did) else {"error": "too late to undo that"}
    row = next((x for x in L.decision_rows(gid) if x["id"] == did), None)
    if row is None or body.get("report") != did:
        return {"error": "that decision is not on your ledger"} if row is None else {"error": "that decision changed since you read it: look again", "stale": True}
    verdict = {"pass": "pass", "fail": "fail", "option": "option"}.get(choice)
    if verdict is None:
        return {"error": "choice is pass, fail, an option or undo"}
    _, err = L.answer_decision(gid, did, verdict, why, by, via="ledger")
    if err:
        return {"error": err, "stale": "decided already" in err}
    H.log("decision " + verdict, {"child_key": key, "delegate": {"name": row["title"]}}, by, why, peer)
    return {"ok": True, "state": "decided", "name": row["title"]}

def guest_click(gid, body, peer, by):
    key, choice = str(body.get("worker") or ""), body.get("choice")
    if key.startswith((L.DECISION, L.OPINION)): return _decision_click(gid, key, choice, body, peer, by)
    m, recs = _records()
    with m.lock:
        worker = recs.get(key)
        if choice in ("share", "unshare"):
            if L.owner_of(key, worker, recs) != gid: return {"error": "only the owner of a task shares it"}
            if (key.startswith(L.DOOR) and L.door_row(key)[1] is None) or (not key.startswith(L.DOOR) and (worker is None or word(worker, recs) in (SIGNED, DROPPED))):
                return {"error": "nothing left to share"}
            L.set_shared(key, choice == "share", gid)
            return {"ok": True, "shared": choice == "share"}
        is_door = key.startswith(L.DOOR)
        if not is_door:
            if worker is None or not L.visible(key, gid, worker, recs): return {"error": "that task is not on your ledger"}
            d, r = worker.get("delegate") or {}, dict(worker)
            waiting_on = on_ledger(r, recs, gid)
    if is_door: return L.door_act(gid, key, choice, body.get("report"), body.get("why"), by=by, peer=peer)
    if choice == "undo":
        got = d.get("signoff") or {}
        if (got.get("by") == by and time.time() - float(got.get("at") or 0) <= UNDO_S and (m.note(key, signoff=None) or True)) or L.undo_pass(key, gid):
            if got.get("by") == by: L.undo_pass(key, gid, within=UNDO_S)
            H.log("undone", r, by, "", peer)
            return {"ok": True, "state": AWAITING, "name": d.get("name")}
        return {"error": "too late to undo that"}
    if not waiting_on: return {"error": f"{d.get('name') or key} is not waiting for your verdict"}
    if body.get("report") != report_id(d):
        H.log("refused stale click", r, by, choice or "", peer, ok=False)
        return {"error": "that task changed since you read it: look again", "stale": True}
    if choice == "pass": return _guest_pass(r, by, peer, body.get("why"), gid)
    if choice == "fail":
        words = str(body.get("why") or "").strip()
        return _guest_fail(r, words, by, peer, gid) if words else {"error": "say why: your words go to the worker"}
    return {"error": "choice is pass, fail, undo, share or unshare"}

def _guest(q, body):
    no = _gate(body)
    if no: return no
    peer, gid = body.get("_peer") or {}, str(body.get("as") or "")
    if not _is_ideabot(peer): return {"error": "only the Discord bot service asks here (by the kernel's word for who is calling)"}
    if gid not in L.guest_ids(): return {"error": f"no guest {gid!r}"}
    op, who = body.get("op"), {**peer, "guest": gid, "device": "discord"}
    if op == "ledger": return guest_ledger(gid)
    from . import question
    src = str(body.get("source") or "manual")[:40]
    ops = {"questions": lambda: {"items": question.for_guest(gid)},
           "answer": lambda: question.answer_guest(gid, str(body.get("id") or ""), body.get("choice"), body.get("words"), who, f"{gid}-discord", deliver=body.get("deliver") is not False),
           "decisions_sync": lambda: {"ids": L.sync_decisions(gid, src, [x for x in (body.get("items") or []) if isinstance(x, dict)][:40]), "answered": L.decisions_settled(gid, src)},
           "opinions": lambda: (finance_sweep(), {"items": L.opinions_for(gid, loud_only=True)})[1],
           "opinion": lambda: _opinion_answer(gid, body, who, f"{gid}-discord"), "release": lambda: question.release_guest(gid, str(body.get("id") or ""))}
    if op in ops: return ops[op]()
    if op == "decision_answer":
        did = L.decision_id(src, str(body.get("title") or "").strip()[:160])
        _, err = L.answer_decision(gid, did, "reply", body.get("words"), f"{gid}-discord", via="discord")
        return {"error": err} if err else {"ok": True, "id": did}
    return guest_click(gid, body, who, by=f"{gid}-discord")

ROUTES = {"/api/agent/signoff/waiting": _waiting, "/api/agent/signoff/verify": _verify, "/api/agent/signoff/log": _log, "/api/agent/signoff/guest": _guest}
