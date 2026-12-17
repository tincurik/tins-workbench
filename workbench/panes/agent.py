"""Talk to a headless Claude Code agent running inside the current project.

PERMISSIONS. The user chose `bypassPermissions` as the default mode for this
pane, deliberately. A session therefore runs as the user, in the project
directory, with nothing to stop it. That is only defensible because server.py
binds 127.0.0.1 — the agent's blast radius is the blast radius of the user's
own terminal. Nothing here may ever widen the bind, and no route takes a
hostname or a URL.

Localhost is not, by itself, enough. A browser will let ANY page the user is
visiting POST cross-origin to 127.0.0.1:8380, and a JSON body with a simple
content type is not preflighted — so a drive-by page could start a turn. With
permissions bypassed that is remote code execution. Every mutating route here
therefore demands `token`, minted at import and handed out only by
/api/agent/state. A cross-origin script can issue that GET but CORS stops it
reading the reply, so the token cannot leak to another origin. Reads are open;
they execute nothing and a cross-origin caller cannot see their bodies either.

TRANSPORT. One long-lived process per session:

    claude -p --input-format stream-json --output-format stream-json --verbose

which is a real bidirectional session: many turns over one stdin/stdout, and a
control channel alongside the conversation. Verified against CLI 2.1.220 —

  · a turn is `{"type":"user","message":{...},"session_id":...}` on stdin;
  · `{"type":"control_request","request":{"subtype":"interrupt"}}` stops the
    current turn and LEAVES THE SESSION USABLE (the next turn just works);
  · `set_model` and `set_permission_mode` take effect mid-session;
  · with `--permission-prompt-tool stdio` a gated tool arrives as a
    `can_use_tool` control_request and is answered with allow/deny — that is
    how the browser gets a real permission prompt;
  · there is NO `set_effort`, and no control request for tools or directories,
    so those restart the process with `--resume` and are shown as such.

The prompt never goes on argv. claude is a .CMD shim on Windows and a batch
parameter cannot carry newlines — argv would silently mangle every multi-line
prompt, which is most of them.
"""
import sys
from pathlib import Path

# Some tools import this file directly after putting panes/ on sys.path.
# Give the implementation modules the same facade in that entry mode.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "panes"
    import panes
    # A sys.modules alias alone does not bind the parent for `import panes.agent`.
    panes.agent = sys.modules.setdefault("panes.agent", sys.modules[__name__])
elif __name__ == "panes.agent":
    sys.modules.setdefault("agent", sys.modules[__name__])

import atexit
import base64
import binascii
import difflib
import itertools
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque

import core
from jsonindex import JsonIndex
from ._live import keep, once
from . import delegation  # noqa: F401  loaded first: its _LOADED stamp must predate every session

# This pane holds LIVE state — `_SESSIONS` below is the registry of every
# running claude process. A hot reload re-executes this file in place, so
# every such table goes through keep(): the reload sees the same objects and
# the running conversations stay attached (panes/_live.py).

PANE = {"id": "agent", "title": "Agent", "order": 10, "scope": "project",
        "hint": "Run an agent in this project"}

MAX_EVENTS = 6000        # ring per session; older output is dropped, not kept
MAX_TEXT = 24000         # per assistant text block
_TRUNC_SEP = "\n...[truncated]...\n"


