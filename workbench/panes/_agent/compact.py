"""Auto-compact slider range (`spec`), `default_for`, `effective`, `flag_value`, `check`, `clamp`, and local server context sizing."""
import os
import time
from urllib.parse import urlsplit

STEP = 1000
MIN_CLOUD = 100_000          # the Claude CLI's own floor for --autocompact, and the Codex adapter's validator's
MIN_LOCAL = 32_768           # Pi keeps 20k recent tokens; below this a compaction leaves no room to work
DEFAULT_CLOUD = 300_000
# Measured model+role optima (16-12, analysis/autocompact-2026-12/QUALITY_DECISION.md):
# Tuple = (worker, surface). Gemini 4 Neon: 200k lazy workers / 300k eager front chats; Claude Opus 5.5: 300k all.
DEFAULT_BY_MODEL = (
    ("gemini-4-neon", (200_000, 300_000)),
    ("claude-opus-5-5", 300_000),
    ("opus", 300_000),
)
WHY_BARE = ("The bare loop sends the whole conversation every turn and has no compaction. "
            "Pick a harness (Claude Code, OpenCode or Pi) for a model that compacts.")


def _int(v):
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def number(s):
    """The stored threshold as a number, or None for default / auto / off."""
    return _int(getattr(s, "autocompact", None))


# ── the local model server ───────────────────────────────────────────────
_SERVER = [0.0, None]


def _served(cfg):
    """`max_model_len` from the server's /v1/models (tools/local_qwen/qwen_context.py): the context it actually
    loaded, which fit_serve.py may have cut below the asked one (22-10: 159,744 of 196,608); None when it does not say."""
    import sys
    from pathlib import Path
    lq = str(Path(__file__).resolve().parents[3] / "tools" / "local_qwen")
    if lq not in sys.path:
        sys.path.insert(0, lq)
    import qwen_context
    from panes._agent import localclaude
    return qwen_context.loaded(cfg["base_url"], localclaude._key(cfg) or "", timeout=1.5)


def server_context():
    """Tokens one request may hold on the model server: what the server says it loaded (/v1/models max_model_len),
    else for a server on this machine the context fit_serve.py got (fit.json, when it ran the live process's asked
    --max-context), the process's --max-context, the profile's (local_speed.MAX_CONTEXT); else None. Cached a few
    seconds. Never the asked size alone: the process argv keeps it after a cut (22-10, Pi's four refusals)."""
    now = time.time()
    ts, cached = _SERVER[0], _SERVER[1]
    if now - ts < 10:
        return cached
    out = None
    try:
        from panes import local_bridge as B
        cfg = B.settings()
        out = _served(cfg)
        host = urlsplit(cfg["base_url"]).hostname or ""
        if out is None and host in ("127.0.0.1", "localhost", "::1"):
            from panes import local_speed as LS
            live = LS.running_args() or {}
            asked = _int(live.get("max_context"))
            fit = LS.fit_state() or {}
            if asked and _int(fit.get("requested_context")) == asked and _int(fit.get("context")):
                out = _int(fit.get("context"))
            else:
                out = asked or int(LS.MAX_CONTEXT)
    except Exception:
        out = None
    _SERVER[:] = [now, out]
    return out


def _output():
    from panes import local_harness as H
    return H.OUTPUT


def local_base():
    """The window the local harnesses are configured with today (host.config.json local.context_window), never
    more than the server loaded."""
    from panes import local_bridge as B
    w, s = int(B.settings()["context_window"]), server_context()
    return min(w, s) if s else w


def local_ceiling():
    """The largest threshold the local server can honour: a request may hold the server's context, and the reply
    needs its output share of it."""
    return max(local_base(), server_context() or 0) - _output()


def local_threshold(s):
    """The pane's auto-compact threshold, lowered to what the server holds now (a threshold set under a bigger load
    would compact too late after a cut), else None."""
    t = number(s)
    return None if t is None else max(1, min(t, local_ceiling()))


def local_window(s):
    """The window a local harness is configured with for this pane: the host's, grown when the threshold asks for
    more room (threshold + the reply's share), never past what the server holds."""
    base = local_base()
    t = local_threshold(s)
    if t is None:
        return base
    return max(base, min(t + _output(), max(base, server_context() or 0)))


def local_reserve(s):
    """Pi's reserveTokens / OpenCode's compaction.reserved for this pane: the window minus the threshold
    (the harness compacts at window - reserve). None = the harness's own default."""
    t = local_threshold(s)
    if t is None:
        return None
    return max(1, local_window(s) - t)


