"""Deterministic policy decisions for harness tool calls."""

from enum import StrEnum

from harness.state_machine import CaseState
from tools.contracts import RiskLevel, ToolDefinition


class PolicyDecision(StrEnum):
    PASSTHROUGH = "passthrough"
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class PolicyEngine:
    """Apply the four-state tool policy in fail-closed precedence order."""

    def decide(
        self,
        *,
        state: CaseState,
        tool: ToolDefinition,
        identity_verified: bool,
    ) -> PolicyDecision:
        if tool.risk is RiskLevel.FORBIDDEN:
            return PolicyDecision.DENY
        if not isinstance(state, CaseState) or state not in tool.allowed_states:
            return PolicyDecision.DENY
        if tool.risk is RiskLevel.PASSTHROUGH:
            return PolicyDecision.PASSTHROUGH
        if identity_verified is not True:
            return PolicyDecision.DENY
        if tool.risk is RiskLevel.READ:
            return PolicyDecision.ALLOW
        return PolicyDecision.ASK
