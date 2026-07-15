"""Deterministic one-Skill-per-turn chat orchestration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from skills_runtime.contracts import SkillDecision, SkillEvidence
from skills_runtime.registry import SkillRegistry


class Planner(Protocol):
    def decide(self, **kwargs) -> SkillDecision: ...


class Answerer(Protocol):
    def answer(self, **kwargs) -> str: ...


@dataclass(frozen=True)
class Citation:
    number: int
    title: str
    url: str
    trust: str


@dataclass(frozen=True)
class OrchestratedTurn:
    response: str
    status: str
    citations: tuple[Citation, ...]
    skill_used: dict[str, str] | None


class ControlledSkillOrchestrator:
    """Validate a model proposal before one bounded read-only Skill execution."""

    def __init__(self, *, planner: Planner, answerer: Answerer, registry: SkillRegistry) -> None:
        self._planner = planner
        self._answerer = answerer
        self._registry = registry

    def handle(self, *, message: str, history: tuple[object, ...]) -> OrchestratedTurn:
        try:
            decision = self._planner.decide(
                message=message,
                history=history,
                catalogue=tuple(self._registry.definitions.values()),
            )
        except Exception:
            return OrchestratedTurn(
                response="暂时无法处理这条消息，请稍后再试。",
                status="planner_unavailable",
                citations=(),
                skill_used=None,
            )
        if not isinstance(decision, SkillDecision):
            return OrchestratedTurn(
                response="暂时无法处理这条消息，请稍后再试。",
                status="planner_invalid",
                citations=(),
                skill_used=None,
            )
        if decision.action == "answer":
            return OrchestratedTurn(
                response=decision.answer or "暂时无法处理这条消息，请稍后再试。",
                status="ok",
                citations=(),
                skill_used=None,
            )
        try:
            skill = self._registry.get_executable(
                decision.skill_name or "", version=decision.skill_version or ""
            )
            execution = skill.handler(decision.arguments or {})
        except Exception:
            return OrchestratedTurn(
                response="请求的能力暂时不可用，请稍后重试。",
                status="skill_unavailable",
                citations=(),
                skill_used=None,
            )
        if execution.status != "ok":
            return OrchestratedTurn(
                response="联网搜索暂时不可用，请稍后重试或查看品牌官方支持页面。",
                status="skill_unavailable",
                citations=(),
                skill_used={"name": skill.name, "version": skill.version, "status": execution.status},
            )
        evidence = tuple(execution.evidence)
        citations = tuple(
            Citation(index, item.title, item.url, item.trust)
            for index, item in enumerate(evidence, start=1)
        )
        try:
            response = self._answerer.answer(
                message=message,
                history=history,
                evidence=evidence,
            )
        except Exception:
            response = "\n".join(f"- {item.content} [{index}]" for index, item in enumerate(evidence, start=1))
        return OrchestratedTurn(
            response=response,
            status="ok",
            citations=citations,
            skill_used={"name": skill.name, "version": skill.version, "status": "ok"},
        )
