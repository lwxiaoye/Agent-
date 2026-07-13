from pathlib import Path

import pytest

from conversation_repository import ConversationError, SQLiteConversationRepository


def test_session_messages_persist_across_repository_instances(tmp_path):
    db = tmp_path / "conversations.sqlite3"
    first = SQLiteConversationRepository(db, max_message_chars=100)
    session_id = first.create_session()
    first.add_message(session_id, "user", "电池不能充电")
    first.add_message(session_id, "assistant", "请检查电源连接")

    second = SQLiteConversationRepository(db, max_message_chars=100)
    session = second.get_session(session_id)

    assert [item["role"] for item in session["conversation_history"]] == ["user", "assistant"]
    assert session["conversation_history"][0]["content"] == "电池不能充电"


def test_list_sessions_contains_last_user_preview(tmp_path):
    repo = SQLiteConversationRepository(tmp_path / "db.sqlite3", max_message_chars=100)
    session_id = repo.create_session()
    repo.add_message(session_id, "user", "我的拯救者无法开机")
    repo.add_message(session_id, "assistant", "先检查电源")

    sessions = repo.list_sessions()

    assert sessions[0]["session_id"] == session_id
    assert sessions[0]["last_user_question"] == "我的拯救者无法开机"
    assert sessions[0]["message_count"] == 2


def test_delete_session_cascades_messages(tmp_path):
    repo = SQLiteConversationRepository(tmp_path / "db.sqlite3", max_message_chars=100)
    session_id = repo.create_session()
    repo.add_message(session_id, "user", "问题")

    assert repo.delete_session(session_id) is True
    assert repo.get_session(session_id) is None
    assert repo.delete_session(session_id) is False


def test_rejects_invalid_role_and_oversized_content(tmp_path):
    repo = SQLiteConversationRepository(tmp_path / "db.sqlite3", max_message_chars=5)
    session_id = repo.create_session()

    with pytest.raises(ConversationError, match="role"):
        repo.add_message(session_id, "system", "hello")
    with pytest.raises(ConversationError, match="maximum"):
        repo.add_message(session_id, "user", "123456")
