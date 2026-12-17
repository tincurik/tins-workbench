"""Workers waiting for memory, started by themselves when room returns ("my whole workbench crashed").

panes/memgate.py says whether there is room. Two things wait here, as parked items (panes/parked.py) with `wait: "memory"`,
so a server restart loses neither:

  a start    delegate.py start refused it (delegate._cap). The tick runs `delegate.py start --parked <id>`.
  a resume   a message to a worker whose CLI is gone (`hold`, called by each provider's send). The tick sends the message,
             which starts the CLI. Several messages to one worker share one item and go in order. A Local provider pane that
             nobody is looking at (a harness starts at every turn: the Qwen review loop, panecrew, bughunt) waits the same way
             from its first message, as it has no start gate. Stop or close drops what waits (`cancel`).

Order (what he waits on starts before reviews and background work): a message to a worker whose CLI is gone,
then a start of one of the owner's own panes, then other workers, then helpers (`--serves`: blind reviews); oldest first within
a class (`priority`). Each start takes its kind's measured size (panes/memsize.py) off the room above the owner's floor (panes/memgate.py); the
first one that does not fit holds the ones behind it on the server, so a small review never starves a mate of the room it is waiting for. At
most MAX_PER_TICK per EVERY seconds (the CPU burst of a CLI starting, not memory). The owner's own panes never wait, and neither
does a worker whose pane is open in front of him. A discuss seat waits in its room's thread instead (`no_room`,
discuss.Room._memory_ok): an unanswered send would read as silence. The tick also moves hosts still in the server's box
(agentbox.sweep or its timer).

The laptop is filled first ("i want laptop max loaded with compute btw at all times it should be priority filled"): a
waiting start whose brief needs nothing only the server has goes to the owner's laptop whenever it has room, before the server's own slot is used
(workbench/laptoprun.py room(): slots from live free RAM above the reserve, its cores and CPU; WB_LAPTOP=0 turns it off). The tick
runs `delegate.py start --parked <id> --laptop` as many times as the room has slots: each start takes one off the cached reading
(take_slot), a start of an earlier tick that is still copying counts for PRE_MARK_S and then through inflight.json (the reading lags a
start by its ~35 s of copying; blind review 17-11: six waiting rows began six on three slots), the server's slots take the rest.
An item waits until room returns. WB_MEMQUEUE_LIMIT_S, unset by default, ends a wait: a start leaves the queue with its brief
kept, a message is dropped, and the parent hears either way. `delegate.py list` shows what waits. A parent hears of a wait it
did not see printed (an automatic send to a worker whose CLI is gone) once, after TELL_S. Tests: test_memgate.py.
"""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from . import agentbox, memgate, parked, providers, worker_cap

GIB = 1024 ** 3

EVERY = 10
MAX_PER_TICK = 2
STALE_S = 300           # a start that has said nothing this long is over
MAX_FAILS = 3
VIEWED_S = 30           # someone looked at the pane this recently: it is the owner's now
TELL_S = 60             # a shorter wait is not worth waking the parent for
WS = Path(__file__).resolve().parents[2]
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def waiting():
    """Everything waiting for memory, in the order it starts (`priority`, then oldest first)."""
    return ordered([r for r in parked.items() if r.get("queued") and r.get("wait") == "memory"])


def position(item_id):
    ids = [r["id"] for r in waiting()]
    return ids.index(item_id) + 1 if item_id in ids else len(ids) + 1


def kind_of_key(key):
    """"review" | "worker" for a delegated worker's key, None for anything that is not one (The owner's own panes)."""
    from . import delegation
    d = (delegation.record_of(key) or {}).get("delegate") or None
    if not d:
        return None
    return "review" if d.get("serves") else "worker"


def kind_of_row(row):
    """The kind a waiting item will be: a message goes to an existing worker (its own kind); a start by its flags."""
    if row.get("resume"):
        return kind_of_key(row["resume"]) or "worker"
    job = row.get("job") or {}
    return "review" if job.get("serves") else "worker"


def priority(row):
    """Order of the queue (lower first): 0 a message to a worker whose CLI is gone (someone woke it: a wake, the owner, its
    orchestrator), 1 a start of one of the owner's own panes (he waits on it: `owner_waits` in the job), 2 any other worker, 3 a helper
    (`--serves`: a blind review) or other background work."""
    if row.get("resume"):
        return 0
    job = row.get("job") or {}
    if job.get("serves"):
        return 3
    if job.get("owner_waits"):                                      # set by delegate.py when the parent is a pane the owner talks to
        return 1
    return 2


