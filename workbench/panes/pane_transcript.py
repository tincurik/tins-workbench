# -*- coding: utf-8 -*-
"""pane_transcript - another pane's chat by its key or name, in well under a second, for every provider.

"the deep chat took like five minutes to find the orchestrator's transcript, speed that up."
The Deep Chat pane (agy) knew the key `wb-example123` and still spent 4.7 min and 12 tool rounds grepping
~/.claude/projects (gigabytes), then reading the agy `transcript.jsonl`, whose texts are truncated. Nothing told it
that every pane's key names two files:

    ~/.claude/workbench-agent/<key>.meta.json   provider + sid (+ name, model)
    ~/.claude/workbench-agent/<key>.jsonl       the Workbench's own event log of the pane (all providers)

and that the sid names the provider's native transcript:

    anthropic  ~/.claude/projects/*/<sid>.jsonl
    google     ~/.gemini/antigravity-cli/brain/<sid>/.system_generated/logs/transcript_full.jsonl
               (transcript.jsonl beside it cuts long texts)
    openai     ~/.codex/{sessions,archived_sessions}/YYYY/MM/DD/rollout-*-<sid>.jsonl
    local      no native file; the event log is the record

The messages come from the end of a file read backwards in chunks, so a 300 MB transcript costs its last few
hundred KB. A Claude pane's event log holds little of the dialogue, so its messages come from the native
transcript; every other provider's (and a Claude pane whose transcript lives on another host) from the event log.

    python workbench/panes/transcripts.py pane wb-example123        # last 12 messages + the file paths
    python workbench/panes/transcripts.py pane "first mate" -n 30         # by name (newest pane that matches)
    python workbench/panes/transcripts.py pane <key> --path               # only the transcript path
    python workbench/panes/transcripts.py panes                           # recent panes: key, provider, name
"""
import json
import os
import re
import time
from pathlib import Path

