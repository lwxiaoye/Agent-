# Controlled Skill Chat MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (- [ ]) syntax for tracking.

**Goal:** Deliver a Chinese customer-service chat that safely converses, uses at most one allowlisted local or web Skill per turn, and returns cited evidence.

**Architecture:** Add a standalone skills_runtime package for strict decisions, a frozen Skill registry, bounded read-only Skills, and deterministic orchestration. Adapt CustomerService and /api/chat without changing their request or session compatibility.

**Tech Stack:** Python 3.11+, Flask, Pydantic 2, requests, Tavily, Chroma, pytest.

---

## File Map

- skills_runtime/contracts.py: frozen decision, definition, evidence, and execution types.
- skills_runtime/registry.py: immutable name/version lookup.
- skills_runtime/skills.py: local search, web search, and phone comparison handlers.
- skills_runtime/orchestrator.py: one planner, one Skill, one final-answer budget.
- customer_service.py, app_factory.py, settings.py: compatibility integration.
- knowledge/web_search.py: bounded and trust-labelled web evidence.
- tests/skills_runtime/: unit tests for contracts, Skills, and orchestration.

### Task 1: Strict Contracts and Registry

**Files:**
- Create: skills_runtime/__init__.py
- Create: skills_runtime/contracts.py
- Create: skills_runtime/registry.py
- Create: tests/skills_runtime/test_contracts.py
- Create: tests/skills_runtime/test_registry.py

- [ ] **Step 1: Write failing strict-validation tests**

    def test_call_skill_rejects_extra_fields_and_non_object_arguments():
        with pytest.raises(ValidationError):
            SkillDecision.model_validate({
                "action": "call_skill", "skill_name": "web_search",
                "skill_version": "1.0.0", "arguments": [], "extra": "x",
            })

Add exact tests that answer cannot carry a Skill name, evidence rejects http URLs, title/content limits are enforced, and result collections cannot be mutated.

- [ ] **Step 2: Run the test to confirm RED**

Run: python -m pytest tests/skills_runtime/test_contracts.py -q

Expected: import failure because skills_runtime is absent.

- [ ] **Step 3: Implement frozen exact models**

    class SkillDecision(BaseModel):
        model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
        action: Literal["answer", "call_skill"]
        answer: str | None = None
        skill_name: str | None = None
        skill_version: str | None = None
        arguments: dict[str, JsonValue] | None = None

Use validators to require a bounded answer only for answer, and exact name/version/object arguments only for call_skill. Add frozen SkillDefinition, SkillEvidence, and SkillExecution; allow only read_only=True, HTTPS evidence URLs, official|web|local trust, and statuses ok|unavailable|invalid.

- [ ] **Step 4: Write and implement registry tests**

    def test_frozen_registry_rejects_late_or_unknown_executable_skills():
        registry = SkillRegistry()
        registry.register(web_definition)
        registry.freeze()
        with pytest.raises(RuntimeError):
            registry.register(local_definition)
        with pytest.raises(KeyError):
            registry.get_executable("shell", version="1.0.0")

Implement duplicate exact-version rejection, read-only snapshots, semantic-version lookup, and executable lookup that accepts only registered callable read-only definitions.

- [ ] **Step 5: Verify and commit**

Run: python -m pytest tests/skills_runtime/test_contracts.py tests/skills_runtime/test_registry.py -q

Expected: PASS.

    git add skills_runtime tests/skills_runtime/test_contracts.py tests/skills_runtime/test_registry.py
    git commit -m "feat: add strict skill contracts and registry"

### Task 2: Bounded Read-Only Search Skills

**Files:**
- Create: skills_runtime/skills.py
- Modify: knowledge/web_search.py
- Create: tests/skills_runtime/test_skills.py
- Modify: tests/knowledge/test_web_search.py

