from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import json
import re

import pytest

from harness.state_machine import CaseState
from harness.store import (
    CaseNotFound,
    FrozenJsonMapping,
    IdempotencyConflict,
    InMemoryCaseStore,
    InvalidPayload,
    RecordConflict,
    RecordNotFound,
    TenantMismatch,
    VersionConflict,
    freeze_json,
)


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

def test_approval_confirmation_is_append_only_and_unique_per_proposal():
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="demo",customer_ref="c")
    proposal=store.create_approval(case.case_id,expected_version=0,details={"original":True})
    before=store.get_approval(case.case_id,proposal.approval_id)
    confirmation=store.append_approval_confirmation(case.case_id,proposal.approval_id,expected_version=0,details={"approved":True})
    assert store.get_approval(case.case_id,proposal.approval_id)==before
    assert store.get_approval_confirmation(case.case_id,confirmation.confirmation_id)==confirmation
    assert store.list_approval_confirmations(case.case_id)==[confirmation]
    with pytest.raises(RecordConflict): store.append_approval_confirmation(case.case_id,proposal.approval_id,expected_version=0,details={})

def test_migration_defines_append_only_approval_confirmations():
    sql=(Path(__file__).parents[2]/"migrations"/"001_harness.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS approval_confirmations" in sql
    assert "uq_approval_confirmations_proposal UNIQUE (proposal_id)" in sql
    assert "fk_approval_confirmations_proposal" in sql
    assert "FOREIGN KEY (proposal_id, case_id, tenant_id)" in sql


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

    assert store.list_events(case.case_id)[0].payload == {
        "nested": {"items": ("original",)}
    }


def test_returned_json_snapshots_are_recursively_immutable_and_deepcopyable():
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    store.append_event(
        case.case_id, expected_version=0, event_type="message",
        payload={"nested": {"items": ["original"]}},
    )
    payload = store.list_events(case.case_id)[0].payload

    with pytest.raises(TypeError):
        payload["nested"] = {}
    with pytest.raises(TypeError):
        payload["nested"]["items"][0] = "mutated"
    assert deepcopy(payload) is payload


def test_public_frozen_json_constructor_recursively_validates_and_freezes():
    source = {"nested": {"items": ["original"]}}
    snapshot = FrozenJsonMapping(source)
    source["nested"]["items"].append("caller mutation")

    assert snapshot == {"nested": {"items": ("original",)}}
    with pytest.raises(TypeError):
        snapshot["nested"]["items"][0] = "mutated"
    with pytest.raises(TypeError):
        snapshot._values["nested"] = "mutated"
    assert deepcopy(snapshot) is snapshot


@pytest.mark.parametrize(
    "invalid",
    (
        {"value": float("nan")},
        {"value": {"set"}},
    ),
)
def test_public_frozen_json_constructor_rejects_invalid_values(invalid):
    with pytest.raises(InvalidPayload):
        FrozenJsonMapping(invalid)


def test_public_frozen_json_constructor_rejects_cycles():
    cycle = {}
    cycle["self"] = cycle

    with pytest.raises(InvalidPayload, match="cyclic"):
        FrozenJsonMapping(cycle)


def test_public_frozen_snapshot_remains_safe_when_written_to_store():
    nested = []
    snapshot = FrozenJsonMapping({"nested": nested})
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    store.append_event(
        case.case_id, expected_version=0, event_type="message", payload=snapshot
    )
    nested.append("late mutation")

    assert store.list_events(case.case_id)[0].payload["nested"] == ()


def test_frozen_json_internal_slot_cannot_be_rebound():
    snapshot = FrozenJsonMapping({"safe": True})

    with pytest.raises(AttributeError):
        snapshot._values = {"unsafe": []}


def test_freeze_json_revalidates_extremely_tampered_frozen_instance():
    snapshot = FrozenJsonMapping({"safe": True})
    mutable = []
    object.__setattr__(snapshot, "_values", {"nested": mutable})

    repaired = freeze_json(snapshot)
    mutable.append("late mutation")

    assert repaired == {"nested": ()}
    assert repaired is not snapshot
    with pytest.raises(TypeError):
        repaired["nested"][0] = "mutated"


@pytest.mark.parametrize("invalid", (float("nan"), {"not-json"}))
def test_store_rejects_invalid_extremely_tampered_frozen_instance(invalid):
    snapshot = FrozenJsonMapping({"safe": True})
    object.__setattr__(snapshot, "_values", {"invalid": invalid})
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")

    with pytest.raises(InvalidPayload):
        freeze_json(snapshot)
    with pytest.raises(InvalidPayload):
        store.append_event(
            case.case_id, expected_version=0, event_type="message", payload=snapshot
        )


def _invalid_payloads():
    cycle = {}
    cycle["self"] = cycle
    return (
        {"value": datetime.now(timezone.utc)},
        {"value": {"not-json"}},
        {"value": float("nan")},
        {"value": float("inf")},
        {1: "non-string key"},
        cycle,
    )


@pytest.mark.parametrize("payload", _invalid_payloads())
@pytest.mark.parametrize("backend", ("memory", "postgres"))
def test_stores_consistently_reject_invalid_json_payloads(payload, backend):
    if backend == "memory":
        store = InMemoryCaseStore()
        case_id = store.create_case(
            tenant_id="demo", customer_ref="customer-1"
        ).case_id
    else:
        from harness.postgres_store import PostgresCaseStore

        store = PostgresCaseStore(TransactionAwarePool())
        case_id = "case-1"

    with pytest.raises(InvalidPayload):
        store.create_tool_run(
            case_id, expected_version=0, tool_name="lookup", arguments=payload
        )


def test_invalid_json_is_rejected_before_version_lookup_in_both_stores():
    memory = InMemoryCaseStore()
    case = memory.create_case(tenant_id="demo", customer_ref="customer-1")
    from harness.postgres_store import PostgresCaseStore

    stores = ((memory, case.case_id), (PostgresCaseStore(TransactionAwarePool()), "case-1"))
    for store, case_id in stores:
        with pytest.raises(InvalidPayload):
            store.create_tool_run(
                case_id, expected_version=999, tool_name="lookup",
                arguments={"invalid": float("nan")},
            )


def test_in_memory_idempotency_key_is_global_and_concurrency_safe():
    store = InMemoryCaseStore()
    first = store.create_case(tenant_id="tenant-a", customer_ref="customer-1")
    second = store.create_case(tenant_id="tenant-b", customer_ref="customer-2")

    def create(case_id):
        try:
            store.create_tool_run(
                case_id, expected_version=0, tool_name="lookup", arguments={},
                idempotency_key="global-key",
            )
            return "ok"
        except IdempotencyConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(create, (first.case_id, second.case_id)))

    assert sorted(results) == ["conflict", "ok"]


