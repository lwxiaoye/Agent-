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


def test_normal_definition_requires_handler():
    with pytest.raises(TypeError, match="handler"):
        ToolDefinition(  # type: ignore[call-arg]
            name="get_warranty_status",
            risk=RiskLevel.READ,
        )


def test_normal_definition_rejects_none_handler():
    with pytest.raises(ValueError, match="handler"):
        ToolDefinition(
            name="get_warranty_status",
            risk=RiskLevel.READ,
            handler=None,  # type: ignore[arg-type]
        )


def test_normal_definition_rejects_non_callable_handler():
    with pytest.raises(ValueError, match="handler"):
        ToolDefinition(
            name="get_warranty_status",
            risk=RiskLevel.READ,
            handler="not callable",  # type: ignore[arg-type]
        )


def test_normal_definition_accepts_callable_handler():
    def get_warranty_status(serial_number: str) -> dict[str, str]:
        return {"serial_number": serial_number}

    tool = ToolDefinition(
        name="get_warranty_status",
        risk=RiskLevel.READ,
        handler=get_warranty_status,
    )

    assert tool.handler is get_warranty_status

    assert tool.is_executable is True


def test_metadata_only_definition_is_clearly_not_executable():
    tool = ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)

    assert tool.handler is None
    assert not callable(tool.handler)
    assert tool.is_executable is False


def test_registry_get_executable_rejects_metadata_only_definition():
    registry = ToolRegistry()
    registry.register(
        ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)
    )

    with pytest.raises(ValueError, match="not executable"):
        registry.get_executable("get_warranty_status")


def test_registry_get_executable_returns_callable_definition():
    registry = ToolRegistry()

    def get_warranty_status(serial_number: str) -> dict[str, str]:
        return {"serial_number": serial_number}

    tool = ToolDefinition(
        name="get_warranty_status",
        risk=RiskLevel.READ,
        handler=get_warranty_status,
    )
    registry.register(tool)

    assert registry.get_executable("get_warranty_status") is tool


def test_subclass_cannot_override_definition_validation():
    class BypassDefinition(ToolDefinition):
        def _validate(self, *, allow_metadata_only: bool) -> None:
            pass

    with pytest.raises(ValueError, match="name"):
        BypassDefinition(
            name="",
            risk=RiskLevel.READ,
            handler=lambda: None,
        )


def test_registry_rejects_tool_definition_subclasses():
    class BypassDefinition(ToolDefinition):
        def _validate(self, *, allow_metadata_only: bool) -> None:
            pass

    forged = object.__new__(BypassDefinition)

    registry = ToolRegistry()
    with pytest.raises(TypeError, match="exact ToolDefinition"):
        registry.register(forged)


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("name", ""),
        ("version", "latest"),
        ("risk", "read"),
        ("handler", "not callable"),
        ("timeout_seconds", 0),
        ("max_retries", 2),
    ],
)
def test_registry_revalidates_forged_definitions(field_name, invalid_value):
    tool = ToolDefinition.metadata_only("get_warranty_status", RiskLevel.READ)
    object.__setattr__(tool, field_name, invalid_value)

    registry = ToolRegistry()
    with pytest.raises(ValueError):
        registry.register(tool)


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
