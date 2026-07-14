"""Idempotently rebuild the Chroma collection from curated source files."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from knowledge.embeddings import BgeEmbeddingService
from knowledge.repository import ChromaKnowledgeRepository
from knowledge.source_loader import load_chunks
from settings import Settings


def main() -> None:
    root = ROOT
    settings = Settings.from_env().with_paths_resolved(root).validate()
    embeddings = BgeEmbeddingService(
        settings.embedding_model,
        revision=settings.embedding_revision,
        batch_size=settings.embedding_batch_size,
    )
    if settings.chroma_mode == "persistent":
        repository = ChromaKnowledgeRepository.from_persistent(
            path=settings.app_data_dir / "chroma",
            embeddings=embeddings,
            collection_name=settings.chroma_collection,
        )
    else:
        repository = ChromaKnowledgeRepository.from_http(
            host=settings.chroma_host,
            port=settings.chroma_port,
            ssl=settings.chroma_ssl,
            embeddings=embeddings,
            collection_name=settings.chroma_collection,
        )
    source_dir = root / "knowledge" / "sources"
    count = repository.rebuild(
        load_chunks([source_dir / "apple_iphone_zh_cn.json", source_dir / "lenovo_legion_zh_cn.json"])
    )
    print(f"Knowledge index ready: {count} chunks")


if __name__ == "__main__":
    main()
