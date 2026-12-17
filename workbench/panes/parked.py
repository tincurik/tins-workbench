"""Parked briefs: work an orchestrator has written up but not started yet (burn 2026-10-19, pace-fills-window).

"u didnt fill the last one did u / usage window is slipping, how many time do i need to repeat mysekf".
An orchestrator that plans a worker for later parks its brief here instead of keeping it in its head; when the 5-hour
window runs behind, the pacer's line names the parked items (the orchestrator-turn notes that also told it to start
them were cut 28-10). One JSON file per item:

    <agent state>/parked/<id>.json   {id, name, brief, parent, project, kind, gpu, created}

    python workbench/delegate.py park --name "bundle prebuild" --brief-file b.md [--kind build] [--gpu]
    python workbench/delegate.py parked                  # this pane's parked briefs, oldest first
    python workbench/delegate.py start --parked <id>     # start it as a worker (the item is removed once started)
    python workbench/delegate.py unpark <id>             # drop it

`queued`: a start the open-worker cap refused (panes/worker_cap.py); the queue is this pane's queued items, oldest first.
`gpu`: the worker will put jobs on the GPUs, so it waits out the queue's quiet hours (tools/gpuq/quiet.py).
`wait: "memory"`: it starts by itself when room returns (panes/memqueue.py); nobody re-issues it.
No server needed: delegate.py writes the files, the server only reads them.
"""
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

WS = Path(__file__).resolve().parents[2]
_L = threading.RLock()     # update() and remove() in this process: an update read before a remove must not write the item back


def root():
    """$WB_PARKED_DIR, else <agent_state>/parked from workbench/host.config.json, else ~/.claude/workbench-agent/parked."""
    env = os.environ.get("WB_PARKED_DIR")
    if env:
        return Path(env)
    try:
        state = json.loads((WS / "workbench" / "host.config.json").read_text(encoding="utf-8"))["paths"]["agent_state"]
        if state:
            p = Path(state)
            return (p if p.is_absolute() else WS / p) / "parked"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return Path.home() / ".claude" / "workbench-agent" / "parked"


def _read(f):
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and d.get("id") and d.get("brief") else None
    except (OSError, ValueError):
        return None


def _write(row, existing=False):
    """`existing`: only replace a file that is still there (an update); None when it is gone."""
    d = root()
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".park.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(row, f, ensure_ascii=False, indent=1)
        with _L:
            if existing and not (d / f"{row['id']}.json").exists():
                os.unlink(tmp)
                return None
            os.replace(tmp, d / f"{row['id']}.json")
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return row


def park(name, brief, parent, project, kind=None, gpu=False, now=None, queued=False, **extra):
    """Write one parked brief; returns its row. `queued`: a start the open-worker cap refused (panes/worker_cap.py).
    `extra`: `wait`, `resume`, `prompts`, `job` of an item waiting for memory (panes/memqueue.py)."""
    row = {"id": "p-" + secrets.token_hex(3), "name": str(name).strip()[:50], "brief": brief, "parent": parent,
           "project": project, "kind": kind or None, "gpu": bool(gpu), "created": time.time() if now is None else now}
    if queued:
        row["queued"] = True
    row.update(extra)
    return _write(row)


def update(item_id, **fields):
    """Set fields on one parked item; returns the new row, None when it is gone."""
    with _L:                                      # read-modify-write: two updates of different fields keep both
        row = _read(root() / f"{item_id}.json")
        if row is None:
            return None
        row.update(fields)
        return _write(row, existing=True)


def items(parent=None, project=None, include_nvm=False):
    """Parked briefs, oldest first; `parent` keeps one pane's, `project` one project's. One he said nvm to (panes/unfinished.py) stays on disk and leaves every list but that one's."""
    try:
        files = list(root().glob("p-*.json"))
    except OSError:
        return []
    rows = [r for r in (_read(f) for f in files) if r and (include_nvm or not r.get("nvm"))]
    rows = [r for r in rows if (parent is None or r.get("parent") == parent)
            and (project is None or r.get("project") == project)]
    return sorted(rows, key=lambda r: (r.get("created") or 0, r["id"]))


def get(ref, parent=None):
    """The item whose id is `ref`, else the one whose name contains it (of this parent's); None if not exactly one."""
    rows = items(parent=parent)
    hit = [r for r in rows if r["id"] == ref] or [r for r in rows if ref.lower() in r["name"].lower()]
    return hit[0] if len(hit) == 1 else None


def remove(item_id):
    try:
        with _L:
            (root() / f"{item_id}.json").unlink()
        return True
    except OSError:
        return False
