"""Shared session state, persistence, snapshots and transcript pruning."""
from .context import Context
from .claude_process import ClaudeProcess
from .claude_events import ClaudeEvents
from .turns import Turns
from .stopping import Stopping
from . import localclaude
from . import missed
from . import replyline
from . import onair
from collections import deque
from pathlib import Path
import atomic
import core
import itertools
import json
import os
import re
import threading
import time
import uuid

from .. import agent as A, providers
from .. import prompt_from
from .._live import keep

# name -> fn(session, ev), called after every event lands (panes/pocket.py watches replies here).
# A listener must be quick and must never call back into the session; its exceptions are swallowed.
LISTENERS = keep(globals(), "LISTENERS", dict)
# a priority send waiting mid-turn goes at the next tool boundary (turns.Turns.priority_point)
LISTENERS["priority"] = lambda s, ev: s.priority_point(ev) if hasattr(s, "priority_point") else None

# An automatic turn (a check-up, a worker's report, a run or job that ended) is quiet: it shows in the
# chat but does not ping the owner, unless the agent writes @user in its reply ("These routine
# checkups don't need my attention ... When a feature is done or when an experiment is done or you need me").
from .mention import HEED_RE, asks_owner, mentions_owner, wakes_owner   # noqa: E402,F401  the rule lives in mention.py (push uses it too)


