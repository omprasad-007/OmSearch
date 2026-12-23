"""
OM Search — Phase 6 Expanded Search-Quality Comparison Benchmark
Deterministically evaluates 4 retrieval strategies on an isolated 24-query,
22-document multi-domain corpus covering exact terms, plurals, typos,
synonyms/abbreviations, quoted phrases, boolean NOT, and morphological variants:
  1. baseline_keyword  (no synonyms, no URL/heading weights)
  2. improved_keyword  (Phase 6 query parser, synonyms, plurals, URL/heading signals)
  3. semantic_only     (om-hashed-ngram-384 cosine vector retrieval)
  4. hybrid_rrf        (Reciprocal Rank Fusion of improved keyword + semantic)
Reports strictly real measured IR metrics and latency percentiles.
"""
import hashlib
from dataclasses import dataclass
from typing import Dict, List

from app.evaluation.dataset import EvaluationDataset, QueryCase


@dataclass
class Phase6Doc:
    doc_id: str
    url: str
    domain: str
    title: str
    snippet: str
    content: str
    headings: List[str]
    document_type: str = "official_doc"
    language: str = "en"
    published_at: str = "2026-06-01T00:00:00+00:00"
    pagerank: float = 0.8


def _make_doc(url: str, domain: str, title: str, snippet: str, content: str, headings: List[str], doc_type: str = "official_doc", pr: float = 0.8) -> Phase6Doc:
    did = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    return Phase6Doc(
        doc_id=did,
        url=url,
        domain=domain,
        title=title,
        snippet=snippet,
        content=content,
        headings=headings,
        document_type=doc_type,
        pagerank=pr,
    )


