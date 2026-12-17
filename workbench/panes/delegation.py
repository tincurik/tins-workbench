"""Delegation: the owner's interactive panes hand work to worker panes (todo muvro0wwc0p).

- `surface(s)`: a pane the owner talks to (not a delegated worker, seat, ask, or ghost pane).
- `system_text(s)` / `at_spawn(s)`: role-appropriate delegation/ask rule; `surface_trim(s)` trims unused Claude tools.
- `on_child_event(r, ev, child)`: worker stops (idle/limited/stalled/dead) mail the parent once per report via the
  completion outbox; `[quiet]` / "No response requested." stay silent unless commits or an unmailed report exist.
- `tick(monitor)`: stall watch (`WORKER_STALL`) and ETA tracking (`panes/delegate_eta.py`).
- `enabled(s)`: per-pane Delegation switch (off by default; switching off sends `WITHDRAWN` via `catch_up`).
"""
import copy
import os
import re
import sys
import tempfile
import threading
import time

from . import providers
from ._live import keep
from .child_agents import active
from ._agent.mention import for_owner

WORKER_STALL = 15 * 60    # a worker busy this long with no progress wakes its parent
# What a pane whose CLI started with Delegation ON reads once when the owner switches Delegation OFF for it
WITHDRAWN = ("[Workbench: Delegation switched OFF]\n"
             "Work directly in this pane; call `python workbench/delegate.py start` only for isolated or long work.")

ASK_RULE = ("Question for the user: give brief context above `QUESTION FOR USER: <title>; RECOMMEND: <choice, why>; DEFAULT: <what happens with no answer>` "
            "(pick: `<q> [a | b]; RECOMMEND: <...>; DEFAULT: <...>`). Never ask him to type or use cards for task sign-off, vault reads, or approvals. "
            "Max 2 simple (1 complex) per turn. Withdraw: `QUESTION WITHDRAWN: <words>`.")      # also in mate.RULE; Delegation OFF gets it alone (`_ask_only`)

WORKER = (
    "[Delegation: worker]\n"
    "Finish the task yourself (1-hop, never delegate); background long runs (`report()`/`gpuq` wake you — arm no Monitor or sleep loop). "
    "Before any edit, check every fact the brief gives against the source it cites; anything wrong or missing goes in your first message, before you code.\n"
    "Final reply goes to sender verbatim, at most 5 lines (changes, numbers, commit), then one line for every item of the brief: "
    "`- [done] <item>`, `- [open] <item>: <what is missing>`, or `- [why-not] <item>: <reason>`. "
    "No report or write-up file unless the brief asks for one. No HTML report pages for the owner. "
    "Check by looking at the output itself against the done-criterion. No other verification pass. A known gap is `[open]`, never a done with a note.\n"
    "If a wake adds nothing new, end your turn with exactly [quiet] — [quiet] only if you made no commit and finished no deliverable since your last report. "
    "Job end or CLI 'hasn't heard' reminder is not a wake: post a short status and continue.\n"
    "Once oriented, write `ETA: <N> min` (working time, waits excluded; update if off >=50%)."
)
ASK_RULE, WORKER = for_owner(ASK_RULE), for_owner(WORKER)          # host config owner_name; unchanged for the owner

# A worker turn ending in this mails nothing ("if workers have nothing to report they shouldnt be
# reporting"); the message stays in the pane for `delegate.py read`. Only a plain stop: a limit, stall or death still wakes.
# A [quiet] turn that left a job running mails nothing either (its end wakes the worker); one that made commits mails
# "blank report, N new commits" (burn 2026-10-24 quiet-blank-dup-wakes, ORCH F10).
QUIET = re.compile(r"^\s*\[quiet\]", re.I)
# The CLI's own reply to a prompt that asks for nothing (a hook note, a wake with no question): the whole message is
# "No response requested." It is no report either, and mailing it twice was the 25-10 dup (burn 2026-10-25 dup-reports,
# wb-example123 at 11:30 and 11:54).
NO_RESPONSE = re.compile(r"^\s*no response requested\.?\s*$", re.I)
MAILED_KEEP = 20          # report keys a worker's row remembers as mailed (`mailed`); a send never clears these


def nothing_new(text):
    """A stop reply that is no report: [quiet] or the CLI's "No response requested."."""
    t = str(text or "")
    return bool(QUIET.match(t) or NO_RESPONSE.match(t))


def turn_finals(events):
    """The final top-level reply of each turn, oldest first; a turn with none is left out. A turn ends at its result as well as at the next
    prompt: a wake's prompt draws no user event, so a [quiet] answer to a wake overwrote the report before it and last_report fell back to
    an older line (02-11, knowledge map and pheno doubts). A trailing [quiet] / 'No response requested.' in the same turn never overwrites
    an earlier substantive text block of that same turn (P0-2, 06-12)."""
    out, last = [], None
    for e in events or ():
        if e.get("kind") == "user" or (e.get("kind") in ("result", "stopped", "death") and not e.get("parent")):
            if last is not None:
                out.append(last)
            last = None
        elif e.get("kind") == "text" and not e.get("parent") and (e.get("text") or "").strip():
            txt = str(e["text"])
            if last is not None and not nothing_new(last) and nothing_new(txt):
                continue
            last = txt
    if last is not None:
        out.append(last)
    return out


def last_report(events):
    """(the newest turn's final reply that is a report, how many later turns ended in [quiet] or "No response
    requested."). ("", n) when no turn reported. `delegate.py read` and the stop wake read this, not the last message:
    a [quiet] answer to a later wake hid a whole report (burn 2026-10-25 quiet-hides-report, headed-panes 10:22)."""
    finals = turn_finals(events)
    quiet = 0
    for t in reversed(finals):
        if not nothing_new(t):
            return t, quiet
        quiet += 1
    return "", quiet

REPORT_CHARS = 3500
_TURNS = keep(globals(), "_TURNS", dict)                 # kept for test_delegation cleanup
# When this rule first loaded into the server; chats created before it are
# the ones whose running CLI never saw it.
_LOADED = keep(globals(), "_LOADED", time.time)


