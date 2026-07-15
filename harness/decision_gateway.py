"""Fail-closed policy gateway for model-proposed decisions."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from harness.context import (
    ProtectedFieldRejected,
    assert_authorized_context,
    serialize_authorized_context,
    strict_json_snapshot,
)
from harness.envelopes import ContextEnvelope, DecisionEnvelope, DecisionKind


class DecisionRejected(ValueError):
    """Stable, non-sensitive rejection returned by the decision gateway."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"model decision rejected: {code}")


@dataclass(frozen=True)
class AcceptedDecision:
    """A validated proposal and predicted cost, never an execution reservation."""

    decision: DecisionEnvelope
    required_tool_calls: int


class DecisionGateway:
    """Validate a model proposal without executing its requested action."""

    def __init__(self, *, minimum_confidence: float = 0.7) -> None:
        if (
            isinstance(minimum_confidence, bool)
            or not isinstance(minimum_confidence, (int, float))
            or not math.isfinite(minimum_confidence)
            or not 0 <= minimum_confidence <= 1
        ):
            raise ValueError("minimum_confidence must be between 0 and 1")
        self.minimum_confidence = float(minimum_confidence)

    def accept(
        self,
        context: ContextEnvelope,
        decision: DecisionEnvelope,
        *,
        remaining_tool_calls: int,
    ) -> AcceptedDecision:
        if (
            isinstance(remaining_tool_calls, bool)
            or not isinstance(remaining_tool_calls, int)
            or remaining_tool_calls < 0
        ):
            raise DecisionRejected("invalid_budget")
        if not isinstance(context, ContextEnvelope) or not isinstance(
            decision, DecisionEnvelope
        ):
            raise DecisionRejected("invalid_decision")

        try:
            decision_payload = _snapshot_decision(decision)
        except ProtectedFieldRejected:
            raise DecisionRejected("protected_argument")
        except Exception:
            raise DecisionRejected("invalid_decision") from None

        try:
            assert_authorized_context(context)
            context_payload = json.loads(serialize_authorized_context(context))
            validated_context = ContextEnvelope.model_validate(context_payload)
            validated = DecisionEnvelope.model_validate(decision_payload)
            allowed_decisions = tuple(validated_context.allowed_decisions)
            allowed_tools = tuple(validated_context.allowed_tools)
            evidence_ids = {item.id for item in validated_context.evidence}
        except Exception:
            raise DecisionRejected("invalid_decision") from None

        if validated.decision not in allowed_decisions:
            raise DecisionRejected("state_forbidden")
        if validated.confidence < self.minimum_confidence:
            raise DecisionRejected("low_confidence")
        if any(identifier not in evidence_ids for identifier in validated.evidence_ids):
            raise DecisionRejected("unknown_evidence")

        required = 0
        if validated.decision is DecisionKind.PROPOSE_TOOL:
            if validated.tool_name not in allowed_tools:
                raise DecisionRejected("tool_forbidden")
            if remaining_tool_calls == 0:
                raise DecisionRejected("budget_exhausted")
            required = 1

        return AcceptedDecision(
            decision=validated,
            required_tool_calls=required,
        )


def _snapshot_decision(decision: DecisionEnvelope) -> dict[str, Any]:
    arguments = strict_json_snapshot(
        decision.arguments, path="$.arguments", reject_protected=True
    )
    evidence_ids = _string_sequence(decision.evidence_ids)
    return {
        "decision": decision.decision,
        "tool_name": decision.tool_name,
        "arguments": arguments,
        "evidence_ids": evidence_ids,
        "confidence": decision.confidence,
        "user_message": decision.user_message,
    }


def _string_sequence(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError
    result = tuple(value)
    if any(not isinstance(item, str) for item in result):
        raise ValueError
    strict_json_snapshot(result)
    return result
