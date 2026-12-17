"""Independent child monitoring and control routes."""
import os
import sqlite3
import threading
import time

from .. import agent as A, prompt_from
from .routes import _key_400


def _children():
    with A._CHILD_LOCK:
        if A._CHILDREN is None:
            from panes.child_agents import Monitor
            A._CHILDREN = Monitor(A.STATE_DIR / "children.json")
        return A._CHILDREN


def _child_read(r):
    with A._SLOCK:
        s = A._SESSIONS.get(r["pane_key"])
    if s is None:
        return None
    d = s.snapshot()
    d["events"] = s.tail(max(0, s.total - 20))[0]
    return d


def _child_tick():
    monitor = A._children()
    fresh = monitor.tick(A._child_read)
    owed = monitor.owed()                     # a worker's event stays in the registry until its mail is written
    ids = {e["id"] for e in owed}
    for ev in owed + [e for e in fresh if e["id"] not in ids]:
        r = monitor.get(ev["child_key"])
        if not r:
            continue
        if r.get("delegate"):
            # A delegated worker's stop wakes its parent with the report
            # (completion outbox); the wake itself is the visible notice.
            try:
                from .. import delegation
                with A._SLOCK:
                    child = A._SESSIONS.get(r["child_key"])
                delegation.on_child_event(r, ev, child, monitor=monitor)
            except (sqlite3.OperationalError, OSError) as e:      # a locked outbox or a full disk: the monitor never emits this stop again
                print(f"[child monitor] delegate mail, again next tick: {e}")
                continue
            except Exception as e:
                print(f"[child monitor] delegate mail: {e}")
            monitor.handled(ev)
            continue
        with A._SLOCK:
            parent = A._SESSIONS.get(r["parent_key"])
        if parent is not None and parent.conversation_id == r["parent_id"]:
            # A visible notice, never a prompt that could restart a stopped parent.
            parent._put({"kind": "text", "parent": "workbench-child-monitor",
                         "child_event_id": ev["id"],
                         "source_event_id": ev["source_event_id"],
                         "text": f"**Child monitor:** [{r['pane_key']}]({r['url']}): {ev['status']}. "
                                 + ev["detail"]})
    # Delegated tick, archive settled workers, test copy keeper, goal loop, resume settle.
    def _run(label, fn):
        try:
            fn()
        except Exception as e:
            print(f"[child monitor] {label}: {e}")

    def _keep_copies():
        from .. import testcopy
        if testcopy.keep_due() and A._resume_at._own():
            threading.Thread(target=testcopy.keep_ledger, args=(monitor,), name="testcopy-keep", daemon=True).start()

    def _goal_tick():
        from .. import agentloop
        if A._resume_at._own():
            agentloop.tick()

    _run("delegate tick", lambda: __import__("panes.delegation", fromlist=["tick"]).tick(monitor))
    _run("archive", lambda: monitor.archive_settled(__import__("panes.child_archive", fromlist=["settled"]).settled))
    _run("test copy keeper", _keep_copies)
    _run("goal loop", _goal_tick)
    _run("resume settle", A._settle_resume)


def _watch_children():
    A._HOSTS_BACK.wait()                      # a stop owed from before the restart is read from its worker's session
    while True:
        try:
            A._child_tick()
        except Exception as e:
            print(f"[child monitor] {e}")
        try:
            tick_s = max(0.05, float(os.environ.get("WB_CHILD_TICK_S") or 5))
        except ValueError:
            tick_s = 5.0
        time.sleep(tick_s)     # a test copy's seed waits on this for each report it brings: 15 s a report, 93 s before his click opened (05-11)


def _child_blocked(key):
    r = A._children().get(key)
    return bool(r and r["cancelled"])