@pytest.mark.parametrize("backend", ("memory", "postgres"))
def test_stores_consistently_reject_empty_idempotency_key(backend):
    if backend == "memory":
        store = InMemoryCaseStore()
        case_id = store.create_case(
            tenant_id="demo", customer_ref="customer-1"
        ).case_id
    else:
        from harness.postgres_store import PostgresCaseStore

        store = PostgresCaseStore(TransactionAwarePool())
        case_id = "case-1"

    with pytest.raises(ValueError, match="idempotency"):
        store.create_tool_run(
            case_id, expected_version=0, tool_name="lookup", arguments={},
            idempotency_key="",
        )


@pytest.mark.parametrize(
    ("record_type", "terminal_status"),
    (("tool", "succeeded"), ("approval", "approved")),
)
def test_in_memory_child_record_can_only_leave_pending_once(record_type, terminal_status):
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    if record_type == "tool":
        record = store.create_tool_run(
            case.case_id, expected_version=0, tool_name="lookup", arguments={}
        )
        update = lambda value: store.update_tool_run(
            case.case_id, record.tool_run_id, expected_version=0,
            status=terminal_status, result={"winner": value},
        )
        get = lambda: store.get_tool_run(case.case_id, record.tool_run_id)
    else:
        record = store.create_approval(case.case_id, expected_version=0, details={})
        update = lambda value: store.update_approval(
            case.case_id, record.approval_id, expected_version=0,
            status=terminal_status, decision={"winner": value},
        )
        get = lambda: store.get_approval(case.case_id, record.approval_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(update, value) for value in ("first", "second")]
    outcomes = []
    for future in futures:
        try:
            future.result()
            outcomes.append("ok")
        except RecordConflict:
            outcomes.append("conflict")

    assert sorted(outcomes) == ["conflict", "ok"]
    saved = get()
    snapshot = saved.result if record_type == "tool" else saved.decision
    assert snapshot["winner"] in {"first", "second"}


