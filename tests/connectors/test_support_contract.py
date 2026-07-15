from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event, Lock

import pytest
from pydantic import ValidationError
import traceback

from connectors.base import (
    ConnectorTimeout,
    DeviceSnapshot,
    IdempotencyConflict,
    InvalidConnectorResponse,
    NotFound,
    PermissionDenied,
    RepairDraft,
    SupportScope,
    UncertainWrite,
)
from connectors.mock.support import MockSupportConnector
from connectors.vendor.support import VendorSupportConnector

SCOPE_1 = SupportScope(tenant_id="tenant-1", customer_ref="customer-1")
SCOPE_2 = SupportScope(tenant_id="tenant-1", customer_ref="customer-2")
OTHER_TENANT = SupportScope(tenant_id="tenant-2", customer_ref="customer-1")


def assert_support_connector_contract(connector):
    device = connector.validate_device(
        scope=SCOPE_1, serial_number="APL-0001"
    )
    assert device.serial_number == "APL-0001"
    warranty = connector.get_warranty_status(scope=SCOPE_1, device_ref=device.device_ref)
    assert warranty.coverage in {"active", "expired", "unknown"}
    draft = connector.draft_repair_ticket(
        scope=SCOPE_1, device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    created = connector.create_repair_ticket(
        scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="case-1:create:v1"
    )
    repeated = connector.create_repair_ticket(
        scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="case-1:create:v1"
    )
    assert repeated.ticket_id == created.ticket_id
    assert connector.get_repair_ticket_by_idempotency_key(
        scope=SCOPE_1, idempotency_key="case-1:create:v1"
    ) == created
    assert connector.get_repair_ticket(scope=SCOPE_1, ticket_id=created.ticket_id) == created
    assert connector.search_knowledge(scope=SCOPE_1, query="battery", limit=2)
    assert connector.request_human_handoff(
        scope=SCOPE_1, reason_code="CUSTOMER_REQUEST", summary="Human please"
    ).status == "requested"


def test_mock_implements_shared_contract():
    assert_support_connector_contract(MockSupportConnector())


def test_snapshots_are_strict_frozen_and_require_aware_times():
    device = DeviceSnapshot(
        device_ref="device-1",
        serial_number="APL-0001",
        manufacturer="Apple",
        model="iPhone 15",
    )
    with pytest.raises(ValidationError):
        device.serial_number = "changed"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        DeviceSnapshot.model_validate({**device.model_dump(), "extra": "no"})
    with pytest.raises(ValidationError):
        RepairDraft(
            draft_ref="draft-1",
            device_ref="device-1",
            issue_code="NO_CHARGE",
            summary="Battery will not charge",
            created_at=datetime(2026, 1, 1),
        )


def test_mock_enforces_customer_scope_without_existence_leak():
    connector = MockSupportConnector()
    with pytest.raises(NotFound, match="device not found"):
        connector.validate_device(scope=SCOPE_2, serial_number="APL-0001")
    with pytest.raises(NotFound, match="device not found"):
        connector.validate_device(scope=SCOPE_2, serial_number="DOES-NOT-EXIST")
    with pytest.raises(NotFound, match="device not found"):
        connector.validate_device(scope=OTHER_TENANT, serial_number="APL-0001")


def test_mock_samples_and_knowledge_order_are_deterministic():
    connector = MockSupportConnector()
    assert connector.validate_device(scope=SCOPE_2, serial_number="LEN-0001").manufacturer == "Lenovo"
    first = connector.search_knowledge(scope=SCOPE_1, query="battery charge", limit=5)
    second = connector.search_knowledge(scope=SCOPE_1, query="battery charge", limit=5)
    assert first == second
    assert [hit.score for hit in first] == sorted(
        [hit.score for hit in first], reverse=True
    )


def test_mock_draft_ref_binds_complete_immutable_snapshot():
    current = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    connector = MockSupportConnector(clock=lambda: current[0])
    device = connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    first = connector.draft_repair_ticket(
        scope=SCOPE_1, device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    repeated = connector.draft_repair_ticket(
        scope=SCOPE_1, device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    assert repeated.draft_ref == first.draft_ref
    current[0] = datetime(2026, 1, 2, tzinfo=timezone.utc)
    changed = connector.draft_repair_ticket(
        scope=SCOPE_1, device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    assert changed.draft_ref != first.draft_ref


def test_mock_idempotency_conflict_and_concurrent_deduplication():
    connector = MockSupportConnector()
    device = connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    draft = connector.draft_repair_ticket(
        scope=SCOPE_1, device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets = list(
            pool.map(
                lambda _: connector.create_repair_ticket(
                    scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="case-concurrent:create:v1"
                ),
                range(24),
            )
        )
    assert len({ticket.ticket_id for ticket in tickets}) == 1

    with pytest.raises(NotFound):
        connector.create_repair_ticket(
            scope=SCOPE_1, draft_ref="draft-forged-2099", idempotency_key="case-concurrent:create:v1"
        )
    with pytest.raises(NotFound):
        connector.create_repair_ticket(
            scope=SCOPE_2, draft_ref=draft.draft_ref, idempotency_key="case-concurrent:create:v1"
        )
    with pytest.raises(NotFound):
        connector.get_warranty_status(scope=SCOPE_2, device_ref=device.device_ref)
    with pytest.raises(NotFound):
        connector.draft_repair_ticket(
            scope=SCOPE_2, device_ref=device.device_ref, issue_code="NO_CHARGE"
        )
    with pytest.raises(NotFound):
        connector.get_repair_ticket(scope=SCOPE_2, ticket_id=tickets[0].ticket_id)


def test_mock_uncertain_write_commits_once_and_retry_recovers():
    connector = MockSupportConnector(failure_modes={"create_repair_ticket": "uncertain-write"})
    device = connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    draft = connector.draft_repair_ticket(
        scope=SCOPE_1, device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    with pytest.raises(UncertainWrite):
        connector.create_repair_ticket(
            scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="case-uncertain:create:v1"
        )
    recovered = connector.get_repair_ticket_by_idempotency_key(
        scope=SCOPE_1, idempotency_key="case-uncertain:create:v1"
    )
    assert recovered is not None
    assert connector.get_repair_ticket(scope=SCOPE_1, ticket_id=recovered.ticket_id) == recovered


def test_mock_idempotency_lookup_has_found_absent_and_uncertain_results():
    connector = MockSupportConnector()
    assert connector.get_repair_ticket_by_idempotency_key(
        scope=SCOPE_1, idempotency_key="definitely-absent"
    ) is None
    uncertain = MockSupportConnector(
        failure_modes={"get_repair_ticket_by_idempotency_key": "uncertain-write"}
    )
    with pytest.raises(UncertainWrite):
        uncertain.get_repair_ticket_by_idempotency_key(
            scope=SCOPE_1, idempotency_key="lookup-uncertain"
        )


@pytest.mark.parametrize(
    ("mode", "error"),
    [("timeout", ConnectorTimeout), ("permission", PermissionDenied)],
)
def test_mock_injectable_read_failures(mode, error):
    connector = MockSupportConnector(failure_modes={"search_knowledge": mode})
    with pytest.raises(error):
        connector.search_knowledge(scope=SCOPE_1, query="charge")


class FakeResponse:
    def __init__(
        self,
        payload,
        *,
        status=200,
        url="https://support.vendor.test/v1/devices/validate",
        content_type="application/json",
        raw_content=None,
        content_length=None,
        chunks=None,
        close_error=None,
    ):
        import json

        self.status_code = status
        self.url = url
        self._content = (
            raw_content
            if raw_content is not None
            else json.dumps(payload).encode("utf-8")
        )
        self.headers = {"Content-Type": content_type}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        self._chunks = chunks
        self._close_error = close_error
        self.closed = False

    @property
    def content(self):
        raise AssertionError("bounded connector must not access response.content")

    def iter_content(self, chunk_size):
        del chunk_size
        yield from (self._chunks if self._chunks is not None else [self._content])

    def close(self):
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, **kwargs):
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FalseySession(FakeSession):
    def __bool__(self):
        return False


def vendor_contract_responses():
    now = "2026-01-01T00:00:00Z"
    return [
        FakeResponse({"device_ref": "dev-apl", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "iPhone 15"}),
        FakeResponse({"device_ref": "dev-apl", "coverage": "active", "expires_at": "2027-01-01T00:00:00Z"}, url="https://support.vendor.test/v1/warranties?device_ref=dev-apl"),
        FakeResponse({"draft_ref": "D-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "summary": "No charge", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
        FakeResponse({"found": True, "ticket": {"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}}, url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup"),
        FakeResponse({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets?ticket_id=R-1"),
        FakeResponse([{"article_id": "kb-1", "title": "Battery", "snippet": "Charge it", "score": 0.9}], url="https://support.vendor.test/v1/knowledge?query=battery&limit=2"),
        FakeResponse({"handoff_id": "H-1", "status": "requested", "reason_code": "CUSTOMER_REQUEST", "created_at": now}, url="https://support.vendor.test/v1/handoffs"),
    ]


def test_vendor_implements_shared_contract_with_scripted_session():
    responses = vendor_contract_responses()
    session = FakeSession(responses)
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", allowed_host="support.vendor.test", token="secret", session=session
    )
    assert_support_connector_contract(connector)
    assert all(call["allow_redirects"] is False for call in session.calls)
    assert all(call["verify"] is True for call in session.calls)
    assert all(call["stream"] is True for call in session.calls)
    assert all(call["timeout"] == (2.0, 5.0) for call in session.calls)
    assert all("secret" not in call["url"] for call in session.calls)
    assert all(response.closed for response in responses)


def _vendor_with(responses):
    return VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession(responses),
    )


def test_vendor_binds_validate_and_handoff_responses_to_requests():
    validate = FakeResponse({"device_ref": "d", "serial_number": "OTHER", "manufacturer": "Apple", "model": "X"})
    with pytest.raises(InvalidConnectorResponse):
        _vendor_with([validate]).validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert validate.closed

    handoff = FakeResponse({"handoff_id": "H-1", "status": "requested", "reason_code": "POLICY", "created_at": "2026-01-01T00:00:00Z"}, url="https://support.vendor.test/v1/handoffs")
    with pytest.raises(InvalidConnectorResponse):
        _vendor_with([handoff]).request_human_handoff(scope=SCOPE_1, reason_code="CUSTOMER_REQUEST", summary="human")
    assert handoff.closed


def test_vendor_binds_warranty_draft_create_get_and_knowledge_responses():
    now = "2026-01-01T00:00:00Z"
    validate = FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"})
    warranty = FakeResponse({"device_ref": "other", "coverage": "active", "expires_at": None}, url="https://support.vendor.test/v1/warranties?device_ref=d")
    connector = _vendor_with([validate, warranty])
    device = connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    with pytest.raises(InvalidConnectorResponse):
        connector.get_warranty_status(scope=SCOPE_1, device_ref=device.device_ref)

    validate = FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"})
    bad_draft = FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "SCREEN_DAMAGE", "summary": "bad", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts")
    connector = _vendor_with([validate, bad_draft])
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    with pytest.raises(InvalidConnectorResponse):
        connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="NO_CHARGE")

    get_bad = FakeResponse({"ticket_id": "OTHER", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets?ticket_id=R-1")
    with pytest.raises(InvalidConnectorResponse):
        _vendor_with([get_bad]).get_repair_ticket(scope=SCOPE_1, ticket_id="R-1")

    too_many = FakeResponse([
        {"article_id": "kb-1", "title": "One", "snippet": "one", "score": 0.9},
        {"article_id": "kb-2", "title": "Two", "snippet": "two", "score": 0.8},
    ], url="https://support.vendor.test/v1/knowledge?query=x&limit=1")
    with pytest.raises(InvalidConnectorResponse):
        _vendor_with([too_many]).search_knowledge(scope=SCOPE_1, query="x", limit=1)


def test_vendor_close_failure_never_changes_write_result_or_error():
    now = "2026-01-01T00:00:00Z"
    validate = FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}, close_error=RuntimeError("close-private"))
    draft_response = FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "summary": "ok", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts", close_error=RuntimeError("close-private"))
    create = FakeResponse({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets", close_error=RuntimeError("close-private"))
    connector = _vendor_with([validate, draft_response, create])
    device = connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    draft = connector.draft_repair_ticket(scope=SCOPE_1, device_ref=device.device_ref, issue_code="NO_CHARGE")
    assert connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key").ticket_id == "R-1"

    validate = FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"})
    draft_response = FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "summary": "ok", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts")
    failed = FakeResponse({}, status=503, url="https://support.vendor.test/v1/repair-tickets", close_error=RuntimeError("close-private"))
    connector = _vendor_with([validate, draft_response, failed])
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    draft = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="NO_CHARGE")
    with pytest.raises(UncertainWrite) as captured:
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    assert captured.value.__cause__ is None


def test_vendor_idempotency_lookup_absent_uses_fixed_post_json_endpoint():
    response = FakeResponse(
        {"found": False},
        url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup",
    )
    session = FakeSession([response])
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=session,
    )
    assert connector.get_repair_ticket_by_idempotency_key(
        scope=SCOPE_1, idempotency_key="private-key"
    ) is None
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://support.vendor.test/v1/repair-tickets/idempotency-lookup"
    assert "private-key" not in call["url"]
    assert call["json"] == {"idempotency_key": "private-key"}
    assert response.closed


def test_vendor_idempotency_lookup_rejects_ambiguous_false_payload():
    response = FakeResponse(
        {"found": False, "ticket": {"private": "must-not-be-used"}},
        url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup",
    )
    connector = _vendor_with([response])
    with pytest.raises(UncertainWrite) as captured:
        connector.get_repair_ticket_by_idempotency_key(
            scope=SCOPE_1, idempotency_key="key"
        )
    assert captured.value.__cause__ is None
    assert response.closed


def test_vendor_idempotency_lookup_transport_failure_is_uncertain():
    response = FakeResponse(
        {}, status=503,
        url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup",
        close_error=RuntimeError("close-private"),
    )
    connector = _vendor_with([response])
    with pytest.raises(UncertainWrite) as captured:
        connector.get_repair_ticket_by_idempotency_key(
            scope=SCOPE_1, idempotency_key="key"
        )
    assert captured.value.__cause__ is None
    assert response.closed


def test_vendor_rejects_reused_draft_ref_with_different_snapshot():
    now = "2026-01-01T00:00:00Z"
    responses = [
        FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}),
        FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "summary": "first", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "summary": "changed", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
    ]
    session = FakeSession(responses)
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", allowed_host="support.vendor.test",
        token="secret", session=session,
    )
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="NO_CHARGE")
    with pytest.raises(InvalidConnectorResponse):
        connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="NO_CHARGE")
    assert responses[-1].closed


def _vendor_ready_for_create(create_responses, *, max_response_bytes=1_000_000):
    now = "2026-01-01T00:00:00Z"
    setup = [
        FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}),
        FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "summary": "ok", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
    ]
    session = FakeSession(setup + list(create_responses))
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", allowed_host="support.vendor.test",
        token="secret", session=session, max_response_bytes=max_response_bytes,
    )
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    draft = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="NO_CHARGE")
    return connector, draft, session


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse({}, raw_content=b"not-json", url="https://support.vendor.test/v1/repair-tickets"),
        FakeResponse({}, url="https://support.vendor.test/v1/repair-tickets"),
        FakeResponse({"ticket_id": "R-1", "draft_ref": "OTHER", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": "2026-01-01T00:00:00Z"}, url="https://support.vendor.test/v1/repair-tickets"),
        FakeResponse({}, raw_content=b"x" * 1025, url="https://support.vendor.test/v1/repair-tickets"),
    ],
)
def test_vendor_classifies_post_send_2xx_failures_as_uncertain(response):
    connector, draft, _ = _vendor_ready_for_create([response], max_response_bytes=1024)
    with pytest.raises(UncertainWrite) as captured:
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    assert captured.value.__cause__ is None
    assert response.closed


