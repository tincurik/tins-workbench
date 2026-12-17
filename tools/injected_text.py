"""What the Workbench puts in front of the owner's words in a user turn, in one place for every transcript reader.

Burn 2026-10-24 (pace-glued-messages-dropped): 24-10, "We already had this issue with my messages not being caught and we
allegedly fixed it". 8591151ed fixed token_audit.py alone; status.py, status_projects.py, knowledge_evidence.py and the burn's
feedback miner each kept their own copy of the injected-prefix list, and a reader that drops every line starting with
"[pace]" drops the owner's prompt with it when the pace line is glued to it ("... | weekly 29%why is ...").

31-10 (The owner: "this bug ocurred 10 times already and agents allegedly fixed it"): the 24-10 fix moved four readers here, but
the lint matched only the quoted literal, so transcripts.py, recap.py, history.py and five analysis builders kept regex
copies; and this file itself read the pace line as ending at `| weekly N%`, so a `| peak 1.31x until 20:00` or
`| queued: ...` tail (356 turns in 14 days) became the owner's words. The shapes a user message really has (counted 31-10 over 14
days of ~/.claude/projects): the pace line as its own text block (CLI path, turns.py), the pace line + "\\n\\n" + his text in
ONE string (headed panes since 25-10: headed_shim.py joins the blocks), and a glued line wherever a reader joins blocks
with no separator; and, most common, the headed string wrapped in the CLI's <pasted_content> tag. `owner_text`
handles them all; every reader of the owner's words calls it (or `strip_injected` on one string).

    unwrap(text)            the headed shim's <pasted_content> wrapper removed
    owner_text(content)       the owner's own words from a user message's content (a string or a list of blocks)
    strip_injected(text)    the injected notes and blocks in front of his words removed (one string)
    strip_pace(text)        only the leading pace line(s) removed, glued or not
    unglue(text)            each glued one-line note split onto its own line
    own_lines(text, extra)  unglue, then drop every line that opens with an injected head (HEADS + extra)
    owner_words(content)      only his words: machine messages, table seats and agents' relays out too (01-11)
    segments(text)          one user text as [(source, text), ...]; SOURCES names what wrote each part
    queued_prompt(record)   a message the CLI delivered at a tool boundary, stored only as an attachment
    speaks_of_owner(text)     "The owner" in the third person: an agent wrote it

01-11 (The owner: "in the past agents had issues identifying what i said"): token_audit read 9,557 turns as his; 2,214 of them were
wakes, sends and tasks. The whole corpus, each turn labelled by true source, is tools/transcript_corpus.py.
"""
import re

# heads only Workbench code writes above a prompt (panes/_agent/turns.py _drain, pacer.py, orchstatus.py until 28-10, the
# Board, Reading Bridge, Dispatch, the delivered-while-working note, kept conclusions after a compaction)
LINE_HEADS = ("[pace]", "[sleep]", "[meter]", "(sent while you were working;", "[Request interrupted")   # one line each
BLOCK_HEADS = ("[Pace pull]", "[Status for the owner]", "[Board]", "[Dispatch]", "[Reading Bridge]", "[Connected Surface]",
               "[Workbench", "[Kept conclusions", "[The owner's open asks]")                          # up to a blank line
# sections of the kept-conclusions block after its first (panes/_agent/keeps.py carry: DRIFT, PINS), each after a blank line
_CONT = ("From earlier summaries:", "Pinned by the owner:", "[The owner's open asks]")
HEADS = LINE_HEADS + BLOCK_HEADS

# The pace line (pacer.py): `[pace] 5h ...` then `| cloud ...`, `| weekly N%`, then optional tail fields. Where a reader glued
# text onto it, the line ends after the weekly field or after a tail field whose end is fixed; a `|` next is another field.
_TAIL = (r"(?: \| (?:peak [\d.]+x until \d\d:\d\d(?: \([^)\n]*\))?+|cards: \d+% useful today \([^)\n]*\)"
         r"|queued: [^\n]*?: start them"
         r"|queued \d+, held: (?:weekly \d+% >= \d+% hold|hold: pace\.json|GPU queue paused)))*+")   # pacer.suffix's held form (Q2-9)
