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
