"""Who a prompt came from, so the chat of a pane the owner talks to shows his words and the agent's replies and nothing else
("im seeing the worker messages to you in this pane and i shouldnt be tbh"). What the model is given does not change, and an
event keeps its whole `text`: only the marks below are added, for the page to read.

    by       "tin": a browser sent it. "agent": a program did (human.py `_program`, or a `quiet` send). "server": the Workbench itself (a wake,
             a loop, a warm-up). "cli": the CLI's own (a task notification, a bare /compact). "relay": a program passing on a line he typed elsewhere
             (`owner_line`, tools/ytgist/talk.py): it shows in the chat, but a program's word is never his for a guard, a quote or a pin (NOT_HIS).
             Absent: nothing marked it, and the chat shows it as it did.
    shown    a turn that joined his words with a machine's: his words alone, for the bubble
    unseen   the chat draws no row: a machine's message in a pane the owner talks to (delegation.surface). A worker's own pane keeps what it was told.
             A ledger note (signoff._notice) gets it too, by `ledger_row`: what he clicked himself, told to the pane ("i dont think i need to see these tbf").

The mark is made where the prompt is sent (`note`), not read off the text: a worker's report pasted by him stays his. It reaches `_put` (`stamped`), and the
transcript row the CLI wrote gets it through the ledger when the CLI echoes the row's id (`remember`, read back by `of_row`). The ledger is append-only, one small row a prompt.

A row older than the ledger has no mark to read, so `_from_text` decides, and only on what cannot be his: an id the outbox really issued, the sentence that closes an
automatic turn, a head only Workbench code writes. A bracket he might type, a brief-shaped paste, or an unknown `[Completion x]` stay visible: a wake left showing costs a line,
a message of his hidden costs trust.
"""
import json
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
if str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parents[1]))     # a tool that imports this module outside the server finds actionlog too
import injected_text as IT       # noqa: E402
import actionlog                 # noqa: E402
import sender                    # noqa: E402

from ._live import keep          # noqa: E402

MACHINE = ("agent", "server", "cli")
NOT_HIS = MACHINE + ("relay",)   # what a reader of the owner's own words skips
SHOWN_MAX = 8000
NOTES_MAX = 64
SENT_MAX = 16                    # dispatched prompts kept, so a turn that fails afterwards can still tell whose text it holds (`_unsent`)
SURFACE_S = 5                    # one reading of the registry per pane for a restore's hundreds of events
TASK_NOTE = re.compile(r"\s*(?:<system-reminder>\s*)?(?:\[SYSTEM NOTIFICATION[^\]\n]*\][\s\S]*?)?<task-notification>|\s*\[SYSTEM NOTIFICATION")
_COMPLETION = re.compile(r"\[Completion ([\w-]+)(?: \+\d+)?\]")
LEDGER_ID = "signoff:"           # the child_event_id of a ledger note (signoff._notice)
# a ledger note that is more than the echo of his click: something failed or looks forged, so it stays on his screen
_LEDGER_STAYS = re.compile(r"\*\*(?:Pick up failed|NOT FROM HIS DESKTOP|Not confirmed stopped)")
MONITOR = "workbench-child-monitor"     # the `parent` of a row only Workbench code writes (children.py, signoff._notice), so a reply that quotes these words is not one
# the first mate's blind review (mate.REVIEW_PREFIX) starting: the loop's business, his chat draws nothing (03-11). A worker the pane started itself keeps its line and link.
_LOOP_LINE = re.compile(r"\*\*Delegated\*\* to worker \[blind review: ")
_WAKE_HEADS = tuple(h for src, heads in IT._HEADS_TO_END if src == "run_wake" for h in heads)

_LEDGER = keep(globals(), "_LEDGER", lambda: {"path": None, "at": 0, "rows": {}, "first": None})
_LOCK = keep(globals(), "_LOCK", threading.Lock)
_REAL = keep(globals(), "_REAL", dict)         # outbox ids already read, so a page of rows asks the file once each


def _path():
    """In the server the pane's state folder; in delegate.py's process, which does not load the agent module, the same folder from the host config."""
    A = sys.modules.get(__name__.rsplit(".", 1)[0] + ".agent")
    if A is not None and getattr(A, "STATE_DIR", None):
        return Path(A.STATE_DIR) / "prompt-from.jsonl"
    try:
        import core
        state = core.HOST["paths"]["agent_state"]
    except Exception:                                # noqa: BLE001
        state = None
    return (Path(state) if state else Path.home() / ".claude" / "workbench-agent") / "prompt-from.jsonl"


