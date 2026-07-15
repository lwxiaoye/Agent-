import json
import traceback

import pytest
import requests

from harness.context import ContextAssembler
from harness.envelopes import ContextEnvelope, DecisionEnvelope, DecisionKind
from models.adapter import FakeModelAdapter, ModelOutputInvalid, ModelUnavailable
from models.deepseek_adapter import DeepSeekAdapter


def _decision(**overrides):
    payload = {
        "decision": "ask_clarification",
        "arguments": {},
        "evidence_ids": [],
        "confidence": 0.9,
        "user_message": "请提供设备序列号。",
    }
    payload.update(overrides)
    return payload


def _context():
    return ContextEnvelope(
        case_id="case-1",
        state="collecting_context",
        customer_message="无法充电",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
    )


def test_fake_adapter_returns_scripted_decision():
    adapter = FakeModelAdapter([_decision()])

    assert adapter.decide(_context()).decision is DecisionKind.ASK_CLARIFICATION


def test_fake_adapter_defensively_copies_scripts_and_exhausts():
    scripted = _decision(user_message="original")
    adapter = FakeModelAdapter([scripted])
    scripted["user_message"] = "tampered"

    assert adapter.decide(_context()).user_message == "original"
    with pytest.raises(ModelUnavailable):
        adapter.decide(_context())


def test_fake_adapter_accepts_json_and_envelopes_and_maps_invalid_output():
    envelope = DecisionEnvelope.model_validate(_decision())
    adapter = FakeModelAdapter([json.dumps(_decision()), envelope])

    assert adapter.decide(_context()) == envelope
    assert adapter.decide(_context()) == envelope
    with pytest.raises(ModelOutputInvalid):
        FakeModelAdapter([{"decision": "not-real"}]).decide(_context())


class FakeResponse:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        return None

    def json(self):
        return {"choices": [{"message": {"content": self.content}}]}


class FakeSession:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FalseySession(FakeSession):
    def __bool__(self):
        return False


class BrokenShapeResponse(FakeResponse):
    def json(self):
        return {"choices": [{"message": {}}]}


class Config:
    deepseek_api_key = "top-secret"
    deepseek_base_url = "https://deepseek.invalid/v1"
    deepseek_model = "deepseek-test"
    http_timeout = 17


def test_deepseek_valid_json_succeeds_once_with_bounded_request():
    session = FakeSession(FakeResponse(json.dumps(_decision())))
    adapter = DeepSeekAdapter(settings=Config(), session=session)

    result = adapter.decide(_context())

    assert result.decision is DecisionKind.ASK_CLARIFICATION
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == "https://deepseek.invalid/v1/chat/completions"
    assert kwargs["timeout"] == 17
    assert kwargs["json"]["model"] == "deepseek-test"
    assert kwargs["json"]["response_format"] == {"type": "json_object"}
    assert "tools" not in kwargs["json"]


def test_deepseek_invalid_output_gets_exactly_one_repair_then_succeeds():
    session = FakeSession(FakeResponse("not json"), FakeResponse(json.dumps(_decision())))
    context = ContextAssembler().assemble(
        case_id="case-1",
        state="DIAGNOSING",
        customer_message="无法充电",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
        authorized_fields={"device_model": "iPhone 15"},
        evidence=(),
    )

    result = DeepSeekAdapter(settings=Config(), session=session).decide(context)

    assert result.confidence == 0.9
    assert len(session.calls) == 2
    repair_messages = session.calls[1][1]["json"]["messages"]
    repair_text = json.dumps(repair_messages, ensure_ascii=False)
    assert "not json" not in repair_text
    assert "<invalid-json-redacted>" in repair_text
    assert "iPhone 15" not in repair_text
    assert "无法充电" not in repair_text


def test_deepseek_second_invalid_output_is_typed_failure_and_only_two_calls():
    session = FakeSession(FakeResponse("not json"), FakeResponse("still not json"))

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert len(session.calls) == 2


