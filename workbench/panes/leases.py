"""Worker leases (The owner's Yes, 05-11, on analysis/worker-stalls: "Build the worker leases"). Every unfinished delegated worker holds a lease that names what will wake it,
and a sweep each minute, in zero tokens, checks that thing from the live source. Kun's rule (firstmate fm-watch.sh, "absorb-only-on-positive-evidence"): silence is trouble unless
something proves otherwise, so a case nobody thought of lands on `none` and surfaces, where before it fell through (05-11: agent pane head sat 70 min, 58 of them with no process).

    lease    what proves it                                  broken when                           does
    turn     CLI busy (child_agents' 15 min stall clock)     as today                              as today
    limit    the reset time                                  as today (mate._limited)              as today
    loop     the first mate is working on the row            its own gates                         nothing here
    job      pid + birth, Slurm id or run card               ended, and no turn within 2 min       sends the worker what ended and how
                                                             alive, no CPU, log or card motion     sends the worker: look at it
                                                             for 30 min or 3x its usual gap
    person   an order, a question, "waiting on you", a       6 h, once, not while he sleeps        the front pane hears, once
             status line its sender has, `lease keep`
    none     nothing                                         2 min                                 sends the worker
    done     a report with ticks, his ledger, a verdict      never: a finished worker owes nothing

A send restarts a dead pane. Three sends with nothing to show, and the front pane hears, once per episode (the same worker on the same jobs). No send waits on the 90% meter: a wake costs about
EUR 0.0075 and a silent worker costs the owner an hour. The reaper (completion_outbox.holds) keeps a session with a live job on its lease, the fix for 05-11, where it closed a CLI 25 s before its
job ended. The watcher reads the sweep's beacon (tools/watcher/invariants_leases.py), so a dead sweep pages too: Kun's turn-end guard.

A job is its identity and never its text (the old 2 h clock compared 80 characters and woke the front pane on a 5-minute job with a 21 h clock). A job with motion is left alone however
old it is: `Live.sample` reads its process tree's CPU and the files it writes, or its report() card, and a job in the Slurm queue has the queue's own word and limit.

State lives on the row (`delegate.lease`), so a restart loses nothing. `python workbench/delegate.py lease off` brings the old way back. Rows quiet since before the first sweep ever ran are
never touched: there are hundreds of old ones, and waking them is exactly what a first sweep must not do.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import atomic

from ._live import keep

EVERY = float(os.environ.get("WB_LEASE_EVERY") or 60)
ENDED_GRACE = float(os.environ.get("WB_LEASE_ENDED") or 120)      # a job's end has this long to start a turn by itself, the CLI's own wake
NONE_GRACE = float(os.environ.get("WB_LEASE_NONE") or 120)        # a worker just told shows idle for a moment
STILL = float(os.environ.get("WB_LEASE_STILL") or 1800)           # no motion for this long, and never less than STILL_RATIO times its own usual gap
STILL_RATIO = 3
PERSON = float(os.environ.get("WB_LEASE_PERSON") or 6 * 3600)     # finite, "so a forgotten wait cannot rot invisibly" (Kun)
MAX_SENDS = 3
MOVE_CPU = 1 / 60                                                 # of one core: a second a minute. A poll loop in a shell stays under it, real work does not
AGE_OUT = 7 * 86400
OWNER_HERE = 1800                                                   # mate.OWNER_HERE: he typed in that pane just now
LOG_TAIL = 400_000                                                # bytes of a dead worker's pane log, to read its last report whole
AT_WORK = ("registered", "running", "stalled")
DONE_STATES = ("landed", "cleared", "handed")
LOOP_STATES = ("send", "held", "gates", "wait_review", "review", "landing", "limited")
PERSON_STATES = ("asked", "stuck", "paused")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_BUSY = keep(globals(), "_BUSY", threading.Lock)
_CACHE_LOCK = keep(globals(), "_CACHE_LOCK", threading.Lock)
_LAST = keep(globals(), "_LAST", lambda: {"t": 0.0})
_SEEN = keep(globals(), "_SEEN", dict)                            # job id -> {cpu, mark, t, motion_at, alive_at}: moves every minute, so it stays out of the row until it matters
_CACHE = keep(globals(), "_CACHE", lambda: {"path": None, "mtime": None, "data": {}})


# ── the switch and the beacon ──────────────────────────────────────────────────

def _state_dir():
    from . import mate
    return mate._state_dir()


def state_path():
    return _state_dir() / "lease-state.json"


def beacon_path():
    return _state_dir() / "lease-beacon.json"


def _read_state():
    path = state_path()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return {}
    with _CACHE_LOCK:
        if _CACHE["path"] != path or _CACHE["mtime"] != mtime:
            try: data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError): data = {}
            _CACHE.update(path=path, mtime=mtime, data=data if isinstance(data, dict) else {})
        return _CACHE["data"]


def _write_state(data):
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(path, json.dumps(data))       # a tmp per thread: the switch route and the sweep write at once


def on():
    """Leases are on unless switched off, so a broken file leaves them on: silence is the failure this exists for."""
    return not _read_state().get("off")


def set_on(want, now=None):
    got = dict(_read_state())
    got["off"] = not want
    got.setdefault("since", time.time() if now is None else now)
    _write_state(got)
    return not got["off"]


def _epoch(now):
    """When the first sweep ran: rows quiet since before that are never woken."""
    got = _read_state()
    if not got.get("since"):
        got = {**got, "since": now}
        _write_state(got)
    return float(got["since"])


def _beacon(now, kinds, sent):
    try:
        atomic.write_text(beacon_path(), json.dumps({"t": now, "pid": os.getpid(), "kinds": kinds, "sent": sent}))
    except OSError as e:
        print(f"[leases] beacon: {e}")


# ── the live source ────────────────────────────────────────────────────────────



class Live:
    """What is true right now, read once per sweep. Tests and the replay give their own (`find`, `alive`, `sample`, `how`)."""

    def __init__(self):
        from dashboard import progress
        from . import shellwake
        self.progress, self.shellwake = progress, shellwake
        self.table = progress._process_table()
        self.cards = None
        self.queued = None

    def _queue(self):
        """{Slurm job id: state}; empty where there is no Slurm."""
        if self.queued is None:
            self.queued = {}
            if self.shellwake.shutil.which("squeue"):
                try:
                    got = subprocess.run(["squeue", "-h", "-o", "%i %T"], capture_output=True, text=True, timeout=10, creationflags=NO_WINDOW)
                    self.queued = dict(x.split(None, 1) for x in got.stdout.splitlines() if " " in x.strip()) if got.returncode == 0 else {}
                except Exception:                        # noqa: BLE001 - raised here, it cost the first row of every sweep its reading (a refused squeue on a scratch server, 05-11); the rest of the sweep had the empty cache
                    pass
        return self.queued

    def _cards(self):
        if self.cards is None:
            self.cards = [c for c in self.shellwake._cards(Path(self.progress.STATUS_DIR) / ".attempts")]
        return self.cards

    def find(self, r, session):
        """The worker's jobs now, by identity: its processes, wherever its CLI went, its run cards, and its jobs in the Slurm queue, running or not yet."""
        sh = session if session is not None else SimpleNamespace(sid=r.get("child_sid") or "", key=r["child_key"], proc=None)
        jobs = list(self.shellwake.left_jobs(sh))
        sid = getattr(sh, "sid", "") or ""
        for jobid, state in self._queue().items():
            try:
                rec = json.loads((self.shellwake.GPUQ_JOBS / f"{jobid}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if sid and isinstance(rec, dict) and rec.get("sid") == sid:
                jobs.append({"id": f"slurm:{jobid}", "slurm": str(jobid), "queue": True, "line": f"Slurm job {jobid} ({rec.get('title') or rec.get('name') or ''}, {state})", "cmd": f"Slurm job {jobid}"})
        return jobs

    def alive(self, job):
        if job.get("queue"):
            return str(job.get("slurm")) in self._queue()
        if job.get("run"):
            for card, current in self._cards():
                if card.get("run") == job["run"] and current:
                    return not card.get("finished") and self.progress.liveness(card) == "alive"
            return False
        pairs = [(job.get("pid"), job.get("birth"))]
        if job.get("shell"):
            pairs.append(tuple(job["shell"]))
        for pid, birth in pairs:
            got = self.table.get(pid)
            if got is not None and abs(got[1] - float(birth or 0)) < 0.01:
                return True
        return False

    def sample(self, job):
        """(CPU seconds of its process tree or None, a mark that changes when it writes): None, None says the queue vouches for it."""
        if job.get("queue"):
            return None, None
        if job.get("run"):
            for card, current in self._cards():
                if card.get("run") == job["run"] and current:
                    return None, f"{card.get('done')}/{card.get('updated')}"
            return None, ""
        import psutil
        tree = {job.get("pid")} | ({job["shell"][0]} if job.get("shell") else set())
        for _ in range(8):                               # the table is flat: descendants, to a fair depth
            grew = {p for p, (ppid, _b) in self.table.items() if ppid in tree} - tree
            if not grew:
                break
            tree |= grew
        cpu, mark = 0.0, 0.0
        for pid in tree:
            try:
                p = psutil.Process(pid)
                t = p.cpu_times()
                cpu += t.user + t.system + t.children_user + t.children_system
                for f in p.open_files():
                    if f.mode != "r" and not f.path.startswith("/dev/"):
                        try:
                            mark = max(mark, os.stat(f.path).st_mtime)
                        except OSError:
                            pass
            except (psutil.Error, OSError):
                continue
        return cpu, mark

    def how(self, job):
        """How it ended, in the words of shellwake._how: its exit file (bg.py) or Slurm, else unknown."""
        try:
            sw = self.shellwake
            view = {"cmd": job.get("cmd"), "members": {(job.get("pid"), job.get("birth"))}}
            got = sw._exit_of(view, sw._exits())
            if got:
                view["exit"] = got[1]
            if job.get("slurm"):
                view["slurm"] = sw._scontrol(job["slurm"])
            if job.get("run"):
                for card, current in self._cards():
                    if card.get("run") == job["run"] and current:
                        view["card"] = card
            return sw._ended(view)
        except Exception:                                # noqa: BLE001 - the worker can read its own log
            return "ended (exit code unknown)"


def _session(key):
    from . import agent as A
    with A._SLOCK:
        return A._SESSIONS.get(key)


def _events_from_log(key):
    """The events a pane with no session left in its log: a reaped worker's last words, whole, where the row keeps 600 characters."""
    try:
        path = Path(_state_dir()) / f"{key}.jsonl"
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - LOG_TAIL))
            lines = f.read().decode("utf-8", "replace").splitlines()[1 if size > LOG_TAIL else 0:]
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("kind"):
            out.append(ev)
    return out