def get_phase6_corpus() -> List[Phase6Doc]:
    return [
        _make_doc("https://docs.python.org/3/library/asyncio.html", "docs.python.org", "asyncio — Asynchronous I/O", "Write concurrent code using async/await syntax in Python.", "Python asyncio provides event loops, coroutines, tasks, and asynchronous networking primitives for concurrent I/O applications.", ["Coroutines and Tasks", "Event Loop"], pr=0.95),
        _make_doc("https://docs.python.org/3/tutorial/introduction.html", "docs.python.org", "An Informal Introduction to Python", "Getting started with Python programming language basics.", "Python is an interpreted high-level programming language supporting lists, strings, functions, and clean readable syntax.", ["Using Python as a Calculator", "First Steps"], pr=0.92),
        _make_doc("https://fastapi.tiangolo.com/tutorial/first-steps/", "fastapi.tiangolo.com", "FastAPI First Steps", "Build fast REST APIs with Python type hints.", "FastAPI is a modern Python web framework for building high-performance APIs with automatic OpenAPI documentation and async support.", ["FastAPI Web Framework", "OpenAPI Docs"], pr=0.93),
        _make_doc("https://fastapi.tiangolo.com/deployment/concepts/", "fastapi.tiangolo.com", "FastAPI Deployment Guide", "Deploy FastAPI applications in production containers.", "Learn deployment concepts including HTTPS TLS termination, Uvicorn workers, memory limits, and container restarts.", ["Production Deployment", "Workers"], pr=0.84),
        _make_doc("https://www.postgresql.org/docs/current/mvcc.html", "postgresql.org", "PostgreSQL Concurrency Control (MVCC)", "Multi-version concurrency control in PostgreSQL databases.", "PostgreSQL uses MVCC to give transactions isolated snapshots without blocking readers, supporting ACID relational workloads.", ["MVCC Overview", "Transaction Isolation"], pr=0.94),
        _make_doc("https://www.postgresql.org/docs/current/textsearch.html", "postgresql.org", "PostgreSQL Full Text Search", "tsvector and tsquery indexing in PostgreSQL.", "PostgreSQL provides built-in full-text search using tsvector columns, GIN indexes, stemming dictionaries, and relevance ranking.", ["Text Search", "GIN Indexes"], pr=0.88),
        _make_doc("https://www.sqlite.org/fts5.html", "sqlite.org", "SQLite FTS5 Extension", "Full-text search virtual tables with BM25 ranking.", "SQLite FTS5 implements inverted indexes, phrase queries, snippet highlighting, porter stemming, and built-in BM25 scoring.", ["FTS5 Virtual Table", "BM25 Scoring"], pr=0.91),
        _make_doc("https://www.sqlite.org/about.html", "sqlite.org", "About SQLite", "Self-contained serverless embedded SQL database engine.", "SQLite is a lightweight serverless embedded database stored in a single cross-platform file with ACID transactions.", ["Serverless Database"], pr=0.90),
        _make_doc("https://opensearch.org/docs/latest/tuning-your-cluster/", "opensearch.org", "OpenSearch Cluster Tuning", "Configure shards, replicas, refresh intervals, and JVM heap.", "Sizing OpenSearch primary shards and replicas affects indexing throughput, bulk requests, query latency, and recovery speed.", ["Shard Sizing", "Bulk Indexing"], pr=0.90),
        _make_doc("https://opensearch.org/docs/latest/search-plugins/knn/", "opensearch.org", "OpenSearch k-NN Vector Search", "Approximate nearest neighbor vector similarity with HNSW.", "Store dense embedding vectors in knn_vector fields and combine semantic similarity with BM25 lexical search using RRF fusion.", ["HNSW Method", "Hybrid Search"], pr=0.87),
        _make_doc("https://developer.mozilla.org/en-US/docs/Web/HTTP/Status", "developer.mozilla.org", "HTTP Response Status Codes", "Reference for 2xx, 3xx, 4xx, and 5xx HTTP statuses.", "HTTP status codes indicate whether a request succeeded, redirected, hit rate limiting 429, or returned 404/410 gone.", ["Client Errors", "Redirection"], pr=0.95),
        _make_doc("https://developer.mozilla.org/en-US/docs/Web/JavaScript/Guide", "developer.mozilla.org", "JavaScript Guide — MDN", "Comprehensive guide to JavaScript programming.", "Learn JavaScript closures, promises, async await, modules, and browser DOM APIs for interactive web applications.", ["Async JavaScript", "Modules"], pr=0.94),
        _make_doc("https://react.dev/learn", "react.dev", "React Quick Start", "Build interactive user interfaces with components.", "React lets developers compose reusable UI components using JSX, props, state hooks, and declarative rendering.", ["Components and Props", "State Hooks"], pr=0.94),
        _make_doc("https://kubernetes.io/docs/concepts/overview/", "kubernetes.io", "Kubernetes Overview", "Container orchestration and horizontal scaling.", "Kubernetes automates containerized application deployment, rolling updates, health checks, and horizontal pod autoscaling.", ["Container Orchestration"], pr=0.92),
        _make_doc("https://docs.docker.com/get-started/", "docs.docker.com", "Docker Get Started", "Package applications into portable containers.", "Docker builds isolated container images using Dockerfiles for reproducible local development and cloud deployment.", ["Container Images"], pr=0.91),
        _make_doc("https://doc.rust-lang.org/book/", "doc.rust-lang.org", "The Rust Programming Language", "Systems programming with memory safety and concurrency.", "Rust guarantees memory safety without a garbage collector using ownership, borrowing, lifetimes, and fearless concurrency.", ["Ownership", "Concurrency"], pr=0.93),
        _make_doc("https://go.dev/doc/effective_go", "go.dev", "Effective Go", "Idiomatic Go programming patterns and goroutines.", "Go emphasizes simplicity, fast compilation, interfaces, goroutines, and channels for reliable networked servers.", ["Goroutines", "Channels"], pr=0.92),
        _make_doc("https://en.wikipedia.org/wiki/PageRank", "en.wikipedia.org", "PageRank — Wikipedia", "Link analysis algorithm measuring web page authority.", "PageRank estimates the importance of web pages from incoming hyperlinks and damping factor iteration across a link graph.", ["Algorithm", "Damping Factor"], doc_type="encyclopedia", pr=0.96),
        _make_doc("https://en.wikipedia.org/wiki/Okapi_BM25", "en.wikipedia.org", "Okapi BM25 — Wikipedia", "Probabilistic ranking function for information retrieval.", "Okapi BM25 ranks documents by term frequency saturation, inverse document frequency, and document length normalization.", ["Ranking Function", "Term Frequency"], doc_type="encyclopedia", pr=0.96),
        _make_doc("https://en.wikipedia.org/wiki/Web_crawler", "en.wikipedia.org", "Web Crawler — Wikipedia", "Automated bot systematically browsing and indexing URLs.", "Web crawlers use URL frontiers, canonical normalization, robots.txt politeness policies, and deduplication to index pages.", ["Crawler Architecture", "Politeness"], doc_type="encyclopedia", pr=0.95),
        _make_doc("https://en.wikipedia.org/wiki/Reciprocal_rank_fusion", "en.wikipedia.org", "Reciprocal Rank Fusion — Wikipedia", "Simple rank aggregation method for hybrid search.", "Reciprocal Rank Fusion combines multiple ranked lists using 1 / (k + rank) to merge lexical and semantic retrieval results.", ["Rank Aggregation"], doc_type="encyclopedia", pr=0.89),
        _make_doc("https://oauth.net/2/", "oauth.net", "OAuth 2.0 Authorization Framework", "Delegated access authentication tokens and refresh flows.", "OAuth 2.0 enables applications to obtain scoped access tokens and refresh tokens securely without sharing user passwords.", ["Authorization Flow", "Refresh Tokens"], pr=0.90),
    ]


