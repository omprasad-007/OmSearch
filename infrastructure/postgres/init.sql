-- OM Search PostgreSQL Initialization Schema (Phase 2 Frontier)

CREATE TABLE IF NOT EXISTS urls (
    id SERIAL PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    normalized_url TEXT,
    canonical_url TEXT,
    domain VARCHAR(255) NOT NULL,
    scheme VARCHAR(10) DEFAULT 'https',
    discovery_source TEXT,
    depth INTEGER DEFAULT 0,
    status VARCHAR(50) DEFAULT 'DISCOVERED',
    priority INTEGER DEFAULT 0,
    attempt_count INTEGER DEFAULT 0,
    next_fetch_at TIMESTAMPTZ,
    last_fetched_at TIMESTAMPTZ,
    indexed_at TIMESTAMPTZ,
    http_status INTEGER,
    content_hash VARCHAR(64),
    last_error TEXT,
    worker_id VARCHAR(64),
    lease_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_urls_normalized ON urls (normalized_url);
CREATE INDEX IF NOT EXISTS idx_urls_canonical ON urls (canonical_url);
CREATE INDEX IF NOT EXISTS idx_urls_domain ON urls (domain);
CREATE INDEX IF NOT EXISTS idx_urls_status ON urls (status);
CREATE INDEX IF NOT EXISTS idx_urls_depth ON urls (depth);
CREATE INDEX IF NOT EXISTS idx_urls_priority ON urls (priority);
CREATE INDEX IF NOT EXISTS idx_urls_next_fetch ON urls (next_fetch_at);
CREATE INDEX IF NOT EXISTS idx_urls_lease ON urls (lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_urls_content_hash ON urls (content_hash);

CREATE TABLE IF NOT EXISTS crawl_jobs (
    id SERIAL PRIMARY KEY,
    job_type VARCHAR(50) NOT NULL,
    status VARCHAR(50) DEFAULT 'pending',
    config TEXT,
    total_urls INTEGER DEFAULT 0,
    processed_urls INTEGER DEFAULT 0,
    indexed_urls INTEGER DEFAULT 0,
    failed_urls INTEGER DEFAULT 0,
    started_at TIMESTAMPTZ DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_crawl_jobs_status ON crawl_jobs (status);

CREATE TABLE IF NOT EXISTS document_lifecycle (
    id SERIAL PRIMARY KEY,
    url_id INTEGER REFERENCES urls(id) ON DELETE CASCADE,
    canonical_url TEXT NOT NULL,
    action VARCHAR(50) NOT NULL,
    status VARCHAR(50) NOT NULL,
    details TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_lifecycle_url_id ON document_lifecycle (url_id);

-- Phase 4/5 Document Registry, Tombstones, Batches & Partitions

CREATE TABLE IF NOT EXISTS document_registry (
    id SERIAL PRIMARY KEY,
    doc_id VARCHAR(64) UNIQUE NOT NULL,
    canonical_url TEXT NOT NULL,
    primary_url TEXT NOT NULL,
    domain VARCHAR(255) NOT NULL,
    current_content_hash VARCHAR(64),
    active_source_type VARCHAR(50) NOT NULL DEFAULT 'live_crawler',
    active_capture_id VARCHAR(64),
    source_captured_at TIMESTAMPTZ,
    live_fetched_at TIMESTAMPTZ,
    indexed_at TIMESTAMPTZ,
    version_sequence INTEGER DEFAULT 1,
    quality_score DOUBLE PRECISION DEFAULT 1.0,
    is_deleted INTEGER DEFAULT 0,
    deleted_at TIMESTAMPTZ,
    deletion_reason TEXT,
    reconciliation_status VARCHAR(50) DEFAULT 'synced',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_doc_registry_canonical ON document_registry (canonical_url);
CREATE INDEX IF NOT EXISTS idx_doc_registry_domain ON document_registry (domain);
CREATE INDEX IF NOT EXISTS idx_doc_registry_status ON document_registry (reconciliation_status);
CREATE INDEX IF NOT EXISTS idx_doc_registry_deleted ON document_registry (is_deleted);

CREATE TABLE IF NOT EXISTS indexing_jobs (
    id SERIAL PRIMARY KEY,
    job_id VARCHAR(64) UNIQUE NOT NULL,
    idempotency_key VARCHAR(128) UNIQUE,
    source_type VARCHAR(50) NOT NULL,
    index_name VARCHAR(128) NOT NULL,
    index_version VARCHAR(32) DEFAULT 'v2',
    status VARCHAR(32) DEFAULT 'pending',
    total_documents INTEGER DEFAULT 0,
    success_count INTEGER DEFAULT 0,
    failed_count INTEGER DEFAULT 0,
    retriable_failed_count INTEGER DEFAULT 0,
    permanent_failed_count INTEGER DEFAULT 0,
    conflict_count INTEGER DEFAULT 0,
    batch_count INTEGER DEFAULT 0,
    completed_batches INTEGER DEFAULT 0,
    retry_count INTEGER DEFAULT 0,
    last_checkpoint VARCHAR(255),
    config_json TEXT,
    error_details_json TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_indexing_jobs_status ON indexing_jobs (status);
CREATE INDEX IF NOT EXISTS idx_indexing_jobs_source ON indexing_jobs (source_type);

CREATE TABLE IF NOT EXISTS indexing_batches (
    id SERIAL PRIMARY KEY,
    batch_id VARCHAR(64) UNIQUE NOT NULL,
    job_id VARCHAR(64) REFERENCES indexing_jobs(job_id) ON DELETE CASCADE,
    source_type VARCHAR(50) NOT NULL,
    index_name VARCHAR(128) NOT NULL,
    index_version VARCHAR(32) DEFAULT 'v2',
    document_count INTEGER DEFAULT 0,
    payload_bytes INTEGER DEFAULT 0,
    success_count INTEGER DEFAULT 0,
    failed_count INTEGER DEFAULT 0,
    retriable_count INTEGER DEFAULT 0,
    permanent_count INTEGER DEFAULT 0,
    conflict_count INTEGER DEFAULT 0,
    status VARCHAR(32) DEFAULT 'pending',
    retry_count INTEGER DEFAULT 0,
    max_retries INTEGER DEFAULT 4,
    next_retry_at TIMESTAMPTZ,
    checkpoint_ref VARCHAR(255),
    drive_archive_batch_id VARCHAR(64),
    duration_ms DOUBLE PRECISION,
    error_summary TEXT,
    failed_docs_json TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_indexing_batches_job ON indexing_batches (job_id);
CREATE INDEX IF NOT EXISTS idx_indexing_batches_status ON indexing_batches (status);
CREATE INDEX IF NOT EXISTS idx_indexing_batches_retry ON indexing_batches (next_retry_at);

CREATE TABLE IF NOT EXISTS index_partitions (
    id SERIAL PRIMARY KEY,
    partition_id VARCHAR(64) UNIQUE NOT NULL,
    index_name VARCHAR(128) UNIQUE NOT NULL,
    alias_name VARCHAR(128) NOT NULL,
    index_version VARCHAR(32) DEFAULT 'v2',
    partition_strategy VARCHAR(50) DEFAULT 'versioned_alias',
    shard_count INTEGER DEFAULT 1,
    replica_count INTEGER DEFAULT 0,
    doc_count INTEGER DEFAULT 0,
    store_bytes BIGINT DEFAULT 0,
    is_write_index INTEGER DEFAULT 0,
    is_active_read INTEGER DEFAULT 0,
    status VARCHAR(32) DEFAULT 'active',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    rolled_over_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_partitions_alias ON index_partitions (alias_name);
CREATE INDEX IF NOT EXISTS idx_partitions_status ON index_partitions (status);

-- Phase 6 Semantic Embeddings & Privacy-Minimal Search Analytics

CREATE TABLE IF NOT EXISTS document_embeddings (
    id SERIAL PRIMARY KEY,
    doc_id VARCHAR(64) UNIQUE NOT NULL,
    model_name VARCHAR(128) NOT NULL,
    model_version VARCHAR(32) NOT NULL DEFAULT 'v1',
    dimensions INTEGER NOT NULL DEFAULT 384,
    vector_json TEXT NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_doc_embeddings_model ON document_embeddings (model_name, model_version);

CREATE TABLE IF NOT EXISTS search_query_logs (
    id SERIAL PRIMARY KEY,
    query_normalized VARCHAR(255) NOT NULL,
    mode VARCHAR(32) NOT NULL DEFAULT 'hybrid',
    result_count INTEGER NOT NULL DEFAULT 0,
    took_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    is_zero_result INTEGER NOT NULL DEFAULT 0,
    had_error INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_query_logs_q ON search_query_logs (query_normalized);
CREATE INDEX IF NOT EXISTS idx_query_logs_zero ON search_query_logs (is_zero_result);
CREATE INDEX IF NOT EXISTS idx_query_logs_created ON search_query_logs (created_at);
