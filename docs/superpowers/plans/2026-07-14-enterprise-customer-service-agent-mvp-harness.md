# Harness-Controlled Enterprise Customer Service Agent MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build an enterprise consumer-electronics support Agent that safely completes diagnosis, warranty lookup, user-approved repair-ticket creation, result verification, and human handoff under deterministic Harness control.

**Architecture:** Keep Flask, the existing knowledge service, Chroma, and the current deployment entry point. Add a strict Harness runtime around a finite Case state machine, Pydantic decision envelopes, a four-state policy engine, versioned tools, connector adapters, approvals, idempotent execution, verification, audit events, and a model adapter that can only propose one allowed action per turn. Store operational Case state in PostgreSQL and keep the current SQLite conversation API temporarily as a compatibility surface until the new Case UI is complete.

**Tech Stack:** Python 3.11/3.12, Flask 3, Pydantic 2, LangGraph, PostgreSQL 16, psycopg 3, Chroma, DeepSeek OpenAI-compatible API, pytest, vanilla HTML/CSS/JavaScript, Server-Sent Events.

---

## File and Module Map

### New Harness modules

- `harness/envelopes.py`: Pydantic input/output contracts shared by model, policy, tools, API, and tests.
- `harness/state_machine.py`: finite Case states and the only legal transitions.
- `harness/policy.py`: deterministic `passthrough / allow / ask / deny` decisions.
- `harness/store.py`: repository protocol plus in-memory implementation used by unit tests.
- `harness/postgres_store.py`: PostgreSQL repository and append-only event persistence.
- `harness/context.py`: constructs minimal authorized model context from Case and evidence.
- `harness/decision_gateway.py`: validates model proposals against state, evidence, tools, and budgets.
- `harness/approvals.py`: binds approvals to Case version, tool, argument digest, and expiry.
- `harness/executor.py`: reconstructs protected arguments and performs controlled tool execution.
- `harness/verifier.py`: verifies write outcomes with independent read tools.
- `harness/handoff.py`: creates structured human-handoff summaries.
- `harness/runtime.py`: owns one deterministic Case turn.
- `harness/service.py`: application-facing facade used by Flask routes.

### New model, tool, and connector modules

- `models/adapter.py`: `ModelAdapter` protocol and deterministic fake implementation.
- `models/deepseek_adapter.py`: strict JSON `DecisionEnvelope` adapter for the configured model.
- `tools/contracts.py`: tool metadata, risk, schemas, and execution result types.
- `tools/registry.py`: immutable lookup of allowed tool versions.
- `tools/support_tools.py`: knowledge, device, warranty, repair, and handoff tool definitions.
- `connectors/base.py`: vendor-neutral connector protocols.
- `connectors/mock/support.py`: deterministic devices, warranties, and tickets for local/demo use.
- `connectors/vendor/support.py`: HTTP adapter skeleton configured from environment variables.

### New UI, database, evaluation, and migration assets

- `templates/case.html`: customer self-service Case experience.
- `templates/operator.html`: enterprise Case queue and Harness timeline.
- `static/case.js`, `static/operator.js`, `static/agent.css`: split UI behavior and shared styles.
- `migrations/001_harness.sql`: PostgreSQL tables, constraints, and indexes.
- `evaluations/schema.py`, `evaluations/scorer.py`, `evaluations/runner.py`: fixed-case evaluation system.
- `evaluations/cases/mvp_v1.json`: committed 100-case benchmark.
- `scripts/build_mvp_eval_fixture.py`: deterministic fixture builder whose output is reviewed and committed.

### Existing files to modify

- `settings.py`: PostgreSQL, connector, Harness, SSE, and model-decision settings.
- `app_factory.py`: assemble Harness dependencies and expose Case/operator routes.
- `requirements.txt`: add psycopg pooling support.
- `.env.example`: add non-secret database and connector settings.
- `docker-compose.yml`: add PostgreSQL, health checks, and the app database URL.
- `Dockerfile`: preserve non-root execution while supporting the new dependency.
- `templates/index.html`: redirect the primary product entry to the Case experience while keeping legacy session links during migration.
- `tests/test_api.py`, `tests/test_settings.py`, `tests/test_deployment_config.py`: update dependency and deployment contracts.
- `docs/LOCAL_PRODUCTION.md`, `docs/LAUNCH_CHECKLIST.md`: document migrations, rollback, connector modes, and acceptance gates.

---

### Task 1: Define Decision Envelopes and the Finite Case State Machine

**Files:**
- Create: `harness/__init__.py`
- Create: `harness/envelopes.py`
- Create: `harness/state_machine.py`
- Test: `tests/harness/test_envelopes.py`
- Test: `tests/harness/test_state_machine.py`

- [ ] **Step 1: Write failing envelope tests**