def _child_list(q):
    """`status=a,b`: only rows in those states; `slim=1`: rows without their events (scripts: tools/event.py, htgf_board, delegate.py's start)."""
    status = q.get("status", [None])[0]
    pick = dict(parent=q.get("parent", [None])[0], project=A._pid(q), child=q.get("child", [None])[0] or None,
                status=set(status.split(",")) if status else None)
    if q.get("count", [None])[0] == "1" and pick["parent"]:
        return {"n": A._children().count(**pick)}       # a pane's poll only counts its workers (status.js _paintJobs): 63-179 KB of annotated rows every beat before (WAVE7 unit 1)
    rows = A._children().children(slim=q.get("slim", [None])[0] == "1", **pick)
    from .. import signoff
    return {"children": signoff.annotate(rows)}


def _child_authed(fn):
    def wrapped(q, body):
        if not A._authed(body):
            return A._forbid("this request did not come from the workbench page")
        return fn(q, body)
    return _key_400(wrapped)


def _child_lookup(q, body, *, delegate=False):
    key, monitor = A._key(q, body), A._children()
    r = monitor.get(key)
    if not r or r["project"] != A._pid(q) or (delegate and not r.get("delegate")):
        return key, monitor, None
    return key, monitor, r


def _child_register(q, body):
    child, parent = A._key(q, body), str(body.get("parent_key") or "")
    # Serialise with pane replacement, but never create missing sessions here.
    with A._SWAP:
        with A._SLOCK:
            c, p = A._SESSIONS.get(child), A._SESSIONS.get(parent)
        if c is None or p is None or c.pid != A._pid(q) or p.pid != A._pid(q):
            return {"error": "parent and child must be existing panes in this project"}
        if isinstance(body.get("delegate"), dict):           # O-6: binary delegation gate (panes/task.spawn_refusal); 1-hop only
            from .. import delegation, task
            is_worker = delegation.is_worker(parent)
            serves = bool(body["delegate"].get("serves"))
            no = task.spawn_refusal({"delegation": getattr(p, "delegation", False) and delegation.surface(p)},
                                    parent_is_worker=is_worker, serves=serves)
            if no:
                return {"error": "delegate: " + no}
        monitor = A._children()
        existing = monitor.get(child)
        p.save_meta()
        c.save_meta()
        delegate = body.get("delegate") if isinstance(body.get("delegate"), dict) else None
        if delegate is not None:
            delegate = dict(delegate)
            try:
                import guest_scope
                if not delegate.get("project"):
                    inferred = guest_scope.infer_worker_project({"project": c.pid, "delegate": delegate})
                    if inferred:
                        delegate["project"] = inferred
            except Exception:                                  # noqa: BLE001 - project attribution never blocks delegation
                pass
        try:
            import guests
            owner = guests.owner_of(child) or guests.owner_of(parent)
            serves_key = delegate.get("serves") if isinstance(delegate, dict) else None
            if not owner and serves_key:
                owner = guests.owner_of(serves_key)
            if not owner and isinstance(delegate, dict) and delegate.get("guest"):
                owner = str(delegate["guest"])
            if owner:
                if guests.owner_of(child) != owner:
                    guests.own_pane(owner, child)
                if getattr(c, "guest", None) != owner:
                    c.guest = owner
                    c.save_meta()
        except Exception:                                      # noqa: BLE001 - ownership propagation never blocks delegation
            pass
        r = monitor.register(parent, child, c.pid, p.sid, c.sid,
                             body.get("ownership", "independent"),
                             p.conversation_id, c.conversation_id, delegate=delegate)
        if not existing:
            text = (f"**Delegated** to worker [{r['delegate']['name'] or child}]({r['url']}). "
                    "It reports back here when it stops; stopping this chat leaves it running."
                    if r.get("delegate") else
                    f"**Child monitor:** independent child [{child}]({r['url']}) registered. "
                    "Stopping this chat leaves that child running.")
            evs = r.get("events") or []
            p._put(prompt_from.ledger_row(p, {"kind": "text", "parent": prompt_from.MONITOR,
                                              "child_event_id": evs[0]["id"] if evs else None, "text": text}))
    return {"ok": True, "child": r}


