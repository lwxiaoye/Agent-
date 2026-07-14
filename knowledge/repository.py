"""Chroma-backed vector repository with caller-supplied embeddings."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .models import KnowledgeChunk, RetrievalResult


class KnowledgeRepositoryError(RuntimeError):
    """Raised when Chroma cannot serve a repository operation."""


class ChromaKnowledgeRepository:
    def __init__(self, client: Any, embeddings: Any, collection_name: str) -> None:
        self.client = client
        self.embeddings = embeddings
        self.collection_name = collection_name
        self.collection = client.get_or_create_collection(
            name=collection_name,
            embedding_function=None,
            metadata={"description": "Chinese customer support knowledge", "hnsw:space": "cosine"},
        )

    @classmethod
    def from_http(
        cls,
        *,
        host: str,
        port: int,
        ssl: bool,
        embeddings: Any,
        collection_name: str,
    ) -> "ChromaKnowledgeRepository":
        import chromadb

        scheme = "https" if ssl else "http"
        endpoint = f"{scheme}://{host}:{port}"
        try:
            client = chromadb.HttpClient(host=host, port=port, ssl=ssl)
            return cls(client, embeddings, collection_name)
        except Exception as exc:
            raise KnowledgeRepositoryError(
                f"Unable to connect to Chroma at {endpoint}. "
                "Start the Chroma service or inspect its logs and configuration."
            ) from exc

    @classmethod
    def from_persistent(
        cls,
        *,
        path: Path,
        embeddings: Any,
        collection_name: str,
    ) -> "ChromaKnowledgeRepository":
        import chromadb

        client = chromadb.PersistentClient(path=str(path))
        return cls(client, embeddings, collection_name)

    def rebuild(self, chunks: Iterable[KnowledgeChunk]) -> int:
        chunk_list = list(chunks)
        new_ids = {chunk.chunk_id for chunk in chunk_list}
        existing = set(self.collection.get(include=[]).get("ids", []))
        stale = sorted(existing - new_ids)
        if stale:
            self.collection.delete(ids=stale)
        if chunk_list:
            documents = [chunk.content for chunk in chunk_list]
            self.collection.upsert(
                ids=[chunk.chunk_id for chunk in chunk_list],
                documents=documents,
                embeddings=self.embeddings.encode_documents(documents),
                metadatas=[chunk.metadata() for chunk in chunk_list],
            )
        return len(chunk_list)

    def search(
        self,
        query: str,
        *,
        top_k: int,
        brand: str | None = None,
        product: str | None = None,
    ) -> list[RetrievalResult]:
        filters: list[dict[str, str]] = []
        if brand:
            filters.append({"brand": brand})
        if product:
            filters.append({"product": product})
        where: dict[str, Any] | None
        if len(filters) == 1:
            where = filters[0]
        elif filters:
            where = {"$and": filters}
        else:
            where = None
        kwargs: dict[str, Any] = {
            "query_embeddings": [self.embeddings.encode_query(query)],
            "n_results": top_k,
            "include": ["documents", "metadatas", "distances"],
        }
        if where:
            kwargs["where"] = where
        raw = self.collection.query(**kwargs)
        ids = (raw.get("ids") or [[]])[0]
        documents = (raw.get("documents") or [[]])[0]
        metadatas = (raw.get("metadatas") or [[]])[0]
        distances = (raw.get("distances") or [[]])[0]
        results: list[RetrievalResult] = []
        for chunk_id, document, metadata, distance in zip(ids, documents, metadatas, distances):
            keywords = tuple(filter(None, str(metadata.get("keywords", "")).split("|")))
            chunk = KnowledgeChunk(
                chunk_id=str(chunk_id),
                record_id=str(metadata["record_id"]),
                brand=str(metadata["brand"]),
                product=str(metadata["product"]),
                topic=str(metadata["topic"]),
                title=str(metadata["title"]),
                content=str(document),
                source_url=str(metadata["source_url"]),
                source_title=str(metadata["source_title"]),
                locale=str(metadata["locale"]),
                jurisdiction=str(metadata["jurisdiction"]),
                retrieved_at=str(metadata["retrieved_at"]),
                keywords=keywords,
                chunk_index=int(metadata["chunk_index"]),
            )
            results.append(RetrievalResult(chunk=chunk, score=max(0.0, 1.0 - float(distance))))
        return results

    def count(self) -> int:
        return int(self.collection.count())

    def list_sources(self) -> list[dict[str, str]]:
        raw = self.collection.get(include=["metadatas"])
        unique: dict[str, dict[str, str]] = {}
        for metadata in raw.get("metadatas") or []:
            url = str(metadata["source_url"])
            unique[url] = {
                "title": str(metadata["source_title"]),
                "url": url,
                "brand": str(metadata["brand"]),
                "retrieved_at": str(metadata["retrieved_at"]),
            }
        return sorted(unique.values(), key=lambda item: (item["brand"], item["title"], item["url"]))

    def health(self) -> dict[str, Any]:
        try:
            self.client.heartbeat()
            count = self.count()
        except Exception as exc:
            return {"status": "error", "error": type(exc).__name__}
        return {"status": "ok", "count": count}
