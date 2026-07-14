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


@pytest.mark.parametrize("invalid_tool", [None, object()])
def test_invalid_tool_type_fails_closed(
    policy: PolicyEngine, invalid_tool: object
):
    result = policy.decide(
        state=CaseState.REPAIR_PROPOSED,
        tool=invalid_tool,  # type: ignore[arg-type]
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY


def test_duck_typed_tool_with_unknown_risk_fails_closed(policy: PolicyEngine):
    class UnknownRiskTool:
        risk = "unknown"
        allowed_states = frozenset(CaseState)

    result = policy.decide(
        state=CaseState.REPAIR_PROPOSED,
        tool=UnknownRiskTool(),  # type: ignore[arg-type]
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY


def test_forged_definition_with_unknown_risk_fails_closed(policy: PolicyEngine):
    forged = object.__new__(ToolDefinition)
    object.__setattr__(forged, "risk", "unknown")

    result = policy.decide(
        state=CaseState.REPAIR_PROPOSED,
        tool=forged,
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY


def test_tool_definition_subclass_cannot_receive_policy_permission(
    policy: PolicyEngine,
):
    class BypassDefinition(ToolDefinition):
        def _validate(self, *, allow_metadata_only: bool) -> None:
            pass

    forged = object.__new__(BypassDefinition)
    object.__setattr__(forged, "risk", RiskLevel.READ)
    object.__setattr__(forged, "allowed_states", frozenset(CaseState))

    result = policy.decide(
        state=CaseState.WARRANTY_LOOKUP,
        tool=forged,
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY


def test_damaged_definition_missing_allowed_states_fails_closed(
    policy: PolicyEngine,
):
    forged = object.__new__(ToolDefinition)
    object.__setattr__(forged, "risk", RiskLevel.READ)

    result = policy.decide(
        state=CaseState.WARRANTY_LOOKUP,
        tool=forged,
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY


def test_damaged_definition_with_raising_allowed_states_fails_closed(
    policy: PolicyEngine,
):
    class RaisingAllowedStates:
        def __contains__(self, state: object) -> bool:
            raise RuntimeError("damaged allowed states")

    forged = object.__new__(ToolDefinition)
    object.__setattr__(forged, "risk", RiskLevel.READ)
    object.__setattr__(forged, "allowed_states", RaisingAllowedStates())

    result = policy.decide(
        state=CaseState.WARRANTY_LOOKUP,
        tool=forged,
        identity_verified=True,
    )

    assert result is PolicyDecision.DENY
