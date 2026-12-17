"""The one link his ledger shows for a test copy, and what his verdict does to it (tools/testcopy.py has the rest).

GET /api/testcopy/open?name=<name>: starts the copy if it is down, waits on a small page, then lands in it on whichever door his
browser came in by. Only a page's script knows that door: a route here does not see the Host header. A copy that cannot start says why on
this page and its worker is told (`tell_loop`). A service: ROUTES and no PANE.
"""
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import threading
import time

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
from tools import testcopy as tc                                # noqa: E402

HTML = "text/html; charset=utf-8"
COPY_LINK = re.compile(re.escape(tc.LINK) + r"([a-z0-9][a-z0-9-]{0,47})")
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
WAIT_RELOADS_S = 5
LEDGER_EVERY_S = 300
KEEP_EVERY_S = 20         # the keeper's pace: a row that reaches his ledger has its copy up within this, and a mark (tools/testcopy.py KEEP_S) never lapses while the server runs
TOLD = "Its worker has been told."
TRY_AGAIN = '<p>{told}</p><p><a href="">Try again</a></p>'


def _page(code, title, words, script=""):
    body = (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>'
            f'<body style="font:15px/1.5 system-ui,sans-serif;margin:3em auto;max-width:34em;padding:0 1em;background:#faf9f6;color:#222">'
            f'<p id="testcopy-open">{html.escape(words)}</p>{script}').encode("utf-8")
    return code, HTML, body, NO_STORE


def _open(q):
    name = (q.get("name") or [""])[0]
    record = tc.read(name)
    if not record:
        return _page(404, "Test copy", "There is no test copy by that name. Its worker has to bring it again.")
    branch = record.get("branch") or name
    title = f"Test copy: {branch}"
    first = time.time() - tc._mtime(tc._open_path(name)) > WAIT_RELOADS_S      # the waiting page reloads every second: one click, one line
    tc.opened(name)
    run = tc.running(name)
    if run.get("ready") and tc.door_answers(run.get("door") or record.get("door")):
        if run.get("no_merge"):
            tell_loop(name, run["no_merge"])
        _click(name, first, "opened", no_merge=bool(run.get("no_merge")))
        here, far = tc.door_urls(tc.read(name) or record)
        go = json.dumps({"here": here, "far": far or here}).replace("<", "\\u003c")
        return _page(200, title, f"Opening the test copy of {branch}.",
                     f"<script>(function(){{var u={go},h=location.hostname;location.replace(h==='127.0.0.1'||h==='localhost'||h==='[::1]'?u.here:u.far)}})()</script>")
    why = tc.error_of(name)
    if why:                     # read once: his next click tries again, a branch that merges by then opens
        _clear_error(name)
    elif not run:
        why = tc.start(name).get("error", "")
    if why:
        told = tell_loop(name, why)
        _click(name, True, "said why", why=why[:200])
        return _page(503, title, f"The test copy of {branch} did not start: {why}", TRY_AGAIN.format(told=html.escape(told)))
    _click(name, first, "starting")
    return _page(200, title, _waiting_words(name, record, tc.running(name)), "<script>setTimeout(function(){location.reload()},300)</script>")


def _waiting_words(name, record, run):
    """A cold start can take a minute and a half when its seed builds a ledger: he sees it move and how long to expect."""
    so_far = max(0, int(time.time() - float(run.get("started") or time.time())))
    last = tc.last_start_s(name)
    return (f"Starting the test copy of {record.get('branch') or name}: {so_far} s so far" + (f", last time it took {last:.0f} s." if last >= 3 else ".") + " It opens by itself; nothing to do here.")


def _click(name, first, result, **more):
    """A click and what it got: the server log has no line for a request, so this is the only record of what he met."""
    if not first:
        return
    tc._log(name, f"click: {result}" + "".join(f" {k}={v}" for k, v in more.items()))
    tc._fleet(name, "click", outcome="ok" if result != "said why" else "failure", detail=result, **{k: v for k, v in more.items() if k == "why"})


def tell_loop(name, why):
    """His click met a copy that cannot be what it should: its worker hears it, or the pane that owns the task when the worker cannot take it. Once for each commit and reason. What the page may say about it."""
    key = hashlib.sha256(f"{tc.read(name).get('sha')}|{why[:80]}".encode()).hexdigest()[:16]        # the head of it: a seed's traceback ends in this start's own paths
    mark = tc.home() / f"{name}.told"
    try:
        if mark.read_text(encoding="utf-8") == key:
            return TOLD
    except OSError:
        pass
    row = _row_with_copy(name)
    tc._fleet(name, "cannot-open", outcome="failure", detail=why[:280])
    if not row:
        return ""
    record = tc.read(name)
    text = (f"Your test copy {name} of {record.get('branch')} {str(record.get('sha'))[:8]} is broken on the owner's ledger: {why}\n"
            f"Fix the branch (a conflict: merge main into it), then `python workbench/delegate.py testcopy {record.get('branch')}` again, with the seed it had. His row opens the new commit. Nothing else changes.")
    from . import signoff
    from .completion_outbox import Outbox
    if row.get("cancelled") or signoff._to_worker(row, text):
        Outbox().enqueue(project=row["project"], parent_key=row["parent_key"], parent_sid=row.get("parent_sid") or "", attempt_id=f"{row['child_key']}:testcopy:{key}", outcome="failure",
                         source="delegate:" + row["child_key"], summary=text + f"\n\nIts worker cannot take this ({row['child_key']}): start one on it, or tell him.", wake=True)
    mark.write_text(key, encoding="utf-8")
    return TOLD


