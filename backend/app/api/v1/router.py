import hmac
import logging
import re
from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status

from app.core.config import get_settings
from app.schemas.search import (
    HealthResponse,
    RelatedSearchesResponse,
    SearchResponse,
    SearchStatsResponse,
    SuggestionsResponse,
)
from app.semantic.vector_store import get_vector_store
from app.services.health_service import HealthService
from app.services.search_intelligence import (
    SlidingWindowRateLimiter,
    generate_related_searches,
    get_search_analytics_service,
)
from app.services.search_service import SearchService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Search"])
search_service = SearchService()
health_service = HealthService()

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_VALID_MODES = {"keyword", "semantic", "hybrid"}
_search_rate_limiter = SlidingWindowRateLimiter(max_requests_per_minute=get_settings().SEARCH_RATE_LIMIT_PER_MINUTE)
_suggest_rate_limiter = SlidingWindowRateLimiter(max_requests_per_minute=get_settings().SUGGESTIONS_RATE_LIMIT_PER_MINUTE)


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "anonymous"


def _verify_operator_token(
    x_operator_token: Optional[str] = Header(None, alias="X-Operator-Token"),
) -> str:
    settings = get_settings()
    if not x_operator_token or not hmac.compare_digest(x_operator_token, settings.OPERATOR_API_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized operator credentials: invalid or missing X-Operator-Token header",
        )
    return x_operator_token


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Service Health Check",
    description="Reports the live health and latency of backend, OpenSearch, and PostgreSQL dependencies.",
)
def get_health():
    return health_service.check_health()


@router.get(
    "/search",
    response_model=SearchResponse,
    summary="Search Engine Query",
    description="Execute keyword, semantic, or hybrid (RRF) search with filters, pagination, and optional explanations.",
)
def search(
    request: Request,
    q: str = Query(..., min_length=1, max_length=200, description="Search query string"),
    page: int = Query(default=1, ge=1, le=1000, description="Page number (1-indexed)"),
    size: int = Query(default=10, ge=1, le=50, description="Number of results per page"),
    lang: Optional[str] = Query(default=None, max_length=10, description="Language filter (e.g. 'en')"),
    domain: Optional[str] = Query(default=None, max_length=255, description="Domain filter"),
    mode: Optional[str] = Query(default=None, max_length=16, description="Retrieval mode: keyword, semantic, or hybrid"),
    content_type: Optional[str] = Query(default=None, max_length=64, description="Document type filter (e.g. webpage, live_web_page, official_doc)"),
    date_from: Optional[str] = Query(default=None, max_length=10, description="Earliest publication/index date (YYYY-MM-DD)"),
    date_to: Optional[str] = Query(default=None, max_length=10, description="Latest publication/index date (YYYY-MM-DD)"),
    exact_phrase: Optional[str] = Query(default=None, max_length=120, description="Require an exact phrase match"),
    safe_search: bool = Query(default=True, description="Filter overt adult/spam content"),
    explain: bool = Query(default=False, description="Include transparent ranking signal explanations"),
):
    if not _search_rate_limiter.allow(_client_key(request)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded. Please wait a moment and retry.",
        )

    clean_q = q.strip()
    if not clean_q:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Query string cannot be empty or purely whitespace.",
        )

    if mode is not None and mode.lower() not in _VALID_MODES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid mode '{mode}'. Allowed values: {sorted(_VALID_MODES)}",
        )
    if date_from is not None and not _DATE_RE.match(date_from):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date_from must be formatted as YYYY-MM-DD.",
        )
    if date_to is not None and not _DATE_RE.match(date_to):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date_to must be formatted as YYYY-MM-DD.",
        )
    if date_from and date_to and date_from > date_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date_from cannot be after date_to.",
        )

    try:
        response = search_service.search(
            query=clean_q,
            page=page,
            size=size,
            language=lang,
            domain=domain,
            explain=explain,
            mode=mode.lower() if mode else None,
            content_type=content_type.strip().lower() if content_type else None,
            date_from=date_from,
            date_to=date_to,
            exact_phrase=exact_phrase.strip() if exact_phrase else None,
            safe_search=safe_search,
        )
        return response
    except Exception as e:
        logger.exception("Error executing search for query '%s': %s", clean_q, e)
        get_search_analytics_service().log_query(clean_q, mode or "hybrid", 0, 0.0, had_error=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An error occurred while processing the search query.",
        )


