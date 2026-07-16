from datetime import datetime, timedelta, timezone
import warnings

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from skill_runtime.contracts import (
    ExecutionEnvelope,
    ExecutionResult,
    RouteDecision,
    RoutingPolicy,
    SkillManifest,
)


def valid_manifest() -> dict[str, object]:
    return {
        "skill_id": "customer-search",
        "name": "Customer Search",
        "version": "1.2.3",
        "developer": "Example Co",
        "license": "Apache-2.0",
        "short_description": "Search approved customer records.",
        "detailed_description": "Looks up customer records by an exact identifier.",
        "when_to_use": ["The user asks for an existing customer record."],
        "when_not_to_use": ["The request does not involve customer records."],
        "examples": ["Find customer C-123."],
        "negative_examples": ["Delete every customer."],
        "input_schema": {
            "type": "object",
            "properties": {"customer_id": {"type": "string"}},
            "required": ["customer_id"],
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
            "additionalProperties": False,
        },
        "entrypoint": "customer_search.py:run",
        "permissions": ["network:none", "filesystem:temp", "tool:customer.lookup"],
        "resource_limits": {
            "timeout_seconds": 30,
            "memory_mb": 256,
            "cpu_cores": 0.5,
            "pids_limit": 64,
            "max_output_bytes": 1_048_576,
        },
        "routing": {},
        "approved_domains": [],
    }


def valid_envelope() -> dict[str, object]:
    issued_at = datetime.now(timezone.utc)
    return {
        "execution_id": "exec-123",
        "user_id": "user-123",
        "session_id": "session-123",
        "skill_id": "customer-search",
        "version": "1.2.3",
        "package_digest": "a" * 64,
        "arguments": {"customer_id": "C-123"},
        "permissions": ["network:none", "tool:customer.lookup"],
        "approved_domains": [],
        "resource_limits": valid_manifest()["resource_limits"],
        "nonce": "nonce-123",
        "issued_at": issued_at,
        "expires_at": issued_at + timedelta(seconds=60),
    }


def test_manifest_requires_routing_boundaries_and_defaults_threshold() -> None:
    manifest = SkillManifest.model_validate(valid_manifest())

    assert manifest.routing.threshold == 0.78
    assert manifest.when_to_use
    assert manifest.when_not_to_use


@pytest.mark.parametrize("field", ["when_to_use", "when_not_to_use"])
def test_manifest_rejects_empty_routing_boundaries(field: str) -> None:
    data = valid_manifest()
    data[field] = []

    with pytest.raises(ValidationError):
        SkillManifest.model_validate(data)


def test_manifest_rejects_unknown_permissions() -> None:
    data = valid_manifest()
    data["permissions"] = ["host:root"]

    with pytest.raises(ValidationError):
        SkillManifest.model_validate(data)


def test_manifest_accepts_approved_domains_only_with_network_permission() -> None:
    data = valid_manifest()
    data["approved_domains"] = ["api.example.com"]

    with pytest.raises(ValidationError):
        SkillManifest.model_validate(data)

    data["permissions"] = ["network:approved_domains"]
    manifest = SkillManifest.model_validate(data)
    assert manifest.approved_domains == ("api.example.com",)


def test_route_decision_rejects_unexpected_fields() -> None:
    with pytest.raises(ValidationError):
        RouteDecision(
            skill_id="customer-search",
            version="1.2.3",
            confidence=0.99,
            reason="matched customer lookup request",
            arguments={},
            command="rm -rf /",
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("skill_id", "../customer-search"),
        ("skill_id", "Customer Search"),
        ("version", "v1"),
        ("version", "01.2.3"),
        ("version", "1.2.3-01"),
        ("entrypoint", "../customer_search.py:run"),
        ("entrypoint", "customer_search.py:run;whoami"),
    ],
)
def test_manifest_rejects_unsafe_identifiers(field: str, value: str) -> None:
    data = valid_manifest()
    data[field] = value

    with pytest.raises(ValidationError):
        SkillManifest.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeout_seconds", 0),
        ("memory_mb", 0),
        ("cpu_cores", 0),
        ("pids_limit", 0),
        ("max_output_bytes", 0),
    ],
)
def test_manifest_rejects_invalid_resource_limits(field: str, value: int) -> None:
    data = valid_manifest()
    limits = dict(data["resource_limits"])
    limits[field] = value
    data["resource_limits"] = limits

    with pytest.raises(ValidationError):
        SkillManifest.model_validate(data)


