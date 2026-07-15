"""Bounded, read-only Skill handlers used by the chat orchestrator."""

from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

from skills_runtime.contracts import SkillEvidence, SkillExecution


OFFICIAL_PHONE_DOMAINS = (
    "apple.com",
    "apple.com.cn",
    "mi.com",
    "xiaomi.com",
    "huawei.com",
    "honor.com",
    "oppo.com",
    "vivo.com",
    "oneplus.com",
    "realme.com",
    "meizu.com",
    "samsung.com",
)


def _is_official(url: str) -> bool:
    hostname = (urlparse(url).hostname or "").lower().rstrip(".")
    return any(hostname == domain or hostname.endswith(f".{domain}") for domain in OFFICIAL_PHONE_DOMAINS)


def _query(arguments: dict[str, object]) -> str | None:
    if set(arguments) != {"query"} or not isinstance(arguments.get("query"), str):
        return None
    query = arguments["query"].strip()
    return query if 1 <= len(query) <= 300 else None


def _evidence(
    results, *, title_prefix: str = "", trust: str | None = None
) -> tuple[SkillEvidence, ...]:
    seen_urls: set[str] = set()
    items: list[SkillEvidence] = []
    for result in results:
        if len(items) == 3:
            break
        chunk = result.chunk
        if chunk.source_url in seen_urls:
            continue
        seen_urls.add(chunk.source_url)
        items.append(
            SkillEvidence(
                title=f"{title_prefix} · {chunk.title}" if title_prefix else chunk.title,
                url=chunk.source_url,
                content=chunk.content[:4_000],
                trust=trust or ("official" if _is_official(chunk.source_url) else "web"),
                retrieved_at=chunk.retrieved_at or date.today().isoformat(),
            )
        )
    return tuple(items)


def web_search(arguments: dict[str, object], *, provider) -> SkillExecution:
    """Return bounded public web evidence without raising provider details."""

    query = _query(arguments)
    if query is None:
        return SkillExecution(status="invalid", diagnostic="invalid_arguments")
    try:
        return SkillExecution.ok(_evidence(provider.search(query, None)))
    except Exception:
        return SkillExecution.unavailable("search_unavailable")


def knowledge_search(arguments: dict[str, object], *, knowledge) -> SkillExecution:
    """Return bounded citations from the local curated knowledge repository."""

    query = _query(arguments)
    if query is None:
        return SkillExecution(status="invalid", diagnostic="invalid_arguments")
    try:
        outcome = knowledge.search(query)
        return SkillExecution.ok(_evidence(outcome.results, trust="local"))
    except Exception:
        return SkillExecution.unavailable("knowledge_unavailable")


def phone_compare(arguments: dict[str, object], *, provider) -> SkillExecution:
    """Fetch separate evidence for exactly two distinct requested model names."""

    if set(arguments) != {"left_model", "right_model"}:
        return SkillExecution(status="invalid", diagnostic="invalid_arguments")
    left = arguments.get("left_model")
    right = arguments.get("right_model")
    if not isinstance(left, str) or not isinstance(right, str):
        return SkillExecution(status="invalid", diagnostic="invalid_arguments")
    left, right = left.strip(), right.strip()
    if not (1 <= len(left) <= 120 and 1 <= len(right) <= 120) or left.casefold() == right.casefold():
        return SkillExecution(status="invalid", diagnostic="invalid_arguments")
    try:
        return SkillExecution.ok(
            _evidence(provider.search(left, None), title_prefix=left)
            + _evidence(provider.search(right, None), title_prefix=right)
        )
    except Exception:
        return SkillExecution.unavailable("search_unavailable")
