"""Strict JSON-only DeepSeek adapter for decision envelopes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import requests
from pydantic import ValidationError

from harness.context import (
    AuthorizedContextEnvelope,
    ContextRejected,
    assert_authorized_context,
    serialize_authorized_context,
)
from harness.envelopes import DecisionEnvelope, PROTECTED_ARGUMENTS
from models.adapter import ModelOutputInvalid, ModelUnavailable
from settings import Settings


_SYSTEM_PROMPT = (
    "Return exactly one JSON object matching DecisionEnvelope. "
    "Use only the allowed decisions, tools, and evidence IDs in the supplied context. "
    "Do not output prose, Markdown, code fences, or tool calls."
)
_MAX_REPAIR_OUTPUT = 2000
_MAX_REDACTION_DEPTH = 24
_MAX_REDACTION_NODES = 512
_MAX_REDACTION_STRING = 256
MAX_OUTER_RESPONSE_BYTES = 128 * 1024
MAX_MODEL_CONTENT_BYTES = 32 * 1024
MAX_MODEL_REQUEST_BYTES = 64 * 1024
_RESPONSE_CHUNK_BYTES = 16 * 1024


class DeepSeekAdapter:
    """Call the configured OpenAI-compatible DeepSeek endpoint on demand."""

    def __init__(
        self,
        *,
        settings: Settings,
        session: requests.Session | Any | None = None,
    ) -> None:
        self.api_key = settings.deepseek_api_key
        self.base_url = settings.deepseek_base_url.rstrip("/")
        self.model = settings.deepseek_model
        self.timeout = settings.http_timeout
        self.session = session if session is not None else requests.Session()

    def decide(self, context: AuthorizedContextEnvelope) -> DecisionEnvelope:
        try:
            assert_authorized_context(context)
            context_json = serialize_authorized_context(context)
        except ContextRejected:
            raise ModelOutputInvalid("model context is not authorized") from None
        if not self.api_key:
            raise ModelUnavailable("model credentials are not configured")

        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": context_json},
        ]
        content = self._request_content(messages)
        try:
            return _validate_content(content)
        except ModelOutputInvalid as first_error:
            repair = [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": _repair_message(content, first_error),
                },
            ]
            repaired_content = self._request_content(repair)
            try:
                return _validate_content(repaired_content)
            except ModelOutputInvalid:
                raise ModelOutputInvalid("model output remained invalid after repair") from None

    def _request_content(self, messages: list[dict[str, str]]) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "stream": False,
            "thinking": {"type": "disabled"},
        }
        encoded_payload = _encode_request_payload(payload)
        try:
            response = self.session.post(
                f"{self.base_url}/chat/completions",
                data=encoded_payload,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
                stream=True,
            )
            response.raise_for_status()
            raw_response = _read_bounded_response(response)
        except (requests.RequestException, TimeoutError):
            raise ModelUnavailable("model transport is unavailable") from None
        finally:
            if "response" in locals():
                try:
                    response.close()
                except Exception:
                    pass

        try:
            outer = json.loads(raw_response, parse_constant=_reject_json_constant)
            content = outer["choices"][0]["message"]["content"]
        except (
            AttributeError,
            json.JSONDecodeError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            RecursionError,
            OverflowError,
            UnicodeDecodeError,
        ):
            raise ModelOutputInvalid("model response content is missing") from None
        if not isinstance(content, str):
            raise ModelOutputInvalid("model response content must be text")
        try:
            content_size = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            raise ModelOutputInvalid("model response content is invalid") from None
        if content_size > MAX_MODEL_CONTENT_BYTES:
            raise ModelOutputInvalid("model response content exceeds size limit")
        return content


def _encode_request_payload(payload: Any) -> bytes:
    """Encode and bound the exact HTTP request body before any network call."""

    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError, UnicodeEncodeError):
        raise ModelOutputInvalid("model request payload is invalid") from None
    if len(encoded) > MAX_MODEL_REQUEST_BYTES:
        raise ModelOutputInvalid("model request payload exceeds size limit")
    return encoded


def _read_bounded_response(response: Any) -> bytes:
    declared = response.headers.get("Content-Length")
    if declared is not None:
        try:
            declared_size = int(declared)
        except (TypeError, ValueError, OverflowError):
            raise ModelOutputInvalid("model response length is invalid") from None
        if declared_size < 0 or declared_size > MAX_OUTER_RESPONSE_BYTES:
            raise ModelOutputInvalid("model response exceeds size limit")

    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=_RESPONSE_CHUNK_BYTES):
        if not isinstance(chunk, bytes):
            raise ModelOutputInvalid("model response stream is invalid")
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_OUTER_RESPONSE_BYTES:
            raise ModelOutputInvalid("model response exceeds size limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _validate_content(content: str) -> DecisionEnvelope:
    try:
        parsed = json.loads(content, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError, OverflowError):
        raise ModelOutputInvalid(
            "model output is not valid JSON", repair_summary="invalid_json"
        ) from None
    try:
        return DecisionEnvelope.model_validate(parsed)
    except ValidationError as exc:
        summary = _validation_summary(exc)
        raise ModelOutputInvalid(
            "model output failed decision validation", repair_summary=summary
        ) from None


def _repair_message(content: str, error: ModelOutputInvalid) -> str:
    safe_output = _redact_invalid_output(content)
    return (
        f"Validation failed: {error.repair_summary}. "
        "Return a corrected DecisionEnvelope JSON object only. "
        f"Invalid JSON: {safe_output}"
    )


def _redact_invalid_output(content: str) -> str:
    try:
        value = json.loads(content, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError, OverflowError):
        return "<invalid-json-redacted>"
    try:
        redacted = _redact_json(value, state=_RedactionState())
        rendered = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError, OverflowError):
        return "<invalid-json-redacted>"
    if len(rendered) > _MAX_REPAIR_OUTPUT:
        return '{"output":"<valid-json-too-large>"}'
    return rendered


def _validation_summary(error: ValidationError) -> str:
    safe = [
        {"code": item["type"]}
        for item in error.errors(
            include_url=False,
            include_context=False,
            include_input=False,
        )
    ]
    return json.dumps(safe[:8], separators=(",", ":"))


@dataclass
class _RedactionState:
    nodes: int = 0


def _redact_json(value: Any, *, state: _RedactionState, depth: int = 0) -> Any:
    state.nodes += 1
    if depth > _MAX_REDACTION_DEPTH or state.nodes > _MAX_REDACTION_NODES:
        return "<truncated>"
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            normalized = str(key).casefold()
            if normalized in PROTECTED_ARGUMENTS or any(
                marker in normalized for marker in ("token", "password", "secret")
            ):
                result["<redacted-field>"] = "<redacted>"
            else:
                result[key] = _redact_json(item, state=state, depth=depth + 1)
        return result
    if isinstance(value, list):
        return [
            _redact_json(item, state=state, depth=depth + 1)
            for item in value[:_MAX_REDACTION_NODES]
        ]
    if isinstance(value, str) and len(value) > _MAX_REDACTION_STRING:
        return value[:_MAX_REDACTION_STRING] + "<truncated>"
    return value


def _reject_json_constant(value: str) -> None:
    del value
    raise ValueError("non-finite JSON number")
