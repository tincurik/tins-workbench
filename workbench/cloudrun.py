"""Standalone stub: cloud runs are not part of the standalone Workbench."""
from pathlib import Path

RUNS = Path.home() / ".workbench" / "cloud-runs.none.jsonl"     # never written; readers treat a missing file as no runs
LOST_S = 3600


def credit(raw=None, at=None):
    raise RuntimeError("no cloud credit in the standalone Workbench")


def lane(c, now=None):
    return (None, "standalone build: no cloud lane")


def can_start(c, now=None):
    return False


def start(name, brief, model=None, wait=True, emit=print, push=None, parent=None, project=None):
    raise SystemExit("cloud runs are not part of the standalone Workbench; run the worker locally")


def runs():
    return {}


def cancel(run, emit=print):
    return False


def pace_field(now=None):
    return ""


def sync_line(short=False):
    return ""


def vault_hits(text):
    return []
