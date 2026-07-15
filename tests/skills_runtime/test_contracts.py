from __future__ import annotations

import pytest
from pydantic import ValidationError

from skills_runtime.contracts import SkillDecision, SkillEvidence


def test_call_skill_rejects_extra_fields_and_non_object_arguments():
    with pytest.raises(ValidationError):
        SkillDecision.model_validate(
            {
                "action": "call_skill",
                "skill_name": "web_search",
                "skill_version": "1.0.0",
                "arguments": [],
                "extra": "forbidden",
            }
        )


def test_answer_cannot_carry_skill_identity():
    with pytest.raises(ValidationError):
        SkillDecision.model_validate(
            {
                "action": "answer",
                "answer": "你好",
                "skill_name": "web_search",
            }
        )


def test_evidence_requires_https_and_is_immutable():
    with pytest.raises(ValidationError):
        SkillEvidence.model_validate(
            {
                "title": "非安全来源",
                "url": "http://example.com/phone",
                "content": "内容",
                "trust": "web",
                "retrieved_at": "2026-07-15",
            }
        )

    evidence = SkillEvidence.model_validate(
        {
            "title": "手机官网",
            "url": "https://example.com/phone",
            "content": "参数内容",
            "trust": "official",
            "retrieved_at": "2026-07-15",
        }
    )
    with pytest.raises(ValidationError):
        evidence.title = "篡改"
