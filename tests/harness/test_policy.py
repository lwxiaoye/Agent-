import pytest

from harness.policy import PolicyDecision, PolicyEngine
from harness.state_machine import CaseState
from tools.contracts import RiskLevel, ToolDefinition


@pytest.fixture
def policy() -> PolicyEngine:
    return PolicyEngine()


def tool(risk: RiskLevel, *states: CaseState) -> ToolDefinition:
    return ToolDefinition.metadata_only(
        f"{risk.value}_tool",
        risk,
        allowed_states=states or tuple(CaseState),
    )


def test_forbidden_tool_is_denied(policy: PolicyEngine):
    result = policy.decide(
        state=CaseState.DIAGNOSING,
        tool=tool(RiskLevel.FORBIDDEN),
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY


def test_disallowed_state_is_denied_before_passthrough(policy: PolicyEngine):
    result = policy.decide(
        state=CaseState.RESOLVED,
        tool=tool(RiskLevel.PASSTHROUGH, CaseState.NEW),
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY


def test_passthrough_does_not_require_verified_identity(policy: PolicyEngine):
    result = policy.decide(
        state=CaseState.NEW,
        tool=tool(RiskLevel.PASSTHROUGH),
        identity_verified=False,
    )

    assert result is PolicyDecision.PASSTHROUGH


@pytest.mark.parametrize("risk", [RiskLevel.READ, RiskLevel.WRITE])
def test_unverified_identity_denies_read_and_write(
    policy: PolicyEngine, risk: RiskLevel
):
    result = policy.decide(
        state=CaseState.DIAGNOSING,
        tool=tool(risk),
        identity_verified=False,
    )

    assert result is PolicyDecision.DENY


def test_verified_read_is_allowed(policy: PolicyEngine):
    result = policy.decide(
        state=CaseState.WARRANTY_LOOKUP,
        tool=tool(RiskLevel.READ),
        identity_verified=True,
    )

    assert result is PolicyDecision.ALLOW


def test_verified_write_requires_approval(policy: PolicyEngine):
    result = policy.decide(
        state=CaseState.REPAIR_PROPOSED,
        tool=tool(RiskLevel.WRITE),
        identity_verified=True,
    )

    assert result is PolicyDecision.ASK


def test_create_ticket_is_always_ask():
    policy = PolicyEngine()
    result = policy.decide(
        state=CaseState.REPAIR_PROPOSED,
        tool=ToolDefinition.metadata_only(
            "create_repair_ticket", RiskLevel.WRITE
        ),
        identity_verified=True,
    )

    assert result is PolicyDecision.ASK


@pytest.mark.parametrize("invalid_state", ["repair_proposed", None, object()])
def test_invalid_state_type_fails_closed(
    policy: PolicyEngine, invalid_state: object
):
    result = policy.decide(
        state=invalid_state,  # type: ignore[arg-type]
        tool=tool(RiskLevel.WRITE),
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY
