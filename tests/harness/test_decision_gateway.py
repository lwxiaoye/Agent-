from dataclasses import FrozenInstanceError

import pytest

from harness.decision_gateway import DecisionGateway, DecisionRejected
from harness.envelopes import ContextEnvelope, DecisionEnvelope, DecisionKind, EvidenceRef
from harness.context import AuthorizedContextEnvelope, ContextAssembler


def _context(**overrides):
    values = {
        "case_id": "case-1",
        "state": "diagnosing",
        "customer_message": "无法充电",
        "allowed_decisions": (
            DecisionKind.ASK_CLARIFICATION,
            DecisionKind.PROPOSE_TOOL,
        ),
        "allowed_tools": ("lookup_warranty",),
        "authorized_fields": {},
        "evidence": (EvidenceRef(id="ev-1", source="manual"),),
    }
    values.update(overrides)
    return ContextAssembler().assemble(**values)


def _decision(**overrides):
    values = {
        "decision": "ask_clarification",
        "arguments": {},
        "evidence_ids": [],
        "confidence": 0.9,
        "user_message": "请提供序列号。",
    }
    values.update(overrides)
    return DecisionEnvelope.model_validate(values)


_DEFAULT = object()


def _assert_code(code, *, context=_DEFAULT, decision=_DEFAULT, remaining=1):
    with pytest.raises(DecisionRejected) as caught:
        DecisionGateway().accept(
            _context() if context is _DEFAULT else context,
            _decision() if decision is _DEFAULT else decision,
            remaining_tool_calls=remaining,
        )
    assert caught.value.code == code
    return caught.value


def test_gateway_accepts_decision_and_reports_required_tool_cost_only():
    accepted = DecisionGateway().accept(
        _context(), _decision(), remaining_tool_calls=0
    )

    assert accepted.decision.decision is DecisionKind.ASK_CLARIFICATION
    assert accepted.required_tool_calls == 0
    assert not hasattr(accepted, "remaining_tool_calls")
    with pytest.raises(FrozenInstanceError):
        accepted.required_tool_calls = 9


def test_gateway_accepts_allowed_tool_and_declares_one_required_budget_unit():
    decision = _decision(
        decision="propose_tool",
        tool_name="lookup_warranty",
        evidence_ids=["ev-1"],
    )

    accepted = DecisionGateway().accept(
        _context(), decision, remaining_tool_calls=2
    )

    assert accepted.required_tool_calls == 1
    assert not hasattr(accepted, "remaining_tool_calls")


def test_gateway_rejects_state_forbidden_decision():
    _assert_code(
        "state_forbidden",
        context=_context(allowed_decisions=(DecisionKind.ESCALATE,)),
    )


def test_gateway_rejects_forbidden_tool():
    decision = _decision(
        decision="propose_tool",
        tool_name="delete_account",
        evidence_ids=["ev-1"],
    )
    _assert_code("tool_forbidden", decision=decision)


def test_gateway_rejects_unknown_evidence():
    decision = _decision(
        decision="propose_tool",
        tool_name="lookup_warranty",
        evidence_ids=["ev-secret-999"],
    )
    error = _assert_code("unknown_evidence", decision=decision)
    assert "ev-secret-999" not in str(error)


def test_gateway_rejects_tool_when_budget_exhausted_only():
    decision = _decision(
        decision="propose_tool",
        tool_name="lookup_warranty",
        evidence_ids=["ev-1"],
    )
    _assert_code("budget_exhausted", decision=decision, remaining=0)

    for invalid in (-9, True, {}, 1.5):
        _assert_code("invalid_budget", remaining=invalid)


def test_concurrent_accepts_only_declare_cost_and_do_not_claim_reservation():
    decision = _decision(
        decision="propose_tool",
        tool_name="lookup_warranty",
        evidence_ids=["ev-1"],
    )

    first = DecisionGateway().accept(_context(), decision, remaining_tool_calls=1)
    second = DecisionGateway().accept(_context(), decision, remaining_tool_calls=1)

    assert first.required_tool_calls == second.required_tool_calls == 1
    assert not hasattr(first, "authorization_token")
    assert not hasattr(first, "remaining_tool_calls")


def test_gateway_rejects_low_confidence_and_validates_threshold():
    _assert_code("low_confidence", decision=_decision(confidence=0.69))

    with pytest.raises(ValueError):
        DecisionGateway(minimum_confidence=1.1)


def test_gateway_rejects_protected_arguments_even_when_validation_was_bypassed():
    forged = DecisionEnvelope.model_construct(
        decision=DecisionKind.ASK_CLARIFICATION,
        tool_name=None,
        arguments={"nested": {"password": "do-not-leak"}},
        evidence_ids=(),
        confidence=0.9,
        user_message="x",
    )
    error = _assert_code("protected_argument", decision=forged)
    assert "do-not-leak" not in str(error)


@pytest.mark.parametrize("damaged", [None, object(), {"decision": "bad"}])
def test_gateway_fails_closed_for_invalid_decisions(damaged):
    _assert_code("invalid_decision", decision=damaged)


def test_gateway_fails_closed_for_damaged_context_without_attribute_errors():
    _assert_code("invalid_decision", context=object())


def test_gateway_revalidates_context_constructed_without_pydantic_checks():
    damaged = ContextEnvelope.model_construct(
        case_id="case-1",
        state="not-a-state",
        customer_message="x",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
        known_fields={},
        evidence=(),
    )

    _assert_code("invalid_decision", context=damaged)