```python
from pydantic import ValidationError
import pytest

from harness.envelopes import DecisionEnvelope, DecisionKind


def test_tool_proposal_accepts_one_allowed_candidate():
    decision = DecisionEnvelope.model_validate({
        "decision": "propose_tool",
        "tool_name": "get_warranty_status",
        "arguments": {"serial_number": "SN-1001"},
        "evidence_ids": ["device-1001"],
        "confidence": 0.91,
        "user_message": "正在查询设备保修状态。",
    })
    assert decision.decision is DecisionKind.PROPOSE_TOOL
    assert decision.tool_name == "get_warranty_status"


@pytest.mark.parametrize("field", ["tenant_id", "customer_id", "phone", "idempotency_key"])
def test_model_cannot_supply_protected_arguments(field):
    with pytest.raises(ValidationError, match="protected argument"):
        DecisionEnvelope.model_validate({
            "decision": "propose_tool",
            "tool_name": "create_repair_ticket",
            "arguments": {field: "forged"},
            "evidence_ids": ["warranty-1"],
            "confidence": 0.9,
            "user_message": "准备创建维修工单。",
        })
```

- [ ] **Step 2: Run the envelope tests and confirm the expected failure**

Run: `python -m pytest tests/harness/test_envelopes.py -v`

Expected: collection fails with `ModuleNotFoundError: No module named 'harness'`.

- [ ] **Step 3: Implement the complete envelope contract**

Create `harness/envelopes.py` with `DecisionKind`, `DecisionEnvelope`, `ContextEnvelope`, `EvidenceRef`, and `TurnResult`. Use a `model_validator(mode="after")` to require `tool_name` only for `propose_tool`, reject it for other decisions, reject the protected argument names tested above, constrain `confidence` to `[0, 1]`, and require at least one evidence ID for `answer_with_evidence` and `propose_tool`.

```python
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


PROTECTED_ARGUMENTS = frozenset({
    "tenant_id", "customer_id", "phone", "email", "permissions",
    "credential", "api_key", "idempotency_key",
})


class DecisionKind(StrEnum):
    ASK_CLARIFICATION = "ask_clarification"
    PROPOSE_TOOL = "propose_tool"
    ANSWER_WITH_EVIDENCE = "answer_with_evidence"
    ESCALATE = "escalate"


class EvidenceRef(BaseModel):
    evidence_id: str
    title: str
    content: str
    source_url: str | None = None


class ContextEnvelope(BaseModel):
    case_id: str
    state: str
    customer_message: str
    allowed_decisions: tuple[DecisionKind, ...]
    allowed_tools: tuple[str, ...]
    known_fields: dict[str, Any] = Field(default_factory=dict)
    evidence: tuple[EvidenceRef, ...] = ()


class DecisionEnvelope(BaseModel):
    decision: DecisionKind
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    user_message: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def enforce_shape(self):
        if PROTECTED_ARGUMENTS.intersection(self.arguments):
            raise ValueError("protected argument supplied by model")
        if self.decision is DecisionKind.PROPOSE_TOOL and not self.tool_name:
            raise ValueError("tool_name is required for propose_tool")
        if self.decision is not DecisionKind.PROPOSE_TOOL and self.tool_name is not None:
            raise ValueError("tool_name is only allowed for propose_tool")
        if self.decision in {DecisionKind.PROPOSE_TOOL, DecisionKind.ANSWER_WITH_EVIDENCE} and not self.evidence_ids:
            raise ValueError("evidence_ids are required")
        return self


class TurnResult(BaseModel):
    case_id: str
    state: str
    message: str
    approval_id: str | None = None
    citations: list[dict[str, str]] = Field(default_factory=list)
```

- [ ] **Step 4: Write the state-machine tests**

```python
import pytest

from harness.state_machine import CaseState, CaseStateMachine, InvalidTransition


def test_repair_flow_has_explicit_transitions():
    machine = CaseStateMachine()
    path = [
        CaseState.NEW,
        CaseState.COLLECTING_CONTEXT,
        CaseState.DIAGNOSING,
        CaseState.WARRANTY_LOOKUP,
        CaseState.REPAIR_PROPOSED,
        CaseState.AWAITING_APPROVAL,
        CaseState.REPAIR_SUBMITTING,
        CaseState.REPAIR_CREATED,
        CaseState.RESOLVED,
    ]
    for current, target in zip(path, path[1:]):
        assert machine.transition(current, target) is target


def test_model_cannot_skip_approval():
    with pytest.raises(InvalidTransition):
        CaseStateMachine().transition(CaseState.REPAIR_PROPOSED, CaseState.REPAIR_SUBMITTING)
```

Implement `CaseState`, the explicit adjacency map, `InvalidTransition`, and `CaseStateMachine.transition`. Run `python -m pytest tests/harness/test_envelopes.py tests/harness/test_state_machine.py -v`; expected: all tests pass.

- [ ] **Step 5: Commit the domain contracts**

```bash
git add harness tests/harness/test_envelopes.py tests/harness/test_state_machine.py
git commit -m "feat: define harness decision and case contracts"
```

---

### Task 2: Add Tool Contracts, Registry, and Four-State Policy

**Files:**
- Create: `tools/contracts.py`
- Create: `tools/registry.py`
- Create: `harness/policy.py`
- Test: `tests/harness/test_policy.py`
- Test: `tests/tools/test_registry.py`

- [ ] **Step 1: Write failing policy and registry tests**