def record_of(key):
    """The child registry row for this pane key, or None."""
    from . import agent as A
    try:
        return A._children().get(key)
    except Exception:
        return None


def is_worker(key):
    r = record_of(getattr(key, "key", key))
    return bool(r and r.get("delegate"))


def is_review_session(s):
    """True when session `s` is a blind-review helper (`mate.is_review`): never given QUIET_TURN_RULE."""
    try:
        r = record_of(getattr(s, "key", ""))
        if not r:
            return False
        from . import mate
        return mate.is_review(r)
    except Exception:
        return False


def surface(s):
    """A chat the owner opened, not one an agent started for its own work: not a
    registered child pane (a delegated worker or older child) and not a
    round-table seat. An unreadable registry counts as the owner's: a failure must
    never silence or demote his own chat."""
    if str(getattr(s, "key", "")).startswith("discuss-"):
        return False
    from .roles import ASK_PREFIX
    if str(getattr(s, "key", "")).startswith(ASK_PREFIX):       # a radar ask answers under its item (panes/radar_ask.py), not as a chat of his
        return False
    # A ghost chat (panes/ghost.py) is incognito: no delegation rule, hooks,
    # phone pushes or pocket voice, each of which records or forwards its text.
    if getattr(s, "ghost", False):
        return False
    from . import agent as A
    try:
        return A._children().get(s.key) is None
    except Exception:
        return True


def enabled(s):
    """The pane's Delegation switch (the "/" menu, "include delegation as a slider"); off unless
    switched on ("i want delegation to be off by default"). Off: no rule, no hook, and the CLI starts with its whole tool set. It only ever
    applies to a surface; a worker is a worker whatever the pane says."""
    return getattr(s, "delegation", False) is True


_LEGACY_LEVEL_ON = frozenset(("first", "second", "mate", "orchestrator", "on", "true", "1"))
_LEGACY_LEVEL_OFF = frozenset(("solo", "worker", "off", "false", "0"))


def parse_legacy_level(word):
    """Map deprecated level/delegation words to bool, or raise ValueError."""
    norm = str(word or "").strip().lower().replace(" mate", "")
    if norm in _LEGACY_LEVEL_ON:
        return True
    if norm in _LEGACY_LEVEL_OFF:
        return False
    raise ValueError(f"unknown delegation value: {word!r} (expected on or off)")


def set_delegation(s, on):
    """Binary Delegation switch for front-facing panes. Refuses spawned workers."""
    if is_worker(getattr(s, "key", "")):
        raise ValueError("a worker cannot change Delegation: it is a switch for front-facing panes")
    want = bool(on)
    s.delegation = want
    save = getattr(s, "save_meta", None)
    if callable(save):
        save()
    return want


def has_open_children(key):
    """True when front pane `key` currently owns at least one open delegated worker."""
    try:
        from . import agent as A, mate
        m = A._children()
        with m.lock:
            for r in m.records.values():
                if r.get("parent_key") != key or not r.get("delegate") or r.get("cancelled"):
                    continue
                d = r["delegate"]
                if d.get("serves") or d.get("dropped") or d.get("signoff"):
                    continue
                state = (d.get("mate") or {}).get("state")
                if r.get("status") in ("registered", "running", "stalled", "limited") or state in mate.OPEN:
                    return True
    except Exception:                                 # noqa: BLE001
        pass
    return False


def chat_url(key, project="workspace"):
    """Direct URL to open an agent pane in Workbench."""
    return f"/#{project or 'workspace'}/agent?ch={key}"


def fork_handoff(topic, quote="", workers=(), reads=(), parent_key=""):
    """First message of a forked deep pane: short, with everything it needs to start."""
    out = [f"[Fork] Topic: {topic}",
           "The owner opened this pane to dive deep on this topic with you."]
    if quote:
        out.append(f'The owner\'s words on it: "{quote}"')
    if workers:
        out.append("Workers moved to this pane (their reports come here now): " + "; ".join(f"{w.get('name')} ({w.get('key')})" for w in workers)
                   + ". `python workbench/delegate.py list` shows them.")
    if reads:
        out.append("Read first: " + ", ".join(reads))
    if parent_key:
        out.append(f"Forked from pane {parent_key}. Reply in one line that you are ready and what you will look at first; no @user.")
    return "\n".join(out)


def system_text(s):
    """The delegation rule for this session's system prompt; "" for none.
    Local HTTP models have no shell and cannot delegate."""
    try:
        if providers.get_adapter(getattr(s, "provider", "")).caps.local_http:
            return ""
        from . import mate
        from .roles import ASK_PREFIX
        if str(getattr(s, "key", "")).startswith(ASK_PREFIX):
            from . import radar_ask
            return radar_ask.system_prompt()
        if is_worker(s.key):
            return WORKER + mate.WORKER_LINE
        if surface(s) and enabled(s):
            return mate.rule()
    except Exception:
        pass
    return ""


def _ask_only(s):
    """A pane he talks to with the switch off: it delegates nothing and still asks him things (blind review 03-11: 3 of 6 panes active that day had no rule)."""
    try:
        return not providers.get_adapter(getattr(s, "provider", "")).caps.local_http and not is_worker(s.key) and surface(s) and not enabled(s)
    except Exception:
        return False


def at_spawn(s):
    """The rule for a starting CLI's system prompt, remembered as delivered."""
    rule = system_text(s)
    s._delegation_seen = rule
    if not rule and _ask_only(s):
        s._ask_told = True
        return ASK_RULE
    return rule


