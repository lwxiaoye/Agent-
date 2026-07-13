# Chroma Docker Knowledge Base Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver a production-style local customer-service demo that answers iPhone and Lenovo Legion questions from a cited Chroma vector knowledge base and runs through Docker Compose or directly on Windows.

**Architecture:** A Flask/Waitress application hosts the UI and an in-process LangGraph workflow. It embeds curated Chinese knowledge with `BAAI/bge-small-zh-v1.5`, stores vectors in a separate Chroma service, persists conversations in SQLite, and uses DeepSeek only to synthesize grounded answers; deterministic retrieval answers remain available when the model API is absent.

**Tech Stack:** Python 3.11, Flask, Waitress, LangGraph, ChromaDB HTTP client/server, Sentence Transformers, BGE small Chinese v1.5, SQLite, pytest, Docker Compose.

---

## File structure

- `app_factory.py`: create and configure the Flask application.
- `settings.py`: validated environment configuration with no secret logging.
- `knowledge/models.py`: typed knowledge chunks and retrieval results.
- `knowledge/source_loader.py`: validate and chunk curated JSON sources.
- `knowledge/embeddings.py`: lazy BGE document/query encoding.
- `knowledge/repository.py`: Chroma upsert, search, source listing, and health.
- `knowledge/service.py`: retrieval thresholds, citations, and fallback answers.
- `knowledge/sources/*.json`: curated Apple and Lenovo records with official URLs.
- `conversation_repository.py`: SQLite-backed session and message persistence.
- `customer_service.py`: routing and grounded answer orchestration.
- `web_app.py`: minimal production entry point importing the app factory.
- `tests/`: unit, API, integration, and Docker configuration tests.
- `Dockerfile`, `docker-compose.yml`, `.dockerignore`: two-service deployment.
- `scripts/*.ps1`: install, index, start, and verify workflows for Windows.
- `docs/LOCAL_PRODUCTION.md`, `docs/LAUNCH_CHECKLIST.md`: operation and acceptance documentation.

### Task 1: Reproducible baseline and secure settings

**Files:**
- Create: `settings.py`
- Create: `tests/test_settings.py`
- Modify: `.gitignore`
- Replace: `env_example.txt` with `.env.example`
- Modify: `requirements.txt`

- [ ] **Step 1: Write failing settings tests** that instantiate `Settings.from_env()` with a temporary environment and assert defaults for `DEEPSEEK_BASE_URL`, `DEEPSEEK_MODEL`, Chroma host/port, SQLite path, request limits, and that `repr(settings)` redacts the API key.
- [ ] **Step 2: Run `python -m pytest tests/test_settings.py -v`** and confirm failure because `settings.py` does not exist.
- [ ] **Step 3: Implement a frozen `Settings` dataclass** with strict integer/boolean parsing, `validate()` checks for production secrets, and redacted `__repr__`; map existing `OPENAI_*` names for backward compatibility.
- [ ] **Step 4: Add `.env`, `data/`, `chroma_data/`, logs, model cache, and coverage outputs to `.gitignore`; create a secret-free `.env.example`.**
- [ ] **Step 5: Replace unused database dependencies** with pinned compatible ranges for Flask, Waitress, LangGraph, ChromaDB, sentence-transformers, requests, python-dotenv, pytest, and pytest-cov.
- [ ] **Step 6: Run the settings tests and `python -m pip check`; expect all tests to pass and no broken requirements.**
- [ ] **Step 7: Commit with `git commit -m "build: add secure reproducible configuration"`.**

### Task 2: Knowledge source schema and chunking

**Files:**
- Create: `knowledge/__init__.py`
- Create: `knowledge/models.py`
- Create: `knowledge/source_loader.py`
- Create: `tests/knowledge/test_source_loader.py`

- [ ] **Step 1: Write failing tests** for required fields, official-domain allow-listing, stable SHA-256 chunk IDs, 400–700 character target chunks, overlap, and preservation of brand/product/topic/source metadata.
- [ ] **Step 2: Run `python -m pytest tests/knowledge/test_source_loader.py -v`; expect import failure.**
- [ ] **Step 3: Implement immutable `KnowledgeRecord` and `KnowledgeChunk` dataclasses** plus JSON parsing with explicit `KnowledgeSourceError` messages.
- [ ] **Step 4: Implement paragraph-aware chunking** that never drops text, uses deterministic IDs, and accepts short self-contained records without padding.
- [ ] **Step 5: Run loader tests; expect all cases to pass.**
- [ ] **Step 6: Commit with `git commit -m "feat: add validated knowledge source loader"`.**

### Task 3: Curated official iPhone and Legion knowledge

**Files:**
- Create: `knowledge/sources/apple_iphone_zh_cn.json`
- Create: `knowledge/sources/lenovo_legion_zh_cn.json`
- Create: `knowledge/sources/manifest.json`
- Create: `tests/knowledge/test_knowledge_sources.py`

