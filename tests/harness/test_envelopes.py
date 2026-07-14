import json

from pydantic import ValidationError
import pytest

from harness.envelopes import (
    ContextEnvelope,
    DecisionEnvelope,
    DecisionKind,
    EvidenceRef,
    PROTECTED_ARGUMENTS,
    TurnResult,
)
from harness.state_machine import CaseState


def test_tool_proposal_accepts_one_allowed_candidate():
    decision = DecisionEnvelope.model_validate(
        {
            "decision": "propose_tool",
            "tool_name": "get_warranty_status",
            "arguments": {"serial_number": "SN-1001"},
            "evidence_ids": ["device-1001"],
            "confidence": 0.91,
            "user_message": "正在查询设备保修状态。",
        }
    )

    assert decision.decision is DecisionKind.PROPOSE_TOOL
    assert decision.tool_name == "get_warranty_status"


@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "customer_id",
        "phone",
        "email",
        "permissions",
        "credential",
        "api_key",
        "idempotency_key",
    ],
)
def test_model_cannot_supply_protected_arguments(field):
    with pytest.raises(ValidationError, match="protected argument"):
        DecisionEnvelope.model_validate(
            {
                "decision": "propose_tool",
                "tool_name": "create_repair_ticket",
                "arguments": {field: "forged"},
                "evidence_ids": ["warranty-1"],
                "confidence": 0.9,
                "user_message": "准备创建维修工单。",
            }
        )


def test_protected_argument_contract_is_complete():
    assert PROTECTED_ARGUMENTS == {
        "tenant_id",
        "customer_id",
        "phone",
        "email",
        "permissions",
        "credential",
        "api_key",
        "idempotency_key",
    }


@pytest.mark.parametrize(
    "decision",
    [
        DecisionKind.PROPOSE_TOOL,
        DecisionKind.ANSWER_WITH_EVIDENCE,
    ],
)
def test_evidence_backed_decisions_require_evidence_ids(decision):
    payload = {
        "decision": decision,
        "arguments": {},
        "evidence_ids": [],
        "confidence": 0.8,
        "user_message": "处理中。",
    }
    if decision is DecisionKind.PROPOSE_TOOL:
        payload["tool_name"] = "get_warranty_status"

    with pytest.raises(ValidationError, match="evidence_ids"):
        DecisionEnvelope.model_validate(payload)


def test_tool_proposal_requires_tool_name():
    with pytest.raises(ValidationError, match="tool_name"):
        DecisionEnvelope.model_validate(
            {
                "decision": "propose_tool",
                "arguments": {},
                "evidence_ids": ["device-1001"],
                "confidence": 0.8,
                "user_message": "处理中。",
            }
        )


@pytest.mark.parametrize(
    "decision",
    [
        DecisionKind.ASK_CLARIFICATION,
        DecisionKind.ANSWER_WITH_EVIDENCE,
        DecisionKind.ESCALATE,
    ],
)
def test_non_tool_decisions_reject_tool_name(decision):
    with pytest.raises(ValidationError, match="tool_name"):
        DecisionEnvelope.model_validate(
            {
                "decision": decision,
                "tool_name": "get_warranty_status",
                "arguments": {},
                "evidence_ids": ["device-1001"],
                "confidence": 0.8,
                "user_message": "处理中。",
            }
        )


@pytest.mark.parametrize("confidence", [-0.01, 1.01])
def test_confidence_must_be_between_zero_and_one(confidence):
    with pytest.raises(ValidationError):
        DecisionEnvelope.model_validate(
            {
                "decision": "ask_clarification",
                "arguments": {},
                "evidence_ids": [],
                "confidence": confidence,
                "user_message": "请补充序列号。",
            }
        )


@pytest.mark.parametrize("user_message", ["", "x" * 2001])
def test_user_message_length_is_bounded(user_message):
    with pytest.raises(ValidationError):
        DecisionEnvelope.model_validate(
            {
                "decision": "ask_clarification",
                "arguments": {},
                "evidence_ids": [],
                "confidence": 0.5,
                "user_message": user_message,
            }
        )


