# OM Search — Phase 5: Massive-Scale Indexing Infrastructure

> **Scope & Honesty Note:** Phase 5 builds a modular, persistent, recoverable, and measurable indexing foundation designed to scale cleanly from **100,000 pages → 1 million → larger distributed clusters**. Live OpenSearch (port `9200`) and PostgreSQL (port `5432`) were **not running** during local verification in this environment; OpenSearch integration paths were verified with mocked `_bulk` / alias / `_reindex` tests, and throughput/disk/memory benchmarks below were measured on **isolated SQLite FTS5** temp databases.

---

## 1. Architecture Diagram

```mermaid
flowchart TD
    A["Live Web Crawler + Daily Cron"] --> C["Unified Ingestion Coordinator (Phase 4)"]
    B["Common Crawl Archive Importer"] --> C
    C --> D["DocumentIdentityService (canonical URL, SHA-256, version & tombstone policy)"]
    D --> E["BatchManager (doc-count + byte cap, adaptive sizing)"]
    E --> F["IndexingCoordinator (bounded workers, semaphore, backpressure, pause/resume)"]
    F --> G["OpenSearchClientManager (_bulk API, per-item errors, backoff + jitter)"]
    G --> H["IndexPartitionManager (versioned indexes, atomic alias switch, rollover)"]
    H --> I["OpenSearch Cluster (Active Search Index & Ranking)"]
    F --> J["PostgreSQL / SQLite Metadata (indexing_jobs, indexing_batches, index_partitions, document_registry)"]
    C --> K["Google Drive 5 TB (Compressed .jsonl.gz Archives & Manifests)"]
    I --> L["Render FastAPI Search API"]
    L --> M["Firebase Hosting React Frontend"]
```

### Strict Storage Separation
- **Google Drive**: long-term compressed page-data archive, manifests, recovery artifacts. **Never** queried or downloaded during ordinary search requests.
- **PostgreSQL** *(SQLite fallback locally)*: durable job/batch state, checkpoints, document registry, tombstones, partition metadata. Avoid storing massive full page bodies permanently in Postgres when archived in Drive.
- **OpenSearch**: active inverted search index, Phase 3 BM25/authority/freshness ranking, query serving. Must run on a persistent host or managed service—**not** on Render's ephemeral disk.

---

## 2. Phase 5 Components (`backend/app/indexing/`)

| Component | File | Responsibility |
| --- | --- | --- |
| `OpenSearchClientManager` | `backend/app/indexing/client_manager.py` | Pooled OpenSearch client, real `_bulk` NDJSON execution, per-item error classification (`retriable` / `permanent` / `conflict`), exponential backoff with jitter, bulk tombstone deletion, honest cluster/shard/JVM heap inspection |
| `BatchManager` | `backend/app/indexing/batch_manager.py` | Bounded doc-count + byte-size batching, adaptive batch size shrink/recovery, durable `IndexingBatch` persistence with compact failure details |
| `IndexPartitionManager` | `backend/app/indexing/partition_manager.py` | Versioned index names (`om_documents_v2`, …), mapping validation, atomic zero-downtime alias switching (`_aliases`), rollover threshold checks, controlled `_reindex`, guarded deletion (`confirm=True` + active-alias refusal) |
| `IndexRecoveryManager` | `backend/app/indexing/recovery_manager.py` | Stale `processing` batch & interrupted job recovery, batch retry, `DocumentRegistry` ↔ index reconciliation, `pending_delete` tombstone propagation, Drive-uploaded-but-unindexed detection |
| `IndexMetricsService` | `backend/app/indexing/metrics.py` | Rolling measured docs/sec, bulk latency avg/p50/p95/p99, retry/failure counts, DB backlog, document length distribution, optional `psutil` CPU/RAM (reports `available: false` when absent) |
| `IndexingCoordinator` | `backend/app/indexing/coordinator.py` | Bounded worker pool + in-flight semaphore, backpressure scaling, idempotent duplicate job rejection, pause/resume without losing DB state, graceful shutdown |
| `benchmark` | `backend/app/indexing/benchmark.py` | Isolated, reproducible batch-size × worker-count benchmark runner (streams doc generation to keep RAM bounded; refuses running under 2 GB free disk) |

> **Why no Kafka/RabbitMQ/Redis?** Existing PostgreSQL/SQLite durable tables (`ingestion_tasks`, `indexing_jobs`, `indexing_batches`) already provide leased, idempotent, recoverable at-least-once processing for the 100K–1M page target without adding unnecessary broker operations overhead.

---

## 3. Document Identity, Deduplication & Tombstone Policy

