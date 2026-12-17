"""Durable ownership and observations for independent Workbench chats.

The monitor only reads sessions. Registration/reload never creates a Session,
sends a prompt or resumes a provider. Cancellation is the one explicit action;
its caller supplies a function which stops only the recorded conversation.
"""
import copy
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlencode


def pane_url(project, key):
    # Give each child a document URL too: the shell may reuse the current
    # Agent on a hash-only navigation. The hash owns the actual pane binding.
    return "/?" + urlencode({"child": key}) + f"#{quote(project, safe='')}/agent?" + urlencode(
        {"solo": 1, "agent": key, "cid": "child-" + _digest([project, key])})


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:24]


# Time a child spends working, as opposed to waiting at a usage limit, dead
# or idle: `took` is wall time, `active` is this (2026-10-07: a worker that
# sat two hours at its limit read as 174 min for ~50 min of work).
WORKING = ("registered", "running", "stalled")
PAUSED = ("idle", "limited", "dead", "cancelled")


def _span(acc, status, t):
    total, start = acc
    if status in WORKING:
        return total, (t if start is None else start)
    if status in PAUSED and start is not None:
        return total + max(0, t - start), None
    return acc                  # unreachable: the server lost sight, the child may still work


def ledger(r):
    """(seconds worked so far, start of the current working span or None).
    A record from before the ledger replays its events once."""
    if "active_s" in r:
        return r["active_s"], r.get("active_from")
    acc = (0.0, None)
    for e in r.get("events", []):
        acc = _span(acc, e["status"], e.get("since", e["at"]))
    return acc


def active(r, now):
    """Seconds this child has spent working by `now`."""
    total, start = ledger(r)
    return round(total + (max(0, now - start) if start is not None else 0), 1)


def _archive():
    """tools/childarchive.py (stdlib only), imported on first use: the pane code finds it as `tools.childarchive`, a bare script by path."""
    try:
        from tools import childarchive
    except ImportError:
        sys.path.append(str(Path(__file__).resolve().parents[2] / "tools"))
        import childarchive
    return childarchive


def history(path, since=None, live_rows=None):
    """Every worker ever registered, {child_key: row}: the archive (children-archive.jsonl, streamed) under the live file. What cost, ETA,
    the model-speed fit and the audits read; the live monitor reads only its own rows."""
    return _archive().history(path, live_rows=live_rows, since=since)


def _identity(key):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{4,80}", key):
        raise ValueError("bad pane key")
    return key