def clip_text(text, limit=MAX_TEXT):
    """Clip a long text block keeping head + tail so trailing [done] ticks and Verdict lines survive."""
    text = str(text or "")
    if len(text) <= limit:
        return text
    if limit <= len(_TRUNC_SEP):
        return text[:limit]
    tail = min(7500, (limit - len(_TRUNC_SEP)) // 3)
    head = limit - len(_TRUNC_SEP) - tail
    return text[:head] + _TRUNC_SEP + (text[-tail:] if tail else "")
REPLAY = 100             # events a cold mount draws; older ones come with Load earlier
RESTORE = 400            # events a restart or resume reads back into the ring (resume rewrites the log from it)
IDLE_REAP = int(os.environ.get("WB_AGENT_IDLE_REAP") or 45 * 60)
                         # a session nobody has polled for this long is closed
# A conversation nobody has TALKED to for this long loses its process — the
# transcript, the settings and the claude session id all stay, so the next
# message resumes it. An idle CLI child costs 150-280 MB of RSS each and the
# prompt cache it was holding warm has long expired by then anyway.
HIBERNATE = int(os.environ.get("WB_AGENT_HIBERNATE") or 15 * 60)
# A finished delegated worker (not kept, not busy, no pending perms) gives its
# CLI process back aggressively so zero idle workers sit burning RAM.
WORKER_HIBERNATE = int(os.environ.get("WB_WORKER_HIBERNATE") or 45)
# Fallback cloud auto-compact default (300k); per-model defaults live in panes/_agent/compact.py
# (16-12: Gemini 4 Neon 200k, Claude Opus 5.5 300k). WB_AGENT_AUTOCOMPACT overrides all models.
AUTOCOMPACT = os.environ.get("WB_AGENT_AUTOCOMPACT") or "300000"
MAX_QUEUE = 200          # queued prompts; only a guard against a runaway script (no limit for people)
START_TIMEOUT = 90       # seconds to wait for the CLI's first init event
LF = chr(10)             # written explicitly; no escape to lose
STOP_GRACE = 20          # seconds an interrupted turn gets to report back

# Standalone: the first mode is the default, host.config.json agent.default_mode (acceptEdits unless set). The rest are
# the CLI's own choices, verified against `claude --help` for 2.1.220.
MODES = ("bypassPermissions", "acceptEdits", "auto", "manual", "dontAsk", "plan")


def _wb_default_mode():
    """Standalone: the permission mode new panes and workers start in (host.config.json agent.default_mode)."""
    try:
        import host_config
        return host_config.agent_default_mode()
    except Exception:  # noqa: BLE001
        return "acceptEdits"

MODES = (_wb_default_mode(),) + tuple(m for m in MODES if m != _wb_default_mode())
# "ultracode" is not a CLI effort level: it is the settings key `ultracode`
# (xhigh effort + standing workflow orchestration, this session only). The
# pane shows it as the last stop of the effort slider, like VS Code CC does
# (2026-09-01); the spawn turns it into --effort xhigh + --settings.
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultracode")
# The picker is the workbench's, not the CLI's: workbench/models.allow.json
# lists every model a picker may offer (catalogue._allowed), so a CLI update
# cannot bring Sonnet, Haiku or an older Opus back. Since 2026-09-26 the user
# wants Opus 5.5 as the only Opus in a pane; cells still holding 4.8 are
# remapped below. Dispatch is NOT affected: its builder seat is pinned in
# workbench/dispatch_seats.py, on its own runner.
OPUS_48 = "claude-opus-4-8[1m]"
# Opus 5.5 shipped 2026-09-22 but this account's CLI catalogue still resolves
# the `opus` alias to claude-opus-5[1m], so a pane asking for "Opus" silently
# got the older model. `--model claude-opus-5-5[1m]` is accepted (verified
# 2026-09-26), the same trick 4.8 relied on, so every Opus a pane can name is
# remapped at spawn (OPUS_ALIASES) and the catalogue entry relabelled to match.
OPUS_55 = "claude-opus-5-5[1m]"
# "default" is in here too: the CLI resolves it to Opus 5 as well, so a cell
# left on the default entry would quietly keep running the older model. OPUS_48
# is here so the cells already saved on 4.8 come back as 5.5.
OPUS_ALIASES = ("default", "opus", "opus[1m]", OPUS_48)


# Fallback only. The real list comes from the CLI's `initialize` reply, which
# knows which models this account actually has and which support effort.
MODELS = ("default", "opus", "fable")

# Modes that never ask. Used only to label the UI honestly, never to decide
# anything: the CLI is the authority on whether a tool is gated.
SILENT_MODES = {"bypassPermissions", "dontAsk"}

# Denied to every Claude session the Workbench starts unless the caller passes
# its own list (Session.deny). "I cant answer userquestions
# note down so claude models dont ask them any more in that format" — the
# boxed picker cannot be answered from the pane or the phone.
DISALLOWED_DEFAULT = ("AskUserQuestion", "Task")   # v3 Wave 1 (08-12): bounded read-only Agent allowed for front panes; workers still block Agent in session.deny()

# The model catalogue, the agent list and the account are per-ACCOUNT, not per
# session, so the first session to complete the initialize handshake fills these
# in for every session after it. Otherwise a brand-new session would show bare
# model aliases until its first turn spawned a process.
_CAPS = keep(globals(), "_CAPS", dict)
# The catalogue survives a server restart on disk, so the first pane after a
# restart has the model list before any session has done the handshake.
_CAPS_FILE = Path.home() / ".claude" / "workbench-agent" / "caps.json"
def _load_caps_file():
    try:
        _CAPS.update({k: v for k, v in json.loads(_CAPS_FILE.read_text(encoding="utf-8")).items()
                      if k in ("models", "agents", "account") and v})
    except (OSError, ValueError, AttributeError):
        pass
_load_caps_file()

# stable across a reload: every open pane holds it
TOKEN = keep(globals(), "TOKEN", lambda: secrets.token_urlsafe(24))
STATE_DIR = Path(core.HOST["paths"]["agent_state"]) if core.HOST["paths"]["agent_state"] else Path.home() / ".claude" / "workbench-agent"

# ── pasted images ─────────────────────────────────────────────────────────
# Everything about storing a pasted screenshot lives in panes/agentshots.py
# now (2026-09-09, seam 3): the directory, the media-type table, the name this
# module mints, the size ceilings, and the three functions. These are the names
# the session class and the routes below still call by hand. The two import
# forms are for the two ways this file runs: as `panes.agent` under the server,
# and as a bare script from the command line.
_SHOT_NAMES = ("MAX_SHOTS", "MAX_SHOT_BYTES", "MAX_SHOT_TOTAL", "SHOT_DIR",
               "SHOT_KEEP_DAYS", "SHOT_TYPES", "_SHOT_NAME", "_prune_shots",
               "_shot_blocks", "_store_shots")
try:
    from panes import agentshots as _shots          # noqa: E402
except ImportError:                                 # noqa: E402
    import agentshots as _shots                     # noqa: E402
globals().update({n: getattr(_shots, n) for n in _SHOT_NAMES})
# Continue-on-limit-reset (2026-09-14): detection, the reset time and the armed
# registry live in panes/agentresume.py; the session only reports turns to it.
try:
    from panes import agentresume as _resume_at     # noqa: E402
except ImportError:                                 # noqa: E402
    import agentresume as _resume_at                # noqa: E402

# A turn the API turned away for a moment (Cloudflare 403, 429, 5xx, a dropped connection) is sent again after a back-off:
# panes/apiretry.py; the session reports to it (_agent/session.py _api_hiccup).
try:
    from panes import apiretry as _apiretry          # noqa: E402
except ImportError:                                  # noqa: E402
    import apiretry as _apiretry                     # noqa: E402

# ── remote mode can switch this pane off ──────────────────────────────────
# server.py refuses every route here when it is serving the network without
# --remote-agent, because this pane — alone among the panes — spawns `claude`
# with permissions bypassed: a leaked remote secret would be arbitrary code
# execution, not a data read. That refusal is the lock. This flag is how the
# PANE learns to say why, so the UI shows a sentence instead of a console
# whose every button 403s. Set once at startup by server.main(); never
# per-request, and there is no route that clears it.
DISABLED = keep(globals(), "DISABLED", str)


def disable(reason):
    global DISABLED
    DISABLED = reason

CANDIDATES = (
    str(Path.home() / "AppData/Roaming/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe"),
    str(Path.home() / "AppData/Roaming/npm/claude.CMD"),
    str(Path.home() / "AppData/Roaming/npm/claude.cmd"),
    str(Path.home() / ".local/bin/claude"),
    "/usr/local/bin/claude",
)
_CLI = {"path": None, "checked": 0.0, "tried": []}
_CLI_RETRY = 3.0          # seconds a miss is allowed to stand (npm swap window)


# ── every child process we ever start ─────────────────────────────────
# A session that overwrites self.proc without killing the old one leaves an
# agent running with full tool access and no way to stop it from the UI. So the
# authority on "what is running" is this registry, not any one attribute: kill
# goes through it, and so does shutdown. Nothing we spawn is untracked.
_PROCS = keep(globals(), "_PROCS", dict)     # pid -> (Popen or agenthost.Proxy, session key)
_PLOCK = keep(globals(), "_PLOCK", threading.Lock)
# Set by _shutdown: keeper sockets are being closed on purpose, so a reader
# that sees its socket drop leaves the session for the next server.
_DETACHED_ALL = keep(globals(), "_DETACHED_ALL", lambda: [False])
_HOSTS_BACK = keep(globals(), "_HOSTS_BACK", threading.Event)      # reattach_hosts is done: the mail loop may look for its panes


_PTABLE = {"at": 0.0, "rows": []}
_PTABLE_TTL = 3.0


# A CLI hosting a session, and nothing else. Both halves of this matter:
#
#   the image name — `claude` is launched through a cmd.exe shim on Windows, so
#   the pair (cmd.exe, claude.exe) is what a running session looks like;
#
#   `--resume <sid>` rather than the bare id — an id that merely APPEARS in a
#   command line proves nothing. Every shell this agent opens carries its own
#   session id in its arguments, so a substring test matched five innocent
#   bash.exe processes on the first run of this code, one of them the shell
#   doing the matching. Killing those would have taken out the tool call that
#   asked the question.
_CLI_NAMES = {"claude.exe", "claude", "cmd.exe", "node.exe"}


# The CLI keeps its own single-writer registry at ~/.claude/sessions/<pid>.json
# — {"pid", "sessionId", "procStart", ...} — and refuses to start on a session
# another live process holds: "Error: Session ID <id> is already in use." That
# is a better guarantee than anything here, and it is why the duplicate this
# pane was accused of producing would in fact have been a refusal.
#
# But a process killed with taskkill /F never cleans its entry up, and then the
# next resume loses the race to its own ghost. Measured on 2026-09-06 during the
# restart that landed this very change: handover killed the CLI at 07:19:03, the
# server resumed the session at 07:19:09 and got "already in use"; the retry at
# 07:20:10 was allowed. A minute of the user's morning, spent on a lock held by
# nothing.
#
# The rule is not "clean up after the processes I killed" — handover kills them
# itself, so that version cleaned nothing in the case that actually bit. The
# rule is the invariant: AN ENTRY WHOSE PID IS DEAD IS STALE, whoever ended it.
_CLI_SESSIONS = Path.home() / ".claude" / "sessions"

# The stream normaliser lives in its own module now (2026-09-06, the first of
# the six seams). These are the names the session class and the routes still
# call by hand; SUBAGENT_TOOLS keeps its own name here because both sides read
# it. The two import forms are for the two ways this file runs: as `panes.agent`
# under the server, and as a bare script from the command line.
_STREAM_NAMES = ("AGY_CACHE_TTL", "AGY_NEON_TTL", "MAX_DIFF", "MAX_TOOL", "SUBAGENT_TOOLS", "_cache_ttl", "_difflines",
                 "_edit_diff", "_flat", "_one_line", "_pretty", "_summary", "_title",
                 "_usage", "_window_for")
try:
    from panes import agentstream as _stream          # noqa: E402
except ImportError:                                   # noqa: E402
    import agentstream as _stream                     # noqa: E402
globals().update({n: getattr(_stream, n) for n in _STREAM_NAMES})


# ── session registry ──────────────────────────────────────────────────
_SESSIONS = keep(globals(), "_SESSIONS", dict)
_SLOCK = keep(globals(), "_SLOCK", threading.Lock)
# Replacing the session behind a key (new / resume / close) is serialised on
# its own lock so two of them cannot both spawn and leave one process
# unreachable. Lock order is always _SWAP -> _SLOCK and _SWAP -> Session.life;
# nothing ever goes the other way, so there is no cycle to deadlock on.
_SWAP = keep(globals(), "_SWAP", threading.Lock)

# Durable independent-child ownership; observation never creates a session.
_CHILDREN = keep(globals(), "_CHILDREN", lambda: None)
_CHILD_LOCK = keep(globals(), "_CHILD_LOCK", threading.Lock)


REAP_TICK = float(os.environ.get("WB_AGENT_REAP_TICK") or 60)


_SUM_CACHE = {}


# ── stars and deletion in the session picker ────────────────────────────
# Stars are one JSON list of session ids beside the shots; a deleted transcript
# is RENAMED (<id>.jsonl.deleted), never unlinked, so a wrong click costs a
# rename back. Both are for the picker only; the CLI never sees them.
_STARS = STATE_DIR / "stars.json"
_SID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")


_NAMES = STATE_DIR / "names.json"


_NAMED_INDEX = keep(globals(), "_NAMED_INDEX", lambda: JsonIndex(".meta.json", ("sid", "name")))


# Every session id a cell's event log has carried. A cell's sid moves on (/new,
# a fork, a handover), so the sidecar only names the current one; the log keeps
# the rest. The history picker uses it to tell the owner's pane chats from the
# `claude -p` workers that share the directory (history._kind).
_PANE_LOGS = keep(globals(), "_PANE_LOGS", lambda: JsonIndex((".jsonl", ".jsonl.bak"), ("sids",),
                                                             project=lambda p: _log_sids(p)))
_KIND_CACHE = {}


# ── pruning context: fork the transcript, minus what the user dropped ──
# Verified against a real, freshly written transcript rather than assumed:
#   · user / assistant / attachment / system rows carry `uuid` + `parentUuid`
#     and form ONE strict chain (single root, unique ids, no branches);
#   · everything else (queue-operation, ai-title, last-prompt, file-history-*)
#     is sidecar metadata with no place in the chain;
#   · every row but file-history-* carries `sessionId`, and the file is named
#     after it.
# So dropping a row means: remove the line, and re-point whatever pointed at it
# to its own parent. Get that wrong and the CLI resumes into a broken chain.

CHAIN = ("user", "assistant", "attachment", "system")


# ── replaying a resumed transcript ────────────────────────────────────────
# --resume hands the CLI the whole history and replays NOTHING to stdout, so a
# resumed pane held the entire conversation in context and showed an empty
# screen. The user hit this immediately: "transcript isnt loading it came
# completely empty".
#
# The newest page is replayed on resume; older pages load as the user scrolls
# up (/api/agent/replay), read backwards from the file so a 60 MB transcript
# costs one page, not the whole file ("if I'm scrolling up, it
# could, you know, load the rest"). Tool calls come back as the same tool rows
# a live turn draws; a page never splits a call from its result.
REPLAY_ROWS = 120                 # rows on the first page: the pane's own cap
REPLAY_CHARS = 160_000            # and a hard text ceiling on top
REPLAY_PAGE = 120                 # rows per older page, the same
REPLAY_CHUNK = 256 * 1024         # bytes read per step backwards
# transcript path -> offsets of its message lines, for "N earlier messages";
# extended as the file grows, so a page never rescans the whole file
_REPLAY_INDEX = keep(globals(), "_REPLAY_INDEX", dict)


# ── push transport (SSE) ──────────────────────────────────────────────
# The 140ms poll was the whole reason a streamed answer arrived in lurches:
# it quantizes a token stream into snapshots, and re-ships up to 4KB of live
# partial text plus a full snapshot every time. This replaces it with one held
# GET that pushes:
#
#   event: hello   once, on open — the clamped cursor and the write token
#   event: ev      ring events, the instant `_put` appends them (id: = cursor)
#   event: d       APPEND-ONLY live-text deltas: the suffix since the last
#                  push, never the whole partial
#   event: snap    the snapshot, at most every SSE_SNAP seconds and only when
#                  something in it actually moved (or a turn is running, whose
#                  `elapsed` ticks) — so a truly idle stream sends nothing
#   event: hb      15s keepalive. A REAL event, not a `:` comment, because a
#                  comment fires no listener and the client's stall watchdog
#                  would never see it
#   event: bye     we are closing on purpose (evicted, or the session was
#                  replaced under us); the client reconnects or reloads
#
# It is a GET with a one-argument handler, so it is not in GUARDED and needs no
# X-Workbench header — an EventSource cannot set one. That is the same posture
# as /api/agent/poll, and for the same reason: it is read-only. The same frames go
# over a WebSocket when the page asks (_agent/transport.py says why), which checks
# the origin itself: a WebSocket has no same-origin policy.
SSE_MAX = 32             # held streams; the oldest is evicted, not refused. A WebSocket is not one of the browser's six sockets (_agent/transport.py), so more than six panes is normal
SSE_SNAP = 2.0           # seconds — snapshot floor
SSE_HB = 15.0            # seconds — heartbeat
SSE_TICK = 0.5           # condition wait; a notify beats it to the punch
SSE_RETRY_MS = 1000      # what we ask EventSource's own retry to be

_STREAMS = keep(globals(), "_STREAMS", list)
_STREAM_LOCK = keep(globals(), "_STREAM_LOCK", threading.Lock)


_EFF_CACHE = {"mtime": None, "value": "high"}
_USER_SETTINGS = Path.home() / ".claude" / "settings.json"


_READING = Path.home() / ".claude" / "reading-state.json"


# A page already in the conversation does not need saying again. Ten turns
# about one page used to prepend ten copies of it — 8k characters each, for
# nothing (2026-09-02). The full text goes in when the page CHANGES; otherwise
# the turn carries one line naming the page, so the agent still knows the user
# has not moved. Three things force a re-send anyway: a long gap (the page has
# scrolled far up the conversation), a context window that just shrank (a
# compaction dropped it), and a session whose process was replaced with a fresh
# conversation rather than resumed.
BRIDGE_EVERY = 12          # turns before the page is worth repeating in full


_DISPATCH = core.WS / "registry" / "dispatch"


_DISPATCH_HOW = ("Control it with `python workbench/dispatch/orchestrator.py status|pause [--now]|resume <state>` "
                 "and answer a question with `... answer <state> <task> \"<answer>\"`; the runner sends this pane a "
                 "[Dispatch] message on every hold, pause, question, failure and completion "
                 "(.claude/skills/dispatch-workflow/SKILL.md).")


_BOARD_HOW = ("Use workbench/panes/board.py with the available Python runtime: "
              "`page <slug> | md --file <session-markdown-path> [--item <id>] | "
              "figure <rel> | html <rel> | clear` (STUDY.md §5). "
              "For formulas, write the Markdown file first; do not pass LaTeX through shell quoting.")


_KEEP = ("mode", "model", "effort", "thinking", "artifacts", "allowed", "disallowed", "add_dirs", "budget",
         "autocompact")       # not "delegation": every new or resumed chat starts with it off (27-10)


# Implementations read shared settings/registries through this facade. This
# preserves legacy assignments such as agent.STATE_DIR and patch.object(agent, ...).
from ._agent.catalogue import (
    _models_out,
    _allow,
    _allowed,
    _retired,
    _model_allowed,
    _offered,
    _models_hidden,
    _provider_past,
    _past_payload,
    _catalogue,
    _effort_default,
)
from ._agent.processes import (
    _register,
    _kill_tree,
    kill_all,
    proc_table,
    procs_for_sid,
    reap_stale,
    _kill_pid,
    sid_holders,
    live_sid_holders,
    _drop_cli_locks,
    live_procs,
    find_cli,
)
from ._agent.registry import (
    _swap,
    _reap,
    _shutdown,
    _default_provider,
    _get,
)
from ._agent.keeper import (
    _keeper_on,
    _is_keeper,
    _keeper_launch,
    _keeper_spawn,
    _keeper_find,
    _keeper_attach,
    _keeper_since,
    _keeper_dangling,
    _keeper_reconnect,
    reattach_hosts,
)
from ._agent.history import (
    _proj_dirs,
    _tail_title,
    _describe,
    _stars,
    _save_stars,
    _name_raw,
    _name_store,
    _remember_name,
    _stamp_title,
    _apply_name,
    _named,
    _past_title,
    _log_sids,
    _pane_sids,
    _opening,
    _kind,
    _candidates,
    _row,
    search as _search_past,
    _past,
    _blocks,
    _pair_map,
    _expand,
    transcript_path,
    _lines_back,
    _when,
    _shot_files,
    _shot_of,
    _line_events,
    replay_page,
    _is_message,
    _earlier,
    _row_offset,
    replay_transcript,
    fork_transcript,
)
from ._agent.transport import (
    _stream_keep,
    _stream_drop,
    _Stream,
    _MuxStream,
)
from ._agent.routes import (
    _ws_mux, _checkpoints, _checkpoint_diff,
    _chats,
    _peek,
    _pid,
    _key,
    _forbid,
    PANE_CHECK,
    _authed,
    _state,
    _live_list,
    _see,
    _bridge,
    _live,
    _poll,
    _stream,
    _send,
    _shot,
    _interrupt,
    _deliver,
    _permission,
    _settings,
    _cmdmenu,
    _new,
    _provider_of,
    _resume,
    _find,
    _replay,
    _revive,
    _close,
    _star,
    _missed_clear,
    _forget,
    _touch,
    _prune,
    _meter_reset,
    _continue_at,
    _fire_resume,
    _fire_apiretry,
    _api_alert,
    _settle_resume,
)
from ._agent.handoff import _handoff
from ._agent.context import (
    _bridge_state,
    _bridge_block,
    _bridge_note,
    _dispatch_batches,
    _dispatch_block,
    _dispatch_note,
    _board_state,
    _board_block,
    _board_note,
    _knowledge_cards,
)
from ._agent.children import (
    _children,
    _child_read,
    _child_tick,
    _watch_children,
    _child_blocked,
    _child_list,
    _child_register,
    _child_watch,
    _child_keep,
    _child_reparent,
    _child_cancel,
)
from ._agent.session import (
    Session,
)
from ._agent import session as _session_mod

# The "Maybe already in the files" chip (askcheck.py) was removed 2026-10-06: the owner, it "requires more of
# my oversight and mental load". A server that loaded it drops its listener here on reload.
_session_mod.LISTENERS.pop("askcheck", None)

# Once per process, not per reload. Each loop looks its work up on every pass
# (`_reap_pass`, `_child_tick`, `tick`), so reloaded code is what runs next.
once(globals(), "_REAPING", lambda: threading.Thread(target=_reap, daemon=True, name="agent-reap").start())


def _anthropic_active():
    try:
        from . import provider_status as _ps
        return (_ps.snapshot().get("providers") or {}).get("anthropic", {}).get("status") in ("active", "stale")
    except Exception:
        return False


def _server_loops():
    # Only the workbench server fires armed continues. A probe or tool that
    # imports this module must not send turns from its own short-lived process.
    try:
        import sys as _sys
        _main = Path(getattr(_sys.modules.get("__main__"), "__file__", "") or "")
        if _main.name == "server.py" and _main.resolve().parent == Path(__file__).resolve().parent.parent:
            # a lambda, so a continue fires through the reloaded _fire_resume
            _resume_at.start(lambda k, e: _fire_resume(k, e))
            _apiretry.start(lambda k, e: _fire_apiretry(k, e), lambda k, e: _api_alert(_SESSIONS.get(k) or k, e))
            from . import completion_outbox
            completion_outbox.start(after=_HOSTS_BACK)
            threading.Thread(target=_watch_children, daemon=True).start()
        # Claude-era precold loop: opt-in (WB_PRECOLD=1) or only when Anthropic is active.
        if os.environ.get("WB_PRECOLD") == "1" or (_main.name == "server.py" and _anthropic_active()):
            from ._agent import precold as _precold
            threading.Thread(target=_precold.loop, daemon=True, name="agent-precold").start()
    except Exception:
        pass


once(globals(), "_LOOPS", _server_loops)


def _prelimit_loop():
    # Claude-era prelimit loop: opt-in (WB_PRELIMIT=1) or only when Anthropic is active.
    try:
        import sys as _sys
        _main = Path(getattr(_sys.modules.get("__main__"), "__file__", "") or "")
        if os.environ.get("WB_PRELIMIT") == "1" or (
                _main.name == "server.py" and _main.resolve().parent == Path(__file__).resolve().parent.parent
                and _anthropic_active()):
            from ._agent import prelimit as _prelimit
            threading.Thread(target=_prelimit.loop, daemon=True, name="agent-prelimit").start()
    except Exception:
        pass


once(globals(), "_PRELIMIT", _prelimit_loop)


def _memqueue_loop():
    # Drains delegate.py wait="memory" items once RAM room returns (disabled only via WB_MEMQUEUE=0).
    try:
        import sys as _sys
        _main = Path(getattr(_sys.modules.get("__main__"), "__file__", "") or "")
        if os.environ.get("WB_MEMQUEUE", "1") != "0" and _main.name == "server.py" and _main.resolve().parent == Path(__file__).resolve().parent.parent:
            from . import memqueue as _memqueue
            threading.Thread(target=lambda: _memqueue.loop(), daemon=True, name="agent-memqueue").start()
    except Exception:
        pass


once(globals(), "_MEMQUEUE_V2", _memqueue_loop)


def _question_sweep_loop():
    # A card nobody answered in time closes and its pane decides (panes/question.py `sweep`): the live server only, as the armed continues; its own once() key, so a reload starts it in a running server.
    try:
        import sys as _sys
        _main = Path(getattr(_sys.modules.get("__main__"), "__file__", "") or "")
        if _main.name == "server.py" and _main.resolve().parent == Path(__file__).resolve().parent.parent:
            from . import question as _question
            threading.Thread(target=_question.sweep_loop, daemon=True, name="agent-question-sweep").start()
    except Exception:
        pass


once(globals(), "_QUESTION_SWEEP", _question_sweep_loop)


def _signoff_route(name, post=True):
    """Late-bound, so a reload of panes/signoff.py reaches the table."""
    def get(q):
        from . import signoff
        return signoff.ROUTES[name](q)

    def posted(q, body):
        from . import signoff
        return signoff.ROUTES[name](q, body)
    return posted if post else get


_signoff_routes = {**{p: _signoff_route(p, post=False) for p in ("/api/agent/signoff/waiting", "/api/agent/signoff/log")},
                   **{p: _signoff_route(p) for p in ("/api/agent/signoff/guest", "/api/agent/signoff/verify")}}


def _mate_route(name, post=True):
    """Late-bound, like the sign-off routes (panes/mate.py)."""
    def get(q):
        from . import mate
        return mate.ROUTES[name](q)

    def posted(q, body):
        from . import mate
        return mate.ROUTES[name](q, body)
    return posted if post else get


_mate_routes = {"/api/agent/mate/status": _mate_route("/api/agent/mate/status", post=False)}


def _lease_route(name, post=True):
    def posted(q, body):
        from . import leases
        return leases.ROUTES[name](q, body)

    def get(q):
        from . import leases
        return leases.ROUTES[name](q)
    return posted if post else get


_lease_routes = {"/api/agent/lease/status": _lease_route("/api/agent/lease/status", post=False),
                 "/api/agent/lease/keep": _lease_route("/api/agent/lease/keep"), "/api/agent/lease/switch": _lease_route("/api/agent/lease/switch")}


def _delegation_hook(q, body):
    """Claude's PostToolUse hook for the owner's own panes (panes/delegation.py)."""
    from . import delegation
    return delegation.hook(q, body)


ROUTES = {
    "/api/agent/delegation/hook": _delegation_hook,
    **_signoff_routes,
    **_mate_routes,
    **_lease_routes,
    "/api/agent/children": _child_list,
    "/api/agent/children/register": _child_register,
    "/api/agent/children/watch": _child_watch,
    "/api/agent/children/keep": _child_keep,
    "/api/agent/children/reparent": _child_reparent,
    "/api/agent/children/cancel": _child_cancel,
    "/api/agent/continue_at": _continue_at,
    "/api/agent/state": _state,
    "/api/agent/poll": _poll,
    "/api/agent/stream": _stream,
    "/api/agent/ws": _ws_mux,
    "/api/agent/checkpoints": _checkpoints,
    "/api/agent/checkpoint/diff": _checkpoint_diff,
    "/api/agent/live": _live,
    "/api/agent/star": _star,
    "/api/agent/missed/clear": _missed_clear,
    "/api/agent/bridge": _bridge,
    "/api/agent/forget": _forget,
    "/api/agent/send": _send,
    "/api/agent/shot": _shot,
    "/api/agent/interrupt": _interrupt,
    "/api/agent/deliver": _deliver,
    "/api/agent/permission": _permission,
    "/api/agent/settings": _settings,
    "/api/agent/cmdmenu": _cmdmenu,
    "/api/agent/new": _new,
    "/api/agent/resume": _resume,
    "/api/agent/find": _find,
    "/api/agent/chats": _chats,
    "/api/agent/peek": _peek,
    "/api/agent/handoff": _handoff,
    "/api/agent/replay": _replay,
    "/api/agent/revive": _revive,
    "/api/agent/close": _close,
    "/api/agent/prune": _prune,
    "/api/agent/touch": _touch,
}
