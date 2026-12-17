"""Small server-side store for pane UI state that must follow the owner across devices (which sections of a pane are
open). Ops/Usage sections are "expandable collapsable and that needs to be persistent". localStorage
alone gives the phone and the desktop two different answers; the pane keeps a local copy for the first paint and
this store as the shared truth.

    GET  /api/ui/state?scope=quota                  -> {"scope": "quota", "state": {"deleg": false, ...}}
    POST /api/ui/state {"scope", "key", "value"}    -> the whole scope

A scope is a pane, a key one switch of it, a value a bool, a short string or a number. Both are validated, the file
is bounded, and a write is atomic (a crash never leaves half a file).
"""
import json
import math
import atomic
import re
import threading
from pathlib import Path

STATE = Path.home() / ".claude" / "workbench-agent" / "ui-state.json"
NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}")
MAX_KEYS = 200                              # per scope
MAX_SCOPES = 40
MAX_STR = 80
_LOCK = threading.Lock()


def _load():
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(STATE, json.dumps(d, separators=(",", ":")))


def get(scope):
    s = _load().get(scope)
    return s if isinstance(s, dict) else {}


def put(scope, key, value):
    """Set one switch. Raises ValueError for a name or value that is not allowed."""
    if not (isinstance(scope, str) and NAME.fullmatch(scope) and isinstance(key, str) and NAME.fullmatch(key)):
        raise ValueError("bad scope or key")
    if isinstance(value, bool) or value is None:
        pass
    elif isinstance(value, (int, float)) and math.isfinite(value):
        value = float(value) if isinstance(value, float) else value
    elif isinstance(value, str) and len(value) <= MAX_STR:
        pass
    else:
        raise ValueError("bad value")
    with _LOCK:
        d = _load()
        if scope not in d and len(d) >= MAX_SCOPES:
            raise ValueError("too many scopes")
        s = d.setdefault(scope, {})
        if not isinstance(s, dict):
            s = d[scope] = {}
        if key not in s and len(s) >= MAX_KEYS:
            raise ValueError("too many keys")
        if value is None:
            s.pop(key, None)
        else:
            s[key] = value
        _save(d)
        return dict(s)


def _scope(q):
    sc = (q.get("scope") or [""])[0]
    if not NAME.fullmatch(sc):
        raise ValueError("bad scope")
    return sc


def _get_route(q):
    sc = _scope(q)
    return {"scope": sc, "state": get(sc)}


def _put_route(q, body):
    b = body if isinstance(body, dict) else {}
    try:
        return {"scope": b.get("scope"), "state": put(b.get("scope"), b.get("key"), b.get("value"))}
    except ValueError as exc:
        return {"error": str(exc)}


ROUTES = {"/api/ui/state": _get_route, "/api/ui/state/set": _put_route}
