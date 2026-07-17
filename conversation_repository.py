"""SQLite persistence for owner-scoped customer-service conversations."""

from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


LEGACY_OWNER_USER_ID = "__legacy_local_owner__"


class ConversationError(ValueError):
    """Raised when a conversation operation is invalid."""


class ConversationNotFoundError(ConversationError):
    """Raised when a conversation is absent or hidden from the current owner."""


class SQLiteConversationRepository:
    _SCHEMA_VERSION = 1
    _INITIALIZE_ATTEMPTS = 6

    def __init__(
        self,
        database_path: Path | str,
        *,
        max_message_chars: int = 4000,
        allow_legacy_owner: bool = True,
    ) -> None:
        self.database_path = Path(database_path)
        self.max_message_chars = max_message_chars
        self.allow_legacy_owner = allow_legacy_owner
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        for attempt in range(self._INITIALIZE_ATTEMPTS):
            try:
                self._initialize_once()
                return
            except ConversationError:
                raise
            except sqlite3.OperationalError as exc:
                if not self._is_lock_error(exc):
                    raise ConversationError(
                        "could not initialize conversation database"
                    ) from exc
                if attempt == self._INITIALIZE_ATTEMPTS - 1:
                    raise ConversationError(
                        "conversation database initialization is busy"
                    ) from exc
                time.sleep(0.01 * (2**attempt))
            except sqlite3.Error as exc:
                raise ConversationError(
                    "could not initialize conversation database"
                ) from exc

    @staticmethod
    def _is_lock_error(error: sqlite3.OperationalError) -> bool:
        message = str(error).lower()
        return "locked" in message or "busy" in message

    def _initialize_once(self) -> None:
        with self._connect() as connection:
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            self._create_or_migrate_schema(connection)
            self._validate_schema(connection)
            connection.execute(
                """
                INSERT OR IGNORE INTO conversation_schema_migrations(version, applied_at)
                VALUES (?, ?)
                """,
                (self._SCHEMA_VERSION, self._now()),
            )
            versions = {
                row["version"]
                for row in connection.execute(
                    "SELECT version FROM conversation_schema_migrations"
                ).fetchall()
            }
            if versions != set(range(1, self._SCHEMA_VERSION + 1)):
                raise ConversationError("conversation schema version is incompatible")
            if not self.allow_legacy_owner:
                legacy = connection.execute(
                    "SELECT 1 FROM sessions WHERE owner_user_id = ? LIMIT 1",
                    (LEGACY_OWNER_USER_ID,),
                ).fetchone()
                if legacy is not None:
                    raise ConversationError(
                        "legacy conversation owner is not allowed in production"
                    )

    def _create_or_migrate_schema(self, connection: sqlite3.Connection) -> None:
        sessions_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions'"
        ).fetchone()
        if sessions_exists is None:
            connection.execute(
                """
                CREATE TABLE sessions (
                    session_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
        else:
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
            }
            legacy_columns = {"session_id", "created_at", "updated_at"}
            if "owner_user_id" not in columns:
                if not legacy_columns.issubset(columns):
                    raise ConversationError("conversation sessions schema is incompatible")
                connection.execute(
                    """
                    ALTER TABLE sessions
                    ADD COLUMN owner_user_id TEXT NOT NULL
                    DEFAULT '__legacy_local_owner__'
                    """
                )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_sessions_owner_updated
            ON sessions(owner_user_id, updated_at DESC)
            """
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_messages_session
            ON messages(session_id, message_id)
            """
        )

    @staticmethod
    def _validate_schema(connection: sqlite3.Connection) -> None:
        expected = {
            "sessions": {
                "session_id": ("TEXT", False),
                "owner_user_id": ("TEXT", True),
                "created_at": ("TEXT", True),
                "updated_at": ("TEXT", True),
            },
            "messages": {
                "message_id": ("INTEGER", False),
                "session_id": ("TEXT", True),
                "role": ("TEXT", True),
                "content": ("TEXT", True),
                "created_at": ("TEXT", True),
            },
            "conversation_schema_migrations": {
                "version": ("INTEGER", False),
                "applied_at": ("TEXT", True),
            },
        }
        for table_name, definitions in expected.items():
            columns = {
                row["name"]: row
                for row in connection.execute(
                    f"PRAGMA table_info({table_name})"
                ).fetchall()
            }
            if set(columns) != set(definitions):
                raise ConversationError(
                    f"conversation table {table_name} schema is incompatible"
                )
            for column_name, (declared_type, required) in definitions.items():
                column = columns[column_name]
                if str(column["type"]).upper() != declared_type:
                    raise ConversationError(
                        f"conversation table {table_name} schema is incompatible"
                    )
                if bool(column["notnull"]) != required:
                    raise ConversationError(
                        f"conversation table {table_name} schema is incompatible"
                    )

        foreign_keys = {
            (row["from"], row["table"], row["to"], row["on_delete"])
            for row in connection.execute("PRAGMA foreign_key_list(messages)")
        }
        if foreign_keys != {("session_id", "sessions", "session_id", "CASCADE")}:
            raise ConversationError("conversation messages schema is incompatible")

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _normalize_owner(self, owner_user_id: str) -> str:
        if not isinstance(owner_user_id, str) or not owner_user_id.strip():
            raise ConversationError("owner_user_id must be a non-empty string")
        owner = owner_user_id.strip()
        if owner == LEGACY_OWNER_USER_ID and not self.allow_legacy_owner:
            raise ConversationError(
                "legacy conversation owner is not allowed in production"
            )
        return owner

    @staticmethod
    def _identity_table_exists(connection: sqlite3.Connection) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
            ).fetchone()
            is not None
        )

    def _validate_known_owner(
        self, connection: sqlite3.Connection, owner_user_id: str
    ) -> None:
        if owner_user_id == LEGACY_OWNER_USER_ID:
            return
        if not self._identity_table_exists(connection):
            return
        user_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(users)").fetchall()
        }
        if "user_id" not in user_columns:
            raise ConversationError("identity users schema is incompatible")
        known = connection.execute(
            "SELECT 1 FROM users WHERE user_id = ?", (owner_user_id,)
        ).fetchone()
        if known is None:
            raise ConversationError("owner_user_id does not identify a known user")

    def create_session(
        self, owner_user_id: str, session_id: str | None = None
    ) -> str:
        owner = self._normalize_owner(owner_user_id)
        if owner == LEGACY_OWNER_USER_ID:
            raise ConversationError("legacy owner_user_id is reserved for migrated data")
        value = str(session_id or uuid.uuid4())
        try:
            uuid.UUID(value)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ConversationError("session_id must be a UUID") from exc
        timestamp = self._now()
        with self._connect() as connection:
            self._validate_known_owner(connection, owner)
            try:
                connection.execute(
                    """
                    INSERT INTO sessions(session_id, owner_user_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (value, owner, timestamp, timestamp),
                )
            except sqlite3.IntegrityError as exc:
                raise ConversationError("session already exists") from exc
        return value

    def add_message(
        self,
        owner_user_id: str,
        session_id: str,
        role: str,
        content: str,
    ) -> dict[str, str]:
        owner = self._normalize_owner(owner_user_id)
        if role not in {"user", "assistant"}:
            raise ConversationError("role must be user or assistant")
        if not isinstance(content, str):
            raise ConversationError("message content must be a string")
        text = content.strip()
        if not text:
            raise ConversationError("message content must not be empty")
        if len(text) > self.max_message_chars:
            raise ConversationError(
                f"message exceeds maximum of {self.max_message_chars} characters"
            )
        timestamp = self._now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO messages(session_id, role, content, created_at)
                SELECT session_id, ?, ?, ?
                FROM sessions
                WHERE session_id = ? AND owner_user_id = ?
                """,
                (role, text, timestamp, str(session_id), owner),
            )
            if cursor.rowcount != 1:
                raise ConversationNotFoundError("session not found")
            connection.execute(
                """
                UPDATE sessions SET updated_at = ?
                WHERE session_id = ? AND owner_user_id = ?
                """,
                (timestamp, str(session_id), owner),
            )
        return {"role": role, "content": text, "timestamp": timestamp}

    def get_session(self, owner_user_id: str, session_id: str) -> dict | None:
        owner = self._normalize_owner(owner_user_id)
        with self._connect() as connection:
            session = connection.execute(
                """
                SELECT session_id, created_at, updated_at
                FROM sessions
                WHERE session_id = ? AND owner_user_id = ?
                """,
                (str(session_id), owner),
            ).fetchone()
            if session is None:
                return None
            messages = connection.execute(
                """
                SELECT role, content, created_at
                FROM messages
                WHERE session_id = ?
                ORDER BY message_id
                """,
                (str(session_id),),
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

    def list_sessions(self, owner_user_id: str) -> list[dict]:
        owner = self._normalize_owner(owner_user_id)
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
            WHERE s.owner_user_id = ?
            GROUP BY s.session_id
            ORDER BY s.updated_at DESC
        """
        with self._connect() as connection:
            rows = connection.execute(query, (owner,)).fetchall()
        return [dict(row) for row in rows]

    def delete_session(self, owner_user_id: str, session_id: str) -> bool:
        owner = self._normalize_owner(owner_user_id)
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM sessions WHERE session_id = ? AND owner_user_id = ?",
                (str(session_id), owner),
            )
        return cursor.rowcount > 0

    def health(self) -> dict[str, str]:
        try:
            with self._connect() as connection:
                result = connection.execute("PRAGMA quick_check").fetchone()[0]
        except sqlite3.Error as exc:
            return {"status": "error", "error": type(exc).__name__}
        return {"status": "ok" if result == "ok" else "error"}
