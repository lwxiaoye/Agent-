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

from connectors.base import RepairDraft
from harness.context import strict_json_snapshot
from harness.store import CaseStore, FrozenJsonMapping, RecordConflict, TenantMismatch, freeze_json_object, thaw_json

MAX_APPROVAL_TTL = timedelta(hours=24)
_DEFAULT_SECRET = secrets.token_bytes(32)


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
    tenant_id: str
    case_version: int
    tool_name: str
    tool_version: str
    argument_digest: str
    arguments: FrozenJsonMapping
    approved_draft: RepairDraft | None
    approved_draft_digest: str | None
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
    if type(value) is not str or not value.strip(): raise ApprovalInvalid("invalid_identity")
    return value


def _version(value: Any) -> int:
    if type(value) is not int or value < 0: raise ApprovalInvalid("invalid_version")
    return value


def _require_digest(value: Any, code: str) -> str:
    if type(value) is not str or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        raise ApprovalInvalid(code)
    return value


def _utc(value: datetime) -> datetime:
    if type(value) is not datetime or value.tzinfo is not timezone.utc:
        raise ApprovalInvalid("invalid_clock")
    return value


def _proposal_times(created_at: Any, expires_at: Any) -> tuple[datetime,datetime]:
    try:
        created=_utc(created_at); expires=_utc(expires_at)
        duration=expires-created
        if type(duration) is not timedelta or not timedelta(0) < duration <= MAX_APPROVAL_TTL:
            raise ApprovalInvalid("invalid_ttl")
        return created,expires
    except ApprovalInvalid: raise
    except Exception: raise ApprovalInvalid("invalid_clock") from None


def _confirmation_time(value: Any, *, created_at: datetime, expires_at: datetime) -> datetime:
    confirmed=_utc(value)
    if confirmed < created_at or confirmed > expires_at: raise ApprovalInvalid("invalid_clock")
    return confirmed


def _arguments(value: Mapping[str, Any]) -> tuple[FrozenJsonMapping, str]:
    try:
        snapshot = strict_json_snapshot(value, reject_protected=True, allow_tuples=False)
        encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        return freeze_json_object(snapshot), hashlib.sha256(encoded).hexdigest()
    except Exception:
        raise ApprovalInvalid("invalid_arguments") from None


def _draft(value: Any) -> tuple[RepairDraft | None, str | None]:
    if value is None: return None, None
    if type(value) is not RepairDraft: raise ApprovalInvalid("invalid_draft")
    try:
        for item in (value.draft_ref,value.device_ref,value.issue_code,value.summary):
            if type(item) is not str: raise TypeError
        if type(value.created_at) is not datetime or value.created_at.tzinfo is None or value.created_at.utcoffset() is None: raise TypeError
        snapshot=RepairDraft.model_validate(value.model_dump(mode="python"),strict=True)
        payload=snapshot.model_dump(mode="json")
        raw=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()
        return snapshot,hashlib.sha256(raw).hexdigest()
    except Exception: raise ApprovalInvalid("invalid_draft") from None


