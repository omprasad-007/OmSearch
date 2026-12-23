from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.main import app
from app.ranking.config import RankingConfig
from app.ranking.features import FeatureExtractor
from app.ranking.query_processor import QueryProcessor, detect_query_language
from app.ranking.scorer import RerankingScorer
from app.semantic.embedder import HashedNgramEmbedder
from app.semantic.hybrid import reciprocal_rank_fusion
from app.semantic.vector_store import (
    VectorStore,
    build_knn_field_spec,
    build_knn_search_query,
    cosine_similarity,
)
from app.services.search_intelligence import (
    SearchAnalyticsService,
    SlidingWindowRateLimiter,
    generate_related_searches,
    passes_safe_search,
)
from app.services.search_service import SearchService, _matches_filters


def test_query_processor_booleans_plurals_malformed_and_language():
    qp = QueryProcessor()
    q = qp.process('postgresql -mvcc "full text" OR tutorials')
    assert "mvcc" in q.excluded_terms
    assert q.boolean_operator == "OR"
    assert "full text" in q.quoted_phrases
    assert "tutorial" in q.term_variants.get("tutorials", [])
    assert q.raw_query.startswith("postgresql")

    # Malformed / unmatched quotes handled safely
    weird = qp.process('"""!!!  ((python))  ""')
    assert "python" in weird.tokens

    # Language detection
    assert detect_query_language("python asynchronous programming") == "en"
    assert detect_query_language("el algoritmo de busqueda para web") == "es"
    assert detect_query_language("खोज इंजन") == "hi"


def test_ranking_url_heading_and_semantic_signals():
    qp = QueryProcessor()
    extractor = FeatureExtractor()
    scorer = RerankingScorer(RankingConfig(version="6.0.0"))
    q = qp.process("textsearch gin")

    cand = {
        "id": "pg_ts",
        "url": "https://postgresql.org/docs/textsearch",
        "title": "PostgreSQL Documentation",
        "headings": ["Full TextSearch and GIN Indexes"],
        "snippet": "Guide.",
        "content": "PostgreSQL textsearch supports GIN indexes.",
        "_raw_bm25": 4.0,
        "_semantic_score": 0.6,
        "pagerank": 0.85,
    }
    feats = extractor.extract(cand, q)
    assert feats.url_match > 0.0
    assert feats.heading_match > 0.0
    assert feats.semantic_score == 0.6
    score, explanations = scorer.score_candidate(feats)
    assert score > 0.0
    assert any("URL path" in e for e in explanations)
    assert any("heading" in e for e in explanations)
    assert any("Semantic" in e for e in explanations)


def test_hashed_ngram_embedder_similarity_and_knn_helpers():
    emb = HashedNgramEmbedder(dimensions=384)
    v_crawl = emb.embed_text("web crawler crawling politeness robots")
    v_crawlers = emb.embed_text("web crawlers politeness robots.txt")
    v_unrelated = emb.embed_text("chocolate cake baking recipe oven")

    assert len(v_crawl) == 384
    assert cosine_similarity(v_crawl, v_crawlers) > cosine_similarity(v_crawl, v_unrelated)

    spec = build_knn_field_spec(384)
    assert spec["type"] == "knn_vector"
    assert spec["dimension"] == 384
    knn_q = build_knn_search_query(v_crawl, k=10)
    assert knn_q["query"]["knn"]["embedding"]["k"] == 10


def test_vector_store_failure_isolation_and_upsert():
    broken = MagicMock()
    broken.embed_text.side_effect = RuntimeError("model crash")
    vs = VectorStore(embedder=broken)
    # Never raises when embedding fails
    assert vs.upsert_embedding("bad_doc", "hello world") is False


