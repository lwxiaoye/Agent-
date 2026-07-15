"""PostgreSQL implementation of the case repository contract."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Callable, Mapping
from uuid import uuid4

from harness.state_machine import CaseState
from harness.store import (
    ApprovalRecord,
    ApprovalConfirmationRecord,
    AuditEntry,
    CaseEvent,
    CaseNotFound,
    CaseRecord,
    FrozenJsonMapping,
    IdempotencyConflict,
    JsonValue,
    RecordNotFound,
    RecordConflict,
    TenantMismatch,
    ToolRunRecord,
    VersionConflict,
    freeze_json_object,
    thaw_json,
    validate_idempotency_key,
)


def _json(value: Mapping[str, Any] | None) -> str | None:
    if value is None:
        return None
    snapshot = freeze_json_object(value)
    return json.dumps(thaw_json(snapshot), ensure_ascii=False, allow_nan=False)


def _snapshot(value: Mapping[str, Any] | None) -> FrozenJsonMapping | None:
    return None if value is None else freeze_json_object(value)


def _is_idempotency_violation(error: Exception) -> bool:
    diagnostic = getattr(error, "diag", None)
    return (
        getattr(error, "sqlstate", None) == "23505"
        and getattr(diagnostic, "constraint_name", None)
        == "uq_tool_runs_idempotency_key"
    )


def _is_primary_key_violation(error: Exception, constraint: str) -> bool:
    diagnostic = getattr(error, "diag", None)
    return (
        getattr(error, "sqlstate", None) == "23505"
        and getattr(diagnostic, "constraint_name", None) == constraint
    )


def _case(row: tuple[Any, ...]) -> CaseRecord:
    return CaseRecord(
        case_id=str(row[0]), tenant_id=row[1], customer_ref=row[2],
        state=CaseState(row[3]), version=row[4], created_at=row[5], updated_at=row[6]
    )


class PostgresCaseStore:
    """Repository using an injected psycopg-compatible connection pool."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    def create_case(self, *, tenant_id: str, customer_ref: str) -> CaseRecord:
        case_id = str(uuid4())
        sql = """
            INSERT INTO cases (case_id, tenant_id, customer_ref)
            VALUES (%s, %s, %s)
            RETURNING case_id, tenant_id, customer_ref, state, version, created_at, updated_at
        """
        return _case(self._write_one(sql, (case_id, tenant_id, customer_ref)))

    def get_case(self, case_id: str, *, tenant_id: str | None = None) -> CaseRecord:
        sql = """
            SELECT case_id, tenant_id, customer_ref, state, version, created_at, updated_at
            FROM cases WHERE case_id = %s
        """
        params: tuple[Any, ...] = (case_id,)
        if tenant_id is not None:
            sql += " AND tenant_id = %s"
            params += (tenant_id,)
        row = self._read_one(sql, params)
        if row is None:
            self._raise_case_lookup(case_id, tenant_id)
        return _case(row)

    def append_event(self, case_id: str, *, expected_version: int, event_type: str,
                     payload: Mapping[str, Any], tenant_id: str | None = None) -> CaseRecord:
        payload_json = _json(payload)
        update_sql = """
            UPDATE cases SET version = version + 1, updated_at = CURRENT_TIMESTAMP
            WHERE case_id = %s AND version = %s
        """
        update_params: tuple[Any, ...] = (case_id, expected_version)
        if tenant_id is not None:
            update_sql += " AND tenant_id = %s"
            update_params += (tenant_id,)
        update_sql += " RETURNING version, tenant_id, customer_ref, state, created_at, updated_at"
        event_id = str(uuid4())
        with self._pool.connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(update_sql, update_params)
                updated = cursor.fetchone()
                if updated is None:
                    cursor.execute("SELECT tenant_id, version FROM cases WHERE case_id = %s", (case_id,))
                    existing = cursor.fetchone()
                    if existing is None:
                        raise CaseNotFound(f"case not found: {case_id}")
                    if tenant_id is not None and existing[0] != tenant_id:
                        raise TenantMismatch(
                            f"case {case_id} does not belong to tenant {tenant_id}"
                        )
                    raise VersionConflict(
                        f"case {case_id} version is {existing[1]}, expected {expected_version}"
                    )
                version, actual_tenant, customer_ref, state, created_at, updated_at = updated
                cursor.execute(
                    """
                    INSERT INTO case_events
                        (event_id, case_id, tenant_id, sequence, event_type, payload)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                    RETURNING event_id, case_id, tenant_id, sequence,
                              event_type, payload, created_at
                    """,
                    (event_id, case_id, actual_tenant, version, event_type, payload_json),
                )
        return CaseRecord(case_id, actual_tenant, customer_ref, CaseState(state),
                          version, created_at, updated_at)

    def list_events(self, case_id: str, *, tenant_id: str | None = None) -> list[CaseEvent]:
        self.get_case(case_id, tenant_id=tenant_id)
        rows = self._read_all(
            """SELECT event_id, case_id, tenant_id, sequence, event_type, payload, created_at
               FROM case_events WHERE case_id = %s ORDER BY sequence""",
            (case_id,),
        )
        return [CaseEvent(str(r[0]), str(r[1]), r[2], r[3], r[4], _snapshot(r[5]), r[6]) for r in rows]

    def create_tool_run(self, case_id: str, *, expected_version: int, tool_name: str,
                        arguments: Mapping[str, Any], idempotency_key: str | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord:
        validate_idempotency_key(idempotency_key)
        arguments_json = _json(arguments)
        try:
            row = self._checked_write_one(
                case_id, expected_version, tenant_id,
                """INSERT INTO tool_runs
                       (tool_run_id, case_id, tenant_id, tool_name, status, arguments, idempotency_key)
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
                   RETURNING tool_run_id, case_id, tenant_id, tool_name, status, arguments,
                             result, idempotency_key, created_at, updated_at""",
                lambda actual_tenant: (
                    str(uuid4()), case_id, actual_tenant, tool_name, "pending",
                    arguments_json, idempotency_key,
                ),
            )
        except Exception as exc:
            if _is_idempotency_violation(exc):
                raise IdempotencyConflict(
                    f"idempotency key already used: {idempotency_key}"
                ) from exc
            if _is_primary_key_violation(exc, "tool_runs_pkey"):
                raise RecordConflict("generated tool run id already exists") from exc
            raise
        return self._tool_run(row)

    def get_tool_run(self, case_id: str, tool_run_id: str, *, tenant_id: str | None = None) -> ToolRunRecord:
        self.get_case(case_id, tenant_id=tenant_id)
        row = self._read_one(
            """SELECT tool_run_id, case_id, tenant_id, tool_name, status, arguments,
                      result, idempotency_key, created_at, updated_at
               FROM tool_runs WHERE case_id = %s AND tool_run_id = %s""",
            (case_id, tool_run_id),
        )
        if row is None:
            raise RecordNotFound(f"tool run not found: {tool_run_id}")
        return self._tool_run(row)

    def list_tool_runs(self, case_id: str, *, tenant_id: str | None = None) -> list[ToolRunRecord]:
        self.get_case(case_id, tenant_id=tenant_id)
        rows = self._read_all(
            """SELECT tool_run_id, case_id, tenant_id, tool_name, status, arguments,
                      result, idempotency_key, created_at, updated_at
               FROM tool_runs WHERE case_id = %s ORDER BY created_at""", (case_id,)
        )
        return [self._tool_run(row) for row in rows]

    def update_tool_run(self, case_id: str, tool_run_id: str, *, expected_version: int,
                        status: str, result: Mapping[str, Any] | None = None,
                        tenant_id: str | None = None) -> ToolRunRecord:
        result_json = _json(result)
        if status not in {"succeeded", "failed"}:
            raise RecordConflict(f"invalid tool run terminal status: {status}")
        row = self._checked_write_one(
            case_id, expected_version, tenant_id,
            """UPDATE tool_runs SET status = %s, result = %s::jsonb,
                      updated_at = CURRENT_TIMESTAMP
               WHERE case_id = %s AND tool_run_id = %s AND status = 'pending'
               RETURNING tool_run_id, case_id, tenant_id, tool_name, status, arguments,
                         result, idempotency_key, created_at, updated_at""",
            lambda _tenant: (status, result_json, case_id, tool_run_id),
            on_missing=lambda cursor, actual_tenant: self._diagnose_tool_run_update(
                cursor, case_id, actual_tenant, tool_run_id
            ),
        )
        return self._tool_run(row)

    def create_approval(self, case_id: str, *, expected_version: int,
                        details: Mapping[str, Any], tenant_id: str | None = None,
                        approval_id: str | None = None) -> ApprovalRecord:
        details_json = _json(details)
        try:
            row = self._checked_write_one(
                case_id, expected_version, tenant_id,
                """INSERT INTO approvals
                       (approval_id, case_id, tenant_id, status, details)
                   VALUES (%s, %s, %s, %s, %s::jsonb)
                   RETURNING approval_id, case_id, tenant_id, status, details, decision,
                             created_at, updated_at""",
                lambda actual_tenant: (
                    approval_id or str(uuid4()), case_id, actual_tenant, "pending", details_json
                ),
            )
        except Exception as exc:
            if _is_primary_key_violation(exc, "approvals_pkey"):
                raise RecordConflict("generated approval id already exists") from exc
            raise
        return self._approval(row)

    def get_approval(self, case_id: str, approval_id: str, *, tenant_id: str | None = None) -> ApprovalRecord:
        self.get_case(case_id, tenant_id=tenant_id)
        row = self._read_one(
            """SELECT approval_id, case_id, tenant_id, status, details, decision,
                      created_at, updated_at
               FROM approvals WHERE case_id = %s AND approval_id = %s""",
            (case_id, approval_id),
        )
        if row is None:
            raise RecordNotFound(f"approval not found: {approval_id}")
        return self._approval(row)

    def list_approvals(self, case_id: str, *, tenant_id: str | None = None) -> list[ApprovalRecord]:
        self.get_case(case_id, tenant_id=tenant_id)
        rows = self._read_all(
            """SELECT approval_id, case_id, tenant_id, status, details, decision,
                      created_at, updated_at
               FROM approvals WHERE case_id = %s ORDER BY created_at""", (case_id,)
        )
        return [self._approval(row) for row in rows]

    def append_approval_confirmation(self, case_id: str, proposal_id: str, *, expected_version: int,
                        details: Mapping[str, Any], tenant_id: str | None = None,
                        confirmation_id: str | None = None) -> ApprovalConfirmationRecord:
        details_json=_json(details); confirmation_id=confirmation_id or str(uuid4())
        try:
            row=self._checked_write_one(case_id,expected_version,tenant_id,
                """INSERT INTO approval_confirmations
                       (confirmation_id, proposal_id, case_id, tenant_id, details)
                   VALUES (%s, %s, %s, %s, %s::jsonb)
                   RETURNING confirmation_id, proposal_id, case_id, tenant_id, details, created_at""",
                lambda actual_tenant:(confirmation_id,proposal_id,case_id,actual_tenant,details_json))
        except Exception as exc:
            if (_is_primary_key_violation(exc,"approval_confirmations_pkey")
                    or _is_primary_key_violation(exc,"uq_approval_confirmations_proposal")):
                raise RecordConflict("approval already confirmed") from exc
            raise
        return self._approval_confirmation(row)

    def get_approval_confirmation(self, case_id: str, confirmation_id: str, *, tenant_id: str | None = None) -> ApprovalConfirmationRecord:
        self.get_case(case_id,tenant_id=tenant_id)
        row=self._read_one("""SELECT confirmation_id, proposal_id, case_id, tenant_id, details, created_at
            FROM approval_confirmations WHERE case_id = %s AND confirmation_id = %s""",(case_id,confirmation_id))
        if row is None: raise RecordNotFound(f"approval confirmation not found: {confirmation_id}")
        return self._approval_confirmation(row)

    def list_approval_confirmations(self, case_id: str, *, tenant_id: str | None = None) -> list[ApprovalConfirmationRecord]:
        self.get_case(case_id,tenant_id=tenant_id)
        rows=self._read_all("""SELECT confirmation_id, proposal_id, case_id, tenant_id, details, created_at
            FROM approval_confirmations WHERE case_id = %s ORDER BY created_at""",(case_id,))
        return [self._approval_confirmation(row) for row in rows]

    def update_approval(self, case_id: str, approval_id: str, *, expected_version: int,
                        status: str, decision: Mapping[str, Any] | None = None,
                        tenant_id: str | None = None) -> ApprovalRecord:
        decision_json = _json(decision)
        if status not in {"approved", "rejected"}:
            raise RecordConflict(f"invalid approval terminal status: {status}")
        row = self._checked_write_one(
            case_id, expected_version, tenant_id,
            """UPDATE approvals SET status = %s, decision = %s::jsonb,
                      updated_at = CURRENT_TIMESTAMP
               WHERE case_id = %s AND approval_id = %s AND status = 'pending'
               RETURNING approval_id, case_id, tenant_id, status, details, decision,
                         created_at, updated_at""",
            lambda _tenant: (status, decision_json, case_id, approval_id),
            on_missing=lambda cursor, actual_tenant: self._diagnose_approval_update(
                cursor, case_id, actual_tenant, approval_id
            ),
        )
        return self._approval(row)

    def append_audit_entry(self, case_id: str, *, expected_version: int, action: str,
                           details: Mapping[str, Any], tenant_id: str | None = None) -> AuditEntry:
        details_json = _json(details)
        try:
            row = self._checked_write_one(
                case_id, expected_version, tenant_id,
                """INSERT INTO audit_entries (audit_id, case_id, tenant_id, action, details)
                   VALUES (%s, %s, %s, %s, %s::jsonb)
                   RETURNING audit_id, case_id, tenant_id, action, details, created_at""",
                lambda actual_tenant: (
                    str(uuid4()), case_id, actual_tenant, action, details_json
                ),
            )
        except Exception as exc:
            if _is_primary_key_violation(exc, "audit_entries_pkey"):
                raise RecordConflict("generated audit id already exists") from exc
            raise
        return AuditEntry(str(row[0]), str(row[1]), row[2], row[3], _snapshot(row[4]), row[5])

    def list_audit_entries(self, case_id: str, *, tenant_id: str | None = None) -> list[AuditEntry]:
        self.get_case(case_id, tenant_id=tenant_id)
        rows = self._read_all(
            """SELECT audit_id, case_id, tenant_id, action, details, created_at
               FROM audit_entries WHERE case_id = %s ORDER BY created_at""", (case_id,)
        )
        return [AuditEntry(str(r[0]), str(r[1]), r[2], r[3], _snapshot(r[4]), r[5]) for r in rows]

    def _checked_write_one(
        self,
        case_id: str,
        expected_version: int,
        tenant_id: str | None,
        sql: str,
        params_for_tenant: Callable[[str], tuple[Any, ...]],
        *,
        on_missing: Callable[[Any, str], None] | None = None,
    ) -> tuple[Any, ...]:
        lock_sql = """
            SELECT tenant_id, version FROM cases
            WHERE case_id = %s AND version = %s
        """
        lock_params: tuple[Any, ...] = (case_id, expected_version)
        if tenant_id is not None:
            lock_sql += " AND tenant_id = %s"
            lock_params += (tenant_id,)
        lock_sql += " FOR UPDATE"

        with self._pool.connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(lock_sql, lock_params)
                case_row = cursor.fetchone()
                if case_row is None:
                    cursor.execute(
                        """SELECT tenant_id, version FROM cases
                           WHERE case_id = %s FOR UPDATE""",
                        (case_id,),
                    )
                    existing = cursor.fetchone()
                    if existing is None:
                        raise CaseNotFound(f"case not found: {case_id}")
                    if tenant_id is not None and existing[0] != tenant_id:
                        raise TenantMismatch(
                            f"case {case_id} does not belong to tenant {tenant_id}"
                        )
                    raise VersionConflict(
                        f"case {case_id} version is {existing[1]}, "
                        f"expected {expected_version}"
                    )
                cursor.execute(sql, params_for_tenant(case_row[0]))
                row = cursor.fetchone()
                if row is None:
                    if on_missing is not None:
                        on_missing(cursor, case_row[0])
                    raise RuntimeError("write returned no record")
        return row

    @staticmethod
    def _diagnose_tool_run_update(
        cursor: Any, case_id: str, tenant_id: str, tool_run_id: str
    ) -> None:
        cursor.execute(
            """SELECT status FROM tool_runs
               WHERE case_id = %s AND tenant_id = %s AND tool_run_id = %s""",
            (case_id, tenant_id, tool_run_id),
        )
        existing = cursor.fetchone()
        if existing is None:
            raise RecordNotFound(f"tool run not found: {tool_run_id}")
        raise RecordConflict(
            f"tool run is no longer pending: {tool_run_id} ({existing[0]})"
        )

    @staticmethod
    def _diagnose_approval_update(
        cursor: Any, case_id: str, tenant_id: str, approval_id: str
    ) -> None:
        cursor.execute(
            """SELECT status FROM approvals
               WHERE case_id = %s AND tenant_id = %s AND approval_id = %s""",
            (case_id, tenant_id, approval_id),
        )
        existing = cursor.fetchone()
        if existing is None:
            raise RecordNotFound(f"approval not found: {approval_id}")
        raise RecordConflict(
            f"approval is no longer pending: {approval_id} ({existing[0]})"
        )

    def _raise_case_lookup(self, case_id: str, tenant_id: str | None) -> None:
        if tenant_id is not None:
            row = self._read_one("SELECT tenant_id FROM cases WHERE case_id = %s", (case_id,))
            if row is not None:
                raise TenantMismatch(f"case {case_id} does not belong to tenant {tenant_id}")
        raise CaseNotFound(f"case not found: {case_id}")

    def _read_one(self, sql: str, params: tuple[Any, ...]) -> tuple[Any, ...] | None:
        with self._pool.connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchone()

    def _read_all(self, sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        with self._pool.connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchall()

    def _write_one(self, sql: str, params: tuple[Any, ...], *,
                   allow_missing: bool = False) -> tuple[Any, ...] | None:
        with self._pool.connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                row = cursor.fetchone()
                if row is None and not allow_missing:
                    raise RuntimeError("write returned no record")
        return row

    @staticmethod
    def _tool_run(row: tuple[Any, ...]) -> ToolRunRecord:
        return ToolRunRecord(str(row[0]), str(row[1]), row[2], row[3], row[4],
                             _snapshot(row[5]), _snapshot(row[6]), row[7], row[8], row[9])

    @staticmethod
    def _approval(row: tuple[Any, ...]) -> ApprovalRecord:
        return ApprovalRecord(str(row[0]), str(row[1]), row[2], row[3],
                              _snapshot(row[4]), _snapshot(row[5]), row[6], row[7])

    @staticmethod
    def _approval_confirmation(row: tuple[Any, ...]) -> ApprovalConfirmationRecord:
        return ApprovalConfirmationRecord(str(row[0]),str(row[1]),str(row[2]),row[3],_snapshot(row[4]),row[5])