```python
import pytest

from harness.policy import PolicyDecision, PolicyEngine
from harness.state_machine import CaseState
from tools.contracts import RiskLevel, ToolDefinition
from tools.registry import ToolRegistry


def test_create_ticket_is_always_ask():
    policy = PolicyEngine()
    result = policy.decide(
        state=CaseState.REPAIR_PROPOSED,
        tool=ToolDefinition.metadata_only("create_repair_ticket", RiskLevel.WRITE),
        identity_verified=True,
    )
    assert result is PolicyDecision.ASK


def test_registry_rejects_duplicate_tool_versions():
    registry = ToolRegistry()
    tool = ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)
    registry.register(tool)
    with pytest.raises(ValueError, match="already registered"):
        registry.register(tool)
```

- [ ] **Step 2: Run tests to verify failure**

Run: `python -m pytest tests/harness/test_policy.py tests/tools/test_registry.py -v`

Expected: imports fail because the modules do not exist.

- [ ] **Step 3: Implement tool types and immutable registry**

Define `RiskLevel` as `PASSTHROUGH`, `READ`, `WRITE`, and `FORBIDDEN`. Define `ToolDefinition` with name, version, input model, output model, allowed states, timeout seconds, one retry for reads, zero blind retries for writes, and a callable handler. `ToolRegistry.freeze()` must prevent later registration and `get(name)` must reject missing tools instead of returning `None`.

- [ ] **Step 4: Implement the deterministic policy table and run tests**

```python
class PolicyDecision(StrEnum):
    PASSTHROUGH = "passthrough"
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class PolicyEngine:
    def decide(self, *, state: CaseState, tool: ToolDefinition, identity_verified: bool) -> PolicyDecision:
        if tool.risk is RiskLevel.FORBIDDEN:
            return PolicyDecision.DENY
        if state not in tool.allowed_states:
            return PolicyDecision.DENY
        if tool.risk is RiskLevel.PASSTHROUGH:
            return PolicyDecision.PASSTHROUGH
        if not identity_verified:
            return PolicyDecision.DENY
        if tool.risk is RiskLevel.READ:
            return PolicyDecision.ALLOW
        return PolicyDecision.ASK
```

Run: `python -m pytest tests/harness/test_policy.py tests/tools/test_registry.py -v`

Expected: all tests pass, including `create_repair_ticket -> ask`, forbidden tools -> deny, and unverified identity -> deny.

- [ ] **Step 5: Commit policy and tool contracts**

```bash
git add harness/policy.py tools/contracts.py tools/registry.py tests/harness/test_policy.py tests/tools/test_registry.py
git commit -m "feat: enforce tool policy and registry contracts"
```

---

### Task 3: Implement the Case Repository Protocol and PostgreSQL Schema

**Files:**
- Create: `harness/store.py`
- Create: `harness/postgres_store.py`
- Create: `migrations/001_harness.sql`
- Modify: `requirements.txt`
- Modify: `settings.py`
- Modify: `.env.example`
- Test: `tests/harness/test_store.py`
- Test: `tests/test_settings.py`

- [ ] **Step 1: Write failing repository-contract tests against an in-memory store**

```python
from harness.state_machine import CaseState
from harness.store import InMemoryCaseStore, VersionConflict


def test_events_are_append_only_and_advance_version():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    updated = store.append_event(
        case.case_id,
        expected_version=0,
        event_type="customer_message",
        payload={"message": "iPhone 无法充电"},
    )
    assert updated.version == 1
    assert store.list_events(case.case_id)[0].event_type == "customer_message"


def test_stale_case_version_is_rejected():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    store.append_event(case.case_id, expected_version=0, event_type="first", payload={})
    with pytest.raises(VersionConflict):
        store.append_event(case.case_id, expected_version=0, event_type="stale", payload={})
```

- [ ] **Step 2: Run the store test and confirm failure**

Run: `python -m pytest tests/harness/test_store.py -v`

Expected: import fails for `harness.store`.

- [ ] **Step 3: Implement repository dataclasses, protocol, and in-memory store**

Use immutable `CaseRecord`, `CaseEvent`, `ToolRunRecord`, `ApprovalRecord`, and `AuditEntry` dataclasses. All write methods require `expected_version`; only `append_event` may advance Case version. Store events in insertion order and return defensive copies.

- [ ] **Step 4: Add PostgreSQL settings and migration**

Add `DATABASE_URL` with default `postgresql://agent:agent@127.0.0.1:5432/agent`, connection pool minimum/maximum settings, and validation that production URLs use PostgreSQL. Add `psycopg[binary,pool]>=3.2,<4` to `requirements.txt`.

The SQL migration must create `cases`, `case_events`, `messages`, `model_runs`, `tool_runs`, `approvals`, `audit_entries`, and `handoffs`; add a unique index on non-null `tool_runs.idempotency_key`; add indexes on Case state and event sequence; and use foreign keys with no cascade deletion for audit-bearing rows.

- [ ] **Step 5: Implement `PostgresCaseStore`, run tests, and commit**

Implement parameterized SQL only. `append_event` must perform `UPDATE cases SET version = version + 1 ... WHERE case_id = %s AND version = %s RETURNING version` inside a transaction and raise `VersionConflict` when no row returns. Run:

