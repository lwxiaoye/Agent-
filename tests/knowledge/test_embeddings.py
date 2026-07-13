import numpy as np

from knowledge.embeddings import BgeEmbeddingService


class FakeEncoder:
    def __init__(self):
        self.calls = []

    def encode(self, texts, **kwargs):
        self.calls.append((list(texts), kwargs))
        return np.array([[1.0, 0.0, 0.0] for _ in texts])

    def get_sentence_embedding_dimension(self):
        return 3


def test_encoder_is_lazy_and_normalizes_documents():
    fake = FakeEncoder()
    created = []
    service = BgeEmbeddingService("test-model", encoder_factory=lambda *a, **k: created.append(1) or fake)

    assert created == []
    vectors = service.encode_documents(["文档一", "文档二"])

    assert created == [1]
    assert vectors == [[1.0, 0.0, 0.0], [1.0, 0.0, 0.0]]
    assert fake.calls[0][0] == ["文档一", "文档二"]
    assert fake.calls[0][1]["normalize_embeddings"] is True


def test_query_uses_chinese_retrieval_instruction():
    fake = FakeEncoder()
    service = BgeEmbeddingService("test-model", encoder_factory=lambda *a, **k: fake)

    vector = service.encode_query("电池不能充电")

    assert vector == [1.0, 0.0, 0.0]
    assert fake.calls[0][0][0].startswith("为这个句子生成表示以用于检索相关文章：")
    assert service.dimension == 3
