"""Validated model adapter contract and deterministic test implementation."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from copy import deepcopy
from threading import Lock
from typing import Protocol, runtime_checkable

from pydantic import ValidationError

from harness.context import (
    AuthorizedContextEnvelope,
    ContextRejected,
    assert_authorized_context,
)
from harness.envelopes import DecisionEnvelope


class ModelError(RuntimeError):
    """Base class for failures at the model boundary."""


class ModelUnavailable(ModelError):
    """Raised when no model result can be obtained."""


class ModelOutputInvalid(ModelError):
    """Raised when model output is not a valid decision envelope."""

    def __init__(self, message: str, *, repair_summary: str = "invalid_output") -> None:
        self.repair_summary = repair_summary
        super().__init__(message)


@runtime_checkable
class ModelAdapter(Protocol):
    """Return one validated decision for a bounded context."""

    def decide(self, context: AuthorizedContextEnvelope) -> DecisionEnvelope:
        """Produce a validated decision without executing any tools."""


ScriptedDecision = dict[str, object] | str | DecisionEnvelope


class FakeModelAdapter:
    """Thread-safe finite queue of scripted, validated model decisions."""

    def __init__(self, scripted: Iterable[ScriptedDecision]) -> None:
        self._scripted = deque(_copy_script(item) for item in scripted)
        self._lock = Lock()

    def decide(self, context: AuthorizedContextEnvelope) -> DecisionEnvelope:
        try:
            assert_authorized_context(context)
        except ContextRejected:
            raise ModelOutputInvalid("model context is not authorized") from None
        with self._lock:
            if not self._scripted:
                raise ModelUnavailable("scripted model output is exhausted")
            raw = self._scripted.popleft()

        try:
            if isinstance(raw, str):
                return DecisionEnvelope.model_validate_json(raw)
            if isinstance(raw, DecisionEnvelope):
                return DecisionEnvelope.model_validate(
                    raw.model_dump(mode="python", round_trip=True)
                )
            return DecisionEnvelope.model_validate(raw)
        except (ValidationError, ValueError, TypeError) as exc:
            raise ModelOutputInvalid("scripted model output is invalid") from exc


def _copy_script(value: ScriptedDecision) -> ScriptedDecision:
    if isinstance(value, DecisionEnvelope):
        return deepcopy(value.model_dump(mode="python", round_trip=True))
    return deepcopy(value)
