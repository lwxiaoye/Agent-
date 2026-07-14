from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import json

import pytest

from harness.state_machine import CaseState
from harness.store import CaseNotFound, InMemoryCaseStore, TenantMismatch, VersionConflict


def test_events_are_append_only_and_advance_version():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    updated = store.append_event(
        case.case_id,
        expected_version=0,
        event_type="customer_message",
        payload={"message": "iPhone 无法充电"},
    )
    store.append_event(
        case.case_id,
        expected_version=1,
        event_type="agent_message",
        payload={"message": "check cable"},
    )

    assert updated.version == 1
    assert [event.event_type for event in store.list_events(case.case_id)] == [
        "customer_message",
        "agent_message",
    ]


def test_stale_case_version_is_rejected():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    store.append_event(case.case_id, expected_version=0, event_type="first", payload={})

    with pytest.raises(VersionConflict):
        store.append_event(case.case_id, expected_version=0, event_type="stale", payload={})


def test_records_and_nested_payloads_are_defensive_copies():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    payload = {"nested": {"items": ["original"]}}
    store.append_event(case.case_id, expected_version=0, event_type="message", payload=payload)
    payload["nested"]["items"].append("caller mutation")

    returned = store.list_events(case.case_id)
    returned[0].payload["nested"]["items"].append("returned mutation")

    assert store.list_events(case.case_id)[0].payload == {"nested": {"items": ["original"]}}


def test_non_event_writes_check_but_do_not_advance_version():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    tool_run = store.create_tool_run(
        case.case_id,
        expected_version=0,
        tool_name="warranty_lookup",
        arguments={"serial": "abc"},
        idempotency_key="lookup-1",
    )
    approval = store.create_approval(
        case.case_id,
        expected_version=0,
        details={"repair": "battery"},
    )
    store.append_audit_entry(
        case.case_id,
        expected_version=0,
        action="approval_requested",
        details={"approval_id": approval.approval_id},
    )

    assert store.get_case(case.case_id).version == 0
    assert store.update_tool_run(
        case.case_id,
        tool_run.tool_run_id,
        expected_version=0,
        status="succeeded",
        result={"covered": True},
    ).status == "succeeded"
    assert store.update_approval(
        case.case_id,
        approval.approval_id,
        expected_version=0,
        status="approved",
        decision={"actor": "customer"},
    ).status == "approved"
    assert store.get_case(case.case_id).version == 0

    with pytest.raises(VersionConflict):
        store.create_tool_run(
            case.case_id,
            expected_version=1,
            tool_name="repair_create",
            arguments={},
        )


def test_case_lookup_enforces_existence_and_tenant_isolation():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="tenant-a", customer_ref="customer-1")

    with pytest.raises(CaseNotFound):
        store.get_case("missing")
    with pytest.raises(TenantMismatch):
        store.get_case(case.case_id, tenant_id="tenant-b")
    with pytest.raises(TenantMismatch):
        store.list_events(case.case_id, tenant_id="tenant-b")


def test_concurrent_event_appends_allow_only_one_writer_per_version():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")

    def append(index):
        try:
            store.append_event(
                case.case_id,
                expected_version=0,
                event_type=f"event-{index}",
                payload={},
            )
            return "ok"
        except VersionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(append, range(8)))

    assert outcomes.count("ok") == 1
    assert outcomes.count("conflict") == 7
    assert store.get_case(case.case_id).version == 1
    assert len(store.list_events(case.case_id)) == 1


def test_case_defaults_to_new_state():
    case = InMemoryCaseStore().create_case(tenant_id="demo", customer_ref="customer-1")
    assert case.state is CaseState.NEW


class FakeCursor:
    def __init__(self, connection):
        self.connection = connection
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params):
        self.connection.calls.append((" ".join(sql.split()), params))
        if sql.lstrip().startswith("UPDATE cases SET version = version + 1"):
            self._result = self.connection.update_result
        elif sql.lstrip().startswith("SELECT tenant_id, version FROM cases"):
            self._result = self.connection.exists_result
        elif sql.lstrip().startswith("INSERT INTO case_events"):
            if self.connection.fail_insert:
                raise RuntimeError("insert failed")
            self._result = self.connection.event_result

    def fetchone(self):
        return self._result


