"""Flask application factory and default dependency assembly."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request
from werkzeug.exceptions import BadRequest, HTTPException, RequestEntityTooLarge, UnsupportedMediaType

from conversation_repository import (
    ConversationError,
    ConversationNotFoundError,
    SQLiteConversationRepository,
)
from customer_service import CustomerService, DeepSeekClient
from identity.http import register_identity_http, require_auth, require_csrf
from identity.repository import SQLiteIdentityRepository
from identity.service import IdentityService
from knowledge.embeddings import BgeEmbeddingService
from knowledge.repository import ChromaKnowledgeRepository
from knowledge.service import KnowledgeService
from knowledge.source_loader import load_chunks
from knowledge.web_search import TavilyWebSearch
from settings import Settings


LOGGER = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    service=None,
    conversations=None,
    knowledge_repository=None,
    identity_service=None,
) -> Flask:
    dependencies = (settings, service, conversations, knowledge_repository, identity_service)
    if all(dependency is None for dependency in dependencies):
        return build_default_app()
    if any(dependency is None for dependency in dependencies):
        raise TypeError(
            "create_app requires either no arguments or all dependencies: "
            "settings, service, conversations, knowledge_repository, and identity_service"
        )

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=settings.flask_secret_key or "development-only-secret",
        MAX_CONTENT_LENGTH=settings.max_request_bytes,
        JSON_AS_ASCII=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=settings.app_env == "production",
    )
    register_identity_http(
        app, identity_service, secure_cookie=settings.app_env == "production"
    )

    @app.after_request
    def add_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.get("/")
    def index():
        return render_template("index.html", conversation_history=[])

    @app.get("/health/live")
    @app.get("/api/health")
    def live():
        return jsonify({"status": "ok"})

    @app.get("/health/ready")
    def ready():
        components = {
            "knowledge": knowledge_repository.health(),
            "conversations": conversations.health(),
        }
        ok = all(component.get("status") == "ok" for component in components.values())
        return jsonify({"status": "ok" if ok else "error", "components": components}), 200 if ok else 503

    @app.post("/api/chat")
    @require_auth
    @require_csrf
    def chat():
        if not request.is_json:
            raise UnsupportedMediaType("Content-Type must be application/json")
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise BadRequest("JSON body must be an object")
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            return jsonify({"error": "message must be a non-empty string"}), 400
        if len(message.strip()) > settings.max_message_chars:
            return jsonify({"error": "message is too long"}), 400
        session_id = payload.get("session_id")
        if session_id is not None:
            try:
                uuid.UUID(str(session_id))
            except ValueError:
                return jsonify({"error": "session_id must be a UUID"}), 400
        return jsonify(
            service.handle(message.strip(), g.current_user.user_id, session_id)
        )

    @app.post("/api/new_session")
    @require_auth
    @require_csrf
    def new_session():
        return jsonify(
            {"session_id": conversations.create_session(g.current_user.user_id)}
        )

    @app.get("/api/sessions")
    @require_auth
    def sessions_list():
        return jsonify(
            {"sessions": conversations.list_sessions(g.current_user.user_id)}
        )

    @app.get("/api/sessions/<uuid:session_id>")
    @require_auth
    def session_detail(session_id):
        item = conversations.get_session(g.current_user.user_id, str(session_id))
        if item is None:
            return jsonify({"error": "session not found"}), 404
        return jsonify({"session": item})

    @app.delete("/api/sessions/<uuid:session_id>")
    @require_auth
    @require_csrf
    def session_delete(session_id):
        if not conversations.delete_session(g.current_user.user_id, str(session_id)):
            return jsonify({"error": "session not found"}), 404
        return jsonify({"message": "会话删除成功"})

    @app.get("/api/knowledge/sources")
    @require_auth
    def knowledge_sources():
        return jsonify({"sources": knowledge_repository.list_sources()})

    @app.get("/api/test")
    @require_auth
    def compatibility_test():
        health = knowledge_repository.health()
        return jsonify({"health_check": 200, "knowledge": health})

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_error):
        return jsonify({"error": "request body is too large"}), 413

    @app.errorhandler(UnsupportedMediaType)
    def unsupported(error):
        return jsonify({"error": error.description}), 415

    @app.errorhandler(BadRequest)
    def bad_request(error):
        return jsonify({"error": error.description}), 400

    @app.errorhandler(ConversationNotFoundError)
    def conversation_not_found(_error):
        return jsonify({"error": "session not found"}), 404

    @app.errorhandler(ConversationError)
    def conversation_error(error):
        return jsonify({"error": str(error)}), 400

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify({"error": error.description}), error.code

    @app.errorhandler(Exception)
    def internal_error(error):
        LOGGER.exception("Unhandled request error: %s", type(error).__name__)
        return jsonify({"error": "internal server error"}), 500

    return app


def build_default_app(settings: Settings | None = None, *, rebuild_knowledge: bool = False) -> Flask:
    root = Path(__file__).resolve().parent
    settings = (settings or Settings.from_env()).with_paths_resolved(root).validate()
    embeddings = BgeEmbeddingService(
        settings.embedding_model,
        revision=settings.embedding_revision,
        batch_size=settings.embedding_batch_size,
    )
    if settings.chroma_mode == "persistent":
        repository = ChromaKnowledgeRepository.from_persistent(
            path=settings.app_data_dir / "chroma",
            embeddings=embeddings,
            collection_name=settings.chroma_collection,
        )
    else:
        repository = ChromaKnowledgeRepository.from_http(
            host=settings.chroma_host,
            port=settings.chroma_port,
            ssl=settings.chroma_ssl,
            embeddings=embeddings,
            collection_name=settings.chroma_collection,
        )
    if rebuild_knowledge or repository.count() == 0:
        source_dir = root / "knowledge" / "sources"
        repository.rebuild(
            load_chunks(
                [source_dir / "apple_iphone_zh_cn.json", source_dir / "lenovo_legion_zh_cn.json"]
            )
        )
    web_search = None
    if settings.web_search_enabled:
        web_search = TavilyWebSearch(
            api_key=settings.tavily_api_key,
            timeout=settings.web_search_timeout,
            max_results=settings.web_search_max_results,
        )
    knowledge = KnowledgeService(
        repository,
        top_k=settings.retrieval_top_k,
        min_score=settings.retrieval_min_score,
        web_search=web_search,
    )
    conversations = SQLiteConversationRepository(
        settings.database_path,
        max_message_chars=settings.max_message_chars,
        allow_legacy_owner=settings.app_env != "production",
    )
    identity_repository = SQLiteIdentityRepository(settings.database_path)
    identity_service = IdentityService(
        identity_repository, session_hours=settings.auth_session_hours
    )
    if settings.bootstrap_admin_email and settings.bootstrap_admin_password:
        identity_service.bootstrap_admin(
            settings.bootstrap_admin_email, settings.bootstrap_admin_password
        )
    llm = DeepSeekClient(
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        model=settings.deepseek_model,
        timeout=settings.http_timeout,
        max_retries=settings.http_max_retries,
    )
    return create_app(
        settings,
        CustomerService(knowledge, conversations, llm),
        conversations,
        repository,
        identity_service,
    )
