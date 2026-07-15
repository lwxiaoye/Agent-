from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from connectors.base import (
    ConnectorTimeout,
    DeviceSnapshot,
    IdempotencyConflict,
    InvalidConnectorResponse,
    NotFound,
    PermissionDenied,
    RepairDraft,
    UncertainWrite,
)
from connectors.mock.support import MockSupportConnector
from connectors.vendor.support import VendorSupportConnector


def assert_support_connector_contract(connector):
    device = connector.validate_device(
        serial_number="APL-0001", customer_ref="customer-1"
    )
    assert device.serial_number == "APL-0001"
    warranty = connector.get_warranty_status(device_ref=device.device_ref)
    assert warranty.coverage in {"active", "expired", "unknown"}
    draft = connector.draft_repair_ticket(
        device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    created = connector.create_repair_ticket(
        draft=draft, idempotency_key="case-1:create:v1"
    )
    repeated = connector.create_repair_ticket(
        draft=draft, idempotency_key="case-1:create:v1"
    )
    assert repeated.ticket_id == created.ticket_id
    assert connector.get_repair_ticket(ticket_id=created.ticket_id) == created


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
            device_ref="device-1",
            issue_code="NO_CHARGE",
            summary="Battery will not charge",
            created_at=datetime(2026, 1, 1),
        )


def test_mock_enforces_customer_scope_without_existence_leak():
    connector = MockSupportConnector()
    with pytest.raises(NotFound, match="device not found"):
        connector.validate_device(
            serial_number="APL-0001", customer_ref="customer-2"
        )
    with pytest.raises(NotFound, match="device not found"):
        connector.validate_device(
            serial_number="DOES-NOT-EXIST", customer_ref="customer-2"
        )


def test_mock_samples_and_knowledge_order_are_deterministic():
    connector = MockSupportConnector()
    assert connector.validate_device(
        serial_number="LEN-0001", customer_ref="customer-2"
    ).manufacturer == "Lenovo"
    first = connector.search_knowledge(query="battery charge", limit=5)
    second = connector.search_knowledge(query="battery charge", limit=5)
    assert first == second
    assert [hit.score for hit in first] == sorted(
        [hit.score for hit in first], reverse=True
    )


