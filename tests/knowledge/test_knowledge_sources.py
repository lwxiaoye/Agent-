from collections import Counter, defaultdict
from pathlib import Path

from knowledge.source_loader import load_records


SOURCE_DIR = Path(__file__).parents[2] / "knowledge" / "sources"
REQUIRED_TOPICS = {
    "setup",
    "battery",
    "network",
    "updates",
    "recovery",
    "warranty",
    "repair",
    "backup",
}


def test_corpus_has_required_brands_volume_and_topics():
    records = load_records(
        [SOURCE_DIR / "apple_iphone_zh_cn.json", SOURCE_DIR / "lenovo_legion_zh_cn.json"]
    )
    counts = Counter(record.brand for record in records)
    topics = defaultdict(set)
    for record in records:
        topics[record.brand].add(record.topic)

    assert counts["apple"] >= 12
    assert counts["lenovo"] >= 12
    assert REQUIRED_TOPICS <= topics["apple"]
    assert REQUIRED_TOPICS <= topics["lenovo"]


def test_corpus_metadata_is_complete_and_unique():
    records = load_records(
        [SOURCE_DIR / "apple_iphone_zh_cn.json", SOURCE_DIR / "lenovo_legion_zh_cn.json"]
    )

    assert len({record.record_id for record in records}) == len(records)
    assert all(record.locale == "zh-CN" for record in records)
    assert all(record.jurisdiction == "中国大陆" for record in records)
    assert all(record.retrieved_at == "2026-07-13" for record in records)
    assert all(record.source_url.startswith("https://") for record in records)


def test_manifest_matches_source_record_counts():
    import json

    manifest = json.loads((SOURCE_DIR / "manifest.json").read_text(encoding="utf-8"))
    apple = load_records([SOURCE_DIR / "apple_iphone_zh_cn.json"])
    lenovo = load_records([SOURCE_DIR / "lenovo_legion_zh_cn.json"])

    assert manifest["corpus_version"] == "2026.07.13"
    assert manifest["files"]["apple_iphone_zh_cn.json"]["record_count"] == len(apple)
    assert manifest["files"]["lenovo_legion_zh_cn.json"]["record_count"] == len(lenovo)