def test_in_memory_child_id_collision_is_a_domain_conflict(monkeypatch):
    monkeypatch.setattr("harness.store.uuid4", lambda: "fixed-id")
    store = InMemoryCaseStore()
    case = store.create_case(tenant_id="demo", customer_ref="customer-1")
    store.create_approval(case.case_id, expected_version=0, details={})

    with pytest.raises(RecordConflict):
        store.create_approval(case.case_id, expected_version=0, details={})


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

    def __exit__(self, exc_type, *args):
        if exc_type is None:
            self.connection.commit()
        else:
            self.connection.rollback()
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
        elif normalized.startswith("SELECT status FROM"):
            self._result = (
                None if self.connection.pool.child_status is None
                else (self.connection.pool.child_status,)
            )
        elif normalized.startswith(("INSERT INTO", "UPDATE tool_runs", "UPDATE approvals")):
            if self.connection.pool.dml_error is not None:
                raise self.connection.pool.dml_error
            if self.connection.pool.fail_dml:
                raise RuntimeError("child write failed")
            if self.connection.pool.return_no_row:
                self._result = None
                return
            if "tool_runs" in normalized:
                arguments = json.loads(params[5]) if normalized.startswith("INSERT") else {}
                result = (
                    json.loads(params[1])
                    if normalized.startswith("UPDATE") and params[1] is not None
                    else None
                )
                self._result = (
                    "tool-1", "case-1", "demo", "lookup",
                    params[0] if normalized.startswith("UPDATE") else "pending",
                    arguments, result,
                    None, now, now,
                )
            elif "approvals" in normalized:
                details = json.loads(params[4]) if normalized.startswith("INSERT") else {}
                decision = (
                    json.loads(params[1])
                    if normalized.startswith("UPDATE") and params[1] is not None
                    else None
                )
                self._result = (
                    "approval-1", "case-1", "demo",
                    params[0] if normalized.startswith("UPDATE") else "pending",
                    details, decision, now, now,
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
                 diagnosis_result=("demo", 0), fail_dml=False,
                 dml_error=None, return_no_row=False):
        self.case_version = case_version
        self.lock_result = lock_result
        self.diagnosis_result = diagnosis_result
        self.fail_dml = fail_dml
        self.dml_error = dml_error
        self.return_no_row = return_no_row
        self.child_status = None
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


class FakeUniqueViolation(Exception):
    sqlstate = "23505"

    class diag:
        constraint_name = "uq_tool_runs_idempotency_key"


class FakeApprovalPrimaryKeyViolation(Exception):
    sqlstate = "23505"

    class diag:
        constraint_name = "approvals_pkey"


def test_postgres_maps_only_idempotency_unique_violation_to_domain_error():
    from harness.postgres_store import PostgresCaseStore

    pool = TransactionAwarePool(dml_error=FakeUniqueViolation("duplicate"))

    with pytest.raises(IdempotencyConflict):
        PostgresCaseStore(pool).create_tool_run(
            "case-1", expected_version=0, tool_name="lookup", arguments={},
            idempotency_key="duplicate-key",
        )

    assert pool.connections[0].rollbacks == 1


def test_postgres_maps_generated_child_id_collision_to_record_conflict():
    from harness.postgres_store import PostgresCaseStore

    pool = TransactionAwarePool(
        dml_error=FakeApprovalPrimaryKeyViolation("duplicate approval id")
    )

    with pytest.raises(RecordConflict):
        PostgresCaseStore(pool).create_approval(
            "case-1", expected_version=0, details={}
        )


def test_postgres_tool_run_serializes_and_returns_frozen_json_snapshot():
    from harness.postgres_store import PostgresCaseStore

    pool = TransactionAwarePool()
    record = PostgresCaseStore(pool).create_tool_run(
        "case-1", expected_version=0, tool_name="lookup",
        arguments={"nested": {"items": ["serial-1"]}},
    )

    serialized = pool.executions[1][2][5]
    assert json.loads(serialized) == {"nested": {"items": ["serial-1"]}}
    with pytest.raises(TypeError):
        record.arguments["nested"]["items"][0] = "mutated"
    assert deepcopy(record.arguments) is record.arguments


@pytest.mark.parametrize("operation", ("update_tool_run", "update_approval"))
def test_postgres_child_update_uses_pending_cas_and_maps_zero_rows(operation):
    from harness.postgres_store import PostgresCaseStore

    pool = TransactionAwarePool(return_no_row=True)
    pool.child_status = "terminal"

    with pytest.raises(RecordConflict):
        _invoke_non_event_write(PostgresCaseStore(pool), operation)

    dml_sql = pool.executions[1][1]
    assert "status = 'pending'" in dml_sql


@pytest.mark.parametrize(
    ("operation", "terminal_status"),
    (("update_tool_run", "succeeded"), ("update_approval", "approved")),
)
def test_postgres_child_update_distinguishes_missing_from_terminal(
    operation, terminal_status
):
    from harness.postgres_store import PostgresCaseStore

    missing_pool = TransactionAwarePool(return_no_row=True)
    with pytest.raises(RecordNotFound):
        _invoke_non_event_write(PostgresCaseStore(missing_pool), operation)
    assert len(missing_pool.connections) == 1
    assert missing_pool.connections[0].rollbacks == 1

    terminal_pool = TransactionAwarePool(return_no_row=True)
    terminal_pool.child_status = terminal_status
    with pytest.raises(RecordConflict):
        _invoke_non_event_write(PostgresCaseStore(terminal_pool), operation)
    assert len(terminal_pool.connections) == 1
    assert terminal_pool.connections[0].rollbacks == 1
    diagnostic_sql, diagnostic_params = terminal_pool.executions[2][1:]
    assert diagnostic_sql.startswith("SELECT status FROM")
    assert diagnostic_params[0] == "case-1"
    assert diagnostic_params[1] == "demo"


