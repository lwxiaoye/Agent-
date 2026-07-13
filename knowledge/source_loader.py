"""Load, validate, and deterministically chunk curated knowledge sources."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse

from .models import KnowledgeChunk, KnowledgeRecord


OFFICIAL_DOMAINS = {
    "support.apple.com",
    "apple.com.cn",
    "www.apple.com.cn",
    "support.lenovo.com.cn",
    "consumerservice.lenovo.com.cn",
    "www.lenovo.com.cn",
    "lenovo.com.cn",
    "download.lenovo.com",
}


class KnowledgeSourceError(ValueError):
    """Raised when a curated source fails validation."""


def _validate_record(raw: object, path: Path) -> KnowledgeRecord:
    if not isinstance(raw, dict):
        raise KnowledgeSourceError(f"{path}: each record must be an object")
    try:
        record = KnowledgeRecord.from_mapping(raw)
    except ValueError as exc:
        raise KnowledgeSourceError(f"{path}: {exc}") from exc
    domain = (urlparse(record.source_url).hostname or "").lower()
    if domain not in OFFICIAL_DOMAINS:
        raise KnowledgeSourceError(f"{path}: source_url is not an allowed official domain")
    if record.locale != "zh-CN":
        raise KnowledgeSourceError(f"{path}: locale must be zh-CN")
    return record


def load_records(paths: list[Path] | tuple[Path, ...]) -> list[KnowledgeRecord]:
    records: list[KnowledgeRecord] = []
    seen: set[str] = set()
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise KnowledgeSourceError(f"unable to read {path}: {exc}") from exc
        raw_records = payload.get("records") if isinstance(payload, dict) else None
        if not isinstance(raw_records, list):
            raise KnowledgeSourceError(f"{path}: top-level records must be a list")
        for raw in raw_records:
            record = _validate_record(raw, path)
            if record.record_id in seen:
                raise KnowledgeSourceError(f"duplicate record id: {record.record_id}")
            seen.add(record.record_id)
            records.append(record)
    return records


def _paragraph_units(content: str, hard_limit: int = 650) -> list[str]:
    units: list[str] = []
    for paragraph in (part.strip() for part in content.split("\n\n")):
        if not paragraph:
            continue
        if len(paragraph) <= hard_limit:
            units.append(paragraph)
            continue
        for start in range(0, len(paragraph), hard_limit):
            units.append(paragraph[start : start + hard_limit])
    return units


def split_record(
    record: KnowledgeRecord,
    *,
    target_chars: int = 550,
    overlap_chars: int = 80,
) -> list[KnowledgeChunk]:
    if target_chars <= 0 or overlap_chars < 0 or overlap_chars >= target_chars:
        raise ValueError("invalid chunk sizes")
    units = _paragraph_units(record.content, hard_limit=min(650, target_chars + 100))
    if not units:
        return []
    texts: list[str] = []
    current = ""
    for unit in units:
        candidate = unit if not current else f"{current}\n\n{unit}"
        if current and len(candidate) > target_chars:
            texts.append(current)
            overlap = current[-overlap_chars:] if overlap_chars else ""
            current = f"{overlap}\n\n{unit}" if overlap else unit
        else:
            current = candidate
    if current:
        texts.append(current)

    chunks: list[KnowledgeChunk] = []
    for index, text in enumerate(texts):
        digest = hashlib.sha256(
            f"{record.record_id}\0{index}\0{text}".encode("utf-8")
        ).hexdigest()[:16]
        chunks.append(
            KnowledgeChunk(
                chunk_id=f"{record.record_id}-{digest}",
                record_id=record.record_id,
                brand=record.brand,
                product=record.product,
                topic=record.topic,
                title=record.title,
                content=text,
                source_url=record.source_url,
                source_title=record.source_title,
                locale=record.locale,
                jurisdiction=record.jurisdiction,
                retrieved_at=record.retrieved_at,
                keywords=record.keywords,
                chunk_index=index,
            )
        )
    return chunks


def load_chunks(paths: list[Path] | tuple[Path, ...]) -> list[KnowledgeChunk]:
    return [chunk for record in load_records(paths) for chunk in split_record(record)]
