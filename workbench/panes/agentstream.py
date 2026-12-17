# -*- coding: utf-8 -*-
"""agentstream — one line of the CLI's stream-json becomes flat events.

Lifted out of panes/agent.py on 2026-09-06, the first of the six seams mapped
the day before. Everything here is a PURE function of its arguments: no session
state, no process, no socket, no thread. That is why it went first — the worst a
bad lift here can do is fail to import, which the probes catch in seconds.

It exports no PANE and no ROUTES, so the server imports it and mounts nothing
(PANE_CONTRACT.md: a module with ROUTES and no PANE is a service; one with
neither is a library). panes/agent.py imports what it needs by name.

The constants that live here are the ones only this code reads. MAX_TEXT and
SUBAGENT_TOOLS stayed in agent.py because the session class reads them too, and
a constant should live where it is shared rather than where it was first used.
The pasted-image helpers that rode along with this lift moved on to
panes/agentshots.py on 2026-09-09 (seam 3); they were never stream normalising.
"""
import difflib
import json
import os
import re

import core

MAX_DIFF = 400           # diff lines kept per file edit
MAX_TOOL = 8000          # per tool input / tool result

# ── normalising the stream ────────────────────────────────────────────
# One line of stream-json becomes zero or more flat events the browser can
# render without knowing anything about the Anthropic message schema.

_SUMMARY_KEY = {
    "Bash": "command", "PowerShell": "command", "Read": "file_path",
    "Write": "file_path", "Edit": "file_path", "NotebookEdit": "notebook_path",
    "Glob": "pattern", "Grep": "pattern", "Task": "description",
    "Agent": "description", "WebFetch": "url", "WebSearch": "query",
    "Skill": "skill", "SendMessage": "message",
}
_FALLBACK_KEYS = ("command", "file_path", "path", "pattern", "query", "url",
                  "prompt", "description", "text")
# The two tools that spawn a subagent. Their tool_use id becomes the
# parent_tool_use_id on everything the subagent emits.
_PEER = re.compile(r"This session is ([A-Za-z0-9][\w.-]{0,40}) \[")
SUBAGENT_TOOLS = {"Task", "Agent"}


_LINK = re.compile(r"(?:https?://|www\.)(\S+)|<[^>\n]{1,300}>")


def _title(prompt, cap=40, words=6):
    """A pane header's label until Claude names the chat (Session._head_title reads the transcript's
    ai-title): the first prompt's opening words, links and tags left out, at most six words and 40
    characters ("stop giving agent panes titles=my first question"). Codex, Gemini and
    local chats have no ai-title and keep this one; asking a model would bill the user for a label.
    """
    raw = str(prompt)
    t = " ".join(_LINK.sub(" ", raw).split())
    if not t:              # a bare link: name its site ("x.com link")
        m = _LINK.search(raw)
        host = m.group(1).split("/")[0] if m and m.group(1) else ""
        return f"{host} link" if host else " ".join(raw.split())[:cap]
    w = t.split(" ")
    cut = " ".join(w[:words])
    if len(cut) > cap:
        sp = cut[:cap].rfind(" ")
        cut = cut[:sp] if sp > cap * 0.5 else cut[:cap]
    elif len(w) <= words:
        return cut
    return cut.rstrip(" ,.;:-?!…") + "…"


def _one_line(v, cap=220):
    s = " ".join(str(v).split())
    return s[:cap] + ("…" if len(s) > cap else "")


def _summary(name, inp):
    """One line describing what this tool call is about to do."""
    if not isinstance(inp, dict):
        return _one_line(inp)
    if name == "TodoWrite":
        todos = inp.get("todos")
        return f"{len(todos) if isinstance(todos, list) else 0} items"
    v = inp.get(_SUMMARY_KEY.get(name, ""), None)
    if v is None:
        for k in _FALLBACK_KEYS:
            if k in inp:
                v = inp[k]
                break
    if v is None:
        if not inp:
            return ""
        v = ", ".join(f"{k}={_one_line(x, 40)}" for k, x in list(inp.items())[:3])
    return _one_line(v)


