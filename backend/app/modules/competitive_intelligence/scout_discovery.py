"""Code-owned, search-grounded Scout discovery for CI setup candidates.

The Scout does not call a model. It builds bounded ``web_search_batch`` queries from the
user prompt, then ranks and dedupes the returned domains deterministically. Candidates
carry ``web_search`` provenance so the UI can distinguish them from model memory or
owner-supplied URLs. Nothing here is persisted or approved.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urljoin, urlsplit

from app.execution.tools.base import ToolRegistry
from app.modules.competitive_intelligence.models import MyProduct, public_url
from app.modules.competitive_intelligence.setup_recommend import (
    ProductBrief,
    RecommendedProduct,
    RecommendedSource,
)
from app.shared.collection_scope import normalized_url, same_site
from app.shared.errors import DependencyUnavailableError

MAX_BATCH_QUERIES = 5
MAX_NAMED_QUERIES = 5
MAX_RESULTS_PER_QUERY = 5
MAX_PRODUCTS = 10
MAX_SOURCES_PER_DOMAIN = 5
MAX_TOOL_CALLS_PER_STAGE = 2
MAX_LISTICLES = 8

DIMENSION_QUERY_TERMS: dict[str, str] = {
    "pricing": "pricing page",
    "features": "features",
    "integrations": "integrations",
    "release_notes": "release notes",
}
# Local products rank for searches in the request's language ("iPOS bảng giá" finds ipos.vn, "iPOS pricing page"
# does not), while global ones rank for English; Scout searches English first and Vietnamese for the misses.
_VIETNAMESE = re.compile(r"[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]", re.IGNORECASE)
VIETNAMESE_QUERY_TERMS: dict[str, str] = {
    "pricing": "bảng giá",
    "features": "tính năng",
    "integrations": "tích hợp",
    "release_notes": "cập nhật mới",
}
# These sites host hundreds of products; "Apple Notes" on apple.com is not a site Scout can track.
_PLATFORM_DOMAINS = {"amazon.com", "apple.com", "facebook.com", "google.com", "meta.com", "microsoft.com"}
_SITE_PREFIXES = ("get", "try", "use", "join")
_SITE_SUFFIXES = ("app", "hq")
_DIMENSION_KEYWORDS: dict[str, tuple[str, ...]] = {
    # Vietnamese phrases avoid a bare "giá", which also appears in "đánh giá" (to review).
    "pricing": ("pricing", "price", "plans", "cost", "bảng giá", "giá của", "giá cả", "mức giá", "giá bán",
                "theo dõi giá", "so sánh giá", "gói cước"),
    "features": ("features", "feature", "capabilities", "functionality", "tính năng"),
    "integrations": ("integrations", "integration", "connectors", "tích hợp"),
    "release_notes": ("release notes", "releases", "changelog", "what's new", "cập nhật mới", "phiên bản mới"),
}
_GENERIC_CAPITALIZED = {
    "A", "An", "And", "Build", "Check", "Compare", "Competitor", "Competitors", "Find", "Focus", "Follow",
    "Help", "Hi", "Hello", "How", "I", "Keep", "Make", "Monitor", "My", "Need", "Our", "Plan", "Please",
    "Pricing", "Product", "Products", "Show", "Tell", "The", "They", "Track", "Tracking", "Use", "Want",
    "Watch", "We", "What", "Who", "Why",
    # Platforms and categories, not products.
    "AI", "Android", "App", "Chrome", "Linux", "Mac", "SaaS", "Web", "Windows",
    "API", "ATS", "B2B", "B2C", "CMS", "CRM", "ERP", "HR", "LMS", "POS", "SEO", "SMB", "URL", "URLs",
}
_STOPWORDS = {
    "about", "and", "are", "compare", "competitor", "competitors", "for", "from", "into",
    "make", "my", "of", "our", "please", "products", "that", "the", "their", "track",
    "want", "with",
}
_WORD = re.compile(r"[^\W\d_][\w&.+-]*")  # Any script, so "Tôi" stays one word instead of "T" + "i".
_OWN_PRODUCT = re.compile(
    r"\b(?i:i|we)(?i:'m|'re| am| are)?\s+(?i:make|making|build|building|built|run|running|sell|selling|own|develop|"
    r"developing|created?)\s+([A-Z][A-Za-z0-9&.+_-]*)")
_OWN_PRODUCT_VI = re.compile(
    r"(?i:tôi|mình|chúng tôi|bọn mình|em)\s+(?i:đang\s+)?(?i:làm|bán|phát triển|xây dựng|kinh doanh)\s+"
    r"([A-Z][A-Za-z0-9&.+_-]*)")
# "...a markdown app called Inkwell": the name follows the description instead of "I make".
_OWN_PRODUCT_CALLED = re.compile(r"\b(?i:called|named)\s+([A-Z][A-Za-z0-9&.+_-]*)")
# Editorial pages rank highly for competitor searches but are not products to track.
_ARTICLE_TITLE = re.compile(
    r"\b(?:best|top\s+\d+|\d+\s+top|alternatives?|vs\.?|versus|compared|comparison|reviews?|ranked|"
    r"tốt nhất|hàng đầu)\b", re.IGNORECASE)
_NAME_SEPARATOR = re.compile(r"\s*[:|]\s+|\s+[\u2013\u2014-]\s+")
_TRAILING_PAGE_WORD = re.compile(r"\s+(?:pricing|plans?|prices?|features?|integrations?)$", re.IGNORECASE)
_TOKEN = re.compile(r"[a-z0-9]+")
# The category in "I make NoteNest, a markdown note-taking app for Mac." -> "markdown note-taking app for Mac".
_CATEGORY = re.compile(r"\b(?:an?|the)\s+([^.;!?]{3,80}?)\s*(?:[.;!?]|$)", re.IGNORECASE)
# A product is the user's own only when the request says so ("I make", "our app", "tôi bán", "của mình").
# Measured: from "Track pricing of Notion and Obsidian." qwen3:8b made Notion the user's product.
_OWNERSHIP = re.compile(
    r"\b(?:i|we)(?:'m|'re| am| are)?\s+(?:make|making|build|building|built|run|running|sell|selling|own|"
    r"develop|developing|created?|launched)\b|\b(?:our|my)\s+(?:product|app|tool|startup|company|saas|platform|"
    r"software|service)\b|\b(?:called|named)\b|(?:tôi|mình|chúng tôi|bọn mình|em)\s+(?:đang\s+)?(?:làm|bán|"
    r"phát triển|xây dựng|có|kinh doanh)\b|của\s+(?:tôi|mình|chúng tôi)\b|\btên là\b", re.IGNORECASE)
MAX_OWN_PRODUCT_WORDS = 4
_HEADING = re.compile(r"^#{1,4}\s+(.+)$")
_LIST_NUMBER = re.compile(r"^(?:#?\d{1,2}(?:\.\d{1,2})*[.):]?|No\.\s*\d{1,2})\s+")
# Headings in "best X" articles that are sections, not products. Unverified names are dropped later anyway.
_SECTION_FIRST_WORDS = {
    "about", "alternatives", "are", "best", "bottom", "can", "comments", "comparison", "conclusion", "cons",
    "discover", "do", "does", "faq", "faqs", "features", "final", "frequently", "how", "integrations", "is", "key",
    "methodology", "more", "not", "other", "our", "overview", "pricing", "pros", "related", "requirements",
    "share", "should", "summary", "table", "the", "tl;dr", "tools", "top", "verdict", "what", "when", "where",
    "which", "who", "why", "worth",
}
# Templates and single forum threads mention a dimension without being the product's page for it.
_NOT_A_SOURCE_PATH = re.compile(r"/(?:templates?|t)/", re.IGNORECASE)
# What a page's URL says when it is the product's page for a dimension. Measured: Logseq, KiotViet and iPOS
# searches returned blog posts about other topics as their "pricing" or "features" page.
_DIMENSION_LINK: dict[str, re.Pattern[str]] = {
    "pricing": re.compile(r"pric|plans?\b|bang-gia|bảng-giá|goi-cuoc|gia-ban", re.IGNORECASE),
    "features": re.compile(r"features?|tinh-nang", re.IGNORECASE),
    "integrations": re.compile(r"integrations?|tich-hop|marketplace", re.IGNORECASE),
    "release_notes": re.compile(r"changelog|release|whats-new|cap-nhat", re.IGNORECASE),
}
MAX_HOME_LINKS = 3

SearchToolCaller = Callable[[list[str], int], Any | Awaitable[Any]]


# Common paths per dimension, tried on the competitor's own site before any web search.
SITE_PATHS: dict[str, tuple[str, ...]] = {
    "pricing": ("/pricing", "/plans", "/compare-plans", "/pricing-plans", "/premium"),
    "features": ("/features", "/product"),
    "integrations": ("/integrations", "/apps", "/marketplace"),
    "release_notes": ("/changelog", "/release-notes", "/releases", "/whats-new"),
}
_PRICING_TEXT = re.compile(
    r"[$€£¥₹₫]\s?\d|\d[\d.,]*\s?(?:USD|EUR|GBP|VND)\b|per (?:month|user|seat|member)|/mo\b|billed"
    # Vietnamese prices: "270.000 đ", "8.000đ". Bare "mỗi tháng" is not one (it is on home pages).
    r"|\d[\d.,]*\s?(?:đồng|vnđ|đ|₫)(?!\w)", re.IGNORECASE)

PageFetcher = Callable[[str], Awaitable[dict[str, Any] | None]]
BriefReader = Callable[[str], Awaitable[ProductBrief | None]]
# Model-driven competitor discovery: (own, description, local description, market, page_fetcher=, search=) ->
# (verified products, warnings). It raises when the worker fails or times out.
CompetitorAgent = Callable[..., Awaitable[tuple[list[RecommendedProduct], list[str]]]]


@dataclass(frozen=True)
class _Request:
    """What Scout searches for: the user's product, the rivals they named, the category and what to track."""

    prompt: str
    own: str | None
    named: list[str]
    category: str | None
    dimensions: list[str]
    local_description: str | None = None  # the user's own words, in the request's language
    market: str = "global"  # "vn" searches Vietnamese queries even for an English request

    @property
    def terms(self) -> list[str]:
        return [*self.named, *([self.own] if self.own else [])]


