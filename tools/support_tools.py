"""Versioned support-tool definitions bound to a controlled connector."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from connectors.base import (
    DeviceSnapshot,
    HandoffReceipt,
    KnowledgeHit,
    RepairDraft,
    RepairTicket,
    SupportScope,
    SupportConnector,
    WarrantySnapshot,
)
from harness.state_machine import CaseState
from tools.contracts import RiskLevel, ToolDefinition
from tools.registry import ToolRegistry


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SupportExecutionContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    scope: SupportScope
    idempotency_key: Annotated[str, Field(min_length=1, max_length=128)] | None = None


class SearchKnowledgeInput(ToolInput):
    query: Annotated[str, Field(min_length=1, max_length=500)]
    limit: Annotated[int, Field(ge=1, le=20)] = 5


class KnowledgeResults(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    hits: tuple[KnowledgeHit, ...]


class ValidateDeviceInput(ToolInput):
    serial_number: Annotated[str, Field(min_length=1, max_length=64)]


class WarrantyInput(ToolInput):
    device_ref: Annotated[str, Field(min_length=1, max_length=128)]


class DraftRepairInput(ToolInput):
    device_ref: Annotated[str, Field(min_length=1, max_length=128)]
    issue_code: Literal["NO_CHARGE", "SCREEN_DAMAGE", "BATTERY", "OTHER"]


class CreateRepairInput(ToolInput):
    # Identity and idempotency are injected by the trusted harness, never the model.
    draft_ref: Annotated[str, Field(min_length=1, max_length=128)]


class GetRepairInput(ToolInput):
    ticket_id: Annotated[str, Field(min_length=1, max_length=128)]


class HandoffInput(ToolInput):
    # A handoff is a safe escape hatch: no identity, credential, or routing fields.
    reason_code: Literal["CUSTOMER_REQUEST", "SAFETY", "POLICY", "UNRESOLVED", "OTHER"]
    summary: Annotated[str, Field(min_length=1, max_length=500)]


def build_support_tool_registry(connector: SupportConnector) -> ToolRegistry:
    registry = ToolRegistry()

    def search(request: SearchKnowledgeInput, *, execution_context: SupportExecutionContext) -> KnowledgeResults:
        return KnowledgeResults(hits=connector.search_knowledge(scope=execution_context.scope, query=request.query, limit=request.limit))

    def validate(request: ValidateDeviceInput, *, execution_context: SupportExecutionContext) -> DeviceSnapshot:
        return connector.validate_device(scope=execution_context.scope, serial_number=request.serial_number)

    def warranty(request: WarrantyInput, *, execution_context: SupportExecutionContext) -> WarrantySnapshot:
        return connector.get_warranty_status(scope=execution_context.scope, device_ref=request.device_ref)

    def draft(request: DraftRepairInput, *, execution_context: SupportExecutionContext) -> RepairDraft:
        return connector.draft_repair_ticket(scope=execution_context.scope, device_ref=request.device_ref, issue_code=request.issue_code)

    def create(request: CreateRepairInput, *, execution_context: SupportExecutionContext) -> RepairTicket:
        if execution_context.idempotency_key is None:
            raise ValueError("trusted execution context requires idempotency key")
        return connector.create_repair_ticket(scope=execution_context.scope, draft_ref=request.draft_ref, idempotency_key=execution_context.idempotency_key)

    def get_ticket(request: GetRepairInput, *, execution_context: SupportExecutionContext) -> RepairTicket:
        return connector.get_repair_ticket(scope=execution_context.scope, ticket_id=request.ticket_id)

    def handoff(request: HandoffInput, *, execution_context: SupportExecutionContext) -> HandoffReceipt:
        return connector.request_human_handoff(scope=execution_context.scope, reason_code=request.reason_code, summary=request.summary)

    definitions = (
        ToolDefinition("search_knowledge", RiskLevel.PASSTHROUGH, search, input_model=SearchKnowledgeInput, output_model=KnowledgeResults, allowed_states={CaseState.COLLECTING_CONTEXT, CaseState.DIAGNOSING}),
        ToolDefinition("validate_device", RiskLevel.READ, validate, input_model=ValidateDeviceInput, output_model=DeviceSnapshot, allowed_states={CaseState.COLLECTING_CONTEXT, CaseState.DIAGNOSING}),
        ToolDefinition("get_warranty_status", RiskLevel.READ, warranty, input_model=WarrantyInput, output_model=WarrantySnapshot, allowed_states={CaseState.WARRANTY_LOOKUP}),
        ToolDefinition("draft_repair_ticket", RiskLevel.READ, draft, input_model=DraftRepairInput, output_model=RepairDraft, allowed_states={CaseState.WARRANTY_LOOKUP, CaseState.REPAIR_PROPOSED}),
        ToolDefinition("create_repair_ticket", RiskLevel.WRITE, create, input_model=CreateRepairInput, output_model=RepairTicket, allowed_states={CaseState.REPAIR_PROPOSED, CaseState.AWAITING_APPROVAL, CaseState.REPAIR_SUBMITTING}),
        ToolDefinition("get_repair_ticket", RiskLevel.READ, get_ticket, input_model=GetRepairInput, output_model=RepairTicket, allowed_states={CaseState.REPAIR_SUBMITTING, CaseState.REPAIR_CREATED}),
        # PASSTHROUGH intentionally allows immediate escape; the harness still audits it.
        ToolDefinition("request_human_handoff", RiskLevel.PASSTHROUGH, handoff, input_model=HandoffInput, output_model=HandoffReceipt, allowed_states={CaseState.NEW, CaseState.COLLECTING_CONTEXT, CaseState.DIAGNOSING, CaseState.WARRANTY_LOOKUP, CaseState.REPAIR_PROPOSED, CaseState.AWAITING_APPROVAL, CaseState.FAILED}),
    )
    for definition in definitions:
        registry.register(definition)
    registry.freeze()
    return registry


__all__ = ["SupportExecutionContext", "build_support_tool_registry"]