class FakeConnection:
    def __init__(self, *, update_result=None, exists_result=None, fail_insert=False):
        if update_result is None:
            now = datetime.now(timezone.utc)
            update_result = (1, "demo", "customer-1", "new", now, now)
        self.update_result = update_result
        self.exists_result = exists_result
        self.fail_insert = fail_insert
        self.event_result = (
            "event-1",
            "case-1",
            "demo",
            1,
            "customer_message",
            {"message": "hello"},
            None,
        )
        self.calls = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _ConnectionContext:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self.connection

    def __exit__(self, *args):
        return False


class FakePool:
    def __init__(self, connection):
        self._connection = connection

    def connection(self):
        return _ConnectionContext(self._connection)


NON_EVENT_WRITES = (
    "create_tool_run",
    "update_tool_run",
    "create_approval",
    "update_approval",
    "append_audit_entry",
)


def _invoke_non_event_write(store, operation):
    if operation == "create_tool_run":
        return store.create_tool_run(
            "case-1", expected_version=0, tool_name="lookup", arguments={"serial": "abc"}
        )
    if operation == "update_tool_run":
        return store.update_tool_run(
            "case-1", "tool-1", expected_version=0, status="succeeded", result={"ok": True}
        )
    if operation == "create_approval":
        return store.create_approval("case-1", expected_version=0, details={"repair": "battery"})
    if operation == "update_approval":
        return store.update_approval(
            "case-1", "approval-1", expected_version=0, status="approved",
            decision={"actor": "customer"},
        )
    return store.append_audit_entry(
        "case-1", expected_version=0, action="approval_requested", details={"source": "runtime"}
    )


class TransactionCursor:
    def __init__(self, connection):
        self.connection = connection
        self._result = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params):
        normalized = " ".join(sql.split())
        self.connection.pool.executions.append((self.connection.identity, normalized, params))
        now = datetime.now(timezone.utc)
        if normalized.startswith("SELECT case_id, tenant_id"):
            self._result = (
                "case-1", "demo", "customer-1", "new",
                self.connection.pool.case_version, now, now,
            )
        elif normalized.startswith("SELECT tenant_id, version"):
            if "AND version = %s" in normalized:
                self._result = self.connection.pool.lock_result
            else:
                self._result = self.connection.pool.diagnosis_result
        elif normalized.startswith(("INSERT INTO", "UPDATE tool_runs", "UPDATE approvals")):
            if self.connection.pool.fail_dml:
                raise RuntimeError("child write failed")
            if "tool_runs" in normalized:
                self._result = (
                    "tool-1", "case-1", "demo", "lookup", "pending", {}, None,
                    None, now, now,
                )
            elif "approvals" in normalized:
                self._result = (
                    "approval-1", "case-1", "demo", "pending", {}, None, now, now,
                )
            else:
                self._result = ("audit-1", "case-1", "demo", "action", {}, now)

    def fetchone(self):
        return self._result


class TransactionConnection:
    def __init__(self, pool, identity):
        self.pool = pool
        self.identity = identity
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return TransactionCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class TransactionAwarePool:
    def __init__(self, *, case_version=0, lock_result=("demo", 0),
                 diagnosis_result=("demo", 0), fail_dml=False):
        self.case_version = case_version
        self.lock_result = lock_result
        self.diagnosis_result = diagnosis_result
        self.fail_dml = fail_dml
        self.connections = []
        self.executions = []

    def connection(self):
        connection = TransactionConnection(self, len(self.connections) + 1)
        self.connections.append(connection)
        return _ConnectionContext(connection)


@pytest.mark.parametrize("operation", NON_EVENT_WRITES)
def test_postgres_non_event_write_locks_and_writes_in_one_transaction(operation):
    from harness.postgres_store import PostgresCaseStore

    pool = TransactionAwarePool()
    _invoke_non_event_write(PostgresCaseStore(pool), operation)

    assert len(pool.connections) == 1
    assert pool.connections[0].commits == 1
    assert pool.connections[0].rollbacks == 0
    assert len(pool.executions) == 2
    lock_identity, lock_sql, lock_params = pool.executions[0]
    dml_identity, dml_sql, _ = pool.executions[1]
    assert lock_identity == dml_identity
    assert "SELECT tenant_id, version FROM cases" in lock_sql
    assert "version = %s" in lock_sql
    assert "FOR UPDATE" in lock_sql
    assert lock_params == ("case-1", 0)
    assert dml_sql.startswith(("INSERT INTO", "UPDATE tool_runs", "UPDATE approvals"))


