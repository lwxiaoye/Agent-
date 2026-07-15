import inspect

import pytest
from pydantic import BaseModel

from connectors.base import RepairDraft
from connectors.mock.support import MockSupportConnector
from harness.state_machine import CaseState
from tools.contracts import RiskLevel, ToolDefinition
from tools.support_tools import build_support_tool_registry


EXPECTED_NAMES = {
    "search_knowledge",
    "validate_device",
    "get_warranty_status",
    "draft_repair_ticket",
    "create_repair_ticket",
    "get_repair_ticket",
    "request_human_handoff",
}


def test_registry_contains_exactly_seven_versioned_executable_tools():
    registry = build_support_tool_registry(MockSupportConnector())
    definitions = registry.definitions
    assert {name for name, _ in definitions} == EXPECTED_NAMES
    assert {version for _, version in definitions} == {"1.0.0"}
    assert len(definitions) == 7
    for name in EXPECTED_NAMES:
        tool = registry.get_executable(name)
        assert type(tool) is ToolDefinition
        assert issubclass(tool.input_model, BaseModel)
        assert issubclass(tool.output_model, BaseModel)


def test_risk_retry_and_allowed_state_contracts():
    registry = build_support_tool_registry(MockSupportConnector())
    expected_risks = {
        "search_knowledge": RiskLevel.PASSTHROUGH,
        "validate_device": RiskLevel.READ,
        "get_warranty_status": RiskLevel.READ,
        "draft_repair_ticket": RiskLevel.READ,
        "create_repair_ticket": RiskLevel.WRITE,
        "get_repair_ticket": RiskLevel.READ,
        "request_human_handoff": RiskLevel.PASSTHROUGH,
    }
    for name, risk in expected_risks.items():
        tool = registry.get(name)
        assert tool.risk is risk
        assert tool.max_retries == (1 if risk is RiskLevel.READ else 0)
        assert tool.allowed_states
        assert tool.allowed_states <= frozenset(CaseState)
    assert registry.get("create_repair_ticket").allowed_states == frozenset(
        {CaseState.REPAIR_SUBMITTING}
    )
    assert CaseState.DIAGNOSING in registry.get("request_human_handoff").allowed_states


def test_handlers_validate_typed_inputs_and_outputs():
    registry = build_support_tool_registry(MockSupportConnector())
    validate = registry.get_executable("validate_device")
    validated_input = validate.input_model(
        serial_number="APL-0001", customer_ref="customer-1"
    )
    device = validate.handler(validated_input)
    assert isinstance(device, validate.output_model)

    warranty_tool = registry.get_executable("get_warranty_status")
    warranty = warranty_tool.handler(
        warranty_tool.input_model(device_ref=device.device_ref)
    )
    assert isinstance(warranty, warranty_tool.output_model)


def test_create_input_excludes_protected_runtime_arguments_and_handler_requires_context():
    registry = build_support_tool_registry(MockSupportConnector())
    tool = registry.get_executable("create_repair_ticket")
    assert set(tool.input_model.model_fields) == {"draft"}
    assert not {"tenant_id", "customer_ref", "idempotency_key"} & set(
        tool.input_model.model_fields
    )
    params = inspect.signature(tool.handler).parameters
    assert set(params) == {"request", "idempotency_key"}

    connector = MockSupportConnector()
    device = connector.validate_device(
        serial_number="APL-0001", customer_ref="customer-1"
    )
    draft = connector.draft_repair_ticket(
        device_ref=device.device_ref, issue_code="NO_CHARGE"
    )
    request = tool.input_model(draft=draft)
    result = tool.handler(request, idempotency_key="case-1:create:v1")
    assert isinstance(result, tool.output_model)


def test_handoff_input_is_minimal_and_does_not_request_identity_or_sensitive_data():
    registry = build_support_tool_registry(MockSupportConnector())
    tool = registry.get("request_human_handoff")
    assert set(tool.input_model.model_fields) == {"reason_code", "summary"}
    assert tool.risk is RiskLevel.PASSTHROUGH
    result = tool.handler(
        tool.input_model(reason_code="CUSTOMER_REQUEST", summary="Please call me")
    )
    assert isinstance(result, tool.output_model)


def test_registry_is_frozen_and_sensitive_tools_are_not_discoverable():
    registry = build_support_tool_registry(MockSupportConnector())
    with pytest.raises(RuntimeError, match="frozen"):
        registry.register(
            ToolDefinition.metadata_only("cancel_repair", RiskLevel.WRITE)
        )
    for name in ["cancel", "refund", "update", "delete", "cancel_repair"]:
        with pytest.raises(KeyError):
            registry.get(name)
