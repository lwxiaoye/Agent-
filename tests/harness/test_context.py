from collections.abc import Mapping

from pydantic import ValidationError
import pytest

from harness.context import ContextAssembler, ContextRejected
from harness.envelopes import DecisionKind, EvidenceRef
from harness.state_machine import CaseState


def _assemble(**overrides):
    values = {
        "case_id": "case-1",
        "state": "DIAGNOSING",
        "customer_message": "无法充电",
        "allowed_decisions": (DecisionKind.ASK_CLARIFICATION,),
        "allowed_tools": (),
        "authorized_fields": {"device_model": "iPhone 15"},
        "evidence": (),
    }
    values.update(overrides)
    return ContextAssembler().assemble(**values)


def test_context_excludes_credentials_and_full_customer_record():
    context = _assemble()

    dumped = context.model_dump_json()
    assert "api_key" not in dumped
    assert "phone" not in dumped
    assert context.state is CaseState.DIAGNOSING


@pytest.mark.parametrize(
    ("fields", "path"),
    [
        ({"phone": "123"}, "phone"),
        ({"nested": [{"api_key": "secret"}]}, "nested[0].api_key"),
        ({"profile": {"access_token": "secret"}}, "profile.access_token"),
        ({"password_hint": "secret"}, "password_hint"),
    ],
)
def test_context_fails_closed_on_protected_or_secret_fields(fields, path):
    with pytest.raises(ContextRejected) as caught:
        _assemble(authorized_fields=fields)

    assert caught.value.path == path
    assert path in str(caught.value)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize(
    "fields",
    [
        {1: "not-a-string-key"},
        {"bad": ("tuple",)},
        {"bad": {1, 2}},
        {"bad": float("nan")},
        {"bad": object()},
    ],
)
def test_context_requires_strict_json_authorized_fields(fields):
    with pytest.raises(ContextRejected):
        _assemble(authorized_fields=fields)


def test_context_defensively_copies_and_deeply_freezes_authorized_fields():
    source = {"device": {"features": ["usb-c"]}}
    context = _assemble(authorized_fields=source)
    source["device"]["features"].append("tampered")

    assert context.known_fields["device"]["features"] == ("usb-c",)
    assert isinstance(context.known_fields, Mapping)
    with pytest.raises(TypeError):
        context.known_fields["new"] = "blocked"
    assert "tampered" not in context.model_dump_json()


def test_context_freezes_all_authorization_fields_and_evidence():
    evidence = EvidenceRef(
        id="ev-1",
        source="manual",
        metadata={"nested": {"pages": [1]}},
    )
    context = _assemble(
        allowed_tools=("lookup",),
        evidence=(evidence,),
    )

    for field, value in (
        ("allowed_decisions", (DecisionKind.ESCALATE,)),
        ("allowed_tools", ("delete_account",)),
        ("evidence", (EvidenceRef(id="forged", source="user"),)),
    ):
        with pytest.raises(ValidationError):
            setattr(context, field, value)

    with pytest.raises(ValidationError):
        context.evidence[0].id = "forged"
    with pytest.raises(TypeError):
        context.evidence[0].metadata["nested"]["pages"] += (2,)
    with pytest.raises(TypeError):
        context.known_fields |= {"forged": True}
    assert "forged" not in context.known_fields

    assert context.model_dump()["evidence"][0]["metadata"] == {
        "nested": {"pages": [1]}
    }


def test_context_rejects_cyclic_authorized_fields_without_recursing_forever():
    cycle = {}
    cycle["self"] = cycle

    with pytest.raises(ContextRejected):
        _assemble(authorized_fields=cycle)


def test_context_deduplicates_allowed_values_and_copies_evidence():
    evidence = EvidenceRef(id="ev-1", source="manual", metadata={"page": 3})
    context = _assemble(
        allowed_decisions=(
            DecisionKind.ASK_CLARIFICATION,
            DecisionKind.ASK_CLARIFICATION,
        ),
        allowed_tools=("lookup", "lookup"),
        evidence=(evidence,),
    )
    evidence.metadata["page"] = 99

    assert context.allowed_decisions == (DecisionKind.ASK_CLARIFICATION,)
    assert context.allowed_tools == ("lookup",)
    assert context.evidence[0].metadata == {"page": 3}


def test_context_rejects_untyped_or_duplicate_evidence():
    with pytest.raises(ContextRejected):
        _assemble(evidence=({"id": "ev-1", "source": "manual"},))

    evidence = EvidenceRef(id="ev-1", source="manual")
    with pytest.raises(ContextRejected, match="duplicate evidence"):
        _assemble(evidence=(evidence, evidence))


def test_context_rejects_protected_evidence_metadata():
    evidence = EvidenceRef(
        id="ev-1", source="manual", metadata={"auth": {"access_token": "secret"}}
    )

    with pytest.raises(ContextRejected) as caught:
        _assemble(evidence=(evidence,))

    assert caught.value.path == "evidence[0].metadata.auth.access_token"
    assert "secret" not in str(caught.value)


def test_context_rejects_invalid_state_and_unknown_arguments():
    with pytest.raises(ContextRejected):
        _assemble(state="NOT_A_STATE")

    with pytest.raises(TypeError):
        ContextAssembler().assemble(
            case_id="case-1",
            state="DIAGNOSING",
            customer_message="x",
            allowed_decisions=(),
            allowed_tools=(),
            authorized_fields={},
            evidence=(),
            full_customer_record={"phone": "123"},
        )
