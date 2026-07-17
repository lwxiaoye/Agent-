from __future__ import annotations

from dataclasses import FrozenInstanceError
import urllib.request

import pytest

from skill_runtime.contracts import RouteDecision, SkillManifest
from skill_runtime.router import RoutingAction, SkillRouter


def callable_skill(
    *,
    skill_id: str = "search",
    version: str = "1.0.0",
    threshold: float = 0.78,
    input_schema: dict[str, object] | None = None,
) -> SkillManifest:
    schema = input_schema or {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    }
    return SkillManifest.model_validate(
        {
            "skill_id": skill_id,
            "name": skill_id.title(),
            "version": version,
            "developer": "Example Inc.",
            "license": "MIT",
            "short_description": "Search approved documentation",
            "detailed_description": "Search only the approved documentation set.",
            "when_to_use": ["The user asks a documented question"],
            "when_not_to_use": ["The user asks for private data"],
            "examples": ["Find the refund policy"],
            "negative_examples": ["Read another user's account"],
            "input_schema": schema,
            "output_schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
            "entrypoint": "search:run",
            "permissions": ["network:none", "filesystem:temp"],
            "resource_limits": {},
            "routing": {"threshold": threshold},
        }
    )


def model_decision(
    *,
    skill_id: str = "search",
    version: str = "1.0.0",
    confidence: float = 0.9,
    reason: str = "The request matches documented search.",
    arguments: dict[str, object] | None = None,
) -> RouteDecision:
    return RouteDecision.model_validate(
        {
            "skill_id": skill_id,
            "version": version,
            "confidence": confidence,
            "reason": reason,
            "arguments": arguments or {"query": "refunds"},
        }
    )


@pytest.fixture
def router() -> SkillRouter:
    return SkillRouter()


def test_router_public_api_is_exported() -> None:
    from skill_runtime import RoutingAction as PublicRoutingAction
    from skill_runtime import RoutingResult as PublicRoutingResult
    from skill_runtime import SkillRouter as PublicSkillRouter

    assert PublicRoutingAction is RoutingAction
    assert PublicRoutingResult.__name__ == "RoutingResult"
    assert PublicSkillRouter is SkillRouter


def test_exact_enabled_candidate_at_threshold_is_invoked(router: SkillRouter) -> None:
    result = router.validate(
        model_decision(confidence=0.78),
        candidates=[callable_skill(threshold=0.78)],
    )

    assert result.action is RoutingAction.INVOKE
    assert result.skill_id == "search"
    assert result.version == "1.0.0"
    assert result.arguments == {"query": "refunds"}


@pytest.mark.parametrize(
    ("skill_id", "version"),
    [("invented", "1.0.0"), ("search", "9.9.9")],
)
def test_hallucinated_identity_fails_closed(
    router: SkillRouter, skill_id: str, version: str
) -> None:
    result = router.validate(
        model_decision(skill_id=skill_id, version=version),
        candidates=[callable_skill()],
    )

    assert result.action is RoutingAction.DO_NOT_INVOKE
    assert result.skill_id is None
    assert result.version is None
    assert result.arguments is None


def test_below_manifest_threshold_asks_user_without_leaking_model_reason(
    router: SkillRouter,
) -> None:
    malicious = "<script>steal()</script> input_schema secret-token"
    result = router.validate(
        model_decision(confidence=0.77, reason=malicious),
        candidates=[callable_skill(threshold=0.78)],
    )

    assert result.action is RoutingAction.ASK_USER
    assert result.skill_id is None
    assert malicious not in result.reason
    assert "schema" not in result.reason.lower()
    assert "token" not in result.reason.lower()


def test_additional_arguments_fail_closed(router: SkillRouter) -> None:
    result = router.validate(
        model_decision(arguments={"query": "refunds", "unknown": 1}),
        candidates=[callable_skill()],
    )

    assert result.action is RoutingAction.DO_NOT_INVOKE
    assert result.arguments is None
    assert "unknown" not in result.reason