- [ ] **Step 1: Write failing handler tests**

    def test_phone_compare_returns_provider_evidence_for_both_models():
        result = phone_compare(
            {"left_model": "Xiaomi 15", "right_model": "Huawei Pura 70"},
            search=FakeSearch(),
        )
        assert result.status == "ok"
        assert {item.title.split(" · ")[0] for item in result.evidence} == {
            "Xiaomi 15", "Huawei Pura 70"}

Also test source URL de-duplication, no more than three results, rejection of HTTP/credential URLs, timeout becoming unavailable, and knowledge_search returning stored citations.

- [ ] **Step 2: Run the tests to confirm RED**

Run: python -m pytest tests/skills_runtime/test_skills.py tests/knowledge/test_web_search.py -q

Expected: import failure for skills_runtime.skills.

- [ ] **Step 3: Implement web and local handlers**

    def web_search(arguments: WebSearchArguments, *, provider) -> SkillExecution:
        try:
            results = provider.search(arguments.query, brand=None)
        except Exception:
            return SkillExecution.unavailable("search_unavailable")
        return SkillExecution.ok(_bounded_evidence(results))

Extend Tavily handling to allow generic phone queries when brand detection fails. Retain HTTPS and credential checks, three-result and 4,000-character caps, and trust label official only for official brand domains; label all other results web. Never fetch result URLs or index transient snippets.

- [ ] **Step 4: Implement comparison**

Validate exactly two distinct model strings of 1–120 characters. Query the injected provider for each name within this single handler call, prefix each returned title with the model name, and return only provider evidence. Do not synthesize specifications.

- [ ] **Step 5: Verify and commit**

Run: python -m pytest tests/skills_runtime/test_skills.py tests/knowledge/test_web_search.py -q

Expected: PASS.

    git add skills_runtime/skills.py knowledge/web_search.py tests/skills_runtime/test_skills.py tests/knowledge/test_web_search.py
    git commit -m "feat: add bounded local and web search skills"

### Task 3: One-Skill-Per-Turn Orchestrator

**Files:**
- Create: skills_runtime/orchestrator.py
- Create: tests/skills_runtime/test_orchestrator.py

- [ ] **Step 1: Write failing flow tests**

    def test_one_registered_skill_then_cited_answer():
        result = orchestrator.handle(message="小米 15 最新参数", history=())
        assert result.skill_used.name == "web_search"
        assert planner.calls == 1 and web_skill.calls == 1 and answerer.calls == 1
        assert result.citations[0].url.startswith("https://")

Cover direct greetings with zero Skill calls; unknown or write-risk Skill with zero handler calls; invalid strict JSON; prompt injection in evidence with no second Skill; final-model failure with deterministic cited summary; and planner failure with a stable reply.

- [ ] **Step 2: Run the tests to confirm RED**

Run: python -m pytest tests/skills_runtime/test_orchestrator.py -q

Expected: import failure for skills_runtime.orchestrator.

- [ ] **Step 3: Implement protocols and bounded workflow**

    class Planner(Protocol):
        def decide(self, *, message: str, history: tuple[ChatMessage, ...],
                   catalogue: tuple[SkillDefinition, ...]) -> SkillDecision: ...

    class Answerer(Protocol):
        def answer(self, *, message: str, history: tuple[ChatMessage, ...],
                   evidence: tuple[SkillEvidence, ...]) -> str: ...

ControlledSkillOrchestrator.handle validates the planner decision before lookup, executes at most one handler, and sends final models quoted evidence only. Per-turn counters must enforce planner <= 1, Skill <= 1, and answerer <= 1 without retries. Citations can originate only from validated SkillEvidence.

- [ ] **Step 4: Verify and commit**

Run: python -m pytest tests/skills_runtime/test_orchestrator.py -q

Expected: PASS.

    git add skills_runtime/orchestrator.py tests/skills_runtime/test_orchestrator.py
    git commit -m "feat: orchestrate one safe skill per chat turn"

### Task 4: Existing Chat and UI Integration