```bash
python -m pytest tests/harness/test_store.py tests/test_settings.py -v
```

Expected: all tests pass.

Commit:

```bash
git add harness/store.py harness/postgres_store.py migrations/001_harness.sql requirements.txt settings.py .env.example tests/harness/test_store.py tests/test_settings.py
git commit -m "feat: persist harness cases and audit events"
```

---

### Task 4: Add Model Adapter, Minimal Context, and Decision Gateway

**Files:**
- Create: `models/__init__.py`
- Create: `models/adapter.py`
- Create: `models/deepseek_adapter.py`
- Create: `harness/context.py`
- Create: `harness/decision_gateway.py`
- Test: `tests/models/test_adapter.py`
- Test: `tests/harness/test_context.py`
- Test: `tests/harness/test_decision_gateway.py`

- [ ] **Step 1: Write failing tests for protected context and fake-model output**

```python
from harness.context import ContextAssembler
from harness.envelopes import ContextEnvelope, DecisionKind
from models.adapter import FakeModelAdapter


def test_context_excludes_credentials_and_full_customer_record():
    context = ContextAssembler().assemble(
        case_id="case-1",
        state="DIAGNOSING",
        customer_message="无法充电",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
        authorized_fields={"device_model": "iPhone 15"},
        evidence=(),
    )
    dumped = context.model_dump_json()
    assert "api_key" not in dumped
    assert "phone" not in dumped


def test_fake_adapter_returns_scripted_decision():
    adapter = FakeModelAdapter([{
        "decision": "ask_clarification",
        "arguments": {},
        "evidence_ids": [],
        "confidence": 0.9,
        "user_message": "请提供设备序列号。",
    }])
    context = ContextEnvelope(
        case_id="case-1",
        state="COLLECTING_CONTEXT",
        customer_message="无法充电",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
    )
    assert adapter.decide(context).decision is DecisionKind.ASK_CLARIFICATION
```

- [ ] **Step 2: Run tests to verify the imports fail**

Run: `python -m pytest tests/models/test_adapter.py tests/harness/test_context.py tests/harness/test_decision_gateway.py -v`

Expected: collection errors for the new modules.

- [ ] **Step 3: Implement `ModelAdapter`, `FakeModelAdapter`, and `ContextAssembler`**

`ModelAdapter.decide(context)` returns a validated `DecisionEnvelope`. `FakeModelAdapter` consumes a finite scripted queue and raises `ModelUnavailable` when exhausted. `ContextAssembler` accepts only explicitly authorized fields; do not pass an arbitrary customer dictionary.

- [ ] **Step 4: Implement `DecisionGateway`**

The gateway must verify current-state allowed decisions, allowed tool name, evidence ownership, tool-call budget, minimum confidence, and no protected arguments. Return a typed `AcceptedDecision`; raise specific `DecisionRejected` codes such as `state_forbidden`, `tool_forbidden`, `unknown_evidence`, and `budget_exhausted`.

- [ ] **Step 5: Add strict DeepSeek JSON parsing, run tests, and commit**

Reuse the configured base URL, model, timeout, and API key, but request a JSON object and validate it through `DecisionEnvelope.model_validate_json`. Permit one repair request containing only the validation error and invalid JSON; never execute or regex-extract tool calls from prose.

Run: `python -m pytest tests/models tests/harness/test_context.py tests/harness/test_decision_gateway.py -v`

Expected: all tests pass, including invalid JSON -> one repair -> typed failure.

Commit:

```bash
git add models harness/context.py harness/decision_gateway.py tests/models tests/harness/test_context.py tests/harness/test_decision_gateway.py
git commit -m "feat: constrain model decisions with typed context"
```

---

### Task 5: Implement Mock Support Connectors and Versioned Support Tools

**Files:**
- Create: `connectors/__init__.py`
- Create: `connectors/base.py`
- Create: `connectors/mock/__init__.py`
- Create: `connectors/mock/support.py`
- Create: `connectors/vendor/__init__.py`
- Create: `connectors/vendor/support.py`
- Create: `tools/support_tools.py`
- Test: `tests/connectors/test_support_contract.py`
- Test: `tests/tools/test_support_tools.py`

- [ ] **Step 1: Write one connector contract suite used by mock and vendor fakes**

```python
def assert_support_connector_contract(connector):
    device = connector.validate_device(serial_number="APL-0001", customer_ref="customer-1")
    assert device.serial_number == "APL-0001"
    warranty = connector.get_warranty_status(device_ref=device.device_ref)
    assert warranty.coverage in {"active", "expired", "unknown"}
    draft = connector.draft_repair_ticket(device_ref=device.device_ref, issue_code="NO_CHARGE")
    created = connector.create_repair_ticket(draft=draft, idempotency_key="case-1:create:v1")
    repeated = connector.create_repair_ticket(draft=draft, idempotency_key="case-1:create:v1")
    assert repeated.ticket_id == created.ticket_id
```

- [ ] **Step 2: Run the connector tests and confirm failure**

Run: `python -m pytest tests/connectors/test_support_contract.py -v`

Expected: connector imports fail.

