from __future__ import annotations

from datetime import date

from skills_runtime.contracts import SkillDecision, SkillDefinition, SkillEvidence, SkillExecution
from skills_runtime.orchestrator import ControlledSkillOrchestrator
from skills_runtime.registry import SkillRegistry


class Planner:
    def __init__(self, decision: SkillDecision) -> None:
        self.decision = decision
        self.calls = 0

    def decide(self, **_kwargs) -> SkillDecision:
        self.calls += 1
        return self.decision


class Answerer:
    def __init__(self) -> None:
        self.calls = 0

    def answer(self, **_kwargs) -> str:
        self.calls += 1
        return "根据来源，这是最新公开信息。[1]"


def _handler(_arguments):
    return SkillExecution.ok(
        (
            SkillEvidence(
                title="手机官网",
                url="https://www.example.com/phone",
                content="公开参数",
                trust="official",
                retrieved_at=date(2026, 7, 15).isoformat(),
            ),
        )
    )


def _registry() -> SkillRegistry:
    registry = SkillRegistry()
    registry.register(
        SkillDefinition(
            name="web_search",
            version="1.0.0",
            description="联网搜索",
            read_only=True,
            handler=_handler,
        )
    )
    registry.freeze()
    return registry


def test_one_registered_skill_then_cited_answer():
    planner = Planner(
        SkillDecision(
            action="call_skill",
            skill_name="web_search",
            skill_version="1.0.0",
            arguments={"query": "小米 15 最新参数"},
        )
    )
    answerer = Answerer()
    result = ControlledSkillOrchestrator(planner=planner, answerer=answerer, registry=_registry()).handle(
        message="小米 15 最新参数", history=()
    )

    assert result.skill_used == {"name": "web_search", "version": "1.0.0", "status": "ok"}
    assert planner.calls == 1
    assert answerer.calls == 1
    assert result.citations[0].url == "https://www.example.com/phone"


def test_unknown_skill_executes_nothing_and_returns_safe_reply():
    planner = Planner(
        SkillDecision(
            action="call_skill",
            skill_name="shell",
            skill_version="1.0.0",
            arguments={"command": "whoami"},
        )
    )
    answerer = Answerer()
    result = ControlledSkillOrchestrator(planner=planner, answerer=answerer, registry=_registry()).handle(
        message="执行命令", history=()
    )

    assert result.skill_used is None
    assert result.status == "skill_unavailable"
    assert answerer.calls == 0


def test_direct_answer_does_not_execute_skill_or_second_model_call():
    planner = Planner(SkillDecision(action="answer", answer="你好，我可以帮你查询手机信息。"))
    answerer = Answerer()

    result = ControlledSkillOrchestrator(planner=planner, answerer=answerer, registry=_registry()).handle(
        message="你好", history=()
    )

    assert result.response == "你好，我可以帮你查询手机信息。"
    assert result.skill_used is None
    assert answerer.calls == 0
