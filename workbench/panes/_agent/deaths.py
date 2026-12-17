"""Unexpected CLI/bridge exit records (`<workspace>/.workbench/logs/agent-exits.jsonl`) and redacted stderr tails."""
from collections import deque
import json
import os
from pathlib import Path
import re
import threading
import time

import core

FILE = None                     # tests point this elsewhere; None == the default below
TAIL = 40
# A line that names the failure. Node prints the throw site first, then the
# source line, a caret and a blank line, and only then the `Error: ...`.
_USEFUL = re.compile(r"error|fatal|panic|exception|killed|denied|refused|"
                     r"out of memory|already in use|ENOENT|EPIPE", re.I)
# key=value / Bearer / sk-... shapes: a provider's stderr may echo its auth
_SECRET = re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|"
                     r"authorization)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?|bearer\s+)[^\s\"',;]+"
                     r"|\bsk-[A-Za-z0-9_-]{12,}")
_NOISE = re.compile(r"^\s*(at |\^|file:///|node:internal|\(node:\d+\) (Warning|DeprecationWarning))")


def path():
    return Path(FILE) if FILE else Path(core.WS) / ".workbench" / "logs" / "agent-exits.jsonl"


_TAIL_LOCK = threading.Lock()


class _Tail:
    def __init__(self):
        self.lines = deque(maxlen=TAIL)
        self.done = threading.Event()    # the stderr reader has seen EOF


def err_tail(p):
    """The bounded stderr buffer that rides on a process (Popen or Proxy)."""
    t = getattr(p, "wb_err", None)
    if t is None:
        with _TAIL_LOCK:
            t = getattr(p, "wb_err", None)
            if t is None:
                t = _Tail()
                try:
                    p.wb_err = t
                except AttributeError:
                    pass
    return t


def redact(line):
    return _SECRET.sub(lambda m: (m.group(1) or "") + "[redacted]", line)


def keep_err(p, stream):
    """Drain a bridge child's stderr into its tail. Runs on the bridge's
    reader thread; `done` tells bridge_died the last line is in."""
    tail = err_tail(p)
    try:
        for ln in stream:
            ln = ln.rstrip()
            if ln:
                tail.lines.append(redact(ln[:1200]))
            yield ln
    finally:
        tail.done.set()


def reason(lines):
    """The one stderr line the pane shows: the first that names a failure,
    else the last line that is not a stack frame or a warning."""
    lines = [ln.strip() for ln in lines if ln and ln.strip()]
    for ln in lines:
        if _USEFUL.search(ln) and not _NOISE.match(ln):
            return ln[:200]
    rest = [ln for ln in lines if not _NOISE.match(ln)]
    return rest[-1][:200] if rest else ""


def write(rec):
    """Append one record. A full disk or a locked file is not worth a crash
    of the reader thread that called this; the pane row still says why."""
    try:
        f = path()
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(core.clean(rec), default=str) + "\n")
        return str(f)
    except OSError:
        return None


def facts(s, p, rc):
    """What the session was doing when `p` ended. CALLERS HOLD s.life, so
    this is one consistent reading, taken before the ring is cleaned up."""
    now = time.time()
    lock = getattr(s, "lock", None)
    if lock is not None:
        with lock:
            last = s.events[-1] if s.events else {}
    else:
        last = s.events[-1] if s.events else {}
    last = last if isinstance(last, dict) else {}
    lt = last.get("t")
    since = round(now - float(lt), 1) if isinstance(lt, (int, float)) and not isinstance(lt, bool) else 0.0
    return {
        "event": "exit", "t": round(now, 3), "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "key": s.key, "project": s.pid, "provider": s.provider,
        "session_id": getattr(s, "cid", None) or s.sid,
        "pid": getattr(p, "pid", None), "cli_pid": getattr(p, "cli_pid", None),
        "keeper": getattr(p, "keeper", False) is True, "hid": getattr(p, "hid", None),
        "code": rc, "model": s.model, "turns": s.turns,
        "in_flight": bool(s.in_flight), "pending": len(s.pending),
        "turn_age": round(now - s.started_turn, 1) if s.in_flight and s.started_turn else None,
        "interrupting": bool(s.interrupting), "hibernated": bool(s.hibernated),
        "since_last_event": since,
        "last_event": last.get("kind"),
        "server_pid": os.getpid(),
    }