# possessive: a field is never split to make room for a glue. After the tail, a `|` that opens no pace field is his (a markdown
# table row he typed, bughunt Q2-7, 01-11: the old lookahead refused every `|` and his whole first line was dropped).
_FIELD = r"\| (?:peak |cards: |queued[ :]|weekly |cloud )"
_GLUED = re.compile(r"(\[pace\][^\n]*?\| weekly \d+%" + _TAIL + r"|\(sent while you were working;[^)\n]*\))[^\S\n]*"
                    r"(?=[^\s|]|\|(?!" + _FIELD[2:] + r"))")
PACE_LINES = re.compile(r"\A(?:\[pace\][^\n]*(?:\n|\Z)\s*)+")          # after unglue: whole leading pace lines
_PARA = re.compile(r"\n[^\S\n]*\n")
# blocks whose body has blank lines in it (panes/_agent/context.py): the Board's markdown (no end mark; 0 in 14 days to
# 31-10) and the Reader page (ends at BRIDGE_END)
_FREE_BOARD = re.compile(r'\[Board\] On the Board[^\n]*?: md "')
BRIDGE_END = "To inspect this page visually, start a message with /reader-image."
# A headed pane types the whole prompt as one bracketed paste and the CLI stores it as `<pasted_content id="x">\n[pace] ...
# </pasted_content id="x">` (1,253 of 2,440 headed prompts, 14 days to 31-10). Unwrapped only when the paste opens with an
# injected head: then it is the shim's, not a paste of the owner's.
_WRAP = re.compile(r'\A<pasted_content id="(\w+)">[^\S\n]*\n?(.*)\n?</pasted_content id="\1">', re.S)


def unwrap(text, any_paste=False):
    """The text with the headed shim's paste wrapper removed: only when what is inside opens with an injected head, or for
    any whole-message paste with any_paste (a pane replaying the bubble: in a headed pane every multi-line prompt is one)."""
    t = (text or "").lstrip()
    m = _WRAP.match(t)
    if m and (any_paste or m.group(2).lstrip().startswith(HEADS)):
        return (m.group(2).strip() + "\n\n" + t[m.end():].strip()).strip()
    return text or ""


def unglue(text):
    """Each glued note (the pace line, the delivered-while-working note) on its own line, so a line filter keeps his words."""
    return _GLUED.sub(r"\1\n", text or "")


def strip_pace(text):
    """The text with its leading pace line(s) removed, glued or not, tail fields and all."""
    return PACE_LINES.sub("", unglue(unwrap(text).lstrip()))


def strip_injected(text, extra=()):
    """One string with every injected note or block in front of the owner's words removed: a one-line head drops its line, a
    block head drops up to the next blank line. Only the front is cut; a line he typed further down stays."""
    t = unglue(unwrap(text).strip())
    blocks = BLOCK_HEADS + tuple(extra)
    while t:
        if _FREE_BOARD.match(t):
            return ""                       # a markdown body follows and nothing marks its end: no line after it is safely his
        if t.startswith("[Reading Bridge] The user is reading") and BRIDGE_END in t:
            t = t.split(BRIDGE_END, 1)[1].lstrip()
            continue
        if t.startswith(LINE_HEADS):
            t = t.split("\n", 1)[1].lstrip() if "\n" in t else ""
        elif t.startswith(blocks):
            parts = _PARA.split(t, 1)
            t = parts[1].lstrip() if len(parts) > 1 else ""
            while t.startswith(_CONT):
                parts = _PARA.split(t, 1)
                t = parts[1].lstrip() if len(parts) > 1 else ""
        else:
            break
    return t


def texts(content):
    """The text of a user message's content: the string, or each text block of a list."""
    if isinstance(content, str):
        return [content]
    return [str(b.get("text") or "") for b in content or () if isinstance(b, dict) and b.get("type") == "text"]


def owner_text(content, extra=()):
    """The owner's own words from a user message's `content` (string or block list), injected notes removed; "" when none."""
    return "\n\n".join(t for t in (strip_injected(x, extra) for x in texts(content)) if t)


def own_lines(text, extra=()):
    heads = HEADS + tuple(extra)
    return "\n".join(x for x in unglue(text).splitlines() if not x.lstrip().startswith(heads))


