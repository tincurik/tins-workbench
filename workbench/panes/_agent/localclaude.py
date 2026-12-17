"""Claude Code running against the local model (The owner, 2026-10-09).

The Local provider is a bare tool loop. This is the other route to the same server: the real Claude
Code CLI, pointed at the llama-server `/v1/messages` endpoint, with its own tools, subagent-free
prompt and auto-compaction. The picker offers it as one more Claude model, `local-claude`; the CLI is
spawned with `--model local-model` and a few environment variables (`env()`), and the session skips
what only makes sense against the real account: the delegation rule, the model/account lists the
`initialize` reply would write into the shared caps file, `--effort` and `--autocompact` (the CLI
accepts 100k-1M there; the server's window is smaller, so `CLAUDE_CODE_AUTO_COMPACT_WINDOW` carries it).
Picked by the quick bake-off in analysis/desktop/local_qwen/bakeoff/ (tools/local_qwen/harness/claude).
"""
import os
from pathlib import Path
from urllib.parse import urlsplit

import host_config

MODEL = "local-claude"        # the picker's id; never passed to the CLI
LEAN = "local-claude-lean"    # the same with tools cut to LEAN_TOOLS (bake-off harness claude-lean)
LEAN_TOOLS = "Bash,Read,Edit,Write,Glob,Grep"
CLI_MODEL = "local-model"     # what the server serves
KEY_FILE = Path(host_config.ROOT) / ".workbench" / "model.key"


def is_local(model):
    return str(model or "") in (MODEL, LEAN)


def tools(model):
    """The --tools cut for this picker id, or None for the CLI's full set."""
    return LEAN_TOOLS if str(model or "") == LEAN else None


def settings():
    return host_config.load()["local"]


def enabled():
    return bool(settings().get("enabled"))


def window():
    """Tokens the server holds per request: the gauge's size and the CLI's compaction window. The host's window,
    never more than the server loaded (compact.local_base)."""
    try:
        from panes._agent import compact
        return compact.local_base()
    except Exception:
        return int(settings().get("context_window") or 65536)


def output_cap(w=None):
    """CLAUDE_CODE_MAX_OUTPUT_TOKENS: the harness output cap Pi and OpenCode panes get (local_harness.OUTPUT), held under
    half the window `w` (default window()). Not host.config.json local.max_tokens: that caps the bare Local provider's
    completions, and at 8192 it cut a long Claude Code answer with a harness error (24-10; burn 2026-10-25
    local-pane-8192-cap)."""
    from panes import local_harness as H
    w = window() if w is None else int(w)
    return max(1, min(H.OUTPUT, w // 2))


def row(model=MODEL):
    """A picker entry, shaped like a Claude catalogue row. `harness` lets the page fold every local-Qwen
    entry into one row with a Harness setting (panes/local_harness.py)."""
    cfg = settings()
    lean = model == LEAN
    return {"value": model, "displayName": "Qwen 27B local (Claude Code" + (" lean)" if lean else ")"),
            "description": f"{cfg['model']} on this machine, through the Claude Code harness"
                           + (f" with {LEAN_TOOLS.count(',') + 1} tools" if lean else "")
                           + f" · {window() // 1024}k context, auto-compacts",
            "supportsEffort": False, "supportedEffortLevels": [], "defaultEffort": None,
            "context_window": window(), "harness": "claude-lean" if lean else "claude"}


def with_row(models):
    """A Claude catalogue plus the local entries, when the local server is configured."""
    models = list(models or [])
    if enabled():
        have = {m.get("value") for m in models}
        models += [row(m) for m in (MODEL, LEAN) if m not in have]
    return models


def _key(cfg):
    key = os.environ.get(cfg.get("api_key_env") or "WB_LOCAL_API_KEY", "")
    if not key:
        try:
            key = KEY_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            key = ""
    return key


def base_url():
    """The server root: the Local provider's base_url without its /v1."""
    u = urlsplit(settings()["base_url"])
    return f"{u.scheme}://{u.netloc}"


def env(compact=None):
    """Environment for the CLI process. The key is the server's bearer key, sent as the API key.
    `compact`: the pane's auto-compact threshold (compact.py), else the configured window."""
    cfg = settings()
    w = compact or window()
    m = cfg["model"]
    return {
        "ANTHROPIC_BASE_URL": base_url(),
        "ANTHROPIC_API_KEY": _key(cfg),
        "ANTHROPIC_MODEL": m,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": m,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": m,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": m,
        "ANTHROPIC_SMALL_FAST_MODEL": m,
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(w),
        "WB_QWEN_CALLER": "pane:local-claude",        # the gate serves panes (ondemand/gate.py, 23-10-2026)
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(output_cap()),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "MAX_THINKING_TOKENS": "0",      # the server answers with thinking off; its /v1/messages rejects display "updates"
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_COST_WARNINGS": "1",
        "DISABLE_PROMPT_CACHING": "1",
    }
