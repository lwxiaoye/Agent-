import pytest

from conversation_repository import ConversationNotFoundError
from customer_service import CustomerService
from knowledge.models import KnowledgeChunk, RetrievalResult
from knowledge.service import Citation, KnowledgeService, SearchOutcome


def _outcome(brand="apple"):
    chunk = KnowledgeChunk(
        chunk_id="c1", record_id="r1", brand=brand,
        product="iphone" if brand == "apple" else "legion", topic="battery",
        title="电池检查", content="先检查电源连接，再通过官方渠道诊断。",
        source_url="https://support.apple.com/x" if brand == "apple" else "https://support.lenovo.com.cn/",
        source_title="官方支持", locale="zh-CN", jurisdiction="中国大陆",
        retrieved_at="2026-07-13", keywords=("电池",), chunk_index=0,
    )
    result = RetrievalResult(chunk, 0.9)
    citation = Citation(1, chunk.source_title, chunk.source_url, brand)
    return SearchOutcome("query", brand, (result,), (citation,))


class FakeKnowledge:
    def __init__(self, outcome):
        self.outcome = outcome
        self.queries = []

    def search(self, query):
        self.queries.append(query)
        return self.outcome

    def build_context(self, outcome):
        return "[1] 官方知识：先检查电源连接。"

    def build_fallback_answer(self, query, outcome):
        return "Demo 降级模式：[1] 先检查电源连接。\n[1] https://support.apple.com/x"


class FakeLlm:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def complete(self, *, system, user):
        self.calls.append((system, user))
        if self.error:
            raise self.error
        return self.response


class FakeConversations:
    def __init__(self):
        self.messages = []
        self.sessions = {}

    def create_session(self, owner_user_id, session_id=None):
        value = session_id or "00000000-0000-0000-0000-000000000001"
        self.sessions[value] = owner_user_id
        return value

    def get_session(self, owner_user_id, session_id):
        if self.sessions.get(session_id) != owner_user_id:
            return None
        return {"session_id": session_id, "conversation_history": []}

    def add_message(self, owner_user_id, session_id, role, content):
        if self.sessions.get(session_id) != owner_user_id:
            raise ConversationNotFoundError("session not found")
        self.messages.append((owner_user_id, session_id, role, content))


class EmptyRepository:
    def search(self, query, *, top_k, brand=None):
        return []


class TrackingWebSearch:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def search(self, query, brand):
        self.calls.append((query, brand))
        return self.results


def test_iphone_question_is_grounded_and_persisted():
    knowledge = FakeKnowledge(_outcome("apple"))
    llm = FakeLlm("请检查电源连接。[1]")
    conversations = FakeConversations()
    service = CustomerService(knowledge, conversations, llm)

    result = service.handle("iPhone 为什么充不进去电", "user-1")

    assert result["query_type"] == "technical_support"
    assert result["model_status"] == "ok"
    assert result["citations"][0]["url"].startswith("https://support.apple.com/")
    assert "只依据" in llm.calls[0][0]
    assert conversations.messages[0][2] == "user"
    assert conversations.messages[-1][2] == "assistant"


def test_legion_question_routes_to_technical_support():
    service = CustomerService(FakeKnowledge(_outcome("lenovo")), FakeConversations(), FakeLlm("检查官方驱动。[1]"))

    result = service.handle("拯救者无线网卡驱动怎么更新", "user-1")

    assert result["query_type"] == "technical_support"
    assert result["agent"] == "技术支持专家"


def test_lenovo_webcam_question_reaches_retrieval():
    knowledge = FakeKnowledge(_outcome("lenovo"))
    service = CustomerService(
        knowledge,
        FakeConversations(),
        FakeLlm("检查 Lenovo 官方摄像头支持资料。[1]"),
    )

    result = service.handle("Lenovo webcam not working", "user-1")

    assert result["query_type"] == "technical_support"
    assert knowledge.queries == ["Lenovo webcam not working"]


def test_lenovo_fault_reaches_web_fallback_end_to_end():
    web = TrackingWebSearch(_outcome("lenovo").results)
    knowledge = KnowledgeService(
        EmptyRepository(),
        top_k=5,
        min_score=0.45,
        web_search=web,
    )
    service = CustomerService(
        knowledge,
        FakeConversations(),
        FakeLlm("请按官方步骤检查电源。[1]"),
    )

    result = service.handle("Lenovo won't turn on", "user-1")

    assert result["query_type"] == "technical_support"
    assert web.calls == [("Lenovo won't turn on", "lenovo")]
    assert result["citations"]


def test_chinese_branded_fault_reaches_web_fallback_end_to_end():
    for query, brand in (("联想无法开机", "lenovo"), ("苹果无法开机", "apple")):
        web = TrackingWebSearch(_outcome(brand).results)
        knowledge = KnowledgeService(
            EmptyRepository(),
            top_k=5,
            min_score=0.45,
            web_search=web,
        )
        service = CustomerService(
            knowledge,
            FakeConversations(),
            FakeLlm("请按官方步骤排查。[1]"),
        )

        result = service.handle(query, "user-1")

        assert result["query_type"] == "technical_support"
        assert web.calls == [(query, brand)]
        assert result["citations"]


def test_model_error_uses_grounded_fallback():
    service = CustomerService(
        FakeKnowledge(_outcome("apple")), FakeConversations(), FakeLlm(error=TimeoutError("timeout"))
    )

    result = service.handle("iPhone 电池问题", "user-1")

    assert result["model_status"] == "fallback"
    assert "Demo 降级模式" in result["response"]
    assert "timeout" not in result["response"].lower()


def test_out_of_scope_skips_retrieval_and_model():
    knowledge = FakeKnowledge(_outcome("apple"))
    llm = FakeLlm("不应调用")
    service = CustomerService(knowledge, FakeConversations(), llm)

    result = service.handle("帮我写一首关于月亮的诗", "user-1")

    assert result["query_type"] == "out_of_scope"
    assert knowledge.queries == []
    assert llm.calls == []


def test_apple_fruit_fault_words_stay_out_of_scope():
    for query in (
        "苹果水果不能吃了",
        "苹果果汁有问题",
        "Apple juice problem",
        "Apple stock issue",
    ):
        knowledge = FakeKnowledge(_outcome("apple"))
        llm = FakeLlm("不应调用")
        service = CustomerService(knowledge, FakeConversations(), llm)

        result = service.handle(query, "user-1")

        assert result["query_type"] == "out_of_scope"
        assert knowledge.queries == []
        assert llm.calls == []


def test_handle_rejects_a_session_owned_by_another_user_before_persisting():
    conversations = FakeConversations()
    session_id = conversations.create_session("alice")
    service = CustomerService(
        FakeKnowledge(_outcome("apple")), conversations, FakeLlm("answer [1]")
    )

    with pytest.raises(ConversationNotFoundError, match="session not found"):
        service.handle("iPhone cannot charge", "bob", session_id)

    assert conversations.messages == []


def test_handle_creates_new_session_for_authenticated_owner():
    conversations = FakeConversations()
    service = CustomerService(
        FakeKnowledge(_outcome("apple")), conversations, FakeLlm("answer [1]")
    )

    result = service.handle("iPhone cannot charge", "alice")

    assert conversations.sessions[result["session_id"]] == "alice"