# ── Who said it ("in the past agents had issues identifying what i said"). A user turn in a transcript is whatever
# reached the model's stdin: most of them are not the owner. `segments` cuts one string into (source, text) in order, so a reader asks
# for what it wants and a kept block's quotes of his old words never count as a new turn from him. What only the session can tell
# (an agent's send, a script's prompt) is decided in tools/transcript_corpus.py on top of this.
SOURCES = ("owner_typed", "owner_dictated", "owner_pasted", "agent_send", "brief", "worker_report", "run_wake", "timer_wake",
           "injection", "compaction_summary", "skill_text", "cli_note", "script_prompt",
           "assistant_text", "thinking", "tool_call", "tool_result")
# the sentence that closes an automatic turn (completion_outbox.QUIET_RULE, WORKER_QUIET_RULE)
_CLOSE = re.compile(r"\n?\s*\((?:Quiet turn: (?:the owner is not notified|\[quiet-turn\])|Background event for your task:)[^\n]*\)[^\S\n]*(?:\n|\Z)")
# delegate.py send's tails: only an agent's send carries them (brief_schema.SEND_HEAD, delegate.py send)
_SEND_TAIL = re.compile(r"\n\n\[?(?:Not yours to decide\b|\(This is the sending agent's call|\(Brought in on the owner's words:)")
_AGENT_HEAD = re.compile(r"[A-Z][\w-]{2,24} agent: ")      # a background agent's own line into its parent
_HEADS_TO_END = (   # machine text with no end mark: it runs to the end of the string
    ("run_wake", ("[Run completion]", "[Run attention]", "[Experiment verdict]", "[lanes]", "[efinal", "[Telescope]",
                  "[gpu watchdog]", "GPU watchdog (the server)", "[adsb check]", "[watch]", "[Connected Surface]")),
    ("timer_wake", ("[Delegation check-up]", "[Orchestrator wake]", "[Idle wake-up", "[cburn", "[burn", "[Burn supervisor",
                    "[Overnight heartbeat]", "[Loop]", "Cache warm-up before the usage reset",
                    "Overnight oversight tick", "New claude-draft comments")),
    ("brief", ("Task delegated to you by the agent pane", "<!-- Worker rules template", "# Task:", "This is a task from the Workbench Todo queue")),
    ("injection", ("This starts from a ",)),         # a new chat forked from another: the Workbench's summary of it
)
_YOU_ARE = re.compile(r"(?:# )?(?:You are|You're the|YOU ARE)\b")
_TASK_NOTE = re.compile(r"<task-notification>.*?</task-notification>\s*", re.S)
_CLI_NOTE = re.compile(r"(?:<(local-command-\w+|command-name|command-message|command-args|bash-input|bash-stdout|bash-stderr|turn_aborted)\b.*?"
                       r"</\1>\s*)+", re.S)
_IMAGE_TAG = re.compile(r"(?:<image\b[^>]*>\s*(?:</image>\s*)?)+")     # Codex's note of a pasted screenshot
_COMPLETION = re.compile(r"\[Completion [\w-]+(?: \+\d+)?\]")     # letter-<id> too (answers to a letter, cut 28-10)
# the multi-agent table (Workbench's Sept group chat): other models' lines and the owner's under `Human:`, in one user message
_TABLE = "--- the table, since you last spoke"
# a seat opens a line with its stamp (`Flash (took 8s): `) or, in the first weeks, its bare name; the moderator's lines close the message
_TABLE_LINE = re.compile(r"^(Human|[A-Z][\w.-]*(?: [\d.]+)? \(took [^)\n]*\)|(?:Astra|Fable|Opus|Flash|Sonnet|Haiku|Gemini|Claude|Codex|Qwen)(?: [\d.]+)?):[ \n]", re.M)
_TABLE_END = re.compile(r"(?:\A|\n\n)(?:Current participants:|If you have nothing further to contribute|Your turn, )")
_SYS_TAG = re.compile(r"<(system-reminder|CONTEXT_SUMMARY|environment_context|user_instructions|recommended_plugins)>.*?</\1>\s*", re.S)
_BRACKET = re.compile(r"\[[A-Za-z][^\]\n]{1,60}\][ \n]")      # `[desktop-compat] ...`: a tool's own tag; the owner types none
_THIRD = re.compile(r"\bTin(?:'s)?\b")
# a worker's report without the outbox's [Completion] prefix (panes/delegation.py heads; older transcripts, direct sends)
_WORKER_HEAD = re.compile(r'Worker "[^"\n]{1,80}" (?:stopped\b|hit a usage limit|has shown no progress|died during its work)')
_DONE_LINE = re.compile(r".{1,60}?\b(?:done|finished|failed), exit \d+|\w+ done: \[\d\d:\d\d")


