"""Codex implementation of the existing Agent pane's session interface."""
import json
import math
import os
import re
import threading
import time
from functools import lru_cache
from pathlib import Path

import atomic
import core
from jsonindex import JsonIndex
from panes import agent as A
from panes import openai_bridge as B
from panes import shellwake
from panes._agent import deaths
from panes._live import keep

HISTORY = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "workbench-agent"
MODES = ("bypassPermissions", "acceptEdits", "manual", "dontAsk", "plan")
# a turn the restart ended, with no app-server kept to finish it
RECONNECTED = "Workbench reconnected. Send a message to resume the conversation."


def _delegation(s):
    """The delegation rule (panes/delegation.py) as a paragraph, or ""; never raises."""
    try:
        from panes import delegation
        rule = delegation.at_spawn(s)
    except Exception:
        rule = ""
    return ("\n\n" + rule) if rule else ""


def context_limits(model):
    """Use the installed account catalogue; never invent a larger ceiling."""
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
    try:
        rows = _context_rows(str(path), path.stat().st_mtime_ns)
        row = next(r for r in rows if r["slug"] == model.removeprefix("openai:"))
        maximum = int(row.get("max_context_window") or row["context_window"])
        percent = int(row.get("effective_context_window_percent") or 100)
        default = min(maximum, math.ceil(200_000 * 100 / percent))
        return {"default": default, "max": maximum, "percent": percent}
    except (OSError, ValueError, KeyError, StopIteration, TypeError):
        return None


@lru_cache(maxsize=4)
def _context_rows(path, modified):
    return json.loads(Path(path).read_text(encoding="utf-8"))["models"]


def file_diffs(changes, cwd):
    out = []
    for change in changes or []:
        if not isinstance(change, dict):
            continue
        path = str(change.get("path", ""))
        old = new = 0
        lines = []
        for raw in str(change.get("diff", "")).splitlines():
            match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
            if match:
                old, new = map(int, match.groups())
                lines.append({"op": "@", "text": raw})
            elif raw.startswith(("---", "+++", "diff ", "index ")):
                continue
            elif raw[:1] in ("+", "-", " "):
                op = raw[0]
                lines.append({"op": op, "text": raw[1:], "o": old if op != "+" else None,
                              "n": new if op != "-" else None})
                old += op != "+"
                new += op != "-"
            if len(lines) >= A.MAX_DIFF:
                lines.append({"op": "~", "text": "… diff truncated"})
                break
        rel = None
        try:
            target = Path(path) if Path(path).is_absolute() else Path(cwd) / path
            rel = target.resolve().relative_to(Path(cwd).resolve()).as_posix()
            core.safe(cwd, rel)
        except (ValueError, OSError):
            pass
        if lines:
            out.append({"path": path, "rel": rel, "lines": lines,
                        "add": sum(l["op"] == "+" for l in lines),
                        "del": sum(l["op"] == "-" for l in lines), "outside": rel is None})
    return out


