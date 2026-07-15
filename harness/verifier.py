"""Independent read-after-write verification for repair tickets."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any
import hmac
from datetime import datetime, timedelta, timezone
from connectors.base import ConnectorTimeout, NotFound, RepairDraft, RepairTicket, SupportScope

class VerificationFailed(RuntimeError):
    def __init__(self, code: str): self.code=code; super().__init__(f"verification failed: {code}")

@dataclass(frozen=True, slots=True)
class VerifiedResult:
    ticket: RepairTicket

class ResultVerifier:
    def __init__(self, *, clock: Any | None = None, future_skew: timedelta = timedelta(minutes=5)):
        if type(future_skew) is not timedelta or future_skew < timedelta(0): raise ValueError("invalid future skew")
        self._clock=clock or (lambda:datetime.now(timezone.utc)); self._future_skew=future_skew

    def verify_repair_ticket(self, *, connector: Any, scope: SupportScope, approved_draft: RepairDraft, provisional_ticket: RepairTicket) -> VerifiedResult:
        if type(scope) is not SupportScope or type(approved_draft) is not RepairDraft or type(provisional_ticket) is not RepairTicket: raise VerificationFailed("invalid_input")
        approved=_strict_draft(approved_draft); provisional=_strict_ticket(provisional_ticket)
        if (not hmac.compare_digest(provisional.draft_ref,approved.draft_ref)
                or not hmac.compare_digest(provisional.device_ref,approved.device_ref)
                or not hmac.compare_digest(provisional.issue_code,approved.issue_code)):
            raise VerificationFailed("mismatch")
        try: ticket=connector.get_repair_ticket(scope=scope,ticket_id=provisional_ticket.ticket_id)
        except NotFound: raise VerificationFailed("not_found") from None
        except ConnectorTimeout: raise VerificationFailed("timeout") from None
        except Exception: raise VerificationFailed("read_failed") from None
        ticket=_strict_ticket(ticket,code="invalid_response")
        if ticket.status not in {"created","submitted","in_progress"}: raise VerificationFailed("invalid_status")
        for left,right in ((ticket.ticket_id,provisional.ticket_id),(ticket.draft_ref,provisional.draft_ref),
                           (ticket.device_ref,provisional.device_ref),(ticket.issue_code,provisional.issue_code),
                           (ticket.status,provisional.status)):
            if not hmac.compare_digest(left,right): raise VerificationFailed("mismatch")
        if ticket.created_at != provisional.created_at: raise VerificationFailed("mismatch")
        if ticket.created_at < approved.created_at: raise VerificationFailed("invalid_time")
        try:
            now=_aware_utc(self._clock())
            latest=now+self._future_skew
        except Exception: raise VerificationFailed("invalid_clock") from None
        if ticket.created_at > latest: raise VerificationFailed("invalid_time")
        return VerifiedResult(ticket)


def _strict_draft(value: Any) -> RepairDraft:
    try:
        if type(value) is not RepairDraft: raise TypeError
        for item in (value.draft_ref,value.device_ref,value.issue_code,value.summary):
            if type(item) is not str: raise TypeError
        normalized=_aware_utc(value.created_at)
        result=RepairDraft.model_validate(value.model_dump(mode="python"),strict=True)
        return result.model_copy(update={"created_at":normalized})
    except Exception: raise VerificationFailed("invalid_input") from None


def _strict_ticket(value: Any, *, code: str = "invalid_input") -> RepairTicket:
    try:
        if type(value) is not RepairTicket: raise TypeError
        for item in (value.ticket_id,value.draft_ref,value.device_ref,value.issue_code,value.status):
            if type(item) is not str: raise TypeError
        normalized=_aware_utc(value.created_at)
        result=RepairTicket.model_validate(value.model_dump(mode="python"),strict=True)
        return result.model_copy(update={"created_at":normalized})
    except Exception: raise VerificationFailed(code) from None


def _aware_utc(value: Any) -> datetime:
    if type(value) is not datetime or value.tzinfo is None: raise TypeError
    normalized=value.astimezone(timezone.utc)
    if normalized.tzinfo is not timezone.utc: raise TypeError
    return normalized
