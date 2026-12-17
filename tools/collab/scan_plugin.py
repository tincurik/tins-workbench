"""Standalone privacy scan for joint-repo posts (tools/collab/collab.py loads it through COLLAB_SCAN_PLUGIN).

Blocks, on top of collab.py's own secret shapes:
- this Workbench's live tokens (workbench/.remote-token, guest tokens) and paths to them;
- your own personal strings: `privacy.needles` in workbench/host.config.json (your name, email, phone, ...), matched
  case-insensitively as whole words.
Hit labels never contain the secret or the needle itself.
"""
import json
import re
from pathlib import Path

WORKBENCH = Path(__file__).resolve().parent.parent.parent / "workbench"
HOST_CONFIG = WORKBENCH / "host.config.json"
SECRET_PATH = re.compile(r"\.remote-token\b|\.guests\.json\b|(?:~|\$HOME|\$\{HOME\})/private\b")
MIN_SECRET = 16
MIN_NEEDLE = 3


def _tokens(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "token" and isinstance(v, str) and len(v) >= MIN_SECRET:
                yield v
            else:
                yield from _tokens(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _tokens(v)


def _read_json(path):
    try:
        return json.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError):
        return None


def _workbench_secrets():
    out = {}
    f = WORKBENCH / ".remote-token"
    if f.is_file():
        try:
            v = f.read_text("utf-8").strip()
        except OSError:
            v = ""
        if len(v) >= MIN_SECRET:
            out[v] = "remote-token"
    for v in _tokens(_read_json(WORKBENCH / ".guests.json") or {}):
        out[v] = "guest-token"
    return out


def needles(config_path=None):
    """The user's own personal strings from host config `privacy.needles` (strings of at least MIN_NEEDLE characters)."""
    cfg = _read_json(Path(config_path) if config_path else HOST_CONFIG) or {}
    raw = ((cfg.get("privacy") or {}).get("needles") or []) if isinstance(cfg, dict) else []
    return [n.strip() for n in raw if isinstance(n, str) and len(n.strip()) >= MIN_NEEDLE]


def _needle_rx(n):
    return re.compile(r"(?<![\w@.])" + re.escape(n) + r"(?![\w@])", re.I)


def scan(text, config_path=None):
    hits = {f"workbench-secret:{c}" for v, c in _workbench_secrets().items() if v in text}
    if SECRET_PATH.search(text):
        hits.add("workbench-secret-path")
    for i, n in enumerate(needles(config_path)):
        if _needle_rx(n).search(text):
            hits.add(f"privacy-needle:{i + 1}")
    return sorted(hits)
