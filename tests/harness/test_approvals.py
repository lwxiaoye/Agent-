from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from connectors.base import RepairDraft

from harness.approvals import ApprovalAlreadyConfirmed, ApprovalInvalid, ApprovalService
from harness.store import InMemoryCaseStore, freeze_json_object, thaw_json


class Clock:
    def __init__(self): self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    def __call__(self): return self.now

APPROVED_DRAFT = RepairDraft(draft_ref="D-1",device_ref="DEV-1",issue_code="BATTERY",summary="battery",created_at=datetime(2026,1,1,tzinfo=timezone.utc))

def propose(service, **overrides):
    values=dict(case_id="c",tenant_id="t",case_version=1,tool_name="write",tool_version="1.0.0",arguments={})
    values.update(overrides); return service.propose(**values)


def test_approval_is_bound_to_case_version_tool_and_arguments():
    clock = Clock(); service = ApprovalService(clock=clock)
    proposal = service.propose(case_id="c",tenant_id="t", case_version=3, tool_name="create_repair_ticket", tool_version="1.0.0", arguments={"draft_ref": "D-1"}, approved_draft=APPROVED_DRAFT)
    confirmation = service.confirm(proposal, approver_id="agent-1",tenant_id="t")
    service.assert_valid(confirmation, case_id="c",tenant_id="t", case_version=3, tool_name="create_repair_ticket", tool_version="1.0.0", arguments={"draft_ref": "D-1"}, approved_draft=APPROVED_DRAFT, approver_id="agent-1")
    with pytest.raises(ApprovalInvalid) as error:
        service.assert_valid(confirmation, case_id="c",tenant_id="t", case_version=4, tool_name="create_repair_ticket", tool_version="1.0.0", arguments={"draft_ref": "D-1"}, approved_draft=APPROVED_DRAFT, approver_id="agent-1")
    assert error.value.code == "binding_mismatch"


def test_expiry_boundary_and_clock_rollback_fail_closed():
    clock = Clock(); service = ApprovalService(clock=clock)
    p = propose(service,ttl=timedelta(seconds=1))
    c = service.confirm(p, approver_id="a",tenant_id="t")
    clock.now = p.expires_at
    with pytest.raises(ApprovalInvalid, match="expired"): service.assert_valid(c, case_id="c",tenant_id="t", case_version=1, tool_name="write",tool_version="1.0.0", arguments={},approved_draft=None, approver_id="a")
    clock.now = p.created_at - timedelta(microseconds=1)
    with pytest.raises(ApprovalInvalid) as e: service.assert_valid(c, case_id="c",tenant_id="t", case_version=1, tool_name="write",tool_version="1.0.0", arguments={},approved_draft=None, approver_id="a")
    assert e.value.code == "clock_invalid"


def test_forgery_other_service_and_double_confirmation_are_rejected():
    service = ApprovalService(); other = ApprovalService()
    p = propose(service,arguments={"x":1})
    c = service.confirm(p, approver_id="a",tenant_id="t")
    with pytest.raises(ApprovalAlreadyConfirmed): service.confirm(p, approver_id="a",tenant_id="t")
    with pytest.raises(ApprovalInvalid): other.assert_valid(c, case_id="c",tenant_id="t", case_version=1, tool_name="write",tool_version="1.0.0", arguments={"x": 1},approved_draft=None, approver_id="a")


def test_concurrent_confirmation_has_one_winner():
    s = ApprovalService(); p = propose(s)
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(s.confirm, p, approver_id="a",tenant_id="t") for _ in range(8)]
    assert sum(f.exception() is None for f in futures) == 1
    assert sum(isinstance(f.exception(), ApprovalAlreadyConfirmed) for f in futures) == 7


def test_protected_and_non_json_arguments_are_rejected_without_leaking_values():
    s = ApprovalService()
    with pytest.raises(ApprovalInvalid) as e: propose(s,tool_name="w",arguments={"password":"TOPSECRET"})
    assert "TOPSECRET" not in str(e.value)
    with pytest.raises(ApprovalInvalid): propose(s,tool_name="w",arguments={"x":float("nan")})

def test_copies_and_object_setattr_tampering_are_rejected():
    s=ApprovalService(); p=propose(s,tool_name="w",arguments={"x":1})
    with pytest.raises(ApprovalInvalid): s.confirm(replace(p),approver_id="a",tenant_id="t")
    c=s.confirm(p,approver_id="a",tenant_id="t")
    copied=replace(c)
    with pytest.raises(ApprovalInvalid): s.assert_valid(copied,case_id="c",tenant_id="t",case_version=1,tool_name="w",tool_version="1.0.0",arguments={"x":1},approved_draft=None,approver_id="a")
    object.__setattr__(c,"approver_id","attacker")
    with pytest.raises(ApprovalInvalid) as error: s.assert_valid(c,case_id="c",tenant_id="t",case_version=1,tool_name="w",tool_version="1.0.0",arguments={"x":1},approved_draft=None,approver_id="attacker")
    assert error.value.code == "forged"

