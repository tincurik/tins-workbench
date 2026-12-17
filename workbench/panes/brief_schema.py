"""The shape of a delegated brief, checked by `workbench/delegate.py start` and `send` ("yea fix it").

On 23/24-10 three briefs or sends put words in the owner's mouth (analysis/orchestrator-diagnosis-2026-10-24/REPORT.md, cause 2):
the rig brief invented "nothing that needs him to do assembly" and turned his "8k budget" into "within budget"; the 10:32
send told the paper worker to run AutoGluon and pick the title itself when he had said "i need to make a big decision".
So a brief carries three sections, and `start` refuses one without them:

    ## The owner's words (verbatim)     his asks in "quotes"; each quote must be in the parent pane's own user messages
                                  (`none: <why>` for a start no ask of his is behind: a script, the radar button)
    ## Constraints                one line each, tagged [The owner: "..."] or [inferred: why]
    ## Not yours to decide        filled in here (`not_yours`): every DECIDED item of a DECISIONS.md the brief names,
                                  money, the budget, title/authorship, and whatever he said he decides

A number the owner gave is a target, not a maximum, unless he said max (`ceilings`). `send` that widens a worker's licence
(decide, make the call, run, do both, yourself) needs a quote of his or a --why (`send_problem`); the Not-yours list is
appended to every send. The 'The owner's words' and 'Constraints' are stored with the worker (panes/child_agents.register):
they come back after a compaction
in the "[The owner's open asks]" block (panes/_agent/keeps.asks_block).

Wave 3 (burn 2026-10-24, verify sweep): `add_verdicts` copies a verdict the owner just gave in the pane ("trash", "revert it")
into the Constraints (relay-kokoro); `check` warns when a brief written in the owner's quiet hours tells the worker to put a
decision to him as a letter (night-letters, `night_letter`).
"""
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parents[2] / "tools")
if _TOOLS not in sys.path:
    sys.path.append(_TOOLS)
import injected_text as IT       # noqa: E402  what the Workbench puts above the owner's words, one list for every reader
from . import prompt_from        # noqa: E402  who sent a prompt, when its sender said

ROOT = Path(__file__).resolve().parents[2]
ASKS_MAX = 2000              # bytes of one worker's 'The owner's words' kept with it (and carried after a compaction)
LINE_MAX = 300
LINES_MAX = 30

_HEAD = re.compile(r"^#{2,3}\s+(.+?)\s*$", re.M)
_QUOTE = re.compile(r'"([^"\n]{3,})"|“([^”]{3,})”')
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
# Minimal offline fail-safe fallback when Gemini Decisions is unavailable/offline
_FB_MAX = re.compile(r"\b(?:max(?:imum)?|at most|no more than|under|below|cap(?:ped)?|limit|ceiling|tops)\b", re.I)
_FB_CEIL = re.compile(r"\b(?:within|under|below|at most|no more than|max(?:imum)?|cap(?:ped)?(?: at)?|not exceed)\s+"
                      r"(?:the |his |tin's |our )?(budget|\d+(?:[.,]\d+)?\s*k?\b)", re.I)
# "i need to make a big decision", "i'll decide", "my call": what he keeps for himself
_HIS = re.compile(r"\b(?:i(?:'ll| will| need to| have to| want to| wanna|'m going to| gotta| must)\s+"
                  r"(?:decide|choose|pick|make (?:a|the|this|that)\b[^.]{0,40}?\b(?:decision|call|choice))|"
                  r"my (?:call|decision)|let me (?:decide|choose|pick))", re.I)
WIDEN = re.compile(r"\b(decide|make the call|run|do both|yourself)\b", re.I)
SEND_HEAD = "[Not yours to decide, from the brief: stop and report instead]"
FIXED = ("Money: any purchase, subscription, paid API or credits",
         "The budget, and any number the owner gave: a target, not a maximum, unless he said max",
         "The title and authorship of anything published or submitted")


