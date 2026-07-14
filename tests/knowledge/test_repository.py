import pytest

from knowledge.models import KnowledgeChunk
from knowledge.repository import ChromaKnowledgeRepository, KnowledgeRepositoryError


class FakeEmbeddings:
    dimension = 3

    def encode_documents(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    def encode_query(self, text):
        return [1.0, 0.0, 0.0]


class FakeCollection:
    def __init__(self):
        self.rows = {}
        self.last_query = None

    def upsert(self, ids, documents, embeddings, metadatas):
        self.rows = {key: (doc, emb, meta) for key, doc, emb, meta in zip(ids, documents, embeddings, metadatas)}

    def get(self, include=None):
        return {"ids": list(self.rows)}

    def delete(self, ids):
        for key in ids:
            self.rows.pop(key, None)

    def query(self, **kwargs):
        self.last_query = kwargs
        return {
            "ids": [["chunk-1"]],
            "documents": [["电池说明"]],
            "metadatas": [[{
                "record_id": "record-1", "brand": "apple", "product": "iphone",
                "topic": "battery", "title": "电池", "source_url": "https://support.apple.com/x",
                "source_title": "Apple 支持", "locale": "zh-CN", "jurisdiction": "中国大陆",
                "retrieved_at": "2026-07-13", "keywords": "电池|充电", "chunk_index": 0,
            }]],
            "distances": [[0.2]],
        }

    def count(self):
        return len(self.rows)


class FakeClient:
    def __init__(self):
        self.collection = FakeCollection()

    def get_or_create_collection(self, **kwargs):
        self.kwargs = kwargs
        return self.collection

    def heartbeat(self):
        return 1


def _chunk(chunk_id="chunk-1"):
    return KnowledgeChunk(
        chunk_id=chunk_id, record_id="record-1", brand="apple", product="iphone",
        topic="battery", title="电池", content="电池说明", source_url="https://support.apple.com/x",
        source_title="Apple 支持", locale="zh-CN", jurisdiction="中国大陆",
        retrieved_at="2026-07-13", keywords=("电池", "充电"), chunk_index=0,
    )


def test_rebuild_upserts_and_deletes_stale_ids():
    client = FakeClient()
    client.collection.rows["stale"] = ("old", [], {})
    repo = ChromaKnowledgeRepository(client, FakeEmbeddings(), "support")

    count = repo.rebuild([_chunk()])

    assert count == 1
    assert list(client.collection.rows) == ["chunk-1"]
    assert client.kwargs["metadata"]["hnsw:space"] == "cosine"


def test_search_applies_filter_and_converts_cosine_distance():
    client = FakeClient()
    repo = ChromaKnowledgeRepository(client, FakeEmbeddings(), "support")

    results = repo.search("电池", top_k=3, brand="apple")

    assert results[0].score == 0.8
    assert results[0].chunk.brand == "apple"
    assert client.collection.last_query["where"] == {"brand": "apple"}
    assert repo.health()["status"] == "ok"


def test_from_persistent_uses_configured_path(monkeypatch, tmp_path):
    captured = {}

    def persistent_client(*, path):
        captured["path"] = path
        return FakeClient()

    monkeypatch.setattr("chromadb.PersistentClient", persistent_client)

    repository = ChromaKnowledgeRepository.from_persistent(
        path=tmp_path / "chroma",
        embeddings=FakeEmbeddings(),
        collection_name="support",
    )

    assert repository.collection_name == "support"
    assert captured["path"] == str(tmp_path / "chroma")


def test_from_http_reports_configured_endpoint(monkeypatch):
    def unavailable_client(**_kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr("chromadb.HttpClient", unavailable_client)

    with pytest.raises(
        KnowledgeRepositoryError, match=r"http://db\.local:8000"
    ) as error:
        ChromaKnowledgeRepository.from_http(
            host="db.local",
            port=8000,
            ssl=False,
            embeddings=FakeEmbeddings(),
            collection_name="support",
        )

    assert isinstance(error.value.__cause__, RuntimeError)