class EvilStr(str):
    def __eq__(self, other): raise AssertionError("attacker equality called")

@pytest.mark.parametrize("field",["case_id","tool_name","tool_version","approver_id"])
def test_identity_primitives_reject_string_subclasses_without_equality(field):
    s=ApprovalService()
    if field == "approver_id":
        p=propose(s)
        with pytest.raises(ApprovalInvalid): s.confirm(p,approver_id=EvilStr("a"),tenant_id="t")
    else:
        values={field:EvilStr("c" if field=="case_id" else "write" if field=="tool_name" else "1.0.0")}
        with pytest.raises(ApprovalInvalid): propose(s,**values)

def test_bool_case_version_and_other_tool_version_or_draft_are_rejected():
    s=ApprovalService()
    with pytest.raises(ApprovalInvalid): propose(s,case_version=True)
    p=propose(s,tool_name="create_repair_ticket",arguments={"draft_ref":"D-1"},approved_draft=APPROVED_DRAFT)
    c=s.confirm(p,approver_id="a",tenant_id="t")
    other=APPROVED_DRAFT.model_copy(update={"device_ref":"DEV-2"})
    for version,draft in [("2.0.0",APPROVED_DRAFT),("1.0.0",other)]:
        with pytest.raises(ApprovalInvalid): s.assert_valid(c,case_id="c",tenant_id="t",case_version=1,tool_name="create_repair_ticket",tool_version=version,arguments={"draft_ref":"D-1"},approved_draft=draft,approver_id="a")

class TimeSpoof:
    def __init__(self): self.called=False
    def isoformat(self): self.called=True; raise AssertionError("isoformat called")
    def __lt__(self,other): self.called=True; raise AssertionError("comparison called")
    def __ge__(self,other): self.called=True; raise AssertionError("comparison called")

@pytest.mark.parametrize("field",["created_at","expires_at"])
def test_proposal_time_object_spoof_is_rejected_before_method_or_comparison(field):
    s=ApprovalService(); p=propose(s); spoof=TimeSpoof(); object.__setattr__(p,field,spoof)
    with pytest.raises(ApprovalInvalid): s.confirm(p,approver_id="a",tenant_id="t")
    assert spoof.called is False

def test_confirmation_time_object_spoof_is_rejected_before_isoformat():
    s=ApprovalService(); p=propose(s); c=s.confirm(p,approver_id="a",tenant_id="t"); spoof=TimeSpoof(); object.__setattr__(c,"confirmed_at",spoof)
    with pytest.raises(ApprovalInvalid): s.assert_valid(c,case_id="c",tenant_id="t",case_version=1,tool_name="write",tool_version="1.0.0",arguments={},approved_draft=None,approver_id="a")
    assert spoof.called is False

@pytest.mark.parametrize("bad_now",[
    TimeSpoof(), datetime(2026,1,1), datetime(2026,1,1,tzinfo=timezone(timedelta(hours=8)))
])
def test_clock_must_return_exact_utc_datetime(bad_now):
    with pytest.raises(ApprovalInvalid): propose(ApprovalService(clock=lambda:bad_now))

def test_datetime_and_timedelta_subclasses_are_rejected():
    class DateSubclass(datetime): pass
    class DeltaSubclass(timedelta): pass
    bad=DateSubclass(2026,1,1,tzinfo=timezone.utc)
    with pytest.raises(ApprovalInvalid): propose(ApprovalService(clock=lambda:bad))
    with pytest.raises(ApprovalInvalid): propose(ApprovalService(),ttl=DeltaSubclass(seconds=1))

@pytest.mark.parametrize("delta",[timedelta(0),timedelta(microseconds=-1),timedelta(hours=24,microseconds=1)])
def test_constructor_ttl_must_be_positive_and_bounded(delta):
    with pytest.raises(ApprovalInvalid): propose(ApprovalService(),ttl=delta)

@pytest.mark.parametrize("created_delta,expiry_delta",[(timedelta(),timedelta()),(timedelta(),timedelta(hours=25)),(timedelta(seconds=2),timedelta(seconds=1))])
def test_mutated_proposal_time_order_and_ttl_are_rejected(created_delta,expiry_delta):
    clock=Clock(); s=ApprovalService(clock=clock); p=propose(s)
    object.__setattr__(p,"created_at",clock.now+created_delta); object.__setattr__(p,"expires_at",clock.now+expiry_delta)
    with pytest.raises(ApprovalInvalid): s.confirm(p,approver_id="a",tenant_id="t")

