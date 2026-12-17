"""Events — the dated things that are not work: trips, conferences, deadlines.

A SERVICE, NOT A PANE. It exports ROUTES and no PANE, so the routes mount and
nothing appears in the nav. Home's month panel renders these; this module owns
them. Agents use the CLI at the bottom.

WHY A SECOND LEDGER. The todo queue answers "what has to be built"; a row there
is executable work with a status, a stage and an agent burning tokens on it.
"in the city from the 14th" is none of those — it has no owner in the build sense,
it is never `doing`, and forcing it into the queue would put a dozen rows that
can never be worked through in front of the one session that reads that queue
to decide what to build next. So the calendar gets its own file,
`registry/events.jsonl`, same JSONL-per-project convention as todo.jsonl and
runs.jsonl, and the month panel joins the two on screen rather than in storage.

FIELDS PER EVENT:
  id, created, updated, version   — version is the optimistic-lock token.
  title                           — "Prague animal science days"
  start, end                      — YYYY-MM-DD. An empty `end` is a one-day
                                    event; otherwise the event spans start..end
                                    inclusive and `end` may not precede `start`.
  start_time, end_time            — HH:MM, 24 h, local time; both optional.
                                    No `start_time` (or a line written before
                                    2026-10-05 that has neither key) is an
                                    all-day event. `start_time` is the time on
                                    the start day, `end_time` the time on the
                                    last day; an end time needs a start time.
                                    The dates stay plain dates, so every reader
                                    that only knows `start`/`end` keeps working.
  place                          — free text: "the city", "SRCE cluster", "".
  kind                            — meeting/travel/conference/deadline/personal/other.
                                    Colour and grouping on the panel, nothing
                                    more; the list stays short on purpose.
  note                            — anything the date alone does not say.
  project                         — the project id this belongs to, or
                                    "workspace" for a company-wide event. The
                                    month panel is company-wide and shows every
                                    ledger; the field is what its filter uses.
  status                          — active | dropped. A drop is a flag, never a
                                    deleted line: "why is the Novi Sad trip
                                    gone" has to be answerable.

ONE VALIDATED PATH. add, edit and drop all go through `_mutate`: take the
per-file lock, re-read the whole ledger fresh, apply exactly one change, write
the whole file back through a temp file in the same directory, fsynced, swapped
in with os.replace. There is no window where the ledger is half-written, and no
second code path that skips the date and length checks — the HTTP routes and
the CLI both call the same `_apply_*` functions. Writes to an existing event
carry the version the caller last saw and are refused on a mismatch, with the
fresh event handed back.

Crash-safe storage is shared with Todo through workbench/jsonledger.py.

TIMES. The routes take `start_time`/`end_time` as HH:MM, or a combined
`2026-10-14T14:00` / `2026-10-14 14:00` in `start` (and `end`). The CLI takes
`--time` and `--end-time`, and as a convenience for dictated times also
"2pm", "2:30 pm", "14h", "14h30" and "noon"; a bare "2" is refused, because
it could be either half of the day.

CLI:
  python workbench/panes/events.py list [--month 2026-09] [--all]
  python workbench/panes/events.py add "Prague animal science days" \\
      --start 2026-09-23 --end 2026-09-26 --place Prague --kind conference
  python workbench/panes/events.py add "Dentist" --start 2026-10-14 --time 2pm
  python workbench/panes/events.py set <id> [--title ...] [--start ...] [--end ...]
                                       [--time 14:00|""] [--end-time 15:30|""]
  python workbench/panes/events.py drop <id>
"""
import calendar
import random
import re
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:                # so `python events.py ...` works
    sys.path.insert(0, str(_HERE.parent))
import core                                                    # noqa: E402
from jsonledger import read_all as _read_all, mutate as _mutate


LEDGER_REL = "registry/events.jsonl"

KINDS = ("meeting", "travel", "conference", "deadline", "personal", "other")
STATUSES = ("active", "dropped")

