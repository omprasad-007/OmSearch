#!/usr/bin/env python3
"""
OM Search — Phase 6 Search Quality Comparison CLI
Compares 4 retrieval modes on an isolated deterministic corpus:
  1. baseline_keyword (no synonyms, zero URL/heading/semantic weights)
  2. improved_keyword (Phase 6 query parser + synonyms + plurals + URL/heading signals)
  3. semantic_only    (om-hashed-ngram-384 cosine vector retrieval)
  4. hybrid_rrf       (RRF fusion of improved keyword + semantic)
Reports strictly real measured metrics (P@5, P@10, R@10, MRR, NDCG@10, zero-result rate, p50/p95 latency).
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

root_dir = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(root_dir / "backend"))
sys.path.insert(0, str(root_dir))

from app.core.config import Settings
from app.evaluation.phase6_dataset import get_phase6_corpus, get_phase6_eval_dataset
from app.evaluation.runner import EvaluationRunner
from app.ranking.config import RankingConfig
from app.repositories.sqlite_fts_repo import SQLiteFTSRepository
from app.semantic.embedder import HashedNgramEmbedder
from app.semantic.vector_store import cosine_similarity
from app.services.search_service import SearchService


class _IsolatedRepo:
    def __init__(self, fts_repo: SQLiteFTSRepository, docs_by_id: dict):
        self._fts = fts_repo
        self._docs = docs_by_id

    def search_documents(self, query_body, index_target=None, quoted_phrases=None, synonym_map=None):
        return self._fts.search_documents(query_body, quoted_phrases=quoted_phrases, synonym_map=synonym_map)

    def get_document(self, doc_id: str):
        return self._docs.get(doc_id)

    def get_suggestions(self, prefix: str, size: int = 5):
        return self._fts.get_suggestions(prefix, size=size)


class _IsolatedVectorStore:
    def __init__(self, corpus):
        self.embedder = HashedNgramEmbedder(dimensions=384)
        self._vectors = [
            (d.doc_id, self.embedder.embed_text(f"{d.title} {' '.join(d.headings)} {d.snippet} {d.content}"))
            for d in corpus
        ]

    def search(self, query: str, top_k: int = 30, min_similarity: float = 0.05):
        qv = self.embedder.embed_text(query)
        scored = [(did, round(cosine_similarity(qv, dv), 4)) for did, dv in self._vectors]
        scored = [p for p in scored if p[1] >= min_similarity]
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]


def main():
    tmp_dir = Path(tempfile.mkdtemp(prefix="om_phase6_eval_"))
    try:
        corpus = get_phase6_corpus()
        dataset = get_phase6_eval_dataset(corpus)
        fts = SQLiteFTSRepository(db_path=str(tmp_dir / "eval_fts.db"))
        doc_dicts = []
        docs_by_id = {}
        for d in corpus:
            dd = {
                "id": d.doc_id,
                "url": d.url,
                "canonical_url": d.url,
                "domain": d.domain,
                "title": d.title,
                "snippet": d.snippet,
                "content": d.content,
                "headings": d.headings,
                "document_type": d.document_type,
                "language": d.language,
                "published_at": d.published_at,
                "indexed_at": d.published_at,
                "pagerank": d.pagerank,
            }
            doc_dicts.append(dd)
            docs_by_id[d.doc_id] = dd
        fts.index_documents_bulk(doc_dicts)

        iso_repo = _IsolatedRepo(fts, docs_by_id)
        iso_vs = _IsolatedVectorStore(corpus)
        settings = Settings(ON_DEMAND_CRAWL_ENABLED=False, SEARCH_ANALYTICS_ENABLED=False)

        modes = [
            (
                "baseline_keyword",
                RankingConfig(
                    version="baseline",
                    enable_synonyms=False,
                    weight_url_match=0.0,
                    weight_heading_match=0.0,
                    weight_semantic=0.0,
                ),
                "keyword",
            ),
            (
                "improved_keyword",
                RankingConfig(version="6.0.0-kw", enable_synonyms=True, weight_semantic=0.0),
                "keyword",
            ),
            (
                "semantic_only",
                RankingConfig(version="6.0.0-sem", enable_synonyms=False),
                "semantic",
            ),
            (
                "hybrid_rrf",
                RankingConfig(version="6.0.0-hybrid", enable_synonyms=True),
                "hybrid",
            ),
        ]

        runner = EvaluationRunner(dataset)
        comparison = {}

        print("=" * 84)
        print("OM SEARCH — PHASE 6 RETRIEVAL QUALITY COMPARISON (24 Queries / 22 Docs)")
        print("=" * 84)
        print(f"{'Mode':<20} | {'MRR':<6} | {'P@5':<6} | {'R@10':<6} | {'NDCG@10':<7} | {'Zero%':<6} | {'p50 ms':<7} | {'p95 ms':<7}")
        print("-" * 84)

        for label, cfg, mode_name in modes:
            svc = SearchService(repo=iso_repo, settings=settings, ranking_config=cfg, vector_store=iso_vs)
            svc.cache._cache.clear()
            res = runner.run(
                lambda q, s, _svc=svc, _m=mode_name: [r.id for r in _svc.search(q, size=s, mode=_m).results],
                config_name=label,
                k_values=[5, 10],
            )
            comparison[label] = res
            ma = res["macro_aggregates"]
            lat = res["latency"]
            print(
                f"{label:<20} | {ma['mrr']:<6.4f} | {ma['p@5']:<6.4f} | {ma['r@10']:<6.4f} | "
                f"{ma['ndcg@10']:<7.4f} | {res['zero_result_rate']*100:<5.1f}% | "
                f"{lat['median_ms']:<7.2f} | {lat['p95_ms']:<7.2f}"
            )
        print("=" * 84)

        out_path = Path("docs/experiments/phase6_search_comparison.json")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps({"corpus_size": len(corpus), "query_count": len(dataset.cases), "embedder": iso_vs.embedder.model_name, "results": comparison}, indent=2), encoding="utf-8")
        print(f"Saved report to {out_path}")
    finally:
        try:
            conn = getattr(fts._local, "conn", None)
            if conn is not None:
                conn.close()
        except Exception:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
