"""Standalone stub: the guest-laptop broker is not part of the standalone Workbench."""
from pathlib import Path

HOST_ADDR, USER = "", ""
STATE = Path.home() / ".workbench" / "guestlaptop-none"
BRIEF, PANE_SOCK = STATE / "brief", STATE / "pane.sock"


def reachable(*_a, **_kw):
    return False


def running():
    return {}


def running_panes():
    return {}, {}


def pane_ready(*_a, **_kw):
    return False


def pane_cwd(*_a, **_kw):
    return None


def clean_pane_args(argv, *_a, **_kw):
    return list(argv)