def test_vendor_keeps_deterministic_403_as_permission_denied():
    response = FakeResponse({}, status=403, url="https://support.vendor.test/v1/repair-tickets")
    connector, draft, _ = _vendor_ready_for_create([response])
    with pytest.raises(PermissionDenied) as captured:
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    assert captured.value.__cause__ is None


def test_vendor_success_is_cached_and_concurrent_same_key_sends_once():
    response = FakeResponse({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": "2026-01-01T00:00:00Z"}, url="https://support.vendor.test/v1/repair-tickets")
    connector, draft, session = _vendor_ready_for_create([response])
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets = list(pool.map(lambda _: connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key"), range(16)))
    assert {ticket.ticket_id for ticket in tickets} == {"R-1"}
    assert len(session.calls) == 3


def test_vendor_different_idempotency_keys_enter_transport_concurrently():
    entered_count = [0]
    entered_lock = Lock()
    both_entered = Event()
    release = Event()

    class BlockingResponse(FakeResponse):
        def iter_content(self, chunk_size):
            with entered_lock:
                entered_count[0] += 1
                if entered_count[0] == 2:
                    both_entered.set()
            release.wait(timeout=2)
            yield from super().iter_content(chunk_size)

    now = "2026-01-01T00:00:00Z"
    responses = [
        BlockingResponse({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
        BlockingResponse({"ticket_id": "R-2", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
    ]
    connector, draft, _ = _vendor_ready_for_create(responses)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(connector.create_repair_ticket, scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key=key)
            for key in ("key-1", "key-2")
        ]
        concurrent_entry = both_entered.wait(timeout=0.5)
        release.set()
        tickets = [future.result(timeout=2) for future in futures]
    assert concurrent_entry
    assert {ticket.ticket_id for ticket in tickets} == {"R-1", "R-2"}


def test_vendor_create_and_lookup_same_key_are_serialized():
    entered = Event()
    release = Event()

    class BlockingCreate(FakeResponse):
        def iter_content(self, chunk_size):
            entered.set()
            release.wait(timeout=2)
            yield from super().iter_content(chunk_size)

    now = "2026-01-01T00:00:00Z"
    create = BlockingCreate({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets")
    lookup = FakeResponse({"found": True, "ticket": {"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}}, url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup")
    connector, draft, session = _vendor_ready_for_create([create, lookup])
    with ThreadPoolExecutor(max_workers=2) as pool:
        create_future = pool.submit(connector.create_repair_ticket, scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
        assert entered.wait(timeout=1)
        lookup_future = pool.submit(connector.get_repair_ticket_by_idempotency_key, scope=SCOPE_1, idempotency_key="key")
        assert len(session.calls) == 3
        release.set()
        assert create_future.result(timeout=2) == lookup_future.result(timeout=2)
    assert len(session.calls) == 4


def _vendor_with_two_trusted_drafts(extra_responses):
    now = "2026-01-01T00:00:00Z"
    responses = [
        FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}),
        FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "summary": "one", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"draft_ref": "D-2", "device_ref": "d", "issue_code": "SCREEN_DAMAGE", "summary": "two", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
    ]
    session = FakeSession(responses + list(extra_responses))
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", allowed_host="support.vendor.test",
        token="secret", session=session,
    )
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    first = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="NO_CHARGE")
    second = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="SCREEN_DAMAGE")
    return connector, first, second, session


def test_vendor_lookup_first_matching_draft_binds_and_returns_cache_without_post():
    lookup = FakeResponse({"found": True, "ticket": {"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": "2026-01-01T00:00:00Z"}}, url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup")
    connector, first, _, session = _vendor_with_two_trusted_drafts([lookup])
    recovered = connector.get_repair_ticket_by_idempotency_key(scope=SCOPE_1, idempotency_key="key")
    calls = len(session.calls)
    assert connector.create_repair_ticket(scope=SCOPE_1, draft_ref=first.draft_ref, idempotency_key="key") == recovered
    assert len(session.calls) == calls


def test_vendor_lookup_first_mismatched_draft_conflicts_without_post():
    lookup = FakeResponse({"found": True, "ticket": {"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": "2026-01-01T00:00:00Z"}}, url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup")
    connector, _, second, session = _vendor_with_two_trusted_drafts([lookup])
    connector.get_repair_ticket_by_idempotency_key(scope=SCOPE_1, idempotency_key="key")
    calls = len(session.calls)
    with pytest.raises(IdempotencyConflict):
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=second.draft_ref, idempotency_key="key")
    assert len(session.calls) == calls


def test_vendor_lookup_first_and_matching_create_are_serialized():
    entered = Event()
    release = Event()

    class BlockingLookup(FakeResponse):
        def iter_content(self, chunk_size):
            entered.set()
            release.wait(timeout=2)
            yield from super().iter_content(chunk_size)

    lookup = BlockingLookup({"found": True, "ticket": {"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": "2026-01-01T00:00:00Z"}}, url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup")
    connector, first, _, session = _vendor_with_two_trusted_drafts([lookup])
    with ThreadPoolExecutor(max_workers=2) as pool:
        lookup_future = pool.submit(connector.get_repair_ticket_by_idempotency_key, scope=SCOPE_1, idempotency_key="key")
        assert entered.wait(timeout=1)
        create_future = pool.submit(connector.create_repair_ticket, scope=SCOPE_1, draft_ref=first.draft_ref, idempotency_key="key")
        assert len(session.calls) == 4
        release.set()
        assert lookup_future.result(timeout=2) == create_future.result(timeout=2)
    assert len(session.calls) == 4


def test_vendor_uncertain_create_requires_lookup_before_resend():
    invalid = FakeResponse({}, raw_content=b"not-json", url="https://support.vendor.test/v1/repair-tickets")
    lookup = FakeResponse({"found": True, "ticket": {"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": "2026-01-01T00:00:00Z"}}, url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup")
    connector, draft, session = _vendor_ready_for_create([invalid, lookup])
    with pytest.raises(UncertainWrite):
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    calls = len(session.calls)
    with pytest.raises(UncertainWrite):
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    assert len(session.calls) == calls
    recovered = connector.get_repair_ticket_by_idempotency_key(scope=SCOPE_1, idempotency_key="key")
    assert recovered is not None
    assert connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key") == recovered
    assert len(session.calls) == calls + 1


def test_vendor_post_send_stream_failure_is_uncertain_and_sanitized():
    class BrokenCreateResponse(FakeResponse):
        def iter_content(self, chunk_size):
            del chunk_size
            raise RuntimeError("PRIVATE-STREAM-MARKER")
            yield b""  # pragma: no cover

    response = BrokenCreateResponse({}, url="https://support.vendor.test/v1/repair-tickets")
    connector, draft, _ = _vendor_ready_for_create([response])
    with pytest.raises(UncertainWrite) as captured:
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    assert captured.value.__cause__ is None
    assert "PRIVATE-STREAM-MARKER" not in "".join(traceback.format_exception(captured.value))
    assert response.closed


def test_vendor_same_key_different_trusted_draft_conflicts_without_network():
    now = "2026-01-01T00:00:00Z"
    responses = [
        FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}),
        FakeResponse({"draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "summary": "one", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"draft_ref": "D-2", "device_ref": "d", "issue_code": "SCREEN_DAMAGE", "summary": "two", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
    ]
    session = FakeSession(responses)
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", allowed_host="support.vendor.test",
        token="secret", session=session,
    )
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    first = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="NO_CHARGE")
    second = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d", issue_code="SCREEN_DAMAGE")
    connector.create_repair_ticket(scope=SCOPE_1, draft_ref=first.draft_ref, idempotency_key="same-key")
    calls = len(session.calls)
    with pytest.raises(IdempotencyConflict):
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=second.draft_ref, idempotency_key="same-key")
    assert len(session.calls) == calls


def test_vendor_lookup_none_allows_one_explicit_retry():
    invalid = FakeResponse({}, raw_content=b"not-json", url="https://support.vendor.test/v1/repair-tickets")
    absent = FakeResponse({"found": False}, url="https://support.vendor.test/v1/repair-tickets/idempotency-lookup")
    success = FakeResponse({"ticket_id": "R-1", "draft_ref": "D-1", "device_ref": "d", "issue_code": "NO_CHARGE", "status": "created", "created_at": "2026-01-01T00:00:00Z"}, url="https://support.vendor.test/v1/repair-tickets")
    connector, draft, session = _vendor_ready_for_create([invalid, absent, success])
    with pytest.raises(UncertainWrite):
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    assert connector.get_repair_ticket_by_idempotency_key(scope=SCOPE_1, idempotency_key="key") is None
    ticket = connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="key")
    assert ticket.ticket_id == "R-1"
    assert len(session.calls) == 5


def test_vendor_does_not_overwrite_ticket_identity_across_scopes():
    now = "2026-01-01T00:00:00Z"
    responses = [
        FakeResponse({"device_ref": "d1", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}),
        FakeResponse({"draft_ref": "D-1", "device_ref": "d1", "issue_code": "NO_CHARGE", "summary": "one", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"ticket_id": "R-SHARED", "draft_ref": "D-1", "device_ref": "d1", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
        FakeResponse({"device_ref": "d2", "serial_number": "LEN-0001", "manufacturer": "Lenovo", "model": "Y"}),
        FakeResponse({"draft_ref": "D-2", "device_ref": "d2", "issue_code": "NO_CHARGE", "summary": "two", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"ticket_id": "R-SHARED", "draft_ref": "D-2", "device_ref": "d2", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
    ]
    connector = _vendor_with(responses)
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    first = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="d1", issue_code="NO_CHARGE")
    connector.create_repair_ticket(scope=SCOPE_1, draft_ref=first.draft_ref, idempotency_key="key")
    connector.validate_device(scope=SCOPE_2, serial_number="LEN-0001")
    second = connector.draft_repair_ticket(scope=SCOPE_2, device_ref="d2", issue_code="NO_CHARGE")
    with pytest.raises(UncertainWrite):
        connector.create_repair_ticket(scope=SCOPE_2, draft_ref=second.draft_ref, idempotency_key="key")


@pytest.mark.parametrize(
    "url",
    [
        "http://support.vendor.test",
        "//support.vendor.test",
        "https://user@support.vendor.test",
        "https://support.vendor.test?x=1",
        "https://support.vendor.test/#frag",
        "https://support.vendor.test.evil.example",
        "https://support.vendor.test:444",
        "https://例子.测试",
        "https://support.vendor.test:notaport",
        "https://support.vendor.test\\@evil.example",
        "https://xn--fsqu00a.xn--0zwm56d",
    ],
)
def test_vendor_rejects_unsafe_base_urls(url):
    with pytest.raises(ValueError, match="base URL"):
        VendorSupportConnector(
            base_url=url,
            allowed_host="support.vendor.test",
            allowed_port=443,
            token="secret",
            session=FakeSession([]),
        )


def test_vendor_requires_independent_origin_pin():
    with pytest.raises(ValueError, match="allowed host"):
        VendorSupportConnector(
            base_url="https://support.vendor.test",
            token="secret",
            session=FakeSession([]),
        )


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "service.local",
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "2130706433",
        "0177.0.0.1",
        "0x7f.0.0.1",
        "support.vendor.test.",
        "xn--fsqu00a.test",
    ],
)
def test_vendor_rejects_untrusted_or_ambiguous_pinned_hosts(host):
    with pytest.raises(ValueError):
        VendorSupportConnector(
            base_url=f"https://{host}",
            allowed_host=host,
            token="secret",
            session=FakeSession([]),
        )


def test_vendor_preserves_falsey_injected_session_and_parameterizes_values():
    response = FakeResponse({"device_ref": "d", "serial_number": "../APL-0001", "manufacturer": "Apple", "model": "X"})
    session = FalseySession([response])
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", allowed_host="support.vendor.test", token="secret", session=session
    )
    connector.validate_device(scope=SCOPE_1, serial_number="../APL-0001")
    call = session.calls[0]
    assert call["url"] == "https://support.vendor.test/v1/devices/validate"
    assert call["json"]["serial_number"] == "../APL-0001"
    assert call["headers"]["Authorization"] == "Bearer secret"
    assert call["headers"]["X-Tenant-Id"] == SCOPE_1.tenant_id
    assert call["headers"]["X-Customer-Ref"] == SCOPE_1.customer_ref
    assert response.closed


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (FakeResponse({}, status=302), InvalidConnectorResponse),
        (FakeResponse({}, status=403), PermissionDenied),
        (FakeResponse({}, status=404), NotFound),
        (FakeResponse({}, status=503), InvalidConnectorResponse),
        (FakeResponse({}, raw_content=b"not-json"), InvalidConnectorResponse),
        (FakeResponse({}, raw_content=b'{"device_ref":"a","device_ref":"b","serial_number":"APL-0001","manufacturer":"Apple","model":"X"}'), InvalidConnectorResponse),
        (FakeResponse({}, raw_content=b'{"device_ref":"a","serial_number":"APL-0001","manufacturer":"Apple","model":NaN}'), InvalidConnectorResponse),
        (FakeResponse({}, content_type="text/html"), InvalidConnectorResponse),
        (FakeResponse({}, raw_content=b"x" * 1025), InvalidConnectorResponse),
        (FakeResponse({}, url="https://evil.example/v1/devices/validate"), InvalidConnectorResponse),
        (FakeResponse({}, url="http://support.vendor.test/v1/devices/validate"), InvalidConnectorResponse),
    ],
)
def test_vendor_maps_or_rejects_unsafe_responses(response, error):
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="do-not-leak",
        session=FakeSession([response]),
        max_response_bytes=1024,
    )
    with pytest.raises(error) as captured:
        connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert "do-not-leak" not in str(captured.value)
    assert response.closed


def test_vendor_maps_idempotency_conflict_without_exposing_body():
    now = "2026-01-01T00:00:00Z"
    validate = FakeResponse({"device_ref": "dev-apl", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"})
    draft_response = FakeResponse({"draft_ref": "D-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "summary": "No charge", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts")
    response = FakeResponse({"error": "private customer data"}, status=409, url="https://support.vendor.test/v1/repair-tickets")
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([validate, draft_response, response]),
    )
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    draft = connector.draft_repair_ticket(scope=SCOPE_1, device_ref="dev-apl", issue_code="NO_CHARGE")
    with pytest.raises(IdempotencyConflict) as captured:
        connector.create_repair_ticket(scope=SCOPE_1, draft_ref=draft.draft_ref, idempotency_key="case-1:create:v1")
    assert "private customer data" not in str(captured.value)
    assert response.closed


def test_vendor_rejects_malformed_response_url_and_closes_response():
    response = FakeResponse({}, url="https://support.vendor.test:notaport/path")
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", allowed_host="support.vendor.test", token="secret", session=FakeSession([response])
    )
    with pytest.raises(InvalidConnectorResponse, match="URL"):
        connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert response.closed


@pytest.mark.parametrize(
    "url",
    [
        "https://support.vendor.test/v1/devices/other",
        "https://support.vendor.test/v1/devices/validate?extra=1",
        "https://support.vendor.test/v1/devices/validate#fragment",
        "https://user@support.vendor.test/v1/devices/validate",
    ],
)
def test_vendor_requires_exact_expected_response_url(url):
    response = FakeResponse({}, url=url)
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([response]),
    )
    with pytest.raises(InvalidConnectorResponse, match="URL"):
        connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert response.closed


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse({}, content_length=1025),
        FakeResponse({}, chunks=[b"x" * 700, b"y" * 325]),
    ],
)
def test_vendor_streaming_rejects_declared_and_chunked_oversize(response):
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([response]),
        max_response_bytes=1024,
    )
    with pytest.raises(InvalidConnectorResponse, match="large"):
        connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert response.closed


