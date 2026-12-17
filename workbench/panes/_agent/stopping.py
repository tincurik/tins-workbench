"""A stop belongs to one turn and one owned process, never to the queue."""
import threading
import time

from .. import agent as A, providers


class OwnedTree:
    """Remember process identities before the provider can exit and orphan tools.

    Never use taskkill /T here: another registered chat can be a descendant.
    psutil checks process creation time when killing, so recycled PIDs are safe.
    If ownership cannot be inspected, leave the queue blocked.
    """
    def __init__(self, proc, key):
        self.proc, self.key = proc, key
        self.members = {}
        self.error = None
        self.captured = False
        try:
            if proc is None or proc.poll() is not None:
                raise RuntimeError("foreground process exited before ownership could be captured")
            import psutil
            self.psutil = psutil
            self.root = psutil.Process(proc.pid)
            self.root.create_time()
            self._capture()
            self.captured = True
        except Exception as exc:
            self.error = str(exc)
            # Already exited (a crash the reader had not reaped yet): nothing is left to own or kill, and its _reaped
            # leaves the turn to this stop, so a stop() that never succeeded kept the turn in flight for good.
            self.gone = proc is not None and proc.poll() is not None

    def _capture(self):
        ps = self.psutil
        with A._PLOCK:
            protected = {pid for pid, (_, key) in A._PROCS.items() if key != self.key}
        if self.root.pid in protected:
            raise RuntimeError("process belongs to another chat")

        def visit(p):
            if p.pid in protected:
                return
            try:
                if not p.is_running():
                    return
                p.create_time()
                self.members[p.pid] = p
                for child in p.children():
                    visit(child)
            except ps.NoSuchProcess:
                pass

        visit(self.root)

    def stop(self, timeout=5):
        if not self.captured:
            return self.gone
        try:
            self.error = None
            self._capture()
            # Include children captured before an exited root orphaned them.
            with A._PLOCK:
                protected = {pid for pid, (_, key) in A._PROCS.items() if key != self.key}
            for p in list(self.members.values()):
                try:
                    if p.pid in protected or (p.is_running() and any(a.pid in protected for a in p.parents())):
                        self.members.pop(p.pid, None)
                except self.psutil.NoSuchProcess:
                    pass
            for p in self.members.values():
                try:
                    p.kill()
                except self.psutil.NoSuchProcess:
                    pass
            _, alive = self.psutil.wait_procs(list(self.members.values()), timeout=timeout)
            if not alive and A._is_keeper(self.proc):
                # A host-kept root is the host; its proxy learns of the exit
                # when the socket closes, a moment after the process dies.
                try:
                    self.proc.wait(timeout=2)
                except Exception:
                    pass
            return not alive and self.proc.poll() is not None
        except self.psutil.NoSuchProcess:
            # A disappeared child during inspection is harmless; recheck all
            # identities on retry rather than claiming the whole tree exited.
            return False
        except Exception as exc:
            self.error = str(exc)
            return False