def _pretty(obj):
    try:
        s = json.dumps(obj, indent=2, ensure_ascii=False, default=str)
    except Exception:
        s = str(obj)
    return s[:MAX_TOOL] + ("\n… truncated" if len(s) > MAX_TOOL else "")


def _flat(content):
    """tool_result content is either a string or a list of content blocks."""
    if isinstance(content, str):
        s = content
    elif isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                parts.append(str(b.get("text") or f"[{b.get('type', 'block')}]"))
            else:
                parts.append(str(b))
        s = "\n".join(parts)
    else:
        s = "" if content is None else str(content)
    return s[:MAX_TOOL] + ("\n… truncated" if len(s) > MAX_TOOL else "")


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _difflines(old, new, a="before", b="after"):
    """A unified diff as tagged lines WITH line numbers.

    The numbers come from the hunk headers, so the browser renders a real
    gutter instead of guessing — and never has to parse a diff itself.
    """
    out = []
    o = n = 0
    gen = difflib.unified_diff(old.splitlines(), new.splitlines(),
                               fromfile=a, tofile=b, lineterm="", n=3)
    for i, ln in enumerate(gen):
        if i < 2:                                   # ---/+++ headers
            continue
        if len(out) >= MAX_DIFF:
            out.append({"op": "~", "text": "… diff truncated"})
            break
        m = _HUNK.match(ln)
        if m:
            o, n = int(m.group(1)), int(m.group(2))
            out.append({"op": "@", "text": ln})
            continue
        op = ln[:1]
        body = ln[1:] if op in "+- " else ln
        if op == "-":
            out.append({"op": "-", "text": body, "o": o}); o += 1
        elif op == "+":
            out.append({"op": "+", "text": body, "n": n}); n += 1
        else:
            out.append({"op": " ", "text": body, "o": o, "n": n}); o += 1; n += 1
    return out


def _edit_diff(name, inp, cwd):
    """A readable diff for an Edit/Write, plus a path the shell can open.

    Write is diffed against what is on disk RIGHT NOW, which is correct: the
    event is emitted when the tool is requested, before it has written.
    """
    if not isinstance(inp, dict):
        return None
    fp = inp.get("file_path") or inp.get("notebook_path")
    if not fp:
        return None
    rel, disk = None, None
    try:
        # Every user-supplied path through core.safe, even one the CLI made up:
        # a diff must never read outside the project it belongs to.
        rel = os.path.relpath(str(fp), str(cwd))
        p = core.safe(cwd, rel)
        rel = rel.replace("\\", "/")
        if p.is_file() and p.stat().st_size < 2_000_000:
            disk = p.read_text(encoding="utf-8", errors="replace")
    except (ValueError, OSError):
        rel = None

    if name == "Edit":
        old, new = inp.get("old_string"), inp.get("new_string")
        if old is None or new is None:
            return None
        lines = _difflines(str(old), str(new))
    elif name == "Write":
        new = inp.get("content")
        if new is None:
            return None
        lines = _difflines(disk or "", str(new),
                           "on disk" if disk is not None else "new file", "written")
    else:
        return None
    if not lines:
        return None
    return {"path": str(fp), "rel": rel, "lines": lines,
            "add": sum(1 for l in lines if l["op"] == "+"),
            "del": sum(1 for l in lines if l["op"] == "-"),
            # "created" must mean the file did not exist — NOT that we declined
            # to look because it lives outside the project. An Edit always has
            # an existing target, so it can never be a new file.
            "created": name == "Write" and rel is not None and disk is None,
            "outside": rel is None}


def _usage(u):
    u = u if isinstance(u, dict) else {}
    return {"tok_in": u.get("input_tokens") or 0,
            "tok_out": u.get("output_tokens") or 0,
            "cache_read": u.get("cache_read_input_tokens") or 0,
            "cache_write": u.get("cache_creation_input_tokens") or 0}


