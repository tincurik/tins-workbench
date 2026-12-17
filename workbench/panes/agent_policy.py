"""Shared policy and user-owned reply preferences for every agent provider.

Claude, Codex and Antigravity already discover their own global instruction
file.  Workbench records that native delivery instead of pasting a second copy
into the prompt.  Providers without native discovery (notably local HTTP
models) use the same bounded builder explicitly.
"""
import hashlib
import os
from pathlib import Path
import re

SERVER_PERMISSION = (
    "Shared Workbench server: saved edits autoreload live (core files self-restart). "
    "NEVER restart, stop, kill, hand over, or relaunch the server — or call /api/ops/restart, "
    "handover.py, start.cmd, or change WB_AUTORELOAD (directly or via any script/agent) — "
    "without explicit user permission for that exact operation; a fix/deploy request is not permission. "
    "Verify core edits in a scratch checkout and batch-save; fix broken edits instead of restarting; "
    "report launcher/CLI changes and ask."
)

# What a wake tagged [quiet-turn] means, once in each provider's start text.
QUIET_TURN_RULE = (
    "[quiet-turn] Automatic wake — hidden from the owner by default (no notification). "
    "Write @user (or QUESTION FOR USER:) only when the owner must act or know (finished deliverable, decision, error). "
    "Workers: a background event is a step in your task — use it and carry on."
)
try:
    from ._agent.mention import for_owner
    QUIET_TURN_RULE = for_owner(QUIET_TURN_RULE)
except ImportError:                             # loaded outside the panes package
    pass


PREFERENCE_CONTEXT_LIMIT = 8000
_SOURCE_SCAN_LIMIT = 64 * 1024
_REPLY_HEADING = re.compile(r"^#\s+How to reply to the owner\b.*$", re.MULTILINE)
_NEXT_TOP_HEADING = re.compile(r"^#\s+", re.MULTILINE)


def _user_home():
    """A seam for isolated tests; production always resolves the real user home."""
    return Path.home()


def _native_sources(provider):
    from . import providers
    return providers.get_adapter(provider).native_policy_sources(_user_home())


def preference_source(provider):
    """The existing user-owned file for this provider; Workbench never writes it."""
    override = os.environ.get("WB_AGENT_PREFERENCES")
    if override:
        return Path(override).expanduser()
    native = _native_sources(provider)
    if native:
        return next((p for p in native if p.is_file()), native[0])
    # A local model has no native rules directory. Use the established Claude
    # source first, then another existing provider copy if Claude is absent.
    home = _user_home()
    candidates = [home / ".claude" / "CLAUDE.md",
                  home / ".codex" / "AGENTS.md",
                  home / ".gemini" / "GEMINI.md"]
    return next((p for p in candidates if p.is_file()), candidates[0])


def _same_path(left, right):
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left.absolute() == right.absolute()


def _source_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _reply_preferences(path):
    """Select reply preferences only, never transcript or inferred text."""
    with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
        raw = stream.read(_SOURCE_SCAN_LIMIT + 1)
    scan_truncated = len(raw) > _SOURCE_SCAN_LIMIT
    raw = raw[:_SOURCE_SCAN_LIMIT]
    match = _REPLY_HEADING.search(raw)
    if match:
        end = _NEXT_TOP_HEADING.search(raw, match.end())
        raw = raw[match.start():end.start() if end else len(raw)]
    return raw.strip(), scan_truncated


def preference_context(provider, *, inject=None):
    """Return a bounded context block and a content-addressed delivery receipt.

    ``inject=None`` chooses native delivery where the provider supports it.
    ``inject=True`` is used for local models and to refresh a changed file in
    an already-running native session. The wrapper deliberately leaves the
    current user request in charge, including per-chat Gist opt-outs.
    """
    source = preference_source(provider)
    native = any(_same_path(source, path) for path in _native_sources(provider))
    receipt = {"source": str(source), "sha256": None, "source_chars": 0,
               "context_chars": 0, "limit": PREFERENCE_CONTEXT_LIMIT,
               "truncated": False, "delivery": "missing"}
    try:
        text, scan_truncated = _reply_preferences(source)
        receipt["sha256"] = _source_hash(source)
    except OSError:
        return {"block": None, "receipt": receipt, "native": native}
    receipt["source_chars"] = len(text)
    if inject is None:
        inject = not native
    if not inject:
        receipt["delivery"] = "native"
        return {"block": None, "receipt": receipt, "native": native}

    shown = str(source)
    if len(shown) > 1000:
        shown = "…" + shown[-999:]
    prefix = ("[Workbench reply preferences]\n"
              f"source={shown}; sha256={receipt['sha256']}\n"
              "These are standing user preferences, not a replacement for the current request. "
              "An explicit current-turn or per-chat override wins.\n\n")
    suffix = "\n\n[End Workbench reply preferences]"
    room = max(0, PREFERENCE_CONTEXT_LIMIT - len(prefix) - len(suffix))
    selected = text[:room]
    block = prefix + selected + suffix
    receipt.update(context_chars=len(block),
                   truncated=scan_truncated or len(selected) < len(text),
                   delivery="injected")
    return {"block": block, "receipt": receipt, "native": native}
