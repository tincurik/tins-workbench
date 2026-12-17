"""The Claude process and its bidirectional control channel."""
import core
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import actionlog
from .. import agent as A
from .. import agenthost
from . import deaths, localclaude
from .headed_shim import NOT_TAKEN


def _not_taken(p, wait=0.0):
    """The headed shim `p` ended on a prompt its TUI never took (headed_shim.not_taken). `wait`: seconds for the stderr
    reader to reach the end of the pipe, where that line is."""
    tail = deaths.err_tail(p)
    if wait:
        tail.done.wait(wait)
    return any(NOT_TAKEN in ln for ln in tail.lines)


def _delegation(s):
    """(system-prompt rule, hooks, (tools to deny, settings)) from
    panes/delegation.py; a failure there must never stop a pane from starting.
    The local model's pane (localclaude.py) is nobody's orchestrator: none."""
    if localclaude.is_local(s.model):
        return "", None, ((), {})
    try:
        from panes import delegation
        return delegation.at_spawn(s), delegation.hook_settings(s), delegation.surface_trim(s)
    except Exception:
        return "", None, ((), {})


def _delegation_env(s):
    if localclaude.is_local(s.model):
        return {}
    try:
        from panes import delegation
        return delegation.spawn_env(s)
    except Exception:
        return {}


def _billing_of(argv):
    """Who pays for a CLI already running (panes/apibilling.py `billing_of`). A server restart reattaches to the agent
    host; before 23-10 the session came back as "sub" while its process ran on API credits, so on_api went empty and
    the next turn respawned for nothing."""
    try:
        from panes import apibilling
        return apibilling.billing_of(argv)
    except Exception:
        return "sub"


def _billing_env(mode):
    try:
        from panes import apibilling
        return apibilling.spawn_env(mode)
    except Exception:
        if mode == "api":
            raise                             # never start an "api" process without its settings
        return {}


