"""Structured web search: self-hosted SearXNG, keyed Brave API, DuckDuckGo HTML fallback."""

from __future__ import annotations

import logging
import re
from html import unescape
from html.parser import HTMLParser
from time import monotonic, perf_counter
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from app.core.config import settings
from app.execution.tools.base import ToolRegistry
from app.execution.tools.cache import get_cached, set_cached
from app.execution.tools.contracts import SourceMetadata, failure_result, success_result
from app.execution.tools.network_policy import MAX_TRANSIENT_ATTEMPTS, transient_backoff


SEARCH_URL = "https://html.duckduckgo.com/html/"
BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
_MARKUP = re.compile(r"<[^>]+>")
logger = logging.getLogger(__name__)
SEARCH_TIMEOUT = (5, 12)
MAX_SEARCH_RESPONSE_BYTES = 2 * 1024 * 1024
# DuckDuckGo keeps refusing an IP (HTTP 202/429) for minutes once it starts; asking again only
# extends the refusal, so the provider is paused and searches fail fast until the pause ends.
DDG_PAUSE_SECONDS = 300
DDG_REFUSAL_STATUSES = {202, 429}
_ddg_paused_until = 0.0


class WebSearchInput(BaseModel):
    query: str = Field(min_length=2, max_length=500, description="The query string to search on the web.")
    max_results: int = Field(default=5, ge=1, le=10, description="Maximum number of search results.")


