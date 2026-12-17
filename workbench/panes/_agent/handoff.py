"""Portable mid-thread provider switch handoff (Wave W9: backed by limit_recovery.build_portable_handoff)."""
import json
import re

import core

from .. import agent as A, providers
from . import limit_recovery as LR
from .routes import _key_400

GISTS = 3
TAIL = 2 * 1024 * 1024
DEFAULT_TOKEN_CAP = LR.DEFAULT_HANDOFF_TOKENS
_GIST = re.compile(r"^\s*\**\s*Gist\s*\**\s*:\s*\**\s*(\S.*?)\s*$", re.I)


def _gists(texts, n=GISTS):
    """The last n Gist lines in these replies, oldest first, markdown left as written."""
    out = []
    for t in texts:
        for line in str(t or "").splitlines():
            m = _GIST.match(line)
            if m:
                out.append(m.group(1))
    return out[-n:]


def _claude_texts(path):
    """Assistant text blocks from the end of a Claude transcript."""
    out = []
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - TAIL))
            raw = f.read()
    except OSError:
        return out
    for line in raw.splitlines():
        if b"Gist" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        out += [b.get("text", "") for b in msg["content"] if isinstance(b, dict) and b.get("type") == "text"]
    return out


def _session_file(s):
    return providers.get_adapter(s.provider).handoff_args(s.sid, s.cwd, log=getattr(s, "log", None))["session_file"]


def _export(sid):
    index = core.WS / "registry" / "transcripts.jsonl"
    if not sid or not index.is_file():
        return None
    try:
        with open(index, encoding="utf-8") as f:
            for line in f:
                if sid not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                nids = r.get("native_ids")
                if sid != r.get("sid") and not (isinstance(nids, list) and sid in nids):
                    continue
                rel = str(r.get("path") or "")
                for p in (core.WS / rel).with_suffix(".md"), core.WS / rel:
                    if rel and p.is_file():
                        return p
    except OSError:
        pass
    return None


def _title(s):
    if s.name:
        return s.name
    try:
        row = next((r for r in A._provider_past(s, auto=True) if r.get("id") == s.sid), None) if s.sid else None
    except Exception:
        row = None
    return (row or {}).get("title") or s.title or ""


def _events(s):
    evs = getattr(s, "events", None)
    if not evs:
        return []
    lock = getattr(s, "lock", None)
    if lock is not None:
        with lock:
            snap = list(evs)
    else:
        snap = list(evs)
    return [e for e in snap if isinstance(e, dict)]


def _session_messages(s):
    msgs = []
    for e in _events(s):
        kind = str(e.get("kind") or "")
        text = str(e.get("text") or "").strip()
        if kind in ("user", "text", "assistant") and text:
            msgs.append({"role": "user" if kind == "user" else "assistant", "text": text})
    return msgs


def brief(s, *, token_cap=DEFAULT_TOKEN_CAP):
    """{title, transcript, gists, text, portable}: the new chat's composer text (16k portable handoff)."""
    title = _title(s).strip() or "untitled"
    adapter = providers.get_adapter(s.provider)
    path = _export(s.sid) or _session_file(s)
    texts = []
    if path and adapter.caps.supports_replay_page and path.suffix == ".jsonl":
        texts = _claude_texts(path)
    if not _gists(texts):
        texts = [e.get("text", "") for e in _events(s) if e.get("kind") == "text"]
    gists = _gists(texts)
    try:
        from panes import local_harness
        hid = local_harness.of(getattr(s, "model", None))
    except Exception:
        hid = None
    name = f"{local_harness.label(hid)} (local model)" if hid else adapter.display_name
    lines = [
        f'This starts from a {name} chat, "{title}". '
        "It is a new chat: none of that chat is in your context.",
        f"Its transcript: {path}" if path else "Its transcript was not found on disk.",
    ]
    if gists:
        lines.append("Where it ended (its last Gist lines):")
        lines += ["- " + g for g in gists]
    msgs = _session_messages(s)
    portable = LR.build_portable_handoff(
        msgs, token_cap=token_cap, title=title, transcript=str(path) if path else None,
    ) if msgs else ""
    text = "\n".join(lines) + ("\n\n" + portable if portable else "\n\n")
    return {"title": title, "transcript": str(path) if path else None, "gists": gists,
            "portable": portable, "token_cap": token_cap, "text": text}


@_key_400
def _handoff(q):
    """GET: other providers' models + 16k portable handoff text + transition policy."""
    s = A._get(A._pid(q), A._key(q))
    shown, _ = A._offered()
    try:
        from panes import local_harness
        mine = bool(local_harness.of(s.model))
    except Exception:
        mine = False
    models = []
    for m in shown:
        if m.get("value") == "default":
            continue
        if m.get("provider") != s.provider or bool(m.get("harness")) != mine:
            tr = LR.decide_transition(s.provider, m.get("provider"), getattr(s, "model", None), m.get("value"))
            models.append(dict(m, transition=tr))
    return {"provider": s.provider, "from": providers.get_adapter(s.provider).display_name, "models": models,
            **brief(s, token_cap=DEFAULT_TOKEN_CAP)}
