import json
import pytest
from connectors.mock.support import MockSupportConnector
from harness.approvals import ApprovalService
from harness.envelopes import DecisionEnvelope, DecisionKind
from harness.executor import ToolExecutor
from harness.runtime import HarnessRuntime, RuntimeResultKind
from harness.service import AgentService
from harness.state_machine import CaseState
from harness.store import InMemoryCaseStore
from models.adapter import FakeModelAdapter
from tools.support_tools import build_support_tool_registry


class CountingModel(FakeModelAdapter):
    def __init__(self, scripted): super().__init__(scripted); self.calls = 0
    def decide(self, context): self.calls += 1; return super().decide(context)


def decision(kind, *, tool=None, args=None, evidence=("message:current",), message="ok"):
    needs = kind in {DecisionKind.PROPOSE_TOOL, DecisionKind.ANSWER_WITH_EVIDENCE}
    return DecisionEnvelope(decision=kind, tool_name=tool, arguments=args or {},
        evidence_ids=evidence if needs else (), confidence=.95, user_message=message)


def setup(scripted):
    connector=MockSupportConnector(); store=InMemoryCaseStore(); model=CountingModel(scripted)
    registry=build_support_tool_registry(connector); approvals=ApprovalService(store=store)
    executor=ToolExecutor(registry=registry,store=store,approval_service=approvals,connector=connector)
    runtime=HarnessRuntime(store=store,model=model,connector=connector,registry=registry,
        approval_service=approvals,executor=executor)
    case=store.create_case(tenant_id="tenant-1",customer_ref="customer-1")
    return runtime,store,model,connector,case


def test_missing_serial_returns_one_clarification_and_calls_model_once():
    runtime,_,model,_,case=setup([decision(DecisionKind.ASK_CLARIFICATION,message="Please provide serial")])
    result=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="won't charge")
    assert result.kind is RuntimeResultKind.CLARIFICATION and result.state is CaseState.COLLECTING_CONTEXT
    assert model.calls == 1


def test_known_device_validate_then_next_turn_warranty_lookup():
    runtime,store,model,_,case=setup([
        decision(DecisionKind.PROPOSE_TOOL,tool="validate_device",args={"serial_number":"APL-0001"}),
        decision(DecisionKind.PROPOSE_TOOL,tool="get_warranty_status",args={"device_ref":"device-apl-0001"},evidence=("device:device-apl-0001",)),
    ])
    first=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="serial APL-0001")
    assert first.kind is RuntimeResultKind.TOOL_RESULT and first.state is CaseState.DIAGNOSING
    second=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="continue")
    assert second.kind is RuntimeResultKind.TOOL_RESULT and second.state is CaseState.WARRANTY_LOOKUP
    assert model.calls == 2 and len(store.list_tool_runs(case.case_id)) == 2


def test_two_rejections_handoff():
    bad=decision(DecisionKind.PROPOSE_TOOL,tool="create_repair_ticket",args={"draft_ref":"D"})
    runtime,_,model,_,case=setup([bad,bad])
    assert runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="x").kind is RuntimeResultKind.CLARIFICATION
    assert runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="x").kind is RuntimeResultKind.HANDOFF
    assert model.calls == 2


def test_safety_handoff_precedes_model_and_false_positive_does_not():
    runtime,_,model,_,case=setup([decision(DecisionKind.ASK_CLARIFICATION,message="serial?")])
    safe=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="battery is swelling and smoking")
    assert safe.kind is RuntimeResultKind.HANDOFF and safe.state is CaseState.ESCALATED and model.calls == 0
    runtime2,_,model2,_,case2=setup([decision(DecisionKind.ASK_CLARIFICATION,message="serial?")])
    normal=runtime2.handle_message(case_id=case2.case_id,tenant_id="tenant-1",message="防火墙设置坏了")
    assert normal.kind is RuntimeResultKind.CLARIFICATION and model2.calls == 1


