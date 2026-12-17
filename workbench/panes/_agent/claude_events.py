"""Claude stream events, compaction boundaries and turn accounting."""
import re
import time

from .. import agent as A
from .. import prompt_from
from ..agentstream import _PEER


class ClaudeEvents:
    def _cancelled(self, rid):
        """The CLI took its question back: the card goes, as when its process ends."""
        p = self.perms.pop(rid, None)
        if p is not None:
            self._put({"kind": "permission_done", "id": rid, "tool": p.get("tool"), "behavior": "deny", "cancelled": True})

    # ---- one stream-json object ---------------------------------------
    def _handle(self, o):
        t = o.get("type")

        if t == "control_response":
            r = o.get("response") or {}
            slot = self.ctl.get(r.get("request_id"))
            if slot:
                slot[1] = (r.get("response") or {}) if r.get("subtype") == "success" \
                    else {"error": r.get("error")}      # {} is an answer with no body; control() returns None only when nothing came back
                slot[0].set()
            elif r.get("subtype") == "error":
                self._put({"kind": "error", "text": str(r.get("error"))[:500]})
            return

        if self._stopping_turn() and not (t == "system" and o.get("subtype") == "init"):
            if t == "result":
                self._stop_request["result"] = o
                self._stop_ack(completed=True)
            return

        if t == "control_request":
            req = o.get("request") or {}
            if req.get("subtype") == "can_use_tool":
                self._ask(o["request_id"], req)
            elif req.get("subtype") == "control_cancel_request":
                self._cancelled(req.get("request_id"))
            return

        if t == "control_cancel_request":
            self._cancelled(o.get("request_id"))
            return

        if t == "stream_event":
            self._partial(o)
            return

        if t == "system":
            sub = o.get("subtype")
            if sub == "init":
                self.tools = o.get("tools") or self.tools
                if o.get("model"):
                    self.live_model = o["model"]
                # a fork gets a new id from the CLI; adopt it or the next
                # --resume would reattach to the session we forked away from
                if o.get("session_id") and o["session_id"] != self.sid:
                    self.sid = o["session_id"]
                    self.save_meta()
                self._check_mode(o.get("permissionMode"))
                first = not any(e.get("kind") == "init" for e in self.events)
                if first:
                    self._put({"kind": "init", "session_id": o.get("session_id"),
                               "model": o.get("model"), "cwd": o.get("cwd"),
                               "permission_mode": o.get("permissionMode"),
                               "n_tools": len(o.get("tools") or []),
                               "version": o.get("claude_code_version")})
            elif (sub == "task_started" and o.get("is_backgrounded")
                  and o.get("tool_use_id") in self._spawns):
                self._bg_spawns.add(o["tool_use_id"])      # a subagent sent to the background
            elif sub == "task_notification":
                self._bg_spawns.discard(o.get("tool_use_id"))
            elif sub == "status" and o.get("permissionMode"):
                self.mode = o["permissionMode"] if o["permissionMode"] in A.MODES \
                    else self.mode
            elif sub == "compact_boundary":
                self._preference_boundary("compact")
                self.bridge_visual_seen = {}
                # The one moment the context gauge cannot work out for itself.
                # `ctx_used` is read off the last assistant message's input
                # tokens, and a compaction produces no assistant message — so
                # without this the button went on showing the PRE-compaction
                # number until the next real turn, which is exactly the number
                # the user clicked the button to change. The CLI hands us the
                # answer: postTokens is the conversation on the other side.
                # postTokens counts the CONVERSATION on the other side of the
                # boundary and nothing else — not the system prompt, the tool
                # schemas, CLAUDE.md or memory, which together are 40-50k here
                # and which compaction cannot drop. Measured against four real
                # boundaries in this workspace it undercounts by exactly that
                # floor, so the floor is what we add back. It is an estimate
                # and is flagged as one; the next assistant message replaces
                # it with a reading.
                cm = (o.get("compactMetadata") or o.get("compact_metadata")
                      or {})
                post = cm.get("postTokens") or cm.get("post_tokens")
                pre = cm.get("preTokens") or cm.get("pre_tokens")
                if isinstance(post, int) and post > 0:
                    est = post + (self.ctx_floor or 0)
                    # it can only ever have gone down
                    self.ctx_used = min(est, self.ctx_used) \
                        if self.ctx_used else est
                    self.ctx_est = True
                # The summary itself arrives next, as a user message the
                # size of a chapter. It belongs folded into this row, not
                # spilled across the transcript ("make it so i dont see that
                # beginning compacting text", 2026-09-02).
                self._compact_id = "cmp-%d" % self.total
                self._put({"kind": "compact", "id": self._compact_id,
                           "trigger": cm.get("trigger") or "manual",
                           "pre": pre if isinstance(pre, int) else None,
                           "post": post if isinstance(post, int) else None})
                # the conclusions reached before it, scored when the summary
                # lands (_compact_text); a message the CLI kept verbatim is kept
                pm = cm.get("preservedMessages") or cm.get("preserved_messages") or {}
                self._keep_boundary(self._compact_id,
                                    pm.get("allUuids") or pm.get("all_uuids") or pm.get("uuids") or ())
                self.save_meta()
            return

        if t == "rate_limit_event":
            self.rate_limit = o.get("rate_limit_info") or None
            return

        if t == "assistant":
            self._assistant(o)
            return

        if t == "user":
            self._user(o)
            return

        if t == "result":
            self._result(o)
            return

    def _check_mode(self, got):
        """The CLI started in another permission mode than the pane asked for: say so and send it to the fixer.
        23-10-2026: CLAUDE_CODE_SUBPROCESS_ENV_SCRUB silently forced every API-credit pane from bypassPermissions to
        default, and the owner got approve/deny prompts for hours before anyone knew why. Only bypassPermissions is checked:
        the other modes have CLI aliases (manual is the CLI's default)."""
        if self.mode != "bypassPermissions" or not got or got == self.mode:
            return
        self._put({"kind": "notice", "text": f"the CLI started this session in {got}, not bypassPermissions, "
                                             "so it may ask for approvals; sent to the fixer"})
        try:
            import errlog
            errlog.record("agent permission mode", RuntimeError(
                f"pane {self.key} asked for bypassPermissions and the CLI started in {got} "
                f"(billing {getattr(self, 'billing', None) or 'sub'}); check the spawn env and settings"))
        except Exception:
            pass

    def _partial(self, o):
        self._partial_1(o)
        # Token deltas never touch the ring, so `_put` cannot wake the streams
        # for them — and they are the whole point of the push transport.
        self.bump()

    def _partial_1(self, o):
        ev = o.get("event") or {}
        k = o.get("parent_tool_use_id") or ""
        et = ev.get("type")
        if et == "content_block_start":
            cb = ev.get("content_block") or {}
            if cb.get("type") == "text":
                self.live[k] = ""
            elif cb.get("type") == "thinking":
                self.live_think[k] = ""
        elif et == "content_block_delta":
            d = ev.get("delta") or {}
            if d.get("type") == "text_delta":
                self.live[k] = (self.live.get(k) or "") + (d.get("text") or "")
            elif d.get("type") == "thinking_delta":
                self.live_think[k] = (self.live_think.get(k) or "") + \
                    (d.get("thinking") or "")
        elif et in ("content_block_stop", "message_stop"):
            # the complete block arrives as an `assistant` event right after;
            # dropping the partial here is what stops it rendering twice
            self.live.pop(k, None)
            self.live_think.pop(k, None)

    def _assistant(self, o):
        m = o.get("message") or {}
        parent = o.get("parent_tool_use_id")
        row = o.get("uuid")               # this event's line in the transcript
        u = m.get("usage") or {}
        if not parent:
            used = ((u.get("input_tokens") or 0) +
                    (u.get("cache_read_input_tokens") or 0) +
                    (u.get("cache_creation_input_tokens") or 0))
            if used:
                self.ctx_used = used
                self.ctx_est = False      # a reading, not an estimate
                # every request re-writes the cache; the clock starts again
                self.cache_at = time.time()
                self.cache_ttl = A._cache_ttl(u) or self.cache_ttl
                self.ctx_floor = used if not self.ctx_floor \
                    else min(self.ctx_floor, used)
        if m.get("model") and not parent:
            self.live_model = m["model"]
        for b in (m.get("content") or []):
            if not isinstance(b, dict):
                continue
            k = b.get("type")
            if k == "text" and (b.get("text") or "").strip():
                self._put({"kind": "text", "text": A.clip_text(b["text"]),
                           "parent": parent, "model": m.get("model"), "row": row})
            elif k == "thinking" and (b.get("thinking") or "").strip():
                self._put({"kind": "thinking", "text": b["thinking"][:A.MAX_TEXT],
                           "parent": parent, "row": row})
            elif k == "tool_use":
                name = b.get("name") or "tool"
                if b.get("id"):
                    self._active_tools.add(b["id"])
                    if hasattr(self, "_active_tool_names"):
                        self._active_tool_names[b["id"]] = str(name)[:40]
                inp = b.get("input") or {}
                ev = {"kind": "tool", "id": b.get("id"), "name": name,
                      "summary": A._summary(name, inp), "input": A._pretty(inp),
                      "parent": parent, "row": row,
                      "spawns": name in A.SUBAGENT_TOOLS}
                if name == "Skill":
                    # the skill's BODY arrives later as its own user message;
                    # this is the row it belongs to (2026-09-02)
                    self._skill_id = b.get("id")
                if name in A.SUBAGENT_TOOLS and isinstance(inp, dict):
                    ev["agent"] = inp.get("subagent_type") or ""
                if name in A.SUBAGENT_TOOLS and b.get("id"):
                    self._spawns.add(b["id"])
                    if isinstance(inp, dict):         # the stop receipt names it
                        self._name_spawn(b["id"], inp.get("description") or inp.get("subagent_type"))
                    # Its tool_result only says "launched"; it runs until the
                    # CLI's task_notification for this id.
                    if isinstance(inp, dict) and inp.get("run_in_background"):
                        self._bg_spawns.add(b["id"])
                d = A._edit_diff(name, inp, self.cwd)
                if d:
                    ev["diff"] = d
                self._put(ev)

    def _peer_from(self, text):
        """Catch this session's cross-session MESSAGING name when it goes past.

        Sessions are auto-named for peer messaging (fun-33, my-project-d5) and
        that name appears nowhere in the console, so a message from one reads as
        an unknown process — which is exactly how the "phantom parallel session"
        of 2026-09-05 was misread; every peer in it turned out to be a session
        the user had open. The name is only ever told to the session itself, in
        a ListAgents result, so watch for it and keep it. Never fatal.
        """
        try:
            if not text or self.peer or "This session is " not in text:
                return
            m = _PEER.search(text)
            if m:
                self.peer = m.group(1)
                self.save_meta()
        except Exception:
            pass

    def _user(self, o):
        m = o.get("message") or {}
        content = m.get("content")
        parent = o.get("parent_tool_use_id")
        row = o.get("uuid")
        if isinstance(content, str):
            s = content.strip()
            inner = re.sub(r"</?local-command-stdout>", "", s).strip()
            if self._compact_text(s):
                return
            if s.startswith("<local-command-stdout>"):
                # "Compacted" on its own says nothing the compact row does not
                if self._compact_id and inner.strip().rstrip(".") == "Compacted":
                    self._compact_id = None
                    return
                if inner:
                    self._put({"kind": "notice", "text": inner[:600]})
            elif o.get("isReplay"):
                self._tag_user_row(row)      # our own prompt: learn its row id
                return
            elif s:
                self._put({"kind": "notice", "text": s[:600], "parent": parent})
            return
        for b in (content or []):
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                self._active_tools.discard(b.get("tool_use_id"))
                if hasattr(self, "_active_tool_names"):
                    self._active_tool_names.pop(b.get("tool_use_id"), None)
                self._spawns.discard(b.get("tool_use_id"))
                text = A._flat(b.get("content"))
                self._peer_from(text)
                self._put({"kind": "tool_result", "id": b.get("tool_use_id"),
                           "is_error": bool(b.get("is_error")),
                           "parent": parent, "row": row,
                           "text": text})
            elif b.get("type") == "text" and o.get("isReplay"):
                # our own prompt, echoed back. We rendered it on send, so all we
                # want from the echo is the transcript row id it landed on.
                self._tag_user_row(row)
            elif b.get("type") == "text":
                s = (b.get("text") or "").strip()
                # our own stopped line already says this, in the right place
                if s.startswith("[Request interrupted"):
                    continue
                # A tool can inject a message of its own: loading a skill puts
                # the WHOLE skill body in the conversation as a user message.
                # That belongs to the call that asked for it, folded into its
                # row — not spilled into the transcript as 600 characters of
                # "Base directory for this skill:" ("im getting this weird
                # skill description", 2026-09-02).
                src = (o.get("sourceToolUseID") or o.get("source_tool_use_id")
                       or (self._skill_id
                           if s.startswith("Base directory for this skill:") else None))
                if src and s:
                    self._put({"kind": "tool_result", "id": src, "parent": parent,
                               "row": row, "text": s[:A.MAX_TEXT]})
                    continue
                if self._compact_text(s):
                    continue
                if s and (o.get("isSynthetic") or o.get("isMeta") or s.startswith("[")):
                    self._put({"kind": "notice", "text": s[:600], "parent": parent})

    def _compact_text(self, s):
        """Fold the summary into the compact row it belongs to. True = handled.

        It arrives as an ordinary user message immediately after the boundary,
        and it is the entire conversation so far — thousands of words of it.
        Loose in the transcript it buries the reply that follows; on the row it
        is one line you can open.
        """
        if not s or not s.startswith(self.COMPACT_HEAD):
            return False
        cid = self._compact_id
        self._compact_id = None
        if not cid:
            # a resume rather than a compaction we watched: keep the old
            # behaviour, just do not print a chapter of it
            self._put({"kind": "notice", "text": s[:600]})
            return True
        self._put({"kind": "compact_text", "id": cid, "text": s[:A.MAX_TEXT]})
        self._keep_summary(s)
        return True

    def _tag_user_row(self, row):
        """Attach the CLI's row id to the prompt we already rendered.

        We print the user's message the moment they send it, before the CLI has
        echoed it, so the newest un-tagged `user` event is the one this echo
        belongs to. Without this a prompt would be the one thing on screen that
        could not be pruned.
        """
        self._echoed = True
        if not row:
            return
        target = None
        with self.lock:
            for ev in reversed(self.events):
                if ev.get("kind") == "user":
                    if not ev.get("row"):
                        ev["row"] = row
                        target = ev["i"]
                        prompt_from.remember(row, ev)   # the replay of this row reads as this bubble did
                    break
        # The browser already has that event — every event ships exactly once,
        # so mutating it here would never reach the screen and the prompt would
        # be the one thing with no × on it. Send the id as its own tiny event.
        if target is not None:
            self._put({"kind": "patch", "target": target, "row": row})

    def _result(self, o):
        if self._stopping_turn():
            self._stop_request["result"] = o
            self._stop_ack(completed=True)
            return
        if not self.in_flight:
            return
        # A cold-started process can emit an EMPTY result straight after init —
        # no turns, no API time — before it has even echoed the prompt we wrote.
        # It is not that prompt's result. Taking it as one cleared in_flight, so
        # the whole real turn ran with no running wheel ("i dont see the circle
        # spinning", 2026-09-15; seen on 3 of 241 cold starts). Slash commands
        # are never echoed and legitimately end on such a result, so they pass,
        # and so does the result of a turn the user interrupted.
        first = self._proc_results == 0
        self._proc_results += 1
        if (first and self.in_flight and not self._echoed and not self.interrupting
                and not o.get("is_error") and not o.get("num_turns")
                and not o.get("duration_api_ms")
                and not (self.current or "").lstrip().startswith("/")):
            return
        u = A._usage(o.get("usage"))
        mu = o.get("modelUsage") if isinstance(o.get("modelUsage"), dict) else {}   # a raise here left the turn in flight
        # The window belongs to the model that just ran, not to whichever model
        # in this session happened to have the biggest one — switching from
        # sonnet's 1M back to haiku's 200k must move the gauge back down.
        wins = {k: v["contextWindow"] for k, v in mu.items()
                if isinstance(v, dict) and v.get("contextWindow")}
        if wins:
            self.ctx_window = wins.get(self.live_model) or max(wins.values())
            self.ctx_meas = True
        # total_cost_usd is cumulative for the LIFE OF THE PROCESS, so the
        # per-turn number is the delta and our own total has to survive restarts.
        cum = o.get("total_cost_usd")
        turn_cost = None
        if isinstance(cum, (int, float)):
            turn_cost = max(0.0, cum - self._proc_cost)
            self._proc_cost = cum
            self.cost += turn_cost
        if self.billing == "api":           # The owner's API credits: the ledger, the cap, billing errors (panes/apibilling.py)
            from panes import apibilling
            apibilling.on_result(self, o, turn_cost)
        self.turns += 1
        self.active = time.time()
        self.dur_ms += o.get("duration_ms") or 0
        for k in self.tok:
            self.tok[k] += u[k]
        ev = {"kind": "result", "subtype": o.get("subtype"),
              "is_error": bool(o.get("is_error")),
              "duration_ms": o.get("duration_ms"), "api_ms": o.get("duration_api_ms"),
              "num_turns": o.get("num_turns"), "cost": turn_cost,
              "session_cost": round(self.cost, 6), "session_turns": self.turns,
              "stop_reason": o.get("stop_reason"),
              "denials": len(o.get("permission_denials") or []),
              "ctx_used": self.ctx_used, "ctx_window": self.ctx_window,
              "model": ", ".join(mu.keys()) or self.live_model, "billing": self.billing,
              "text": str(o.get("result") or "")[:900] if o.get("is_error") else "",
              **u, "session_tok": dict(self.tok)}
        self.interrupting = False
        if self.stopped_by_user:
            self.stopped_by_user = False
            ev["interrupted"] = True
            if not self.stop or self.stop["state"] != "stopped":
                self._put({"kind": "stopped", "text": "turn interrupted — the session "
                                                      "is still open, just ask again"})
        self.last = ev
        self.in_flight = False
        self.current = None
        if getattr(self, "where", "") == "laptop":
            from . import laptophost
            laptophost.after_turn(self)
        self.save_meta()
        if self.pending:
            self._drain_soon()
        self.live.clear()
        self.live_think.clear()
        self._put(ev)
