# Tavily Web Fallback Design

## Goal

When the local knowledge base has no result at or above its configured relevance
threshold, search trusted Apple or Lenovo web sources through Tavily and use those
results as transient, cited evidence for the existing answer generator.

## Trigger Policy

Local Chroma retrieval always runs first. Web search runs only when all locally
retrieved chunks are rejected by `RETRIEVAL_MIN_SCORE`, web search is enabled, a
Tavily key is configured, and the query is within the supported Apple/iPhone or
Lenovo/Legion scope. A successful local result suppresses web search.

Version one does not search the web merely because a question is recent, and it does
not combine weak local evidence with web evidence. These refinements can be added
after the fallback path is measured.

## Trusted Sources

Tavily receives an `include_domains` allowlist. Apple queries may use Apple and Apple
Support domains; Lenovo queries may use Lenovo and Lenovo Support domains. Returned
URLs are independently validated as HTTPS and must match an allowed domain or its
subdomains. Redirects or results outside the allowlist are discarded.

The implementation consumes Tavily's extracted result content rather than fetching
arbitrary returned URLs itself. This avoids adding an SSRF-capable general HTTP
fetcher. At most three results are accepted per request.

## Components

`knowledge/web_search.py` defines a Tavily client with a small `search(query, brand)`
interface. It owns authentication, timeout handling, response validation, domain
validation, and conversion of accepted results into transient `RetrievalResult`
objects. It never writes results to Chroma.

`KnowledgeService` accepts an optional web-search dependency. Its existing local
filtering and source deduplication run first; when no local evidence survives, it
calls the web-search dependency and builds citations through the same evidence path.

`Settings` gains enablement, provider, API-key, timeout, and maximum-result fields.
Application assembly creates the Tavily client only when explicitly enabled. The key
is read from `.env`, redacted from `Settings.__repr__`, and never returned by an API.

## Error Handling

Timeouts, non-2xx responses, invalid JSON, malformed results, and an exhausted Tavily
quota produce an empty web result rather than failing the chat request. The existing
no-evidence support response remains the final fallback. Logs record only the error
type and provider, never the API key or authorization header.

## Answer and Citations

Accepted web evidence uses the current context builder and numbered citations. The
answer prompt continues to forbid unsupported claims. Users see the official page
title and URL. Tavily-generated answers are not trusted directly; only validated
search result snippets become evidence.

## Tests and Verification

Tests cover settings and key redaction, the local-first/no-search path, the
no-local-result search path, provider failure fallback, official-domain validation,
HTTPS enforcement, result limits, citations, and application assembly. No automated
test spends Tavily credits. After unit tests pass, one explicit live query verifies
the configured key and an Apple official result, then the running application is
tested with a question missing from local knowledge.

## Scope

This version has no general-purpose crawler, browser automation, search-result
persistence, cache, billing automation, or non-official web domains. It does not
change the supported product scope or modify the user's existing documentation work.