# ── a surface's start-up context ──────────────────────────────────────────
# A surface delegates, so what only a worker uses is cut from its context;
# workers, seats and other children keep everything ("go cut
# everything that's useless"). Start-up tokens saved, measured with the exe and
# a pane's own flags, and calls in surface-pane transcripts over 30 days
# (2026-09-07..10-06; over 120 days in brackets):
#   PowerShell 4.1k; 640 calls (680), Bash does the same and can run powershell.exe
#   Workflow, ScheduleWakeup, Agent, ReportFindings, ListAgents ~6k; Agent 2 (8;
#     delegate.py replaces it), Workflow 0 (1), ListAgents 0 (1), the rest 0
#   skills and plugins synced from claude.ai 3.7k; 0 calls
#   SURFACE_QUIET skills 1.4k; 0 calls. Hidden from the model, /name still works
# The off switch: False starts every surface with the full set again, from each
# pane's next CLI start (the save goes live by itself).
SURFACE_TRIM = True
SURFACE_DENY = ("PowerShell", "Workflow", "ScheduleWakeup", "ReportFindings", "ListAgents")
SURFACE_QUIET = ("update-config", "keybindings-help", "code-review", "simplify", "fewer-permission-prompts",
                 "loop", "schedule", "workflow-authoring", "run", "plugin-authoring", "init", "security-review")
# the ultracode effort orchestrates with these, so a surface set to it keeps them
ULTRACODE = ("Workflow", "workflow-authoring")


def surface_trim(s):
    """(tools to deny, --settings entries) for a Claude surface's CLI; ((), {})
    for any other pane. A failure keeps everything: a trim must never cost a
    worker its tools."""
    if not SURFACE_TRIM or not enabled(s):
        return (), {}
    try:
        if not providers.get_adapter(getattr(s, "provider", "anthropic")).caps.supports_surface_trim or getattr(s, "tool_set", None) is not None:
            return (), {}
        if str(getattr(s, "key", "")).startswith("discuss-"):
            return (), {}
        from . import agent as A
        if A._children().get(s.key) is not None:
            return (), {}
    except Exception:
        return (), {}
    keep = ULTRACODE if getattr(s, "effort", None) == "ultracode" else ()
    return (tuple(t for t in SURFACE_DENY if t not in keep),
            {"syncClaudeAiSkills": False, "syncClaudeAiPlugins": False,
             "skillOverrides": {k: "user-invocable-only" for k in SURFACE_QUIET if k not in keep}})


def _mate_rule():
    from . import mate
    return mate.rule()


def catch_up(s):
    """A chat whose CLI started before this rule existed (or before it
    changed) gets it once, at the top of its next turn; "" otherwise. The
    system prompt only changes when the process restarts, and the pane the owner
    is using all day may not restart for hours. The Delegation switch rides
    the same road: switched off, the next turn says the rule no longer applies
    (WITHDRAWN); switched on again, the rule comes back like a new one."""
    try:
        rule = system_text(s)
    except Exception:
        return ""
    seen = getattr(s, "_delegation_seen", None)
    if not rule:
        # a CLI that carries the rule: this run's spawn said so (seen), or it predates this server run (a reattached keeper CLI)
        if not enabled(s) and ((isinstance(seen, str) and bool(seen) and seen.startswith(_mate_rule()))
                               or (seen is None and getattr(s, "created", 0) < _LOADED
                                   and surface(s) and not providers.get_adapter(getattr(s, "provider", "")).caps.local_http)):
            s._delegation_seen = ""
            s._ask_told = False                  # the withdrawn rule carried it; the next turn says it alone
            return WITHDRAWN
        told = getattr(s, "_ask_told", None)
        if not told and _ask_only(s):
            s._ask_told = True
            if told is None and getattr(s, "created", 0) >= _LOADED:
                return ""                        # born after the rule: its CLI start carries it
            return "[Workbench: a standing rule added since this chat started]\n" + ASK_RULE
        return ""
    if seen == rule:
        return ""
    if seen is None and getattr(s, "created", 0) >= _LOADED:
        s._delegation_seen = rule            # born after the rule: its CLI start carries it
        return ""
    s._delegation_seen = rule
    return "[Workbench: a standing rule added since this chat started]\n" + rule


def server_url():
    """This server's loopback base URL, for the env of the CLIs it spawns and
    the hook they call. Started as `--remote --port 8390 --local-port 8380`,
    the server keeps PORT on the phone door, which speaks TLS: plain http to it
    is reset (WinError 10054), so a pane on this machine gets the local door."""
    argv = list(sys.argv)
    for i, a in enumerate(argv):
        v = argv[i + 1] if a == "--local-port" and i + 1 < len(argv) else (
            a.split("=", 1)[1] if a.startswith("--local-port=") else None)
        if v and v.isdigit():
            return f"http://127.0.0.1:{int(v)}"
    port = None
    for name in ("server", "__main__"):
        mod = sys.modules.get(name)
        port = getattr(mod, "PORT", None) if mod else None
        if isinstance(port, int):
            break
    return f"http://127.0.0.1:{port if isinstance(port, int) else 8380}"


def spawn_env(s):
    """Environment for a pane's CLI: where `delegate.py` finds this server and project."""
    return {"WB_SERVER": server_url(), "WB_PROJECT": str(getattr(s, "pid", "") or "workspace")}


# ── hook: count a surface turn's tool calls ────────────────────────────────

def _brief_path(path):
    """A file written only to hand a brief over does not count as an edit."""
    p = str(path or "").replace("\\", "/").lower()
    tmp = tempfile.gettempdir().replace("\\", "/").lower()
    return p.startswith(tmp) or "/.workbench/delegate/" in p or "brief" in p.rsplit("/", 1)[-1]


def hook_settings(s):
    """Retired in v3 Wave 1 (08-12): PostToolUse tool-count scolding hook is neutralized."""
    return None


def count(session_id, prompt_id, tool, tool_input, now=None, trial=False):
    """Retired in v3 Wave 1 (08-12): front panes think and read directly; no tool-count scolding."""
    return None


def hook(q, body):
    """POST /api/agent/delegation/hook: no-op since v3 Wave 1 (08-12)."""
    return {}


# ── the wake: a worker that stops mails its parent ─────────────────────────

