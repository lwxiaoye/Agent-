"""SQLite persistence for users, roles, and opaque authentication sessions."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .models import AuthenticatedUser


class IdentityError(ValueError):
    """Raised when an identity persistence operation is invalid."""


class SQLiteIdentityRepository:
    _ALLOWED_ROLES = frozenset({"user", "admin"})
    _MIN_TOKEN_LENGTH = 16
    _EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

    def __init__(self, database_path: Path | str) -> None:
        self.database_path = Path(database_path)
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
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS roles (
                    role TEXT PRIMARY KEY
                        CHECK (role IN ('user', 'admin'))
                );
                CREATE TABLE IF NOT EXISTS user_roles (
                    user_id TEXT NOT NULL
                        REFERENCES users(user_id) ON DELETE CASCADE,
                    role TEXT NOT NULL
                        REFERENCES roles(role),
                    PRIMARY KEY (user_id, role)
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL
                        REFERENCES users(user_id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_user
                    ON auth_sessions(user_id);
                """
            )
            connection.executemany(
                "INSERT OR IGNORE INTO roles(role) VALUES (?)",
                (("user",), ("admin",)),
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
        if (
            not isinstance(raw_token, str)
            or not raw_token.strip()
            or len(raw_token) < cls._MIN_TOKEN_LENGTH
        ):
            raise IdentityError("session token is too weak")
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
                connection.execute(
                    "INSERT INTO users(user_id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                    (user_id, normalized_email, password_hash, created_at),
                )
                connection.executemany(
                    "INSERT INTO user_roles(user_id, role) VALUES (?, ?)",
                    ((user_id, role) for role in sorted(normalized_roles)),
                )
        except sqlite3.IntegrityError as exc:
            raise IdentityError("email already exists") from exc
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
        token_hash = self._token_hash(raw_token)
        if isinstance(ttl_hours, bool) or not isinstance(ttl_hours, (int, float)) or ttl_hours <= 0:
            raise IdentityError("ttl_hours must be positive")
        created_at = self._now()
        expires_at = created_at + timedelta(hours=ttl_hours)
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO auth_sessions(
                        token_hash, user_id, created_at, expires_at, revoked_at
                    ) VALUES (?, ?, ?, ?, NULL)
                    """,
                    (token_hash, user_id, created_at.isoformat(), expires_at.isoformat()),
                )
        except sqlite3.IntegrityError as exc:
            message = "user does not exist" if not self._user_exists(user_id) else "session token exists"
            raise IdentityError(message) from exc

    def _user_exists(self, user_id: str) -> bool:
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM users WHERE user_id = ?", (user_id,)
            ).fetchone() is not None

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