def test_execution_envelope_is_strict_and_requires_valid_lifetime() -> None:
    data = valid_envelope()
    data["host_path"] = "C:/secrets"
    with pytest.raises(ValidationError):
        ExecutionEnvelope.model_validate(data)

    data = valid_envelope()
    data["package_digest"] = "A" * 64
    with pytest.raises(ValidationError):
        ExecutionEnvelope.model_validate(data)

    data = valid_envelope()
    data["expires_at"] = data["issued_at"]
    with pytest.raises(ValidationError):
        ExecutionEnvelope.model_validate(data)


def test_execution_envelope_rejects_duplicate_permissions_and_domains() -> None:
    data = valid_envelope()
    data["permissions"] = ["network:none", "network:none"]
    with pytest.raises(ValidationError, match="permissions must not contain duplicates"):
        ExecutionEnvelope.model_validate(data)

    data = valid_envelope()
    data["permissions"] = ["network:approved_domains"]
    data["approved_domains"] = ["api.example.com", "api.example.com"]
    with pytest.raises(ValidationError, match="approved_domains must not contain duplicates"):
        ExecutionEnvelope.model_validate(data)


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize(
    "boundary",
    [
        "input_schema",
        "output_schema",
        "route_arguments",
        "envelope_arguments",
        "result_data",
    ],
)
def test_json_boundaries_recursively_reject_non_finite_numbers(
    boundary: str, non_finite: float
) -> None:
    nested_value = {"outer": [{"inner": non_finite}]}

    with pytest.raises(ValidationError):
        if boundary in {"input_schema", "output_schema"}:
            data = valid_manifest()
            schema = dict(data[boundary])
            schema["x-security-test"] = nested_value
            data[boundary] = schema
            SkillManifest.model_validate(data)
        elif boundary == "route_arguments":
            RouteDecision(
                skill_id="customer-search",
                version="1.2.3",
                confidence=0.99,
                reason="matched customer lookup request",
                arguments=nested_value,
            )
        elif boundary == "envelope_arguments":
            data = valid_envelope()
            data["arguments"] = nested_value
            ExecutionEnvelope.model_validate(data)
        else:
            ExecutionResult(
                execution_id="exec-123",
                status="success",
                data=nested_value,
                public_message="Customer found.",
                duration_ms=10,
                cpu_time_ms=3,
                peak_memory_bytes=4096,
            )


def test_contract_models_and_declared_collections_are_immutable() -> None:
    data = valid_manifest()
    data["permissions"] = ["network:approved_domains", "filesystem:temp"]
    data["approved_domains"] = ["api.example.com"]
    manifest = SkillManifest.model_validate(data)

    with pytest.raises(ValidationError):
        manifest.name = "Changed"
    with pytest.raises(ValidationError):
        manifest.routing.threshold = 0.1

    for collection in (
        manifest.permissions,
        manifest.approved_domains,
        manifest.examples,
        manifest.negative_examples,
        manifest.when_to_use,
        manifest.when_not_to_use,
    ):
        with pytest.raises(AttributeError):
            collection.append("mutation")


