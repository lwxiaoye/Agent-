"""SQLite persistence for users, roles, and opaque authentication sessions."""

from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .models import AuthenticatedUser


class IdentityError(ValueError):
    """Raised when an identity persistence operation is invalid."""


def generate_session_token() -> str:
    """Return a cryptographically generated opaque session token."""

    return secrets.token_urlsafe(32)


class SQLiteIdentityRepository:
    _ALLOWED_ROLES = frozenset({"user", "admin"})
    _MIN_TOKEN_LENGTH = 16
    _MAX_TTL_HOURS = 24 * 30
    _INITIALIZE_ATTEMPTS = 6
    _EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    _TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
    _SCHEMA_VERSION = 1
    _EXPECTED_COLUMNS = {
        "users": frozenset({"user_id", "email", "password_hash", "created_at"}),
        "roles": frozenset({"role"}),
        "user_roles": frozenset({"user_id", "role"}),
        "auth_sessions": frozenset(
            {"token_hash", "user_id", "created_at", "expires_at", "revoked_at"}
        ),
        "identity_schema_migrations": frozenset({"version", "applied_at"}),
    }

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        for attempt in range(self._INITIALIZE_ATTEMPTS):
            try:
                self._initialize_once()
                return
            except sqlite3.OperationalError as exc:
                if not self._is_lock_error(exc):
                    raise IdentityError("could not initialize identity database") from exc
                if attempt == self._INITIALIZE_ATTEMPTS - 1:
                    raise IdentityError("identity database initialization is busy") from exc
                time.sleep(0.01 * (2**attempt))
            except sqlite3.Error as exc:
                raise IdentityError("could not initialize identity database") from exc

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
            self._validate_owned_tables(connection, existing_only=True)
            self._create_schema(connection)
            self._validate_owned_tables(connection, existing_only=False)
            connection.executemany(
                "INSERT OR IGNORE INTO roles(role) VALUES (?)",
                (("user",), ("admin",)),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO identity_schema_migrations(version, applied_at)
                VALUES (?, ?)
                """,
                (self._SCHEMA_VERSION, self._now().isoformat()),
            )
            versions = {
                row["version"]
                for row in connection.execute(
                    "SELECT version FROM identity_schema_migrations"
                ).fetchall()
            }
            if versions != {self._SCHEMA_VERSION}:
                raise IdentityError("identity schema version is incompatible")

    @staticmethod
    def _create_schema(connection: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS roles (
                role TEXT PRIMARY KEY CHECK (role IN ('user', 'admin'))
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS user_roles (
                user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                role TEXT NOT NULL REFERENCES roles(role),
                PRIMARY KEY (user_id, role)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS identity_schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_auth_sessions_user
            ON auth_sessions(user_id)
            """,
        )
        for statement in statements:
            connection.execute(statement)

    def _validate_owned_tables(
        self,
        connection: sqlite3.Connection,
        *,
        existing_only: bool,
    ) -> None:
        existing = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        for table_name, expected in self._EXPECTED_COLUMNS.items():
            if table_name not in existing:
                if existing_only:
                    continue
                raise IdentityError(f"identity table {table_name} is missing")
            actual = {
                row["name"]
                for row in connection.execute(
                    f"PRAGMA table_info({table_name})"
                ).fetchall()
            }
            missing = expected - actual
            if missing:
                missing_names = ", ".join(sorted(missing))
                raise IdentityError(
                    f"identity table {table_name} is missing columns: {missing_names}"
                )

    @classmethod
    def _normalize_email(cls, email: str) -> str:
        normalized = email.strip().lower() if isinstance(email, str) else ""
        if not cls._EMAIL_PATTERN.fullmatch(normalized):
            raise IdentityError("email is invalid")
        return normalized

    @classmethod
    def _normalize_roles(cls, roles: Iterable[str]) -> frozenset[str]:
        try:
            requested = frozenset(roles)
        except TypeError as exc:
            raise IdentityError("roles must not be empty and must be known") from exc
        if not requested or not requested.issubset(cls._ALLOWED_ROLES):
            raise IdentityError("roles must not be empty and must be known")
        return requested | {"user"}

    @classmethod
    def _token_hash(cls, raw_token: str) -> str:
        """Validate opaque token syntax; token entropy is guaranteed only by the generator."""

        if (
            not isinstance(raw_token, str)
            or len(raw_token) < cls._MIN_TOKEN_LENGTH
            or cls._TOKEN_PATTERN.fullmatch(raw_token) is None
        ):
            raise IdentityError("session token format is invalid")
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def create_user(
        self,
        email: str,
        password_hash: str,
        roles: set[str],
    ) -> AuthenticatedUser:
        normalized_email = self._normalize_email(email)
        normalized_roles = self._normalize_roles(roles)
        if not isinstance(password_hash, str) or not password_hash.strip():
            raise IdentityError("password_hash must not be empty")

        user_id = str(uuid.uuid4())
        created_at = self._now().isoformat()
        try:
            with self._connect() as connection:
                duplicate = connection.execute(
                    "SELECT 1 FROM users WHERE email = ?", (normalized_email,)
                ).fetchone()
                if duplicate is not None:
                    raise IdentityError("email already exists")
                connection.execute(
                    "INSERT INTO users(user_id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                    (user_id, normalized_email, password_hash, created_at),
                )
                connection.executemany(
                    "INSERT INTO user_roles(user_id, role) VALUES (?, ?)",
                    ((user_id, role) for role in sorted(normalized_roles)),
                )
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint failed: users.email" in str(exc):
                raise IdentityError("email already exists") from exc
            raise IdentityError("could not create user") from exc
        return AuthenticatedUser(user_id, normalized_email, normalized_roles)

    def get_user_by_email(self, email: str) -> dict | None:
        normalized_email = self._normalize_email(email)
        with self._connect() as connection:
            row = connection.execute(
                "SELECT user_id, email, password_hash FROM users WHERE email = ?",
                (normalized_email,),
            ).fetchone()
            if row is None:
                return None
            roles = connection.execute(
                "SELECT role FROM user_roles WHERE user_id = ? ORDER BY role",
                (row["user_id"],),
            ).fetchall()
        return {
            "user_id": row["user_id"],
            "email": row["email"],
            "password_hash": row["password_hash"],
            "roles": frozenset(role["role"] for role in roles),
        }

    def create_session(
        self,
        user_id: str,
        raw_token: str,
        ttl_hours: int,
    ) -> None:
        if type(ttl_hours) is not int or not 1 <= ttl_hours <= self._MAX_TTL_HOURS:
            raise IdentityError(
                f"ttl_hours must be an integer from 1 to {self._MAX_TTL_HOURS}"
            )
        token_hash = self._token_hash(raw_token)
        created_at = self._now()
        expires_at = created_at + timedelta(hours=ttl_hours)
        try:
            with self._connect() as connection:
                user_exists = connection.execute(
                    "SELECT 1 FROM users WHERE user_id = ?", (user_id,)
                ).fetchone()
                if user_exists is None:
                    raise IdentityError("user does not exist")
                connection.execute(
                    """
                    INSERT INTO auth_sessions(
                        token_hash, user_id, created_at, expires_at, revoked_at
                    ) VALUES (?, ?, ?, ?, NULL)
                    """,
                    (token_hash, user_id, created_at.isoformat(), expires_at.isoformat()),
                )
        except sqlite3.IntegrityError as exc:
            if "UNIQUE constraint failed: auth_sessions.token_hash" in str(exc):
                raise IdentityError("session token exists") from exc
            raise IdentityError("could not create session") from exc

    def resolve_session(self, raw_token: str) -> AuthenticatedUser | None:
        token_hash = self._token_hash(raw_token)
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.user_id, s.expires_at, s.revoked_at, u.email
                FROM auth_sessions s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if (
                row is None
                or row["revoked_at"] is not None
                or datetime.fromisoformat(row["expires_at"]) <= self._now()
            ):
                return None
            roles = connection.execute(
                "SELECT role FROM user_roles WHERE user_id = ?",
                (row["user_id"],),
            ).fetchall()
        return AuthenticatedUser(
            row["user_id"],
            row["email"],
            frozenset(role["role"] for role in roles),
        )

    def revoke_session(self, raw_token: str) -> None:
        token_hash = self._token_hash(raw_token)
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE auth_sessions
                SET revoked_at = COALESCE(revoked_at, ?)
                WHERE token_hash = ?
                """,
                (self._now().isoformat(), token_hash),
            )