MAX_TITLE, MAX_PLACE, MAX_NOTE = 200, 80, 2000

_ID_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"


class _EventError(Exception):
    pass


class _Stale(Exception):
    """A write named a version that no longer matches the line on disk. Carries
    the fresh event so the caller can show what changed instead of failing bare."""
    def __init__(self, item):
        super().__init__("stale write")
        self.item = item


# ── ids, timestamps, cleaning ───────────────────────────────────────────
def _b36(n, width):
    if n <= 0:
        return "0".rjust(width, "0")
    s = ""
    while n:
        n, r = divmod(n, 36)
        s = _ID_ALPHABET[r] + s
    return s.rjust(width, "0")


def _new_id():
    """8-char base-36 millisecond stamp plus 3 random chars: sortable by
    creation, and two events born in the same millisecond never collide."""
    ms = int(time.time() * 1000)
    return _b36(ms, 8) + "".join(random.choice(_ID_ALPHABET) for _ in range(3))


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _clean(s, limit):
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(s or ""))
    return re.sub(r"[ \t]+", " ", s).strip()[:limit]


def _clean_multiline(s, limit):
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(s or ""))
    return s.replace("\r\n", "\n").replace("\r", "\n").strip()[:limit]


def _clean_date(s, field):
    """A date is a real calendar day or it is not stored. An empty string is
    allowed where the field is optional; the caller decides that, not this."""
    s = _clean(s, 10)
    if not s:
        return ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise _EventError(f"{field} must be YYYY-MM-DD, got {s!r}")
    try:
        time.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise _EventError(f"{field} is not a real date: {s}")
    return s


def _clean_kind(s):
    s = _clean(s, 20).lower()
    return s if s in KINDS else "other"


def _clean_span(start, end):
    start = _clean_date(start, "start")
    end = _clean_date(end, "end")
    if not start:
        raise _EventError("start is required (YYYY-MM-DD)")
    if end and end < start:
        raise _EventError(f"end {end} is before start {start}")
    return start, end


TIME_FORMS = "HH:MM, 24 h (14:00), or a combined 2026-10-14T14:00 in start"


def _clean_time(s, field):
    """HH:MM or nothing. "9:05" is padded to "09:05"; anything else is refused
    with the accepted forms, never guessed: a route caller is a program and
    can send the right shape."""
    s = _clean(s, 10)
    if not s:
        return ""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise _EventError(f"{field} must be {TIME_FORMS}; got {s!r}")
    return f"{int(m[1]):02d}:{m[2]}"


def _split_when(s):
    """'2026-10-14T14:00' or '2026-10-14 14:00' -> ('2026-10-14', '14:00');
    a plain date -> (date, ''). The time half is cleaned by the caller."""
    s = _clean(s, 40)
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[T ]+(.+))?", s)
    if not m:
        return s, ""
    return m[1], (m[2] or "").strip()


def _clean_when(start, end, start_time="", end_time=""):
    """The four fields of an event's place in time, validated as one set.

    A time given inside `start` and again in `start_time` must agree; two
    different answers to "when" is a typo, and picking one hides it."""
    start, t_in = _split_when(start)
    end, e_in = _split_when(end)
    start, end = _clean_span(start, end)
    out = []
    for field, inline, given in (("start_time", t_in, start_time),
                                 ("end_time", e_in, end_time)):
        inline, given = _clean_time(inline, field), _clean_time(given, field)
        if inline and given and inline != given:
            raise _EventError(f"{field} given twice: {inline} in the date "
                              f"and {given} on its own")
        out.append(inline or given)
    start_time, end_time = out
    if end_time and not start_time:
        raise _EventError("an end time needs a start time")
    if end_time and (not end or end == start) and end_time <= start_time:
        raise _EventError(f"end time {end_time} is not after start time "
                          f"{start_time}")
    return start, end, start_time, end_time


# ── the ledger: read whole, write whole, never truncate in place ───────
def _resolve(pid):
    root = core.proot(pid)
    return root, core.safe(root, LEDGER_REL)