@router.get(
    "/suggestions",
    response_model=SuggestionsResponse,
    summary="Search Suggestions / Autocomplete",
    description="Returns fast title prefix and privacy-safe popular query suggestions without semantic inference.",
)
def suggestions(
    request: Request,
    q: str = Query(..., min_length=1, max_length=100, description="Query prefix"),
    limit: int = Query(default=5, ge=1, le=20, description="Max suggestions to return"),
):
    if not _suggest_rate_limiter.allow(_client_key(request)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Suggestion rate limit exceeded.",
        )

    clean_q = q.strip()
    if not clean_q:
        return SuggestionsResponse(query="", suggestions=[], popular=[])

    try:
        return search_service.suggestions(clean_q, size=limit)
    except Exception as e:
        logger.warning("Error fetching suggestions for prefix '%s': %s", clean_q, e)
        return SuggestionsResponse(query=clean_q, suggestions=[], popular=[])


@router.get(
    "/search/related",
    response_model=RelatedSearchesResponse,
    summary="Related Searches",
    description="Returns fast related query suggestions based on top result titles and aggregate popular queries.",
)
def related_searches(
    q: str = Query(..., min_length=1, max_length=200, description="Seed query"),
    limit: int = Query(default=5, ge=1, le=10),
):
    clean_q = q.strip()
    if not clean_q:
        return RelatedSearchesResponse(query="", related_searches=[])
    resp = search_service.search(query=clean_q, page=1, size=5, mode="keyword")
    popular = get_search_analytics_service().get_popular_queries(limit=10)
    related = generate_related_searches(clean_q, [r.title for r in resp.results], popular_queries=popular, limit=limit)
    return RelatedSearchesResponse(query=clean_q, related_searches=related)


@router.get(
    "/search/analytics",
    summary="Privacy-Safe Search Analytics (Operator)",
    description="Returns aggregate zero-result rate, error rate, latency percentiles, and popular queries (no PII).",
    dependencies=[Depends(_verify_operator_token)],
)
def search_analytics(days: int = Query(default=7, ge=1, le=90)):
    return get_search_analytics_service().get_summary(days=days)


@router.post(
    "/search/embeddings/backfill",
    summary="Incremental Embedding Backfill (Operator)",
    description="Generates missing document embeddings for the active model/version in bounded batches.",
    dependencies=[Depends(_verify_operator_token)],
)
def backfill_embeddings(limit: int = Query(default=250, ge=1, le=2000)):
    return get_vector_store().backfill_from_fts(limit=limit)


@router.get(
    "/search/stats",
    response_model=SearchStatsResponse,
    summary="Index Statistics",
    description="Returns aggregate index size, document counts, and top indexed domains.",
)
def search_stats():
    try:
        return search_service.stats()
    except Exception as e:
        logger.exception("Error fetching search stats: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve search index statistics.",
        )


@router.get(
    "/crawled-pages",
    summary="List Crawled Web Pages",
    description="Returns paginated real-world crawled web pages with domain filtering and search support.",
)
@router.get(
    "/search/crawled",
    summary="List Crawled Web Pages (Alias)",
    description="Alias endpoint for retrieving real-world crawled web pages.",
)
def get_crawled_pages(
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    size: int = Query(default=20, ge=1, le=100, description="Results per page"),
    domain: Optional[str] = Query(default=None, description="Optional domain filter (e.g. github.com)"),
    q: Optional[str] = Query(default=None, description="Optional keyword search"),
):
    try:
        return search_service.get_crawled_pages(page=page, size=size, domain=domain, query=q)
    except Exception as e:
        logger.exception("Error fetching crawled pages: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to retrieve crawled pages.",
        )
