from unittest.mock import MagicMock

from app.ranking.deduplication import NearDuplicateSuppressor
from app.ranking.features import FeatureExtractor
from app.ranking.query_processor import QueryProcessor
from app.repositories.sqlite_fts_repo import SQLiteFTSRepository
from app.schemas.search import SearchResultItem
from app.services.search_service import _apply_domain_diversity
from crawler.om_crawler.robots_policy import RobotsCacheEntry


def test_query_processor_inline_operators_and_stop_words():
    qp = QueryProcessor()
    res = qp.process('site:docs.python.org lang:en how to use asyncio')
    assert res.domain_filter == "docs.python.org"
    assert res.language_filter == "en"
    assert res.normalized_query == "how to use asyncio"
    assert "how" not in res.content_tokens
    assert "to" not in res.content_tokens
    assert "asyncio" in res.content_tokens


def test_query_processor_spellcheck_distance_two_for_long_words():
    qp = QueryProcessor()
    res = qp.process("documntaton guide")
    assert res.spelling_suggestion == "documentation guide"


def test_feature_extractor_word_boundary_raw_bm25_and_pagerank_fallback():
    qp = QueryProcessor()
    extractor = FeatureExtractor()
    q = qp.process("how to use go")
    # "good" and "algorithm" contain substring "go" but must NOT match word-boundary "go"
    candidate_bad = {
        "id": "bad",
        "url": "https://example.org/algo",
        "title": "Good Algorithm Guide",
        "snippet": "Going over algorithmic ideas.",
        "content": "Good algorithms keep going fast.",
        "_score": 120.0,
        "_raw_bm25": 2.0,
        "pagerank": 0.9,
    }
    f_bad = extractor.extract(candidate_bad, q, authority_lookup={})
    assert f_bad.title_coverage == 0.0
    assert f_bad.keyword_coverage < 1.0
    # Must use _raw_bm25=2.0 instead of inflated _score=120.0 (which clipped at 1.0)
    assert f_bad.bm25_norm < 0.5
    # Must fall back to candidate.pagerank instead of flat 0.05
    assert f_bad.authority > 0.5


def test_dedup_ignores_synthetic_metadata_header_lines():
    suppressor = NearDuplicateSuppressor(similarity_threshold=0.70)
    doc_a = {
        "id": "a",
        "title": "Alpha Topic",
        "content": "Alpha Topic\n\nCategory: Docs\nDomain: docs.python.org\nURL: https://docs.python.org/a\n\nShort alpha explanation about coroutines.",
    }
    doc_b = {
        "id": "b",
        "title": "Beta Topic",
        "content": "Beta Topic\n\nCategory: Docs\nDomain: docs.python.org\nURL: https://docs.python.org/b\n\nShort beta explanation about sockets.",
    }
    accepted, suppressed = suppressor.filter_candidates([doc_a, doc_b])
    assert len(accepted) == 2
    assert len(suppressed) == 0


def test_fts5_synonyms_quoted_phrases_stopwords_and_content_snippets(tmp_path):
    repo = SQLiteFTSRepository(db_path=str(tmp_path / "rel_test.db"))
    repo.index_documents_bulk([
        {
            "id": "pg1",
            "url": "https://postgresql.org/docs/mvcc",
            "domain": "postgresql.org",
            "title": "PostgreSQL Concurrency Control",
            "snippet": "Database overview.",
            "content": "PostgreSQL uses MVCC to handle concurrent transactions cleanly. Okapi BM25 ranking is mentioned deep in this guide.",
            "pagerank": 0.9,
        },
        {
            "id": "fa1",
            "url": "https://fastapi.tiangolo.com/tutorial/async",
            "domain": "fastapi.tiangolo.com",
            "title": "FastAPI Async Tutorial",
            "snippet": "Build APIs.",
            "content": "FastAPI supports Python async endpoints with automatic OpenAPI docs.",
            "pagerank": 0.85,
        },
    ])

    # Synonym query: "postgres" -> matches "PostgreSQL"
    syn_resp = repo.search_documents(
        {"q": "postgres", "size": 10},
        synonym_map={"postgres": ["postgresql"]},
    )
    assert syn_resp["hits"]["total"]["value"] == 1
    assert syn_resp["hits"]["hits"][0]["_id"] == "pg1"
    assert "_raw_bm25" in syn_resp["hits"]["hits"][0]

    # Quoted phrase query + content column snippet highlight
    phrase_resp = repo.search_documents(
        {"q": "okapi bm25", "size": 10},
        quoted_phrases=["Okapi BM25"],
    )
    assert phrase_resp["hits"]["total"]["value"] == 1
    hl = phrase_resp["hits"]["hits"][0]["highlight"]["content"][0]
    assert "<mark>Okapi BM25</mark>" in hl

    # Stop words stripped from AND query: "what is fastapi" still strictly matches "FastAPI"
    stop_resp = repo.search_documents({"q": "what is fastapi", "size": 10})
    assert stop_resp["hits"]["total"]["value"] == 1
    assert stop_resp["hits"]["hits"][0]["_id"] == "fa1"


def test_apply_domain_diversity_soft_cap():
    items = [
        SearchResultItem(id=f"w{i}", url=f"https://en.wikipedia.org/{i}", canonical_url=f"https://en.wikipedia.org/{i}", domain="en.wikipedia.org", title=f"W{i}", snippet="s", score=1.0 - i * 0.01)
        for i in range(4)
    ] + [
        SearchResultItem(id="py1", url="https://docs.python.org/1", canonical_url="https://docs.python.org/1", domain="docs.python.org", title="Py", snippet="s", score=0.5),
    ]
    diversified = _apply_domain_diversity(items, max_per_domain=2)
    assert len(diversified) == 5
    # First 2 from wikipedia, then python docs before remaining wikipedia overflow
    assert [it.domain for it in diversified[:3]] == [
        "en.wikipedia.org",
        "en.wikipedia.org",
        "docs.python.org",
    ]


def test_robots_cache_entry_uses_custom_user_agent_for_crawl_delay():
    parser = MagicMock()
    parser.crawl_delay.return_value = 5.0
    entry = RobotsCacheEntry(
        parser=parser,
        fetched_at=0.0,
        status_code=200,
        user_agent="CustomBot/1.0",
    )
    parser.crawl_delay.assert_called_once_with("CustomBot/1.0")
    assert entry.crawl_delay == 5.0
