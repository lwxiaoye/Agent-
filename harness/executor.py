"""Fail-closed tool execution with approval and idempotency enforcement."""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from enum import StrEnum
from threading import Lock, RLock
from typing import Any, Mapping

from pydantic import BaseModel

from connectors.base import ConnectorTimeout, InvalidConnectorResponse, NotFound, PermissionDenied, SupportScope, UncertainWrite
from harness.approvals import ApprovalConfirmation, ApprovalInvalid, ApprovalProposal, ApprovalService
from harness.context import strict_json_snapshot
from harness.decision_gateway import AcceptedDecision
from harness.envelopes import DecisionEnvelope, DecisionKind
from harness.state_machine import CaseState
from harness.store import CaseStore, IdempotencyConflict, freeze_json_object, thaw_json
from harness.verifier import ResultVerifier, VerificationFailed
from tools.contracts import RiskLevel
from tools.registry import ToolRegistry
from tools.support_tools import SupportExecutionContext


class ExecutionRejected(ValueError):
    def __init__(self, code: str): self.code=code; super().__init__(f"execution rejected: {code}")


class ExecutionStatus(StrEnum):
    SUCCEEDED="succeeded"
    FAILED="failed"
    FAILED_SAFE="failed_safe"


@dataclass(frozen=True, slots=True)
class ExecutionIdentity:
    case_id: str
    case_version: int
    state: CaseState
    tenant_id: str
    customer_ref: str
    actor_id: str
    approver_id: str | None = None

    def __post_init__(self):
        if any(not isinstance(v,str) or not v.strip() for v in (self.case_id,self.tenant_id,self.customer_ref,self.actor_id)):
            raise ValueError("execution identity fields are required")
        if self.approver_id is not None and (not isinstance(self.approver_id,str) or not self.approver_id.strip()): raise ValueError("invalid approver identity")
        if isinstance(self.case_version,bool) or not isinstance(self.case_version,int) or self.case_version < 0: raise ValueError("invalid case version")
        if not isinstance(self.state,CaseState): raise ValueError("invalid case state")


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    status: ExecutionStatus
    result: Any = None
    code: str | None = None
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        if self.result is not None:
            object.__setattr__(self,"result",freeze_json_object(self.result))


_KEY_LOCKS_GUARD=RLock()
_KEY_LOCKS: dict[str,Lock]={}


