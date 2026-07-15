"""Persistence contracts and a thread-safe in-memory case repository."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from math import isfinite
from threading import RLock
from types import MappingProxyType
from typing import Any, Iterator, Mapping, Protocol, TypeAlias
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


class InvalidPayload(ValueError):
    """Raised when repository JSON contains a non-JSON value."""


class IdempotencyConflict(CaseStoreError):
    """Raised when a non-empty idempotency key has already been used."""


class RecordConflict(CaseStoreError):
    """Raised when a child record has already left its mutable state."""


JsonScalar: TypeAlias = str | int | float | bool | None


class FrozenJsonMapping(Mapping[str, Any]):
    """Recursively immutable JSON object snapshot."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, Any]) -> None:
        frozen = freeze_json(values)
        if not isinstance(frozen, FrozenJsonMapping):
            raise InvalidPayload("FrozenJsonMapping requires a JSON object")
        object.__setattr__(self, "_values", MappingProxyType(dict(frozen._values)))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("FrozenJsonMapping is immutable")

    def __getitem__(self, key: str) -> Any:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __deepcopy__(self, memo: dict[int, Any]) -> "FrozenJsonMapping":
        return self

    def __repr__(self) -> str:
        return f"FrozenJsonMapping({self._values!r})"


JsonValue: TypeAlias = JsonScalar | FrozenJsonMapping | tuple["JsonValue", ...]


def _frozen_json_mapping(values: dict[str, JsonValue]) -> FrozenJsonMapping:
    instance = object.__new__(FrozenJsonMapping)
    object.__setattr__(instance, "_values", MappingProxyType(values.copy()))
    return instance


def freeze_json(value: Any, *, _active: set[int] | None = None) -> JsonValue:
    """Validate and recursively freeze a JSON value."""

    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not isfinite(value):
            raise InvalidPayload("JSON numbers must be finite")
        return value
    if not isinstance(value, (Mapping, list, tuple)):
        raise InvalidPayload(f"unsupported JSON value: {type(value).__name__}")

    active = set() if _active is None else _active
    identity = id(value)
    if identity in active:
        raise InvalidPayload("cyclic JSON values are not supported")
    active.add(identity)
    try:
        if isinstance(value, Mapping):
            frozen: dict[str, JsonValue] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise InvalidPayload("JSON object keys must be strings")
                frozen[key] = freeze_json(item, _active=active)
            return _frozen_json_mapping(frozen)
        return tuple(freeze_json(item, _active=active) for item in value)
    finally:
        active.remove(identity)


def freeze_json_object(value: Mapping[str, Any]) -> FrozenJsonMapping:
    frozen = freeze_json(value)
    if not isinstance(frozen, FrozenJsonMapping):
        raise InvalidPayload("repository payload must be a JSON object")
    return frozen


