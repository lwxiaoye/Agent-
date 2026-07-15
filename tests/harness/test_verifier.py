from datetime import datetime, timedelta, timezone
import pytest
from connectors.base import NotFound, RepairDraft, RepairTicket, SupportScope
from harness.verifier import ResultVerifier, VerificationFailed

SCOPE = SupportScope(tenant_id="t", customer_ref="c")
TICKET = RepairTicket(ticket_id="R-1", draft_ref="D-1", device_ref="DEV-1", issue_code="BATTERY", status="created", created_at=datetime.now(timezone.utc))
DRAFT = RepairDraft(draft_ref="D-1",device_ref="DEV-1",issue_code="BATTERY",summary="battery",created_at=TICKET.created_at)

class Connector:
    def __init__(self, result=TICKET): self.result=result; self.calls=0
    def get_repair_ticket(self, *, scope, ticket_id): self.calls += 1; return self.result

def test_verifier_independently_reads_and_returns_immutable_result():
    connector=Connector(); result=ResultVerifier().verify_repair_ticket(connector=connector, scope=SCOPE, approved_draft=DRAFT, provisional_ticket=TICKET)
    assert connector.calls == 1 and result.ticket == TICKET
    with pytest.raises(Exception): result.ticket = TICKET

@pytest.mark.parametrize("field,value", [("ticket_id","R-2"),("draft_ref","D-2"),("device_ref","DEV-2"),("issue_code","OTHER"),("status","unknown")])
def test_verifier_rejects_mismatch(field, value):
    bad = TICKET.model_copy(update={field:value})
    with pytest.raises(VerificationFailed): ResultVerifier().verify_repair_ticket(connector=Connector(bad), scope=SCOPE, approved_draft=DRAFT, provisional_ticket=TICKET)

def test_verifier_sanitizes_not_found():
    class Missing(Connector):
        def get_repair_ticket(self, **kw): raise NotFound("PRIVATE")
    with pytest.raises(VerificationFailed) as e: ResultVerifier().verify_repair_ticket(connector=Missing(), scope=SCOPE, approved_draft=DRAFT, provisional_ticket=TICKET)
    assert e.value.code == "not_found" and "PRIVATE" not in str(e.value)

def test_verifier_requires_provisional_ticket_to_match_approved_draft():
    provisional = TICKET.model_copy(update={"draft_ref":"D-UNAPPROVED"})
    with pytest.raises(VerificationFailed) as error:
        ResultVerifier().verify_repair_ticket(connector=Connector(TICKET),scope=SCOPE,approved_draft=DRAFT,provisional_ticket=provisional)
    assert error.value.code == "mismatch"

@pytest.mark.parametrize("field,value",[("device_ref","EVIL"),("issue_code","OTHER")])
def test_provisional_must_match_full_approved_draft(field,value):
    provisional=TICKET.model_copy(update={field:value})
    with pytest.raises(VerificationFailed): ResultVerifier().verify_repair_ticket(connector=Connector(provisional),scope=SCOPE,approved_draft=DRAFT,provisional_ticket=provisional)

@pytest.mark.parametrize("field,value",[("status","submitted"),("created_at",datetime(2026,2,1,tzinfo=timezone.utc))])
def test_readback_must_exactly_match_provisional_even_when_valid(field,value):
    readback=TICKET.model_copy(update={field:value})
    with pytest.raises(VerificationFailed): ResultVerifier().verify_repair_ticket(connector=Connector(readback),scope=SCOPE,approved_draft=DRAFT,provisional_ticket=TICKET)

@pytest.mark.parametrize("offset,ok",[(timedelta(microseconds=-1),False),(timedelta(minutes=5),True),(timedelta(minutes=5,microseconds=1),False)])
def test_ticket_time_is_between_approved_draft_and_future_skew(offset,ok):
    now=DRAFT.created_at; ticket=TICKET.model_copy(update={"created_at":now+offset}); connector=Connector(ticket)
    call=lambda:ResultVerifier(clock=lambda:now).verify_repair_ticket(connector=connector,scope=SCOPE,approved_draft=DRAFT,provisional_ticket=ticket)
    if ok: assert call().ticket == ticket
    else:
        with pytest.raises(VerificationFailed): call()

def test_equivalent_instants_with_different_offsets_are_accepted_and_normalized():
    offset=timezone(timedelta(hours=8)); local=TICKET.created_at.astimezone(offset)
    provisional=TICKET.model_copy(update={"created_at":local}); readback=TICKET.model_copy(update={"created_at":TICKET.created_at})
    result=ResultVerifier(clock=lambda:TICKET.created_at).verify_repair_ticket(connector=Connector(readback),scope=SCOPE,approved_draft=DRAFT,provisional_ticket=provisional)
    assert result.ticket.created_at.tzinfo is timezone.utc