def test_nested_json_values_are_defensively_isolated() -> None:
    route = RouteDecision(
        skill_id="customer-search",
        version="1.2.3",
        confidence=0.99,
        reason="matched customer lookup request",
        arguments={"filters": {"states": ["active"]}},
    )
    envelope_data = valid_envelope()
    envelope_data["arguments"] = {"filters": {"states": ["active"]}}
    envelope = ExecutionEnvelope.model_validate(envelope_data)
    result = ExecutionResult(
        execution_id="exec-123",
        status="success",
        data={"records": [{"name": "Ada"}]},
        public_message="Customer found.",
        duration_ms=10,
        cpu_time_ms=3,
        peak_memory_bytes=4096,
    )
    manifest = SkillManifest.model_validate(valid_manifest())
    original_dumps = [
        manifest.model_dump(),
        route.model_dump(),
        envelope.model_dump(),
        result.model_dump(),
    ]

    mappings = (
        manifest.input_schema,
        manifest.output_schema,
        route.arguments,
        envelope.arguments,
        result.data,
    )
    for mapping in mappings:
        mapping["injected"] = True

    for nested_list in (
        manifest.input_schema["required"],
        route.arguments["filters"]["states"],
        envelope.arguments["filters"]["states"],
        result.data["records"],
    ):
        nested_list.append("mutation")

    input_schema = manifest.input_schema
    input_schema["properties"]["customer_id"]["type"] = "integer"

    assert manifest.model_dump() == original_dumps[0]
    assert route.model_dump() == original_dumps[1]
    assert envelope.model_dump() == original_dumps[2]
    assert result.model_dump() == original_dumps[3]


def test_frozen_json_containers_cannot_be_reinitialized() -> None:
    route = RouteDecision(
        skill_id="customer-search",
        version="1.2.3",
        confidence=0.99,
        reason="matched customer lookup request",
        arguments={"filters": {"states": ["active"]}},
    )
    original = route.model_dump()

    route.arguments.__init__({"injected": True})
    route.arguments["filters"]["states"].__init__(["mutated"])

    assert route.model_dump() == original


def test_json_properties_return_defensive_copies_against_base_mutators() -> None:
    manifest = SkillManifest.model_validate(valid_manifest())
    route = RouteDecision(
        skill_id="customer-search",
        version="1.2.3",
        confidence=0.99,
        reason="matched customer lookup request",
        arguments={"filters": {"states": ["active"]}},
    )
    envelope_data = valid_envelope()
    envelope_data["arguments"] = {"filters": {"states": ["active"]}}
    envelope = ExecutionEnvelope.model_validate(envelope_data)
    result = ExecutionResult(
        execution_id="exec-123",
        status="success",
        data={"records": [{"name": "Ada"}]},
        public_message="Customer found.",
        duration_ms=10,
        cpu_time_ms=3,
        peak_memory_bytes=4096,
    )
    original_dumps = [
        manifest.model_dump(),
        route.model_dump(),
        envelope.model_dump(),
        result.model_dump(),
    ]

    input_schema = manifest.input_schema
    output_schema = manifest.output_schema
    route_arguments = route.arguments
    envelope_arguments = envelope.arguments
    result_data = result.data
    for payload in (
        input_schema,
        output_schema,
        route_arguments,
        envelope_arguments,
        result_data,
    ):
        dict.__setitem__(payload, "injected", True)
    list.append(input_schema["required"], "injected")
    list.append(route_arguments["filters"]["states"], "mutated")
    list.append(envelope_arguments["filters"]["states"], "mutated")
    list.append(result_data["records"], {"name": "Mallory"})

    assert manifest.model_dump() == original_dumps[0]
    assert route.model_dump() == original_dumps[1]
    assert envelope.model_dump() == original_dumps[2]
    assert result.model_dump() == original_dumps[3]


def test_contract_dumps_round_trip_deterministically() -> None:
    manifest = SkillManifest.model_validate(valid_manifest())
    route = RouteDecision(
        skill_id="customer-search",
        version="1.2.3",
        confidence=0.99,
        reason="matched customer lookup request",
        arguments={"z": [2, {"b": True, "a": None}], "a": 1},
    )
    envelope = ExecutionEnvelope.model_validate(valid_envelope())
    result = ExecutionResult(
        execution_id="exec-123",
        status="success",
        data={"z": [2, 1], "a": {"value": True}},
        public_message="Customer found.",
        duration_ms=10,
        cpu_time_ms=3,
        peak_memory_bytes=4096,
    )

    for contract in (manifest, route, envelope, result):
        dumped = contract.model_dump()
        encoded = contract.model_dump_json()
        assert type(contract).model_validate(dumped).model_dump() == dumped
        assert type(contract).model_validate_json(encoded).model_dump_json() == encoded


