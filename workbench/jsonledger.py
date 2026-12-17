"""Shared crash-safe JSONL storage for core services; domain validation stays with callers.

Writers are not only the server: `todo.py done`, the maintenance service and
agent CLIs mutate the same ledger from their own processes. A thread lock does
not reach them, so mutate() also holds a lock FILE for the read-modify-write,
kept under %TEMP% so no lock ever shows up in the repo for autosync to commit.
Measured 2026-09-14, three processes x 60 adds: 176 of 180 raised on the
shared temp name and the Windows replace, 172 with a busy reader as well.
"""
import hashlib
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

LOCK_DIR = Path(tempfile.gettempdir()) / "wb-ledger-locks"
LOCK_WAIT_S = 15.0


def read_all(path):
    """Every item, in file order. A malformed line is skipped, never fatal —
    several writers touch this file and one bad line must not blank the rest."""
    out = []
    if not path.exists():
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict) and o.get("id"):
                out.append(o)
    return out


def fingerprint(path):
    """(mtime_ns, ctime_ns, size, inode) of a file, None when it is not there. write_all swaps in a new file and an append moves the
    size and the times, so any write moves it (as jsonindex keys its sidecars)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)


_READ = {}      # path -> (fingerprint, items)


def read_cached(path):
    """read_all, parsed again only when the file's fingerprint moved: a poll that finds the ledger as it was costs one stat
    (question cards, 01-12: three full parses of a 450 KB ledger were 5 ms of every 3 s poll). The stat comes before the read, so a
    write in between is read again next time. The list and its dicts are shared by every caller: read them, never change them."""
    fp = fingerprint(path)
    if fp is None:
        return []
    hit = _READ.get(str(path))
    if hit and hit[0] == fp:
        return hit[1]
    items = read_all(path)
    _READ[str(path)] = (fp, items)
    return items


def write_all(path, items):
    """Crash-safe full rewrite: a temp file NEXT TO the target (same
    filesystem, so os.replace is atomic), fsynced before the swap. A crash
    between these two lines leaves either the old file intact or the new one
    complete — there is no window where the ledger is half-written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # per writer: a shared .part let one process write into, or rename away,
    # the file another was still filling
    tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.part"
    body = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items)
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        # Windows refuses the swap while any reader has the ledger open, and
        # the panes poll it; a reader's open lasts milliseconds, so wait it out
        for attempt in range(40):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 39:
                    raise
                time.sleep(min(0.005 * (attempt + 1), 0.1))
    finally:
        if tmp.exists():                     # only on failure; never leave one to be committed
            try:
                tmp.unlink()
            except OSError:
                pass


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def lock_for(path):
    key = os.path.normcase(str(Path(path).resolve()))
    with _LOCKS_GUARD:
        lk = _LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _LOCKS[key] = lk
        return lk


@contextmanager
def _file_lock(path):
    """Cross-process exclusion for one ledger: a byte lock on a file named by
    the ledger's path hash. The OS drops it if the holder dies, so a crashed
    CLI cannot wedge the queue."""
    key = os.path.normcase(str(Path(path).resolve()))
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    lp = LOCK_DIR / (hashlib.sha1(key.encode("utf-8")).hexdigest()[:20] + ".lock")
    fd = os.open(str(lp), os.O_RDWR | os.O_CREAT, 0o666)
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"ledger busy: {path}")
                time.sleep(0.01)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def mutate(path, fn, **kw):
    """The one path every write goes through: lock, re-read fresh, apply,
    write back whole. `fn(items, **kw) -> (items, result)`, or it raises
    _TodoError / _Stale, which the caller translates."""
    with lock_for(path), _file_lock(path):
        items = read_all(path)
        items, result = fn(items, **kw)
        write_all(path, items)
        return result