def _stamp(path):
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""



def _run(path, fn, **kw):
    try:
        return _mutate(path, fn, **kw)
    except _Stale as e:
        return {"error": "stale write refused — this event changed "
                          "elsewhere since you loaded it; reload it and try "
                          "again", "item": e.item}
    except _EventError as e:
        return {"error": str(e)}


def _find(items, id_):
    for i, it in enumerate(items):
        if it.get("id") == id_:
            return i, it
    return None, None


def _check_version(it, v):
    if v is None:
        return
    try:
        ok = not isinstance(v, bool) and int(it.get("version", 1)) == int(v)
    except (TypeError, ValueError, OverflowError):
        ok = False
    if not ok:
        raise _Stale(it)


def _bump(it):
    it["updated"] = _now()
    it["version"] = int(it.get("version", 1)) + 1


def _sort_key(it):
    """By day; within a day the all-day events first (an empty time sorts
    before any HH:MM), then the timed ones by start time."""
    return (it.get("start", ""), it.get("start_time", ""), it.get("end", ""),
            it.get("end_time", ""), it.get("created", ""))


def is_over(ev, today, now):
    """True once an event is behind you. `today` is YYYY-MM-DD, `now` HH:MM,
    both local. An all-day event lasts its whole last day. A timed one is over
    at its end time, or, with no end time, once its start time has passed:
    at 18:00 a 09:00 appointment is not "upcoming" any more."""
    start = ev.get("start", "")
    last = ev.get("end", "") or start
    if last != today:
        return bool(last) and last < today
    if ev.get("end_time"):
        return ev["end_time"] <= now
    if ev.get("start_time") and start == last:
        return ev["start_time"] < now
    return False


# ── mutations (shared by the HTTP routes and the CLI) ───────────────────
def _apply_add(items, title, start, end="", place="", kind="", note="",
               project="workspace", start_time="", end_time=""):
    title = _clean(title, MAX_TITLE)
    if not title:
        raise _EventError("an event needs a title")
    start, end, start_time, end_time = _clean_when(start, end, start_time,
                                                   end_time)
    it = {"id": _new_id(), "created": _now(), "updated": _now(), "version": 1,
          "title": title, "start": start, "end": end,
          "start_time": start_time, "end_time": end_time,
          "place": _clean(place, MAX_PLACE), "kind": _clean_kind(kind),
          "note": _clean_multiline(note, MAX_NOTE),
          "project": _clean(project or "workspace", 60), "status": "active"}
    items.append(it)
    return items, {"ok": True, "item": it}


def _apply_edit(items, id_, v, patch):
    i, it = _find(items, id_)
    if it is None:
        raise _EventError(f"no event {id_}")
    _check_version(it, v)
    # The span is validated as one set against whatever the event will hold
    # AFTER the patch, so moving only the start of a trip cannot leave an end
    # date sitting before it, and moving a day keeps its time. A line from
    # before times existed gains the two keys only when a patch touches when.
    when = ("start", "end", "start_time", "end_time")
    if any(k in patch for k in when):
        vals = [patch.get(k, it.get(k, "")) for k in when]
        # a combined "2026-10-14T15:00" in a patched start/end replaces the
        # stored time unless the patch also names that time on its own
        for k, tk in (("start", "start_time"), ("end", "end_time")):
            if k in patch and tk not in patch and _split_when(patch[k])[1]:
                vals[when.index(tk)] = ""
        # clearing the start time makes the event all-day, end time included
        if "start_time" in patch and not _clean(patch["start_time"], 10) \
                and "end_time" not in patch:
            vals[3] = ""
        (it["start"], it["end"], it["start_time"],
         it["end_time"]) = _clean_when(*vals)
    if "title" in patch:
        t = _clean(patch["title"], MAX_TITLE)
        if not t:
            raise _EventError("an event needs a title")
        it["title"] = t
    if "place" in patch:
        it["place"] = _clean(patch["place"], MAX_PLACE)
    if "kind" in patch:
        it["kind"] = _clean_kind(patch["kind"])
    if "note" in patch:
        it["note"] = _clean_multiline(patch["note"], MAX_NOTE)
    if "project" in patch:
        it["project"] = _clean(patch["project"] or "workspace", 60)
    _bump(it)
    items[i] = it
    return items, {"ok": True, "item": it}