class ToolExecutor:
    def __init__(self, *, registry: ToolRegistry, store: CaseStore, approval_service: ApprovalService, connector: Any | None = None, verifier: ResultVerifier | None = None):
        self.registry=registry; self.store=store; self.approval_service=approval_service; self.connector=connector; self.verifier=verifier or ResultVerifier()

    def _lock(self,key: str) -> Lock:
        with _KEY_LOCKS_GUARD: return _KEY_LOCKS.setdefault(key,Lock())

    def execute(self, accepted: AcceptedDecision, *, identity: ExecutionIdentity, approval: ApprovalConfirmation | None = None) -> ExecutionOutcome:
        identity=self._validated_identity(identity)
        try:
            if (type(accepted) is not AcceptedDecision or type(accepted.decision) is not DecisionEnvelope
                    or type(accepted.required_tool_calls) is not int or accepted.required_tool_calls != 1): raise ValueError
            raw=accepted.decision.model_dump(mode="python")
            validated=DecisionEnvelope.model_validate(raw)
            if validated.decision is not DecisionKind.PROPOSE_TOOL or not validated.tool_name: raise ValueError
            arguments=strict_json_snapshot(validated.arguments,reject_protected=True,allow_tuples=True)
        except Exception: raise ExecutionRejected("invalid_decision") from None
        try:
            if approval is not None:
                if (type(approval) is not ApprovalConfirmation or type(approval.proposal) is not ApprovalProposal
                        or type(approval.proposal.tool_version) is not str): raise ValueError
                tool=self.registry.get_executable(validated.tool_name,version=approval.proposal.tool_version)
            else: tool=self.registry.get_executable(validated.tool_name)
        except Exception: raise ExecutionRejected("tool_unavailable") from None
        if tool.risk is RiskLevel.FORBIDDEN or identity.state not in tool.allowed_states: raise ExecutionRejected("state_forbidden")
        if tool.risk is RiskLevel.WRITE:
            if approval is None or identity.approver_id is None: raise ExecutionRejected("approval_required")
            try: self.approval_service.assert_valid(approval,case_id=identity.case_id,case_version=identity.case_version,tool_name=tool.name,tool_version=tool.version,arguments=arguments,approved_draft=approval.proposal.approved_draft,approver_id=identity.approver_id)
            except ApprovalInvalid: raise ExecutionRejected("approval_invalid") from None
            key=hashlib.sha256((identity.case_id+tool.name+approval.approval_digest).encode()).hexdigest()
        else:
            if approval is not None: raise ExecutionRejected("unexpected_approval")
            key=hashlib.sha256((identity.case_id+tool.name+repr(arguments)).encode()).hexdigest()
        with self._lock(key):
            approved_draft=approval.proposal.approved_draft if approval is not None else None
            return self._execute_locked(tool,arguments,identity,key,approved_draft)

    def _validated_identity(self, value: Any) -> ExecutionIdentity:
        try:
            if type(value) is not ExecutionIdentity: raise TypeError
            for field in (value.case_id,value.tenant_id,value.customer_ref,value.actor_id):
                if type(field) is not str or not field.strip(): raise TypeError
            if type(value.case_version) is not int or value.case_version < 0 or type(value.state) is not CaseState: raise TypeError
            if value.approver_id is not None and (type(value.approver_id) is not str or not value.approver_id.strip()): raise TypeError
            identity=ExecutionIdentity(value.case_id,value.case_version,value.state,value.tenant_id,value.customer_ref,value.actor_id,value.approver_id)
            case=self.store.get_case(identity.case_id)
            if (type(case.case_id) is not str or type(case.tenant_id) is not str or type(case.customer_ref) is not str
                    or type(case.version) is not int or not hmac.compare_digest(case.case_id,identity.case_id)
                    or not hmac.compare_digest(case.tenant_id,identity.tenant_id)
                    or not hmac.compare_digest(case.customer_ref,identity.customer_ref)
                    or case.version != identity.case_version): raise TypeError
            return identity
        except Exception: raise ExecutionRejected("invalid_identity") from None

    def _execute_locked(self, tool: Any, arguments: Mapping[str,Any], identity: ExecutionIdentity, key: str, approved_draft: Any) -> ExecutionOutcome:
        try:
            for old in self.store.list_tool_runs(identity.case_id,tenant_id=identity.tenant_id):
                if old.idempotency_key == key:
                    return self._replay(old,key)
            run=self.store.create_tool_run(identity.case_id,expected_version=identity.case_version,tool_name=tool.name,arguments=arguments,idempotency_key=key,tenant_id=identity.tenant_id)
        except IdempotencyConflict:
            try:
                winner=next(item for item in self.store.list_tool_runs(identity.case_id,tenant_id=identity.tenant_id) if item.idempotency_key == key)
                return self._replay(winner,key)
            except Exception: return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="execution_in_progress",idempotency_key=key)
        except Exception:
            return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="ledger_unavailable",idempotency_key=key)
        scope=SupportScope(tenant_id=identity.tenant_id,customer_ref=identity.customer_ref)
        context=SupportExecutionContext(scope=scope,idempotency_key=key if tool.risk is RiskLevel.WRITE else None)
        try:
            if tool.input_model is None: raise ValueError
            request=tool.input_model.model_validate(arguments,strict=True)
            provisional=self._invoke(tool,request,context)
            if tool.output_model is not None:
                provisional=tool.output_model.model_validate(provisional,strict=True)
            if tool.name == "create_repair_ticket":
                if self.connector is None: raise VerificationFailed("connector_missing")
                provisional=self.verifier.verify_repair_ticket(connector=self.connector,scope=scope,approved_draft=approved_draft,provisional_ticket=provisional).ticket
            result=self._safe_result(provisional)
            outcome=ExecutionOutcome(ExecutionStatus.SUCCEEDED,result,idempotency_key=key)
            self.store.update_tool_run(identity.case_id,run.tool_run_id,expected_version=identity.case_version,status="succeeded",result=self._outcome_payload(outcome,tool.name),tenant_id=identity.tenant_id)
            return outcome
        except VerificationFailed as exc:
            return self._fail(run,identity,key,ExecutionStatus.FAILED_SAFE,exc.code)
        except (ConnectorTimeout, InvalidConnectorResponse, NotFound, PermissionDenied, ValueError, TypeError):
            return self._fail(run,identity,key,ExecutionStatus.FAILED,"domain_failure")
        except Exception:
            return self._fail(run,identity,key,ExecutionStatus.FAILED_SAFE,"execution_uncertain")

    def _invoke(self, tool: Any, request: Any, context: SupportExecutionContext) -> Any:
        attempts=0
        while True:
            try: return tool.handler(request,execution_context=context)
            except (UncertainWrite,ConnectorTimeout) as error:
                if tool.name != "create_repair_ticket" or self.connector is None:
                    if isinstance(error,ConnectorTimeout) and tool.risk is RiskLevel.READ and attempts < tool.max_retries:
                        attempts += 1; continue
                    raise
                try: found=self.connector.get_repair_ticket_by_idempotency_key(scope=context.scope,idempotency_key=context.idempotency_key)
                except Exception: raise VerificationFailed("lookup_uncertain") from None
                if found is not None: return found
                if attempts >= 1: raise VerificationFailed("write_uncertain")
                attempts += 1

    @staticmethod
    def _safe_result(value: Any) -> dict[str,Any]:
        if isinstance(value,BaseModel): return value.model_dump(mode="json")
        if isinstance(value,Mapping): return strict_json_snapshot(value)
        return {"value":strict_json_snapshot(value)}

    def _fail(self, run: Any, identity: ExecutionIdentity, key: str, status: ExecutionStatus, code: str) -> ExecutionOutcome:
        outcome=ExecutionOutcome(status,code=code,idempotency_key=key)
        try: self.store.update_tool_run(identity.case_id,run.tool_run_id,expected_version=identity.case_version,status="failed",result=self._outcome_payload(outcome,run.tool_name),tenant_id=identity.tenant_id)
        except Exception: return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="ledger_terminal_failed",idempotency_key=key)
        return outcome

    @staticmethod
    def _outcome_payload(outcome: ExecutionOutcome, tool_name: str) -> dict[str,Any]:
        return {"outcome_status":outcome.status.value,"error_code":outcome.code,"result":outcome.result,
                "tool_name":tool_name,"idempotency_key":outcome.idempotency_key}

    @staticmethod
    def _replay(record: Any, key: str) -> ExecutionOutcome:
        if record.status == "pending": return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="execution_in_progress",idempotency_key=key)
        try:
            payload=thaw_json(record.result)
            if (type(payload) is not dict or payload.get("idempotency_key") != key
                    or payload.get("tool_name") != record.tool_name): raise ValueError
            status=ExecutionStatus(payload["outcome_status"])
            code=payload.get("error_code"); result=payload.get("result")
            if code is not None and type(code) is not str: raise ValueError
            return ExecutionOutcome(status,result,code,key)
        except Exception: return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="ledger_corrupt",idempotency_key=key)


Executor = ToolExecutor
