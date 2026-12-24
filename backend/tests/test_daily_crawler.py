import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.ingestion import daily_crawler
from app.main import app
from app.repositories.database import CrawlJob, FrontierStatus, URLRecord, get_db_manager
from app.repositories.sqlite_fts_repo import SQLiteFTSRepository


def test_normalize_crawl_url_filters_junk_and_tracking():
    assert daily_crawler.normalize_crawl_url("https://DOCS.PYTHON.ORG/3/library/index.html#top") == (
        "https://docs.python.org/3/library/index.html"
    )
    assert daily_crawler.normalize_crawl_url(
        "https://example.com/article?id=42&utm_source=twitter&fbclid=abc123"
    ) == "https://example.com/article?id=42"
    assert daily_crawler.normalize_crawl_url("https://example.com/photo.jpg") is None
    assert daily_crawler.normalize_crawl_url("https://example.com/assets/app.css") is None
    assert daily_crawler.normalize_crawl_url("https://example.com/login") is None
    assert daily_crawler.normalize_crawl_url("https://en.wikipedia.org/w/index.php?title=Foo&action=edit") is None
    assert daily_crawler.normalize_crawl_url("mailto:test@example.com") is None
    assert daily_crawler.normalize_crawl_url("javascript:void(0)") is None
    assert daily_crawler.normalize_crawl_url("ftp://example.com/file") is None
    assert daily_crawler.normalize_crawl_url("https://user:pass@example.com/secret") is None


def test_extract_page_metadata_strips_noise_and_resolves_links():
    html = """
    <!doctype html>
    <html>
      <head>
        <title>FastAPI &amp; Async Guide</title>
        <meta name="description" content="Official guide to async endpoints." />
        <link rel="canonical" href="/tutorial/async/" />
        <script>var secretNoise = "DO_NOT_INDEX_JS";</script>
        <style>.hidden { display: none; }</style>
      </head>
      <body>
        <nav><a href="/login">Sign In</a><a href="/tutorial/intro/">Intro</a></nav>
        <main>
          <h1>FastAPI Async</h1>
          <p>Build high-performance APIs with Python asyncio and clean type hints.</p>
          <a href="/tutorial/concurrency/">Concurrency</a>
          <a href="https://docs.python.org/3/library/asyncio.html">Python Asyncio</a>
          <a href="/static/logo.png">Logo</a>
        </main>
        <footer>Footer copyright notice</footer>
      </body>
    </html>
    """
    meta = daily_crawler.extract_page_metadata(html, "https://fastapi.tiangolo.com/tutorial/async/")
    assert meta["title"] == "FastAPI & Async Guide"
    assert meta["snippet"] == "Official guide to async endpoints."
    assert meta["canonical_url"] == "https://fastapi.tiangolo.com/tutorial/async/"
    assert "DO_NOT_INDEX_JS" not in meta["body"]
    assert "display: none" not in meta["body"]
    assert "Footer copyright notice" not in meta["body"]
    assert "https://fastapi.tiangolo.com/tutorial/concurrency/" in meta["links"]
    assert "https://docs.python.org/3/library/asyncio.html" in meta["links"]
    assert "https://fastapi.tiangolo.com/login" not in meta["links"]
    assert "https://fastapi.tiangolo.com/static/logo.png" not in meta["links"]
    assert "FastAPI Async" in meta["headings"]

    # Cross-domain canonical link must be ignored to prevent doc_id hijacking
    spoof_html = '<html><head><title>Mirror</title><link rel="canonical" href="https://evil.example/hijack" /></head><body><main><p>Body text content here.</p></main></body></html>'
    spoof_meta = daily_crawler.extract_page_metadata(spoof_html, "https://docs.example.org/page")
    assert spoof_meta["canonical_url"] == "https://docs.example.org/page"