def _apply_drop(items, id_, v, undo=False):
    """A flag, not a deletion: a cancelled trip stays answerable."""
    i, it = _find(items, id_)
    if it is None:
        raise _EventError(f"no event {id_}")
    _check_version(it, v)
    it["status"] = "active" if undo else "dropped"
    _bump(it)
    items[i] = it
    return items, {"ok": True, "item": it}


# ── reading ────────────────────────────────────────────────────────────
def _month_bounds(month):
    """('2026-09-01', '2026-09-30') for '2026-09'. Raises on anything else."""
    if not re.fullmatch(r"\d{4}-\d{2}", str(month or "")):
        raise _EventError(f"month must be YYYY-MM, got {month!r}")
    y, m = int(month[:4]), int(month[5:7])
    if not (1 <= y <= 9999 and 1 <= m <= 12):
        raise _EventError(f"month must be YYYY-MM, got {month!r}")
    return f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"


def in_month(ev, first, last):
    """Overlap, not containment: a trip that starts in August and ends in
    September belongs to both months, and the month you are looking at is
    the one that has to show it."""
    start = ev.get("start", "")
    end = ev.get("end", "") or start
    return bool(start) and start <= last and end >= first


def read_project(pid, include_dropped=False):
    """Every active event in one project's ledger. The building block Home's
    month panel walks — it calls this once per project root, so the panel is
    company-wide without this module knowing anything about panels.

    `include_dropped` is for the recent-changes section, which exists to show
    what was CANCELLED as much as what was added."""
    root, path = _resolve(pid)
    out = []
    for ev in _read_all(path):
        if not include_dropped and ev.get("status", "active") != "active":
            continue
        ev = dict(ev)
        ev.setdefault("project", pid)
        ev["ledger"] = pid
        out.append(ev)
    out.sort(key=_sort_key)
    return out


def read_all_projects(include_dropped=False):
    """Every project's ledger plus the workspace one, deduplicated by id."""
    seen, out = set(), []
    for pid in ["workspace"] + [p["id"] for p in core.projects()]:
        try:
            evs = read_project(pid, include_dropped)
        except (OSError, ValueError):
            continue
        for ev in evs:
            eid = ev.get("id")
            if not eid or eid in seen:
                continue
            seen.add(eid)
            out.append(ev)
    out.sort(key=_sort_key)
    return out


def month(month_str, project=""):
    """The events overlapping a month, optionally one project's only."""
    first, last = _month_bounds(month_str)
    evs = read_project(project) if project else read_all_projects()
    return [e for e in evs if in_month(e, first, last)]


# ── HTTP ───────────────────────────────────────────────────────────────
def _list(q):
    pid = (q.get("project") or [""])[0]
    mon = (q.get("month") or [""])[0]
    show_all = (q.get("all") or [""])[0] in ("1", "true")
    try:
        if mon and not show_all:
            items = month(mon, pid)
        else:
            items = read_project(pid) if pid else read_all_projects()
    except _EventError as e:
        return {"error": str(e)}
    root, path = _resolve(pid or "workspace")
    return {"items": items, "project": pid, "month": mon, "kinds": list(KINDS),
            "file": LEDGER_REL, "stamp": _stamp(path)}


def _route_add(q, body):
    body = body if isinstance(body, dict) else {}
    pid = _clean(body.get("project") or (q.get("project") or ["workspace"])[0], 60)
    root, path = _resolve(pid)
    res = _run(path, _apply_add, title=body.get("title", ""),
               start=body.get("start", ""), end=body.get("end", ""),
               place=body.get("place", ""), kind=body.get("kind", ""),
               note=body.get("note", ""), project=pid,
               start_time=body.get("start_time", ""),
               end_time=body.get("end_time", ""))
    if "error" not in res:
        res["stamp"] = _stamp(path)
    return res


