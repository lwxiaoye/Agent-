import hashlib
import sqlite3
import uuid
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from identity.models import AuthenticatedUser
from identity.repository import IdentityError, SQLiteIdentityRepository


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

    user = repo.create_user("owner@example.com", "password-hash", {"user"})
    repo.create_session(user.user_id, "strong-raw-session-token-1234", 12)

    assert repo.resolve_session("strong-raw-session-token-1234") == user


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
    raw_token = "strong-raw-session-token-1234"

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
        repo.create_session("missing-user", "strong-raw-session-token-1234", ttl_hours=12)

    user = repo.create_user("owner@example.com", "password-hash", roles={"user"})
    with pytest.raises(IdentityError, match="token"):
        repo.create_session(user.user_id, "short", ttl_hours=12)


@pytest.mark.parametrize("ttl_hours", [0, -1])
def test_session_rejects_nonpositive_ttl(tmp_path, ttl_hours):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    user = repo.create_user("owner@example.com", "password-hash", roles={"user"})

    with pytest.raises(IdentityError, match="ttl_hours"):
        repo.create_session(user.user_id, "strong-raw-session-token-1234", ttl_hours=ttl_hours)


def test_resolve_session_rejects_expired_revoked_and_unknown_tokens(tmp_path):
    database = tmp_path / "app.sqlite3"
    repo = SQLiteIdentityRepository(database)
    user = repo.create_user("owner@example.com", "password-hash", roles={"user"})
    expired_token = "expired-session-token-1234"
    revoked_token = "revoked-session-token-1234"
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
    assert repo.resolve_session("unknown-session-token-1234") is None


def test_revoke_session_is_idempotent(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")

    repo.revoke_session("unknown-session-token-1234")
    repo.revoke_session("unknown-session-token-1234")


def test_initialization_preserves_existing_tables(tmp_path):
    database = tmp_path / "app.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE existing_data (value TEXT NOT NULL)")
        connection.execute("INSERT INTO existing_data VALUES ('keep-me')")

    SQLiteIdentityRepository(database)

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT value FROM existing_data").fetchone() == ("keep-me",)
