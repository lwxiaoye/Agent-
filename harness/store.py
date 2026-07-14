"""Persistence contracts and a thread-safe in-memory case repository."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Protocol
from uuid import uuid4

from harness.state_machine import CaseState


class CaseStoreError(RuntimeError):
    """Base class for repository failures."""


class CaseNotFound(CaseStoreError):
    """Raised when a requested case does not exist."""


class TenantMismatch(CaseStoreError):
    """Raised when a case belongs to a different tenant."""


class VersionConflict(CaseStoreError):
    """Raised when optimistic concurrency validation fails."""


class RecordNotFound(CaseStoreError):
    """Raised when a child record does not exist for a case."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class CaseRecord:
    case_id: str
    tenant_id: str
    customer_ref: str
    state: CaseState
    version: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class CaseEvent:
    event_id: str
    case_id: str
    tenant_id: str
    sequence: int
    event_type: str
    payload: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class ToolRunRecord:
    tool_run_id: str
    case_id: str
    tenant_id: str
    tool_name: str
    status: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    idempotency_key: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    case_id: str
    tenant_id: str
    status: str
    details: dict[str, Any]
    decision: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class AuditEntry:
    audit_id: str
    case_id: str
    tenant_id: str
    action: str
    details: dict[str, Any]
    created_at: datetime