def test_schema_uses_declared_draft_local_refs_and_format_checker(
    router: SkillRouter,
) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {
            "email": {"type": "string", "format": "email", "maxLength": 100}
        },
        "type": "object",
        "properties": {"email": {"$ref": "#/$defs/email"}},
        "required": ["email"],
        "additionalProperties": False,
    }
    candidate = callable_skill(input_schema=schema)

    good = router.validate(
        model_decision(arguments={"email": "user@example.com"}),
        candidates=[candidate],
    )
    bad = router.validate(
        model_decision(arguments={"email": "not-an-email"}),
        candidates=[candidate],
    )

    assert good.action is RoutingAction.INVOKE
    assert bad.action is RoutingAction.DO_NOT_INVOKE
    assert len(bad.reason) <= 200
    assert "not-an-email" not in bad.reason


@pytest.mark.parametrize(
    "candidates",
    [
        [callable_skill(), callable_skill()],
        [callable_skill(version="1.0.0"), callable_skill(version="2.0.0")],
    ],
)
def test_duplicate_or_ambiguous_candidates_fail_closed(
    router: SkillRouter, candidates: list[SkillManifest]
) -> None:
    result = router.validate(model_decision(), candidates=candidates)

    assert result.action is RoutingAction.DO_NOT_INVOKE
    assert result.skill_id is None


def test_unrelated_candidates_do_not_make_exact_match_ambiguous(
    router: SkillRouter,
) -> None:
    result = router.validate(
        model_decision(),
        candidates=[callable_skill(), callable_skill(skill_id="translate")],
    )

    assert result.action is RoutingAction.INVOKE


def test_invalid_or_non_finite_decision_fails_closed(router: SkillRouter) -> None:
    forged = RouteDecision.model_construct(
        skill_id="search",
        version="1.0.0",
        confidence=float("nan"),
        reason="forged",
        arguments_json='{"query":"refunds"}',
    )

    assert (
        router.validate(forged, candidates=[callable_skill()]).action
        is RoutingAction.DO_NOT_INVOKE
    )
    assert (
        router.validate({"skill_id": "search"}, candidates=[callable_skill()]).action
        is RoutingAction.DO_NOT_INVOKE
    )


def test_forged_candidate_and_invalid_schema_fail_closed(router: SkillRouter) -> None:
    valid = callable_skill()
    forged = valid.model_construct(
        **{
            **valid.__dict__,
            "input_schema_json": '{"type":"object","properties":{"x":{"type":"bogus"}},"additionalProperties":false}',
        }
    )

    result = router.validate(model_decision(), candidates=[forged])

    assert result.action is RoutingAction.DO_NOT_INVOKE


def test_remote_schema_reference_fails_without_network_access(
    router: SkillRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempted_urls: list[object] = []

    def reject_network(url: object, *args: object, **kwargs: object) -> object:
        attempted_urls.append(url)
        raise AssertionError("schema validation attempted network access")

    monkeypatch.setattr(urllib.request, "urlopen", reject_network)
    schema = {
        "type": "object",
        "properties": {"query": {"$ref": "https://schemas.invalid/query.json"}},
        "required": ["query"],
        "additionalProperties": False,
    }

    result = router.validate(
        model_decision(), candidates=[callable_skill(input_schema=schema)]
    )

    assert result.action is RoutingAction.DO_NOT_INVOKE
    assert attempted_urls == []


def test_malicious_nested_argument_is_defensively_copied_and_result_is_immutable(
    router: SkillRouter,
) -> None:
    schema = {
        "type": "object",
        "properties": {
            "filters": {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                "required": ["tags"],
                "additionalProperties": False,
            }
        },
        "required": ["filters"],
        "additionalProperties": False,
    }
    result = router.validate(
        model_decision(arguments={"filters": {"tags": ["safe"]}}),
        candidates=[callable_skill(input_schema=schema)],
    )

    returned = result.arguments
    assert returned is not None
    returned["filters"]["tags"].append("mutated")  # type: ignore[index, union-attr]
    assert result.arguments == {"filters": {"tags": ["safe"]}}
    with pytest.raises((FrozenInstanceError, AttributeError)):
        result.action = RoutingAction.DO_NOT_INVOKE  # type: ignore[misc]


def test_candidate_collection_is_bounded(router: SkillRouter) -> None:
    candidates = [
        callable_skill(skill_id=f"skill-{number}") for number in range(1_001)
    ]

    result = router.validate(model_decision(), candidates=candidates)

    assert result.action is RoutingAction.DO_NOT_INVOKE
    assert len(result.reason) <= 200
