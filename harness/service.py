"""Tenant-scoped application facade for API adapters."""
from __future__ import annotations

from harness.runtime import HarnessRuntime, RuntimeTurnResult
from harness.store import CaseStore


class AgentService:
    def __init__(self, *, store: CaseStore, runtime: HarnessRuntime):
        self._store, self._runtime = store, runtime

    def create_case(self, *, tenant_id: str, customer_ref: str):
        return self._store.create_case(tenant_id=tenant_id,customer_ref=customer_ref)

    def handle_message(self, *, case_id: str, tenant_id: str, message: str) -> RuntimeTurnResult:
        return self._runtime.handle_message(case_id=case_id,tenant_id=tenant_id,message=message)

    def confirm_approval(self, *, case_id: str, tenant_id: str, approval_id: str,
                         approver_id: str) -> RuntimeTurnResult:
        return self._runtime.confirm_approval(case_id=case_id,tenant_id=tenant_id,
            approval_id=approval_id,approver_id=approver_id)

    def request_handoff(self, *, case_id: str, tenant_id: str,
                        reason: str = "customer_request") -> RuntimeTurnResult:
        return self._runtime.request_handoff(case_id=case_id,tenant_id=tenant_id,reason=reason)

    def get_case(self, *, case_id: str, tenant_id: str):
        return self._store.get_case(case_id,tenant_id=tenant_id)

    def list_events(self, *, case_id: str, tenant_id: str):
        return tuple(self._store.list_events(case_id,tenant_id=tenant_id))

    def get_approval(self, *, case_id: str, tenant_id: str, approval_id: str):
        return self._store.get_approval(case_id,approval_id,tenant_id=tenant_id)


Service = AgentService
