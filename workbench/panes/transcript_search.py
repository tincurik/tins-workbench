"""Incremental search of registered, dialogue-only Markdown exports.

FTS5's trigram tokenizer accelerates literal, case-insensitive substring search.
Older SQLite builds fall back to instr() over the same cached turns; neither
backend reopens unchanged exports. Short queries (<3 characters) also use instr.
Queries are literal text, never FTS operators. No provider files are consulted.

Each refresh stats registered paths (no directory walk), and atomically updates
at most 256 exports / 32 MiB. Exports over 8 MiB are reported as skipped. Changed
files waiting for a later batch are hidden, so their old citations cannot leak.
The disposable database lives under the already ignored .workbench-tools/ tree.

read_only=True opens the database with SQLite's mode=ro (a missing one becomes an
empty in-memory index) and never refreshes: plan() reports which exports the
index serves as they are, and scan() reads the rest directly, bounded like one
batch, so a reader writes nothing and still sees every export it can afford.
"""
import hashlib
from itertools import islice
import re
import sqlite3
from pathlib import Path


MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_BATCH_BYTES = 32 * 1024 * 1024
MAX_BATCH_FILES = 256
# Size cap of the disposable index. Was 512 MiB (04-10); on 31-10 the index reached it, every refresh batch rolled back with
# "database or disk is full" and find crashed (bughunt Q2-24). 4 GiB leaves years at ~0.5 GiB a month; a full index still
# answers: refresh_or_plan() falls back to the read-only plan and the caller scans the rest directly.
MAX_DB_BYTES = 4 * 1024 * 1024 * 1024
MAX_QUERY_CHARS = 512
MAX_MATCHES = 200
MAX_TURNS = 20000
_HEADING = re.compile(r"^## (User|Claude|Codex|Assistant|Gemini|ChatGPT)(?: · (\d\d:\d\d))?\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_SCHEMA = """
    CREATE TABLE IF NOT EXISTS exports (
        path TEXT PRIMARY KEY, signature TEXT NOT NULL,
        digest TEXT NOT NULL, status TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS turns (
        id INTEGER PRIMARY KEY, path TEXT NOT NULL REFERENCES exports(path) ON DELETE CASCADE,
        turn INTEGER NOT NULL, speaker TEXT NOT NULL, clock TEXT NOT NULL,
        line INTEGER NOT NULL, body_line INTEGER NOT NULL,
        body TEXT NOT NULL, folded TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS turns_path ON turns(path, turn);
"""


def parse_turns(text):
    """Export turn number, speaker, clock, heading line, body line, and text.

    Rendered speaker blocks are the only turn boundaries the export preserves.
    Ignore headings inside code fences and retain line numbers in the real file.
    """
    lines = text.splitlines(keepends=True)
    current = None
    fence = None
    count = 0
    for i, line in enumerate(lines):
        marker = _FENCE.match(line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence) and not line[marker.end():].strip():
                fence = None
            continue
        heading = _HEADING.fullmatch(line.rstrip("\r\n")) if fence is None else None
        if not heading:
            continue
        if current:
            yield (*current, "".join(lines[current[4] - 1:i]))
        count += 1
        current = (count, heading[1], heading[2] or "", i + 1, i + 2)
    if current:
        yield (*current, "".join(lines[current[4] - 1:]))


def _signature(st):
    return f"{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_size}:{st.st_dev}:{st.st_ino}"


def _read_export(path):
    with path.open("rb") as stream:
        return stream.read(MAX_FILE_BYTES + 1)


def validate_query(query):
    if len(query) > MAX_QUERY_CHARS or "\x00" in query:
        raise ValueError("query must be at most 512 characters and contain no NUL")


def _excerpt(body, folded_query):
    # Casefold may expand a character (Straße -> strasse); map back to source
    # offsets only for returned hits, so citations and snippets stay verbatim.
    folded = body.casefold()
    start = folded.index(folded_query)
    end = start + len(folded_query)
    if len(folded) != len(body):
        pos = 0
        raw_start = raw_end = None
        for i, char in enumerate(body):
            next_pos = pos + len(char.casefold())
            if raw_start is None and next_pos > start:
                raw_start = i
            if next_pos >= end:
                raw_end = i + 1
                break
            pos = next_pos
        start, end = raw_start, raw_end
    left, right = max(0, start - 100), min(len(body), end + 160)
    return body[left:right], body[start:end], body[:start].count("\n"), start - left


class IndexFull(sqlite3.OperationalError):
    """A refresh batch would grow the index past MAX_DB_BYTES; the batch was rolled back."""


def _is_full(exc):
    return isinstance(exc, sqlite3.OperationalError) and "full" in str(exc).lower()


class SearchIndex:
    def __init__(self, workspace, database=None, *, use_fts=True, read_only=False):
        self.workspace = Path(workspace).resolve()
        self.database = Path(database) if database else self.workspace / ".workbench-tools" / "transcript-search.sqlite3"
        self.read_only = read_only
        if read_only:
            try:
                self.db, in_memory = sqlite3.connect(self.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=2), False
            except sqlite3.OperationalError:
                self.db, in_memory = sqlite3.connect(":memory:"), True
            self.db.row_factory = sqlite3.Row
            try:
                if in_memory:
                    self.db.executescript(_SCHEMA)
                exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='turns_fts'").fetchone()
                self.fts = bool(exists) and use_fts
            except BaseException:
                self.db.close()
                raise
            return
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.database, timeout=2)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA cache_size=-4096")
            # Bound the cache on disk (MAX_DB_BYTES).
            page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
            self.db.execute(f"PRAGMA max_page_count={MAX_DB_BYTES // page_size}")
            self.db.executescript(_SCHEMA)
            exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE name='turns_fts'").fetchone()
            self.fts = bool(exists)
            if use_fts and not exists:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(folded, content='turns', content_rowid='id', tokenize='trigram')")
                except sqlite3.OperationalError as exc:
                    self.db.rollback()
                    if "no such module" not in str(exc) and "no such tokenizer" not in str(exc):
                        raise
                else:
                    self.db.execute("""CREATE TRIGGER IF NOT EXISTS turns_insert AFTER INSERT ON turns BEGIN
                            INSERT INTO turns_fts(rowid, folded) VALUES (new.id, new.folded);
                        END""")
                    self.db.execute("""CREATE TRIGGER IF NOT EXISTS turns_delete AFTER DELETE ON turns BEGIN
                            INSERT INTO turns_fts(turns_fts, rowid, folded) VALUES ('delete', old.id, old.folded);
                        END""")
                    self.db.execute("INSERT INTO turns_fts(turns_fts) VALUES ('rebuild')")
                    self.db.commit()
                    self.fts = True
            self.fts = self.fts and use_fts
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def export_path(self, row):
        """Only registry-listed exports under this workspace's transcripts tree."""
        raw = Path(row.get("path") or "")
        if (raw.is_absolute() or raw.drive or ".." in raw.parts or not raw.parts
                or raw.parts[0] != "transcripts" or raw.suffix.lower() not in (".jsonl", ".md")):
            return None
        return raw.with_suffix(".md").as_posix()

    def refresh(self, rows, *, max_files=MAX_BATCH_FILES, max_bytes=MAX_BATCH_BYTES):
        """One atomic bounded batch. Retry after interruption; no partial turns.

        Signatures include nanosecond mtime/ctime, size and file identity. Rewriting
        bytes while deliberately preserving all those fields requires a rebuild.
        """
        if self.read_only:
            raise PermissionError("read-only transcript index never refreshes")
        if max_files < 1 or max_bytes < MAX_FILE_BYTES:
            raise ValueError("refresh needs at least one file and an 8 MiB byte budget")
        self.unread = []
        paths = {p for row in rows if (p := self.export_path(row))}
        stats = dict(backend="fts5-trigram" if self.fts else "sqlite-instr", checked=len(paths),
                     body_reads=0, bytes_read=0, updated=0, removed=0, pending=0, skipped=0, errors=0)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            old = {r["path"]: r for r in self.db.execute("SELECT * FROM exports")}
            for path in old.keys() - paths:
                self.db.execute("DELETE FROM exports WHERE path=?", (path,))
                stats["removed"] += 1
            for rel in sorted(paths):
                path = self.workspace / rel
                previous = old.get(rel)
                try:
                    before = path.stat()
                except FileNotFoundError:
                    self.db.execute("DELETE FROM exports WHERE path=?", (rel,))
                    stats["removed"] += bool(previous)
                    continue
                except OSError:
                    self.db.execute("DELETE FROM exports WHERE path=?", (rel,))
                    stats["errors"] += 1
                    continue
                signature = _signature(before)
                if previous and previous["signature"] == signature:
                    stats["skipped"] += previous["status"] != "ready"
                    continue
                self.db.execute("DELETE FROM exports WHERE path=?", (rel,))
                if before.st_size > MAX_FILE_BYTES:
                    self.db.execute("INSERT INTO exports VALUES (?, ?, '', 'oversized')", (rel, signature))
                    stats["skipped"] += 1
                    continue
                if stats["body_reads"] >= max_files or stats["bytes_read"] + before.st_size > max_bytes:
                    stats["pending"] += 1
                    self.unread.append(rel)
                    continue
                # Resolve junctions/symlinks only when bytes will actually be
                # read. Resolving every unchanged path dominates Windows queries.
                try:
                    path.resolve().relative_to(self.workspace / "transcripts")
                except (ValueError, OSError):
                    stats["errors"] += 1
                    continue
                stats["body_reads"] += 1
                try:
                    data = _read_export(path)
                    stats["bytes_read"] += len(data)
                    after = path.stat()
                except OSError:
                    stats["errors"] += 1
                    continue
                if _signature(after) != signature or len(data) != before.st_size:
                    stats["pending"] += 1
                    self.unread.append(rel)
                    continue
                text = data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                turns = list(islice(parse_turns(text), MAX_TURNS + 1))
                if len(turns) > MAX_TURNS:
                    self.db.execute("INSERT INTO exports VALUES (?, ?, '', 'too-many-turns')", (rel, signature))
                    stats["skipped"] += 1
                    continue
                digest = hashlib.sha256(data).hexdigest()
                self.db.execute("INSERT INTO exports VALUES (?, ?, ?, 'ready')", (rel, signature, digest))
                self.db.executemany("INSERT INTO turns(path, turn, speaker, clock, line, body_line, body, folded) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                    ((rel, num, who, clock, line, body_line, body, body.casefold())
                                     for num, who, clock, line, body_line, body in turns))
                stats["updated"] += 1
            self.db.commit()
        except BaseException as exc:
            self.db.rollback()
            if _is_full(exc):
                raise IndexFull(str(exc)) from exc
            raise
        stats["complete"] = not (stats["pending"] or stats["skipped"] or stats["errors"])
        stats["indexed"] = self.db.execute("SELECT count(*) FROM exports WHERE status='ready'").fetchone()[0]
        return stats

    def refresh_or_plan(self, rows, **batch):
        """(status, fresh, stale) for a search: refresh one batch, or when the index is full (IndexFull) serve what it holds
        as plan() does, with status["index_full"] set, so the caller scans the rest directly instead of crashing."""
        try:
            status = self.refresh(rows, **batch)
        except IndexFull:
            status, fresh, stale = self.plan(rows)
            status["index_full"] = True
            return status, fresh, stale
        fresh = {r[0] for r in self.db.execute("SELECT path FROM exports WHERE status='ready'")}
        return status, fresh, self.unread

    def plan(self, rows):
        """Read-only coverage: exports the index serves as they are, and the rest.

        Returns (stats, fresh, stale). fresh paths have a ready row whose signature
        still matches the file; stale ones changed or were never indexed. Writes nothing.
        """
        paths = {p for row in rows if (p := self.export_path(row))}
        stats = dict(backend="fts5-trigram" if self.fts else "sqlite-instr", checked=len(paths),
                     body_reads=0, bytes_read=0, updated=0, removed=0, pending=0, skipped=0, errors=0)
        old = {r["path"]: r for r in self.db.execute("SELECT path, signature, status FROM exports")}
        fresh, stale = set(), []
        for rel in sorted(paths):
            try:
                st = (self.workspace / rel).stat()
            except FileNotFoundError:
                continue
            except OSError:
                stats["errors"] += 1
                continue
            previous = old.get(rel)
            if previous and previous["signature"] == _signature(st):
                if previous["status"] == "ready":
                    fresh.add(rel)
                else:
                    stats["skipped"] += 1
            elif st.st_size > MAX_FILE_BYTES:
                stats["skipped"] += 1
            else:
                stats["pending"] += 1
                stale.append(rel)
        stats["indexed"] = len(fresh)
        stats["complete"] = not (stats["pending"] or stats["skipped"] or stats["errors"])
        return stats, fresh, stale

    def scan(self, query, rows, paths, *, limit=MAX_MATCHES, max_files=MAX_BATCH_FILES, max_bytes=MAX_BATCH_BYTES):
        """Search exports the index cannot serve by reading them directly; no writes.

        Bounded like one refresh batch, in the caller's session order. Returns
        (matches, paths read, bytes read); the caller reports the rest as unsearched.
        """
        validate_query(query)
        folded = query.casefold()
        by_path = {}
        for rank, row in enumerate(rows):
            path = self.export_path(row)
            if path and path not in by_path:
                by_path[path] = (rank, row)
        matches, done, size = [], [], 0
        for rel in sorted((p for p in set(paths) if p in by_path), key=lambda p: by_path[p][0]):
            if not folded.strip() or len(matches) >= limit or len(done) >= max_files:
                break
            path = self.workspace / rel
            try:
                st = path.stat()
                if size + st.st_size > max_bytes or st.st_size > MAX_FILE_BYTES:
                    continue
                path.resolve().relative_to(self.workspace / "transcripts")
                data = _read_export(path)
            except (ValueError, OSError):
                continue
            done.append(rel)
            size += len(data)
            text = data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            for num, who, clock, line, body_line, body in islice(parse_turns(text), MAX_TURNS):
                if folded in body.casefold():
                    matches.append(self._hit(by_path[rel][1], rel, num, who, clock, line, body_line, body, folded))
                    if len(matches) >= limit:
                        break
        return matches, done, size

    def _hit(self, row, rel, turn, speaker, clock, turn_line, body_line, body, folded):
        snippet, matched, offset, match_start = _excerpt(body, folded)
        line = body_line + offset
        target = (self.workspace / rel).as_posix() + f":{line}"
        date = row.get("date") or "unknown date"
        return dict(sid=row["sid"], date=date, project=row.get("project", ""),
                    speaker=speaker, time=clock, turn=turn,
                    path=rel, line=line, turn_line=turn_line, anchor=f"{rel}:{line}",
                    citation=f"[turn {turn}](<{target}>)",
                    excerpt=snippet, matched_text=matched, match_start=match_start, source="export",
                    evidence=f"Historical transcript ({date}); not a current fact.")

    def search(self, query, rows, *, limit=MAX_MATCHES, only=None):
        """Return bounded passages in the caller's session order, filters applied.

        Duplicate exports (identical bytes) yield one set of passages, choosing
        the first matching session after filters. Metadata remains registry-owned.
        only, when given, limits the search to those export paths (plan()'s fresh set).
        """
        validate_query(query)
        if not query.strip():
            return []
        limit = max(1, min(int(limit), MAX_MATCHES))
        folded = query.casefold()
        self.db.execute("CREATE TEMP TABLE IF NOT EXISTS selected(path TEXT PRIMARY KEY, rank INTEGER)")
        self.db.execute("DELETE FROM selected")
        by_path = {}
        for rank, row in enumerate(rows):
            path = self.export_path(row)
            if path and path not in by_path and (only is None or path in only):
                by_path[path] = row
                self.db.execute("INSERT INTO selected VALUES (?, ?)", (path, rank))
        self.db.commit()
        # Deduplicate before LIMIT; repeated exports cannot crowd out other hits.
        scope = """WITH chosen AS (
            SELECT s.path, s.rank, row_number() OVER (PARTITION BY e.digest ORDER BY s.rank) AS copy
            FROM selected s JOIN exports e ON e.path=s.path WHERE e.status='ready')
        """
        if self.fts and len(folded) >= 3:
            join = "JOIN turns_fts ON turns_fts.rowid=t.id"
            condition = "turns_fts MATCH ? AND instr(t.folded, ?) > 0"
            params = ('"' + folded.replace('"', '""') + '"', folded)
        else:
            join, condition, params = "", "instr(t.folded, ?) > 0", (folded,)
        sql = scope + f"""SELECT t.* FROM turns t {join}
            JOIN chosen c ON c.path=t.path AND c.copy=1
            WHERE {condition} ORDER BY c.rank, t.turn LIMIT ?"""
        return [self._hit(by_path[hit["path"]], hit["path"], hit["turn"], hit["speaker"], hit["clock"],
                          hit["line"], hit["body_line"], hit["body"], folded)
                for hit in self.db.execute(sql, (*params, limit))]