# ── the lease of one row ───────────────────────────────────────────────────────

def _heard_at(events):
    """When the worker last took a turn, from its own log. Not the row's `last_progress`: a CLI's death moves that too, and read as heard it dropped the job at the moment it ended (probe_leases, 05-11)."""
    for e in reversed(list(events or ())):
        if e.get("kind") in ("user", "text", "result", "tool"):
            return float(e.get("t") or 0)
    return 0.0


def _track(r, was_jobs, found, live, now, heard=0.0):
    """The job list after this look. Each stays by identity until its end has been heard. Motion, the time last seen alive and the end go on each job."""
    jobs = {k: dict(v) for k, v in (was_jobs or {}).items()}
    for j in found:
        if j["id"] not in jobs:
            jobs[j["id"]] = {**j, "found_at": now, "motion_at": now}
    for jid in list(jobs):
        j = jobs[jid]
        seen = _SEEN.setdefault(jid, {"motion_at": float(j.get("motion_at") or now), "alive_at": float(j.get("alive_at") or j.get("found_at") or now)})
        if not j.get("ended_at") and (any(x["id"] == jid for x in found) or live.alive(j)):
            cpu, mark = live.sample(j)
            dt = now - float(seen.get("t") or now)
            moved = j.get("queue") or (cpu is not None and seen.get("cpu") is not None and dt > 0 and (cpu - seen["cpu"]) / dt >= MOVE_CPU) or (bool(mark) and seen.get("mark") not in (None, mark))
            if moved:
                j["gap"] = max(float(j.get("gap") or 0), now - seen["motion_at"]) if not j.get("queue") else 0
                seen["motion_at"] = now
            seen.update(cpu=cpu, mark=mark, t=now, alive_at=now)
            if now - float(j.get("motion_at") or 0) >= 300 or seen["motion_at"] < float(j.get("motion_at") or 0):
                j["motion_at"], j["alive_at"] = seen["motion_at"], now
            j["moved_at"] = seen["motion_at"]
        elif not j.get("ended_at"):
            j["ended_at"] = seen["alive_at"]             # the last look that saw it: a turn its end started may have come and gone between two sweeps
            try:
                j["how"] = live.how(j)
            except Exception:                            # noqa: BLE001
                j["how"] = "ended (exit code unknown)"
        if j.get("ended_at") and heard > float(j["ended_at"]):
            jobs.pop(jid)                                # a turn came after its end: the worker has heard
            _SEEN.pop(jid, None)
    return jobs