def final_text(child):
    """The worker's last top-level assistant message of its last turn, in full (bounded).
    A trailing [quiet] / 'No response requested.' in the same turn never hides an earlier substantive text (P0-2)."""
    if child is None:
        return ""
    try:
        events = list(child.events)
    except Exception:
        return ""
    found = ""
    seen_text = False
    for e in reversed(events):
        k = e.get("kind")
        if k == "user":
            break
        if k in ("result", "stopped", "death") and not e.get("parent"):
            if seen_text:
                break
            continue
        if k == "text" and not e.get("parent") and (e.get("text") or "").strip():
            seen_text = True
            txt = str(e["text"])
            if not nothing_new(txt):
                return txt
            if not found:
                found = txt
    return found


def _said_before(child, at):
    """True when the worker's newest top-level reply is older than `at` (a send's time); False when either time is unknown."""
    try:
        if not at or child is None:
            return False
        for e in reversed(list(child.events)):
            if e.get("kind") == "text" and not e.get("parent") and (e.get("text") or "").strip():
                return bool(e.get("t")) and float(e["t"]) < float(at)
    except Exception:                                  # noqa: BLE001 - unknown: mail as before
        return False
    return False


def latest_reply(child):
    """The worker's newest top-level reply in any turn, "" when none. A stop with no reply of its own (precold's
    /compact turn, the reaper's "process stopped" line, a restore) still shows the last one, whole: the 600-char
    `detail` a stop fell back to made each repeat look new (burn 2026-10-24 quiet-blank-dup-wakes)."""
    try:
        events = list(child.events) if child is not None else []
    except Exception:
        return ""
    for e in reversed(events):
        if e.get("kind") == "text" and not e.get("parent") and (e.get("text") or "").strip():
            return str(e["text"])
    return ""


def turn_commits(child):
    """[(sha, subject)] of the `git commit` outputs in the worker's last turn (after its last prompt), oldest first."""
    try:
        events = list(child.events) if child is not None else []
    except Exception:
        return []
    out = []
    for e in reversed(events):
        if e.get("kind") == "user":
            break
        if e.get("kind") == "tool_result":
            out[:0] = [(m.group(1), m.group(2).strip()) for m in COMMIT_RE.finditer(str(e.get("text") or ""))]
    seen = set()
    return [c for c in out if not (c[0] in seen or seen.add(c[0]))]


PAGE_TURN = re.compile(r"^\[page (comment|note|verdicts)\] the owner (asks|left|rated) ", re.M)        # at a line's start: a reply-preferences block may come first


def page_turn(child):
    """The worker's last turn began with a comment of the owner's on a page (panes/annotate.py). Its [quiet] is what that message asks for, commit or not: no report."""
    try:
        events = list(child.events) if child is not None else []
    except Exception:
        return False
    for e in reversed(events):
        if e.get("kind") == "user":
            return bool(PAGE_TURN.search(str(e.get("text") or "")))
    return False


def report_key(report):
    """What makes two stop reports the same report: their text, whitespace-trimmed."""
    import hashlib
    return hashlib.sha1(" ".join(str(report).split()).encode("utf-8", "replace")).hexdigest()[:16]


WAKE_ON = ("idle", "limited", "stalled", "dead")


def wake_body(r, ev, child):
    """(outcome, text) for this event, or None when it should not wake the parent."""
    w = _wake(r, ev, child)
    return w and w[:2]


