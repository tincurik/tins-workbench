"""Laptop-hosted panes are not part of the standalone Workbench: every pane runs on this machine.

Kept as a stub so the agent pane's code paths for `where == "laptop"` stay importable; the laptop is never reachable,
so a pane saved with that setting falls back to running here (claude_process._laptop_or_server)."""


def reachable():
    return False


def note(key):
    return ""


def after_turn(session):
    return None


def ensure_checkout(key):
    raise RuntimeError("laptop-hosted panes are not available in the standalone Workbench")


def wrap(key, argv, env=None):
    raise RuntimeError("laptop-hosted panes are not available in the standalone Workbench")