def get_phase6_eval_dataset(corpus: List[Phase6Doc]) -> EvaluationDataset:
    by_url = {d.url: d.doc_id for d in corpus}
    cases = [
        QueryCase("p6_01_exact", "python asyncio coroutines", "technical", {by_url["https://docs.python.org/3/library/asyncio.html"]: 3, by_url["https://docs.python.org/3/tutorial/introduction.html"]: 1}),
        QueryCase("p6_02_syn_postgres", "postgres mvcc transactions", "technical", {by_url["https://www.postgresql.org/docs/current/mvcc.html"]: 3}),
        QueryCase("p6_03_syn_py", "py web framework api", "technical", {by_url["https://fastapi.tiangolo.com/tutorial/first-steps/"]: 3, by_url["https://docs.python.org/3/tutorial/introduction.html"]: 1}),
        QueryCase("p6_04_syn_auth", "oauth auth tokens", "technical", {by_url["https://oauth.net/2/"]: 3}),
        QueryCase("p6_05_syn_db", "serverless embedded db", "technical", {by_url["https://www.sqlite.org/about.html"]: 3, by_url["https://www.sqlite.org/fts5.html"]: 1}),
        QueryCase("p6_06_typo_pg", "postgrsql concurrency", "technical", {by_url["https://www.postgresql.org/docs/current/mvcc.html"]: 3}),
        QueryCase("p6_07_typo_k8s", "kubernets autoscaling", "technical", {by_url["https://kubernetes.io/docs/concepts/overview/"]: 3}),
        QueryCase("p6_08_plural", "web crawlers frontiers", "informational", {by_url["https://en.wikipedia.org/wiki/Web_crawler"]: 3}),
        QueryCase("p6_09_morph_crawling", "crawling politeness robots", "informational", {by_url["https://en.wikipedia.org/wiki/Web_crawler"]: 3}),
        QueryCase("p6_10_phrase", '"Okapi BM25" ranking', "informational", {by_url["https://en.wikipedia.org/wiki/Okapi_BM25"]: 3, by_url["https://www.sqlite.org/fts5.html"]: 2}),
        QueryCase("p6_11_stopwords", "what is pagerank algorithm", "informational", {by_url["https://en.wikipedia.org/wiki/PageRank"]: 3}),
        QueryCase("p6_12_not_op", "postgresql NOT mvcc", "technical", {by_url["https://www.postgresql.org/docs/current/textsearch.html"]: 3, by_url["https://www.postgresql.org/docs/current/mvcc.html"]: 0}),
        QueryCase("p6_13_hybrid_rrf", "reciprocal rank fusion hybrid", "technical", {by_url["https://en.wikipedia.org/wiki/Reciprocal_rank_fusion"]: 3, by_url["https://opensearch.org/docs/latest/search-plugins/knn/"]: 2}),
        QueryCase("p6_14_knn", "opensearch vector embeddings hnsw", "technical", {by_url["https://opensearch.org/docs/latest/search-plugins/knn/"]: 3, by_url["https://opensearch.org/docs/latest/tuning-your-cluster/"]: 1}),
        QueryCase("p6_15_shards", "opensearch shards replicas bulk", "technical", {by_url["https://opensearch.org/docs/latest/tuning-your-cluster/"]: 3}),
        QueryCase("p6_16_http_429", "http status 429 rate limiting", "technical", {by_url["https://developer.mozilla.org/en-US/docs/Web/HTTP/Status"]: 3}),
        QueryCase("p6_17_rust", "rust ownership memory safety", "technical", {by_url["https://doc.rust-lang.org/book/"]: 3}),
        QueryCase("p6_18_go_word_boundary", "go goroutines channels", "technical", {by_url["https://go.dev/doc/effective_go"]: 3}),
        QueryCase("p6_19_react", "react components state hooks", "technical", {by_url["https://react.dev/learn"]: 3}),
        QueryCase("p6_20_docker", "docker container images", "technical", {by_url["https://docs.docker.com/get-started/"]: 3, by_url["https://kubernetes.io/docs/concepts/overview/"]: 1}),
        QueryCase("p6_21_js", "javascript promises async modules", "technical", {by_url["https://developer.mozilla.org/en-US/docs/Web/JavaScript/Guide"]: 3}),
        QueryCase("p6_22_fts5", "sqlite fts5 bm25 snippet", "technical", {by_url["https://www.sqlite.org/fts5.html"]: 3, by_url["https://www.sqlite.org/about.html"]: 1}),
        QueryCase("p6_23_deploy", "fastapi production uvicorn workers", "technical", {by_url["https://fastapi.tiangolo.com/deployment/concepts/"]: 3, by_url["https://fastapi.tiangolo.com/tutorial/first-steps/"]: 1}),
        QueryCase("p6_24_url_heading", "textsearch gin indexes", "technical", {by_url["https://www.postgresql.org/docs/current/textsearch.html"]: 3}),
    ]
    return EvaluationDataset(
        version="6.0.0",
        description="OM Search Phase 6 Multi-Signal Comparison Benchmark (24 queries, 22 documents)",
        cases=cases,
    )
