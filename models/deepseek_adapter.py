"""Strict JSON-only DeepSeek adapter for decision envelopes."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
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
        self.session = session or requests.Session()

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
            except ModelOutputInvalid as exc:
                raise ModelOutputInvalid("model output remained invalid after repair") from exc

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
        except (requests.RequestException, TimeoutError) as exc:
            raise ModelUnavailable("model transport is unavailable") from exc

        try:
            content = response.json()["choices"][0]["message"]["content"]
        except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise ModelOutputInvalid("model response content is missing") from exc
        if not isinstance(content, str):
            raise ModelOutputInvalid("model response content must be text")
        return content


def _validate_content(content: str) -> DecisionEnvelope:
    try:
        return DecisionEnvelope.model_validate_json(content)
    except (ValidationError, ValueError, TypeError) as exc:
        raise ModelOutputInvalid("model output is not a valid decision JSON object") from exc


def _repair_message(content: str, error: ModelOutputInvalid) -> str:
    safe_output = _redact_invalid_output(content)[:_MAX_REPAIR_OUTPUT]
    return (
        "Validation failed: "
        f"{error}. Return a corrected DecisionEnvelope JSON object only. "
        f"Invalid JSON: {safe_output}"
    )


def _redact_invalid_output(content: str) -> str:
    try:
        value = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        redacted = content
        for marker in (*PROTECTED_ARGUMENTS, "token", "password", "secret"):
            redacted = re.sub(
                rf'(?i)(["\']?[^"\']*{re.escape(marker)}[^"\']*["\']?\s*[:=]\s*)["\']?[^,\s}}]+',
                r"\1<redacted>",
                redacted,
            )
        return redacted
    return json.dumps(_redact_json(value), ensure_ascii=False, separators=(",", ":"))


def _redact_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            normalized = str(key).casefold()
            if normalized in PROTECTED_ARGUMENTS or any(
                marker in normalized for marker in ("token", "password", "secret")
            ):
                result[key] = "<redacted>"
            else:
                result[key] = _redact_json(item)
        return result
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    return value