class ApprovalService:
    def __init__(self, *, clock: Callable[[], datetime] | None = None, secret: bytes | None = None, store: CaseStore | None = None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if secret is not None and (type(secret) is not bytes or len(secret) < 32): raise ValueError("approval secret must be at least 32 bytes")
        self._secret = _DEFAULT_SECRET if secret is None else secret
        self._store=store
        self._proposals: dict[str, ApprovalProposal] = {}
        self._confirmations: dict[str, ApprovalConfirmation] = {}
        self._by_proposal: dict[str, str] = {}
        self._history: list[ApprovalProposal | ApprovalConfirmation] = []
        self._lock = RLock()

    @property
    def history(self) -> tuple[ApprovalProposal | ApprovalConfirmation, ...]:
        with self._lock: return tuple(self._history)

    def list_history(self, *, case_id: str | None = None, tenant_id: str | None = None) -> tuple[ApprovalProposal | ApprovalConfirmation, ...]:
        """Return an immutable snapshot of all successfully issued events."""
        if self._store is not None:
            if type(case_id) is not str or type(tenant_id) is not str: raise ApprovalInvalid("invalid_identity")
            events=[]
            try: records=self._store.list_approvals(case_id,tenant_id=tenant_id)
            except Exception: raise ApprovalInvalid("tenant_mismatch") from None
            proposals={}
            for index,record in enumerate(records):
                proposal=self._proposal_from_record(record); proposals[record.approval_id]=proposal
                events.append((proposal.created_at,0,index,proposal))
            try: confirmations=self._store.list_approval_confirmations(case_id,tenant_id=tenant_id)
            except Exception: raise ApprovalInvalid("tenant_mismatch") from None
            for index,record in enumerate(confirmations):
                proposal=proposals.get(record.proposal_id)
                if proposal is None: raise ApprovalInvalid("persistence_corrupt")
                confirmation=self._confirmation_from_record(record,proposal)
                events.append((confirmation.confirmed_at,1,index,confirmation))
            events.sort(key=lambda item:(item[0],item[1],item[2]))
            return tuple(item[3] for item in events)
        return self.history

    def _sign(self, payload: Mapping[str, Any]) -> str:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        return hmac.new(self._secret, raw, hashlib.sha256).hexdigest()

    def propose(self, *, case_id: str, tenant_id: str, case_version: int, tool_name: str, tool_version: str,
                arguments: Mapping[str, Any], approved_draft: RepairDraft | None = None,
                ttl: timedelta = timedelta(minutes=15)) -> ApprovalProposal:
        case_id = _required_text(case_id); tenant_id=_required_text(tenant_id); tool_name = _required_text(tool_name); tool_version=_required_text(tool_version)
        case_version=_version(case_version)
        if type(ttl) is not timedelta or not timedelta(0) < ttl <= MAX_APPROVAL_TTL: raise ApprovalInvalid("invalid_ttl")
        now = _utc(self._clock())
        try: expires = now + ttl
        except OverflowError: raise ApprovalInvalid("invalid_clock") from None
        frozen, argument_digest = _arguments(arguments)
        draft,draft_digest=_draft(approved_draft)
        if tool_name == "create_repair_ticket":
            if draft is None or thaw_json(frozen).get("draft_ref") != draft.draft_ref: raise ApprovalInvalid("invalid_draft")
        elif draft is not None: raise ApprovalInvalid("unexpected_draft")
        proposal_id = str(uuid4())
        payload = {"proposal_id":proposal_id,"case_id":case_id,"tenant_id":tenant_id,"case_version":case_version,"tool_name":tool_name,"tool_version":tool_version,"argument_digest":argument_digest,"arguments":thaw_json(frozen),"approved_draft_digest":draft_digest,"created_at":now.isoformat(),"expires_at":expires.isoformat()}
        digest=self._sign(payload)
        if self._store is not None:
            details={**payload,"proposal_digest":digest,"approved_draft":None if draft is None else draft.model_dump(mode="json")}
            try: record=self._store.create_approval(case_id,expected_version=case_version,details=details,approval_id=proposal_id,tenant_id=tenant_id)
            except TenantMismatch: raise ApprovalInvalid("tenant_mismatch") from None
            except Exception: raise ApprovalInvalid("persistence_failed") from None
            proposal_id=record.approval_id
        proposal = ApprovalProposal(proposal_id,case_id,tenant_id,case_version,tool_name,tool_version,argument_digest,frozen,draft,draft_digest,now,expires,digest)
        if self._store is None:
            with self._lock:
                self._proposals[proposal_id]=proposal; self._history.append(proposal)
        return proposal

    def confirm(self, proposal: ApprovalProposal, *, approver_id: str, tenant_id: str) -> ApprovalConfirmation:
        approver_id = _required_text(approver_id); tenant_id=_required_text(tenant_id)
        with self._lock:
            if type(proposal) is not ApprovalProposal or type(proposal.proposal_id) is not str: raise ApprovalInvalid("not_issued")
            if type(proposal.tenant_id) is not str or not hmac.compare_digest(proposal.tenant_id,tenant_id): raise ApprovalInvalid("tenant_mismatch")
            if self._store is not None:
                try:
                    record=self._store.get_approval(proposal.case_id,proposal.proposal_id,tenant_id=proposal.tenant_id)
                    issued=self._proposal_from_record(record)
                except Exception: raise ApprovalInvalid("not_issued") from None
                issued_digest=_require_digest(issued.proposal_digest,"not_issued")
                supplied_digest=_require_digest(proposal.proposal_digest,"not_issued")
                if not hmac.compare_digest(issued_digest,supplied_digest): raise ApprovalInvalid("not_issued")
                proposal=issued
            else:
                issued = self._proposals.get(proposal.proposal_id)
                if issued is not proposal: raise ApprovalInvalid("not_issued")
                if proposal.proposal_id in self._by_proposal: raise ApprovalAlreadyConfirmed()
            if not self._valid_proposal(proposal): raise ApprovalInvalid("not_issued")
            now = _utc(self._clock())
            if now < proposal.created_at: raise ApprovalInvalid("clock_invalid")
            if now >= proposal.expires_at: raise ApprovalInvalid("expired")
            confirmation_id = str(uuid4())
            digest = self._sign({"proposal_digest":proposal.proposal_digest,"approver_id":approver_id,"confirmed_at":now.isoformat(),"confirmation_id":confirmation_id})
            confirmation=ApprovalConfirmation(confirmation_id,proposal,approver_id,now,digest)
            if self._store is not None:
                decision={"confirmation_id":confirmation_id,"approver_id":approver_id,"confirmed_at":now.isoformat(),"approval_digest":digest}
                try:
                    current=self._store.get_case(proposal.case_id,tenant_id=proposal.tenant_id)
                    self._store.append_approval_confirmation(proposal.case_id,proposal.proposal_id,expected_version=current.version,details=decision,confirmation_id=confirmation_id,tenant_id=proposal.tenant_id)
                except RecordConflict: raise ApprovalAlreadyConfirmed() from None
                except Exception: raise ApprovalInvalid("persistence_failed") from None
            if self._store is None:
                self._confirmations[confirmation_id]=confirmation; self._by_proposal[proposal.proposal_id]=confirmation_id; self._history.append(confirmation)
            return confirmation

    def _valid_proposal(self, p: ApprovalProposal) -> bool:
        try:
            if (type(p) is not ApprovalProposal or type(p.proposal_id) is not str or type(p.case_id) is not str or type(p.tenant_id) is not str
                    or type(p.case_version) is not int or type(p.tool_name) is not str or type(p.tool_version) is not str): return False
            created_at,expires_at=_proposal_times(p.created_at,p.expires_at)
            _, digest = _arguments(thaw_json(p.arguments))
            _,draft_digest=_draft(p.approved_draft)
            payload={"proposal_id":p.proposal_id,"case_id":p.case_id,"tenant_id":p.tenant_id,"case_version":p.case_version,"tool_name":p.tool_name,"tool_version":p.tool_version,"argument_digest":p.argument_digest,"arguments":thaw_json(p.arguments),"approved_draft_digest":p.approved_draft_digest,"created_at":created_at.isoformat(),"expires_at":expires_at.isoformat()}
            valid_draft_digest = (p.approved_draft_digest is None and draft_digest is None) or (
                type(p.approved_draft_digest) is str and type(draft_digest) is str
                and hmac.compare_digest(draft_digest,p.approved_draft_digest))
            return (type(p.argument_digest) is str and _require_digest(p.proposal_digest,"not_issued")
                    and hmac.compare_digest(digest,p.argument_digest)
                    and valid_draft_digest
                    and hmac.compare_digest(self._sign(payload),p.proposal_digest))
        except Exception: return False

    def assert_valid(self, confirmation: ApprovalConfirmation, *, case_id: str, tenant_id: str, case_version: int,
                     tool_name: str, tool_version: str, arguments: Mapping[str, Any],
                     approved_draft: RepairDraft | None, approver_id: str) -> None:
        case_id=_required_text(case_id); tenant_id=_required_text(tenant_id); case_version=_version(case_version); tool_name=_required_text(tool_name)
        tool_version=_required_text(tool_version); approver_id=_required_text(approver_id)
        _, supplied_draft_digest=_draft(approved_draft)
        with self._lock:
            if type(confirmation) is not ApprovalConfirmation or type(confirmation.confirmation_id) is not str: raise ApprovalInvalid("not_issued")
            if self._store is not None:
                try: issued=self.load_confirmation(case_id=case_id,confirmation_id=confirmation.confirmation_id,tenant_id=tenant_id)
                except ApprovalInvalid: raise
                issued_digest=_require_digest(issued.approval_digest,"not_issued")
                supplied_digest=_require_digest(confirmation.approval_digest,"not_issued")
                if not hmac.compare_digest(issued_digest,supplied_digest): raise ApprovalInvalid("not_issued")
                confirmation=issued
            else:
                issued=self._confirmations.get(confirmation.confirmation_id)
                if issued is not confirmation: raise ApprovalInvalid("not_issued")
            if (type(confirmation.approver_id) is not str
                    or type(confirmation.confirmed_at) is not datetime): raise ApprovalInvalid("forged")
            _require_digest(confirmation.approval_digest,"forged")
            p=confirmation.proposal
            if type(p) is not ApprovalProposal or type(p.proposal_id) is not str: raise ApprovalInvalid("not_issued")
            if ((self._store is None and self._proposals.get(p.proposal_id) is not p)
                    or not self._valid_proposal(p)): raise ApprovalInvalid("not_issued")
            confirmed_at=_confirmation_time(confirmation.confirmed_at,created_at=p.created_at,expires_at=p.expires_at)
            expected=self._sign({"proposal_digest":p.proposal_digest,"approver_id":confirmation.approver_id,"confirmed_at":confirmed_at.isoformat(),"confirmation_id":confirmation.confirmation_id})
            if not hmac.compare_digest(expected,confirmation.approval_digest): raise ApprovalInvalid("forged")
            now=_utc(self._clock())
            if now < p.created_at or now < confirmation.confirmed_at: raise ApprovalInvalid("clock_invalid")
            if now >= p.expires_at: raise ApprovalInvalid("expired")
            _, digest=_arguments(arguments)
            if (not hmac.compare_digest(case_id,p.case_id) or not hmac.compare_digest(tenant_id,p.tenant_id) or case_version != p.case_version
                    or not hmac.compare_digest(tool_name,p.tool_name) or not hmac.compare_digest(tool_version,p.tool_version)
                    or not hmac.compare_digest(digest,p.argument_digest) or supplied_draft_digest != p.approved_draft_digest
                    or not hmac.compare_digest(approver_id,confirmation.approver_id)):
                raise ApprovalInvalid("binding_mismatch")

    create_proposal = propose

    def _proposal_from_record(self, record: Any) -> ApprovalProposal:
        try:
            d=thaw_json(record.details)
            draft=(None if d["approved_draft"] is None else RepairDraft.model_validate_json(
                json.dumps(d["approved_draft"],ensure_ascii=False,allow_nan=False,separators=(",",":"))))
            if d["proposal_id"] != record.approval_id: raise ValueError
            created=datetime.fromisoformat(d["created_at"]); expires=datetime.fromisoformat(d["expires_at"])
            args,digest=_arguments(d["arguments"])
            if d["tenant_id"] != record.tenant_id: raise ValueError
            proposal=ApprovalProposal(record.approval_id,record.case_id,record.tenant_id,d["case_version"],d["tool_name"],d["tool_version"],digest,args,draft,d["approved_draft_digest"],created,expires,d["proposal_digest"])
            if not self._valid_proposal(proposal): raise ValueError
            return proposal
        except Exception: raise ApprovalInvalid("persistence_corrupt") from None

    def load_confirmation(self, *, case_id: str, confirmation_id: str, tenant_id: str) -> ApprovalConfirmation:
        if self._store is None: raise ApprovalInvalid("persistence_required")
        tenant_id=_required_text(tenant_id)
        try:
            confirmation=self._store.get_approval_confirmation(case_id,confirmation_id,tenant_id=tenant_id)
            decision=thaw_json(confirmation.details)
            if decision.get("confirmation_id") == confirmation_id:
                record=self._store.get_approval(case_id,confirmation.proposal_id,tenant_id=tenant_id)
                proposal=self._proposal_from_record(record)
                return self._confirmation_from_record(confirmation,proposal)
        except ApprovalInvalid: raise
        except Exception: raise ApprovalInvalid("tenant_mismatch") from None
        raise ApprovalInvalid("not_issued")

    def _confirmation_from_record(self, record: Any, proposal: ApprovalProposal) -> ApprovalConfirmation:
        try:
            decision=thaw_json(record.details)
            if decision["confirmation_id"] != record.confirmation_id or type(decision["approver_id"]) is not str: raise ValueError
            digest=_require_digest(decision["approval_digest"],"persistence_corrupt")
            confirmed=datetime.fromisoformat(decision["confirmed_at"])
            confirmed=_confirmation_time(confirmed,created_at=proposal.created_at,expires_at=proposal.expires_at)
            expected=self._sign({"proposal_digest":proposal.proposal_digest,"approver_id":decision["approver_id"],"confirmed_at":confirmed.isoformat(),"confirmation_id":record.confirmation_id})
            if not hmac.compare_digest(expected,digest): raise ValueError
            return ApprovalConfirmation(record.confirmation_id,proposal,decision["approver_id"],confirmed,digest)
        except ApprovalInvalid: raise
        except Exception: raise ApprovalInvalid("persistence_corrupt") from None
