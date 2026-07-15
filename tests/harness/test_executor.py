from datetime import datetime, timezone
from dataclasses import replace
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock
import pytest
from connectors.base import ConnectorTimeout, PermissionDenied, RepairDraft, RepairTicket, SupportScope, UncertainWrite
from harness.approvals import ApprovalService
from harness.decision_gateway import AcceptedDecision
from harness.envelopes import DecisionEnvelope, DecisionKind
from harness.executor import ExecutionIdentity, ExecutionRejected, ExecutionStatus, ToolExecutor
from harness.state_machine import CaseState
from harness.store import InMemoryCaseStore
from harness.store import freeze_json_object, thaw_json
from tools.contracts import RiskLevel, ToolDefinition
from tools.registry import ToolRegistry
from tools.support_tools import CreateRepairInput, build_support_tool_registry

def decision(args={"draft_ref":"D-1"}):
    return AcceptedDecision(DecisionEnvelope(decision=DecisionKind.PROPOSE_TOOL, tool_name="create_repair_ticket", arguments=args, evidence_ids=("e",), confidence=.9, user_message="ok"), 1)

class Connector:
    def __init__(self):
        self.calls=0; now=datetime.now(timezone.utc)
        self.draft=RepairDraft(draft_ref="D-1",device_ref="DEV",issue_code="BATTERY",summary="battery",created_at=now)
        self.ticket=RepairTicket(ticket_id="R-1",draft_ref="D-1",device_ref="DEV",issue_code="BATTERY",status="created",created_at=now)
    def draft_repair_ticket(self, **kw): return self.draft
    def create_repair_ticket(self, **kw): self.calls+=1; return self.ticket
    def get_repair_ticket_by_idempotency_key(self, **kw): return self.ticket
    def get_repair_ticket(self, **kw): return self.ticket

def setup(connector=None):
    connector=connector or Connector(); store=InMemoryCaseStore(); case=store.create_case(tenant_id="t", customer_ref="cust")
    state=CaseState.NEW
    for target in (CaseState.COLLECTING_CONTEXT,CaseState.DIAGNOSING,CaseState.WARRANTY_LOOKUP,CaseState.REPAIR_PROPOSED,CaseState.AWAITING_APPROVAL,CaseState.REPAIR_SUBMITTING):
        case=store.append_event(case.case_id,expected_version=case.version,event_type="case_state_changed",payload={"from_state":state.value,"to_state":target.value}); state=target
    identity=ExecutionIdentity(case_id=case.case_id,case_version=case.version,state=CaseState.REPAIR_SUBMITTING,tenant_id="t",customer_ref="cust",actor_id="agent",approver_id="approver")
    approved_draft=connector.draft_repair_ticket(scope=SupportScope(tenant_id="t",customer_ref="cust"),device_ref="DEV",issue_code="BATTERY")
    approvals=ApprovalService(); p=approvals.propose(case_id=case.case_id,tenant_id="t",case_version=case.version,tool_name="create_repair_ticket",tool_version="1.0.0",arguments={"draft_ref":"D-1"},approved_draft=approved_draft); confirmation=approvals.confirm(p,approver_id="approver",tenant_id="t")
    executor=ToolExecutor(registry=build_support_tool_registry(connector),store=store,approval_service=approvals,connector=connector)
    return connector, executor, identity, confirmation

def test_write_requires_approval_and_reconstructs_protected_scope():
    connector, executor, identity, confirmation=setup()
    with pytest.raises(ExecutionRejected): executor.execute(decision(), identity=identity)
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.status is ExecutionStatus.SUCCEEDED and connector.calls == 1
    with pytest.raises(TypeError): outcome.result["ticket_id"]="changed"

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

@pytest.mark.parametrize("field,value",[("tenant_id","evil"),("customer_ref","evil"),("case_version",1),("case_id","foreign")])
def test_identity_must_match_persisted_case(field,value):
    connector,executor,identity,confirmation=setup(); object.__setattr__(identity,field,value)
    with pytest.raises(ExecutionRejected) as error: executor.execute(decision(),identity=identity,approval=confirmation)
    assert error.value.code == "invalid_identity" and connector.calls == 0

def test_identity_rejects_primitive_spoof_without_calling_equality():
    class Evil(str):
        def __eq__(self,other): raise AssertionError("attacker equality")
    connector,executor,identity,confirmation=setup(); object.__setattr__(identity,"customer_ref",Evil("cust"))
    with pytest.raises(ExecutionRejected) as error: executor.execute(decision(),identity=identity,approval=confirmation)
    assert error.value.code == "invalid_identity" and connector.calls == 0

