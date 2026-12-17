"""Peer messages: agents in a group talk directly (`workbench/peer.py`).
Groups = static `GROUPS` merged with `.workbench/peers.json` (`peer.py join|leave|groups`).
"""
import json, os, secrets, time
from pathlib import Path

WS = Path(__file__).resolve().parents[2]
LOG = WS / ".workbench" / "logs" / "peers.jsonl"
CONFIG = WS / ".workbench" / "peers.json"
MAX_CHARS = 2000

GROUPS = {}

HEAD = "[Peer message from {sender} ({group}), id {id}]"
TAIL = ("(From another {group} mate, not from the owner: no quote of his and no licence beyond your brief. Act on it if it bears on "
        "your part; answer the sender directly only when it needs an answer, short: "
        "`python workbench/peer.py send {sender} \"...\" --re {id}`. Never pass it on to the owner's chat.)")
BUSY_TAIL = " It reached you mid-turn: carry on with that turn; do not end it with [quiet] because of this message."


class PeerError(ValueError):
    """A refused peer send; the text says why and what to do instead."""


def _load_file(config=None):
    try:
        data = json.loads(Path(config or CONFIG).read_text(encoding="utf-8"))
        return {g: [r for r in rs if isinstance(r, dict) and r.get("name") and r.get("key")]
                for g, rs in data.items() if isinstance(g, str) and isinstance(rs, list)} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def all_groups(groups=None, config=None):
    if groups is not None:
        return groups
    return {**{g: list(rs) for g, rs in GROUPS.items()}, **_load_file(config)}


def _save_file(data, config=None):
    p = Path(config or CONFIG)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp." + secrets.token_hex(3))
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def join_group(group, name, key, receives=True, config=None):
    group, name, key = str(group or "").strip().lower(), str(name or "").strip(), str(key or "").strip()
    if not (group and name and key):
        raise PeerError("group, name, and key are required")
    data = _load_file(config)
    rows = [r for r in data.get(group, list(GROUPS.get(group, []))) if r["key"] != key and r["name"].lower() != name.lower()]
    row = {"name": name, "key": key, **({} if receives else {"receives": False})}
    data[group] = rows + [row]
    _save_file(data, config)
    return row


def leave_group(group, ref, config=None):
    group, ref_l = str(group or "").strip().lower(), str(ref or "").strip().lower()
    data = _load_file(config)
    rows = data.get(group, list(GROUPS.get(group, [])))
    kept = [r for r in rows if r["key"] != ref and r["name"].lower() != ref_l]
    if len(kept) == len(rows):
        raise PeerError(f"no mate {ref!r} in {group}")
    if kept:
        data[group] = kept
    else:
        data.pop(group, None)
    _save_file(data, config)
    return len(rows) - len(kept)


def member(key, groups=None):
    for g, rows in all_groups(groups).items():
        for r in rows:
            if r["key"] == key:
                return g, r
    return None, None


def resolve(group, ref, groups=None):
    rows = all_groups(groups)[group]
    ref_l = str(ref or "").strip().lower()
    hit = [r for r in rows if r["key"] == ref or r["name"].lower() == ref_l] or \
          [r for r in rows if ref_l and r["name"].lower().startswith(ref_l)]
    if len(hit) != 1:
        names = ", ".join(r["name"] for r in rows if r.get("receives", True))
        raise PeerError(f"{'no' if not hit else 'more than one'} {group} mate matches {ref!r}; the mates: {names}")
    return hit[0]


def compose(sender, group, mid, text, busy):
    tail = TAIL.format(group=group.upper(), sender=sender, id=mid) + (BUSY_TAIL if busy else "")
    return f"{HEAD.format(sender=sender, group=group.upper(), id=mid)} {text.strip()}\n\n{tail}"


def _write(row, log=None):
    p = Path(log or LOG)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _busy(client, key):
    try:
        s = next((a for a in client.request("/api/agent/live")["agents"] if a.get("key") == key), None)
        return True if s is None else bool(s.get("running") or s.get("queued"))
    except Exception:  # noqa: BLE001
        return True


def send(client, sender_key, to, text, re_id=None, groups=None, log=None, now=None):
    groups, text = all_groups(groups), str(text or "").strip()
    group, me = member(sender_key, groups)
    if not group:
        raise PeerError(f"this pane ({sender_key or 'no $WB_AGENT_KEY'}) is in no peer group; groups: "
                        + "; ".join(f"{g}: {', '.join(r['name'] for r in rs)}" for g, rs in groups.items()))
    target = resolve(group, to, groups)
    row = {"id": "p-" + secrets.token_hex(3), "t": now or time.time(), "group": group, "from": me["name"], "from_key": me["key"],
           "to": target["name"], "to_key": target["key"], "text": text[:MAX_CHARS], **({"re": re_id} if re_id else {})}
    problem = ("empty message" if not text else
               f"{len(text)} characters; a peer message is short (max {MAX_CHARS}): put the detail in a file and send its path" if len(text) > MAX_CHARS else
               "that is you" if target["key"] == me["key"] else
               (f"{target['name']} is the owner's chat and takes no peer messages; it reads them all in "
                "`python workbench/peer.py log`. What it must hear goes in your own report as usual") if not target.get("receives", True) else None)
    if problem:
        _write({**row, "refused": problem}, log)
        raise PeerError(problem)
    busy = _busy(client, target["key"])
    got = client.post(target["key"], compose(me["name"], group, row["id"], text, busy), quiet=not busy, priority=True)
    row["delivery"] = "next tool boundary (it was mid-turn)" if busy else "own quiet turn (it was idle)"
    if isinstance(got, dict) and got.get("error"):
        row["error"] = str(got["error"])[:300]
    elif isinstance(got, dict) and got.get("memory_wait"):
        row["delivery"] = "kept: its CLI waits for memory, delivered when room returns"
    _write(row, log)
    if row.get("error"):
        raise PeerError(f"{target['name']} refused it: {row['error']}")
    return row


def read(log=None, since=0, group=None, who=None):
    out = []
    try:
        lines = Path(log or LOG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("t", 0) >= since and (not group or r.get("group") == group) and (not who or who.lower() in (str(r.get("from")).lower(), str(r.get("to")).lower())):
            out.append(r)
    return out


def answered(rows):
    out = {}
    for i, r in enumerate(rows):
        if r.get("refused") or r.get("error"):
            continue
        for later in rows[i + 1:]:
            if not (later.get("refused") or later.get("error")) and (later.get("re") == r["id"] or (not later.get("re") and later["from"] == r["to"] and later["to"] == r["from"])):
                out[r["id"]] = later
                break
    return out
