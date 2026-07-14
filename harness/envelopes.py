"""Validated inputs and outputs exchanged by the agent harness."""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum
from types import MappingProxyType
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from harness.state_machine import CaseState


PROTECTED_ARGUMENTS = {
    "tenant_id",
    "customer_id",
    "phone",
    "email",
    "permissions",
    "credential",
    "api_key",
    "idempotency_key",
}


class DecisionKind(str, Enum):
    """The complete set of decisions the model may return."""

    ASK_CLARIFICATION = "ask_clarification"
    PROPOSE_TOOL = "propose_tool"
    ANSWER_WITH_EVIDENCE = "answer_with_evidence"
    ESCALATE = "escalate"


class EnvelopeModel(BaseModel):
    """Base configuration shared by externally supplied envelopes."""

    model_config = ConfigDict(extra="forbid")

    def model_copy(
        self,
        *,
        update: Mapping[str, Any] | None = None,
        deep: bool = False,
    ) -> Self:
        """Copy through validation so updates cannot bypass envelope contracts."""

        data = self.model_dump(mode="python", round_trip=True)
        if update:
            data.update(update)
        return type(self).model_validate(data)


class EvidenceRef(EnvelopeModel):
    """A reference to evidence supplied to the model."""

    id: str
    source: str
    summary: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ContextEnvelope(EnvelopeModel):
    """The bounded case context supplied for one model decision."""

    case_id: str
    state: CaseState
    customer_message: str
    allowed_decisions: tuple[DecisionKind, ...]
    allowed_tools: tuple[str, ...]
    known_fields: dict[str, Any] = Field(default_factory=dict)
    evidence: tuple[EvidenceRef, ...] = ()


class DecisionEnvelope(EnvelopeModel):
    """A validated decision proposed by the model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: DecisionKind
    tool_name: str | None = None
    arguments: Mapping[str, Any] = Field(default_factory=dict)
    evidence_ids: tuple[str, ...] = Field(default_factory=tuple)
    confidence: float = Field(ge=0, le=1)
    user_message: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_decision_contract(self) -> DecisionEnvelope:
        protected_paths = list(_protected_argument_paths(self.arguments))
        if protected_paths:
            paths = ", ".join(protected_paths)
            raise ValueError(f"protected argument supplied by model at: {paths}")

        if self.decision is DecisionKind.PROPOSE_TOOL:
            if not self.tool_name:
                raise ValueError("tool_name is required for propose_tool")
        elif self.tool_name is not None:
            raise ValueError("tool_name is only allowed for propose_tool")

        if self.decision in {
            DecisionKind.PROPOSE_TOOL,
            DecisionKind.ANSWER_WITH_EVIDENCE,
        } and not self.evidence_ids:
            raise ValueError(f"evidence_ids are required for {self.decision.value}")

        object.__setattr__(self, "arguments", _deep_freeze(self.arguments))
        return self

    @field_serializer("arguments")
    def serialize_arguments(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Expose immutable internal arguments as ordinary JSON collections."""

        return _deep_thaw(arguments)

    @field_serializer("evidence_ids")
    def serialize_evidence_ids(self, evidence_ids: tuple[str, ...]) -> list[str]:
        """Preserve the list-shaped external contract for evidence IDs."""

        return list(evidence_ids)


class TurnResult(EnvelopeModel):
    """The harness result returned after processing one customer turn."""

    case_id: str
    state: CaseState
    message: str
    approval_id: str | None = None
    citations: list[str] = Field(default_factory=list)


def _deep_freeze(value: Any) -> Any:
    """Recursively replace mutable JSON containers with immutable equivalents."""

    if isinstance(value, Mapping):
        frozen = {key: _deep_freeze(item) for key, item in value.items()}
        return MappingProxyType(frozen)
    if isinstance(value, (list, tuple)):
        return tuple(_deep_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_deep_freeze(item) for item in value)
    return value


def _protected_argument_paths(value: Any, path: str = "") -> list[str]:
    """Return paths to protected keys found anywhere in JSON-like arguments."""

    protected_paths: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            item_path = f"{path}.{key}" if path else str(key)
            if key in PROTECTED_ARGUMENTS:
                protected_paths.append(item_path)
            protected_paths.extend(_protected_argument_paths(item, item_path))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            item_path = f"{path}[{index}]" if path else f"[{index}]"
            protected_paths.extend(_protected_argument_paths(item, item_path))
    return protected_paths


def _deep_thaw(value: Any) -> Any:
    """Convert immutable internal containers back to JSON-compatible values."""

    if isinstance(value, Mapping):
        return {key: _deep_thaw(item) for key, item in value.items()}
    if isinstance(value, (tuple, frozenset)):
        return [_deep_thaw(item) for item in value]
    return value
