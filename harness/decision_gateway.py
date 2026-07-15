"""Fail-closed policy gateway for model-proposed decisions."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from harness.envelopes import PROTECTED_ARGUMENTS, ContextEnvelope, DecisionEnvelope, DecisionKind
from harness.context import AuthorizedContextEnvelope


_MAX_JSON_DEPTH = 24
_MAX_JSON_NODES = 2048
_MAX_JSON_CHARS = 100_000


class _SnapshotInvalid(ValueError):
    pass


class _ProtectedArgument(ValueError):
    pass


@dataclass
class _SnapshotState:
    nodes: int = 0
    chars: int = 0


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
            decision_payload = _snapshot_decision(decision)
        except _ProtectedArgument:
            raise DecisionRejected("protected_argument")
        except Exception:
            raise DecisionRejected("invalid_decision") from None

        try:
            if isinstance(context, AuthorizedContextEnvelope):
                context.verify_authorization_snapshot()
            context_payload = _snapshot_context(context)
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


def _snapshot_decision(decision: DecisionEnvelope) -> dict[str, Any]:
    arguments = _bounded_json_snapshot(decision.arguments, reject_protected=True)
    evidence_ids = _string_sequence(decision.evidence_ids)
    return {
        "decision": decision.decision,
        "tool_name": decision.tool_name,
        "arguments": arguments,
        "evidence_ids": evidence_ids,
        "confidence": decision.confidence,
        "user_message": decision.user_message,
    }


def _snapshot_context(context: ContextEnvelope) -> dict[str, Any]:
    decisions = tuple(context.allowed_decisions)
    tools = _string_sequence(context.allowed_tools)
    if len(set(decisions)) != len(decisions) or len(set(tools)) != len(tools):
        raise _SnapshotInvalid

    evidence_payloads: list[dict[str, Any]] = []
    evidence_ids: set[str] = set()
    for item in tuple(context.evidence):
        if not hasattr(item, "id"):
            raise _SnapshotInvalid
        identifier = item.id
        if not isinstance(identifier, str) or identifier in evidence_ids:
            raise _SnapshotInvalid
        evidence_ids.add(identifier)
        source = item.source
        summary = item.summary
        if not isinstance(source, str) or (summary is not None and not isinstance(summary, str)):
            raise _SnapshotInvalid
        evidence_payloads.append(
            {
                "id": identifier,
                "source": source,
                "summary": summary,
                "metadata": _bounded_json_snapshot(item.metadata),
            }
        )

    return {
        "case_id": context.case_id,
        "state": context.state,
        "customer_message": context.customer_message,
        "allowed_decisions": decisions,
        "allowed_tools": tools,
        "known_fields": _bounded_json_snapshot(context.known_fields),
        "evidence": evidence_payloads,
    }


def _string_sequence(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise _SnapshotInvalid
    result = tuple(value)
    if any(not isinstance(item, str) for item in result):
        raise _SnapshotInvalid
    if sum(len(item) for item in result) > _MAX_JSON_CHARS:
        raise _SnapshotInvalid
    return result


def _bounded_json_snapshot(value: Any, *, reject_protected: bool = False) -> Any:
    return _snapshot_value(
        value,
        depth=0,
        active=set(),
        state=_SnapshotState(),
        reject_protected=reject_protected,
    )


def _snapshot_value(
    value: Any,
    *,
    depth: int,
    active: set[int],
    state: _SnapshotState,
    reject_protected: bool,
) -> Any:
    state.nodes += 1
    if depth > _MAX_JSON_DEPTH or state.nodes > _MAX_JSON_NODES:
        raise _SnapshotInvalid

    if isinstance(value, Mapping):
        identity = id(value)
        if identity in active:
            raise _SnapshotInvalid
        active.add(identity)
        try:
            result = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise _SnapshotInvalid
                state.chars += len(key)
                normalized = key.casefold()
                if reject_protected and (
                    normalized in PROTECTED_ARGUMENTS
                    or any(marker in normalized for marker in ("token", "password", "secret"))
                ):
                    raise _ProtectedArgument
                result[key] = _snapshot_value(
                    item,
                    depth=depth + 1,
                    active=active,
                    state=state,
                    reject_protected=reject_protected,
                )
            return result
        finally:
            active.remove(identity)

    if isinstance(value, (list, tuple)):
        identity = id(value)
        if identity in active:
            raise _SnapshotInvalid
        active.add(identity)
        try:
            return [
                _snapshot_value(
                    item,
                    depth=depth + 1,
                    active=active,
                    state=state,
                    reject_protected=reject_protected,
                )
                for item in value
            ]
        finally:
            active.remove(identity)

    if value is None or isinstance(value, (str, bool)):
        if isinstance(value, str):
            state.chars += len(value)
        if state.chars > _MAX_JSON_CHARS:
            raise _SnapshotInvalid
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        if value.bit_length() > 4096:
            raise _SnapshotInvalid
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise _SnapshotInvalid