@pytest.mark.parametrize("content", ["answer: {}", "```json\n{}\n```"])
def test_deepseek_does_not_extract_json_from_prose_or_code_fences(content):
    session = FakeSession(FakeResponse(content), FakeResponse(content))

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())


@pytest.mark.parametrize("response", [BrokenShapeResponse(None), FakeResponse({"bad": "type"})])
def test_deepseek_rejects_missing_or_non_string_content(response):
    session = FakeSession(response)

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert len(session.calls) == 1


def test_deepseek_maps_transport_errors_without_leaking_api_key():
    session = FakeSession(requests.Timeout("top-secret timeout"))

    with pytest.raises(ModelUnavailable) as caught:
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert "top-secret" not in str(caught.value)


def test_deepseek_maps_native_timeout_from_injected_transport():
    session = FakeSession(TimeoutError("native timeout"))

    with pytest.raises(ModelUnavailable):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())


def test_deepseek_repair_redacts_sensitive_invalid_output():
    invalid = json.dumps({**_decision(), "arguments": {"api_key": "leaked-secret"}})
    session = FakeSession(FakeResponse(invalid), FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    repair_text = json.dumps(session.calls[1][1]["json"]["messages"])
    assert "leaked-secret" not in repair_text


def test_deepseek_valid_but_invalid_schema_repair_is_redacted_and_bounded():
    invalid = json.dumps(
        {
            "decision": "not-real",
            "arguments": {
                "safe": "x" * 5000,
                "nested": {"password": "schema-secret"},
            },
            "evidence_ids": [],
            "confidence": 0.9,
            "user_message": "x",
        }
    )
    session = FakeSession(FakeResponse(invalid), FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    repair_content = session.calls[1][1]["json"]["messages"][1]["content"]
    assert "schema-secret" not in repair_content
    assert "x" * 2001 not in repair_content
    assert len(repair_content) < 2400


def test_deepseek_repair_does_not_echo_sensitive_field_names():
    sensitive_key = "password-secret-field-name"
    invalid = json.dumps({**_decision(), sensitive_key: "hidden"})
    session = FakeSession(FakeResponse(invalid), FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    repair_content = session.calls[1][1]["json"]["messages"][1]["content"]
    assert sensitive_key not in repair_content
    assert "<redacted-field>" in repair_content


def test_deepseek_excessively_deep_output_fails_closed_without_echo():
    invalid = "[" * 2000 + '"deep-secret"' + "]" * 2000
    session = FakeSession(FakeResponse(invalid), FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    repair_content = session.calls[1][1]["json"]["messages"][1]["content"]
    assert "deep-secret" not in repair_content
    assert "<truncated>" in repair_content
    assert len(repair_content) < 2400


@pytest.mark.parametrize(
    "invalid",
    [
        '{"arguments":{"api_key":"unterminated-secret',
        '{\n  "password" : "multiline-secret"',
        '{"access_token" : "escaped-\\u0073ecret"',
    ],
)
def test_deepseek_unparseable_repair_never_echoes_original_content(invalid):
    session = FakeSession(FakeResponse(invalid), FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    repair_payload = json.dumps(session.calls[1][1]["json"], ensure_ascii=False)
    assert repair_payload.count("<invalid-json-redacted>") == 1
    assert invalid not in repair_payload
    for secret in ("unterminated-secret", "multiline-secret", "escaped-"):
        assert secret not in repair_payload


def test_deepseek_transport_failure_has_no_secret_exception_chain_or_traceback():
    secret = "transport-api-key-leak"
    session = FakeSession(requests.Timeout(secret))

    with pytest.raises(ModelUnavailable) as caught:
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert caught.value.__cause__ is None
    rendered = "".join(
        traceback.format_exception(
            type(caught.value), caught.value, caught.value.__traceback__
        )
    )
    assert secret not in rendered


def test_deepseek_uses_injected_session_even_when_it_is_falsey():
    session = FalseySession(FakeResponse(json.dumps(_decision())))

    result = DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert result.decision is DecisionKind.ASK_CLARIFICATION
    assert len(session.calls) == 1
