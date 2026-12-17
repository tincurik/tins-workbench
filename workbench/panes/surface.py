"""Let an agent drive the pane it is connected to, or bring a PDF up on a Reader.

The browser consumes one latest-value command per agent session. This tiny CLI
is intentionally dependency-free so Claude, Codex, and Gemini can all invoke it
through their normal shell tool.

    python workbench/panes/surface.py reader <pdf> [--page N]

needs no connection: the key defaults to $WB_AGENT_KEY, and the command is also
broadcast on the `_reader` channel, which matching Readers poll (2026-10-03,
"if I tell you to bring it up, you should bring it up"). <pdf> may be a
workspace-relative path, an absolute path, or a unique piece of a file name.
Reader commands are latest-wins. The CLI waits briefly for a receipt proving
which Reader rendered which page; writing the command alone is not delivery.
"""
import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

try:
    import fcntl
except ImportError:                     # Windows: the in-process lock alone
    fcntl = None


ROOT = Path(__file__).resolve().parents[2]
QUEUE = ROOT / "registry" / "surface"
RECEIPTS = QUEUE / "receipts"
SURFACE_TTL = 60.0
DELIVERY_WAIT = 5.0
DELIVERY_LOCK = threading.RLock()
_LAST_SEQ = 0
WORKSPACE_PROJECT = "workspace"


def _next_seq():
    """Monotonic in-process and exactly representable by browser Numbers."""
    global _LAST_SEQ
    with DELIVERY_LOCK:
        _LAST_SEQ = max(_LAST_SEQ + 1, time.time_ns() // 1000)
        return _LAST_SEQ


def command_file(key):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(key))[:160]
    if not safe:
        raise ValueError("agent key is required")
    return QUEUE / (safe + ".json")


def receipt_file(seq):
    return RECEIPTS / (str(int(seq)) + ".json")