@pytest.mark.parametrize("confirmed_delta",[timedelta(microseconds=-1),timedelta(minutes=16)])
def test_confirmation_time_must_be_inside_proposal_interval(confirmed_delta):
    clock=Clock(); s=ApprovalService(clock=clock); p=propose(s); c=s.confirm(p,approver_id="a",tenant_id="t")
    object.__setattr__(c,"confirmed_at",p.created_at+confirmed_delta)
    with pytest.raises(ApprovalInvalid): s.assert_valid(c,case_id="c",tenant_id="t",case_version=1,tool_name="write",tool_version="1.0.0",arguments={},approved_draft=None,approver_id="a")

class DateTimeSubclass(datetime): pass

@pytest.mark.parametrize("field,bad",[
    ("created_at",datetime(2026,1,1)),
    ("expires_at",datetime(2026,1,2,tzinfo=timezone(timedelta(hours=8)))),
    ("created_at",DateTimeSubclass(2026,1,1,tzinfo=timezone.utc)),
])
def test_each_proposal_time_requires_exact_utc_datetime(field,bad):
    s=ApprovalService(); p=propose(s); object.__setattr__(p,field,bad)
    with pytest.raises(ApprovalInvalid): s.confirm(p,approver_id="a",tenant_id="t")

@pytest.mark.parametrize("bad",[
    datetime(2026,1,1),
    datetime(2026,1,1,tzinfo=timezone(timedelta(hours=8))),
    DateTimeSubclass(2026,1,1,tzinfo=timezone.utc),
])
def test_confirmation_requires_exact_utc_datetime(bad):
    s=ApprovalService(); p=propose(s); c=s.confirm(p,approver_id="a",tenant_id="t"); object.__setattr__(c,"confirmed_at",bad)
    with pytest.raises(ApprovalInvalid): s.assert_valid(c,case_id="c",tenant_id="t",case_version=1,tool_name="write",tool_version="1.0.0",arguments={},approved_draft=None,approver_id="a")

def test_maximum_ttl_is_accepted_but_expiry_boundary_is_not():
    clock=Clock(); s=ApprovalService(clock=clock); p=propose(s,ttl=timedelta(hours=24)); c=s.confirm(p,approver_id="a",tenant_id="t")
    clock.now=p.expires_at
    with pytest.raises(ApprovalInvalid) as error: s.assert_valid(c,case_id="c",tenant_id="t",case_version=1,tool_name="write",tool_version="1.0.0",arguments={},approved_draft=None,approver_id="a")
    assert error.value.code == "expired"

@pytest.mark.parametrize("now,ttl",[
    (datetime.max.replace(tzinfo=timezone.utc),timedelta(microseconds=1)),
    (datetime.max.replace(tzinfo=timezone.utc)-timedelta(seconds=1),timedelta(seconds=2)),
])
def test_clock_near_datetime_max_normalizes_expiry_overflow(now,ttl):
    with pytest.raises(ApprovalInvalid) as error:
        propose(ApprovalService(clock=lambda:now),ttl=ttl)
    assert error.value.code in {"invalid_clock","invalid_ttl"}
    assert error.value.__cause__ is None

def test_persisted_approval_can_be_loaded_and_asserted_by_new_service():
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="c"); secret=b"s"*32
    first=ApprovalService(store=store,secret=secret); p=first.propose(case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={})
    c=first.confirm(p,approver_id="a",tenant_id="t")
    second=ApprovalService(store=store,secret=secret); loaded=second.load_confirmation(case_id=case.case_id,confirmation_id=c.confirmation_id,tenant_id="t")
    second.assert_valid(loaded,case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={},approved_draft=None,approver_id="a")

def test_secret_must_be_exact_bytes_and_long_enough():
    class BytesSubclass(bytes): pass
    for secret in (b"short",BytesSubclass(b"x"*32)):
        with pytest.raises(ValueError): ApprovalService(secret=secret)

def test_two_persistent_services_have_one_confirmation_winner():
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="c"); secret=b"z"*32
    first=ApprovalService(store=store,secret=secret); second=ApprovalService(store=store,secret=secret)
    p=first.propose(case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={})
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(service.confirm,p,approver_id="a",tenant_id="t") for service in (first,second)]
    assert sum(f.exception() is None for f in futures)==1
    assert sum(isinstance(f.exception(),ApprovalAlreadyConfirmed) for f in futures)==1

