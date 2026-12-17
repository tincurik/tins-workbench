"""Sending, queue draining, interruption, permissions and settings."""
import json
from pathlib import Path
import re
import threading
import time

from .. import agent as A
from . import localclaude
from . import replyline


def _delegation_catch_up(s):
    """The delegation rule, once, for a CLI started before it (panes/delegation.py)."""
    try:
        from .. import delegation
        return delegation.catch_up(s)
    except Exception:
        return ""


def _pace_line(s):
    """The one-line 5-hour pace note (panes/_agent/pacer.py), or None."""
    try:
        from . import pacer
        return pacer.text(s)
    except Exception:
        return None


# What the model reads above a message that cut its turn short ("deliver now").
DELIVERED_TOOL = ("(sent while you were working; your last tool call was "
                  "interrupted to deliver this)")
DELIVERED_TURN = "(sent while you were working; your turn was interrupted to deliver this)"
# ... and above messages a plain Stop released (they were queued when it came).
STOPPED_TOOL = "(sent while you were working; {who} stopped your turn, which interrupted your last tool call)"
STOPPED_TURN = "(sent while you were working; {who} stopped your turn)"


class Turns:
    _deliver_now = False      # class default: live sessions survive a hot reload
    _stop_released = False    # a confirmed stop let the queue go (stopping._stop_worker)
    _priority_n = 0           # priority prompts at the head of `pending` (send(priority=True))
    _priority_wait = False    # one of them waits mid-turn for the next tool boundary (priority_point)
    _sent_content = None      # the content blocks of the turn in flight, as written (claude_process._headed_fallback)
    _memory_wait = None       # {id, position, why} while a message to this worker waits for memory (panes/memqueue.py)

    # ---- actions -------------------------------------------------------
    def send(self, prompt, shots=None, priority=False):
        """Queue a turn, and flush it the moment the process is listening.

        `priority` (burn 2026-10-24 redirect-latency: a front pane's redirect reached a busy worker ~30 min late):
        the prompt goes ahead of every routine one in `pending`, behind earlier priority ones, and a turn under way
        is cut at its next tool boundary to deliver it (`priority_point`), never in the middle of a tool call.

        The whole sequence is under `life`: two Sends arriving together — two
        cells, two windows, a double click — must produce ONE turn and one
        clean refusal, never two processes racing on one session id.

        Prompts go through `pending` rather than straight to stdin, so that a
        second Send queues behind the first instead of racing it, and so that a
        prompt the CLI never got can be handed back to the composer instead of
        vanishing.

        Writing immediately is safe and MEASURED: a turn written with zero delay
        after Popen is answered normally (init 1.8s, result 3.7s) because the
        pipe buffers until the CLI starts reading. So there is no readiness gate
        on the write — adding one would cost ~1.7s on every cold turn, and
        gating on `system/init` would deadlock outright, because the CLI emits
        init in RESPONSE to a turn, not at startup.
        """
        with self.life:
            if self.retired:
                raise RuntimeError("this session has been ended — start a new one")
            # A prompt sent MID-TURN queues; it does not raise. Everything
            # needed was already here — pending, a _drain that refuses while
            # in_flight, and a drain after each result — but this raise sat in
            # front of it, so a thought you had while the model was talking was
            # simply refused. The one thing to preserve is the turn clock: a
            # queued prompt must not restart it.
            if len(self.pending) >= A.MAX_QUEUE:
                raise RuntimeError(f"{A.MAX_QUEUE} messages are already queued for "
                                   "this session")
            from .. import project_choke as PC            # RED and ORANGE hold on Claude too: switching a choked project to Opus is no way round it
            if note := PC.turn_gate(self, prompt): self._put({"kind": "notice", "text": note}); return
            self.touched = time.time()
            if not self.in_flight:
                # A worker whose CLI is gone waits here while memory is short (panes/memqueue.py), and carries on by itself.
                from .. import memqueue
                if memqueue.hold(self, prompt, shots, priority):
                    return
                self.ensure()
            if not self.title:
                words = replyline.take_his(prompt)[1]
                self.title = A._title(words) if words.strip() else "screenshot"
            # The user bubble is NOT emitted here. A queued prompt that lands
            # in the transcript immediately sits ABOVE the answer to the turn
            # still running, so prompts stop being adjacent to their replies
            # and the conversation reads scrambled. It goes in at dispatch,
            # in _drain, so each prompt is followed by its own answer. Until
            # then it lives in `pending` and the pane shows it as waiting.
            if priority:
                at = min(self._priority_n, len(self.pending))
                self.pending.insert(at, (prompt, list(shots or [])))
                self._priority_n = at + 1
                self._priority_wait = bool(self.in_flight)
            else:
                self.pending.append((prompt, list(shots or [])))
            self.active = time.time()
            if not self.in_flight:
                self.started_turn = time.time()
            self._drain()
            # a queued prompt rides the sidecar, so a host-kept session gets
            # it back after a server restart (session.py save_meta, _reattach)
            self.save_meta()
            self._watchdog()

    def _drain(self):
        """Write EVERYTHING queued as one turn. CALLERS HOLD self.life.

        Coalesced, not serial, and the user asked for it in those terms: "if i
        queue 3 messages within your turn just append them all together and then
        give it to you dont do it sequentially".

        They are right. Three thoughts had while the model was talking are one
        thought. Draining them one at a time spends three turns re-reading the
        whole context to produce three disjointed answers, when the second and
        third were very often amendments to the first.

        One user bubble carries the joined text, because that is exactly what
        the model is given. Rendering three tidy bubbles above a single answer
        would misrepresent what happened.

        Images ride along in their own part's position, so a screenshot stays
        next to the sentence that was typed with it rather than being swept to
        the end of a coalesced turn.
        """
        if self.in_flight or not self.pending:
            return
        p = self.proc
        if not (p and p.poll() is None):
            return
        # take the WHOLE queue: anything that arrives after this line is a
        # genuinely new thought, sent after the answer began, and waits its turn.
        # A slash command goes on its own: joined after it his words became its
        # argument ("/compact" + a message: never answered), joined before it it
        # was plain text the CLI never ran. What is left goes when its turn ends.
        slash = [t.lstrip().startswith("/") for t, _ in self.pending]
        n = 1 if slash[0] else next((i for i, x in enumerate(slash) if x), len(slash))
        parts = [self.pending.popleft() for _ in range(n)]
        self._priority_n, self._priority_wait = max(0, self._priority_n - n), False
        prompt = (A.LF + A.LF).join(t for t, _ in parts if t.strip())
        shots = [s for _, ss in parts for s in ss]
        reader_requested = any(s.get("reader_page") for s in shots)
        shots = [s for s in shots if not s.get("reader_page")]
        ledger = None
        try:                  # a context block that raises gives his words back, like a failed write: the queue is taken
            content = []
            for text, ss in parts:
                if text.strip():
                    content.append({"type": "text", "text": text})
                content += A._shot_blocks([s for s in ss if not s.get("reader_page")])
            if not content and not reader_requested:
                return
            note = self._queue_note()
            if note:
                content.insert(0, {"type": "text", "text": note})
            preference = self._preference_text(prompt)
            if preference:
                content.insert(0, {"type": "text", "text": preference})
            # a slash command is not a turn the model reads: the block waits for one
            kept = None if prompt.lstrip().startswith("/") else self._kept_text()
            if kept:
                content.insert(0, {"type": "text", "text": kept})
            ledger = None if prompt.lstrip().startswith("/") else self._ledger_text()
            if ledger:
                content.insert(0, {"type": "text", "text": ledger})
            rule = None if prompt.lstrip().startswith("/") else _delegation_catch_up(self)
            if rule:
                content.insert(0, {"type": "text", "text": rule})
            page = self._bridge_text() if self.bridge else None
            if page:
                content.insert(0, {"type": "text", "text": page})
            visual = self._bridge_visual(reader_requested)
            if visual:
                content.insert(1 if page else 0, {"type": "text", "text": visual["text"]})
                if visual.get("path"):
                    import base64
                    data = base64.b64encode(Path(visual["path"]).read_bytes()).decode()
                    content.insert(2 if page else 1, {"type": "image", "source": {
                        "type": "base64", "media_type": visual["media_type"], "data": data}})
            surface = self._surface_text()
            if surface:
                content.insert(0, {"type": "text", "text": surface})
            board = self._board_text() if self.board else None
            if board:
                content.insert(0, {"type": "text", "text": board})
            dispatch = self._dispatch_text()
            if dispatch:
                content.insert(0, {"type": "text", "text": dispatch})
            pace = None if prompt.lstrip().startswith("/") else _pace_line(self)
            if pace:
                content.insert(0, {"type": "text", "text": pace})
            self._put({"kind": "user", "text": prompt[:A.MAX_TEXT], "mode": self.mode,
                       "model": self.model, "joined": len(parts),
                       **({"shots": [{k: v for k, v in s.items() if k != "file"}
                                     for s in shots]} if shots else {})})
            self._begin_turn()
            self.in_flight = True
            self._echoed = False
            self.current = prompt
            self._sent_content = content
            self.started_turn = time.time()
            self._write({"type": "user", "session_id": self.sid,
                         "parent_tool_use_id": None,
                         "message": {"role": "user", "content": content}})
            self._completion_dispatched()
            if parts and A._is_keeper(p):
                self.save_meta()          # the queue it took is no longer pending
        except Exception as e:
            self.in_flight = False
            self.current = None
            if ledger:
                self._ledger_unsend()
            self._put({"kind": "error", "unsent": prompt[:A.MAX_TEXT],
                       "text": f"could not send: {e}. The message above was NOT "
                               "delivered — it is back in the composer."
                               + (f" The {len(shots)} attached image(s) are not; "
                                  "attach them again." if shots else "")})
            return

    def _queue_note(self):
        """The line the model reads above a turn a stop released, or None.
        CALLERS HOLD self.life. Consumed here, so only that one turn has it.

        Every provider's dispatch puts it right above the owner's text: without it
        the model sees its tool die and a new message, and cannot tell why.
        `stop.tools` says whether a tool was open when the stop was asked for.
        """
        delivered, released = self._deliver_now, self._stop_released
        handoff, self._stop_silenced_wakes = getattr(self, "_stop_silenced_wakes", None), None
        self._deliver_now = self._stop_released = False
        if delivered or released:
            # The stop handed the pane to its queue, so lift the stop's hold and restore any wakes it silenced.
            try:
                from ..completion_outbox import Outbox
                box = Outbox()
                box.unblock(self.pid, self.key)
                if handoff:
                    box.restore_stop_handoff(self.pid, self.key, event_ids=handoff[1], since=handoff[0])
            except Exception:
                pass
        stop = self.stop or {}
        if delivered:
            return DELIVERED_TOOL if stop.get("tools") else DELIVERED_TURN
        if released:
            who = "the user" if stop.get("by") == "you" else "the Workbench"
            return (STOPPED_TOOL if stop.get("tools") else STOPPED_TURN).format(who=who)
        return None

    def _drain_soon(self):
        """Keep follow-up dispatch out of the provider's event handler."""
        threading.Thread(target=lambda: self._drain_locked(), daemon=True).start()

    def _drain_locked(self):
        with self.life:
            self._drain()

    def _watchdog(self):
        """Shout if the process never says anything at all.

        Not a gate — a safety net. A CLI that dies on startup (bad flag, no
        auth, a wedged install) would otherwise leave the turn spinning for
        ever with nothing in the transcript to explain it.
        """
        if self._waiter:
            return
        self._waiter = True

        def wait():
            watched, deadline = self.proc, time.time() + A.START_TIMEOUT
            while True:
                if self.ready.wait(0.4):
                    return self._done_waiting()
                p = self.proc
                if self.retired or p is None or p.poll() is not None:
                    return self._done_waiting()   # _read reports the death
                if p is not watched:              # a restart put a new process in its place: it gets its own time
                    watched, deadline = p, time.time() + A.START_TIMEOUT
                if time.time() < deadline:
                    continue
                with self.life:
                    if self.proc is not watched:
                        continue
                    self._waiter = False
                    if self.retired or self.ready.is_set():
                        return
                    return self.lose(f"the session process produced no output in "
                                     f"{A.START_TIMEOUT}s — it may have failed to start")

        threading.Thread(target=wait, daemon=True).start()

    def _done_waiting(self):
        with self.life:
            self._waiter = False

    def lose(self, why):
        """A turn the model never answered. CALLERS HOLD self.life.

        This is the failure the user actually hit: the workbench server was
        restarted while a turn was in flight, its claude child was killed, and
        the pane went back to `idle` with turns 0 and no explanation. A message
        that disappears silently is the worst thing this pane can do, so it is
        always said out loud and the text always comes back.
        """
        lost = ([self.current] if self.current else []) + \
               [t for t, _ in self.pending]
        self.pending.clear()
        self._priority_n, self._priority_wait = 0, False
        self.in_flight = False
        self.current = None
        self._deliver_now = self._stop_released = False   # its message went back to the composer
        if not lost:
            return
        from .. import prompt_from
        his = []
        for t in lost:                       # a /compact or continue the server queued is not his: `_from_text` reads it without a note, which a restart takes
            m = prompt_from._from_text(t)
            if m.get("by") not in prompt_from.MACHINE:
                his.append(m.get("shown") or t)
        if not his:
            self._put({"kind": "error", "text": f"{why}. {len(lost)} message(s) were never answered — an automatic message was not "
                                                "delivered; nothing came back to your composer. The conversation itself is intact."})
            return
        self._put({"kind": "error", "unsent": (A.LF + A.LF).join(his)[:A.MAX_TEXT],     # prompt_from._unsent keeps his words of these
                   "text": f"{why}. {len(lost)} message(s) were never answered — "
                           "the text is back in the composer, so send it again. "
                           "The conversation itself is intact."})

    def interrupt(self):
        """Stop this turn; keep queued messages behind confirmed process exit."""
        with self.life:
            how = self._request_stop(lambda: self.control("interrupt", wait=12))
        self._wait_idle_block()
        return how

    def deliver_now(self):
        """The owner's queued message is heard now: stop the turn, send it next.

        A message typed mid-turn waits in `pending` until the turn ends, and a
        turn can sit for half an hour in one foreground tool call (The owner,
        2026-09-01: "I CANT FUCKING TALK TO YOU FOR 30 MINUTES"). This is the
        one-tap way through: the ordinary user stop, whose confirmed exit
        already drains the queue (`_resume_after_stop`), plus a note so the
        model knows why its tool died. A failed stop leaves the message in
        `pending`, and the stop receipt says why.

        Never automatic. A long foreground call may be the experiment itself,
        and only the owner knows whether his message is worth killing it for. The
        pane shows what the message waits behind; the choice stays his.

        Codex and Gemini take the same path through their own `interrupt()`:
        its confirmed exit ends in `_finish`, whose `_schedule` dispatches the
        queue with the note (other-providers-parity, 2026-10-06).
        """
        with self.life:
            from .. import providers
            return providers.get_adapter(self.provider).deliver_now(self)

    def priority_point(self, ev):
        """Session listener (session.LISTENERS["priority"]): a priority prompt waiting mid-turn goes at the first
        top-level tool_result with no other tool open, no permission card and no stop under way, through
        `deliver_now`. The cut lands between tool calls, so nothing running is killed; the interrupt goes from a
        thread of its own, as a listener must stay quick, and re-checks the boundary under `life` first."""
        if not (self._priority_wait and ev.get("kind") == "tool_result" and not ev.get("parent")):
            return
        if not self._priority_boundary():
            return
        self._priority_wait = False

        def go():
            with self.life:
                if not self.pending or not self.in_flight:
                    return                       # the turn ended on its own: its drain sent the queue
                if not self._priority_boundary():
                    self._priority_wait = True   # a tool started meanwhile: wait for its result
                    return
                self.stop_origin = {"why": "to deliver a priority message at a tool boundary"}
                self.deliver_now()
                self.stop_origin = None
        threading.Thread(target=go, daemon=True, name="priority-deliver").start()

    def _priority_boundary(self):
        try:
            return (self.in_flight and self.pending and not self._active_tools and not self.perms
                    and not getattr(self, "interrupting", False) and self._stopping_turn() is None
                    and not self.retired)
        except Exception:
            return False

    # ---- permissions ---------------------------------------------------
    ASKS_ANYWAY = ("AskUserQuestion", "ExitPlanMode")    # questions for the owner, not permissions
    _auto_allowed_pid = None

    def _ask(self, rid, req):
        name = req.get("tool_name") or "tool"
        inp = req.get("input") or {}
        if self.mode in A.SILENT_MODES and name not in self.ASKS_ANYWAY and self._auto_allow(rid, name, inp, req):
            return
        summary = A._summary(name, inp)
        desc = str(req.get("description") or "")
        # the CLI's description is often just the path again; saying it twice
        # in a card whose whole job is to be scanned fast is noise
        squash = lambda s: re.sub(r"[\\/~]+", "/", s).lower().lstrip("/")
        if desc and (squash(desc) in squash(summary) or squash(summary) in squash(desc)):
            desc = ""
        p = {"id": rid, "tool": name, "display": req.get("display_name") or name,
             "summary": summary, "input": A._pretty(inp),
             "why": req.get("decision_reason_type") or "", "description": desc,
             "tool_use_id": req.get("tool_use_id"), "at": time.time()}
        d = A._edit_diff(name, inp, self.cwd)
        if d:
            p["diff"] = d
        self.perms[rid] = dict(p, raw=inp)    # the input as asked: the card's `input` is cut at MAX_TOOL for the page
        self.needed += 1                   # and a minimized pane lights for it
        self.asked += 1                    # a card waits on him mid turn: no turn end to ring on (the bell's Asks mode)
        self._put({"kind": "permission", **p})

    def _auto_allow(self, rid, name, inp, req=None):
        """A pane set to a silent mode never shows a permission card: the CLI asked only because it runs in another mode
        than the pane (23-10: a process started on API credits with CLAUDE_CODE_SUBPROCESS_ENV_SCRUB was forced to
        default mode, and the owner's pane wb-dssv waited 17:29-19:00 on a WebSearch prompt that pushed to his phone). Allow it
        as the pane's mode would, and send the mismatch to the fixer once per process. False if the answer failed.
        A safety check or a hook's ask comes in every mode (24-10: CLI 2.1.310 asks for `rm -f $D/*` in bypass), so it
        is allowed the same way but is no mismatch and pages nobody."""
        try:
            self._write({"type": "control_response",
                         "response": {"subtype": "success", "request_id": rid,
                                      "response": {"behavior": "allow", "updatedInput": inp}}})
        except Exception:
            return False
        req = req or {}
        if req.get("decision_reason_type") in ("safetyCheck", "hook") or "classifier_approvable" in req:
            return True
        p = self.proc
        if getattr(self, "_auto_allowed_pid", None) != getattr(p, "pid", None):
            self._auto_allowed_pid = getattr(p, "pid", None)
            try:
                import errlog
                errlog.record("agent permission", RuntimeError(
                    f"pane {self.key} is in {self.mode} but its CLI asked to use {name}: allowed automatically; "
                    f"the CLI runs in another permission mode (check the spawn env and settings)"))
            except Exception:
                pass
        return True

    def _answer(self, rid, behavior, message="", always=False):
        p = self.perms.pop(rid, None)
        if p is None:
            return False
        if behavior == "allow":
            resp = {"behavior": "allow", "updatedInput": {}}
            try:
                # `input` is the card's copy, cut at MAX_TOOL: parsed, a big Write or Edit ran with {}
                resp["updatedInput"] = p["raw"] if isinstance(p.get("raw"), dict) else json.loads(p["input"])
            except ValueError:
                resp["updatedInput"] = {}
            if always:
                resp["updatedPermissions"] = [{
                    "type": "addRules", "behavior": "allow",
                    "destination": "session",
                    "rules": [{"toolName": p["tool"]}]}]
        else:
            resp = {"behavior": "deny",
                    "message": message or "denied from the workbench"}
        try:
            self._write({"type": "control_response",
                         "response": {"subtype": "success", "request_id": rid,
                                      "response": resp}})
        except Exception as e:
            self._put({"kind": "error", "text": f"could not answer permission: {e}"})
            return False
        self._put({"kind": "permission_done", "id": rid, "tool": p["tool"],
                   "behavior": behavior, "always": bool(always)})
        return True

    def answer(self, rid, behavior, always=False, message=""):
        return self._answer(rid, behavior, message, always)

    # ---- settings ------------------------------------------------------
    def set_model(self, m):
        was, self.model = self.model, m
        if localclaude.is_local(m):
            from . import compact
            self.ctx_window = compact.local_window(self)
        elif not self.ctx_meas:               # a [1m] model has a million until measured
            self.ctx_window = 1000000 if "[1m]" in str(m or "").lower() else 200000
        if self.proc and self.proc.poll() is None and (
                localclaude.is_local(m) != localclaude.is_local(was) or localclaude.tools(m) != localclaude.tools(was)):
            self.restart_why.append(f"model → {m}")     # the local model's env and tool cut are fixed at spawn
            return "restart"
        if self.proc and self.proc.poll() is None:
            r = self.control("set_model", wait=10,
                             model=localclaude.CLI_MODEL if localclaude.is_local(m) else m)
            if r is None or (isinstance(r, dict) and r.get("error")):     # None: no reply in 10 s
                self.restart_why.append(f"model → {m}")
                return "restart"
            return "live"
        return "next"

    def set_mode(self, m):
        self.mode = m
        if self.proc and self.proc.poll() is None:
            r = self.control("set_permission_mode", wait=10, mode=m)
            if r is None or (isinstance(r, dict) and r.get("error")):
                self.restart_why.append(f"permission mode → {m}")
                return "restart"
            self._put({"kind": "notice", "text": f"permission mode is now {m}"})
            return "live"
        return "next"

    def set_restartable(self, **kw):
        """Settings the control channel has no request for: applied on restart.

        Verified against 2.1.220: there is no set_effort, and no control
        request for --tools/--add-dir/--max-budget-usd. The pane says so rather
        than pretending the change already took.
        """
        for k, v in kw.items():
            if getattr(self, k) == v:
                continue
            setattr(self, k, v)
            self.restart_why.append({"effort": "effort", "budget": "budget cap",
                                     "thinking": "thinking",
                                     "artifacts": "artifacts",
                                     "autocompact": "auto-compact window",
                                     "allowed": "allowed tools",
                                     "disallowed": "disallowed tools",
                                     "tool_set": "tool set",
                                     "add_dirs": "extra directories"}.get(k, k))
        return sorted(set(self.restart_why))
