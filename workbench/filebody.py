"""A response body that is a file on disk, with bytes put in at given offsets, served without reading it whole.

A pane that serves a file returns `(200, ctype, path[, headers])` or `(200, ctype, FileBody(path, ...)[, headers])`
in place of its bytes; server.py streams the requested range in chunks (H._send_file). The inserts are what a
page gets on its way out: annotate's comment layer before the last </body>, the action log's script at the end.
Without this a 239 MB video or a 29 MB page with embedded media was read whole for every request (and every Range
slice), which took the live server to 10.7 GB on 19-11.
"""
import hashlib
import re
from pathlib import Path

CHUNK = 256 << 10


class FileBody:
    def __init__(self, path, inserts=()):
        self.path = Path(path)
        st = self.path.stat()
        self.mtime_ns, self.file_size = st.st_mtime_ns, st.st_size
        self.inserts = sorted(((min(max(int(at), 0), self.file_size), bytes(b)) for at, b in inserts if b),
                              key=lambda x: x[0])

    @property
    def size(self):
        return self.file_size + sum(len(b) for _, b in self.inserts)

    def with_insert(self, at, data):
        """A copy with `data` put in at file offset `at` (after any insert already there)."""
        out = FileBody.__new__(FileBody)
        out.path, out.mtime_ns, out.file_size = self.path, self.mtime_ns, self.file_size
        out.inserts = sorted(self.inserts + [(min(max(int(at), 0), self.file_size), bytes(data))], key=lambda x: x[0])
        return out

    def etag(self):
        """A strong validator that costs no read of the file: its mtime and size, plus a hash of what goes in."""
        if not self.inserts:
            return '"%x-%x"' % (self.mtime_ns, self.file_size)
        h = hashlib.blake2b(digest_size=6)
        for at, b in self.inserts:
            h.update(b"%d:" % at)
            h.update(b)
        return '"%x-%x-%s"' % (self.mtime_ns, self.file_size, h.hexdigest())

    def _segments(self):
        """[(logical start, ('file', file offset) | ('mem', bytes), length)] in order."""
        segs, pos, at_file = [], 0, 0
        for at, b in self.inserts:
            if at > at_file:
                segs.append((pos, ("file", at_file), at - at_file))
                pos += at - at_file
                at_file = at
            segs.append((pos, ("mem", b), len(b)))
            pos += len(b)
        if self.file_size > at_file:
            segs.append((pos, ("file", at_file), self.file_size - at_file))
        return segs

    def pieces(self, start=0, length=None, chunk=CHUNK):
        """The bytes [start, start + length) of the body, in pieces of at most `chunk` bytes."""
        end = self.size if length is None else min(self.size, start + length)
        with open(self.path, "rb") as f:
            for seg_start, (kind, src), seg_len in self._segments():
                a, b = max(start, seg_start), min(end, seg_start + seg_len)
                if a >= b:
                    continue
                if kind == "mem":
                    yield src[a - seg_start:b - seg_start]
                    continue
                f.seek(src + a - seg_start)
                left = b - a
                while left > 0:
                    piece = f.read(min(chunk, left))
                    if not piece:       # the file shrank under us: stop short, the caller closes the socket
                        return
                    yield piece
                    left -= len(piece)

    def read_bytes(self):
        """The whole body. For a small file (a gzipped answer) and for tests, never for a big one."""
        return b"".join(self.pieces())


_BODY_END = re.compile(rb"</body\s*>", re.I)


def last_match(path, pattern=_BODY_END, chunk=CHUNK, overlap=64):
    """Offset of the last match of `pattern` in the file, read backwards in chunks; None if there is none."""
    path = Path(path)
    size = path.stat().st_size
    with open(path, "rb") as f:
        end = size
        while end > 0:
            start = max(0, end - chunk)
            f.seek(start)
            window = f.read(min(size, end + overlap) - start)
            hits = [m.start() for m in pattern.finditer(window) if start + m.start() < end]
            if hits:
                return start + hits[-1]
            end = start
    return None