class ClaudeProcess:
    # the last exit nobody asked for: {t, code, reason, others}; cleared by
    # the next spawn (class-level, so a hot reload's live instances have it)
    death = None
    # the pane was attached to a conversation that already exists (routes._resume: History, the radar's
    # "full pane"): its first spawn resumes the id; --session-id on a used id dies "already in use"
    _resumed = False
    # who pays for the running process (panes/apibilling.py, 23-10-2026): "sub" (the claude.ai login) or "api"
    # (The owner's prepaid API credits); decided at each spawn
    billing = "sub"
    billing_why = ""
    # the running process is the headed shim (panes/headed.py); one that ends before its first line hands its turn to a
    # headless spawn (_headed_fallback), which is logged 'shim-failed'
    _headed_proc = None
    _headless_next = None
    _session_gone = False                 # the CLI exited "No conversation found with session ID": the next start names the id afresh
    _last_spawn = (False, False)          # (resume, fork) of the last start, for that headless retry

    def _budget(self):
        """--max-budget-usd: the pane's own; on API credits (panes/apibilling.py) never past what is left under the cap."""
        if self.billing != "api":
            return self.budget
        from panes import apibilling
        return min(float(self.budget), apibilling.budget_cap()) if self.budget else apibilling.budget_cap()

    def argv(self, resume=False, fork=False):
        """The command line. `--session-id` names a NEW session; resuming names
        the old one instead and lets the CLI tell us what id it settled on."""
        cli = A.find_cli()
        if not cli:
            from . import clicheck
            cli = clicheck.wait_for_update()     # npm has the binary away for a few minutes: the start waits for it (18-11-2026)
        if not cli:
            raise RuntimeError("claude CLI not found; checked " +
                               " | ".join(A._CLI["tried"]))
        local = localclaude.is_local(self.model)
        a = [cli, "-p",
             "--input-format", "stream-json",
             "--output-format", "stream-json",
             "--verbose",
             "--include-partial-messages",   # token-level streaming
             "--replay-user-messages",       # so local-command output is visible
             "--forward-subagent-text",      # subagent work, with a parent id
             "--permission-prompt-tool", "stdio",   # prompts over the control channel
             "--permission-mode", self.mode,
             "--model", localclaude.CLI_MODEL if local else
             A.OPUS_55 if self.model in A.OPUS_ALIASES else self.model]
        from panes.agent_policy import SERVER_PERMISSION, QUIET_TURN_RULE
        from panes import delegation as _del
        preference = self._preference_boundary("resume" if resume else "start", system=True)
        rule, hooks, (self.surface_cut, trim) = _delegation(self)
        quiet_rule = "" if _del.is_review_session(self) else QUIET_TURN_RULE
        system = (SERVER_PERMISSION + (("\n\n" + quiet_rule) if quiet_rule else "") + (("\n\n" + rule) if rule else "")
                  + (("\n\n" + preference) if preference else ""))
        # the role's instruction file (panes/roles.py): root CLAUDE.md loads the front set, a worker or
        # seat drops it below (claudeMdExcludes) and gets its own here
        from panes import roles
        role = "front" if local else roles.of_session(self)
        if roles.text(role):
            system += "\n\n" + roles.text(role)
        if getattr(self, "where", "") == "laptop":
            from . import laptophost
            system += "\n\n" + laptophost.note(self.key)
        if getattr(self, "guest", None):
            from . import routes as _routes
            gnote = _routes._guest_drive_note(self.guest, self)
            if gnote:
                system += "\n\n" + gnote
        if self.ghost:
            from panes import ghost
            system += "\n\n" + ghost.SYSTEM
            # nothing was saved, so there is nothing to resume or fork: a new start names the id afresh
            resume = fork = False
        a += ["--append-system-prompt", system]
        # the flag takes 100k-1M, held inside this model's own range (compact.py); the local server's window is
        # smaller, so its compaction rides CLAUDE_CODE_AUTO_COMPACT_WINDOW (localclaude.env)
        from . import compact
        ac = compact.flag_value(self)
        if ac and not local:
            a += ["--autocompact", str(ac)]
        if resume:
            a += ["--resume", self.sid]
            if fork:
                a += ["--fork-session"]
        else:
            a += ["--session-id", self.sid]
        settings = {}
        if self.effort == "ultracode":
            a += ["--effort", "xhigh"]
            settings["ultracode"] = True
        elif not local:
            eff = self.effort or A._effort_default()
            # settings.json `ultracode: true` comes back as "ultracode", which is no CLI level
            a += ["--effort", "xhigh" if eff == "ultracode" else eff]
        if self.ghost:
            # ghost mode (panes/ghost.py): no transcript is written, memory writes land in a throwaway
            # copy, and the session is never mirrored to claude.ai
            a += ["--no-session-persistence"]
            settings["autoMemoryDirectory"] = str(ghost.memory_dir(self))
            settings["autoUploadSessions"] = False
        if not self.thinking:
            # two switches, either alone suffices (measured in the ask pane);
            # the env half is set in _spawn
            settings["alwaysThinkingEnabled"] = False
        # a surface pane's tool calls are counted per turn; past a threshold
        # the server reminds it to delegate (delegation.hook)
        if hooks:
            settings["hooks"] = hooks
        # and starts without the skills only a worker uses (delegation.surface_trim)
        settings.update(trim)
        settings = roles.merge(role, settings)
        if self.billing == "api":         # The owner's API credits: the CLI asks the helper for the key (panes/apibilling.py)
            from panes import apibilling
            settings["apiKeyHelper"] = apibilling.helper_cmd()
        if settings:
            a += ["--settings", json.dumps(settings)]
        if self.name and not self.ghost:      # a ghost stays nameless in the peer registry
            a += ["--name", self.name]
        budget = self._budget()
        if budget:
            a += ["--max-budget-usd", str(budget)]
        if self.allowed:
            a += ["--allowedTools", ",".join(self.allowed)]
        deny = self.deny()
        if deny:
            a += ["--disallowedTools", ",".join(deny)]
        if self.tool_set is not None:
            # --tools is variadic; every token after it here is a --flag, so it
            # cannot swallow one. An empty list means "no tools", spelled with a
            # single empty argument the CLI accepts.
            a += ["--tools", *(self.tool_set or [""])]
        elif localclaude.tools(self.model):       # Claude Code lean on the local model
            a += ["--tools", localclaude.tools(self.model)]
        for d in self.add_dirs:
            a += ["--add-dir", d]
        from panes import askwall
        return askwall.wrap(self.key, [cli], a[1:]) if askwall.walled(self.key) else a      # a radar ask runs inside the OS wall

    def _laptop_or_server(self, resume, fork):
        """A laptop pane whose laptop does not answer (asleep, off the network) goes back to the server for good: its transcript was copied here
        after each turn (laptophost.after_turn), so the conversation goes on; with no copy it starts fresh and says so. Returns (resume, fork)."""
        from . import laptophost
        if laptophost.reachable():
            return resume, fork
        self.where = ""
        msg = "the laptop does not answer, so this pane now runs on the server"
        if resume or fork:
            home = Path.home() / ".claude" / "projects"
            mangle = lambda p: "".join(c if c.isalnum() else "-" for c in str(p))      # noqa: E731
            if not (home / mangle(self.cwd) / f"{self.sid}.jsonl").exists():
                resume = fork = False
                msg += "; no copy of the conversation had reached the server, so it starts fresh"
        self._put({"kind": "notice", "text": msg})
        return resume, fork

    def _on_laptop(self):
        """This pane's CLI runs on the laptop: asked for, an Anthropic model (not the local server's), not a guest or radar wall."""
        if getattr(self, "where", "") != "laptop" or getattr(self, "guest", None):
            return False
        from panes import askwall
        return not localclaude.is_local(self.model) and not askwall.walled(self.key)

    def _headed(self, argv, resume):
        """The interactive CLI in a hidden PTY instead of `claude -p` (panes/headed.py, 25-10-2026), for every pane
        that can run that way; the others stay headless and the reason is logged. A failure here never stops a pane."""
        try:
            from panes import headed
            if getattr(self, "_headless_next", None):
                why, self._headless_next = self._headless_next, None
                headed.log_spawn(self, "headless", why, resume)
                return argv
            go, why = headed.decide(self)
            # the TUI asks per folder before its prompt whether CLAUDE.md may import files from outside it (25-10 15:53)
            pre = headed.preapprove(getattr(self, "cwd", None) or os.getcwd()) if go else None
            headed.log_spawn(self, "headed" if go else "headless", why, resume, **({"preapprove": pre} if pre else {}))
            if not go:
                return argv
            return headed.wrap(argv, argv[0], headed.HOME / "shim" / str(self.sid)[:12])
        except Exception as e:
            self._put({"kind": "notice", "ephemeral": True,
                       "text": f"headed mode unavailable, running headless ({type(e).__name__}: {e})"[:300]},
                      persist=False)
            try:
                from panes import headed
                headed.log_spawn(self, "headless", "unsupported", resume)
            except Exception:
                pass
            return argv

    def _spawn(self, resume=False, fork=False):
        """Start the process. CALLERS MUST HOLD self.life.

        It kills anything of ours still alive first: an overwritten self.proc
        is exactly how an unstoppable agent gets left behind.

        While it runs the pane has no live process, and on a first Send nothing
        queued either (`send` queues after `ensure`); the agent host alone may
        take 15 s to come up. `_launching` makes `starting` say so, or the
        child monitor reads the gap as a death (worker "letters inbox",
        2026-10-07: its parent was told it died before its first word).
        """
        if self.retired:
            raise RuntimeError("this session has been ended")
        self._launching = True
        try:
            return self._start_process(resume, fork)
        finally:
            self._launching = False

    def _start_process(self, resume, fork):
        """The body of `_spawn`; CALLERS HOLD self.life, through `_spawn`."""
        try:
            from panes import apibilling
            self.billing, self.billing_why = apibilling.decide(self)
        except Exception as e:                # a broken billing check never spends: the subscription
            self.billing, self.billing_why = "sub", f"billing check failed: {type(e).__name__}: {e}"[:200]
        if getattr(self, "guest", None):
            self.where = ""                       # a guest's session never runs as the owner's laptop user, whatever was saved or asked
        if getattr(self, "where", "") == "laptop":
            resume, fork = self._laptop_or_server(resume, fork)
        argv = self.argv(resume=resume, fork=fork)
        laptop = self._on_laptop()
        if getattr(self, "guest", None):      # a guest's session: headless, through his sandbox (panes/guestwall.py); never on the laptop (_on_laptop)
            from panes import guestwall
            argv = guestwall.wrap(self, argv)
        elif laptop:
            pass                              # the laptop launcher is the argv (laptophost.py)
        else:
            argv = self._headed(argv, resume)
        shim = len(argv) > 1 and str(argv[1]).endswith("headed_shim.py")
        pending = list(self.pending)
        ours = {getattr(p, "hid", None) for p in self.procs} - {None}
        self._kill_children()
        self.pending.extend(pending)
        # One CLI per session id, or two of them append to one transcript and
        # it stops being the record of one conversation. Until 2026-10-05 a
        # resume killed whatever held the id, and that is how a
        # session died mid-turn when a second start landed on it (LESSONS
        # 2026-10-04). Now this key's own agent host, still running the id, is
        # reattached, and any other holder is a refusal, never a kill. Every
        # start goes through here: Send, a wake, Stop's follow-up, resume.
        # `fork` is the deliberate exception: --fork-session exists precisely
        # to branch off a session that is still running.
        if not fork and self.sid:
            if self._adopt(ours):
                return None
            if resume and self.ghost and not any(e.get("kind") == "restored" for e in self.events):
                from panes import ghost
                self._put({"kind": "notice", "text": ghost.LOST})
            self._refuse_holders()
            A._drop_cli_locks(self.sid, {pid for pid, _n, _c in A.proc_table()})
        self.death = None
        self.stopping = False
        self.hibernated = False           # awake again; it may sleep once more
        self._wake_hibernated = False
        self.active = time.time()
        extra = dict(PYTHONIOENCODING="utf-8",
                     # so panes/board.py can stamp who drew on the Board
                     WB_AGENT_KEY=self.key,
                     WB_AGENT_TITLE="Ghost chat" if self.ghost else (self.name or self.title or "")[:80],
                     # where workbench/delegate.py finds this server and project
                     **_delegation_env(self),
                     # the CLI withholds the Artifact tool from -p/SDK sessions
                     # unless asked ("sdk_default_off"); the pane's Artifacts
                     # switch asks. CLAUDE_CODE_ARTIFACT=0 on the server wins.
                     CLAUDE_CODE_ARTIFACT="1" if self.artifacts and
                     os.environ.get("CLAUDE_CODE_ARTIFACT") != "0" else "0",
                     **({} if self.thinking else {"MAX_THINKING_TOKENS": "0"}),
                     **_billing_env(self.billing))
        if localclaude.is_local(self.model):
            from . import compact
            extra.update(localclaude.env(compact=compact.local_threshold(self)))
        # Under a host (panes/_agent/keeper.py) the CLI survives a server
        # restart. If the host cannot start, the direct spawn below still
        # gives a working session, one a restart will end; it says so.
        proc, self.keeper_error = None, None
        if laptop:
            # the CLI runs on the laptop under ssh (_agent/laptophost.py): no agent host, no headed shim, the server's hooks dropped
            from . import laptophost
            laptophost.ensure_checkout(self.key)
            keep = ("PYTHONIOENCODING", "WB_AGENT_KEY", "WB_AGENT_TITLE", "CLAUDE_CODE_ARTIFACT", "MAX_THINKING_TOKENS", "WB_SERVER", "WB_PROJECT")
            # WB_SERVER / WB_PROJECT are the server's: delegate.py on the laptop forwards itself to the server (workbench/laptop_forward.py)
            argv = laptophost.wrap(self.key, [str(a) for a in argv[1:]],
                                   {**{k: v for k, v in extra.items() if k in keep}, "WB_ON_LAPTOP": "1"})
            extra = {}
        elif A._keeper_on():
            try:
                proc = A._keeper_launch(self, argv, extra)
            except Exception as e:
                self.keeper_error = f"{type(e).__name__}: {e}"[:300]
        try:
            si = None
            if os.name == "nt":
                si = subprocess.STARTUPINFO()
                si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
                si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            proc = proc or subprocess.Popen(
                argv, cwd=str(self.cwd),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", bufsize=1, startupinfo=si,
                env=agenthost.child_env(os.environ, extra),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            self.proc = None
            raise RuntimeError(f"could not launch claude: {e}")
        self.ready.clear()
        self.proc = proc
        self._headed_proc, self._last_spawn = (proc if shim else None), (bool(resume), bool(fork))
        self.procs.append(proc)
        A._register(proc, self.key)
        self.restart_why = []
        self._proc_cost = 0.0
        self._proc_results = 0
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(proc,), daemon=True).start()
        self._put({"kind": "proc", "text": "session process started",
                   "argv": [str(x) for x in argv], "resumed": bool(resume),
                   "keeper": A._is_keeper(proc), "keeper_error": self.keeper_error,
                   "billing": self.billing, "billing_why": self.billing_why})
        if self.billing == "api":
            self._put({"kind": "notice", "text": f"this session runs on the owner's API credits ({self.billing_why})"})
        if self.keeper_error:
            # `proc` rows are not drawn; this one changes what a restart does
            self._put({"kind": "notice", "text":
                       "the agent host did not start, so this session runs directly "
                       f"and a server restart will end it ({self.keeper_error})"})
        self.save_meta()
        # The initialize handshake is what makes the CLI hand back its model
        # list, agent list and account — the pickers are populated from the CLI
        # itself rather than from a list here that would rot.
        threading.Thread(target=self._init_handshake, daemon=True).start()
        return argv

    def _init_handshake(self):
        try:
            r = self.control("initialize", wait=25, hooks=None)
            if isinstance(r, dict) and not r.get("error") and localclaude.is_local(self.model):
                # not the account's lists: they must not reach the shared caps file
                self.caps = {k: v for k, v in r.items() if k not in ("models", "agents", "account")}
            elif isinstance(r, dict) and not r.get("error"):
                self.caps = r
                # Guard against transient/degraded handshakes (e.g. rate-limit fallback dropping Opus)
                # clobbering a fuller same-account model catalogue in shared caps.json.
                prev_acct = (A._CAPS.get("account") or {}).get("email") or ""
                new_acct = (r.get("account") or {}).get("email") or ""
                same_acct = not prev_acct or not new_acct or prev_acct == new_acct
                for k in ("models", "agents", "account"):
                    if not r.get(k):
                        continue
                    if k == "models" and same_acct and A._CAPS.get("models"):
                        old_vals = {m.get("value") for m in A._CAPS["models"] if isinstance(m, dict)}
                        new_vals = {m.get("value") for m in r["models"] if isinstance(m, dict)}
                        if "opus" in old_vals and "opus" not in new_vals:
                            continue
                    A._CAPS[k] = r[k]
                # whole or not at all: every spawn writes it and a headed shim answers `initialize` by reading it
                # (headed_shim.CAPS_FILE); a read during a plain write_text got a torn file and an empty catalogue
                tmp = A._CAPS_FILE.with_name(f"{A._CAPS_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                try:
                    A._CAPS_FILE.parent.mkdir(parents=True, exist_ok=True)
                    tmp.write_text(json.dumps(
                        {k: A._CAPS[k] for k in ("models", "agents", "account") if A._CAPS.get(k)}),
                        encoding="utf-8")
                    os.replace(tmp, A._CAPS_FILE)
                except (OSError, TypeError, ValueError):
                    tmp.unlink(missing_ok=True)
        except Exception:
            pass

    def _session_on_disk(self):
        """False when the CLI has no transcript for this id, so `--resume` would die "No conversation found" (18-11: a radar ask's
        first start died in the wall before any turn; every later start resumed an id that was never written). A guest's or a laptop
        pane keeps its transcript elsewhere, so there it stays True (the `_died` fallback catches the rest)."""
        if getattr(self, "guest", None) or getattr(self, "where", "") == "laptop" or not self.sid:
            return True
        try:
            return any((Path.home() / ".claude" / "projects").glob(f"*/{self.sid}.jsonl"))
        except OSError:
            return True

    def ensure(self, fork=False):
        """A live process, resuming the conversation if the old one is gone."""
        with self.life:
            if self._completion_transport():
                return False
            p = self.proc
            if p and p.poll() is None and not self.restart_why and not fork and self.billing != "api":
                try:                    # past its line now: this turn starts on API credits (panes/apibilling.py)
                    from panes import apibilling
                    apibilling.move_now(self)
                except Exception:
                    pass
            if p and p.poll() is None and not self.restart_why and not fork:
                return False
            # "had a conversation" means the CLI was given at least one turn,
            # not that the ring holds anything: a notice written before the
            # first turn (the reading bridge connecting, 2026-09-01) made a
            # brand-new session --resume an id the CLI had never seen.
            had = (self.turns > 0 or self._resumed or (
                (p is not None or any(e.get("kind") == "user" for e in self.events)) and self._session_on_disk()))
            if self._session_gone:
                # the CLI said "No conversation found" on the last start: whatever the ring holds, the id names nothing
                self._session_gone = False
                had = False
                self._put({"kind": "notice", "text": "the saved session id does not exist on disk; this message starts a new session"})
            if p and p.poll() is None:
                why = ", ".join(sorted(set(self.restart_why))) or "settings changed"
                self._put({"kind": "notice",
                           "text": f"restarting the session process to apply: {why} "
                                   "(the conversation is resumed, nothing is lost)"})
            if not had:
                # a conversation that is NOT resumed cannot be holding the page
                self.bridge_seen = {}
                self.bridge_visual_seen = {}
            self._spawn(resume=had, fork=fork)
            return True

    def _adopt(self, ours):
        """Reattach this key's agent host if it still runs this session id.
        CALLERS HOLD self.life. `ours` are hosts this spawn has just ended:
        they are on their way out, and so is any host that reported an exit."""
        if not A._keeper_on():
            return False
        e = A._keeper_find(self.key)
        if not e or e.get("hid") in ours or e.get("exit_rc") is not None:
            return False
        argv = [str(a) for a in e.get("argv") or []]
        if "--fork-session" in argv or not any(
                a in ("--resume", "--session-id") and argv[i + 1:i + 2] == [self.sid]
                for i, a in enumerate(argv)):
            return False
        since = 0                 # the newest frame of this host already applied
        for ev in reversed(self.events):
            if ev.get("hid") == e.get("hid"):
                since = int(ev.get("hs") or 0)
                break
        if not self._reattach(e, since, {}):
            return False
        deaths.write({"event": "adopted", "t": round(time.time(), 3),
                      "at": time.strftime("%Y-%m-%d %H:%M:%S"), "key": self.key,
                      "session_id": self.sid, "pid": e.get("pid"), "cli_pid": e.get("cli_pid")})
        self._put({"kind": "notice", "text":
                   f"claude session {self.sid[:8]} was still running under its agent host "
                   f"(claude pid {e.get('cli_pid')}); reattached to it rather than "
                   "starting a second copy"})
        return True

    def _refuse_holders(self):
        """Raise, with the reason in the feed, if another process runs this
        session id. CALLERS HOLD self.life."""
        held = A.sid_holders(self.sid)
        if held:
            time.sleep(0.5)       # a process this spawn just ended may still be listed
            held = A.sid_holders(self.sid)
        if not held:
            return
        pids = sorted({pid for pid, _n, _c in held})
        why = (f"claude session {self.sid[:8]} is already running in another process "
               f"(pid {', '.join(map(str, pids))}), so a second copy was not started. "
               "End it where it runs (another Workbench or a terminal), or fork this "
               "conversation from History.")
        deaths.write({"event": "refused", "t": round(time.time(), 3),
                      "at": time.strftime("%Y-%m-%d %H:%M:%S"), "key": self.key,
                      "project": self.pid, "session_id": self.sid,
                      "others": [{"pid": pid, "name": n, "cmd": c} for pid, n, c in held]})
        self._put({"kind": "error", "text": why})
        raise RuntimeError(why)

    def _died(self, p, rec):
        """An exit nobody asked for: one record on disk, one row in the pane.
        Runs without self.life: it waits for the stderr reader and scans."""
        tail = deaths.err_tail(p)
        tail.done.wait(2)         # the last lines can still be in the pipe
        lines = list(tail.lines)
        others = A.sid_holders(self.sid) if self.sid else []
        rec.update(stderr_tail=lines,
                   others=[{"pid": pid, "name": n, "cmd": c} for pid, n, c in others])
        deaths.write(rec)
        why = deaths.reason(lines)
        code = rec["code"]
        if any("No conversation found with session ID" in ln for ln in lines):
            self._session_gone = True
        text = (f"process ended (code {code})" if code is not None else
                "process ended (its agent host is gone)") + (f": {why}" if why else "")
        pids = sorted({pid for pid, _n, _c in others})
        if pids:
            text += f" · pid {', '.join(map(str, pids))} still runs this session"
        elif "already in use" in why:
            # nothing else holds the id, so our own spawn named a used conversation with --session-id
            # (a resume that was not marked _resumed): a bug for the fixer, not a pane row nobody reads
            import errlog
            errlog.record("agent spawn", RuntimeError(
                f"claude refused session {str(self.sid)[:8]} as already in use and no process holds it: "
                f"a conversation that exists was started with --session-id (pane {self.key})"))
        # state and row together, as deaths.bridge_died: a process started in the wait above (a wake, a Send) makes this
        # old news, and a death row inside its turn ended that turn early for delegation.turn_finals and swarm spans
        with self.life:
            if self.proc is None and not self.retired:
                self.death = {"t": rec["t"], "code": code, "reason": why, "others": pids}
                self._put({"kind": "death", "code": code, "reason": why, "others": pids, "text": text})

    # ---- wire ----------------------------------------------------------
    def _write(self, obj):
        p = self.proc
        if not p or p.poll() is not None:
            raise RuntimeError("session process is not running")
        with self.wlock:
            p.stdin.write(json.dumps(core.clean(obj), default=str) + "\n")
            p.stdin.flush()

    def control(self, subtype, wait=0, **kw):
        """A control request. `wait` seconds > 0 blocks for the reply."""
        rid = f"wb{next(self._ids)}"
        ev = threading.Event() if wait else None
        if ev is not None:
            self.ctl[rid] = [ev, None, self.proc]    # before the write: the reply can come before _write returns
        try:
            self._write({"type": "control_request", "request_id": rid,
                         "request": {"subtype": subtype, **kw}})
        except BaseException:
            self.ctl.pop(rid, None)       # a dead process never answers: drop the slot
            raise
        if ev is None:
            return None
        ev.wait(wait)
        slot = self.ctl.pop(rid, None)
        return (slot or [None, None])[1]

    def _read_err(self, p):
        tail = deaths.err_tail(p)
        try:
            for ln in p.stderr:
                ln = ln.rstrip()
                if ln:
                    tail.lines.append(ln[:1200])
                with self.life:
                    if ln and p is self.proc and not self._stopping_turn():
                        self._put({"kind": "stderr", "text": ln[:1200]})
        except Exception:
            pass
        finally:
            tail.done.set()

    def _read(self, p):
        keeper = A._is_keeper(p)
        if keeper:
            # Events this thread writes carry the host frame they came from
            # (`_put` stamps them). After a restart the newest stamp in the log
            # is where the replay starts, so nothing is applied twice.
            self._hs_thread = threading.get_ident()
        try:
            for line in p.stdout:
                if keeper:
                    self._hs = (p.hid, p.stdout.last_seq)
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    deaths.err_tail(p).lines.append(line[:1200])
                    with self.life:
                        if p is self.proc and not self._stopping_turn():
                            self._put({"kind": "stderr", "text": line[:1200]})
                    continue
                if not isinstance(obj, dict):       # a bare 3 or [] on stdout is not an event
                    continue
                try:
                    if obj.get("type") == "control_response":
                        # Control callers can hold life while waiting for IO.
                        if p is self.proc:
                            self._handle(obj)
                    else:
                        with self.life:
                            if p is self.proc:
                                self.ready.set()
                                self._handle(obj)
                except Exception as e:
                    with self.life:
                        if p is self.proc and not self._stopping_turn():
                            self._put({"kind": "error",
                                       "text": f"{type(e).__name__} handling event: {e}"})
        except Exception as e:
            with self.life:
                if p is self.proc and not self._stopping_turn():
                    self._put({"kind": "error", "text": f"{type(e).__name__}: {e}"})
        finally:
            self._reaped(p, keeper)

    def _reaped(self, p, keeper):
        """The stdout reader of `p` ended: reap it, and reconnect a keeper or tidy up the session (was the
        `finally` of _read; a `return` there is a SyntaxWarning on Python 3.14)."""
        rc = None
        try:
            rc = p.wait(timeout=10)
        except Exception:
            pass
        if keeper and self._hs_thread == threading.get_ident():
            self._hs_thread = None
        # A keeper socket can drop with the CLI still running under its
        # host (another client took over, or this server is going down).
        # That is not a death: reconnect from the last frame we applied,
        # or, while the server shuts down, leave the session to the next.
        if keeper and rc is None and (self._reconnect(p) or A._DETACHED_ALL[0]):
            return
        with A._PLOCK:
            A._PROCS.pop(p.pid, None)
        for slot in list(self.ctl.values()):  # a dead process never answers: control(..., wait=12) returns now, not after its 12 s
            if slot[2] is p:                  # the process a restart put in its place still will
                slot[0].set()
        # read before taking the lock: the stderr reader may still be on the shim's last line
        not_taken = (p is self._headed_proc and self.in_flight and not self._echoed and _not_taken(p, wait=2.0))
        with self.life:
            if p is not self.proc:
                return
            if self._stopping_turn():
                self._stop_request["done"].set()
                return
            # Read before anything below tidies it away. A Stop, close,
            # hibernate or server shutdown set `stopping` or `retired`;
            # a settings restart has already swapped `proc` (above).
            unasked = (None if self.stopping or self.retired or A._DETACHED_ALL[0]
                       else deaths.facts(self, p, rc))
            # a headed shim that ended before its first line never reached the TUI's prompt (an unknown startup
            # dialog, a hang): its turn is answered headless, not handed back as an error (_headed_fallback)
            retry = (bool(unasked) and p is self._headed_proc and not self.ready.is_set()
                     and not self._last_spawn[1] and (not self.in_flight or bool(self._sent_content)))
            # a headed shim that gave up on a prompt its TUI never took (headed_shim.NOT_TAKEN, 12-11 18:55: the owner's
            # message hung 632 s, written and never read): the same turn goes to a fresh process, once
            retry = retry or (bool(unasked) and p is self._headed_proc and self.in_flight and not self._echoed
                              and bool(self._sent_content) and not self._last_spawn[1] and not_taken)
            self._headed_proc = None
            self.proc = None
            self.ready.clear()
            self._bg_spawns = set()           # they ran inside the process that ended
            for rid, request in list(self.perms.items()):     # nobody is left to answer them (23-10: one held
                self._put({"kind": "permission_done", "id": rid,     # every core reload for 25 min)
                           "tool": request.get("tool"), "behavior": "deny", "cancelled": True})
            self.perms.clear()
            if (self.in_flight or self.pending) and not retry:
                self.lose("the session process ended before the turn "
                          "finished" if rc in (0, None) else
                          f"the session process died (exit {rc})")
            if not retry:
                self.in_flight = False        # a retry keeps the turn open: a Send meanwhile queues behind it
            self.live.clear()
            self.live_think.clear()
            if not unasked and not self.stopping:
                self._put({"kind": "proc", "text": "session process ended"})
        if unasked:
            self._died(p, unasked)
        if retry:
            self._headed_fallback(p)

    def _headed_fallback(self, p):
        """The headed shim `p` ended before its first line. 25-10 15:53: "Allow external CLAUDE.md file imports?" held a
        my-project pane's TUI until the shim gave up after 90 s, and the owner's message came back as an error ("i tried to
        start a conversation in my-project and its erroring"). Now the turn runs headless: one spawn with the same resume,
        the message the shim was given written again as it was, the failure counted (headed.note_failure; FAIL_LIMIT of
        them keep the session headless) and logged ('shim-failed' in spawns.jsonl, which the watcher pages on)."""
        lines = [ln for ln in deaths.err_tail(p).lines if "headed shim:" in ln]
        why = (lines[-1] if lines else "the headed process ended before it started")[:300]
        taken = not _not_taken(p)
        if taken:                             # a prompt the TUI never took says nothing about the session's headed start
            try:
                from panes import headed
                headed.note_failure(self.sid)
            except Exception:
                pass
        with self.life:
            if self.retired or self.stopping or self.proc is not None:
                if self.proc is None and (self.in_flight or self.pending):
                    self.lose("the session process ended before the turn finished")
                return
            content = self._sent_content if self.in_flight else None
            turn = (self.current, self.started_turn)
            resume, fork = self._last_spawn
            if not resume and self.sid and any((Path.home() / ".claude" / "projects").glob(f"*/{self.sid}.jsonl")):
                resume = True                 # the TUI wrote the session before it died: --session-id would be refused
            self._headless_next = "shim-failed" if taken else "not-taken"
            self._put({"kind": "notice", "text": (f"the headed CLI did not start ({why}); this turn runs headless" if taken else
                                                  f"your message never reached the CLI ({why.replace(NOT_TAKEN, '').strip()}); "
                                                  "it was sent again to a fresh process")[:600]})
            if not taken:
                for mid in (getattr(self, "_act_turn", None) or {}).get("mids") or ():
                    actionlog.msg(mid, "resent", key=self.key, why=why[:300])
            try:
                try:
                    self._spawn(resume=resume, fork=fork)
                finally:
                    if content:
                        # the same turn, still open: _spawn's _kill_children ended its bookkeeping, and with in_flight
                        # off _result dropped the retry's answer and a failed start or write lost the message silently
                        self.in_flight, (self.current, self.started_turn) = True, turn
                if content:
                    self._write({"type": "user", "session_id": self.sid, "parent_tool_use_id": None,
                                 "message": {"role": "user", "content": content}})
                else:
                    self._drain()
                self._watchdog()              # the first one stopped watching when the shim died
            except Exception as e:
                self._headless_next = None
                if self.in_flight or self.pending:
                    self.lose(f"the session process could not start headless either ({type(e).__name__}: {e})")

    def _reconnect(self, p):
        """A new socket to the host `p` lost, from the last frame applied.
        False means give up: the caller then treats the process as gone."""
        now = time.time()
        with self.life:
            # A tree a Stop is killing drops its socket on purpose: not a
            # lost connection, and it must not count toward giving up.
            if (p is not self.proc or self.retired or self.stopping or self._stop_owns(p)
                    or A._DETACHED_ALL[0] or not p.host_alive()):
                return False
            self._reconnects = [t for t in self._reconnects if now - t < 60]
            if len(self._reconnects) >= 3:
                self._put({"kind": "error", "text": "lost the connection to the agent "
                           "host three times in a minute; giving up on it"})
                return False
            self._reconnects.append(now)
            try:
                q = A._keeper_attach(self.key, p.entry, p.seq)
            except Exception:
                return False
            self.procs = [x for x in self.procs if x is not p] + [q]
            deaths.err_tail(q).lines.extend(deaths.err_tail(p).lines)
            self.proc = q
            A._register(q, self.key)
        threading.Thread(target=self._read, args=(q,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(q,), daemon=True).start()
        return True

    def _reattach(self, entry, since, meta):
        """Adopt the host that kept this session's CLI through a server restart.

        Called by `restore()` with the ring already rebuilt from the log. The
        host replays every frame after `since` (the newest one the log shows
        as applied), so output produced while no server was listening arrives
        once, in order. A turn still running is put back in flight, so its
        result is taken as that turn's; nothing is resumed or re-sent."""
        try:
            p = A._keeper_attach(self.key, entry, since)
        except Exception as e:
            self._put({"kind": "notice", "ephemeral": True, "text":
                       f"could not reattach to the running session process: {e}"},
                      persist=False)
            return False
        with self.life:
            self.proc = p
            self.procs.append(p)
            A._register(p, self.key)
            self.billing = _billing_of(entry.get("argv"))
            self.billing_why = "reattached after a server restart"
            if p.init_seen:
                self.ready.set()
            h = meta.get("host") or {}
            if h.get("hid") == p.hid:
                # the CLI's cost figure is cumulative for ITS life, which goes on
                self._proc_cost = float(h.get("proc_cost") or 0.0)
                self._proc_results = int(h.get("proc_results") or 0)
                self.pending.extend((str(t), list(ss or [])) for t, ss in h.get("pending") or [])
            asked, done, user = {}, set(), None
            for ev in reversed(self.events):
                k = ev.get("kind")
                if k in ("result", "stopped") or (k == "error" and ev.get("unsent")):
                    break
                if k == "permission_done":
                    done.add(ev.get("id"))
                elif k == "permission" and ev.get("id") not in done:
                    asked[ev["id"]] = {f: ev.get(f) for f in (
                        "id", "tool", "display", "summary", "input", "why", "description",
                        "tool_use_id", "at", "diff") if f in ev}
                elif k == "user":
                    user = ev
                    break
            if user is not None:
                self._begin_turn()
                self.in_flight = True
                self._echoed = True
                self.current = str(user.get("text") or "")
                self.started_turn = float(user.get("t") or time.time())
                self.perms.update(asked)
            self.stopping = False
            self.hibernated = False
            self.active = time.time()
        threading.Thread(target=self._read, args=(p,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(p,), daemon=True).start()
        self._put({"kind": "proc", "ephemeral": True, "text":
                   "server restarted; reattached to the running session process "
                   f"(claude pid {p.cli_pid}). Nothing was interrupted or resumed."},
                  persist=False)
        if p.gap:
            self._put({"kind": "notice", "ephemeral": True, "text":
                       "some output from while the server was down was too old to "
                       "replay here; the CLI's own transcript still has it"}, persist=False)
        return True

    def _kill_children(self):
        """Every process this session ever started. CALLERS HOLD self.life."""
        n = 0
        for p in list(self.procs):
            if p.poll() is None and A._kill_tree(p):
                n += 1
            with A._PLOCK:
                A._PROCS.pop(p.pid, None)
        self.procs = []
        self.proc = None
        self.ready.clear()
        self.in_flight = False
        self.interrupting = False
        self.current = None
        self.pending.clear()
        return n

    def kill(self):
        with self.life:
            self.stopping = True
            n = self._kill_children()
            self.live.clear()
            self.live_think.clear()
            return n > 0

    def hibernate(self, idle_s=None):
        """Give the process back to the OS; keep the conversation.

        Not `close`: the session stays in the registry, keeps its id, its ring
        and its settings, and `ensure()` resumes it on the next turn. Safe only
        while nothing is in flight — the caller checks that. `idle_s`: how long
        it had been idle, for the notice (default: the reaper's HIBERNATE)."""
        with self.life:
            p = self.proc
            if self.retired or self.hibernated or not (p and p.poll() is None):
                return False
            if self.in_flight or self.pending or self.perms:
                return False
            self.hibernated = True
            self.kill()                   # sets stopping: no "process died" error; under this hold, so no Send lands in between
        mins = max(1, round((A.HIBERNATE if idle_s is None else idle_s) / 60))
        self._put({"kind": "proc", "text":
                   f"process stopped after {mins} min with no turns — the "
                   "conversation is kept and the next message resumes it"})
        return True

    def close(self):
        """Retire the session for good. After this no thread can spawn for it,
        so a Send that was already in flight cannot leave a process behind."""
        with self.life:
            self.retired = True
            self._wake_hibernated = False
            self.kill()