- [ ] **Step 1: Write a failing corpus test** requiring at least 12 Apple and 12 Lenovo records, all URLs on official domains, all records marked `zh-CN`, no duplicate IDs, and coverage for setup, battery, network, updates/drivers, recovery, warranty, repair, and pre-service backup.
- [ ] **Step 2: Run `python -m pytest tests/knowledge/test_knowledge_sources.py -v`; expect missing-source failure.**
- [ ] **Step 3: Add concise Chinese factual summaries** from Apple Support/Legal and Lenovo Support pages, recording title, URL, retrieval date `2026-07-13`, jurisdiction, topic, keywords, and a disclaimer for model-specific or changing terms.
- [ ] **Step 4: Add a manifest** listing source file hashes, record counts, official domains, and corpus version.
- [ ] **Step 5: Run corpus tests and inspect the generated coverage table; expect every required topic for each brand.**
- [ ] **Step 6: Commit with `git commit -m "data: add cited iPhone and Legion knowledge"`.**

### Task 4: BGE embeddings and Chroma repository

**Files:**
- Create: `knowledge/embeddings.py`
- Create: `knowledge/repository.py`
- Create: `tests/knowledge/test_embeddings.py`
- Create: `tests/knowledge/test_repository.py`

- [ ] **Step 1: Write failing embedding tests** using a tiny fake encoder to verify lazy initialization, document encoding without query instruction, query encoding with the configured Chinese instruction, normalization, dimension checks, and batching.
- [ ] **Step 2: Write failing repository tests** using a fake Chroma collection to verify deterministic upsert, deletion of stale IDs, metadata filters, top-k querying, distances converted to scores, source listing, and health status.
- [ ] **Step 3: Run both test files; expect missing implementation failures.**
- [ ] **Step 4: Implement `BgeEmbeddingService`** around `SentenceTransformer.encode(..., normalize_embeddings=True)` with CPU default, configurable batch size, and model revision.
- [ ] **Step 5: Implement `ChromaKnowledgeRepository`** with `HttpClient`, a cosine collection, explicit caller-supplied embeddings, stable metadata, retryable connection errors, and idempotent rebuild.
- [ ] **Step 6: Run both test files; expect all cases to pass without downloading the real model.**
- [ ] **Step 7: Commit with `git commit -m "feat: add BGE Chroma vector repository"`.**

### Task 5: Retrieval policy, citations, and deterministic fallback

**Files:**
- Create: `knowledge/service.py`
- Create: `tests/knowledge/test_service.py`

- [ ] **Step 1: Write failing tests** proving brand detection, metadata-filtered retrieval, duplicate-source collapse, minimum-score refusal, cited fallback formatting, and escalation to the correct Apple or Lenovo official support URL.
- [ ] **Step 2: Run `python -m pytest tests/knowledge/test_service.py -v`; expect import failure.**
- [ ] **Step 3: Implement `KnowledgeService.search()` and `build_context()`** with explicit score thresholds and a maximum context budget.
- [ ] **Step 4: Implement deterministic fallback answers** that quote no source verbatim, attach numbered source links, label Demo degradation, and never invent prices or warranty status.
- [ ] **Step 5: Run service tests; expect all cases to pass.**
- [ ] **Step 6: Commit with `git commit -m "feat: add grounded retrieval policy"`.**

### Task 6: Persistent conversations

**Files:**
- Create: `conversation_repository.py`
- Create: `tests/test_conversation_repository.py`
- Modify: `session_manager.py`

- [ ] **Step 1: Write failing SQLite tests** for schema creation, UUID session creation, ordered message insertion, restart persistence, last-user preview, session deletion, input length rejection, and foreign-key cleanup.
- [ ] **Step 2: Run `python -m pytest tests/test_conversation_repository.py -v`; expect import failure.**
- [ ] **Step 3: Implement `SQLiteConversationRepository`** using per-operation connections, WAL mode, foreign keys, parameterized SQL, UTC timestamps, and bounded lock retries.
- [ ] **Step 4: Adapt the existing session-manager interface** to delegate persistent operations without retaining process-global conversation state.
- [ ] **Step 5: Run persistence tests twice against a temporary file; expect both runs to pass.**
- [ ] **Step 6: Commit with `git commit -m "feat: persist conversations in SQLite"`.**

### Task 7: Grounded LangGraph customer-service workflow

**Files:**
- Create: `customer_service.py`
- Create: `tests/test_customer_service.py`
- Modify: `tools/query_tools.py`
- Modify: `multi_agents/base_agent.py`
- Modify: `multi_agents/product_agent.py`
- Modify: `multi_agents/tech_agent.py`
- Modify: `multi_agents/billing_agent.py`
- Modify: `multi_agents/complaint_agent.py`
- Modify: `multi_agents/general_agent.py`
- Deprecate: `multi_agent_customer_service.py`