async def _default_page_fetcher(url: str) -> dict[str, Any] | None:
    """Fetch one public page with the app's crawler, plus its links; None when it is not a usable page."""
    # Lazy: the crawler modules are heavy.
    from app.execution.tools.crawler.orchestrator import crawl_url
    from app.execution.tools.network_policy import validate_external_url
    from app.execution.tools.news_crawler_tool import HTMLContentExtractor, _extract_page

    safe_url, error = validate_external_url(url)
    if error or not safe_url:
        return None

    def extract_with_links(page_url: str, html: str) -> tuple[str, dict[str, Any], list[str]]:
        status, data, warnings = _extract_page(page_url, html)
        parser = HTMLContentExtractor()
        parser.feed(html)
        parser.close()
        data["links"] = [urljoin(page_url, link["href"]) for link in parser.links[:500]]
        return status, data, warnings

    raw = await asyncio.to_thread(crawl_url, safe_url, "static", extract_page=extract_with_links)
    result = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(result, dict) or not result.get("ok"):
        return None
    data = result.get("data") or {}
    return {"final_url": str((result.get("source") or {}).get("final_url") or url),
            "title": str(data.get("title") or ""), "text": str(data.get("text") or ""),
            "markdown": str(data.get("markdown") or ""), "links": list(data.get("links") or [])}


