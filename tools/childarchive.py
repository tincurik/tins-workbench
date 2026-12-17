"""The worker registry's archive: children-archive.jsonl, next to children.json.

21-11: children.json had grown to 28.8 MB (2,345 workers, ~2,220 of them dead or cancelled). The child monitor deep-copied every row every
5 s tick and every child-list poll (~145 ms), and about ten pane modules read the file whole. Workers settled for over a day now move to this
append-only file (`panes/child_archive.py` decides which; `Monitor.archive` writes them). The live file keeps the running and the recent.

One JSON object per line, the row as it stood when archived, `child_key` first so a lookup compares bytes and parses nothing. Nothing is ever
deleted or rewritten: a worker that comes back (a note, a cancel, a re-registration) is copied back into the live file and the archive keeps its
older line; every reader lets the live row win over any archived one, and a later archived line win over an earlier one.

Stdlib only, no threads (the watcher and the audit tools import it; tools/jsonstream.py has the same constraint)."""
import json
import os
import re
from pathlib import Path

NAME = "children-archive.jsonl"
_CREATED_RE = re.compile(rb",\s*\"created\":\s*(-?\d+(?:\.\d+)?)(?=[,}\s])")


def archive_path(live):
    """children-archive.jsonl beside a children.json (any path of that registry's directory)."""
    return Path(live).with_name(NAME)


def _line(row):
    key = str(row["child_key"])
    return (json.dumps({"child_key": key, **row}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def append(live, rows):
    """Add `rows` to the archive and fsync; the caller removes them from the live file only after this returns. A torn last line (a crash
    in the middle of an earlier append) gets its newline first, so the new lines start clean and readers skip the torn one."""
    rows = list(rows)
    if not rows:
        return 0
    path = archive_path(live)
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = b"".join(_line(r) for r in rows)
    with open(path, "ab+") as f:
        size = f.seek(0, os.SEEK_END)
        if size:
            f.seek(size - 1)
            if f.read(1) != b"\n":
                blob = b"\n" + blob
        f.seek(0, os.SEEK_END)
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    return len(rows)


def _key_of(line):
    """The child_key of a line, from its first bytes; None for a line that is not one of ours."""
    if not line.startswith(b'{"child_key":"'):
        return None
    j = line.find(b'"', 14)
    while j > 0 and line[j - 1:j] == b"\\":              # a quote inside the key (keys are [A-Za-z0-9_.:-], so never in practice)
        j = line.find(b'"', j + 1)
    if j < 0:
        return None
    try:
        return line[14:j].decode("utf-8")
    except UnicodeDecodeError:
        return None


class Index:
    """{child_key: (offset, length) of its last line}. Built by one pass over the keys (no JSON parsed) and extended by what was appended
    since: the file only grows. Keep one per process that looks rows up."""

    def __init__(self, live):
        self.path = archive_path(live)
        self.pos = 0
        self.at = {}

    def refresh(self):
        try:
            size = self.path.stat().st_size
        except OSError:
            self.pos, self.at = 0, {}
            return self.at
        if size < self.pos:                                # replaced by something shorter: start over
            self.pos, self.at = 0, {}
        if size == self.pos:
            return self.at
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            off = self.pos
            for line in f:
                if not line.endswith(b"\n"):                # a line still being written: read it next time
                    break
                k = _key_of(line)
                if k is not None:
                    self.at[k] = (off, len(line))
                off += len(line)
            self.pos = off
        return self.at

    def has(self, key):
        return key in self.refresh()

    def get(self, key):
        """The archived row for `key`, or None."""
        loc = self.refresh().get(key)
        if loc is None:
            return None
        try:
            with open(self.path, "rb") as f:
                f.seek(loc[0])
                return json.loads(f.read(loc[1]).decode("utf-8"))
        except (OSError, ValueError):
            return None


def rows(live):
    """Stream the archived rows, oldest line first (a worker archived twice appears twice). Torn or foreign lines are skipped."""
    try:
        f = open(archive_path(live), "rb")
    except OSError:
        return
    with f:
        for line in f:
            if _key_of(line) is None:
                continue
            try:
                r = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(r, dict):
                yield r


def load_live(live):
    """children.json's `children` dict ({} when missing or unreadable)."""
    try:
        d = json.loads(Path(live).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    kids = d.get("children") if isinstance(d, dict) else None
    return kids if isinstance(kids, dict) else {}


def history(live, live_rows=None, since=None):
    """Every worker ever registered: {child_key: row}, archived ones first, the live row winning over an archived one of the same key.
    What cost, ETA and the audits read. The archive is read a line at a time; when `since` is set, older rows are skipped before JSON parse."""
    out = {}
    if since is None:
        for r in rows(live):
            out[str(r["child_key"])] = r
    else:
        for line in _lines(live):
            m = _CREATED_RE.search(line, 0, min(len(line), 2048))
            if m is not None and b"{" not in line[1:m.start()] and b"[" not in line[1:m.start()]:
                if float(m.group(1)) < since:
                    continue
            try:
                r = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(r, dict) and (r.get("created") or 0) >= since:
                out[str(r["child_key"])] = r
    live_map = live_rows if live_rows is not None else load_live(live)
    if since is not None:
        live_map = {k: v for k, v in live_map.items() if (v.get("created") or 0) >= since}
    out.update(live_map)
    return out


def stamp(live):
    """(live mtime_ns, live size, archive mtime_ns, archive size): a cache key that moves when either file does."""
    out = []
    for p in (Path(live), archive_path(live)):
        try:
            st = p.stat()
            out += [st.st_mtime_ns, st.st_size]
        except OSError:
            out += [0, 0]
    return tuple(out)


def find_sid(live, sid):
    """(child_key, row) of the archived worker whose session is `sid` (child_sid or child_id), newest line first; (None, None) when none.
    A byte test on each line first: the archive is 20+ MB and a lookup parses only the lines that name the session."""
    if not sid:
        return None, None
    needle = str(sid).encode()
    hit = None
    for line in _lines(live):
        if needle in line:
            try:
                r = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(r, dict) and str(sid) in (r.get("child_sid"), r.get("child_id")):
                hit = r
    return (hit.get("child_key"), hit) if hit else (None, None)


def _lines(live):
    try:
        f = open(archive_path(live), "rb")
    except OSError:
        return
    with f:
        for line in f:
            if _key_of(line) is not None:
                yield line
