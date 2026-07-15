from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from harness.approvals import ApprovalAlreadyConfirmed, ApprovalInvalid, ApprovalService


class Clock:
    def __init__(self): self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    def __call__(self): return self.now


def test_approval_is_bound_to_case_version_tool_and_arguments():
    clock = Clock(); service = ApprovalService(clock=clock)
    proposal = service.propose(case_id="c", case_version=3, tool_name="create_repair_ticket", arguments={"draft_ref": "D-1"})
    confirmation = service.confirm(proposal, approver_id="agent-1")
    service.assert_valid(confirmation, case_id="c", case_version=3, tool_name="create_repair_ticket", arguments={"draft_ref": "D-1"}, approver_id="agent-1")
    with pytest.raises(ApprovalInvalid) as error:
        service.assert_valid(confirmation, case_id="c", case_version=4, tool_name="create_repair_ticket", arguments={"draft_ref": "D-1"}, approver_id="agent-1")
    assert error.value.code == "binding_mismatch"


def test_expiry_boundary_and_clock_rollback_fail_closed():
    clock = Clock(); service = ApprovalService(clock=clock)
    p = service.propose(case_id="c", case_version=1, tool_name="write", arguments={}, ttl=timedelta(seconds=1))
    c = service.confirm(p, approver_id="a")
    clock.now = p.expires_at
    with pytest.raises(ApprovalInvalid, match="expired"): service.assert_valid(c, case_id="c", case_version=1, tool_name="write", arguments={}, approver_id="a")
    clock.now = p.created_at - timedelta(microseconds=1)
    with pytest.raises(ApprovalInvalid) as e: service.assert_valid(c, case_id="c", case_version=1, tool_name="write", arguments={}, approver_id="a")
    assert e.value.code == "clock_invalid"


def test_forgery_other_service_and_double_confirmation_are_rejected():
    service = ApprovalService(); other = ApprovalService()
    p = service.propose(case_id="c", case_version=1, tool_name="write", arguments={"x": 1})
    c = service.confirm(p, approver_id="a")
    with pytest.raises(ApprovalAlreadyConfirmed): service.confirm(p, approver_id="a")
    with pytest.raises(ApprovalInvalid): other.assert_valid(c, case_id="c", case_version=1, tool_name="write", arguments={"x": 1}, approver_id="a")


def test_concurrent_confirmation_has_one_winner():
    s = ApprovalService(); p = s.propose(case_id="c", case_version=1, tool_name="write", arguments={})
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(s.confirm, p, approver_id="a") for _ in range(8)]
    assert sum(f.exception() is None for f in futures) == 1
    assert sum(isinstance(f.exception(), ApprovalAlreadyConfirmed) for f in futures) == 7


def test_protected_and_non_json_arguments_are_rejected_without_leaking_values():
    s = ApprovalService()
    with pytest.raises(ApprovalInvalid) as e: s.propose(case_id="c", case_version=1, tool_name="w", arguments={"password": "TOPSECRET"})
    assert "TOPSECRET" not in str(e.value)
    with pytest.raises(ApprovalInvalid): s.propose(case_id="c", case_version=1, tool_name="w", arguments={"x": float("nan")})

def test_copies_and_object_setattr_tampering_are_rejected():
    s=ApprovalService(); p=s.propose(case_id="c",case_version=1,tool_name="w",arguments={"x":1})
    with pytest.raises(ApprovalInvalid): s.confirm(replace(p),approver_id="a")
    c=s.confirm(p,approver_id="a")
    copied=replace(c)
    with pytest.raises(ApprovalInvalid): s.assert_valid(copied,case_id="c",case_version=1,tool_name="w",arguments={"x":1},approver_id="a")
    object.__setattr__(c,"approver_id","attacker")
    with pytest.raises(ApprovalInvalid) as error: s.assert_valid(c,case_id="c",case_version=1,tool_name="w",arguments={"x":1},approver_id="attacker")
    assert error.value.code == "forged"
