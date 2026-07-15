"""Fail-closed tool execution with approval and idempotency enforcement."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from threading import Lock, RLock
from typing import Any, Mapping

from pydantic import BaseModel

from connectors.base import ConnectorTimeout, InvalidConnectorResponse, NotFound, PermissionDenied, SupportScope, UncertainWrite
from harness.approvals import ApprovalConfirmation, ApprovalInvalid, ApprovalService
from harness.context import strict_json_snapshot
from harness.decision_gateway import AcceptedDecision
from harness.envelopes import DecisionEnvelope, DecisionKind
from harness.state_machine import CaseState
from harness.store import CaseStore, IdempotencyConflict, RecordConflict, thaw_json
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


_KEY_LOCKS_GUARD=RLock()
_KEY_LOCKS: dict[str,Lock]={}


class ToolExecutor:
    def __init__(self, *, registry: ToolRegistry, store: CaseStore, approval_service: ApprovalService, connector: Any | None = None, verifier: ResultVerifier | None = None):
        self.registry=registry; self.store=store; self.approval_service=approval_service; self.connector=connector; self.verifier=verifier or ResultVerifier()

    def _lock(self,key: str) -> Lock:
        with _KEY_LOCKS_GUARD: return _KEY_LOCKS.setdefault(key,Lock())

    def execute(self, accepted: AcceptedDecision, *, identity: ExecutionIdentity, approval: ApprovalConfirmation | None = None) -> ExecutionOutcome:
        if type(identity) is not ExecutionIdentity: raise ExecutionRejected("invalid_identity")
        try:
            if (type(accepted) is not AcceptedDecision or type(accepted.decision) is not DecisionEnvelope
                    or type(accepted.required_tool_calls) is not int or accepted.required_tool_calls != 1): raise ValueError
            raw=accepted.decision.model_dump(mode="python")
            validated=DecisionEnvelope.model_validate(raw)
            if validated.decision is not DecisionKind.PROPOSE_TOOL or not validated.tool_name: raise ValueError
            arguments=strict_json_snapshot(validated.arguments,reject_protected=True,allow_tuples=True)
        except Exception: raise ExecutionRejected("invalid_decision") from None
        try: tool=self.registry.get_executable(validated.tool_name)
        except Exception: raise ExecutionRejected("tool_unavailable") from None
        if tool.risk is RiskLevel.FORBIDDEN or identity.state not in tool.allowed_states: raise ExecutionRejected("state_forbidden")
        if tool.risk is RiskLevel.WRITE:
            if approval is None or identity.approver_id is None: raise ExecutionRejected("approval_required")
            try: self.approval_service.assert_valid(approval,case_id=identity.case_id,case_version=identity.case_version,tool_name=tool.name,arguments=arguments,approver_id=identity.approver_id)
            except ApprovalInvalid: raise ExecutionRejected("approval_invalid") from None
            key=hashlib.sha256((identity.case_id+tool.name+approval.approval_digest).encode()).hexdigest()
        else:
            if approval is not None: raise ExecutionRejected("unexpected_approval")
            key=hashlib.sha256((identity.case_id+tool.name+repr(arguments)).encode()).hexdigest()
        with self._lock(key):
            return self._execute_locked(tool,arguments,identity,key)

    def _execute_locked(self, tool: Any, arguments: Mapping[str,Any], identity: ExecutionIdentity, key: str) -> ExecutionOutcome:
        try:
            for old in self.store.list_tool_runs(identity.case_id,tenant_id=identity.tenant_id):
                if old.idempotency_key == key:
                    if old.status == "succeeded": return ExecutionOutcome(ExecutionStatus.SUCCEEDED,thaw_json(old.result) if old.result else None,idempotency_key=key)
                    return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="execution_already_attempted",idempotency_key=key)
            run=self.store.create_tool_run(identity.case_id,expected_version=identity.case_version,tool_name=tool.name,arguments=arguments,idempotency_key=key,tenant_id=identity.tenant_id)
        except IdempotencyConflict:
            return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="idempotency_conflict",idempotency_key=key)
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
                provisional=self.verifier.verify_repair_ticket(connector=self.connector,scope=scope,approved_draft_ref=request.draft_ref,provisional_ticket=provisional).ticket
            result=self._safe_result(provisional)
            self.store.update_tool_run(identity.case_id,run.tool_run_id,expected_version=identity.case_version,status="succeeded",result=result,tenant_id=identity.tenant_id)
            return ExecutionOutcome(ExecutionStatus.SUCCEEDED,result,idempotency_key=key)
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
            except UncertainWrite:
                if tool.name != "create_repair_ticket" or self.connector is None: raise
                try: found=self.connector.get_repair_ticket_by_idempotency_key(scope=context.scope,idempotency_key=context.idempotency_key)
                except Exception: raise VerificationFailed("lookup_uncertain") from None
                if found is not None: return found
                if attempts >= 1: raise VerificationFailed("write_uncertain")
                attempts += 1
            except ConnectorTimeout:
                if tool.risk is not RiskLevel.READ or attempts >= tool.max_retries: raise
                attempts += 1

    @staticmethod
    def _safe_result(value: Any) -> dict[str,Any]:
        if isinstance(value,BaseModel): return value.model_dump(mode="json")
        if isinstance(value,Mapping): return strict_json_snapshot(value)
        return {"value":strict_json_snapshot(value)}

    def _fail(self, run: Any, identity: ExecutionIdentity, key: str, status: ExecutionStatus, code: str) -> ExecutionOutcome:
        try: self.store.update_tool_run(identity.case_id,run.tool_run_id,expected_version=identity.case_version,status="failed",result={"code":code,"status":status.value},tenant_id=identity.tenant_id)
        except Exception: return ExecutionOutcome(ExecutionStatus.FAILED_SAFE,code="ledger_terminal_failed",idempotency_key=key)
        return ExecutionOutcome(status,code=code,idempotency_key=key)


Executor = ToolExecutor
