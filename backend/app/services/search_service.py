import re
import time
import logging
import math
from typing import Optional, List, Dict, Any
from datetime import datetime

from app.core.config import Settings, get_settings
from app.repositories.opensearch_repo import OpenSearchRepository, get_opensearch_repo
from app.repositories.database import get_db_manager, PageAuthority
from app.ranking.bm25 import build_bm25_search_query
from app.ranking.query_processor import QueryProcessor, ProcessedQuery
from app.ranking.synonyms import SynonymExpander
from app.ranking.config import RankingConfig, DEFAULT_RANKING_CONFIG
from app.ranking.features import FeatureExtractor
from app.ranking.scorer import RerankingScorer
from app.ranking.deduplication import NearDuplicateSuppressor
from app.schemas.search import (
    SearchResponse,
    SearchResultItem,
    SuggestionsResponse,
    SearchStatsResponse,
)

import threading

class SearchQueryCache:
    """Thread-safe TTL query cache for ultra-low-latency repeated queries."""
    def __init__(self, max_size: int = 2000, ttl_seconds: float = 120.0):
        self.max_size = max_size
        self.ttl = ttl_seconds
        self._cache: Dict[str, Any] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key in self._cache:
                t, val = self._cache[key]
                if time.time() - t < self.ttl:
                    return val
                else:
                    del self._cache[key]
        return None

    def set(self, key: str, val: Any):
        with self._lock:
            if len(self._cache) >= self.max_size:
                # Evict oldest entry
                oldest_key = min(self._cache.keys(), key=lambda k: self._cache[k][0])
                del self._cache[oldest_key]
            self._cache[key] = (time.time(), val)


_global_query_cache = SearchQueryCache()
logger = logging.getLogger(__name__)
_inflight_crawl_queries: set = set()
_inflight_crawl_lock = threading.Lock()


def _dispatch_background_crawl(query: str) -> None:
    """Trigger on-demand crawling asynchronously so user searches stay sub-20ms."""
    key = query.strip().lower()
    if len(key) < 2:
        return
    with _inflight_crawl_lock:
        if key in _inflight_crawl_queries:
            return
        _inflight_crawl_queries.add(key)

    def _worker() -> None:
        try:
            from app.services.on_demand_indexer import get_on_demand_indexer
            new_docs = get_on_demand_indexer().crawl_and_index_query(query)
            if new_docs:
                with _global_query_cache._lock:
                    _global_query_cache._cache.clear()
        except Exception as e:
            logger.debug("Background on-demand crawl error for '%s': %s", query, e)
        finally:
            with _inflight_crawl_lock:
                _inflight_crawl_queries.discard(key)

    threading.Thread(target=_worker, daemon=True, name="om-ondemand-crawl").start()


def _apply_domain_diversity(
    items: List[SearchResultItem],
    max_per_domain: int = 3,
) -> List[SearchResultItem]:
    """
    Soft domain diversity cap: keep at most max_per_domain results per host
    in the primary ranking band, placing overflow hits after diverse domains
    so no results are lost.
    """
    if max_per_domain <= 0 or len(items) <= max_per_domain:
        return items
    primary: List[SearchResultItem] = []
    overflow: List[SearchResultItem] = []
    domain_counts: Dict[str, int] = {}
    for it in items:
        dom = (it.domain or "").lower()
        cnt = domain_counts.get(dom, 0)
        if dom and cnt >= max_per_domain:
            overflow.append(it)
        else:
            primary.append(it)
            if dom:
                domain_counts[dom] = cnt + 1
    return primary + overflow


