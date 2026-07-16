import hashlib
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from identity.models import AuthenticatedUser
from identity.repository import (
    IdentityError,
    SQLiteIdentityRepository,
    generate_session_token,
)


def test_authenticated_user_is_frozen_and_checks_roles():
    user = AuthenticatedUser("user-id", "owner@example.com", frozenset({"user"}))

    assert user.has_role("user") is True
    assert user.has_role("admin") is False
    with pytest.raises(FrozenInstanceError):
        user.email = "changed@example.com"


def test_create_user_normalizes_email_assigns_uuid_and_roles(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")

    user = repo.create_user("  Owner@Example.COM ", "password-hash", roles={"admin"})

    uuid.UUID(user.user_id)
    assert user.email == "owner@example.com"
    assert user.roles == frozenset({"user", "admin"})
    record = repo.get_user_by_email(" OWNER@example.com ")
    assert record == {
        "user_id": user.user_id,
        "email": "owner@example.com",
        "password_hash": "password-hash",
        "roles": frozenset({"user", "admin"}),
    }


def test_public_creation_methods_accept_positional_contract_arguments(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    raw_token = generate_session_token()

    user = repo.create_user("owner@example.com", "password-hash", {"user"})
    repo.create_session(user.user_id, raw_token, 12)

    assert repo.resolve_session(raw_token) == user


@pytest.mark.parametrize("email", ["", "   ", "not-an-email", "missing@", "@missing.test"])
def test_create_user_rejects_malformed_email(tmp_path, email):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")

    with pytest.raises(IdentityError, match="email"):
        repo.create_user(email, "password-hash", roles={"user"})


def test_create_user_rejects_duplicate_normalized_email(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    repo.create_user("owner@example.com", "password-hash", roles={"user"})

    with pytest.raises(IdentityError, match="email"):
        repo.create_user(" OWNER@EXAMPLE.COM ", "different-hash", roles={"user"})


@pytest.mark.parametrize("roles", [set(), {"operator"}, {"user", "operator"}])
def test_create_user_rejects_empty_or_unknown_roles(tmp_path, roles):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")

    with pytest.raises(IdentityError, match="roles"):
        repo.create_user("owner@example.com", "password-hash", roles=roles)


def test_create_user_rejects_empty_password_hash(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")

    with pytest.raises(IdentityError, match="password_hash"):
        repo.create_user("owner@example.com", "", roles={"user"})


def test_session_hashes_token_and_persists_across_repository_instances(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteIdentityRepository(database)
    user = repo.create_user("owner@example.com", "password-hash", roles={"admin"})
    raw_token = generate_session_token()

    repo.create_session(user.user_id, raw_token, ttl_hours=12)

    with sqlite3.connect(database) as connection:
        row = connection.execute("SELECT token_hash FROM auth_sessions").fetchone()
    assert row == (hashlib.sha256(raw_token.encode("utf-8")).hexdigest(),)
    assert raw_token not in database.read_bytes().decode("latin1")

    loaded = SQLiteIdentityRepository(database).resolve_session(raw_token)
    assert loaded == user


def test_session_rejects_unknown_user_and_weak_token(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")

    with pytest.raises(IdentityError, match="user"):
        repo.create_session("missing-user", generate_session_token(), ttl_hours=12)

    user = repo.create_user("owner@example.com", "password-hash", roles={"user"})
    with pytest.raises(IdentityError, match="token"):
        repo.create_session(user.user_id, "short", ttl_hours=12)


@pytest.mark.parametrize(
    "ttl_hours",
    [True, False, 1.0, float("nan"), float("inf"), "12", None, 0, -1, 721],
)
def test_session_rejects_invalid_ttl(tmp_path, ttl_hours):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    user = repo.create_user("owner@example.com", "password-hash", roles={"user"})

    with pytest.raises(IdentityError, match="ttl_hours"):
        repo.create_session(user.user_id, generate_session_token(), ttl_hours=ttl_hours)


def test_resolve_session_rejects_expired_revoked_and_unknown_tokens(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteIdentityRepository(database)
    user = repo.create_user("owner@example.com", "password-hash", roles={"user"})
    expired_token = generate_session_token()
    revoked_token = generate_session_token()
    repo.create_session(user.user_id, expired_token, ttl_hours=12)
    repo.create_session(user.user_id, revoked_token, ttl_hours=12)

    expired_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE auth_sessions SET expires_at = ? WHERE token_hash = ?",
            (expired_at, hashlib.sha256(expired_token.encode("utf-8")).hexdigest()),
        )
    repo.revoke_session(revoked_token)

    assert repo.resolve_session(expired_token) is None
    assert repo.resolve_session(revoked_token) is None
    assert repo.resolve_session(generate_session_token()) is None


def test_revoke_session_is_idempotent(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    raw_token = generate_session_token()

    repo.revoke_session(raw_token)
    repo.revoke_session(raw_token)


def test_initialization_preserves_existing_tables(tmp_path):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE existing_data (value TEXT NOT NULL)")
        connection.execute("INSERT INTO existing_data VALUES ('keep-me')")

    SQLiteIdentityRepository(database)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT value FROM existing_data").fetchone() == ("keep-me",)


def test_generated_session_tokens_are_distinct_and_format_valid(tmp_path):
    first = generate_session_token()
    second = generate_session_token()

    assert first != second
    assert len(first) >= 32
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    user = repo.create_user("owner@example.com", "password-hash", {"user"})
    repo.create_session(user.user_id, first, 12)
    assert repo.resolve_session(first) == user


@pytest.mark.parametrize("raw_token", ["", "   ", "short", "a" * 15])
def test_session_rejects_obviously_invalid_token_format(tmp_path, raw_token):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    user = repo.create_user("owner@example.com", "password-hash", {"user"})

    with pytest.raises(IdentityError, match="token"):
        repo.create_session(user.user_id, raw_token, 12)


def test_concurrent_repository_construction_is_lock_safe(tmp_path):
    database = tmp_path / "app.sqlite3"

    def construct_repeatedly():
        for _ in range(100):
            SQLiteIdentityRepository(database)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(construct_repeatedly) for _ in range(2)]
        for future in futures:
            future.result()

    renamed = tmp_path / "initialized.sqlite3"
    database.rename(renamed)
    renamed.unlink()


def test_successful_repository_operations_release_database_file_immediately(tmp_path):
    database = tmp_path / "app.sqlite3"
    repository = SQLiteIdentityRepository(database)
    user = repository.create_user("owner@example.com", "password-hash", {"user"})
    token = generate_session_token()
    repository.create_session(user.user_id, token, 12)

    assert repository.resolve_session(token) == user

    renamed = tmp_path / "released.sqlite3"
    database.rename(renamed)
    renamed.unlink()


def test_failed_initialization_releases_database_file_while_error_is_retained(tmp_path):
    database = tmp_path / "app.sqlite3"
    connection = sqlite3.connect(database)
    try:
        with connection:
            connection.execute("CREATE TABLE users (user_id TEXT PRIMARY KEY)")
    finally:
        connection.close()

    with pytest.raises(IdentityError, match="users") as captured:
        SQLiteIdentityRepository(database)

    assert captured.value.__traceback__ is not None
    renamed = tmp_path / "rejected.sqlite3"
    database.rename(renamed)
    renamed.unlink()


def test_connection_setup_error_releases_database_file_immediately(
    tmp_path, monkeypatch
):
    database = tmp_path / "app.sqlite3"
    original_connect = sqlite3.connect

    class FailingPragmaConnection(sqlite3.Connection):
        def execute(self, statement, parameters=(), /):
            if statement == "PRAGMA busy_timeout = 5000":
                raise sqlite3.OperationalError("injected pragma failure")
            return super().execute(statement, parameters)

    def connect_with_failing_pragma(*args, **kwargs):
        kwargs["factory"] = FailingPragmaConnection
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(
        "identity.repository.sqlite3.connect", connect_with_failing_pragma
    )

    with pytest.raises(IdentityError, match="could not initialize") as captured:
        SQLiteIdentityRepository(database)

    assert captured.value.__cause__ is not None
    renamed = tmp_path / "pragma-failed.sqlite3"
    database.rename(renamed)
    renamed.unlink()


@pytest.mark.parametrize(
    ("table_name", "definition"),
    [
        ("users", "user_id TEXT PRIMARY KEY"),
        ("roles", "unexpected TEXT"),
        ("user_roles", "user_id TEXT NOT NULL"),
        ("auth_sessions", "token_hash TEXT PRIMARY KEY"),
        ("identity_schema_migrations", "version INTEGER PRIMARY KEY"),
    ],
)
def test_initialization_rejects_incompatible_owned_table(tmp_path, table_name, definition):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(f"CREATE TABLE {table_name} ({definition})")

    with pytest.raises(IdentityError, match=table_name):
        SQLiteIdentityRepository(database)


def test_initialization_records_identity_schema_version(tmp_path):
    database = tmp_path / "app.sqlite3"

    SQLiteIdentityRepository(database)

    with sqlite3.connect(database) as connection:
        versions = connection.execute(
            "SELECT version FROM identity_schema_migrations ORDER BY version"
        ).fetchall()
    assert versions == [(1,), (2,)]


def test_initialization_migrates_v1_auth_sessions_without_plaintext_csrf(tmp_path):
    database = tmp_path / "app.sqlite3"
    repository = SQLiteIdentityRepository(database)
    user = repository.create_user("owner@example.com", "password-hash", {"user"})
    raw_token = generate_session_token()
    repository.create_session(user.user_id, raw_token, 12)
    with sqlite3.connect(database) as connection:
        connection.execute("ALTER TABLE auth_sessions RENAME TO auth_sessions_v1")
        connection.execute(
            """
            CREATE TABLE auth_sessions (
                token_hash TEXT PRIMARY KEY NOT NULL,
                user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            )
            """
        )
        connection.execute(
            """
            INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at, revoked_at)
            SELECT token_hash, user_id, created_at, expires_at, revoked_at
            FROM auth_sessions_v1
            """
        )
        connection.execute("DROP TABLE auth_sessions_v1")
        connection.execute(
            "DELETE FROM identity_schema_migrations WHERE version = 2"
        )

    migrated = SQLiteIdentityRepository(database)

    assert migrated.resolve_session(raw_token) == user
    assert migrated.get_session_csrf_hash(raw_token) is None
    with sqlite3.connect(database) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(auth_sessions)")
        }
    assert "csrf_hash" in columns


def test_unexpected_user_integrity_error_has_safe_generic_message(tmp_path):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE users (
                user_id TEXT PRIMARY KEY NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL CHECK (password_hash != 'rejected-hash'),
                created_at TEXT NOT NULL
            )
            """
        )
    repo = SQLiteIdentityRepository(database)

    with pytest.raises(IdentityError, match="could not create user") as error:
        repo.create_user("owner@example.com", "rejected-hash", {"user"})

    assert isinstance(error.value.__cause__, sqlite3.IntegrityError)


@pytest.mark.parametrize(
    ("table_name", "definition"),
    [
        (
            "users",
            """
            user_id TEXT,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
            """,
        ),
        (
            "users",
            """
            user_id TEXT PRIMARY KEY NOT NULL,
            email TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
            """,
        ),
        ("roles", "role TEXT PRIMARY KEY NOT NULL"),
        (
            "user_roles",
            "user_id TEXT NOT NULL, role TEXT NOT NULL",
        ),
        (
            "user_roles",
            "user_id TEXT NOT NULL, role TEXT NOT NULL, PRIMARY KEY (user_id, role)",
        ),
        (
            "auth_sessions",
            """
            token_hash TEXT NOT NULL,
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT
            """,
        ),
        (
            "auth_sessions",
            """
            token_hash TEXT PRIMARY KEY NOT NULL,
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT
            """,
        ),
        (
            "users",
            """
            user_id TEXT PRIMARY KEY NOT NULL,
            email INTEGER NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
            """,
        ),
        (
            "auth_sessions",
            """
            token_hash TEXT PRIMARY KEY NOT NULL,
            user_id TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT,
            FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            """,
        ),
    ],
)
def test_initialization_rejects_owned_tables_with_missing_constraints(
    tmp_path, table_name, definition
):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(f"CREATE TABLE {table_name} ({definition})")

    with pytest.raises(IdentityError, match=table_name):
        SQLiteIdentityRepository(database)

    with sqlite3.connect(database) as connection:
        migration_table = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'identity_schema_migrations'
            """
        ).fetchone()
    assert migration_table is None


def test_initialization_rejects_partial_unique_email_index(tmp_path):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE users (
                user_id TEXT PRIMARY KEY NOT NULL,
                email TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX partial_users_email
            ON users(email) WHERE email LIKE '%@example.com'
            """
        )

    with pytest.raises(IdentityError, match="users"):
        SQLiteIdentityRepository(database)


def test_initialization_rejects_nonnullable_revoked_at(tmp_path):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE auth_sessions (
                token_hash TEXT PRIMARY KEY NOT NULL,
                user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT NOT NULL
            )
            """
        )

    with pytest.raises(IdentityError, match="auth_sessions"):
        SQLiteIdentityRepository(database)


@pytest.mark.parametrize(
    ("table_name", "definition"),
    [
        (
            "users",
            """
            user_id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
            """,
        ),
        (
            "roles",
            "role TEXT PRIMARY KEY CHECK (role IN ('user', 'admin'))",
        ),
        (
            "auth_sessions",
            """
            token_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT
            """,
        ),
    ],
)
def test_initialization_rejects_nullable_text_primary_keys(
    tmp_path, table_name, definition
):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(f"CREATE TABLE {table_name} ({definition})")

    with pytest.raises(IdentityError, match=table_name):
        SQLiteIdentityRepository(database)


@pytest.mark.parametrize("table_name", ["users", "roles", "auth_sessions"])
def test_initialized_schema_rejects_null_identity_keys(tmp_path, table_name):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteIdentityRepository(database)
    user = repo.create_user("owner@example.com", "password-hash", {"user"})
    statements = {
        "users": (
            """
            INSERT INTO users(user_id, email, password_hash, created_at)
            VALUES (NULL, 'other@example.com', 'hash', 'now')
            """,
            (),
        ),
        "roles": ("INSERT INTO roles(role) VALUES (NULL)", ()),
        "auth_sessions": (
            """
            INSERT INTO auth_sessions(token_hash, user_id, created_at, expires_at)
            VALUES (NULL, ?, 'now', 'later')
            """,
            (user.user_id,),
        ),
    }

    statement, parameters = statements[table_name]
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(statement, parameters)
