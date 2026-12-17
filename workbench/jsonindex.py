"""Small projections of JSON sidecars, refreshed from file metadata on every read.

Session history files can contain whole transcripts. Keep only picker fields,
including across restarts. The disposable .jsonindex cache beside the sources
is never authoritative: every read still checks the source directory.
"""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

_VERSION = 1


def _fingerprint(st, inode=None):
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size,
            st.st_ino if inode is None else inode)


class JsonIndex:
    def __init__(self, suffix, fields, project=None):
        # one suffix, or a tuple of them (a cell log and its .bak share an index)
        self.suffix = (os.path.normcase(suffix) if isinstance(suffix, str)
                       else tuple(os.path.normcase(x) for x in suffix))
        self.fields = tuple(sorted(set(fields)))
        # path -> projected dict; the default parses one JSON document
        self._project_fn = project
        self._root = None
        self._cache = {}
        self._dirty = False
        self._lock = threading.Lock()

    def _scope(self, root):
        suffix = self.suffix if isinstance(self.suffix, str) else list(self.suffix)
        return {"version": _VERSION, "root": root, "suffix": suffix,
                "fields": list(self.fields)}

    def _project(self, path):
        if self._project_fn is not None:
            return self._project_fn(path)
        with open(path, encoding="utf-8") as stream:
            raw = json.load(stream)
        return {k: raw[k] for k in self.fields if k in raw} if isinstance(raw, dict) else None

    def _cache_path(self, root):
        key = hashlib.sha256(json.dumps(self._scope(root), sort_keys=True).encode()).hexdigest()
        return Path(root) / ".jsonindex" / (key + ".json")

    def _load(self, root):
        try:
            data = json.loads(self._cache_path(root).read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or type(data.get("version")) is not int
                    or any(data.get(k) != v for k, v in self._scope(root).items())
                    or not isinstance(data.get("entries"), dict)):
                return None
            out = {}
            for name, hit in data["entries"].items():
                if (not isinstance(hit, list) or len(hit) != 2
                        or not isinstance(hit[0], list) or len(hit[0]) != 4
                        or any(type(n) is not int for n in hit[0])
                        or (hit[1] is not None and (not isinstance(hit[1], dict)
                            or not set(hit[1]).issubset(self.fields)))):
                    return None
                out[name] = (tuple(hit[0]), hit[1])
            return out
        except (OSError, ValueError, RecursionError):
            return None

    def _save(self, root, entries):
        path, temp = self._cache_path(root), None
        try:
            # Do not create a missing source directory just to save its cache.
            path.parent.mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=path.stem + ".", suffix=".tmp",
                                             delete=False) as stream:
                temp = Path(stream.name)
                json.dump(dict(self._scope(root), entries=entries), stream,
                          ensure_ascii=True, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
            return True
        except (OSError, ValueError, TypeError, RecursionError):
            return False
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def read(self, directory):
        """Return (mtime, projected dict) rows; additions/edits/deletions are live.

        scandir carries Windows timestamps/size; inode also detects replacements
        that preserve them. A lock prevents duplicate cold parses within this
        instance. Malformed or disappearing files are skipped.
        """
        with self._lock:
            root = os.path.normcase(os.path.realpath(directory))
            previous = self._cache if root == self._root else self._load(root)
            if root != self._root:
                self._dirty = previous is None
            previous = previous or {}
            current, rows = {}, []
            scanned = False
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if not os.path.normcase(entry.name).endswith(self.suffix):
                            continue
                        try:
                            if not entry.is_file():
                                continue
                            st = entry.stat()
                            inode = entry.inode() if not entry.is_symlink() else None
                            fingerprint = _fingerprint(st, inode)
                            hit = previous.get(entry.name)
                            if hit and hit[0] == fingerprint:
                                row = hit[1]
                            else:
                                try:
                                    row = self._project(entry.path)
                                except (ValueError, RecursionError):
                                    row = None
                                # A writer may replace/edit the file while it is
                                # being parsed. Never publish that mixed snapshot;
                                # the last good one, if any, stands under its old
                                # fingerprint so the next read parses again.
                                if _fingerprint(os.stat(entry.path)) != fingerprint:
                                    if hit:
                                        current[entry.name] = hit
                                        if hit[1] is not None:
                                            rows.append((st.st_mtime, dict(hit[1])))
                                    continue
                            current[entry.name] = (fingerprint, row)
                            if row is not None:
                                rows.append((st.st_mtime, dict(row)))
                        except (OSError, ValueError):
                            continue
                scanned = True
            except OSError:
                pass
            self._dirty = self._dirty or current != previous
            if scanned and self._dirty:
                self._dirty = not self._save(root, current)
            self._root, self._cache = root, current
            return rows
