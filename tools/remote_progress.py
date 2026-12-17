"""Pull progress metadata from explicitly configured SSH hosts, or import offline.

    python tools/remote_progress.py pull --config remote-progress.json
    python tools/remote_progress.py import --host laptop --source fixture/status

Config: {"hosts": [{"id": "laptop", "endpoint": "tin@laptop",
  "status_dir": "<home>/fun/dashboard/status", "project": "my-project"}]}
The endpoint uses existing OpenSSH credentials and known_hosts. No discovery,
credential changes, process control, scheduling, or artifact content downloads.
See analysis/burn-2026-10-04/units/remote-run-receipts/REPORT.md for the receipt and migration contract.
"""
import argparse
import hashlib
import inspect
import json
import math
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from dashboard import progress

MAX_BYTES = 8 * 1024 * 1024
MAX_CARDS = 10000
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}\Z")


def export_snapshot(source):
    """Read only cards/journals; this self-contained function also runs over SSH."""
    import json
    from pathlib import Path

    root = Path(source)
    if not root.is_dir():
        raise ValueError("status directory does not exist")
    cards, skipped = [], 0
    paths = sorted(root.glob("*.json")) + sorted((root / ".attempts").glob("*.json"))
    if len(paths) > 10000:
        raise ValueError("too many progress files")
    total = 0
    for path in paths:
        # Never follow status symlinks into datasets or another workspace.
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("status symlinks are not supported")
        with path.open("rb") as f:
            raw = f.read(8 * 1024 * 1024 + 1)
        total += len(raw)
        if total > 8 * 1024 * 1024:
            raise ValueError("progress snapshot exceeds 8 MiB")
        obj = json.loads(raw)
        rows = list(obj["attempts"].values()) if path.parent.name == ".attempts" else [obj]
        for card in rows:
            if not isinstance(card, dict):
                raise ValueError("invalid progress card")
            if "seq" not in card:
                skipped += 1       # pre-sequence reporters cannot be safely ordered
            else:
                cards.append(card)
    return {"schema": 1, "cards": cards, "skipped_legacy": skipped}


class OfflineTransport:
    def __init__(self, source):
        self.source = Path(source)

    def fetch(self, host):
        if self.source.is_dir():
            return json.dumps(export_snapshot(self.source), allow_nan=False).encode("utf-8")
        with self.source.open("rb") as f:
            return f.read(MAX_BYTES + 1)


