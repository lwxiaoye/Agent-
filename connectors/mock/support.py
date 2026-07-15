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
    KnowledgeHit,
    NotFound,
    PermissionDenied,
    RepairDraft,
    RepairTicket,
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
            ("APL-0001", "customer-1"): DeviceSnapshot(
                device_ref="device-apl-0001",
                serial_number="APL-0001",
                manufacturer="Apple",
                model="iPhone 15",
            ),
            ("LEN-0001", "customer-2"): DeviceSnapshot(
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
        self._tickets_by_key: dict[str, tuple[str, RepairTicket]] = {}
        self._tickets_by_id: dict[str, RepairTicket] = {}
        self._uncertain_reported: set[str] = set()

    def _fail_read(self, operation: str) -> None:
        mode = self._failure_modes.get(operation)
        if mode == "timeout":
            raise ConnectorTimeout("connector timed out")
        if mode == "permission":
            raise PermissionDenied("connector permission denied")

    def validate_device(self, *, serial_number: str, customer_ref: str) -> DeviceSnapshot:
        self._fail_read("validate_device")
        device = self._devices.get((serial_number, customer_ref))
        if device is None:
            raise NotFound("device not found")
        return device.model_copy(deep=True)

    def get_warranty_status(self, *, device_ref: str) -> WarrantySnapshot:
        self._fail_read("get_warranty_status")
        warranty = self._warranties.get(device_ref)
        if warranty is None:
            raise NotFound("device not found")
        return warranty.model_copy(deep=True)

    def draft_repair_ticket(self, *, device_ref: str, issue_code: str) -> RepairDraft:
        self._fail_read("draft_repair_ticket")
        if device_ref not in self._warranties:
            raise NotFound("device not found")
        summaries = {
            "NO_CHARGE": "Device does not charge",
            "SCREEN_DAMAGE": "Screen is damaged",
            "BATTERY": "Battery performance issue",
            "OTHER": "Other device issue",
        }
        try:
            return RepairDraft(
                device_ref=device_ref,
                issue_code=issue_code,
                summary=summaries[issue_code],
                created_at=self._clock(),
            )
        except (KeyError, ValidationError) as exc:
            raise ValueError("unsupported issue code") from exc

    def create_repair_ticket(self, *, draft: RepairDraft, idempotency_key: str) -> RepairTicket:
        if not isinstance(draft, RepairDraft):
            raise ValueError("draft must be a RepairDraft")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
            raise ValueError("invalid idempotency key")
        canonical = json.dumps(
            draft.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256((idempotency_key + "\n" + canonical).encode()).hexdigest()
        with self._lock:
            existing = self._tickets_by_key.get(idempotency_key)
            if existing is not None:
                existing_digest, ticket = existing
                if existing_digest != digest:
                    raise IdempotencyConflict("idempotency key payload conflict")
                return ticket.model_copy(deep=True)
            if self._failure_modes.get("create_repair_ticket") == "timeout":
                raise ConnectorTimeout("connector timed out")
            if self._failure_modes.get("create_repair_ticket") == "permission":
                raise PermissionDenied("connector permission denied")
            ticket = RepairTicket(
                ticket_id=f"R-{digest[:20]}",
                device_ref=draft.device_ref,
                issue_code=draft.issue_code,
                status="created",
                created_at=self._clock(),
            )
            self._tickets_by_key[idempotency_key] = (digest, ticket)
            self._tickets_by_id[ticket.ticket_id] = ticket
            if (
                self._failure_modes.get("create_repair_ticket") == "uncertain-write"
                and idempotency_key not in self._uncertain_reported
            ):
                self._uncertain_reported.add(idempotency_key)
                raise UncertainWrite("write outcome is uncertain; retry by idempotency key")
            return ticket.model_copy(deep=True)

    def get_repair_ticket(self, *, ticket_id: str) -> RepairTicket:
        self._fail_read("get_repair_ticket")
        with self._lock:
            ticket = self._tickets_by_id.get(ticket_id)
            if ticket is None:
                raise NotFound("repair ticket not found")
            return ticket.model_copy(deep=True)

    def search_knowledge(self, *, query: str, limit: int = 5) -> tuple[KnowledgeHit, ...]:
        self._fail_read("search_knowledge")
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

    def request_human_handoff(self, *, reason_code: str, summary: str) -> HandoffReceipt:
        self._fail_read("request_human_handoff")
        digest = hashlib.sha256((reason_code + "\n" + summary).encode()).hexdigest()
        return HandoffReceipt(
            handoff_id=f"H-{digest[:20]}",
            status="requested",
            reason_code=reason_code,
            created_at=self._clock(),
        )