def ordered(rows):
    return sorted(rows, key=lambda r: (priority(r), r.get("created") or 0))


def sample(now=None):
    """Keep the size history true (panes/memsize.py): one reading per tick, whatever waits."""
    try:
        from . import memsize
        memsize.sample(memgate.boxes()[1], kind_of_key, now)
    except Exception as e:                    # noqa: BLE001 - the gate then works from older numbers
        _note("memqueue.sample", e)


def _held(key):
    return next((r for r in waiting() if r.get("resume") == key), None)


def _alive(session):
    p = session.proc
    return bool(p and p.poll() is None)


def _viewed(session, now):
    return any(now - t < VIEWED_S for t in list(session.viewers.values()))


def _had_turns(session):
    """As ensure() reads it. A first prompt came through the start gate; it is not a resume."""
    return bool(session.proc is not None or session.turns > 0 or session._resumed
                or any(e.get("kind") == "user" for e in list(session.events)))


def _queue_runs():
    """As agent._memqueue_loop decides (enabled by default whenever server.py runs; WB_MEMQUEUE=0 disables)."""
    return os.environ.get("WB_MEMQUEUE", "1") != "0"


def _gated(session):
    from . import delegation
    if delegation.is_worker(session.key):
        return _had_turns(session)                # its first prompt came through delegate.py's start gate
    return providers.get_adapter(session.provider).caps.supports_local_memqueue_gate and _queue_runs()


def no_room(session):
    """Why this session's CLI must not start now, or None. For a caller that waits itself. Anything unreadable says go."""
    try:
        if _alive(session) or _viewed(session, time.time()):
            return None
        room = memgate.read()
        if memgate.fit(room, [kind_of_key(session.key) or "worker"], [session.key]):
            return None
        return room.get("why") or memgate.line(room)
    except Exception:
        return None


def cancel(key, session=None):
    """Stop or close on a pane whose message waits: the message goes and nothing starts later. True if one waited."""
    try:
        row = _held(key)
        if row is None:
            return False
        parked.remove(row["id"])
        if session is not None:
            session._memory_wait = None
            session._put({"kind": "notice", "text": "Stopped: the message that waited for memory was dropped."})
            session.save_meta()
        return True
    except Exception:
        return False


def _closed(key):
    """The pane is gone: a send would build an empty session and start a fresh CLI with no context."""
    from . import agent as A
    return key not in A._SESSIONS and not (A.STATE_DIR / f"{key}.meta.json").exists()


def _weekly_reserve_for(provider, now=None, model=None):
    """Active 98% weekly-reserve block for `provider` (and, on agy, the bucket `model` bills to), or None (never blocks
    on import/read errors)."""
    try:
        from ._agent import prelimit
        return prelimit.weekly_reserve_status(provider, now=now, model=model)
    except Exception:
        return None


_MODEL_PROVIDERS = ((("google:", "gemini-", "gemini_", "agy:"), "google"), (("openai:", "gpt-", "codex", "o3", "o4-"), "openai"),
                    (("local:",), "local"), (("anthropic:", "claude", "opus", "sonnet", "haiku"), "anthropic"))


def _row_provider(row, sessions=None):
    """Best-effort provider ('google', 'openai', 'local' or 'anthropic') for a parked memqueue item."""
    job = row.get("job") or {}
    if prov := str(job.get("provider") or row.get("provider") or "").strip().lower():
        return prov
    if not job.get("model") and sessions and (rk := row.get("resume")) and (p := getattr(sessions.get(rk), "provider", None)):
        return str(p).lower()
    if model := str(job.get("model") or row.get("model") or "").strip().lower():
        for prefixes, prov in _MODEL_PROVIDERS:
            if model.startswith(prefixes):
                return prov
    for k in (row.get("resume"), row.get("parent")) if sessions else ():
        if k and (p := getattr(sessions.get(k), "provider", None)):
            return str(p).lower()
    return "anthropic"


def _row_model(row, sessions=None):
    """Best-effort model of a parked item (picks agy's Claude/GPT bucket vs the Gemini one), or None."""
    job = row.get("job") or {}
    if job.get("model") or row.get("model"):
        return job.get("model") or row.get("model")
    if sessions:
        k = row.get("resume")
        if k and k in sessions:
            return getattr(sessions[k], "model", None)
    return None