def test_vendor_accepts_exact_streaming_boundary():
    import json

    body = json.dumps({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}).encode()
    response = FakeResponse({}, raw_content=body, content_length=len(body), chunks=[body[:10], body[10:]])
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([response]),
        max_response_bytes=len(body),
    )
    assert connector.validate_device(scope=SCOPE_1, serial_number="APL-0001").device_ref == "d"
    assert response.closed


@pytest.mark.parametrize(
    "raw_content",
    [
        (b'{"x":' * 25) + b"0" + (b"}" * 25),
        (b'{"x":"' + (b"a" * 10_001) + b'"}'),
        (b'{"x":' + (b"9" * 65) + b"}"),
        (b"[" + b",".join([b"0"] * 2_001) + b"]"),
    ],
)
def test_vendor_rejects_bounded_json_resource_exhaustion(raw_content):
    response = FakeResponse({}, raw_content=raw_content)
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([response]),
        max_response_bytes=50_000,
    )
    with pytest.raises(InvalidConnectorResponse, match="JSON") as captured:
        connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert captured.value.__cause__ is None
    assert response.closed


def test_vendor_sanitizes_stream_and_close_failures():
    class BrokenResponse(FakeResponse):
        def iter_content(self, chunk_size):
            del chunk_size
            raise RuntimeError("PRIVATE-STREAM")
            yield b""  # pragma: no cover

        def close(self):
            self.closed = True

    response = BrokenResponse({})
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([response]),
    )
    with pytest.raises(InvalidConnectorResponse) as captured:
        connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert captured.value.__cause__ is None
    assert "PRIVATE-STREAM" not in "".join(traceback.format_exception(captured.value))
    assert response.closed


