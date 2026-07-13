"""Domain types for curated support knowledge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class KnowledgeRecord:
    record_id: str
    brand: str
    product: str
    topic: str
    title: str
    content: str
    source_url: str
    source_title: str
    locale: str
    jurisdiction: str
    retrieved_at: str
    keywords: tuple[str, ...]

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "KnowledgeRecord":
        required = (
            "id", "brand", "product", "topic", "title", "content", "source_url",
            "source_title", "locale", "jurisdiction", "retrieved_at", "keywords",
        )
        for field in required:
            if field not in value or value[field] in (None, "", []):
                raise ValueError(f"missing required field: {field}")
        keywords = value["keywords"]
        if not isinstance(keywords, list) or not all(isinstance(item, str) for item in keywords):
            raise ValueError("keywords must be a non-empty string list")
        return cls(
            record_id=str(value["id"]),
            brand=str(value["brand"]).lower(),
            product=str(value["product"]).lower(),
            topic=str(value["topic"]).lower(),
            title=str(value["title"]),
            content=str(value["content"]).strip(),
            source_url=str(value["source_url"]),
            source_title=str(value["source_title"]),
            locale=str(value["locale"]),
            jurisdiction=str(value["jurisdiction"]),
            retrieved_at=str(value["retrieved_at"]),
            keywords=tuple(keywords),
        )


@dataclass(frozen=True)
class KnowledgeChunk:
    chunk_id: str
    record_id: str
    brand: str
    product: str
    topic: str
    title: str
    content: str
    source_url: str
    source_title: str
    locale: str
    jurisdiction: str
    retrieved_at: str
    keywords: tuple[str, ...]
    chunk_index: int

    def metadata(self) -> dict[str, str | int]:
        return {
            "record_id": self.record_id,
            "brand": self.brand,
            "product": self.product,
            "topic": self.topic,
            "title": self.title,
            "source_url": self.source_url,
            "source_title": self.source_title,
            "locale": self.locale,
            "jurisdiction": self.jurisdiction,
            "retrieved_at": self.retrieved_at,
            "keywords": "|".join(self.keywords),
            "chunk_index": self.chunk_index,
        }


@dataclass(frozen=True)
class RetrievalResult:
    chunk: KnowledgeChunk
    score: float
