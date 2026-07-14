"""Assembly of the minimal, explicitly authorized model context."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from pydantic import ValidationError

from harness.envelopes import (
    PROTECTED_ARGUMENTS,
    ContextEnvelope,
    DecisionKind,
    EvidenceRef,
)
from harness.state_machine import CaseState


class ContextRejected(ValueError):
    """Raised when proposed model context violates its bounded contract."""

    def __init__(self, message: str, *, path: str = "$") -> None:
        self.path = path
        super().__init__(f"{message} at {path}")


class ContextAssembler:
    """Build a context only from explicitly authorized JSON fields."""

    def assemble(
        self,
        *,
        case_id: str,
        state: CaseState | str,
        customer_message: str,
        allowed_decisions: Sequence[DecisionKind | str],
        allowed_tools: Sequence[str],
        authorized_fields: Mapping[str, Any],
        evidence: Sequence[EvidenceRef],
    ) -> ContextEnvelope:
        normalized_state = _case_state(state)
        fields = _validate_json(authorized_fields, "")
        decisions = _unique_decisions(allowed_decisions)
        tools = _unique_tools(allowed_tools)
        copied_evidence = _copy_evidence(evidence)

        try:
            context = ContextEnvelope.model_validate(
                {
                    "case_id": case_id,
                    "state": normalized_state,
                    "customer_message": customer_message,
                    "allowed_decisions": decisions,
                    "allowed_tools": tools,
                    "known_fields": fields,
                    "evidence": copied_evidence,
                }
            )
        except ValidationError as exc:
            raise ContextRejected("context envelope is invalid") from exc

        object.__setattr__(context, "known_fields", _deep_freeze(fields))
        return context


def _case_state(value: CaseState | str) -> CaseState:
    if isinstance(value, CaseState):
        return value
    if isinstance(value, str):
        try:
            return CaseState[value]
        except KeyError:
            try:
                return CaseState(value)
            except ValueError as exc:
                raise ContextRejected("invalid case state", path="state") from exc
    raise ContextRejected("invalid case state", path="state")


def _unique_decisions(values: Sequence[DecisionKind | str]) -> tuple[DecisionKind, ...]:
    result: list[DecisionKind] = []
    try:
        for value in values:
            decision = value if isinstance(value, DecisionKind) else DecisionKind(value)
            if decision not in result:
                result.append(decision)
    except (TypeError, ValueError) as exc:
        raise ContextRejected("invalid allowed decision", path="allowed_decisions") from exc
    return tuple(result)


def _unique_tools(values: Sequence[str]) -> tuple[str, ...]:
    result: list[str] = []
    try:
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise TypeError
            if value not in result:
                result.append(value)
    except TypeError as exc:
        raise ContextRejected("invalid allowed tool", path="allowed_tools") from exc
    return tuple(result)


def _copy_evidence(values: Sequence[EvidenceRef]) -> tuple[EvidenceRef, ...]:
    result: list[EvidenceRef] = []
    identifiers: set[str] = set()
    try:
        for index, value in enumerate(values):
            if not isinstance(value, EvidenceRef):
                raise ContextRejected("evidence must be an EvidenceRef", path=f"evidence[{index}]")
            payload = deepcopy(value.model_dump(mode="python"))
            payload["metadata"] = _validate_json(
                payload["metadata"], f"evidence[{index}].metadata"
            )
            copied = EvidenceRef.model_validate(payload)
            if copied.id in identifiers:
                raise ContextRejected("duplicate evidence id", path=f"evidence[{index}].id")
            identifiers.add(copied.id)
            result.append(copied)
    except TypeError as exc:
        raise ContextRejected("invalid evidence collection", path="evidence") from exc
    return tuple(result)


def _validate_json(value: Any, path: str) -> Any:
    if isinstance(value, Mapping):
        copied: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContextRejected("JSON object keys must be strings", path=path)
            item_path = f"{path}.{key}" if path else key
            if _is_protected_key(key):
                raise ContextRejected("protected field is not allowed", path=item_path)
            copied[key] = _validate_json(item, item_path)
        return copied
    if isinstance(value, list):
        return [_validate_json(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ContextRejected("value is not strict JSON", path=path)


def _is_protected_key(key: str) -> bool:
    normalized = key.casefold()
    return normalized in PROTECTED_ARGUMENTS or any(
        marker in normalized for marker in ("token", "password", "secret")
    )


def _deep_freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return _FrozenDict({key: _deep_freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_deep_freeze(item) for item in value)
    return value


class _FrozenDict(dict[str, Any]):
    """A dict-shaped immutable value that retains Pydantic serialization."""

    def _blocked(self, *_args: Any, **_kwargs: Any) -> None:
        raise TypeError("authorized context is immutable")

    __setitem__ = _blocked
    __delitem__ = _blocked
    clear = _blocked
    pop = _blocked
    popitem = _blocked
    setdefault = _blocked
    update = _blocked
