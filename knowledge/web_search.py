"""Trusted Tavily search adapter for transient official web evidence."""

from __future__ import annotations

import hashlib
import logging
from datetime import date
from typing import Any
from urllib.parse import urlparse

import requests

from .models import KnowledgeChunk, RetrievalResult


LOGGER = logging.getLogger(__name__)
TAVILY_SEARCH_URL = "https://api.tavily.com/search"
BRAND_DOMAINS = {
    "apple": ("apple.com", "apple.com.cn"),
    "lenovo": ("lenovo.com", "lenovo.com.cn"),
}


def _is_allowed_https_url(url: str, domains: tuple[str, ...] | None) -> bool:
    if len(url) > 2048 or "\\" in url or any(character.isspace() for character in url):
        return False
    try:
        parsed = urlparse(url)
        username = parsed.username
        password = parsed.password
        hostname = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if username is not None or password is not None:
        return False
    if parsed.scheme != "https" or not hostname:
        return False
    return domains is None or any(
        hostname == domain or hostname.endswith(f".{domain}") for domain in domains
    )


class TavilyWebSearch:
    def __init__(
        self,
        *,
        api_key: str,
        timeout: int,
        max_results: int,
        session: requests.Session | None = None,
    ) -> None:
        self.api_key = api_key
        self.timeout = timeout
        self.max_results = min(max(1, int(max_results)), 3)
        self.session = session or requests.Session()

    def search(self, query: str, brand: str | None) -> list[RetrievalResult]:
        domains = BRAND_DOMAINS.get(brand or "")
        try:
            request_payload: dict[str, Any] = {
                "query": query,
                "search_depth": "basic",
                "max_results": self.max_results,
                "include_answer": False,
                "include_raw_content": False,
            }
            if domains:
                request_payload["include_domains"] = list(domains)
            response = self.session.post(
                TAVILY_SEARCH_URL,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=request_payload,
                timeout=self.timeout,
            )
            response.raise_for_status()
            payload = response.json()
            raw_results = payload.get("results", [])
            if not isinstance(raw_results, list):
                raise ValueError("Tavily results must be a list")
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            LOGGER.warning("Tavily web search unavailable: %s", type(exc).__name__)
            return []

        results: list[RetrievalResult] = []
        for raw in raw_results:
            if len(results) >= self.max_results:
                break
            if not isinstance(raw, dict):
                continue
            raw_title = raw.get("title")
            raw_url = raw.get("url")
            raw_content = raw.get("content")
            if not all(isinstance(value, str) for value in (raw_title, raw_url, raw_content)):
                continue
            title = raw_title.strip()[:300]
            url = raw_url.strip()
            content = raw_content.strip()[:4000]
            if not title or not content or not _is_allowed_https_url(url, domains):
                continue
            try:
                score = min(1.0, max(0.0, float(raw.get("score", 0.5))))
            except (TypeError, ValueError):
                score = 0.5
            digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
            product = "iphone" if brand == "apple" else "legion" if brand == "lenovo" else "phone"
            chunk = KnowledgeChunk(
                chunk_id=f"web-{digest}",
                record_id=f"web-{digest}",
                brand=brand or "web",
                product=product,
                topic="web_search",
                title=title,
                content=content,
                source_url=url,
                source_title=title,
                locale="zh-CN",
                jurisdiction="中国大陆",
                retrieved_at=date.today().isoformat(),
                keywords=("联网搜索",),
                chunk_index=0,
            )
            results.append(RetrievalResult(chunk=chunk, score=score))
        return results