def _person_reason(r, m, session, events, report):
    """Why a person owes the next step, or "": then its lease is a person, on the long clock."""
    from . import mate
    d = r.get("delegate") or {}
    if m.get("state") in PERSON_STATES:
        return m.get("why") or m["state"]
    asked = mate.question_of(report)
    if asked:
        return "a question: " + asked[:160]
    says = mate._says_it_waits(report)
    if says:
        return says[:160]
    if mate._on_an_order(events):
        return "stopped on an order"
    if d.get("serves"):
        return "its sender reads its stops"
    return ""


def _owner_here(key, now):
    from . import mate
    return mate._owner_is_here(key, now)


def _stopped_by_hand(events):
    """A Stop with no prompt since: the event stays when a send lifts the hold, and the first mate's own send lifts it (routes._send). Only a real prompt ends it: the loop's own nudges are no answer to a Stop."""
    from . import mate
    return any(e.get("kind") == "stopped" or (e.get("kind") == "result" and e.get("interrupted")) for e in events[mate._last_ask(events) + 1:])


def _held(r):
    """His hand on the pane: Stop and close both set the hold on automatic turns, and his next message lifts it (stopping._request_stop, routes._close, routes._send). The review of 05-11: the sweep did not ask, so a pane he closed was woken with its transcript moved aside, and his Stop drew a poke. `session.stopped_by_user` cannot say: it clears when the turn ends."""
    try:
        from .completion_outbox import Outbox
        return Outbox().blocked(r["project"], r["child_key"])
    except Exception:                                    # noqa: BLE001 - not knowing is no hold, as every reader of it does
        return False


