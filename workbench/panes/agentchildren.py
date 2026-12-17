"""Read-only monitor of independently running children reported to the dashboard.

The monitor owns no process and never cancels a child when its parent stops.
Terminal attempt journals survive dashboard-card cleanup and server downtime.
"""
from contextlib import ExitStack
import json
from pathlib import Path
import sqlite3
import time

from .completion_outbox import CORRECTION, LOCK_WAIT, STEPS, Outbox, identity_id

from ._live import keep

# Session ids with an unfinished run whose processes are alive, as of the
# last collect(). The reaper keeps those sessions so the run can wake them.
# Kept across a hot reload, so a reload never lets the reaper take such a session.
RUNNING = keep(globals(), "RUNNING", frozenset)
# {(outbox file, journal file): (inode, mtime_ns, size)} of attempt journals whose every card is mailed or settled. Such a
# file is not read again until it changes. Before 17-11 each 2 s pass re-mailed all 6 000 finished cards, and every dead
# card's "nothing reported for N min" differed from its first mail, so 667 of them re-parsed the whole 20 000-row outbox:
# ~100 s a pass, 20+ min under load, and every run wake waited behind it.
SETTLED = keep(globals(), "SETTLED", dict)
# {(outbox file, journals folder): ((inode, mtime_ns, ctime_ns) of the folder, its journals)} from the last walk. Every
# journal write is a rename into the folder (progress._write_card), so while the folder's stamp holds, no journal was
# added, replaced or removed: the pass revisits only the unsettled ones. Before 02-12 each 2 s pass globbed and stat'ed
# all 5 371 journals, 5 125 of them over 7 days old: 4.6 % of a core all day (WAVE16 unit 4).
LISTED = keep(globals(), "LISTED", dict)
# A folder stamp is trusted only when its mtime is older than the walk by this much: a write in the same timestamp tick
# as the walk's stat leaves the mtime unchanged (FAT stamps in 2 s steps, NTFS and ext4 in one clock tick).
RACY_NS = 2_000_000_000
# How long collect's write waits for another writer's lock. Past it the card waits for the next pass (2 s), its journal
# unsettled. It waited 10 s a card before 01-12: one writer's lock held 6 s kept the pass 6.1 s in enqueue.
WRITE_WAIT = 0.25


def from_card(card, store=None, wait=LOCK_WAIT):
    event = _event(card)
    if not event:
        return
    store = store or Outbox()
    try:
        return store.enqueue(**event, wake=card.get("wake") is not False, wait=wait)
    except ValueError:
        return _correct(store, event, wait)


def _event(card):
    """The mail of a finished card; None for a card that sends none."""
    if not card.get("sid") or not card.get("attempt_id") or not card.get("finished") or not card.get("run"):
        return None
    root = Path(card.get("project_root") or ".")
    project = root.name if root.parent.name in {"projects", "competitions"} else "workspace"
    artifacts = [
        str(a.get("path") or a.get("uri") or "") if isinstance(a, dict) else str(a)
        for a in (card.get("artifact_receipts") or card.get("artifact_manifest")
                  or card.get("artifacts") or [])]
    summary = ": ".join(str(x) for x in (card.get("title"), card.get("reason") or
                                         card.get("detail")) if x)
    if card.get("next_action"):
        summary += "\nNext: " + str(card["next_action"])
    return dict(
        project=project, parent_sid=card["sid"], attempt_id=card["attempt_id"],
        source="run:" + card["run"], outcome=card.get("outcome") or "unknown",
        summary=summary,
        artifacts=[a for a in artifacts if a] or [str(root / "registry/runs.jsonl")])


def _correction_id(event):
    return identity_id(event["project"], event["parent_sid"], event["source"], event["attempt_id"], "correction")


def _mailed(read, card):
    """Does the outbox already hold this card's outcome, in its first mail or in the correction of an "unknown"? Then
    from_card would write nothing. One indexed read on the pass's open connection, not a write transaction each: 5 358
    no-op writes made the first pass after a restart 3.5 s of its 4.5 s (01-12)."""
    event = _event(card)
    if not event:
        return True
    first = identity_id(event["project"], str(event["parent_sid"]), event["source"], str(event["attempt_id"]))
    held = dict(read.execute(
        "SELECT id, json_extract(payload,'$.outcome') FROM events WHERE id IN (?,?)", (first, _correction_id(event))))
    return first in held and event["outcome"] in held.values()


def _correct(store, event, wait=LOCK_WAIT):
    """This attempt was already mailed. If that mail was the monitor's
    "unknown" and the real outcome differs, send one correction that says so;
    otherwise the first mail stands."""
    earlier = [r["event"] for r in store.rows_for_attempt(event["attempt_id"])
               if r["event"]["source"] == event["source"]
               and r["event"]["parent_sid"] == event["parent_sid"]]
    if not earlier or any(e["outcome"] == event["outcome"] for e in earlier):
        return None
    if all(e["outcome"] != "unknown" for e in earlier):
        raise ValueError("completion event id already has a different payload")
    return store.enqueue(**dict(event, summary=CORRECTION + event["summary"], event_id=_correction_id(event)),
                         wait=wait)