| Scenario | Policy |
| --- | --- |
| **Same URL (different tracking params / scheme case)** | `normalize_url()` produces one canonical URL → deterministic SHA-256 `doc_id` |
| **Different URLs, identical content** | `content_hash` tracked in `document_registry` & `historical_captures`; near-duplicates suppressed at search time after stripping synthetic metadata headers |
| **Same URL, changed content** | Monotonic `version_sequence` increments; new `HistoricalCapture` recorded |
| **Old archive capture vs newer live page** | Denied updating searchable index (`archive_capture_only`); preserved in capture history |
| **Live crawl vs older archive capture** | Live crawl supersedes archive representation |
| **Redirects / `<link rel="canonical">`** | Alternate URL stored in `document_aliases`; cross-domain canonical hijacking rejected in daily crawler |
| **Deleted / HTTP 410 Gone pages** | `DocumentIdentityService.mark_deleted()` sets `is_deleted=1`, `deleted_at`, `deletion_reason`, `reconciliation_status='pending_delete'`; reconciliation propagates `_bulk` delete while preserving historical provenance |
| **At-least-once semantics** | All indexing uses idempotent `_id = doc_id`; we do not claim exactly-once processing across external failures |

---

## 4. Partitioning, Shards & Lifecycle Trade-offs

- **Default strategy**: `versioned_alias` (`om_documents` → `om_documents_v1`, `om_documents_v2`, …) with `number_of_shards=1`, `number_of_replicas=0` for dev/single-node clusters.
- **Rollover threshold**: `INDEXING_PARTITION_MAX_DOCS=1000000` or `OPENSEARCH_STORAGE_BUDGET_BYTES=21474836480` (20 GB). Never create one index per small ingestion batch.
- **Trade-offs**:
  - *Too many small shards*: wastes JVM heap, file descriptors, and slows scatter-gather queries.
  - *Too few huge shards*: slows recovery, rebalancing, and segment merges (aim for ~10–50 GB per shard in multi-node production).
  - *Replicas*: `0` saves 50% disk/writes in dev; set `>= 1` in production for failover and read throughput at the cost of extra storage and write amplification.

---

## 5. Measured Benchmarks (Real Numbers Only)

Environment measured locally: **14 CPU cores**, **154.19 GB free / 217.97 GB total disk**, **isolated SQLite FTS5** (`backend/app/indexing/benchmark.py`; OpenSearch not reachable locally).

### 10,000 Documents (`docs/experiments/phase5_indexing_benchmark_10k.json`)

| Batch Size | Workers | Docs/sec | Duration | p50 Bulk | p95 Bulk | Disk | Bytes/doc | Peak Python RAM | Query Avg |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 1 | 9,571.5 | 1.04 s | 6.4 ms | 26.9 ms | 17.31 MB | 1,731 | 0.27 MB | 5.70 ms |
| 100 | 2 | 6,886.4 | 1.45 s | 14.0 ms | 93.7 ms | 23.01 MB | 2,301 | 0.53 MB | 5.00 ms |
| 250 | 1 | 10,998.5 | 0.91 s | 14.7 ms | 47.8 ms | 16.02 MB | 1,602 | 0.58 MB | 3.50 ms |
| 250 | 2 | 7,528.2 | 1.33 s | 34.8 ms | 208.0 ms | 23.61 MB | 2,361 | 1.20 MB | 7.96 ms |
| **500** | **1** | **11,825.8** | **0.85 s** | **27.9 ms** | **68.0 ms** | **17.97 MB** | **1,797** | **1.14 MB** | **2.40 ms** |
| 500 | 2 | 9,973.8 | 1.00 s | 95.5 ms | 178.1 ms | 33.11 MB | 3,311 | 2.40 MB | 3.85 ms |

### 100,000 Documents (`docs/experiments/phase5_indexing_benchmark_100k.json`)

| Batch Size | Workers | Docs/sec | Duration | p50 Bulk | p95 Bulk | Disk | Bytes/doc | Peak Python RAM | Query Avg |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 500 | 1 | 5,944.2 | 16.82 s | 53.2 ms | 216.0 ms | 134.58 MB | 1,346 | 1.25 MB | 81.88 ms |
| **1,000** | **1** | **7,276.2** | **13.74 s** | **109.1 ms** | **253.2 ms** | **135.76 MB** | **1,358** | **2.45 MB** | **84.52 ms** |

**Key measured takeaways:**
1. On SQLite, `workers=2` is **slower** and consumes more WAL disk than `workers=1` due to single-writer contention. Reserve parallel indexing workers for a live OpenSearch cluster.
2. Average query latency increased from **2.40 ms** (10K docs) to **84.52 ms** (100K docs) on SQLite FTS5—confirming why **100K → 1M+ pages should be served from a dedicated persistent OpenSearch instance**, not SQLite.
3. **1M-doc benchmark** was not executed locally yet so as not to stress the machine while the live daemon is running; run it on demand via `python scripts/benchmark_indexing.py --docs 1000000 --batch-sizes 500,1000 --workers 1`.

---

## 6. Resource Planning & Minimum Recommended Deployment