def _route_edit(q, body):
    body = body if isinstance(body, dict) else {}
    pid = _clean(body.get("ledger") or (q.get("project") or ["workspace"])[0], 60)
    root, path = _resolve(pid)
    patch = {k: body[k] for k in ("title", "start", "end", "start_time",
                                  "end_time", "place", "kind", "note")
             if k in body}
    res = _run(path, _apply_edit, id_=str(body.get("id") or ""),
               v=body.get("v"), patch=patch)
    if "error" not in res:
        res["stamp"] = _stamp(path)
    return res


def _route_drop(q, body):
    body = body if isinstance(body, dict) else {}
    pid = _clean(body.get("ledger") or (q.get("project") or ["workspace"])[0], 60)
    root, path = _resolve(pid)
    res = _run(path, _apply_drop, id_=str(body.get("id") or ""),
               v=body.get("v"), undo=bool(body.get("undo")))
    if "error" not in res:
        res["stamp"] = _stamp(path)
    return res


ROUTES = {
    "/api/events/list": _list,
    "/api/events/add": _route_add,
    "/api/events/edit": _route_edit,
    "/api/events/drop": _route_drop,
}


# ── CLI ────────────────────────────────────────────────────────────────
CLI_TIME_FORMS = "14:00, 9:30, 2pm, 2:30 pm, 14h, 14h30 or noon"


def _cli_time(s, field):
    """A dictated time to HH:MM, for the CLI only: "2pm", "2:30 pm", "14h",
    "14h30", "noon". An empty string passes through (it clears a time on
    `set`). A bare number is refused: "2" could be 02:00 or 14:00."""
    # "2.30 p.m." -> "2:30 pm": a dot between digits is a separator, else noise
    s = re.sub(r"(?<=\d)\.(?=\d)", ":", str(s or "").strip().lower())
    s = s.replace(".", "")
    if not s:
        return ""
    if s == "noon":
        return "12:00"
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*([ap])m?", s)
    if m and 1 <= int(m[1]) <= 12 and int(m[2] or 0) <= 59:
        h = int(m[1]) % 12 + (12 if m[3] == "p" else 0)
        return f"{h:02d}:{m[2] or '00'}"
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2})|h(\d{2})?)", s)
    mins = m and (m[2] or m[3] or "00")
    if m and int(m[1]) <= 23 and int(mins) <= 59:
        return f"{int(m[1]):02d}:{mins}"
    raise _EventError(f"{field}: cannot read {s!r} as a time; use "
                      f"{CLI_TIME_FORMS}")


def _cli_when(s, field):
    """A CLI date that may carry a time: "2026-10-14 2pm" -> "2026-10-14T14:00".
    The date half is left for the shared validation to judge."""
    if s is None:
        return None
    day, t = _split_when(s)
    return day + ("T" + _cli_time(t, field) if t else "")


def _span_label(ev):
    """'2026-10-14 14:00–15:30', '2026-09-23 → 2026-09-26', a bare date."""
    st, et = ev.get("start_time", ""), ev.get("end_time", "")
    end = ev.get("end", "")
    if not end or end == ev["start"]:
        return ev["start"] + (" " + st if st else "") + ("–" + et if et else "")
    return (ev["start"] + (" " + st if st else "") + " → " + end
            + (" " + et if et else ""))


def _fmt(ev):
    span = _span_label(ev)
    bits = [ev["id"], span.ljust(23), f"[{ev.get('kind', 'other')}]", ev["title"]]
    if ev.get("place"):
        bits.append("— " + ev["place"])
    if ev.get("status") == "dropped":
        bits.append("(dropped)")
    return "  ".join(bits)


