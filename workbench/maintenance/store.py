"""Durable queue. SQLite transactions own claims; model output never owns state."""
import json
from contextlib import contextmanager
import sqlite3
import time
import uuid
from pathlib import Path


def _jdict(raw):
    try:
        v = json.loads(raw) if isinstance(raw, str) else None
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / 'queue.sqlite3'
        with self.connect() as db:
            db.executescript('''
              CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, dedup TEXT UNIQUE, payload TEXT NOT NULL,
                status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                created REAL NOT NULL, updated REAL NOT NULL, detail TEXT NOT NULL DEFAULT '',
                evidence TEXT NOT NULL DEFAULT '{}');
              CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, task TEXT, at REAL, status TEXT, detail TEXT);
              CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, title, criteria, paths, dedup=None, **extra):
        if not title.strip() or not criteria or not paths:
            raise ValueError('title, acceptance criteria and allowed paths are required')
        ident = uuid.uuid4().hex[:12]
        payload = dict(title=title, criteria=criteria, paths=paths, **extra)
        now = time.time()
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO tasks(id,dedup,payload,status,created,updated) '
                       'VALUES(?,?,?,?,?,?)', (ident, dedup, json.dumps(payload), 'queued', now, now))
            row = db.execute('SELECT id FROM tasks WHERE id=? OR dedup=?', (ident, dedup)).fetchone()
        return row['id']

    def _row(self, r):
        return dict(r, payload=_jdict(r['payload']), evidence=_jdict(r['evidence']))

    def tasks(self, status=None):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM tasks' + (' WHERE status=?' if status else '') + ' ORDER BY created',
                              (status,) if status else ()).fetchall()
        return [self._row(r) for r in rows]

    def get(self, ident):
        with self.connect() as db:
            r = db.execute('SELECT * FROM tasks WHERE id=?', (ident,)).fetchone()
        if not r:
            raise StopIteration(ident)
        return self._row(r)

    def claim(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT id FROM tasks WHERE status='queued' "
                             "ORDER BY CASE WHEN json_valid(payload) THEN COALESCE(json_extract(payload,'$.priority'),50) ELSE 50 END,created LIMIT 1").fetchone()
            if not row:
                return None
            previous = db.execute('SELECT evidence FROM tasks WHERE id=?', (row['id'],)).fetchone()
            resume = _jdict(previous['evidence']).get('resume', False)
            db.execute("UPDATE tasks SET status='building', attempts=attempts+?, updated=? WHERE id=?",
                       (0 if resume else 1, time.time(), row['id']))
        return self.get(row['id'])

    def update(self, ident, status, detail='', evidence=None):
        now = time.time()
        with self.connect() as db:
            db.execute('UPDATE tasks SET status=?,detail=?,updated=? WHERE id=?',
                       (status, detail, now, ident))
            if evidence is not None:
                db.execute('UPDATE tasks SET evidence=? WHERE id=?', (json.dumps(evidence), ident))
            db.execute('INSERT INTO events(task,at,status,detail) VALUES(?,?,?,?)',
                       (ident, now, status, detail))
        # Greppable timeline; both service logs were empty after the first night.
        with (self.root / 'events.log').open('a', encoding='utf-8') as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {ident} {status} {detail[:300]!r}\n")

    def reset(self, ident):
        """Fresh attempt: attempts, findings and checkpoint cleared; run evidence stays on disk."""
        with self.connect() as db:
            db.execute("UPDATE tasks SET status='queued', attempts=0, detail='', evidence='{}', updated=? WHERE id=?",
                       (time.time(), ident))
        self.update(ident, 'queued', 'Reset: fresh attempt requested')

    def order(self, ids):
        """The user's order beats every imported priority: 1..n in the order given."""
        with self.connect() as db:
            for position, ident in enumerate(ids, 1):
                db.execute("UPDATE tasks SET payload=json_set(payload,'$.priority',?), updated=? WHERE id=?",
                           (position, time.time(), ident))

    def setting(self, key, value=None):
        with self.connect() as db:
            if value is not None:
                db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, json.dumps(value)))
                return value
            row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            try:
                return json.loads(row[0]) if row else None
            except ValueError:
                return None
