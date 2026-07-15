from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
import pytest
from connectors.base import RepairTicket, SupportScope, UncertainWrite
from harness.approvals import ApprovalService
from harness.decision_gateway import AcceptedDecision
from harness.envelopes import DecisionEnvelope, DecisionKind
from harness.executor import ExecutionIdentity, ExecutionRejected, ExecutionStatus, ToolExecutor
from harness.state_machine import CaseState
from harness.store import InMemoryCaseStore
from tools.support_tools import build_support_tool_registry

def decision(args={"draft_ref":"D-1"}):
    return AcceptedDecision(DecisionEnvelope(decision=DecisionKind.PROPOSE_TOOL, tool_name="create_repair_ticket", arguments=args, evidence_ids=("e",), confidence=.9, user_message="ok"), 1)

class Connector:
    def __init__(self): self.calls=0; self.ticket=RepairTicket(ticket_id="R-1",draft_ref="D-1",device_ref="DEV",issue_code="BATTERY",status="created",created_at=datetime.now(timezone.utc))
    def create_repair_ticket(self, **kw): self.calls+=1; return self.ticket
    def get_repair_ticket_by_idempotency_key(self, **kw): return self.ticket
    def get_repair_ticket(self, **kw): return self.ticket

def setup(connector=None):
    connector=connector or Connector(); store=InMemoryCaseStore(); case=store.create_case(tenant_id="t", customer_ref="cust")
    identity=ExecutionIdentity(case_id=case.case_id,case_version=0,state=CaseState.REPAIR_SUBMITTING,tenant_id="t",customer_ref="cust",actor_id="agent",approver_id="approver")
    approvals=ApprovalService(); p=approvals.propose(case_id=case.case_id,case_version=0,tool_name="create_repair_ticket",arguments={"draft_ref":"D-1"}); confirmation=approvals.confirm(p,approver_id="approver")
    executor=ToolExecutor(registry=build_support_tool_registry(connector),store=store,approval_service=approvals,connector=connector)
    return connector, executor, identity, confirmation

def test_write_requires_approval_and_reconstructs_protected_scope():
    connector, executor, identity, confirmation=setup()
    with pytest.raises(ExecutionRejected): executor.execute(decision(), identity=identity)
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.status is ExecutionStatus.SUCCEEDED and connector.calls == 1

def test_replay_and_concurrency_call_handler_once():
    connector, executor, identity, confirmation=setup()
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes=list(pool.map(lambda _: executor.execute(decision(),identity=identity,approval=confirmation),range(8)))
    assert connector.calls == 1 and all(x.status is ExecutionStatus.SUCCEEDED for x in outcomes)

def test_protected_model_arguments_rejected_at_executor_boundary():
    _, executor, identity, confirmation=setup()
    forged=decision(); object.__setattr__(forged.decision,"arguments",{"draft_ref":"D-1","tenant_id":"evil"})
    with pytest.raises(ExecutionRejected) as e: executor.execute(forged,identity=identity,approval=confirmation)
    assert e.value.code == "invalid_decision"

def test_executor_revalidates_accepted_decision_structure():
    _, executor, identity, confirmation=setup()
    forged=AcceptedDecision(decision().decision,required_tool_calls=0)
    with pytest.raises(ExecutionRejected) as error: executor.execute(forged,identity=identity,approval=confirmation)
    assert error.value.code == "invalid_decision"

def test_uncertain_write_found_is_recovered_without_retry():
    connector=Connector(); connector.create_repair_ticket=Mock(side_effect=UncertainWrite("private")); connector.get_repair_ticket_by_idempotency_key=Mock(return_value=connector.ticket)
    _, executor, identity, confirmation=setup(connector)
    result=executor.execute(decision(),identity=identity,approval=confirmation)
    assert result.status is ExecutionStatus.SUCCEEDED and connector.create_repair_ticket.call_count == 1

def test_uncertain_absent_retries_once_and_second_uncertain_fails_safe():
    connector=Connector(); connector.create_repair_ticket=Mock(side_effect=[UncertainWrite(),UncertainWrite()]); connector.get_repair_ticket_by_idempotency_key=Mock(return_value=None)
    _, executor, identity, confirmation=setup(connector)
    result=executor.execute(decision(),identity=identity,approval=confirmation)
    assert result.status is ExecutionStatus.FAILED_SAFE and connector.create_repair_ticket.call_count == 2

def test_uncertain_absent_retries_once_and_can_succeed():
    connector=Connector(); connector.create_repair_ticket=Mock(side_effect=[UncertainWrite(),connector.ticket]); connector.get_repair_ticket_by_idempotency_key=Mock(return_value=None)
    _, executor, identity, confirmation=setup(connector)
    result=executor.execute(decision(),identity=identity,approval=confirmation)
    assert result.status is ExecutionStatus.SUCCEEDED and connector.create_repair_ticket.call_count == 2

def test_uncertain_lookup_does_not_retry_write():
    connector=Connector(); connector.create_repair_ticket=Mock(side_effect=UncertainWrite()); connector.get_repair_ticket_by_idempotency_key=Mock(side_effect=UncertainWrite())
    _, executor, identity, confirmation=setup(connector)
    result=executor.execute(decision(),identity=identity,approval=confirmation)
    assert result.status is ExecutionStatus.FAILED_SAFE and connector.create_repair_ticket.call_count == 1

def test_store_failure_prevents_handler_call():
    connector, executor, identity, confirmation=setup()
    executor.store.create_tool_run=Mock(side_effect=RuntimeError("db private"))
    result=executor.execute(decision(),identity=identity,approval=confirmation)
    assert result.status is ExecutionStatus.FAILED_SAFE and result.code == "ledger_unavailable" and connector.calls == 0