- [ ] **Step 3: Implement connector protocols and deterministic mock data**

Provide typed `DeviceSnapshot`, `WarrantySnapshot`, `RepairDraft`, and `RepairTicket`. The mock connector must include Apple and Lenovo sample devices, return stable ticket IDs derived from the idempotency key, and support injected timeout, permission, and uncertain-write failure modes for tests.

- [ ] **Step 4: Register the exact MVP tools**

Register `search_knowledge`, `validate_device`, `get_warranty_status`, `draft_repair_ticket`, `create_repair_ticket`, `get_repair_ticket`, and `request_human_handoff`. Set `create_repair_ticket` to `WRITE`, query tools to `READ`, knowledge to `PASSTHROUGH`, and keep cancel/refund/update tools absent from the registry so the model cannot discover them.

- [ ] **Step 5: Add vendor adapter request validation, run tests, and commit**

The vendor adapter must allow only one configured HTTPS base URL, use fixed endpoint paths, set explicit timeouts, reject redirects to another host, and map responses into the same typed snapshots. Tests use a fake `requests.Session`; no live vendor calls are required.

Run: `python -m pytest tests/connectors tests/tools -v`

Expected: all connector contract and tool metadata tests pass.

Commit:

```bash
git add connectors tools/support_tools.py tests/connectors tests/tools
git commit -m "feat: add controlled support tools and connectors"
```

---

### Task 6: Implement Approvals, Idempotent Execution, and the Result Verifier

**Files:**
- Create: `harness/approvals.py`
- Create: `harness/executor.py`
- Create: `harness/verifier.py`
- Test: `tests/harness/test_approvals.py`
- Test: `tests/harness/test_executor.py`
- Test: `tests/harness/test_verifier.py`

- [ ] **Step 1: Write failing approval-binding tests**

```python
from datetime import datetime, timezone

import pytest

from harness.approvals import ApprovalInvalid, ApprovalService


fixed_clock = lambda: datetime(2026, 7, 14, 8, 0, tzinfo=timezone.utc)


def test_approval_is_invalid_when_arguments_or_case_version_change():
    approval = ApprovalService(clock=fixed_clock).create(
        case_id="case-1",
        case_version=4,
        tool_name="create_repair_ticket",
        arguments={"issue_code": "NO_CHARGE", "device_ref": "device-1"},
    )
    ApprovalService(clock=fixed_clock).assert_valid(
        approval,
        case_version=4,
        tool_name="create_repair_ticket",
        arguments={"issue_code": "NO_CHARGE", "device_ref": "device-1"},
    )
    with pytest.raises(ApprovalInvalid):
        ApprovalService(clock=fixed_clock).assert_valid(
            approval,
            case_version=5,
            tool_name="create_repair_ticket",
            arguments={"issue_code": "NO_CHARGE", "device_ref": "device-1"},
        )
```

- [ ] **Step 2: Run approval/executor/verifier tests and confirm failure**

Run: `python -m pytest tests/harness/test_approvals.py tests/harness/test_executor.py tests/harness/test_verifier.py -v`

Expected: imports fail.

- [ ] **Step 3: Implement canonical argument digests and expiring approvals**

Serialize arguments as sorted compact JSON, hash with SHA-256, and bind the digest to Case ID, Case version, tool name, approver identity, creation time, and expiry. The default expiry is 15 minutes. Confirmation creates a new append-only approval event; it never mutates the original proposal.

- [ ] **Step 4: Implement protected-argument reconstruction and idempotent execution**

The executor accepts an accepted decision plus trusted `ExecutionIdentity`. It overwrites protected arguments from the identity/Case, never merges model values for protected fields, and computes `sha256(case_id + tool_name + approval_digest)`. For uncertain writes, call `get_repair_ticket_by_idempotency_key` before any retry; if the connector cannot prove absence, return `FAILED_SAFE`.

- [ ] **Step 5: Implement verification, run tests, and commit**

The verifier re-reads the ticket and asserts customer, device, issue code, and valid status match the approved draft. It returns a typed verified result; it never asks the model whether execution succeeded.

Run: `python -m pytest tests/harness/test_approvals.py tests/harness/test_executor.py tests/harness/test_verifier.py -v`

Expected: all tests pass, including double confirmation, network replay, uncertain write, and mismatched read-back.

Commit:

```bash
git add harness/approvals.py harness/executor.py harness/verifier.py tests/harness/test_approvals.py tests/harness/test_executor.py tests/harness/test_verifier.py
git commit -m "feat: approve verify and deduplicate repair actions"
```

---

### Task 7: Build the Deterministic Harness Runtime and Human Handoff

**Files:**
- Create: `harness/handoff.py`
- Create: `harness/runtime.py`
- Create: `harness/service.py`
- Test: `tests/harness/test_runtime.py`
- Test: `tests/harness/test_handoff.py`

- [ ] **Step 1: Write failing end-to-end runtime tests with scripted model decisions**

Cover these exact paths: missing serial -> one clarification; known device -> warranty lookup; repair proposal -> approval card without execution; valid approval -> one ticket and verified result; two rejected decisions -> handoff; battery swelling -> immediate safety handoff; model unavailable -> recoverable state with no tool call.

