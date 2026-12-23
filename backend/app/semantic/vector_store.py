"""
OM Search — Phase 6 Vector Store & OpenSearch k-NN Helpers
Supports:
- OpenSearch k-NN field mapping & query builders (when OPENSEARCH_KNN_ENABLED=true)
- Lightweight persistent DocumentEmbedding table for local/dev/Render fallback
- Async non-blocking incremental embedding updates so failures never block indexing
"""
import json
import logging
import math
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import get_settings
from app.repositories.database import DocumentEmbedding, get_db_manager
from app.repositories.sqlite_fts_repo import get_sqlite_fts_repo
from app.semantic.embedder import EmbeddingProvider, get_embedder

logger = logging.getLogger("om_semantic.vector_store")


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    """Compute cosine similarity between two equal-length float vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def build_knn_field_spec(dimensions: int = 384) -> Dict[str, Any]:
    """OpenSearch k-NN mapping snippet (requires opensearch-knn plugin on cluster)."""
    return {
        "type": "knn_vector",
        "dimension": dimensions,
        "method": {
            "name": "hnsw",
            "space_type": "cosinesimil",
            "engine": "nmslib",
            "parameters": {"ef_construction": 128, "m": 16},
        },
    }


def build_knn_search_query(query_vector: List[float], k: int = 30) -> Dict[str, Any]:
    """OpenSearch k-NN query payload for semantic candidate retrieval."""
    return {
        "size": k,
        "query": {
            "knn": {
                "embedding": {
                    "vector": query_vector,
                    "k": k,
                }
            }
        },
    }


class VectorStore:
    """
    Persistent embedding store backed by SQLAlchemy (PostgreSQL/SQLite).
    Tracks model_name and model_version so upgrades re-embed cleanly.
    """

    def __init__(self, embedder: Optional[EmbeddingProvider] = None):
        self.embedder = embedder or get_embedder()
        self.db_mgr = get_db_manager()
        self._cache_lock = threading.Lock()
        self._mem_vectors: Dict[str, Tuple[str, str, List[float]]] = {}

    def upsert_embedding(self, doc_id: str, text: str) -> bool:
        """Compute and persist a single document embedding safely (never raises to callers)."""
        if not doc_id or not text:
            return False
        try:
            vec = self.embedder.embed_text(text)
            vec_json = json.dumps(vec)
            now = datetime.now(timezone.utc)
            db = self.db_mgr.get_session()
            try:
                existing = db.query(DocumentEmbedding).filter(DocumentEmbedding.doc_id == doc_id).first()
                if existing:
                    existing.model_name = self.embedder.model_name
                    existing.model_version = self.embedder.model_version
                    existing.dimensions = self.embedder.dimensions
                    existing.vector_json = vec_json
                    existing.updated_at = now
                else:
                    db.add(
                        DocumentEmbedding(
                            doc_id=doc_id,
                            model_name=self.embedder.model_name,
                            model_version=self.embedder.model_version,
                            dimensions=self.embedder.dimensions,
                            vector_json=vec_json,
                            updated_at=now,
                        )
                    )
                db.commit()
            finally:
                db.close()

            with self._cache_lock:
                self._mem_vectors[doc_id] = (self.embedder.model_name, self.embedder.model_version, vec)
            return True
        except Exception as exc:
            logger.warning("Embedding generation failed for doc %s (non-fatal): %s", doc_id, exc)
            return False

    def upsert_embedding_async(self, doc_id: str, text: str) -> None:
        """Schedule embedding generation on a background daemon thread."""
        threading.Thread(
            target=self.upsert_embedding,
            args=(doc_id, text),
            daemon=True,
            name="om-embed-worker",
        ).start()

    def backfill_from_fts(self, limit: int = 500) -> Dict[str, Any]:
        """
        Incrementally generate embeddings for documents missing vectors matching the
        active model_name & model_version. Bounded by limit to keep memory safe.
        """
        fts_repo = get_sqlite_fts_repo()
        conn = fts_repo._get_connection()
        rows = conn.execute(
            "SELECT id, title, snippet, content FROM documents LIMIT ?",
            (max(1, min(int(limit) * 4, 10000)),),
        ).fetchall()

        db = self.db_mgr.get_session()
        try:
            existing = {
                r[0]
                for r in db.query(DocumentEmbedding.doc_id)
                .filter(
                    DocumentEmbedding.model_name == self.embedder.model_name,
                    DocumentEmbedding.model_version == self.embedder.model_version,
                )
                .all()
            }
        finally:
            db.close()

        embedded = 0
        failed = 0
        skipped = 0
        for row in rows:
            if embedded >= limit:
                break
            did = row["id"]
            if did in existing:
                skipped += 1
                continue
            text = f"{row['title'] or ''} {row['snippet'] or ''} {(row['content'] or '')[:1500]}"
            if self.upsert_embedding(did, text):
                embedded += 1
            else:
                failed += 1

        return {
            "model_name": self.embedder.model_name,
            "model_version": self.embedder.model_version,
            "dimensions": self.embedder.dimensions,
            "embedded": embedded,
            "skipped_existing": skipped,
            "failed": failed,
        }

    def count(self) -> int:
        db = self.db_mgr.get_session()
        try:
            return (
                db.query(DocumentEmbedding)
                .filter(
                    DocumentEmbedding.model_name == self.embedder.model_name,
                    DocumentEmbedding.model_version == self.embedder.model_version,
                )
                .count()
            )
        finally:
            db.close()

    def search(
        self,
        query: str,
        top_k: int = 30,
        min_similarity: float = 0.08,
        max_scan: int = 2500,
    ) -> List[Tuple[str, float]]:
        """
        Return top_k (doc_id, cosine_similarity) pairs for query against stored embeddings
        matching the active model_name/version. Bounded scan prevents RAM spikes.
        """
        q_vec = self.embedder.embed_text(query)
        if not any(q_vec):
            return []

        db = self.db_mgr.get_session()
        try:
            rows = (
                db.query(DocumentEmbedding.doc_id, DocumentEmbedding.vector_json)
                .filter(
                    DocumentEmbedding.model_name == self.embedder.model_name,
                    DocumentEmbedding.model_version == self.embedder.model_version,
                )
                .order_by(DocumentEmbedding.id.desc())
                .limit(max_scan)
                .all()
            )
        finally:
            db.close()

        scored: List[Tuple[str, float]] = []
        for did, vec_json in rows:
            try:
                d_vec = json.loads(vec_json)
                sim = cosine_similarity(q_vec, d_vec)
                if sim >= min_similarity:
                    scored.append((did, round(sim, 4)))
            except Exception:
                continue

        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:top_k]


_vector_store_singleton: Optional[VectorStore] = None


def get_vector_store() -> VectorStore:
    global _vector_store_singleton
    if _vector_store_singleton is None:
        _vector_store_singleton = VectorStore()
    return _vector_store_singleton