def test_json_payload_dumps_use_only_public_contract_aliases() -> None:
    manifest = SkillManifest.model_validate(valid_manifest())
    route = RouteDecision(
        skill_id="customer-search",
        version="1.2.3",
        confidence=0.99,
        reason="matched customer lookup request",
        arguments={"customer_id": "C-123"},
    )
    envelope = ExecutionEnvelope.model_validate(valid_envelope())
    result = ExecutionResult(
        execution_id="exec-123",
        status="success",
        data={"name": "Ada"},
        public_message="Customer found.",
        duration_ms=10,
        cpu_time_ms=3,
        peak_memory_bytes=4096,
    )

    assert {"input_schema", "output_schema"} <= manifest.model_dump().keys()
    assert "arguments" in route.model_dump()
    assert "arguments" in envelope.model_dump()
    assert "data" in result.model_dump()
    for contract in (manifest, route, envelope, result):
        assert not any(key.endswith("_json") for key in contract.model_dump())


@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_generated_contract_schemas_publish_public_json_shapes(mode: str) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        manifest_schema = SkillManifest.model_json_schema(mode=mode)
        route_schema = RouteDecision.model_json_schema(mode=mode)
        envelope_schema = ExecutionEnvelope.model_json_schema(mode=mode)
        result_schema = ExecutionResult.model_json_schema(mode=mode)

    for schema in (manifest_schema, route_schema, envelope_schema, result_schema):
        Draft202012Validator.check_schema(schema)
        assert not any(name.endswith("_json") for name in schema["properties"])

    assert manifest_schema["properties"]["input_schema"]["type"] == "object"
    assert manifest_schema["properties"]["output_schema"]["type"] == "object"
    assert route_schema["properties"]["arguments"]["type"] == "object"
    assert envelope_schema["properties"]["arguments"]["type"] == "object"

    result_validator = Draft202012Validator(result_schema)
    nested_data = {
        "execution_id": "exec-123",
        "status": "success",
        "data": {"items": [1, "two", True, None]},
        "public_message": "Completed.",
        "duration_ms": 10,
        "cpu_time_ms": 3,
        "peak_memory_bytes": 4096,
    }
    result_validator.validate(nested_data)
    result_validator.validate({**nested_data, "data": None})


def test_canonical_json_is_order_independent() -> None:
    common = {
        "skill_id": "customer-search",
        "version": "1.2.3",
        "confidence": 0.99,
        "reason": "matched customer lookup request",
    }
    left = RouteDecision(**common, arguments={"z": 1, "a": {"y": 2, "x": 3}})
    right = RouteDecision(**common, arguments={"a": {"x": 3, "y": 2}, "z": 1})

    assert left.arguments_json == right.arguments_json
    assert left.model_dump_json() == right.model_dump_json()


@pytest.mark.parametrize(
    "invalid_json",
    [
        {"outer": {1: "non-string key"}},
        {"outer": [object()]},
    ],
)
def test_json_payloads_reject_non_json_values(invalid_json: object) -> None:
    with pytest.raises(ValidationError):
        RouteDecision(
            skill_id="customer-search",
            version="1.2.3",
            confidence=0.99,
            reason="matched customer lookup request",
            arguments=invalid_json,
        )


def test_jsonschema_accepts_manifest_schemas_directly() -> None:
    manifest = SkillManifest.model_validate(valid_manifest())

    Draft202012Validator.check_schema(manifest.input_schema)
    Draft202012Validator.check_schema(manifest.output_schema)


