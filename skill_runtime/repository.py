"""SQLite persistence for immutable, governed Skill versions."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import SkillManifest


class SkillStateError(ValueError):
    """Raised when a Skill repository operation violates registry state."""


@dataclass(frozen=True)
class SkillVersionRecord:
    skill_id: str
    version: str
    state: str
    manifest: SkillManifest
    package_digest: str
    source: dict[str, Any]
    staged_at: datetime


@dataclass(frozen=True)
class SkillInvocationRecord:
    invocation_id: str
    skill_id: str
    version: str
    user_id: str
    request: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class SkillExecutionEventRecord:
    event_id: str
    invocation_id: str
    event_type: str
    payload: dict[str, Any]
    created_at: datetime


class SQLiteSkillRepository:
    """Store immutable Skill packages and their approval lifecycle in SQLite."""

    _SCHEMA_VERSION = 1
    _INITIALIZE_ATTEMPTS = 6
    _MAX_PAGE_SIZE = 500
    _DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
    _STATES = frozenset(
        {"STAGED", "PENDING_APPROVAL", "APPROVED", "ENABLED", "DISABLED", "REJECTED"}
    )
    _SKILL_VERSIONS_TABLE_DEFINITION = """
            CREATE TABLE IF NOT EXISTS skill_versions (
                skill_id TEXT NOT NULL REFERENCES skills(skill_id) ON DELETE CASCADE,
                version TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN (
                    'STAGED', 'PENDING_APPROVAL', 'APPROVED', 'ENABLED',
                    'DISABLED', 'REJECTED'
                )),
                manifest_json TEXT NOT NULL,
                content_digest TEXT NOT NULL CHECK (length(content_digest) = 64),
                package_digest TEXT NOT NULL CHECK (length(package_digest) = 64),
                source_json TEXT NOT NULL,
                staged_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (skill_id, version)
            )
            """
    _SKILL_APPROVALS_TABLE_DEFINITION = """
            CREATE TABLE IF NOT EXISTS skill_approvals (
                approval_id INTEGER PRIMARY KEY,
                skill_id TEXT NOT NULL,
                version TEXT NOT NULL,
                actor_user_id TEXT NOT NULL,
                approved_at TEXT NOT NULL,
                content_digest TEXT NOT NULL CHECK (length(content_digest) = 64),
                package_digest TEXT NOT NULL CHECK (length(package_digest) = 64),
                permissions_json TEXT NOT NULL,
                UNIQUE (skill_id, version),
                FOREIGN KEY (skill_id, version)
                    REFERENCES skill_versions(skill_id, version) ON DELETE CASCADE
            )
            """
    _EXPECTED_COLUMNS = {
        "skills": {
            "skill_id": ("TEXT", True, 1),
            "created_at": ("TEXT", True, 0),
        },
        "skill_versions": {
            "skill_id": ("TEXT", True, 1),
            "version": ("TEXT", True, 2),
            "state": ("TEXT", True, 0),
            "manifest_json": ("TEXT", True, 0),
            "content_digest": ("TEXT", True, 0),
            "package_digest": ("TEXT", True, 0),
            "source_json": ("TEXT", True, 0),
            "staged_at": ("TEXT", True, 0),
            "updated_at": ("TEXT", True, 0),
        },
        "skill_permissions": {
            "skill_id": ("TEXT", True, 1),
            "version": ("TEXT", True, 2),
            "permission": ("TEXT", True, 3),
        },
        "skill_approvals": {
            "approval_id": ("INTEGER", False, 1),
            "skill_id": ("TEXT", True, 0),
            "version": ("TEXT", True, 0),
            "actor_user_id": ("TEXT", True, 0),
            "approved_at": ("TEXT", True, 0),
            "content_digest": ("TEXT", True, 0),
            "package_digest": ("TEXT", True, 0),
            "permissions_json": ("TEXT", True, 0),
        },
        "skill_invocations": {
            "invocation_id": ("TEXT", True, 1),
            "skill_id": ("TEXT", True, 0),
            "version": ("TEXT", True, 0),
            "user_id": ("TEXT", True, 0),
            "request_json": ("TEXT", True, 0),
            "created_at": ("TEXT", True, 0),
        },
        "skill_execution_events": {
            "event_id": ("TEXT", True, 1),
            "invocation_id": ("TEXT", True, 0),
            "event_type": ("TEXT", True, 0),
            "payload_json": ("TEXT", True, 0),
            "created_at": ("TEXT", True, 0),
        },
        "skill_schema_migrations": {
            "version": ("INTEGER", False, 1),
            "applied_at": ("TEXT", True, 0),
        },
    }
    _EXPECTED_FOREIGN_KEYS = {
        "skill_versions": frozenset(
            {("skills", "CASCADE", (("skill_id", "skill_id"),))}
        ),
        "skill_permissions": frozenset(
            {
                (
                    "skill_versions",
                    "CASCADE",
                    (("skill_id", "skill_id"), ("version", "version")),
                )
            }
        ),
        "skill_approvals": frozenset(
            {
                (
                    "skill_versions",
                    "CASCADE",
                    (("skill_id", "skill_id"), ("version", "version")),
                )
            }
        ),
        "skill_invocations": frozenset(
            {
                (
                    "skill_versions",
                    "RESTRICT",
                    (("skill_id", "skill_id"), ("version", "version")),
                )
            }
        ),
        "skill_execution_events": frozenset(
            {
                (
                    "skill_invocations",
                    "RESTRICT",
                    (("invocation_id", "invocation_id"),),
                )
            }
        ),
    }
    _TRIGGER_DEFINITIONS = {
        "skill_approvals_no_update": """
            CREATE TRIGGER skill_approvals_no_update
            BEFORE UPDATE ON skill_approvals BEGIN
                SELECT RAISE(ABORT, 'skill approvals are append-only');
            END
        """,
        "skill_approvals_no_delete": """
            CREATE TRIGGER skill_approvals_no_delete
            BEFORE DELETE ON skill_approvals BEGIN
                SELECT RAISE(ABORT, 'skill approvals are append-only');
            END
        """,
        "skill_approvals_valid_insert": """
            CREATE TRIGGER skill_approvals_valid_insert
            BEFORE INSERT ON skill_approvals
            WHEN NOT (
                trim(NEW.actor_user_id) <> ''
                AND trim(NEW.approved_at) <> ''
                AND EXISTS (
                    SELECT 1 FROM skill_versions AS version_record
                    WHERE version_record.skill_id = NEW.skill_id
                      AND version_record.version = NEW.version
                      AND version_record.state = 'PENDING_APPROVAL'
                      AND version_record.content_digest = NEW.content_digest
                      AND version_record.package_digest = NEW.package_digest
                      AND json_extract(version_record.manifest_json, '$.skill_id')
                          = NEW.skill_id
                      AND json_extract(version_record.manifest_json, '$.version')
                          = NEW.version
                      AND NEW.permissions_json = (
                        SELECT json_group_array(permission)
                        FROM (
                            SELECT value AS permission
                            FROM json_each(
                                version_record.manifest_json, '$.permissions'
                            )
                            ORDER BY value
                        )
                      )
                )
                AND NEW.permissions_json = (
                    SELECT json_group_array(permission)
                    FROM (
                        SELECT permission FROM skill_permissions
                        WHERE skill_id = NEW.skill_id AND version = NEW.version
                        ORDER BY permission
                    )
                )
            ) BEGIN
                SELECT RAISE(ABORT, 'invalid skill approval snapshot');
            END
        """,
        "skill_approvals_no_replace": """
            CREATE TRIGGER skill_approvals_no_replace
            BEFORE INSERT ON skill_approvals
            WHEN EXISTS (
                SELECT 1 FROM skill_approvals
                WHERE approval_id = NEW.approval_id
                   OR (skill_id = NEW.skill_id AND version = NEW.version)
            ) BEGIN
                SELECT RAISE(ABORT, 'skill approvals are append-only');
            END
        """,
        "skill_invocations_no_update": """
            CREATE TRIGGER skill_invocations_no_update
            BEFORE UPDATE ON skill_invocations BEGIN
                SELECT RAISE(ABORT, 'skill invocations are append-only');
            END
        """,
        "skill_invocations_no_delete": """
            CREATE TRIGGER skill_invocations_no_delete
            BEFORE DELETE ON skill_invocations BEGIN
                SELECT RAISE(ABORT, 'skill invocations are append-only');
            END
        """,
        "skill_invocations_no_replace": """
            CREATE TRIGGER skill_invocations_no_replace
            BEFORE INSERT ON skill_invocations
            WHEN EXISTS (
                SELECT 1 FROM skill_invocations
                WHERE invocation_id = NEW.invocation_id
            ) BEGIN
                SELECT RAISE(ABORT, 'skill invocations are append-only');
            END
        """,
        "skill_events_no_update": """
            CREATE TRIGGER skill_events_no_update
            BEFORE UPDATE ON skill_execution_events BEGIN
                SELECT RAISE(ABORT, 'skill execution events are append-only');
            END
        """,
        "skill_events_no_delete": """
            CREATE TRIGGER skill_events_no_delete
            BEFORE DELETE ON skill_execution_events BEGIN
                SELECT RAISE(ABORT, 'skill execution events are append-only');
            END
        """,
        "skill_events_no_replace": """
            CREATE TRIGGER skill_events_no_replace
            BEFORE INSERT ON skill_execution_events
            WHEN EXISTS (
                SELECT 1 FROM skill_execution_events
                WHERE event_id = NEW.event_id
            ) BEGIN
                SELECT RAISE(ABORT, 'skill execution events are append-only');
            END
        """,
        "skill_versions_initial_state": """
            CREATE TRIGGER skill_versions_initial_state
            BEFORE INSERT ON skill_versions
            WHEN NEW.state <> 'STAGED' BEGIN
                SELECT RAISE(ABORT, 'invalid skill initial lifecycle state');
            END
        """,
        "skill_versions_immutable_insert": """
            CREATE TRIGGER skill_versions_immutable_insert
            BEFORE INSERT ON skill_versions
            WHEN EXISTS (
                SELECT 1 FROM skill_versions
                WHERE skill_id = NEW.skill_id AND version = NEW.version
            ) BEGIN
                SELECT RAISE(ABORT, 'skill version content is immutable');
            END
        """,
        "skill_versions_immutable_update": """
            CREATE TRIGGER skill_versions_immutable_update
            BEFORE UPDATE OF skill_id, version, manifest_json, content_digest,
                package_digest, source_json, staged_at
            ON skill_versions BEGIN
                SELECT RAISE(ABORT, 'skill version content is immutable');
            END
        """,
        "skill_versions_valid_state_transition": """
            CREATE TRIGGER skill_versions_valid_state_transition
            BEFORE UPDATE OF state ON skill_versions
            BEGIN
                SELECT RAISE(ABORT, 'invalid skill lifecycle transition')
                WHERE NOT (
                (OLD.state = 'STAGED' AND NEW.state = 'PENDING_APPROVAL')
                OR (OLD.state = 'PENDING_APPROVAL' AND NEW.state = 'APPROVED')
                OR (OLD.state = 'PENDING_APPROVAL' AND NEW.state = 'REJECTED')
                OR (OLD.state = 'APPROVED' AND NEW.state = 'ENABLED')
                OR (OLD.state = 'ENABLED' AND NEW.state = 'DISABLED')
                OR (OLD.state = 'DISABLED' AND NEW.state = 'ENABLED')
                );
                SELECT RAISE(ABORT, 'missing valid skill approval snapshot')
                WHERE NEW.state IN ('APPROVED', 'ENABLED')
                  AND (
                    json_extract(NEW.manifest_json, '$.skill_id') IS NOT NEW.skill_id
                    OR json_extract(NEW.manifest_json, '$.version') IS NOT NEW.version
                    OR (
                        SELECT json_group_array(permission)
                        FROM (
                            SELECT value AS permission
                            FROM json_each(NEW.manifest_json, '$.permissions')
                            ORDER BY value
                        )
                    ) IS NOT (
                        SELECT json_group_array(permission)
                        FROM (
                            SELECT permission FROM skill_permissions
                            WHERE skill_id = NEW.skill_id
                              AND version = NEW.version
                            ORDER BY permission
                        )
                    )
                  );
                SELECT RAISE(ABORT, 'missing valid skill approval snapshot')
                WHERE NEW.state IN ('APPROVED', 'ENABLED')
                  AND NOT EXISTS (
                    SELECT 1 FROM skill_approvals AS approval
                    WHERE approval.skill_id = NEW.skill_id
                      AND approval.version = NEW.version
                      AND approval.content_digest = NEW.content_digest
                      AND approval.package_digest = NEW.package_digest
                      AND approval.permissions_json = (
                        SELECT json_group_array(permission)
                        FROM (
                            SELECT permission FROM skill_permissions
                            WHERE skill_id = NEW.skill_id
                              AND version = NEW.version
                            ORDER BY permission
                        )
                      )
                  );
            END
        """,
        "skill_versions_no_delete": """
            CREATE TRIGGER skill_versions_no_delete
            BEFORE DELETE ON skill_versions BEGIN
                SELECT RAISE(ABORT, 'skill version content is immutable');
            END
        """,
        "skill_permissions_valid_insert": """
            CREATE TRIGGER skill_permissions_valid_insert
            BEFORE INSERT ON skill_permissions
            WHEN NOT EXISTS (
                SELECT 1
                FROM skill_versions AS version_record,
                     json_each(version_record.manifest_json, '$.permissions') AS allowed
                WHERE version_record.skill_id = NEW.skill_id
                  AND version_record.version = NEW.version
                  AND allowed.value = NEW.permission
            ) BEGIN
                SELECT RAISE(ABORT, 'skill permissions are immutable');
            END
        """,
        "skill_permissions_no_update": """
            CREATE TRIGGER skill_permissions_no_update
            BEFORE UPDATE ON skill_permissions BEGIN
                SELECT RAISE(ABORT, 'skill permissions are immutable');
            END
        """,
        "skill_permissions_no_delete": """
            CREATE TRIGGER skill_permissions_no_delete
            BEFORE DELETE ON skill_permissions BEGIN
                SELECT RAISE(ABORT, 'skill permissions are immutable');
            END
        """,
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
            except SkillStateError:
                raise
            except sqlite3.OperationalError as exc:
                if not self._is_lock_error(exc):
                    raise SkillStateError("could not initialize Skill database") from exc
                if attempt == self._INITIALIZE_ATTEMPTS - 1:
                    raise SkillStateError("Skill database initialization is busy") from exc
                time.sleep(0.01 * (2**attempt))
            except sqlite3.Error as exc:
                raise SkillStateError("could not initialize Skill database") from exc

    @staticmethod
    def _is_lock_error(error: sqlite3.OperationalError) -> bool:
        message = str(error).lower()
        return "locked" in message or "busy" in message

    def _initialize_once(self) -> None:
        with self._connect() as connection:
            if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("BEGIN IMMEDIATE")
            self._validate_owned_schema(connection, existing_only=True)
            self._create_schema(connection)
            self._validate_owned_schema(connection, existing_only=False)
            connection.execute(
                """
                INSERT OR IGNORE INTO skill_schema_migrations(version, applied_at)
                VALUES (?, ?)
                """,
                (self._SCHEMA_VERSION, self._now_text()),
            )
            versions = {
                row["version"]
                for row in connection.execute(
                    "SELECT version FROM skill_schema_migrations"
                ).fetchall()
            }
            if versions != {self._SCHEMA_VERSION}:
                raise SkillStateError("Skill schema version is incompatible")

    @classmethod
    def _create_schema(cls, connection: sqlite3.Connection) -> None:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS skills (
                skill_id TEXT PRIMARY KEY NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            cls._SKILL_VERSIONS_TABLE_DEFINITION,
            """
            CREATE TABLE IF NOT EXISTS skill_permissions (
                skill_id TEXT NOT NULL,
                version TEXT NOT NULL,
                permission TEXT NOT NULL,
                PRIMARY KEY (skill_id, version, permission),
                FOREIGN KEY (skill_id, version)
                    REFERENCES skill_versions(skill_id, version) ON DELETE CASCADE
            )
            """,
            cls._SKILL_APPROVALS_TABLE_DEFINITION,
            """
            CREATE TABLE IF NOT EXISTS skill_invocations (
                invocation_id TEXT PRIMARY KEY NOT NULL,
                skill_id TEXT NOT NULL,
                version TEXT NOT NULL,
                user_id TEXT NOT NULL,
                request_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (skill_id, version)
                    REFERENCES skill_versions(skill_id, version) ON DELETE RESTRICT
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS skill_execution_events (
                event_id TEXT PRIMARY KEY NOT NULL,
                invocation_id TEXT NOT NULL REFERENCES skill_invocations(invocation_id)
                    ON DELETE RESTRICT,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS skill_schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_skill_enabled
            ON skill_versions(skill_id) WHERE state = 'ENABLED'
            """,
        )
        for statement in statements:
            connection.execute(statement)
        for definition in cls._TRIGGER_DEFINITIONS.values():
            connection.execute(
                definition.replace(
                    "CREATE TRIGGER", "CREATE TRIGGER IF NOT EXISTS", 1
                )
            )

    def _validate_owned_schema(
        self, connection: sqlite3.Connection, *, existing_only: bool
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
                raise SkillStateError(f"Skill table {table_name} is missing")
            columns = {
                row["name"]: row
                for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
            }
            if set(columns) != set(expected):
                raise SkillStateError(f"Skill table {table_name} has incompatible columns")
            for name, (declared_type, not_null, pk_position) in expected.items():
                column = columns[name]
                if (
                    str(column["type"]).upper() != declared_type
                    or bool(column["notnull"]) != not_null
                    or column["pk"] != pk_position
                ):
                    raise SkillStateError(
                        f"Skill table {table_name} column {name} is incompatible"
                    )
            self._validate_foreign_keys(connection, table_name)
            self._validate_constraints(connection, table_name)
        self._validate_triggers(connection, existing_only=existing_only)
        if not existing_only:
            self._validate_enabled_index(connection)

    def _validate_foreign_keys(
        self, connection: sqlite3.Connection, table_name: str
    ) -> None:
        expected = self._EXPECTED_FOREIGN_KEYS.get(table_name)
        if expected is None:
            return
        grouped: dict[int, list[sqlite3.Row]] = {}
        for row in connection.execute(f"PRAGMA foreign_key_list({table_name})"):
            grouped.setdefault(row["id"], []).append(row)
        actual = frozenset(
            (
                rows[0]["table"],
                str(rows[0]["on_delete"]).upper(),
                tuple(
                    (row["from"], row["to"])
                    for row in sorted(rows, key=lambda item: item["seq"])
                ),
            )
            for rows in grouped.values()
        )
        if actual != expected:
            raise SkillStateError(f"Skill table {table_name} has incompatible foreign keys")

    @classmethod
    def _validate_constraints(cls, connection: sqlite3.Connection, table_name: str) -> None:
        sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        sql_without_comments = re.sub(
            r"/\*.*?\*/|--[^\r\n]*", " ", str(sql_row["sql"]), flags=re.DOTALL
        )
        sql = " ".join(sql_without_comments.upper().split())
        required_fragments = {
            "skill_versions": (
                "CHECK (LENGTH(CONTENT_DIGEST) = 64)",
                "CHECK (LENGTH(PACKAGE_DIGEST) = 64)",
            ),
            "skill_approvals": (
                "UNIQUE (SKILL_ID, VERSION)",
                "CHECK (LENGTH(CONTENT_DIGEST) = 64)",
                "CHECK (LENGTH(PACKAGE_DIGEST) = 64)",
            ),
        }
        if any(fragment not in sql for fragment in required_fragments.get(table_name, ())):
            raise SkillStateError(f"Skill table {table_name} has incompatible constraints")
        if table_name == "skill_versions":
            expected_sql = cls._normalize_sql(
                cls._SKILL_VERSIONS_TABLE_DEFINITION.replace(
                    "CREATE TABLE IF NOT EXISTS", "CREATE TABLE", 1
                )
            )
            if cls._normalize_sql(sql_row["sql"]) != expected_sql:
                raise SkillStateError(
                    "Skill table skill_versions has incompatible lifecycle constraints"
                )
        if table_name == "skill_approvals":
            expected_sql = cls._normalize_sql(
                cls._SKILL_APPROVALS_TABLE_DEFINITION.replace(
                    "CREATE TABLE IF NOT EXISTS", "CREATE TABLE", 1
                )
            )
            if cls._normalize_sql(sql_row["sql"]) != expected_sql:
                raise SkillStateError(
                    "Skill table skill_approvals has incompatible constraints"
                )

    @classmethod
    def _validate_enabled_index(cls, connection: sqlite3.Connection) -> None:
        index_rows = {
            row["name"]: row
            for row in connection.execute("PRAGMA index_list(skill_versions)").fetchall()
        }
        index = index_rows.get("uq_skill_enabled")
        columns = (
            [
                row["name"]
                for row in connection.execute(
                    "PRAGMA index_info(uq_skill_enabled)"
                ).fetchall()
            ]
            if index is not None
            else []
        )
        sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_skill_enabled'"
        ).fetchone()
        expected_sql = cls._normalize_sql(
            """
            CREATE UNIQUE INDEX uq_skill_enabled
            ON skill_versions(skill_id) WHERE state = 'ENABLED'
            """
        )
        if (
            index is None
            or not bool(index["unique"])
            or not bool(index["partial"])
            or columns != ["skill_id"]
            or sql_row is None
            or cls._normalize_sql(sql_row["sql"]) != expected_sql
        ):
            raise SkillStateError("Skill table skill_versions lacks enabled uniqueness")

    @classmethod
    def _validate_triggers(
        cls, connection: sqlite3.Connection, *, existing_only: bool
    ) -> None:
        actual = {
            row["name"]: row["sql"]
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        }
        for name, definition in cls._TRIGGER_DEFINITIONS.items():
            sql = actual.get(name)
            if sql is None:
                if existing_only:
                    continue
                raise SkillStateError(f"Skill trigger {name} is missing")
            if cls._normalize_sql(sql) != cls._normalize_sql(definition):
                raise SkillStateError(f"Skill trigger {name} is incompatible")

    @staticmethod
    def _normalize_sql(value: str) -> str:
        """Canonicalize SQL syntax without changing quoted values.

        SQLite preserves spelling in ``sqlite_master.sql``. SQL keywords and
        identifiers are case-insensitive, while quoted lifecycle values and
        trigger messages are data whose case is security-relevant. A small
        lexer gives schema comparisons the right behavior without attempting
        to execute or fully parse untrusted schema text.
        """

        tokens: list[str] = []
        index = 0
        length = len(value)
        punctuation = frozenset("(),;.+-*/%=<>")
        while index < length:
            character = value[index]
            if character.isspace():
                index += 1
                continue
            if value.startswith("--", index):
                newline = value.find("\n", index + 2)
                index = length if newline < 0 else newline + 1
                continue
            if value.startswith("/*", index):
                end = value.find("*/", index + 2)
                index = length if end < 0 else end + 2
                continue
            if character in {"'", '"', "`"}:
                quote = character
                start = index
                index += 1
                while index < length:
                    if value[index] != quote:
                        index += 1
                        continue
                    if index + 1 < length and value[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                tokens.append(value[start:index])
                continue
            if character == "[":
                start = index
                end = value.find("]", index + 1)
                index = length if end < 0 else end + 1
                tokens.append(value[start:index])
                continue
            if character in punctuation:
                operator = value[index : index + 2]
                if operator in {"<>", "<=", ">=", "!=", "==", "||"}:
                    tokens.append(operator)
                    index += 2
                else:
                    tokens.append(character)
                    index += 1
                continue
            start = index
            while (
                index < length
                and not value[index].isspace()
                and value[index] not in punctuation
                and value[index] not in {"'", '"', "`", "["}
                and not value.startswith("--", index)
                and not value.startswith("/*", index)
            ):
                index += 1
            tokens.append(value[start:index].upper())
        if tokens and tokens[-1] == ";":
            tokens.pop()
        return " ".join(tokens)

    def stage_version(
        self, manifest: SkillManifest, package_digest: str, source: dict[str, Any]
    ) -> SkillVersionRecord:
        if not isinstance(manifest, SkillManifest):
            raise TypeError("manifest must be a SkillManifest")
        if not isinstance(package_digest, str) or not self._DIGEST_PATTERN.fullmatch(
            package_digest
        ):
            raise ValueError("package_digest must be 64 lowercase hexadecimal characters")
        source_json = self._canonical_object(source, "source")
        manifest_json = self._canonical_json(
            manifest.model_dump(mode="json", by_alias=True)
        )
        content_digest = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
        now = self._now_text()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._select_version(connection, manifest.skill_id, manifest.version)
            if existing is not None:
                if (
                    existing["manifest_json"] == manifest_json
                    and existing["content_digest"] == content_digest
                    and existing["package_digest"] == package_digest
                    and existing["source_json"] == source_json
                ):
                    return self._record_from_row(existing)
                raise SkillStateError(
                    f"Skill {manifest.skill_id} version {manifest.version} is immutable"
                )
            connection.execute(
                "INSERT OR IGNORE INTO skills(skill_id, created_at) VALUES (?, ?)",
                (manifest.skill_id, now),
            )
            connection.execute(
                """
                INSERT INTO skill_versions(
                    skill_id, version, state, manifest_json, content_digest,
                    package_digest, source_json, staged_at, updated_at
                ) VALUES (?, ?, 'STAGED', ?, ?, ?, ?, ?, ?)
                """,
                (
                    manifest.skill_id,
                    manifest.version,
                    manifest_json,
                    content_digest,
                    package_digest,
                    source_json,
                    now,
                    now,
                ),
            )
            connection.executemany(
                """
                INSERT INTO skill_permissions(skill_id, version, permission)
                VALUES (?, ?, ?)
                """,
                (
                    (manifest.skill_id, manifest.version, permission)
                    for permission in sorted(manifest.permissions)
                ),
            )
            row = self._require_version(connection, manifest.skill_id, manifest.version)
        return self._record_from_row(row)

    def submit_for_approval(self, skill_id: str, version: str) -> SkillVersionRecord:
        return self._transition(skill_id, version, "STAGED", "PENDING_APPROVAL")

    def approve(
        self, skill_id: str, version: str, actor_user_id: str
    ) -> SkillVersionRecord:
        actor = self._nonempty(actor_user_id, "actor_user_id")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._require_state(
                connection, skill_id, version, "PENDING_APPROVAL"
            )
            _, permissions = self._require_manifest_integrity(connection, row)
            now = self._now_text()
            connection.execute(
                """
                INSERT INTO skill_approvals(
                    skill_id, version, actor_user_id, approved_at, content_digest,
                    package_digest, permissions_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    skill_id,
                    version,
                    actor,
                    now,
                    row["content_digest"],
                    row["package_digest"],
                    self._canonical_json(permissions),
                ),
            )
            self._set_state(connection, skill_id, version, "APPROVED", now)
            updated = self._require_version(connection, skill_id, version)
        return self._record_from_row(updated)

    def reject(
        self, skill_id: str, version: str, actor_user_id: str
    ) -> SkillVersionRecord:
        self._nonempty(actor_user_id, "actor_user_id")
        return self._transition(skill_id, version, "PENDING_APPROVAL", "REJECTED")

    def enable(
        self, skill_id: str, version: str, actor_user_id: str
    ) -> SkillVersionRecord:
        self._nonempty(actor_user_id, "actor_user_id")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            approved = self._require_state(connection, skill_id, version, "APPROVED")
            self._require_manifest_integrity(connection, approved)
            now = self._now_text()
            connection.execute(
                """
                UPDATE skill_versions SET state = 'DISABLED', updated_at = ?
                WHERE skill_id = ? AND state = 'ENABLED'
                """,
                (now, skill_id),
            )
            self._set_state(connection, skill_id, version, "ENABLED", now)
            row = self._require_version(connection, skill_id, version)
        return self._record_from_row(row)

    def disable(
        self, skill_id: str, version: str, actor_user_id: str
    ) -> SkillVersionRecord:
        self._nonempty(actor_user_id, "actor_user_id")
        return self._transition(skill_id, version, "ENABLED", "DISABLED")

    def rollback(
        self, skill_id: str, target_version: str, actor_user_id: str
    ) -> SkillVersionRecord:
        self._nonempty(actor_user_id, "actor_user_id")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            target = self._require_version(connection, skill_id, target_version)
            if target["state"] not in {"APPROVED", "DISABLED"}:
                raise SkillStateError(
                    f"Skill {skill_id} version {target_version} in state "
                    f"{target['state']} cannot be rolled back"
                )
            self._require_manifest_integrity(connection, target)
            now = self._now_text()
            connection.execute(
                """
                UPDATE skill_versions SET state = 'DISABLED', updated_at = ?
                WHERE skill_id = ? AND state = 'ENABLED'
                """,
                (now, skill_id),
            )
            self._set_state(connection, skill_id, target_version, "ENABLED", now)
            row = self._require_version(connection, skill_id, target_version)
        return self._record_from_row(row)

    def get_version(self, skill_id: str, version: str) -> SkillVersionRecord:
        with self._connect() as connection:
            row = self._require_version(connection, skill_id, version)
        return self._record_from_row(row)

    def list_versions(
        self, skill_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[SkillVersionRecord]:
        self._validate_page(limit, offset)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM skill_versions WHERE skill_id = ?
                ORDER BY rowid LIMIT ? OFFSET ?
                """,
                (skill_id, limit, offset),
            ).fetchall()
        return [self._record_from_row(row) for row in rows]

    def list_callable(self, *, limit: int = 100, offset: int = 0) -> list[SkillManifest]:
        self._validate_page(limit, offset)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT version_record.*
                FROM skill_versions AS version_record
                WHERE version_record.state = 'ENABLED'
                  AND EXISTS (
                    SELECT 1 FROM skill_approvals AS approval
                    WHERE approval.skill_id = version_record.skill_id
                      AND approval.version = version_record.version
                      AND approval.content_digest = version_record.content_digest
                      AND approval.package_digest = version_record.package_digest
                      AND approval.permissions_json = (
                        SELECT json_group_array(permission)
                        FROM (
                            SELECT permission FROM skill_permissions
                            WHERE skill_id = version_record.skill_id
                              AND version = version_record.version
                            ORDER BY permission
                        )
                      )
                  )
                ORDER BY version_record.skill_id
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
            manifests: list[SkillManifest] = []
            for row in rows:
                try:
                    manifest, _ = self._require_manifest_integrity(connection, row)
                except SkillStateError:
                    continue
                manifests.append(manifest)
        return manifests

    def append_invocation(
        self,
        invocation_id: str,
        skill_id: str,
        version: str,
        user_id: str,
        request: dict[str, Any],
    ) -> SkillInvocationRecord:
        invocation_id = self._nonempty(invocation_id, "invocation_id")
        user_id = self._nonempty(user_id, "user_id")
        request_json = self._canonical_object(request, "request")
        now = self._now_text()
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO skill_invocations(
                        invocation_id, skill_id, version, user_id, request_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (invocation_id, skill_id, version, user_id, request_json, now),
                )
        except sqlite3.IntegrityError as exc:
            message = str(exc)
            if (
                "skill_invocations.invocation_id" in message
                or "skill invocations are append-only" in message
            ):
                raise SkillStateError(f"invocation {invocation_id} already exists") from exc
            raise SkillStateError("could not append Skill invocation") from exc
        return SkillInvocationRecord(
            invocation_id,
            skill_id,
            version,
            user_id,
            json.loads(request_json),
            datetime.fromisoformat(now),
        )

    def append_execution_event(
        self,
        event_id: str,
        invocation_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> SkillExecutionEventRecord:
        event_id = self._nonempty(event_id, "event_id")
        invocation_id = self._nonempty(invocation_id, "invocation_id")
        event_type = self._nonempty(event_type, "event_type")
        payload_json = self._canonical_object(payload, "payload")
        now = self._now_text()
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    INSERT INTO skill_execution_events(
                        event_id, invocation_id, event_type, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (event_id, invocation_id, event_type, payload_json, now),
                )
        except sqlite3.IntegrityError as exc:
            message = str(exc)
            if (
                "skill_execution_events.event_id" in message
                or "skill execution events are append-only" in message
            ):
                raise SkillStateError(f"execution event {event_id} already exists") from exc
            raise SkillStateError("could not append Skill execution event") from exc
        return SkillExecutionEventRecord(
            event_id,
            invocation_id,
            event_type,
            json.loads(payload_json),
            datetime.fromisoformat(now),
        )

    def _transition(
        self, skill_id: str, version: str, expected: str, target: str
    ) -> SkillVersionRecord:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_state(connection, skill_id, version, expected)
            self._set_state(connection, skill_id, version, target, self._now_text())
            row = self._require_version(connection, skill_id, version)
        return self._record_from_row(row)

    def _require_state(
        self, connection: sqlite3.Connection, skill_id: str, version: str, expected: str
    ) -> sqlite3.Row:
        row = self._require_version(connection, skill_id, version)
        if row["state"] != expected:
            raise SkillStateError(
                f"Skill {skill_id} version {version} is {row['state']}; expected {expected}"
            )
        return row

    @staticmethod
    def _set_state(
        connection: sqlite3.Connection,
        skill_id: str,
        version: str,
        state: str,
        now: str,
    ) -> None:
        connection.execute(
            """
            UPDATE skill_versions SET state = ?, updated_at = ?
            WHERE skill_id = ? AND version = ?
            """,
            (state, now, skill_id, version),
        )

    @staticmethod
    def _select_version(
        connection: sqlite3.Connection, skill_id: str, version: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM skill_versions WHERE skill_id = ? AND version = ?",
            (skill_id, version),
        ).fetchone()

    def _require_version(
        self, connection: sqlite3.Connection, skill_id: str, version: str
    ) -> sqlite3.Row:
        row = self._select_version(connection, skill_id, version)
        if row is None:
            raise SkillStateError(f"Skill {skill_id} version {version} was not found")
        return row

    def _require_manifest_integrity(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> tuple[SkillManifest, list[str]]:
        try:
            manifest = SkillManifest.model_validate_json(row["manifest_json"])
        except (TypeError, ValueError) as exc:
            raise SkillStateError("Skill version has an invalid persisted manifest") from exc
        if manifest.skill_id != row["skill_id"] or manifest.version != row["version"]:
            raise SkillStateError(
                "Skill version manifest identity does not match its registry keys"
            )
        permissions = [
            item["permission"]
            for item in connection.execute(
                """
                SELECT permission FROM skill_permissions
                WHERE skill_id = ? AND version = ? ORDER BY permission
                """,
                (row["skill_id"], row["version"]),
            ).fetchall()
        ]
        if permissions != sorted(manifest.permissions):
            raise SkillStateError(
                "Skill version persisted permissions do not match manifest permissions"
            )
        return manifest, permissions

    @staticmethod
    def _record_from_row(row: sqlite3.Row) -> SkillVersionRecord:
        return SkillVersionRecord(
            skill_id=row["skill_id"],
            version=row["version"],
            state=row["state"],
            manifest=SkillManifest.model_validate_json(row["manifest_json"]),
            package_digest=row["package_digest"],
            source=json.loads(row["source_json"]),
            staged_at=datetime.fromisoformat(row["staged_at"]),
        )

    @classmethod
    def _validate_page(cls, limit: int, offset: int) -> None:
        if type(limit) is not int or not 1 <= limit <= cls._MAX_PAGE_SIZE:
            raise ValueError(f"limit must be an integer from 1 to {cls._MAX_PAGE_SIZE}")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a nonnegative integer")

    @staticmethod
    def _nonempty(value: str, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be a nonempty string")
        return value

    @classmethod
    def _canonical_object(cls, value: object, field: str) -> str:
        if not isinstance(value, dict):
            raise ValueError(f"{field} must be a JSON object")
        try:
            return cls._canonical_json(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must contain only finite JSON values") from exc

    @staticmethod
    def _canonical_json(value: object) -> str:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        )

    @staticmethod
    def _now_text() -> str:
        return datetime.now(timezone.utc).isoformat()


__all__ = [
    "SkillExecutionEventRecord",
    "SkillInvocationRecord",
    "SkillStateError",
    "SkillVersionRecord",
    "SQLiteSkillRepository",
]