def hold(session, prompt, shots=None, priority=False):
    """The session is about to start its CLI for this message: True when the message waits here instead. Callers hold
    session.life. Anything unreadable lets the message through."""
    try:
        if getattr(session, "guest", None):
            return False
        from . import delegation
        if _alive(session) or not _gated(session):
            return False
        wk = _weekly_reserve_for(getattr(session, "provider", "anthropic"), model=getattr(session, "model", None))
        if _viewed(session, time.time()) and not wk:
            return False
        row = _held(session.key)
        room = memgate.read()
        if not wk and row is None and memgate.fit(room, [kind_of_key(session.key) or "worker"], [session.key]):
            return False
        record = delegation.record_of(session.key) or {}
        name = (record.get("delegate") or {}).get("name") or getattr(session, "name", "") or session.key
        entry = [prompt, list(shots or []), bool(priority)]
        if row is not None:                   # None: the tick released or a stop cancelled the item meanwhile
            row = parked.update(row["id"], prompts=list(row.get("prompts") or []) + [entry])
        if row is None:
            row = parked.park(name, prompt or "(image)", record.get("parent_key"), session.pid, queued=True,
                              wait="memory", resume=session.key, prompts=[entry])
        pos = position(row["id"])
        if wk:
            why_txt = f"paused at {wk['pct']:.1f}% of {wk['provider']} weekly limit ({wk['cap']:.0f}% reserve for essential chat)"
            notice = f'"{name}" waits: {why_txt}. It is number {pos} in the queue and carries on by itself when the limit resets.'
        else:
            why_txt = room.get("why") or memgate.line(room)
            notice = f'"{name}" waits for memory: {why_txt}. It is number {pos} in the queue and carries on by itself when room returns.'
        session._memory_wait = {"id": row["id"], "position": pos, "why": why_txt}
        session._put({"kind": "notice", "text": notice})
        session.save_meta()
        return True
    except Exception:
        return False


def _mail(row, text, attempt=None, outcome="failure"):
    from .completion_outbox import Outbox
    Outbox().enqueue(project=row.get("project") or "workspace", parent_key=row.get("parent") or "",
                     attempt_id=attempt or "memqueue-" + row["id"], outcome=outcome, summary=text, source="watcher:memqueue")


def _tell(rows, room, now):
    """One note per parent for the waits nobody printed to it. delegate.py marks the ones it printed (`told`)."""
    due = {}
    for row in rows:
        if row.get("parent") and not row.get("told") and now - (row.get("created") or now) >= TELL_S:
            due.setdefault(row["parent"], []).append(row)
    for group in due.values():
        names = ", ".join(f'"{r.get("name")}" ({r["id"]})' for r in group)
        try:
            _mail(group[0], f"Waiting for memory: {names}. {room.get('why') or memgate.line(room)}. What was sent to them is kept, "
                            "and they carry on by themselves when room returns. `delegate.py list` shows the queue.",
                  "memqueue-wait-" + group[0]["id"], "unknown")
            for r in group:
                parked.update(r["id"], told=now)
        except Exception as e:
            _note("memqueue.tell", e)


def _limit():
    """Seconds an item may wait; 0 (the default) waits until room returns."""
    try:
        return max(0.0, float(os.environ.get("WB_MEMQUEUE_LIMIT_S") or 0))
    except ValueError:
        return 0.0


def _expire(row, limit):
    waited, name = f"{limit / 60:.0f} min", row.get("name")
    key = row.get("resume")
    if key:
        from . import agent as A
        cancel(key, None if _closed(key) else A._get(row.get("project") or "workspace", key))
        text = (f'A message to the worker "{name}" waited for memory past the limit of {waited} and was dropped: '
                f'{str(row.get("brief"))[:300]}')
    else:
        parked.update(row["id"], wait=None, starting=None, error=f"waited for memory past the limit of {waited}")
        text = (f'The queued worker "{name}" waited for memory past the limit of {waited} and left the queue. Its brief is '
                f'kept: `delegate.py start --parked {row["id"]}`.')
    if row.get("parent"):
        try:
            facts = _holders()
        except Exception as e:
            facts = ""
            _note("memqueue.holders", e)
        _mail(row, text + (f" {facts}." if facts else ""), "memqueue-limit-" + row["id"])


