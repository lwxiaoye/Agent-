from pathlib import Path

import pytest

from app_factory import create_app
from settings import Settings


class FakeService:
    def handle(self, message, session_id=None):
        return {
            "session_id": session_id or "00000000-0000-0000-0000-000000000001",
            "response": "请检查电源。[1]",
            "query_type": "technical_support",
            "agent": "技术支持专家",
            "citations": [{"number": 1, "title": "官方支持", "url": "https://support.apple.com/x", "brand": "apple"}],
            "model_status": "ok",
        }


class FakeConversations:
    def list_sessions(self):
        return [{"session_id": "00000000-0000-0000-0000-000000000001", "message_count": 1}]

    def get_session(self, session_id):
        return {"session_id": session_id, "conversation_history": []}

    def delete_session(self, session_id):
        return True

    def health(self):
        return {"status": "ok"}


class FakeKnowledgeRepository:
    def health(self):
        return {"status": "ok", "count": 24}

    def list_sources(self):
        return [{"title": "Apple 支持", "url": "https://support.apple.com/x", "brand": "apple"}]


def _settings(tmp_path):
    return Settings.from_env(load_file=False).with_paths_resolved(tmp_path)


def _client(tmp_path):
    app = create_app(_settings(tmp_path), FakeService(), FakeConversations(), FakeKnowledgeRepository())
    app.config["TESTING"] = True
    return app.test_client()


def test_health_and_index(tmp_path):
    client = _client(tmp_path)

    assert client.get("/").status_code == 200
    assert client.get("/health/live").get_json()["status"] == "ok"
    ready = client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.get_json()["components"]["knowledge"]["count"] == 24


def test_chat_returns_citations(tmp_path):
    client = _client(tmp_path)

    response = client.post("/api/chat", json={"message": "iPhone 无法充电"})

    assert response.status_code == 200
    assert response.get_json()["citations"][0]["url"].startswith("https://support.apple.com/")


def test_chat_validates_json_and_message(tmp_path):
    client = _client(tmp_path)

    assert client.post("/api/chat", data="not-json", content_type="text/plain").status_code == 415
    assert client.post("/api/chat", json={"message": "  "}).status_code == 400
    assert client.post("/api/chat", json={"message": "x", "session_id": "bad"}).status_code == 400


def test_sessions_and_sources_routes(tmp_path):
    client = _client(tmp_path)
    session_id = "00000000-0000-0000-0000-000000000001"

    assert client.get("/api/sessions").status_code == 200
    assert client.get(f"/api/sessions/{session_id}").status_code == 200
    assert client.delete(f"/api/sessions/{session_id}").status_code == 200
    assert client.get("/api/knowledge/sources").get_json()["sources"][0]["brand"] == "apple"


def test_create_app_without_arguments_builds_default_app(monkeypatch):
    expected = object()
    monkeypatch.setattr("app_factory.build_default_app", lambda: expected)

    assert create_app() is expected


def test_create_app_rejects_partial_dependency_injection(tmp_path):
    with pytest.raises(TypeError, match="all dependencies"):
        create_app(_settings(tmp_path))