def test_jsonschema_validates_contract_arguments_directly() -> None:
    manifest_data = valid_manifest()
    input_schema = dict(manifest_data["input_schema"])
    input_schema["properties"] = {
        **input_schema["properties"],
        "tags": {"type": "array", "items": {"type": "string"}},
    }
    manifest_data["input_schema"] = input_schema
    manifest = SkillManifest.model_validate(manifest_data)
    route = RouteDecision(
        skill_id="customer-search",
        version="1.2.3",
        confidence=0.99,
        reason="matched customer lookup request",
        arguments={"customer_id": "C-123", "tags": ["priority"]},
    )
    envelope_data = valid_envelope()
    envelope_data["arguments"] = {"customer_id": "C-123", "tags": ["priority"]}
    envelope = ExecutionEnvelope.model_validate(envelope_data)
    validator = Draft202012Validator(manifest.input_schema)

    validator.validate(route.arguments)
    validator.validate(envelope.arguments)


def test_model_copy_updates_are_revalidated() -> None:
    manifest = SkillManifest.model_validate(valid_manifest())
    routing = RoutingPolicy()

    with pytest.raises(ValidationError):
        manifest.model_copy(update={"permissions": ["host:root"]})
    with pytest.raises(ValidationError):
        routing.model_copy(update={"threshold": 2.0})

    route = RouteDecision(
        skill_id="customer-search",
        version="1.2.3",
        confidence=0.99,
        reason="matched customer lookup request",
        arguments={"customer_id": "C-123"},
    )
    copied = route.model_copy(update={"arguments": {"customer_id": "C-456"}})
    assert copied.arguments == {"customer_id": "C-456"}
    with pytest.raises(ValidationError):
        route.model_copy(update={"arguments": {"score": float("nan")}})


def test_deep_model_copy_remains_supported_and_immutable() -> None:
    manifest = SkillManifest.model_validate(valid_manifest())

    copied = manifest.model_copy(deep=True)
    copied_dump = copied.model_dump()
    schema_copy = copied.input_schema
    schema_copy["injected"] = True

    assert copied == manifest
    assert copied.model_dump() == copied_dump


def test_execution_result_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ExecutionResult(
            execution_id="exec-123",
            status="success",
            data={"name": "Ada"},
            public_message="Customer found.",
            duration_ms=10,
            cpu_time_ms=3,
            peak_memory_bytes=4096,
            traceback="private detail",
        )


def test_execution_result_rejects_explicit_null_error_code_on_success() -> None:
    with pytest.raises(ValidationError):
        ExecutionResult(
            execution_id="exec-123",
            status="success",
            data={"name": "Ada"},
            error_code=None,
            public_message="Customer found.",
            duration_ms=10,
            cpu_time_ms=3,
            peak_memory_bytes=4096,
        )


def test_success_result_dump_omits_error_code() -> None:
    result = ExecutionResult(
        execution_id="exec-123",
        status="success",
        data={"name": "Ada"},
        public_message="Customer found.",
        duration_ms=10,
        cpu_time_ms=3,
        peak_memory_bytes=4096,
    )

    assert "error_code" not in result.model_dump()


def test_execution_result_error_code_matches_status() -> None:
    success = {
        "execution_id": "exec-123",
        "status": "success",
        "data": {"name": "Ada"},
        "public_message": "Customer found.",
        "duration_ms": 10,
        "cpu_time_ms": 3,
        "peak_memory_bytes": 4096,
    }
    assert ExecutionResult.model_validate(success).error_code is None

    with pytest.raises(ValidationError):
        ExecutionResult.model_validate({**success, "error_code": "timeout"})

    failure = {
        **success,
        "status": "failure",
        "data": None,
        "public_message": "The skill timed out.",
    }
    with pytest.raises(ValidationError):
        ExecutionResult.model_validate(failure)

    result = ExecutionResult.model_validate({**failure, "error_code": "timeout"})
    assert result.error_code.value == "timeout"


def test_execution_result_rejects_unknown_status_and_error_code() -> None:
    base = {
        "execution_id": "exec-123",
        "status": "failure",
        "error_code": "timeout",
        "public_message": "The skill timed out.",
        "duration_ms": 10,
        "cpu_time_ms": 3,
        "peak_memory_bytes": 4096,
    }
    with pytest.raises(ValidationError):
        ExecutionResult.model_validate({**base, "status": "maybe"})
    with pytest.raises(ValidationError):
        ExecutionResult.model_validate({**base, "error_code": "host_compromised"})