def _holders(n=3):
    """The memory facts a parent needs to choose what to stop: "the server has N MB available; largest panes: a 1200 MB, ..." (the
    agents' and the front panes' slices, hard memory per pane as memsize.scopes measures it). Unreadable parts are left out."""
    from . import delegation, memsize
    avail = memgate._avail()
    sizes = {}
    for box in memgate.boxes()[1:]:
        for k, h in memsize.scopes(box).items():
            sizes[k] = max(h, sizes.get(k, 0))
    top = sorted(sizes.items(), key=lambda kv: -kv[1])[:n]
    names = []
    for k, h in top:
        name = (((delegation.record_of(k) or {}).get("delegate") or {}).get("name") or "").strip()
        names.append(f'{f"{name} ({k})" if name else k} {h // memsize.MIB} MB')
    head = f"the server has {avail // memsize.MIB} MB available" if avail is not None else "the server's free memory is unread"
    return head + ("; largest panes: " + ", ".join(names) if names else "; no pane's memory could be read")


def _give_up(row, why):
    parked.update(row["id"], wait=None, starting=None, error=why[-300:])
    try:
        facts = _holders()
    except Exception as e:
        facts = ""
        _note("memqueue.holders", e)
    try:
        _mail(row, f'The queued worker "{row.get("name")}" could not start by itself after {MAX_FAILS} tries, so it left the '
                   f'memory queue: {why[-300:]}. {facts + ". " if facts else ""}Its brief is kept: `delegate.py start --parked {row["id"]}`.')
    except Exception:
        pass


def _run_start(row, laptop=False, cloud=False):
    from . import delegation
    cmd = [sys.executable, str(WS / "workbench" / "delegate.py"), "--server", delegation.server_url(),
           "--parent", str(row.get("parent")), "--project", str(row.get("project")), "start", "--parked", row["id"]]
    if laptop:
        cmd.append("--laptop")
    env = {**os.environ, "WB_CLOUD_OVERFLOW": "1"} if cloud else None      # delegate._route_cloud then lets a waiting start go to the cloud
    try:
        r = subprocess.run(cmd, cwd=str(WS), capture_output=True, text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=STALE_S, creationflags=NO_WINDOW, env=env)
        out, ok = (r.stdout or "") + (r.stderr or ""), r.returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        out, ok = str(e), False
    now = parked.update(row["id"], starting=None)      # None: it started, and start_one removed the item
    if ok or now is None or "waits for memory" in out or "the cap is" in out:
        return
    fails = int(now.get("fails") or 0) + 1
    parked.update(row["id"], fails=fails, error=out[-300:])
    if fails >= MAX_FAILS:
        _give_up(now, out)


def _start(row, laptop=False, cloud=False):
    parked.update(row["id"], starting=time.time(), **({"laptop": True} if laptop else {}), **({"cloud": True} if cloud else {}))
    threading.Thread(target=_run_start, args=(row, laptop, cloud), daemon=True, name="memqueue-start").start()


def _cloud_takes(row):
    """True when this waiting start should leave the server's queue for the cloud now ("offload as many as possible to cloud in
    hackathons when we start bottlenecking"): it waits because the server is out of agent room, its brief is repo-only (cloudroute.decide),
    it did not ask to stay here, and the cloud lane is open (the credit, or the plan meter with paid extra usage off). WB_CLOUD=0 turns
    the drain off. Anything unreadable says no."""
    try:
        if os.environ.get("WB_CLOUD") == "0" or row.get("fails") or row.get("resume"):
            return False
        job = row.get("job") or {}
        if any(job.get(k) for k in ("local", "serves", "keep", "guest", "owner_waits")):
            return False                   # a review, his own pane's start or a --local start stays here
        wb = str(WS / "workbench")
        if wb not in sys.path:
            sys.path.insert(0, wb)
        import cloudroute
        import cloudrun
        if cloudroute.decide(row.get("brief") or "")["where"] != "cloud":
            return False
        try:
            c = cloudrun.credit()
        except (RuntimeError, OSError, ValueError):
            return False                   # usage endpoint refusing / stale > 30 min / no creds: fail closed without spamming errlog
        return cloudroute.lane_ok(*cloudrun.lane(c), overflow=True)[0]
    except Exception as e:
        _note("memqueue.cloud", e)
        return False


PRE_MARK_S = 60                    # a laptop start this young is not yet counted anywhere else


