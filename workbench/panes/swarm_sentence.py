"""A sentence on every agent of the Agents page (The owner passed it, 03-11: "A sentence on every row, not a tool name: what it is doing, asking
or produced, from a cheap model every 15 s").

Three sources, cheapest first (my call: a row already in the agent's own words costs nothing, and the page is left open for hours):
  own words  the tool's description or the agent's text (swarm._step_of): most rows, no model.
  model      a row whose last step is a tool call or "thinking": one batched Haiku call at most every 15 s, over the rows that changed, and only
             while the Agents page asked in the last 20 s (a hidden tab does not poll, so it stops by itself).
  plain      until the model answers, or past the day's cap: the tool call put in words here ("Read: a/b.py" -> "reading b.py").
Measured 03-11: 3 rows, $0.00038 a call (Haiku with the CLI's prompt cached), 3 s. 15 s for a whole day's cap of 960 calls is 4 h of an open
page: $0.37 a day, about 0.7% of the weekly meter if he kept it open every day of the week.

The steps may carry a stranger's text (a command on a fetched page), so the prompt frames them with tools/untrusted.py and the model runs with no
tools. Every call is logged through tools/fleetlog.py, service swarm-sentence. Tests: test/test_swarm_sentence.py.
"""
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    from ._live import keep, once
except ImportError:
    from _live import keep, once

_TOOLS = str(Path(__file__).resolve().parents[2] / "tools")
MODEL = "gemini-4-neon-low"
SENTENCE_SCHEMA = {
    "type": "object",
    "required": ["sentences"],
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["key", "sentence"],
                "properties": {"key": {"type": "string"}, "sentence": {"type": "string"}},
            },
        }
    },
}
EVERY_S = 15
WATCH_S = 20
MAX_ROWS = 12
MAX_PER_DAY = 960
FAIL_WAIT_S = 60
TIMEOUT_S = 40
WORK = ("working", "tool", "child", "stalled", "limit")
NOT_AGENT = ("process", "family", "group")
CREATIONFLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MACHINE = re.compile(r"^(Bash|Read|Edit|Write|Grep|Glob|WebFetch|WebSearch|Agent|Task|Skill|ToolSearch|TodoWrite|NotebookEdit|MultiEdit|\w*mcp\w*): ?")

_MEM = keep(globals(), "_MEM", dict)                    # agent key -> {"step", "sentence"}
_ST = keep(globals(), "_ST", lambda: {"want": 0.0, "next": 0.0, "day": "", "calls": 0})
_LOCK = keep(globals(), "_LOCK", threading.Lock)


def wanted(step):
    """True when a row's last step is not the agent's own words."""
    s = str(step or "").strip()
    return s == "thinking" or s == "reading a new message" or bool(MACHINE.match(s))


def _base(path):
    p = str(path).strip().strip("'\"").split(" ")[0].rstrip("/")
    return p.rsplit("/", 1)[-1] or p


def plain(step):
    """The tool call in words, no model. The row's sentence until the model answers, and past the cap."""
    s = str(step or "").strip()
    if s == "thinking":
        return "thinking it over"
    if s == "reading a new message":
        return s
    m = MACHINE.match(s)
    if not m:
        return s
    name, rest = m.group(1), s[m.end():].strip()
    if name == "Bash":
        words = []
        for w in re.split(r"\s*(?:<<|\||&&|;|\n)", rest)[0].split():
            if w.startswith("-"):
                break
            if not re.search(r"(^|/)(python3?|bash|sh|timeout|env)$|^\d+$", w):
                words.append(w)
        words = words[:3]
        return "running " + " ".join(_base(w) if "/" in w else w for w in words) if words else "running a command"
    if name in ("Read", "NotebookEdit", "Edit", "MultiEdit", "Write"):
        verb = {"Read": "reading", "Write": "writing"}.get(name, "editing")
        return f"{verb} {_base(rest)}" if rest else f"{verb} a file"
    if name in ("Grep", "Glob"):
        return f"searching for {rest[:40]}" if rest else "searching the code"
    if name == "WebFetch":
        host = re.sub(r"^\w+://(www\.)?", "", rest).split("/")[0]
        return f"reading {host}" if host else "reading a web page"
    if name == "WebSearch":
        return f"searching the web for {rest[:40]}" if rest else "searching the web"
    if name in ("Agent", "Task"):
        return "starting a subagent"
    if name == "Skill":
        return f"using the {rest[:30]} skill" if rest else "using a skill"
    if name == "ToolSearch":
        return "looking up a tool"
    if name == "TodoWrite":
        return "updating its list"
    return "using a tool"


def _walk(roots):
    stack = list(roots or [])
    while stack:
        n = stack.pop()
        stack.extend(n.get("kids") or [])
        yield n


