"""Finite state transitions for customer-service cases."""

from __future__ import annotations

from enum import Enum
from types import MappingProxyType
from typing import Mapping


class CaseState(str, Enum):
    """States in the bounded repair-case lifecycle."""

    NEW = "new"
    COLLECTING_CONTEXT = "collecting_context"
    DIAGNOSING = "diagnosing"
    WARRANTY_LOOKUP = "warranty_lookup"
    REPAIR_PROPOSED = "repair_proposed"
    AWAITING_APPROVAL = "awaiting_approval"
    REPAIR_SUBMITTING = "repair_submitting"
    REPAIR_CREATED = "repair_created"
    RESOLVED = "resolved"
    ESCALATED = "escalated"
    FAILED = "failed"


class InvalidTransition(ValueError):
    """Raised when a case attempts an edge absent from the state graph."""


class CaseStateMachine:
    """Validate case-state changes against an explicit adjacency map."""

    _TRANSITIONS: Mapping[CaseState, frozenset[CaseState]] = MappingProxyType({
        CaseState.NEW: frozenset({CaseState.COLLECTING_CONTEXT, CaseState.ESCALATED}),
        CaseState.COLLECTING_CONTEXT: frozenset({CaseState.DIAGNOSING, CaseState.ESCALATED}),
        CaseState.DIAGNOSING: frozenset(
            {CaseState.WARRANTY_LOOKUP, CaseState.ESCALATED}
        ),
        CaseState.WARRANTY_LOOKUP: frozenset({CaseState.REPAIR_PROPOSED, CaseState.ESCALATED}),
        CaseState.REPAIR_PROPOSED: frozenset({CaseState.AWAITING_APPROVAL, CaseState.ESCALATED}),
        CaseState.AWAITING_APPROVAL: frozenset({CaseState.REPAIR_SUBMITTING, CaseState.ESCALATED}),
        CaseState.REPAIR_SUBMITTING: frozenset(
            {CaseState.REPAIR_CREATED, CaseState.FAILED, CaseState.ESCALATED}
        ),
        CaseState.REPAIR_CREATED: frozenset({CaseState.RESOLVED}),
        CaseState.RESOLVED: frozenset(),
        CaseState.ESCALATED: frozenset(),
        CaseState.FAILED: frozenset({CaseState.ESCALATED}),
    })

    def transition(self, current: CaseState, target: CaseState) -> CaseState:
        """Return *target* when the requested transition is allowed."""

        if not isinstance(current, CaseState) or not isinstance(target, CaseState):
            raise InvalidTransition(
                f"case transitions require CaseState values: {current!r} -> {target!r}"
            )
        if target not in self._TRANSITIONS[current]:
            raise InvalidTransition(
                f"invalid case transition: {current.value} -> {target.value}"
            )
        return target