def test_rrf_fusion_and_keyword_fallback():
    kw = [{"id": "d1"}, {"id": "d2"}]
    sem = [("d2", 0.8), ("d3", 0.6)]
    fused = reciprocal_rank_fusion(kw, sem, k=60, keyword_weight=0.65, semantic_weight=0.35)
    # d2 appears in BOTH lists so it wins RRF over d3 and d1
    assert fused["d2"]["rrf_score"] > fused["d3"]["rrf_score"]
    assert fused["d2"]["rrf_score"] > fused["d1"]["rrf_score"]

    # Service falls back to keyword when vector store throws
    failing_vs = MagicMock()
    failing_vs.search.side_effect = RuntimeError("vector db offline")
    failing_vs.embedder = MagicMock(model_name="broken", model_version="v1")

    repo = MagicMock()
    repo.search_documents.return_value = {
        "hits": {
            "total": {"value": 1},
            "hits": [{
                "_id": "d1",
                "_score": 5.0,
                "_raw_bm25": 5.0,
                "_source": {
                    "id": "d1",
                    "url": "https://docs.python.org/3/",
                    "canonical_url": "https://docs.python.org/3/",
                    "domain": "docs.python.org",
                    "title": "Python Docs",
                    "snippet": "Python docs",
                    "content": "Python programming documentation.",
                    "language": "en",
                    "document_type": "official_doc",
                },
            }],
        }
    }
    svc = SearchService(repo=repo, settings=Settings(ON_DEMAND_CRAWL_ENABLED=False, SEARCH_ANALYTICS_ENABLED=False), vector_store=failing_vs)
    svc.cache._cache.clear()
    resp = svc.search("python", mode="hybrid")
    assert resp.used_fallback is True
    assert resp.total == 1
    assert resp.results[0].id == "d1"


def test_filters_safe_search_rate_limit_and_related():
    cand = {
        "title": "FastAPI Guide",
        "url": "https://fastapi.tiangolo.com/tutorial/",
        "snippet": "Async API framework.",
        "content": "Build REST APIs with Python FastAPI.",
        "domain": "fastapi.tiangolo.com",
        "language": "en",
        "document_type": "official_doc",
        "published_at": "2026-05-10T00:00:00+00:00",
    }
    assert _matches_filters(cand, content_type="official_doc", date_from="2026-01-01", date_to="2026-12-31", exact_phrases=["REST APIs"]) is True
    assert _matches_filters(cand, content_type="encyclopedia") is False
    assert _matches_filters(cand, date_from="2026-09-01") is False
    assert _matches_filters(cand, excluded_terms=["python"]) is False
    assert passes_safe_search("Explicit xxx video", "https://spam.example", "adult") is False
    assert passes_safe_search("Python Tutorial", "https://docs.python.org", "Learn Python") is True

    rl = SlidingWindowRateLimiter(max_requests_per_minute=2)
    assert rl.allow("10.0.0.1") is True
    assert rl.allow("10.0.0.1") is True
    assert rl.allow("10.0.0.1") is False
    assert rl.allow("10.0.0.2") is True

    rel = generate_related_searches("python", ["Python Asyncio Tutorial", "Python Concurrency Guide"], popular_queries=["python fastapi"], limit=3)
    assert "python fastapi" in rel
    assert len(rel) <= 3


def test_phase6_api_endpoints_and_validation():
    client = TestClient(app)
    token = get_settings().OPERATOR_API_KEY

    # Invalid mode & date rejected cleanly
    assert client.get("/api/v1/search?q=python&mode=bogus").status_code == 422
    assert client.get("/api/v1/search?q=python&date_from=not-a-date").status_code == 422
    assert client.get("/api/v1/search?q=python&date_from=2026-10-01&date_to=2026-01-01").status_code == 422

    # Related endpoint
    rel_resp = client.get("/api/v1/search/related?q=python")
    assert rel_resp.status_code == 200
    assert "related_searches" in rel_resp.json()

    # Analytics & backfill require operator auth
    assert client.get("/api/v1/search/analytics").status_code == 401
    assert client.post("/api/v1/search/embeddings/backfill").status_code == 401
    assert client.get("/api/v1/search/analytics", headers={"X-Operator-Token": token}).status_code == 200
    assert client.get("/api/v1/suggestions?q=py").status_code == 200

    # Analytics failure never crashes search
    analytics = SearchAnalyticsService()
    analytics.prune_old_logs(retention_days=30)
