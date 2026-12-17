"""Durable completion mail. Receipt and provider wake-up are separate operations.

SQLite commits the event before delivery and the destination receipt before an
acknowledgement. A lost acknowledgement can repeat delivery, never the receipt.
Only the server owns delivery; importing this module starts no thread or model.

A pane's state never waits on this file ("my whole workbench crashed"; each read ran CREATE TABLE under the
pane's lock, with a 10 s lock wait). The schema and WAL go in once per file; a read is read-only with a short wait and holds
no session lock; a request hands its replay to one background thread (`expose_soon`).
"""
from contextlib import contextmanager
import hashlib, json, os, sqlite3, threading, time
from pathlib import Path

from ._live import keep

MAX_ATTEMPTS = 8
MAX_DELAY = 300
# A sweep ends many runs within seconds. Wake once the session's mail has been
# quiet this long, or once the oldest has waited COLLAPSE_MAX, whichever first.
COLLAPSE_QUIET = 10
COLLAPSE_MAX = 60
WAKE_LINES = 40
WAKE_TTL = 7 * 86400        # unread wake=1 rows older than 7 days are ancient orphans, never scanned or woken
STUCK_FLUSH_S = 120.0       # bounded interval for flushing exhausted received-IS-NULL critical wakes for live panes
ABSENT_GRACE = 30.0         # transient-absence grace (e.g. mid-_swap) before silencing a missing-pane wake
CRITICAL_WAKE_SOURCES = ("delegate:", "colab-queue-alert", "watcher:colab-idle-burn")
RUNS_URL = "http://127.0.0.1:8380/#{project}/runs"
CORRECTION = 'Corrects the earlier "unknown" for this run. '
# An automatic turn pings the owner only when the agent says @user (session._heed; the owner, 2026-10-09).
# His answer to a letter is his own words, so that wake pings like any reply to him.
# The tag alone since 24-11 (P0 context detox, ARCHAEOLOGY.md C3): what it means is said once in every provider's start text
# (agent_policy.QUIET_TURN_RULE). The "(Quiet turn:" and "(Background event for your task:" heads stay: transcript.js and
# tools/injected_text.py strip a wake's close by them.
QUIET_RULE = "(Quiet turn: [quiet-turn])"
# A delegated worker has no the owner to stay quiet for: its own background job ending is a step in its task, and
# QUIET_RULE made two workers answer [quiet] and stop with the deliverable unwritten (31-10, wb-example123).
READ_TIMEOUT = 1.0          # a read gives up quickly: the tick comes back in 2 s, the mail stays on disk
LOCK_WAIT = 10              # how long a writer waits for another writer's lock (agentchildren.collect waits less)
PUMP_WAIT = 1.0             # pump() lock wait: short so SQLite contention never trips SLOW_STEP (5 s)
PUMP_BUDGET = 3.5           # max wall seconds per pump() sweep before yielding to the next 2 s tick
EXPOSE_WAIT = 0.1           # how long a request waits for its replay, so a fresh notice lands in this very answer
EXPOSE_STUCK = 1.0          # with the replay thread busy this long, a request does not wait at all
EXPOSE_FRESH_S = 6.0        # a session the mail loop (a pass every ~2 s) exposed this recently needs no request read
WORKER_QUIET_RULE = "(Background event for your task: [quiet-turn]; carry on with your brief.)"


def role(session):
    """roles.of_session; an unreadable registry counts as front."""
    try: from . import roles; return roles.of_session(session)
    except Exception: return "front"


def _is_review(session):
    """True when session is a blind review helper: never injected with [quiet-turn]."""
    try: from . import delegation; return delegation.is_review_session(session)
    except Exception: return False


def quiet_rule(session):
    """The rule closing an automatic turn: a worker's carries on with the brief, a blind review gets none, every other pane's may stay quiet."""
    if _is_review(session): return ""
    return WORKER_QUIET_RULE if role(session) in ("worker", "ask") else QUIET_RULE


def default_path():
    return Path(os.environ.get("WORKBENCH_COMPLETION_DB") or
                Path.home() / ".claude/workbench-agent/completions.sqlite3")


_SCHEMA = keep(globals(), "_SCHEMA", dict)              # {path: (device, inode, SCHEMA_V)} of files whose schema is in place
# Raised when the schema gains an index, so a hot-reloaded server puts it into a file it already set up.
SCHEMA_V = 3
_SCHEMA_LOCK = keep(globals(), "_SCHEMA_LOCK", threading.Lock)


def identity_id(*identity):
    """The event id of a mail: the same identity is the same mail, sent once."""
    return hashlib.sha256(json.dumps(list(identity)).encode()).hexdigest()