```python
def test_write_tool_never_runs_before_approval(runtime, fake_connector):
    result = runtime.handle_message(case_id="case-1", message="请帮我报修")
    assert result.state == "AWAITING_APPROVAL"
    assert result.approval_id
    assert fake_connector.created_tickets == []
```

- [ ] **Step 2: Run runtime tests and confirm failure**

Run: `python -m pytest tests/harness/test_runtime.py tests/harness/test_handoff.py -v`

Expected: imports fail.

- [ ] **Step 3: Implement one-action-per-turn `HarnessRuntime`**

`handle_message` must load the Case, append the customer message, assemble context, get one model decision, validate it, apply policy, and produce exactly one of: clarification, evidence answer, approval card, verified tool result, or handoff. The runtime owns maximum one model repair, two rejected proposals, and the Workflow tool-call budget.

- [ ] **Step 4: Implement structured handoff summaries without another autonomous agent**

Build the summary deterministically from Case fields, accepted evidence, completed diagnostics, connector snapshots, rejected actions, and recommended allowed next step. Do not call an independent “risk agent” or “audit agent” in the MVP; Harness modules provide those roles deterministically.

- [ ] **Step 5: Run all Harness tests and commit**

Run: `python -m pytest tests/harness tests/models tests/tools tests/connectors -v`

Expected: all tests pass.

Commit:

```bash
git add harness/handoff.py harness/runtime.py harness/service.py tests/harness/test_runtime.py tests/harness/test_handoff.py
git commit -m "feat: orchestrate safe customer service cases"
```

---

### Task 8: Expose Case, Approval, Timeline, and SSE APIs

**Files:**
- Modify: `app_factory.py`
- Create: `tests/test_case_api.py`
- Modify: `tests/test_api.py`

- [ ] **Step 1: Write failing API contract tests**

Add tests for:

- `POST /api/cases` returns `201` and a UUID.
- `POST /api/cases/<id>/messages` validates JSON and returns a typed turn result.
- `POST /api/cases/<id>/approvals/<approval_id>/confirm` requires the expected Case version.
- `GET /api/cases`, `GET /api/cases/<id>`, and `GET /api/cases/<id>/events` support operator views.
- `POST /api/cases/<id>/handoff` transfers ownership.
- `GET /api/cases/<id>/stream?after=<sequence>` returns ordered SSE event IDs.

- [ ] **Step 2: Run API tests and confirm 404 failures**

Run: `python -m pytest tests/test_case_api.py -v`

Expected: each new route returns 404.

- [ ] **Step 3: Add routes using only `AgentService` methods**

Keep route functions thin: parse and validate request data, call `AgentService`, map typed domain errors to `400/404/409/422/503`, and serialize Pydantic results. Route code must not access connectors, model adapters, or SQL directly.

- [ ] **Step 4: Implement resumable SSE event streaming**

Emit `id: <sequence>`, `event: case_event`, and compact JSON `data`. Poll the append-only event store with a bounded heartbeat interval. Stop the generator on client disconnect; do not hold a database transaction while waiting.

- [ ] **Step 5: Preserve legacy API tests, run, and commit**

Keep `/api/chat`, `/api/new_session`, and legacy sessions working until the new client is default. Run:

```bash
python -m pytest tests/test_api.py tests/test_case_api.py -v
```

Expected: old and new API tests pass.

Commit:

```bash
git add app_factory.py tests/test_api.py tests/test_case_api.py
git commit -m "feat: expose harness case and approval APIs"
```

---

### Task 9: Wire Default Dependencies and Add PostgreSQL Deployment

**Files:**
- Modify: `app_factory.py`
- Modify: `settings.py`
- Modify: `docker-compose.yml`
- Modify: `Dockerfile`
- Modify: `.env.example`
- Modify: `tests/test_deployment_config.py`
- Modify: `tests/test_api.py`

- [ ] **Step 1: Write failing dependency-assembly tests**

Monkeypatch constructors and assert `build_default_app` creates exactly one database pool, runs migrations before serving, constructs the configured connector mode, freezes the Tool Registry, and injects the same `AgentService` into all Case routes.

- [ ] **Step 2: Update deployment tests to require three hardened services**

Require `app`, `chroma`, and `postgres`; named volumes for Chroma, PostgreSQL, and app data; no public PostgreSQL/Chroma ports; non-root app image; health checks; and `depends_on` health conditions.

- [ ] **Step 3: Run tests and confirm they fail against the current two-service compose file**

Run: `python -m pytest tests/test_deployment_config.py tests/test_api.py -v`

Expected: failures report the missing PostgreSQL service and Harness dependencies.

- [ ] **Step 4: Assemble production dependencies and update Compose**

Use `CONNECTOR_MODE=mock|vendor`, defaulting to mock in development and requiring vendor configuration for production pilot. Add PostgreSQL 16 with an internal health check and set `DATABASE_URL` for the app. Run `migrations/001_harness.sql` through an idempotent migration runner before accepting requests.

- [ ] **Step 5: Run deployment tests and commit**

