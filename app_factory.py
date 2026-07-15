"""Flask application factory and default dependency assembly."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import BadRequest, HTTPException, RequestEntityTooLarge, UnsupportedMediaType

from conversation_repository import ConversationError, SQLiteConversationRepository
from customer_service import CustomerService, DeepSeekClient, DeepSeekEvidenceAnswerer, DeepSeekSkillPlanner
from knowledge.embeddings import BgeEmbeddingService
from knowledge.repository import ChromaKnowledgeRepository
from knowledge.service import KnowledgeService
from knowledge.source_loader import load_chunks
from knowledge.web_search import TavilyWebSearch
from settings import Settings
from skills_runtime.contracts import SkillDefinition, SkillExecution
from skills_runtime.orchestrator import ControlledSkillOrchestrator
from skills_runtime.registry import SkillRegistry
from skills_runtime.skills import knowledge_search, phone_compare, web_search as web_search_skill


LOGGER = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    service=None,
    conversations=None,
    knowledge_repository=None,
) -> Flask:
    dependencies = (settings, service, conversations, knowledge_repository)
    if all(dependency is None for dependency in dependencies):
        return build_default_app()
    if any(dependency is None for dependency in dependencies):
        raise TypeError(
            "create_app requires either no arguments or all dependencies: "
            "settings, service, conversations, and knowledge_repository"
        )

    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=settings.flask_secret_key or "development-only-secret",
        MAX_CONTENT_LENGTH=settings.max_request_bytes,
        JSON_AS_ASCII=False,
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
        return jsonify(service.handle(message.strip(), session_id))

    @app.post("/api/new_session")
    def new_session():
        return jsonify({"session_id": conversations.create_session()})

    @app.get("/api/sessions")
    def sessions_list():
        return jsonify({"sessions": conversations.list_sessions()})

    @app.get("/api/sessions/<uuid:session_id>")
    def session_detail(session_id):
        item = conversations.get_session(str(session_id))
        if item is None:
            return jsonify({"error": "session not found"}), 404
        return jsonify({"session": item})

    @app.delete("/api/sessions/<uuid:session_id>")
    def session_delete(session_id):
        if not conversations.delete_session(str(session_id)):
            return jsonify({"error": "session not found"}), 404
        return jsonify({"message": "会话删除成功"})

    @app.get("/api/knowledge/sources")
    def knowledge_sources():
        return jsonify({"sources": knowledge_repository.list_sources()})

    @app.get("/api/test")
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
        settings.database_path, max_message_chars=settings.max_message_chars
    )
    llm = DeepSeekClient(
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        model=settings.deepseek_model,
        timeout=settings.http_timeout,
        max_retries=settings.http_max_retries,
    )
    registry = SkillRegistry()
    registry.register(
        SkillDefinition(
            name="knowledge_search",
            version="1.0.0",
            description="搜索本地官方手机知识库",
            read_only=True,
            handler=lambda arguments: knowledge_search(arguments, knowledge=knowledge),
        )
    )
    registry.register(
        SkillDefinition(
            name="web_search",
            version="1.0.0",
            description="联网搜索最新手机资料",
            read_only=True,
            handler=lambda arguments: (
                web_search_skill(arguments, provider=web_search)
                if web_search is not None
                else SkillExecution.unavailable("web_search_disabled")
            ),
        )
    )
    registry.register(
        SkillDefinition(
            name="phone_compare",
            version="1.0.0",
            description="对比两个手机型号的公开资料",
            read_only=True,
            handler=lambda arguments: (
                phone_compare(arguments, provider=web_search)
                if web_search is not None
                else SkillExecution.unavailable("web_search_disabled")
            ),
        )
    )
    registry.freeze()
    orchestrator = ControlledSkillOrchestrator(
        planner=DeepSeekSkillPlanner(llm),
        answerer=DeepSeekEvidenceAnswerer(llm),
        registry=registry,
    )
    return create_app(
        settings,
        CustomerService(knowledge, conversations, llm, orchestrator=orchestrator),
        conversations,
        repository,
    )