def _locked(exc):
    return isinstance(exc, sqlite3.OperationalError) and (
        (getattr(exc, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        or "locked" in str(exc).lower() or "busy" in str(exc).lower())


def _decode_rows(rows):
    out = []
    for r in rows:
        try: ev = json.loads(r["payload"])
        except (ValueError, TypeError): continue
        if isinstance(ev, dict): out.append(dict(r, event=ev))
    return out


class Outbox:
    def __init__(self, path=None, clock=time.time):
        self.path = Path(path) if path is not None else default_path()
        self.clock = clock

    def _file_id(self):
        try: st = os.stat(self.path); return st.st_dev, st.st_ino
        except OSError: return None

    def _schema_id(self):
        file = self._file_id()
        return file and (*file, SCHEMA_V)

    def _schema(self, wait=LOCK_WAIT):
        """Tables, index and WAL: once per file (a replaced file gets them again), never on each connection."""
        key = str(self.path)
        if _SCHEMA.get(key) and _SCHEMA[key] == self._schema_id(): return
        with _SCHEMA_LOCK:
            if _SCHEMA.get(key) and _SCHEMA[key] == self._schema_id(): return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, timeout=wait)
            try:
                try: db.execute("PRAGMA journal_mode=WAL")       # readers no longer wait for a writer
                except sqlite3.OperationalError: pass            # held lock: rollback journal still works
                with db:
                    db.execute("""CREATE TABLE IF NOT EXISTS events (
                        id TEXT PRIMARY KEY, payload TEXT NOT NULL, created REAL NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
                        error TEXT NOT NULL DEFAULT '', received REAL, recipient TEXT,
                        unread INTEGER NOT NULL DEFAULT 1, wake INTEGER NOT NULL DEFAULT 1)""")
                    db.execute("""CREATE TABLE IF NOT EXISTS controls (
                        project TEXT, key TEXT, blocked INTEGER NOT NULL,
                        PRIMARY KEY(project, key))""")
                    # Exclude retained receipts/exhausted retries; due bounds future mail.
                    db.execute(f"""CREATE INDEX IF NOT EXISTS events_pending_due ON events(due)
                                   WHERE received IS NULL AND attempts < {MAX_ATTEMPTS}""")
                    # rows_for_attempt: agentchildren._correct asks once per dead card. A full scan each took 15 ms
                    # over 21 000 rows, 10 s of the first collect pass after a restart (18-11).
                    db.execute("CREATE INDEX IF NOT EXISTS events_attempt ON events(json_extract(payload,'$.attempt_id'))")
                    # The mail loop's reads every 2 s (02-12, 33 000 rows): wakeable and rows_since each scanned the whole
                    # table (12 and 9 ms a pass) and the minute's full read parsed every row (270 ms, 98 MB) to keep the
                    # open panes' mail; rows_for (expose_soon, a pane met for the first time) scanned with json_extract.
                    db.execute("""CREATE INDEX IF NOT EXISTS events_wakeable ON events(created,id)
                                   WHERE wake=1 AND unread=1""")
                    db.execute("CREATE INDEX IF NOT EXISTS events_received ON events(received,attempts)")
                    db.execute("CREATE INDEX IF NOT EXISTS events_key ON events(json_extract(payload,'$.parent_key'))")
                    db.execute("CREATE INDEX IF NOT EXISTS events_sid ON events(json_extract(payload,'$.parent_sid'))")
            finally:
                db.close()
            _SCHEMA[key] = self._schema_id()

    @contextmanager
    def db(self, wait=LOCK_WAIT):
        """A writer's connection. Another writer's lock held past `wait` s raises sqlite3.OperationalError."""
        self._schema(wait)
        db = sqlite3.connect(self.path, timeout=wait)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def reader(self, timeout=READ_TIMEOUT):
        """A read: no schema, no write lock, a short wait. A locked file raises sqlite3.OperationalError soon."""
        try: self._schema(timeout)
        except sqlite3.OperationalError:
            if self._file_id() is None: raise
        db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
        db.row_factory = sqlite3.Row
        try: yield db
        finally: db.close()

    def enqueue(self, *, project, parent_key="", parent_sid="", attempt_id,
                outcome, summary, artifacts=(), source="child", event_id=None, wake=True, wait=LOCK_WAIT):
        if not (parent_key or parent_sid) or not attempt_id:
            raise ValueError("completion needs a destination and an attempt id")
        if outcome not in {"success", "failure", "cancelled", "unknown"}:
            raise ValueError("invalid completion outcome")
        payload = dict(project=str(project), parent_key=str(parent_key),
                       parent_sid=str(parent_sid), attempt_id=str(attempt_id),
                       outcome=outcome,
                       # a worker's report is the message itself (delegation.py)
                       summary=str(summary)[:4200 if str(source).startswith("delegate:") else 1200],
                       artifacts=[str(x)[:500] for x in artifacts][:12], source=str(source))
        event_id = event_id or identity_id(payload["project"], payload["parent_key"] or payload["parent_sid"], source,
                                           str(attempt_id))
        if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128:
            raise ValueError("invalid completion event id")
        payload["event_id"] = event_id
        encoded = json.dumps(payload, sort_keys=True)
        wake_flag = 1 if (wake is None or wake) else 0
        with self.db(wait) as db:
            db.execute("INSERT OR IGNORE INTO events(id,payload,created,wake) VALUES(?,?,?,?)",
                       (event_id, encoded, self.clock(), wake_flag))
            old = db.execute("SELECT payload FROM events WHERE id=?", (event_id,)).fetchone()
            if old[0] != encoded:
                previous = json.loads(old[0])
                # A key-only destination may become known between two helper
                # invocations. Keep the original durable event and its receipt.
                if not previous["parent_sid"] and dict(previous, parent_sid=payload["parent_sid"]) == payload:
                    return previous
                raise ValueError("completion event id already has a different payload")
        return payload

    def rows(self):
        with self.reader() as db: return _decode_rows(db.execute("SELECT * FROM events ORDER BY created,id"))

    def rows_for(self, session):
        """This session's mail, without parsing everybody's. A superset of `matches`; `expose` applies that."""
        return self.rows_to({str(session.key), str(session.sid or "\0")})

    def rows_to(self, dests):
        """The mail whose parent_key or parent_sid is one of `dests`: the open panes' mail, without parsing the rest."""
        dests = sorted(dests)
        if not dests: return []
        marks = ",".join("?" * len(dests))
        with self.reader() as db:
            return _decode_rows(db.execute(f"SELECT * FROM events WHERE json_extract(payload,'$.parent_key') IN ({marks}) OR json_extract(payload,'$.parent_sid') IN ({marks}) ORDER BY created,id", dests + dests))

    def rows_since(self, rowid, received):
        """Rows added after `rowid`, rows the pump still tries, and rows received at or after `received`, plus max rowid."""
        with self.reader() as db:
            rows = _decode_rows(db.execute(f"SELECT rowid AS _rowid, * FROM events WHERE rowid>? OR received>=? OR (received IS NULL AND attempts < {MAX_ATTEMPTS}) ORDER BY created,id", (rowid, received)))
            top = db.execute("SELECT max(rowid) FROM events").fetchone()[0] or 0
        return rows, top

    def rows_for_attempt(self, attempt_id):
        """One attempt's mail, without parsing everybody's (agentchildren._correct)."""
        with self.reader() as db:
            return _decode_rows(db.execute("SELECT * FROM events WHERE json_extract(payload,'$.attempt_id')=? ORDER BY created,id", (str(attempt_id),)))

    def wakeable(self):
        """Unread mail that may still start one automatic turn, excluding >WAKE_TTL orphans and unaddressed rows."""
        with self.reader() as db:
            rows = _decode_rows(db.execute("SELECT * FROM events WHERE wake=1 AND unread=1 AND created>=? ORDER BY created,id", (self.clock() - WAKE_TTL,)))
        return [r for r in rows if r["event"].get("parent_key") or (str(r["event"].get("source") or "").startswith(("run:", "shell:", "open:")) and r["event"].get("parent_sid"))]

    def expire_wake(self):
        """Silence wake=1 rows older than WAKE_TTL so ancient orphans leave the partial index."""
        with self.db() as db:
            return db.execute("UPDATE events SET wake=0 WHERE wake=1 AND unread=1 AND created<?", (self.clock() - WAKE_TTL,)).rowcount

    def woken(self, attempt_ids):
        """Events for these attempts whose one wake is spent or withheld."""
        if not attempt_ids: return []
        marks = ",".join("?" * len(attempt_ids))
        with self.reader() as db:
            return [r["event"] for r in _decode_rows(db.execute(f"SELECT payload FROM events WHERE wake=0 AND json_extract(payload,'$.attempt_id') IN ({marks})", list(attempt_ids)))]

    def _pending(self, now, event_id=None):
        query = f"SELECT * FROM events WHERE received IS NULL AND attempts < {MAX_ATTEMPTS} AND due<=?" + (" AND id=?" if event_id is not None else "")
        args = (now, event_id) if event_id is not None else (now,)
        with self.reader() as db:
            return _decode_rows(db.execute(query + " ORDER BY created,id", args))

    def block(self, project, key, blocked=True):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO controls VALUES(?,?,?)", (project, key, int(blocked)))
            if blocked:
                # Indexed UPDATE (events_key), never a full-table scan + json.loads under the write lock (04-12).
                db.execute("UPDATE events SET wake=0 WHERE wake=1 AND unread=1 AND json_extract(payload,'$.parent_key')=? AND json_extract(payload,'$.project')=?", (key, project))

    def blocked(self, project, key):
        with self.reader() as db:
            row = db.execute("SELECT blocked FROM controls WHERE project=? AND key=?", (project, key)).fetchone()
            return bool(row and row[0])

    def unblock(self, project, key):
        """A send lifts the stop's hold on automatic turns; a locked file never fails the send."""
        try:
            if self.blocked(project, key): self.block(project, key, False)
        except sqlite3.Error: pass

    def known(self, event_id):
        """Did this outbox ever issue the id? A read that fails says no (prompt_from.py)."""
        try:
            with self.reader() as db: return db.execute("SELECT 1 FROM events WHERE id=?", (event_id,)).fetchone() is not None
        except sqlite3.Error: return False

    def wakeable_ids(self, project, key, timeout=READ_TIMEOUT):
        with self.reader(timeout) as db:
            return [r[0] for r in db.execute("SELECT id FROM events WHERE wake=1 AND unread=1 AND json_extract(payload,'$.parent_key')=? AND json_extract(payload,'$.project')=?", (str(key), str(project))).fetchall()]

    def silence(self, event_id, wait=LOCK_WAIT, before=None):
        with self.db(wait) as db:
            if before is None: db.execute("UPDATE events SET wake=0 WHERE id=?", (event_id,))
            else: db.execute("UPDATE events SET wake=0 WHERE id=? AND wake=1 AND created<=?", (event_id, before))

    def silence_if_blocked(self, project, key, event_id, wait=LOCK_WAIT):
        with self.db(wait) as db:
            db.execute("UPDATE events SET wake=0 WHERE id=? AND EXISTS (SELECT 1 FROM controls WHERE project=? AND key=? AND blocked!=0)", (event_id, str(project), str(key)))

    def restore_stop_handoff(self, project, key, *, event_ids=(), since=None, wait=PUMP_WAIT):
        """Re-arm unread wake=0 rows in `event_ids` or critical rows created since `since` while unblocked."""
        ids = [str(i) for i in (event_ids or ()) if i]
        if not ids and since is None: return 0
        proj, pkey, id_set = str(project), str(key), set(ids)
        with self.db(wait) as db:
            row = db.execute("SELECT blocked FROM controls WHERE project=? AND key=?", (proj, pkey)).fetchone()
            if row and row[0]: return 0
            match = ([f"id IN ({','.join('?' * len(ids))})"] if ids else []) + (["created >= ?"] if since is not None else [])
            args = [pkey, proj] + ids + ([float(since)] if since is not None else [])
            rows = _decode_rows(db.execute(f"SELECT id, payload FROM events WHERE wake=0 AND unread=1 AND json_extract(payload,'$.parent_key')=? AND json_extract(payload,'$.project')=? AND ({' OR '.join(match)})", args))
            to_wake = [r["id"] for r in rows if r["id"] in id_set or _is_critical_wake(r["event"].get("source"))]
            if to_wake: db.executemany("UPDATE events SET wake=1 WHERE id=? AND wake=0 AND unread=1", [(i,) for i in to_wake])
        return len(to_wake)

    def receive(self, event_id, recipient, wait=LOCK_WAIT):
        with self.db(wait) as db:
            db.execute("UPDATE events SET received=?,recipient=?,error='' WHERE id=? AND received IS NULL", (self.clock(), recipient, event_id))
            row = db.execute("SELECT recipient FROM events WHERE id=?", (event_id,)).fetchone()
            if not row or row[0] != recipient: raise ValueError("completion has another destination")
        return {"ok": True, "received": True, "event_id": event_id, "recipient": recipient}

    def claim_wake(self, event_id):
        # At most one automatic turn, even if the server dies inside send(); an ambiguous wake stays unread.
        with self.db() as db:
            return db.execute("UPDATE events SET wake=0 WHERE id=? AND wake=1 AND unread=1", (event_id,)).rowcount == 1

    def read(self, event_id):
        ids = [event_id] if isinstance(event_id, str) else list(event_id)
        with self.db() as db: db.executemany("UPDATE events SET unread=0 WHERE id=?", [(i,) for i in ids])

    def pump(self, deliver, *, event_id=None, wait=PUMP_WAIT):
        """One bounded sweep. Reserve each attempt BEFORE calling the transport."""
        now = self.clock()
        pending, began = self._pending(now, event_id), time.monotonic()
        for row in pending:
            if event_id is None and time.monotonic() - began >= PUMP_BUDGET:
                break
            delay = min(MAX_DELAY, 2 ** (row["attempts"] + 1))
            try:
                with self.db(wait) as db:
                    claimed = db.execute("""UPDATE events SET attempts=attempts+1,due=?
                        WHERE id=? AND attempts=? AND due<=? AND received IS NULL""",
                        (now + delay, row["id"], row["attempts"], now)).rowcount
            except sqlite3.OperationalError as exc:
                if _locked(exc): break
                raise
            if not claimed:
                continue
            try:
                answer = deliver(row["event"])
                if not answer or not answer.get("received") or answer.get("event_id") != row["id"]:
                    raise RuntimeError("destination retained the result; receipt pending")
                self.receive(row["id"], answer["recipient"], wait=wait)
            except Exception as exc:
                if _locked(exc): break
                try:
                    with self.db(wait) as db:
                        db.execute("UPDATE events SET error=? WHERE id=?", (str(exc)[:300], row["id"]))
                except sqlite3.OperationalError as err:
                    if _locked(err): break
                    raise

    def requeue_stuck(self, *, parent_keys=None, event_ids=None, max_age=WAKE_TTL,
                      include_silenced=False, sources=CRITICAL_WAKE_SOURCES, wait=PUMP_WAIT):
        """Reset stuck received-IS-NULL (and optionally silenced unread) rows for bounded retry, skipping blocked panes."""
        now, pk_filter = self.clock(), (set(parent_keys) if parent_keys is not None else None)
        where, args = ["created >= ?"], [now - max_age]
        if event_ids is not None:
            ids = list(event_ids)
            if not ids: return {"requeued_unreceived": 0, "rewoken_silenced": 0}
            where.append(f"id IN ({','.join('?' * len(ids))})"); args.extend(ids)
        where.append("(received IS NULL OR (wake = 0 AND unread = 1))" if include_silenced else "received IS NULL AND attempts >= ?")
        if not include_silenced: args.append(MAX_ATTEMPTS)
        requeued = rewoken = 0
        with self.db(wait) as db:
            blocked = {(r["project"], r["key"]) for r in db.execute("SELECT project, key FROM controls WHERE blocked != 0").fetchall()}
            for row in _decode_rows(db.execute(f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY created, id", args)):
                ev = row["event"]
                proj, pkey = str(ev.get("project") or ""), str(ev.get("parent_key") or "")
                if (sources and not str(ev.get("source") or "").startswith(tuple(sources))) or (pk_filter is not None and pkey not in pk_filter) or (pkey and (proj, pkey) in blocked):
                    continue
                if row["received"] is None:
                    db.execute("UPDATE events SET attempts=0, due=?, error='', wake=? WHERE id=? AND received IS NULL",
                               (now, 1 if row["unread"] else row["wake"], row["id"]))
                    requeued += 1
                elif include_silenced and row["wake"] == 0 and row["unread"] == 1:
                    db.execute("UPDATE events SET wake=1 WHERE id=? AND wake=0 AND unread=1", (row["id"],))
                    rewoken += 1
        return {"requeued_unreceived": requeued, "rewoken_silenced": rewoken}


def _is_critical_wake(source): return str(source or "").startswith(CRITICAL_WAKE_SOURCES)


def matches(event, session):
    # A run card carries the provider session id its process inherited (names one conversation across project dirs).
    src, psid = str(event.get("source") or ""), event.get("parent_sid")
    if src.startswith("run:") and psid: return psid == session.sid
    if event.get("project") != session.pid: return False
    # Delegated worker reports and urgent Colab alerts belong to their parent pane key even after sid rotation.
    if _is_critical_wake(src) and event.get("parent_key"): return event.get("parent_key") == session.key
    return psid == session.sid if psid else event.get("parent_key") == session.key


# Mail that is not a run's outcome: a background job that ended (shellwake),
# a run left open, a delegated worker's report, or the owner's reply to a letter
# (letters.py), autoreload telling the author of a change that never went live (_reloadwatch.py), or the watcher's early
# warning about memory (tools/watcher/watcher.py) and the queue's failed start (panes/memqueue.py).
# Its summary is the whole message.
TOLD = ("shell:", "open:", "delegate:", "letter:", "autoreload:", "watcher:")


def result_text(event):
    if event["source"].startswith(TOLD): return event["summary"]
    text = f"Run {event['attempt_id']}: {event['outcome']} — {event['summary']}"
    return text + ("\nArtifacts: " + ", ".join(event["artifacts"]) if event["artifacts"] else "")


def _run_line(event):
    if event["source"].startswith(TOLD): return event["summary"]
    run = event["source"][4:] if event["source"].startswith("run:") else ""
    head = f"{run} (attempt {event['attempt_id']})" if run else f"Run {event['attempt_id']}"
    return f"{head}: {event['outcome']} — {event['summary']}"


def wake_text(events):
    """One automatic prompt for every run that ended since the last wake.
    Worker reports (delegation.py) are kept whole, one after another."""
    reports = [e for e in events if e["source"].startswith("delegate:")]
    if reports:
        rest = [e for e in events if not e["source"].startswith("delegate:")]
        return "\n\n---\n\n".join([e["summary"] for e in reports] + ([wake_text(rest)] if rest else []))
    if len(events) == 1:
        lines = [_run_line(events[0])]
    else:
        lines = [f"{len(events)} runs ended:"]
        lines += ["- " + _run_line(e).replace("\n", " · ") for e in events[:WAKE_LINES]]
        if len(events) > WAKE_LINES:
            lines.append(f"- and {len(events) - WAKE_LINES} more; see the Runs pane")
    runs = sorted({(e["project"], e["source"][4:]) for e in events if e["source"].startswith("run:")})
    for project in sorted({p for p, _ in runs}):
        cards = [r for p, r in runs if p == project]
        lines.append("Runs pane: " + RUNS_URL.format(project=project) + (
            f" · card dashboard/status/{cards[0]}.json" if len(cards) == 1 else ""))
    if len(events) == 1 and events[0]["artifacts"]:
        lines.append("Artifacts: " + ", ".join(events[0]["artifacts"]))
    return "\n".join(lines)


def _seen(session):
    """The notices this session already shows. Reads its log, once, without its lock."""
    seen = getattr(session, "_completion_seen", None)
    if seen is not None:
        return seen
    seen = {e.get("completion_id") for e in list(session.events)}
    if session.log:
        try: text = session.log.read_text(encoding="utf-8", errors="replace")
        except OSError: text = ""
        for line in text.splitlines():
            if "completion_id" not in line:   # only a notice line can carry one: Home's 12 MB log parsed in 1.0 s, filtered 0.2 s (22-11)
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict): seen.add(obj.get("completion_id"))
            except ValueError: pass
    return seen


def expose(session, store=None, rows=None, wait=LOCK_WAIT):
    """Replay receipts into the normal chat notice renderer without a provider. SQL runs outside `session.life`, which only
    covers the notices themselves: a locked or hung mail file cannot hold up a Send or the pane's state. `rows`: a sweep's
    one reading of the mail, so it is not parsed once per session."""
    store = store or Outbox()
    if session.retired:
        return
    rows = [r for r in (store.rows_for(session) if rows is None else rows) if matches(r["event"], session)]
    seen = _seen(session)
    if not rows:
        session._completion_seen = seen
        return
    recipient = session.sid or session.key
    blocked = store.blocked(session.pid, session.key)
    show = []
    for row in rows:
        if blocked and row["wake"]:
            store.silence_if_blocked(session.pid, session.key, row["id"], wait=wait)
        if row["received"] is None:
            with _life(session):
                session.save_meta()
            store.receive(row["id"], recipient, wait=wait)
        elif row["recipient"] != recipient and not _is_critical_wake(row["event"].get("source")):
            continue
        if row["id"] not in seen:
            show.append(row)
    with _life(session):
        if session.retired:
            return
        seen = session._completion_seen = getattr(session, "_completion_seen", seen)
        for row in show:
            if row["id"] in seen:
                continue                  # another thread's replay got there first
            event = row["event"]
            session._put({"kind": "notice", "text": result_text(event),
                          "completion_id": row["id"], "attempt_id": event["attempt_id"],
                          "artifacts": event["artifacts"], "outcome": event["outcome"]})
            seen.add(row["id"])


# One replay thread for every request: a hung file stalls that thread, one at a time, and no request.
_REPLAY = keep(globals(), "_REPLAY", lambda: {"lock": threading.Lock(), "wanted": {}, "busy": None, "thread": None})
# {session key: (id(session), monotonic time)} of each session the mail loop's last pass exposed without an error
_FRESH = keep(globals(), "_FRESH", dict)


def _replay_loop():
    while True:
        with _REPLAY["lock"]:
            if not _REPLAY["wanted"]:
                _REPLAY["thread"], _REPLAY["busy"] = None, None
                return
            sid, (session, done) = next(iter(_REPLAY["wanted"].items()))
            del _REPLAY["wanted"][sid]
            _REPLAY["busy"] = time.monotonic()
        try:
            expose(session)
        except Exception:
            pass                          # the mail stays on disk; the next tick or request comes back to it
        finally:
            done.set()


def expose_soon(session, wait=EXPOSE_WAIT):
    """`expose` for a request: never raises and never waits long. Called twice for a session while the first is queued,
    it joins that one. A session the mail loop exposed in its last pass (`_FRESH`, under EXPOSE_FRESH_S ago) is up to
    date already: the request reads nothing. Each read was a json_extract scan of the whole outbox plus a parse of every
    completion the pane ever got (Home: ~1 300), ~100 ms on every /poll, /state and /stream of every pane (22-11: 99 %
    of a poll's 108 ms; agent/poll was the server's second-biggest cost). Mail that lands after the pass shows on the
    next pass, 2 s later, through the stream as before."""
    got = _FRESH.get(getattr(session, "key", None))
    if got and got[0] == id(session) and 0 <= time.monotonic() - got[1] < EXPOSE_FRESH_S:
        return
    with _REPLAY["lock"]:
        got = _REPLAY["wanted"].get(id(session))
        done = got[1] if got else threading.Event()
        if not got:
            _REPLAY["wanted"][id(session)] = (session, done)
        if _REPLAY["thread"] is None or not _REPLAY["thread"].is_alive():
            _REPLAY["thread"] = threading.Thread(target=_replay_loop, daemon=True, name="completion-replay")
            _REPLAY["thread"].start()
        busy = _REPLAY["busy"]
    if busy is None or time.monotonic() - busy < EXPOSE_STUCK:
        done.wait(wait)


def _is_authorized_mail(event):
    """Tier 1 incoming email (<contact>, <contact>, <contact>, <contact>'s agent, the owner) may resume a hibernated/evicted ops pane."""
    return (event.get("source") == "watcher:ino-mail-watch"
            and "[tier=authorized]" in (event.get("summary") or ""))


DEFAULT_OPS_PANE = "wb-watcher-ops"
OPS_PANE_NAME = "Ops Watcher"
_USER_FRONT_PANES = frozenset({"wb-deepchat-2411"})


def _ops_pane_key():
    env_k = os.environ.get("WB_OPS_PANE", "").strip()
    if env_k: return env_k
    try:
        cfg = json.loads((Path.home() / ".workbench" / "providers.json").read_text(encoding="utf-8"))
        k = str(cfg.get("ops_pane") or "").strip() if isinstance(cfg, dict) else ""
        if k and k not in _USER_FRONT_PANES: return k
    except (OSError, ValueError):
        pass
    return DEFAULT_OPS_PANE


def _is_ops_watcher(event):
    """System watcher alerts addressed to the dedicated ops pane may create/resume/reopen it."""
    src = str(event.get("source") or "")
    return src.startswith("watcher:") and src != "watcher:ino-mail-watch" and bool(
        (ops := _ops_pane_key()) and str(event.get("parent_key") or "") == ops)


def _may_resume(event):
    """Authorized mail, ops_pane watcher alerts, delegated completions, and urgent Colab alerts may reopen/resume a pane."""
    return _is_authorized_mail(event) or _is_critical_wake(event.get("source")) or _is_ops_watcher(event)


def deliver(event, store=None, wait=PUMP_WAIT):
    from . import agent as A
    store = store or Outbox()
    # Never call _get for routine traffic; authorized/delegate/alert mail may reopen its saved pane, and dedicated ops_pane auto-creates.
    sessions = list(A._SESSIONS.values())
    session = next((s for s in sessions if matches(event, s) and not s.retired), None) or next((s for s in sessions if matches(event, s)), None)
    key, proj = str(event.get("parent_key") or ""), event.get("project") or "workspace"
    if session is None and _may_resume(event) and not A._DETACHED_ALL[0]:
        is_ops = bool(key and key == _ops_pane_key())
        if key and not store.blocked(proj, key) and (is_ops or (A.STATE_DIR / f"{key}.meta.json").exists()):
            session = A._get(proj, key)
            if is_ops and session is not None and not getattr(session, "name", ""):
                session.name = OPS_PANE_NAME
    if session is None or session.retired or not matches(event, session):
        if not A._DETACHED_ALL[0]:        # this server is going down: its panes are retired, not closed; the next server wakes them
            if not _may_resume(event) or (session is not None and session.retired):
                store.silence(event["event_id"], wait=wait)
            elif key and store.blocked(proj, key):
                store.silence_if_blocked(proj, key, event["event_id"], wait=wait)
            elif session is None and not A._SWAP.locked():
                store.silence(event["event_id"], wait=wait, before=store.clock() - ABSENT_GRACE)
        return {"retained": True, "event_id": event["event_id"]}
    expose(session, store, wait=wait)
    return {"received": True, "event_id": event["event_id"], "recipient": session.sid or session.key}


def takes_wake(session):
    """Whether a wake can reach the session now: its CLI process is alive, or it is a pane that keeps no process
    between turns (`wakes_without_process`: the local provider spawns its harness per turn, so an open pane is
    always ready). Before 24-10 every mail to a local pane was silenced here for want of a process: the Qwen
    orchestrator never woke on its workers' reports and stopped until its next loop tick (pi-pane-stalls)."""
    if getattr(session, "wakes_without_process", False):
        return True
    proc = getattr(session, "proc", None)
    return proc is not None and proc.poll() is None


def _released(session):
    try: from ._agent import needed; return needed.released(session)
    except Exception: return False


def holds(session, store=None):
    """The reaper keeps a session whose run is alive or whose wake is due: a
    hibernated or closed process can never be woken. A session that could
    never take the wake anyway is not kept."""
    from . import agentchildren, shellwake
    store = store or Outbox()
    if session.retired or session.stopped_by_user or session.limit or not takes_wake(session):
        return False
    try:
        if store.blocked(session.pid, session.key):
            return False
    except sqlite3.Error:
        return True                   # unreadable mail: keep the session until it reads again
    if session.sid and (session.sid in agentchildren.RUNNING or session.sid in shellwake.LIVE):
        return True
    from . import leases
    if leases.holds(session):
        return True                   # a job under the CLI is not in shellwake.LIVE, and its end wakes only that CLI (05-11: closed 25 s before its job ended)
    try:
        from . import delegation
        if delegation.live_workers(session):
            return True               # a worker still at work will report here
    except Exception:
        pass
    try:
        return any(matches(r["event"], session) for r in store.wakeable())
    except sqlite3.Error:
        return True


def wake(session, store=None, wakeable=None):
    """`wakeable`: a sweep's one reading of the unread mail, so it is not parsed once per session."""
    store = store or Outbox()
    if session.retired or session.interrupting or session.stopped_by_user or session.limit or session.busy:
        return
    wakeable = store.wakeable() if wakeable is None else wakeable
    rows = [r for r in wakeable if matches(r["event"], session)]
    if not rows:   # a pane with no mail opens no file (40 opens a pass, 02-12)
        return
    idle_block = getattr(session, "_idle_block", None)
    if isinstance(idle_block, threading.Thread) and idle_block.is_alive():
        idle_block.join(5)
    if store.blocked(session.pid, session.key):
        return
    with _life(session):
        if session.retired or session.interrupting or session.stopped_by_user or session.limit or session.busy:
            return
        wake_hib = False
        if not takes_wake(session) and not _released(session):
            # A hibernated process or cold restore must never spawn on routine traffic; authorized/delegate/alert mail may resume it.
            resume_mail = [r for r in rows if _may_resume(r["event"])]
            for row in rows:
                if row not in resume_mail:
                    store.silence(row["id"])
            if not resume_mail:
                return
            rows = resume_mail
            wake_hib = True
        rows = [r for r in rows if r["received"] is not None]
        if not rows:
            return
        now = store.clock()
        if (now - max(r["created"] for r in rows) < COLLAPSE_QUIET
                and now - min(r["created"] for r in rows) < COLLAPSE_MAX):
            return
        # One wake per attempt, whoever mailed it: the run card or the agent.
        # A correction of the monitor's "unknown" carries a new outcome.
        spent = {w["attempt_id"] for w in store.woken(sorted({r["event"]["attempt_id"] for r in rows}))
                 if matches(w, session)}
        claimed, listed = [], {}
        for row in rows:
            event = row["event"]
            correction = event["summary"].startswith(CORRECTION)
            if event["attempt_id"] in spent and not correction:
                store.silence(row["id"])
            elif store.claim_wake(row["id"]):
                claimed.append(row["id"])
                if event["source"].startswith("delegate:"):
                    # A worker stops each time its own jobs wake it, and each check-up
                    # repeats the last: one wake carries the latest of each source
                    # (2026-10-07, one worker mailed 20 stops). All are read with it.
                    listed.pop(("delegate", event["source"]), None)
                    listed[("delegate", event["source"])] = event
                else:
                    listed.setdefault((event["attempt_id"], correction), event)
        if not claimed:
            return
        events = list(listed.values())
        text = (wake_text(events) if any(e["source"].startswith(("run:",) + TOLD) for e in events)
                else "\n".join(result_text(e) for e in events))
        more = f" +{len(claimed) - 1}" if len(claimed) > 1 else ""
        # Loud: the owner's answer to a letter, and in a pane he talks to, the end of a job the pane left running: the same turn
        # as the CLI's own when its background task ends (session._heed, 31-10). Deep Chat answered [quiet] to 11 of its own
        # 10-min wake jobs while the owner read on his phone (29-11: "dont be on silent, i wanna read updates").
        own = role(session) in ("front", "front-solo") and any(e["source"].startswith("shell:") for e in events)
        quiet = not own and not _is_review(session) and not any(e["source"].startswith("letter:") for e in events)
        rule = quiet_rule(session) if quiet else ""
        prompt = "[Completion " + claimed[0] + more + "]\n" + text + ("\n\n" + rule if rule else "")
        session._completion_prompt = prompt
        session._completion_event = claimed
        session._completion_sending = True
        was, session.quiet = getattr(session, "quiet", False), quiet
        opened, session._turn_open = getattr(session, "_turn_open", True), True   # a wake's turn is not one the CLI started (session._heed)
        prev_wake_hib = getattr(session, "_wake_hibernated", False)
        if wake_hib:
            session._wake_hibernated = True
        try:
            session.send(prompt)
        except BaseException:
            session._completion_sending = False
            session.quiet, session._turn_open = was, opened
            if wake_hib:
                session._wake_hibernated = prev_wake_hib
            raise


# A step of either loop slower than this is recorded (Ops > Errors), with the time it took in STEPS.
SLOW_STEP = 5.0
# How long the mail loop waits for one pane's lock before it leaves that pane to the next pass. A pane busy under its
# lock (a long save, a stuck send) never holds every other pane's mail.
LIFE_WAIT = 0.5
# {step: (seconds of its last run, when it ended)}, for reading from a debugger-free probe.
STEPS = keep(globals(), "STEPS", dict)
# The housekeeping thread, apart from the mail loop since 17-11: agentchildren.collect took 20+ min a pass that day and
# every run wake on the machine waited behind it ("wtf why are wakes missing fix that", 17-11).
_HOUSE = keep(globals(), "_HOUSE", lambda: {"thread": None})


class _Busy(Exception):
    """The pane's lock stayed taken past LIFE_WAIT: its mail waits for the next pass."""


@contextmanager
def _life(session, wait=None):
    if not session.life.acquire(timeout=LIFE_WAIT if wait is None else wait):
        raise _Busy(f"{getattr(session, 'key', '?')}: pane lock held over {LIFE_WAIT} s")
    try: yield
    finally: session.life.release()


def _step(name, fn, *args):
    """Run one step; an exception is recorded and swallowed, a slow step recorded with its time."""
    began = time.monotonic()
    try: return fn(*args)
    except _Busy: return None
    except Exception as e: _note(name, e); return None
    finally:
        took = time.monotonic() - began
        STEPS[name] = (round(took, 3), time.time())
        if took > SLOW_STEP: _note("completion.slow", RuntimeError(f"completion step {name} took over {SLOW_STEP:.0f} s"))


_EXPIRE = keep(globals(), "_EXPIRE", lambda: {"at": 0.0})
_STUCK_FLUSH = keep(globals(), "_STUCK_FLUSH", lambda: {"at": 0.0})


def housekeep(store=None):
    """Everything the 2 s pass did besides the mail itself: the fixer, autoreload notices, API billing, the dead-run
    monitor and the background-shell sweep. Any of them may be slow; none of them may hold up a wake."""
    from . import _fixwatch, _reloadwatch, apibilling
    for name, fn in (("fixwatch.tick", _fixwatch.tick), ("reloadwatch.tick", _reloadwatch.tick), ("apibilling.tick", apibilling.tick)):
        _step(name, fn)
    from . import agent as A
    if A.DISABLED:
        return
    store = store or Outbox()
    if store.clock() - _EXPIRE["at"] >= 3600:
        _EXPIRE["at"] = store.clock()
        _step("completion.expire", store.expire_wake)
    from . import agentchildren, shellwake
    _step("agentchildren.collect", agentchildren.collect, store)
    # A failed job scan must never hold up run mail; Ops > Errors keeps it.
    _step("shellwake.sweep", lambda: shellwake.sweep(store, list(A._SESSIONS.values())))


# A pass reads only the mail it has not seen (Outbox.rows_since); all of it every FULL_READ s, after a reload and for a
# pane whose last expose failed. Parsing all 20 000 rows each pass took over 5 s in the busy server on 17-11.
FULL_READ = 60.0
_FEED = keep(globals(), "_FEED", lambda: {"box": None, "rowid": 0, "full": None, "pass": None, "again": set(),
                                         "known": set()})


def _mail_rows(store, dests):
    """`dests`: the open panes' keys and sids. The full read keeps only their mail: the rest was parsed to be dropped."""
    feed, now = _FEED, store.clock()
    if feed["box"] != str(store.path) or feed["full"] is None or not 0 <= now - feed["full"] < FULL_READ:
        with store.reader() as db:
            top = db.execute("SELECT max(rowid) FROM events").fetchone()[0] or 0
        rows = store.rows_to(dests)
        feed.update(box=str(store.path), full=now)
    else:
        rows, top = store.rows_since(feed["rowid"], feed["pass"] - 5)
    feed.update(rowid=top, **{"pass": now})
    return rows


def _by_dest(rows):
    """{parent_key or parent_sid: [row]}: each pane picks its own mail instead of testing everybody's."""
    out = {}
    for row in rows:
        event = row["event"]
        for dest in {event.get("parent_key") or "", event.get("parent_sid") or ""} - {""}:
            out.setdefault(dest, []).append(row)
    return out


def _mine(by_dest, session):
    """The rows addressed to this pane by key or sid, once each, in (created, id) order. A superset of `matches`."""
    mine = by_dest.get(session.key, []) + by_dest.get(session.sid, [])
    return sorted({r["id"]: r for r in mine}.values(), key=lambda r: (r["created"], r["id"]))


def deliver_mail(store=None):
    """The mail itself: pump, expose, wake. Its own loop, so a slow housekeeping step never delays a wake."""
    from . import agent as A
    if A.DISABLED:
        return
    store = store or Outbox()
    now = store.clock()
    if now - _STUCK_FLUSH["at"] >= STUCK_FLUSH_S:
        _STUCK_FLUSH["at"] = now
        if (live_keys := [s.key for s in list(A._SESSIONS.values()) if not s.retired]):
            _step("completion.requeue_stuck", lambda keys=live_keys: store.requeue_stuck(parent_keys=keys, wait=PUMP_WAIT))
    _step("completion.pump", store.pump, lambda event: deliver(event, store))
    sessions = list(A._SESSIONS.values())
    dests = {str(d) for s in sessions for d in (s.key, s.sid) if d}
    rows = _step("completion.rows", _mail_rows, store, dests) or []
    by_dest = _by_dest(rows)
    again, known = _FEED["again"], _FEED["known"]
    fresh = {}
    for session in sessions:
        # one session's failure or held lock never holds up the others' mail; that pane reads all its mail next pass,
        # as does a pane the loop meets for the first time (a reopened pane's older mail)
        mine = None if session.key in again or session.key not in known else _mine(by_dest, session)
        if _step("completion.expose", lambda s=session, m=mine: (expose(s, store, m, wait=PUMP_WAIT), True)[1]):
            again.discard(session.key)
            if store.path == default_path():          # expose_soon reads the default box: only that pass vouches for it
                fresh[session.key] = (id(session), time.monotonic())
        else:
            again.add(session.key)
    known.clear()
    known.update(s.key for s in sessions)
    again.intersection_update(known)
    _FRESH.clear()
    _FRESH.update(fresh)
    wakeable = _step("completion.wakeable", store.wakeable)
    if wakeable is None:
        return
    # each pane tests only the mail addressed to it: every pane matched all 574 unread rows each pass (02-12: 23 000
    # matches() a pass for 40 panes, two thirds of the loop's CPU)
    wake_dest = _by_dest(wakeable)
    for session in sessions:
        _step("completion.wake", wake, session, store, _mine(wake_dest, session))


def _house_loop():
    while True:
        try: housekeep()
        except Exception as e: _note("completion.housekeep", e)
        time.sleep(2)


def _housekeeper():
    """Start the housekeeping thread if it is not running."""
    t = _HOUSE["thread"]
    if t is not None and t.is_alive(): return
    _HOUSE["thread"] = t = threading.Thread(target=_house_loop, daemon=True, name="completion-housekeeping")
    t.start()


def tick(store=None):
    """One pass: mail only once started (housekeeping has its own thread), else both."""
    if _started: _housekeeper()
    else: housekeep(store)
    deliver_mail(store)


def _note(where, e):
    try: import errlog; errlog.record(where, e)
    except Exception: pass


_started = keep(globals(), "_started", bool)


def start(after=None):
    """`after`: an Event the loop waits for so restored panes load before due mail is silenced."""
    global _started
    if _started: return
    _started = True

    def loop():
        if after is not None: after.wait()
        while True:
            try: tick()
            except Exception: pass  # All mail stays on disk; a failed sweep is retried next tick.
            time.sleep(2)

    threading.Thread(target=loop, daemon=True, name="completion-outbox").start()
