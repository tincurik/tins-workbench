"""Standalone stub: there is no cloud lane, so every worker runs locally."""
import re

HEAD = 6000
LOCAL_RE = []
NEGATION = re.compile(r"(?!x)x")


def decide(brief, force=None, credit_ok=None):
    return {"where": "local", "why": "standalone build: no cloud lane"}


def lane_ok(lane, why, reading=None, waiting=None, overflow=False):
    return (False, "standalone build: no cloud lane")