def _rows():
    """The ledger, read once and then from where the last reading stopped."""
    with _LOCK:
        path = _path()
        if _LEDGER["path"] != path:
            _LEDGER.update(path=path, at=0, rows={}, first=None)
        try:
            size = path.stat().st_size
        except OSError:
            return _LEDGER
        if size > _LEDGER["at"]:
            with open(path, "rb") as f:
                f.seek(_LEDGER["at"])
                data = f.read()
            end = data.rfind(b"\n") + 1              # a half-written last line waits
            for ln in data[:end].splitlines():
                try:
                    row = json.loads(ln)
                    _LEDGER["rows"][row["row"]] = row
                    if _LEDGER["first"] is None:
                        _LEDGER["first"] = row.get("t")
                except (ValueError, KeyError, TypeError):
                    continue
            _LEDGER["at"] += end
        return _LEDGER


def remember(row, ev):
    """The transcript row this prompt landed on, so a replay of it reads the same as the live bubble. Also the proof the CLI has it: the last hop of delivery in the action log."""
    for mid in ev.get("mids") or ():
        actionlog.msg(mid, "echoed", row=row, by=ev.get("by"))
    by = ev.get("by")
    if not row or not by:
        return
    out = {"t": round(time.time(), 3), "row": row, "by": by}
    shown = ev.get("shown") or (ev.get("text") if by == "tin" else "")     # a relay's own line reads from the row, whole
    if shown and len(shown) <= SHOWN_MAX:
        out["shown"] = shown
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(out, ensure_ascii=False) + "\n")
    except OSError:
        pass                                         # a full disk loses a mark, never a message: the row reads by _from_text


def note(s, prompt, by, shown=None, mid=None):
    """Say who is sending `prompt`, just before it goes to session.send. Consumed when the prompt is dispatched (`stamped`). `shown`: a relay's line, when the prompt holds more than it.
    `mid`: its id in the action log (actionlog.py); a machine's prompt gets one here."""
    s._from_sends = [list(x) for x in (getattr(s, "_from_sends", ()) or ())][-NOTES_MAX:] + [[prompt, by, shown, mid or actionlog.new_id()]]


def waiting_unseen(s, text):
    """Is this queued prompt a machine's, in a pane the owner talks to? The waiting row is for his own words."""
    notes = getattr(s, "_from_sends", ()) or ()
    return any(x[0] == text and x[1] in MACHINE for x in notes) and _surface(s)


def _spans(text, notes):
    """[(start, end, note index)] of the noted prompts in this turn's text, each on a part boundary (turns._drain joins parts with a blank line). A cut text ends a prompt early."""
    out = []
    for n, note_ in reversed(list(enumerate(notes))):        # the newest first: a note left by a send that failed never takes his identical words
        p = note_[0]
        if not p:
            continue
        at = 0
        while True:
            i = text.find(p[:200], at)
            if i < 0:
                break
            whole = text[i:i + len(p)] == p
            end = i + len(p) if whole else len(text)
            if (whole or p.startswith(text[i:])) and (i == 0 or text[:i].endswith("\n\n")) and (end >= len(text) or text[end:end + 2] == "\n\n") \
                    and not any(a < end and i < b for a, b, _ in out):
                out.append((i, end, n))
                break
            at = i + 1
    return sorted(out)


def _read(text, notes):
    """(marks for this turn's text, the notes it used). {} when no note is in it."""
    spans = _spans(text, notes)
    if not spans:
        return {}, set()
    words, machine, tin, relay, at = [], [], False, False, 0

    def gap(chunk):
        nonlocal tin
        if chunk.strip():
            words.append(chunk.strip())
            tin = True
    for a, b, n in spans:
        gap(text[at:a])
        by, shown = notes[n][1], (notes[n][2] if len(notes[n]) > 2 else None)
        if by in MACHINE:
            machine.append(by)
        elif by == "relay":
            relay = True
            words.append(shown or text[a:b])
        else:
            tin = True
            words.append(text[a:b])
        at = b
    gap(text[at:])
    joined = "\n\n".join(words)
    used = {n for _, _, n in spans}
    if machine and not joined:
        return {"by": machine[0]}, used
    return {"by": "relay" if relay and not tin else "tin", **({"shown": joined} if joined != text.strip() else {})}, used


def _live(s, ev):
    notes = [tuple(x) for x in (getattr(s, "_from_sends", ()) or ())]
    if not notes or ev.get("by") or ev.get("parent"):
        return ev
    marks, used = _read(str(ev.get("text") or ""), notes)
    if not used:
        return ev
    s._from_sends = [list(x) for n, x in enumerate(notes) if n not in used]
    s._from_sent = ([list(x) for x in (getattr(s, "_from_sent", ()) or ())] + [list(notes[n]) for n in sorted(used)])[-SENT_MAX:]
    mids = [notes[n][3] for n in sorted(used) if len(notes[n]) > 3]
    if not mids:
        return dict(ev, **marks)
    for mid in mids:
        actionlog.msg(mid, "dispatched", key=s.key, provider=getattr(s, "provider", None), joined=ev.get("joined") or len(mids), proc=_proc_id(s))
    s._act_turn = {"mids": mids, "at": time.time(), "said": ""}
    return dict(ev, **marks, mids=mids)


