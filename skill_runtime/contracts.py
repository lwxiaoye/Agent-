"""Pydantic contracts at the Skill control-plane and sandbox boundaries."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal, Self, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_serializer,
    field_validator,
    model_validator,
)


_SKILL_ID_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*$")
_SEMVER_PATTERN = re.compile(
    r"^(?:0|[1-9][0-9]*)\."
    r"(?:0|[1-9][0-9]*)\."
    r"(?:0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_TOOL_PERMISSION_PATTERN = re.compile(
    r"^tool:[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$"
)
_DOMAIN_PATTERN = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)
_OPAQUE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_PYTHON_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CLOSED_PERMISSIONS = {
    "network:none",
    "network:approved_domains",
    "filesystem:temp",
}


def _validate_skill_id(value: str) -> str:
    if not _SKILL_ID_PATTERN.fullmatch(value):
        raise ValueError("skill_id must be a safe lowercase identifier")
    return value


def _validate_version(value: str) -> str:
    if not _SEMVER_PATTERN.fullmatch(value):
        raise ValueError("version must be valid semantic versioning")
    prerelease = value.split("+", maxsplit=1)[0].partition("-")[2]
    if prerelease and any(
        identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0")
        for identifier in prerelease.split(".")
    ):
        raise ValueError("numeric prerelease identifiers must not contain leading zeroes")
    return value


def _validate_permission(value: str) -> str:
    if value not in _CLOSED_PERMISSIONS and not _TOOL_PERMISSION_PATTERN.fullmatch(value):
        raise ValueError("permission is not in the closed permission set")
    return value


def _validate_domain(value: str) -> str:
    if value != value.lower() or not _DOMAIN_PATTERN.fullmatch(value):
        raise ValueError("approved domain must be a lowercase hostname")
    return value


def _validate_opaque_id(value: str) -> str:
    if not _OPAQUE_ID_PATTERN.fullmatch(value):
        raise ValueError("identifier contains unsafe characters")
    return value


def _validate_digest(value: str) -> str:
    if not _DIGEST_PATTERN.fullmatch(value):
        raise ValueError("package_digest must be 64 lowercase hexadecimal characters")
    return value


SkillId = Annotated[str, StringConstraints(max_length=64), AfterValidator(_validate_skill_id)]
Version = Annotated[str, StringConstraints(max_length=128), AfterValidator(_validate_version)]
Permission = Annotated[str, AfterValidator(_validate_permission)]
ApprovedDomain = Annotated[str, AfterValidator(_validate_domain)]
OpaqueId = Annotated[str, AfterValidator(_validate_opaque_id)]
PackageDigest = Annotated[str, AfterValidator(_validate_digest)]
NonEmptyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2_000),
]
PublicText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=500),
]


def _validate_json_value(value: object) -> object:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON numbers must be finite")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        normalized: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON object keys must be strings")
            normalized[key] = _validate_json_value(item)
        return normalized
    if isinstance(value, list):
        return [_validate_json_value(item) for item in value]
    raise ValueError(f"unsupported JSON value type: {type(value).__name__}")


def _canonical_json(value: object) -> str:
    return json.dumps(
        _validate_json_value(value),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _parse_json(value: str) -> object:
    return json.loads(value)


class StrictModel(BaseModel):
    """Base class for payloads that reject unrecognized fields."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        allow_inf_nan=False,
        validate_by_alias=True,
        validate_by_name=False,
        serialize_by_alias=True,
    )

    def model_copy(
        self, *, update: Mapping[str, Any] | None = None, deep: bool = False
    ) -> Self:
        """Copy through validation so updates cannot bypass contract invariants."""
        if not update:
            return super().model_copy(deep=deep)
        data = self.model_dump(round_trip=True)
        data.update(update)
        return type(self).model_validate(data)


class RoutingPolicy(StrictModel):
    threshold: float = Field(default=0.78, ge=0.0, le=1.0)
    on_ambiguity: Literal["ask_user"] = "ask_user"
    on_no_match: Literal["do_not_invoke"] = "do_not_invoke"


class ResourceLimits(StrictModel):
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    memory_mb: int = Field(default=256, ge=16, le=1_024)
    cpu_cores: float = Field(default=0.5, gt=0.0, le=4.0)
    pids_limit: int = Field(default=64, ge=1, le=256)
    max_output_bytes: int = Field(default=1_048_576, ge=1, le=1_048_576)


