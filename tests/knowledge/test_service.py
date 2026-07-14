from knowledge.models import KnowledgeChunk, RetrievalResult
from knowledge.service import KnowledgeService, detect_brand


def _result(brand="apple", score=0.8, url="https://support.apple.com/x", title="电池"):
    chunk = KnowledgeChunk(
        chunk_id=f"{brand}-{title}", record_id=f"{brand}-record", brand=brand,
        product="iphone" if brand == "apple" else "legion", topic="battery",
        title=title, content="先检查电源连接，再查看官方电池状态。", source_url=url,
        source_title="官方支持", locale="zh-CN", jurisdiction="中国大陆",
        retrieved_at="2026-07-13", keywords=("电池",), chunk_index=0,
    )
    return RetrievalResult(chunk, score)


class FakeRepository:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return self.results


class FakeWebSearch:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def search(self, query, brand):
        self.calls.append((query, brand))
        return self.results


def test_detects_brand_and_filters_repository():
    repo = FakeRepository([_result("lenovo")])
    service = KnowledgeService(repo, top_k=5, min_score=0.45)

    outcome = service.search("拯救者电池为什么充不进去")

    assert outcome.brand == "lenovo"
    assert repo.calls[0][1]["brand"] == "lenovo"
    assert len(outcome.results) == 1


def test_deduplicates_sources_and_rejects_low_scores():
    url = "https://support.apple.com/x"
    repo = FakeRepository([_result(score=0.9, url=url), _result(score=0.7, url=url), _result(score=0.2)])
    service = KnowledgeService(repo, top_k=5, min_score=0.45)

    outcome = service.search("iPhone 电池")

    assert len(outcome.results) == 1
    assert len(outcome.citations) == 1


def test_fallback_answer_contains_numbered_citation():
    service = KnowledgeService(FakeRepository([_result()]), top_k=5, min_score=0.45)
    outcome = service.search("iPhone 电池")

    answer = service.build_fallback_answer("iPhone 电池", outcome)

    assert "Demo 降级模式" in answer
    assert "已检索的官方资料摘要" in answer
    assert "本地官方资料" not in answer
    assert "[1]" in answer
    assert "https://support.apple.com/x" in answer


def test_no_result_escalates_to_matching_official_support():
    service = KnowledgeService(FakeRepository([]), top_k=5, min_score=0.45)

    apple = service.build_fallback_answer("iPhone 未知问题", service.search("iPhone 未知问题"))
    lenovo = service.build_fallback_answer("拯救者未知问题", service.search("拯救者未知问题"))

    assert "https://support.apple.com/zh-cn/contact" in apple
    assert "https://support.lenovo.com.cn/" in lenovo


def test_local_evidence_suppresses_web_search():
    web = FakeWebSearch([_result(url="https://www.apple.com.cn/iphone/")])
    service = KnowledgeService(
        FakeRepository([_result(score=0.9)]),
        top_k=5,
        min_score=0.45,
        web_search=web,
    )

    outcome = service.search("iPhone 电池")

    assert outcome.results[0].chunk.topic == "battery"
    assert web.calls == []


def test_no_accepted_local_evidence_uses_web_results_and_citations():
    web_result = _result(
        score=0.8,
        url="https://www.apple.com.cn/iphone/",
        title="iPhone 产品目录",
    )
    web = FakeWebSearch([web_result])
    service = KnowledgeService(
        FakeRepository([_result(score=0.1)]),
        top_k=5,
        min_score=0.45,
        web_search=web,
    )

    outcome = service.search("iPhone 当前型号")

    assert web.calls == [("iPhone 当前型号", "apple")]
    assert outcome.results == (web_result,)
    assert outcome.citations[0].url == "https://www.apple.com.cn/iphone/"


def test_empty_web_fallback_preserves_empty_outcome():
    web = FakeWebSearch([])
    service = KnowledgeService(
        FakeRepository([]), top_k=5, min_score=0.45, web_search=web
    )

    outcome = service.search("iPhone 未知问题")

    assert outcome.results == ()
    assert outcome.citations == ()


def test_english_brand_detection_does_not_match_inside_other_words():
    assert detect_brand("pineapple recipes") is None
    assert detect_brand("Apple support") == "apple"
    assert detect_brand("iPhone17 models") == "apple"
    assert detect_brand("苹果的手机型号有哪些") == "apple"
    assert detect_brand("苹果水果怎么吃") is None


def test_brand_only_non_product_query_does_not_spend_web_search():
    web = FakeWebSearch([_result(url="https://apple.com/iphone/")])
    service = KnowledgeService(
        FakeRepository([]), top_k=5, min_score=0.45, web_search=web
    )

    outcome = service.search("Apple pie recipe")

    assert outcome.results == ()
    assert web.calls == []


def test_context_has_hard_limit_even_for_first_result():
    result = _result()
    oversized = RetrievalResult(
        chunk=result.chunk.__class__(
            **{**result.chunk.__dict__, "content": "x" * 5000}
        ),
        score=result.score,
    )
    service = KnowledgeService(
        FakeRepository([oversized]),
        top_k=5,
        min_score=0.45,
        max_context_chars=200,
    )

    context = service.build_context(service.search("iPhone battery"))

    assert len(context) <= 200
    assert "https://support.apple.com/x" in context


def test_english_web_intent_uses_word_boundaries_and_product_features():
    for query in ("Apple saxophone lessons", "Apple headphones reviews"):
        web = FakeWebSearch([_result(url="https://apple.com/iphone/")])
        service = KnowledgeService(
            FakeRepository([]), top_k=5, min_score=0.45, web_search=web
        )
        assert service.search(query).results == ()
        assert web.calls == []

    for query, brand in (
        ("Apple Face ID 无法使用", "apple"),
        ("Lenovo webcam not working", "lenovo"),
    ):
        web = FakeWebSearch([_result(brand=brand)])
        service = KnowledgeService(
            FakeRepository([]), top_k=5, min_score=0.45, web_search=web
        )
        assert service.search(query).results
        assert web.calls == [(query, brand)]
