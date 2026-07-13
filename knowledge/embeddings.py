"""Lazy local BGE embedding service."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any


QUERY_INSTRUCTION = "为这个句子生成表示以用于检索相关文章："


class BgeEmbeddingService:
    def __init__(
        self,
        model_name: str,
        *,
        revision: str = "main",
        batch_size: int = 32,
        device: str = "cpu",
        encoder_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.model_name = model_name
        self.revision = revision
        self.batch_size = batch_size
        self.device = device
        self._encoder_factory = encoder_factory
        self._encoder: Any | None = None

    def _get_encoder(self) -> Any:
        if self._encoder is None:
            factory = self._encoder_factory
            if factory is None:
                from sentence_transformers import SentenceTransformer

                factory = SentenceTransformer
            self._encoder = factory(
                self.model_name,
                revision=self.revision,
                device=self.device,
            )
        return self._encoder

    @property
    def dimension(self) -> int:
        encoder = self._get_encoder()
        if hasattr(encoder, "get_embedding_dimension"):
            return int(encoder.get_embedding_dimension())
        return int(encoder.get_sentence_embedding_dimension())

    def _encode(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = self._get_encoder().encode(
            list(texts),
            batch_size=self.batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )
        output = [[float(value) for value in vector] for vector in vectors]
        if any(len(vector) != self.dimension for vector in output):
            raise ValueError("embedding dimension mismatch")
        return output

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._encode(texts)

    def encode_query(self, text: str) -> list[float]:
        if not text.strip():
            raise ValueError("query must not be empty")
        return self._encode([f"{QUERY_INSTRUCTION}{text.strip()}"])[0]
