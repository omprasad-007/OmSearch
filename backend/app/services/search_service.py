import logging
import math
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.core.config import Settings, get_settings
from app.ranking.bm25 import build_bm25_search_query
from app.ranking.config import DEFAULT_RANKING_CONFIG, RankingConfig
from app.ranking.deduplication import NearDuplicateSuppressor
from app.ranking.features import FeatureExtractor
from app.ranking.query_processor import STOP_WORDS, ProcessedQuery, QueryProcessor
from app.ranking.scorer import RerankingScorer
from app.ranking.synonyms import SynonymExpander
from app.repositories.database import PageAuthority, get_db_manager
from app.repositories.opensearch_repo import OpenSearchRepository, get_opensearch_repo
from app.schemas.search import (
    SearchResponse,
    SearchResultItem,
    SearchStatsResponse,
    SuggestionsResponse,
)
from app.semantic.hybrid import reciprocal_rank_fusion
from app.semantic.vector_store import VectorStore, get_vector_store
from app.services.search_intelligence import (
    generate_related_searches,
    get_search_analytics_service,
    passes_safe_search,
)

logger = logging.getLogger(__name__)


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
                del self._cache[key]
        return None

    def set(self, key: str, val: Any):
        with self._lock:
            if len(self._cache) >= self.max_size:
                oldest_key = min(self._cache.keys(), key=lambda k: self._cache[k][0])
                del self._cache[oldest_key]
            self._cache[key] = (time.time(), val)


_global_query_cache = SearchQueryCache()
_inflight_crawl_queries: set = set()
_inflight_crawl_lock = threading.Lock()


def _dispatch_background_crawl(query: str) -> None:
    """Trigger on-demand crawling asynchronously so user searches stay fast."""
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


def _matches_filters(
    cand: Dict[str, Any],
    *,
    domain: Optional[str] = None,
    language: Optional[str] = None,
    content_type: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    intitle_terms: Optional[List[str]] = None,
    inurl_terms: Optional[List[str]] = None,
    exact_phrases: Optional[List[str]] = None,
    excluded_terms: Optional[List[str]] = None,
    safe_search: bool = True,
) -> bool:
    """Apply consistent validation & filtering across both keyword and hybrid/semantic candidates."""
    if domain:
        cand_dom = (cand.get("domain") or "").lower()
        target_dom = domain.strip().lower()
        if cand_dom != target_dom and not cand_dom.endswith(f".{target_dom}"):
            return False

    if language:
        if (cand.get("language") or "en").lower() != language.strip().lower():
            return False

    if content_type:
        ct = content_type.strip().lower()
        doc_type = (cand.get("document_type") or "").lower()
        url_path = (cand.get("url") or "").lower().split("?", 1)[0].split("#", 1)[0]
        if doc_type != ct and not url_path.endswith(f".{ct}"):
            return False

    if date_from or date_to:
        raw_dt = str(cand.get("published_at") or cand.get("indexed_at") or "")
        doc_date = raw_dt[:10] if len(raw_dt) >= 10 else ""
        if date_from and (not doc_date or doc_date < date_from):
            return False
        if date_to and (not doc_date or doc_date > date_to):
            return False

    if intitle_terms:
        title_lower = (cand.get("title") or "").lower()
        for term in intitle_terms:
            if term.lower() not in title_lower:
                return False

    if inurl_terms:
        url_lower = (cand.get("url") or "").lower()
        for term in inurl_terms:
            if term.lower() not in url_lower:
                return False

    full_text = f"{cand.get('title', '')} {cand.get('snippet', '')} {cand.get('content', '')}".lower()
    if exact_phrases:
        for qp in exact_phrases:
            if qp.lower() not in full_text:
                return False

    if excluded_terms:
        for ex in excluded_terms:
            if re.search(rf"\b{re.escape(ex.lower())}\b", full_text):
                return False

    if safe_search and not passes_safe_search(
        cand.get("title", ""), cand.get("url", ""), cand.get("snippet", "")
    ):
        return False

    return True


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
            "headings": source.get("headings") or [],
            "language": source.get("language", "en"),
            "published_at": source.get("published_at"),
            "indexed_at": source.get("indexed_at"),
            "document_type": source.get("document_type", "webpage"),
            "pagerank": float(source.get("pagerank") or 0.0),
            "_score": float(hit.get("_score") or 0.0),
            "_raw_bm25": hit.get("_raw_bm25"),
            "_semantic_score": float(hit.get("_semantic_score") or 0.0),
            "highlight": hit.get("highlight", {}),
        })
    return formatted


