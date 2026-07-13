"""SQLite persistence for customer-service sessions and messages."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path


class ConversationError(ValueError):
    """Raised when a conversation operation is invalid."""


class SQLiteConversationRepository:
    def __init__(self, database_path: Path | str, *, max_message_chars: int = 4000) -> None:
        self.database_path = Path(database_path)
        self.max_message_chars = max_message_chars
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages (
                    message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_session
                    ON messages(session_id, message_id);
                """
            )

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def create_session(self, session_id: str | None = None) -> str:
        value = session_id or str(uuid.uuid4())
        try:
            uuid.UUID(value)
        except ValueError as exc:
            raise ConversationError("session_id must be a UUID") from exc
        timestamp = self._now()
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO sessions(session_id, created_at, updated_at) VALUES (?, ?, ?)",
                (value, timestamp, timestamp),
            )
        return value

    def add_message(self, session_id: str, role: str, content: str) -> dict[str, str]:
        if role not in {"user", "assistant"}:
            raise ConversationError("role must be user or assistant")
        text = content.strip()
        if not text:
            raise ConversationError("message content must not be empty")
        if len(text) > self.max_message_chars:
            raise ConversationError(f"message exceeds maximum of {self.max_message_chars} characters")
        timestamp = self._now()
        with self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if not exists:
                raise ConversationError("session does not exist")
            connection.execute(
                "INSERT INTO messages(session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (session_id, role, text, timestamp),
            )
            connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (timestamp, session_id),
            )
        return {"role": role, "content": text, "timestamp": timestamp}

    def get_session(self, session_id: str) -> dict | None:
        with self._connect() as connection:
            session = connection.execute(
                "SELECT session_id, created_at, updated_at FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if session is None:
                return None
            messages = connection.execute(
                "SELECT role, content, created_at FROM messages WHERE session_id = ? ORDER BY message_id",
                (session_id,),
            ).fetchall()
        return {
            "session_id": session["session_id"],
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
            "conversation_history": [
                {
                    "role": row["role"],
                    "is_user": row["role"] == "user",
                    "content": row["content"],
                    "timestamp": row["created_at"],
                }
                for row in messages
            ],
        }

    def list_sessions(self) -> list[dict]:
        query = """
            SELECT s.session_id, s.created_at, s.updated_at,
                   COUNT(m.message_id) AS message_count,
                   COALESCE((
                       SELECT content FROM messages u
                       WHERE u.session_id = s.session_id AND u.role = 'user'
                       ORDER BY u.message_id DESC LIMIT 1
                   ), '') AS last_user_question
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.session_id
            GROUP BY s.session_id
            ORDER BY s.updated_at DESC
        """
        with self._connect() as connection:
            rows = connection.execute(query).fetchall()
        return [dict(row) for row in rows]

    def delete_session(self, session_id: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        return cursor.rowcount > 0

    def health(self) -> dict[str, str]:
        try:
            with self._connect() as connection:
                result = connection.execute("PRAGMA quick_check").fetchone()[0]
        except sqlite3.Error as exc:
            return {"status": "error", "error": type(exc).__name__}
        return {"status": "ok" if result == "ok" else "error"}