def norm(s):
    s = str(s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return " ".join(s.lower().split())


def sections(brief):
    """{heading lower-cased: body} for the ## and ### headings of a brief."""
    text = str(brief or "")
    heads = list(_HEAD.finditer(text))
    out = {}
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        out.setdefault(norm(m.group(1)), text[m.end():end].strip())
    return out


def section(brief, name):
    """The body of the first heading starting with `name` ("tin's words", "constraints", "not yours"), or None."""
    for head, body in sections(brief).items():
        if head.lstrip("*_ ").startswith(name):
            return body
    return None


def quotes(text):
    return [a or b for a, b in _QUOTE.findall(str(text or ""))]


# a ledger click, quoted as the front pane sees it: "[The owner clicked Pass on <task>]" (17-11: a task title in "The owner's words" was refused as words he never typed)
_CLICK = re.compile(r"^\s*\[\s*tin clicked\s+[a-z][a-z -]{1,30}?\s+on\s+[^\[\]]{2,}\]\s*$", re.I)


def found(quote, said):
    """Every piece of `quote` (split at an ellipsis or a `[bracketed note]` of the front pane's own: dictation context such
    as "you [the guest]") of four or more characters is in `said` (normalised text). A quote that is only a ledger click,
    `[The owner clicked Pass on <task>]`, stands: the click is no typed message."""
    if _CLICK.match(str(quote or "")):
        return True
    parts = [p.strip(" .,;:!?-'\"") for p in re.split(r"…|\.\.\.|\[[^\[\]]*\]", norm(quote))]
    parts = [p for p in parts if len(p) >= 4]
    return bool(parts) and all(p in said for p in parts)


def said_text(messages):
    """The owner's messages as one normalised haystack."""
    return "\n".join(norm(m) for m in messages or () if m)


def _epoch(stamp):
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_FADVISE_STEP = 4 * 1024 * 1024  # drop read transcript pages every 4 MiB so cold reads do not bloat cgroup memory.peak


def _drop_cache(fd, offset, length):
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED") and length > 0:
        try:
            os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def user_rows(path):
    """(epoch or None, text) of the owner's own typed messages in a Claude transcript (.jsonl): user rows that are not tool results,
    compaction summaries or meta, text blocks that are not an injected [block] (wakes, kept conclusions, rules), and a message the
    CLI delivered at a tool boundary (stored only as an attachment). Streamed line-by-line from bytes so large transcripts
    never allocate hundreds of MB of decoded strings or cgroup page cache."""
    out = []
    try:
        with open(path, "rb") as fh:
            fd = fh.fileno()
            read_bytes = dropped = 0
            for raw_b in fh:
                read_bytes += len(raw_b)
                if read_bytes - dropped >= _FADVISE_STEP:
                    _drop_cache(fd, dropped, read_bytes - dropped)
                    dropped = read_bytes
                if b'"user"' not in raw_b and b'"queued_command"' not in raw_b:
                    continue
                try:
                    o = json.loads(raw_b.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                queued = IT.queued_prompt(o)
                if queued:
                    blocks = queued
                elif o.get("type") != "user" or o.get("isMeta") or o.get("isCompactSummary"):
                    continue
                else:
                    # who sent it, when its sender said (prompt_from.py): a program's plain send has nothing in its text to tell it from his
                    mark = prompt_from.row_mark(o.get("uuid"))
                    if mark and mark.get("by") in prompt_from.NOT_HIS:
                        continue
                    if mark and mark.get("shown"):
                        out.append((_epoch(o.get("timestamp")), mark["shown"]))
                        continue
                    msg = o.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else None
                    blocks = [content] if isinstance(content, str) else [
                        b.get("text") for b in (content if isinstance(content, list) else ())
                        if isinstance(b, dict) and b.get("type") == "text"]
                for t in blocks:
                    t = IT.owner_words(str(t or ""))        # a headed prompt opens with the pace line: cut it, keep his words
                    if t and not t.startswith(("[", "<", "This session is being continued", "Task delegated to you")):
                        out.append((_epoch(o.get("timestamp")), t))
            if read_bytes > dropped:
                _drop_cache(fd, dropped, read_bytes - dropped)
    except OSError:
        return out
    return out


def said_in_events(events):
    """The owner's words in a pane's user events. 02-11: delegate.py took these raw, so a worker's relay became 'his verdict' in a brief's Constraints. A marked event says who sent it;
    an unmarked one, from before the mark, goes through the same reader as a transcript row."""
    out = []
    for e in events or ():
        if not isinstance(e, dict) or e.get("kind") != "user" or e.get("by") in prompt_from.NOT_HIS:
            continue
        t = str((e.get("shown") or e.get("text")) if e.get("by") == "tin" else IT.owner_words(str(e.get("text") or "")) or "")
        if t:
            out.append(t)
    return out


def said_on_cards(events):
    """His replies in words on a question card (panes/question.py): a relay to every guard (`said_in_events`), yet words he typed, so a brief may carry them. A click names a button: it has none."""
    return [str(e["shown"]) for e in events or () if isinstance(e, dict) and e.get("kind") == "user" and e.get("by") == "relay" and e.get("shown")
            and any(isinstance(r, dict) and r.get("question") for r in (e.get("reply_to") if isinstance(e.get("reply_to"), list) else ()))]


def user_texts(path):
    """The owner's own typed messages in a Claude transcript, without their times."""
    return [t for _, t in user_rows(path)]


def constraints(brief):
    """The constraint lines: the section's bullets, [tagged] lines and a lone `none`; prose after them is the brief's."""
    body = section(brief, "constraints") or ""
    out = []
    for ln in body.splitlines():
        ln = ln.strip()
        if ln and (_BULLET.match(ln) or ln.startswith("[") or norm(ln).strip("-*. ") == "none"):
            out.append(ln[:LINE_MAX])
    return out[:LINES_MAX]


_TASTE_SAID = re.compile(r"^\W*Taste\s*:\s*(yes|no)\b", re.I | re.M)


def asks(brief):
    body = (section(brief, "tin's words") or "").strip()
    return body.encode("utf-8")[:ASKS_MAX].decode("utf-8", "ignore")


def taste_said(brief):
    """A brief's own `Taste: yes|no` line, or None. Read from the whole brief: the row keeps only its first 600 characters, and the first mate needs this line wherever it stands."""
    said = _TASTE_SAID.search(str(brief or ""))
    return said.group(1).lower() if said else None


_LEDGER_SAID = re.compile(r"^\W*Ledger\s*:\s*(yes|no)\b", re.I | re.M)


def ledger_said(brief):
    """A brief's own `Ledger: yes|no` line, or None: work the owner asked to see himself (a demoreel checkpoint) says `Ledger: yes`: the legacy spelling of `Bucket: asked-for` (panes/task.py)."""
    said = _LEDGER_SAID.search(str(brief or ""))
    return said.group(1).lower() if said else None


_WORK_SAID = re.compile(r"^\W*Work\s*:\s*([a-z][a-z-]*)\b", re.I | re.M)


def work_said(brief):
    """A brief's own `Work: <kind>` line, lower-cased, or None. `Work: taste | ml | security` is what buys a blind review (panes/task.py needs_review);
    any other kind is verified by its `Check:` line alone."""
    said = _WORK_SAID.search(str(brief or ""))
    return said.group(1).lower() if said else None


def ceilings(brief):
    """Lines that turn a number the owner gave into a maximum when he gave a target ("8k budget" → "within budget").
    Uses piggybacked Gemini Decisions (`turns_target_into_ceiling`) when available; falls back cleanly offline."""
    words = section(brief, "tin's words") or ""
    qs = quotes(words)
    if not qs:
        return []
    rest = str(brief or "").replace(words, "")
    gates = None
    try:
        from . import model_routing
        dec = model_routing.decisions_brief(brief, fetch=True)
        g = dec.get("gates") if isinstance(dec, dict) else None
        if isinstance(g, dict) and "turns_target_into_ceiling" in g:
            gates = g
    except Exception:                                        # noqa: BLE001 - fail safe to offline check
        pass
    if gates is not None:
        if not gates["turns_target_into_ceiling"]:
            return []
        hit = next((ln.strip()[:LINE_MAX] for ln in rest.splitlines() if _FB_CEIL.search(ln)), None)
        p = float(gates.get("ceiling_p") or 0.0)
        return [f"{hit} (decisions p={p:.2f})" if hit else f"decisions: turns target into ceiling (p={p:.2f})"]
    if any(_FB_MAX.search(q) for q in qs):
        return []
    q_low = " ".join(qs).lower()
    return [ln.strip()[:LINE_MAX] for ln in rest.splitlines()
            if (m := _FB_CEIL.search(ln)) and m.group(1).lower().strip() in q_low]


# A verdict he already gave on a thing: work he rejected is a constraint on the next worker (relay-kokoro, 24-10:
# "trash again, it pronounces cut bond like cubond" was relayed as progress). Words, not a classifier: a miss is a
# message the orchestrator still reads, a false hit is one extra constraint line.
_VERDICT = re.compile(r"\b(trash|garbage|ugly|terrible|awful|useless|stupid|retarded|disgusting|revert|undo|wtf|"
                      r"not what i (?:asked|said|wanted)|again,? (?:it|its|it's)|wrong|dont do|don't do)\b", re.I)
_STOP = frozenset("""about after again being could doing every first going great still their there these thing think those
    through under until using where which while would right never other really something because before""".split())
VERDICT_MSGS = 8                  # how far back in the owner's messages a verdict still binds a new worker
VERDICT_MAX = 3
# quiet hours = the owner's sleep state (tools/sleep.py; agents/core.md "No letters while the owner sleeps"), not a clock window
_LETTER = re.compile(r"letters\.py\s+ask|(?:as|in|with|via|post(?:ed)?(?: a)?|send(?: a)?|write(?: a)?|file(?: a)?)\s+(?:a\s+)?letter\b"
                     r"|letter (?:to|for) tin", re.I)
_NO_LETTER = re.compile(r"\b(?:no|not|never|don't|do not|without)\b[^.\n]{0,40}\bletters?\b", re.I)


def _words(text):
    return {w for w in re.findall(r"[a-z][a-z0-9]{4,}", norm(text)) if w not in _STOP}


def verdicts(brief, said):
    """The owner's recent messages (the last VERDICT_MSGS of `said`) that pass a verdict ("trash", "revert it") on something
    this brief shares a word with, and that the brief does not already quote. At most VERDICT_MAX, newest first."""
    mine = _words(brief)
    have = norm(brief)
    out = []
    for msg in reversed([m for m in (said or ()) if m][-VERDICT_MSGS:]):
        text = " ".join(str(msg).split())
        if not _VERDICT.search(text) or norm(text[:160]) in have:
            continue
        if len(_words(text) & mine) >= 1:
            out.append(text[:160])
    return out[:VERDICT_MAX]


def add_verdicts(brief, said):
    """(brief, lines): the brief with a [The owner: "..."] constraint for each verdict he gave on its subject, and the quotes
    added. The Constraints section is created when absent; a lone `none` there is replaced."""
    lines = verdicts(brief, said)
    if not lines:
        return str(brief or ""), []
    add = [f'- [The owner: "{q}"] a verdict he already gave on this; do not hand it back' for q in lines]
    text = str(brief or "")
    m = next((m for m in _HEAD.finditer(text) if norm(m.group(1)).lstrip("*_ ").startswith("constraints")), None)
    if m is None:
        return text.rstrip() + "\n\n## Constraints\n" + "\n".join(add), lines
    nxt = _HEAD.search(text, m.end())
    end = nxt.start() if nxt else len(text)
    body = text[m.end():end]
    kept = [ln for ln in body.strip("\n").splitlines() if norm(ln).strip("-*. ") != "none"]
    new = "\n".join(kept).rstrip() + ("\n" if kept else "") + "\n".join(add) + "\n\n"
    return text[:m.end()] + "\n" + new.lstrip("\n") + text[end:], lines


def in_quiet_hours(now=None):
    """True while the owner is asleep by his own word (tools/sleep.py); `now` is ignored. Unreadable: awake."""
    try:
        try:
            from . import push
        except ImportError:
            from panes import push
        return bool(push.in_quiet(push.settings()))
    except Exception:
        return False


def night_letter(brief, now=None):
    """The line of a brief written in the owner's quiet hours that sends the worker to `letters.py ask` or "a letter to
    the owner", or None. letters.py itself records the default instead of posting in those hours (307c711c), so the letter
    never reaches him; the brief should say what the worker decides and records instead (night-letters, 24-10: "ur too
    blocked on letters these were bs letters"). A line that forbids letters, or `--needs-tin` (money, history rewrite,
    personal data: held till morning), is fine."""
    if not in_quiet_hours(now):
        return None
    for ln in str(brief or "").splitlines():
        if _LETTER.search(ln) and not _NO_LETTER.search(ln) and "--needs-tin" not in ln:
            return ln.strip()[:160]
    return None


def check(brief, said=None, now=None):
    """(problems, warnings) for a brief (v3 Wave 1, 08-12: plain clear briefs pass without rigid Markdown headers;
    optional structured metadata is still validated when present)."""
    problems, warnings = [], []
    hay = said_text(said) if said is not None else None
    words = section(brief, "tin's words")
    if words is not None and re.match(r"\s*none\s*:", words, re.I) and len(words.split(":", 1)[1].strip()) >= 10:
        warnings.append("no ask of the owner's behind this worker (" + " ".join(words.split())[:120] + ")")
    from . import task
    bad_bucket = task.bucket_problem(brief)
    if bad_bucket:
        problems.append(bad_bucket)
    if hay is not None and words is not None:
        mine = quotes(words) if not re.match(r"\s*none\s*:", words, re.I) else []
        mine += [q for ln in constraints(brief) if re.match(r'^(?:[-*+]|\d+[.)])?\s*\[The owner:', ln, re.I)
                 for q in quotes(ln)[:1]]
        for q in mine:
            if not found(q, hay):
                problems.append(f"The owner never typed this in this pane: \"{q[:120]}\" (copy his words; find them with "
                                "`python workbench/panes/transcripts.py find --query \"...\" --read-only`)")
    elif words is not None:
        warnings.append("The owner's messages in this pane could not be read: the quotes were not checked")
    for ln in ceilings(brief):
        problems.append(f"a number the owner gave reads as a maximum here (he gave a target, not a max): {ln[:120]}")
    nl = night_letter(brief, now)
    if nl:
        warnings.append(f"written in the owner's quiet hours (asleep per tools/sleep.py) but sends the worker to a letter: \"{nl}\". A letter posted "
                        "now waits till morning and the work with it: say what the worker decides itself and records "
                        "(`letters.py decide`); only money, a history rewrite or personal data are held for him (`--needs-tin`)")
    return problems, warnings


def _decided(path):
    """[(id, title)] of the items under a heading marked DECIDED or with a **Status: DECIDED line."""
    try:
        lines = path.read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out, head = [], None
    for line in lines:
        if line.startswith("#"):
            head = line.lstrip("#").strip()
            if "DECIDED" in line:
                out.append(head)
                head = None
        elif head and re.match(r"\s*\*\*Status:\s*DECIDED", line):
            out.append(head)
            head = None
    return out


def decided_items(brief, root=ROOT):
    """'<file>: <item>' for every DECIDED item of each projects/<p>/DECISIONS.md whose project the brief names."""
    low = str(brief or "").lower()
    out = []
    for p in sorted((root / "projects").glob("*/DECISIONS.md")):
        name = p.parent.name.lower()
        if f"projects/{name}" not in low and not re.search(r"(?<![\w/-])" + re.escape(name) + r"(?![\w-])", low):
            continue
        rel = str(p.relative_to(root))
        out += [f"{rel}: {h[:90]} (DECIDED)" for h in _decided(p)]
    return out


def not_yours(brief, root=ROOT):
    """The 'Not yours to decide' lines for a brief: its own, then the standing ones it lacks."""
    own = [_BULLET.sub("", ln).strip() for ln in (section(brief, "not yours") or "").splitlines() if ln.strip()]
    his = [f"What the owner said he decides himself: \"{q[:200]}\"" for q in quotes(section(brief, "tin's words") or "")
           if _HIS.search(q)]
    out = []
    for ln in own + his + decided_items(brief, root) + list(FIXED):
        if ln and norm(ln) not in {norm(x) for x in out}:
            out.append(ln[:LINE_MAX])
    return out[:60]


def with_not_yours(brief, lines):
    """The brief with its 'Not yours to decide' section replaced by `lines`, at the end."""
    text = str(brief or "")
    m = next((m for m in _HEAD.finditer(text) if norm(m.group(1)).lstrip("*_ ").startswith("not yours")), None)
    if m:
        nxt = _HEAD.search(text, m.end())
        text = (text[:m.start()] + (text[nxt.start():] if nxt else "")).rstrip()
    body = "\n".join("- " + ln for ln in lines)
    return (text.rstrip() + "\n\n## Not yours to decide (stop and report instead; filled in by delegate.py)\n" + body).strip()


_NOT_YOURS = re.compile(r"\[?(?:#+\s*)?not yours to decide\b.*$(?:\n[ \t]*[-*+][^\n]*)*", re.I | re.M)


def without_not_yours(text):
    """The send minus its 'Not yours to decide: ...' line (to the end of that line, and the bullets under it): every
    send repeats that list, and its own words ("decide", "run" in a DECIDED item) never widen anything."""
    return _NOT_YOURS.sub("", str(text or ""))


def send_problem(text, said=None):
    """Why a `send` needs --why, or None: it widens the worker's licence (decide, make the call, run, do both,
    yourself) and quotes nothing the owner typed in this pane. The Not-yours line it repeats is not read."""
    text = without_not_yours(text)
    if not WIDEN.search(text):
        return None
    hay = said_text(said) if said is not None else ""
    if hay and any(found(q, hay) for q in quotes(text)):
        return None
    word = WIDEN.search(text).group(1)
    return (f"this send widens what the worker may do (\"{word}\") and quotes nothing the owner typed: quote him "
            "(his words in \"double quotes\") or give your reason with --why. A complaint about one thing never "
            "licenses another (agents/roles/front.md)")


_LINK = re.compile(r"https?://[^\s)>\]\"'`,]+")
_WORD = re.compile(r"\b[A-Za-z][A-Za-z0-9]*\b")
_NAME = re.compile(r".[A-Z]+[a-z]{2,}")         # a capital inside a word then lower case: QwFNfer, AutoGluon; not NVMe, MoE


def _names(topic):
    """What a quote of the owner's must contain to name a topic: the word itself, or a link's own name (its last path part)."""
    if not _LINK.match(topic):
        return [norm(topic)]
    parts = [x for x in _bare(topic).split("/") if x]
    return [_bare(topic)] + ([parts[-1]] if len(parts) > 1 and len(parts[-1]) >= 4 else [])


def _bare(url):
    return re.sub(r"^https?://(www\.)?", "", url.lower()).rstrip("/.")


def new_topics(text, d):
    """Links and names (QwFNfer, AutoGluon: a capital inside a word) in a send that the worker's own scope (its name,
    'The owner's words' and constraints, panes/child_agents registry) never mentions. [] for a worker registered before
    the schema (no 'asks' stored): nothing to compare against."""
    if not isinstance(d, dict) or "asks" not in d:
        return []
    hay = norm(" ".join([str(d.get("name") or ""), str(d.get("asks") or "")] + [str(c) for c in d.get("constraints") or ()]))
    out, text = [], str(text or "")
    for u in _LINK.findall(text):
        if _bare(u) not in hay and u not in out:
            out.append(u)
    for w in _WORD.findall(_LINK.sub(" ", text)):
        if _NAME.search(w) and w.lower() not in hay and w not in out and not any(w.lower() in _bare(u) for u in out):
            out.append(w)
    return out


def topic_problem(text, d, said=None, why=""):
    """Why a send that brings a new topic or link into a worker is refused, or None. A new ask of the owner's goes to its own
    worker or an answer; it joins a running worker only when --why quotes him tying it in (a quote of his, found in his
    messages, that names the new topic). 24-10: the owner pasted the QwFNfer link and the orchestrator sent it into the
    running rig worker ("Factor it into the rig"); his words: "i tell u to check out qwfnfer and u center some other
    project on it wtf"."""
    new = new_topics(without_not_yours(text), d)
    if not new:
        return None
    hay = said_text(said) if said is not None else None
    for q in quotes(why):
        if not any(n in norm(q) for t in new for n in _names(t)):
            continue
        if hay is None or found(q, hay):
            return None
    shown = ", ".join(new[:4]) + (f" (+{len(new) - 4} more)" if len(new) > 4 else "")
    return (f"this send brings {shown} into \"{d.get('name') or 'the worker'}\", whose brief (The owner's words, constraints) "
            "never mentions it. A new ask of the owner's gets its own worker (delegate.py start) or an answer, never an unrelated "
            "worker's scope. If he tied the two together, give --why with his words in \"double quotes\" naming it")


# A requirement the owner gave after the brief and a send carried to the worker binds it like a brief item (14-11: his raw-rate rule reached the ML worker only as a
# send; its forecasters ran on 1-min bins, its report did not say so, and the blind review read the brief alone). Each send that quotes him is recorded on the
# worker's row as a later ask with an id (L1, L2 ...); the report must tick each by id, the first mate sends a report without the tick back, and the review brief lists them.
LATER_MIN_WORDS = 4         # "yes" or "stop it" quoted in a send is a reaction, not a requirement


def _stamp(at):
    return datetime.fromtimestamp(float(at)).strftime("%d-%m %H:%M")


def later_asks(text, why, said, have, now=None):
    """The new later asks a send carries: the owner's words in double quotes (in the text, or in --why), found in his own messages when those can be read, at least
    LATER_MIN_WORDS words, not already on the row (`have`). Each is {"id": "L<n>", "words", "at"}. [] for a send that quotes nobody."""
    now = time.time() if now is None else now
    hay = said_text(said) if said is not None else None
    have = [x for x in have or () if isinstance(x, dict)]
    seen = {norm(x.get("words")) for x in have}
    out = []
    for q in quotes(without_not_yours(text)) + quotes(why):
        q = " ".join(str(q).split())
        if len(q.split()) < LATER_MIN_WORDS or norm(q) in seen or (hay is not None and not found(q, hay)):
            continue
        seen.add(norm(q))
        out.append({"id": f"L{len(have) + len(out) + 1}", "words": q[:LINE_MAX * 2], "at": now})
    return out


def put_off(d):
    """True when the owner put this task off for later: `later` holds the time of his click or his quoted words (signoff._put_later). His later asks are a list,
    kept under `later_asks`; rows written before 14-11 15:00 hold them under `later` itself, and a list there is never a put-off (14-11: seven my-project tasks read
    "you said later" on his Unfinished list, off his ledger, with no later of his: the owner, "How am I supposed to sign it off? It didn't even come back to me.")."""
    v = (d or {}).get("later")
    return isinstance(v, (int, float)) and v > 0


def later_asks_of(d):
    """The owner's later asks on a worker's row, [] when none: `later_asks`, and an older row's list under `later`."""
    d = d if isinstance(d, dict) else {}
    old = d.get("later") if isinstance(d.get("later"), list) else []
    cur = d.get("later_asks") if isinstance(d.get("later_asks"), list) else []
    out, seen = [], set()
    for x in (*old, *cur):
        if isinstance(x, dict) and x.get("id") and x["id"] not in seen:
            seen.add(x["id"])
            out.append(x)
    return out


def later_fields(d, at):
    """The fields that set his put-off (`at` a time) or clear it (None). An older row's later asks move to `later_asks` first, so neither loses them."""
    d = d or {}
    return {"later": at, **({"later_asks": later_asks_of(d)} if isinstance(d.get("later"), list) else {})}


def later_line(new):
    """What the worker reads under the send: each new ask as a brief item it must tick."""
    if not new:
        return ""
    items = "\n".join(f'- {x["id"]} (The owner, {_stamp(x["at"])}): "{x["words"]}"' for x in new)
    return ("\n\nTin's later asks, in this send. Each binds you like an item of your brief: your report ticks it by id, "
            "`[done] L1: <what you did, where in the files>`, `[open] L1: ...` or `[why-not] L1: <reason>`. A report with no tick for it goes back to you.\n" + items)


def send_tail(lines):
    return ("\n\n" + SEND_HEAD + "\n" + "\n".join("- " + ln for ln in lines)) if lines else ""