class CaseStore(Protocol):
    def create_case(self, *, tenant_id: str, customer_ref: str) -> CaseRecord: ...
    def get_case(self, case_id: str, *, tenant_id: str | None = None) -> CaseRecord: ...
    def append_event(
        self,
        case_id: str,
        *,
        expected_version: int,
        event_type: str,
        payload: dict[str, Any],
        tenant_id: str | None = None,
    ) -> CaseRecord: ...
    def list_events(self, case_id: str, *, tenant_id: str | None = None) -> list[CaseEvent]: ...
    def create_tool_run(self, case_id: str, *, expected_version: int, tool_name: str,
                        arguments: dict[str, Any], idempotency_key: str | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord: ...
    def get_tool_run(self, case_id: str, tool_run_id: str, *, tenant_id: str | None = None) -> ToolRunRecord: ...
    def list_tool_runs(self, case_id: str, *, tenant_id: str | None = None) -> list[ToolRunRecord]: ...
    def update_tool_run(self, case_id: str, tool_run_id: str, *, expected_version: int,
                        status: str, result: dict[str, Any] | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord: ...
    def create_approval(self, case_id: str, *, expected_version: int,
                        details: dict[str, Any], tenant_id: str | None = None) -> ApprovalRecord: ...
    def get_approval(self, case_id: str, approval_id: str, *, tenant_id: str | None = None) -> ApprovalRecord: ...
    def list_approvals(self, case_id: str, *, tenant_id: str | None = None) -> list[ApprovalRecord]: ...
    def update_approval(self, case_id: str, approval_id: str, *, expected_version: int,
                        status: str, decision: dict[str, Any] | None = None,
                        tenant_id: str | None = None) -> ApprovalRecord: ...
    def append_audit_entry(self, case_id: str, *, expected_version: int, action: str,
                           details: dict[str, Any], tenant_id: str | None = None) -> AuditEntry: ...
    def list_audit_entries(self, case_id: str, *, tenant_id: str | None = None) -> list[AuditEntry]: ...


class InMemoryCaseStore:
    """Small deterministic repository for tests and local execution."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._cases: dict[str, CaseRecord] = {}
        self._events: dict[str, list[CaseEvent]] = {}
        self._tool_runs: dict[str, list[ToolRunRecord]] = {}
        self._approvals: dict[str, list[ApprovalRecord]] = {}
        self._audit_entries: dict[str, list[AuditEntry]] = {}

    def create_case(self, *, tenant_id: str, customer_ref: str) -> CaseRecord:
        now = _now()
        record = CaseRecord(str(uuid4()), tenant_id, customer_ref, CaseState.NEW, 0, now, now)
        with self._lock:
            self._cases[record.case_id] = record
            self._events[record.case_id] = []
            self._tool_runs[record.case_id] = []
            self._approvals[record.case_id] = []
            self._audit_entries[record.case_id] = []
            return deepcopy(record)

    def _case(self, case_id: str, tenant_id: str | None = None) -> CaseRecord:
        try:
            case = self._cases[case_id]
        except KeyError as exc:
            raise CaseNotFound(f"case not found: {case_id}") from exc
        if tenant_id is not None and case.tenant_id != tenant_id:
            raise TenantMismatch(f"case {case_id} does not belong to tenant {tenant_id}")
        return case

    def _checked_case(self, case_id: str, expected_version: int,
                      tenant_id: str | None = None) -> CaseRecord:
        case = self._case(case_id, tenant_id)
        if case.version != expected_version:
            raise VersionConflict(
                f"case {case_id} version is {case.version}, expected {expected_version}"
            )
        return case

    def get_case(self, case_id: str, *, tenant_id: str | None = None) -> CaseRecord:
        with self._lock:
            return deepcopy(self._case(case_id, tenant_id))

    def append_event(self, case_id: str, *, expected_version: int, event_type: str,
                     payload: dict[str, Any], tenant_id: str | None = None) -> CaseRecord:
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            now = _now()
            new_version = case.version + 1
            event = CaseEvent(str(uuid4()), case_id, case.tenant_id, new_version,
                              event_type, deepcopy(payload), now)
            updated = replace(case, version=new_version, updated_at=now)
            self._events[case_id].append(event)
            self._cases[case_id] = updated
            return deepcopy(updated)

    def list_events(self, case_id: str, *, tenant_id: str | None = None) -> list[CaseEvent]:
        with self._lock:
            self._case(case_id, tenant_id)
            return deepcopy(self._events[case_id])

    def create_tool_run(self, case_id: str, *, expected_version: int, tool_name: str,
                        arguments: dict[str, Any], idempotency_key: str | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord:
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            now = _now()
            record = ToolRunRecord(str(uuid4()), case_id, case.tenant_id, tool_name,
                                   "pending", deepcopy(arguments), None,
                                   idempotency_key, now, now)
            self._tool_runs[case_id].append(record)
            return deepcopy(record)

    def get_tool_run(self, case_id: str, tool_run_id: str, *, tenant_id: str | None = None) -> ToolRunRecord:
        with self._lock:
            self._case(case_id, tenant_id)
            return deepcopy(self._find(self._tool_runs[case_id], "tool_run_id", tool_run_id))

    def list_tool_runs(self, case_id: str, *, tenant_id: str | None = None) -> list[ToolRunRecord]:
        with self._lock:
            self._case(case_id, tenant_id)
            return deepcopy(self._tool_runs[case_id])

    def update_tool_run(self, case_id: str, tool_run_id: str, *, expected_version: int,
                        status: str, result: dict[str, Any] | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord:
        with self._lock:
            self._checked_case(case_id, expected_version, tenant_id)
            old = self._find(self._tool_runs[case_id], "tool_run_id", tool_run_id)
            updated = replace(old, status=status, result=deepcopy(result), updated_at=_now())
            self._replace(self._tool_runs[case_id], old, updated)
            return deepcopy(updated)

    def create_approval(self, case_id: str, *, expected_version: int,
                        details: dict[str, Any], tenant_id: str | None = None) -> ApprovalRecord:
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            now = _now()
            record = ApprovalRecord(str(uuid4()), case_id, case.tenant_id, "pending",
                                    deepcopy(details), None, now, now)
            self._approvals[case_id].append(record)
            return deepcopy(record)

    def get_approval(self, case_id: str, approval_id: str, *, tenant_id: str | None = None) -> ApprovalRecord:
        with self._lock:
            self._case(case_id, tenant_id)
            return deepcopy(self._find(self._approvals[case_id], "approval_id", approval_id))

    def list_approvals(self, case_id: str, *, tenant_id: str | None = None) -> list[ApprovalRecord]:
        with self._lock:
            self._case(case_id, tenant_id)
            return deepcopy(self._approvals[case_id])

    def update_approval(self, case_id: str, approval_id: str, *, expected_version: int,
                        status: str, decision: dict[str, Any] | None = None,
                        tenant_id: str | None = None) -> ApprovalRecord:
        with self._lock:
            self._checked_case(case_id, expected_version, tenant_id)
            old = self._find(self._approvals[case_id], "approval_id", approval_id)
            updated = replace(old, status=status, decision=deepcopy(decision), updated_at=_now())
            self._replace(self._approvals[case_id], old, updated)
            return deepcopy(updated)

    def append_audit_entry(self, case_id: str, *, expected_version: int, action: str,
                           details: dict[str, Any], tenant_id: str | None = None) -> AuditEntry:
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            entry = AuditEntry(str(uuid4()), case_id, case.tenant_id, action,
                               deepcopy(details), _now())
            self._audit_entries[case_id].append(entry)
            return deepcopy(entry)

    def list_audit_entries(self, case_id: str, *, tenant_id: str | None = None) -> list[AuditEntry]:
        with self._lock:
            self._case(case_id, tenant_id)
            return deepcopy(self._audit_entries[case_id])

    @staticmethod
    def _find(records: list[Any], field: str, value: str) -> Any:
        for record in records:
            if getattr(record, field) == value:
                return record
        raise RecordNotFound(f"record not found: {value}")

    @staticmethod
    def _replace(records: list[Any], old: Any, new: Any) -> None:
        records[records.index(old)] = new