def test_new_case_cannot_claim_repair_submitting_state():
    connector=Connector(); store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="cust")
    identity=ExecutionIdentity(case.case_id,0,CaseState.REPAIR_SUBMITTING,"t","cust","agent","approver")
    executor=ToolExecutor(registry=build_support_tool_registry(connector),store=store,approval_service=ApprovalService(),connector=connector)
    with pytest.raises(ExecutionRejected) as error: executor.execute(decision(),identity=identity)
    assert error.value.code == "invalid_identity" and connector.calls == 0

def test_skipped_persisted_state_transition_fails_closed():
    connector=Connector(); store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="cust")
    case=store.append_event(case.case_id,expected_version=0,event_type="case_state_changed",payload={"from_state":"new","to_state":"repair_submitting"})
    identity=ExecutionIdentity(case.case_id,case.version,CaseState.REPAIR_SUBMITTING,"t","cust","agent","approver")
    executor=ToolExecutor(registry=build_support_tool_registry(connector),store=store,approval_service=ApprovalService(),connector=connector)
    with pytest.raises(ExecutionRejected) as error: executor.execute(decision(),identity=identity)
    assert error.value.code == "invalid_identity"

@pytest.mark.parametrize("lookup",["found","absent"])
def test_write_timeout_uses_lookup_before_optional_single_retry(lookup):
    connector=Connector()
    connector.create_repair_ticket=Mock(side_effect=[ConnectorTimeout(),connector.ticket])
    connector.get_repair_ticket_by_idempotency_key=Mock(return_value=connector.ticket if lookup=="found" else None)
    _,executor,identity,confirmation=setup(connector)
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.status is ExecutionStatus.SUCCEEDED
    assert connector.create_repair_ticket.call_count == (1 if lookup=="found" else 2)

def test_write_timeout_lookup_uncertain_is_failed_safe_without_retry():
    connector=Connector(); connector.create_repair_ticket=Mock(side_effect=ConnectorTimeout()); connector.get_repair_ticket_by_idempotency_key=Mock(side_effect=ConnectorTimeout())
    _,executor,identity,confirmation=setup(connector)
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.status is ExecutionStatus.FAILED_SAFE and connector.create_repair_ticket.call_count == 1

@pytest.mark.parametrize("failure,expected",[(PermissionDenied(),ExecutionStatus.FAILED),(UncertainWrite(),ExecutionStatus.FAILED_SAFE)])
def test_terminal_failure_replay_is_exact_and_does_not_call_handler(failure,expected):
    connector=Connector(); connector.create_repair_ticket=Mock(side_effect=failure)
    if expected is ExecutionStatus.FAILED_SAFE: connector.get_repair_ticket_by_idempotency_key=Mock(side_effect=UncertainWrite())
    _,executor,identity,confirmation=setup(connector)
    first=executor.execute(decision(),identity=identity,approval=confirmation)
    second=executor.execute(decision(),identity=identity,approval=confirmation)
    assert first == second and first.status is expected and connector.create_repair_ticket.call_count == 1

def test_executor_uses_the_exact_approved_tool_version_not_latest():
    connector=Connector(); calls=[]; store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="cust")
    state=CaseState.NEW
    for target in (CaseState.COLLECTING_CONTEXT,CaseState.DIAGNOSING,CaseState.WARRANTY_LOOKUP,CaseState.REPAIR_PROPOSED,CaseState.AWAITING_APPROVAL,CaseState.REPAIR_SUBMITTING):
        case=store.append_event(case.case_id,expected_version=case.version,event_type="case_state_changed",payload={"from_state":state.value,"to_state":target.value}); state=target
    def handler(version):
        def run(request,*,execution_context): calls.append(version); return connector.ticket
        return run
    registry=ToolRegistry()
    for version in ("1.0.0","2.0.0"):
        registry.register(ToolDefinition("create_repair_ticket",RiskLevel.WRITE,handler(version),version=version,input_model=CreateRepairInput,output_model=RepairTicket,allowed_states={CaseState.REPAIR_SUBMITTING}))
    approvals=ApprovalService(); proposal=approvals.propose(case_id=case.case_id,tenant_id="t",case_version=case.version,tool_name="create_repair_ticket",tool_version="1.0.0",arguments={"draft_ref":"D-1"},approved_draft=connector.draft)
    confirmation=approvals.confirm(proposal,approver_id="approver",tenant_id="t")
    identity=ExecutionIdentity(case.case_id,case.version,CaseState.REPAIR_SUBMITTING,"t","cust","agent","approver")
    outcome=ToolExecutor(registry=registry,store=store,approval_service=approvals,connector=connector).execute(decision(),identity=identity,approval=confirmation)
    assert outcome.status is ExecutionStatus.SUCCEEDED and calls == ["1.0.0"]