class SearchService:
    def __init__(
        self,
        repo: Optional[OpenSearchRepository] = None,
        settings: Optional[Settings] = None,
        ranking_config: Optional[RankingConfig] = None,
    ):
        self.settings = settings or get_settings()
        self.repo = repo or get_opensearch_repo()
        self.ranking_config = ranking_config or DEFAULT_RANKING_CONFIG

        self.query_processor = QueryProcessor()
        self.synonym_expander = SynonymExpander()
        self.feature_extractor = FeatureExtractor(
            freshness_half_life_days=self.ranking_config.freshness_half_life_days
        )
        self.scorer = RerankingScorer(config=self.ranking_config)
        self.deduplicator = NearDuplicateSuppressor()
        self.db_mgr = get_db_manager()
        self.cache = _global_query_cache

    def _get_authority_lookup(self, urls: List[str]) -> Dict[str, float]:
        """Fetch precomputed PageRank authority scores for candidate URLs."""
        if not urls or not self.ranking_config.enable_authority:
            return {}
        try:
            db = self.db_mgr.get_session()
            rows = db.query(PageAuthority.url, PageAuthority.pagerank).filter(PageAuthority.url.in_(urls)).all()
            db.close()
            return {r[0]: float(r[1] or 0.0) for r in rows}
        except Exception as e:
            logger.debug("Authority lookup failed: %s", e)
            return {}

    def search(
        self,
        query: str,
        page: int = 1,
        size: int = 10,
        language: Optional[str] = None,
        domain: Optional[str] = None,
        explain: bool = False,
    ) -> SearchResponse:
        start_time = time.perf_counter()

        # Enforce bounds
        page = max(1, page)
        size = min(max(1, size), self.settings.MAX_PAGE_SIZE)
        clean_q = query.strip()

        if not clean_q:
            return SearchResponse(
                query="",
                total=0,
                page=page,
                size=size,
                total_pages=0,
                took_ms=0.0,
                results=[],
                is_early_index=True,
                message="Empty query provided",
                ranking_version=self.ranking_config.version,
            )

        # High-Speed Query Cache Check (<0.2ms response for popular queries)
        cache_key = f"{clean_q.lower()}:{page}:{size}:{language or ''}:{domain or ''}:{explain}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return cached.model_copy(update={"took_ms": round((time.perf_counter() - start_time) * 1000, 2)})

        # 1. Query Understanding Layer
        processed_query: ProcessedQuery = self.query_processor.process(clean_q)

        # Honor inline site:/domain: and lang: operators when API params aren't explicitly set
        effective_domain = domain or processed_query.domain_filter
        effective_lang = language or processed_query.language_filter
        retrieval_query = processed_query.normalized_query or clean_q

        # Controlled synonym expansion (only when enabled and not strictly quoted)
        synonym_map: Dict[str, List[str]] = {}
        if self.ranking_config.enable_synonyms and not processed_query.quoted_phrases:
            expanded_all: List[str] = []
            for tok in (processed_query.content_tokens or processed_query.tokens):
                syns = self.synonym_expander.get_synonyms(tok)
                if syns:
                    synonym_map[tok] = syns[:2]
                    expanded_all.extend(syns[:2])
            processed_query.expanded_synonyms = list(dict.fromkeys(expanded_all))

        # 2. Stage 1: Candidate Generation via OpenSearch / SQLite FTS5
        # Scale candidate pool to support deeper pagination cleanly
        candidate_pool_limit = min(500, max(size * page + size, self.ranking_config.candidate_pool_size))
        es_query = build_bm25_search_query(
            query_str=retrieval_query,
            page=1,
            size=candidate_pool_limit,
            language_filter=effective_lang,
            domain_filter=effective_domain,
        )

        response_data = self.repo.search_documents(
            es_query,
            quoted_phrases=processed_query.quoted_phrases or None,
            synonym_map=synonym_map or None,
        )
        hits_meta = response_data.get("hits", {})
        total_hits = hits_meta.get("total", {})
        total_raw = total_hits.get("value", 0) if isinstance(total_hits, dict) else int(total_hits or 0)
        raw_hits = hits_meta.get("hits", [])

        if not raw_hits:
            if self.settings.ON_DEMAND_CRAWL_ENABLED:
                if self.settings.SYNC_ON_DEMAND_CRAWL:
                    try:
                        from app.services.on_demand_indexer import get_on_demand_indexer
                        new_pages = get_on_demand_indexer().crawl_and_index_query(clean_q)
                        if new_pages:
                            response_data = self.repo.search_documents(
                                es_query,
                                quoted_phrases=processed_query.quoted_phrases or None,
                                synonym_map=synonym_map or None,
                            )
                            hits_meta = response_data.get("hits", {})
                            total_hits = hits_meta.get("total", {})
                            total_raw = total_hits.get("value", 0) if isinstance(total_hits, dict) else int(total_hits or 0)
                            raw_hits = hits_meta.get("hits", [])
                    except Exception as e:
                        logger.debug("On-demand crawl error: %s", e)
                else:
                    _dispatch_background_crawl(retrieval_query)

        if not raw_hits:
            took_ms = round((time.perf_counter() - start_time) * 1000, 2)
            return SearchResponse(
                query=clean_q,
                total=0,
                page=page,
                size=size,
                total_pages=0,
                took_ms=took_ms,
                results=[],
                is_early_index=True,
                query_intent=processed_query.intent,
                spelling_suggestion=processed_query.spelling_suggestion,
                ranking_version=self.ranking_config.version,
                message=(
                    "No indexed matches yet; fetching fresh web pages in the background."
                    if self.settings.ON_DEMAND_CRAWL_ENABLED and not self.settings.SYNC_ON_DEMAND_CRAWL
                    else None
                ),
            )

        def _format_hits(hit_list: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            formatted = []
            for hit in hit_list:
                source = hit.get("_source", {})
                formatted.append({
                    "id": hit.get("_id", source.get("id", "")),
                    "url": source.get("url", ""),
                    "canonical_url": source.get("canonical_url", ""),
                    "domain": source.get("domain", ""),
                    "title": source.get("title", ""),
                    "content": source.get("content", ""),
                    "snippet": source.get("snippet", ""),
                    "language": source.get("language", "en"),
                    "published_at": source.get("published_at"),
                    "indexed_at": source.get("indexed_at"),
                    "document_type": source.get("document_type", "webpage"),
                    "pagerank": float(source.get("pagerank") or 0.0),
                    "_score": float(hit.get("_score") or 0.0),
                    "_raw_bm25": hit.get("_raw_bm25"),
                    "highlight": hit.get("highlight", {}),
                })
            return formatted

        candidate_items = _format_hits(raw_hits)

        # Strict Keyword Relevance Guard (word-boundary matching + synonym awareness)
        from app.ranking.query_processor import STOP_WORDS
        query_terms = [t for t in re.findall(r'[\w]+', retrieval_query.lower()) if len(t) >= 1]
        substantive_kws = [w for w in query_terms if w not in STOP_WORDS and len(w) >= 2] or query_terms
        primary_kws = [w for w in substantive_kws if not w.isdigit()] or substantive_kws

        def _kw_matches(kw: str, word_set: set, text: str) -> bool:
            candidates_to_check = [kw] + synonym_map.get(kw, [])
            for term in candidates_to_check:
                tl = term.lower()
                if tl in word_set:
                    return True
                if len(tl) >= 3 and re.search(rf"\b{re.escape(tl)}\b", text):
                    return True
            return False

        def is_doc_relevant(cand: Dict[str, Any]) -> bool:
            doc_text = f"{cand.get('title', '')} {cand.get('snippet', '')} {cand.get('content', '')}".lower()
            word_set = set(re.findall(r'[\w]+', doc_text))
            # Enforce exact quoted phrases when requested
            for qp in processed_query.quoted_phrases:
                if qp.lower() not in doc_text:
                    return False
            if not primary_kws:
                return True
            if not any(_kw_matches(kw, word_set, doc_text) for kw in primary_kws):
                return False
            matched = sum(1 for kw in substantive_kws if _kw_matches(kw, word_set, doc_text))
            min_match = max(1, math.ceil(len(substantive_kws) * 0.5))
            return matched >= min_match

        relevant_candidates = [c for c in candidate_items if is_doc_relevant(c)]

        # If fewer than 3 relevant results exist, queue background crawl (or sync only if configured)
        if len(relevant_candidates) < 3 and len(retrieval_query) >= 2 and self.settings.ON_DEMAND_CRAWL_ENABLED:
            if self.settings.SYNC_ON_DEMAND_CRAWL:
                try:
                    from app.services.on_demand_indexer import get_on_demand_indexer
                    crawled_docs = get_on_demand_indexer().crawl_and_index_query(clean_q)
                    if crawled_docs:
                        response_data = self.repo.search_documents(
                            es_query,
                            quoted_phrases=processed_query.quoted_phrases or None,
                            synonym_map=synonym_map or None,
                        )
                        fresh_hits = response_data.get("hits", {}).get("hits", [])
                        relevant_candidates = [c for c in _format_hits(fresh_hits) if is_doc_relevant(c)]
                except Exception as e:
                    logger.debug("On-demand crawl-and-retry notice: %s", e)
            else:
                _dispatch_background_crawl(retrieval_query)

        candidate_items = relevant_candidates
        if not candidate_items:
            took_ms = round((time.perf_counter() - start_time) * 1000, 2)
            return SearchResponse(
                query=clean_q,
                total=0,
                page=page,
                size=size,
                total_pages=0,
                took_ms=took_ms,
                results=[],
                is_early_index=True,
                query_intent=processed_query.intent,
                spelling_suggestion=processed_query.spelling_suggestion,
                ranking_version=self.ranking_config.version,
            )

        # 3. Candidate Deduplication / Near-Duplicate Suppression
        if self.ranking_config.enable_near_dedup:
            unique_candidates, _ = self.deduplicator.filter_candidates(candidate_items)
        else:
            unique_candidates = candidate_items

        # 4. Stage 2: Feature Extraction & Reranking
        candidate_urls = [c["url"] for c in unique_candidates if c.get("url")]
        authority_lookup = self._get_authority_lookup(candidate_urls)

        reranked_items = []
        for candidate in unique_candidates:
            features = self.feature_extractor.extract(
                candidate=candidate,
                query=processed_query,
                authority_lookup=authority_lookup,
            )
            final_score, explanations = self.scorer.score_candidate(features)

            highlight = candidate.get("highlight", {})
            snippet_highlights = highlight.get("content") or highlight.get("snippet") or []
            title_highlights = highlight.get("title")

            item_title = title_highlights[0] if title_highlights else candidate.get("title", "")
            item_snippet = snippet_highlights[0] if snippet_highlights else candidate.get("snippet", "")

            # Parse datetime
            pub_date = None
            if candidate.get("published_at"):
                try:
                    pub_date = datetime.fromisoformat(str(candidate["published_at"]).replace("Z", "+00:00"))
                except Exception:
                    pass

            item = SearchResultItem(
                id=candidate["id"],
                url=candidate["url"],
                canonical_url=candidate.get("canonical_url", candidate["url"]),
                domain=candidate.get("domain", ""),
                title=item_title,
                snippet=item_snippet,
                language=candidate.get("language", "en"),
                published_at=pub_date,
                score=round(final_score, 4),
                document_type=candidate.get("document_type", "webpage"),
                highlights=snippet_highlights,
                explanation=explanations if explain else [],
                features=features.to_dict() if explain else None,
            )
            reranked_items.append(item)

        # 5. Deterministic sorting: [-score, id] + soft domain diversity
        reranked_items.sort(
            key=lambda it: (it.score, it.id),
            reverse=True,
        )
        if not effective_domain:
            reranked_items = _apply_domain_diversity(
                reranked_items,
                max_per_domain=self.settings.SEARCH_MAX_RESULTS_PER_DOMAIN,
            )

        # 6. Pagination of reranked candidates
        total_unique = len(reranked_items)
        start_idx = (page - 1) * size
        end_idx = start_idx + size
        paged_results = reranked_items[start_idx:end_idx]

        total_pages = math.ceil(total_unique / size) if total_unique > 0 else 0
        took_ms = round((time.perf_counter() - start_time) * 1000, 2)

        resp = SearchResponse(
            query=clean_q,
            total=total_unique,
            page=page,
            size=size,
            total_pages=total_pages,
            took_ms=took_ms,
            results=paged_results,
            is_early_index=True,
            query_intent=processed_query.intent,
            spelling_suggestion=processed_query.spelling_suggestion,
            ranking_version=self.ranking_config.version,
            message="Results retrieved and ranked by Phase 3 intelligence pipeline",
        )
        self.cache.set(cache_key, resp)
        return resp

    def suggestions(self, query: str, size: int = 5) -> SuggestionsResponse:
        clean_q = query.strip()
        if not clean_q:
            return SuggestionsResponse(query="", suggestions=[])

        suggs = self.repo.get_suggestions(clean_q, size=size)
        return SuggestionsResponse(query=clean_q, suggestions=suggs)

    def stats(self) -> SearchStatsResponse:
        st = self.repo.get_stats()
        return SearchStatsResponse(
            total_documents=st.get("total_documents", 0),
            index_name=st.get("index_name", self.settings.OPENSEARCH_INDEX_NAME),
            index_alias=st.get("index_alias", self.settings.OPENSEARCH_INDEX_ALIAS),
            status=st.get("status", "unknown"),
            domains_count=st.get("domains_count", 0),
            top_domains=st.get("top_domains", []),
            storage_bytes=st.get("storage_bytes"),
            live_crawled_count=st.get("live_crawled_count", 0),
            cloud_archived_count=st.get("cloud_archived_count", 0),
            cloud_storage_formatted=st.get("cloud_storage_formatted", "0 MB"),
        )

    def get_crawled_pages(
        self,
        page: int = 1,
        size: int = 20,
        domain: Optional[str] = None,
        query: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retrieve paginated live crawled web pages."""
        return self.repo.get_crawled_pages(page=page, size=size, domain=domain, query=query)