def test_model_unavailable_is_recoverable_and_runs_no_tool():
    runtime,store,model,_,case=setup([])
    result=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="hello")
    assert result.kind is RuntimeResultKind.RECOVERABLE_FAILURE
    assert result.state is CaseState.COLLECTING_CONTEXT and model.calls == 1 and store.list_tool_runs(case.case_id)==[]


def test_corrupt_state_chain_fails_closed():
    runtime,store,_,_,case=setup([])
    store.append_event(case.case_id,expected_version=0,event_type="case_state_changed",
        payload={"from_state":"new","to_state":"repair_submitting","reason":"bad"})
    result=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="hello")
    assert result.kind is RuntimeResultKind.RECOVERABLE_FAILURE


def test_repair_write_waits_for_approval_then_duplicate_confirm_replays_once():
    runtime,store,model,connector,case=setup([
        decision(DecisionKind.PROPOSE_TOOL,tool="validate_device",args={"serial_number":"APL-0001"}),
        decision(DecisionKind.PROPOSE_TOOL,tool="get_warranty_status",args={"device_ref":"device-apl-0001"},evidence=("device:device-apl-0001",)),
        decision(DecisionKind.PROPOSE_TOOL,tool="draft_repair_ticket",args={"device_ref":"device-apl-0001","issue_code":"NO_CHARGE"},evidence=("device:device-apl-0001",)),
    ])
    runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="APL-0001")
    runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="warranty")
    draft=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="draft")
    draft_ref=draft.payload["draft_ref"]
    model._scripted.append(decision(DecisionKind.PROPOSE_TOOL,tool="create_repair_ticket",
        args={"draft_ref":draft_ref},evidence=(f"draft:{draft_ref}",),message="Approve repair"))
    proposal=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="create")
    assert proposal.kind is RuntimeResultKind.APPROVAL and proposal.state is CaseState.AWAITING_APPROVAL
    assert proposal.approval_id and not [r for r in store.list_tool_runs(case.case_id) if r.tool_name=="create_repair_ticket"]
    first=runtime.confirm_approval(case_id=case.case_id,tenant_id="tenant-1",approval_id=proposal.approval_id,approver_id="operator-1")
    second=runtime.confirm_approval(case_id=case.case_id,tenant_id="tenant-1",approval_id=proposal.approval_id,approver_id="operator-1")
    writes=[r for r in store.list_tool_runs(case.case_id) if r.tool_name=="create_repair_ticket"]
    assert first == second and first.kind is RuntimeResultKind.TOOL_RESULT and len(writes)==1


def test_agent_service_is_tenant_scoped_thin_facade():
    runtime,store,_,_,_=setup([]); service=AgentService(store=store,runtime=runtime)
    case=service.create_case(tenant_id="tenant-1",customer_ref="customer-1")
    result=service.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="hello")
    assert result.kind is RuntimeResultKind.RECOVERABLE_FAILURE
    assert service.get_case(case_id=case.case_id,tenant_id="tenant-1").case_id == case.case_id
    assert service.list_events(case_id=case.case_id,tenant_id="tenant-1")


def test_result_payload_is_deeply_immutable_and_directly_json_serializable():
    runtime,_,_,_,case=setup([decision(DecisionKind.PROPOSE_TOOL,tool="validate_device",args={"serial_number":"APL-0001"})])
    result=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="APL-0001")
    assert json.loads(json.dumps(result.payload))["device_ref"] == "device-apl-0001"
    with pytest.raises(TypeError): result.payload["device_ref"]="changed"


def test_tool_budget_exhaustion_never_runs_an_extra_tool():
    runtime,store,model,_,case=setup([
        decision(DecisionKind.PROPOSE_TOOL,tool="validate_device",args={"serial_number":"APL-0001"}),
        decision(DecisionKind.PROPOSE_TOOL,tool="get_warranty_status",args={"device_ref":"device-apl-0001"},evidence=("device:device-apl-0001",)),
    ])
    runtime.tool_budget=1
    runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="APL-0001")
    result=runtime.handle_message(case_id=case.case_id,tenant_id="tenant-1",message="continue")
    assert result.kind is RuntimeResultKind.CLARIFICATION and len(store.list_tool_runs(case.case_id)) == 1
