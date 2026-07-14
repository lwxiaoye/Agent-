from dataclasses import FrozenInstanceError

import pytest

from harness.state_machine import CaseState
from tools.contracts import RiskLevel, ToolDefinition
from tools.registry import ToolRegistry


def test_metadata_only_has_safe_immutable_defaults():
    tool = ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)

    assert tool.version == "1.0.0"
    assert tool.allowed_states == frozenset(CaseState)
    assert tool.max_retries == 1
    assert tool.handler is None
    assert tool.input_model is None
    assert tool.output_model is None
    with pytest.raises(FrozenInstanceError):
        tool.timeout_seconds = 99  # type: ignore[misc]


def test_allowed_states_are_copied_into_an_immutable_set():
    states = {CaseState.REPAIR_PROPOSED}
    tool = ToolDefinition.metadata_only(
        "create_repair_ticket",
        RiskLevel.WRITE,
        allowed_states=states,
    )

    states.add(CaseState.RESOLVED)

    assert tool.allowed_states == frozenset({CaseState.REPAIR_PROPOSED})
    assert tool.max_retries == 0


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"name": ""}, "name"),
        ({"name": "not valid"}, "name"),
        ({"version": "latest"}, "version"),
        ({"timeout_seconds": 0}, "timeout"),
        ({"max_retries": -1}, "retry"),
    ],
)
def test_tool_definition_rejects_invalid_metadata(overrides, message):
    values = {
        "name": "get_warranty_status",
        "risk": RiskLevel.READ,
        **overrides,
    }

    with pytest.raises(ValueError, match=message):
        ToolDefinition.metadata_only(**values)


def test_write_tool_rejects_blind_retries():
    with pytest.raises(ValueError, match="retry"):
        ToolDefinition.metadata_only(
            "create_repair_ticket", RiskLevel.WRITE, max_retries=1
        )


def test_registry_rejects_duplicate_tool_versions():
    registry = ToolRegistry()
    tool = ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)
    registry.register(tool)

    with pytest.raises(ValueError, match="already registered"):
        registry.register(tool)


def test_registry_gets_explicit_version_and_latest_semantic_version():
    registry = ToolRegistry()
    v2 = ToolDefinition.metadata_only(
        "get_warranty_status", RiskLevel.READ, version="2.0.0"
    )
    v10 = ToolDefinition.metadata_only(
        "get_warranty_status", RiskLevel.READ, version="10.0.0"
    )
    registry.register(v10)
    registry.register(v2)

    assert registry.get("get_warranty_status", version="2.0.0") is v2
    assert registry.get("get_warranty_status") is v10


def test_registry_get_missing_tool_raises_clear_error():
    registry = ToolRegistry()

    with pytest.raises(KeyError, match="not registered"):
        registry.get("missing")


def test_registry_freeze_prevents_registration():
    registry = ToolRegistry()
    registry.freeze()

    with pytest.raises(RuntimeError, match="frozen"):
        registry.register(
            ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)
        )


def test_registry_definitions_returns_a_read_only_snapshot():
    registry = ToolRegistry()
    tool = ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)
    registry.register(tool)
    definitions = registry.definitions

    with pytest.raises(TypeError):
        definitions[(tool.name, tool.version)] = tool  # type: ignore[index]

    assert registry.get(tool.name) is tool