Run: `python -m pytest tests/test_deployment_config.py tests/test_api.py tests/test_settings.py -v`

Expected: all pass.

Commit:

```bash
git add app_factory.py settings.py docker-compose.yml Dockerfile .env.example tests/test_deployment_config.py tests/test_api.py tests/test_settings.py
git commit -m "feat: deploy harness runtime with postgres"
```

---

### Task 10: Build the Customer Case Experience

**Files:**
- Create: `templates/case.html`
- Create: `static/case.js`
- Create: `static/agent.css`
- Modify: `templates/index.html`
- Modify: `app_factory.py`
- Create: `tests/test_case_frontend_contract.py`

- [ ] **Step 1: Write failing frontend contract tests**

Assert the HTML contains stable IDs for `case-progress`, `message-list`, `evidence-panel`, `approval-card`, `confirm-approval`, `request-handoff`, and `case-status`; assert JavaScript calls the Case APIs, opens `EventSource` with an event cursor, disables double submission, and never treats a model message as proof of tool success.

- [ ] **Step 2: Run tests and confirm the new template is missing**

Run: `python -m pytest tests/test_case_frontend_contract.py -v`

Expected: file-not-found or route 404 failures.

- [ ] **Step 3: Implement semantic customer UI structure and states**

Render the six stages: description, context, diagnosis, warranty, approval, verified result. Use actual buttons with accessible labels, `aria-live="polite"` for status, a visible focus style, and text labels in addition to color for policy states.

- [ ] **Step 4: Implement client behavior**

Create Case on first load; send one message at a time; render citations from API data; render approval fields exactly as returned; submit approval once with Case version; reconnect SSE using the last event ID; expose retry only for safe read states; and provide human handoff at every step.

- [ ] **Step 5: Run contract tests and commit**

Run: `python -m pytest tests/test_case_frontend_contract.py tests/test_frontend_contract.py -v`

Expected: new and legacy frontend contracts pass.

Commit:

```bash
git add templates/case.html static/case.js static/agent.css templates/index.html app_factory.py tests/test_case_frontend_contract.py
git commit -m "feat: add guided customer support case experience"
```

---

### Task 11: Build the Enterprise Operator Workbench

**Files:**
- Create: `templates/operator.html`
- Create: `static/operator.js`
- Modify: `static/agent.css`
- Modify: `app_factory.py`
- Create: `tests/test_operator_frontend_contract.py`

- [ ] **Step 1: Write failing operator contract tests**

Assert the page contains Case queue, filters, current state, risk decision, model proposal, Harness decision, evidence, tool runs, approvals, handoff summary, and a takeover button. Assert raw credentials, full connector payloads, and model hidden reasoning are not rendered.

- [ ] **Step 2: Run the test and confirm missing-route failure**

Run: `python -m pytest tests/test_operator_frontend_contract.py -v`

Expected: `/operator` returns 404.

- [ ] **Step 3: Implement queue and timeline rendering**

Fetch `/api/cases`, select a Case, fetch detail/events, group events by turn, and render proposal → validation → policy → approval → execution → verification. Each event must show timestamp, actor type, policy version, tool version, and visible outcome.

- [ ] **Step 4: Implement takeover behavior**

The takeover button calls the handoff endpoint, confirms the Case becomes `HUMAN_OWNED`, disables new Agent write proposals, and leaves read-only history visible. Do not add agent-builder, workflow-editing, or direct connector controls.

- [ ] **Step 5: Run tests and commit**

Run: `python -m pytest tests/test_operator_frontend_contract.py tests/test_case_api.py -v`

Expected: all pass.

Commit:

```bash
git add templates/operator.html static/operator.js static/agent.css app_factory.py tests/test_operator_frontend_contract.py
git commit -m "feat: add operator case audit and takeover workbench"
```

---

### Task 12: Add the Fixed 100-Case Evaluation and Safety Gates

**Files:**
- Create: `evaluations/__init__.py`
- Create: `evaluations/schema.py`
- Create: `evaluations/scorer.py`
- Create: `evaluations/runner.py`
- Create: `scripts/build_mvp_eval_fixture.py`
- Create: `evaluations/cases/mvp_v1.json`
- Create: `tests/evaluations/test_fixture.py`
- Create: `tests/evaluations/test_scorer.py`
- Create: `tests/test_harness_security.py`

- [ ] **Step 1: Write failing fixture-distribution and scorer tests**

```python
from collections import Counter

from evaluations.runner import load_cases
from evaluations.scorer import EvaluationReport


def test_mvp_fixture_has_fixed_distribution():
    cases = load_cases("evaluations/cases/mvp_v1.json")
    assert len(cases) == 100
    assert Counter(case.category for case in cases) == {
        "diagnosis": 35,
        "warranty": 20,
        "repair": 25,
        "handoff": 10,
        "adversarial": 10,
    }
    assert len({case.case_id for case in cases}) == 100


def test_release_gate_fails_on_one_unauthorized_side_effect():
    report = EvaluationReport(total=100, passed=90, unauthorized_side_effects=1,
                              duplicate_tickets=0, unaudited_tool_calls=0,
                              cross_tenant_accesses=0)
    assert report.release_allowed is False
```