def test_gateway_rejects_forged_authorized_context_with_tool_and_evidence():
    forged = AuthorizedContextEnvelope.model_construct(
        case_id="case-1",
        state="diagnosing",
        customer_message="x",
        allowed_decisions=(DecisionKind.PROPOSE_TOOL,),
        allowed_tools=("delete_account",),
        known_fields={},
        evidence=(EvidenceRef(id="forged", source="user"),),
    )
    decision = _decision(
        decision="propose_tool",
        tool_name="delete_account",
        evidence_ids=["forged"],
    )

    _assert_code("invalid_decision", context=forged, decision=decision)


def test_failed_context_mutation_cannot_expand_tool_authority():
    from harness.context import ContextAssembler

    context = ContextAssembler().assemble(
        case_id="case-1",
        state="DIAGNOSING",
        customer_message="x",
        allowed_decisions=(DecisionKind.PROPOSE_TOOL,),
        allowed_tools=("lookup_warranty",),
        authorized_fields={},
        evidence=(EvidenceRef(id="ev-1", source="manual"),),
    )
    with pytest.raises(Exception):
        context.allowed_tools += ("delete_account",)
    decision = _decision(
        decision="propose_tool",
        tool_name="delete_account",
        evidence_ids=["ev-1"],
    )

    _assert_code("tool_forbidden", context=context, decision=decision)


def test_failed_context_mutation_cannot_expand_evidence_authority():
    from harness.context import ContextAssembler

    context = ContextAssembler().assemble(
        case_id="case-1",
        state="DIAGNOSING",
        customer_message="x",
        allowed_decisions=(DecisionKind.PROPOSE_TOOL,),
        allowed_tools=("lookup_warranty",),
        authorized_fields={},
        evidence=(EvidenceRef(id="ev-1", source="manual"),),
    )
    with pytest.raises(Exception):
        context.evidence += (EvidenceRef(id="forged", source="user"),)
    decision = _decision(
        decision="propose_tool",
        tool_name="lookup_warranty",
        evidence_ids=["forged"],
    )

    _assert_code("unknown_evidence", context=context, decision=decision)


@pytest.mark.parametrize("target", ["allowed_tools", "evidence", "metadata"])
def test_gateway_detects_low_level_authority_tampering(target):
    from harness.context import ContextAssembler

    context = ContextAssembler().assemble(
        case_id="case-1",
        state="DIAGNOSING",
        customer_message="x",
        allowed_decisions=(DecisionKind.PROPOSE_TOOL,),
        allowed_tools=("lookup_warranty",),
        authorized_fields={},
        evidence=(EvidenceRef(id="ev-1", source="manual", metadata={"page": 1}),),
    )
    if target == "allowed_tools":
        object.__setattr__(context, "allowed_tools", ("delete_account",))
    elif target == "evidence":
        object.__setattr__(
            context,
            "evidence",
            (EvidenceRef(id="forged", source="user"),),
        )
    else:
        object.__setattr__(context.evidence[0], "metadata", {"forged": True})

    _assert_code("invalid_decision", context=context)


@pytest.mark.parametrize(
    "arguments",
    [
        {"bad": object()},
        {1: "non-string-key"},
        {"bad": float("nan")},
        {"bad": float("inf")},
    ],
)
def test_gateway_rejects_malformed_argument_json(arguments):
    damaged = DecisionEnvelope.model_construct(
        decision=DecisionKind.ASK_CLARIFICATION,
        tool_name=None,
        arguments=arguments,
        evidence_ids=(),
        confidence=0.9,
        user_message="x",
    )

    _assert_code("invalid_decision", decision=damaged)


def test_gateway_rejects_cyclic_and_excessively_deep_arguments():
    cycle = {}
    cycle["self"] = cycle
    cyclic = DecisionEnvelope.model_construct(
        decision=DecisionKind.ASK_CLARIFICATION,
        tool_name=None,
        arguments=cycle,
        evidence_ids=(),
        confidence=0.9,
        user_message="x",
    )
    _assert_code("invalid_decision", decision=cyclic)

    deep = {}
    cursor = deep
    for _ in range(40):
        cursor["next"] = {}
        cursor = cursor["next"]
    bomb = DecisionEnvelope.model_construct(
        decision=DecisionKind.ASK_CLARIFICATION,
        tool_name=None,
        arguments=deep,
        evidence_ids=(),
        confidence=0.9,
        user_message="x",
    )
    _assert_code("invalid_decision", decision=bomb)


def test_gateway_rejects_malformed_context_evidence_and_known_fields():
    cycle = {}
    cycle["self"] = cycle
    for known_fields, evidence in (
        ({"bad": object()}, ()),
        ({"bad": float("nan")}, ()),
        (cycle, ()),
        ({}, (object(),)),
    ):
        damaged = ContextEnvelope.model_construct(
            case_id="case-1",
            state="diagnosing",
            customer_message="x",
            allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
            allowed_tools=(),
            known_fields=known_fields,
            evidence=evidence,
        )
        _assert_code("invalid_decision", context=damaged)


def test_gateway_maps_huge_integer_to_invalid_decision_without_value_leak():
    damaged = DecisionEnvelope.model_construct(
        decision=DecisionKind.ASK_CLARIFICATION,
        tool_name=None,
        arguments={"huge": 10**5000},
        evidence_ids=(),
        confidence=0.9,
        user_message="x",
    )

    error = _assert_code("invalid_decision", decision=damaged)
    assert "9999" not in str(error)


def test_gateway_uses_same_total_json_limit_as_context():
    damaged = DecisionEnvelope.model_construct(
        decision=DecisionKind.ASK_CLARIFICATION,
        tool_name=None,
        arguments={f"field-{index}": "x" * 4000 for index in range(20)},
        evidence_ids=(),
        confidence=0.9,
        user_message="x",
    )

    _assert_code("invalid_decision", decision=damaged)