def _wake(r, ev, child):
    """(outcome, text, report key: None unless an idle stop, still running: it left a job going) or None."""
    status = ev["status"]
    d = r.get("delegate") or {}
    name = d.get("name") or r["child_key"]
    if status not in WAKE_ON:
        return None
    if status == "idle" and d.get("board"):
        return None        # a board-team member (tools/teamboard.py): the board is its report and `teamboard.py done` wakes the
        #                    first mate; a [quiet] stop owes nothing and is never sent back for ticks (24-11 blind review)
    if status == "dead":
        # A worker reaped after it finished reads as dead; only a death
        # during work is news. The event before this one says which.
        before = [e["status"] for e in r.get("events", []) if e["id"] != ev["id"]]
        if before and before[-1] in ("idle", "limited", "cancelled", "dead"):
            return None
    if status == "limited":
        # Held at the 5-hour hold line (panes/_agent/prelimit.py): it carries on by itself after the reset, and a
        # wake would spend the parent's turn at 95 % of the meter.
        if (getattr(child, "limit", None) or {}).get("hold"):
            return None
        # One wake per limit hit. The registry keys a limited event by the hit
        # (child_agents.observe), so a limited pane seen again after it was
        # reaped or restored repeats an earlier source: its parent already knows.
        if any(e["status"] == "limited" and e["source_event_id"] == ev["source_event_id"]
               and e["id"] != ev["id"] for e in r.get("events", [])):
            return None
    idle = status == "idle"
    report = final_text(child) or (latest_reply(child) if idle else "") or ev.get("detail") or ""
    if not idle and nothing_new(report):
        # Stalled, dead or limited right after a [quiet] turn: "Its last message:" would print just that word (bughunt Q2-80)
        try:
            report = last_report(list(child.events))[0] if child is not None else ""
        except Exception:
            report = ""
    left = left_running(child) if idle else []
    job_ids = [j["id"] for j in left_jobs(child)] if left else []
    held = not_live(child) if idle else ""
    blank, earlier, owes = [], "", False
    mailed = set(d.get("mailed") or ()) | ({d["reported"]} if d.get("reported") else set())
    if idle and nothing_new(report):
        # nothing new, still running: the job's end wakes the worker. Commits are news (ORCH F10). A report from an
        # earlier turn that never reached the parent is news too: its stop was not seen before a wake started the
        # next turn, and that turn's [quiet] hid it (burn 2026-10-25 quiet-hides-report)
        try:
            prior = last_report(list(child.events))[0] if child is not None else ""
        except Exception:
            prior = ""
        if prior and report_key(prior) not in mailed:
            earlier, report = prior, prior
        elif page_turn(child):
            return None
        else:
            blank = turn_commits(child)
            # Bughunt Q2-79: nothing running will wake it again and the parent has no report for this stretch (none since
            # its last send, or the job it was told about has ended), so nobody would ever look: the parent hears once.
            owes = (not blank and not left and bool(QUIET.match(str(report)))    # the CLI's "No response requested." is no choice to stop
                    and (not d.get("reported") or bool(d.get("left_mailed"))))
            if not blank and not held and not owes:
                return None
            left = []
    if owes:
        report = (f"(no report: its last message was {report.strip()[:200]!r}. "
                  f"Read it: python workbench/delegate.py read {r['child_key']})")
    if blank:
        report = (f"(blank report: [quiet] after {len(blank)} new commit{'s' if len(blank) > 1 else ''}: "
                  + "; ".join(f"{sha[:9]} {subj[:100]}" for sha, subj in blank[:8])
                  + (f" (+{len(blank) - 8} more)" if len(blank) > 8 else "")
                  + f". Read it: python workbench/delegate.py read {r['child_key']})")
    from . import mate
    if left and not blank and not held and d.get("left_mailed") and not mate.reads_stop(r):
        # rule repair 25-10: the parent already has a "left running" wake for this stretch and nothing came back from it
        # since; a worker waiting on the same job stopped 109 more times in 3 days, each a full orchestrator turn. The
        # job's end wakes the worker; its next stop with nothing running (or after a send) mails as usual.
        return None
    key = report_key(report) if idle else None
    if key and not held and d.get("reported") == key:
        return None            # one wake per report: the parent already has this one (ORCH F11); held files always wake
    if key and not held and key in mailed and _said_before(child, d.get("asked_at")):
        # 20-11 founder radar lead: a send clears `reported`, but this one waited in the memory queue, so no turn answered it;
        # each idle the queue's retries left (20:12-20:18) found the same reply and mailed it again, 6 times. A reply older
        # than the newest send is not its answer: the parent has it. A real answer, even word for word, is newer and wakes.
        return None
    gap = report_gaps(report) if idle else []      # the whole report, before the cut below
    whole = report
    if len(report) > REPORT_CHARS:
        report = report[:REPORT_CHARS] + f"\n… (cut; full: python workbench/delegate.py read {r['child_key']})"
    head = {"idle": f'Worker "{name}" stopped and reports:',
            "limited": f'Worker "{name}" hit a usage limit. It is sent continue by itself just after the '
                       'reset. Its last message:',
            "stalled": f'Worker "{name}" has shown no progress for {int((r.get("stall_seconds") or 0) // 60)} min. Its last message:',
            "dead": f'Worker "{name}" died during its work. Its last message:'}[status]
    outcome = {"idle": "success", "limited": "failure", "stalled": "unknown", "dead": "failure"}[status]
    if earlier:
        head = (f'Worker "{name}" stopped; its last turn ended in [quiet], so here is its report from before it, which '
                'had not reached you:')
    if blank:
        head = f'Worker "{name}" stopped with a blank report, {len(blank)} new commit{"s" if len(blank) > 1 else ""}:'
        outcome = "unknown"
    if owes:
        head = (f'Worker "{name}" stopped on [quiet] with no report and nothing left running, so it may have stopped '
                'mid-task and nothing will wake it. Check its work; if it is unfinished, send it on:')
        outcome = "unknown"
    if left:
        # burn 2026-10-19 retro row 7: a worker reported done with its probe still going
        head = (f'Worker "{name}" stopped and reports, but left running: ' + "; ".join(x[:160] for x in left[:6])
                + (f" (+{len(left) - 6} more)" if len(left) > 6 else "") + ". Not done until that ends: its end wakes "
                "the worker, not you; if it should not be running, send the worker back to stop it. Its report:")
        outcome = "unknown"
    if gap:
        # burn 2026-10-24 workers-ship-gaps: a report that names its own gap is not a completion
        head += ("\n\nREPORT NAMES A GAP, so it is not done: " + " | ".join(f'"{g[:200]}"' for g in gap[:6])
                 + (f" (+{len(gap) - 6} more)" if len(gap) > 6 else "") + ". Send it back with the line quoted "
                 "(python workbench/delegate.py send ...); only a gap that waits on the owner's own decision goes to him instead.")
        outcome = "unknown"
    if held:
        # 20-10-2026: seven files sat unapplied for 6 hours; a worker's stop is the moment someone can still look
        head += (f"\n\nAUTORELOAD HOLDS CHANGES BACK, so they are not running in the server: {held}. If these are the "
                 "worker's files it is not done: send it back to fix them (python workbench/delegate.py send ...).")
        outcome = "unknown"
    ref = transcript_ref(child)
    tail = (f"\nWorker pane: http://127.0.0.1:8380{r['url']} · key {r['child_key']}"
            + (f" · transcript {ref}" if ref else "")
            + " · reply: python workbench/delegate.py send " + r["child_key"] + ' "..."')
    still = bool(left) and not blank
    facts = dict(key=key, report=real_report(child, whole) if idle else whole, held=held, still=still, left=left, job_ids=job_ids, blank=blank, owes=owes, gaps=gap)
    return outcome, head + "\n\n" + (report.strip() or "(no message)") + tail, key, still, whole, bool(gap), facts


def real_report(child, fallback=""):
    """The worker's last real report: never [quiet], the CLI's "No response requested." or the blank-report line this module writes."""
    try:
        return last_report(list(child.events))[0] or fallback if child is not None else fallback
    except Exception:                                  # noqa: BLE001
        return fallback


# A report line that ships a known gap (burn 2026-10-24 workers-ship-gaps): the WORKER rule's [open] tick, or the
# words workers used for one. "none"/"nothing" after them is a clean report; a line naming the owner's waiver stands.
GAP_RE = re.compile(r"\[open\]|\bknown gaps?\b|\bnot (?:yet )?done\b|\bleft open\b", re.I)
GAP_NONE_RE = re.compile(r"(?:\bno\s+(?:known\s+)?gaps?\b|\bknown gaps?\s*[:\-–—]?\s*(?:none|nothing|n/?a)\b"
                         r"|\bleft open\s*[:\-–—]?\s*(?:none|nothing|n/?a)\b|\b(?:nothing|none) (?:is )?(?:left open|not done)\b)", re.I)
