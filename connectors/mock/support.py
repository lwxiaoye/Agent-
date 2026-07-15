"""Thread-safe deterministic support connector with injectable failures."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from threading import RLock

from pydantic import ValidationError

from connectors.base import (
    ConnectorTimeout,
    DeviceSnapshot,
    HandoffReceipt,
    IdempotencyConflict,
    InvalidConnectorResponse,
    KnowledgeHit,
    NotFound,
    PermissionDenied,
    RepairDraft,
    RepairTicket,
    SupportScope,
    UncertainWrite,
    WarrantySnapshot,
)


_FIXED_NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class MockSupportConnector:
    def __init__(
        self,
        *,
        clock: Callable[[], datetime] | None = None,
        failure_modes: Mapping[str, str] | None = None,
    ) -> None:
        self._clock = clock or (lambda: _FIXED_NOW)
        self._failure_modes = dict(failure_modes or {})
        self._lock = RLock()
        self._devices = {
            ("tenant-1", "customer-1", "APL-0001"): DeviceSnapshot(
                device_ref="device-apl-0001",
                serial_number="APL-0001",
                manufacturer="Apple",
                model="iPhone 15",
            ),
            ("tenant-1", "customer-2", "LEN-0001"): DeviceSnapshot(
                device_ref="device-len-0001",
                serial_number="LEN-0001",
                manufacturer="Lenovo",
                model="Legion 5",
            ),
        }
        self._warranties = {
            "device-apl-0001": WarrantySnapshot(
                device_ref="device-apl-0001",
                coverage="active",
                expires_at=datetime(2027, 1, 1, tzinfo=timezone.utc),
            ),
            "device-len-0001": WarrantySnapshot(
                device_ref="device-len-0001",
                coverage="expired",
                expires_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
            ),
        }
        self._device_owners = {
            device.device_ref: (tenant_id, customer_ref)
            for (tenant_id, customer_ref, _), device in self._devices.items()
        }
        self._tickets_by_key: dict[tuple[str, str, str], tuple[str, RepairTicket]] = {}
        self._tickets_by_id: dict[str, RepairTicket] = {}
        self._ticket_owners: dict[str, tuple[str, str]] = {}
        self._drafts_by_ref: dict[str, RepairDraft] = {}
        self._draft_owners: dict[str, tuple[str, str]] = {}
        self._uncertain_reported: set[tuple[str, str, str]] = set()
        self._write_states: dict[tuple[str, str, str], str] = {}

    @staticmethod
    def _scope_key(scope: SupportScope) -> tuple[str, str]:
        if not isinstance(scope, SupportScope):
            raise ValueError("invalid support scope")
        return scope.tenant_id, scope.customer_ref

    def _require_device(self, scope: SupportScope, device_ref: str) -> None:
        if self._device_owners.get(device_ref) != self._scope_key(scope):
            raise NotFound("device not found")

    def _fail_read(self, operation: str) -> None:
        mode = self._failure_modes.get(operation)
        if mode == "timeout":
            raise ConnectorTimeout("connector timed out")
        if mode == "permission":
            raise PermissionDenied("connector permission denied")

    def validate_device(self, *, scope: SupportScope, serial_number: str) -> DeviceSnapshot:
        self._fail_read("validate_device")
        scope_key = self._scope_key(scope)
        device = self._devices.get((*scope_key, serial_number))
        if device is None:
            raise NotFound("device not found")
        return device.model_copy(deep=True)

    def get_warranty_status(self, *, scope: SupportScope, device_ref: str) -> WarrantySnapshot:
        self._fail_read("get_warranty_status")
        self._require_device(scope, device_ref)
        warranty = self._warranties.get(device_ref)
        if warranty is None:
            raise NotFound("device not found")
        return warranty.model_copy(deep=True)

    def draft_repair_ticket(self, *, scope: SupportScope, device_ref: str, issue_code: str) -> RepairDraft:
        self._fail_read("draft_repair_ticket")
        self._require_device(scope, device_ref)
        summaries = {
            "NO_CHARGE": "Device does not charge",
            "SCREEN_DAMAGE": "Screen is damaged",
            "BATTERY": "Battery performance issue",
            "OTHER": "Other device issue",
        }
        try:
            scope_key = self._scope_key(scope)
            created_at = self._clock()
            summary = summaries[issue_code]
            canonical = json.dumps(
                {
                    "scope": scope.model_dump(mode="json"),
                    "device_ref": device_ref,
                    "issue_code": issue_code,
                    "summary": summary,
                    "created_at": created_at.isoformat(),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            draft_digest = hashlib.sha256(canonical.encode()).hexdigest()
            draft = RepairDraft(
                draft_ref=f"D-{draft_digest[:20]}",
                device_ref=device_ref,
                issue_code=issue_code,
                summary=summary,
                created_at=created_at,
            )
            with self._lock:
                existing = self._drafts_by_ref.get(draft.draft_ref)
                if existing is not None and existing != draft:
                    raise InvalidConnectorResponse("repair draft reference conflict")
                self._drafts_by_ref[draft.draft_ref] = draft
                self._draft_owners[draft.draft_ref] = scope_key
            return draft.model_copy(deep=True)
        except (KeyError, ValidationError) as exc:
            raise ValueError("unsupported issue code") from exc

    def create_repair_ticket(self, *, scope: SupportScope, draft_ref: str, idempotency_key: str) -> RepairTicket:
        if not isinstance(draft_ref, str):
            raise NotFound("repair draft not found")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
            raise ValueError("invalid idempotency key")
        scope_key = self._scope_key(scope)
        with self._lock:
            draft = self._drafts_by_ref.get(draft_ref)
            if draft is None or self._draft_owners.get(draft_ref) != scope_key:
                raise NotFound("repair draft not found")
        self._require_device(scope, draft.device_ref)
        scoped_idempotency_key = (*scope_key, idempotency_key)
        canonical = json.dumps(
            draft.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(
            ("\n".join((*scope_key, idempotency_key, canonical))).encode()
        ).hexdigest()
        with self._lock:
            existing = self._tickets_by_key.get(scoped_idempotency_key)
            if existing is not None:
                existing_digest, ticket = existing
                if existing_digest != digest:
                    raise IdempotencyConflict("idempotency key payload conflict")
                if self._write_states.get(scoped_idempotency_key) == "uncertain":
                    raise UncertainWrite("write outcome is uncertain; lookup required")
                return ticket.model_copy(deep=True)
            if self._failure_modes.get("create_repair_ticket") == "timeout":
                raise ConnectorTimeout("connector timed out")
            if self._failure_modes.get("create_repair_ticket") == "permission":
                raise PermissionDenied("connector permission denied")
            ticket = RepairTicket(
                ticket_id=f"R-{digest[:20]}",
                draft_ref=draft.draft_ref,
                device_ref=draft.device_ref,
                issue_code=draft.issue_code,
                status="created",
                created_at=self._clock(),
            )
            self._tickets_by_key[scoped_idempotency_key] = (digest, ticket)
            self._tickets_by_id[ticket.ticket_id] = ticket
            self._ticket_owners[ticket.ticket_id] = scope_key
            if (
                self._failure_modes.get("create_repair_ticket") == "uncertain-write"
                and scoped_idempotency_key not in self._uncertain_reported
            ):
                self._uncertain_reported.add(scoped_idempotency_key)
                self._write_states[scoped_idempotency_key] = "uncertain"
                raise UncertainWrite("write outcome is uncertain; lookup required")
            self._write_states[scoped_idempotency_key] = "succeeded"
            return ticket.model_copy(deep=True)

    def get_repair_ticket_by_idempotency_key(
        self, *, scope: SupportScope, idempotency_key: str
    ) -> RepairTicket | None:
        if self._failure_modes.get("get_repair_ticket_by_idempotency_key") in {
            "timeout",
            "uncertain-write",
        }:
            raise UncertainWrite("idempotency lookup outcome is uncertain")
        if self._failure_modes.get("get_repair_ticket_by_idempotency_key") == "permission":
            raise PermissionDenied("connector permission denied")
        scoped_key = (*self._scope_key(scope), idempotency_key)
        with self._lock:
            found = self._tickets_by_key.get(scoped_key)
            if found is None:
                self._write_states[scoped_key] = "absent"
                return None
            self._write_states[scoped_key] = "succeeded"
            return found[1].model_copy(deep=True)

    def get_repair_ticket(self, *, scope: SupportScope, ticket_id: str) -> RepairTicket:
        self._fail_read("get_repair_ticket")
        with self._lock:
            ticket = self._tickets_by_id.get(ticket_id)
            if ticket is None or self._ticket_owners.get(ticket_id) != self._scope_key(scope):
                raise NotFound("repair ticket not found")
            return ticket.model_copy(deep=True)

    def search_knowledge(self, *, scope: SupportScope, query: str, limit: int = 5) -> tuple[KnowledgeHit, ...]:
        self._fail_read("search_knowledge")
        self._scope_key(scope)
        if not isinstance(query, str) or not query.strip() or not 1 <= limit <= 20:
            raise ValueError("invalid knowledge search")
        terms = frozenset(query.lower().split())
        articles = (
            ("kb-apple-charge", "Apple charging checks", "Check the cable, adapter, and charging port."),
            ("kb-lenovo-battery", "Lenovo battery diagnostics", "Run battery diagnostics and inspect charging settings."),
            ("kb-repair", "Preparing a repair", "Back up data before a depot repair."),
        )
        hits = []
        for article_id, title, snippet in articles:
            words = frozenset((title + " " + snippet).lower().replace(",", "").split())
            overlap = len(terms & words)
            score = min(1.0, 0.25 + overlap * 0.25)
            hits.append(KnowledgeHit(article_id=article_id, title=title, snippet=snippet, score=score))
        return tuple(sorted(hits, key=lambda hit: (-hit.score, hit.article_id))[:limit])

    def request_human_handoff(self, *, scope: SupportScope, reason_code: str, summary: str) -> HandoffReceipt:
        self._fail_read("request_human_handoff")
        scope_key = self._scope_key(scope)
        digest = hashlib.sha256(("\n".join((*scope_key, reason_code, summary))).encode()).hexdigest()
        return HandoffReceipt(
            handoff_id=f"H-{digest[:20]}",
            status="requested",
            reason_code=reason_code,
            created_at=self._clock(),
        )