HOME = Path.home()
CHUNK = 256 * 1024
MAX_BYTES = 24 * 1024 * 1024        # a tail that never reaches N messages stops here, not at the start of 300 MB
NAME_SCAN = 600                     # newest meta files a name lookup reads (3 000+ exist; the panes the owner talks to are new)
_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,80}")
_SID = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]{5,63}")
_STRIP = [re.compile(p, re.S) for p in (
    r"<system-reminder>.*?</system-reminder>", r"<CONTEXT_SUMMARY>.*?</CONTEXT_SUMMARY>",
    r"<environment_context>.*?</environment_context>", r"<user_instructions>.*?</user_instructions>",
    r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", r"</?USER_REQUEST>", r"</?pasted_content[^>]*>")]
# What the Workbench puts in front of a prompt (gemini_session / openai_session preambles, turns.py): the reader
# wants the words after it. The last "[from " or "[Workbench session] ..." line marks where the message begins.
_START = re.compile(r"^\[(?:from [^\]\n]*|Workbench session\][^\n]*)\]?[^\n]*\n", re.M)


def state_dir():
    try:
        import core                                       # the host config can move the state dir
        p = core.HOST["paths"].get("agent_state")
        if p:
            return Path(p)
    except Exception:
        pass
    return HOME / ".claude" / "workbench-agent"


def _meta(path):
    try:
        with open(path, encoding="utf-8") as f:
            m = json.load(f)
        return m if isinstance(m, dict) else None
    except (OSError, ValueError):
        return None


def _metas(sd):
    """[(mtime, key, path)] of every meta file, newest first. A pane closed between the listing and its stat is left out."""
    out = []
    with os.scandir(sd) as it:
        for e in it:
            if e.name.endswith(".meta.json"):
                try:
                    out.append((e.stat().st_mtime, e.name[:-10], e.path))
                except OSError:
                    continue
    return sorted(out, reverse=True)


def recent(limit=20, workers=False, sd=None):
    """The newest panes by their meta's mtime: [(mtime, key, meta)]; workers (name "worker: ...") only on request."""
    sd = Path(sd or state_dir())
    out = []
    try:
        files = _metas(sd)
    except OSError:
        return out
    for mt, key, p in files[:max(limit * 8, NAME_SCAN)]:
        m = _meta(p)
        if m is None or (not workers and str(m.get("name") or "").startswith("worker:")):
            continue
        out.append((mt, key, m))
        if len(out) >= limit:
            break
    return out


def resolve(ref, sd=None):
    """(key, meta) for a pane key, a session id (or its 8+ char prefix) or a name/title substring; None if nothing.

    A key is one stat. A name or sid reads the newest NAME_SCAN metas, newest first: an exact name wins at once,
    else the newest substring match."""
    sd = Path(sd or state_dir())
    ref = (ref or "").strip()
    if not ref:
        return None
    if _KEY.fullmatch(ref) and ".." not in ref:
        m = _meta(sd / f"{ref}.meta.json")
        if m is not None:
            return ref, m
    low = ref.lower()
    try:
        files = _metas(sd)[:NAME_SCAN]
    except OSError:
        return None
    sidlike = len(ref) >= 8 and re.fullmatch(r"[0-9a-fA-F-]+", ref)
    loose = None
    for _, key, p in files:
        m = _meta(p)
        if m is None:
            continue
        name = str(m.get("name") or "").lower()
        if sidlike and str(m.get("sid") or "").lower().startswith(low):
            return key, m
        if name == low:
            return key, m
        if loose is None and (low in name or low in str(m.get("title") or "").lower() or low in key.lower()):
            loose = (key, m)
    return loose


def native_path(provider, sid, cwd=None):
    """The provider's own transcript for a session id, or None (local panes have none)."""
    if not sid or not _SID.fullmatch(sid):
        return None
    from . import providers
    return providers.get_adapter(provider or "anthropic").transcript_path(sid, cwd=cwd, home=HOME)


def lines_back(path, max_bytes=MAX_BYTES):
    """Every non-empty line of a file, newest first, reading CHUNK bytes at a time from the end."""
    with open(path, "rb") as f:
        pos = f.seek(0, 2)
        buf, read = b"", 0
        while True:
            parts = buf.split(b"\n")
            buf = parts[0]                                  # possibly a partial line: wait for the chunk before it
            for raw in reversed(parts[1:]):
                if raw.strip():
                    yield raw
            if pos == 0 or read >= max_bytes:
                if pos == 0 and buf.strip():
                    yield buf
                return
            n = min(CHUNK, pos)
            pos -= n
            f.seek(pos)
            data = f.read(n)
            read += len(data)
            buf = data + buf


def clean(text):
    text = str(text or "")
    for rx in _STRIP:
        text = rx.sub("", text)
    starts = list(_START.finditer(text))
    if starts:
        last = starts[-1]
        rest = text[last.end():]
        if last.group(0).startswith("[from "):
            rest = last.group(0) + rest                     # keep "[from the owner · PC]": it says who spoke
        text = rest
    return text.strip()


def _ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _claude_msg(o):
    """(who, text, t) for a Claude Code transcript row that is a typed prompt or a reply's text; None otherwise."""
    t = o.get("type")
    if t not in ("user", "assistant") or o.get("isSidechain") or o.get("isMeta") or o.get("isCompactSummary"):
        return None
    c = (o.get("message") or {}).get("content")
    if isinstance(c, str):
        parts = [c]
    elif isinstance(c, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return None
        parts = [b.get("text") or "" for b in c if isinstance(b, dict) and b.get("type") == "text"]
    else:
        return None
    text = clean("\n".join(parts))
    if not text or text == "[quiet]" or text.startswith("<command-") or text.startswith("<local-command"):
        return None
    return ("chat" if t == "assistant" else "user"), text, _ts(o.get("timestamp"))


def _event_msg(o):
    """(who, text, t) for a Workbench event-log row that is a prompt or a reply's text; None otherwise."""
    kind = o.get("kind")
    if kind not in ("user", "text") or o.get("parent") or o.get("unseen") or o.get("by") in ("server", "cli"):
        return None
    text = clean(o.get("text"))
    if not text or text == "[quiet]":
        return None
    who = "chat" if kind == "text" else "tin" if o.get("by") in ("tin", "relay") else str(o.get("by") or "user")
    return who, text, _ts(o.get("t") or o.get("at"))


def tail(path, n=12, parse=_event_msg, max_bytes=MAX_BYTES):
    """The last n messages of a JSONL file, oldest first."""
    out = []
    for raw in lines_back(path, max_bytes):
        if b'"text"' not in raw and b'"content"' not in raw:
            continue                                        # skip a big tool row without parsing it
        try:
            o = json.loads(raw)
        except ValueError:
            continue
        m = parse(o) if isinstance(o, dict) else None
        if m:
            out.append(m)
            if len(out) >= n:
                break
    return out[::-1]


def lookup(ref, n=12, sd=None):
    """Everything a reader needs about one pane: who it is, its files and its last n messages. None if unknown."""
    sd = Path(sd or state_dir())
    hit = resolve(ref, sd)
    if hit is None:
        return None
    key, m = hit
    provider = m.get("provider") or "anthropic"           # metas older than the provider field are Claude panes
    sid = m.get("sid") or m.get("cid") or ""
    native = native_path(provider, sid, m.get("cwd"))
    log = sd / f"{key}.jsonl"
    log = log if log.is_file() else None
    from . import providers
    msgs, source = [], None
    if providers.get_adapter(provider).caps.supports_replay_page and native is not None:
        msgs, source = tail(native, n, _claude_msg), native
    if not msgs and log is not None:
        msgs, source = tail(log, n, _event_msg), log
    try:
        updated = (sd / f"{key}.meta.json").stat().st_mtime
    except OSError:
        updated = None
    return {"key": key, "name": m.get("name") or "", "title": m.get("title") or "", "provider": provider,
            "model": m.get("model") or "", "sid": sid, "updated": updated,
            "native": str(native) if native else None, "events": str(log) if log else None,
            "source": str(source) if source else None,
            "msgs": [{"who": w, "text": t, "at": at} for w, t, at in msgs]}


def _when(t):
    return time.strftime("%d-%m %H:%M", time.localtime(t)) if t else "?"


def show(info, chars=1500):
    lines = [f"{info['key']}  {info['provider']}  {info['model']}  {info['name'] or info['title']}  "
             f"(updated {_when(info['updated'])})",
             f"  transcript: {info['native'] or '(none on this host)'}",
             f"  event log:  {info['events'] or '(none)'}",
             f"  messages from: {info['source'] or '(nothing readable)'}", ""]
    for m in info["msgs"]:
        text = m["text"]
        if chars and len(text) > chars:
            text = text[:chars] + f" ...[{len(text) - chars} more chars; --chars 0 for all]"
        lines.append(f"=== {_when(m['at'])} {m['who']} ===")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)
