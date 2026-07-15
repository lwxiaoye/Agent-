from harness.handoff import HandoffService, HandoffSummary
from harness.state_machine import CaseState
from harness.store import InMemoryCaseStore
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock


class Connector:
    def __init__(self, fail=False): self.calls=0; self.fail=fail
    def request_human_handoff(self, **kwargs):
        self.calls += 1
        if self.fail: raise RuntimeError("private token=secret")
        return object()


def test_summary_is_immutable_deterministic_and_redacted():
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="cust")
    store.append_event(case.case_id,expected_version=0,event_type="customer_message",payload={"message":"battery bad token=secret"})
    service=HandoffService(store=store,connector=Connector())
    one=service.build_summary(case_id=case.case_id,tenant_id="t",reason="policy",safety=False)
    two=service.build_summary(case_id=case.case_id,tenant_id="t",reason="policy",safety=False)
    assert one == two and isinstance(one,HandoffSummary) and "secret" not in one.issue_summary


def test_handoff_claim_is_once_and_delivery_failure_keeps_escalated():
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="cust")
    connector=Connector(fail=True); service=HandoffService(store=store,connector=connector)
    first=service.request(case_id=case.case_id,tenant_id="t",reason="safety",safety=True)
    second=service.request(case_id=case.case_id,tenant_id="t",reason="safety",safety=True)
    assert first.state is second.state is CaseState.ESCALATED and connector.calls == 1
    assert [e.event_type for e in store.list_events(case.case_id)].count("handoff_delivery_failed") == 1


def test_cross_worker_handoff_claim_delivers_once():
    class RacingStore(InMemoryCaseStore):
        barrier=Barrier(2)
        def append_event(self,*args,**kwargs):
            if kwargs.get("event_type")=="case_state_changed": self.barrier.wait()
            return super().append_event(*args,**kwargs)
    store=RacingStore(); case=store.create_case(tenant_id="t",customer_ref="cust")
    connector=Connector(); services=[HandoffService(store=store,connector=connector) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda service:service.request(case_id=case.case_id,
            tenant_id="t",reason="policy"),services))
    assert connector.calls == 1 and all(result.state is CaseState.ESCALATED for result in results)
