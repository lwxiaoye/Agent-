"""Fail-closed validation for model-selected Skill routes."""

from __future__ import annotations

import json
import warnings
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from itertools import islice
from typing import cast

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from referencing import Registry
from .contracts import JsonValue, RouteDecision, SkillManifest


_MAX_CANDIDATES = 1_000
_MAX_ARGUMENT_BYTES = 64 * 1_024
_MAX_SCHEMA_BYTES = 256 * 1_024
_NO_REMOTE_REGISTRY = Registry()


class RoutingAction(str, Enum):
    """Closed outcomes that the caller may act on."""

    INVOKE = "invoke"
    ASK_USER = "ask_user"
    DO_NOT_INVOKE = "do_not_invoke"


@dataclass(frozen=True, slots=True)
class RoutingResult:
    """A public, immutable routing result without manifest internals."""

    action: RoutingAction
    reason: str
    skill_id: str | None = None
    version: str | None = None
    _arguments_json: str | None = field(default=None, repr=False)

    @property
    def public_reason(self) -> str:
        """Explicit alias for callers presenting the reason to a user."""
        return self.reason

    @property
    def arguments(self) -> dict[str, JsonValue] | None:
        """Return a defensive copy of validated invocation arguments."""
        if self._arguments_json is None:
            return None
        return cast(dict[str, JsonValue], json.loads(self._arguments_json))


class SkillRouter:
    """Validate a model decision only against the supplied callable registry view."""

    def validate(
        self,
        decision: RouteDecision,
        *,
        candidates: Iterable[SkillManifest],
    ) -> RoutingResult:
        """Return a deterministic, fail-closed action for ``decision``."""
        checked_decision = self._checked_decision(decision)
        checked_candidates = self._checked_candidates(candidates)
        if checked_decision is None or checked_candidates is None:
            return self._unsafe_result()

        matches = [
            candidate
            for candidate in checked_candidates
            if candidate.skill_id == checked_decision.skill_id
            and candidate.version == checked_decision.version
        ]
        if len(matches) != 1:
            return RoutingResult(
                action=RoutingAction.DO_NOT_INVOKE,
                reason="No approved Skill matched this request.",
            )

        candidate = matches[0]
        if checked_decision.confidence < candidate.routing.threshold:
            if candidate.routing.on_ambiguity == "ask_user":
                return RoutingResult(
                    action=RoutingAction.ASK_USER,
                    reason="Please clarify your request before I use a Skill.",
                )
            return self._unsafe_result()

        if not self._arguments_are_valid(candidate, checked_decision):
            return RoutingResult(
                action=RoutingAction.DO_NOT_INVOKE,
                reason="The Skill input did not pass safety validation.",
            )

        return RoutingResult(
            action=RoutingAction.INVOKE,
            reason="Skill invocation approved.",
            skill_id=candidate.skill_id,
            version=candidate.version,
            _arguments_json=checked_decision.arguments_json,
        )

    @staticmethod
    def _checked_decision(decision: object) -> RouteDecision | None:
        if not isinstance(decision, RouteDecision):
            return None
        try:
            checked = RouteDecision.model_validate(
                decision.model_dump(mode="python", by_alias=True)
            )
        except Exception:
            return None
        if len(checked.arguments_json.encode("utf-8")) > _MAX_ARGUMENT_BYTES:
            return None
        return checked

    @staticmethod
    def _checked_candidates(
        candidates: Iterable[SkillManifest],
    ) -> tuple[SkillManifest, ...] | None:
        try:
            materialized = list(islice(iter(candidates), _MAX_CANDIDATES + 1))
        except Exception:
            return None
        if len(materialized) > _MAX_CANDIDATES:
            return None

        checked: list[SkillManifest] = []
        try:
            for candidate in materialized:
                if not isinstance(candidate, SkillManifest):
                    return None
                validated = SkillManifest.model_validate(
                    candidate.model_dump(mode="python", by_alias=True)
                )
                if (
                    len(validated.input_schema_json.encode("utf-8"))
                    > _MAX_SCHEMA_BYTES
                ):
                    return None
                checked.append(validated)
        except Exception:
            return None

        identities = Counter((item.skill_id, item.version) for item in checked)
        skill_ids = Counter(item.skill_id for item in checked)
        if any(count != 1 for count in identities.values()) or any(
            count != 1 for count in skill_ids.values()
        ):
            return None
        return tuple(checked)

    @staticmethod
    def _arguments_are_valid(
        candidate: SkillManifest, decision: RouteDecision
    ) -> bool:
        schema = candidate.input_schema
        validator_class: type[Validator]
        try:
            if "$schema" in schema:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", DeprecationWarning)
                    selected = validator_for(schema, default=None)
                if selected is None:
                    return False
                validator_class = cast(type[Validator], selected)
            else:
                validator_class = cast(type[Validator], Draft202012Validator)
            validator_class.check_schema(schema)
            validator = validator_class(
                schema,
                format_checker=FormatChecker(),
                registry=_NO_REMOTE_REGISTRY,
            )
            return next(validator.iter_errors(decision.arguments), None) is None
        except Exception:
            # Invalid schemas, unresolvable references, and validation failures are
            # all control-plane faults. None may authorize an invocation.
            return False

    @staticmethod
    def _unsafe_result() -> RoutingResult:
        return RoutingResult(
            action=RoutingAction.DO_NOT_INVOKE,
            reason="The requested Skill could not be used safely.",
        )


__all__ = ["RoutingAction", "RoutingResult", "SkillRouter"]
