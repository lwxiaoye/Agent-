from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from skill_runtime.contracts import (
    ExecutionEnvelope,
    ExecutionResult,
    RouteDecision,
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
    assert manifest.approved_domains == ["api.example.com"]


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