def _child_watch(q, body):
    key, monitor, r = _child_lookup(q, body)
    if not r:
        return {"error": "unknown child in this project"}
    return {"ok": True, "child": monitor.watch(key, body.get("stall_seconds"))}


def _child_keep(q, body):
    """Mark a delegated worker as needed later (`keep`: true) or not (false): panes/_agent/needed.py."""
    key, monitor, r = _child_lookup(q, body, delegate=True)
    if not r:
        return {"error": "unknown delegated worker in this project"}
    return {"ok": True, "child": monitor.note(key, keep=bool(body.get("keep")))}


def _child_reparent(q, body):
    """Hand a registered worker to another live pane of this project (delegate.py adopt)."""
    child, parent = A._key(q, body), str(body.get("parent_key") or "")
    with A._SWAP:
        with A._SLOCK:
            p = A._SESSIONS.get(parent)
        monitor = A._children()
        r = monitor.get(child)
        if not r or r["project"] != A._pid(q):
            return {"error": "unknown child in this project"}
        if p is None or p.pid != A._pid(q):
            return {"error": "the new parent must be an existing pane in this project"}
        if parent == child:
            return {"error": "a worker cannot be its own parent"}
        p.save_meta()
        r = monitor.reparent(child, parent, p.sid, p.conversation_id)
    return {"ok": True, "child": r}


def _child_cancel(q, body):
    key, monitor, r = _child_lookup(q, body)
    if not r:
        return {"error": "unknown child in this project"}

    def stop(record):
        with A._SLOCK:
            s = A._SESSIONS.get(key)
        # A reused pane must not let an old registration kill unrelated work.
        if s is not None and (s.conversation_id != record["child_id"] or s.pid != record["project"]):
            raise ValueError("pane identity changed; no process was stopped")
        A._resume_at.disarm(key)
        from ..completion_outbox import Outbox
        Outbox().block(record["project"], key)
        if s is not None:
            with s.life:
                s.retired = True
                from .. import prompt_from
                prompt_from.dropped(s, "the worker was cancelled")
                s.pending.clear()
                targets = list(s.procs)
                if s.proc is not None and s.proc not in targets:
                    targets.append(s.proc)
                s.kill()
                survivors = [p for p in targets if p.poll() is None]
                if survivors:
                    # Some older session implementations clear their process
                    # handles even when termination failed. Keep only our own
                    # survivors available for an explicit cancellation retry.
                    s.procs, s.proc = survivors, survivors[0]
                s.save_meta()
        # The CLI tree is not all of it: a job the worker detached (nohup, setsid) lives on in its scope and runs its next step
        # long after the stop (bug hunt F, 19-11). Its scopes go too, also when no session is loaded for it.
        from .. import agentbox
        agentbox.stop_scopes(record.get("pane_key") or key)
        if s is not None:
            if survivors or s.snapshot().get("alive"):
                raise RuntimeError("child process did not confirm exit; retry cancellation")
            s._put({"kind": "text", "parent": "workbench-child-monitor",
                    "text": "**Child monitor:** child cancelled; this chat remains open."})

    with A._SWAP:
        again = bool(r.get("cancel_applied"))
        r = monitor.cancel(key, stop)
    if again:
        # A repeated stop runs no `stop` (the tombstone says done), yet it is how a person says "it is still going": what its
        # scope still holds goes now (19-11: Home's second stop at 15:07 ended nothing; distil.py was killed by hand).
        from .. import agentbox
        agentbox.stop_scopes(key)
    return {"ok": bool((r or {}).get("cancel_applied")), "child": r}


for _name in ("_child_register", "_child_watch", "_child_keep", "_child_reparent", "_child_cancel"):
    globals()[_name] = _child_authed(globals()[_name])
