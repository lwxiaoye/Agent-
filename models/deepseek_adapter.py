"""Strict JSON-only DeepSeek adapter for decision envelopes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import requests
from pydantic import ValidationError

from harness.envelopes import ContextEnvelope, DecisionEnvelope, PROTECTED_ARGUMENTS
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

    def decide(self, context: ContextEnvelope) -> DecisionEnvelope:
        if not isinstance(context, ContextEnvelope):
            raise ModelOutputInvalid("model context is invalid")
        if not self.api_key:
            raise ModelUnavailable("model credentials are not configured")

        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": context.model_dump_json()},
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
        try:
            response = self.session.post(
                f"{self.base_url}/chat/completions",
                json=payload,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
        except (requests.RequestException, TimeoutError):
            raise ModelUnavailable("model transport is unavailable") from None

        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (AttributeError, KeyError, IndexError, TypeError, ValueError):
            raise ModelOutputInvalid("model response content is missing") from None
        if not isinstance(content, str):
            raise ModelOutputInvalid("model response content must be text")
        return content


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
