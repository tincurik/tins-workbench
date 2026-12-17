"""Provider catalogues, saved sessions and model/effort defaults."""
import importlib
import json
import os
import re
import threading
from pathlib import Path

from .. import agent as A, providers

# One tracked file decides which models every picker offers (# "i had already changed that before so idk why we keep reverting"). The CLI's
# own list changes with every update; this one changes only when edited.
ALLOW_FILE = Path(__file__).resolve().parents[2] / "models.allow.json"
_ALLOW = {"seen": None, "lists": None, "error": None}
_ALLOW_LOCK = threading.Lock()
_KEPT_LOCK = threading.Lock()
_KEPT_MAX = 32


def _models_out(models):
    """The Claude catalogue as the pane names it: duplicates dropped, the Opus
    aliases relabelled as the Opus 5.5 they spawn. Which entries are offered
    is `_allowed`'s call, not this one's; `window()` reads every entry."""
    if not models:
        return []                        # no handshake yet: the caller's own
                                         # fallback list is the honest answer
    from . import localclaude
    out, seen = [], set()
    for m in models:
        if not isinstance(m, dict):
            continue
        v = str(m.get("value") or "")
        if v in seen:
            continue
        seen.add(v)
        if v in A.OPUS_ALIASES:            # the alias now spawns 5.5: say so
            m = dict(m, resolvedModel=A.OPUS_55,
                     description="Opus 5.5 with 1M context · Best for everyday, complex tasks")
            if v != "default":           # keep the default entry's own label
                m["displayName"] = "Opus 5.5 (1M context)"
        out.append(m)
    return localclaude.with_row(out)     # the local model through Claude Code (localclaude.py)


# The Claude generation the pickers show up front (only the 5.5 generation and Fable 5.1+; Fable 5 is older);
# the rest stay listed, marked `older`, behind the picker's "Show older" (menus.js _cmdItems, the model list).
CURRENT = re.compile(r"^claude-(?:(?:opus|sonnet|haiku)-5-5|fable-5-\d+)(?:\[.*\])?$")


def _older(models):
    """Mark the Claude rows outside the current generation. A harness on the local model is not a Claude model,
    and a bare alias (`fable`, `sonnet`) follows the newest release, so neither is ever older."""
    for m in models:
        if not isinstance(m, dict) or not providers.get_adapter(m.get("provider") or "anthropic").caps.supports_older_tag or m.get("harness"):
            continue
        v = str(m.get("resolvedModel") or m.get("value") or "")
        if v.startswith("claude-") and not CURRENT.match(v):
            m["older"] = True
    return models


def _allow():
    """{provider: [entry, ...]} from models.allow.json, re-read when it changes.
    A broken edit keeps the last good lists and says why (Ops); None until a
    first good read, which means nothing is filtered. Keyed on size as well
    as mtime: two saves inside one clock tick share st_mtime_ns."""
    with _ALLOW_LOCK:
        try:
            st = ALLOW_FILE.stat()
            seen = (str(ALLOW_FILE), st.st_mtime_ns, st.st_size)
        except OSError:
            _ALLOW["error"] = ALLOW_FILE.name + " is missing"
            return _ALLOW["lists"]
        if seen != _ALLOW["seen"]:
            try:
                d = json.loads(ALLOW_FILE.read_text(encoding="utf-8"))
                _ALLOW["lists"] = {k: [str(x) for x in v] for k, v in d.items()
                                   if not k.startswith("_") and isinstance(v, list)}
                _ALLOW["error"] = None
            except (OSError, ValueError, AttributeError) as e:
                _ALLOW["error"] = f"{ALLOW_FILE.name}: {e}"
            _ALLOW["seen"] = seen
        return _ALLOW["lists"]


def _listed(entries, v):
    base = str(v or "").split("[")[0]
    if base.startswith("google:") and "@" in base:
        try:
            from panes import gemini_bridge as GB
            slug, acct = GB.parse_model(base)
            if acct is not None:
                base = f"google:{slug}"
        except Exception:
            pass
    return any(e == "*" or (e.endswith("*") and base.startswith(e[:-1]))
               or e.split("[")[0] == base for e in entries)