def test_vendor_maps_requests_timeout_without_leaking_inputs():
    import requests

    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([requests.Timeout("contains details")]),
    )
    with pytest.raises(ConnectorTimeout, match="connector timed out") as captured:
        connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert captured.value.__cause__ is None
    rendered = "".join(traceback.format_exception(captured.value))
    assert "contains details" not in rendered


def test_vendor_sanitizes_json_and_schema_exception_chains():
    marker = "PRIVATE-VENDOR-VALUE"
    responses = [
        FakeResponse({}, raw_content=("{not-json:" + marker).encode()),
        FakeResponse({"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": marker, "unexpected": marker}),
    ]
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="TOKEN-MARKER",
        session=FakeSession(responses),
    )
    for _ in responses:
        with pytest.raises(InvalidConnectorResponse) as captured:
            connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
        assert captured.value.__cause__ is None
        rendered = "".join(traceback.format_exception(captured.value))
        assert marker not in rendered
        assert "TOKEN-MARKER" not in rendered


@pytest.mark.parametrize(
    ("operation", "kwargs"),
    [
        ("search_knowledge", {"query": "PRIVATE-QUERY-\ud800", "limit": 2}),
        ("get_repair_ticket", {"ticket_id": "PRIVATE-TICKET-\ud800"}),
    ],
)
def test_vendor_rejects_invalid_unicode_inputs_without_traceback_leak(
    operation, kwargs
):
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="TOKEN-MARKER",
        session=FakeSession([]),
    )
    with pytest.raises(InvalidConnectorResponse, match="input") as captured:
        getattr(connector, operation)(scope=SCOPE_1, **kwargs)
    assert captured.value.__cause__ is None
    rendered = "".join(traceback.format_exception(captured.value))
    assert "PRIVATE-" not in rendered
    assert "TOKEN-MARKER" not in rendered