def test_context_and_turn_result_expose_the_contract_fields():
    evidence = EvidenceRef(id="device-1001", source="device_registry")
    context = ContextEnvelope(
        case_id="case-1",
        state="diagnosing",
        customer_message="设备无法开机。",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=("get_warranty_status",),
        known_fields={"serial_number": "SN-1001"},
        evidence=(evidence,),
    )
    result = TurnResult(
        case_id="case-1",
        state="diagnosing",
        message="请确认电源指示灯状态。",
    )

    assert context.evidence == (evidence,)
    assert result.approval_id is None
    assert result.citations == []


def test_mutable_defaults_are_not_shared():
    first = TurnResult(case_id="case-1", state="new", message="first")
    second = TurnResult(case_id="case-2", state="new", message="second")

    first.citations.append("evidence-1")

    assert second.citations == []


def test_decision_arguments_are_deeply_immutable_after_validation():
    decision = DecisionEnvelope.model_validate(
        {
            "decision": "propose_tool",
            "tool_name": "create_repair_ticket",
            "arguments": {"details": {"symptoms": ["no_power"]}},
            "evidence_ids": ["warranty-1"],
            "confidence": 0.9,
            "user_message": "准备创建维修工单。",
        }
    )

    with pytest.raises(TypeError):
        decision.arguments["tenant_id"] = "forged"
    with pytest.raises(TypeError):
        decision.arguments["details"]["tenant_id"] = "forged"
    with pytest.raises(AttributeError):
        decision.arguments["details"]["symptoms"].append("forged")
    with pytest.raises(ValidationError):
        decision.arguments = {"tenant_id": "forged"}


def test_decision_evidence_ids_are_immutable_after_validation():
    decision = DecisionEnvelope.model_validate(
        {
            "decision": "answer_with_evidence",
            "arguments": {},
            "evidence_ids": ["article-1"],
            "confidence": 0.9,
            "user_message": "请参考诊断说明。",
        }
    )

    with pytest.raises(AttributeError):
        decision.evidence_ids.append("forged")
    with pytest.raises(ValidationError):
        decision.evidence_ids = ("forged",)


def test_immutable_decision_containers_dump_as_json_collections_without_warnings():
    decision = DecisionEnvelope.model_validate(
        {
            "decision": "propose_tool",
            "tool_name": "create_repair_ticket",
            "arguments": {"details": {"symptoms": ["no_power"]}},
            "evidence_ids": ["warranty-1"],
            "confidence": 0.9,
            "user_message": "准备创建维修工单。",
        }
    )

    dumped = decision.model_dump()
    json_dumped = json.loads(decision.model_dump_json())

    assert dumped["arguments"] == {
        "details": {"symptoms": ["no_power"]},
    }
    assert dumped["evidence_ids"] == ["warranty-1"]
    assert json_dumped["arguments"] == dumped["arguments"]
    assert json_dumped["evidence_ids"] == dumped["evidence_ids"]


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (
            EvidenceRef,
            {"id": "device-1", "source": "registry", "unexpected": True},
        ),
        (
            ContextEnvelope,
            {
                "case_id": "case-1",
                "state": "new",
                "customer_message": "设备无法开机。",
                "allowed_decisions": ["ask_clarification"],
                "allowed_tools": [],
                "unexpected": True,
            },
        ),
        (
            DecisionEnvelope,
            {
                "decision": "ask_clarification",
                "confidence": 0.5,
                "user_message": "请补充序列号。",
                "unexpected": True,
            },
        ),
        (
            TurnResult,
            {
                "case_id": "case-1",
                "state": "new",
                "message": "请补充序列号。",
                "unexpected": True,
            },
        ),
    ],
)
def test_envelopes_reject_unknown_fields(model, payload):
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        model.model_validate(payload)


def test_state_fields_parse_valid_case_state_strings():
    context = ContextEnvelope.model_validate(
        {
            "case_id": "case-1",
            "state": "diagnosing",
            "customer_message": "设备无法开机。",
            "allowed_decisions": ["ask_clarification"],
            "allowed_tools": [],
        }
    )
    result = TurnResult.model_validate(
        {
            "case_id": "case-1",
            "state": "resolved",
            "message": "问题已解决。",
        }
    )

    assert context.state is CaseState.DIAGNOSING
    assert result.state is CaseState.RESOLVED