def _page_fits(dimension: str, host: str, page: dict[str, Any]) -> bool:
    """A probed page counts only if it stayed on the site, is not the home page, and reads like the dimension."""
    final = urlsplit(page.get("final_url") or "")
    path = final.path.strip("/")
    # A bare language code (/en/, /vi, /pt_BR) is a localized home page.
    if (not final.hostname or not same_site(final.hostname.casefold(), host) or path == ""
            or re.fullmatch(r"[a-z]{2}(?:[-_][a-z]{2})?", path, re.IGNORECASE)):
        return False
    text = f"{page.get('title', '')}\n{page.get('text', '')[:4000]}"
    if dimension == "pricing":
        return bool(_PRICING_TEXT.search(text))
    return any(keyword in text.casefold() for keyword in _DIMENSION_KEYWORDS[dimension])


async def _default_search_tool_caller(queries: list[str], max_results_per_query: int) -> Any:
    tool = ToolRegistry.get_tool("web_search_batch")
    return await asyncio.to_thread(
        tool.invoke,
        {"queries": queries, "max_results_per_query": max_results_per_query},
    )


def _extract_records(raw: Any) -> list[dict[str, Any]]:
    """Accept the batch tool's JSON string, a ToolResult, or a plain result mapping."""

    if hasattr(raw, "data"):
        raw = raw.data
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if isinstance(raw, list):
        return [record for record in raw if isinstance(record, dict)]
    if not isinstance(raw, dict):
        return []
    data = raw.get("data", raw)
    results = data.get("results") if isinstance(data, dict) else None
    if isinstance(results, list):
        return [record for record in results if isinstance(record, dict)]
    results = raw.get("results")
    return [record for record in results if isinstance(record, dict)] if isinstance(results, list) else []


def _provider_refused(raw: Any) -> bool:
    """Tell a provider failure from a search that honestly found nothing."""

    payload = raw.model_dump() if hasattr(raw, "model_dump") else raw
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return False
    if not isinstance(payload, dict) or payload.get("ok") is not False:
        return False
    queries = (payload.get("data") or {}).get("queries") or []
    return not queries or any(record.get("status") != "empty" for record in queries)


def _search_unavailable() -> DependencyUnavailableError:
    return DependencyUnavailableError(
        "The web search provider is not accepting requests right now. "
        "Try again in a few minutes, or add the products and URLs manually.",
        code="search_provider_unavailable",
    )


def _dimensions(prompt: str) -> list[str]:
    lowered = prompt.casefold()
    return [
        dimension
        for dimension, keywords in _DIMENSION_KEYWORDS.items()
        if any(keyword in lowered for keyword in keywords)
    ]