- [ ] **Step 1: Write failing workflow tests** for iPhone routing, Legion routing, out-of-scope refusal, source-bound prompt construction, DeepSeek timeout fallback, empty-answer fallback, and conversation persistence.
- [ ] **Step 2: Run `python -m pytest tests/test_customer_service.py -v`; expect missing workflow failure.**
- [ ] **Step 3: Implement a typed LangGraph state** containing query, session, route, retrieved chunks, citations, answer, model status, and errors.
- [ ] **Step 4: Implement nodes for classification, retrieval, grounded generation, fallback, and persistence** with dependency injection so tests use fakes instead of network calls.
- [ ] **Step 5: Update agent prompts** to answer only from supplied context, distinguish Apple from Lenovo, cite source numbers, and escalate unsupported questions.
- [ ] **Step 6: Run workflow tests; expect all cases to pass.**
- [ ] **Step 7: Commit with `git commit -m "feat: ground LangGraph workflow in knowledge"`.**

### Task 8: Production Flask API and UI

**Files:**
- Create: `app_factory.py`
- Create: `tests/test_api.py`
- Modify: `web_app.py`
- Modify: `templates/index.html`
- Deprecate: `chat_web_service.py`

- [ ] **Step 1: Write failing Flask client tests** for `/`, `/health/live`, `/health/ready`, `/api/chat`, `/api/sessions`, session detail/deletion, `/api/knowledge/sources`, malformed JSON, oversized/empty messages, and sanitized 500 errors.
- [ ] **Step 2: Run `python -m pytest tests/test_api.py -v`; expect missing factory failure.**
- [ ] **Step 3: Implement `create_app(settings, service, conversations)`** with request-size limits, UUID validation, structured JSON errors, correlation IDs, and no debug mode.
- [ ] **Step 4: Replace remote LangGraph HTTP calls** with injected in-process workflow calls and return citations plus model/degradation status.
- [ ] **Step 5: Update the UI** to render citation links safely with DOM text nodes, display service status, preserve session controls, and avoid `innerHTML` for untrusted answer content.
- [ ] **Step 6: Make `web_app.py` a small Waitress entry point** binding configured host and port.
- [ ] **Step 7: Run API tests; expect all cases to pass.**
- [ ] **Step 8: Commit with `git commit -m "feat: add production Flask application"`.**

### Task 9: Docker dual-service deployment

**Files:**
- Create: `Dockerfile`
- Create: `docker-compose.yml`
- Create: `.dockerignore`
- Create: `docker/entrypoint.sh`
- Create: `tests/test_deployment_config.py`

- [ ] **Step 1: Write failing deployment tests** that parse Compose and assert exactly `app` and `chroma` services, no embedded secrets, non-root App user, health checks, restart policies, private service networking, named persistent volumes, and App dependency on healthy Chroma.
- [ ] **Step 2: Run `python -m pytest tests/test_deployment_config.py -v`; expect missing files.**
- [ ] **Step 3: Add a multi-stage Python 3.11 image** that installs locked dependencies, pre-downloads the pinned BGE model, copies only application files, and runs as an unprivileged user.
- [ ] **Step 4: Add Compose configuration** for App and official Chroma image, environment-file injection, health checks, named volumes, localhost-only published App port, and no published Chroma port by default.
- [ ] **Step 5: Add an entrypoint** that waits on Chroma readiness, performs idempotent knowledge indexing, then execs Waitress.
- [ ] **Step 6: Run deployment tests and `docker compose config`; expect a valid secret-free resolved configuration.**
- [ ] **Step 7: Commit with `git commit -m "deploy: add App and Chroma Compose stack"`.**

### Task 10: Operations, model verification, and complete acceptance

**Files:**
- Create: `scripts/install.ps1`
- Create: `scripts/index_knowledge.ps1`
- Create: `scripts/start_local.ps1`
- Create: `scripts/verify.ps1`
- Create: `scripts/smoke_test.py`
- Create: `docs/LOCAL_PRODUCTION.md`
- Create: `docs/LAUNCH_CHECKLIST.md`
- Modify: `README.md`

- [ ] **Step 1: Add script tests or dry-run assertions** for correct virtual-environment interpreter use, non-interactive execution, exit-code propagation, and no secret output.
- [ ] **Step 2: Implement Windows scripts** for dependency installation, local Chroma indexing, Waitress startup, and full verification.
- [ ] **Step 3: Implement an HTTP smoke test** that checks readiness, asks one iPhone question and one Legion question, verifies citations, restarts through documented commands, and checks persisted sessions.
- [ ] **Step 4: Write the runbook and launch checklist** with exact local and Docker commands, resource expectations, backup/restore, knowledge refresh, log locations, key rotation, and troubleshooting.
- [ ] **Step 5: Verify the configured DeepSeek model** via `/models` and one minimal grounded completion without printing the key or full provider response.
- [ ] **Step 6: Run `python -m compileall`, the full pytest suite with coverage, `pip check`, secret scan, `docker compose config`, Docker image build, dual-service health checks, knowledge count check, HTTP smoke test, and persistence restart test.**
- [ ] **Step 7: Record exact results in `docs/LAUNCH_CHECKLIST.md`, run `git diff --check`, and inspect `git status --short`.**
- [ ] **Step 8: Commit with `git commit -m "docs: add production operations and acceptance"`.**