# ── the range ────────────────────────────────────────────────────────────
def _off(why):
    return {"supported": False, "why": why, "min": None, "max": None, "default": None, "step": STEP, "how": ""}


def _range(lo, hi, default, how):
    hi = max(int(hi), 1)
    lo = min(int(lo), hi)
    return {"supported": True, "why": "", "min": lo, "max": hi, "step": STEP,
            "default": max(lo, min(int(default), hi)) if default else None, "how": how}


def _local_range(default, how):
    hi = local_ceiling()
    return _range(MIN_LOCAL, hi, default if default is not None else hi, how)


def spec(s):
    """What the slider may do for this pane's model right now."""
    try:
        from panes import providers
        return providers.get_adapter(getattr(s, "provider", "anthropic")).compact_spec(s)
    except Exception as e:                      # never let the poll fail over a missing catalogue
        return _off("The model's context size is not known yet (" + type(e).__name__ + ").")


def _norm_model(model):
    m = str(model or "").strip().lower()
    if ":" in m:
        m = m.split(":", 1)[1]
    return m.split("@", 1)[0].split("[", 1)[0]


def _is_worker(s):
    try:
        from panes import delegation
        return bool(s is not None and delegation.is_worker(getattr(s, "key", "")))
    except Exception:
        return False


def default_for(model, provider=None, *, role=None, session=None):
    """Model+role default autocompact threshold (int), or None if WB_AGENT_AUTOCOMPACT disables it."""
    env = os.environ.get("WB_AGENT_AUTOCOMPACT")
    if env:
        return None if env.strip() in ("auto", "off") else _int(env)
    m = _norm_model(model)
    for pat, val in DEFAULT_BY_MODEL:
        if m == pat or m.startswith(pat + "-"):
            return (val[0] if (role == "worker" or (role is None and _is_worker(session))) else val[1]) if isinstance(val, tuple) else val
    from panes import agent as A
    return _int(A.AUTOCOMPACT) or DEFAULT_CLOUD


def effective(s, sp=None):
    """The number the gauge measures against, or None (auto, off, a default the CLI owns, or no number). `sp`: spec(s) if
    the caller already has it."""
    sp = sp or spec(s)
    raw = getattr(s, "autocompact", None)
    if not sp["supported"] or str(raw or "") in ("auto", "off"):
        return None
    n = _int(raw)
    if n is not None:
        return max(sp["min"], min(n, sp["max"]))
    from panes import providers
    from panes._agent import localclaude
    if not providers.get_adapter(getattr(s, "provider", "")).caps.supports_default_autocompact or localclaude.is_local(s.model):
        return None                              # the harness's own default, or Codex's (its snapshot says it)
    d = default_for(getattr(s, "model", None), getattr(s, "provider", None), session=s)
    return max(sp["min"], min(d, sp["max"])) if d else None


def flag_value(s):
    """What the Claude CLI's --autocompact gets: a number inside the model's range, or None for no flag."""
    raw = getattr(s, "autocompact", None)
    if str(raw or "") in ("auto", "off"):
        return None
    n = _int(raw) if raw is not None else default_for(getattr(s, "model", None), getattr(s, "provider", None), session=s)
    if n is None:
        return None
    sp = spec(s)
    return max(sp["min"], min(n, sp["max"])) if sp["supported"] else n


def check(s, value):
    """The stored form of a value the page sent, or ValueError saying why not. A number above the model's
    ceiling is pulled down to it; one below the floor is refused (the CLI would)."""
    if value in (None, "", "default"):
        return None
    sp = spec(s)
    if not sp["supported"]:
        raise ValueError(sp["why"])
    if str(value) in ("auto", "off"):
        return str(value)
    n = _int(value)
    if n is None:
        raise ValueError("autocompact must be a number, 'auto' or 'off'")
    if n < sp["min"]:
        raise ValueError(f"autocompact must be at least {sp['min']:,} tokens for this model")
    return str(min(n, sp["max"]))


def clamp(s):
    """Pull a stored number back inside the (new) model's range. Returns (old, new) when it moved, else None."""
    n = number(s)
    sp = spec(s)
    if n is None or not sp["supported"]:
        return None
    m = max(sp["min"], min(n, sp["max"]))
    if m == n:
        return None
    s.autocompact = str(m)
    return n, m
