"""Which workers are settled, so the live registry (children.json) can hand them to children-archive.jsonl (tools/childarchive.py).

A worker is settled when its pane is dead or stopped, nothing has touched it for SETTLED_S (24 h), nothing about it is still open (a report
nobody has cleared, a sign-off, a rework, a held row, a kept one not yet stopped, a first-mate loop still moving it), and nothing live hangs off it: no live worker
is its helper, child, mate subject or pickup. A helper goes with the task it serves, so a task still to review keeps its helpers live (their
words and gaps are on its row). Any doubt keeps the row live: the cost of a wrong keep is some megabytes, a wrong archive hides a row from a
surface that lists open work. The first mate and the ledgers only ever list open rows, which is why settled ones can leave without a reader
noticing; cost, ETA and the audits read the archive through tools/childarchive.history.
"""
SETTLED_S = 24 * 3600
STALE_REVIEW_S = 7 * 86400  # sign-off ledger retired 08-12: dead unreviewed rows older than 7d still archive cleanly

_STAMP_KEYS = ("stopped_at", "ready_at", "brought_at", "asked_at", "holding_at", "reported", "mailed", "later")


def _num(v):
    if isinstance(v, bool) or v is None: return None
    try: return float(v)
    except (ValueError, TypeError): return None


def last_touch(r):
    """The latest time anything moved on this row: its own clocks and the stamps its delegate row carries (a Pass, a note, a rework)."""
    if not isinstance(r, dict): return 0.0
    t = [_num(r.get(k)) or 0.0 for k in ("changed", "last_progress")]
    d = r.get("delegate")
    if isinstance(d, dict):
        for k, v in d.items():
            val = v if (k in _STAMP_KEYS or k.endswith("_at")) else (v.get("at") if isinstance(v, dict) else None)
            if isinstance(val, (int, float)) and not isinstance(val, bool): t.append(float(val))
    return max(t)


def _refs(r):
    """The keys this row hangs on: its parent, the task it serves, the one it reviews, the one it picks up, its earlier parents."""
    if not isinstance(r, dict): return set()
    d = r.get("delegate") if isinstance(r.get("delegate"), dict) else {}
    prev = r.get("previous_parents")
    raw = [r.get("parent_key"), d.get("serves"), d.get("mate_of"), d.get("picks_up"), *(prev if isinstance(prev, (list, tuple, set)) else ())]
    return {x for x in raw if isinstance(x, str) and x}


def _quiet(r, now, loop_open=()):
    """This row on its own: stopped, old, nothing open on it."""
    d = r.get("delegate") if isinstance(r, dict) else None
    if not isinstance(d, dict) or not r.get("child_key") or not (r.get("cancelled") or r.get("status") == "dead"):
        return False
    if now - last_touch(r) < SETTLED_S:
        return False
    later = d.get("later")
    kept = d.get("keep") and not r.get("cancelled")
    if kept or d.get("dropped") or d.get("together") or d.get("rework") or (isinstance(later, (int, float)) and not isinstance(later, bool) and later > 0):
        return False
    mate = d.get("mate")
    return not (isinstance(mate, dict) and mate.get("state") in loop_open)


def settled(records, now):
    """The keys of `records` ({key: row}) that can move to the archive now."""
    try:
        from . import signoff
    except Exception:                      # noqa: BLE001 - cannot tell what is open: move nothing
        return []
    cand = {k for k, r in records.items() if _quiet(r, now, signoff.LOOP_OPEN)}
    refs = {}
    for k, r in records.items():
        for x in _refs(r):
            refs.setdefault(x, set()).add(k)
    open_words = (signoff.AWAITING, signoff.REVIEW)
    changed = True
    while changed:
        changed = False
        for k in list(cand):
            r = records[k]
            top = signoff.task_key(r, records)
            drop = (top != k and top not in cand) or any(x not in cand for x in refs.get(k, ()))
            if not drop:
                try:
                    w = signoff.word(records[top], records)
                    drop = w in open_words and now - last_touch(records[top]) < STALE_REVIEW_S
                except Exception:          # noqa: BLE001
                    drop = True
            if drop:
                cand.discard(k)
                changed = True
    return sorted(cand)
