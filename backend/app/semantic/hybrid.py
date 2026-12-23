"""
OM Search — Phase 6 Hybrid Retrieval Fusion (Reciprocal Rank Fusion)
Combines ranked keyword candidates and semantic vector candidates cleanly,
preserving exact-match relevance, deduplicating by canonical URL/ID, and
recording transparent fusion signals.
"""
from typing import Any, Dict, List, Tuple


def reciprocal_rank_fusion(
    keyword_ranked: List[Dict[str, Any]],
    semantic_ranked: List[Tuple[str, float]],
    k: int = 60,
    keyword_weight: float = 0.65,
    semantic_weight: float = 0.35,
) -> Dict[str, Dict[str, float]]:
    """
    Compute Reciprocal Rank Fusion scores across keyword and semantic lists.
    Returns mapping: doc_id -> {"rrf_score", "keyword_rank", "semantic_rank", "semantic_similarity"}.
    """
    fused: Dict[str, Dict[str, float]] = {}

    for rank, cand in enumerate(keyword_ranked, start=1):
        did = str(cand.get("id") or cand.get("url") or "")
        if not did:
            continue
        entry = fused.setdefault(
            did,
            {"rrf_score": 0.0, "keyword_rank": 0.0, "semantic_rank": 0.0, "semantic_similarity": 0.0},
        )
        entry["keyword_rank"] = float(rank)
        entry["rrf_score"] += keyword_weight * (1.0 / (k + rank))

    for rank, (did, sim) in enumerate(semantic_ranked, start=1):
        if not did:
            continue
        entry = fused.setdefault(
            did,
            {"rrf_score": 0.0, "keyword_rank": 0.0, "semantic_rank": 0.0, "semantic_similarity": 0.0},
        )
        entry["semantic_rank"] = float(rank)
        entry["semantic_similarity"] = float(sim)
        entry["rrf_score"] += semantic_weight * (1.0 / (k + rank))

    return fused