class Session(A.Session):
    provider = "openai"

    def __init__(self, key, pid, cwd, name=None):
        super().__init__(key, pid, cwd, name)
        self.provider = "openai"
        self.sid = ""
        self.model = "openai:gpt-5.6-sol"
        self.ctx_window = 0
        self.context_window = None
        self._active_context = None
        self.client = None
        self.turn_id = None
        self._turn_started = threading.Event()
        self._closed_turn_ids = set()
        self._launching = False
        self._intentional_close = False
        self._tool_items = set()
        self._last_usage = {}
        self._turn_usage = None
        self._turn_serial = 0
        self._client_generation = 0
        self._META = tuple(dict.fromkeys((*A.Session._META, "provider", "bridge", "context_window")))

    @property
    def busy(self):
        return self.in_flight or self._launching

    @property
    def starting(self):
        return self._launching

    def snapshot(self):
        d = super().snapshot()
        from panes import openai_usage
        ledger = openai_usage.session(self.sid)
        if ledger:
            self.tok = {'tok_in': ledger['in'], 'cache_read': ledger['cr'],
                        'cache_write': ledger['cw'], 'tok_out': ledger['out'],
                        'reasoning_out': ledger['think']}
            d['tok'] = dict(self.tok)
            if not self.ctx_meas and ledger['context'].get('used'):
                d['ctx_used'] = ledger['context']['used']
                d['ctx_est'] = True
        model = next((m for m in B.cached_models() if m["value"] == self.model), {})
        last = (ledger or {}).get('last_request') or {}
        if last.get('model') != self.model.removeprefix('openai:'):
            last = {}
        cache_at = 0
        if last.get('cr') or last.get('cw'):
            try:
                from datetime import datetime
                cache_at = datetime.fromisoformat(last['at'].replace('Z', '+00:00')).timestamp()
            except (ValueError, KeyError):
                pass
        # API minimum lifetime, not a reported Codex cache expiry. Never apply
        # it to older models or refresh the estimate from mere UI activity.
        cache_ttl = 1800 if self.model.removeprefix('openai:') in ('gpt-6-astra', 'gpt-5.6-sol') else 0
        d.update(provider="openai", modes=list(MODES),
                 account={},
                 context_window=self.context_window, context_limits=context_limits(self.model),
                 efforts=model.get("supportedEffortLevels", []),
                 effort_default=model.get("defaultEffort") or "medium",
                 cache_at=cache_at, cache_ttl=cache_ttl, cache_est=True,
                 cache_last={k: last.get(k, 0) for k in ('in', 'cr', 'cw', 'out')},
                 cost=ledger['cost'] if ledger and not ledger['unpriced'] else None,
                 cost_partial=bool(ledger and ledger['unpriced']),
                 autocompact=self.autocompact or "",
                 autocompact_effective=self.context_config().get("model_auto_compact_token_limit"),
                 capabilities={"prune": False, "thinkingToggle": False, "thinkingWhy": "Codex models always reason (the lowest Effort is Low). Use Effort to shorten it.",
                               "toolRules": False, "budget": False})
        return d

    def catalogue(self):
        return {"models": B.model_catalogue(), "tools": [], "agents": []}

    def window(self):
        if self.ctx_meas:
            return self.ctx_window
        limits = context_limits(self.model)
        return int(self.context_config().get("model_context_window", 0) * limits["percent"] / 100) if limits else 0

    def save_meta(self):
        super().save_meta()
        if not self.sid or self.ghost:        # a ghost chat leaves no history record (panes/ghost.py)
            return
        try:
            HISTORY.mkdir(parents=True, exist_ok=True)
            record = {k: getattr(self, k) for k in self._META}
            record.update(cwd=str(self.cwd), updated=time.time(),
                          events=list(self.events)[-A.MAX_EVENTS:])
            atomic.write_text(HISTORY / (self.sid + ".json"), json.dumps(record, ensure_ascii=False))
        except OSError:
            pass

    def restore(self):
        if self.total:
            return
        try:
            m = json.loads(self.meta.read_text(encoding="utf-8"))
            if m.get("provider") != "openai":
                return
            for k in self._META:
                if k in m:
                    setattr(self, k, m[k])
            # An app-server that outlived the last server under its host
            # (keeper.py), if this conversation's sidecar names that host.
            host = A._keeper_find(self.key) if A._keeper_on() else None
            if host and (m.get("host") or {}).get("hid") != host.get("hid"):
                host = None
            if self.log.exists():
                pending = {}
                lines = self.log.read_text(encoding="utf-8", errors="replace").splitlines()
                for ln in lines[-A.RESTORE:]:
                    try:            # a line torn by a kill mid-append is skipped, as session.restore does
                        e = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(e, dict):
                        continue
                    if not e.get("ephemeral"):
                        if e.get("kind") == "permission" and "id" in e:
                            pending[e["id"]] = e
                        elif e.get("kind") == "permission_done":
                            pending.pop(e.get("id"), None)
                        e["i"] = self.total
                        self.events.append(e)
                        self.total += 1
                # Still running: its open approvals stay open, nothing to resume.
                if host and self._reattach(host, A._keeper_since(lines, host["hid"]), m):
                    return
                for rid, event in pending.items():
                    self._put({"kind": "permission_done", "id": rid, "tool": event.get("tool"),
                               "cancelled": True, "behavior": "deny"})
            self._lost_queue(m)
            if self.events and not any(e.get("kind") == "result" for e in list(self.events)[-1:]):
                self._put({"kind": "notice", "ephemeral": True, "text": RECONNECTED}, persist=False)
        except (OSError, ValueError, AttributeError):
            pass

    def _connect(self, proc=None, attached=False, spawn=None, env=None):
        """A client for this session on `proc` (an agent host's Proxy) or on a
        new app-server (`spawn`, `env`: see B.Client). CALLERS HOLD self.life."""
        self._intentional_close = False
        self.death = None
        self._client_generation += 1
        generation = self._client_generation

        def callback(msg):
            frame = msg.pop("_hs", None)
            with self.life:
                if generation == self._client_generation and not self.retired:
                    # rows this message produces carry its host frame (see restore)
                    self._hs, self._hs_thread = frame, threading.get_ident()
                    try:
                        self._handle_codex(msg)
                    finally:
                        self._hs = None
        c = B.Client(callback=callback, cwd=self.cwd, proc=proc, attached=attached, spawn=spawn, env=env)
        c.reconnect = lambda p: A._keeper_reconnect(self, p)
        self.client, self.proc = c, c.proc
        self.procs.append(c.proc)
        A._register(c.proc, self.key)
        return c

    def _host_record(self, p):
        # The running turn's id (Stop names it), open approvals, the launch
        # config and the turn's starting usage: what the next server needs to
        # finish this turn as this one would have.
        return dict(super()._host_record(p), turn_id=self.turn_id, perms=self.perms,
                    context=self._active_context, turn_usage=self._turn_usage)

    def _reattach(self, entry, since, meta):
        """Adopt the app-server a previous server left running under its host.

        The host replays every frame after `since` once, in order. A turn
        still running is put back in flight with its id, so its completion
        lands as that turn's and Stop can name it; nothing is resumed."""
        try:
            proc = A._keeper_attach(self.key, entry, since)
        except Exception as e:
            self._put({"kind": "notice", "ephemeral": True, "text":
                       f"could not reattach to the running Codex app-server: {e}"},
                      persist=False)
            return False
        h = meta.get("host") or {}
        with self.life:
            self._connect(proc, attached=True)
            context = h.get("context")
            self._active_context = context if isinstance(context, dict) else self.context_config()
            self.ready.set()
            self.pending.extend((str(t), list(ss or [])) for t, ss in h.get("pending") or [])
            user = A._keeper_dangling(self.events)
            if user is not None:
                self._begin_turn()
                self.in_flight = True
                self.current = str(user.get("text") or "")
                self.started_turn = float(user.get("t") or time.time())
                self.turn_id = h.get("turn_id")
                if self.turn_id:
                    self._turn_started.set()
                self._turn_usage = h.get("turn_usage")
                self.perms.update(h.get("perms") or {})
            self.hibernated = False
            self.active = time.time()
        self._put({"kind": "proc", "ephemeral": True, "text":
                   "server restarted; reattached to the running Codex app-server "
                   f"(pid {proc.cli_pid}). Nothing was interrupted or resumed."}, persist=False)
        if proc.gap:
            self._put({"kind": "notice", "ephemeral": True, "text":
                       "some output from while the server was down was too old to "
                       "replay here; Codex's own thread still has it"}, persist=False)
        return True

    def _policy(self):
        if self.mode == "bypassPermissions":
            return "never", {"type": "dangerFullAccess"}
        if self.mode == "plan":
            return "never", {"type": "readOnly"}
        approval = "untrusted" if self.mode == "manual" else "never" if self.mode == "dontAsk" else "on-request"
        return approval, {"type": "workspaceWrite", "writableRoots": [str(self.cwd), *self.add_dirs], "networkAccess": False}

    def ensure(self, fork=False):
        with self.life:
            return self._ensure(fork)

    def _ensure(self, fork=False):
        if self._completion_transport():
            return False
        if self.retired:
            raise RuntimeError("this session has ended")
        config = self.context_config()
        if self.client and self._active_context != config:
            launching = self._launching
            self._kill()
            self._launching = launching
        elif self.client and self.client.proc.poll() is not None:
            self.client.close()
            self.client = None
        if self.client and self.client.proc.poll() is None:
            return
        # Under an agent host the app-server outlives a server restart
        # (panes/_agent/keeper.py); if the host cannot start it runs directly.
        # Its tool shells carry the pane key: shellwake finds the jobs they leave.
        env = shellwake.spawn_env(self, "CODEX_THREAD_ID")
        c = self._connect(spawn=lambda argv: A._keeper_spawn(self, argv, env=env), env=env)
        approval, policy = self._policy()
        from panes.agent_policy import SERVER_PERMISSION, QUIET_TURN_RULE
        from panes import delegation as _del
        quiet_part = "" if _del.is_review_session(self) else (" " + QUIET_TURN_RULE)
        boundary = "resume" if self.sid else "start"
        preference = self._preference_boundary(boundary, system=True)
        self._offered_model()
        args = {"cwd": str(self.cwd), "model": self.model.removeprefix("openai:"),
                "approvalPolicy": approval, "sandbox": {"dangerFullAccess": "danger-full-access",
                    "workspaceWrite": "workspace-write", "readOnly": "read-only"}[policy["type"]],
                "developerInstructions": (
                    "You are working inside the user's Workbench Agent pane. Shared project instructions "
                    "from CLAUDE.md: do not open console windows; work collaboratively with the user; "
                    "use the existing Board, Reader, study and experiment progress utilities. "
                    "Do not run shell commands to read files like CLAUDE.md; instructions and context "
                    "are already provided. Interpret Claude-specific tooling using your available equivalents. "
                    "Do not use cross-provider agent messaging or automatically launch Claude agents. "
                    "Long experiments must run in the "
                    "background and report progress through the workspace's existing run tooling. "
                    + SERVER_PERMISSION + quiet_part + _delegation(self)
                    + (("\n\n" + preference) if preference else ""))}
        method = "thread/start"
        if config:
            args["config"] = config
        if self.ghost:
            # ghost mode (panes/ghost.py): an ephemeral thread writes no rollout, index or state row,
            # so it lives only in this app-server; a new one cannot resume it
            from panes import ghost
            args["ephemeral"] = True
            args["developerInstructions"] += "\n\n" + ghost.SYSTEM
            if self.sid:
                self._put({"kind": "notice", "text": ghost.LOST})
                self.sid = ""
        if self.sid:
            args["threadId"] = self.sid
            method = "thread/fork" if fork else "thread/resume"
        try:
            result = c.call(method, args)
            self.sid = result["thread"]["id"]
            self._active_context = config
            self.ctx_meas = False
            self.restart_why = []
            self.ready.set()
            self.hibernated = False
            self.save_meta()
        except Exception:
            launching = self._launching
            self.kill()
            self._launching = launching
            raise

    def send(self, prompt, shots=None):
        with self.life:
            if self.retired:
                raise RuntimeError("this session has ended")
            if len(self.pending) >= A.MAX_QUEUE:
                raise RuntimeError("the message queue is full")
            from . import project_choke as PC             # the choke holds on Codex as on Gemini and Claude
            if note := PC.turn_gate(self, prompt): self._put({"kind": "notice", "text": note}); return
            if not self.in_flight:
                # A worker whose CLI is gone waits here while memory is short (panes/memqueue.py), and carries on by itself.
                from . import memqueue
                if memqueue.hold(self, prompt, shots):
                    return
            self.pending.append((prompt, list(shots or [])))
            if not self.in_flight:
                self.stopped_by_user = False
            elif A._is_keeper(self.proc):
                self.save_meta()            # queued behind a turn a restart keeps
            self.active = self.touched = time.time()
            if not self.title:
                self.title = A._title(prompt) or "screenshot"
            self._schedule()

    def _schedule(self):
        if self.busy or not self.pending or self.retired:
            return
        self._launching = True
        self.started_turn = time.time()
        threading.Thread(target=self._dispatch_turn, daemon=True).start()
        self.bump()

    def _dispatch_turn(self):
        prompt = ""
        serial = None
        try:
            from panes import openai_usage
            openai_usage.scan(True)
            self._turn_usage = openai_usage.session(self.sid) or {}
            self.ensure()
            with self.life:
                self._completion_transport()
                if self.retired or self.stopped_by_user:
                    self._launching = False
                    self.interrupting = self.stopped_by_user = False
                    self.bump()
                    return
                parts = list(self.pending)
                self.pending.clear()
                prompt = "\n\n".join(t for t, _ in parts if t.strip())
                reader_requested = any(s.get("reader_page") for _, shots in parts for s in shots)
                inputs = []
                for t, shots in parts:
                    if t.strip():
                        inputs.append({"type": "text", "text": t})
                    inputs.extend({"type": "localImage", "path": str(A.SHOT_DIR / s["file"])}
                                  for s in shots if not s.get("reader_page"))
                # why a stop let this queue go, right above the owner's text (turns._queue_note)
                note = self._queue_note()
                if note:
                    inputs.insert(0, {"type": "text", "text": note})
                # /compact sends no turn input. Do not consume a changed
                # preference into the unused list; the compact event below
                # queues that revision for the first real post-compact turn.
                if prompt.strip() != "/compact":
                    preference = self._preference_text(prompt)
                    if preference:
                        inputs.insert(0, {"type": "text", "text": preference})
                    kept = self._kept_text()
                    if kept:
                        inputs.insert(0, {"type": "text", "text": kept})
                    ledger = self._ledger_text()
                    if ledger:
                        inputs.insert(0, {"type": "text", "text": ledger})
                    try:
                        from panes import delegation
                        rule = delegation.catch_up(self)    # once, for a thread started before it
                    except Exception:
                        rule = ""
                    if rule:
                        inputs.insert(0, {"type": "text", "text": rule})
                if self.bridge:
                    text = self._bridge_text()
                    if text:
                        inputs.insert(0, {"type": "text", "text": text})
                visual = self._bridge_visual(reader_requested)
                if visual:
                    inputs.insert(1 if self.bridge else 0,
                                  {"type": "text", "text": visual["text"]})
                    if visual.get("path"):
                        inputs.insert(2 if self.bridge else 1,
                                      {"type": "localImage", "path": visual["path"]})
                if self.board:
                    inputs.insert(0, {"type": "text", "text": self._board_text()})
                inputs.insert(0, {"type": "text", "text":
                    "[Workbench session] provider=openai; session_id=" + self.sid +
                    "; pane_key=" + self.key + ". For transcript tagging use --sid " + self.sid + "."})
                self._put({"kind": "user", "text": prompt, "model": self.model,
                           "mode": self.mode, "joined": len(parts),
                           "shots": [{k: v for k, v in s.items() if k != "file"}
                                     for _, shots in parts for s in shots
                                     if not s.get("reader_page")]})
                self.in_flight = True
                self._begin_turn()
                serial = self._turn_serial
                self._launching = False
                self.current = prompt
                self.turn_id = None
                self._turn_started.clear()
                client = self.client
                self._last_usage = {}
                self.save_meta()
            approval, policy = self._policy()
            if prompt.strip() == "/compact":
                client.call("thread/compact/start", {"threadId": self.sid})
            else:
                args = {"threadId": self.sid, "input": inputs,
                        "model": self.model.removeprefix("openai:"),
                        "approvalPolicy": approval, "sandboxPolicy": policy,
                        "collaborationMode": {"mode": "plan" if self.mode == "plan" else "default",
                            "settings": {"model": self.model.removeprefix("openai:"),
                                         "reasoning_effort": self.effort, "developer_instructions": None}},
                        "summary": "auto"}
                if self.effort:
                    args["effort"] = self.effort
                r = client.call("turn/start", args)
                with self.life:
                    self._completion_dispatched()
                    if self.in_flight and self._turn_serial == serial:
                        self.turn_id = (r.get("turn") or {}).get("id") or self.turn_id
                        self._turn_started.set()
        except Exception as e:
            with self.life:
                if self.retired or not self.busy or (serial is not None and serial != self._turn_serial):
                    return
                if self._stopping_turn():
                    self._stop_failed(self._stop_request, str(e))
                    self._stop_request["done"].set()
                    return
                if not prompt:
                    prompt = "\n\n".join(t for t, _ in self.pending)
                    self.pending.clear()
                if self.client:
                    self.kill()
                    self._launching = True
                self._put({"kind": "error", "text": str(e), "unsent": prompt})
                self._finish("failed")

    def _finish(self, status):
        with self.life:
            if not self.busy:
                return
            self.dur_ms += int(max(0, time.time() - (self.started_turn or time.time())) * 1000)
            self.turns += 1
            self.in_flight = self._launching = self.interrupting = False
            self.stopped_by_user = False
            if self.turn_id:
                self._closed_turn_ids.add(self.turn_id)
            self.turn_id = None
            self.current = None
            self.live.clear()
            self.live_think.clear()
            self._tool_items.clear()
            self.perms = {k: v for k, v in self.perms.items() if v.get("nonblocking")}
            self.active = time.time()
            ev = {"kind": "result", "is_error": status == "failed",
                  "provider": "openai", "model": self.model.removeprefix("openai:"),
                  "ctx_used": self.ctx_used, "ctx_window": self.ctx_window,
                  "interrupted": status == "interrupted", "turns": self.turns,
                  "duration_ms": int((time.time() - (self.started_turn or time.time())) * 1000)}
            from panes import openai_usage
            openai_usage.scan(True)
            ledger = openai_usage.session(self.sid)
            if ledger and self._turn_usage is not None:
                before = self._turn_usage or {}
                for src, dst in [('in', 'tok_in'), ('cr', 'cache_read'), ('cw', 'cache_write'), ('out', 'tok_out')]:
                    ev[dst] = max(0, ledger[src] - before.get(src, 0))
                if not ledger['unpriced']:
                    ev['cost'] = max(0, ledger['cost'] - before.get('cost', 0))
            self._turn_usage = None
            self.last = ev
            self._put(ev)
            if status == "failed" and self.pending:
                unsent = "\n\n".join(t for t, _ in self.pending)
                self.pending.clear()
                self._put({"kind": "error", "text": "Queued messages were not sent after the failed turn.",
                           "unsent": unsent})
            self.save_meta()
            self._schedule()

    def _handle_codex(self, msg):
        method, raw_p = msg.get("method", ""), msg.get("params")
        p = raw_p if isinstance(raw_p, dict) else {}
        tid = p.get("turnId") or ((p.get("turn") or {}).get("id") if method.startswith("turn/") else None)
        if p.get("threadId") and p["threadId"] != self.sid:
            return
        if tid and (tid in self._closed_turn_ids or (self.turn_id and tid != self.turn_id)):
            return
        if self._stopping_turn():
            if method == "turn/started":
                self.turn_id = tid
                self._turn_started.set()
            elif method == "turn/completed":
                self._stop_ack(completed=True)
            elif method == "workbench/disconnected":
                self._stop_request["done"].set()
            return
        if method.startswith(("turn/", "item/")) and not self.in_flight:
            return
        if "id" in msg:
            rid = msg["id"]
            if method == "item/tool/requestUserInput":
                key = str(rid)
                self.perms[key] = {"id": key, "rid": rid, "tool": "Question", "questions": p.get("questions") or [],
                                   "nonblocking": p.get("isBlocking") is False}
                self._put({"kind": "permission", "id": key, "tool": "Question",
                           "questions": p.get("questions") or []})
            elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                            "item/permissions/requestApproval"):
                key = str(rid)
                tool = "Shell" if "commandExecution" in method else "Permissions" if "permissions/" in method else "Edit"
                decisions = p.get("availableDecisions")
                self.perms[key] = {"id": key, "tool": tool, "rid": rid, "method": method,
                                   "permissions": p.get("permissions") or {}, "decisions": decisions}
                self._put({"kind": "permission", "id": key, "tool": tool,
                           "allow_session": decisions is None or "acceptForSession" in decisions,
                           "input": json.dumps(p, ensure_ascii=False),
                           "summary": p.get("command") or p.get("reason") or "Codex requests approval"})
            else:
                if self.client:
                    self.client.write({"id": rid, "error": {"code": -32601,
                        "message": "This interaction is not supported by Workbench yet; ask the user in chat."}})
                self._put({"kind": "notice", "text": "Codex requested " + method + "; please answer in chat."})
            if A._is_keeper(self.proc):
                self.save_meta()            # an open approval outlives a server restart
            return
        if method == "workbench/disconnected":
            # Read before _finish tidies the turn away (deaths.py): an exit
            # nobody asked for gets a record and a row with resume, busy or idle.
            p = self.client.proc if self.client else None
            rec = deaths.unasked(self, p)
            if self.busy and not self._intentional_close:
                self._put({"kind": "error", "text": "Codex disconnected. Send a message to resume."})
                self._finish("failed")
            if rec:
                self.ready.clear()
                threading.Thread(target=deaths.bridge_died, args=(self, p, rec), daemon=True).start()
        elif method == "turn/started":
            self.turn_id = (p.get("turn") or {}).get("id")
            self._turn_started.set()
            if A._is_keeper(self.proc):
                self.save_meta()            # a restarted server's Stop names this turn
        elif method == "turn/completed":
            if not self.in_flight:
                return
            turn = p.get("turn") or {}
            if self.turn_id and turn.get("id") != self.turn_id:
                return
            if turn.get("error"):
                err = turn["error"]
                self._put({"kind": "error", "text": str(err.get("message", err) if isinstance(err, dict) else err)})
            self._finish(turn.get("status", "completed"))
        elif method == "error":
            err = p.get("error")
            self._put({"kind": "notice" if p.get("willRetry") else "error",
                       "text": (err.get("message") if isinstance(err, dict) else str(err or "")) or "Codex error"})
        elif method == "thread/tokenUsage/updated":
            usage = p.get("tokenUsage") or {}
            total = usage.get("total") or {}
            last = usage.get("last") or {}
            self.ctx_used = last.get("totalTokens") or 0
            self.ctx_window = usage.get("modelContextWindow") or self.ctx_window
            self.ctx_meas = bool(self.ctx_window)
            self.ctx_est = False
            inp, cr, cw = total.get("inputTokens") or 0, total.get("cachedInputTokens") or 0, total.get("cacheWriteInputTokens") or 0
            self.tok = {"tok_in": max(0, inp - cr - cw), "tok_out": total.get("outputTokens") or 0,
                        "reasoning_out": total.get("reasoningOutputTokens") or 0, "cache_read": cr, "cache_write": cw}
            self.bump()
        elif method == "turn/plan/updated":
            self._put({"kind": "plan", "steps": p.get("plan") or [], "text": p.get("explanation") or ""})
        elif method == "thread/compacted":
            self._on_compacted()
        elif method in ("item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            target = self.live if method == "item/agentMessage/delta" else self.live_think
            target[""] = target.get("", "") + (p.get("delta") or "")
            self.bump()
        elif method in ("item/started", "item/completed"):
            item = p.get("item")
            if isinstance(item, dict):
                self._item(item, method == "item/completed")

    def _on_compacted(self):
        self._preference_boundary("compact")
        self._keep_boundary(None)
        self._keep_summary(None)
        self.bridge_seen = {}
        self.bridge_visual_seen = {}
        self.board_seen = {}
        if (self.current or "").strip() == "/compact":
            self._finish("completed")

    def _item(self, item, done):
        kind, iid = item.get("type"), item.get("id", "")
        if kind == "agentMessage" and done:
            self.live.clear()
            self._put({"kind": "text", "text": item.get("text", ""), "id": iid})
        elif kind == "reasoning" and done:
            self.live_think.clear()
            raw = item.get("summary") or item.get("content") or []
            text = raw if isinstance(raw, str) else "\n".join(str(x) for x in raw if x is not None)
            if text:
                self._put({"kind": "thinking", "text": text, "id": iid})
        elif kind in ("commandExecution", "fileChange", "mcpToolCall", "webSearch", "dynamicToolCall"):
            name = {"commandExecution": "Bash", "fileChange": "Edit", "webSearch": "WebSearch"}.get(kind, item.get("tool") or kind)
            if done:
                self._active_tools.discard(iid)
                if hasattr(self, "_active_tool_names"):
                    self._active_tool_names.pop(iid, None)
            else:
                self._active_tools.add(iid)
                if hasattr(self, "_active_tool_names"):
                    self._active_tool_names[iid] = str(name)[:40]
            if name not in self.tools:
                self.tools.append(name)
            if iid not in self._tool_items:
                self._tool_items.add(iid)
                self._put({"kind": "tool", "id": iid, "name": name,
                           "input": json.dumps(item, ensure_ascii=False), "summary": str(item.get("command") or item.get("query") or name)[:500]})
            if done:
                output = item.get("aggregatedOutput") or item.get("result") or ""
                if kind == "fileChange":
                    changes = [c for c in (item.get("changes") or []) if isinstance(c, dict)]
                    output = "\n".join(str(c.get("path", "")) + "\n" + str(c.get("diff", "")) for c in changes)
                self._put({"kind": "tool_result", "id": iid, "text": str(output)[-A.MAX_TOOL:],
                           "diffs": file_diffs(item.get("changes"), self.cwd) if kind == "fileChange" else [],
                           "is_error": item.get("status") in ("failed", "declined") or bool(item.get("exitCode"))})
        elif kind == "contextCompaction":
            self._put({"kind": "notice", "text": "Context compacted" if done else "Compacting context…"})
            if done:
                self._on_compacted()
        elif kind == "plan" and done:
            self._put({"kind": "text", "text": item.get("text", "")})

    def interrupt(self):
        with self.life:
            client, serial = self.client, self._turn_serial
            how = self._request_stop(lambda: self._send_interrupt(client, serial))
        self._wait_idle_block()
        return how

    def _send_interrupt(self, client, serial):
        if not self.turn_id:
            self._turn_started.wait(min(12, A.STOP_GRACE))
        with self.life:
            if serial != self._turn_serial or not self.in_flight or not self.turn_id:
                return None
            tid = self.turn_id
            self.stop["provider_turn"] = tid
            remaining = max(.01, min(12, A.STOP_GRACE - (time.monotonic() - self._stop_request["at"])))
        return client.call("turn/interrupt", {"threadId": self.sid, "turnId": tid}, timeout=remaining)

    def answer(self, rid, behavior, always=False, message=""):
        # Multiple browser views can answer the same card concurrently. Keep
        # validation, delivery and removal atomic with session lifecycle changes.
        with self.life:
            p = self.perms.get(str(rid))
            if not p or not self.client:
                return False
            if "questions" in p:
                answers = json.loads(message or "{}") if behavior == "allow" else {}
                if not isinstance(answers, dict):
                    raise ValueError("answers must be an object")
                valid = {q["id"] for q in p["questions"]}
                if any(k not in valid or not isinstance(v, list) or any(not isinstance(x, str) for x in v)
                       for k, v in answers.items()):
                    raise ValueError("invalid question answers")
                result = {"answers": {k: {"answers": v} for k, v in answers.items()}}
            elif p.get("method") == "item/permissions/requestApproval":
                result = {"permissions": p["permissions"] if behavior == "allow" else {},
                          "scope": "session" if always and behavior == "allow" else "turn"}
            else:
                decision = "acceptForSession" if behavior == "allow" and always else "accept" if behavior == "allow" else "decline"
                if p.get("decisions") is not None and decision not in p["decisions"]:
                    raise ValueError("this approval does not support that decision")
                result = {"decision": decision}
            self.client.reply(p["rid"], result)
            self.perms.pop(str(rid), None)
            self._put({"kind": "permission_done", "id": str(rid), "tool": p["tool"],
                       "question": "questions" in p, "behavior": behavior})
            return True

    def _offered_model(self):
        """A model Codex no longer offers this account fails every turn with a 400 (gpt-5.6-sol, the pane default,
        2026-10-08: "not supported when using Codex with a ChatGPT account"). Start on the account's default instead;
        the picker then shows what runs. Only the catalogue already read (the model picker reads it when a page opens)
        is consulted, so starting a thread never waits on or spawns the meter client; none read changes nothing."""
        choices = B.cached_models()
        if choices and self.model not in {m["value"] for m in choices}:
            self.set_model(next((m for m in choices if m.get("isDefault")), choices[0])["value"])

    def set_model(self, model):
        choices = {m["value"]: m for m in B.model_catalogue()}
        if model not in choices:
            raise ValueError("Open a new conversation to change providers")
        self.model = model
        limits = context_limits(model)
        if self.context_window and (not limits or not limits["default"] <= self.context_window <= limits["max"]):
            self.context_window = None
        if self.effort not in choices[model]["supportedEffortLevels"]:
            self.effort = None
        return "next"

    def set_mode(self, mode):
        if mode not in MODES:
            raise ValueError("unsupported Codex permission mode")
        self.mode = mode
        return "next"

    def set_restartable(self, **kw):
        for k, v in kw.items():
            if k == "effort":
                m = next((m for m in B.model_catalogue() if m["value"] == self.model), None)
                if v and (not m or v not in m["supportedEffortLevels"]):
                    raise ValueError("unsupported effort for this model")
                self.effort = v
            elif k == "context_window":
                limits = context_limits(self.model)
                if v is not None and (not limits or not limits["default"] <= v <= limits["max"]):
                    raise ValueError("context size is outside this model's supported range")
                if self.context_window != v:
                    self.context_window = v
                    if "context size" not in self.restart_why:
                        self.restart_why.append("context size")
            elif k == "autocompact":
                if v in (None, "", "default"):
                    v = None
                elif str(v) in ("auto", "off"):
                    v = str(v)
                else:
                    try:
                        n = int(v)
                    except (TypeError, ValueError):
                        raise ValueError("auto-compact must be a number, 'auto' or 'off'")
                    if not 100_000 <= n <= 1_000_000:
                        raise ValueError("auto-compact must be between 100k and 1M tokens")
                    v = str(n)
                if self.autocompact != v:
                    self.autocompact = v
                    if "auto-compact window" not in self.restart_why:
                        self.restart_why.append("auto-compact window")
            elif k == "add_dirs":
                self.add_dirs = v
            elif v not in (None, "", [], False):
                raise ValueError(k + " is not supported by the Codex adapter")
        return list(self.restart_why)

    def context_config(self):
        limits = context_limits(self.model)
        config = {}
        ceiling = None
        if limits:
            window = max(limits["default"], min(self.context_window or limits["default"], limits["max"]))
            config["model_context_window"] = window
            ceiling = int(window * limits["percent"] / 100 * .9)
        # Preserve the adapter's default headroom. Explicit thresholds cannot
        # enlarge the context window. auto/off both remove our override, as
        # the existing Claude control does; neither disables CLI compaction.
        value = self.autocompact
        if value not in ("auto", "off"):
            threshold = int(value) if value else ceiling
            if threshold is not None:
                config["model_auto_compact_token_limit"] = min(threshold, ceiling) if ceiling else threshold
        return config

    def kill(self):
        with self.life:
            self._kill()

    def _kill(self):
        self._client_generation += 1
        self._intentional_close = True
        if self.client:
            self.client.close()
        self.client = self.proc = None
        for rid, request in list(self.perms.items()):
            self._put({"kind": "permission_done", "id": rid, "tool": request.get("tool"),
                       "cancelled": True, "behavior": "deny"})
        self.perms.clear()
        self.ready.clear()
        self.in_flight = self._launching = self.interrupting = False

    def hibernate(self):
        with self.life:
            if not self.busy:
                self.save_meta()
                self.kill()
                self.hibernated = True

    def close(self):
        with self.life:
            self.retired = True
            self.pending.clear()
            self.save_meta()
            self.kill()

    def prune(self, rows):
        raise ValueError("Selective context removal is unavailable for Codex")


_PAST_INDEX = keep(globals(), "_PAST_INDEX", lambda: JsonIndex(".json", ("sid", "cwd", "archived", "name", "title", "model", "updated")))


def _in_scope(rec_cwd, target):
    ws = Path(core.WS).resolve()
    return rec_cwd == target or (target == ws and (ws / "projects") in rec_cwd.parents)
def past(cwd):
    out, target, resolved, stars = [], Path(cwd).resolve(), {}, A._stars()
    for _mtime, r in _PAST_INDEX.read(HISTORY):
        try:
            if not isinstance(r, dict) or r.get("archived"): continue
            p = resolved.setdefault(r["cwd"], Path(r["cwd"]).resolve())
            if not _in_scope(p, target): continue
            out.append({"id": r["sid"], "title": r.get("name") or r.get("title") or "Codex", "name": r.get("name", ""),
                        "model": r.get("model"), "mtime": float(r.get("updated") or 0), "provider": "openai", "starred": r["sid"] in stars})
        except (OSError, ValueError, KeyError, TypeError, AttributeError): continue
    return sorted(out, key=lambda r: r["mtime"], reverse=True)[:40]


def archive(cwd, sid):
    path = HISTORY / (sid + ".json")
    record = json.loads(path.read_text(encoding="utf-8"))
    if Path(record["cwd"]).resolve() != Path(cwd).resolve():
        raise ValueError("this conversation belongs to another project")
    B.meter_client().call("thread/archive", {"threadId": sid})
    record["archived"] = True
    atomic.write_text(path, json.dumps(record, ensure_ascii=False))


def resume(key, pid, sid, fork=False):
    if not fork:
        with A._SLOCK:
            if any(s.provider == "openai" and s.sid == sid and s.key != key
                   for s in A._SESSIONS.values()):
                raise ValueError("This Codex conversation is open in another cell. Use that cell or fork it.")
    src = HISTORY / (sid + ".json")
    record = json.loads(src.read_text(encoding="utf-8"))
    cwd, rec_cwd = core.proot(pid), Path(record["cwd"]).resolve()
    if not _in_scope(rec_cwd, cwd.resolve()):
        raise ValueError("this conversation belongs to another project")
    s = Session(key, pid, rec_cwd)
    for k in s._META:
        if k in record:
            setattr(s, k, record[k])
    s.ensure(fork=fork)
    for e in (record.get("events") or [])[-A.RESTORE:]:
        if isinstance(e, dict):
            s._put(dict(e), persist=False)
    s._rewrite_log()
    s.save_meta()
    return s