def _proc_id(s):
    try:
        return s.proc.pid
    except AttributeError:
        return None


def trail(s, ev):
    """Session._put, for every event: the turn a message started has ended, and what it said. A turn that ends in [quiet] tells nobody, so this row is the only trace of what became of the order."""
    try:
        turn = getattr(s, "_act_turn", None)
        if not turn:
            return
        kind = ev.get("kind")
        if kind in ("text", "thinking", "tool") and not turn.get("spoke"):
            turn["spoke"] = True
            for mid in turn["mids"]:
                actionlog.msg(mid, "first-output", key=s.key, kind=kind, ms=round((time.time() - turn["at"]) * 1000))
        if kind == "text" and not ev.get("parent"):
            turn["said"] = str(ev.get("text") or "") or turn["said"]
        elif kind in ("result", "stopped"):
            s._act_turn = None
            said = turn["said"].strip()
            for mid in turn["mids"]:
                actionlog.msg(mid, "turn-end", key=s.key, how=kind, secs=round(time.time() - turn["at"], 1), quiet=True if said == "[quiet]" else None, reply=said[:400] or None)
    except Exception:                                # noqa: BLE001
        pass


def dropped(s, why):
    """A queue thrown away with its messages (a cancelled child, a closed pane). Callers hold s.life, before they clear it."""
    try:
        notes = list(getattr(s, "_from_sends", ()) or ())
        for text, _shots in list(s.pending):
            mid = next((n[3] for n in notes if n[0] == text and len(n) > 3), None)
            actionlog.msg(mid, "dropped", key=s.key, why=why, text=text)
    except Exception:                                # noqa: BLE001
        pass


_BACK = re.compile(r"(?<=\.) (?:The message above|\d+ message\(s\) were never answered)")


def _unsent(s, ev):
    """A failed send hands its text back to his composer: only his words. Every provider's failure path comes through here. A machine's text has nowhere to come back to, so the
    row says what failed and leaves his composer alone. The notes of what already went out are read too: the prompt of a turn that dies is long dispatched."""
    text = str(ev.get("unsent") or "")
    completion = getattr(s, "_completion_prompt", None)
    rest = text.replace(completion, "").strip() if completion and completion in text else text
    notes = [tuple(x) for x in list(getattr(s, "_from_sent", ()) or ()) + list(getattr(s, "_from_sends", ()) or ())]
    marks, used = _read(rest, notes)
    for mid in [notes[n][3] for n in sorted(used) if len(notes[n]) > 3] or [None]:
        actionlog.msg(mid, "failed", key=s.key, why=str(ev.get("text") or "")[:300], text=rest, back=True if marks.get("by") not in MACHINE else None)
    words = "" if not rest or marks.get("by") in MACHINE else marks.get("shown") or rest
    if words == rest and not marks and "\n\n" in rest:       # no note of it (a restart): a bare machine part (/compact, a wake) is not his words
        words = "\n\n".join(p for p in rest.split("\n\n") if _from_text(p).get("by") not in MACHINE).strip()
    if words:
        return dict(ev, unsent=words) if words != text else ev
    out = {k: v for k, v in ev.items() if k != "unsent"}
    out["text"] = _BACK.split(str(ev.get("text") or ""))[0] + " An automatic message was not delivered; nothing came back to your composer."
    return out


def stamped(s, ev):
    """A user or notice event on its way into the ring. Never raises and never loses a message: a failure leaves it as it was."""
    try:
        if ev.get("kind") == "error":
            return _unsent(s, ev) if ev.get("unsent") else ev
        if ev.get("kind") == "user" and not ev.get("replayed"):
            ev = _live(s, ev)
        return seal(s, ev)
    except Exception:                                # noqa: BLE001
        return ev


def restored(s, ev):
    """An event read back from the pane's log. One from before the ledger has no mark: `_from_text` decides."""
    try:
        if ev.get("kind") == "user" and "by" not in ev:
            ev.update(_from_text(str(ev.get("text") or ""), ev.get("t")))
        return seal(s, ev)
    except Exception:                                # noqa: BLE001
        return ev


def seal(s, ev):
    """Set `unseen` on a marked event, for the pane it is in."""
    if ev.get("kind") == "notice" and not ev.get("by") and (ev.get("completion_id") or TASK_NOTE.match(str(ev.get("text") or ""))):
        ev = dict(ev, by="server" if ev.get("completion_id") else "cli")
    if ev.get("by") in MACHINE and not ev.get("parent") and _surface(s):
        ev = dict(ev, unseen=True)
    return ev