@pytest.mark.parametrize(
    ("operation", "kwargs"),
    [
        ("search_knowledge", {"query": ["PRIVATE-QUERY"], "limit": 2}),
        ("get_repair_ticket", {"ticket_id": ["PRIVATE-TICKET"]}),
    ],
)
def test_vendor_rejects_invalid_input_types_as_sanitized_domain_errors(
    operation, kwargs
):
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=FakeSession([]),
    )
    with pytest.raises(InvalidConnectorResponse, match="input") as captured:
        getattr(connector, operation)(scope=SCOPE_1, **kwargs)
    assert captured.value.__cause__ is None


@pytest.mark.parametrize("field", ["connect_timeout", "read_timeout"])
@pytest.mark.parametrize(
    "value",
    [True, False, "1", None, float("nan"), float("inf"), float("-inf"), 0, -1],
)
def test_vendor_rejects_invalid_timeout_types_and_values(field, value):
    with pytest.raises(ValueError, match="transport limits"):
        VendorSupportConnector(
            base_url="https://support.vendor.test",
            allowed_host="support.vendor.test",
            token="secret",
            session=FakeSession([]),
            **{field: value},
        )


@pytest.mark.parametrize(
    ("connect_timeout", "read_timeout", "expected"),
    [(1, 2.5, (1.0, 2.5)), (0.25, 3, (0.25, 3.0))],
)
def test_vendor_normalizes_valid_numeric_timeouts(
    connect_timeout, read_timeout, expected
):
    response = FakeResponse(
        {"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}
    )
    session = FakeSession([response])
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=session,
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
    )
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    assert session.calls[0]["timeout"] == expected


@pytest.mark.parametrize("field", ["connect_timeout", "read_timeout"])
@pytest.mark.parametrize(
    "value", [10**10000, 300.0001], ids=["huge-int", "above-maximum"]
)
def test_vendor_rejects_overflowing_or_excessive_timeouts(field, value):
    with pytest.raises(ValueError, match="transport limits") as captured:
        VendorSupportConnector(
            base_url="https://support.vendor.test",
            allowed_host="support.vendor.test",
            token="secret",
            session=FakeSession([]),
            **{field: value},
        )
    assert captured.value.__cause__ is None


@pytest.mark.parametrize("field", ["connect_timeout", "read_timeout"])
def test_vendor_accepts_timeout_upper_boundary(field):
    response = FakeResponse(
        {"device_ref": "d", "serial_number": "APL-0001", "manufacturer": "Apple", "model": "X"}
    )
    session = FakeSession([response])
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        allowed_host="support.vendor.test",
        token="secret",
        session=session,
        **{field: 300},
    )
    connector.validate_device(scope=SCOPE_1, serial_number="APL-0001")
    expected = (300.0, 5.0) if field == "connect_timeout" else (2.0, 300.0)
    assert session.calls[0]["timeout"] == expected
