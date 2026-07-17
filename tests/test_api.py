from dataclasses import replace
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

from app_factory import build_default_app, create_app
from conversation_repository import ConversationNotFoundError, SQLiteConversationRepository
from identity.repository import SQLiteIdentityRepository
from identity.service import IdentityService
from settings import Settings


class FakeService:
    def handle(self, message, user_id, session_id=None):
        return {
            "session_id": session_id or "00000000-0000-0000-0000-000000000001",
            "response": "请检查电源。[1]",
            "query_type": "technical_support",
            "agent": "技术支持专家",
            "citations": [{"number": 1, "title": "官方支持", "url": "https://support.apple.com/x", "brand": "apple"}],
            "model_status": "ok",
        }


class FakeConversations:
    def create_session(self, owner_user_id, session_id=None):
        return session_id or "00000000-0000-0000-0000-000000000002"

    def list_sessions(self, owner_user_id):
        return [{"session_id": "00000000-0000-0000-0000-000000000001", "message_count": 1}]

    def get_session(self, owner_user_id, session_id):
        return {"session_id": session_id, "conversation_history": []}

    def delete_session(self, owner_user_id, session_id):
        return True

    def health(self):
        return {"status": "ok"}


class FakeKnowledgeRepository:
    def count(self):
        return 1

    def health(self):
        return {"status": "ok", "count": 24}

    def list_sources(self):
        return [{"title": "Apple 支持", "url": "https://support.apple.com/x", "brand": "apple"}]


def _settings(tmp_path):
    return Settings.from_env(load_file=False).with_paths_resolved(tmp_path)


def _client(tmp_path):
    settings = _settings(tmp_path)
    repository = SQLiteIdentityRepository(tmp_path / "identity.sqlite3")
    repository.create_user(
        "tester@example.com", generate_password_hash("test-password"), {"admin"}
    )
    identity = IdentityService(repository, session_hours=settings.auth_session_hours)
    app = create_app(
        settings, FakeService(), FakeConversations(), FakeKnowledgeRepository(), identity
    )
    app.config["TESTING"] = True
    client = app.test_client()
    response = client.post(
        "/api/auth/login",
        json={"email": "tester@example.com", "password": "test-password"},
    )
    client.csrf_headers = {"X-CSRF-Token": response.get_json()["csrf_token"]}
    return client


def test_health_and_index(tmp_path):
    client = _client(tmp_path)

    assert client.get("/").status_code == 200
    assert client.get("/health/live").get_json()["status"] == "ok"
    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.get_json()["components"]["knowledge"]["count"] == 24


def test_chat_returns_citations(tmp_path):
    client = _client(tmp_path)

    response = client.post(
        "/api/chat",
        json={"message": "iPhone 无法充电"},
        headers=client.csrf_headers,
    )

    assert response.status_code == 200
    assert response.get_json()["citations"][0]["url"].startswith("https://support.apple.com/")


def test_chat_validates_json_and_message(tmp_path):
    client = _client(tmp_path)

    headers = client.csrf_headers
    assert (
        client.post(
            "/api/chat", data="not-json", content_type="text/plain", headers=headers
        ).status_code
        == 415
    )
    assert (
        client.post("/api/chat", json={"message": "  "}, headers=headers).status_code
        == 400
    )
    assert (
        client.post(
            "/api/chat", json={"message": "x", "session_id": "bad"}, headers=headers
        ).status_code
        == 400
    )


def test_sessions_and_sources_routes(tmp_path):
    client = _client(tmp_path)
    session_id = "00000000-0000-0000-0000-000000000001"

    assert client.get("/api/sessions").status_code == 200
    assert client.get(f"/api/sessions/{session_id}").status_code == 200
    assert (
        client.delete(
            f"/api/sessions/{session_id}", headers=client.csrf_headers
        ).status_code
        == 200
    )
    assert client.get("/api/knowledge/sources").get_json()["sources"][0]["brand"] == "apple"


def test_create_app_without_arguments_builds_default_app(monkeypatch):
    expected = object()
    monkeypatch.setattr("app_factory.build_default_app", lambda: expected)

    assert create_app() is expected


def test_create_app_rejects_partial_dependency_injection(tmp_path):
    with pytest.raises(TypeError, match="all dependencies"):
        create_app(_settings(tmp_path))


def test_new_session_id_is_accepted_by_chat(tmp_path):
    client = _client(tmp_path)

    new_session = client.post("/api/new_session", headers=client.csrf_headers)
    assert new_session.status_code == 200
    session_id = new_session.get_json()["session_id"]

    response = client.post(
        "/api/chat",
        json={"message": "iPhone cannot charge", "session_id": session_id},
        headers=client.csrf_headers,
    )

    assert response.status_code == 200
    assert response.get_json()["session_id"] == session_id


class OwnershipAwareFakeService:
    def __init__(self, conversations):
        self.conversations = conversations

    def handle(self, message, user_id, session_id=None):
        if session_id is None:
            session_id = self.conversations.create_session(user_id)
        elif self.conversations.get_session(user_id, session_id) is None:
            raise ConversationNotFoundError("session not found")
        return {
            "session_id": session_id,
            "response": "owner-scoped response",
            "query_type": "technical_support",
            "agent": "technical support",
            "citations": [],
            "model_status": "ok",
        }