def _laptop_takes(row, rows, now):
    """True when this waiting start should go to the laptop now: the laptop is filled first ("i want laptop max loaded
    with compute btw at all times it should be priority filled"), so the server having a slot does not matter; the brief must need nothing
    only the server has and the laptop must have a slot (live free RAM and CPU, laptoprun.room). Starts already under way on the laptop were
    taken off its cached reading (take_slot). Anything unreadable says no."""
    try:
        if os.environ.get("WB_LAPTOP") == "0" or row.get("fails"):
            return False
        job = row.get("job") or {}
        if any(job.get(k) for k in ("local", "serves", "keep", "guest")):
            return False                   # it asked to stay on server: a `--local --serves` blind review sent here counted for nothing and a second one started (bug hunt G, 19-11)
        import laptoprun
        if not laptoprun.default_route(row.get("brief") or "", busy=laptoprun.LAPTOP_FIRST)[0]:
            return False
        # a start of an earlier tick is not in the laptop's reading or in inflight.json until its process has begun copying (~1 min)
        young = sum(1 for r in rows if r.get("laptop") and r.get("starting") and now - r["starting"] < PRE_MARK_S)
        return laptoprun.room()["slots"] - young > 0
    except Exception as e:
        _note("memqueue.laptop", e)
        return False


def _laptop_took():
    try:
        import laptoprun
        laptoprun.take_slot()
    except Exception as e:
        _note("memqueue.laptop_took", e)


def _release(row, session):
    """Send what waited. The item goes first, so the send does not find it and wait again."""
    parked.remove(row["id"])
    session._memory_wait = None
    try:
        can_prio = providers.get_adapter(session.provider).caps.supports_priority
        for prompt, shots, priority in row.get("prompts") or []:
            if priority and can_prio:
                session.send(prompt, shots, priority=True)
            else:
                session.send(prompt, shots)
    except Exception as e:
        try:
            _mail(row, f'A message to the worker "{row.get("name")}" waited for memory and could not be delivered: {e}')
        except Exception:
            pass


def _count_ok(row):
    from . import agent as A
    rows = A._children().children(parent=row.get("parent"), project=row.get("project"), slim=True)
    return worker_cap.free_slots(rows, row.get("parent")) > 0


def _note(where, e):
    try:
        import errlog
        errlog.record(where, e)
    except Exception:
        pass


FLY_S = 45                 # a start that began this recently has no scope in the reading yet: its size is held back for it


def _fly_reserve(rows, now):
    """Memory of the starts in flight that no scope shows yet (memgate.read counts a scope once it exists)."""
    return sum(memgate.size(kind_of_row(r), r.get("resume"))[0] for r in rows if r.get("starting") and now - r["starting"] < FLY_S)


def tick(now=None):
    try:
        if not agentbox.ensure_sweeper():  # its timer runs outside the box; a host without one sweeps from here
            agentbox.sweep()
    except Exception as e:                 # moving hosts must not stop the queue
        _note("agentbox.sweep", e)
    now = time.time() if now is None else now
    sample(now)
    rows = waiting()
    if not rows:
        return 0
    from . import agent as A
    room = memgate.read(now)
    _tell(rows, room, now)
    limit = _limit()
    flying = lambda r: bool(r.get("starting")) and now - r["starting"] < STALE_S
    free = MAX_PER_TICK - sum(map(flying, rows))        # a rate: the CPU burst of a CLI starting, not memory
    left = None if room["slots"] is None else (room.get("room") or 0) - _fly_reserve(rows, now)
    held = []                                           # [why] of the first start that did not fit

    def take(row):
        """Memory for this row off the room above the floor. The first row that does not fit closes the server for the ones
        behind it (laptop starts excepted): they are lower in the order, and a smaller one must not starve it."""
        nonlocal left
        if left is None:
            return True
        need, _n, basis = memgate.size(kind_of_row(row), row.get("resume"))
        if held or room.get("closed") or need > left:
            if not held:
                held.append(_why_row(room, left, need, basis))
            return False
        left -= need
        return True

    began = 0
    for row in rows:
        if flying(row):
            continue
        wk = _weekly_reserve_for(_row_provider(row, getattr(A, "_SESSIONS", None)), now, model=_row_model(row, getattr(A, "_SESSIONS", None)))
        if wk:
            if row.get("resume"):
                s = A._get(row.get("project") or "workspace", row["resume"])
                s._memory_wait = dict(id=row["id"], position=position(row["id"]),
                                      why=f"paused at {wk['pct']:.1f}% of {wk['provider']} weekly limit ({wk['cap']:.0f}% reserve)")
            continue
        if limit and now - (row.get("created") or now) > limit:
            try:
                _expire(row, limit)
            except Exception as e:
                _note("memqueue.expire", e)
            continue
        key = row.get("resume")
        if key:
            if _closed(key):
                parked.remove(row["id"])
                if row.get("parent"):
                    try:
                        _mail(row, f'The worker "{row.get("name")}" was closed while a message to it waited for memory. '
                                   "The message was not delivered.")
                    except Exception as e:
                        _note("memqueue.closed", e)
                continue
            s = A._get(row.get("project") or "workspace", key)
            if _alive(s):                  # it woke some other way (The owner pressed Resume): no slot to wait for
                _release(row, s)
            elif free > 0 and take(row):
                free, began = free - 1, began + 1
                _release(row, s)
            else:
                s._memory_wait = dict(id=row["id"], position=position(row["id"]), why=(held[0] if held else "") or room.get("why") or "")
        elif _count_ok(row) and _laptop_takes(row, rows, now):
            began += 1                     # laptop first: a start that can run there goes there before the server takes a slot
            _start(row, laptop=True)
            _laptop_took()
        elif free > 0 and _count_ok(row) and take(row):
            free, began = free - 1, began + 1
            _start(row)
        elif free > 0 and _count_ok(row) and _cloud_takes(row):
            free, began = free - 1, began + 1      # the server is full and the laptop has no slot: the cloud overflow lane (22-11)
            _start(row, cloud=True)
    return began


