"""Immutable contracts for tools exposed to the agent harness."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from harness.state_machine import CaseState


_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_VERSION_PATTERN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class RiskLevel(StrEnum):
    """Risk classifications used by the policy engine."""

    PASSTHROUGH = "passthrough"
    READ = "read"
    WRITE = "write"
    FORBIDDEN = "forbidden"


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Validated, immutable metadata and execution contract for one tool version."""

    name: str
    risk: RiskLevel
    handler: Callable[..., Any] | None
    version: str = "1.0.0"
    input_model: type[Any] | None = None
    output_model: type[Any] | None = None
    allowed_states: frozenset[CaseState] = field(
        default_factory=lambda: frozenset(CaseState)
    )
    timeout_seconds: float = 30.0
    max_retries: int | None = None

    def __post_init__(self) -> None:
        _validate_tool_definition(self, allow_metadata_only=False)

    @property
    def is_executable(self) -> bool:
        """Whether this definition has a callable execution handler."""

        return callable(self.handler)

    @classmethod
    def metadata_only(
        cls,
        name: str,
        risk: RiskLevel,
        *,
        version: str = "1.0.0",
        input_model: type[Any] | None = None,
        output_model: type[Any] | None = None,
        allowed_states: Iterable[CaseState] | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int | None = None,
    ) -> ToolDefinition:
        """Build a definition without an execution handler for metadata checks."""

        definition = object.__new__(cls)
        values = {
            "name": name,
            "risk": risk,
            "handler": None,
            "version": version,
            "input_model": input_model,
            "output_model": output_model,
            "allowed_states": (
                frozenset(CaseState)
                if allowed_states is None
                else frozenset(allowed_states)
            ),
            "timeout_seconds": timeout_seconds,
            "max_retries": max_retries,
        }
        for field_name, value in values.items():
            object.__setattr__(definition, field_name, value)
        _validate_tool_definition(definition, allow_metadata_only=True)
        return definition


def _validate_tool_definition(
    definition: ToolDefinition, *, allow_metadata_only: bool
) -> None:
    """Validate a definition without dynamically dispatching to subclasses."""

    if not isinstance(definition.name, str) or not _NAME_PATTERN.fullmatch(
        definition.name
    ):
        raise ValueError("tool name must be a non-empty identifier")
    if not isinstance(definition.risk, RiskLevel):
        raise ValueError("tool risk must be a RiskLevel")
    if not isinstance(definition.version, str) or not _VERSION_PATTERN.fullmatch(
        definition.version
    ):
        raise ValueError("tool version must use MAJOR.MINOR.PATCH integers")
    if definition.input_model is not None and not isinstance(
        definition.input_model, type
    ):
        raise ValueError("input model must be a model type or None")
    if definition.output_model is not None and not isinstance(
        definition.output_model, type
    ):
        raise ValueError("output model must be a model type or None")

    try:
        allowed_states = frozenset(definition.allowed_states)
    except TypeError as exc:
        raise ValueError("allowed states must be an iterable of CaseState values") from exc
    if any(not isinstance(state, CaseState) for state in allowed_states):
        raise ValueError("allowed states must contain only CaseState values")
    object.__setattr__(definition, "allowed_states", allowed_states)

    if (
        isinstance(definition.timeout_seconds, bool)
        or not isinstance(definition.timeout_seconds, (int, float))
        or not math.isfinite(definition.timeout_seconds)
        or definition.timeout_seconds <= 0
    ):
        raise ValueError("tool timeout must be a positive finite number")

    expected_retries = 1 if definition.risk is RiskLevel.READ else 0
    retries = (
        expected_retries
        if definition.max_retries is None
        else definition.max_retries
    )
    if (
        isinstance(retries, bool)
        or not isinstance(retries, int)
        or retries != expected_retries
    ):
        raise ValueError(
            f"{definition.risk.value} tools require a retry count of "
            f"{expected_retries}"
        )
    object.__setattr__(definition, "max_retries", retries)

    if not callable(definition.handler) and not (
        allow_metadata_only and definition.handler is None
    ):
        raise ValueError("tool handler must be callable")