def _two_user_clients(tmp_path):
    settings = _settings(tmp_path)
    identity_repository = SQLiteIdentityRepository(settings.database_path)
    identity_repository.create_user(
        "alice@example.com", generate_password_hash("alice-password"), {"user"}
    )
    identity_repository.create_user(
        "bob@example.com", generate_password_hash("bob-password"), {"user"}
    )
    conversations = SQLiteConversationRepository(settings.database_path)
    identity = IdentityService(
        identity_repository, session_hours=settings.auth_session_hours
    )
    app = create_app(
        settings,
        OwnershipAwareFakeService(conversations),
        conversations,
        FakeKnowledgeRepository(),
        identity,
    )
    app.config["TESTING"] = True

    clients = []
    for email, password in (
        ("alice@example.com", "alice-password"),
        ("bob@example.com", "bob-password"),
    ):
        client = app.test_client()
        login_response = client.post(
            "/api/auth/login", json={"email": email, "password": password}
        )
        client.csrf_headers = {
            "X-CSRF-Token": login_response.get_json()["csrf_token"]
        }
        clients.append(client)
    return clients


def test_users_cannot_read_delete_or_message_each_others_sessions(tmp_path):
    alice, bob = _two_user_clients(tmp_path)
    session_id = alice.post(
        "/api/new_session", headers=alice.csrf_headers
    ).get_json()["session_id"]

    assert alice.get(f"/api/sessions/{session_id}").status_code == 200
    assert bob.get(f"/api/sessions/{session_id}").status_code == 404
    assert (
        bob.delete(f"/api/sessions/{session_id}", headers=bob.csrf_headers).status_code
        == 404
    )
    message = bob.post(
        "/api/chat",
        json={"message": "read Alice's conversation", "session_id": session_id},
        headers=bob.csrf_headers,
    )
    assert message.status_code == 404
    assert message.get_json() == {"error": "session not found"}
    assert alice.get(f"/api/sessions/{session_id}").status_code == 200


def test_missing_route_remains_not_found(tmp_path, caplog):
    with caplog.at_level("ERROR", logger="app_factory"):
        response = _client(tmp_path).get("/favicon.ico")

    assert response.status_code == 404
    assert response.get_json()["error"]
    assert "Unhandled request error" not in caplog.text


def _stub_default_dependencies(monkeypatch):
    monkeypatch.setattr("app_factory.BgeEmbeddingService", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("app_factory.SQLiteConversationRepository", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("app_factory.DeepSeekClient", lambda *_args, **_kwargs: object())
    monkeypatch.setattr("app_factory.CustomerService", lambda *_args, **_kwargs: object())


def test_build_default_app_uses_persistent_chroma_data_path(monkeypatch, tmp_path):
    captured = {}
    _stub_default_dependencies(monkeypatch)
    monkeypatch.setattr(
        "app_factory.ChromaKnowledgeRepository.from_persistent",
        lambda **kwargs: captured.update(kwargs) or FakeKnowledgeRepository(),
    )
    monkeypatch.setattr(
        "app_factory.ChromaKnowledgeRepository.from_http",
        lambda **_kwargs: pytest.fail("HTTP Chroma must not be used in persistent mode"),
    )

    app = build_default_app(_settings(tmp_path))

    assert app.name == "app_factory"
    assert captured["path"] == tmp_path / "data" / "chroma"


def test_build_default_app_preserves_http_chroma_mode(monkeypatch, tmp_path):
    captured = {}
    _stub_default_dependencies(monkeypatch)
    monkeypatch.setattr(
        "app_factory.ChromaKnowledgeRepository.from_http",
        lambda **kwargs: captured.update(kwargs) or FakeKnowledgeRepository(),
    )
    monkeypatch.setattr(
        "app_factory.ChromaKnowledgeRepository.from_persistent",
        lambda **_kwargs: pytest.fail("Persistent Chroma must not be used in HTTP mode"),
    )
    settings = replace(
        _settings(tmp_path),
        chroma_mode="http",
        chroma_host="chroma.internal",
        chroma_port=8123,
        chroma_ssl=True,
    )

    app = build_default_app(settings)

    assert app.name == "app_factory"
    assert captured["host"] == "chroma.internal"
    assert captured["port"] == 8123
    assert captured["ssl"] is True


def test_build_default_app_wires_enabled_tavily_search(monkeypatch, tmp_path):
    captured = {}
    repository = FakeKnowledgeRepository()
    web_search = object()
    _stub_default_dependencies(monkeypatch)
    monkeypatch.setattr(
        "app_factory.ChromaKnowledgeRepository.from_persistent",
        lambda **_kwargs: repository,
    )
    monkeypatch.setattr(
        "app_factory.TavilyWebSearch",
        lambda **kwargs: captured.update(client=kwargs) or web_search,
    )
    monkeypatch.setattr(
        "app_factory.KnowledgeService",
        lambda *_args, **kwargs: captured.update(service=kwargs) or object(),
    )
    settings = replace(
        _settings(tmp_path),
        web_search_enabled=True,
        tavily_api_key="test-secret",
        web_search_timeout=12,
        web_search_max_results=2,
    )

    build_default_app(settings)

    assert captured["client"] == {
        "api_key": "test-secret",
        "timeout": 12,
        "max_results": 2,
    }
    assert captured["service"]["web_search"] is web_search


def test_build_default_app_disallows_legacy_conversation_owner_in_production(
    monkeypatch, tmp_path
):
    captured = {}
    _stub_default_dependencies(monkeypatch)
    monkeypatch.setattr(
        "app_factory.SQLiteConversationRepository",
        lambda *_args, **kwargs: captured.update(kwargs) or object(),
    )
    monkeypatch.setattr(
        "app_factory.ChromaKnowledgeRepository.from_persistent",
        lambda **_kwargs: FakeKnowledgeRepository(),
    )
    settings = replace(
        _settings(tmp_path),
        app_env="production",
        flask_secret_key="production-signing-secret",
    )

    build_default_app(settings)

    assert captured["allow_legacy_owner"] is False