def _machine(t):
    """(source, text, rest) of the machine message at the front of `t`, or None when none opens it."""
    if _COMPLETION.match(t):
        m = _CLOSE.search(t)
        body, rest = (t[:m.start()], t[m.end():]) if m else (t, "")
        head = _COMPLETION.sub("", body, 1).lstrip()[:200]
        if head.startswith("The owner answered your letter"):      # letters (off since 28-10): his answer is after the question
            q = re.match(r"\[Completion [^\]]*\]\s*The owner answered your letter \S+ \(.*?\):\n", body, re.S)
            return ("letter_answer", body[q.end():].split("\n\nYou had decided:")[0], rest) if q else ("run_wake", body, rest)
        if head.startswith(("[Delegation check-up]", "[Orchestrator wake]")):
            return "timer_wake", body, rest
        return ("worker_report" if head.startswith('Worker "') or "stopped and reports" in head else "run_wake"), body, rest
    m = _TASK_NOTE.match(t)
    if m:
        return "run_wake", m.group(), t[m.end():]
    m = _CLI_NOTE.match(t)
    if m:
        return "cli_note", m.group(), t[m.end():]
    if t.startswith("Caveat:"):
        return "cli_note", t, ""
    m = _IMAGE_TAG.match(t)
    if m:
        return "cli_note", m.group(), t[m.end():]
    m = _SYS_TAG.match(t)
    if m:
        return "skill_text", m.group(), t[m.end():]
    for src, heads in _HEADS_TO_END:
        if t.startswith(heads):
            m = _CLOSE.search(t)
            return (src, t[:m.start()], t[m.end():]) if m else (src, t, "")
    if _WORKER_HEAD.match(t):
        m = _CLOSE.search(t)
        return ("worker_report", t[:m.start()], t[m.end():]) if m else ("worker_report", t, "")
    if len(t) > 200 and (_YOU_ARE.match(t) or t.startswith("# ")):
        return "brief", t, ""
    if _DONE_LINE.match(t) or t.startswith(("BOARD (new for you)", "TEST alert from the GPU watchdog")):
        return "run_wake", t, ""
    if _BRACKET.match(t):
        return "run_wake", t, ""
    return None


def _table(t):
    """A table message: each model's lines an agent_send, each `Human:` block the owner's words (table_human), the moderator's lines injection."""
    out = []
    end = _TABLE_END.search(t)
    if end:
        t, tail = t[:end.start()], t[end.start():].strip()
    else:
        tail = ""
    t = re.sub(r"\A--- the table, since you last spoke[^\n]*---\s*", "", t.strip())
    marks = list(_TABLE_LINE.finditer(t))
    if not marks and t.strip():
        out.append(("injection", t))
    for i, m in enumerate(marks):
        body = t[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(t)].strip()
        if body:
            out.append(("table_human" if m.group(1) == "Human" else "agent_send", body))
    if tail:
        out.append(("injection", tail))
    return out


# The line the send route puts in front of a person's message (workbench/sender.py `header`): `[from the owner · PC]`, `[from the guest · phone]`. Anchored at the start of the message or of a part
# joined with a blank line; the same pattern as sender.HEAD (test_sender holds them together). It is no part of anyone's words: every reader below lifts it before it reads the text, and
# The owner's words are only the parts headed the owner (or by nobody: a row from before the labels).
SENDER_HEAD = re.compile(r"(?:\A|(?<=\n\n))\[from ([^\]\n·]{1,40}) · ([^\]\n]{1,40})\][ \t]*\n?")


def lift_sender(text):
    """([(name, device)], the text without its header lines)."""
    t = str(text or "")
    if "[from " not in t:
        return [], t
    found = []

    def one(m):
        found.append((m.group(1), m.group(2)))
        return ""
    rest = SENDER_HEAD.sub(one, t)
    return (found, rest.strip()) if found else ([], t)