def unasked(s, p):
    """The facts for an exit of `p` nobody asked for, or None. CALLERS HOLD
    s.life, and call it from the bridge's exit callback before anything
    tidies the turn away. A Stop, close, hibernate, settings restart or
    server shutdown all go through `_kill` or the stop worker first."""
    from .. import agent as A
    if (p is None or s.retired or s._intentional_close or s._stopping_turn()
            or A._DETACHED_ALL[0]):
        return None
    return facts(s, p, p.poll())


IDLE_EXIT = "Gemini went idle; it resumes on your next message"
# agy's own words when a turn outlives --print-timeout (gemini_session.PRINT_TIMEOUT):
# it keeps what the turn wrote, says this on stderr and exits 0 (agy changelog).
_TURN_LIMIT = re.compile(r"print timeout after (\S+) with turn in progress", re.I)


def turn_limit(lines):
    """The Go duration agy names when it cut a turn at its limit, else ''."""
    for ln in lines:
        m = _TURN_LIMIT.search(ln or "")
        if m:
            return m.group(1)
    return ""


def limit_text(d):
    """The row for a turn agy cut: what happened, and the one thing to send."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:0s)?", d)
    span = (f"{int(m.group(1) or 0) * 60 + int(m.group(2) or 0)}-minute"
            if m and (m.group(1) or m.group(2)) else d)
    return (f"Gemini's turn hit agy's {span} limit and stopped; what it wrote is kept. "
            "Send \"continue\" to pick it up")


def bridge_died(s, p, rec):
    """Codex's app-server or agy ended unasked: one record, one pane row with
    resume (`_deathRow`). Runs off s.life: it waits for the exit code and the
    stderr reader."""
    try:
        rc = p.wait(timeout=5)
    except Exception:
        rc = p.poll()
    tail = err_tail(p)
    tail.done.wait(2)
    lines = list(tail.lines)
    rec.update(code=rc, stderr_tail=lines, others=[])
    # agy ending cleanly is not a death: the next message starts it again on
    # the same conversation. Either a turn hit its --print-timeout (it says
    # so on stderr; the row names the limit and what to send), or it was idle
    # (an idle agy outlived that timeout in a measurement, agent-stop-2
    # REPORT): a quiet line. Neither is the red row.
    from .. import providers
    can_idle = providers.get_adapter(s.provider).caps.supports_idle_exit
    limit = turn_limit(lines) if can_idle and rc == 0 else ""
    idle = can_idle and rc == 0 and not limit and not rec.get("in_flight")
    rec["idle"] = idle
    if limit:
        rec.update(turn_limit=limit, reason=next((ln for ln in lines if ln and _TURN_LIMIT.search(ln)), ""))
    write(rec)
    if idle or limit:
        row = ({"kind": "limit", "limit": limit, "text": limit_text(limit)} if limit else
               {"kind": "notice", "text": IDLE_EXIT})
        with s.life:
            if not s.retired and (s.proc is None or s.proc is p):
                s._put(row)
        return
    why = reason(lines)
    text = (f"process ended (code {rc})" if rc is not None else
            "process ended (its agent host is gone)") + (f": {why}" if why else "")
    with s.life:                      # state and row together: a poll sees both or neither
        if s.retired or (s.proc is not None and s.proc is not p):
            return                    # already restarted or closed: old news
        s.death = {"t": rec["t"], "code": rc, "reason": why, "others": []}
        s._put({"kind": "death", "code": rc, "reason": why, "others": [], "text": text})