@pytest.mark.parametrize("record_type", ("tool", "approval"))
def test_in_memory_child_update_distinguishes_wrong_case_and_tenant(record_type):
    store = InMemoryCaseStore()
    owner = store.create_case(tenant_id="tenant-a", customer_ref="customer-1")
    other = store.create_case(tenant_id="tenant-a", customer_ref="customer-2")
    if record_type == "tool":
        record = store.create_tool_run(
            owner.case_id, expected_version=0, tool_name="lookup", arguments={}
        )
        update = lambda case_id, tenant_id=None: store.update_tool_run(
            case_id, record.tool_run_id, expected_version=0, status="succeeded",
            result={}, tenant_id=tenant_id,
        )
    else:
        record = store.create_approval(owner.case_id, expected_version=0, details={})
        update = lambda case_id, tenant_id=None: store.update_approval(
            case_id, record.approval_id, expected_version=0, status="approved",
            decision={}, tenant_id=tenant_id,
        )

    with pytest.raises(RecordNotFound):
        update(other.case_id)
    with pytest.raises(TenantMismatch):
        update(owner.case_id, "tenant-b")


@pytest.mark.parametrize("record_type", ("tool", "approval"))
def test_postgres_child_update_does_not_leak_wrong_case_or_tenant(record_type):
    from harness.postgres_store import PostgresCaseStore

    missing_pool = TransactionAwarePool(return_no_row=True)
    store = PostgresCaseStore(missing_pool)
    if record_type == "tool":
        update = lambda target, tenant=None: store.update_tool_run(
            target, "tool-from-other-case", expected_version=0,
            status="succeeded", result={}, tenant_id=tenant,
        )
    else:
        update = lambda target, tenant=None: store.update_approval(
            target, "approval-from-other-case", expected_version=0,
            status="approved", decision={}, tenant_id=tenant,
        )
    with pytest.raises(RecordNotFound):
        update("case-1")

    tenant_pool = TransactionAwarePool(
        lock_result=None, diagnosis_result=("demo", 0)
    )
    tenant_store = PostgresCaseStore(tenant_pool)
    if record_type == "tool":
        wrong_tenant_update = lambda: tenant_store.update_tool_run(
            "case-1", "tool-1", expected_version=0, status="succeeded",
            result={}, tenant_id="other-tenant",
        )
    else:
        wrong_tenant_update = lambda: tenant_store.update_approval(
            "case-1", "approval-1", expected_version=0, status="approved",
            decision={}, tenant_id="other-tenant",
        )
    with pytest.raises(TenantMismatch):
        wrong_tenant_update()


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
    assert re.search(
        r"UNIQUE\s*\(\s*case_id\s*,\s*tenant_id\s*\)", sql, re.IGNORECASE
    )
    for table in (
        "case_events", "messages", "model_runs", "tool_runs",
        "approvals", "audit_entries", "handoffs",
    ):
        table_sql = re.search(
            rf"CREATE TABLE IF NOT EXISTS {table}\s*\((.*?)\);",
            sql, re.IGNORECASE | re.DOTALL,
        ).group(1)
        assert re.search(
            r"FOREIGN KEY\s*\(\s*case_id\s*,\s*tenant_id\s*\)\s*"
            r"REFERENCES cases\s*\(\s*case_id\s*,\s*tenant_id\s*\)\s*"
            r"ON DELETE (?:RESTRICT|NO ACTION)",
            table_sql,
            re.IGNORECASE,
        ), table


def test_migration_catalog_checks_are_scoped_to_relation_and_constraint_type():
    sql = (Path(__file__).parents[2] / "migrations" / "001_harness.sql").read_text()
    constraints = {
        "uq_cases_case_tenant": ("cases", "u"),
        "fk_case_events_case_tenant": ("case_events", "f"),
        "fk_messages_case_tenant": ("messages", "f"),
        "fk_model_runs_case_tenant": ("model_runs", "f"),
        "fk_tool_runs_case_tenant": ("tool_runs", "f"),
        "fk_approvals_case_tenant": ("approvals", "f"),
        "fk_audit_entries_case_tenant": ("audit_entries", "f"),
        "fk_handoffs_case_tenant": ("handoffs", "f"),
    }
    for constraint, (table, constraint_type) in constraints.items():
        assert re.search(
            rf"conname\s*=\s*'{constraint}'.*?"
            rf"conrelid\s*=\s*'{table}'::regclass.*?"
            rf"contype\s*=\s*'{constraint_type}'",
            sql,
            re.IGNORECASE | re.DOTALL,
        ), constraint
