# Tavily Web Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Search trusted official web sources through Tavily only when local knowledge has no accepted evidence.

**Architecture:** A focused Tavily client validates configuration, provider responses, HTTPS URLs, and official domains, returning transient retrieval evidence. `KnowledgeService` remains local-first and invokes the optional client only after local threshold filtering yields nothing.

**Tech Stack:** Python 3.11, requests, Tavily REST API, Flask, pytest

---

## File Structure

- `knowledge/web_search.py`: Tavily HTTP client, allowlists, response validation, transient evidence conversion.
- `knowledge/service.py`: local-first fallback orchestration.
- `settings.py`: search configuration and secret redaction.
- `app_factory.py`: optional Tavily client assembly.
- `.env.example`: non-secret configuration example.
- `tests/knowledge/test_web_search.py`: provider and security behavior.
- `tests/knowledge/test_service.py`: local-first and fallback policy.
- `tests/test_settings.py`: parsing, validation, and redaction.
- `tests/test_api.py`: application assembly wiring.

### Task 1: Web Search Settings

**Files:** `tests/test_settings.py`, `settings.py`, `.env.example`

- [ ] Add failing tests asserting disabled defaults, enabled-mode key/provider validation, positive timeout/result limits, and API-key redaction.
- [ ] Run `python -m pytest tests/test_settings.py -q`; expect missing attributes or validation failures.
- [ ] Add `web_search_enabled`, `web_search_provider`, `tavily_api_key`, `web_search_timeout`, and `web_search_max_results`; validate Tavily-only configuration and redact the key in `__repr__`.
- [ ] Add safe example values without a real key to `.env.example`.
- [ ] Re-run settings tests; expect PASS.

### Task 2: Tavily Client

**Files:** `tests/knowledge/test_web_search.py`, `knowledge/web_search.py`

- [ ] Add failing tests with a fake requests session for Apple/Lenovo domain selection, bearer authentication, basic-search payload, HTTPS enforcement, subdomain allowlisting, malformed/outside-domain rejection, result limits, and request-failure empty fallback.
- [ ] Run `python -m pytest tests/knowledge/test_web_search.py -q`; expect import failure.
- [ ] Implement `TavilyWebSearch.search(query, brand)` using `POST https://api.tavily.com/search`, `include_domains`, `search_depth=basic`, no Tavily-generated answer, and transient `RetrievalResult` conversion.
- [ ] Catch `requests.RequestException`, JSON/shape errors, and log provider error types without secrets.
- [ ] Re-run client tests; expect PASS.

### Task 3: Local-First Policy

**Files:** `tests/knowledge/test_service.py`, `knowledge/service.py`

- [ ] Add failing tests proving accepted local evidence suppresses web search, empty/low-score local evidence invokes it once, web results receive citations, and provider failure preserves the empty fallback.
- [ ] Run `python -m pytest tests/knowledge/test_service.py -q`; expect constructor or call-count failures.
- [ ] Add optional `web_search` to `KnowledgeService`; after local filtering/deduplication, call it only when no local evidence remains and then deduplicate/limit its returned evidence through the same citation builder.
- [ ] Re-run service tests; expect PASS.

### Task 4: Application Assembly

**Files:** `tests/test_api.py`, `app_factory.py`

- [ ] Add failing tests proving enabled settings construct `TavilyWebSearch` with key, timeout, and result limit, while disabled settings pass no web client.
- [ ] Run the focused assembly tests; expect failure because no client is wired.
- [ ] Conditionally construct the Tavily client and pass it to `KnowledgeService`.
- [ ] Re-run assembly tests; expect PASS.

### Task 5: Verification

- [ ] Run all focused tests and then `python -m pytest -q`; require zero failures.
- [ ] Run `git diff --check`, confirm `.env` and its key are absent from tracked changes, and inspect `git status --short`.
- [ ] Make one direct Tavily basic-search request using the configured key, restrict it to Apple official domains, require at least one validated HTTPS official result, and print no key/header.
- [ ] Start the application with a temporary persistent Chroma directory, ask a supported question engineered to have no local match, and verify a cited official web result or inspect the retrieval evidence directly if answer synthesis is unavailable.