def _row_with_copy(name):
    """The task whose report links this copy, newest first; {} for none, and when the server is not around this module."""
    try:
        from . import agent as A
    except ImportError:
        return {}
    m = A._children()
    with m.lock:
        rows = [dict(r) for r in m.records.values() if r.get("delegate")]
    rows = [r for r in rows if copy_of(r).get("name") == name]      # a report may lead with a page that links its copy
    rows.sort(key=lambda r: float(r["delegate"].get("ready_at") or 0), reverse=True)
    return rows[0] if rows else {}


_LEDGER = {"at": 0.0}
_KEEP = {"at": 0.0}
_KEEPING = threading.Lock()


def on_ledger(monitor):
    """The copies whose rows are on his ledger, awaiting his sign-off (Later rows too: he comes back to them)."""
    from . import signoff
    with monitor.lock:
        rows = [dict(r) for r in monitor.records.values() if r.get("delegate")]
        waiting = [r for r in rows if signoff.word(monitor.records[r["child_key"]], monitor.records) == signoff.AWAITING]
    return [name for name in dict.fromkeys(copy_of(r).get("name") for r in waiting) if name]       # behind a report page too: report chat status's row links its page first


def keep_due(now=None):
    return (time.time() if now is None else now) - _KEEP["at"] >= KEEP_EVERY_S


def keeper_here():
    """Only the live server keeps his ledger's copies: a copy's own server shows fake rows, and a scratch server's rows are a probe's."""
    return not os.environ.get("WB_TESTCOPY") and not os.environ.get("WB_SCRATCH_TOKEN")


def keep_ledger(monitor, now=None):
    """Every copy on his ledger is up when he clicks it ("i dont see why test copy needs 13s to open? i want it instant"). The names it started."""
    _KEEP["at"] = time.time() if now is None else now
    if not keeper_here() or not _KEEPING.acquire(blocking=False):
        return []
    try:
        return tc.keep(on_ledger(monitor))
    finally:
        _KEEPING.release()


def ledger_watch_due(now=None):
    return (time.time() if now is None else now) - _LEDGER["at"] >= LEDGER_EVERY_S


def watch_ledger(monitor, now=None):
    """A row on his ledger whose copy main has overtaken: its worker hears before he clicks. A sibling's Pass moves main at any time (05-11: "report chat status"), so a bring-time check is not enough."""
    _LEDGER["at"] = time.time() if now is None else now
    told = []
    for name in on_ledger(monitor):
        why = tc.merge_problem(name)
        if why and tc.read(name):
            tell_loop(name, why)
            told.append(name)
    return told


def _clear_error(name):
    try:
        (tc.home() / f"{name}.error").unlink(missing_ok=True)
    except OSError:
        pass


def _named(links):
    for link in links:
        name = tc.name_of(link)
        if name and tc.read(name):
            return name
    return ""


def brought_by(report, link):
    """The copy a report brings to his ledger, as its link; "" for none. Read once when it is brought and kept on the row (`ready_copy`), from the report and from the page it leads with, because the worker's
    last message moves on: a [quiet] turn after the report left his Pass with no copy to record for ("ledger rows2 just took 7-8 seconds", no Pass on record for its commit)."""
    from . import annotate, signoff
    name = _named([link or "", *signoff.links(report or "")])
    if name:
        return tc.LINK + name
    rel = annotate._rel_of(link or "")
    try:
        words = annotate._page(rel)[0].read_text(encoding="utf-8", errors="replace") if rel else ""    # the shell's own door to a page: inside the workspace, no secret
    except (OSError, ValueError):
        return ""
    name = _named(tc.LINK + got for got in COPY_LINK.findall(words))
    return tc.LINK + name if name else ""


def copy_of(r):
    """The test copy this ledger row's report brought, as {name, branch, sha}; {} for a row with none. The report may lead with a page that links it."""
    from . import signoff
    d = r.get("delegate") or {}
    name = _named([d.get("ready_link") or "", d.get("ready_copy") or "", *signoff.links(r.get("last_text") or "")])
    if not name:
        return {}
    record = tc.read(name)
    return {"name": name, "branch": record.get("branch", ""), "sha": record.get("sha", "")}


