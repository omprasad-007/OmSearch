"""
OM Search — Phase 6 Semantic & Hybrid Search Package.
Provides:
- Resource-efficient EmbeddingProvider abstraction (zero-download hashed char/word n-gram baseline + optional FastEmbed ONNX adapter)
- VectorStore backed by SQLite/PostgreSQL document_embeddings (plus OpenSearch k-NN mapping/query builders)
- Reciprocal Rank Fusion (RRF) hybrid retrieval with guaranteed keyword-only fallback
"""
from app.semantic.embedder import EmbeddingProvider, HashedNgramEmbedder, get_embedder
from app.semantic.vector_store import (
    VectorStore,
    build_knn_field_spec,
    build_knn_search_query,
    cosine_similarity,
    get_vector_store,
)
from app.semantic.hybrid import reciprocal_rank_fusion

__all__ = [
    "EmbeddingProvider",
    "HashedNgramEmbedder",
    "get_embedder",
    "VectorStore",
    "build_knn_field_spec",
    "build_knn_search_query",
    "cosine_similarity",
    "get_vector_store",
    "reciprocal_rank_fusion",
]
