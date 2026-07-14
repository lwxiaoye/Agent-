"""Retrieval policy, context assembly, citations, and safe fallback answers."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .models import RetrievalResult


APPLE_SUPPORT = "https://support.apple.com/zh-cn/contact"
LENOVO_SUPPORT = "https://support.lenovo.com.cn/"
LOGGER = logging.getLogger(__name__)
APPLE_WEB_ZH_TERMS = (
    "手机",
    "型号",
    "支持",
    "维修",
    "保修",
    "售后",
    "电池",
    "充电",
    "系统",
    "账户",
    "面容",
)
APPLE_WEB_EN_TERMS = (
    "iphone",
    "ios",
    "face id",
    "apple id",
    "icloud",
    "support",
    "repair",
    "warranty",
    "phone",
    "model",
    "battery",
    "charging",
    "camera",
    "screen",
)
LENOVO_WEB_ZH_TERMS = (
    "拯救者",
    "电脑",
    "笔记本",
    "型号",
    "支持",
    "维修",
    "保修",
    "售后",
    "驱动",
    "电池",
    "摄像头",
)
LENOVO_WEB_EN_TERMS = (
    "legion",
    "support",
    "repair",
    "warranty",
    "computer",
    "laptop",
    "notebook",
    "model",
    "driver",
    "battery",
    "webcam",
    "camera",
    "screen",
)
TECHNICAL_ZH_TERMS = (
    "无法",
    "不能",
    "故障",
    "蓝屏",
    "充不进",
    "不开机",
    "开不了机",
    "网络",
    "过热",
    "发热",
)
TECHNICAL_EN_TERMS = (
    "not working",
    "won't turn on",
    "will not turn on",
    "cannot turn on",
    "can't turn on",
    "overheating",
    "overheats",
    "error",
    "failed",
    "failure",
    "issue",
    "problem",
)
APPLE_NON_DEVICE_ZH_TERMS = (
    "水果",
    "果汁",
    "果树",
    "食用",
    "吃",
)


@dataclass(frozen=True)
class Citation:
    number: int
    title: str
    url: str
    brand: str


@dataclass(frozen=True)
class SearchOutcome:
    query: str
    brand: str | None
    results: tuple[RetrievalResult, ...]
    citations: tuple[Citation, ...]


def detect_brand(query: str) -> str | None:
    normalized = query.lower()
    apple_device_phrase = any(
        token in normalized for token in ("苹果手机", "苹果 手机")
    )
    apple_non_device_context = any(
        token in normalized for token in APPLE_NON_DEVICE_ZH_TERMS
    )
    if (
        apple_device_phrase
        or (
            "苹果" in normalized
            and not apple_non_device_context
            and (
                is_technical_support_query(query)
                or _contains_any_term(
                    normalized, APPLE_WEB_ZH_TERMS, APPLE_WEB_EN_TERMS
                )
            )
        )
        or re.search(r"(?<![a-z])(?:iphone|ios)(?![a-z])", normalized)
        or (
            re.search(r"(?<![a-z])apple(?![a-z])", normalized)
            and _contains_any_term(
                normalized, APPLE_WEB_ZH_TERMS, APPLE_WEB_EN_TERMS
            )
        )
    ):
        return "apple"
    if (
        any(token in normalized for token in ("拯救者", "联想电脑", "联想 笔记本"))
        or (
            "联想" in normalized
            and (
                is_technical_support_query(query)
                or _contains_any_term(
                    normalized, LENOVO_WEB_ZH_TERMS, LENOVO_WEB_EN_TERMS
                )
            )
        )
        or re.search(
        r"(?<![a-z])(?:legion|lenovo)(?![a-z])", normalized
        )
    ):
        return "lenovo"
    return None


def _contains_english_term(text: str, term: str) -> bool:
    pattern = re.escape(term).replace(r"\ ", r"\s+")
    return re.search(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", text) is not None


def _contains_any_term(
    text: str,
    zh_terms: tuple[str, ...],
    en_terms: tuple[str, ...],
) -> bool:
    return any(term in text for term in zh_terms) or any(
        _contains_english_term(text, term) for term in en_terms
    )


def is_technical_support_query(query: str) -> bool:
    normalized = query.lower()
    return _contains_any_term(
        normalized,
        TECHNICAL_ZH_TERMS,
        TECHNICAL_EN_TERMS,
    )


def _is_web_search_eligible(query: str, brand: str | None) -> bool:
    normalized = query.lower()
    if brand == "apple":
        return is_technical_support_query(query) or _contains_any_term(
            normalized, APPLE_WEB_ZH_TERMS, APPLE_WEB_EN_TERMS
        )
    if brand == "lenovo":
        return is_technical_support_query(query) or _contains_any_term(
            normalized, LENOVO_WEB_ZH_TERMS, LENOVO_WEB_EN_TERMS
        )
    return False


class KnowledgeService:
    def __init__(
        self,
        repository,
        *,
        top_k: int,
        min_score: float,
        max_context_chars: int = 6000,
        web_search=None,
    ):
        self.repository = repository
        self.top_k = top_k
        self.min_score = min_score
        self.max_context_chars = max_context_chars
        self.web_search = web_search

    def search(self, query: str) -> SearchOutcome:
        brand = detect_brand(query)
        raw = self.repository.search(query, top_k=self.top_k, brand=brand)
        accepted = [result for result in raw if result.score >= self.min_score]
        if (
            not accepted
            and self.web_search is not None
            and _is_web_search_eligible(query, brand)
        ):
            try:
                accepted = list(self.web_search.search(query, brand))
            except Exception as exc:
                LOGGER.warning("Web search fallback unavailable: %s", type(exc).__name__)
                accepted = []
        unique: list[RetrievalResult] = []
        seen_urls: set[str] = set()
        for result in sorted(accepted, key=lambda item: item.score, reverse=True):
            if result.chunk.source_url in seen_urls:
                continue
            seen_urls.add(result.chunk.source_url)
            unique.append(result)
        citations = tuple(
            Citation(index, result.chunk.source_title, result.chunk.source_url, result.chunk.brand)
            for index, result in enumerate(unique, start=1)
        )
        return SearchOutcome(query, brand, tuple(unique), citations)

    def build_context(self, outcome: SearchOutcome) -> str:
        parts: list[str] = []
        used = 0
        for citation, result in zip(outcome.citations, outcome.results):
            separator_size = 2 if parts else 0
            remaining = self.max_context_chars - used - separator_size
            if remaining <= 0:
                break
            prefix = f"[{citation.number}] {result.chunk.title}\n"
            suffix = f"\n来源：{citation.title} - {citation.url}"
            content_budget = remaining - len(prefix) - len(suffix)
            if content_budget < 0:
                if parts:
                    break
                part = (prefix + suffix)[:remaining]
            else:
                part = prefix + result.chunk.content[:content_budget] + suffix
            parts.append(part)
            used += separator_size + len(part)
        return "\n\n".join(parts)

    def build_fallback_answer(self, query: str, outcome: SearchOutcome) -> str:
        if not outcome.results:
            support = APPLE_SUPPORT if outcome.brand == "apple" else LENOVO_SUPPORT
            label = "Apple" if outcome.brand == "apple" else "联想"
            return (
                "知识库中暂时没有足够可靠的答案，我不会猜测具体售后结论。"
                f"请通过 {label} 官方支持继续确认：{support}"
            )
        lines = ["当前处于 Demo 降级模式，以下回答直接依据已检索的官方资料摘要："]
        for citation, result in zip(outcome.citations, outcome.results):
            lines.append(f"- {result.chunk.content} [{citation.number}]")
        lines.append("来源：")
        lines.extend(
            f"[{citation.number}] {citation.title} - {citation.url}"
            for citation in outcome.citations
        )
        return "\n".join(lines)