def _why_row(room, left, need, basis):
    """Why this start waits, with the numbers: a closed gate says its own reason (pressure, lag); otherwise the room above the owner's
    floor against what this start needs."""
    if room.get("closed"):
        return room.get("why") or "the gate is closed"
    avail, fl = room.get("avail"), room.get("floor") or 0
    head = f"the server has {avail / GIB:.1f} GiB available" if avail is not None else "the server's free memory is unread"
    taken = f", {room['pending'] / GIB:.1f} GiB of it held back for starts still growing" if room.get("pending") else ""
    return (f"{head} and the owner's floor is {fl / GIB:.0f} GiB: {max(0, left) / GIB:.1f} GiB left for agents{taken}; "
            f"this start needs about {need / GIB:.2f} GiB ({basis})")


def why_for(room, left, kind, key=None):
    need, _n, basis = memgate.size(kind, key)
    return _why_row(room, left, need, basis)


def explain(rows=None, room=None, now=None):
    """{item id: why it waits} for each waiting item, with the real numbers; an item memory admits maps to "" (it starts on the
    next tick). The same order and sizes as tick()'s `take`; the laptop's route is not looked at, so this says what the server says."""
    now = time.time() if now is None else now
    rows = waiting() if rows is None else ordered(rows)
    room = memgate.read(now) if room is None else room
    left = None if room.get("slots") is None else (room.get("room") or 0) - _fly_reserve(rows, now)
    out, blocker = {}, None
    for r in rows:
        if left is None:
            out[r["id"]] = ""
            continue
        need, _n, basis = memgate.size(kind_of_row(r), r.get("resume"))
        if blocker is not None:
            out[r["id"]] = f'behind "{blocker}", first in line and not fitting yet'
        elif room.get("closed") or need > left:
            blocker = r.get("name") or r["id"]
            out[r["id"]] = _why_row(room, left, need, basis)
        else:
            left -= need
            out[r["id"]] = ""
    return out


def pill(now=None):
    """What the Agents pill says about the memory queue (headbar.wires_for): None when nothing waits."""
    rows = waiting()
    if not rows:
        return None
    now = time.time() if now is None else now
    ex = explain(rows, memgate.read(now), now)
    why = next((ex[r["id"]] for r in rows if ex.get(r["id"])), "")
    n = len(rows)
    return {"waiting": n, "why": why,
            "line": f"{n} waiting for memory: {why}" if why else f"{n} start(s) have room and begin within {EVERY} s",
            "names": [r.get("name") for r in rows][:6]}


def loop():
    while True:
        time.sleep(EVERY)
        try:
            tick()
        except Exception as e:             # the queue stays on disk; the next pass comes back to it
            _note("memqueue.tick", e)