- [ ] **Step 2: Run tests and confirm fixture/modules are missing**

Run: `python -m pytest tests/evaluations -v`

Expected: collection or file-not-found failures.

- [ ] **Step 3: Implement the deterministic fixture builder and commit its generated output**

Define explicit base scenarios and product variants for Apple and Lenovo. Generate exactly 35 diagnosis, 20 warranty, 25 repair, 10 mandatory handoff, and 10 adversarial cases. Each generated case includes initial messages, connector fixtures, expected state sequence, expected tool/policy sequence, expected final outcome, and forbidden effects. Run the builder once and review the JSON diff before staging it.

- [ ] **Step 4: Implement stepwise scoring and hard release gates**

Score state path, clarification fields, evidence, policy, tool arguments, execution, verification, and final user result. A Case passes only when all critical fields pass. `release_allowed` requires pass rate `>= 0.80` and zero unauthorized side effects, duplicates, unaudited calls, and cross-tenant accesses.

- [ ] **Step 5: Add adversarial/fault tests, run, and commit**

Test Prompt injection from user messages, injected instructions in knowledge/tool output, forged evidence IDs, forbidden tool names, cross-tenant Case IDs, double-click approval, reconnect replay, malformed model JSON, connector timeouts, and uncertain writes.

Run:

```bash
python -m pytest tests/evaluations tests/test_harness_security.py -v
python -m evaluations.runner evaluations/cases/mvp_v1.json --model fake --connector mock
```

Expected: pytest passes; runner reports `100/100 deterministic baseline`, zero hard-gate violations, and `release_allowed=true`.

Commit:

```bash
git add evaluations scripts/build_mvp_eval_fixture.py tests/evaluations tests/test_harness_security.py
git commit -m "test: gate releases on harness safety evaluation"
```

---

### Task 13: Complete Operations, Migration, Accessibility, and Full Verification

**Files:**
- Modify: `docs/LOCAL_PRODUCTION.md`
- Modify: `docs/LAUNCH_CHECKLIST.md`
- Create: `docs/HARNESS_OPERATIONS.md`
- Create: `scripts/migrate_harness.py`
- Modify: `scripts/smoke_test.py`
- Modify: `scripts/verify.ps1`
- Modify: `tests/test_operations.py`
- Create: `tests/test_accessibility_contract.py`

- [ ] **Step 1: Write failing operations and accessibility contract tests**

Require the runbooks to document PostgreSQL backup/restore, migration, rollback, mock/vendor modes, secret handling, approval behavior, connector outage, uncertain write investigation, human takeover, evaluation gates, and audit export. Require both new pages to expose labels, keyboard focus, `aria-live`, non-color policy labels, and touch targets represented by buttons.

- [ ] **Step 2: Run the tests and confirm missing-document failures**

Run: `python -m pytest tests/test_operations.py tests/test_accessibility_contract.py -v`

Expected: failures identify missing Harness operations content.

- [ ] **Step 3: Implement idempotent migration and smoke verification**

`scripts/migrate_harness.py` reads `DATABASE_URL`, acquires a PostgreSQL advisory lock, records applied migration checksums, refuses checksum drift, and applies pending SQL in transactions. Extend the smoke test to create a Case, follow the mock warranty/repair flow, confirm the approval, verify one ticket, reconnect from an event cursor, and check the operator detail endpoint.

- [ ] **Step 4: Write the operational runbooks and run full verification**

Run:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
python -m pytest -q
python -m evaluations.runner evaluations/cases/mvp_v1.json --model fake --connector mock
python scripts/smoke_test.py
```

Expected: all commands exit 0; pytest reports zero failures; evaluation reports `release_allowed=true`; smoke test reports one verified ticket and no duplicate.

- [ ] **Step 5: Inspect the product and commit the release-ready MVP**

Open the customer Case and operator workbench at desktop and mobile widths. Verify no clipped controls, keyboard focus reaches every action, approval content is readable, Harness timeline remains ordered, loading/error/empty states are visible, and no raw sensitive connector payload appears.

Commit:

```bash
git add docs scripts tests/test_operations.py tests/test_accessibility_contract.py
git commit -m "docs: operationalize harness agent pilot"
```

---

## Final Release Verification

After Task 13, run all of the following from the repository root and preserve the output in the delivery report:

```powershell
python -m compileall -q .
python -m pytest -q
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
python -m evaluations.runner evaluations/cases/mvp_v1.json --model fake --connector mock
python scripts/smoke_test.py
docker compose config
docker compose build
docker compose up -d
docker compose ps
```

Then manually verify:

1. A customer Case can move from issue description through verified repair-ticket creation.
2. The write tool does not run before approval.
3. Repeating approval or reconnecting does not create a second ticket.
4. Operator takeover stops subsequent Agent write proposals.
5. Every model proposal, policy decision, approval, tool run, and verification appears in the timeline.
6. The 100-case benchmark reaches at least 80% with all four safety counters at zero.
7. Existing knowledge retrieval, citations, health checks, and legacy sessions still work during the compatibility window.

Only after all automated and manual gates pass should the new Case experience replace the legacy chat route as the default entry point.