@pytest.mark.parametrize("model", [ContextEnvelope, TurnResult])
def test_state_fields_reject_unknown_states(model):
    payload = {
        "case_id": "case-1",
        "state": "invented_state",
        "message": "状态未知。",
    }
    if model is ContextEnvelope:
        payload = {
            "case_id": "case-1",
            "state": "invented_state",
            "customer_message": "设备无法开机。",
            "allowed_decisions": ["ask_clarification"],
            "allowed_tools": [],
        }

    with pytest.raises(ValidationError):
        model.model_validate(payload)


@pytest.mark.parametrize(
    ("arguments", "path"),
    [
        ({"payload": {"tenant_id": "forged"}}, "payload.tenant_id"),
        ({"payload": [{"tenant_id": "forged"}]}, r"payload\[0\].tenant_id"),
        ({"payload": ({"tenant_id": "forged"},)}, r"payload\[0\].tenant_id"),
    ],
)
def test_nested_protected_arguments_are_rejected_with_a_path(arguments, path):
    with pytest.raises(ValidationError, match=path):
        DecisionEnvelope.model_validate(
            {
                "decision": "propose_tool",
                "tool_name": "create_repair_ticket",
                "arguments": arguments,
                "evidence_ids": ["warranty-1"],
                "confidence": 0.9,
                "user_message": "准备创建维修工单。",
            }
        )


def _repair_decision() -> DecisionEnvelope:
    return DecisionEnvelope.model_validate(
        {
            "decision": "propose_tool",
            "tool_name": "create_repair_ticket",
            "arguments": {"details": {"symptoms": ["no_power"]}},
            "evidence_ids": ["warranty-1"],
            "confidence": 0.9,
            "user_message": "准备创建维修工单。",
        }
    )


def test_decision_copy_revalidates_protected_argument_updates():
    with pytest.raises(ValidationError, match="protected argument"):
        _repair_decision().model_copy(
            update={"arguments": {"payload": {"tenant_id": "forged"}}}
        )


@pytest.mark.parametrize(
    "update",
    [
        {"decision": "ask_clarification"},
        {"evidence_ids": []},
        {"unexpected": True},
    ],
)
def test_decision_copy_revalidates_cross_field_and_extra_updates(update):
    with pytest.raises(ValidationError):
        _repair_decision().model_copy(update=update)


@pytest.mark.parametrize("deep", [False, True])
def test_decision_copy_is_supported_and_remains_deeply_immutable(deep):
    copied = _repair_decision().model_copy(deep=deep)

    with pytest.raises(TypeError):
        copied.arguments["details"]["tenant_id"] = "forged"
    with pytest.raises(AttributeError):
        copied.arguments["details"]["symptoms"].append("forged")
    with pytest.raises(AttributeError):
        copied.evidence_ids.append("forged")
    assert copied.model_dump() == _repair_decision().model_dump()


def test_decision_copy_with_valid_update_freezes_new_containers():
    copied = _repair_decision().model_copy(
        update={"arguments": {"details": {"symptoms": ["screen_flicker"]}}}
    )

    with pytest.raises(AttributeError):
        copied.arguments["details"]["symptoms"].append("forged")
    assert copied.model_dump()["arguments"] == {
        "details": {"symptoms": ["screen_flicker"]}
    }


@pytest.mark.parametrize(
    ("envelope", "update"),
    [
        (
            ContextEnvelope.model_validate(
                {
                    "case_id": "case-1",
                    "state": "new",
                    "customer_message": "设备无法开机。",
                    "allowed_decisions": ["ask_clarification"],
                    "allowed_tools": [],
                }
            ),
            {"state": "invented_state"},
        ),
        (
            TurnResult.model_validate(
                {
                    "case_id": "case-1",
                    "state": "new",
                    "message": "正在处理。",
                }
            ),
            {"unexpected": True},
        ),
    ],
)
def test_external_envelope_copy_cannot_bypass_validation(envelope, update):
    with pytest.raises(ValidationError):
        envelope.model_copy(update=update)
