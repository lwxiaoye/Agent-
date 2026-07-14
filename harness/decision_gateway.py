"""Fail-closed policy gateway for model-proposed decisions."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from harness.envelopes import PROTECTED_ARGUMENTS, ContextEnvelope, DecisionEnvelope, DecisionKind


class DecisionRejected(ValueError):
    """Stable, non-sensitive rejection returned by the decision gateway."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"model decision rejected: {code}")


@dataclass(frozen=True)
class AcceptedDecision:
    """A validated proposal plus its explicit budget accounting."""

    decision: DecisionEnvelope
    tool_calls_consumed: int
    remaining_tool_calls: int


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
        if not isinstance(context, ContextEnvelope) or not isinstance(
            decision, DecisionEnvelope
        ):
            raise DecisionRejected("invalid_decision")

        try:
            arguments = decision.arguments
            protected = _protected_paths(arguments)
        except Exception as exc:
            raise DecisionRejected("invalid_decision") from exc
        if protected:
            raise DecisionRejected("protected_argument")

        try:
            validated_context = ContextEnvelope.model_validate(
                context.model_dump(mode="python", round_trip=True, warnings="none")
            )
            validated = DecisionEnvelope.model_validate(
                decision.model_dump(mode="python", round_trip=True, warnings="none")
            )
            allowed_decisions = tuple(validated_context.allowed_decisions)
            allowed_tools = tuple(validated_context.allowed_tools)
            evidence_ids = {item.id for item in validated_context.evidence}
        except Exception as exc:
            raise DecisionRejected("invalid_decision") from exc

        if validated.decision not in allowed_decisions:
            raise DecisionRejected("state_forbidden")
        if validated.confidence < self.minimum_confidence:
            raise DecisionRejected("low_confidence")
        if any(identifier not in evidence_ids for identifier in validated.evidence_ids):
            raise DecisionRejected("unknown_evidence")

        consumed = 0
        remaining = remaining_tool_calls
        if validated.decision is DecisionKind.PROPOSE_TOOL:
            if validated.tool_name not in allowed_tools:
                raise DecisionRejected("tool_forbidden")
            if (
                isinstance(remaining_tool_calls, bool)
                or not isinstance(remaining_tool_calls, int)
                or remaining_tool_calls <= 0
            ):
                raise DecisionRejected("budget_exhausted")
            consumed = 1
            remaining -= 1

        return AcceptedDecision(
            decision=validated,
            tool_calls_consumed=consumed,
            remaining_tool_calls=remaining,
        )


def _protected_paths(value: Any) -> list[str]:
    found: list[str] = []
    stack = [("", value)]
    while stack:
        path, current = stack.pop()
        if isinstance(current, Mapping):
            for key, item in current.items():
                item_path = f"{path}.{key}" if path else str(key)
                normalized = str(key).casefold()
                if normalized in PROTECTED_ARGUMENTS or any(
                    marker in normalized for marker in ("token", "password", "secret")
                ):
                    found.append(item_path)
                stack.append((item_path, item))
        elif isinstance(current, (list, tuple)):
            stack.extend((f"{path}[{index}]", item) for index, item in enumerate(current))
    return found