class DuckDuckGoResultParser(HTMLParser):
    """Parse result cards without relying on brittle regular expressions."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._result_depth = 0
        self._current: dict[str, str] | None = None
        self._active_field: str | None = None
        self._active_text: list[str] = []
        self._active_href: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = {key.lower(): value or "" for key, value in attrs}
        classes = set(attrs_map.get("class", "").split())

        if tag == "div" and ("result" in classes or "result__body" in classes) and self._current is None:
            self._current = {}
            self._result_depth = 1
            return
        if self._current is None:
            return
        if tag == "div" and self._result_depth:
            self._result_depth += 1

        if tag == "a":
            if "result__a" in classes:
                self._active_field = "title"
            elif "result__url" in classes:
                self._active_field = "url"
            elif "result__snippet" in classes:
                self._active_field = "snippet"
            else:
                self._active_field = None
            self._active_text = []
            self._active_href = attrs_map.get("href", "")

    def handle_endtag(self, tag: str) -> None:
        if self._current is None:
            return
        if tag == "a" and self._active_field:
            value = self._active_href if self._active_field == "url" and self._active_href else self._clean_text(" ".join(self._active_text))
            if value:
                self._current[self._active_field] = value
            self._active_field = None
            self._active_text = []
            self._active_href = ""
        elif tag == "div" and self._result_depth:
            self._result_depth -= 1
            if self._result_depth == 0:
                if not self._current.get("title") and self._current.get("snippet"):
                    self._current["title"] = self._current["snippet"][:200]
                if self._current.get("title") and self._current.get("url"):
                    self.results.append(self._current)
                self._current = None

    def handle_data(self, data: str) -> None:
        if self._current is not None and self._active_field:
            self._active_text.append(data)

    @staticmethod
    def _clean_text(value: str) -> str:
        return " ".join(unescape(value).split())


def _resolve_result_url(raw_url: str) -> str:
    """Resolve DuckDuckGo redirect links to their original destination."""

    candidate = urljoin(SEARCH_URL, raw_url)
    parsed = urlparse(candidate)
    target = parse_qs(parsed.query).get("uddg", [None])[0]
    return target or candidate


def _parse_results(html: str, max_results: int) -> list[dict[str, str | int]]:
    parser = DuckDuckGoResultParser()
    parser.feed(html)
    normalized: list[dict[str, str | int]] = []
    seen_urls: set[str] = set()
    for result in parser.results:
        url = _resolve_result_url(result["url"])
        if url in seen_urls or not url.startswith(("http://", "https://")):
            continue
        seen_urls.add(url)
        normalized.append(
            {
                "rank": len(normalized) + 1,
                "title": result["title"],
                "url": url,
                "snippet": result.get("snippet", ""),
            }
        )
        if len(normalized) >= max_results:
            break
    return normalized


def _brave_results(query: str, max_results: int) -> list[dict[str, str | int]]:
    """Return ranked Brave results, or nothing so the caller can fall back to DuckDuckGo."""

    try:
        response = requests.get(
            BRAVE_SEARCH_URL,
            headers={"X-Subscription-Token": settings.BRAVE_SEARCH_API_KEY, "Accept": "application/json"},
            params={"q": query, "count": max_results},
            timeout=SEARCH_TIMEOUT,
        )
        if response.status_code != 200:
            return []
        records = response.json().get("web", {}).get("results", [])
    except (requests.RequestException, ValueError, AttributeError):
        return []
    return _ranked(records, "description", max_results)


def _searxng_results(query: str, max_results: int) -> list[dict[str, str | int]]:
    """Return ranked SearXNG results, or nothing so the caller can use the next provider."""

    endpoint = settings.SEARXNG_BASE_URL.rstrip("/") + "/search"
    try:
        response = requests.get(
            endpoint,
            params={"q": query, "format": "json"},
            timeout=SEARCH_TIMEOUT,
        )
        if response.status_code != 200:
            return []
        records = response.json().get("results", [])
    except (requests.RequestException, ValueError, AttributeError):
        return []
    return _ranked(records, "content", max_results)


def _ranked(records: object, snippet_key: str, max_results: int) -> list[dict[str, str | int]]:
    normalized: list[dict[str, str | int]] = []
    for record in records if isinstance(records, list) else []:
        url = str(record.get("url") or "") if isinstance(record, dict) else ""
        if not url.startswith(("http://", "https://")):
            continue
        normalized.append({
            "rank": len(normalized) + 1,
            "title": unescape(_MARKUP.sub("", str(record.get("title") or ""))),
            "url": url,
            "snippet": unescape(_MARKUP.sub("", str(record.get(snippet_key) or ""))),
        })
    return normalized[:max_results]


def _ddg_refused(retry_after: int, started: float, status_code: int | None = None) -> str:
    return failure_result(
        "http_error",
        code="search_rate_limited",
        message=(
            f"DuckDuckGo is refusing searches from this server; searching pauses for about {retry_after}s. "
            "Set SEARXNG_BASE_URL or BRAVE_SEARCH_API_KEY for dependable search."
        ),
        retryable=True,
        tool_name="web_search",
        source=SourceMetadata(requested_url=SEARCH_URL, final_url=SEARCH_URL, status_code=status_code),
        metadata={"duration_ms": round((perf_counter() - started) * 1000), "retry_after_seconds": retry_after},
    ).to_json()


@ToolRegistry.register_tool(name="web_search")
@tool("web_search", args_schema=WebSearchInput)
def web_search(query: str, max_results: int = 5) -> str:
    """Search the web and return ranked, cited result records as JSON."""

    started = perf_counter()
    normalized_query = " ".join(str(query or "").split())
    if len(normalized_query) < 2:
        return failure_result(
            "invalid_input",
            code="query_too_short",
            message="Search query must contain at least two non-whitespace characters.",
            tool_name="web_search",
        ).to_json()

    cache_key = f"web_search:{normalized_query.lower()}:{max_results}"
    cached_result = get_cached(cache_key)
    if isinstance(cached_result, str):
        return cached_result

    # Configured providers first, in order; DuckDuckGo stays the keyless fallback.
    searxng_endpoint = (
        settings.SEARXNG_BASE_URL.rstrip("/") + "/search" if settings.SEARXNG_BASE_URL else ""
    )
    for configured, fetch, endpoint, parser in (
        (bool(settings.SEARXNG_BASE_URL), _searxng_results, searxng_endpoint, "agentflow_searxng_v1"),
        (bool(settings.BRAVE_SEARCH_API_KEY), _brave_results, BRAVE_SEARCH_URL, "agentflow_brave_api_v1"),
    ):
        if not configured:
            continue
        provider_results = fetch(normalized_query, max_results)
        if provider_results:
            result = success_result(
                {"query": normalized_query, "results": provider_results},
                tool_name="web_search",
                source=SourceMetadata(requested_url=endpoint, final_url=endpoint, status_code=200,
                                      content_type="application/json"),
                metadata={
                    "duration_ms": round((perf_counter() - started) * 1000),
                    "result_count": len(provider_results),
                    "parser": parser,
                },
            ).to_json()
            set_cached(cache_key, result)
            return result
        logger.warning("Search provider %s returned no results; trying the next provider.", parser)

    global _ddg_paused_until
    if monotonic() < _ddg_paused_until:
        return _ddg_refused(round(_ddg_paused_until - monotonic()), started)

    headers = {
        "User-Agent": "Mozilla/5.0 AgentFlowWebSearch/2.0",
        "Accept": "text/html,application/xhtml+xml",
    }
    try:
        for attempt in range(MAX_TRANSIENT_ATTEMPTS):
            try:
                response = requests.post(
                    SEARCH_URL,
                    headers=headers,
                    data={"q": normalized_query},
                    timeout=SEARCH_TIMEOUT,
                )
                status_code = getattr(response, "status_code", None)
                transient_status = (
                    status_code in {408, 425}
                    or (isinstance(status_code, int) and status_code >= 500)
                )
                if transient_status and attempt < MAX_TRANSIENT_ATTEMPTS - 1:
                    transient_backoff(attempt)
                    continue
                break
            except (requests.Timeout, requests.ConnectionError):
                if attempt == MAX_TRANSIENT_ATTEMPTS - 1:
                    raise
                transient_backoff(attempt)
    except requests.Timeout:
        return failure_result(
            "timeout",
            code="search_timeout",
            message="Timed out while fetching search results.",
            retryable=True,
            tool_name="web_search",
            source=SourceMetadata(requested_url=SEARCH_URL),
            metadata={"duration_ms": round((perf_counter() - started) * 1000)},
        ).to_json()
    except requests.RequestException as exc:
        return failure_result(
            "http_error",
            code="search_request_failed",
            message=str(exc),
            retryable=True,
            tool_name="web_search",
            source=SourceMetadata(requested_url=SEARCH_URL),
            metadata={"duration_ms": round((perf_counter() - started) * 1000)},
        ).to_json()

    status_code = getattr(response, "status_code", None)
    if status_code in DDG_REFUSAL_STATUSES:
        _ddg_paused_until = monotonic() + DDG_PAUSE_SECONDS
        return _ddg_refused(DDG_PAUSE_SECONDS, started, status_code)
    source = SourceMetadata(
        requested_url=SEARCH_URL,
        final_url=SEARCH_URL,
        status_code=status_code if isinstance(status_code, int) else None,
        content_type="text/html",
    )
    if not isinstance(status_code, int) or status_code < 200 or status_code >= 300:
        retryable = status_code in {408, 425} or (isinstance(status_code, int) and status_code >= 500)
        return failure_result(
            "http_error",
            code="unexpected_search_status",
            message=f"Search provider returned HTTP status {status_code}.",
            retryable=retryable,
            tool_name="web_search",
            source=source,
            metadata={"duration_ms": round((perf_counter() - started) * 1000)},
        ).to_json()

    raw_content = getattr(response, "content", None)
    if isinstance(raw_content, bytes) and len(raw_content) > MAX_SEARCH_RESPONSE_BYTES:
        return failure_result(
            "blocked",
            code="search_response_too_large",
            message=f"Search response exceeds the {MAX_SEARCH_RESPONSE_BYTES} byte limit.",
            tool_name="web_search",
            source=source,
            metadata={"duration_ms": round((perf_counter() - started) * 1000)},
        ).to_json()

    try:
        results = _parse_results(getattr(response, "text", ""), max_results)
    except Exception as exc:
        return failure_result(
            "parse_error",
            code="search_parse_failed",
            message=str(exc),
            tool_name="web_search",
            source=source,
            metadata={"duration_ms": round((perf_counter() - started) * 1000)},
        ).to_json()

    metadata = {
        "duration_ms": round((perf_counter() - started) * 1000),
        "result_count": len(results),
        "parser": "agentflow_duckduckgo_html_v2",
    }
    if not results:
        return failure_result(
            "empty",
            code="no_search_results",
            message="The search provider returned no parseable results.",
            tool_name="web_search",
            source=source,
            metadata=metadata,
        ).model_copy(update={"data": {"query": normalized_query, "results": []}}).to_json()

    result = success_result(
        {"query": normalized_query, "results": results},
        tool_name="web_search",
        source=source,
        metadata=metadata,
    ).to_json()
    set_cached(cache_key, result)
    return result
