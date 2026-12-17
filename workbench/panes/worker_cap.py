"""Open workers per orchestrator: at most CAP at once, the rest wait in a queue (panes/worker_cap.py)."""
CAP = 30
RUNNING = ("registered", "running", "stalled")
BURN_HINT = ("delegate: note: this pane runs a burn/orchestrator loop goal; it hosts worker work, not teaching. "
             "Teaching chats go in their own pane (burn 2026-10-24, load-x4).")

def asked(text):
    from panes import delegation
    if delegation.QUIET.match(str(text or "")): return False
    lines = [x for x in str(text or "").splitlines() if x.strip()]
    return bool(lines) and lines[-1].rstrip(" \t*_`\"')>]").endswith("?")

def is_open(r):
    if not isinstance(r, dict) or not r.get("delegate") or r.get("cancelled"): return False
    st = r.get("status")
    return st in RUNNING or (st == "idle" and asked(r.get("last_text")))

def open_workers(rows, parent):
    return sorted((r for r in rows if r.get("parent_key") == parent and is_open(r)), key=lambda r: r.get("created") or 0)

def free_slots(rows, parent, cap=None):
    return max(0, (CAP if cap is None else cap) - len(open_workers(rows, parent)))

def queued(parent):
    from panes import parked
    return [r for r in parked.items(parent=parent) if r.get("queued")]

def enqueue(name, brief, parent, project, kind=None, item=None, **extra):
    from panes import parked
    if item is not None:
        row = item if item.get("queued") and not extra else parked.update(item["id"], queued=True, **extra) or item
    else:
        row = parked.park(name, brief, parent, project, kind=kind, queued=True, **extra)
    ids = [r["id"] for r in queued(parent)]
    return row, (ids.index(row["id"]) + 1 if row["id"] in ids else len(ids) + 1)

def _row_line(r):
    d = r.get("delegate") if isinstance(r.get("delegate"), dict) else {}
    st = r.get("status") or "?"
    if st == "idle": st = "waiting on a question"
    return f'  - "{d.get("name") or r.get("child_key")}" {r.get("child_key")} ({st})'

def refusal(name, open_rows, row, pos, cap=None):
    cap = CAP if cap is None else cap
    return (f'delegate: refused "{name}": this pane already has {len(open_rows)} open workers and the cap is {cap} per '
            f"orchestrator (panes/worker_cap.py, burn 2026-10-24 load-x4). Open now:\n"
            + "\n".join(_row_line(r) for r in open_rows)
            + f"\nIts brief is kept in the queue as {row['id']}, position {pos}. When a worker stops, start it with "
              f"`delegate.py start --parked {row['id']}`.")

def memory_refusal(name, room, row, pos):
    return (f'delegate: "{name}" waits for memory: {room.get("why")}. Its brief is kept in the queue as {row["id"]}, '
            f"number {pos} of all waiting, and it starts by itself when room returns, oldest first (panes/memqueue.py). "
            "Do not start it again.")

def burn_goal(parent):
    try:
        from panes import agentloop
        e = agentloop.get(parent) or {}
    except Exception: return False
    return bool(e.get("on")) and "burn" in str(e.get("goal") or "").lower()