def ledger_row(s, ev):
    """A ledger note's row, for the pane it is in: hidden in a pane the owner talks to, unless it reports a failure. An event of any other kind passes as it is.
    A local pane keeps the row: its turn has no place for the note (`_ledger_text`), so the row is all there is. The line of a review the loop started goes the same way, in any pane he
    talks to; it stays in the pane's log."""
    if ev.get("kind") != "text" or ev.get("unseen"):
        return ev
    text = str(ev.get("text") or "")
    from . import providers
    note = str(ev.get("child_event_id") or "").startswith(LEDGER_ID) and not _LEDGER_STAYS.search(text) and providers.get_adapter(getattr(s, "provider", "")).caps.supports_ledger_note_hide
    if (note or (ev.get("parent") == MONITOR and _LOOP_LINE.match(text))) and _surface(s):
        ev["unseen"] = True
    return ev


def seal_ledger_rows(s):
    """Rows written before `ledger_row`: in a restored log and in the ring of a pane that was already open. Once per session object, at its first read."""
    s._rows_sealed = True
    try:
        for ev in list(s.events):
            ledger_row(s, ev)
    except Exception:                                # noqa: BLE001
        pass                                         # a row left showing costs a line


def _surface(s):
    now = time.monotonic()
    got = getattr(s, "_surface_seen", None)
    if got and now - got[0] < SURFACE_S:
        return got[1]
    from . import delegation
    yes = delegation.surface(s)
    try:
        s._surface_seen = (now, yes)
    except AttributeError:
        pass
    return yes


def row_mark(uuid):
    """The ledger's row for this transcript row, or None. For a reader of the owner's words (brief_schema.user_rows): a machine's row is not his, whatever its text looks like."""
    try:
        return _rows()["rows"].get(uuid) if uuid else None
    except Exception:                                # noqa: BLE001
        return None


def of_row(o, text):
    """The marks of a transcript's user line, whose unwrapped text is `text`: the ledger's, else the CLI's own origin, else `_from_text`, else the label its header carries
    (sender.py): a line headed by a guest is his words, never the owner's (`relay`, in NOT_HIS), as when it was sent."""
    marks = _of_row(o, text)
    if "by" not in marks:
        try:
            who = sender.take(text)[0]
            if who and who[0].get("c") not in (0, 4):
                return {**marks, "by": "relay"}
        except Exception:                            # noqa: BLE001
            pass
    return marks


def _of_row(o, text):
    try:
        hit = row_mark(o.get("uuid"))
        if hit:
            return {"by": hit["by"], **({"shown": hit["shown"]} if hit.get("shown") else {})}
        kind = (o.get("origin") or {}).get("kind")
        if kind and kind != "human":
            return {"by": "cli"}
        from . import agent as A
        return _from_text(text, A._when(o))
    except Exception:                                # noqa: BLE001
        return {}


def _real_wake(t):
    """A `[Completion <id>]` the outbox really issued. His quote of one names an id it never had, or was never at the head of a prompt."""
    m = _COMPLETION.match(t)
    if not m:
        return False
    i = m.group(1)
    if i not in _REAL:
        from .completion_outbox import Outbox
        _REAL[i] = Outbox().known(i)
    return _REAL[i]


def _from_text(text, when=None):
    """Marks for a row no sender marked. Older than the ledger: what cannot be his. Newer (its echo was missed): only a real wake.
    A bare /compact is machinery at any age: the compaction's own row says it happened, and nearly all of them are automatic."""
    if text.strip() == "/compact":
        return {"by": "cli"}
    segs = IT.segments(text)
    real = any(_real_wake(t) for _, t in segs)
    first = _rows()["first"]
    if not real and first is not None and (when or 0) >= first:
        return {}
    words, machine = [], False
    for src, t in segs:
        if _COMPLETION.match(t):
            hit = _real_wake(t)
        elif src in ("injection", "cli_note", "timer_wake", "agent_send"):
            hit = True
        elif IT._CLOSE.search(t):
            hit = True
        else:
            hit = src == "run_wake" and (t.startswith(_WAKE_HEADS) or bool(TASK_NOTE.match(t)))
        if hit:
            machine = True
        else:
            words.append(t)
    if not machine:
        return {}
    if not words:
        return {"by": "server" if real else "agent"}
    return {"by": "tin", "shown": "\n\n".join(words)}


def pins_after(evs, held=()):
    """The pins after these events (keeps.pins): only what he said. A program's sentence neither pins nor stays pinned from before this reading: it would reach the model as "Pinned by the owner"."""
    from ._agent import keeps
    his, theirs = [], set()
    for e in evs:
        if e.get("kind") != "user":
            continue
        if e.get("by") in NOT_HIS:
            theirs.add(keeps.pin(e.get("text")))
        else:
            his.append(e.get("shown") or e.get("text"))
    return keeps.pins(his, [p for p in held or () if p not in theirs])
