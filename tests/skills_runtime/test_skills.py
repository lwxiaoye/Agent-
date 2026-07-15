from __future__ import annotations

from knowledge.models import KnowledgeChunk, RetrievalResult
from skills_runtime.skills import knowledge_search, phone_compare, web_search


def _result(title: str, url: str) -> RetrievalResult:
    return RetrievalResult(
        chunk=KnowledgeChunk(
            chunk_id=title,
            record_id=title,
            brand="web",
            product="phone",
            topic="web_search",
            title=title,
            content=f"{title} 的公开资料",
            source_url=url,
            source_title=title,
            locale="zh-CN",
            jurisdiction="中国大陆",
            retrieved_at="2026-07-15",
            keywords=("手机",),
            chunk_index=0,
        ),
        score=0.8,
    )


class FakeSearch:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    def search(self, query: str, brand: str | None):
        self.calls.append((query, brand))
        return [_result("官方参数", "https://www.example.com/phone"), _result("重复来源", "https://www.example.com/phone")]


def test_web_search_limits_and_deduplicates_evidence():
    search = FakeSearch()

    result = web_search({"query": "小米手机最新参数"}, provider=search)

    assert result.status == "ok"
    assert len(result.evidence) == 1
    assert result.evidence[0].trust == "web"
    assert search.calls == [("小米手机最新参数", None)]


def test_knowledge_search_returns_local_citations_without_web_access():
    class LocalKnowledge:
        def search(self, query):
            assert query == "iPhone 电池"
            return type("Outcome", (), {"results": [_result("官方支持", "https://support.apple.com/zh-cn/")]})()

    result = knowledge_search({"query": "iPhone 电池"}, knowledge=LocalKnowledge())

    assert result.status == "ok"
    assert result.evidence[0].trust == "local"


def test_phone_compare_returns_evidence_for_both_models():
    search = FakeSearch()

    result = phone_compare(
        {"left_model": "Xiaomi 15", "right_model": "Huawei Pura 70"},
        provider=search,
    )

    assert result.status == "ok"
    assert {item.title.split(" · ")[0] for item in result.evidence} == {
        "Xiaomi 15",
        "Huawei Pura 70",
    }
    assert search.calls == [("Xiaomi 15", None), ("Huawei Pura 70", None)]


def test_invalid_or_unavailable_search_never_raises():
    class BrokenSearch:
        def search(self, query: str, brand: str | None):
            raise TimeoutError("network unavailable")

    assert web_search({"query": "手机"}, provider=BrokenSearch()).status == "unavailable"
    assert phone_compare({"left_model": "same", "right_model": "same"}, provider=FakeSearch()).status == "invalid"