class SSHTransport:
    def fetch(self, host):
        endpoint = host.get("endpoint", "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", endpoint):
            raise ValueError("endpoint must be an existing SSH host alias or user@host")
        remote_dir = host.get("status_dir", "")
        if not isinstance(remote_dir, str) or not remote_dir.startswith("/"):
            raise ValueError("status_dir must be an absolute path on the remote POSIX host")
        python = host.get("python", "python3")
        if not isinstance(python, str) or not python or "\x00" in python + remote_dir:
            raise ValueError("invalid remote Python or directory")
        command = " ".join(shlex.quote(s) for s in (python, "-", remote_dir))
        script = (inspect.getsource(export_snapshot) +
                  "\nimport json, sys\nprint(json.dumps(export_snapshot(sys.argv[1]), allow_nan=False))\n")
        args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10",
                "-o", "ServerAliveCountMax=1", endpoint, command]
        # Bounded reads even if a login banner or a broken remote floods stdout.
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            result = subprocess.run(args, input=script.encode("utf-8"), stdout=out,
                                    stderr=err, timeout=45,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode:
                err.seek(0)
                raise OSError("SSH pull failed: " + err.read(1500).decode("utf-8", "replace").strip())
            out.seek(0)
            return out.read(MAX_BYTES + 1)


def _identity(value, label):
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def cache_path(status_dir, host_id):
    _identity(host_id, "host id")
    return Path(status_dir) / ".remote" / (_digest(host_id) + ".json")


def receipt_id(card):
    return _digest(card["run"], card["attempt_id"])


def receipt_url(host_id, card):
    return "/api/runs/remote-receipt?" + urlencode({"host": host_id, "receipt": receipt_id(card)})


def _snapshot(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise ValueError("progress snapshot exceeds 8 MiB or is not bytes")
    def invalid_number(value):
        raise ValueError("non-finite JSON number: " + value)
    packet = json.loads(raw, parse_constant=invalid_number)
    if not isinstance(packet, dict) or packet.get("schema") != 1:
        raise ValueError("unsupported snapshot schema")
    rows = packet.get("cards")
    if not isinstance(rows, list) or len(rows) > MAX_CARDS:
        raise ValueError("invalid card list")
    cards = {}
    for card in rows:
        if not isinstance(card, dict):
            raise ValueError("invalid card")
        for name in ("run", "attempt_id"):
            if not isinstance(card.get(name), str) or not card[name] or len(card[name]) > 256:
                raise ValueError(f"card has no valid {name}")
        seq = card.get("seq")
        if type(seq) is not int or seq < 1:
            raise ValueError("card needs a positive seq; update the remote reporter")
        for name in ("done", "total", "started", "updated"):
            v = card.get(name)
            if type(v) not in (int, float) or not math.isfinite(v):
                raise ValueError(f"invalid card {name}")
        if type(card.get("finished")) is not bool:
            raise ValueError("invalid finished flag")
        if card.get("outcome") is not None and card["outcome"] not in progress.OUTCOMES:
            raise ValueError("invalid outcome")
        if card.get("outcome") and not card["finished"]:
            raise ValueError("outcome without terminal flag")
        for name in ("title", "detail", "purpose", "reason"):
            if card.get(name) is not None and not isinstance(card[name], str):
                raise ValueError(f"invalid card {name}")
        for name in ("artifacts", "artifact_manifest"):
            refs = card.get(name)
            if refs is not None and (not isinstance(refs, list) or len(refs) > 1000 or
                    any(not isinstance(ref, (str, dict)) for ref in refs)):
                raise ValueError(f"invalid {name}")
            for ref in refs or []:
                if isinstance(ref, dict):
                    for field in ("path", "uri"):
                        if ref.get(field) is not None and not isinstance(ref[field], str):
                            raise ValueError(f"invalid artifact {field}")
        key = receipt_id(card)
        old = cards.get(key)
        if old and old["seq"] == seq and old != card:
            raise ValueError("conflicting cards at the same sequence")
        if old is None or seq > old["seq"]:
            cards[key] = card
    skipped = packet.get("skipped_legacy", 0)
    if type(skipped) is not int or skipped < 0:
        raise ValueError("invalid skipped_legacy count")
    return cards, skipped


def sync_host(status_dir, host, transport=None, *, clock=time.time):
    """One all-or-nothing pull. Failed pulls retain every previously received card.

    A successful contact refreshes host health; only a higher sequence refreshes
    the card's receipt time. A terminal receipt is immutable. The configured id
    is authoritative, even if the remote hostname or PID matches this machine.
    """
    host_id = _identity(host.get("id"), "host id")
    project = _identity(host.get("project", "workspace"), "project")
    after = host.get("disconnect_after_s", 120)
    if type(after) not in (int, float) or not math.isfinite(after) or after < 1:
        raise ValueError("disconnect_after_s must be positive")
    source = {k: host.get(k, "") for k in ("endpoint", "status_dir")}
    path = cache_path(status_dir, host_id)
    with progress.jsonledger.lock_for(path), progress.jsonledger._file_lock(path):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {"schema": 1, "host_id": host_id, "source": source,
                     "cards": {}, "last_success": None, "last_try": 0}
        if state["source"] != source:
            raise ValueError("host id already belongs to another source; choose a new id")
        # Clock values are exclusively receiver-side and never move backwards.
        now = max(clock(), state["last_try"])
        accepted = 0
        try:
            incoming, skipped = _snapshot((transport or SSHTransport()).fetch(host))
            now = max(now, clock())
            for key, card in incoming.items():
                old = state["cards"].get(key)
                if old and (old["card"].get("finished") or card["seq"] <= old["card"]["seq"]):
                    continue
                state["cards"][key] = {"card": card, "received_at": now,
                                       "first_received_at": old["first_received_at"] if old else now}
                accepted += 1
            state.update(last_success=now, error="", skipped_legacy=skipped)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as e:
            state["error"] = str(e)[:1600]
        state.update(last_try=now, project=project, disconnect_after_s=after)
        progress._write_card(str(path), state)
    return {"host": host_id, "ok": not bool(state.get("error")),
            "accepted": accepted, "cached": len(state["cards"]),
            "skipped_legacy": state.get("skipped_legacy", 0), "error": state.get("error", "")}


def read_cache(status_dir):
    states = []
    for path in sorted((Path(status_dir) / ".remote").glob("*.json")):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("schema") == 1 and isinstance(state.get("cards"), dict):
                states.append(state)
        except (OSError, ValueError, AttributeError):
            continue
    return states


def host_status(state, now):
    last = state.get("last_success")
    connected = last is not None and not state.get("error") and max(0, now - last) <= state["disconnect_after_s"]
    return {"host_id": state["host_id"], "connected": connected,
            "last_success": last, "last_try": state["last_try"],
            "error": state.get("error", ""), "skipped_legacy": state.get("skipped_legacy", 0)}


def cached_cards(status_dir, now=None):
    """Project cached metadata into Runs without trusting remote paths or clocks."""
    now = time.time() if now is None else now
    out = []
    for state in read_cache(status_dir):
        contact = host_status(state, now)
        for entry in state["cards"].values():
            card = dict(entry["card"])
            # Remote timestamps are retained as evidence only. All UI ages,
            # ordering and stale/disconnected decisions use local receipts.
            card.update(remote_host_id=state["host_id"], remote=True,
                        remote_project=state["project"], remote_contact=contact,
                        remote_updated=card["updated"], remote_started=card["started"],
                        updated=entry["received_at"], started=entry["first_received_at"],
                        receipt_url=receipt_url(state["host_id"], card),
                        source="remote-receipt", sid="", project_root=None)
            out.append(card)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    pull = sub.add_parser("pull", help="one pull through existing OpenSSH configuration")
    pull.add_argument("--config", type=Path, required=True)
    pull.add_argument("--host", help="configured id; omit to pull every configured host")
    offline = sub.add_parser("import", help="import a fixture status directory or snapshot JSON")
    offline.add_argument("--host", required=True)
    offline.add_argument("--source", type=Path, required=True)
    offline.add_argument("--project", default="workspace")
    offline.add_argument("--disconnect-after-s", type=float, default=120)
    for parser in (pull, offline):
        parser.add_argument("--status-dir", type=Path, default=ROOT / "dashboard" / "status")
    args = ap.parse_args(argv)
    try:
        if args.command == "import":
            hosts = [{"id": args.host, "project": args.project,
                      "status_dir": str(args.source.resolve()),
                      "disconnect_after_s": args.disconnect_after_s}]
            transport = OfflineTransport(args.source)
        else:
            config = json.loads(args.config.read_text(encoding="utf-8-sig"))
            hosts = config["hosts"]
            if not isinstance(hosts, list) or not hosts:
                raise ValueError("config needs a nonempty hosts list")
            ids = [_identity(h.get("id"), "host id") for h in hosts]
            if len(set(ids)) != len(ids):
                raise ValueError("duplicate host ids")
            if args.host:
                hosts = [h for h in hosts if h["id"] == args.host]
                if not hosts:
                    raise ValueError("host not found in config")
            transport = SSHTransport()
        results = [sync_host(args.status_dir, host, transport) for host in hosts]
        print(json.dumps(results, ensure_ascii=False))
        return 0 if all(r["ok"] for r in results) else 1
    except (OSError, ValueError, TypeError, KeyError) as e:
        print(str(e), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
