"""Persistencia SQLite: clientes, documentos, fragmentos indexados, reuniones."""
from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any, Iterable

from .config import DB_PATH

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS clients (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    folder      TEXT NOT NULL DEFAULT '',
    notes       TEXT NOT NULL DEFAULT '',
    language    TEXT NOT NULL DEFAULT 'auto',
    created_at  REAL NOT NULL
);

-- client_id NULL = documento global (aplica a todos los clientes)
CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id   INTEGER REFERENCES clients(id) ON DELETE CASCADE,
    path        TEXT NOT NULL,
    mtime       REAL NOT NULL DEFAULT 0,
    size        INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | indexed | error | skipped
    error       TEXT NOT NULL DEFAULT '',
    chunk_count INTEGER NOT NULL DEFAULT 0,
    indexed_at  REAL,
    UNIQUE(client_id, path)
);

CREATE TABLE IF NOT EXISTS chunks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    client_id   INTEGER,
    ordinal     INTEGER NOT NULL,
    location    TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL,
    embedding   BLOB
);
CREATE INDEX IF NOT EXISTS idx_chunks_client ON chunks(client_id);
CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(document_id);

CREATE TABLE IF NOT EXISTS meetings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id   INTEGER NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    title       TEXT NOT NULL DEFAULT '',
    started_at  REAL NOT NULL,
    ended_at    REAL,
    summary     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS segments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    speaker     TEXT NOT NULL,          -- me | them | typed
    text        TEXT NOT NULL,
    language    TEXT NOT NULL DEFAULT '',
    ts          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_segments_meeting ON segments(meeting_id);