class SearchService:
    def __init__(
        self,
        repo: Optional[OpenSearchRepository] = None,
        settings: Optional[Settings] = None,
        ranking_config: Optional[RankingConfig] = None,
        vector_store: Optional[VectorStore] = None,
    ):
        self.settings = settings or get_settings()
        self.repo = repo or get_opensearch_repo()
        self.ranking_config = ranking_config or DEFAULT_RANKING_CONFIG
        self.vector_store = vector_store

        self.query_processor = QueryProcessor()
        self.synonym_expander = SynonymExpander()
        self.feature_extractor = FeatureExtractor(
            freshness_half_life_days=self.ranking_config.freshness_half_life_days
        )
        self.scorer = RerankingScorer(config=self.ranking_config)
        self.deduplicator = NearDuplicateSuppressor()
        self.db_mgr = get_db_manager()
        self.cache = _global_query_cache

    def _get_vector_store(self) -> Optional[VectorStore]:
        if self.vector_store is not None:
            return self.vector_store
        if not self.settings.SEMANTIC_SEARCH_ENABLED:
            return None
        try:
            return get_vector_store()
        except Exception as exc:
            logger.debug("Vector store unavailable (falling back to keyword): %s", exc)
            return None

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

    def _log_analytics_safe(self, query: str, mode: str, count: int, took_ms: float) -> None:
        try:
            get_search_analytics_service().log_query(query, mode, count, took_ms, had_error=False)
        except Exception:
            pass

    def search(
        self,
        query: str,
        page: int = 1,
        size: int = 10,
        language: Optional[str] = None,
        domain: Optional[str] = None,
        explain: bool = False,
        mode: Optional[str] = None,
        content_type: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        exact_phrase: Optional[str] = None,
        safe_search: bool = True,
    ) -> SearchResponse:
        start_time = time.perf_counter()

        page = max(1, page)
        size = min(max(1, size), self.settings.MAX_PAGE_SIZE)
        clean_q = query.strip()
        requested_mode = (mode or self.settings.SEARCH_DEFAULT_MODE or "keyword").lower()
        if requested_mode not in ("keyword", "semantic", "hybrid"):
            requested_mode = "keyword"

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
                mode=requested_mode,
            )

        # Cache key includes all filter and mode parameters
        cache_key = (
            f"{clean_q.lower()}:{page}:{size}:{language or ''}:{domain or ''}:"
            f"{explain}:{requested_mode}:{content_type or ''}:{date_from or ''}:"
            f"{date_to or ''}:{exact_phrase or ''}:{int(safe_search)}"
        )
        cached = self.cache.get(cache_key)
        if cached is not None:
            took_ms = round((time.perf_counter() - start_time) * 1000, 2)
            self._log_analytics_safe(clean_q, requested_mode, cached.total, took_ms)
            return cached.model_copy(update={"took_ms": took_ms})

        # 1. Query Understanding Layer (preserves raw_query for display & fallback)
        processed_query: ProcessedQuery = self.query_processor.process(clean_q)
        effective_domain = domain or processed_query.domain_filter
        effective_lang = language or processed_query.language_filter
        effective_content_type = content_type or processed_query.content_type_filter
        effective_date_from = date_from or processed_query.date_from_filter
        effective_date_to = date_to or processed_query.date_to_filter
        operator_terms = processed_query.intitle_terms + processed_query.inurl_terms
        retrieval_query = (
            processed_query.normalized_query
            or (" ".join(operator_terms) if operator_terms else clean_q)
        )

        all_phrases = list(processed_query.quoted_phrases)
        if exact_phrase and exact_phrase not in all_phrases:
            all_phrases.append(exact_phrase)

        applied_filters: Dict[str, Any] = {}
        if effective_domain:
            applied_filters["domain"] = effective_domain
        if effective_lang:
            applied_filters["lang"] = effective_lang
        if effective_content_type:
            applied_filters["content_type"] = effective_content_type
        if effective_date_from:
            applied_filters["date_from"] = effective_date_from
        if effective_date_to:
            applied_filters["date_to"] = effective_date_to
        if processed_query.intitle_terms:
            applied_filters["intitle"] = processed_query.intitle_terms
        if processed_query.inurl_terms:
            applied_filters["inurl"] = processed_query.inurl_terms
        if all_phrases:
            applied_filters["exact_phrases"] = all_phrases
        if processed_query.excluded_terms:
            applied_filters["excluded_terms"] = processed_query.excluded_terms
        if not safe_search:
            applied_filters["safe_search"] = False

        # Controlled synonym + singular/plural expansion (only when unquoted)
        synonym_map: Dict[str, List[str]] = {}
        if self.ranking_config.enable_synonyms and not all_phrases:
            expanded_all: List[str] = []
            for tok in (processed_query.content_tokens or processed_query.tokens):
                syns = list(self.synonym_expander.get_synonyms(tok))
                variants = processed_query.term_variants.get(tok, [])
                merged = list(dict.fromkeys(syns + variants))[:3]
                if merged:
                    synonym_map[tok] = merged
                    expanded_all.extend(merged)
            processed_query.expanded_synonyms = list(dict.fromkeys(expanded_all))

        candidate_pool_limit = min(500, max(size * page + size, self.ranking_config.candidate_pool_size))

        # 2a. Keyword candidate generation (always run for keyword & hybrid modes)
        keyword_candidates: List[Dict[str, Any]] = []
        if requested_mode in ("keyword", "hybrid"):
            es_query = build_bm25_search_query(
                query_str=retrieval_query,
                page=1,
                size=candidate_pool_limit,
                language_filter=effective_lang,
                domain_filter=effective_domain,
            )
            response_data = self.repo.search_documents(
                es_query,
                quoted_phrases=all_phrases or None,
                synonym_map=synonym_map or None,
            )
            raw_hits = response_data.get("hits", {}).get("hits", [])
            keyword_candidates = _format_hits(raw_hits)

        # 2b. Semantic candidate generation (optional, graceful fallback to keyword)
        semantic_pairs: List[tuple[str, float]] = []
        semantic_model_label: Optional[str] = None
        used_fallback = False

        if requested_mode in ("semantic", "hybrid"):
            vstore = self._get_vector_store()
            if vstore is None:
                used_fallback = True
            else:
                try:
                    semantic_pairs = vstore.search(retrieval_query, top_k=min(50, candidate_pool_limit))
                    semantic_model_label = f"{vstore.embedder.model_name}:{vstore.embedder.model_version}"
                    if not semantic_pairs:
                        used_fallback = True
                except Exception as exc:
                    logger.warning("Semantic retrieval failed (falling back to keyword): %s", exc)
                    used_fallback = True

            # If user requested semantic-only and vector store is empty/unavailable, fall back cleanly to keyword
            if requested_mode == "semantic" and not semantic_pairs:
                used_fallback = True
                es_query = build_bm25_search_query(
                    query_str=retrieval_query,
                    page=1,
                    size=candidate_pool_limit,
                    language_filter=effective_lang,
                    domain_filter=effective_domain,
                )
                response_data = self.repo.search_documents(
                    es_query,
                    quoted_phrases=all_phrases or None,
                    synonym_map=synonym_map or None,
                )
                keyword_candidates = _format_hits(response_data.get("hits", {}).get("hits", []))

        # 2c. Merge candidates (RRF for hybrid, vector lookup for semantic, direct for keyword)
        candidate_items: List[Dict[str, Any]] = []
        if semantic_pairs and requested_mode in ("semantic", "hybrid"):
            cand_by_id: Dict[str, Dict[str, Any]] = {c["id"]: c for c in keyword_candidates if c.get("id")}
            # Fetch full metadata for semantic hits not already in keyword pool
            for did, sim in semantic_pairs:
                if did in cand_by_id:
                    cand_by_id[did]["_semantic_score"] = float(sim)
                else:
                    doc = self.repo.get_document(did)
                    if doc:
                        cand_by_id[did] = {
                            "id": doc.get("id", did),
                            "url": doc.get("url", ""),
                            "canonical_url": doc.get("canonical_url", doc.get("url", "")),
                            "domain": doc.get("domain", ""),
                            "title": doc.get("title", ""),
                            "content": doc.get("content", ""),
                            "snippet": doc.get("snippet", ""),
                            "headings": doc.get("headings") or [],
                            "language": doc.get("language", "en"),
                            "published_at": doc.get("published_at"),
                            "indexed_at": doc.get("indexed_at"),
                            "document_type": doc.get("document_type", "webpage"),
                            "pagerank": float(doc.get("pagerank") or 0.0),
                            "_score": float(sim),
                            "_raw_bm25": 0.0,
                            "_semantic_score": float(sim),
                            "highlight": {},
                        }

            if requested_mode == "semantic":
                candidate_items = [cand_by_id[did] for did, _ in semantic_pairs if did in cand_by_id]
            else:
                rrf = reciprocal_rank_fusion(
                    keyword_ranked=keyword_candidates,
                    semantic_ranked=semantic_pairs,
                    k=self.settings.HYBRID_RRF_K,
                    keyword_weight=self.settings.HYBRID_KEYWORD_WEIGHT,
                    semantic_weight=self.settings.HYBRID_SEMANTIC_WEIGHT,
                )
                for did, meta in sorted(rrf.items(), key=lambda kv: kv[1]["rrf_score"], reverse=True):
                    if did in cand_by_id:
                        cand = cand_by_id[did]
                        cand["_semantic_score"] = max(cand.get("_semantic_score", 0.0), meta["semantic_similarity"])
                        cand["_rrf_score"] = meta["rrf_score"]
                        candidate_items.append(cand)
        else:
            candidate_items = keyword_candidates

        # Apply unified filters (domain, lang, content_type, date range, intitle, inurl, exact_phrase, NOT exclusions, safe_search)
        candidate_items = [
            c for c in candidate_items
            if _matches_filters(
                c,
                domain=effective_domain,
                language=effective_lang,
                content_type=effective_content_type,
                date_from=effective_date_from,
                date_to=effective_date_to,
                intitle_terms=processed_query.intitle_terms or None,
                inurl_terms=processed_query.inurl_terms or None,
                exact_phrases=all_phrases or None,
                excluded_terms=processed_query.excluded_terms or None,
                safe_search=safe_search,
            )
        ]

        # Strict keyword relevance guard for keyword-driven results (allows strong semantic hits in semantic/hybrid)
        query_terms = [t for t in re.findall(r"[\w]+", retrieval_query.lower()) if len(t) >= 1]
        substantive_kws = [w for w in query_terms if w not in STOP_WORDS and len(w) >= 2] or query_terms
        primary_kws = [w for w in substantive_kws if not w.isdigit()] or substantive_kws

        def _kw_matches(kw: str, word_set: set, text: str) -> bool:
            for term in [kw] + synonym_map.get(kw, []):
                tl = term.lower()
                if tl in word_set:
                    return True
                if len(tl) >= 3 and re.search(rf"\b{re.escape(tl)}\b", text):
                    return True
            return False

        def is_doc_relevant(cand: Dict[str, Any]) -> bool:
            if requested_mode == "semantic" and float(cand.get("_semantic_score") or 0.0) > 0.0:
                return True
            if requested_mode == "hybrid" and float(cand.get("_semantic_score") or 0.0) >= 0.25:
                return True
            doc_text = f"{cand.get('title', '')} {cand.get('snippet', '')} {cand.get('content', '')}".lower()
            word_set = set(re.findall(r"[\w]+", doc_text))
            if not primary_kws:
                return True
            if not any(_kw_matches(kw, word_set, doc_text) for kw in primary_kws):
                return False
            matched = sum(1 for kw in substantive_kws if _kw_matches(kw, word_set, doc_text))
            min_match = max(1, math.ceil(len(substantive_kws) * 0.5))
            return matched >= min_match

        relevant_candidates = [c for c in candidate_items if is_doc_relevant(c)]

        # Background on-demand crawl when index lacks enough matches (never blocks user HTTP request)
        if len(relevant_candidates) < 3 and len(retrieval_query) >= 2 and self.settings.ON_DEMAND_CRAWL_ENABLED:
            if self.settings.SYNC_ON_DEMAND_CRAWL:
                try:
                    from app.services.on_demand_indexer import get_on_demand_indexer
                    crawled_docs = get_on_demand_indexer().crawl_and_index_query(clean_q)
                    if crawled_docs and requested_mode != "semantic":
                        es_query = build_bm25_search_query(
                            query_str=retrieval_query,
                            page=1,
                            size=candidate_pool_limit,
                            language_filter=effective_lang,
                            domain_filter=effective_domain,
                        )
                        fresh_resp = self.repo.search_documents(
                            es_query,
                            quoted_phrases=all_phrases or None,
                            synonym_map=synonym_map or None,
                        )
                        fresh_hits = _format_hits(fresh_resp.get("hits", {}).get("hits", []))
                        relevant_candidates = [
                            c for c in fresh_hits
                            if _matches_filters(
                                c,
                                domain=effective_domain,
                                language=effective_lang,
                                content_type=effective_content_type,
                                date_from=effective_date_from,
                                date_to=effective_date_to,
                                intitle_terms=processed_query.intitle_terms or None,
                                inurl_terms=processed_query.inurl_terms or None,
                                exact_phrases=all_phrases or None,
                                excluded_terms=processed_query.excluded_terms or None,
                                safe_search=safe_search,
                            ) and is_doc_relevant(c)
                        ]
                except Exception as e:
                    logger.debug("On-demand crawl-and-retry notice: %s", e)
            else:
                _dispatch_background_crawl(retrieval_query)

        if not relevant_candidates:
            took_ms = round((time.perf_counter() - start_time) * 1000, 2)
            self._log_analytics_safe(clean_q, requested_mode, 0, took_ms)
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
                mode=requested_mode,
                used_fallback=used_fallback,
                applied_filters=applied_filters,
                detected_language=processed_query.detected_language,
                semantic_model=semantic_model_label if not used_fallback else None,
                message=(
                    "No indexed matches yet; fetching fresh web pages in the background."
                    if self.settings.ON_DEMAND_CRAWL_ENABLED and not self.settings.SYNC_ON_DEMAND_CRAWL
                    else None
                ),
            )

        # 3. Near-Duplicate Suppression & Canonical URL Dedup
        seen_canon: set[str] = set()
        deduped_exact: List[Dict[str, Any]] = []
        for cand in relevant_candidates:
            canon = (cand.get("canonical_url") or cand.get("url") or cand.get("id") or "").lower()
            if canon and canon in seen_canon:
                continue
            if canon:
                seen_canon.add(canon)
            deduped_exact.append(cand)

        if self.ranking_config.enable_near_dedup:
            unique_candidates, _ = self.deduplicator.filter_candidates(deduped_exact)
        else:
            unique_candidates = deduped_exact

        # 4. Stage 2: Feature Extraction & Transparent Reranking
        candidate_urls = [c["url"] for c in unique_candidates if c.get("url")]
        authority_lookup = self._get_authority_lookup(candidate_urls)

        reranked_items: List[SearchResultItem] = []
        for candidate in unique_candidates:
            features = self.feature_extractor.extract(
                candidate=candidate,
                query=processed_query,
                authority_lookup=authority_lookup,
            )
            final_score, explanations = self.scorer.score_candidate(
                features,
                intent=processed_query.intent,
            )
            if candidate.get("_rrf_score"):
                final_score = round(final_score + (candidate["_rrf_score"] * 2.0), 4)
                explanations.append("Hybrid RRF fusion boost")

            highlight = candidate.get("highlight", {})
            snippet_highlights = highlight.get("content") or highlight.get("snippet") or []
            title_highlights = highlight.get("title")

            item_title = title_highlights[0] if title_highlights else candidate.get("title", "")
            item_snippet = snippet_highlights[0] if snippet_highlights else candidate.get("snippet", "")

            pub_date = None
            if candidate.get("published_at"):
                try:
                    pub_date = datetime.fromisoformat(str(candidate["published_at"]).replace("Z", "+00:00"))
                except Exception:
                    pass

            reranked_items.append(
                SearchResultItem(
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
                    headings=list(candidate.get("headings") or []),
                    highlights=snippet_highlights,
                    explanation=explanations if explain else [],
                    features=features.to_dict() if explain else None,
                )
            )

        # 5. Deterministic sorting + soft domain diversity
        reranked_items.sort(key=lambda it: (it.score, it.id), reverse=True)
        if not effective_domain:
            reranked_items = _apply_domain_diversity(
                reranked_items,
                max_per_domain=self.settings.SEARCH_MAX_RESULTS_PER_DOMAIN,
            )

        # 6. Related searches (fast co-occurrence + popular queries)
        popular = []
        try:
            popular = get_search_analytics_service().get_popular_queries(limit=8)
        except Exception:
            pass
        related = generate_related_searches(
            clean_q, [it.title for it in reranked_items[:10]], popular_queries=popular, limit=5
        )

        # 7. Pagination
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
            mode=requested_mode,
            used_fallback=used_fallback,
            related_searches=related,
            applied_filters=applied_filters,
            detected_language=processed_query.detected_language,
            semantic_model=semantic_model_label if not used_fallback else None,
            message=(
                "Results retrieved using keyword fallback (vector embeddings unavailable)."
                if used_fallback and requested_mode in ("semantic", "hybrid")
                else "Results retrieved and ranked by Phase 6 intelligence pipeline"
            ),
        )
        self.cache.set(cache_key, resp)
        self._log_analytics_safe(clean_q, requested_mode, total_unique, took_ms)
        return resp

    def suggestions(self, query: str, size: int = 5) -> SuggestionsResponse:
        clean_q = query.strip()
        if not clean_q:
            return SuggestionsResponse(query="", suggestions=[], popular=[])

        suggs = self.repo.get_suggestions(clean_q, size=size)
        popular: List[str] = []
        try:
            popular = get_search_analytics_service().get_popular_queries(prefix=clean_q, limit=min(5, size))
        except Exception:
            pass
        return SuggestionsResponse(query=clean_q, suggestions=suggs, popular=popular)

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
