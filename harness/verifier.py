"""Independent read-after-write verification for repair tickets."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any
from connectors.base import ConnectorTimeout, NotFound, RepairTicket, SupportScope

class VerificationFailed(RuntimeError):
    def __init__(self, code: str): self.code=code; super().__init__(f"verification failed: {code}")

@dataclass(frozen=True, slots=True)
class VerifiedResult:
    ticket: RepairTicket

class ResultVerifier:
    def verify_repair_ticket(self, *, connector: Any, scope: SupportScope, approved_draft_ref: str, provisional_ticket: RepairTicket) -> VerifiedResult:
        if type(scope) is not SupportScope or type(provisional_ticket) is not RepairTicket: raise VerificationFailed("invalid_input")
        try: ticket=connector.get_repair_ticket(scope=scope,ticket_id=provisional_ticket.ticket_id)
        except NotFound: raise VerificationFailed("not_found") from None
        except ConnectorTimeout: raise VerificationFailed("timeout") from None
        except Exception: raise VerificationFailed("read_failed") from None
        if type(ticket) is not RepairTicket: raise VerificationFailed("invalid_response")
        if ticket.status not in {"created","submitted","in_progress"}: raise VerificationFailed("invalid_status")
        if provisional_ticket.draft_ref != approved_draft_ref: raise VerificationFailed("mismatch")
        if (ticket.ticket_id,ticket.draft_ref,ticket.device_ref,ticket.issue_code)!=(provisional_ticket.ticket_id,approved_draft_ref,provisional_ticket.device_ref,provisional_ticket.issue_code): raise VerificationFailed("mismatch")
        return VerifiedResult(ticket)
