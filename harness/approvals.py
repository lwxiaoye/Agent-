"""Append-only, service-issued approvals bound to an exact proposed action."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Any, Callable, Mapping
from uuid import uuid4

from harness.context import strict_json_snapshot
from harness.store import FrozenJsonMapping, freeze_json_object, thaw_json


class ApprovalInvalid(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"approval invalid: {code}")


class ApprovalAlreadyConfirmed(ApprovalInvalid):
    def __init__(self): super().__init__("already_confirmed")


@dataclass(frozen=True, slots=True)
class ApprovalProposal:
    proposal_id: str
    case_id: str
    case_version: int
    tool_name: str
    argument_digest: str
    arguments: FrozenJsonMapping
    created_at: datetime
    expires_at: datetime
    proposal_digest: str


@dataclass(frozen=True, slots=True)
class ApprovalConfirmation:
    confirmation_id: str
    proposal: ApprovalProposal
    approver_id: str
    confirmed_at: datetime
    approval_digest: str


def _required_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip(): raise ApprovalInvalid("invalid_identity")
    return value


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ApprovalInvalid("invalid_clock")
    return value.astimezone(timezone.utc)


def _arguments(value: Mapping[str, Any]) -> tuple[FrozenJsonMapping, str]:
    try:
        snapshot = strict_json_snapshot(value, reject_protected=True, allow_tuples=False)
        encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        return freeze_json_object(snapshot), hashlib.sha256(encoded).hexdigest()
    except Exception:
        raise ApprovalInvalid("invalid_arguments") from None


class ApprovalService:
    def __init__(self, *, clock: Callable[[], datetime] | None = None, secret: bytes | None = None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._secret = secret or secrets.token_bytes(32)
        self._proposals: dict[str, ApprovalProposal] = {}
        self._confirmations: dict[str, ApprovalConfirmation] = {}
        self._by_proposal: dict[str, str] = {}
        self._history: list[ApprovalProposal | ApprovalConfirmation] = []
        self._lock = RLock()

    @property
    def history(self) -> tuple[ApprovalProposal | ApprovalConfirmation, ...]:
        with self._lock: return tuple(self._history)

    def list_history(self) -> tuple[ApprovalProposal | ApprovalConfirmation, ...]:
        """Return an immutable snapshot of all successfully issued events."""
        return self.history

    def _sign(self, payload: Mapping[str, Any]) -> str:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        return hmac.new(self._secret, raw, hashlib.sha256).hexdigest()

    def propose(self, *, case_id: str, case_version: int, tool_name: str, arguments: Mapping[str, Any], ttl: timedelta = timedelta(minutes=15)) -> ApprovalProposal:
        case_id = _required_text(case_id); tool_name = _required_text(tool_name)
        if isinstance(case_version, bool) or not isinstance(case_version, int) or case_version < 0: raise ApprovalInvalid("invalid_version")
        if not isinstance(ttl, timedelta) or not timedelta(seconds=0) < ttl <= timedelta(hours=24): raise ApprovalInvalid("invalid_ttl")
        now = _utc(self._clock()); expires = now + ttl
        frozen, argument_digest = _arguments(arguments)
        proposal_id = str(uuid4())
        payload = {"proposal_id":proposal_id,"case_id":case_id,"case_version":case_version,"tool_name":tool_name,"argument_digest":argument_digest,"arguments":thaw_json(frozen),"created_at":now.isoformat(),"expires_at":expires.isoformat()}
        proposal = ApprovalProposal(proposal_id,case_id,case_version,tool_name,argument_digest,frozen,now,expires,self._sign(payload))
        with self._lock:
            self._proposals[proposal_id]=proposal; self._history.append(proposal)
        return proposal

    def confirm(self, proposal: ApprovalProposal, *, approver_id: str) -> ApprovalConfirmation:
        approver_id = _required_text(approver_id)
        with self._lock:
            issued = self._proposals.get(getattr(proposal,"proposal_id",None))
            if issued is not proposal or not self._valid_proposal(proposal): raise ApprovalInvalid("not_issued")
            if proposal.proposal_id in self._by_proposal: raise ApprovalAlreadyConfirmed()
            now = _utc(self._clock())
            if now < proposal.created_at: raise ApprovalInvalid("clock_invalid")
            if now >= proposal.expires_at: raise ApprovalInvalid("expired")
            confirmation_id = str(uuid4())
            digest = self._sign({"proposal_digest":proposal.proposal_digest,"approver_id":approver_id,"confirmed_at":now.isoformat(),"confirmation_id":confirmation_id})
            confirmation=ApprovalConfirmation(confirmation_id,proposal,approver_id,now,digest)
            self._confirmations[confirmation_id]=confirmation; self._by_proposal[proposal.proposal_id]=confirmation_id; self._history.append(confirmation)
            return confirmation

    def _valid_proposal(self, p: ApprovalProposal) -> bool:
        try:
            _, digest = _arguments(thaw_json(p.arguments))
            payload={"proposal_id":p.proposal_id,"case_id":p.case_id,"case_version":p.case_version,"tool_name":p.tool_name,"argument_digest":p.argument_digest,"arguments":thaw_json(p.arguments),"created_at":p.created_at.isoformat(),"expires_at":p.expires_at.isoformat()}
            return digest == p.argument_digest and hmac.compare_digest(self._sign(payload),p.proposal_digest)
        except Exception: return False

    def assert_valid(self, confirmation: ApprovalConfirmation, *, case_id: str, case_version: int, tool_name: str, arguments: Mapping[str, Any], approver_id: str) -> None:
        with self._lock:
            issued=self._confirmations.get(getattr(confirmation,"confirmation_id",None))
            if issued is not confirmation: raise ApprovalInvalid("not_issued")
            p=confirmation.proposal
            if self._proposals.get(p.proposal_id) is not p or not self._valid_proposal(p): raise ApprovalInvalid("not_issued")
            expected=self._sign({"proposal_digest":p.proposal_digest,"approver_id":confirmation.approver_id,"confirmed_at":confirmation.confirmed_at.isoformat(),"confirmation_id":confirmation.confirmation_id})
            if not hmac.compare_digest(expected,confirmation.approval_digest): raise ApprovalInvalid("forged")
            now=_utc(self._clock())
            if now < p.created_at or now < confirmation.confirmed_at: raise ApprovalInvalid("clock_invalid")
            if now >= p.expires_at: raise ApprovalInvalid("expired")
            _, digest=_arguments(arguments)
            if (case_id,case_version,tool_name,digest,approver_id)!=(p.case_id,p.case_version,p.tool_name,p.argument_digest,confirmation.approver_id): raise ApprovalInvalid("binding_mismatch")

    create_proposal = propose