class Stopping:
    _idle_block = None   # the idle stop's hold write, still in flight
    _stop_silenced_wakes = None  # (since, [event_id]) snapshot taken right before an in-flight stop's outbox hold

    def _begin_turn(self):
        self._turn_serial += 1
        self._active_tools.clear()
        if hasattr(self, "_active_tool_names"):
            self._active_tool_names.clear()
        self._spawns = set()              # Agent/Task calls of this turn with no result yet
        bg = getattr(self, "_bg_spawns", set())
        self._spawn_names = {k: v for k, v in (getattr(self, "_spawn_names", None) or {}).items() if k in bg}

    def _name_spawn(self, id_, name):
        # getattr: a session from before a hot reload has no dict yet
        if getattr(self, "_spawn_names", None) is None:
            self._spawn_names = {}
        self._spawn_names[id_] = str(name or "")[:60]

    def _subagent_ids(self):
        return getattr(self, "_spawns", set()) | getattr(self, "_bg_spawns", set())

    def _subagents(self):
        """Subagents a stop would end: this turn's open calls, and background
        ones from any turn whose task_notification has not arrived."""
        return len(self._subagent_ids())

    def _subagent_names(self):
        names = getattr(self, "_spawn_names", None) or {}
        return sorted(names.get(k) or "subagent" for k in self._subagent_ids())

    def _stop_owns(self, p):
        """A stop has taken process `p` (it kills the whole tree, the host
        with it), whether or not that stop has finished yet."""
        r = self._stop_request
        return bool(r) and p is not None and r.get("proc") is p

    def _stopping_turn(self):
        r = self._stop_request
        return r if r and not r.get("finished") and r["serial"] == self._turn_serial and self.in_flight else None

    def _request_stop(self, send=None):
        """Called with life held. Provider waits and process waits run off-thread."""
        # The route marks a stop as the user's; any other caller is the server and may say why.
        origin, self.stop_origin = getattr(self, "stop_origin", None) or {}, None
        A._resume_at.release(self.key)     # a stop cancels an armed continue, not the sticky toggle
        if not self.in_flight:
            # off `life`, like the in-flight path; interrupt() waits for it once `life` is free (and _completion_transport / wake too),
            # so a stop never returns or reloads before the hold lands on disk, without holding `life` across sqlite fsync.
            self._stop_silenced_wakes = None
            self._idle_block = threading.Thread(target=self._outbox_block, args=(False,), daemon=True)
            self._idle_block.start()
            return "queued" if self.pending else "not running"
        r = self._stopping_turn()
        if r:
            if not r["working"]:
                r["working"] = True
                self.interrupting = True
                self.stop["state"] = "requested"
                self.bump()
                threading.Thread(target=self._stop_worker, args=(r, None, True), daemon=True).start()
            return self.stop["state"]
        self.stop = {"state": "requested", "turn": self._turn_serial,
                     "provider_turn": getattr(self, "turn_id", None),
                     "pid": self.proc.pid if self.proc is not None else None,
                     "tools": sorted(self._active_tools), "requested_at": time.time(),
                     "by": origin.get("by", "server"), "why": origin.get("why", ""),
                     "subagents": self._subagents(), "subagent_names": self._subagent_names(),
                     "ack_ms": None, "exit_ms": None}
        r = {"serial": self._turn_serial, "proc": self.proc,
             "client": getattr(self, "client", None), "done": threading.Event(),
             "at": time.monotonic(), "working": True,
             "tree": OwnedTree(self.proc, self.key)}
        self._stop_request = r
        self.interrupting = self.stopped_by_user = True
        self.bump()
        threading.Thread(target=self._stop_worker, args=(r, send, True), daemon=True).start()
        return "stop requested"

    def _stop_ack(self, completed=False):
        r = self._stopping_turn()
        if not r:
            return False
        if self.stop["ack_ms"] is None:
            self.stop["ack_ms"] = round((time.monotonic() - r["at"]) * 1000, 1)
            self.stop["state"] = "acknowledged"
            # No feed row: the busy label already says "stopping", and a row
            # here stood above the receipt after the stop was over. ack_ms
            # rides on the receipt's `stop`.
            self.bump()
        if completed:
            r["done"].set()
            if not r["working"]:
                r["working"] = True
                threading.Thread(target=self._stop_worker, args=(r, None), daemon=True).start()
        return True

    def _stop_failed(self, r, why):
        if self._stopping_turn() is not r:
            return
        self.stop["state"] = "failed"
        self.interrupting = False  # Keep busy, but let the existing Stop button retry.
        self._put({"kind": "error", "text": "Stop unresolved: " + why +
                   ". The follow-up is still queued until the foreground process exits.",
                   "stop": dict(self.stop)})

    def _outbox_block(self, record=True):
        try:
            from ..completion_outbox import Outbox
            box = Outbox()
            if record:
                since, ids = box.clock(), []
                try: ids = box.wakeable_ids(self.pid, self.key)
                except Exception: pass
                self._stop_silenced_wakes = (since, ids)
            box.block(self.pid, self.key)
        except Exception:
            pass  # A locked mail file never keeps the stop from running; the in-memory flags still hold wakes.

    def _wait_idle_block(self):
        """Wait for an idle stop's outbox hold write once `life` is free, so interrupt() never returns before the
        hold is on disk (e.g. a reload right after Stop), without holding `life` across sqlite fsync."""
        t = self._idle_block
        owned = getattr(self.life, "_is_owned", None)
        if t and t.is_alive() and not (owned and owned()):
            t.join(5)

    def _stop_worker(self, r, send, hold=False):
        held = 0.0   # seconds the hold write took: our own bookkeeping, never part of the turn's grace (suite watch 19-11)
        try:
            if hold:
                # The stop's hold on automatic turns. Here, not under `life` in _request_stop: its sqlite commit and WAL checkpoint fsync,
                # 10-60 ms on disk and past 100 ms under load (nightly 12-11), while every event of the session waited on the lock. Until it
                # lands, interrupting/stopped_by_user (set above) keep wakes off; a send meanwhile is queued, and its drain lifts the hold (turns._queue_note).
                began = time.monotonic()
                self._outbox_block()
                held = time.monotonic() - began
            if send:
                try:
                    reply = send()
                    with self.life:
                        if self._stopping_turn() is r:
                            if isinstance(reply, dict) and reply.get("error"):
                                raise RuntimeError(str(reply["error"]))
                            if reply is not None:
                                self._stop_ack()
                except Exception as exc:
                    with self.life:
                        self._stop_failed(r, str(exc))
                    r["done"].set()
            if providers.get_adapter(self.provider).caps.supports_stop_grace:
                remaining = max(0, A.STOP_GRACE - (time.monotonic() - r["at"]) + held)
                if not r["done"].wait(remaining):
                    with self.life:
                        self._stop_failed(r, f"no turn completion within {A.STOP_GRACE}s")
            with self.life:
                if self._stopping_turn() is not r:
                    return
            # A control acknowledgement is not tool exit. Retire the interrupted
            # transport as well: Claude/agy do not tag late output with turn IDs.
            exited = r["tree"].stop()
            with self.life:
                if self._stopping_turn() is not r:
                    return
                if not exited:
                    self._stop_failed(r, r["tree"].error or "foreground process still running")
                    return
                self.stop.update(state="stopped", exit_ms=round(
                    (time.monotonic() - r["at"]) * 1000, 1))
                self.proc = None
                self.procs = [p for p in self.procs if p is not r["proc"]]
                with A._PLOCK:
                    if r["proc"] is not None:
                        A._PROCS.pop(r["proc"].pid, None)
                if r["client"] is not None:
                    self._client_generation += 1
                    self._intentional_close = True
                    self.client = None
                    try:
                        r["client"].close()
                    except Exception:
                        pass  # All owned processes have already exited.
                self.ready.clear()
                for rid, request in list(self.perms.items()):
                    self._put({"kind": "permission_done", "id": rid,
                               "tool": request.get("tool"), "behavior": "deny", "cancelled": True})
                self.perms.clear()
                self._active_tools.clear()
                if hasattr(self, "_active_tool_names"):
                    self._active_tool_names.clear()
                self._bg_spawns = set()   # the stop ended the whole process tree
                self._put({"kind": "stopped", "text": "Turn stopped; foreground process exited.",
                           "stop": dict(self.stop)})
                r["finished"] = True
                self.interrupting = self.stopped_by_user = True
                # What is queued now goes next, and its turn says a stop let it
                # go (turns._queue_note); a deliver_now stop has its own note.
                self._stop_released = bool(self.pending)
                # Preserve each adapter's usage accounting and result shape.
                # Only this verified boundary is allowed to release its queue.
                providers.get_adapter(self.provider).finish_stop(self, r)
        except Exception as exc:
            with self.life:
                self._stop_failed(r, str(exc))
        finally:
            with self.life:
                r["working"] = False

    def _resume_after_stop(self):
        if self.retired or not self.pending:
            return
        providers.get_adapter(self.provider).resume_after_stop(self)