WAIVED_RE = re.compile(r"\bwaived?\b", re.I)
_BUT_RE = re.compile(r"\b(?:but|except|however|although|though)\b", re.I)   # "known gaps: none for X, but Y": the rest is a gap (Q1-31)
# The only suppression left after the 24-10-2026 verify sweep (GAP-3/4): a line that justifies the omission itself
# ("out of scope", "the brief did not ask"), or a [why-not] tick, is not a gap. A section heading alone never waives a
# line - core.md makes a gap line an automatic send-back, and the sweep showed "OPEN"-containing headings ("WHAT IS
# OPEN-ENDED BUT DONE", a bare "OPEN") swallowing real gaps. [done]/[why-not] ticks and headings are never gap lines.
_JUSTIFY_RE = re.compile(r"out of scope|out-of-scope|the brief did not (?:ask|include|cover)"
                          r"|not (?:in |part of) the (?:brief|scope)", re.I)
# A line that only waits on his Pass is no gap (orchestration bugs A, 17-11: "[open] merge: waits on the owner's Pass" sent a finished worker back): the Pass is the
# front pane's to bring and merge, never the worker's. Nor is an [open] tick that calls itself cosmetic. Narrow on purpose: "awaiting his sign-off" after real
# unfinished work still flags, a "waits on the owner's Pass" line needs the Pass itself named or a merge/landing as the line's own subject.
_WAITS_PASS_RE = re.compile(r"\b(?:waits?|waiting|awaits?|awaiting)\s+(?:on|for\s+)?\s*(?:the owner|his|him)(?:['\u2019]s)?\s+(?:own\s+)?pass\b"
                            r"|\b(?:waits?|waiting|awaits?|awaiting)\s+(?:on|for\s+)?\s*(?:a\s+|the\s+)?pass\s+(?:from|by)\s+(?:the owner|him)\b", re.I)
_MERGE_SUBJECT_RE = re.compile(r"^\W*(?:\d+[.)]\s*)?(?:\[open\]\s*)?(?:the\s+)?(?:merge|merging|landing|land)\b[^:]{0,40}:", re.I)
_WAITS_SIGNOFF_RE = re.compile(r"\b(?:waits?|waiting|awaits?|awaiting)\s+(?:on|for\s+)?\s*(?:the owner|his|him)(?:['\u2019]s)?\s+(?:own\s+)?sign-?off\b", re.I)
_COSMETIC_RE = re.compile(r"(?<!not )(?<!non-)(?<!non )\bcosmetic(?:ally)?\b", re.I)
_HEADING_RE = re.compile(r"^(?:#{1,3}\s+[A-Za-z][A-Za-z0-9 /()&:.'-]{2,60}|[A-Z][A-Z0-9 /()&:.'-]{2,60})$")
_TICK_RE = re.compile(r"^\[(?:done|why-not)\]", re.I)


def waits_on_pass(line):
    """Does this report line only wait on his Pass (or a cosmetic [open])? Then it names no gap the worker could close."""
    s = str(line)
    return bool(_WAITS_PASS_RE.search(s) or (_MERGE_SUBJECT_RE.search(s) and _WAITS_SIGNOFF_RE.search(s))
                or (re.search(r"\[open\]", s, re.I) and _COSMETIC_RE.search(s)))


def _claims_none(line):
    """Does the line say there is no gap, with no gap left in what remains of it once the none-phrase is gone?"""
    if not GAP_NONE_RE.search(line):
        return False
    rest = GAP_NONE_RE.sub("", line)
    return not (GAP_RE.search(rest) or _BUT_RE.search(rest))


def report_gaps(text):
    """The lines of a worker's report that ship a known gap, stripped; [] for a clean report.

    A prose line that justifies its omission ("out of scope", "the brief did not ask") is not a gap, and so is a
    [why-not] tick; an explicit [open] tick is always a gap, wherever it sits. Section headings never suppress a
    line (verify sweep GAP-3: they did, and swallowed real gaps). [done]/[why-not] ticks and headings are not gap
    lines (GAP-4: tick text quoting "known gap" and a lowercase "left open" heading were false send-backs)."""
    out = []
    for ln in str(text or "").splitlines():
        s = ln.strip()
        if not s:
            continue
        t = s.lstrip("-*+ ").strip()
        if _HEADING_RE.match(t) and not s.endswith((".", ",")):
            continue
        if _TICK_RE.match(t):
            continue
        if GAP_RE.search(s) and not _claims_none(s) and not WAIVED_RE.search(s) and not waits_on_pass(s):
            if not re.search(r"\[open\]", s) and _JUSTIFY_RE.search(s):
                continue
            out.append(t)
    return out


def not_live(child):
    """What autoreload holds back of this worker's files right now (panes/_reloadwatch.py `summary`), "" when nothing or unknown."""
    if child is None:
        return ""
    try:
        from . import _reloadwatch
        return _reloadwatch.summary(child=child)
    except Exception:
        return ""


def left_jobs(child):
    """What the worker left running when it stopped, each with its identity (panes/shellwake.left_jobs); [] when nothing or unknown."""
    if child is None:
        return []
    try:
        from . import shellwake
        return shellwake.left_jobs(child)
    except Exception:
        return []


def left_running(child):
    """The same, one line per job."""
    return [j["line"] for j in left_jobs(child)]


def _stop_row(r, ev, body):
    """The action log (actionlog.py): this worker's stop told its owner, or told nobody."""
    try:
        import actionlog
        actionlog.act("worker-stop", key=r.get("child_key"), parent=r.get("parent_key"), status=ev.get("status"), woke=body is not None, outcome=body[0] if body else None, task=(r.get("delegate") or {}).get("name"))
    except Exception:                                        # noqa: BLE001
        pass


