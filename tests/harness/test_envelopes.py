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