def unlinked(r):
    """A copy this row's worker brought up and has not been judged, when its report and page name none: his Pass cannot record for a commit the report never showed him, and the owner must hear so
    (05-11: his Pass of agent pane head found no copy and only "signed off" reached the front pane). {name, branch, sha}, or {}."""
    key = r.get("child_key") or ""
    found = [got for got in map(tc.read, tc.names()) if key and got.get("worker") == key and not got.get("verdict")]
    if not found:
        return {}
    got = max(found, key=lambda x: x.get("brought") or 0)
    return {"name": got["name"], "branch": got.get("branch", ""), "sha": got.get("sha", "")}


def _pane_file(rel):
    """Is this a file main's pane check judges (tools/githooks/pane_pass.py covered)?"""
    guard = str(_ROOT / "tools" / "githooks")
    if guard not in sys.path:
        sys.path.insert(0, guard)
    import pane_pass
    return pane_pass.covered(rel)


def ready_copy(r, report, link, child=None):
    """(copy link, problem) for a report being brought to his ledger: the copy the report or its page names, else the worker's own unjudged copy, so that his Pass on a page lands on
    the copy and not nowhere (orchestration bugs A, 17-11: the Pass landed on a report page, safe_merge refused, he passed twice). A branch of the task that changes what a browser draws
    and has no copy, and no pixel diff that says it draws the same, is refused here, not at the merge: `delegate.py testcopy <branch>` first."""
    got = brought_by(report, link)
    if got:
        return got, ""
    stray = unlinked(r)
    if stray:
        return tc.LINK + stray["name"], ""
    from . import mate
    from tools import sees_diff
    try:
        sha, branch = tc.branch_of(mate.own_commits(r, report, child))
        files = tc.branch_files(sha) if sha else []
    except (OSError, RuntimeError):
        return "", ""
    if not sha or files is None or tc.nothing_to_see(files) or sees_diff.same_for(sha):
        return "", ""
    shown = [f for f in tc.he_sees(files) if _pane_file(f)]
    if not shown:
        return "", ""
    return "", f"its branch {branch} changes what a browser draws ({shown[0]}) and has no test copy for him to pass: `delegate.py testcopy {branch}` and report with the copy's link"


def passed(r, peer=None):
    """His Pass: on record for the check on main (tools/githooks/pane_pass.py), the copy stops soon after. The {branch, sha} for the front pane's merge, {} for a row with no copy."""
    copy = copy_of(r)
    if not copy:
        try:
            stray = unlinked(r)     # the worker's own copy that no link of the report names: his Pass on its page counts for it (orchestration bugs A, 17-11: he passed twice)
        except Exception:           # noqa: BLE001 - the Pass stands; _copy_passed says the rest
            stray = {}
        copy = {"name": stray["name"], "branch": stray["branch"], "sha": stray["sha"]} if stray else {}
    if not copy:
        return {}
    record = tc.verdict(copy["name"], "pass")
    from . import human
    tc.record_pass(record, task=(r.get("delegate") or {}).get("name") or "", worker=r.get("child_key") or "", proof={"who": human.proof(peer)})
    return copy


def review_problem(r, asked):
    """Why a blind review asked at this time cannot clear this row's copy; "" when it can, or when the row has none. It clears the commit it saw, not a later one."""
    copy = copy_of(r)
    if copy and float(tc.read(copy["name"]).get("brought") or 0) > float(asked or 0):
        return f"its test copy took a new commit ({copy['sha'][:8]}) after that review was asked: ask it again with `delegate.py send <review> --review-again \"...\"`"
    return ""                                       # a task with no bucket is no look of his (panes/task.py): the review's record stands for any file (tools/githooks/pane_pass.py)


def cleared(r, review, by):
    """A blind review on the copy cleared a task with no bucket of his (panes/task.py): on record for the check on main in place of his Pass, and the copy stops soon after."""
    copy = copy_of(r)
    if not copy:
        return {}
    from tools import sees_diff
    record = tc.verdict(copy["name"], tc.AUTO)
    same = sees_diff.same_for(copy["sha"])            # the check on main reads it off this row: a screen's files stand on it, Python does without
    proof = {"review": review, "by": by, **({"sees": {k: same.get(k) for k in ("sha", "main", "same", "at", "views")}} if same else {}), "no_bucket": True}
    tc.record_pass(record, task=(r.get("delegate") or {}).get("name") or "", worker=r.get("child_key") or "", proof=proof, kind=tc.AUTO)
    return copy


def judged(r, kind):
    """His Fail, Later or Drop: the copy stops soon after, and his next click starts it again."""
    copy = copy_of(r)
    if copy:
        tc.verdict(copy["name"], kind)
    return copy


def undone(r):
    """His undo of a Pass or a Drop: the copy waits for him again, and a Pass stops counting at once."""
    copy = copy_of(r)
    if copy:
        record = tc.read(copy["name"])
        if (record.get("verdict") or {}).get("kind") == "pass":
            tc.unrecord_pass(record, task=(r.get("delegate") or {}).get("name") or "", worker=r.get("child_key") or "")
        tc.verdict(copy["name"], "")
    return copy


ROUTES = {"/api/testcopy/open": _open}