**Files:**
- Modify: customer_service.py
- Modify: app_factory.py
- Modify: conversation_repository.py
- Modify: settings.py
- Modify: knowledge/service.py
- Modify: templates/index.html
- Modify: tests/test_customer_service.py
- Modify: tests/test_api.py
- Modify: tests/test_settings.py
- Create: tests/test_skill_chat_frontend_contract.py

- [ ] **Step 1: Write failing API and history tests**

    def test_chat_keeps_legacy_fields_and_reports_skill_metadata(client):
        body = client.post("/api/chat", json={"message": "查最新手机参数"}).get_json()
        assert {"session_id", "response", "citations", "model_status", "skill_used"} <= body.keys()
        assert body["skill_used"] == {
            "name": "web_search", "version": "1.0.0", "status": "ok"}

Test bounded same-session history, existing Tavily-key validation, readable UTF-8 Chinese in active fallback output, and frontend markers for Skill name and citation trust without raw diagnostics.

- [ ] **Step 2: Run to confirm RED**

Run: python -m pytest tests/test_customer_service.py tests/test_api.py tests/test_settings.py tests/test_skill_chat_frontend_contract.py -q

Expected: failures because integration fields and bounded history are absent.

- [ ] **Step 3: Wire concrete adapters and safe display**

Add a strict JSON DeepSeek planner adapter and bounded final-answer adapter. Add positive MAX_CHAT_HISTORY_MESSAGES and MAX_SKILL_EVIDENCE_CHARS settings. Build/freeze the three default Skill definitions once in build_default_app, inject the orchestrator, and retain existing API fields. Render Skill and trust labels with textContent, never model/search text through innerHTML.

- [ ] **Step 4: Repair active Chinese text**

Replace mojibake only in active chat imports: customer_service.py, knowledge/service.py, knowledge/web_search.py, and active Flask responses. Add tests that Chinese messages survive JSON serialization.

- [ ] **Step 5: Verify and commit**

Run: python -m pytest tests/test_customer_service.py tests/test_api.py tests/test_settings.py tests/test_skill_chat_frontend_contract.py -q

Expected: PASS.

    git add customer_service.py app_factory.py conversation_repository.py settings.py knowledge/service.py knowledge/web_search.py templates/index.html tests
    git commit -m "feat: expose controlled skills in customer chat"

### Task 5: Documentation and Full Verification

**Files:**
- Modify: .env.example
- Modify: README.md
- Modify: scripts/smoke_test.py
- Create: tests/test_skill_chat_smoke.py

- [ ] **Step 1: Write a failing deterministic smoke test**

    def test_smoke_covers_direct_web_and_follow_up(app):
        assert app.post("/api/chat", json={"message": "你好"}).get_json()["skill_used"] is None
        result = app.post("/api/chat", json={"message": "最新手机参数"}).get_json()
        assert result["skill_used"]["name"] == "web_search"

Use fakes; no test may require API keys or the public internet.

- [ ] **Step 2: Run to confirm RED**

Run: python -m pytest tests/test_skill_chat_smoke.py -q

Expected: failing integration until controlled Skills are wired.

- [ ] **Step 3: Document and add smoke coverage**

Document DEEPSEEK_API_KEY, WEB_SEARCH_ENABLED, and TAVILY_API_KEY, and state that only three bundled read-only Skills execute. Extend smoke coverage for health, direct answer, cited Skill turn, and session follow-up without logging credentials or raw provider payloads.

- [ ] **Step 4: Run final verification and commit**

Run:

    python -m compileall -q .
    python -m pytest -q
    python scripts/smoke_test.py

Expected: all commands exit 0.

    git add .env.example README.md scripts/smoke_test.py tests/test_skill_chat_smoke.py
    git commit -m "docs: verify controlled skill chat MVP"

## Final Acceptance

1. Greeting: no Skill execution.
2. Current phone query: exactly one web_search with HTTPS citations.
3. Two-phone comparison: exactly one phone_compare with evidence for both names.
4. Same-session follow-up: bounded prior context is included.
5. Disabled Tavily: stable search-unavailable response without an exception.
6. All Task 5 verification commands pass.