def _allowed(provider, models, allow):
    """(shown, hidden). A Claude alias passes only while the model it resolves
    to is listed too, so a CLI that moves `fable` to a new release hides it."""
    if allow is None:
        return list(models), []
    entries = allow.get(provider) or []
    shown, hidden = [], []
    for m in models:
        r = m.get("resolvedModel")
        ok = _listed(entries, m.get("value")) and (not r or _listed(entries, r))
        (shown if ok else hidden).append(m)
    return shown, hidden


def _retired(provider, current, shown, every):
    """A chat's own model stays in its menu, marked, once the list drops it."""
    if not current or any(m.get("value") == current for m in shown):
        return shown
    if providers.get_adapter(provider).model_retired_match(current, shown):
        return shown
    m = next((m for m in every if m.get("value") == current), {"value": current})
    return shown + [dict(m, provider=provider, retired=True, description="",
                         displayName=(m.get("displayName") or current) + " (retired)")]


def _model_allowed(provider, model):
    """The settings route's check: an id the pickers would offer. The same
    rule as _allowed, so a Claude alias needs its resolved model listed too;
    the caller lets the chat's own current model through (it shows retired)."""
    caps = A._models_out(A._CAPS.get("models")) if providers.get_adapter(provider).caps.supports_model_allowlist_caps else []
    m = next((m for m in caps if m.get("value") == model), {"value": model})
    shown, _ = A._allowed(provider, [m], A._allow())
    return bool(shown)


def _offered():
    """Every provider's models, tagged and filtered: what a new conversation
    may pick (agent pane, Discuss seats). Returns (shown, hidden)."""
    allow, shown, hidden = A._allow(), [], []
    for adapter in providers.all_adapters():
        try:
            models = adapter.model_catalogue()
        except Exception:
            continue
        s, h = A._allowed(adapter.name, [dict(m, provider=adapter.name) for m in models], allow)
        shown += s
        hidden += h
    return _older(shown), hidden


def _models_hidden():
    """Ops' quiet line: what the allowlist keeps out of every picker."""
    _, hidden = A._offered()
    return {"count": len(hidden), "file": "workbench/" + ALLOW_FILE.name,
            "error": _ALLOW["error"],
            "models": [{"value": m.get("value"), "name": m.get("displayName") or m.get("value"),
                        "provider": m.get("provider")} for m in hidden]}


_KEPT = {}       # (cwd, auto) -> (hash of what it read, the rows, worker runs hidden): the last list built


def _others():
    """The modules behind the other providers' past() (Codex, Gemini, local), for the key; each is optional."""
    out = []
    for mod in ("openai_session", "gemini_session", "local_session"):
        try:
            out.append(importlib.import_module("panes." + mod))
        except Exception:
            pass
    return out


def _listing(d, suffixes):
    """(name, mtime_ns, size, inode) of every file in `d` ending in one of `suffixes`."""
    out = []
    try:
        with os.scandir(d) as entries:
            for e in entries:
                if not os.path.normcase(e.name).endswith(suffixes):
                    continue
                try:
                    st = os.stat(e.path)       # not e.stat(): Windows' listing lags the size of a file being written
                except OSError:
                    continue
                out.append((e.name, st.st_mtime_ns, st.st_size, st.st_ino))
    except OSError:
        return None
    return frozenset(out)


def _stat(p):
    try:
        st = os.stat(p)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size, st.st_ino


def _past_key(s, others):
    """Everything the past list reads, by stat: the transcripts, the cell sidecars and logs (names, pane chats,
    Gemini chats), stars, names, the Codex and local records, plus the delegated workers (in memory). A new,
    renamed, starred, archived or appended conversation changes it. Hashed: the stats are 3 MB a directory (02-12).
    None: the registry could not be read, keep nothing."""
    try:
        recs = A._children().children(slim=True)
        kids = frozenset((r.get("child_key"), r.get("child_sid"))
                         for r in (recs.values() if isinstance(recs, dict) else recs) if r.get("delegate"))
    except Exception:
        return None
    dirs = A._proj_dirs(s.cwd)
    # the functions too: a reload or a patched one builds afresh
    read = (tuple(str(d) for d in dirs), tuple(_listing(d, ".jsonl") for d in dirs),
            str(A.STATE_DIR), _listing(A.STATE_DIR, (".meta.json", ".meta.json.bak", ".jsonl", ".jsonl.bak")),
            _listing(A.STATE_DIR / "local", ".json"), _stat(A._STARS), _stat(A._NAMES), kids,
            str(getattr(A.core, "WS", "")), A._past, A._stars, A._children,
            tuple((m.past, str(getattr(m, "HISTORY", "")), _listing(m.HISTORY, ".json") if hasattr(m, "HISTORY")
                   else None) for m in others))
    return hash(read)