class SkillManifest(StrictModel):
    skill_id: SkillId
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    version: Version
    developer: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    license: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
    ]
    short_description: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
    ]
    detailed_description: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)
    ]
    when_to_use: tuple[NonEmptyText, ...] = Field(min_length=1, max_length=100)
    when_not_to_use: tuple[NonEmptyText, ...] = Field(min_length=1, max_length=100)
    examples: tuple[NonEmptyText, ...] = Field(max_length=100)
    negative_examples: tuple[NonEmptyText, ...] = Field(max_length=100)
    input_schema_json: str = Field(
        alias="input_schema", serialization_alias="input_schema", repr=False
    )
    output_schema_json: str = Field(
        alias="output_schema", serialization_alias="output_schema", repr=False
    )
    entrypoint: str
    permissions: tuple[Permission, ...] = Field(min_length=1, max_length=100)
    resource_limits: ResourceLimits
    routing: RoutingPolicy = Field(default_factory=RoutingPolicy)
    approved_domains: tuple[ApprovedDomain, ...] = Field(
        default_factory=tuple, max_length=100
    )

    @field_validator(
        "input_schema_json",
        "output_schema_json",
        mode="before",
        json_schema_input_type=dict[str, JsonValue],
    )
    @classmethod
    def validate_strict_object_schema(cls, value: object) -> str:
        canonical = _canonical_json(value)
        schema = _parse_json(canonical)
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError("Skill schemas must describe JSON objects")
        if schema.get("additionalProperties") is not False:
            raise ValueError("Skill schemas must set additionalProperties to false")
        return canonical

    @field_serializer(
        "input_schema_json",
        "output_schema_json",
        return_type=dict[str, JsonValue],
    )
    def serialize_schemas(self, value: str) -> object:
        return _parse_json(value)

    @property
    def input_schema(self) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], _parse_json(self.input_schema_json))

    @property
    def output_schema(self) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], _parse_json(self.output_schema_json))

    @field_validator("entrypoint")
    @classmethod
    def validate_entrypoint(cls, value: str) -> str:
        if value.count(":") != 1 or "\\" in value:
            raise ValueError("entrypoint must be a safe module-or-path:function reference")

        module_or_path, function = value.split(":")
        if not module_or_path or module_or_path.startswith("/"):
            raise ValueError("entrypoint path must be relative")

        normalized = module_or_path.removesuffix(".py")
        path_parts = normalized.split("/")
        if any(part in {"", ".", ".."} for part in path_parts):
            raise ValueError("entrypoint contains an unsafe path segment")
        module_parts = [part for path_part in path_parts for part in path_part.split(".")]
        if not all(_PYTHON_IDENTIFIER_PATTERN.fullmatch(part) for part in module_parts):
            raise ValueError("entrypoint module contains unsafe characters")
        if not _PYTHON_IDENTIFIER_PATTERN.fullmatch(function):
            raise ValueError("entrypoint function contains unsafe characters")
        return value

    @model_validator(mode="after")
    def validate_permissions_and_domains(self) -> SkillManifest:
        if len(self.permissions) != len(set(self.permissions)):
            raise ValueError("permissions must not contain duplicates")
        if len(self.approved_domains) != len(set(self.approved_domains)):
            raise ValueError("approved_domains must not contain duplicates")

        network_permissions = {
            permission for permission in self.permissions if permission.startswith("network:")
        }
        if len(network_permissions) != 1:
            raise ValueError("exactly one network permission is required")
        allows_domains = "network:approved_domains" in network_permissions
        if bool(self.approved_domains) != allows_domains:
            raise ValueError(
                "approved_domains must be nonempty only with network:approved_domains"
            )
        return self


class RouteDecision(StrictModel):
    skill_id: SkillId
    version: Version
    confidence: float = Field(ge=0.0, le=1.0)
    reason: PublicText
    arguments_json: str = Field(
        alias="arguments", serialization_alias="arguments", repr=False
    )

    @field_validator(
        "arguments_json",
        mode="before",
        json_schema_input_type=dict[str, JsonValue],
    )
    @classmethod
    def canonicalize_arguments(cls, value: object) -> str:
        if not isinstance(value, Mapping):
            raise ValueError("arguments must be a JSON object")
        return _canonical_json(value)

    @field_serializer("arguments_json", return_type=dict[str, JsonValue])
    def serialize_arguments(self, value: str) -> object:
        return _parse_json(value)

    @property
    def arguments(self) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], _parse_json(self.arguments_json))


