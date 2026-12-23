# OM Search — Phase 6: Advanced Search Intelligence

> **Honesty & Scope Note:** No heavy neural packages (`torch`, `fastembed`, `sentence-transformers`, `numpy`) were installed in this environment. Phase 6 ships a zero-download, sub-millisecond vector baseline (**`om-hashed-ngram-384`**, char 3–5 n-grams + stemmed words, L2-normalized) **plus** an optional `FastEmbedProvider` (`BAAI/bge-small-en-v1.5` ONNX) and OpenSearch `knn_vector` helpers. The built-in baseline improves morphological, typo, and partial-overlap recall, **not** deep transformer paraphrasing.

---

## 1. Architecture Flow

```mermaid
flowchart LR
    U["User Query (Firebase UI)"] --> RL["Rate Limiter (hashed client key)"]
    RL --> QP["QueryProcessor (operators, AND/OR/NOT, phrases, plurals, spelling, lang)"]
    QP --> KW["Keyword Retrieval (OpenSearch / SQLite FTS5 BM25)"]
    QP --> SEM["Semantic Retrieval (VectorStore / optional OpenSearch k-NN)"]
    KW --> RRF["Reciprocal Rank Fusion (k=60, kw=0.65, sem=0.35)"]
    SEM --> RRF
    RRF --> FLT["Unified Filters (domain, type, date, phrase, NOT, safe_search)"]
    FLT --> RANK["Transparent Multi-Signal Reranker (BM25, title, URL, heading, authority, freshness, quality, semantic)"]
    RANK --> DIV["Dedup + Domain Diversity"]
    DIV --> OUT["SearchResponse + Related Searches + Optional Dev Explanations"]
```

---

## 2. Implemented Capabilities
- **Query Understanding** (`backend/app/ranking/query_processor.py`): preserves `raw_query`, normalizes Unicode/whitespace/punctuation safely, handles unmatched quotes, parses `site:` / `domain:` / `lang:` / `"quoted phrases"` / `AND` / `OR` / `NOT` / `-term`, generates conservative singular/plural `term_variants`, edit-distance 1–2 spell-check, and lightweight rule-based language detection (`en`, `es`, `fr`, `de`, `hi`, `zh`, `ru`, `ar`).
- **Multi-Signal Ranking** (`backend/app/ranking/config.py`, `features.py`, `scorer.py`): configurable weights (`version="6.0.0"`) for BM25 (`0.45`), title (`0.15`), semantic (`0.10`), authority (`0.08`), freshness (`0.07`), URL path (`0.05`), heading (`0.05`), quality (`0.05`), plus spam penalty and explainable reasons shown only when `explain=true`.
- **Semantic & Hybrid Search** (`backend/app/semantic/`):
  - `HashedNgramEmbedder` (`om-hashed-ngram-384`, v1): 0 MB download, `< 5 MB` RAM, deterministic 384-dim vectors.
  - `FastEmbedProvider` (optional): activates when `SEMANTIC_MODEL_PROVIDER=fastembed` and `fastembed` is installed.
  - `VectorStore`: stores embeddings in `document_embeddings` tracking `model_name` & `model_version`; async non-blocking `upsert_embedding_async()`; bounded incremental `backfill_from_fts()`. Also provides `build_knn_field_spec()` / `build_knn_search_query()` for OpenSearch k-NN clusters.
  - `reciprocal_rank_fusion()`: merges keyword and semantic lists cleanly with automatic keyword-only fallback (`used_fallback=true`) if embeddings are missing or fail.
- **Autocomplete, Related Searches, Filters & Privacy** (`backend/app/services/search_intelligence.py`, `backend/app/api/v1/router.py`):
  - Debounced `SearchBar` autocomplete (`200 ms`, `AbortController`) combining title prefix + popular aggregate queries (no semantic inference on keystrokes).
  - Filters validated on backend and applied across both keyword and hybrid modes: `domain`, `lang`, `content_type`, `date_from`, `date_to`, `exact_phrase`, `safe_search`.
  - Fast co-occurrence `related_searches` (`GET /api/v1/search/related`).
  - Hashed-key sliding-window rate limits (`429` on abuse) and privacy-minimal `search_query_logs` (no IPs, cookies, or PII; configurable retention).