class Session(Context, ClaudeProcess, ClaudeEvents, Turns, Stopping):
    provider = "anthropic"
    _launching = False                    # `_spawn` under way; a class default so live sessions have it
    delegation = False                    # the binary Delegation switch, off by default for new front panes (27-10)
    heed = 0                              # turns that pinged the owner; the phone's unread count reads it
    asked = 0                             # times this chat waited on him; the bell's Asks mode rings on it (static/panes/agent/status.js)
    _last_said = ""                       # the reply so far in this turn: only its last words decide whether the turn ends on a question
    needed = 0                            # turns, cards and questions that are FOR him (heed minus routine turns the CLI started itself); a minimized pane lights on it (static/app.js paintStrips)
    _owner_turn = False                     # his own words or an @user are in the turn under way (_heed)
    quiet = False                         # this turn pings nobody unless its reply says @user
    _turn_open = True                     # a user event or a wake opened the running turn (a result closes it); see _heed
    _loud = False                         # this turn's main reply already spoke while it was not quiet
    _quiet_sends = ()                     # prompts /api/agent/send was told are routine (quiet_sent)
    _from_sends = ()                      # [prompt, who sent it, his line, its action-log id] until it is dispatched (prompt_from.py)
    _act_notes = ()                       # the page notes left for the next turn, their action log ids (panes/annotate.py)
    _act_turn = None                   # the messages of the turn under way, for the action log's turn-end row (prompt_from.trail)
    _from_sent = ()                       # the last ones dispatched: a turn that fails still knows whose text it holds
    _ledger_notes = ()                    # ledger notes the model has not read yet (context._ledger_text)
    _ledger_taken = ()                    # the ones the turn being sent carries, until it went out
    _replies_sid = None
    _replies = None                       # which message of his each reply answers (replyline.py); None until the first event needs it
    _rows_sealed = False                  # this object's old ledger rows are marked (prompt_from.seal_ledger_rows)
    _limit_turn = False                   # this turn's limit came as the CLI's synthetic text (_note_limit)
    ghost = False                         # incognito (panes/ghost.py): nothing saved, nothing others can read
    _ait = None                           # (sid, checked at, transcript, size, ai-title) for `_head_title`

    def make_ghost(self):
        """Turn this (not yet started) session into a ghost: its log and sidecar move to where no
        transcript reader looks, and panes/ghost.py wipes them when it ends."""
        from .. import ghost
        self.ghost = True
        ghost.root().mkdir(parents=True, exist_ok=True)
        self.log, self.meta = ghost.paths(self.key)
        return self

    def _head_title(self):
        """The header's label ("stop giving agent panes titles=my first question"): Claude's own
        short title for the chat, the transcript's last ai-title, re-read at most every 15 s and only when the
        transcript grew, unless the history list has a name for it; else the first prompt's opening words
        (A._title). A pane name the owner or a launcher gave wins over both in the browser (`name`). Codex, Gemini and
        local chats have no ai-title."""
        ai = ""
        if providers.get_adapter(self.provider).caps.supports_ai_title and not self.ghost and not localclaude.is_local(self.model):
            sid, at, f, size, ai = self._ait or ("", 0.0, None, -1, "")
            now = time.time()
            if sid != self.sid:
                at, f, size, ai = 0.0, None, -1, ""
            if now - at > 15:
                at = now
                f = f or A.transcript_path(self.cwd, self.sid)
                try:
                    st = f.stat().st_size if f else -1
                except OSError:
                    f, st = None, -1
                if f and st != size:
                    size, ai = st, A._tail_title(f, st) or ai
                try:                      # a name the chat was given in the history list beats Claude's
                    ai = A._named().get(str(self.sid)) or ai
                except Exception:
                    pass
                self._ait = (self.sid, at, f, size, ai)
        t = ai or (A._title(self.title) if self.title else "")
        if t and t != self.title:
            self.title = t                # pocket, handoff and the saved meta read the same short label
        return self.title

    def _loop_view(self):
        """The goal loop's state for this pane (panes/agentloop.py; kept server-side, not on the session)."""
        try:
            from .. import agentloop
            return agentloop.view(self.key)
        except Exception:
            return {"on": False, "goal": "", "min": 5, "state": "off", "wakes": 0}

    def _orchestrates(self):
        """Whether this pane can orchestrate workers: its Delegation switch shows (a surface; not a worker, seat or local chat)."""
        if not providers.get_adapter(self.provider).caps.supports_delegation:
            return False
        try:
            from .. import delegation
            return bool(delegation.surface(self))
        except Exception:
            return False

    """One long-lived claude process and everything the browser needs about it.

    OWNERSHIP is server-side and explicit. `key` is chosen by the browser and
    stored in its localStorage as (project, cell), so a reload reattaches to the
    same conversation and two different cells own two different sessions. Two
    views that DO land on the same key — a popped-out window beside the cell it
    came from — SHARE this object: one process, one transcript, both see the
    same thing. They do not each believe they own it, because `busy` lives here
    and not in the browser, so the second view's Send is refused by the server
    rather than starting a second agent. The pane shows the viewer count so the
    sharing is visible rather than surprising.

    Three locks, deliberately:
      · `life`  — every process transition. The check "is a turn running" and
        the Popen that follows it MUST NOT interleave, or two agents end up
        running against one session_id with only the second one killable.
      · `lock`  — the event ring.
      · `wlock` — stdin, which several threads write to.
    """

    def __init__(self, key, pid, cwd, name=None):
        self.key = key
        self.pid = pid
        self.cwd = Path(cwd)
        self.name = name or ""
        self.guest = None                 # a guest's session (panes/guestwall.py): runs as him, in his sandbox
        try:
            from panes import guestwall
            guestwall.adopt(self)
        except Exception as e:             # noqa: BLE001 - never stops a pane starting
            print(f"[guestwall] {type(e).__name__}: {e}")
        self.sid = str(uuid.uuid4())      # chosen up front, not scraped
        self.conversation_id = uuid.uuid4().hex  # stable before a provider assigns its sid
        self.title = ""                   # first prompt; the header's label
        self.gen = 0                      # bumps when the transcript is REPLACED
        self.life = threading.RLock()
        self.lock = threading.RLock()
        self.wlock = threading.Lock()
        # Push transport. Every held /api/agent/stream waits on this and is
        # woken the instant anything changes — a ring append (`_put`) or a
        # token delta (`_partial`). NEVER acquired while `lock` is held, so
        # there is no ordering to get wrong: notify happens after the ring
        # append, outside it.
        self.wake = threading.Condition()
        self.retired = False
        self.procs = []                   # every Popen this session ever made
        # Agent host (keeper.py): why the last spawn had to go direct, the
        # host frame being applied and the thread applying it, and recent
        # socket reconnects.
        self.keeper_error = None
        self._hs = None
        self._hs_thread = None
        self._reconnects = []
        self.viewers = {}                 # viewer id -> last poll
        self.events = deque(maxlen=A.MAX_EVENTS)
        self.total = 0
        self.proc = None
        self.stopping = False
        self.stopped_by_user = False      # this turn ended because we asked
        self.interrupting = False         # asked to stop; its result is pending
        self._turn_serial = 0
        self._active_tools = set()
        self._active_tool_names = {}
        self._act_key = ("idle", "")
        self._act_since = 0.0
        self._spawns = set()              # open subagent calls; Stop warns before it ends them
        self._bg_spawns = set()           # background subagents: alive until their task_notification
        self._spawn_names = {}            # subagent call id -> its description, for the stop receipt
        self._stop_request = None
        self.stop = None
        # A prompt cannot go down stdin until the CLI is actually listening.
        # On a cold start it is not: the process exists but has not emitted its
        # init event yet, and anything written before that is swallowed — the
        # turn simply never happens. So prompts queue here and are flushed, in
        # order, once `ready` is set by the init event we already parse.
        self.pending = deque()            # prompts written to nobody yet
        self.in_flight = False            # one prompt is with the model NOW
        self.current = None               # ...and this is its text, for recovery
        self.ready = threading.Event()    # the CLI has said hello
        self._waiter = False              # a startup waiter thread is alive
        self.started_turn = None
        self.created = time.time()
        self.touched = time.time()       # last time a VIEW asked about it
        self.active = time.time()        # last time it did any WORK
        self.hibernated = False          # process dropped, conversation kept
        self._wake_hibernated = False    # hibernated while outbox held: completion wake resumes it
        self.where = ""                  # "laptop": its claude CLI runs on the laptop (_agent/laptophost.py)
        self.gwhere = None               # a guest's pane: "laptop" = its CLI runs there as the guest (panes/guestwall.py), "" = his sandbox on the server, None = not decided yet

        # settings the browser can change
        self.mode = core.HOST.get("agent", {}).get("default_mode") or A.MODES[0]     # host config agent.default_mode
        # a new pane names its model: "opus" is Opus 5.5 in the catalogue and
        # spawns OPUS_55; "default" would show as "Default" (user, 2026-10-01)
        self.model = "opus"
        self.effort = None
        self.budget = None
        self.autocompact = None           # None = AUTOCOMPACT; "auto" = the CLI's own
        self.thinking = True              # off = MAX_THINKING_TOKENS=0 + alwaysThinkingEnabled:false
        # the Artifact tool (publish claude.ai pages). Off by default: its
        # instructions ride every request, +17.8k prompt tokens on Opus and
        # Sonnet, +13.5k on Haiku (measured 2026-09-14)
        self.artifacts = False
        self.bridge = False               # reader pane connected: turns carry the page
        self.bridge_seen = {}             # what was last sent IN FULL, and when
        self.bridge_visual_seen = {}      # rendered file identity last attached automatically
        self.board = False                # Board pane connected: turns say what is on it
        self.board_seen = {}              # the board version last described in full
        self.preferences = {}             # source/hash receipt, never source text
        self._preference_pending = None   # bounded refresh for the next turn
        self.keep_pending = None          # Gists held at a compaction (context.py _keep_boundary)
        self.kept_seen = []               # Gists already carried past one
        self.drift_ledger = None          # summary terms by age (context.py _drift)
        self.pins_held = []               # The owner's role/ownership sentences (context.py _keep_boundary)
        self._skill_id = None
        self._compact_id = None           # the compact row awaiting its summary             # the Skill call whose body is coming
        self.allowed = []
        # empty = the Workbench default deny list (A.DISALLOWED_DEFAULT: no
        # AskUserQuestion); a caller's own non-empty list replaces it (deny())
        self.disallowed = []
        # tools a surface pane's CLI was started without (delegation.surface_trim),
        # set at each spawn; deny() adds them to the default list
        self.surface_cut = ()
        # None = the full tool arsenal (the default). A list restricts the
        # session to exactly those tools via --tools, which also drops every
        # other tool's schema from the system prompt — ~18k tokens of them in
        # this workspace. The discuss pane uses it to spawn a talk seat with
        # only the read/search/fetch tools it is allowed anyway.
        self.tool_set = None
        self.add_dirs = []
        self.restart_why = []             # settings waiting for a new process

        # what the CLI told us about itself
        self.caps = {}
        # the name other sessions use to message this one, learned from a
        # ListAgents result the first time one goes past (2026-09-05)
        self.peer = ""
        self.live_model = None
        self.tools = []
        # only a placeholder: window() overrides it from the model id (a `[1m]`
        # suffix means a million) and the first `result` event measures it
        self.ctx_window = 200000
        self.ctx_used = 0
        # the smallest context this session was ever measured at — system
        # prompt, tools, CLAUDE.md, memory. Compaction cannot touch it, and the
        # CLI's postTokens does not count it, so it is what makes that figure
        # usable. See the compact_boundary branch in `_ingest`.
        self.ctx_floor = 0
        self.ctx_est = False              # ctx_used is an estimate, not a reading
        # prompt cache: when it was last written, and how long that write lives
        self.cache_at = 0.0
        self.cache_ttl = 300
        self.ctx_meas = False             # the window was READ, not guessed
        self.rate_limit = None
        # the last turn stopped on a usage limit: {"text", "reset", "t"}
        self.limit = None

        # usage
        self.turns = 0
        self.cost = 0.0                   # our running total, restart-proof
        self._proc_cost = 0.0             # last cumulative figure this process gave
        self._proc_results = 0            # results this process has emitted
        self._echoed = False              # the CLI has echoed the prompt in flight
        self.tok = {"tok_in": 0, "tok_out": 0, "cache_read": 0, "cache_write": 0}
        self.last = None                  # last turn's result event
        self.dur_ms = 0

        # streaming + permissions
        self.live = {}                    # parent id ("" = main) -> partial text
        self.live_think = {}
        self.perms = {}                   # request_id -> pending permission
        self.ctl = {}                     # request_id -> [Event, response, the process it was asked of]
        self._ids = itertools.count(1)

        self.log = None
        self.meta = None
        try:
            A.STATE_DIR.mkdir(parents=True, exist_ok=True)
            self.log = A.STATE_DIR / f"{key}.jsonl"
            self.meta = A.STATE_DIR / f"{key}.meta.json"
        except OSError:
            self.log = self.meta = None

    @property
    def busy(self):
        """A turn is running OR waiting to be sent. Both block a second send."""
        return self.in_flight or bool(self.pending)

    @property
    def starting(self):
        """A process start under way (`_spawn`), or queued and the process
        has not said hello yet."""
        return self._launching or (bool(self.pending) and not self.ready.is_set())

    # ---- event ring ----------------------------------------------------
    def _put(self, ev, persist=True):
        # The durable notice is the visible result. An automatic provider turn
        # carries the same text but must not draw a second user bubble.
        completion = getattr(self, "_completion_prompt", None)
        joined = False
        if persist:
            ev = self._api_hiccup(ev)
        if ev.get("kind") == "text" and not ev.get("parent"):
            tags, said = replyline.take_tag(ev.get("text"))
            if tags:                             # the agent's tag: for the pairing below, never for his chat
                if not said.strip():             # only the tag: nothing to show, the turn's next text carries it
                    replyline.mark(self._replies_ready(), dict(ev, text="", re=tags))
                    return
                ev = dict(ev, text=said, re=tags)
        # only a message or a reply is worth the scan: a restore at boot puts notices for every pane
        replies = self._replies_ready() if ev.get("kind") in ("user", "text") else (self._replies if ev.get("kind") in replyline.FED else None)
        if replies is not None and ev.get("kind") == "user" and completion and completion in ev.get("text", ""):
            replyline.mark(replies, {"kind": "user", "by": "server", "text": completion})
        if ev.get("kind") == "user" and completion and completion in ev.get("text", ""):
            ev = dict(ev, text=ev["text"].replace(completion, "").strip())
            if not ev["text"]:
                if persist:
                    self._turn_open = True   # the wake's own prompt: its turn is open and stays quiet
                return
            joined = True
        if ev.get("kind") in ("user", "notice", "error"):
            ev = prompt_from.stamped(self, ev)   # who it came from; the chat hides a machine's (prompt_from.py)
            if joined and not ev.get("by"):
                ev = dict(ev, by="tin")      # what is left of a turn a wake joined; a replay must not show the wake with it
            if ev.get("kind") == "user":
                ev = replyline.his_event(ev, ev.get("t") if ev.get("replayed") else time.time())
            elif ev.get("unsent"):
                ev = dict(ev, unsent=replyline.take_his(ev["unsent"])[1])   # his words come back to the composer, not the tag
        if persist:
            if ev.get("kind") in ("user", "text", "result"):
                from .. import report_sync
                report_sync.on_event(self, ev)      # before _heed: a turn's opening is read from `_turn_open`
            self._heed(ev, completion)
            if ev.get("kind") in ("text", "result"):
                self._asked(ev)
            prompt_from.trail(self, ev)
        hs = getattr(self, "_hs", None)
        if hs and getattr(self, "_hs_thread", None) == threading.get_ident():
            ev["hid"], ev["hs"] = hs      # applied from this host frame; see restore()
        with self.lock:
            ev["i"] = self.total
            if not ev.get("replayed"):
                ev["t"] = round(time.time(), 3)
            self.total += 1
            replyline.mark(replies, ev)
            ev.pop("re", None)
            self.events.append(ev)
        if (ev.get("kind") in ("result", "error") or (persist and ev.get("kind") == "text"
                                                      and ev.get("model") == "<synthetic>")) \
                and not ev.get("ephemeral"):
            try:
                self._note_limit(ev)
            except Exception:
                pass
        self.bump()
        for fn in list(LISTENERS.values()):
            try:
                fn(self, ev)
            except Exception:
                pass
        if self.log is not None and persist:
            try:
                with open(self.log, "a", encoding="utf-8") as f:
                    f.write(json.dumps(core.clean(ev), default=str) + "\n")
            except OSError:
                pass                         # this event stays in memory only; the next one tries again

    def _replies_ready(self):
        """Scans the transcript once, on the first event or mount this object sees: under a second for most, a few for the largest."""
        sid = getattr(self, "sid", None)
        if self._replies is None or (self._replies_sid and sid and sid != self._replies_sid):
            self._replies = replyline.fill(self, A)
        self._replies_sid = sid or self._replies_sid
        return self._replies

    def _missed_ledger(self):
        """The pane's missed-message ledger (missed.py), once the chat is read; its ticks come from the store the first time."""
        led = getattr(self._replies, "missed", None)
        if led is not None and not led.loaded:
            led.loaded = True
            led.hidden.update(missed.stored(A.STATE_DIR, self.key))
            for row in led.hidden:
                led.open.pop(row, None)
            self._missed_verdicts(led)
        return led

    def _missed_verdicts(self, led):
        """The ledger verdicts told to this pane, read again: the transcript the tracker was filled from has none (signoff._notice writes them to the pane's own log), so
        a restart would bring back every message he had Passed. The whole log, not only the ring a restore replays."""
        marker = f'"child_event_id": "{missed.LEDGER_ID}'
        marker2 = marker.replace('": "', '":"')
        try:
            lines = [ln for ln in self.log.read_text(encoding="utf-8", errors="replace").splitlines() if marker in ln or marker2 in ln] if self.log and self.log.exists() else []
        except OSError:
            lines = []
        for ln in lines:
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if ev.get("kind") == "text" and ev.get("parent"):
                led.notice(ev)
        for ev in list(self.events):
            if ev.get("kind") == "text" and ev.get("parent") and ev.get("child_event_id"):
                led.notice(ev)

    def _missed_view(self, orch):
        """What this pane's snapshot says he has not reacted to: only a pane he talks to, and only once the chat has been read (the first message or mount does that)."""
        try:
            led = self._missed_ledger() if orch else None
            return led.view(time.time()) if led is not None else []
        except Exception as e:                             # noqa: BLE001 - a chat feature: a fault loses the count, never the snapshot
            print(f"[missed] {type(e).__name__}: {e}")
            return []

    def _missed_fp(self):
        """The open ones, for the stream's change check: a tick on one device reaches the others without waiting for a new message."""
        led = getattr(self._replies, "missed", None)
        return (tuple((r, e["past"]) for r, e in led.open.items()), len(led.hidden)) if led is not None else ()

    def _home_hide(self, row):
        """An @user that Home carries is no missed message of this pane: ticked before the tracker reads it, and stored, so a restart that reads the transcript again
        does not bring it back."""
        if not row:
            return
        try:
            self._replies_ready()
            led = self._missed_ledger()
            if led is None:
                return
            led.tick(str(row), time.time())
            missed.store(A.STATE_DIR, self.key, led.hidden)
        except Exception as e:                             # noqa: BLE001 - a chat feature: a fault leaves the count as it was
            print(f"[missed] home: {type(e).__name__}: {e}")

    def missed_tick(self, row):
        """The tick on a line of the pill: that one is reacted to, here and on every other device (they read it in the next snapshot)."""
        self._replies_ready()
        led = self._missed_ledger()
        if led is None or not row:
            return False
        led.tick(str(row), time.time())
        missed.store(A.STATE_DIR, self.key, led.hidden)
        self.bump()
        return True

    def _asked(self, ev):
        """A `QUESTION FOR USER:` line in this reply becomes his buttons (panes/question.py). A failure leaves plain words."""
        try:
            from .. import question
            if ev.get("kind") == "text":
                question.heard(self, ev)
        except Exception as e:                 # noqa: BLE001
            print(f"[question] {e}")

    def _heed(self, ev, completion):
        """Does the turn ping the owner when it ends? `quiet` is set by completion_outbox.wake for an
        automatic turn. His own words in the turn (typed, dictated, or queued into it) and an
        @user in the agent's reply lift it; a turn that ends un-quiet counts in `heed`. Decided
        before the result lands, so the poll that sees the turn stop also sees the verdict.

        31-10 (The owner: "why didnt u ping how long has it been done"): a turn the CLI starts itself (a background
        task of the agent's own ended) has no user event and no wake, so it is not quiet; it used to inherit the
        quiet of the wake turn before it. And a wake that joins a running turn sets `quiet` again; what the main
        reply already said un-quiet in that turn still rings (`_loud`)."""
        kind = ev.get("kind")
        main = not ev.get("parent")
        # A completion wake and a loop wake (agentloop.py) are both automatic. Both prompts are checked: _completion_prompt
        # is never cleared, so `completion or loop` made every loop wake after the first completion wake ping the owner (bughunt Q1-18).
        autos = [a for a in (completion, getattr(self, "_loop_prompt", None)) if a]
        if kind == "user":
            self._turn_open = True
        elif kind in ("text", "thinking", "tool") and main and not self._turn_open:
            # The CLI started this turn itself: open it as a dispatch would, or `_result` drops its end as one
            # nobody asked for, it never counts, and the pane shows no running wheel.
            self._turn_open, self.quiet = True, False
            if not self.in_flight:
                self._begin_turn()
                self.in_flight, self._echoed, self.current, self.started_turn = True, True, "", time.time()
        if kind == "user" and self.quiet_sent(ev.get("text"), consume=True):
            self.quiet = True
        elif kind == "user" and not any(a.startswith(ev.get("text") or "") for a in autos):
            self.quiet = False
            self._owner_turn = True          # his message, or one he queued into this turn: its end is an answer to him
        elif kind == "text" and self.quiet and main and wakes_owner(ev.get("text")):
            self.quiet, self._owner_turn = False, True
        elif kind == "error" and main:
            self.quiet = False
        elif kind == "result" and not ev.get("ephemeral"):
            if ev.get("is_error"): self.quiet = False
            if not self.quiet or self._loud:
                self.heed += 1
                if ev.get("is_error") or asks_owner(self._last_said):
                    self.asked += 1
                # `needed`: the same turn only if it answers him, says @user, asks, or failed. A turn the CLI started itself
                # (a background task ended) and ends on a status line counts in `heed` and not here (13-11)
                if self._owner_turn or ev.get("is_error") or asks_owner(self._last_said):
                    self.needed += 1
            self._loud = self._turn_open = self._owner_turn = False
            self._last_said = ""
        if kind == "text" and main and not self.quiet and wakes_owner(ev.get("text")):
            self._owner_turn = True
        if kind == "text" and main:
            self._last_said = str(ev.get("text") or "")
        if kind == "text" and main and not self.quiet and str(ev.get("text") or "").strip() != "[quiet]":
            self._loud = True

    def quiet_sent(self, text, consume=False):
        """Is this turn's text made only of prompts sent with `quiet` (routes._send: a lane-watch or run-end
        wake)? Matched when the prompt is dispatched, not when it is sent, so a wake queued behind the owner's own
        turn does not silence his; a turn that coalesced his words with a wake is his. `consume` (the user
        event) forgets every registered prompt this turn carried."""
        text = str(text or "")
        sent = list(getattr(self, "_quiet_sends", ()) or ())
        left, rest, used = list(sent), text, []
        while rest and left:
            hit = next((p for p in left if rest.startswith(p) or p.startswith(rest)), None)  # MAX_TEXT cut
            if hit is None:
                break
            used.append(hit)
            left.remove(hit)
            rest = rest[len(hit):].lstrip(A.LF)
        if consume and sent:
            self._quiet_sends = [p for p in sent if p not in used and p not in text]
        return bool(used) and not rest

    def _completion_transport(self):
        """An automatic completion can use an existing transport, never start one."""
        if not getattr(self, "_completion_sending", False):
            return False
        from ..completion_outbox import Outbox
        if self._idle_block:
            self._idle_block.join(5)         # an idle stop's hold write is off `life`: wait for it, never read past it
        if self.retired or self.interrupting or Outbox().blocked(self.pid, self.key):
            raise RuntimeError("Completion retained; parent is no longer eligible")
        if not self.proc or self.proc.poll() is not None:
            from . import needed
            if needed.released(self):            # its CLI was given back by idle release: this wake resumes it (needed.py)
                return False
            raise RuntimeError("Completion retained; parent is no longer eligible")
        return True

    def _completion_dispatched(self):
        if getattr(self, "_completion_sending", False):
            from ..completion_outbox import Outbox
            Outbox().read(self._completion_event)
            self._completion_sending = False
            self._wake_hibernated = False

    def bump(self):
        """Something a stream would want to push has changed."""
        with self.wake:
            self.wake.notify_all()

    def _api_hiccup(self, ev):
        """The API turned this turn away (panes/apiretry.py). The CLI's synthetic text for a Cloudflare 403 says "Please run
        /login", which it is not: a transient refusal becomes one quiet notice and the same session is sent "continue"
        again after a back-off (30 s, 1, 2, 5, 10 min, then every 10); a real auth failure keeps its text and alerts once,
        never retried. Returns the event to show."""
        if ev.get("kind") != "text" or ev.get("model") != "<synthetic>" or ev.get("ephemeral"):
            return ev
        try:
            from .. import apiretry
            text = str(ev.get("text") or "")
            kind = apiretry.classify(text)
            if kind == "auth":
                if apiretry.auth_once(self.key):
                    A._api_alert(self, None, text)
                if apiretry.LOGIN_RE.search(text):      # "/login" cannot be typed in a web pane: one actionable line
                    from .. import headed
                    return {**ev, "text": f"{headed.LOGIN_HINT} ({text.strip()[:160]})"}
            elif kind == "transient":
                armed = A._resume_at.get(self.key)
                if isinstance(armed, dict) and armed.get("fired"):
                    A._resume_at.retry(self.key)          # a fired reset-continue keeps agentresume's own back-off
                    wait = "retrying with the armed continue"
                else:
                    e = apiretry.hit(self.key, self.pid, self.cwd, text)
                    if e is None:
                        return {"kind": "notice", "text": f"{apiretry.label(text)}: stopped retrying after {apiretry.MAX_TRIES} tries"}
                    secs = max(0, round(e["at"] - time.time()))
                    wait = f"retrying in {secs} s" if secs < 90 else f"retrying in {round(secs / 60)} min"
                return {"kind": "notice", "text": f"{apiretry.label(text)}: the API turned this turn away, {wait}"}
        except Exception:
            pass
        return ev

    def _api_result(self, ev):
        """A turn's result: an error result that carries the refusal's text is scheduled like the synthetic text (a second
        hit on a pending retry changes nothing); an auth/billing refusal clears any retry entry and alerts once; a turn
        that ended well clears any retry waiting for this session."""
        from .. import apiretry
        if ev.get("is_error"):
            text = ev.get("text")
            kind = apiretry.classify(text)
            if kind == "auth":
                if apiretry.auth_once(self.key):
                    A._api_alert(self, None, str(text or ""))
            elif kind == "transient" and not A._resume_at.is_limit(text):
                armed = A._resume_at.get(self.key)
                if not (isinstance(armed, dict) and armed.get("fired")):
                    apiretry.hit(self.key, self.pid, self.cwd, text)
        elif not ev.get("interrupted") and (ev.get("num_turns") or ev.get("text") or ev.get("api_ms")):
            apiretry.ok(self.key)

    def _note_limit(self, ev):
        """Did this turn stop on a usage limit? The pane's continue button reads
        `self.limit`; an armed continue is settled by how the turn ended.

        Claude reports the limit as the error result's text. Codex reports it as
        an error event first, then a result with no text, which must not clear
        what the error just set. A limit during /compact comes as the CLI's own
        synthetic text ("Error during compaction: You've hit your session limit
        · resets 8:20pm (Europe/Amsterdam)") and then a result that is neither an
        error nor has text: that result must not clear it either (2026-10-09, a
        continue the owner had armed never fired)."""
        kind = ev.get("kind")
        synthetic = kind == "text" and ev.get("model") == "<synthetic>"
        if kind == "text" and not synthetic:
            return
        if kind == "result":
            try:
                self._api_result(ev)
            except Exception:
                pass
        closes = False
        if kind == "result":
            closes, self._limit_turn = self._limit_turn, False
        text = str(ev.get("text") or "")
        if (synthetic or (kind == "result" and ev.get("is_error"))) and not A._resume_at.is_limit(text):
            self._credits_out(text)
            if A._resume_at.is_transient(text):
                A._resume_at.retry(self.key)      # a continue the API turned away goes again soon (25-10)
        if A._resume_at.is_limit(text):
            reset = A._resume_at.reset_of(text, self.rate_limit)
            if reset is None:
                reset = A._meter_reset(self)
            had = A._resume_at.get(self.key)
            t = (self.limit or {}).get("t") if closes else None
            self.limit = {"text": text[:300], "reset": reset, "t": t or round(time.time(), 1)}
            if synthetic:
                self._limit_turn = True
            A._resume_at.outcome(self.key, True, reset)
            if self._to_credits() or had is not None or self._auto_continue():
                self.limit["armed"] = 1           # this hit is an arming's; _settle_resume leaves it
        elif synthetic:
            return
        elif kind == "result" and not ev.get("is_error") and not ev.get("interrupted") and not closes:
            self.limit = None
            A._resume_at.outcome(self.key, False)
        else:
            return
        self.save_meta()

    def _to_credits(self):
        """With API credits on auto (panes/apibilling.py, 23-10-2026) the next turn after a limit runs on them: any
        pane restarts on api at its next turn, and a worker's continue is armed for now instead of for the reset.
        Checked on every limit hit, an already armed one too. True when it armed one."""
        try:
            from .. import apibilling
            if apibilling.on_limit(self):
                A._resume_at.arm(self.key, self.pid, self.cwd, time.time() - A._resume_at.BUFFER)
                return True
        except Exception:
            pass
        return False

    def _credits_out(self, text):
        """An api turn stopped on "Credit balance is too low" (panes/apibilling.py on_stop, 24-10): the session goes back
        to the subscription and a worker's continue is armed at once. True when it armed one."""
        try:
            from .. import apibilling
            return apibilling.on_stop(self, text)
        except Exception:
            return False

    def _auto_continue(self):
        """A delegated worker a limit stopped carries on by itself just after the
        reset ("continue after reset feature isnt working"); a
        pane the owner talks to waits for his button. True when it armed one."""
        try:
            from .. import delegation
            if not delegation.is_worker(self.key):
                return False
        except Exception:
            return False
        A._resume_at.arm(self.key, self.pid, self.cwd, (self.limit or {}).get("reset"))
        return True

    # ---- surviving a server restart --------------------------------------
    # The transcript alone is not enough: without the claude session id the
    # next turn would start a brand new conversation under an old-looking
    # transcript, which is the worst of both. So the id and the running totals
    # ride alongside it in a sidecar. Since 2026-10-05 the CLI itself normally
    # survives too (keeper.py): the sidecar's `host` record says which host it
    # is under, and restore() reattaches instead of resuming.
    _META = ("provider", "sid", "conversation_id", "name", "peer", "title", "mode", "model", "effort", "budget",
             "thinking", "artifacts", "autocompact", "delegation", "bridge_seen", "bridge_visual_seen",
             "board", "board_seen",
             "preferences", "keep_pending", "kept_seen", "drift_ledger", "pins_held",
             "allowed", "disallowed", "add_dirs", "turns", "cost", "tok",
             # ctx_used and dur_ms ride along too, or a restored session shows
             # "0%" next to a real cost and the readout contradicts itself
             "ctx_window", "ctx_used", "ctx_floor", "ctx_est", "dur_ms",
             "cache_at", "cache_ttl", "ctx_meas", "limit", "heed", "asked", "needed", "quiet", "ghost", "where", "gwhere", "_from_sends", "_from_sent", "_ledger_notes")

    def save_meta(self):
        if not self.meta:
            return
        try:
            m = {k: getattr(self, k) for k in self._META}
            m["project"] = getattr(self, "pid", "") or ""
            m["cwd_dir"] = str(getattr(self, "cwd", "") or "")
            # atexit cannot run when the server is force-killed (taskkill /F,
            # a crash), and its agents then keep running with full tool access
            # and no UI attached. Recording their pids is the only way the next
            # server can find and reap them. A host-kept CLI is the exception:
            # the next server reattaches it, so it is recorded under `host`
            # with what a reattach needs, and never offered to the reaper.
            m["pids"] = [x.pid for x in self.procs
                         if x.poll() is None and not A._is_keeper(x)]
            p = self.proc
            if A._is_keeper(p) and p.poll() is None:
                m["host"] = self._host_record(p)
            atomic.write_text(self.meta, json.dumps(m, default=str))   # never torn: readers and restore() see old or new
            if not self.ghost and (m["project"] not in ("", "workspace") or m["cwd_dir"]):
                sig = (m["project"], m["cwd_dir"])
                if getattr(self, "_auto_tagged_sig", None) != sig:
                    self._auto_tagged_sig = sig
                    try:
                        import guest_classify
                        guest_classify.auto_tag_pane(
                            self.key, project=m["project"], cwd=m["cwd_dir"],
                            title=m.get("title") or "", meta=m, state_dir=self.meta.parent,
                        )
                    except Exception:        # noqa: BLE001 - classification never breaks meta save
                        pass
        except OSError:
            pass                             # this save is lost; the next one tries again

    def _host_record(self, p):
        """What a reattach to host-kept `p` needs from the sidecar. Provider
        sessions add their own turn state (openai_session)."""
        return {"hid": p.hid, "pid": p.pid, "cli_pid": p.cli_pid,
                "proc_cost": self._proc_cost,
                "proc_results": self._proc_results,
                "pending": [[t, ss] for t, ss in list(self.pending)]}

    def restore(self):
        """Refill the ring and the session identity from disk."""
        if self.total:
            return
        got = False
        meta = {}
        if self.meta and self.meta.exists():
            try:
                m = json.loads(self.meta.read_text(encoding="utf-8"))
                for k in self._META:
                    if k in m and m[k] is not None:
                        setattr(self, k, m[k])
                got = True
                meta = m
                A.reap_stale(m.get("pids") or [])
            except (OSError, ValueError):
                pass
        # Preserve Delegation ON for legacy front panes (no explicit saved delegation flag) that own open workers.
        if not self.delegation and not self.ghost:
            try:
                from .. import delegation as _del
                if "delegation" not in meta and not _del.is_worker(self.key) and _del.has_open_children(self.key):
                    self.delegation = True
            except Exception:                         # noqa: BLE001
                pass
        # A CLI that outlived the last server under its host (keeper.py).
        # agy too (gemini_session overrides _reattach); Codex restores itself.
        host = (A._keeper_find(self.key)
                if providers.get_adapter(self.provider).caps.supports_keeper and A._keeper_on() else None)
        if host and (meta.get("host") or {}).get("hid") != host.get("hid"):
            # Not this conversation's CLI: the pane was closed or replaced
            # (its sidecar went with it) and the host is on its way out. The
            # next spawn for this key stops it if it is not.
            host = None
        lines = []
        if self.log and self.log.exists():
            try:
                lines = self.log.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
        if not lines and not host:
            return
        # The newest event this host's frames produced is the last frame
        # known to be applied; replay starts after it.
        since = A._keeper_since(lines, host.get("hid")) if host else 0
        for ln in lines[-A.RESTORE:]:
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            # Never replay a previous restore notice. Older builds persisted
            # them, so a session restored ten times grew ten identical lines;
            # they are dropped by kind AND by their legacy text. A non-object
            # line ("3", "null") is no event: its .get ended the whole restore.
            if not isinstance(ev, dict) or ev.get("ephemeral") or ev.get("kind") == "restored":
                continue
            if ev.get("kind") == "notice" and str(ev.get("text", "")).startswith(
                    "transcript restored from disk"):
                continue
            ev = prompt_from.restored(self, ev) if ev.get("kind") in ("user", "notice") else ev
            ev["i"] = self.total
            self.total += 1
            self.events.append(ev)
        # A turn that was in flight when the server went away leaves a `user`
        # event with nothing after it. That is EXACTLY what the user saw: the
        # workbench restarted mid-turn, the claude child was killed with it, and
        # the pane came back showing the question, no answer, turns 0 and no
        # explanation. Say so, and give the text back.
        if not self.title:
            for ev in self.events:
                if ev.get("kind") == "user" and ev.get("text"):
                    self.title = A._title(str(ev["text"]))
                    break
        # With the CLI still alive under its host there is no dangling turn:
        # it is running. Everything below is for a CLI the restart did kill
        # (a direct-spawn fallback, a keeper turned off, a host that died).
        if host and self._reattach(host, since, meta):
            return
        dangling = None
        for ev in reversed(self.events):
            k = ev.get("kind")
            if k in ("result", "stopped", "error", "permission"):
                break
            if k == "user":
                dangling = (ev.get("shown") or ev.get("text") or "") if not ev.get("unseen") else ""   # a wake never goes back in his composer
                break
        if self._lost_queue(meta, dangling):
            pass
        elif dangling:
            self._put({"kind": "error", "ephemeral": True,
                       "unsent": dangling[:A.MAX_TEXT],
                       "text": "the last message was never answered — the "
                               "workbench restarted while it was running, which "
                               "kills the agent process. It is back in the "
                               "composer; send it again."}, persist=False)

        if self.total:
            # `persist=False`: this is a note about THIS mount, not part of the
            # conversation. Writing it would make the next restore replay it.
            if self.ghost:
                from .. import ghost
                self._put({"kind": "restored", "ephemeral": True, "text": ghost.LOST}, persist=False)
                return
            self._put({"kind": "restored", "ephemeral": True, "text":
                       "transcript restored from disk. " +
                       (f"The next turn resumes this conversation ({self.sid[:8]}), so "
                        "the model still has it."
                        if got else
                        "No session id was saved, so the next turn starts a NEW "
                        "conversation — the text above is history only.")},
                      persist=False)

    def _lost_queue(self, meta, running=None):
        """Messages still queued when the server went away live in the sidecar's host record alone. Their host is gone (a
        reboot, an OOM kill): say so once and give his words back, with the turn that was `running`. False: none waited."""
        queued = (meta.get("host") or {}).get("pending") or []
        if not queued:
            return False
        with self.life:
            self.current = running or None
            self.pending.extend((str(t), list(ss or [])) for t, ss in queued)
            self.lose("the workbench restarted and the agent process did not survive it")
        self.save_meta()                  # the record goes with it: said in the log, not again at the next restore
        return True

    _MIDTURN = ("text", "tool", "thinking", "result")

    def tail(self, since):
        if not self._rows_sealed:
            prompt_from.seal_ledger_rows(self)
        self._replies_ready()
        with self.lock:
            base = self.total - len(self.events)
            start = max(int(since), base)
            return [e for e in self.events if e["i"] >= start], self.total, base

    def cold_tail(self, replay=None, limit=None):
        """Cold-mount slice: last `replay` events, walking back inside the ring to the enclosing
        turn opener when the cut splits a turn (bounded by `limit`)."""
        if not self._rows_sealed:
            prompt_from.seal_ledger_rows(self)
        self._replies_ready()
        replay = A.REPLAY if replay is None else replay
        limit = A.RESTORE if limit is None else limit
        with self.lock:
            evs = list(self.events)
            base = self.total - len(evs)
            start = max(self.total - replay, base)
            idx = next((j for j, e in enumerate(evs) if e.get("i", base + j) >= start), len(evs))
            if 0 < idx < len(evs):
                mid = False
                for e in evs[idx:]:
                    if e.get("parent"):
                        continue
                    k = e.get("kind")
                    if k == "user" or (k == "notice" and e.get("completion_id")):
                        break
                    if k in self._MIDTURN:
                        mid = True
                        break
                if mid:
                    floor = max(0, len(evs) - limit)
                    for j in range(idx - 1, floor - 1, -1):
                        e = evs[j]
                        if e.get("parent"):
                            continue
                        k = e.get("kind")
                        if k == "user" or (k == "notice" and e.get("completion_id")):
                            idx = j
                            break
                        if k == "result":
                            break
            return evs[idx:], self.total, base

    def _current_tool_name(self):
        names = getattr(self, "_active_tool_names", None) or {}
        for tid in list(self._active_tools):   # a copy: the reader thread adds and drops ids while a stream poll reads
            nm = names.get(tid)
            if nm:
                return nm
        return ""

    def activity(self):
        """Server-computed live phase for UI/mobile status indicators across all providers."""
        if self.interrupting:
            phase, tool = "stopping", ""
        elif self.perms:
            first = next(iter(self.perms.values()), {})
            phase = "waiting"
            tool = str(first.get("tool") or "")[:40] if isinstance(first, dict) else ""
        elif self.starting:
            phase, tool = "starting", ""
        elif not self.busy:
            phase, tool = "idle", ""
        elif replyline.shown(self.live.get("") or ""):
            phase, tool = "writing", ""
        elif self._active_tools and (not providers.get_adapter(self.provider).caps.requires_tool_name_for_phase or self._current_tool_name()):
            phase, tool = "tool", self._current_tool_name()
        else:
            phase, tool = "thinking", ""
        key = (phase, tool)
        prev = getattr(self, "_act_key", ("idle", ""))
        since = getattr(self, "_act_since", 0.0)
        if key != prev or (phase != "idle" and not since):
            if phase == "idle":
                since = 0
            elif prev[0] == "idle" and self.started_turn:
                since = round(self.started_turn, 1)
            else:
                since = round(time.time(), 1)
            self._act_key = key
            self._act_since = since
        return {"phase": phase, "tool": tool, "since": since}

    def snapshot(self):
        # bind once: self.proc can be swapped out by another thread between a
        # truth test and a method call
        p = self.proc
        alive = bool(p and p.poll() is None)
        now = time.time()
        views = sum(1 for t in list(self.viewers.values()) if now - t < 9)
        from . import compact as C
        orch = self._orchestrates()
        # model-specific default (panes/_agent/compact.py); local and Codex panes show none unless set explicitly
        d_ac = C.default_for(self.model, self.provider, session=self)
        compact = self.autocompact or (str(d_ac) if d_ac and providers.get_adapter(self.provider).caps.supports_default_autocompact and not localclaude.is_local(self.model) else "")
        sp = C.spec(self)
        project_tag = ""
        try:
            import guests as _G
            project_tag = str((_G.load().get("pane_tags") or {}).get(self.key) or "")
        except Exception:                                              # noqa: BLE001
            project_tag = ""
        return {
            "views": max(1, views), "retired": self.retired,
            "key": self.key, "project": self.pid, "project_tag": project_tag, "cwd": str(self.cwd), "provider": self.provider,
            "hibernated": self.hibernated, "ghost": self.ghost, "where": self.where,
            "memory_wait": self._memory_wait,     # a worker's message waits for memory (panes/memqueue.py)
            # the last exit nobody asked for, until the next start (deaths.py)
            "death": self.death,
            # agent host: survives a server restart. `error` = the last spawn
            # had to go direct, and a restart will end that process.
            "keeper": {"on": A._is_keeper(p) and alive,
                       "host_pid": p.pid if A._is_keeper(p) else None,
                       "cli_pid": getattr(p, "cli_pid", None) if A._is_keeper(p) else None,
                       "error": getattr(self, "keeper_error", None)},
            "session_id": self.sid, "conversation_id": self.conversation_id,
            "name": self.name, "peer": self.peer, "title": self._head_title(),
            "gen": self.gen,
            "alive": alive, "running": self.busy, "n": self.total,
            "starting": self.starting, "interrupting": self.interrupting,
            "stop": dict(self.stop) if self.stop else None,
            "subagents": self._subagents(),
            "queued": len(self.pending),
            "deliver_now": bool(self._deliver_now),   # a stop is under way to send the queue

            # the texts too, so the composer can show what is waiting and
            # the user can see their own words are not lost
            "pending": [{"text": replyline.take_his(t)[1][:160], **({"unseen": True} if prompt_from.waiting_unseen(self, t) else {}),
                         "shots": sum(not s.get("reader_page") for s in ss),
                         "reader_image": any(s.get("reader_page") for s in ss)}
                        for t, ss in list(self.pending)[:A.MAX_QUEUE]],
            "ready": self.ready.is_set(),
            "mode": self.mode, "model": self.model, "effort": self.effort,
            "effort_default": A._effort_default(),
            "thinking": self.thinking, "artifacts": self.artifacts,
            "delegation": self.delegation, "orchestrates": orch, "missed": self._missed_view(orch),
            "loop": self._loop_view(),
            "bridge": self.bridge, "board": self.board,
            "preferences": dict(self.preferences),
            "live_model": self.live_model, "budget": self.budget,
            "autocompact": compact,
            "autocompact_effective": C.effective(self, sp),
            "compact": sp,                   # the slider's range for this model, or why it is off
            "allowed": self.allowed, "disallowed": self.deny(),
            "tool_set": self.tool_set,
            "add_dirs": self.add_dirs, "restart_why": sorted(set(self.restart_why)),
            "asks": self.mode not in A.SILENT_MODES,
            "turns": self.turns, "cost": round(self.cost, 6), "tok": dict(self.tok),
            "heed": self.heed, "asked": self.asked, "needed": self.needed, "quiet": self.quiet,
            "on_air": onair.streaming(),     # The owner live on Discord: no reply chime (status.js, 24-11)
            "dur_ms": self.dur_ms, "ctx_used": self.ctx_used,
            "ctx_est": bool(self.ctx_est),
            "cache_at": self.cache_at, "cache_ttl": self.cache_ttl,
            "ctx_window": self.window(), "rate_limit": self.rate_limit,
            "limit": self.limit, "resume_at": A._resume_at.get(self.key), "resume_watch_supported": True,
            "n_tools": len(self.tools),
            # ids only: the card itself was already delivered as an event, and
            # a pending permission's input can be kilobytes
            # list() copies in one step: the reader adds and pops these keys (each block's start and stop) while a
            # stream poll, which holds no lock, walks them ("dictionary changed size during iteration")
            "perms": [{"id": p["id"], "tool": p["tool"]}
                      for p in list(self.perms.values())],
            "live": {k: v[-4000:] for k, v in ((k, replyline.shown(v) if not k else v) for k, v in list(self.live.items())) if v},
            "live_think": {k: v[-2000:] for k, v in list(self.live_think.items()) if v},
            "elapsed": round(time.time() - self.started_turn, 1)
                       if (self.busy and self.started_turn) else None,
            "activity": self.activity(),
            "created": self.created,
            "account": self.caps.get("account") or A._CAPS.get("account") or {},
        }

    def window(self):
        """The context window to show: measured if we have it, otherwise the
        one this model is known to have. Never the bare 200k default."""
        if localclaude.is_local(self.model):     # the CLI would say 200k for a model it does not know
            from . import compact
            return compact.local_window(self)
        if self.ctx_meas:
            return self.ctx_window
        return A._window_for(A._models_out(self.caps.get("models") or A._CAPS.get("models")),
                           self.model) or self.ctx_window

    def deny(self):
        """The --disallowedTools list a spawn passes. A session that set none
        gets the default, minus what an explicit --tools set already leaves
        out (a Discuss talk seat), so no new flag rides there. A surface pane
        also leaves out the tools only a worker uses (surface_cut)."""
        if self.disallowed:
            return list(self.disallowed)
        base = [t for t in A.DISALLOWED_DEFAULT
                if self.tool_set is None or t in self.tool_set]
        try:
            from .. import delegation
            if delegation.is_worker(self.key) and "Agent" not in base:
                base.append("Agent")
        except Exception:
            pass
        return base + [t for t in getattr(self, "surface_cut", ()) if t not in base]

    def catalogue(self):
        """The heavy, slow-changing lists. /state only, never the poll."""
        return {"tools": self.tools[:200],
                "models": A._models_out(self.caps.get("models") or A._CAPS.get("models")),
                "agents": self.caps.get("agents") or A._CAPS.get("agents") or []}

    COMPACT_HEAD = "This session is being continued from a previous conversation"

    def prune(self, rows):
        """Drop chosen units and continue in a forked session.

        The CLI's transcript is forked to a new id with those rows removed (the
        original is never written), then our own view is filtered by exactly the
        set the writer reports back, so screen and file cannot drift. No process
        is started: the next turn resumes the fork.
        """
        with self.life:
            if self.ghost:
                raise RuntimeError("a ghost chat keeps no transcript to prune")
            if self.busy:
                raise RuntimeError("a turn is running — stop it before pruning")
            old_sid = self.sid
            new_sid, st = A.fork_transcript(self.cwd, old_sid, rows)
            gone = set(st["removed"])
            with self.lock:
                kept = [e for e in self.events if not (e.get("row") in gone)]
                self.events.clear()
                self.total = 0
                for e in kept:
                    e["i"] = self.total
                    self.total += 1
                    self.events.append(e)
            self.sid = new_sid
            self.gen += 1
            # the header is named after the first prompt; if that prompt is what
            # was just removed, the name has to follow it out
            self.title = ""
            for e in self.events:
                if e.get("kind") == "user" and e.get("text"):
                    self.title = A._title(str(e["text"]))
                    break
            self.kill()                # the old process holds the old session
            self._rewrite_log()
            self._put({"kind": "notice", "text":
                       f"removed {st['dropped']} transcript entr"
                       f"{'y' if st['dropped'] == 1 else 'ies'} and forked to "
                       f"session {new_sid[:8]}. The next turn continues from the "
                       f"smaller context; the original session {old_sid[:8]} is "
                       "untouched and still resumable."})
            self.save_meta()
            return st

    def _rewrite_log(self):
        """Re-point our own transcript log at the pruned ring, atomically."""
        if not self.log:
            return
        tmp = self.log.with_suffix(".jsonl.part")
        try:
            with open(tmp, "w", encoding="utf-8", newline="") as f:
                with self.lock:
                    for e in self.events:
                        f.write(json.dumps(core.clean(e), default=str) + A.LF)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.log)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
