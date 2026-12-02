"""SQLite index of sessions and lifecycle events. Audio stays on disk.

Holds no credentials and no conversation content.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.common.timeutil import utc_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    rel_dir TEXT NOT NULL,
    started_utc TEXT NOT NULL,
    ended_utc TEXT,
    status TEXT NOT NULL,
    stop_reason TEXT,
    duration_s REAL,
    bytes INTEGER,
    updated_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at_utc TEXT NOT NULL,
    session_id TEXT,
    kind TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id);
"""


class Store:
    def __init__(self, path: Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def close(self) -> None:
        self._db.close()

    def upsert_session(self, session_id: str, rel_dir: str, started_utc: str, status: str,
                       **fields: Any) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO sessions (id, rel_dir, started_utc, status, updated_utc) VALUES (?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, updated_utc=excluded.updated_utc",
                (session_id, rel_dir, started_utc, status, utc_iso()))
            for key in ("ended_utc", "stop_reason", "duration_s", "bytes"):
                if key in fields:
                    self._db.execute(f"UPDATE sessions SET {key}=? WHERE id=?", (fields[key], session_id))

    def session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            cur = self._db.execute("SELECT id, rel_dir, started_utc, ended_utc, status, stop_reason, "
                                   "duration_s, bytes FROM sessions WHERE id=?", (session_id,))
            row = cur.fetchone()
        if not row:
            return None
        keys = ("id", "rel_dir", "started_utc", "ended_utc", "status", "stop_reason", "duration_s", "bytes")
        return dict(zip(keys, row))

    def delete_session(self, session_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM sessions WHERE id=?", (session_id,))

    def event(self, kind: str, session_id: Optional[str] = None, **detail: Any) -> None:
        with self._lock:
            self._db.execute("INSERT INTO events (at_utc, session_id, kind, detail) VALUES (?,?,?,?)",
                             (utc_iso(), session_id, kind, json.dumps(detail, default=str)[:4000]))

    def events(self, limit: int = 50, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        q = "SELECT at_utc, session_id, kind, detail FROM events"
        args: tuple = ()
        if session_id:
            q += " WHERE session_id=?"
            args = (session_id,)
        q += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(q, args + (int(limit),)).fetchall()
        return [{"at_utc": r[0], "session_id": r[1], "kind": r[2], "detail": json.loads(r[3] or "{}")}
                for r in rows]