def _read(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def read_command(key="_reader"):
    return _read(command_file(key))


def read_receipt(seq):
    return _read(receipt_file(seq))


def mark_delivery(seq, status, **fields):
    """Atomically update one command's receipt.

    `unavailable` is an observation, not a tombstone: a Reader may reconnect
    while the command is fresh and replace it with claimed/shown. The other
    public statuses are terminal because they describe what actually happened.
    """
    seq = int(seq)
    with _receipt_lock():
        old = read_receipt(seq) or {"seq": seq}
        if old.get("status") in {"shown", "superseded", "expired"}:
            return old
        rec = {**old, **fields, "seq": seq, "status": status, "updated_at": time.time()}
        _write(receipt_file(seq), rec)
        return rec


@contextlib.contextmanager
def _receipt_lock():
    """The receipt's read-modify-write across processes: the CLI's timeout `unavailable` and the server's `shown`
    land in the same few ms, and without this the later write of an earlier read downgraded `shown`."""
    with DELIVERY_LOCK:
        RECEIPTS.mkdir(parents=True, exist_ok=True)
        if fcntl is None:
            yield
            return
        with open(RECEIPTS / ".lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield


def _num(val, fn, default=0):
    try: return fn(val)
    except (TypeError, ValueError): return default


def delivery(seq, key="_reader", now=None):
    """Current delivery truth for a sequence, deriving latest-wins/expiry."""
    seq = int(seq)
    rec = read_receipt(seq)
    if rec and rec.get("status") in {"shown", "superseded", "expired"}:
        return rec
    command = read_command(key)
    cur = _num(command.get("seq"), int) if command else 0
    if not command or cur != seq:
        return mark_delivery(seq, "superseded", superseded_by=cur or None)
    clock = time.time() if now is None else float(now)
    if clock - _num(command.get("at"), float, 0.0) >= SURFACE_TTL:
        return mark_delivery(seq, "expired")
    return rec or {"seq": seq, "status": "pending"}


def wait_for_delivery(seq, timeout=DELIVERY_WAIT, poll=.1):
    """Wait briefly for proof of display; retain an offline command for reconnect."""
    deadline = time.monotonic() + max(0, float(timeout))
    while True:
        rec = delivery(seq)
        if rec.get("status") in {"shown", "superseded", "expired"}:
            return rec
        if time.monotonic() >= deadline:
            return mark_delivery(seq, "unavailable",
                                 reason="no Reader confirmed the visible page before the timeout")
        time.sleep(min(poll, max(0, deadline - time.monotonic())))


SKIP = {".git", "node_modules", "__pycache__", ".venv", "venv", "env", "archive", "transcripts"}


def find_pdf(ref):
    """Workspace-relative path of a PDF: exact path first, else a unique name match."""
    for cand in (Path(ref), ROOT / ref):
        if cand.is_file() and cand.suffix.lower() == ".pdf":
            try:
                return str(cand.resolve().relative_to(ROOT)).replace("\\", "/")
            except ValueError:
                raise ValueError(f"{ref} is outside the workspace; the Reader only serves workspace files")
    needle = Path(ref).name.lower()
    hits = []
    for dirpath, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith(".")]
        hits += [Path(dirpath) / f for f in files
                 if f.lower().endswith(".pdf") and needle in f.lower()]
    exact = [h for h in hits if h.name.lower() in (needle, needle + ".pdf")]
    if len(exact) == 1:
        hits = exact
    if len(hits) != 1:
        shown = "\n  ".join(str(h.relative_to(ROOT)) for h in hits[:12])
        raise ValueError(f"{len(hits)} PDFs match {ref!r}" + (":\n  " + shown if hits else ""))
    return str(hits[0].relative_to(ROOT)).replace("\\", "/")


def normalize_project(project):
    """Canonical Reader project id; root and library PDFs belong to workspace."""
    return str(project or "").strip() or WORKSPACE_PROJECT


def project_of(rel):
    parts = rel.split("/")
    project = parts[1] if len(parts) > 2 and parts[0] in {"projects", "competitions"} else ""
    return normalize_project(project)


def show(key, pane, ref, page=None, b=None, tier=None):
    QUEUE.mkdir(parents=True, exist_ok=True)
    record = {"seq": _next_seq(), "pane": pane, "ref": ref, "at": time.time()}
    if pane == "reader":
        record["ref"] = ref = find_pdf(ref)
        record["project"] = project_of(ref)
    if page is not None:
        record["page"] = max(1, int(page))
    if b:
        record["b"] = b          # results: ref is arm A, b is arm B
    if tier:
        record["tier"] = tier
    keys = ([key] if key else []) + (["_reader"] if pane == "reader" else [])
    previous = read_command("_reader") if pane == "reader" else None
    for k in keys:
        _write(command_file(k), record)
    prev_seq = _num(previous.get("seq"), int) if previous else 0
    if prev_seq and prev_seq != record["seq"]:
        mark_delivery(prev_seq, "superseded", superseded_by=record["seq"])
    return record


def _write(dst, record):
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=dst.name + ".", dir=str(QUEUE))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp, dst)
    finally:
        try: os.unlink(tmp)
        except OSError: pass


def main():
    ap = argparse.ArgumentParser(description="Show content on a pane connected to an agent")
    ap.add_argument("key",
                    help="Workbench agent session key (default $WB_AGENT_KEY; optional for reader)")
    ap.add_argument("pane", choices=("reader", "figures", "results"))
    ap.add_argument("ref", help="PDF/figure path (a unique filename substring is accepted for both); "
                               "for results, a preset id or arm A")
    ap.add_argument("--page", type=int)
    ap.add_argument("--b", help="results: arm B, when ref is arm A rather than a preset")
    ap.add_argument("--tier", help="results: noise-floor tier (config, same-family, cross-family)")
    ap.add_argument("--delivery-timeout", type=float, default=DELIVERY_WAIT,
                    help="reader: seconds to wait for a visible-page receipt (default 5)")
    argv = sys.argv[1:]
    if argv and argv[0] in ("reader", "figures", "results"):
        argv = [os.environ.get("WB_AGENT_KEY", "")] + argv
    a = ap.parse_args(argv)
    if not a.key and a.pane != "reader":
        ap.error("no agent key: pass one or run inside a Workbench agent ($WB_AGENT_KEY)")
    try:
        rec = show(a.key, a.pane, a.ref, a.page, a.b, a.tier)
    except ValueError as e:
        sys.exit(str(e))
    if a.pane == "reader":
        rec["delivery"] = wait_for_delivery(rec["seq"], a.delivery_timeout)
    print(json.dumps(rec))


if __name__ == "__main__":
    main()
