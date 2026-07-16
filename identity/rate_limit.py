"""Process-safe login attempt limiting backed by the application SQLite database."""

from __future__ import annotations

import hashlib
import math
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class AuthenticationRateLimitError(ValueError):
    """Raised before password verification when a login bucket is exhausted."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__("too many login attempts")


@dataclass(frozen=True)
class LoginAttemptReservation:
    """Opaque keys for undoing the provisional count after a successful login."""

    pair_key: str
    source_key: str


class SQLiteLoginAttemptLimiter:
    """Bound password checks by principal/source and by source across processes."""

    _TABLE = "login_rate_limit_buckets"

    def __init__(
        self,
        database_path: Path | str,
        *,
        principal_attempts: int = 5,
        source_attempts: int = 50,
        window_seconds: int = 300,
        max_buckets: int = 4096,
        clock: Callable[[], float] | None = None,
    ) -> None:
        for name, value in (
            ("principal_attempts", principal_attempts),
            ("source_attempts", source_attempts),
            ("window_seconds", window_seconds),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if isinstance(max_buckets, bool) or not isinstance(max_buckets, int) or max_buckets < 2:
            raise ValueError("max_buckets must be an integer of at least two")

        self.database_path = Path(database_path)
        self.principal_attempts = principal_attempts
        self.source_attempts = source_attempts
        self.window_seconds = window_seconds
        self.max_buckets = max_buckets
        self._clock = clock or time.time
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=30,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._TABLE} (
                        bucket_key TEXT PRIMARY KEY NOT NULL,
                        bucket_kind TEXT NOT NULL
                            CHECK(bucket_kind IN ('pair', 'source')),
                        failure_count INTEGER NOT NULL
                            CHECK(failure_count > 0),
                        expires_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL
                    )
                    """
                )
                connection.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_{self._TABLE}_expiry
                    ON {self._TABLE}(expires_at)
                    """
                )
                connection.execute(
                    f"""
                    CREATE INDEX IF NOT EXISTS idx_{self._TABLE}_last_seen
                    ON {self._TABLE}(last_seen_at)
                    """
                )
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    @staticmethod
    def _normalize_principal(principal: str) -> str:
        return principal.strip().lower() if isinstance(principal, str) else ""

    @staticmethod
    def _normalize_source(source: str) -> str:
        normalized = source.strip() if isinstance(source, str) else ""
        return normalized[:256] or "unknown"

    @staticmethod
    def _bucket_key(kind: str, *parts: str) -> str:
        material = "\0".join((kind, *parts)).encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    def _keys(self, principal: str, source: str) -> tuple[str, str]:
        normalized_principal = self._normalize_principal(principal)
        normalized_source = self._normalize_source(source)
        return (
            self._bucket_key("pair", normalized_principal, normalized_source),
            self._bucket_key("source", normalized_source),
        )

    def _delete_expired(self, connection: sqlite3.Connection, now: float) -> None:
        connection.execute(
            f"DELETE FROM {self._TABLE} WHERE expires_at <= ?", (now,)
        )

    def _evict_to_fit(
        self,
        connection: sqlite3.Connection,
        *,
        protected_keys: tuple[str, str],
        missing_count: int,
    ) -> None:
        current_count = connection.execute(
            f"SELECT COUNT(*) FROM {self._TABLE}"
        ).fetchone()[0]
        excess = current_count + missing_count - self.max_buckets
        if excess <= 0:
            return
        rows = connection.execute(
            f"""
            SELECT bucket_key FROM {self._TABLE}
            WHERE bucket_key NOT IN (?, ?)
            ORDER BY last_seen_at ASC, bucket_key ASC
            LIMIT ?
            """,
            (*protected_keys, excess),
        ).fetchall()
        connection.executemany(
            f"DELETE FROM {self._TABLE} WHERE bucket_key = ?",
            ((row["bucket_key"],) for row in rows),
        )

    def reserve(self, principal: str, source: str) -> LoginAttemptReservation:
        """Atomically reserve one password-verification attempt."""

        now = float(self._clock())
        pair_key, source_key = self._keys(principal, source)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._delete_expired(connection, now)
                rows = {
                    row["bucket_key"]: row
                    for row in connection.execute(
                        f"""
                        SELECT bucket_key, failure_count, expires_at
                        FROM {self._TABLE}
                        WHERE bucket_key IN (?, ?)
                        """,
                        (pair_key, source_key),
                    ).fetchall()
                }
                blockers = []
                pair = rows.get(pair_key)
                source_bucket = rows.get(source_key)
                if pair is not None and pair["failure_count"] >= self.principal_attempts:
                    blockers.append(float(pair["expires_at"]))
                if (
                    source_bucket is not None
                    and source_bucket["failure_count"] >= self.source_attempts
                ):
                    blockers.append(float(source_bucket["expires_at"]))
                if blockers:
                    retry_after = max(1, math.ceil(max(blockers) - now))
                    connection.commit()
                    raise AuthenticationRateLimitError(retry_after)

                missing_count = int(pair is None) + int(source_bucket is None)
                self._evict_to_fit(
                    connection,
                    protected_keys=(pair_key, source_key),
                    missing_count=missing_count,
                )
                expires_at = now + self.window_seconds
                for key, kind in ((pair_key, "pair"), (source_key, "source")):
                    connection.execute(
                        f"""
                        INSERT INTO {self._TABLE}(
                            bucket_key, bucket_kind, failure_count, expires_at, last_seen_at
                        ) VALUES (?, ?, 1, ?, ?)
                        ON CONFLICT(bucket_key) DO UPDATE SET
                            failure_count = failure_count + 1,
                            last_seen_at = excluded.last_seen_at
                        """,
                        (key, kind, expires_at, now),
                    )
            except AuthenticationRateLimitError:
                raise
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()
        return LoginAttemptReservation(pair_key=pair_key, source_key=source_key)

    def record_success(self, reservation: LoginAttemptReservation) -> None:
        """Reset the successful principal pair and remove its provisional source count."""

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    f"DELETE FROM {self._TABLE} WHERE bucket_key = ?",
                    (reservation.pair_key,),
                )
                source = connection.execute(
                    f"SELECT failure_count FROM {self._TABLE} WHERE bucket_key = ?",
                    (reservation.source_key,),
                ).fetchone()
                if source is not None:
                    if source["failure_count"] <= 1:
                        connection.execute(
                            f"DELETE FROM {self._TABLE} WHERE bucket_key = ?",
                            (reservation.source_key,),
                        )
                    else:
                        connection.execute(
                            f"""
                            UPDATE {self._TABLE}
                            SET failure_count = failure_count - 1
                            WHERE bucket_key = ?
                            """,
                            (reservation.source_key,),
                        )
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()

    @property
    def tracked_bucket_count(self) -> int:
        """Return the live bounded bucket count for operational observability."""

        now = float(self._clock())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._delete_expired(connection, now)
                count = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {self._TABLE}"
                    ).fetchone()[0]
                )
            except Exception:
                connection.rollback()
                raise
            else:
                connection.commit()
        return count