- **Frontend** (`frontend/src/App.tsx`, `api.ts`, `types.ts`, `SearchBar.tsx`): Hybrid/Keyword/Semantic toggle, filter bar with Clear button, Related Searches chips, Developer Signals toggle (`explain=true`), honest fallback notice, safe `<mark>` rendering (zero `dangerouslySetInnerHTML`).

---

## 3. Measured 4-Way Retrieval Quality Benchmark
Measured locally via `python scripts/evaluate_phase6.py` on an isolated 24-query, 22-document corpus (`docs/experiments/phase6_search_comparison.json`):

| Mode | MRR | P@5 | R@10 | NDCG@10 | Zero% | p50 ms | p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline_keyword` | 1.0000 | 0.9792 | 0.8125 | 0.9581 | 0.0% | 3.87 | 7.09 |
| `improved_keyword` | 1.0000 | 0.9792 | 0.8125 | 0.9581 | 0.0% | 2.98 | 7.01 |
| `semantic_only` | 1.0000 | 0.2972 | 0.9583 | 0.9853 | 0.0% | 5.67 | 10.36 |
| **`hybrid_rrf`** | **1.0000** | **0.9583** | **0.8750** | **0.9685** | **0.0%** | **4.39** | **8.35** |

**Takeaway:** `semantic_only` boosts recall (`+0.1458`) and NDCG@10 (`+0.0272`) but drops `P@5` sharply (`0.2972`) because cosine matches pull in loosely related documents. **`hybrid_rrf` balances precision and recall** (`P@5 = 0.9583`, `R@10 = 0.8750`, `NDCG@10 = 0.9685`, `p95 = 8.35 ms`). Re-run on a larger manually judged real-web corpus once OpenSearch + optional `fastembed` are enabled.

---

## 4. API & Environment Reference
- `GET /api/v1/search?q=...&mode=hybrid|keyword|semantic&domain=...&content_type=...&date_from=YYYY-MM-DD&date_to=YYYY-MM-DD&exact_phrase=...&lang=...&safe_search=true&explain=false`
- `GET /api/v1/suggestions?q=...&limit=6`
- `GET /api/v1/search/related?q=...&limit=5`
- `GET /api/v1/search/analytics?days=7` *(requires `X-Operator-Token`)*
- `POST /api/v1/search/embeddings/backfill?limit=250` *(requires `X-Operator-Token`)*

Key env vars: `SEMANTIC_SEARCH_ENABLED`, `SEMANTIC_MODEL_PROVIDER` (`hashed_ngram` | `fastembed`), `SEMANTIC_MODEL_NAME`, `SEMANTIC_MODEL_VERSION`, `SEMANTIC_EMBEDDING_DIM`, `HYBRID_RRF_K`, `HYBRID_KEYWORD_WEIGHT`, `HYBRID_SEMANTIC_WEIGHT`, `OPENSEARCH_KNN_ENABLED`, `SEARCH_DEFAULT_MODE`, `SEARCH_RATE_LIMIT_PER_MINUTE`, `SUGGESTIONS_RATE_LIMIT_PER_MINUTE`, `SEARCH_ANALYTICS_ENABLED`, `SEARCH_ANALYTICS_RETENTION_DAYS`.

## 5. Commands
```powershell
.\.venv\Scripts\python.exe scripts/evaluate_phase6.py
.\.venv\Scripts\python.exe -m pytest backend/tests/test_phase6_intelligence.py backend/tests/test_ranking_query_processor.py -v
```

## 6. Known Limitations
- Default `om-hashed-ngram-384` is lexical/subword feature hashing, not a transformer model; install `fastembed` and set `SEMANTIC_MODEL_PROVIDER=fastembed` for dense neural embeddings.
- The 24-query comparison corpus is small and deterministic; expand with 100+ human-judged real-web queries before tuning production weights further.
- Live OpenSearch `knn_vector` querying requires an OpenSearch cluster with `opensearch-knn` enabled (not reachable locally here).
- Rate limiter state is per-process in memory (fine on Render `--workers 1`; move to shared store if horizontally scaling).