def workers_of(rows):
    """{pane: names of its delegated workers that will still report to it}: at work, usage-limited, or in the first mate's hands (its result goes to the pane)."""
    out = {}
    for x in rows:
        d = x.get("delegate") or {}
        if not d or x.get("cancelled") or d.get("dropped") or d.get("signoff"):
            continue
        if x.get("status") in AT_WORK + ("limited",) or (d.get("mate") or {}).get("state") in LOOP_STATES:
            out.setdefault(x.get("parent_key"), []).append(str(d.get("name") or x.get("child_key"))[:60])
    return out


def _queued_for(key):
    """Names of this pane's briefs waiting in the memory queue: memqueue starts them, and their reports come back here."""
    try:
        from . import parked
        return [str(i.get("name") or i.get("id"))[:60] for i in parked.items(parent=key) if i.get("queued") and not i.get("error")]
    except Exception:                                    # noqa: BLE001 - not knowing is no wait, as every reader of it does
        return []


def classify(r, session, live, now, workers=None):
    """(lease, report, events): a pure reading of one row. `lease["kind"]` is one of the table's. Keeps its counters.
    `workers`: the names of its own delegated workers still to report (`workers_of`), a wait as real as a job's."""
    from . import delegation, mate, signoff
    d = r.get("delegate") or {}
    m = d.get("mate") or {}
    was = d.get("lease") or {}
    status = r.get("status")
    keep_ = {k: was[k] for k in ("sends", "told", "sent_at", "keep", "since", "kind", "ask") if k in was}
    if d.get("dropped") or d.get("signoff") or m.get("state") in DONE_STATES:
        return {"kind": "done"}, "", []
    if status == "limited":
        return {**keep_, "kind": "limit", "jobs": was.get("jobs") or {}}, "", []
    if status in AT_WORK:
        alive = {k: v for k, v in (was.get("jobs") or {}).items() if not v.get("ended_at")}     # at work: it has heard what ended
        for jid in set(was.get("jobs") or ()) - set(alive):
            _SEEN.pop(jid, None)
        return {**keep_, "kind": "turn", "jobs": alive}, "", []
    if status not in ("idle", "dead"):
        return {**keep_, "kind": "turn", "jobs": was.get("jobs") or {}}, "", []
    events = mate._events_of(session) if session is not None else _events_from_log(r["child_key"])
    try:
        report = delegation.last_report(list(events))[0] if events else ""
    except Exception:                                    # noqa: BLE001
        report = ""
    report = str(report or r.get("last_text") or "")
    jobs = _track(r, was.get("jobs"), live.find(r, session), live, now, _heard_at(events))
    alive = [j for j in jobs.values() if not j.get("ended_at")]
    ended = [j for j in jobs.values() if j.get("ended_at")]
    lease = {**keep_, "jobs": jobs}
    ask = (events[mate._last_ask(events)].get("t") if events and mate._last_ask(events) >= 0 else None)
    if ask and was.get("ask") and ask != was["ask"]:     # a real prompt since: a new episode
        for k in ("sends", "told", "sent_at", "keep"):
            lease.pop(k, None)
    if ask:
        lease["ask"] = ask
    helper = mate.is_review(r) or bool(d.get("serves"))
    has_ticks = signoff.has_ticks(report) and not (events and mate._asked_since_report(events, report))
    on_row = m.get("state") == "job"
    if has_ticks and not on_row and not m.get("state") in LOOP_STATES:
        return {"kind": "done"}, report, events          # the sender or the loop has its report; what it left running is the `left-running` send's
    if m.get("state") in LOOP_STATES:
        return {**lease, "kind": "loop"}, report, events
    if _held(r) or _stopped_by_hand(events):             # jobs stay tracked above, so what he stopped frees its CLI when they end; nobody hears, the front pane neither
        return {**lease, "kind": "held", "why": "stopped or closed by hand; its next message lifts this"}, report, events
    kept = (lease.get("keep") or {})
    if kept and kept.get("ids") and not (set(kept["ids"]) & {j["id"] for j in alive}):     # what it kept up has gone
        lease.pop("keep", None)
        kept = {}
    if kept:
        return {**lease, "kind": "person", "why": "says: " + str(kept.get("why"))[:160]}, report, events
    says = (mate.question_of(report) or mate._says_it_waits(report)) if alive else ""
    if says:                                             # what it left up (a test copy on 03-11) is not what it waits on; a job's end still reaches it below
        return {**lease, "kind": "person", "why": says[:160]}, report, events
    if alive:
        return {**lease, "kind": "job", "why": "alive"}, report, events
    if ended:
        return {**lease, "kind": "job", "why": "ended"}, report, events
    if helper or d.get("ready_ticks"):                   # its report with ticks is on the ledger. Not `ready_at`: every report sets that, "still running" too (probe_leases, 05-11)
        return {**lease, "kind": "done"}, report, events
    waits = list(workers or ()) or _queued_for(r["child_key"])
    if waits:                                            # 19-11 14:45: second mate wb-example123 was told "nothing will wake you" with four workers running. Their reports wake it;
        return {**lease, "kind": "person", "why": f"its {len(waits)} worker{'' if len(waits) == 1 else 's'} report to it: " + "; ".join(waits)[:140]}, report, events   # the 6 h person clock still catches a wait that rots
    why = _person_reason(r, m, session, events, report)
    if why:
        return {**lease, "kind": "person", "why": why}, report, events
    if _owner_here(r["child_key"], now):
        return {**lease, "kind": "person", "why": "The owner is talking in that pane"}, report, events
    return {**lease, "kind": "none", "why": "nothing will wake it"}, report, events