CREATE TABLE IF NOT EXISTS suggestions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_id  INTEGER NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    question    TEXT NOT NULL,
    answer      TEXT NOT NULL,
    sources     TEXT NOT NULL DEFAULT '[]',
    ts          REAL NOT NULL
);
"""


class Database:
    def __init__(self, path=DB_PATH):
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Agrega columnas nuevas a bases creadas con versiones anteriores."""
        def cols(table):
            return {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}

        # Documentos propios de una reunión preparada (client_id NULL, meeting_id = la reunión)
        if "meeting_id" not in cols("documents"):
            self._conn.execute("ALTER TABLE documents ADD COLUMN meeting_id INTEGER REFERENCES meetings(id) ON DELETE CASCADE")
        if "meeting_id" not in cols("chunks"):
            self._conn.execute("ALTER TABLE chunks ADD COLUMN meeting_id INTEGER")
        if "status" not in cols("meetings"):  # planned | live | done
            self._conn.execute("ALTER TABLE meetings ADD COLUMN status TEXT NOT NULL DEFAULT 'done'")
        if "agenda" not in cols("meetings"):
            self._conn.execute("ALTER TABLE meetings ADD COLUMN agenda TEXT NOT NULL DEFAULT ''")
        if "instructions" not in cols("meetings"):  # órdenes para la IA específicas de esta reunión
            self._conn.execute("ALTER TABLE meetings ADD COLUMN instructions TEXT NOT NULL DEFAULT ''")
        if "kind" not in cols("meetings"):  # standard | discovery (el usuario hace las preguntas)
            self._conn.execute("ALTER TABLE meetings ADD COLUMN kind TEXT NOT NULL DEFAULT 'standard'")
        if "questions" not in cols("meetings"):  # guía de preguntas del discovery (una por línea, '#' = tema)
            self._conn.execute("ALTER TABLE meetings ADD COLUMN questions TEXT NOT NULL DEFAULT ''")
        if "coverage" not in cols("meetings"):  # JSON: estado de cada pregunta de la guía durante la reunión
            self._conn.execute("ALTER TABLE meetings ADD COLUMN coverage TEXT NOT NULL DEFAULT ''")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_chunks_meeting ON chunks(meeting_id)")
        # Reuniones que quedaron 'live' por un cierre inesperado
        self._conn.execute("UPDATE meetings SET status = 'done' WHERE status = 'live'")

    # ------------------------------------------------------------------ helpers
    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def one(self, sql: str, params: Iterable[Any] = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return cur.lastrowid

    def executemany(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.executemany(sql, rows)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------------ clients
    def list_clients(self) -> list[dict]:
        return self.query(
            """SELECT c.*,
                      (SELECT COUNT(*) FROM documents d WHERE d.client_id = c.id) AS doc_count,
                      (SELECT COUNT(*) FROM meetings m WHERE m.client_id = c.id) AS meeting_count
               FROM clients c ORDER BY c.name COLLATE NOCASE"""
        )

    def get_client(self, client_id: int) -> dict | None:
        return self.one("SELECT * FROM clients WHERE id = ?", (client_id,))

    def create_client(self, name: str, folder: str, notes: str, language: str) -> int:
        return self.execute(
            "INSERT INTO clients(name, folder, notes, language, created_at) VALUES (?,?,?,?,?)",
            (name, folder, notes, language, time.time()),
        )

    def update_client(self, client_id: int, **fields) -> None:
        allowed = {k: v for k, v in fields.items() if k in {"name", "folder", "notes", "language"} and v is not None}
        if not allowed:
            return
        sets = ", ".join(f"{k} = ?" for k in allowed)
        self.execute(f"UPDATE clients SET {sets} WHERE id = ?", (*allowed.values(), client_id))

    def delete_client(self, client_id: int) -> None:
        self.execute("DELETE FROM chunks WHERE client_id = ?", (client_id,))
        self.execute("DELETE FROM clients WHERE id = ?", (client_id,))

    # ---------------------------------------------------------------- documents
    def list_documents(self, client_id: int | None) -> list[dict]:
        if client_id is None:
            return self.query("SELECT * FROM documents WHERE client_id IS NULL AND meeting_id IS NULL ORDER BY path")
        return self.query("SELECT * FROM documents WHERE client_id = ? AND meeting_id IS NULL ORDER BY path", (client_id,))

    def get_document(self, client_id: int | None, path: str) -> dict | None:
        if client_id is None:
            return self.one("SELECT * FROM documents WHERE client_id IS NULL AND meeting_id IS NULL AND path = ?", (path,))
        return self.one("SELECT * FROM documents WHERE client_id = ? AND meeting_id IS NULL AND path = ?", (client_id, path))

    def upsert_document(self, client_id: int | None, path: str) -> int:
        doc = self.get_document(client_id, path)
        if doc:
            return doc["id"]
        return self.execute("INSERT INTO documents(client_id, path) VALUES (?, ?)", (client_id, path))

    def list_meeting_documents(self, meeting_id: int) -> list[dict]:
        return self.query("SELECT * FROM documents WHERE meeting_id = ? ORDER BY path", (meeting_id,))

    def add_meeting_document(self, meeting_id: int, path: str) -> int:
        doc = self.one("SELECT id FROM documents WHERE meeting_id = ? AND path = ?", (meeting_id, path))
        if doc:
            return doc["id"]
        return self.execute("INSERT INTO documents(client_id, meeting_id, path) VALUES (NULL, ?, ?)", (meeting_id, path))

    def delete_document(self, doc_id: int) -> None:
        self.execute("DELETE FROM chunks WHERE document_id = ?", (doc_id,))
        self.execute("DELETE FROM documents WHERE id = ?", (doc_id,))

    # ----------------------------------------------------------------- meetings
    def create_meeting(self, client_id: int, title: str, status: str = "live", agenda: str = "",
                       instructions: str = "", kind: str = "standard", questions: str = "") -> int:
        # started_at = momento de creación para las preparadas; se actualiza al iniciarlas
        return self.execute(
            "INSERT INTO meetings(client_id, title, started_at, status, agenda, instructions, kind, questions)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (client_id, title, time.time(), status, agenda, instructions, kind, questions),
        )

    def update_meeting(self, meeting_id: int, title: str | None = None, agenda: str | None = None,
                       instructions: str | None = None, kind: str | None = None, questions: str | None = None,
                       coverage: str | None = None) -> None:
        for column, value in (("title", title), ("agenda", agenda), ("instructions", instructions),
                              ("kind", kind), ("questions", questions), ("coverage", coverage)):
            if value is not None:
                self.execute(f"UPDATE meetings SET {column} = ? WHERE id = ?", (value, meeting_id))

    def start_planned(self, meeting_id: int) -> None:
        self.execute("UPDATE meetings SET status = 'live', started_at = ?, ended_at = NULL WHERE id = ?",
                     (time.time(), meeting_id))

    def end_meeting(self, meeting_id: int) -> None:
        self.execute("UPDATE meetings SET ended_at = ?, status = 'done' WHERE id = ?", (time.time(), meeting_id))

    def set_summary(self, meeting_id: int, summary: str) -> None:
        self.execute("UPDATE meetings SET summary = ? WHERE id = ?", (summary, meeting_id))

    def list_meetings(self, client_id: int) -> list[dict]:
        return self.query(
            """SELECT m.*, (SELECT COUNT(*) FROM segments s WHERE s.meeting_id = m.id) AS segment_count
               FROM meetings m WHERE client_id = ?
               ORDER BY CASE status WHEN 'planned' THEN 0 WHEN 'live' THEN 1 ELSE 2 END, started_at DESC""",
            (client_id,),
        )

    def get_meeting(self, meeting_id: int) -> dict | None:
        return self.one("SELECT * FROM meetings WHERE id = ?", (meeting_id,))

    def delete_meeting(self, meeting_id: int) -> None:
        self.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))

    def add_segment(self, meeting_id: int, speaker: str, text: str, language: str, ts: float) -> int:
        return self.execute(
            "INSERT INTO segments(meeting_id, speaker, text, language, ts) VALUES (?,?,?,?,?)",
            (meeting_id, speaker, text, language, ts),
        )

    def get_segments(self, meeting_id: int) -> list[dict]:
        return self.query("SELECT * FROM segments WHERE meeting_id = ? ORDER BY ts, id", (meeting_id,))

    def add_suggestion(self, meeting_id: int, question: str, answer: str, sources: str) -> int:
        return self.execute(
            "INSERT INTO suggestions(meeting_id, question, answer, sources, ts) VALUES (?,?,?,?,?)",
            (meeting_id, question, answer, sources, time.time()),
        )

    def get_suggestions(self, meeting_id: int) -> list[dict]:
        return self.query("SELECT * FROM suggestions WHERE meeting_id = ? ORDER BY ts", (meeting_id,))

    def recent_summaries(self, client_id: int, exclude_meeting: int | None, limit: int = 5) -> list[dict]:
        return self.query(
            """SELECT id, title, started_at, summary FROM meetings
               WHERE client_id = ? AND summary != '' AND id != ?
               ORDER BY started_at DESC LIMIT ?""",
            (client_id, exclude_meeting or -1, limit),
        )