# Families whose window is 1M although the catalogue's description does not say so: every saved Sonnet and Fable
# session measured 1,000,000 (341 and 19 of them, 05-11), Haiku 200,000. Without this an unmeasured pane clamped the
# 300k autocompact to 200k until its first turn (blind review of fd79bb95).
_MEASURED_1M = ("sonnet", "fable", "mythos")


def _is_measured_1m(*ids):
    return any(f in str(i or "").lower() and "haiku" not in str(i or "").lower() for i in ids for f in _MEASURED_1M)


def _window_for(models, want):
    """The context window the CLI would give this model, before it says so.

    `contextWindow` only arrives with the first turn's `result`, so a brand new
    conversation had nothing to show but the 200k default — and read as though
    the workbench had lost the million-token window ("why does the ctx say the
    max is 200k", 2026-09-02). The model catalogue already carries the answer:
    a 1M model resolves to an id ending `[1m]` and says so in its description.
    """
    want = str(want or "default")
    for m in models or []:
        if isinstance(m, dict) and want in (m.get("value"), m.get("resolvedModel")):
            rm = str(m.get("resolvedModel") or "").lower()
            desc = str(m.get("description") or "").lower()
            return 1000000 if "[1m]" in rm or "1m context" in desc or _is_measured_1m(m.get("value"), rm) else 200000
    # The catalogue misses on a fresh cell — /api/agent/caps has not answered
    # yet, or the id was typed rather than picked — and the gauge then read
    # "/200k" for a million-token model for the whole first turn (user,
    # 2026-09-05). The id itself already says so, so trust it: `[1m]` is the
    # CLI's own suffix for the long-context variant.
    if "[1m]" in want.lower() or _is_measured_1m(want):
        return 1000000
    return None


AGY_CACHE_TTL = 300      # default agy implicit prompt-cache TTL (~5m eviction cliff; asubedi 19-11)
AGY_NEON_TTL = 1800      # empirical gemini-4-neon implicit cache TTL on this machine (23-11: 30/31 hits 5m-32.7m, 0/3 at 6.7h+)


def _agy_default_ttl(model=None):
    raw = os.environ.get("WB_AGY_TTL_S")
    if raw:
        try:
            v = int(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    if model and "neon" in str(model).lower():
        return AGY_NEON_TTL
    return AGY_CACHE_TTL


def _cache_ttl(u, provider=None, model=None):
    """How long this request's prompt cache lives, in seconds, or None.

    MEASURED, never assumed for Anthropic. The window is not a property of the
    model — it is a property of the request, and the CLI's own choice of it
    moves: a subscription session runs on the one-hour cache and drops to the
    five minute one in usage overage, which no table of models could tell you.
    The response says which was written, in `cache_creation`, and that is the
    whole difference between "you have four minutes" and "you have an hour".

    A turn that only READS the cache writes nothing here and returns None: the
    caller keeps the window it already knew, and restarts the clock, because a
    read renews the entry as surely as a write does.

    For Antigravity (`provider == "google"`, or an agy usage payload carrying
    `cache_read_tokens` without Anthropic's `cache_creation`), implicit caching
    defaults to ~5m (`AGY_CACHE_TTL`) except models empirically measured longer
    (`gemini-4-neon`: `AGY_NEON_TTL`, adapted by precold.agy_ttl from live telemetry).
    """
    from . import providers
    if providers.get_adapter(provider).caps.supports_implicit_cache_ttl:
        return _agy_default_ttl(model)
    cc = u.get("cache_creation") if isinstance(u, dict) else None
    cc = cc if isinstance(cc, dict) else {}
    if cc.get("ephemeral_1h_input_tokens"):
        return 3600
    if cc.get("ephemeral_5m_input_tokens"):
        return 300
    if isinstance(u, dict) and "cache_read_tokens" in u and "cache_creation" not in u:
        return _agy_default_ttl(model)
    return None