def test_persisted_approval_tenant_is_bound_across_all_operations():
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="tenant-a",customer_ref="c"); secret=b"q"*32
    first=ApprovalService(store=store,secret=secret); second=ApprovalService(store=store,secret=secret)
    with pytest.raises(ApprovalInvalid): first.propose(case_id=case.case_id,tenant_id="tenant-b",case_version=0,tool_name="write",tool_version="1.0.0",arguments={})
    proposal=first.propose(case_id=case.case_id,tenant_id="tenant-a",case_version=0,tool_name="write",tool_version="1.0.0",arguments={})
    with pytest.raises(ApprovalInvalid): first.confirm(proposal,approver_id="a",tenant_id="tenant-b")
    confirmation=first.confirm(proposal,approver_id="a",tenant_id="tenant-a")
    for operation in (
        lambda:second.load_confirmation(case_id=case.case_id,confirmation_id=confirmation.confirmation_id,tenant_id="tenant-b"),
        lambda:second.list_history(case_id=case.case_id,tenant_id="tenant-b"),
        lambda:second.assert_valid(confirmation,case_id=case.case_id,tenant_id="tenant-b",case_version=0,tool_name="write",tool_version="1.0.0",arguments={},approved_draft=None,approver_id="a"),
    ):
        with pytest.raises(ApprovalInvalid): operation()

@pytest.mark.parametrize("bad",[object(),b"0"*64,EvilStr("0"*64),"g"*64,"0"*63])
def test_persistent_digest_spoofs_raise_typed_approval_errors(bad):
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="c"); service=ApprovalService(store=store,secret=b"d"*32)
    proposal=service.propose(case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={})
    object.__setattr__(proposal,"proposal_digest",bad)
    with pytest.raises(ApprovalInvalid): service.confirm(proposal,approver_id="a",tenant_id="t")

def test_persistent_confirmation_digest_spoof_is_typed():
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="c"); service=ApprovalService(store=store,secret=b"d"*32)
    p=service.propose(case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={}); c=service.confirm(p,approver_id="a",tenant_id="t")
    object.__setattr__(c,"approval_digest",object())
    with pytest.raises(ApprovalInvalid): service.assert_valid(c,case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={},approved_draft=None,approver_id="a")

def test_persistent_history_merges_events_in_global_time_order():
    clock=Clock(); store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="c"); service=ApprovalService(store=store,secret=b"h"*32,clock=clock)
    p1=service.propose(case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={"n":1})
    clock.now+=timedelta(seconds=1); p2=service.propose(case_id=case.case_id,tenant_id="t",case_version=0,tool_name="write",tool_version="1.0.0",arguments={"n":2})
    clock.now+=timedelta(seconds=1); c1=service.confirm(p1,approver_id="a",tenant_id="t")
    assert [getattr(x,"proposal_id",getattr(x,"confirmation_id",None)) for x in service.list_history(case_id=case.case_id,tenant_id="t")]==[p1.proposal_id,p2.proposal_id,c1.confirmation_id]


@pytest.mark.parametrize("offset", [timezone.utc, timezone(timedelta(hours=8))])
def test_persisted_repair_draft_json_roundtrips_across_service_instances(offset):
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="c"); secret=b"r"*32
    draft=RepairDraft(draft_ref="D-1",device_ref="DEV-1",issue_code="BATTERY",summary="battery",
        created_at=datetime(2026,1,1,tzinfo=offset))
    first=ApprovalService(store=store,secret=secret)
    proposal=first.propose(case_id=case.case_id,tenant_id="t",case_version=0,
        tool_name="create_repair_ticket",tool_version="1.0.0",arguments={"draft_ref":"D-1"},approved_draft=draft)
    second=ApprovalService(store=store,secret=secret)
    loaded=second.list_history(case_id=case.case_id,tenant_id="t")[0]
    assert loaded.approved_draft == proposal.approved_draft


@pytest.mark.parametrize("mutation", ["bad_datetime", "extra", "wrong_type"])
def test_persisted_repair_draft_json_rejects_malformed_snapshots(mutation):
    store=InMemoryCaseStore(); case=store.create_case(tenant_id="t",customer_ref="c")
    service=ApprovalService(store=store,secret=b"m"*32)
    service.propose(case_id=case.case_id,tenant_id="t",case_version=0,
        tool_name="create_repair_ticket",tool_version="1.0.0",arguments={"draft_ref":"D-1"},approved_draft=APPROVED_DRAFT)
    record=store._approvals[case.case_id][0]; details=thaw_json(record.details); draft=details["approved_draft"]
    if mutation=="bad_datetime": draft["created_at"]="not-a-date"
    elif mutation=="extra": draft["credential"]="secret"
    else: draft["issue_code"]=1
    store._approvals[case.case_id][0]=replace(record,details=freeze_json_object(details))
    with pytest.raises(ApprovalInvalid) as error:
        service.list_history(case_id=case.case_id,tenant_id="t")
    assert error.value.code == "persistence_corrupt" and error.value.__cause__ is None
