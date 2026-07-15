import json
import traceback

import pytest
import requests

from harness.context import ContextAssembler
from harness.envelopes import ContextEnvelope, DecisionEnvelope, DecisionKind
from models import deepseek_adapter as deepseek_module
from models.adapter import FakeModelAdapter, ModelOutputInvalid, ModelUnavailable
from models.deepseek_adapter import (
    MAX_MODEL_CONTENT_BYTES,
    MAX_MODEL_REQUEST_BYTES,
    MAX_OUTER_RESPONSE_BYTES,
    DeepSeekAdapter,
    _encode_request_payload,
)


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
    return ContextAssembler().assemble(
        case_id="case-1",
        state="collecting_context",
        customer_message="无法充电",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
        authorized_fields={},
        evidence=(),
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
    def __init__(self, content=None, *, headers=None, chunks=None, raw_body=None):
        self.content = content
        self.headers = headers or {}
        self.closed = False
        if raw_body is None:
            raw_body = json.dumps(
                {"choices": [{"message": {"content": content}}]},
                ensure_ascii=False,
            ).encode("utf-8")
        self.body = raw_body
        self.chunks = chunks

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        del chunk_size
        yield from self.chunks if self.chunks is not None else (self.body,)

    def close(self):
        self.closed = True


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
    def __init__(self):
        super().__init__(raw_body=b'{"choices":[{"message":{}}]}')


class Config:
    deepseek_api_key = "top-secret"
    deepseek_base_url = "https://deepseek.invalid/v1"
    deepseek_model = "deepseek-test"
    http_timeout = 17


def _sent_payload(session, index=0):
    body = session.calls[index][1]["data"]
    assert isinstance(body, bytes)
    return json.loads(body)


def test_deepseek_valid_json_succeeds_once_with_bounded_request():
    session = FakeSession(FakeResponse(json.dumps(_decision())))
    adapter = DeepSeekAdapter(settings=Config(), session=session)

    result = adapter.decide(_context())

    assert result.decision is DecisionKind.ASK_CLARIFICATION
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == "https://deepseek.invalid/v1/chat/completions"
    assert kwargs["timeout"] == 17
    assert kwargs["stream"] is True
    payload = _sent_payload(session)
    assert payload["model"] == "deepseek-test"
    assert payload["response_format"] == {"type": "json_object"}
    assert "tools" not in payload
    assert b"top-secret" not in kwargs["data"]
    assert kwargs["headers"]["Content-Type"] == "application/json"
    prepared = requests.Request(
        "POST", url, data=kwargs["data"], headers=kwargs["headers"]
    ).prepare()
    assert isinstance(prepared.body, bytes)
    assert len(prepared.body) <= MAX_MODEL_REQUEST_BYTES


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
    repair_messages = _sent_payload(session, 1)["messages"]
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


@pytest.mark.parametrize("response", [BrokenShapeResponse(), FakeResponse({"bad": "type"})])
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

    repair_text = json.dumps(_sent_payload(session, 1)["messages"])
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

    repair_content = _sent_payload(session, 1)["messages"][1]["content"]
    assert "schema-secret" not in repair_content
    assert "x" * 2001 not in repair_content
    assert len(repair_content) < 2400


def test_deepseek_repair_does_not_echo_sensitive_field_names():
    sensitive_key = "password-secret-field-name"
    invalid = json.dumps({**_decision(), sensitive_key: "hidden"})
    session = FakeSession(FakeResponse(invalid), FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    repair_content = _sent_payload(session, 1)["messages"][1]["content"]
    assert sensitive_key not in repair_content
    assert "<redacted-field>" in repair_content


def test_deepseek_excessively_deep_output_fails_closed_without_echo():
    invalid = "[" * 2000 + '"deep-secret"' + "]" * 2000
    session = FakeSession(FakeResponse(invalid), FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    repair_content = _sent_payload(session, 1)["messages"][1]["content"]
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

    repair_payload = json.dumps(_sent_payload(session, 1), ensure_ascii=False)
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


def test_adapters_reject_plain_unsealed_context_before_model_use():
    plain = ContextEnvelope(
        case_id="case-1",
        state="collecting_context",
        customer_message="x",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
    )
    fake = FakeModelAdapter([_decision()])
    session = FakeSession(FakeResponse(json.dumps(_decision())))

    with pytest.raises(ModelOutputInvalid):
        fake.decide(plain)
    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(plain)

    assert len(session.calls) == 0


@pytest.mark.parametrize("damage", ["copy", "tools", "evidence", "metadata"])
def test_deepseek_rejects_unsealed_or_tampered_context_before_network(damage):
    context = ContextAssembler().assemble(
        case_id="case-1",
        state="collecting_context",
        customer_message="x",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=("lookup",),
        authorized_fields={},
        evidence=(),
    )
    if damage == "copy":
        context = context.model_copy()
    elif damage == "tools":
        object.__setattr__(context, "allowed_tools", ("delete_account",))
    elif damage == "evidence":
        object.__setattr__(context, "evidence", (object(),))
    else:
        object.__setattr__(context, "known_fields", {"api_key": "secret"})
    session = FakeSession(FakeResponse(json.dumps(_decision())))

    with pytest.raises(ModelOutputInvalid) as caught:
        DeepSeekAdapter(settings=Config(), session=session).decide(context)

    assert "secret" not in str(caught.value)
    assert session.calls == []


def test_deepseek_rejects_declared_oversized_response_and_closes_it():
    response = FakeResponse(
        json.dumps(_decision()),
        headers={"Content-Length": str(MAX_OUTER_RESPONSE_BYTES + 1)},
    )
    session = FakeSession(response)

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert response.closed
    assert len(session.calls) == 1


def test_deepseek_rejects_chunked_response_over_actual_limit_and_closes_it():
    response = FakeResponse(chunks=(b"x" * MAX_OUTER_RESPONSE_BYTES, b"x"))
    session = FakeSession(response)

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert response.closed


def test_deepseek_enforces_content_limit_before_json_validation():
    oversized = FakeResponse("x" * (MAX_MODEL_CONTENT_BYTES + 1))
    session = FakeSession(oversized)

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert oversized.closed
    assert len(session.calls) == 1


def test_deepseek_rejects_non_utf8_encodable_content_as_typed_failure():
    response = FakeResponse(
        raw_body=b'{"choices":[{"message":{"content":"\\ud800"}}]}'
    )
    session = FakeSession(response)

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert response.closed
    assert len(session.calls) == 1


def test_deepseek_accepts_exact_content_limit_then_repairs_schema():
    boundary = FakeResponse("x" * MAX_MODEL_CONTENT_BYTES)
    repaired = FakeResponse(json.dumps(_decision()))
    session = FakeSession(boundary, repaired)

    result = DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert result.decision is DecisionKind.ASK_CLARIFICATION
    assert len(session.calls) == 2
    assert boundary.closed and repaired.closed


def test_deepseek_accepts_exact_outer_response_byte_limit():
    valid = json.dumps(
        {"choices": [{"message": {"content": json.dumps(_decision())}}]},
        separators=(",", ":"),
    ).encode("utf-8")
    body = valid + b" " * (MAX_OUTER_RESPONSE_BYTES - len(valid))
    response = FakeResponse(
        raw_body=body,
        headers={"Content-Length": str(MAX_OUTER_RESPONSE_BYTES)},
    )

    result = DeepSeekAdapter(
        settings=Config(), session=FakeSession(response)
    ).decide(_context())

    assert result.decision is DecisionKind.ASK_CLARIFICATION
    assert response.closed


def test_request_encoder_bounds_complete_wrapper_at_exact_byte_limit():
    payload = {
        "model": "m",
        "messages": [{"role": "user", "content": ""}],
        "response_format": {"type": "json_object"},
        "stream": False,
    }
    base_size = len(_encode_request_payload(payload))
    payload["messages"][0]["content"] = "x" * (
        MAX_MODEL_REQUEST_BYTES - base_size
    )

    encoded = _encode_request_payload(payload)

    assert len(encoded) == MAX_MODEL_REQUEST_BYTES
    payload["messages"][0]["content"] += "x"
    with pytest.raises(ModelOutputInvalid):
        _encode_request_payload(payload)


@pytest.mark.parametrize("bad", [float("nan"), "\ud800"])
def test_request_encoder_maps_json_and_unicode_errors_without_network(bad):
    payload = {"model": "m", "messages": [{"content": bad}]}

    with pytest.raises(ModelOutputInvalid):
        _encode_request_payload(payload)


def test_unicode_request_uses_real_utf8_bytes_and_stays_bounded():
    context = ContextAssembler().assemble(
        case_id="case-1",
        state="collecting_context",
        customer_message="界" * 2000,
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
        authorized_fields={},
        evidence=(),
    )
    session = FakeSession(FakeResponse(json.dumps(_decision())))

    DeepSeekAdapter(settings=Config(), session=session).decide(context)

    body = session.calls[0][1]["data"]
    assert len(body) <= MAX_MODEL_REQUEST_BYTES
    assert b"\\u754c" not in body
    assert json.loads(body)["messages"][1]["content"]


def test_wrapper_overhead_rejects_near_limit_context_before_network():
    context = ContextAssembler().assemble(
        case_id="case-1",
        state="collecting_context",
        customer_message="x",
        allowed_decisions=(DecisionKind.ASK_CLARIFICATION,),
        allowed_tools=(),
        authorized_fields={f"field-{index}": "x" * 8110 for index in range(8)},
        evidence=(),
    )
    session = FakeSession(FakeResponse(json.dumps(_decision())))

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(context)

    assert session.calls == []


def test_oversized_repair_body_is_rejected_before_second_network_call(monkeypatch):
    monkeypatch.setattr(
        deepseek_module,
        "_repair_message",
        lambda _content, _error: "x" * MAX_MODEL_REQUEST_BYTES,
    )
    session = FakeSession(FakeResponse("not json"))

    with pytest.raises(ModelOutputInvalid):
        DeepSeekAdapter(settings=Config(), session=session).decide(_context())

    assert len(session.calls) == 1