def test_mock_idempotency_conflict_and_concurrent_deduplication():
    connector = MockSupportConnector()
    device = connector.validate_device(
        serial_number="APL-0001", customer_ref="customer-1"
    )
    draft = connector.draft_repair_ticket(
        device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets = list(
            pool.map(
                lambda _: connector.create_repair_ticket(
                    draft=draft, idempotency_key="case-concurrent:create:v1"
                ),
                range(24),
            )
        )
    assert len({ticket.ticket_id for ticket in tickets}) == 1

    conflicting = draft.model_copy(update={"issue_code": "SCREEN_DAMAGE"})
    with pytest.raises(IdempotencyConflict):
        connector.create_repair_ticket(
            draft=conflicting, idempotency_key="case-concurrent:create:v1"
        )


def test_mock_uncertain_write_commits_once_and_retry_recovers():
    connector = MockSupportConnector(failure_modes={"create_repair_ticket": "uncertain-write"})
    device = connector.validate_device(
        serial_number="APL-0001", customer_ref="customer-1"
    )
    draft = connector.draft_repair_ticket(
        device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    with pytest.raises(UncertainWrite):
        connector.create_repair_ticket(
            draft=draft, idempotency_key="case-uncertain:create:v1"
        )
    recovered = connector.create_repair_ticket(
        draft=draft, idempotency_key="case-uncertain:create:v1"
    )
    assert connector.get_repair_ticket(ticket_id=recovered.ticket_id) == recovered


@pytest.mark.parametrize(
    ("mode", "error"),
    [("timeout", ConnectorTimeout), ("permission", PermissionDenied)],
)
def test_mock_injectable_read_failures(mode, error):
    connector = MockSupportConnector(failure_modes={"search_knowledge": mode})
    with pytest.raises(error):
        connector.search_knowledge(query="charge")


class FakeResponse:
    def __init__(
        self,
        payload,
        *,
        status=200,
        url="https://support.vendor.test/v1/devices/validate",
        content_type="application/json",
        raw_content=None,
    ):
        import json

        self.status_code = status
        self.url = url
        self.headers = {"Content-Type": content_type}
        self.content = (
            raw_content
            if raw_content is not None
            else json.dumps(payload).encode("utf-8")
        )
        self.closed = False

    def close(self):
        self.closed = True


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
        FakeResponse({"device_ref": "dev-apl", "coverage": "active", "expires_at": "2027-01-01T00:00:00Z"}, url="https://support.vendor.test/v1/warranties"),
        FakeResponse({"device_ref": "dev-apl", "issue_code": "NO_CHARGE", "summary": "No charge", "created_at": now}, url="https://support.vendor.test/v1/repair-drafts"),
        FakeResponse({"ticket_id": "R-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
        FakeResponse({"ticket_id": "R-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
        FakeResponse({"ticket_id": "R-1", "device_ref": "dev-apl", "issue_code": "NO_CHARGE", "status": "created", "created_at": now}, url="https://support.vendor.test/v1/repair-tickets"),
    ]


def test_vendor_implements_shared_contract_with_scripted_session():
    responses = vendor_contract_responses()
    session = FakeSession(responses)
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", token="secret", session=session
    )
    assert_support_connector_contract(connector)
    assert all(call["allow_redirects"] is False for call in session.calls)
    assert all(call["verify"] is True for call in session.calls)
    assert all(call["timeout"] == (2.0, 5.0) for call in session.calls)
    assert all("secret" not in call["url"] for call in session.calls)
    assert all(response.closed for response in responses)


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


def test_vendor_preserves_falsey_injected_session_and_parameterizes_values():
    response = FakeResponse({"device_ref": "d", "serial_number": "../APL-0001", "manufacturer": "Apple", "model": "X"})
    session = FalseySession([response])
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", token="secret", session=session
    )
    connector.validate_device(serial_number="../APL-0001", customer_ref="customer-1")
    call = session.calls[0]
    assert call["url"] == "https://support.vendor.test/v1/devices/validate"
    assert call["json"]["serial_number"] == "../APL-0001"
    assert call["headers"]["Authorization"] == "Bearer secret"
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
        token="do-not-leak",
        session=FakeSession([response]),
        max_response_bytes=1024,
    )
    with pytest.raises(error) as captured:
        connector.validate_device(serial_number="APL-0001", customer_ref="customer-1")
    assert "do-not-leak" not in str(captured.value)
    assert response.closed


def test_vendor_maps_idempotency_conflict_without_exposing_body():
    response = FakeResponse({"error": "private customer data"}, status=409, url="https://support.vendor.test/v1/repair-tickets")
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        token="secret",
        session=FakeSession([response]),
    )
    draft = RepairDraft(
        device_ref="dev-apl",
        issue_code="NO_CHARGE",
        summary="No charge",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    with pytest.raises(IdempotencyConflict) as captured:
        connector.create_repair_ticket(draft=draft, idempotency_key="case-1:create:v1")
    assert "private customer data" not in str(captured.value)
    assert response.closed


def test_vendor_rejects_malformed_response_url_and_closes_response():
    response = FakeResponse({}, url="https://support.vendor.test:notaport/path")
    connector = VendorSupportConnector(
        base_url="https://support.vendor.test", token="secret", session=FakeSession([response])
    )
    with pytest.raises(InvalidConnectorResponse, match="origin"):
        connector.validate_device(serial_number="APL-0001", customer_ref="customer-1")
    assert response.closed


def test_vendor_maps_requests_timeout_without_leaking_inputs():
    import requests

    connector = VendorSupportConnector(
        base_url="https://support.vendor.test",
        token="secret",
        session=FakeSession([requests.Timeout("contains details")]),
    )
    with pytest.raises(ConnectorTimeout, match="connector timed out"):
        connector.validate_device(serial_number="APL-0001", customer_ref="customer-1")