def test_domain_round_robin_queue_balances_domains_and_respects_delay():
    q = daily_crawler._DomainRoundRobinQueue(max_pages_per_domain=2)
    q.push_many([
        "https://alpha.example/1",
        "https://alpha.example/2",
        "https://beta.example/1",
    ])

    last_access = {}
    u1, w1 = q.pop_next(last_access, per_host_delay=5.0)
    assert u1 == "https://alpha.example/1"
    assert w1 == 0.0
    last_access["alpha.example"] = daily_crawler.time.monotonic()

    # Next pop should pick beta immediately rather than waiting on alpha
    u2, w2 = q.pop_next(last_access, per_host_delay=5.0)
    assert u2 == "https://beta.example/1"
    assert w2 == 0.0
    last_access["beta.example"] = daily_crawler.time.monotonic()

    # Only alpha remains and it is still cooling down
    u3, w3 = q.pop_next(last_access, per_host_delay=5.0)
    assert u3 is None
    assert w3 > 0.0


@pytest.mark.asyncio
async def test_fetch_html_safely_blocks_ssrf_non_html_and_oversize():
    # 1. Blocks private/loopback host before making HTTP request
    async with httpx.AsyncClient() as client:
        final_url, html, code, err = await daily_crawler.fetch_html_safely(
            client, "http://127.0.0.1:8000/secret", max_bytes=1024
        )
        assert final_url is None
        assert "Blocked unsafe URL" in (err or "")

    # 2. Blocks non-HTML content-type and oversize body
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/image":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8\xff")
        if request.url.path == "/huge":
            return httpx.Response(200, headers={"content-type": "text/html"}, content=b"a" * 5000)
        if request.url.path == "/huge-stream":
            class LargeStream(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b"x" * 2048
            return httpx.Response(200, headers={"content-type": "text/html"}, stream=LargeStream())
        if request.url.path == "/redirect-ssrf":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html><title>OK</title><body>Hello world</body></html>")

    transport = httpx.MockTransport(handler)
    with patch.object(daily_crawler, "validate_url_security", side_effect=lambda u, check_dns=True: (
        (False, "metadata blocked") if "169.254.169.254" in u else (True, "ok")
    )):
        async with httpx.AsyncClient(transport=transport) as client:
            _, _, _, err_img = await daily_crawler.fetch_html_safely(
                client, "https://example.org/image", max_bytes=1024
            )
            assert "Unsupported content-type" in (err_img or "")

            _, _, _, err_huge = await daily_crawler.fetch_html_safely(
                client, "https://example.org/huge", max_bytes=1024
            )
            assert "Response too large" in (err_huge or "")

            _, _, _, err_stream = await daily_crawler.fetch_html_safely(
                client, "https://example.org/huge-stream", max_bytes=1024
            )
            assert "exceeded max size" in (err_stream or "")

            _, _, _, err_redir = await daily_crawler.fetch_html_safely(
                client, "https://example.org/redirect-ssrf", max_bytes=1024
            )
            assert "Blocked unsafe URL" in (err_redir or "")

            final_url, html, code, err_ok = await daily_crawler.fetch_html_safely(
                client, "https://example.org/page", max_bytes=1024
            )
            assert err_ok is None
            assert code == 200
            assert final_url == "https://example.org/page"
            assert "<title>OK</title>" in (html or "")


@pytest.mark.asyncio
async def test_run_daily_crawl_cycle_indexes_persists_frontier_and_skips_recent(tmp_path):
    temp_fts = SQLiteFTSRepository(db_path=str(tmp_path / "daily_test.db"))
    page_1 = """
    <html>
      <head><title>Seed Page One</title></head>
      <body>
        <main><p>This is a genuine seed documentation page with plenty of searchable real content about search engines and indexing pipelines.</p>
        <a href="https://alpha.example.org/deep-article">Deep Article</a></main>
      </body>
    </html>
    """
    page_2 = """
    <html>
      <head><title>Deep Article Page</title></head>
      <body>
        <main><p>Detailed technical guide covering PageRank, BM25 relevance scoring, inverted indices, and distributed crawling systems.</p></main>
      </body>
    </html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/seed":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=page_1)
        if request.url.path == "/deep-article":
            return httpx.Response(200, headers={"content-type": "text/html"}, text=page_2)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    settings = get_settings()
    with (
        patch.object(daily_crawler, "get_sqlite_fts_repo", return_value=temp_fts),
        patch.object(daily_crawler, "get_configured_seeds", return_value=["https://alpha.example.org/seed"]),
        patch.object(daily_crawler, "_load_frontier_urls", return_value=[]),
        patch.object(daily_crawler, "validate_url_security", return_value=(True, "ok")),
        patch.object(daily_crawler.httpx, "AsyncClient", side_effect=client_factory),
        patch.object(settings, "DAILY_CRAWLER_RESPECT_ROBOTS", False),
        patch.object(settings, "DAILY_CRAWLER_PER_HOST_DELAY", 0.0),
    ):
        result_1 = await daily_crawler.run_daily_crawl_cycle(
            max_pages=2,
            archive_to_drive=False,
            force=True,
        )
        assert result_1["status"] == "completed"
        assert result_1["indexed_urls"] == 2
        assert temp_fts.count() == 2

        # Second call with force=False should skip because run #1 just completed
        result_2 = await daily_crawler.run_daily_crawl_cycle(
            max_pages=2,
            archive_to_drive=False,
            force=False,
        )
        assert result_2["status"] == "skipped_recent"


def test_recover_stale_daily_jobs():
    db = get_db_manager().get_session()
    try:
        stale = CrawlJob(
            job_type=daily_crawler.DAILY_JOB_TYPE,
            status="running",
            started_at=datetime.now(timezone.utc) - timedelta(hours=2),
        )
        db.add(stale)
        db.commit()
        db.refresh(stale)
        stale_id = stale.id
    finally:
        db.close()

    recovered = daily_crawler.recover_stale_daily_jobs(stale_minutes=30)
    assert recovered >= 1

    db = get_db_manager().get_session()
    try:
        refreshed = db.query(CrawlJob).filter(CrawlJob.id == stale_id).first()
        assert refreshed is not None
        assert refreshed.status == "failed"
        assert "restart" in (refreshed.error_message or "").lower()
    finally:
        db.close()


def test_daily_crawl_api_auth_validation_and_status():
    client = TestClient(app)

    status_resp = client.get("/api/v1/crawl/daily/status")
    assert status_resp.status_code == 200
    status_data = status_resp.json()
    for key in (
        "enabled",
        "is_running",
        "interval_hours",
        "target_pages",
        "total_indexed_documents",
        "frontier_queued_urls",
        "next_scheduled_at",
        "recent_runs",
    ):
        assert key in status_data

    # Missing/invalid token rejected
    assert client.post("/api/v1/crawl/daily/run").status_code == 401
    assert client.post(
        "/api/v1/crawl/daily/run",
        headers={"X-Operator-Token": "wrong-token"},
    ).status_code == 401

    token = get_settings().OPERATOR_API_KEY

    # Invalid seed URL scheme rejected
    bad_resp = client.post(
        "/api/v1/crawl/daily/run",
        headers={"X-Operator-Token": token},
        json={"seed_urls": ["ftp://example.com/bad"]},
    )
    assert bad_resp.status_code == 422

    # Accepted async background run
    async def fake_cycle(**kwargs):
        return {"status": "completed", "indexed_urls": 5}

    with patch("app.api.v1.crawl_router.run_daily_crawl_cycle", side_effect=fake_cycle):
        run_async = client.post(
            "/api/v1/crawl/daily/run",
            headers={"X-Operator-Token": token},
            json={"max_pages": 10, "wait": False},
        )
        assert run_async.status_code == 202
        assert run_async.json()["status"] == "accepted"

        run_sync = client.post(
            "/api/v1/crawl/daily/run",
            headers={"X-Operator-Token": token},
            json={"max_pages": 10, "wait": True},
        )
        assert run_sync.status_code == 200
        assert run_sync.json()["status"] == "completed"