def _note_holding(r, ev, child, monitor):
    """A worker that stopped on a question, or on "waiting on you", holds for an answer."""
    try:
        if ev.get("status") != "idle":
            return
        text = final_text(child).strip()
        if not text or QUIET.match(text):
            return
        from . import mate
        held = bool(mate.question_of(text) or mate._says_it_waits(text))
        if held == bool(r["delegate"].get("holding_at")):
            return
        at = time.time() if held else None
        r["delegate"]["holding_at"] = at
        if monitor is not None:
            monitor.note(r["child_key"], holding_at=at)
    except Exception as e:                                   # noqa: BLE001
        print(f"[delegation] holding for {r.get('child_key')}: {e}")


def on_child_event(r, ev, child=None, store=None, monitor=None):
    """Mail a delegated worker's stop to its parent. True when mailed. A mailed idle report's key goes on the worker's
    `delegate` row (`reported`, through `monitor` so it outlives a reload), so the same report never mails twice."""
    if not r.get("delegate"):
        return False
    asked0 = r["delegate"].get("asked_at")
    _note_holding(r, ev, child, monitor)
    body = _wake(r, ev, child)
    _stop_row(r, ev, body)
    if body is None:
        return False
    outcome, text, key, still, whole, _, facts = body
    from . import mate
    taken = False
    try:
        taken = mate.take(r, ev, child, facts, monitor)
    except Exception as e:                                   # noqa: BLE001 - the old mail is the safe side
        print(f"[delegation] worker loop: {e}")
    if not taken and not _wakes(r, ev, monitor):
        taken = True
    if not taken:
        from .completion_outbox import Outbox
        store = store or Outbox()
        store.enqueue(project=r["project"], parent_key=r["parent_key"], parent_sid=r.get("parent_sid") or "",
                      attempt_id=f"{r['child_key']}:{ev['seq']}", outcome=outcome, summary=text + ("\n\n" + facts["mail_note"] if facts.get("mail_note") else ""),
                      source="delegate:" + r["child_key"], wake=True)
    if bool(r["delegate"].get("left_mailed")) != still:
        r["delegate"]["left_mailed"] = still
        if monitor is not None:
            try:
                with monitor.lock:
                    if not still or (monitor.get(r["child_key"]) or r)["delegate"].get("asked_at") == asked0:
                        monitor.note(r["child_key"], left_mailed=still)
            except Exception as e:
                print(f"[delegation] left_mailed for {r['child_key']}: {e}")
    if key:
        mailed = [k for k in r["delegate"].get("mailed") or () if k != key][-(MAILED_KEEP - 1):] + [key]
        from . import signoff
        real = real_report(child, whole)
        line = signoff.about(real)[0]
        link, pages = signoff.row_link(real, r["delegate"])
        links = signoff.links(real)
        gaps = report_gaps(real)
        ready = dict(reported=key, mailed=mailed, ready_at=time.time(), ready_line=line, ready_link=link, pages=pages,
                     ready_links=links, ready_pages=signoff.pages_kept(r["delegate"], [link, *links]),
                     ready_gap=bool(gaps), ready_gap_lines=[x[:240] for x in gaps],
                     ready_ticks=signoff.has_ticks(real), ready_verdict=signoff.verdict_of(real),
                     brought_at=None, brought_by=None, gap_note="", signoff=None, auto_reviewed=None, together=None,
                     **({"report_text": real[:2000]} if mate.is_review(r) else {}))
        if monitor is not None:
            try:
                with monitor.lock:
                    now_row = (monitor.get(r["child_key"]) or r)["delegate"]
                    if now_row.get("asked_at") != asked0:
                        ready = dict(mailed=mailed)
                    monitor.note(r["child_key"], **ready)
            except Exception as e:
                print(f"[delegation] reported key for {r['child_key']}: {e}")
        r["delegate"].update(ready)
    return True


def _wakes(r, ev, monitor=None):
    """O-3 (panes/task.py): does this stop wake the parent? A report or a failure does. A usage limit does not: the Workbench sends continue after the reset.
    A stall does not either while code can still nudge it: up to task.STALL_NUDGES sends of "carry on" (a send restarts a dead pane too); after that it is a failure
    and the parent hears. An idle stop resets the count."""
    from . import task
    status = ev.get("status")
    d = r.get("delegate") or {}
    nudges = int(d.get("stall_nudges") or 0)
    if status == "idle" and nudges:
        _note(r, monitor, stall_nudges=0)
    kind = task.kind_of(status, nudges=nudges)
    if task.wakes(kind):
        return True
    if status == "stalled":
        _note(r, monitor, stall_nudges=nudges + 1)
        threading.Thread(target=_nudge, args=(r["child_key"], r["project"], nudges + 1), daemon=True, name="stall-nudge").start()      # never a send on the monitor's thread
    return False


def _nudge(key, project, n):
    from . import mate, task
    try:
        ok, why = mate._say(key, project, "The Workbench shows no progress from you for a while. Carry on with your task; if you are waiting on something, "
                            "say what in one line and stop.")
    except Exception as e:                                   # noqa: BLE001 - a nudge that cannot go counts as one: the parent hears after the cap
        ok, why = False, f"{type(e).__name__}: {e}"
    print(f"[delegation] stall nudge {n}/{task.STALL_NUDGES} for {key}: {'sent' if ok else why}")


def _note(r, monitor, **fields):
    (r.setdefault("delegate", {})).update(fields)
    if monitor is not None:
        try:
            monitor.note(r["child_key"], **fields)
        except Exception as e:                               # noqa: BLE001
            print(f"[delegation] note {r.get('child_key')}: {e}")