def _cli_list(args):
    pid = args.project if args.project != "workspace" or args.this else ""
    if args.month:
        items = month(args.month, pid)
    else:
        items = read_project(pid) if pid else read_all_projects()
    for ev in items:
        print(_fmt(ev))
    print(f"{len(items)} event(s)"
          + (f" in {args.month}" if args.month else "")
          + (f" in {pid}" if pid else " across every ledger"))


def _cli_times(args):
    """Turn the CLI's dictated forms into the shapes the shared path takes.
    Mutates `args`; raises _EventError with the accepted forms."""
    args.start = _cli_when(args.start, "start")
    args.end = _cli_when(args.end, "end")
    for k in ("time", "end_time"):
        if getattr(args, k) is not None:
            setattr(args, k, _cli_time(getattr(args, k), "--" + k.replace("_", "-")))


def _cli_add(args):
    root, path = _resolve(args.project)
    try:
        _cli_times(args)
    except _EventError as e:
        print(e)
        return 1
    res = _run(path, _apply_add, title=args.title, start=args.start,
               end=args.end, place=args.place, kind=args.kind, note=args.note,
               project=args.project, start_time=args.time or "",
               end_time=args.end_time or "")
    print(res["error"] if "error" in res else _fmt(res["item"]))
    return 1 if "error" in res else 0


def _cli_set(args):
    root, path = _resolve(args.project)
    try:
        _cli_times(args)
    except _EventError as e:
        print(e)
        return 1
    patch = {k: getattr(args, k) for k in ("title", "start", "end", "place",
                                           "kind", "note")
             if getattr(args, k) is not None}
    if args.time is not None:
        patch["start_time"] = args.time
    if args.end_time is not None:
        patch["end_time"] = args.end_time
    if not patch:
        print("nothing to set")
        return 1
    res = _run(path, _apply_edit, id_=args.id, v=None, patch=patch)
    print(res["error"] if "error" in res else _fmt(res["item"]))
    return 1 if "error" in res else 0


def _cli_drop(args):
    root, path = _resolve(args.project)
    res = _run(path, _apply_drop, id_=args.id, v=None, undo=args.undo)
    print(res["error"] if "error" in res else _fmt(res["item"]))
    return 1 if "error" in res else 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(
        prog="events.py",
        description="The month's dated things: trips, conferences, deadlines.")
    ap.add_argument("--project", default="workspace",
                     help="which ledger to write, or read with --this "
                          "(default: workspace, the company-wide one)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="print events (every ledger unless --this)")
    p.add_argument("--month", help="YYYY-MM; events OVERLAPPING it")
    p.add_argument("--this", action="store_true",
                    help="only --project's ledger, not every project's")

    p = sub.add_parser("add", help="file a new event")
    p.add_argument("title")
    p.add_argument("--start", required=True,
                   help="YYYY-MM-DD, or with a time: '2026-10-14 14:00'")
    p.add_argument("--end", default="", help="YYYY-MM-DD; omit for one day")
    p.add_argument("--time", help="start time: " + CLI_TIME_FORMS
                                  + "; omit for all day")
    p.add_argument("--end-time", help="end time, same forms; needs --time")
    p.add_argument("--place", default="")
    p.add_argument("--kind", default="other", choices=list(KINDS))
    p.add_argument("--note", default="")

    p = sub.add_parser("set", help="change an event")
    p.add_argument("id")
    for f in ("title", "start", "end", "place", "note"):
        p.add_argument("--" + f)
    p.add_argument("--time", help='start time; "" makes it all-day')
    p.add_argument("--end-time", help='end time; "" clears it')
    p.add_argument("--kind", choices=list(KINDS))

    p = sub.add_parser("drop", help="cancel an event (kept, flagged)")
    p.add_argument("id")
    p.add_argument("--undo", action="store_true", help="put it back")

    args = ap.parse_args(argv)
    return {"list": _cli_list, "add": _cli_add, "set": _cli_set,
            "drop": _cli_drop}[args.cmd](args) or 0


if __name__ == "__main__":
    sys.exit(main())
