"""Strict connector contracts and immutable support-domain snapshots."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator


ShortText = Annotated[str, Field(strict=True, min_length=1, max_length=160)]
Reference = Annotated[
    str, Field(strict=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
]
IssueCode = Literal["NO_CHARGE", "SCREEN_DAMAGE", "BATTERY", "OTHER"]


class ImmutableSnapshot(BaseModel):
    """Base for validated snapshots safe to retain in audit records."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SupportScope(ImmutableSnapshot):
    tenant_id: Reference
    customer_ref: Reference


class DeviceSnapshot(ImmutableSnapshot):
    device_ref: Reference
    serial_number: Annotated[
        str, Field(strict=True, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9./_-]+$")
    ]
    manufacturer: Annotated[str, Field(strict=True, min_length=1, max_length=64)]
    model: Annotated[str, Field(strict=True, min_length=1, max_length=100)]


class WarrantySnapshot(ImmutableSnapshot):
    device_ref: Reference
    coverage: Literal["active", "expired", "unknown"]
    expires_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def require_aware_expiry(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("expires_at must be timezone-aware")
        return value


class RepairDraft(ImmutableSnapshot):
    draft_ref: Reference
    device_ref: Reference
    issue_code: IssueCode
    summary: Annotated[str, Field(strict=True, min_length=1, max_length=500)]
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def require_aware_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value


class RepairTicket(ImmutableSnapshot):
    ticket_id: Reference
    draft_ref: Reference
    device_ref: Reference
    issue_code: IssueCode
    status: Literal["created", "submitted", "in_progress", "closed", "unknown"]
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def require_aware_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value


class KnowledgeHit(ImmutableSnapshot):
    article_id: Reference
    title: ShortText
    snippet: Annotated[str, Field(strict=True, min_length=1, max_length=1000)]
    score: Annotated[float, Field(strict=True, ge=0.0, le=1.0)]


class HandoffReceipt(ImmutableSnapshot):
    handoff_id: Reference
    status: Literal["requested", "accepted"]
    reason_code: Literal["CUSTOMER_REQUEST", "SAFETY", "POLICY", "UNRESOLVED", "OTHER"]
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def require_aware_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return value


class ConnectorError(RuntimeError):
    """Sanitized base error for connector failures."""


class NotFound(ConnectorError):
    pass


class PermissionDenied(ConnectorError):
    pass


class ConnectorTimeout(ConnectorError):
    pass


class UncertainWrite(ConnectorError):
    pass


class IdempotencyConflict(UncertainWrite):
    pass


class InvalidConnectorResponse(ConnectorError):
    pass


@runtime_checkable
class SupportConnector(Protocol):
    def validate_device(self, *, scope: SupportScope, serial_number: str) -> DeviceSnapshot: ...
    def get_warranty_status(self, *, scope: SupportScope, device_ref: str) -> WarrantySnapshot: ...
    def draft_repair_ticket(self, *, scope: SupportScope, device_ref: str, issue_code: str) -> RepairDraft: ...
    def create_repair_ticket(self, *, scope: SupportScope, draft_ref: str, idempotency_key: str) -> RepairTicket: ...
    def get_repair_ticket(self, *, scope: SupportScope, ticket_id: str) -> RepairTicket: ...
    def get_repair_ticket_by_idempotency_key(self, *, scope: SupportScope, idempotency_key: str) -> RepairTicket | None: ...
    def search_knowledge(self, *, scope: SupportScope, query: str, limit: int = 5) -> tuple[KnowledgeHit, ...]: ...
    def request_human_handoff(self, *, scope: SupportScope, reason_code: str, summary: str) -> HandoffReceipt: ...