def _product_terms(prompt: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    dimension_words = {word for words in _DIMENSION_KEYWORDS.values() for word in words}
    for match in _WORD.finditer(prompt):
        token = match.group().rstrip("&.+_-")
        key = token.casefold()
        if (len(token) < 2 or not token[0].isupper() or token in _GENERIC_CAPITALIZED or key in seen
                or token in dimension_words):
            continue
        seen.add(key)
        terms.append(token)
    return terms


def _fallback_keywords(prompt: str) -> list[str]:
    keywords: list[str] = []
    for token in _TOKEN.findall(prompt.casefold()):
        if len(token) > 1 and token not in _STOPWORDS and token not in keywords:
            keywords.append(token)
    return keywords[:5]


def _own_product(prompt: str) -> str | None:
    match = _OWN_PRODUCT.search(prompt) or _OWN_PRODUCT_VI.search(prompt) or _OWN_PRODUCT_CALLED.search(prompt)
    return match.group(1).rstrip("&.+_-") if match else None


def _says_something(text: str, names: list[str]) -> bool:
    """A model's description counts when it has a word beyond the product names; URLs are never descriptions."""
    if not text or "://" in text:
        return False
    name_words = {word.casefold().rstrip("&.+-") for name in names for word in _WORD.findall(name)}
    return any(word not in name_words and word not in _STOPWORDS and len(word) >= 2
               for word in (token.casefold().rstrip("&.+-") for token in _WORD.findall(text)))


def _category(prompt: str, own: str | None) -> str | None:
    """The product category the user described, searched as "best <category>" when no rival is named."""
    start = prompt.find(own) + len(own) if own and own in prompt else 0
    called = f"(?:called|named)\\s+{re.escape(own)}" if own else ""
    if called and re.search(rf"\b{called}", prompt, re.IGNORECASE):
        start = 0  # the description came before the name
    match = _CATEGORY.search(prompt, start)
    text = " ".join(match.group(1).split()) if match else None
    return re.sub(rf"\s+{called}$", "", text, flags=re.IGNORECASE) if text and called else text


def _listed_names(markdown: str) -> list[str]:
    """Product names from the headings of a "best X" article ("## 2. ClickUp", "### Bear Notes")."""
    names: list[str] = []
    for block in markdown.split("\n\n"):
        heading = _HEADING.match(block.strip())
        if not heading:
            continue
        text = _LIST_NUMBER.sub("", heading.group(1).strip())
        text = re.split(r"\s*[(\[]", _NAME_SEPARATOR.split(text, maxsplit=1)[0], maxsplit=1)[0].strip(" .:")
        words = text.split()
        # Product names capitalize every word ("Bear Notes", "iA Writer", "Things 3"); sections do not.
        if (not 1 <= len(words) <= 3 or len(text) > 40 or words[0].casefold() in _SECTION_FIRST_WORDS
                or not all(any(char.isupper() or char.isdigit() for char in word) for word in words)
                or text in names):
            continue
        names.append(text)
    return names


def _site_variant(label: str, wanted: str) -> bool:
    """True when the label is the name plus one common prefix or suffix ("Joplin" -> joplinapp.org)."""
    # Short names ("Bear") would match unrelated sites such as getbear.com.
    if len(wanted) < 5:
        return False
    return any(label == prefix + wanted for prefix in _SITE_PREFIXES) or any(
        label == wanted + suffix for suffix in _SITE_SUFFIXES)


def _site_record(name: str, records: list[dict[str, Any]]) -> dict[str, Any] | None:
    """First result plausibly on the product's own site: name, part of it, or first word plus full name."""
    wanted = _compact(name)
    words = name.split()
    first = _compact(words[0]) if words else ""
    for record in records:
        domain = _registrable_domain(str(record.get("url") or ""))
        label = _compact(domain.split(".")[0]) if domain else ""
        if label and (label == wanted or (len(label) >= 4 and label in wanted and domain not in _PLATFORM_DOMAINS)
                      or (domain not in _PLATFORM_DOMAINS and _site_variant(label, wanted))):
            return record
        # "iA Writer" on ia.net: the first word is the label and the page names the whole product.
        text = _compact(f"{record.get('title') or ''} {record.get('snippet') or ''}")
        if (label and len(words) >= 2 and label == first and domain not in _PLATFORM_DOMAINS and wanted in text):
            return record
    return None


def _site_of(name: str, records: list[dict[str, Any]]) -> str | None:
    record = _site_record(name, records)
    return _registrable_domain(str(record.get("url") or "")) if record else None


def _compact(value: str) -> str:
    return "".join(_TOKEN.findall(value.casefold()))


def _named_term(domain: str, terms: list[str]) -> str | None:
    """Return the prompt's product name when a result's domain is that product's own."""

    # Compare the whole domain too, so a name like "Monday.com" matches monday.com.
    names = {_compact(domain.split(".")[0]), _compact(domain)}
    return next((term for term in terms if _compact(term) in names), None)


def _ranking_terms(request: _Request) -> set[str]:
    terms = {token.casefold() for token in request.terms}
    for dimension in request.dimensions:
        terms.update(_DIMENSION_KEYWORDS[dimension])
    if not terms:
        terms.update(_fallback_keywords(request.prompt))
    return terms


def _vietnamese(request: _Request) -> bool:
    return request.market == "vn" or bool(_VIETNAMESE.search(request.prompt))


def _with_product(request: _Request, product: MyProduct) -> _Request:
    """Search for a saved product: its description and market replace what the message says."""
    named = [name for name in dict.fromkeys([*request.named, *product.known_competitors])
             if name.casefold() != product.name.casefold()]
    english = product.description_en or product.description
    local = product.description if product.market == "vn" and product.description != english else None
    return replace(request, own=product.name, named=named, category=english or request.category,
                   local_description=local or request.local_description, market=product.market)


def _follow_up_question(request: _Request) -> str:
    """Ask for what Scout needs: a description of the user's product, or rivals they already know."""
    if _VIETNAMESE.search(request.prompt):
        subject = request.own or "Sản phẩm của bạn"
        return (f"{subject} là sản phẩm gì? Mô tả ngắn nó làm gì và cho ai, hoặc kể tên vài đối thủ "
                "bạn đã biết; mình sẽ tìm đối thủ dựa trên đó.")
    subject = request.own or "your product"
    return (f"What does {subject} do, and for whom? Describe it in a sentence, or name a few competitors "
            "you already know, and I will search from there.")


def _understand(prompt: str, brief: ProductBrief | None) -> _Request:
    """Combine keyword rules with a model's reading of the request; only names written in it survive."""
    own = _own_product(prompt)
    # Capitalized words count as names only mid-sentence: openers such as "Tôi", "Theo" or "It" became
    # rival searches whenever the model was unavailable (measured with Ollama down).
    named = [term for term in _product_terms(prompt)
             if term != own and not re.search(rf"(?:^|[.!?:\n]\s*){re.escape(term)}\b", prompt)]
    category, local_description = _category(prompt, own), None
    dimensions = _dimensions(prompt)
    if brief is not None:
        lowered = prompt.casefold()

        def written(name: str | None) -> str | None:
            cleaned = " ".join(str(name or "").split())
            return cleaned if len(cleaned) >= 2 and cleaned.casefold() in lowered else None

        model_own = written(brief.own_product)
        rejected_own = None
        if model_own and (len(model_own.split()) > MAX_OWN_PRODUCT_WORDS or not _OWNERSHIP.search(prompt)):
            model_own, rejected_own = None, model_own
        own = model_own or own
        # The model reads any language and skips words like "Mac", but it also invents rivals: keep written ones.
        model_named = [name for name in map(written, brief.named_competitors) if name]
        if rejected_own and len(rejected_own.split()) <= MAX_OWN_PRODUCT_WORDS:
            model_named.insert(0, rejected_own)  # a product the request names but does not claim is a rival
        if not model_named:
            model_named = list(named)  # a small model sometimes drops names it was given
        named = list(dict.fromkeys(name for name in model_named if name.casefold() != str(own).casefold()))
        # The model extracts the description; code only verifies it. Measured on qwen3 4B: "I make NoteNest."
        # came back as describing the product, with the description "NoteNest".
        category = None
        if brief.describes_own_product:
            english = " ".join(str(brief.description_in_english or "").split())
            local = " ".join(str(brief.own_product_description or "").split())
            if _says_something(english, [*([own] if own else []), *named]) and (
                    not local or _says_something(local, [*([own] if own else []), *named])):
                # Query formatting only: 4B keeps the article ("best a markdown app"), and it often translates the
                # "original" too, which must not become a mixed-language "... tốt nhất" query.
                category, local = (re.sub(r"^(?:an?|the)\s+", "", text, flags=re.IGNORECASE)
                                   for text in (english, local))
                local_description = local if local and local.casefold() != category.casefold() else None
    # A capitalized word of the user's own description ("Vietnam" in "a cafe POS in Vietnam") is not a rival.
    described = f"{category or ''} {local_description or ''}"
    named = [name for name in named if not re.search(rf"(?<!\w){re.escape(name)}(?!\w)", described, re.IGNORECASE)]
    return _Request(prompt=prompt, own=own, named=named, category=category, dimensions=dimensions,
                    local_description=local_description)


def _registrable_domain(value: str) -> str:
    try:
        host = (urlsplit(value).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    labels = [label for label in host.split(".") if label]
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def _domain_host(value: str) -> str:
    raw = value.strip()
    try:
        parsed = urlsplit(raw if "://" in raw else f"https://{raw}")
    except ValueError:
        return ""
    return (parsed.hostname or "").casefold().rstrip(".")


def _tokens(value: str) -> set[str]:
    return set(_TOKEN.findall(value.casefold()))


def _product_name(title: str, domain: str) -> str:
    cleaned = " ".join(str(title or "").split())
    candidate = _NAME_SEPARATOR.split(cleaned, maxsplit=1)[0].strip()
    while _TRAILING_PAGE_WORD.search(candidate):
        candidate = _TRAILING_PAGE_WORD.sub("", candidate).strip()
    if candidate.casefold() in {"home", "official site", "plans", "pricing", "welcome"}:
        candidate = ""
    if len(candidate) < 2:
        candidate = domain.split(".")[0].replace("-", " ").title()
    return candidate[:200]


class ScoutDiscovery:
    """Deterministic staged discovery over the registered batch search tool."""

    def __init__(self, search_tool_caller: SearchToolCaller | None = None,
                 page_fetcher: PageFetcher | None = None, brief_reader: BriefReader | None = None,
                 competitor_agent: CompetitorAgent | None = None) -> None:
        self.search_tool_caller = search_tool_caller or _default_search_tool_caller
        self.page_fetcher = page_fetcher or _default_page_fetcher
        # Optional model that reads the request; without it, keyword rules alone pick the search terms.
        self.brief_reader = brief_reader
        # Optional: when set, a request that names no rival is tried with the agent before the article path.
        self.competitor_agent = competitor_agent
        self.warnings: list[str] = []
        self.dimensions: list[str] = []
        self.follow_up_question: str | None = None
        # What the last stage A searched for, so the caller can show which product it used.
        self.used_fallback = False
        self.own_name: str | None = None
        self.own_description: str | None = None
        self._stage_calls = 0

    def _reset_stage(self) -> None:
        self.warnings = []
        self.follow_up_question = None
        self.used_fallback = False
        self.own_name = self.own_description = None
        self._stage_calls = 0

    def _warn(self, message: str) -> None:
        if len(self.warnings) < 16:
            self.warnings.append(message[:500])

    async def _search(self, queries: list[str], max_results: int) -> list[dict[str, Any]]:
        if self._stage_calls >= MAX_TOOL_CALLS_PER_STAGE:
            self._warn("Discovery tool-call cap reached for this stage.")
            return []
        self._stage_calls += 1
        try:
            raw = self.search_tool_caller(list(queries), max_results)
            if inspect.isawaitable(raw):
                raw = await raw
        except Exception as exc:
            raise _search_unavailable() from exc
        if _provider_refused(raw):
            raise _search_unavailable()
        return _extract_records(raw)

    async def _probe_site(self, host: str, dimension: str) -> RecommendedSource | None:
        """Try the site's usual paths for the dimension; the first page that fits wins."""
        for path in SITE_PATHS[dimension]:
            try:
                page = await self.page_fetcher(f"https://{host}{path}")
            except Exception:
                page = None
            if page and _page_fits(dimension, host, page):
                try:
                    url = public_url(page["final_url"])
                except ValueError:
                    continue
                return RecommendedSource(url=url, kind=dimension, provenance="site_crawl",
                                         note=" ".join(page.get("title", "").split())[:500])
        # The usual paths missed (/bang-gia-phan-mem): follow the home page's own links for the dimension.
        try:
            home = await self.page_fetcher(f"https://{host}/")
        except Exception:
            home = None
        candidates = [link for link in dict.fromkeys((home or {}).get("links", []))
                      if _DIMENSION_LINK[dimension].search(urlsplit(link).path)
                      and same_site((urlsplit(link).hostname or "").casefold(), host)]
        for link in candidates[:MAX_HOME_LINKS]:
            try:
                page = await self.page_fetcher(link)
                if page and _page_fits(dimension, host, page):
                    note = " ".join(page.get("title", "").split())[:500]
                    return RecommendedSource(url=public_url(page["final_url"]), kind=dimension,
                                             provenance="site_crawl", note=note)
            except Exception:
                continue
        return None

    async def _understand(self, prompt: str) -> _Request:
        brief = None
        if self.brief_reader is not None:
            try:
                brief = await self.brief_reader(prompt)
            except Exception:  # The reader is optional; keyword rules still work.
                brief = None
        request = _understand(prompt, brief)
        self.dimensions = request.dimensions
        return request

    def _competitor_queries(self, request: _Request) -> list[str]:
        prompt, named, dimensions = request.prompt, request.named, request.dimensions
        terms = request.terms
        queries: list[str] = []
        if named:
            # Named competitors: look each one up, since a combined "alternatives" query
            # mostly returns comparison articles about them.
            suffix = DIMENSION_QUERY_TERMS[dimensions[0]] if dimensions else "official website"
            queries = [f"{term} {suffix}" for term in named[:MAX_NAMED_QUERIES]]
            if len(named) > MAX_NAMED_QUERIES:
                self._warn(f"Searched the first {MAX_NAMED_QUERIES} named products; add the rest manually: "
                           f"{', '.join(named[MAX_NAMED_QUERIES:])}.")
        elif category := request.category:
            # Nobody named: "best X" articles list the field; stage A reads their headings.
            queries = [f"best {category}", f"{category} alternatives"]
            # Local products rank for the user's own words (measured: English-only found Toast and Square for a
            # Vietnamese cafe POS), so the Vietnamese description is searched first.
            if _vietnamese(request) and request.local_description:
                queries.insert(0, f"{request.local_description} tốt nhất")
        elif terms:
            queries.append(" ".join(terms[:4] + ["competitors", "alternatives"]))
            if dimensions:
                queries.append(" ".join(terms[:3] + [DIMENSION_QUERY_TERMS[dimensions[0]]]))
            else:
                queries.append(" ".join(terms[:4] + ["official website"]))
        else:
            keywords = _fallback_keywords(prompt)
            if keywords:
                queries.append(" ".join(keywords[:5] + ["competitors"]))
            if len(keywords) >= 3:
                queries.append(" ".join(keywords[:3] + ["alternatives"]))
        deduped: list[str] = []
        for query in queries:
            normalized = " ".join(query.split())[:300]
            if len(normalized) >= 2 and normalized.casefold() not in {
                item.casefold() for item in deduped
            }:
                deduped.append(normalized)
        return deduped[:MAX_NAMED_QUERIES]

    async def stage_a(self, prompt: str, product: MyProduct | None = None,
                      fallback: MyProduct | None = None) -> list[RecommendedProduct]:
        """Discover competitor candidates from up to two bounded search queries.

        ``product`` is a saved product the request names; ``fallback`` (the default product) is used only when
        the request names no product of its own and describes none.
        """

        self._reset_stage()
        request = await self._understand(prompt)
        if product is None and fallback is not None and request.own is None and request.category is None:
            product, self.used_fallback = fallback, True
        if product is not None:
            request = _with_product(request, product)
        self.own_name, self.own_description = request.own, request.local_description or request.category
        if not request.named and not request.category:
            # Nothing to search for yet: ask instead of searching on guesses (measured: "Theo dõi đối thủ
            # giúp mình" searched "best Marketing" and returned Barbie and Diablo IV).
            self.follow_up_question = _follow_up_question(request)
            return []
        if not request.named and request.category and self.competitor_agent is not None:
            found = await self._agent_products(request)
            if found:
                return self._with_own(found, request.own)
        queries = self._competitor_queries(request)
        if not queries:
            self._warn("Could not derive competitor search terms from the prompt.")
            return []
        records = await self._search(queries, MAX_RESULTS_PER_QUERY)
        if not records:
            self._warn("No web search results were returned for competitor discovery.")
            return []

        terms, own = request.terms, request.own
        if not request.named:
            listed = await self._listed_products(records, own, request.category, request.local_description)
            if listed:
                return self._with_own(listed, own)
        elif _vietnamese(request):
            found = {_named_term(_registrable_domain(str(record.get("url") or "")), terms) for record in records}
            missing = [term for term in request.named if term not in found][:MAX_NAMED_QUERIES]
            if missing:
                local = VIETNAMESE_QUERY_TERMS[request.dimensions[0]] if request.dimensions else "trang chủ"
                records = [*records, *await self._search([f"{term} {local}" for term in missing],
                                                          MAX_RESULTS_PER_QUERY)]
        ranking_terms = _ranking_terms(request)
        ranked: list[tuple[bool, int, int, str, dict[str, Any], set[str], str | None]] = []
        skipped_articles = 0
        for index, record in enumerate(records):
            domain = _registrable_domain(str(record.get("url") or ""))
            if not domain:
                continue
            named = _named_term(domain, terms)
            title = str(record.get("title") or "")
            # Off-site pages that name a requested product are reviews or namesakes, not other competitors.
            about_named = any(_compact(term) in _compact(title) for term in terms if term != own)
            if named is None and (about_named or _ARTICLE_TITLE.search(title)):
                skipped_articles += 1
                continue
            matched = _tokens(
                f"{record.get('title') or ''} {record.get('snippet') or ''} {record.get('url') or ''}"
            ) & ranking_terms
            ranked.append((named is not None, len(matched), -index, domain, record, matched, named))
        ranked.sort(key=lambda item: item[:3], reverse=True)
        if skipped_articles:
            self._warn(f"Skipped {skipped_articles} comparison or review articles; they are not products to track.")

        products: list[RecommendedProduct] = []
        seen_domains: set[str] = set()
        # Different companies share names (craft.do vs craft.io); pre-pick only the top-ranked site.
        picked_names: set[str] = set()
        shared_names: set[str] = set()
        for _, _, _, domain, record, matched, named in ranked:
            if domain in seen_domains:
                continue
            seen_domains.add(domain)
            if named is not None and named in picked_names:
                shared_names.add(named)
            rationale = "Found via web search"
            if matched:
                rationale += f" (keywords: {', '.join(sorted(matched)[:5])})"
            snippet = " ".join(str(record.get("snippet") or "").split())
            if snippet:
                rationale += f": {snippet[:240]}"
            products.append(
                RecommendedProduct(
                    name=named or _product_name(str(record.get("title") or ""), domain),
                    kind="own" if named and named == own else "competitor",
                    suggested=named is not None and named not in shared_names,
                    company="",
                    official_website=f"https://{domain}/",
                    sources=[],
                    rationale=rationale[:500],
                    provenance="web_search",
                )
            )
            if named is not None:
                picked_names.add(named)
            if len(products) >= MAX_PRODUCTS:
                break
        products = self._with_own(products, own)
        if shared_names:
            self._warn(f"Several websites are named {', '.join(sorted(shared_names))}; only the top result is "
                       "ticked. Check each website before tracking.")
        if len(products) < MAX_PRODUCTS and len(seen_domains) > len(products):
            self._warn("Truncated competitor candidates to one per domain.")
        if not products:
            self._warn("Search results did not contain usable competitor domains.")
        return products

    async def _agent_products(self, request: _Request) -> list[RecommendedProduct]:
        """Ask the agent; empty (with a warning naming the path) when it fails, finds nothing or nothing survives."""
        assert self.competitor_agent is not None and request.category
        try:
            products, warnings = await self.competitor_agent(
                request.own, request.category, request.local_description, request.market,
                page_fetcher=self.page_fetcher, search=self._search)
        except Exception as exc:  # Any failure or timeout falls back to the article path.
            products, warnings = [], [f"Scout agent failed ({type(exc).__name__})."]
        for warning in warnings:
            self._warn(warning)
        self._warn("Competitors came from the Scout agent." if products
                   else "Scout agent found no verified competitors; used the comparison-article path.")
        # The agent's lookups may have used the stage's search budget; the article path needs its own.
        self._stage_calls = 0
        return products

    @staticmethod
    def _with_own(products: list[RecommendedProduct], own: str | None) -> list[RecommendedProduct]:
        if own and not any(product.kind == "own" for product in products):
            # The user named their product ("I make InkPad"); approval needs it even without a website.
            if len(products) >= MAX_PRODUCTS:
                spare = [index for index, product in enumerate(products) if not product.suggested]
                products.pop(spare[-1] if spare else -1)
            products.append(RecommendedProduct(name=own, kind="own", suggested=True, company="",
                                               official_website=None, sources=[], provenance="user_supplied",
                                               rationale="Named in your request as your own product."))
        return products

    async def _listed_products(self, records: list[dict[str, Any]], own: str | None,
                               category: str | None = None,
                               local_description: str | None = None) -> list[RecommendedProduct]:
        """Read the top "best X" articles and keep their products that have a site or are listed by 2+ articles."""
        articles: list[dict[str, Any]] = []
        article_domains: set[str] = set()
        for record in records:
            domain = _registrable_domain(str(record.get("url") or ""))
            if domain and domain not in article_domains and _ARTICLE_TITLE.search(str(record.get("title") or "")):
                article_domains.add(domain)
                articles.append(record)
        articles = articles[:MAX_LISTICLES]
        if not articles:
            return []
        pages = await asyncio.gather(*(self.page_fetcher(str(record["url"])) for record in articles),
                                     return_exceptions=True)
        read = sum(isinstance(page, dict) for page in pages)
        described = f"{category or ''} {local_description or ''}"
        counts: dict[str, int] = {}
        names: dict[str, str] = {}
        listed_by: dict[str, list[str]] = {}
        links: list[dict[str, str]] = []
        for record, page in zip(articles, pages):
            if not isinstance(page, dict):
                continue
            links.extend({"url": link} for link in page.get("links", [])
                         if _registrable_domain(link) not in article_domains)
            for name in _listed_names(page.get("markdown", "")):
                key = _compact(name)
                if not key or (own and key == _compact(own)):
                    continue
                # A heading such as "Vietnam" repeats a word of the user's own description; it is not a rival.
                if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", described, re.IGNORECASE):
                    continue
                names.setdefault(key, name)
                counts[key] = counts.get(key, 0) + 1
                listed_by.setdefault(key, []).append(_registrable_domain(str(record["url"])))
        if not counts:
            self._warn("The comparison articles found did not list readable product names.")
            return []
        # Products listed by several articles first; a name in only one may be a section heading.
        ranked = sorted(counts, key=lambda key: -counts[key])[:MAX_PRODUCTS]
        # The articles usually link each product's own site; search only for the names they do not.
        sites = {key: _site_of(names[key], links) for key in ranked}
        # Measured: section headings ("Stay Organized", "For Students") each cost a lookup, so a name that one
        # article lists and does not link is dropped; with a single article read, its names are all it has.
        unresolved = [key for key in ranked if sites[key] is None
                      and counts[key] >= min(2, read)][:MAX_BATCH_QUERIES]
        if unresolved:
            # Measured: "<name> pricing" finds price trackers; the bare name finds evernote.com and ia.net.
            lookups = await self._search([names[key] for key in unresolved], MAX_RESULTS_PER_QUERY)
            topic = {token for token in _tokens(category or "") if len(token) >= 3 and token not in _STOPWORDS}
            for key in unresolved:
                record = _site_record(names[key], lookups)
                text = f"{record.get('title') or ''} {record.get('snippet') or ''}" if record else ""
                # Measured: "Atlas" resolved to a mapping company; a namesake shares no word with the category.
                if record and topic and not topic & _tokens(text):
                    record = None
                sites[key] = _registrable_domain(str(record.get("url") or "")) if record else None
        products: list[RecommendedProduct] = []
        seen: set[str] = set()
        missing_sites: list[str] = []
        for key in ranked:
            domain = sites[key]
            if domain is None:
                # A competitor listed by several articles must not vanish; keep it for the user to add a URL.
                if counts[key] >= 2:
                    missing_sites.append(names[key])
                    products.append(RecommendedProduct(
                        name=names[key], kind="competitor", suggested=False, company="",
                        official_website=None, sources=[], provenance="web_search",
                        rationale=(
                            f"Listed in {counts[key]} comparison article(s): {', '.join(listed_by[key])}. "
                            "No website of its own was found; add its pricing page URL to track it."
                        )[:500],
                    ))
                continue
            if domain in seen or domain in article_domains:
                continue
            seen.add(domain)
            rationale = f"Listed in {counts[key]} comparison article(s): {', '.join(listed_by[key])}."
            products.append(RecommendedProduct(
                name=names[key], kind="competitor", suggested=counts[key] >= 2, company="",
                official_website=f"https://{domain}/", sources=[], provenance="web_search", rationale=rationale[:500],
            ))
        if missing_sites:
            self._warn(f"No website found for {', '.join(missing_sites)}; add a source URL to track them.")
        if not products:
            self._warn("No listed product had a website matching its name; add competitors by hand.")
        return products

    async def stage_b(self, domains: list[str], dimension: str) -> dict[str, list[RecommendedSource]]:
        """Discover same-site source URLs for the picked domains and one dimension."""

        self._reset_stage()
        if dimension not in DIMENSION_QUERY_TERMS:
            self._warn(f"Unsupported discovery dimension: {dimension}.")
            return {}
        picked: list[tuple[str, str]] = []
        seen_hosts: set[str] = set()
        for domain in domains:
            host = _domain_host(domain)
            if host and host not in seen_hosts:
                seen_hosts.add(host)
                picked.append((domain, host))
        if len(picked) > MAX_BATCH_QUERIES:
            self._warn(f"Searched the first {MAX_BATCH_QUERIES} domains; narrow the selection for the rest.")
            picked = picked[:MAX_BATCH_QUERIES]
        if not picked:
            self._warn("No valid domains were provided for source discovery.")
            return {}

        found: dict[str, list[RecommendedSource]] = {domain: [] for domain, _ in picked}
        seen_urls: set[tuple[str, str]] = set()
        # The competitor's own site first: it needs no search provider, which often refuses.
        probed = await asyncio.gather(*(self._probe_site(host, dimension) for _, host in picked))
        for (domain, _), source in zip(picked, probed):
            if source is not None:
                found[domain].append(source)
                seen_urls.add((domain, normalized_url(source.url)))
        picked = [(domain, host) for domain, host in picked if not found[domain]]
        if not picked:
            return found

        queries = [f"site:{host} {DIMENSION_QUERY_TERMS[dimension]}" for _, host in picked]
        try:
            records = await self._search(queries, MAX_RESULTS_PER_QUERY)
        except DependencyUnavailableError:
            if not any(found.values()):
                raise
            self._warn("Web search is unavailable, so some products have no source yet; add their URLs by hand.")
            return found
        for record in records:
            raw_url = str(record.get("url") or "").strip()
            try:
                host = (urlsplit(raw_url).hostname or "").casefold()
            except ValueError:
                continue
            if not host:
                continue
            matches = [domain for domain, domain_host in picked if same_site(host, domain_host)]
            if not matches:
                continue
            key = matches[0]
            path = urlsplit(raw_url).path
            if _NOT_A_SOURCE_PATH.search(path):
                continue
            # A blog post about something else is not the page (measured: Logseq, KiotViet, iPOS).
            pattern = _DIMENSION_LINK[dimension]
            if not (pattern.search(path) or pattern.search(str(record.get("title") or ""))):
                continue
            try:
                public_url(raw_url)
            except ValueError:
                self._warn(f"Dropped syntactically invalid URL: {raw_url[:120]}.")
                continue
            identity = (key, normalized_url(raw_url))
            if identity in seen_urls or len(found[key]) >= MAX_SOURCES_PER_DOMAIN:
                continue
            seen_urls.add(identity)
            note = " ".join(str(record.get("title") or record.get("snippet") or "").split())[:500]
            found[key].append(
                RecommendedSource(
                    url=raw_url,
                    kind=dimension,
                    provenance="web_search",
                    note=note,
                )
            )
        if not any(found.values()):
            self._warn("No same-site source URLs were returned for the selected domains.")
        return found