@pytest.mark.parametrize("operation", NON_EVENT_WRITES)
def test_postgres_stale_non_event_write_never_executes_child_dml(operation):
    from harness.postgres_store import PostgresCaseStore

    pool = TransactionAwarePool(
        case_version=1, lock_result=None, diagnosis_result=("demo", 1)
    )

    with pytest.raises(VersionConflict):
        _invoke_non_event_write(PostgresCaseStore(pool), operation)

    assert len(pool.connections) == 1
    assert pool.connections[0].commits == 0
    assert pool.connections[0].rollbacks == 1
    assert all(
        not sql.startswith(("INSERT INTO", "UPDATE tool_runs", "UPDATE approvals"))
        for _, sql, _ in pool.executions
    )


@pytest.mark.parametrize("operation", NON_EVENT_WRITES)
def test_postgres_non_event_write_rolls_back_child_dml_failure(operation):
    from harness.postgres_store import PostgresCaseStore

    pool = TransactionAwarePool(fail_dml=True)

    with pytest.raises(RuntimeError, match="child write failed"):
        _invoke_non_event_write(PostgresCaseStore(pool), operation)

    assert len(pool.connections) == 1
    assert pool.connections[0].commits == 0
    assert pool.connections[0].rollbacks == 1


def test_postgres_append_event_is_parameterized_and_atomic():
    from harness.postgres_store import PostgresCaseStore

    connection = FakeConnection()
    store = PostgresCaseStore(FakePool(connection))

    case = store.append_event(
        "case-1",
        expected_version=0,
        event_type="customer_message",
        payload={"message": "hello"},
    )

    assert case.version == 1
    assert connection.commits == 1
    assert connection.rollbacks == 0
    update_sql, update_params = connection.calls[0]
    insert_sql, insert_params = connection.calls[1]
    assert "WHERE case_id = %s AND version = %s" in update_sql
    assert update_params == ("case-1", 0)
    assert "VALUES (%s, %s, %s, %s, %s, %s::jsonb)" in insert_sql
    assert insert_params[1:5] == ("case-1", "demo", 1, "customer_message")
    assert json.loads(insert_params[5]) == {"message": "hello"}
    assert "hello" not in insert_sql


def test_postgres_append_event_rolls_back_on_insert_failure():
    from harness.postgres_store import PostgresCaseStore

    connection = FakeConnection(fail_insert=True)
    store = PostgresCaseStore(FakePool(connection))

    with pytest.raises(RuntimeError, match="insert failed"):
        store.append_event("case-1", expected_version=0, event_type="message", payload={})

    assert connection.commits == 0
    assert connection.rollbacks == 1


def test_postgres_append_event_distinguishes_conflict_from_missing_case():
    from harness.postgres_store import PostgresCaseStore

    conflict_connection = FakeConnection(exists_result=("demo", 1))
    conflict_connection.update_result = None
    missing_connection = FakeConnection(exists_result=None)
    missing_connection.update_result = None
    conflict = PostgresCaseStore(FakePool(conflict_connection))
    missing = PostgresCaseStore(FakePool(missing_connection))

    with pytest.raises(VersionConflict):
        conflict.append_event("case-1", expected_version=0, event_type="message", payload={})
    with pytest.raises(CaseNotFound):
        missing.append_event("case-1", expected_version=0, event_type="message", payload={})


def test_migration_defines_auditable_schema_without_cascade_deletes():
    sql = (Path(__file__).parents[2] / "migrations" / "001_harness.sql").read_text()
    for table in (
        "cases",
        "case_events",
        "messages",
        "model_runs",
        "tool_runs",
        "approvals",
        "audit_entries",
        "handoffs",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_tool_runs_idempotency_key" in sql
    assert "CREATE INDEX IF NOT EXISTS ix_cases_tenant_state" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_case_events_case_sequence" in sql
    assert "ON DELETE CASCADE" not in sql.upper()
