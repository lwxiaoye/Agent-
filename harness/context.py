"""Assembly of the minimal, explicitly authorized model context."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from pydantic import ConfigDict, Field, PrivateAttr, ValidationError, field_serializer

from harness.envelopes import (
    PROTECTED_ARGUMENTS,
    ContextEnvelope,
    DecisionKind,
    EvidenceRef,
)
from harness.state_machine import CaseState


MAX_CONTEXT_BYTES = 64 * 1024
MAX_JSON_DEPTH = 24
MAX_JSON_NODES = 2048
MAX_JSON_STRING_BYTES = 8 * 1024
MAX_JSON_INTEGER_BITS = 4096
_AUTHORITY_SECRET = secrets.token_bytes(32)


class ContextRejected(ValueError):
    """Raised when proposed model context violates its bounded contract."""

    def __init__(self, message: str, *, path: str = "$") -> None:
        self.path = path
        super().__init__(f"{message} at {path}")


class ProtectedFieldRejected(ContextRejected):
    """Internal subtype used to preserve stable gateway rejection semantics."""


class AuthorizedEvidenceRef(EvidenceRef):
    """Frozen evidence snapshot included in an authorized context."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    metadata: Mapping[str, Any] = Field(default_factory=dict)

    @field_serializer("metadata")
    def serialize_metadata(self, metadata: Mapping[str, Any]) -> dict[str, Any]:
        return _deep_thaw(metadata)