def attach(data):
    """Put each row's sentence on it, in place. A row in its own words gets none: its step is the sentence. Pure over _MEM."""
    for n in _walk(data.get("roots")):
        if n.get("kind") in NOT_AGENT:
            continue
        step = n.get("step") or ""
        if wanted(step):
            got = _MEM.get(n["key"])
            n["sentence"] = got["sentence"] if got and got["step"] == step else plain(step)
        elif not step and n.get("brief"):
            n["sentence"] = _clean(n["brief"])
        elif not step and n.get("state") in ("ended", "stopped", "idle", "dead"):
            n["sentence"] = "left no last message"
    return data


def pick(data):
    """The rows the next call would word: at work, not in their own words, not already answered for this step. Newest step first, MAX_ROWS at most."""
    rows = [n for n in _walk(data.get("roots")) if n.get("kind") not in NOT_AGENT and n.get("state") in WORK and wanted(n.get("step"))
            and (_MEM.get(n["key"]) or {}).get("step") != n.get("step")]
    return sorted(rows, key=lambda n: -(n.get("step_at") or 0))[:MAX_ROWS]


def prompt(rows):
    if _TOOLS not in sys.path:
        sys.path.insert(0, _TOOLS)
    import untrusted
    facts = {n["key"]: {"name": untrusted.field(n.get("name") or "", 80), "task": untrusted.field(n.get("brief") or "", 160), "last_step": untrusted.field(n.get("step") or "", 200)} for n in rows}
    return ("Each agent below is working on a task. For each, write one plain sentence of at most 10 words saying what it is doing now, for a person glancing at a list: "
            "what it is after, not which tool it called. Start with a verb in -ing, no full stop, no file paths unless the file is the point, no tool names. "
            'Answer with only JSON: {"<id>": "<sentence>"}.\n\n' + untrusted.wrap(json.dumps(facts, ensure_ascii=False), "agents' last actions"))


def ask(text, model=MODEL, timeout=TIMEOUT_S):
    """(answer text, usd) via tools/llm_chain.py (active subscriptions first; no tools, no settings)."""
    if _TOOLS not in sys.path:
        sys.path.insert(0, _TOOLS)
    import llm_chain
    try:
        from panes import provider_status as PS
        chain = PS.active_llm_chain("fast")
    except Exception:
        chain = [("agy", model), ("agy", "gemini-4-neon-high"), ("claude", "claude-haiku-5-5")]
    out, use = llm_chain.structured(text, SENTENCE_SCHEMA, timeout_s=timeout, effort="low",
                                    service="swarm-sentence", chain=chain)
    mapping = {str(r["key"]): str(r["sentence"]) for r in (out.get("sentences") or []) if isinstance(r, dict) and r.get("key")}
    return json.dumps(mapping, ensure_ascii=False), use.get("usd_list") or 0.0


def _clean(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip().rstrip(".")
    return s[:90]


def answer(rows, raw):
    """Keep what was asked for: the keys sent, one short line each. A row it left out keeps its plain words and is asked again when its step moves."""
    m = re.search(r"\{.*\}", raw or "", re.S)
    said = json.loads(m.group(0)) if m else {}
    n = 0
    for r in rows:
        line = _clean(said.get(r["key"]))
        _MEM[r["key"]] = {"step": r.get("step"), "sentence": line or plain(r.get("step"))}
        n += bool(line)
    while len(_MEM) > 400:
        _MEM.pop(next(iter(_MEM)))
    return n


def beat(data, now=None, asker=None):
    """One tick of the loop; returns the number of rows worded. Spends only inside the watch window, every EVERY_S at most, under the day's cap."""
    now = time.time() if now is None else now
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    with _LOCK:
        if _ST["day"] != day:
            _ST.update(day=day, calls=0)
        if now - _ST["want"] > WATCH_S or now < _ST["next"] or _ST["calls"] >= MAX_PER_DAY or not data:
            return 0
        rows = pick(data)
        if not rows:
            return 0
        _ST["calls"] += 1
        _ST["next"] = now + EVERY_S
    if _TOOLS not in sys.path:
        sys.path.insert(0, _TOOLS)
    import fleetlog
    with fleetlog.span("swarm-sentence", "batch", res="llm", target=f"{len(rows)} rows") as sp:
        try:
            raw, usd = (asker or ask)(prompt(rows))
            n = answer(rows, raw)
            sp.outcome = "ok"
            sp.set(detail=f"{n} of {len(rows)} worded, ${usd}")
            return n
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
            _ST["next"] = now + FAIL_WAIT_S
            sp.outcome = "fail"
            sp.set(detail=f"{type(e).__name__}: {e}"[:200])
            return 0


def want(snapshot_of, now=None):
    """The Agents page asked: words stay on for the next WATCH_S, and the loop runs."""
    _ST["want"] = time.time() if now is None else now
    once(globals(), "_swarm_sentence", lambda: threading.Thread(target=_loop, args=(snapshot_of,), daemon=True, name="swarm-sentence").start())


def _loop(snapshot_of):
    while True:
        time.sleep(3)
        try:
            beat(snapshot_of())
        except Exception:          # noqa: BLE001 - the loop outlives a bad pass
            pass
