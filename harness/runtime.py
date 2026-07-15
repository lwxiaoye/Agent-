"""Single-decision, single-action deterministic case runtime."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
import re
from threading import Lock, RLock
from typing import Any, Callable, Mapping

from connectors.base import DeviceSnapshot, RepairDraft
from harness.approvals import ApprovalInvalid, ApprovalService
from harness.context import ContextAssembler, strict_json_snapshot
from harness.decision_gateway import AcceptedDecision, DecisionGateway, DecisionRejected
from harness.envelopes import DecisionEnvelope, DecisionKind, EvidenceRef
from harness.executor import ExecutionIdentity, ExecutionStatus, ToolExecutor
from harness.handoff import HandoffService, StateChainCorrupt, append_transition, derive_case_state
from harness.policy import PolicyDecision, PolicyEngine
from harness.state_machine import CaseState
from harness.store import CaseStore, thaw_json
from models.adapter import ModelOutputInvalid, ModelUnavailable
from tools.registry import ToolRegistry


class RuntimeResultKind(StrEnum):
    CLARIFICATION="clarification"; ANSWER="answer"; APPROVAL="approval"
    TOOL_RESULT="tool_result"; HANDOFF="handoff"; RECOVERABLE_FAILURE="recoverable_failure"


@dataclass(frozen=True, slots=True)
class RuntimeTurnResult:
    kind: RuntimeResultKind
    case_id: str
    state: CaseState
    message: str
    approval_id: str | None = None
    citations: tuple[str, ...] = ()
    payload: Mapping[str, Any] = field(default_factory=lambda: _ImmutableJsonDict({}))

    def __post_init__(self):
        object.__setattr__(self, "payload", _freeze_payload(self.payload))


class _ImmutableJsonDict(dict[str, Any]):
    def __init__(self, values):
        dict.__init__(self, {key:_freeze_json_value(value) for key,value in values.items()})
    def _blocked(self,*_args,**_kwargs): raise TypeError("runtime payload is immutable")
    __setitem__=__delitem__=clear=pop=popitem=setdefault=update=__ior__=_blocked


def _freeze_json_value(value):
    if isinstance(value,dict): return _ImmutableJsonDict(value)
    if isinstance(value,list): return tuple(_freeze_json_value(item) for item in value)
    return value


def _freeze_payload(value: Mapping[str, Any]) -> _ImmutableJsonDict:
    snapshot=strict_json_snapshot(value,allow_tuples=True)
    if type(snapshot) is not dict: raise ValueError("runtime payload must be a JSON object")
    return _ImmutableJsonDict(snapshot)


_LOCK_GUARD=RLock(); _LOCKS: dict[str, tuple[Lock,int]]={}


class HarnessRuntime:
    def __init__(self, *, store: CaseStore, model: Any, connector: Any,
                 registry: ToolRegistry, approval_service: ApprovalService,
                 executor: ToolExecutor, tool_budget: int = 6,
                 identity_resolver: Callable[[Any], bool] | None = None):
        if type(tool_budget) is not int or tool_budget < 1: raise ValueError("invalid tool budget")
        self.store=store; self.model=model; self.connector=connector; self.registry=registry
        self.approvals=approval_service; self.executor=executor; self.tool_budget=tool_budget
        self.identity_resolver=identity_resolver or (lambda case: bool(case.customer_ref))
        self.assembler=ContextAssembler(); self.gateway=DecisionGateway(); self.policy=PolicyEngine()
        self.handoff=HandoffService(store=store,connector=connector)

    @contextmanager
    def _case_lock(self, case_id: str):
        with _LOCK_GUARD:
            lock,refs=_LOCKS.get(case_id,(Lock(),0)); _LOCKS[case_id]=(lock,refs+1)
        lock.acquire()
        try: yield
        finally:
            lock.release()
            with _LOCK_GUARD:
                current,n=_LOCKS[case_id]
                if n == 1: del _LOCKS[case_id]
                else: _LOCKS[case_id]=(current,n-1)

    def _event(self, case_id, tenant_id, event_type, payload):
        case=self.store.get_case(case_id,tenant_id=tenant_id)
        self.store.append_event(case_id,expected_version=case.version,event_type=event_type,
            payload=payload,tenant_id=tenant_id)

    def handle_message(self, *, case_id: str, tenant_id: str, message: str) -> RuntimeTurnResult:
        if type(message) is not str or not message.strip(): raise ValueError("message is required")
        with self._case_lock(case_id):
            case=self.store.get_case(case_id,tenant_id=tenant_id)
            try: state=derive_case_state(self.store,case_id,tenant_id)
            except StateChainCorrupt:
                return self._result(RuntimeResultKind.RECOVERABLE_FAILURE,case_id,CaseState.NEW,"Case history requires review")
            self._event(case_id,tenant_id,"customer_message",{"message":message[:2000]})
            if self._unsafe(message):
                self.handoff.request(case_id=case_id,tenant_id=tenant_id,reason="safety",safety=True)
                return self._result(RuntimeResultKind.HANDOFF,case_id,CaseState.ESCALATED,
                    "Stop using the device, move away from it, and contact a human support operator.")
            if state is CaseState.ESCALATED:
                return self._result(RuntimeResultKind.HANDOFF,case_id,state,"A human operator has been requested")
            if state is CaseState.NEW:
                append_transition(self.store,case_id=case_id,tenant_id=tenant_id,source=state,
                    target=CaseState.COLLECTING_CONTEXT,reason="customer_message_received")
                state=CaseState.COLLECTING_CONTEXT
            evidence,known=self._evidence(case_id,tenant_id)
            if state is CaseState.DIAGNOSING and "device_ref" in known:
                append_transition(self.store,case_id=case_id,tenant_id=tenant_id,source=state,
                    target=CaseState.WARRANTY_LOOKUP,reason="device_validated")
                state=CaseState.WARRANTY_LOOKUP
            tools=tuple(sorted(tool.name for tool in self.registry.definitions.values() if state in tool.allowed_states))
            context=self.assembler.assemble(case_id=case_id,state=state,customer_message=message,
                allowed_decisions=tuple(DecisionKind),allowed_tools=tools,authorized_fields=known,
                evidence=(EvidenceRef(id="message:current",source="customer_message",summary=None),)+evidence)
            try:
                proposed=self.model.decide(context)
            except ModelUnavailable:
                self._event(case_id,tenant_id,"model_unavailable",{"code":"model_unavailable"})
                return self._result(RuntimeResultKind.RECOVERABLE_FAILURE,case_id,state,"Service is temporarily unavailable; please retry")
            except ModelOutputInvalid as exc:
                return self._reject(case_id,tenant_id,state,"invalid_output",None)
            remaining=max(0,self.tool_budget-len(self.store.list_tool_runs(case_id,tenant_id=tenant_id)))
            try: accepted=self.gateway.accept(context,proposed,remaining_tool_calls=remaining)
            except DecisionRejected as exc: return self._reject(case_id,tenant_id,state,exc.code,proposed.tool_name)
            self._event(case_id,tenant_id,"decision_accepted",{"decision":proposed.decision.value})
            if proposed.decision is DecisionKind.ASK_CLARIFICATION:
                return self._result(RuntimeResultKind.CLARIFICATION,case_id,state,proposed.user_message)
            if proposed.decision is DecisionKind.ANSWER_WITH_EVIDENCE:
                return self._result(RuntimeResultKind.ANSWER,case_id,state,proposed.user_message,citations=proposed.evidence_ids)
            if proposed.decision is DecisionKind.ESCALATE:
                self.handoff.request(case_id=case_id,tenant_id=tenant_id,reason="model_requested",safety=False)
                return self._result(RuntimeResultKind.HANDOFF,case_id,CaseState.ESCALATED,"A human operator has been requested")
            tool=self.registry.get(proposed.tool_name)
            policy=self.policy.decide(state=state,tool=tool,identity_verified=self.identity_resolver(case))
            if policy is PolicyDecision.DENY: return self._reject(case_id,tenant_id,state,"policy_denied",tool.name)
            if policy is PolicyDecision.ASK:
                if tool.name != "create_repair_ticket" or state is not CaseState.REPAIR_PROPOSED:
                    return self._reject(case_id,tenant_id,state,"approval_context_invalid",tool.name)
                draft=self._draft_for(case_id,tenant_id,proposed.arguments.get("draft_ref"))
                if draft is None: return self._reject(case_id,tenant_id,state,"draft_not_found",tool.name)
                append_transition(self.store,case_id=case_id,tenant_id=tenant_id,source=state,
                    target=CaseState.AWAITING_APPROVAL,reason="write_requires_approval")
                current=self.store.get_case(case_id,tenant_id=tenant_id)
                proposal=self.approvals.propose(case_id=case_id,tenant_id=tenant_id,
                    case_version=current.version,tool_name=tool.name,tool_version=tool.version,
                    arguments=proposed.arguments,approved_draft=draft)
                return self._result(RuntimeResultKind.APPROVAL,case_id,CaseState.AWAITING_APPROVAL,
                    proposed.user_message,approval_id=proposal.proposal_id)
            current=self.store.get_case(case_id,tenant_id=tenant_id)
            identity=ExecutionIdentity(case_id,current.version,state,tenant_id,case.customer_ref,"runtime")
            outcome=self.executor.execute(accepted,identity=identity)
            if outcome.status is ExecutionStatus.SUCCEEDED:
                target={"validate_device":CaseState.DIAGNOSING,"draft_repair_ticket":CaseState.REPAIR_PROPOSED}.get(tool.name)
                if target and target is not state:
                    append_transition(self.store,case_id=case_id,tenant_id=tenant_id,source=state,target=target,reason=f"{tool.name}_succeeded")
                    state=target
                return self._result(RuntimeResultKind.TOOL_RESULT,case_id,state,proposed.user_message,payload=thaw_json(outcome.result))
            return self._result(RuntimeResultKind.RECOVERABLE_FAILURE,case_id,state,"The action could not be completed safely",payload={"code":outcome.code})

    def confirm_approval(self, *, case_id: str, tenant_id: str, approval_id: str,
                         approver_id: str) -> RuntimeTurnResult:
        with self._case_lock(case_id):
            case=self.store.get_case(case_id,tenant_id=tenant_id)
            proposal=next((x for x in self.approvals.list_history(case_id=case_id,tenant_id=tenant_id)
                           if getattr(x,"proposal_id",None)==approval_id),None)
            if proposal is None: raise ApprovalInvalid("not_issued")
            try: confirmation=self.approvals.confirm(proposal,approver_id=approver_id,tenant_id=tenant_id)
            except Exception:
                confirmations=self.store.list_approval_confirmations(case_id,tenant_id=tenant_id)
                if not confirmations: raise
                confirmation=self.approvals.load_confirmation(case_id=case_id,
                    confirmation_id=confirmations[-1].confirmation_id,tenant_id=tenant_id)
            state=derive_case_state(self.store,case_id,tenant_id)
            if state in {CaseState.REPAIR_CREATED, CaseState.FAILED}:
                key=hashlib.sha256((case_id+proposal.tool_name+confirmation.approval_digest).encode()).hexdigest()
                prior=next((run for run in self.store.list_tool_runs(case_id,tenant_id=tenant_id)
                            if run.idempotency_key==key and run.status in {"succeeded","failed"}),None)
                if prior is None: raise ApprovalInvalid("terminal_result_missing")
                outcome=self.executor._replay(prior,key,tool_name=proposal.tool_name,tool_version=proposal.tool_version)
                if outcome.status is ExecutionStatus.SUCCEEDED:
                    return self._result(RuntimeResultKind.TOOL_RESULT,case_id,CaseState.REPAIR_CREATED,
                        "Repair ticket created",payload=thaw_json(outcome.result))
                return self._result(RuntimeResultKind.RECOVERABLE_FAILURE,case_id,state,
                    "Repair status requires reconciliation",payload={"code":outcome.code})
            if state is CaseState.AWAITING_APPROVAL:
                append_transition(self.store,case_id=case_id,tenant_id=tenant_id,source=state,
                    target=CaseState.REPAIR_SUBMITTING,reason="approval_confirmed"); state=CaseState.REPAIR_SUBMITTING
            decision=DecisionEnvelope(decision=DecisionKind.PROPOSE_TOOL,tool_name=proposal.tool_name,
                arguments=thaw_json(proposal.arguments),evidence_ids=("approved_draft",),confidence=1,user_message="Repair submitted")
            current=self.store.get_case(case_id,tenant_id=tenant_id)
            identity=ExecutionIdentity(case_id,current.version,state,tenant_id,case.customer_ref,"runtime",approver_id)
            outcome=self.executor.execute(AcceptedDecision(decision,1),identity=identity,approval=confirmation)
            if outcome.status is ExecutionStatus.SUCCEEDED:
                if state is CaseState.REPAIR_SUBMITTING:
                    append_transition(self.store,case_id=case_id,tenant_id=tenant_id,source=state,
                        target=CaseState.REPAIR_CREATED,reason="repair_verified")
                return self._result(RuntimeResultKind.TOOL_RESULT,case_id,CaseState.REPAIR_CREATED,"Repair ticket created",payload=thaw_json(outcome.result))
            if outcome.status is ExecutionStatus.FAILED and state is CaseState.REPAIR_SUBMITTING:
                append_transition(self.store,case_id=case_id,tenant_id=tenant_id,source=state,target=CaseState.FAILED,reason="repair_failed")
                state=CaseState.FAILED
            return self._result(RuntimeResultKind.RECOVERABLE_FAILURE,case_id,state,"Repair status requires reconciliation",payload={"code":outcome.code})

    def request_handoff(self, *, case_id: str, tenant_id: str,
                        reason: str = "customer_request") -> RuntimeTurnResult:
        with self._case_lock(case_id):
            self.handoff.request(case_id=case_id,tenant_id=tenant_id,reason=reason,safety=False)
            return self._result(RuntimeResultKind.HANDOFF,case_id,CaseState.ESCALATED,
                "A human operator has been requested")

    def _evidence(self,case_id,tenant_id):
        refs=[]; fields={}
        for run in self.store.list_tool_runs(case_id,tenant_id=tenant_id):
            if run.status != "succeeded" or run.result is None: continue
            data=thaw_json(run.result); result=data.get("result",data)
            if not isinstance(result,dict): continue
            for key in ("device_ref","serial_number","manufacturer","model","coverage","expires_at","draft_ref","issue_code","summary"):
                if key in result: fields[key]=result[key]
            identifier=f"{run.tool_name}:{run.tool_run_id}"
            if run.tool_name == "validate_device" and "device_ref" in result: identifier=f"device:{result['device_ref']}"
            elif run.tool_name == "get_warranty_status" and "device_ref" in result: identifier=f"warranty:{result['device_ref']}"
            if "draft_ref" in result: identifier=f"draft:{result['draft_ref']}"
            refs.append(EvidenceRef(id=identifier,source=run.tool_name,summary=run.tool_name,metadata={"tool_run_id":run.tool_run_id}))
        return tuple(refs),fields

    def _draft_for(self,case_id,tenant_id,draft_ref):
        for run in reversed(self.store.list_tool_runs(case_id,tenant_id=tenant_id)):
            if run.status=="succeeded" and run.result:
                data=thaw_json(run.result).get("result",{})
                if isinstance(data,dict) and data.get("draft_ref")==draft_ref:
                    try: return RepairDraft.model_validate(data, strict=False)
                    except Exception: return None
        return None

    def _reject(self,case_id,tenant_id,state,code,tool):
        self._event(case_id,tenant_id,"decision_rejected",{"code":code,"tool_name":tool})
        events=self.store.list_events(case_id,tenant_id=tenant_id); count=0
        for event in reversed(events):
            if event.event_type=="decision_rejected": count+=1
            elif event.event_type=="decision_accepted": break
        if count>=2:
            self.handoff.request(case_id=case_id,tenant_id=tenant_id,reason="repeated_rejection",safety=False)
            return self._result(RuntimeResultKind.HANDOFF,case_id,CaseState.ESCALATED,"A human operator has been requested")
        return self._result(RuntimeResultKind.CLARIFICATION,case_id,state,"Please clarify the device issue and requested outcome")

    @staticmethod
    def _unsafe(message):
        text=message.casefold()
        return bool(re.search(r"\b(swelling|swollen|smoking|smoke|fire|overheating)\b",text)
            or re.search(r"(电池.{0,8})?(鼓包|膨胀|冒烟|起火|过热)",text))

    @staticmethod
    def _result(kind,case_id,state,message,approval_id=None,citations=(),payload=None):
        return RuntimeTurnResult(kind,case_id,state,message,approval_id,tuple(citations),_freeze_payload(payload or {}))


Runtime = HarnessRuntime