def thaw_json(value: JsonValue) -> Any:
    """Convert an immutable JSON snapshot to plain JSON containers."""

    if isinstance(value, Mapping):
        return {key: thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    return value


def validate_idempotency_key(value: str | None) -> None:
    if value is not None and (not isinstance(value, str) or not value):
        raise ValueError("idempotency key must be a non-empty string")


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
    payload: Mapping[str, JsonValue]
    created_at: datetime


@dataclass(frozen=True)
class ToolRunRecord:
    tool_run_id: str
    case_id: str
    tenant_id: str
    tool_name: str
    status: str
    arguments: Mapping[str, JsonValue]
    result: Mapping[str, JsonValue] | None
    idempotency_key: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    case_id: str
    tenant_id: str
    status: str
    details: Mapping[str, JsonValue]
    decision: Mapping[str, JsonValue] | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ApprovalConfirmationRecord:
    confirmation_id: str
    proposal_id: str
    case_id: str
    tenant_id: str
    details: Mapping[str, JsonValue]
    created_at: datetime


@dataclass(frozen=True)
class AuditEntry:
    audit_id: str
    case_id: str
    tenant_id: str
    action: str
    details: Mapping[str, JsonValue]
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
        payload: Mapping[str, Any],
        tenant_id: str | None = None,
    ) -> CaseRecord: ...
    def list_events(self, case_id: str, *, tenant_id: str | None = None) -> list[CaseEvent]: ...
    def create_tool_run(self, case_id: str, *, expected_version: int, tool_name: str,
                        arguments: Mapping[str, Any], idempotency_key: str | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord: ...
    def get_tool_run(self, case_id: str, tool_run_id: str, *, tenant_id: str | None = None) -> ToolRunRecord: ...
    def list_tool_runs(self, case_id: str, *, tenant_id: str | None = None) -> list[ToolRunRecord]: ...
    def update_tool_run(self, case_id: str, tool_run_id: str, *, expected_version: int,
                        status: str, result: Mapping[str, Any] | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord: ...
    def create_approval(self, case_id: str, *, expected_version: int,
                        details: Mapping[str, Any], tenant_id: str | None = None,
                        approval_id: str | None = None) -> ApprovalRecord: ...
    def get_approval(self, case_id: str, approval_id: str, *, tenant_id: str | None = None) -> ApprovalRecord: ...
    def list_approvals(self, case_id: str, *, tenant_id: str | None = None) -> list[ApprovalRecord]: ...
    def append_approval_confirmation(self, case_id: str, proposal_id: str, *, expected_version: int,
                        details: Mapping[str, Any], tenant_id: str | None = None,
                        confirmation_id: str | None = None) -> ApprovalConfirmationRecord: ...
    def get_approval_confirmation(self, case_id: str, confirmation_id: str, *, tenant_id: str | None = None) -> ApprovalConfirmationRecord: ...
    def list_approval_confirmations(self, case_id: str, *, tenant_id: str | None = None) -> list[ApprovalConfirmationRecord]: ...
    def update_approval(self, case_id: str, approval_id: str, *, expected_version: int,
                        status: str, decision: Mapping[str, Any] | None = None,
                        tenant_id: str | None = None) -> ApprovalRecord: ...
    def append_audit_entry(self, case_id: str, *, expected_version: int, action: str,
                           details: Mapping[str, Any], tenant_id: str | None = None) -> AuditEntry: ...
    def list_audit_entries(self, case_id: str, *, tenant_id: str | None = None) -> list[AuditEntry]: ...


class InMemoryCaseStore:
    """Small deterministic repository for tests and local execution."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._cases: dict[str, CaseRecord] = {}
        self._events: dict[str, list[CaseEvent]] = {}
        self._tool_runs: dict[str, list[ToolRunRecord]] = {}
        self._approvals: dict[str, list[ApprovalRecord]] = {}
        self._approval_confirmations: dict[str, list[ApprovalConfirmationRecord]] = {}
        self._audit_entries: dict[str, list[AuditEntry]] = {}
        self._idempotency_keys: set[str] = set()

    def create_case(self, *, tenant_id: str, customer_ref: str) -> CaseRecord:
        now = _now()
        record = CaseRecord(str(uuid4()), tenant_id, customer_ref, CaseState.NEW, 0, now, now)
        with self._lock:
            if record.case_id in self._cases:
                raise RecordConflict(f"case id already exists: {record.case_id}")
            self._cases[record.case_id] = record
            self._events[record.case_id] = []
            self._tool_runs[record.case_id] = []
            self._approvals[record.case_id] = []
            self._approval_confirmations[record.case_id] = []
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
                     payload: Mapping[str, Any], tenant_id: str | None = None) -> CaseRecord:
        frozen_payload = freeze_json_object(payload)
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            now = _now()
            new_version = case.version + 1
            event_id = self._unique_id(self._events[case_id], "event_id")
            event = CaseEvent(event_id, case_id, case.tenant_id, new_version,
                              event_type, frozen_payload, now)
            updated = replace(case, version=new_version, updated_at=now)
            self._events[case_id].append(event)
            self._cases[case_id] = updated
            return deepcopy(updated)

    def list_events(self, case_id: str, *, tenant_id: str | None = None) -> list[CaseEvent]:
        with self._lock:
            self._case(case_id, tenant_id)
            return deepcopy(self._events[case_id])

    def create_tool_run(self, case_id: str, *, expected_version: int, tool_name: str,
                        arguments: Mapping[str, Any], idempotency_key: str | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord:
        validate_idempotency_key(idempotency_key)
        frozen_arguments = freeze_json_object(arguments)
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            if idempotency_key is not None and idempotency_key in self._idempotency_keys:
                raise IdempotencyConflict(
                    f"idempotency key already used: {idempotency_key}"
                )
            now = _now()
            tool_run_id = self._unique_id(self._tool_runs[case_id], "tool_run_id")
            record = ToolRunRecord(tool_run_id, case_id, case.tenant_id, tool_name,
                                   "pending", frozen_arguments, None,
                                   idempotency_key, now, now)
            self._tool_runs[case_id].append(record)
            if idempotency_key is not None:
                self._idempotency_keys.add(idempotency_key)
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
                        status: str, result: Mapping[str, Any] | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord:
        frozen_result = None if result is None else freeze_json_object(result)
        with self._lock:
            self._checked_case(case_id, expected_version, tenant_id)
            old = self._find(self._tool_runs[case_id], "tool_run_id", tool_run_id)
            if old.status != "pending" or status not in {"succeeded", "failed"}:
                raise RecordConflict(f"tool run cannot transition {old.status} -> {status}")
            updated = replace(old, status=status, result=frozen_result, updated_at=_now())
            self._replace(self._tool_runs[case_id], old, updated)
            return deepcopy(updated)

    def create_approval(self, case_id: str, *, expected_version: int,
                        details: Mapping[str, Any], tenant_id: str | None = None,
                        approval_id: str | None = None) -> ApprovalRecord:
        frozen_details = freeze_json_object(details)
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            now = _now()
            approval_id = approval_id or self._unique_id(self._approvals[case_id], "approval_id")
            if not isinstance(approval_id,str) or not approval_id or any(x.approval_id == approval_id for x in self._approvals[case_id]): raise RecordConflict("approval id already exists")
            record = ApprovalRecord(approval_id, case_id, case.tenant_id, "pending",
                                    frozen_details, None, now, now)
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

    def append_approval_confirmation(self, case_id: str, proposal_id: str, *, expected_version: int,
                        details: Mapping[str, Any], tenant_id: str | None = None,
                        confirmation_id: str | None = None) -> ApprovalConfirmationRecord:
        frozen=freeze_json_object(details)
        with self._lock:
            case=self._checked_case(case_id,expected_version,tenant_id)
            self._find(self._approvals[case_id],"approval_id",proposal_id)
            if any(x.proposal_id == proposal_id for x in self._approval_confirmations[case_id]): raise RecordConflict("approval already confirmed")
            confirmation_id=confirmation_id or str(uuid4())
            if not isinstance(confirmation_id,str) or not confirmation_id or any(x.confirmation_id == confirmation_id for x in self._approval_confirmations[case_id]): raise RecordConflict("confirmation id already exists")
            record=ApprovalConfirmationRecord(confirmation_id,proposal_id,case_id,case.tenant_id,frozen,_now())
            self._approval_confirmations[case_id].append(record)
            return deepcopy(record)

    def get_approval_confirmation(self, case_id: str, confirmation_id: str, *, tenant_id: str | None = None) -> ApprovalConfirmationRecord:
        with self._lock:
            self._case(case_id,tenant_id)
            return deepcopy(self._find(self._approval_confirmations[case_id],"confirmation_id",confirmation_id))

    def list_approval_confirmations(self, case_id: str, *, tenant_id: str | None = None) -> list[ApprovalConfirmationRecord]:
        with self._lock:
            self._case(case_id,tenant_id)
            return deepcopy(self._approval_confirmations[case_id])

    def update_approval(self, case_id: str, approval_id: str, *, expected_version: int,
                        status: str, decision: Mapping[str, Any] | None = None,
                        tenant_id: str | None = None) -> ApprovalRecord:
        frozen_decision = None if decision is None else freeze_json_object(decision)
        with self._lock:
            self._checked_case(case_id, expected_version, tenant_id)
            old = self._find(self._approvals[case_id], "approval_id", approval_id)
            if old.status != "pending" or status not in {"approved", "rejected"}:
                raise RecordConflict(f"approval cannot transition {old.status} -> {status}")
            updated = replace(old, status=status, decision=frozen_decision, updated_at=_now())
            self._replace(self._approvals[case_id], old, updated)
            return deepcopy(updated)

    def append_audit_entry(self, case_id: str, *, expected_version: int, action: str,
                           details: Mapping[str, Any], tenant_id: str | None = None) -> AuditEntry:
        frozen_details = freeze_json_object(details)
        with self._lock:
            case = self._checked_case(case_id, expected_version, tenant_id)
            audit_id = self._unique_id(self._audit_entries[case_id], "audit_id")
            entry = AuditEntry(audit_id, case_id, case.tenant_id, action,
                               frozen_details, _now())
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

    @staticmethod
    def _unique_id(records: list[Any], field: str) -> str:
        value = str(uuid4())
        if any(getattr(record, field) == value for record in records):
            raise RecordConflict(f"generated record id already exists: {value}")
        return value
