import json
from pathlib import Path

import pytest

from knowledge.source_loader import KnowledgeSourceError, load_records, split_record


def _record(**overrides):
    base = {
        "id": "apple-battery",
        "brand": "apple",
        "product": "iphone",
        "topic": "battery",
        "title": "iPhone 电池与充电",
        "content": "先检查充电线和电源适配器。\n\n如果设备过热，请等待设备降温后再充电。",
        "source_url": "https://support.apple.com/zh-cn/guide/iphone/example",
        "source_title": "iPhone 使用手册",
        "locale": "zh-CN",
        "jurisdiction": "中国大陆",
        "retrieved_at": "2026-07-13",
        "keywords": ["电池", "充电"],
    }
    base.update(overrides)
    return base


def test_load_records_preserves_metadata(tmp_path):
    path = tmp_path / "source.json"
    path.write_text(json.dumps({"records": [_record()]}, ensure_ascii=False), encoding="utf-8")

    records = load_records([path])

    assert len(records) == 1
    assert records[0].brand == "apple"
    assert records[0].keywords == ("电池", "充电")
    assert records[0].source_url.startswith("https://support.apple.com/")


def test_load_records_rejects_missing_fields(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"records": [_record(title=None)]}), encoding="utf-8")

    with pytest.raises(KnowledgeSourceError, match="title"):
        load_records([path])


def test_load_records_rejects_non_official_domain(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps({"records": [_record(source_url="https://example.com/post")]}, ensure_ascii=False),
        encoding="utf-8",
    )

    with pytest.raises(KnowledgeSourceError, match="official domain"):
        load_records([path])


def test_short_record_yields_one_stable_chunk():
    record = load_records_from_dict(_record())

    first = split_record(record, target_chars=500, overlap_chars=80)
    second = split_record(record, target_chars=500, overlap_chars=80)

    assert first == second
    assert len(first) == 1
    assert first[0].chunk_id.startswith("apple-battery-")
    assert first[0].brand == "apple"


def test_long_record_is_split_without_dropping_text():
    paragraphs = [f"第{i}段" + ("内容" * 90) for i in range(8)]
    record = load_records_from_dict(_record(content="\n\n".join(paragraphs)))

    chunks = split_record(record, target_chars=500, overlap_chars=50)

    assert len(chunks) >= 3
    assert all(len(chunk.content) <= 700 for chunk in chunks)
    assert all(chunk.source_title == "iPhone 使用手册" for chunk in chunks)
    for paragraph in paragraphs:
        assert paragraph in "\n".join(chunk.content for chunk in chunks)


def load_records_from_dict(record):
    from knowledge.models import KnowledgeRecord

    return KnowledgeRecord.from_mapping(record)
