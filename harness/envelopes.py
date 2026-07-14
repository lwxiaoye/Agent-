"""Validated inputs and outputs exchanged by the agent harness."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, model_validator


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


class EvidenceRef(BaseModel):
    """A reference to evidence supplied to the model."""

    id: str
    source: str
    summary: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ContextEnvelope(BaseModel):
    """The bounded case context supplied for one model decision."""

    case_id: str
    state: str
    customer_message: str
    allowed_decisions: tuple[DecisionKind, ...]
    allowed_tools: tuple[str, ...]
    known_fields: dict[str, Any] = Field(default_factory=dict)
    evidence: tuple[EvidenceRef, ...] = ()


class DecisionEnvelope(BaseModel):
    """A validated decision proposed by the model."""

    decision: DecisionKind
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0, le=1)
    user_message: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_decision_contract(self) -> DecisionEnvelope:
        protected = PROTECTED_ARGUMENTS.intersection(self.arguments)
        if protected:
            names = ", ".join(sorted(protected))
            raise ValueError(f"protected argument supplied by model: {names}")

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

        return self


class TurnResult(BaseModel):
    """The harness result returned after processing one customer turn."""

    case_id: str
    state: str
    message: str
    approval_id: str | None = None
    citations: list[str] = Field(default_factory=list)
