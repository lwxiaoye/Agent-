from __future__ import annotations

import pytest

from skills_runtime.contracts import SkillDefinition
from skills_runtime.registry import SkillRegistry


def _handler(arguments: dict[str, object]):
    return arguments


def _definition(name: str) -> SkillDefinition:
    return SkillDefinition(
        name=name,
        version="1.0.0",
        description="只读测试技能",
        read_only=True,
        handler=_handler,
    )


def test_frozen_registry_rejects_late_or_unknown_executable_skills():
    registry = SkillRegistry()
    registry.register(_definition("web_search"))
    registry.freeze()

    with pytest.raises(RuntimeError):
        registry.register(_definition("knowledge_search"))
    with pytest.raises(KeyError):
        registry.get_executable("shell", version="1.0.0")


def test_registry_rejects_non_read_only_skills():
    registry = SkillRegistry()
    with pytest.raises(ValueError):
        registry.register(
            SkillDefinition(
                name="write_ticket",
                version="1.0.0",
                description="写入",
                read_only=False,
                handler=_handler,
            )
        )
