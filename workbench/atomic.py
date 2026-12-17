"""Replace a file atomically when several writers may race.

The usual `tmp = path.with_suffix(".tmp"); write; os.replace(tmp, path)`
shares ONE tmp name between every writer. Two threads of the server (or the
server and a CLI) then write into the same tmp file, and on Windows the
second os.replace fails with PermissionError while a reader holds the target
open. Board saves lost 157 of 200 concurrent writes that way (2026-09-14).

Each writer here gets its own tmp (pid + thread), the replace is retried
briefly, and a failed write never leaves its tmp behind. Readers see the old
file or the new one, never a torn one. This does not serialise read-modify-
write cycles; a writer that must not lose another's update still needs a lock
(see jsonledger.py).

A new module on purpose: the running server keeps the modules it has
already imported, so a pane that imports this picks it up on a pane reload.
"""
import os
import threading
import time

RETRIES = 12


def _tmp(path):
    return f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"


def _replace(tmp, path):
    for i in range(RETRIES):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == RETRIES - 1:
                raise
            time.sleep(min(0.25, 0.01 * 2 ** i))


def write_bytes(path, data):
    path = os.fspath(path)
    tmp = _tmp(path)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        _replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def write_text(path, text, encoding="utf-8", newline=None, mode=None, fsync=False):
    """Same contract as Path.write_text: newline=None translates "\\n" to the
    platform's line ending, newline="" writes it untouched. `mode` (e.g. 0o600)
    is the file's permission bits from its first byte: the tmp is created with
    it, so the target is never readable by others, not even for an instant."""
    path = os.fspath(path)
    tmp = _tmp(path)
    try:
        with open(tmp, "w", encoding=encoding, newline=newline,
                  opener=None if mode is None else lambda p, fl: os.open(p, fl, mode)) as f:
            f.write(text)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)             # the umask may have cleared bits of `mode`; chmod sets them exactly
        _replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