class AuthorizedContextEnvelope(ContextEnvelope):
    """Frozen context whose authorization-bearing fields cannot be rebound."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    known_fields: Mapping[str, Any] = Field(default_factory=dict)
    evidence: tuple[AuthorizedEvidenceRef, ...] = ()
    _authorization_seal: str = PrivateAttr(default="")

    @field_serializer("known_fields")
    def serialize_known_fields(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        return _deep_thaw(fields)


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
    ) -> AuthorizedContextEnvelope:
        normalized_state = _case_state(state)
        fields = _validate_json(authorized_fields, "")
        decisions = _unique_decisions(allowed_decisions)
        tools = _unique_tools(allowed_tools)
        copied_evidence = _copy_evidence(evidence)

        try:
            context = AuthorizedContextEnvelope.model_validate(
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
        _issue_authorization(context)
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


def _copy_evidence(values: Sequence[EvidenceRef]) -> tuple[AuthorizedEvidenceRef, ...]:
    result: list[AuthorizedEvidenceRef] = []
    identifiers: set[str] = set()
    try:
        for index, value in enumerate(values):
            if not isinstance(value, EvidenceRef):
                raise ContextRejected("evidence must be an EvidenceRef", path=f"evidence[{index}]")
            payload = deepcopy(value.model_dump(mode="python"))
            payload["metadata"] = _validate_json(
                payload["metadata"], f"evidence[{index}].metadata"
            )
            payload["metadata"] = _deep_freeze(payload["metadata"])
            copied = AuthorizedEvidenceRef.model_validate(payload)
            if copied.id in identifiers:
                raise ContextRejected("duplicate evidence id", path=f"evidence[{index}].id")
            identifiers.add(copied.id)
            result.append(copied)
    except TypeError as exc:
        raise ContextRejected("invalid evidence collection", path="evidence") from exc
    return tuple(result)


def _validate_json(value: Any, path: str) -> Any:
    return strict_json_snapshot(
        value, path=path, reject_protected=True, allow_tuples=False
    )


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
    __ior__ = _blocked


def _deep_thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _deep_thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_deep_thaw(item) for item in value]
    return value


def strict_json_snapshot(
    value: Any,
    *,
    path: str = "$",
    reject_protected: bool = False,
    allow_tuples: bool = True,
) -> Any:
    """Return a bounded strict-JSON copy or raise a non-sensitive typed failure."""

    try:
        snapshot = _strict_json_value(
            value,
            path=path,
            depth=0,
            active=set(),
            nodes=[0],
            reject_protected=reject_protected,
            allow_tuples=allow_tuples,
        )
        encoded = json.dumps(
            snapshot,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(encoded) > MAX_CONTEXT_BYTES:
            raise ContextRejected("JSON value exceeds byte limit", path=path)
        return snapshot
    except ContextRejected:
        raise
    except Exception:
        raise ContextRejected("value is not strict JSON", path=path) from None


def _strict_json_value(
    value: Any,
    *,
    path: str,
    depth: int,
    active: set[int],
    nodes: list[int],
    reject_protected: bool,
    allow_tuples: bool,
) -> Any:
    nodes[0] += 1
    if depth > MAX_JSON_DEPTH or nodes[0] > MAX_JSON_NODES:
        raise ContextRejected("JSON value exceeds complexity limit", path=path)

    if isinstance(value, Mapping):
        identity = id(value)
        if identity in active:
            raise ContextRejected("cyclic JSON value is not allowed", path=path)
        active.add(identity)
        try:
            copied: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ContextRejected("JSON object keys must be strings", path=path)
                if len(key.encode("utf-8")) > MAX_JSON_STRING_BYTES:
                    raise ContextRejected("JSON string exceeds size limit", path=path)
                item_path = f"{path}.{key}" if path else key
                if reject_protected and _is_protected_key(key):
                    raise ProtectedFieldRejected(
                        "protected field is not allowed", path=item_path
                    )
                copied[key] = _strict_json_value(
                    item,
                    path=item_path,
                    depth=depth + 1,
                    active=active,
                    nodes=nodes,
                    reject_protected=reject_protected,
                    allow_tuples=allow_tuples,
                )
            return copied
        finally:
            active.remove(identity)

    if isinstance(value, tuple) and not allow_tuples:
        raise ContextRejected("value is not strict JSON", path=path)
    if isinstance(value, (list, tuple)):
        identity = id(value)
        if identity in active:
            raise ContextRejected("cyclic JSON value is not allowed", path=path)
        active.add(identity)
        try:
            return [
                _strict_json_value(
                    item,
                    path=f"{path}[{index}]",
                    depth=depth + 1,
                    active=active,
                    nodes=nodes,
                    reject_protected=reject_protected,
                    allow_tuples=allow_tuples,
                )
                for index, item in enumerate(value)
            ]
        finally:
            active.remove(identity)

    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if len(value.encode("utf-8")) > MAX_JSON_STRING_BYTES:
            raise ContextRejected("JSON string exceeds size limit", path=path)
        return value
    if isinstance(value, int):
        if value.bit_length() > MAX_JSON_INTEGER_BITS:
            raise ContextRejected("JSON integer exceeds size limit", path=path)
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ContextRejected("value is not strict JSON", path=path)


def _authorization_payload(context: AuthorizedContextEnvelope) -> dict[str, Any]:
    payload = {
        "case_id": context.case_id,
        "state": context.state.value,
        "customer_message": context.customer_message,
        "allowed_decisions": [item.value for item in context.allowed_decisions],
        "allowed_tools": list(context.allowed_tools),
        "known_fields": context.known_fields,
        "evidence": [
            {
                "id": item.id,
                "source": item.source,
                "summary": item.summary,
                "metadata": item.metadata,
            }
            for item in context.evidence
        ],
    }
    return strict_json_snapshot(payload, reject_protected=True)


def _canonical_context_bytes(context: AuthorizedContextEnvelope) -> bytes:
    try:
        payload = _authorization_payload(context)
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except ContextRejected:
        raise
    except Exception:
        raise ContextRejected("authorized context serialization failed") from None
    if len(encoded) > MAX_CONTEXT_BYTES:
        raise ContextRejected("authorized context exceeds byte limit")
    return encoded


def _issue_authorization(context: AuthorizedContextEnvelope) -> None:
    encoded = _canonical_context_bytes(context)
    context._authorization_seal = hmac.new(
        _AUTHORITY_SECRET, encoded, hashlib.sha256
    ).hexdigest()


def assert_authorized_context(context: Any) -> None:
    """Validate an assembler-issued context without granting new authority."""

    if type(context) is not AuthorizedContextEnvelope:
        raise ContextRejected("model context is not authorized")
    encoded = _canonical_context_bytes(context)
    expected = hmac.new(_AUTHORITY_SECRET, encoded, hashlib.sha256).hexdigest()
    if not context._authorization_seal or not hmac.compare_digest(
        context._authorization_seal, expected
    ):
        raise ContextRejected("authorized context was modified")


def serialize_authorized_context(context: Any) -> str:
    """Serialize only a valid assembler-issued bounded context."""

    assert_authorized_context(context)
    return _canonical_context_bytes(context).decode("utf-8")