def _death(card, progress):
    """What the run-liveness check saw, in words an agent can act on."""
    last = card.get("updated")
    text = ("died without a terminal receipt: no reporter, one-liner owner or "
            "descendant process is alive")
    if isinstance(last, (int, float)):
        text += (f" and nothing reported for {max(0, time.time() - last) / 60:.0f} min"
                 f" (grace {progress.grace_window(card) / 60:.0f} min); last report "
                 + time.strftime("%H:%M:%S", time.localtime(last)))
    return text


def _stamp(path):
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, st.st_size


def _journals(directory, box):
    """The journals this pass reads, and whether it walked the folder. An unmoved folder gives its last walk's journals
    less the settled ones; a moved, new or unreadable one is walked."""
    key = (box, str(directory))
    now = time.time_ns()
    try:
        st = directory.stat()
        stamp = (st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        stamp = None
    last = LISTED.get(key)
    if stamp and last and last[0] == stamp:
        return [p for p in last[1] if (box, str(p)) not in SETTLED], False
    paths = list(directory.glob("*.json"))
    if stamp and stamp[1] < now - RACY_NS:
        LISTED[key] = (stamp, tuple(paths))
    else:
        LISTED.pop(key, None)
    return paths, True


def _is_locked(e):
    code = getattr(e, "sqlite_errorcode", None)
    return (code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)) if code is not None else any(w in str(e).lower() for w in ("locked", "busy"))


def collect(store=None, status_dir=None):
    """Mail each finished or dead attempt once. A journal whose cards are all settled is skipped until it changes (SETTLED),
    and an unmoved journals folder is not walked (LISTED); one with a live or undecided card is read on every pass. Each
    phase's time of the pass goes into STEPS as agentchildren.collect.parse / .liveness / .enqueue, beside the whole
    step's."""
    took = dict.fromkeys(("parse", "liveness", "enqueue"), 0.0)
    try:
        with ExitStack() as reads:
            _collect(store, status_dir, took, reads)
    finally:
        for phase, seconds in took.items():
            STEPS["agentchildren.collect." + phase] = (round(seconds, 3), time.time())


def _collect(store, status_dir, took, reads):
    global RUNNING
    from dashboard import progress
    store = store or Outbox()
    directory = Path(status_dir or progress.STATUS_DIR) / ".attempts"
    running = set()
    box = str(store.path)
    seen = set()
    locked = False                        # another writer held the mail file: the rest of this pass mails nothing
    read = None                           # one read connection for the pass, opened at its first finished card
    paths, walked = _journals(directory, box)
    for path in paths:
        key = (box, str(path))
        seen.add(key)
        try:
            began = time.monotonic()
            stamp = _stamp(path)
            if SETTLED.get(key) == stamp:
                took["parse"] += time.monotonic() - began
                continue
            state = json.loads(path.read_text(encoding="utf-8"))
            took["parse"] += time.monotonic() - began
            attempts = state.get("attempts") if isinstance(state, dict) else None
            if not isinstance(attempts, dict):
                continue
            settled = True
            for card in attempts.values():
                if not isinstance(card, dict):
                    continue
                if not card.get("finished"):
                    # Wait for the same evidence the Runs card uses: no member,
                    # descendant or recent report alive. Stale heartbeat and
                    # denied process inspection prove nothing.
                    began = time.monotonic()
                    alive = progress.liveness(card)
                    took["liveness"] += time.monotonic() - began
                    if alive == "alive" and card.get("sid"):
                        running.add(card["sid"])
                    if alive not in {"exited", "reused"}:
                        settled = False
                        continue
                    card = dict(card, finished=True, outcome="unknown", reason=_death(card, progress))
                if locked:
                    settled = False
                    continue
                began = time.monotonic()
                try:
                    try:
                        if read is None:
                            store._schema(WRITE_WAIT)     # so the reader never waits the 10 s default for it
                            read = reads.enter_context(store.reader())
                        if read and _mailed(read, card):
                            continue
                    except sqlite3.Error:
                        read = False      # unreadable: this pass's writes decide, as they did before reads
                    from_card(card, store, WRITE_WAIT)
                except ValueError:
                    pass                  # mailed before with another payload: the first mail stands (_correct)
                except sqlite3.OperationalError as e:
                    if not _is_locked(e):
                        raise
                    locked, settled = True, False   # the journal is read again next pass, and this card mailed then
                finally:
                    took["enqueue"] += time.monotonic() - began
            if settled:
                SETTLED[key] = stamp
            else:
                SETTLED.pop(key, None)
        except (OSError, ValueError, TypeError):
            continue
    for key in [k for k in SETTLED if k[0] == box and k not in seen] if walked else ():
        SETTLED.pop(key, None)            # a removed journal
    RUNNING = frozenset(running)