def by_sender(text):
    """[(name or None, text)]: a message split at its header lines, so a joined message of two people keeps whose part is whose."""
    t = str(text or "")
    marks = list(SENDER_HEAD.finditer(t))
    if not marks:
        return [(None, t)]
    out = [(None, t[:marks[0].start()])] if t[:marks[0].start()].strip() else []
    for i, m in enumerate(marks):
        out.append((m.group(1), t[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(t)]))
    return out


def segments(text):
    """One string of a user turn as [(source, text), ...] in order. `source` is one of injection, worker_report, run_wake,
    timer_wake, brief, cli_note, agent_send, table_human (The owner's line at the table), or "words": what is left, which only the owner or something the text cannot name
    (an agent's send without a tail, a script's prompt) wrote."""
    t = lift_sender(unwrap(text, any_paste=True).strip())[1].strip()
    out = []
    if _TABLE in t[:200] or t.startswith("Current participants:") or (t.startswith("If you have nothing further") and "Stopped." in t[:200]):
        return _table(t)
    if t.startswith("You are one voice at a round table") and _TABLE in t:     # the seat's brief, then the table so far
        at = t.index(_TABLE)
        return [("brief", t[:at].strip())] + _table(t[at:])
    while t:
        rest = strip_injected(t)
        if rest != t:
            cut = t[:len(t) - len(rest)].strip() if t.endswith(rest) else ""
            out.append(("injection", cut or t[:200]))
            t = rest
            if not t:
                break
        m = _machine(t)
        if m:
            out.append((m[0], m[1]))
            t = m[2].lstrip()
            continue
        cut = _next_machine(t)
        words, t = (t[:cut].rstrip(), t[cut:].lstrip()) if cut else (t, "")
        # the sentence closing an automatic turn: a tool's `quiet` send (routes._send), never his typing. 02-11: a telescope worker's relay
        # with no other mark read as his, and a brief then quoted it as a verdict of the owner's
        out.append(("agent_send" if _SEND_TAIL.search(words) or _AGENT_HEAD.match(words) or _CLOSE.search(words) else "words", words))
    return out


def _next_machine(t):
    """Where a machine message starts behind his words: the Workbench joins what queued during a turn with a blank line (turns.py
    _drain, headed panes), and `/compact [pace] ...` has the pace line glued on."""
    m = re.search(r"(?<=\S) (?=\[pace\] \d+h )", t)
    best = m.end() if m else 0
    for b in _PARA.finditer(t):
        rest = t[b.end():].lstrip()
        if rest.startswith(HEADS) or _COMPLETION.match(rest) or _WORKER_HEAD.match(rest) or _TASK_NOTE.match(rest) or any(rest.startswith(h) for _, hs in _HEADS_TO_END for h in hs):
            pos = len(t) - len(rest)
            return min(best, pos) if best else pos
    return best


def owner_words(content):
    """Only the owner's own words in a user message (a string or a list of blocks); "" when none. Stricter than owner_text, which cuts what
    sits above a prompt and keeps the rest: this also drops wakes, briefs, table seats and an agent's relay."""
    out = []
    for whole in content if isinstance(content, list) and all(isinstance(b, str) for b in content) else texts(content):
        for who, t in by_sender(whole):
            if who is not None and who.strip().lower() != "tin":
                continue                                    # a guest's or a relay's part of the message: his words are his own, never the owner's
            out.extend(_owner_parts(t))
    return "\n\n".join(out)


def _owner_parts(t):
    return [s for src, s in segments(t) if src in ("table_human", "letter_answer") or (src == "words" and not speaks_of_owner(s))]


def speaks_of_owner(text):
    """His name in the third person in the opening: an agent's relay or a brief, never his own typing (670 turns read as his, 01-11)."""
    return bool(_THIRD.search(lift_sender(text)[1][:600]))


def queued_prompt(record):
    """The texts of a message the CLI delivered at a tool boundary, one per queued part; [] when the record is none. It stores such
    a message only as a `queued_command` attachment, so a reader of user records never sees it (01-11)."""
    a = record.get("attachment") if isinstance(record, dict) and record.get("type") == "attachment" else None
    if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("isMeta") or a.get("commandMode") not in ("prompt", None):
        return []
    return [t for t in texts(a.get("prompt")) if t.strip()]