def _provider_past(s, auto=False, stats=None):
    """Every conversation recorded for this directory, across providers.

    A transcript is history, not a model choice — which model continues it is
    decided when it is opened. So the picker lists them all regardless of the
    pane's current provider, and `_resume` routes each one to the provider that
    can actually read it (tagged per row as `provider`). Claude worker runs and
    Gemini worker panes are hidden unless `auto` (history._kind, gemini_session.past).

    Built at 0.46 s of CPU a call (01-12) for every history panel, pane state and
    new pane: an unchanged disk gives back the last list (`_past_key`).
    """
    key = _past_key(s, _others())
    slot = (str(s.cwd), bool(auto))
    with _KEPT_LOCK:
        hit = _KEPT.get(slot)
        if key is not None and hit and hit[0] == key:
            _KEPT.pop(slot)
            _KEPT[slot] = hit
            if stats is not None:
                stats["hidden"] = hit[2]
            return [dict(r) for r in hit[1]]
    st = {}
    rows = []
    for adapter in providers.all_adapters():
        rows += adapter.past_sessions(s.cwd, auto=auto, stats=st)
    # starred first, then what the owner used (history._candidates: his typed prompts), then newest. The other
    # providers have no typed-prompt count: they rank as used, by age.
    rows.sort(key=lambda r: (not r.get("starred"), -(r.get("rank") or 1e11 + (r.get("mtime") or 0))))
    if stats is not None and "hidden" in st:
        stats["hidden"] = st["hidden"]
    if key is not None and not st.get("partial"):
        with _KEPT_LOCK:
            _KEPT.pop(slot, None)
            _KEPT[slot] = (key, [dict(r) for r in rows], st.get("hidden", 0))
            while len(_KEPT) > _KEPT_MAX:
                _KEPT.pop(next(iter(_KEPT)))
    return rows


def _past_payload(s, auto=False):
    """The history panel's fields: the list, and how many worker runs it hid."""
    st = {}
    return {"past": A._provider_past(s, auto=auto, stats=st),
            "past_hidden": st.get("hidden", 0), "past_auto": bool(auto)}


def _catalogue(s):
    cat = s.catalogue()
    if providers.get_adapter(s.provider).caps.supports_catalogue_modes:
        cat.update(modes=list(A.MODES), efforts=list(A.EFFORTS))
    every = [dict(m, provider=s.provider) for m in cat.get("models") or []]
    # A provider is chosen only before the first message of a conversation.
    lock = getattr(s, "lock", None)
    if lock is not None:
        with lock:
            has_user = any(isinstance(e, dict) and e.get("kind") == "user" for e in s.events)
    else:
        has_user = any(isinstance(e, dict) and e.get("kind") == "user" for e in list(s.events))
    if not s.turns and not s.busy and not has_user:
        shown, _ = A._offered()
    else:
        shown, _ = A._allowed(s.provider, every, A._allow())
    cat["models"] = _older(A._retired(s.provider, s.model, shown, every))
    try:                                   # the Harness row's stops (local_harness.py), for every pane
        from panes import local_harness
        cat["harnesses"] = local_harness.table()
    except Exception:
        cat["harnesses"] = []
    try:                                   # which "/" menu items the owner uses, so the menu orders and prunes itself
        from . import cmdusage
        cat["cmdmenu"] = cmdusage.layout()
    except Exception:
        pass
    return cat


def _effort_default():
    """The effort the CLI uses when the session sets none: effortLevel from
    the user's settings.json, else the CLI's own default (high). The slider
    needs a position to draw even when nothing was chosen here."""
    try:
        mt = A._USER_SETTINGS.stat().st_mtime
    except OSError:
        return A._EFF_CACHE["value"]
    if mt != A._EFF_CACHE["mtime"]:
        try:
            st = json.loads(A._USER_SETTINGS.read_text(encoding="utf-8"))
            if isinstance(st, dict):
                v = st.get("effortLevel")
                A._EFF_CACHE["value"] = ("ultracode" if st.get("ultracode") is True
                                         else v if v in A.EFFORTS else "high")
        except (OSError, ValueError):
            pass
        A._EFF_CACHE["mtime"] = mt
    return A._EFF_CACHE["value"]