*(Estimated planning targets; re-verify once benchmarked on a live OpenSearch cluster.)*

| Scale | OpenSearch Hosting | Primary / Replica | OpenSearch RAM / Heap | Disk | PostgreSQL |
| --- | --- | --- | --- | --- | --- |
| Dev / ≤ 50K docs | Local Docker (`infrastructure/docker-compose.yml`) | 1 / 0 | 2 GB RAM (512 MB–1 GB heap) | 5 GB SSD | SQLite or 1 GB Postgres |
| 100K–250K docs | Managed/VM OpenSearch (persistent disk) | 1–2 / 0–1 | 4 GB RAM (2 GB heap) | 20–40 GB SSD | Small managed Postgres (20 GB) |
| 1M docs | Dedicated/Managed OpenSearch | 2–3 / 1 | 8–16 GB RAM (4–8 GB heap) | 100–200 GB SSD | Managed Postgres (50 GB+) |

Never run OpenSearch inside a Render Free Tier 512 MB web service, and never rely on Render's ephemeral disk for permanent index data.

---

## 7. Actual Repository Commands

```powershell
# 1. Start local OpenSearch + PostgreSQL + Backend stack
docker compose -f infrastructure/docker-compose.yml up -d

# 2. Apply non-destructive database migrations (SQLite or Postgres)
.\.venv\Scripts\python.exe scripts/migrate_db.py

# 3. Inspect OpenSearch cluster health & mapping v2
.\.venv\Scripts\python.exe scripts/manage_index.py health
.\.venv\Scripts\python.exe scripts/manage_index.py mapping

# 4. Create versioned index & attach alias
.\.venv\Scripts\python.exe scripts/manage_index.py create --index om_documents_v2 --alias om_documents --shards 1 --replicas 0

# 5. Controlled zero-downtime reindex + atomic alias switch
.\.venv\Scripts\python.exe scripts/manage_index.py reindex --index om_documents_v1 --target-index om_documents_v2 --confirm

# 6. Run reproducible indexing benchmarks (10K / 100K / 1M)
.\.venv\Scripts\python.exe scripts/benchmark_indexing.py --docs 10000 --batch-sizes 100,250,500 --workers 1,2
.\.venv\Scripts\python.exe scripts/benchmark_indexing.py --docs 100000 --batch-sizes 500,1000 --workers 1

# 7. Run search latency regression benchmark
.\.venv\Scripts\python.exe scripts/benchmark_search_latency.py

# 8. Pause / resume / recover / reconcile via protected API
curl -H "X-Operator-Token: <TOKEN>" https://omsearch.onrender.com/api/v1/indexing/overview
curl -X POST -H "X-Operator-Token: <TOKEN>" https://omsearch.onrender.com/api/v1/indexing/pause
curl -X POST -H "X-Operator-Token: <TOKEN>" https://omsearch.onrender.com/api/v1/indexing/resume
curl -X POST -H "X-Operator-Token: <TOKEN>" https://omsearch.onrender.com/api/v1/indexing/recover
curl -X POST -H "X-Operator-Token: <TOKEN>" https://omsearch.onrender.com/api/v1/indexing/reconcile

# 9. Run Phase 5 + regression tests
.\.venv\Scripts\python.exe -m pytest backend/tests/test_phase5_indexing.py backend/tests/test_phase5_indexing_api.py -v
```

### Snapshot & Recovery (OpenSearch)
Use official OpenSearch Snapshot/Restore (`/_snapshot/<repo>`) targeting object storage (S3/GCS/Azure) or a dedicated NFS snapshot volume—never treat raw copies of `/usr/share/opensearch/data` from a running node as valid backups.
1. Register a repository with `PUT /_snapshot/om_backups`.
2. Take an incremental snapshot with `PUT /_snapshot/om_backups/snap_YYYYMMDD?wait_for_completion=true`.
3. Restore to a new versioned index and switch the `om_documents` alias atomically via `scripts/manage_index.py switch-alias`.

---

## 8. Troubleshooting
- **`OpenSearch: UNAVAILABLE` in dashboard**: Verify `OPENSEARCH_HOST`, `OPENSEARCH_PORT`, `OPENSEARCH_USE_SSL`, and network firewall access; offline mode transparently falls back to SQLite FTS5.
- **Partial bulk errors (`PARTIAL_FAILED`)**: Inspect `GET /api/v1/indexing/batches?status=partial_failed`. Retriable 429/5xx items retry automatically with jitter; permanent `mapper_parsing_exception` rows are recorded as `permanent_count` without infinite retry loops.
- **Stale `processing` batches after restart**: Call `POST /api/v1/indexing/recover` to reset stuck leases cleanly to `pending`.
- **Database bloat (`om_search_local.db` > 250 MB)**: Check `historical_captures`, `urls`, and duplicate root vs `backend/` SQLite files; in production use PostgreSQL and store full historical bodies only in Google Drive.