def note_send(key, monitor=None, review_again=False):
    """A prompt from its parent or the owner reached worker `key` (routes._send; not a quiet ping or a /command): its next stop
    always wakes, even when the reply is word for word the last report, or a worker that ignores a send-back goes
    silent. Clears the `reported` key and `left_mailed`. True when one was cleared. `review_again`: `delegate.py send --review-again`, the one
    message that makes a review count for the task's newest report (signoff.blind_review_problem); any other message does not."""
    try:
        if monitor is None:
            from . import agent as A
            monitor = A._children()
        r = monitor.get(key)
        d = (r or {}).get("delegate") or {}
        if d:
            now = time.time()
            monitor.note(key, asked_at=now, note_answer=None, holding_at=None, **({"review_asked_at": now} if review_again else {}))      # asked_at: any message (unfinished._seed_row)
        if not r or not (d.get("reported") or d.get("left_mailed") or d.get("ready_at")):
            return False
        # back at work: nothing waits for sign-off until its next report. One that was on his ledger stays there, dim: it never just vanishes. One he took up himself is already off it (03-11)
        trace = {"rework": {"at": time.time(), "words": "", "by": "a message to the worker"}} if d.get("brought_at") and not d.get("together") else {}
        monitor.note(key, reported=None, left_mailed=False, ready_at=None, brought_at=None, brought_by=None, signoff=None, auto_reviewed=None, **trace)     # his later stands
        return True
    except Exception as e:
        print(f"[delegation] note_send {key}: {e}")
        return False


def note_later(key, later, monitor=None):
    """The owner's quoted requirements that a send carried (delegate.py send): kept on the worker's row as later asks, each once by id (panes/brief_schema.later_asks)."""
    try:                                        # inside: an `at` that is not a number must not fail a message already delivered
        now = time.time()
        got = []
        for x in later or ():
            if not (isinstance(x, dict) and x.get("id") and x.get("words")):
                continue
            if isinstance(x.get("at"), bool):
                raise ValueError("bool at")
            at = now if x.get("at") is None else float(x["at"])
            got.append({"id": str(x["id"])[:8], "words": str(x["words"])[:600], "at": at})
        if not got:
            return False
        if monitor is None:
            from . import agent as A
            monitor = A._children()
        r = monitor.get(key)
        d = (r or {}).get("delegate") or {}
        if not d:
            return False
        from . import brief_schema
        have = brief_schema.later_asks_of(d)
        add = [x for x in got if x["id"] not in {h.get("id") for h in have}]
        if add:
            monitor.note(key, later_asks=have + add, **({"later": None} if isinstance(d.get("later"), list) else {}))      # `later` is his put-off alone (brief_schema.put_off)
        return bool(add)
    except Exception as e:                      # noqa: BLE001 - never in the way of the message
        print(f"[delegation] note_later {key}: {e}")
        return False


def live_workers(session):
    """Delegated workers of this session still at work: the reaper keeps a
    parent whose worker may still report, or the wake would find it asleep."""
    from . import agent as A
    try:
        rows = A._children().children(parent=session.key, project=session.pid, slim=True)
    except Exception:
        return []
    return [r for r in rows if r.get("delegate") and not r.get("cancelled")
            and r["status"] in ("registered", "running", "stalled")]


# ── orchestration: stall watch and estimate vs actual while workers run ───────

STOPS = ("idle", "limited", "dead", "cancelled")
CHECKUP = "[Delegation check-up]"           # delegation_cost.py counts the old turns by it (check-ups cut 28-10)
COMMIT_RE = re.compile(r"^\[[^\]\n]*? ([0-9a-f]{7,40})\] (.+)$", re.M)


def transcript_ref(child):
    """The worker's CLI transcript path, else `session <sid>`, else '': the stop wake names it so a short report needs
    no detail of its own ("identify the transcript where the agent made it for any details relevant")."""
    sid = getattr(child, "sid", None) if child is not None else None
    if not sid:
        return ""
    try:
        from . import agent as A
        f = A.transcript_path(child.cwd, sid)
    except Exception:
        f = None
    return str(f) if f else f"session {sid}"


def _stop_due(r):
    """When the worker stopped, if that is not noted on its row yet; else None."""
    if r["status"] not in STOPS or not r.get("events"):
        return None
    from .delegate_eta import finish_at
    at = finish_at(r)
    return at if (r.get("delegate") or {}).get("stopped_at") != at else None


def _note_stop(monitor, r):
    """Estimate vs actual: when a worker stops, how long it had been going
    (`took`, wall time) and how much of that it worked (`active`: not waiting
    at a usage limit, dead or idle; child_agents.active)."""
    at = _stop_due(r)
    if at is not None:
        from .delegate_eta import STATE
        worked = active(r, at)
        try:                       # the transcript's own count: the ledger cannot see a tool left open or a dead gap (delegate_clean.py)
            from .delegate_clean import scan
            sc = scan(STATE / f"{r['child_key']}.jsonl")
            worked = sc["worked_s"] if sc else worked
        except Exception:          # noqa: BLE001 - the ledger value stands
            pass
        created = r.get("created")
        took = round(at - created, 1) if isinstance(created, (int, float)) else 0.0
        monitor.note(r["child_key"], stopped_at=at, took=took, active=worked)


def tick(monitor, store=None, now=None):
    """One child-monitor sweep for delegated workers: stall watch and estimate vs actual. Returns 0 (it mailed
    check-ups until they were cut, 28-10; the caller's count stays)."""
    # Only the rows this sweep acts on are copied: a full children() deep-copied every row, events and all, every 5 s tick for none
    # to act on (02-12: 36 of 43 ms of the child tick on the server's 481-row registry).
    with monitor.lock:
        due = [copy.deepcopy(r) for r in monitor.records.values() if r.get("delegate")
               and (_stop_due(r) is not None or (not r.get("cancelled") and "stall_seconds" not in r))]
    for r in due:
        _note_stop(monitor, r)
        if r.get("cancelled"):
            continue
        if "stall_seconds" not in r:
            monitor.watch(r["child_key"], WORKER_STALL)
    from . import leases, mate
    mate.tick(monitor)
    leases.tick(monitor)
    return 0