def test_terminal_update_uses_current_case_version_after_concurrent_event():
    connector,executor,identity,confirmation=setup(); original=connector.create_repair_ticket
    def create(**kwargs):
        case=executor.store.get_case(identity.case_id)
        executor.store.append_event(identity.case_id,expected_version=case.version,event_type="external_observation",payload={})
        return original(**kwargs)
    connector.create_repair_ticket=create
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.status is ExecutionStatus.SUCCEEDED
    assert executor.store.list_tool_runs(identity.case_id)[0].status == "succeeded"

def test_global_key_locks_are_removed_after_use():
    _,executor,_,_=setup()
    for index in range(200):
        with executor._locked(f"key-{index}"): pass
    assert executor.active_lock_count == 0

def test_stale_pending_write_reconciles_by_lookup_without_handler_replay():
    connector,executor,identity,confirmation=setup(); key=__import__("hashlib").sha256((identity.case_id+"create_repair_ticket"+confirmation.approval_digest).encode()).hexdigest()
    run=executor.store.create_tool_run(identity.case_id,expected_version=identity.case_version,tool_name="create_repair_ticket",arguments={"draft_ref":"D-1"},idempotency_key=key,tenant_id="t")
    executor.store._tool_runs[identity.case_id][0]=replace(run,updated_at=datetime.now(timezone.utc)-timedelta(hours=1))
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.status is ExecutionStatus.SUCCEEDED and connector.calls == 0

def test_pending_lookup_none_preserves_pending_for_original_worker():
    connector,executor,identity,confirmation=setup(); key=__import__("hashlib").sha256((identity.case_id+"create_repair_ticket"+confirmation.approval_digest).encode()).hexdigest()
    run=executor.store.create_tool_run(identity.case_id,expected_version=identity.case_version,tool_name="create_repair_ticket",arguments={"draft_ref":"D-1"},idempotency_key=key,tenant_id="t")
    connector.get_repair_ticket_by_idempotency_key=Mock(return_value=None)
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.code=="remote_result_not_observed" and executor.store.get_tool_run(identity.case_id,run.tool_run_id).status=="pending" and connector.calls==0

def test_pending_found_but_unverified_preserves_pending():
    connector,executor,identity,confirmation=setup(); key=__import__("hashlib").sha256((identity.case_id+"create_repair_ticket"+confirmation.approval_digest).encode()).hexdigest()
    run=executor.store.create_tool_run(identity.case_id,expected_version=identity.case_version,tool_name="create_repair_ticket",arguments={"draft_ref":"D-1"},idempotency_key=key,tenant_id="t")
    connector.get_repair_ticket_by_idempotency_key=Mock(return_value=connector.ticket); connector.get_repair_ticket=Mock(side_effect=ConnectorTimeout())
    outcome=executor.execute(decision(),identity=identity,approval=confirmation)
    assert outcome.code=="remote_result_unverified" and executor.store.get_tool_run(identity.case_id,run.tool_run_id).status=="pending" and connector.calls==0

@pytest.mark.parametrize("mutation",["extra","status_mismatch","tool_version"])
def test_corrupt_terminal_schema_fails_safe_without_handler(mutation):
    connector,executor,identity,confirmation=setup(); executor.execute(decision(),identity=identity,approval=confirmation)
    record=executor.store._tool_runs[identity.case_id][0]; payload=thaw_json(record.result)
    if mutation=="extra": payload["extra"]=1
    elif mutation=="status_mismatch": payload["outcome_status"]="failed"
    else: payload["tool_version"]="9.0.0"
    executor.store._tool_runs[identity.case_id][0]=replace(record,result=freeze_json_object(payload))
    replay=executor.execute(decision(),identity=identity,approval=confirmation)
    assert replay.status is ExecutionStatus.FAILED_SAFE and replay.code=="ledger_corrupt" and connector.calls==1