class ExecutionEnvelope(StrictModel):
    execution_id: OpaqueId
    user_id: OpaqueId
    session_id: OpaqueId
    skill_id: SkillId
    version: Version
    package_digest: PackageDigest
    arguments_json: str = Field(
        alias="arguments", serialization_alias="arguments", repr=False
    )
    permissions: tuple[Permission, ...] = Field(min_length=1, max_length=100)
    approved_domains: tuple[ApprovedDomain, ...] = Field(
        default_factory=tuple, max_length=100
    )
    resource_limits: ResourceLimits
    nonce: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    issued_at: datetime
    expires_at: datetime

    @field_validator(
        "arguments_json",
        mode="before",
        json_schema_input_type=dict[str, JsonValue],
    )
    @classmethod
    def canonicalize_arguments(cls, value: object) -> str:
        if not isinstance(value, Mapping):
            raise ValueError("arguments must be a JSON object")
        return _canonical_json(value)

    @field_serializer("arguments_json", return_type=dict[str, JsonValue])
    def serialize_arguments(self, value: str) -> object:
        return _parse_json(value)

    @property
    def arguments(self) -> dict[str, JsonValue]:
        return cast(dict[str, JsonValue], _parse_json(self.arguments_json))

    @model_validator(mode="after")
    def validate_envelope(self) -> ExecutionEnvelope:
        if self.issued_at.tzinfo is None or self.expires_at.tzinfo is None:
            raise ValueError("execution timestamps must include a timezone")
        if self.expires_at <= self.issued_at:
            raise ValueError("expires_at must be after issued_at")
        if len(self.permissions) != len(set(self.permissions)):
            raise ValueError("permissions must not contain duplicates")
        if len(self.approved_domains) != len(set(self.approved_domains)):
            raise ValueError("approved_domains must not contain duplicates")

        network_permissions = {
            permission for permission in self.permissions if permission.startswith("network:")
        }
        if len(network_permissions) != 1:
            raise ValueError("exactly one network permission is required")
        allows_domains = "network:approved_domains" in network_permissions
        if bool(self.approved_domains) != allows_domains:
            raise ValueError(
                "approved_domains must be nonempty only with network:approved_domains"
            )
        return self


class ExecutionStatus(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"


class ErrorCode(str, Enum):
    EXECUTION_FAILED = "execution_failed"
    INTERNAL_ERROR = "internal_error"
    INVALID_INPUT = "invalid_input"
    INVALID_OUTPUT = "invalid_output"
    PACKAGE_NOT_FOUND = "package_not_found"
    PERMISSION_DENIED = "permission_denied"
    POLICY_VIOLATION = "policy_violation"
    RESOURCE_LIMIT_EXCEEDED = "resource_limit_exceeded"
    TIMEOUT = "timeout"


class ExecutionResult(StrictModel):
    execution_id: OpaqueId
    status: ExecutionStatus
    data_json: str | None = Field(
        default=None, alias="data", serialization_alias="data", repr=False
    )
    error_code: ErrorCode | None = Field(default=None, exclude_if=lambda value: value is None)
    public_message: PublicText
    duration_ms: int = Field(ge=0)
    cpu_time_ms: int = Field(ge=0)
    peak_memory_bytes: int = Field(ge=0)

    @field_validator(
        "data_json",
        mode="before",
        json_schema_input_type=JsonValue | None,
    )
    @classmethod
    def canonicalize_data(cls, value: object) -> str | None:
        if value is None:
            return None
        return _canonical_json(value)

    @field_serializer("data_json", return_type=JsonValue | None)
    def serialize_data(self, value: str | None) -> object:
        return None if value is None else _parse_json(value)

    @property
    def data(self) -> JsonValue | None:
        return cast(JsonValue | None, None if self.data_json is None else _parse_json(self.data_json))

    @model_validator(mode="after")
    def validate_error_code(self) -> ExecutionResult:
        if self.status is ExecutionStatus.SUCCESS and "error_code" in self.model_fields_set:
            raise ValueError("error_code must be absent for successful execution")
        if self.status is ExecutionStatus.FAILURE and self.error_code is None:
            raise ValueError("error_code is required for failed execution")
        return self
