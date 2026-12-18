"""Long term memory: one SQLite file with an FTS5 index.

The agent writes observations and preferences with memory_write and pulls them back with
memory_recall. FTS5 ships with CPython's sqlite3 on Windows; if it is missing we fall back to a
LIKE search so the feature degrades instead of failing.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time

from . import log

LOG = log.get("memory")
SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  text TEXT NOT NULL,
  tags TEXT DEFAULT '',
  kind TEXT DEFAULT 'note',
  ts REAL NOT NULL,
  turns INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS notes_ts ON notes(ts DESC);
"""
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
  text, tags, content='notes', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
  INSERT INTO notes_fts(rowid, text, tags) VALUES (new.id, new.text, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
  INSERT INTO notes_fts(notes_fts, rowid, text, tags) VALUES('delete', old.id, old.text, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE ON notes BEGIN
  INSERT INTO notes_fts(notes_fts, rowid, text, tags) VALUES('delete', old.id, old.text, old.tags);
  INSERT INTO notes_fts(rowid, text, tags) VALUES (new.id, new.text, new.tags);
END;
"""
_TOKEN = re.compile(r"[A-Za-z0-9_]+")


class Memory:
    def __init__(self, path):
        self.path = str(path)
        self.lock = threading.Lock()
        self.fts = False
        self._init()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=8.0)
        connection.row_factory = sqlite3.Row
        return connection

    def _init(self) -> None:
        with self._connect() as connection:
            connection.executescript(SCHEMA)
            try:
                connection.executescript(FTS_SCHEMA)
                self.fts = True
            except sqlite3.OperationalError as exc:
                self.fts = False
                LOG.warning("sqlite FTS5 unavailable (%s); memory recall falls back to LIKE", exc)
            connection.commit()

    def write(self, text: str, tags: str | list = "", kind: str = "note") -> int:
        text = str(text or "").strip()
        if not text:
            raise ValueError("nothing to remember")
        if isinstance(tags, (list, tuple)):
            tags = ",".join(str(t) for t in tags)
        with self.lock, self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO notes(text, tags, kind, ts) VALUES (?,?,?,?)",
                (text[:4000], str(tags or "")[:200], str(kind)[:24], time.time()))
            connection.commit()
            return int(cursor.lastrowid)

    def recall(self, query: str = "", k: int = 8, kind: str = "") -> list[dict]:
        k = max(1, min(50, int(k)))
        query = str(query or "").strip()
        with self.lock, self._connect() as connection:
            if query and self.fts:
                words = _TOKEN.findall(query)
                match = " ".join(f'"{w}"' for w in words) or query.replace('"', '""')
                try:
                    rows = connection.execute(
                        "SELECT n.id, n.text, n.tags, n.kind, n.ts, bm25(notes_fts) AS score "
                        "FROM notes_fts f JOIN notes n ON n.id = f.rowid "
                        "WHERE notes_fts MATCH ? AND (? = '' OR n.kind = ?) "
                        "ORDER BY score LIMIT ?", (match, kind or "", kind or "", k)).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    return [dict(r) for r in rows]
            if query:
                like = f"%{query}%"
                rows = connection.execute(
                    "SELECT id, text, tags, kind, ts, 0 AS score FROM notes "
                    "WHERE (text LIKE ? OR tags LIKE ?) AND (? = '' OR kind = ?) "
                    "ORDER BY ts DESC LIMIT ?", (like, like, kind or "", kind or "", k)).fetchall()
            else:
                rows = connection.execute(
                    "SELECT id, text, tags, kind, ts, 0 AS score FROM notes "
                    "WHERE (? = '' OR kind = ?) ORDER BY ts DESC LIMIT ?",
                    (kind or "", kind or "", k)).fetchall()
            return [dict(r) for r in rows]

    def touch(self, note_id: int) -> None:
        with self.lock, self._connect() as connection:
            connection.execute("UPDATE notes SET turns = turns + 1, ts = ? WHERE id = ?",
                               (time.time(), int(note_id)))
            connection.commit()

    def forget(self, note_id: int) -> bool:
        with self.lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM notes WHERE id = ?", (int(note_id),))
            connection.commit()
            return cursor.rowcount > 0

    def stats(self) -> dict:
        with self.lock, self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last "
                                     "FROM notes").fetchone()
        return {"notes": int(row["n"] or 0), "fts": self.fts, "path": self.path,
                "first": row["first"], "last": row["last"]}

    def digest(self, limit: int = 12) -> list[dict]:
        return self.recall("", limit)
