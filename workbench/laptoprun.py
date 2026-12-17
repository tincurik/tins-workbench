"""Standalone stub: offloading workers to a second machine is disabled, so every route answers "run it here"."""
from pathlib import Path

NAME, HOST, RDIR = "local", "", ""
HOME = Path.home() / ".workbench" / "laptoprun-none"
RUNS, INFLIGHT, APPLY = HOME / "runs.jsonl", HOME / "inflight.json", HOME / "apply"
LAPTOP_FIRST = (False, "standalone Workbench runs locally")
_WHY = "standalone Workbench: no second machine"


def reachable(*_a, **_kw):
    return False



def place(*_a, **_kw):
    return {"where": "local", "tier": "A", "why": _WHY}


def default_route(brief, busy=None):
    return False, _WHY


def room(now=None, fresh=None, exclude=None):
    return {"ok": False, "slots": 0, "why": _WHY}


def room_line(r):
    return (r or {}).get("why") or _WHY


def take_slot(*_a, **_kw):
    return False


def switch_on(*_a, **_kw):
    return False


def cockpit(now=None):
    return False, _WHY


def set_cockpit(mode):
    return False, _WHY


def _inflight(*_a, **_kw):
    return {}


def _mark_inflight(*_a, **_kw):
    return None


def _vault_hits(text):
    return []


def _mail(*_a, **_kw):
    return None


def runs():
    return {}


def find(*_a, **_kw):
    return None


def same_start(*_a, **_kw):
    return None


def refused_model(*_a, **_kw):
    return None


def ps(*_a, **_kw):
    return []


def send(*_a, **_kw):
    raise SystemExit(_WHY)


def start(*_a, **_kw):
    raise SystemExit(_WHY)
