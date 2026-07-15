import requests

from knowledge.web_search import TavilyWebSearch


class FakeResponse:
    def __init__(self, payload, error=None):
        self.payload = payload
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def test_search_uses_tavily_and_keeps_only_https_official_results():
    session = FakeSession(FakeResponse({"results": [
        {"title": "iPhone", "url": "https://www.apple.com.cn/iphone/", "content": "iPhone 产品信息", "score": 0.91},
        {"title": "Unsafe HTTP", "url": "http://support.apple.com/zh-cn/x", "content": "bad", "score": 0.9},
        {"title": "Lookalike", "url": "https://apple.com.evil.example/x", "content": "bad", "score": 0.8},
    ]}))
    search = TavilyWebSearch(api_key="secret", timeout=7, max_results=2, session=session)

    results = search.search("当前 iPhone 型号", "apple")

    assert len(results) == 1
    assert results[0].chunk.source_url == "https://www.apple.com.cn/iphone/"
    assert results[0].chunk.topic == "web_search"
    url, kwargs = session.calls[0]
    assert url == "https://api.tavily.com/search"
    assert kwargs["headers"]["Authorization"] == "Bearer secret"
    assert kwargs["timeout"] == 7
    assert kwargs["json"]["search_depth"] == "basic"
    assert kwargs["json"]["max_results"] == 2
    assert kwargs["json"]["include_answer"] is False
    assert "apple.com.cn" in kwargs["json"]["include_domains"]


def test_search_limits_results_and_accepts_official_subdomains():
    session = FakeSession(FakeResponse({"results": [
        {"title": f"Result {index}", "url": f"https://support.lenovo.com.cn/page/{index}", "content": "官方内容", "score": 0.8}
        for index in range(5)
    ]}))
    search = TavilyWebSearch(api_key="secret", timeout=5, max_results=3, session=session)

    results = search.search("拯救者型号", "lenovo")

    assert len(results) == 3
    assert all(result.chunk.brand == "lenovo" for result in results)


def test_search_failure_returns_no_results_and_generic_query_is_bounded():
    session = FakeSession(FakeResponse({}, requests.Timeout("slow")))
    search = TavilyWebSearch(api_key="secret", timeout=5, max_results=3, session=session)

    assert search.search("iPhone", "apple") == []

    generic_session = FakeSession(FakeResponse({"results": [
        {"title": "Phone", "url": "https://phones.example.com/x", "content": "public", "score": 0.7},
    ]}))
    generic = TavilyWebSearch(api_key="secret", timeout=5, max_results=3, session=generic_session)

    assert len(generic.search("ambiguous phone", None)) == 1
    assert "include_domains" not in generic_session.calls[0][1]["json"]


def test_malformed_result_does_not_hide_later_valid_result():
    session = FakeSession(FakeResponse({"results": [
        None,
        {"title": "Apple Support", "url": "https://support.apple.com/zh-cn/", "content": "官方支持", "score": 0.7},
    ]}))
    search = TavilyWebSearch(api_key="secret", timeout=5, max_results=3, session=session)

    results = search.search("iPhone 支持", "apple")

    assert len(results) == 1
    assert results[0].chunk.source_url == "https://support.apple.com/zh-cn/"


def test_browser_ambiguous_backslash_url_is_rejected():
    session = FakeSession(FakeResponse({"results": [
        {"title": "Spoofed", "url": "https://evil.example\\@apple.com/path", "content": "untrusted", "score": 0.9},
    ]}))
    search = TavilyWebSearch(api_key="secret", timeout=5, max_results=3, session=session)

    assert search.search("iPhone", "apple") == []


def test_non_string_fields_are_rejected_and_direct_limit_is_clamped():
    session = FakeSession(FakeResponse({"results": [
        {"title": None, "url": "https://apple.com/bad", "content": None, "score": 0.9},
        *[
            {"title": f"Valid {index}", "url": f"https://apple.com/{index}", "content": "official", "score": 0.8}
            for index in range(5)
        ],
    ]}))
    search = TavilyWebSearch(api_key="secret", timeout=5, max_results=99, session=session)

    results = search.search("iPhone", "apple")

    assert len(results) == 3
    assert all(result.chunk.title.startswith("Valid") for result in results)
    assert session.calls[0][1]["json"]["max_results"] == 3


def test_malformed_or_oversized_url_does_not_hide_later_valid_result():
    session = FakeSession(FakeResponse({"results": [
        {"title": "Malformed", "url": "https://[apple.com", "content": "bad", "score": 0.9},
        {"title": "Too long", "url": "https://apple.com/" + "x" * 3000, "content": "bad", "score": 0.9},
        {"title": "Valid", "url": "https://apple.com/iphone/", "content": "official", "score": 0.8},
    ]}))
    search = TavilyWebSearch(api_key="secret", timeout=5, max_results=3, session=session)

    results = search.search("iPhone", "apple")

    assert [result.chunk.title for result in results] == ["Valid"]
