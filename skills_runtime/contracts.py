"""Strict immutable contracts for controlled chat Skills."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SkillDecision(BaseModel):
    """One model proposal: either a direct answer or one registered Skill."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    action: Literal["answer", "call_skill"]
    answer: str | None = Field(default=None, max_length=2_000)
    skill_name: str | None = Field(default=None, min_length=1, max_length=80)
    skill_version: str | None = Field(default=None, min_length=1, max_length=32)
    arguments: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_shape(self) -> "SkillDecision":
        if self.action == "answer":
            if not self.answer or self.skill_name is not None or self.skill_version is not None or self.arguments is not None:
                raise ValueError("answer decisions require only a non-empty answer")
        elif not self.skill_name or not self.skill_version or self.arguments is None:
            raise ValueError("call_skill decisions require name, version, and arguments")
        return self


class SkillDefinition(BaseModel):
    """An explicitly registered read-only Skill."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, arbitrary_types_allowed=True)

    name: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=32)
    description: str = Field(min_length=1, max_length=300)
    read_only: bool
    handler: Callable[..., Any]
    output_limit: int = Field(default=12_000, ge=1, le=24_000)

    @model_validator(mode="after")
    def _validate_read_only(self) -> "SkillDefinition":
        if not self.read_only:
            raise ValueError("only read-only skills may be registered")
        return self


class SkillEvidence(BaseModel):
    """Bounded source material returned from a read-only Skill."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    title: str = Field(min_length=1, max_length=300)
    url: str = Field(min_length=1, max_length=2_048)
    content: str = Field(min_length=1, max_length=4_000)
    trust: Literal["official", "web", "local"]
    retrieved_at: str = Field(min_length=10, max_length=10)

    @field_validator("url")
    @classmethod
    def _validate_https(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("evidence URL must be a credential-free HTTPS URL")
        return value

    @field_validator("retrieved_at")
    @classmethod
    def _validate_retrieval_date(cls, value: str) -> str:
        try:
            from datetime import date

            date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("retrieved_at must be an ISO date") from exc
        return value


class SkillExecution(BaseModel):
    """Immutable, bounded execution outcome used by the orchestrator."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    status: Literal["ok", "unavailable", "invalid"]
    evidence: tuple[SkillEvidence, ...] = ()
    diagnostic: str | None = Field(default=None, max_length=120)

    @classmethod
    def unavailable(cls, diagnostic: str) -> "SkillExecution":
        return cls(status="unavailable", diagnostic=diagnostic)

    @classmethod
    def ok(cls, evidence: tuple[SkillEvidence, ...]) -> "SkillExecution":
        return cls(status="ok", evidence=evidence)
