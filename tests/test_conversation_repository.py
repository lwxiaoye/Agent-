import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from conversation_repository import (
    LEGACY_OWNER_USER_ID,
    ConversationError,
    ConversationNotFoundError,
    SQLiteConversationRepository,
)
from identity.repository import SQLiteIdentityRepository


ALICE = "alice"
BOB = "bob"


def test_session_messages_persist_across_repository_instances(tmp_path):
    db = tmp_path / "conversations.sqlite3"
    first = SQLiteConversationRepository(db, max_message_chars=100)
    session_id = first.create_session(ALICE)
    first.add_message(ALICE, session_id, "user", "battery cannot charge")
    first.add_message(ALICE, session_id, "assistant", "check the power connection")

    second = SQLiteConversationRepository(db, max_message_chars=100)
    session = second.get_session(ALICE, session_id)

    assert [item["role"] for item in session["conversation_history"]] == [
        "user",
        "assistant",
    ]
    assert session["conversation_history"][0]["content"] == "battery cannot charge"


def test_list_sessions_contains_only_the_owners_sessions(tmp_path):
    repo = SQLiteConversationRepository(tmp_path / "db.sqlite3", max_message_chars=100)
    alice_session = repo.create_session(ALICE)
    repo.add_message(ALICE, alice_session, "user", "My laptop will not start")
    repo.add_message(ALICE, alice_session, "assistant", "Check the power supply")
    repo.create_session(BOB)

    sessions = repo.list_sessions(ALICE)

    assert [row["session_id"] for row in sessions] == [alice_session]
    assert sessions[0]["last_user_question"] == "My laptop will not start"
    assert sessions[0]["message_count"] == 2


def test_get_delete_and_add_message_hide_another_owners_session(tmp_path):
    repo = SQLiteConversationRepository(tmp_path / "db.sqlite3", max_message_chars=100)
    session_id = repo.create_session(ALICE)
    repo.add_message(ALICE, session_id, "user", "private")

    assert repo.get_session(BOB, session_id) is None
    assert repo.delete_session(BOB, session_id) is False
    with pytest.raises(ConversationNotFoundError, match="session not found"):
        repo.add_message(BOB, session_id, "user", "intrusion")
    assert repo.get_session(ALICE, session_id) is not None


def test_create_requires_a_known_user_when_identity_tables_share_the_database(tmp_path):
    database = tmp_path / "db.sqlite3"
    identities = SQLiteIdentityRepository(database)
    alice = identities.create_user("alice@example.com", "hash", {"user"})
    repo = SQLiteConversationRepository(database)

    session_id = repo.create_session(alice.user_id)

    assert repo.get_session(alice.user_id, session_id) is not None
    with pytest.raises(ConversationError, match="known user"):
        repo.create_session("missing-user")


def test_delete_session_cascades_messages_for_owner(tmp_path):
    repo = SQLiteConversationRepository(tmp_path / "db.sqlite3", max_message_chars=100)
    session_id = repo.create_session(ALICE)
    repo.add_message(ALICE, session_id, "user", "question")

    assert repo.delete_session(ALICE, session_id) is True
    assert repo.get_session(ALICE, session_id) is None
    assert repo.delete_session(ALICE, session_id) is False


def test_rejects_invalid_owner_role_and_oversized_content(tmp_path):
    repo = SQLiteConversationRepository(tmp_path / "db.sqlite3", max_message_chars=5)
    with pytest.raises(ConversationError, match="owner_user_id"):
        repo.create_session("  ")
    with pytest.raises(ConversationError, match="reserved"):
        repo.create_session(LEGACY_OWNER_USER_ID)
    session_id = repo.create_session(ALICE)

    with pytest.raises(ConversationError, match="role"):
        repo.add_message(ALICE, session_id, "system", "hello")
    with pytest.raises(ConversationError, match="maximum"):
        repo.add_message(ALICE, session_id, "user", "123456")


def test_existing_local_sessions_migrate_once_to_the_legacy_owner(tmp_path):
    database = tmp_path / "db.sqlite3"
    session_id = "00000000-0000-0000-0000-000000000001"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE messages (
                message_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?)",
            (session_id, "2026-07-16T00:00:00+00:00", "2026-07-16T00:00:00+00:00"),
        )

    first = SQLiteConversationRepository(database)
    second = SQLiteConversationRepository(database)

    assert first.get_session(LEGACY_OWNER_USER_ID, session_id) is not None
    assert second.list_sessions(LEGACY_OWNER_USER_ID)[0]["session_id"] == session_id
    with sqlite3.connect(database) as connection:
        versions = connection.execute(
            "SELECT version FROM conversation_schema_migrations ORDER BY version"
        ).fetchall()
    assert versions == [(1,)]


def test_production_mode_rejects_migrated_legacy_owner_data(tmp_path):
    database = tmp_path / "db.sqlite3"
    session_id = "00000000-0000-0000-0000-000000000001"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO sessions VALUES (?, ?, ?)",
            (session_id, "2026-07-16T00:00:00+00:00", "2026-07-16T00:00:00+00:00"),
        )
    SQLiteConversationRepository(database)

    with pytest.raises(ConversationError, match="legacy conversation owner"):
        SQLiteConversationRepository(database, allow_legacy_owner=False)


def test_concurrent_initialization_migrates_legacy_schema_safely(tmp_path):
    database = tmp_path / "db.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

    def initialize(_index):
        return SQLiteConversationRepository(database).health()["status"]

    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(initialize, range(12)))

    assert results == ["ok"] * 12
    with sqlite3.connect(database) as connection:
        columns = {
            row[1]: row for row in connection.execute("PRAGMA table_info(sessions)")
        }
    assert columns["owner_user_id"][3] == 1
