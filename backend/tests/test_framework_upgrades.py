"""Tests for security hardening, headings round-trip, advanced operators, and intent-adaptive ranking."""
import sqlite3
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.ingestion.indexing_gateway import SharedIndexingGateway
from app.main import app
from app.ranking.features import CandidateFeatures
from app.ranking.query_processor import QueryProcessor
from app.ranking.scorer import RerankingScorer
from app.repositories.sqlite_fts_repo import SQLiteFTSRepository
from app.services.search_service import SearchService


def test_security_headers_gzip_and_cors_allowlist():
    client = TestClient(app)
    resp = client.get(
        "/api/v1/health",
        headers={
            "Accept-Encoding": "gzip",
            "Origin": "https://omsearch.web.app",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert "geolocation=()" in resp.headers.get("permissions-policy", "")
    assert resp.headers.get("access-control-allow-origin") == "https://omsearch.web.app"

    preflight = client.options(
        "/api/v1/crawl/jobs",
        headers={
            "Origin": "https://omsearch.web.app",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "X-Operator-Token, Content-Type",
        },
    )
    assert preflight.status_code == 200
    allowed_headers = preflight.headers.get("access-control-allow-headers", "")
    assert "*" not in allowed_headers
    assert "X-Operator-Token" in allowed_headers

    # Large payload should be compressed by GZipMiddleware
    large_resp = client.get("/sitemap.xml", headers={"Accept-Encoding": "gzip"})
    assert large_resp.status_code == 200
    assert large_resp.headers.get("content-encoding") == "gzip"


def test_query_processor_advanced_operators():
    qp = QueryProcessor()
    pq = qp.process(
        'intitle:"neural network" inurl:tutorial filetype:official_doc after:2025-01-01 before:2026-12-31 python'
    )
    assert pq.intitle_terms == ["neural network"]
    assert pq.inurl_terms == ["tutorial"]
    assert pq.content_type_filter == "official_doc"
    assert pq.date_from_filter == "2025-01-01"
    assert pq.date_to_filter == "2026-12-31"
    assert pq.normalized_query == "python"

    # Malformed dates ignored safely
    bad = qp.process("after:not-a-date before:2026/01/01 search")
    assert bad.date_from_filter is None
    assert bad.date_to_filter is None
    assert bad.normalized_query == "search"


def test_scorer_intent_adaptive_weights():
    scorer = RerankingScorer()
    nav_features = CandidateFeatures(
        doc_id="1",
        url="https://docs.python.org/3/",
        bm25_raw=5.0,
        bm25_norm=0.5,
        title_coverage=1.0,
        exact_title_match=1.0,
        phrase_match=0.0,
        keyword_coverage=1.0,
        authority=0.8,
        freshness=0.1,
        quality=0.8,
        spam_risk=0.0,
        url_match=1.0,
        heading_match=0.0,
    )
    base_score, base_exp = scorer.score_candidate(nav_features)
    nav_score, nav_exp = scorer.score_candidate(nav_features, intent="navigational")
    assert nav_score > base_score
    assert any("Intent-adaptive" in e for e in nav_exp)
    assert not any("Intent-adaptive" in e for e in base_exp)

    fresh_features = CandidateFeatures(
        doc_id="2",
        url="https://example.org/release",
        bm25_raw=4.0,
        bm25_norm=0.4,
        title_coverage=0.5,
        exact_title_match=0.0,
        phrase_match=0.0,
        keyword_coverage=1.0,
        authority=0.2,
        freshness=0.95,
        quality=0.7,
        spam_risk=0.0,
        url_match=0.0,
        heading_match=0.0,
    )
    fresh_base, _ = scorer.score_candidate(fresh_features)
    fresh_boost, _ = scorer.score_candidate(fresh_features, intent="freshness")
    assert fresh_boost > fresh_base

    tech_features = CandidateFeatures(
        doc_id="3",
        url="https://example.org/asyncio-guide",
        bm25_raw=8.0,
        bm25_norm=0.7,
        title_coverage=0.5,
        exact_title_match=0.0,
        phrase_match=0.0,
        keyword_coverage=1.0,
        authority=0.3,
        freshness=0.1,
        quality=0.8,
        spam_risk=0.0,
        url_match=1.0,
        heading_match=1.0,
    )
    tech_base, _ = scorer.score_candidate(tech_features)
    tech_boost, _ = scorer.score_candidate(tech_features, intent="technical")
    assert tech_boost > tech_base


def test_sqlite_fts_headings_migration_and_roundtrip(tmp_path):
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE documents (
            rowid INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE,
            url TEXT UNIQUE,
            canonical_url TEXT,
            domain TEXT,
            title TEXT,
            snippet TEXT,
            content TEXT,
            language TEXT DEFAULT 'en',
            document_type TEXT DEFAULT 'webpage',
            published_at TEXT,
            indexed_at TEXT,
            pagerank REAL DEFAULT 0.0
        );
        """
    )
    conn.execute(
        "INSERT INTO documents (id, url, canonical_url, domain, title, snippet, content, published_at, indexed_at, pagerank) "
        "VALUES ('old1', 'https://example.org/old', 'https://example.org/old', 'example.org', 'Legacy Page', 'Old snippet', 'Old body text', '2024-01-01', '2024-01-01', 0.5)"
    )
    conn.commit()
    conn.close()

    repo = SQLiteFTSRepository(db_path=str(legacy_db))
    old_doc = repo.get_document("old1")
    assert old_doc is not None
    assert old_doc["headings"] == []

    headings = ["Asyncio Overview", "Event Loops", "Tasks and Coroutines"]
    repo.index_document({
        "id": "new1",
        "url": "https://docs.python.org/3/library/asyncio.html",
        "canonical_url": "https://docs.python.org/3/library/asyncio.html",
        "domain": "docs.python.org",
        "title": "Python Asyncio Guide",
        "snippet": "Guide to asynchronous programming in Python.",
        "content": "Learn asyncio event loops, tasks, and coroutines in Python.",
        "headings": headings,
        "document_type": "official_doc",
        "published_at": "2026-03-10",
        "indexed_at": "2026-03-10",
        "pagerank": 0.9,
    })

    fetched = repo.get_document("new1")
    assert fetched is not None
    assert fetched["headings"] == headings

    res = repo.search_documents({"query": "asyncio", "size": 5})
    assert res["hits"]["total"]["value"] >= 1
    assert res["hits"]["hits"][0]["_source"]["headings"] == headings


def test_search_service_filters_with_new_operators_and_exposes_headings():
    docs = [
        {
            "_id": "d1",
            "_score": 12.0,
            "_raw_bm25": 12.0,
            "_source": {
                "id": "d1",
                "url": "https://docs.python.org/3/tutorial/asyncio.html",
                "canonical_url": "https://docs.python.org/3/tutorial/asyncio.html",
                "domain": "docs.python.org",
                "title": "Python Asyncio Tutorial",
                "snippet": "Asynchronous programming guide with coroutines.",
                "content": "Python asyncio tutorial covering event loops and tasks.",
                "headings": ["Event Loops", "Coroutines"],
                "language": "en",
                "document_type": "official_doc",
                "published_at": "2026-02-15T00:00:00Z",
                "pagerank": 0.9,
            },
            "highlight": {},
        },
        {
            "_id": "d2",
            "_score": 10.0,
            "_raw_bm25": 10.0,
            "_source": {
                "id": "d2",
                "url": "https://blog.example.org/2023/notes",
                "canonical_url": "https://blog.example.org/2023/notes",
                "domain": "blog.example.org",
                "title": "Random Notes on Python",
                "snippet": "Old notes about asyncio.",
                "content": "Python asyncio notes from 2023.",
                "headings": ["Summary"],
                "language": "en",
                "document_type": "webpage",
                "published_at": "2023-05-01T00:00:00Z",
                "pagerank": 0.4,
            },
            "highlight": {},
        },
    ]
    fake_repo = MagicMock()
    fake_repo.search_documents.return_value = {
        "hits": {"total": {"value": 2}, "hits": docs}
    }
    svc = SearchService(repo=fake_repo)
    resp = svc.search(
        "intitle:asyncio inurl:tutorial filetype:official_doc after:2025-01-01 before:2026-12-31 python",
        mode="keyword",
    )
    assert resp.total == 1
    assert resp.results[0].id == "d1"
    assert resp.results[0].headings == ["Event Loops", "Coroutines"]
    assert resp.applied_filters["intitle"] == ["asyncio"]
    assert resp.applied_filters["inurl"] == ["tutorial"]
    assert resp.applied_filters["content_type"] == "official_doc"
    assert resp.applied_filters["date_from"] == "2025-01-01"
    assert resp.applied_filters["date_to"] == "2026-12-31"


def test_indexing_gateway_triggers_async_embedding_hook():
    fake_os = MagicMock()
    fake_os.index_document.return_value = True
    fake_vstore = MagicMock()
    gateway = SharedIndexingGateway(os_repo=fake_os)

    settings = get_settings()
    with (
        patch.object(settings, "SEMANTIC_SEARCH_ENABLED", True),
        patch("app.semantic.vector_store.get_vector_store", return_value=fake_vstore),
    ):
        res = gateway.submit_document(
            raw_url="https://example.org/embed-hook-test",
            title="Embedding Hook Test",
            content="Testing automatic async embedding hook after indexing succeeds.",
        )

    assert res["indexed"] is True
    fake_vstore.upsert_embedding_async.assert_called_once()