class Monitor:
    # Routine churn (a progress digest every 5 s, the lease sweep's minute) is written at most once per LAZY_S: the
    # file is ~21 MB and every save rewrites it whole with an fsync; one save per changed row ran the server at
    # ~105 GB/h of disk writes on 17-11 (test_child_agents.WriteRateTests). Registration, cancellation, reparenting,
    # emitted events and plain note() stay immediate. Class-level defaults: autoreload moves live instances here.
    LAZY_S = 30.0
    CHURN = frozenset(("progress", "last_progress", "source", "last_text", "child_sid", "disconnected", "candidate"))    # what a streaming worker moves every tick
    _dirty = False
    _timer = None
    _atexit = False
    _aindex = None                  # tools/childarchive.Index of children-archive.jsonl, built on first lookup
    _archived_at = 0.0              # when archive_settled last ran (a tick calls it; it runs at most every ARCHIVE_EVERY_S)
    ARCHIVE_EVERY_S = 3600.0

    def __init__(self, path, clock=time.time, debounce=10, samples=2, stall=1500):
        self.path, self.clock = Path(path), clock
        self.debounce, self.samples, self.stall = debounce, samples, stall
        self.lock = threading.RLock()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {"version": 1, "children": {}}
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("children"), dict):
            raise ValueError("unsupported child registry")
        self.records = data["children"]

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:                  # serialise under the lock (a writer growing `records` mid-walk raised "changed size"); the disk write is outside it
            text = json.dumps({"version": 1, "children": self.records}, ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")     # unique: two writers never share one temp file
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        with self.lock:
            self._dirty = False
            if self._timer is not None: self._timer.cancel(); self._timer = None

    def _durable(self, r):
        """The part of a row that must reach the disk at once: all but CHURN. The debounce `candidate` is in CHURN too (18-11: ~55 of 68 rewrites in 150 s of the
        21 MB file were candidates being born as workers flipped running/idle); a status that stays is an emitted event, which is written at once, and a
        candidate lost to a kill is only a debounce of 10 s started over. A clean exit flushes it (atexit)."""
        return {k: v for k, v in r.items() if k not in self.CHURN}

    def _save_later(self):
        """Mark the registry changed; one write within LAZY_S carries every change made until then."""
        self._dirty = True
        if self._timer is not None and self._timer.is_alive():
            return
        if not self._atexit:
            import atexit
            atexit.register(self.flush)
            self._atexit = True
        self._timer = threading.Timer(self.LAZY_S, self.flush)
        self._timer.daemon = True
        self._timer.name = "children-flush"
        self._timer.start()

    def flush(self):
        """Write what _save_later held back (the timer, process exit, or a caller that needs the file now)."""
        with self.lock:
            if not self._dirty:
                return False
            try:
                self._save()
            except Exception as e:                       # noqa: BLE001 - stays dirty; the next change schedules it again
                print(f"[child monitor] flush: {e}", file=sys.stderr)
                return False
            return True

    def get(self, child):
        """The row, live or else archived (a read: an archived row is not brought back; a write brings it back, `_row`)."""
        with self.lock:
            r = self.records.get(child)
            return copy.deepcopy(r) if r is not None else self._archived(child)

    def _archived(self, child):
        if not isinstance(child, str):
            return None
        if self._aindex is None:
            self._aindex = _archive().Index(self.path)
        return self._aindex.get(child)

    def _row(self, child):
        """The live row for a write. A worker archived as settled that is written to again (a note, a cancel, a new report) is copied back into
        the live file first, so the write lands where every reader looks; the archive keeps its older line (live wins in every reader)."""
        r = self.records.get(child)
        if r is None:
            r = self._archived(child)
            if r is None:
                raise KeyError(child)
            self.records[child] = r
        return r

    def archive_settled(self, settled, now=None, force=False):
        """Move the rows `settled(records, now)` names (a set of keys: panes/child_archive.py) to the archive, then rewrite the live file without
        them. Archive first and fsync, live second: a crash between leaves a worker in both, which every reader reads once (live wins).
        Returns how many moved. Runs at most every ARCHIVE_EVERY_S unless `force`."""
        now = self.clock() if now is None else now
        with self.lock:
            if not force and now - self._archived_at < self.ARCHIVE_EVERY_S:
                return 0
            self._archived_at = now
            keys = settled(self.records, now)
            keys = [k for k in keys if k in self.records]
            if not keys:
                return 0
            _archive().append(self.path, [self.records[k] for k in keys])
            for k in keys:
                del self.records[k]
                if self._probed: self._probed.pop(k, None)
            if self._aindex is not None:
                self._aindex.refresh()
            self._save()
            return len(keys)

    def _matching(self, parent, project, child, status):
        return [r for r in self.records.values()
                if (parent is None or r["parent_key"] == parent)
                and (project is None or r["project"] == project)
                and (child is None or r["child_key"] == child)
                and (status is None or r["status"] in status)]

    def children(self, parent=None, project=None, child=None, status=None, slim=False):
        """Copies of the matching rows. `slim`: without `events` (5.0 of children.json's 7.4 MB on 01-12; a script that
        reads no event asks for it, /api/agent/children?slim=1). Only the matching rows are copied."""
        with self.lock:
            rows = self._matching(parent, project, child, status)
            if slim:
                return [copy.deepcopy({k: v for k, v in r.items() if k != "events"}) for r in rows]
            return copy.deepcopy(rows)

    def count(self, parent=None, project=None, child=None, status=None):
        """len(children(...)) without copying a row: a pane's worker poll (count=1) asks every beat."""
        with self.lock:
            return len(self._matching(parent, project, child, status))

    def watch(self, child, stall=None):
        """Reattach/configure an observation; never change cancellation or work."""
        with self.lock:
            r = self._row(child)
            if stall is not None:
                stall = float(stall)
                if not math.isfinite(stall) or stall <= 0:
                    raise ValueError("stall_seconds must be positive and finite")
                r["stall_seconds"] = stall
                self._save()
            return copy.deepcopy(r)

    def register(self, parent, child, project, parent_sid, child_sid, ownership="independent",
                 parent_id=None, child_id=None, delegate=None):
        """`delegate`: {name, brief, estimate, keep} when an agent handed this pane a task
        with workbench/delegate.py; its stops then wake the parent and it gets
        a stall watch (panes/delegation.py). `estimate`: seconds the parent expects it to take."""
        _identity(parent)
        _identity(child)
        parent_id, child_id = parent_id or parent_sid, child_id or child_sid
        if parent == child or not project or not parent_id or not child_id:
            raise ValueError("distinct parent/child panes and session identities are required")
        if ownership != "independent":
            raise ValueError("only independent children are supported")
        identity = dict(parent_key=parent, child_key=child, pane_key=child, project=project,
                        parent_id=parent_id, child_id=child_id, ownership=ownership)
        with self.lock:
            old = self.records.get(child) or self._archived(child)
            if old:
                if any(old[k] != v for k, v in identity.items()):
                    raise ValueError("pane already registered to another conversation; use a fresh pane key")
                return copy.deepcopy(old)       # cannot clear a cancellation by registering again
            now = self.clock()
            r = dict(identity, parent_sid=parent_sid, child_sid=child_sid,
                     url=pane_url(project, child), cancelled=False,
                     status="registered", created=now, changed=now, last_progress=now,
                     progress=None, source=None, candidate=None, disconnected=False,
                     seq=0, events=[], last_text="")
            if delegate:
                r["delegate"] = {"name": str(delegate.get("name") or "")[:80],
                                 "brief": str(delegate.get("brief") or "")[:600]}
                routed = delegate.get("routed")      # the routing rule delegate.py start applied (model_routing.pick)
                if isinstance(routed, dict):
                    r["delegate"]["routed"] = {k: routed[k] for k in ("kind", "source", "rule_model", "followed", "tag",
                                                                      "override_why")     # --why: the audit counts reasoned overrides
                                               if k in routed and isinstance(routed[k], (str, bool, type(None)))}
                    if r["delegate"]["routed"].get("override_why"):
                        r["delegate"]["routed"]["override_why"] = r["delegate"]["routed"]["override_why"][:200]
                for k in ("estimate", "estimate_p80", "guess"):     # seconds; p80 and guess: panes/delegate_eta.py
                    try:
                        seconds = float(delegate.get(k) or 0)
                    except (TypeError, ValueError):
                        seconds = 0
                    if math.isfinite(seconds) and seconds > 0:
                        r["delegate"][k] = min(seconds, 7 * 86400)
                if delegate.get("estimate_from"):          # "ridge lam=10 ..., 57 workers": how the number was made
                    r["delegate"]["estimate_from"] = str(delegate["estimate_from"])[:160]
                if delegate.get("serves"):         # a helper: its work rolls up into this task (panes/signoff.py)
                    r["delegate"]["serves"] = _identity(str(delegate["serves"]))
                if delegate.get("picks_up"):       # the dropped task this worker takes up again (`delegate.py pickup`)
                    r["delegate"]["picks_up"] = _identity(str(delegate["picks_up"]))
                    if delegate.get("pickup_remark"):
                        r["delegate"]["pickup_remark"] = str(delegate["pickup_remark"])
                if delegate.get("keep"):           # the orchestrator needs it later (panes/_agent/needed.py)
                    r["delegate"]["keep"] = True
                if delegate.get("board"):          # a board-team member (tools/teamboard.py): its idle stops mail nobody (delegation._wake)
                    r["delegate"]["board"] = str(delegate["board"])[:48]
                for k in ("model", "effort"):      # what the worker was started with (delegate.py start)
                    if delegate.get(k):
                        r["delegate"][k] = str(delegate[k])[:60]
                # the brief's 'The owner's words', 'Constraints' and 'Not yours to decide' (panes/brief_schema.py): a
                # compaction carries the words back, every send the Not-yours
                if delegate.get("taste_said") in ("yes", "no"):    # a brief's `Taste:` line, wherever it stood: the first mate reads it (panes/mate.py is_taste)
                    r["delegate"]["taste_said"] = delegate["taste_said"]
                if delegate.get("ledger_said") in ("yes", "no"):   # its legacy `Ledger:` line, its `Work:` kind, `Bucket:` and `Check:`, wherever they stood (panes/task.py)
                    r["delegate"]["ledger_said"] = delegate["ledger_said"]
                from . import task as _task
                if delegate.get("bucket_said") in _task.BUCKETS:
                    r["delegate"]["bucket_said"] = delegate["bucket_said"]
                if delegate.get("check_said"):
                    r["delegate"]["check_said"] = str(delegate["check_said"])[:500]
                if delegate.get("work_said"):
                    r["delegate"]["work_said"] = str(delegate["work_said"])[:30]
                if delegate.get("care") in ("standard", "careful"):
                    r["delegate"]["care"] = delegate["care"]
                for k in ("worktree", "wt_branch"):
                    if delegate.get(k):
                        r["delegate"][k] = str(delegate[k])[:200]
                if delegate.get("project"):        # attributed target project for guest scoping (guest_scope.infer_worker_project)
                    r["delegate"]["project"] = str(delegate["project"])[:60]
                if delegate.get("start_id"):       # delegate.py idempotent start dedupe across retries/memqueue
                    r["delegate"]["start_id"] = str(delegate["start_id"])[:32]
                if delegate.get("asks"):
                    r["delegate"]["asks"] = str(delegate["asks"]).encode("utf-8")[:2000].decode("utf-8", "ignore")
                for k in ("constraints", "not_yours"):
                    if isinstance(delegate.get(k), list):
                        r["delegate"][k] = [str(x)[:300] for x in delegate[k] if x][:60]
            self.records[child] = r
            self._event(r, "registered", "registration")
            self._save()
            return copy.deepcopy(r)

    def note(self, child, **fields):
        """Merge fields into a delegated worker's `delegate` row (estimate
        vs actual, stop time; panes/delegation.py). Returns the row."""
        return self._note(child, fields, self._save)

    def note_later(self, child, **fields):
        """note() for routine state the next pass recomputes anyway (the lease sweep): written within LAZY_S."""
        return self._note(child, fields, self._save_later)

    def _note(self, child, fields, save):
        with self.lock:
            r = self._row(child)
            d = r.setdefault("delegate", {})
            if any(d.get(k) != v for k, v in fields.items()):
                d.update(fields)
                save()
            return copy.deepcopy(r)

    def reparent(self, child, parent, parent_sid, parent_id=None):
        """Hand a worker to another pane (the factory split, 13-11): its wakes, reports and the review loop go to
        `parent` from now on. Done and cancelled workers move too (their ledger row follows the pane the owner reads)."""
        _identity(parent)
        with self.lock:
            r = self._row(child)
            if parent == child or not parent_sid:
                raise ValueError("a worker cannot be its own parent, and the new parent needs a session identity")
            if r["parent_key"] != parent:
                r["previous_parents"] = list(r.get("previous_parents") or []) + [r["parent_key"]]
                r["parent_key"], r["parent_sid"], r["parent_id"] = parent, parent_sid, parent_id or parent_sid
                self._save()
            return copy.deepcopy(r)

    def _event(self, r, status, source, detail="", since=None):
        """`since`: when the status was first seen (the debounce emits it later)."""
        r["seq"] += 1
        r["status"], r["changed"] = status, self.clock()
        since = r["changed"] if since is None else since
        r["active_s"], r["active_from"] = _span(ledger(r), status, since)
        r["active_s"] = round(r["active_s"], 1)
        ev = {"id": _digest([r["child_id"], r["child_key"], r["seq"], status, source]),
              "seq": r["seq"], "status": status, "source_event_id": source,
              "at": r["changed"], "since": since, "parent_key": r["parent_key"],
              "child_key": r["child_key"], "pane_key": r["pane_key"],
              "child_sid": r["child_sid"], "url": r["url"], "detail": detail}
        r["events"].append(ev)
        r["events"] = r["events"][-100:]
        return copy.deepcopy(ev)

    def observe(self, child, snapshot=None, error=None):
        """None means an absent session; an error means observation is unavailable.

        Persist the candidate and source as well as emitted events. Replaying the
        same observation, including after reload, cannot manufacture a transition.
        """
        with self.lock:
            r = self._row(child)
            if r["cancelled"]:
                return None
            now, before = self.clock(), copy.deepcopy(r)
            if error is not None:
                status, source, detail = "unreachable", r["source"] or "no-observation", str(error)[:300]
                r["disconnected"] = True
            else:
                d = snapshot or {}
                if d and ((d.get("conversation_id") or d.get("session_id")) != r["child_id"]
                          or d.get("key", child) != child
                          or d.get("project", r["project"]) != r["project"]):
                    status, source, detail = "dead", "identity-changed", "pane now holds another conversation"
                else:
                    if d:
                        r["child_sid"] = d.get("session_id") or r["child_sid"]
                    events = [e for e in d.get("events", []) if isinstance(e, dict) and not e.get("ephemeral")
                              and not e.get("child_event_id") and e.get("kind") != "restored"]
                    tail = events[-1] if events else None
                    # Partial streamed output counts as progress even if n has not moved.
                    progress = _digest([d.get("session_id"), d.get("n"), d.get("turns"),
                                        tail, d.get("live"), d.get("live_think")])
                    # Replay may renumber i/n. The persisted event's contents and
                    # timestamp survive it; elapsed time and a server token do not.
                    event_source = ({k: v for k, v in tail.items() if k != "i"} if tail
                                    else [d.get("turns"), d.get("n")])
                    source = str(d.get("source_event_id") or
                                 f"{r['child_sid']}:{_digest(event_source)}")
                    if progress != r["progress"] or r["disconnected"]:
                        r["last_progress"], r["progress"] = now, progress
                    r["source"] = source
                    for e in reversed(events):
                        if e.get("text") and e.get("kind") in ("text", "assistant", "result", "stopped", "error"):
                            r["last_text"] = str(e["text"])[:600]
                            break
                    limit = d.get("rate_limit") or {}
                    held = d.get("limit")
                    limited = held or (isinstance(limit, dict) and
                              limit.get("status") not in (None, "allowed", "allowed_warning"))
                    busy = d.get("running") or d.get("starting") or d.get("queued")
                    # The session keeps `limit` until a turn ends well
                    # (session._note_limit), so a worker sent "continue" after the
                    # reset read as limited all through its resumed turn, and each
                    # progress line was a new limited event (2026-10-07). A live
                    # process running a turn is past its limit.
                    if limited and not (d.get("alive") and busy):
                        status = "limited"
                        # One limit hit, one source: the session stamps `limit.t`
                        # when a turn stops on it, so the same hit seen again
                        # (after a reload, a reap, a restore) is not news.
                        mark = (held.get("t") or held) if isinstance(held, dict) else limit
                        source = "limit:" + _digest(mark)
                    elif not d.get("alive") and not d.get("hibernated") and not d.get("starting"):
                        status = "dead"
                    elif not busy:
                        status = "idle"
                    elif now - r["last_progress"] >= r.get("stall_seconds", self.stall):
                        status = "stalled"
                    else:
                        status = "running"
                    detail = r["last_text"]
                r["disconnected"] = False
            emitted = None
            new_result = (status in ("idle", "limited") and bool(r.get("events"))
                          and r["events"][-1].get("source_event_id") != source)
            if status == r["status"] and not new_result:
                r["candidate"] = None
            else:
                candidate = r["candidate"]
                if not candidate or candidate["status"] != status:
                    candidate = {"status": status, "since": now, "samples": 0}
                candidate["samples"] += 1
                r["candidate"] = candidate
                if candidate["samples"] >= self.samples and now - candidate["since"] >= self.debounce:
                    emitted = self._event(r, status, source, detail, since=candidate["since"])
                    r["candidate"] = None
                    if r.get("delegate"):
                        r["owed"] = [*r.get("owed", ()), emitted]     # on disk with the event itself, until handled()
            if r != before:
                churn = self._durable(r) != self._durable(before)
                try:
                    (self._save if emitted or churn else self._save_later)()      # an event or a status on its way: durable now
                except Exception:
                    r.clear()                      # not saved is not seen: the next look emits this event again
                    r.update(before)
                    raise
            return emitted

    DEAD_PROBE_S = 60.0             # a worker dead for DEAD_QUIET_S is looked at once a minute, not every tick (it can still be resumed)
    DEAD_QUIET_S = 3600.0
    _probed = None

    def _watched(self, now):
        """Copies of the rows a tick observes: not the cancelled (observe skips them) and not a long-dead one between its minute probes. Copying
        2,300 rows to look at 40 was most of the tick (21-11: ~145 ms of a 5 s tick, on one core)."""
        with self.lock:
            if self._probed is None:
                self._probed = {}
            out = []
            for k, r in self.records.items():
                if r["cancelled"]:
                    continue
                if r["status"] == "dead" and not r.get("candidate") and now - r["changed"] >= self.DEAD_QUIET_S:
                    if now - self._probed.get(k, 0) < self.DEAD_PROBE_S:
                        continue
                    self._probed[k] = now
                out.append(copy.deepcopy(r))
            return out

    def tick(self, read):
        emitted = []
        for r in self._watched(self.clock()):
            try:
                d, error = read(r), None
            except Exception as e:
                d, error = None, e
            try:
                ev = self.observe(r["child_key"], d, error=error)
            except Exception as e:                       # noqa: BLE001 - a save that failed: the events of the others still go out
                print(f"[child monitor] {r['child_key']}: {e}", file=sys.stderr)
                continue
            if ev:
                emitted.append(ev)
        return emitted

    def owed(self):
        """Delegated workers' events nobody has handled yet, also those from before a restart."""
        with self.lock:
            return [copy.deepcopy(e) for r in self.records.values() for e in r.get("owed", ())]

    def handled(self, ev):
        """Written with the next save (a stop's own `stopped_at` note, the same tick). Lost to a kill before that, the event is
        handled once more, and its mail has the same id, so it is one mail."""
        with self.lock:
            r = self.records.get(ev["child_key"]) or {}
            left = [e for e in r.pop("owed", ()) if e["id"] != ev["id"]]
            if left:
                r["owed"] = left
            self._save_later()

    def cancel(self, child, stop):
        """Write the tombstone BEFORE stopping. Retry may stop, never restart.
        `stop` runs outside the lock: it takes the session's `life`, and a send holding `life` while its CLI spawns asks
        this registry (delegation.at_spawn), so holding both deadlocked the cancel, the child tick and every send."""
        with self.lock:
            r = self._row(child)
            if not r["cancelled"]:
                r["cancelled"] = True
                r["candidate"] = None
                self._event(r, "cancelled", "explicit-cancel")
            self._save()              # a prior write failure must not bypass durability on retry
            if r.get("cancel_applied"):
                return copy.deepcopy(r)
            record = copy.deepcopy(r)
        # A failed stop remains retryable; cancellation intent is durable.
        try:
            stop(record)
            error = None
        except Exception as e:
            error = str(e)[:300]
        with self.lock:
            r = self._row(child)
            if error is None:
                r["cancel_applied"] = True
                r.pop("cancel_error", None)
            else:
                r["cancel_error"] = error
            self._save()
            return copy.deepcopy(r)


UNIX = "http+unix://"


def unix_endpoint(path):
    """The endpoint of a Workbench door on a unix socket (a guest's box has the pane door, panes/guestsock.py, and no loopback port)."""
    return UNIX + quote(str(path), safe="")


def unix_open(req, timeout=20):
    """urlopen for an `http+unix://<quoted socket path>` request. A refusal (4xx/5xx) raises RuntimeError with the door's own words, as a 200 `{"error"}` does in Client.request."""
    import http.client
    import socket
    from urllib.parse import unquote

    class Conn(http.client.HTTPConnection):
        def connect(self):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try: s.settimeout(self.timeout); s.connect(unquote(req.host))
            except BaseException: s.close(); raise
            self.sock = s

    conn = Conn("localhost", timeout=timeout)
    try:
        conn.request(req.get_method(), req.selector, body=req.data, headers={**dict(req.header_items()), "Connection": "close"})
        r = conn.getresponse()
        if r.status >= 400:
            raw = r.read(); r.close()
            try: obj = json.loads(raw)
            except ValueError: obj = {}
            why = (obj.get("error") or obj.get("guest_hidden")) if isinstance(obj, dict) else None
            raise RuntimeError(why or f"HTTP {r.status} from {unquote(req.host)}")
        return r
    except BaseException:
        conn.close(); raise


class Client:
    """Project-neutral HTTP helpers; a caller chooses its own server and project. `timeout`: seconds one request may take (radar_ask
    asks for more: 19-11 13:38 a loaded server took 21.7 s on /api/agent/new and the 20 s cut ended the owner's ask). An `http+unix://` endpoint
    (unix_endpoint) speaks the same HTTP over a unix socket."""
    timeout = 20

    def __init__(self, endpoint, project, remote_token="", opener=None, timeout=None):
        import urllib.request
        self.endpoint, self.project = endpoint.rstrip("/"), project
        self.remote_token = remote_token
        self.opener = opener or (unix_open if self.endpoint.startswith(UNIX) else urllib.request.urlopen)
        if timeout:
            self.timeout = timeout

    def request(self, path, key="", body=None, **query):
        import urllib.request
        q = dict(project=self.project, **query)
        if key:
            q["key"] = key
        if self.remote_token:
            q["token"] = self.remote_token
        headers = {"X-Workbench": "1"}
        aid = sys.modules["actionlog"].current() if "actionlog" in sys.modules else None    # his action behind this send, when a route of the server is making it
        if aid:
            headers["X-WB-Aid"] = aid
        data = None
        if body is not None:
            # A keyless state request obtains the CSRF token without restoring a session.
            token = self.request("/api/agent/state").get("token")
            data = json.dumps(dict(body, token=token)).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.endpoint + path + "?" + urlencode(q), data=data, headers=headers)
        with self.opener(req, timeout=self.timeout) as response:
            result = json.loads(response.read())
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(result["error"])
        return result

    def post(self, key, prompt, quiet=False, priority=False, owner_line=None, keep_report=False, review_again=False, later_asks=None, via=None):
        """`quiet`: a routine wake; the turn pings the owner only if the reply says @user (routes._send). `priority`: a front
        pane's send, ahead of the queue and delivered at the worker's next tool boundary (turns.Turns.send).
        `owner_line`: this program is passing on a line he typed on its own page, so the chat shows that line (prompt_from.py). It never counts as his for a guard or a quote. `keep_report`: a question on the side (a margin comment): the worker's report stands (routes._send). `later_asks`: the owner's quoted requirements this send carries (delegation.note_later). `via`: {"dev": "discord", "name": ...}, a bridge passing on what someone said in Discord: the label `<name> · Discord` (workbench/sender.py); it can never claim to be the owner."""
        return self.request("/api/agent/send", key, {"prompt": prompt, **({"quiet": True} if quiet else {}),
                                                     **({"priority": True} if priority else {}),
                                                     **({"owner_line": owner_line} if owner_line else {}),
                                                     **({"keep_report": True} if keep_report else {}),
                                                     **({"review_again": True} if review_again else {}),
                                                     **({"later_asks": later_asks} if later_asks else {}),
                                                     **({"via": via} if via else {})})

    def settings(self, key, **settings):
        return self.request("/api/agent/settings", key, settings)

    def register(self, parent, child, delegate=None):
        body = {"parent_key": parent}
        if delegate:
            body["delegate"] = delegate
        return self.request("/api/agent/children/register", child, body)

    def reparent(self, child, parent):
        return self.request("/api/agent/children/reparent", child, {"parent_key": parent})

    def cancel(self, child):
        return self.request("/api/agent/children/cancel", child, {})

    def spawn(self, parent, child, name, brief, **settings):
        if not parent:
            raise ValueError("pass --parent or set WB_AGENT_KEY")
        rows = self.request("/api/agent/children", child=child)["children"]
        if rows:
            raise ValueError("child already registered; open its pane instead of launching it again")
        # Validate the parent before making a child; do not restore or wake it.
        live = self.request("/api/agent/live")["agents"]
        if not any(s["key"] == parent and s["project"] == self.project for s in live):
            raise ValueError("parent is not a live pane in this project")
        if any(s["key"] == child for s in live):
            raise ValueError("child pane already exists")
        self.request("/api/agent/new", child, {"name": name})
        if settings:
            self.settings(child, **{k: v for k, v in settings.items() if v is not None})
        registration = self.register(parent, child)
        self.post(child, "Read and carry out the brief below.\n\n" + brief)
        return registration

    def watch(self, child, interval=5, timeout=300, clock=time.monotonic, sleep=time.sleep,
              parent=None, stall=None):
        """Wait for a durable attention event. Server loss is reported locally.

        This is the old background-command contract, not notification delivery:
        repeated consumers receive the same stable event id from the registry.
        """
        if stall is not None and (not math.isfinite(float(stall)) or float(stall) <= 0):
            raise ValueError("stall must be positive and finite")
        failed_at, failures, configured, last_event = None, 0, False, None
        while True:
            try:
                rows = self.request("/api/agent/children", child=child)["children"]
                if not rows:
                    if not parent:
                        raise ValueError("child is not registered; pass an explicit parent first")
                    rows = [self.register(parent, child)["child"]]
                if not configured and stall is not None:
                    self.request("/api/agent/children/watch", child, {"stall_seconds": float(stall)})
                    configured = True
            except (OSError, json.JSONDecodeError) as e:
                failures += 1
                failed_at = clock() if failed_at is None else failed_at
                if failures >= 2 and clock() - failed_at >= timeout:
                    source = "connection:" + _digest([self.endpoint, self.project, child, last_event])
                    return {"id": source, "status": "unreachable", "child_key": child,
                            "pane_key": child, "source_event_id": source,
                            "detail": str(e), "url": pane_url(self.project, child)}
            else:
                failed_at, failures = None, 0
                r = rows[0]
                last_event = r["events"][-1]["id"] if r.get("events") else last_event
                if r["status"] not in ("registered", "running"):
                    return r["events"][-1]
            sleep(interval)