# ── what a broken lease does ───────────────────────────────────────────────────

def _threshold(j):
    return max(STILL, STILL_RATIO * float(j.get("gap") or 0))


def _names(jobs):
    return "; ".join(str(j.get("line") or j.get("cmd"))[:160] for j in jobs)[:500]


def _due(lease, now):
    """(the kind of wake, its text for the worker) when the lease is broken now, or None."""
    from . import mate
    jobs = list((lease.get("jobs") or {}).values())
    since = float(lease.get("since") or now)
    if lease.get("kind") == "job":
        alive = [j for j in jobs if not j.get("ended_at")]
        if alive:
            hung = [j for j in alive if now - float(j.get("moved_at") or j.get("motion_at") or now) >= _threshold(j)]
            if len(hung) == len(alive):                  # any motion is proof of life for the worker's wait
                gap = int(min(now - float(j.get("moved_at") or j.get("motion_at") or now) for j in hung) // 60)
                return "still", (f"Your job has shown no CPU, log or card motion for {gap} min: {_names(hung)}\nLook at it. If it hung, kill it and rerun or say what you need. If it is meant to wait (a server, a watch), "
                                 "say why with `python workbench/delegate.py lease keep \"<why>\"` and stop: nobody pokes you about it for 6 h. " + mate.QUESTION_HOW)
            return None
        if not jobs: return None
        last = max(float(j["ended_at"]) for j in jobs)
        if now - last >= ENDED_GRACE:
            what = "; ".join(f"{str(j.get('cmd'))[:160]}: {j.get('how') or 'ended'}" for j in jobs)[:600]
            return "ended", f"Your job ended and no turn of yours has followed: {what}\nRead its result and carry on to your report. " + mate.QUESTION_HOW
        return None
    if lease.get("kind") == "none" and now - since >= NONE_GRACE:
        return "none", ("You stopped and nothing will wake you: no job of yours is alive and nobody owes you an answer. Carry on with the task, or write your report with its [done] / [open] / [why-not] ticks. "
                        "If you wait on a person or on something else that will not wake you, say so with `python workbench/delegate.py lease keep \"<what>\"` and stop. " + mate.QUESTION_HOW)
    return None


def _asleep():
    try:
        tools = str(Path(__file__).resolve().parents[2] / "tools")
        if tools not in sys.path: sys.path.insert(0, tools)
        import sleep as owner_sleep
        return bool(owner_sleep.asleep())
    except Exception:                                    # noqa: BLE001 - not knowing reads awake, as every reader of it does
        return False


def _front(r, lease, why, now):
    """The front pane hears, once per episode."""
    from . import mate
    name = (r.get("delegate") or {}).get("name") or r["child_key"]
    tag = f"lease-{int(float(lease.get('since') or now))}-{lease.get('kind')}-{lease.get('sends') or 0}"
    try:
        mate._mail(r, "lease", f'"{name}" {why}\nWorker {r["child_key"]}: `delegate.py read {r["child_key"]}`, then send it on, stop it, or ask the owner.', now=now, tag=tag)
    except ValueError as e:                              # the outbox refuses one id with two texts: it went
        print(f"[leases] mail: {e}")
    return {**lease, "told": True}


def act(r, lease, now, send=None):
    """One sweep's action on a lease. (the lease as it now stands, did it spend a wake)."""
    from . import mate
    if lease.get("told"):
        return lease, False
    if lease.get("kind") == "person":
        since = float(lease.get("since") or now)
        if now - since < PERSON or _asleep():
            return lease, False
        hours = int((now - since) // 3600)
        return _front(r, lease, f"has waited {hours} h on a person: {lease.get('why')}. Answer it, stop it, or leave it; this comes once.", now), False
    due = _due(lease, now)
    if not due:
        return lease, False
    kind, text = due
    sends = int(lease.get("sends") or 0)
    if sends >= MAX_SENDS:
        return _front(r, lease, f"stays silent after {sends} sends of the lease sweep: {kind}. {_names((lease.get('jobs') or {}).values())}", now), False
    if abs(now - mate._PACE["wake"]) < mate.WAKE_PACE:   # 21 workers died at once at 21:44 on 02-11; the next sweep takes the next one
        return lease, False
    say = send or mate._say
    ok, why = say(r["child_key"], r["project"], text)
    mate._PACE["wake"] = now
    if not ok:
        refused = int(lease.get("refused") or 0) + 1
        mate._log(r, "lease-refused", why, now=now)
        if refused >= MAX_SENDS:
            return _front({**r}, {**lease, "refused": refused}, f"cannot be reached, {refused} sends refused: {why}", now), False
        return {**lease, "refused": refused}, False
    mate._log(r, "lease-" + kind, _names((lease.get("jobs") or {}).values()), now=now, n=sends + 1)
    out = {**lease, "sends": sends + 1, "sent_at": now, "refused": 0, "since": now}
    jobs = {}
    for jid, j in (out.get("jobs") or {}).items():
        jj = dict(j)
        if kind == "ended":
            jj["ended_at"] = now
        elif kind == "still":
            jj["moved_at"] = jj["motion_at"] = now
            if jid in _SEEN:
                _SEEN[jid]["motion_at"] = now
        jobs[jid] = jj
    out["jobs"] = jobs
    return out, True


def holds(session):
    """The reaper's question: does a job on this session's lease still need its CLI? Not a forgotten one: as for shellwake's own jobs, up to its hold (6 h, 48 h for bg.py)."""
    try:
        if not on():
            return False
        from . import delegation, shellwake
        r = delegation.record_of(getattr(session, "key", None))
        if not r or r.get("cancelled"):
            return False
        now = time.time()
        for j in (((r.get("delegate") or {}).get("lease") or {}).get("jobs") or {}).values():
            if j.get("ended_at"):
                if now - float(j["ended_at"]) < ENDED_GRACE:     # the CLI's own wake for it has this long to land; a closed CLI loses it
                    return True
                continue
            if now - float(j.get("birth") or j.get("born") or j.get("found_at") or now) < shellwake._hold_max({"cmd": j.get("cmd")}):
                return True
    except Exception:                                    # noqa: BLE001
        return False
    return False


# ── the sweep ──────────────────────────────────────────────────────────────────

def _changed(was, new):
    """Whether the row must be written: the moving parts of a job stay in _SEEN."""
    def strip(x):
        return {k: ({i: {a: b for a, b in v.items() if a != "moved_at"} for i, v in val.items()} if k == "jobs" else val) for k, val in (x or {}).items()}
    return strip(was) != strip(new)


def sweep(monitor, now=None, live=None, send=None):
    """Every delegated row, one reading. Returns {kind: rows}."""
    now = time.time() if now is None else now
    live = live or Live()
    epoch = _epoch(now)
    kinds, sent, active_jids = {}, 0, set()
    rows = list(monitor.children(slim=True))
    owed = workers_of(rows)
    for r in rows:
        d = r.get("delegate")
        if not d or r.get("cancelled"):
            continue
        last = max(float(r.get("last_progress") or 0), float(r.get("changed") or 0), float(r.get("created") or 0))
        if last < epoch and not d.get("lease"):
            continue
        if now - last > AGE_OUT:
            continue
        was = d.get("lease") or {}
        if was.get("kind") == "done" and last <= max(float(was.get("since") or 0), float(was.get("seen") or 0)):
            # finished, and nothing on the row since (a new turn moves `changed`): it owes nothing, so no process or journal walk.
            # 20-11 (bottleneck doctor): 518 of 536 rows were done and each walked ~2 000 processes and 4 940 journals, so a pass
            # ran for minutes on a busy machine, the beacon went stale (19:15, 20:0x) and the thread took 31 % of a server core.
            kinds["done"] = kinds.get("done", 0) + 1
            continue
        try:
            session = _session(r["child_key"])
            lease = classify(r, session, live, now, workers=owed.get(r["child_key"]))[0]
            if lease["kind"] != was.get("kind"):
                lease["since"] = now
                if lease["kind"] == "person" or was.get("kind") in ("turn", "loop", None):
                    lease.pop("told", None)
            lease.setdefault("since", was.get("since") or now)     # same kind, same episode: a reading that drops `since` ("done") kept rewriting 57 rows a minute (17-11)
            if lease["kind"] == "done":
                lease["seen"] = last                     # the row as this reading found it: the skip above holds until the row moves again
            if lease["kind"] != "done" and not sent:     # one wake a sweep: mate's WAKE_PACE
                lease, spent = act(r, lease, now, send)
                sent += int(bool(spent))
            elif lease["kind"] == "person":
                lease, _spent = act(r, lease, now, send)
            active_jids.update((lease.get("jobs") or {}).keys())
            kinds[lease["kind"]] = kinds.get(lease["kind"], 0) + 1
            if _changed(was, lease):
                if was.get("kind") != lease["kind"]:
                    from . import mate
                    if lease["kind"] not in ("turn", "done") or was.get("kind") not in (None, "turn"):
                        mate._log(r, "lease", f"{was.get('kind')} -> {lease['kind']}: {lease.get('why') or ''}", now=now)
                acted = any(lease.get(k) != was.get(k) for k in ("sends", "told", "refused"))     # a wake or a mail went: durable now
                (monitor.note if acted else getattr(monitor, "note_later", monitor.note))(r["child_key"], lease=lease)     # the rest: one write a sweep, not one a row
        except Exception as e:                           # noqa: BLE001 - one row never stops the others
            print(f"[leases] {r.get('child_key')}: {e}")
    for jid in [k for k in _SEEN if k not in active_jids]: _SEEN.pop(jid, None)
    _beacon(now, kinds, sent)
    return kinds


def tick(monitor, now=None):
    """The child monitor's sweep, every 5 s: at most one pass a minute, in a thread, in the one process that sends."""
    t = time.time() if now is None else now
    if t - _LAST["t"] < EVERY or not on():
        return False
    from . import agent as A
    if not A._resume_at._own():
        return False
    if not _BUSY.acquire(blocking=False):
        return False
    _LAST["t"] = t

    def run():
        try:
            sweep(monitor)
        except Exception as e:                           # noqa: BLE001 - the next pass reads the rows again; a stale beacon pages
            print(f"[leases] sweep: {e}")
        finally:
            _BUSY.release()
    try: threading.Thread(target=run, name="lease-sweep", daemon=True).start()
    except BaseException: _BUSY.release(); raise
    return True


def words(lease, now=None):
    """The lease in a few words, for bearings: what will wake this worker."""
    now = time.time() if now is None else now
    if not lease or lease.get("kind") in (None, "done", "turn", "loop"):
        return ""
    bit = lease["kind"]
    if lease.get("why"):
        bit += f" {str(lease['why'])[:80]}"
    jobs = [j for j in (lease.get("jobs") or {}).values() if not j.get("ended_at")]
    if jobs:
        bit += f", moved {int((now - max(float(j.get('moved_at') or j.get('motion_at') or now) for j in jobs)) // 60)} min ago"
    return bit


# ── the routes ─────────────────────────────────────────────────────────────────

def _route_keep(q, body):
    """`delegate.py lease keep "<why>"`: a worker says what it waits on that will not wake it. A person lease from here: the front pane hears at 6 h, and nothing pokes it before."""
    from . import agent as A, signoff
    body = body if isinstance(body, dict) else {}
    no = signoff._gate(body)
    if no:
        return no
    key = str((body.get("_peer") or {}).get("agent_key") or body.get("worker") or "")
    monitor = A._children()
    r = monitor.get(key)
    if not r or not r.get("delegate"):
        return {"error": f"{key!r} is not a delegated worker"}
    why = str(body.get("why") or "").strip()
    if not why:
        return {"error": "say why it must wait"}
    lease = dict((r["delegate"].get("lease") or {}))
    now = time.time()
    lease["keep"] = {"why": why[:300], "at": now, "ids": [k for k, j in (lease.get("jobs") or {}).items() if not j.get("ended_at")]}
    lease.update(sends=0, since=now)
    lease.pop("told", None)
    monitor.note(key, lease=lease)
    return {"ok": True, "lease": words({**lease, "kind": "person", "why": why}, now)}


def _route_switch(q, body):
    """`delegate.py lease on|off`: only a pane he talks to, from itself."""
    from . import signoff
    body = body if isinstance(body, dict) else {}
    no = signoff._gate(body)
    if no:
        return no
    me, why = signoff._pane_of(body)
    if me is None:
        return {"error": why}
    return {"ok": True, "on": set_on(bool(body.get("on")))}


def _route_status(q):
    from . import agent as A
    try:
        beacon = json.loads(beacon_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        beacon = {}
    now = time.time()
    rows = [{"key": r["child_key"], "name": (r.get("delegate") or {}).get("name"), "lease": words((r.get("delegate") or {}).get("lease"), now)}
            for r in A._children().children(slim=True) if r.get("delegate") and not r.get("cancelled") and words((r.get("delegate") or {}).get("lease"), now)]
    return {"on": on(), "beacon": beacon, "rows": rows}


ROUTES = {"/api/agent/lease/keep": _route_keep, "/api/agent/lease/switch": _route_switch, "/api/agent/lease/status": _route_status}
