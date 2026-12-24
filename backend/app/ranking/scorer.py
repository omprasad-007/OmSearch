from typing import Dict, Any, List, Optional, Tuple
from app.ranking.config import RankingConfig, DEFAULT_RANKING_CONFIG
from app.ranking.features import CandidateFeatures

_INTENT_WEIGHT_MULTIPLIERS: Dict[str, Dict[str, float]] = {
    "navigational": {
        "bm25": 0.85,
        "title": 1.35,
        "url": 1.80,
        "heading": 1.0,
        "authority": 1.25,
        "freshness": 1.0,
    },
    "freshness": {
        "bm25": 0.90,
        "title": 1.0,
        "url": 1.0,
        "heading": 1.0,
        "authority": 1.0,
        "freshness": 2.20,
    },
    "technical": {
        "bm25": 1.20,
        "title": 1.0,
        "url": 1.40,
        "heading": 1.60,
        "authority": 1.0,
        "freshness": 1.0,
    },
}


class RerankingScorer:
    """
    Computes final ranking scores from extracted feature vectors using versioned configuration weights,
    with optional intent-adaptive scaling for navigational, freshness, and technical queries.
    """

    def __init__(self, config: RankingConfig = DEFAULT_RANKING_CONFIG):
        self.config = config

    def score_candidate(
        self,
        features: CandidateFeatures,
        intent: Optional[str] = None,
    ) -> Tuple[float, List[str]]:
        explanations: List[str] = []
        intent_key = (intent or "").lower()
        mult = _INTENT_WEIGHT_MULTIPLIERS.get(intent_key)
        if mult:
            explanations.append(f"Intent-adaptive weighting applied ({intent_key})")

        w_bm25 = self.config.weight_bm25 * (mult["bm25"] if mult else 1.0)
        w_title = self.config.weight_title_coverage * (mult["title"] if mult else 1.0)
        w_url = self.config.weight_url_match * (mult["url"] if mult else 1.0)
        w_heading = self.config.weight_heading_match * (mult["heading"] if mult else 1.0)
        w_auth = self.config.weight_authority * (mult["authority"] if mult else 1.0)
        w_fresh = self.config.weight_freshness * (mult["freshness"] if mult else 1.0)

        # 1. Lexical BM25 component
        bm25_part = w_bm25 * features.bm25_norm
        if features.bm25_norm >= 0.7:
            explanations.append("Strong lexical BM25 relevance")

        # 2. Title and phrase match component
        title_signal = (features.title_coverage * 0.6) + (features.exact_title_match * 0.4)
        if self.config.enable_phrase_boost and features.phrase_match > 0:
            title_signal = min(1.0, title_signal + (0.3 * features.phrase_match))
            explanations.append("Matched quoted or exact phrase")

        if features.exact_title_match > 0:
            explanations.append("Exact title match")

        title_part = w_title * title_signal

        # 3. Link Authority component
        if self.config.enable_authority:
            auth_part = w_auth * features.authority
            if features.authority > 0.3:
                explanations.append("High link graph authority (PageRank)")
        else:
            auth_part = 0.0

        # 4. Freshness component
        if self.config.enable_freshness:
            fresh_part = w_fresh * features.freshness
            if features.freshness > 0.4:
                explanations.append("Recent publication date boost")
        else:
            fresh_part = 0.0

        # 5. Quality component
        if self.config.enable_quality_filter:
            qual_part = self.config.weight_quality * features.quality
        else:
            qual_part = 0.0

        # 5a. URL path & Heading match signals (Phase 6)
        url_part = w_url * features.url_match
        if features.url_match >= 0.5:
            explanations.append("Query matched document URL path")

        heading_part = w_heading * features.heading_match
        if features.heading_match > 0:
            explanations.append("Query matched page heading")

        # 5b. Semantic similarity signal (Phase 6)
        sem_part = self.config.weight_semantic * features.semantic_score
        if features.semantic_score >= 0.25:
            explanations.append("Semantic similarity contribution")

        # Sum linear combination
        total_score = bm25_part + title_part + url_part + heading_part + auth_part + fresh_part + qual_part + sem_part

        # 5c. Search Keyword Accuracy Boost (ensures exact keywords in search box rank top)
        if features.keyword_coverage >= 1.0:
            total_score += 0.35
            explanations.append("Matches 100% of search keywords")
        elif features.keyword_coverage >= 0.5:
            total_score += 0.15 * features.keyword_coverage
        elif features.semantic_score < 0.35:
            total_score *= 0.40
            explanations.append("Penalized: missing search keywords")

        if features.exact_title_match > 0:
            total_score += 0.25

        # 6. Anti-spam penalty
        if features.spam_risk > 0.4:
            total_score *= self.config.spam_penalty_multiplier
            explanations.append("Penalized for keyword stuffing / high spam risk")

        return round(total_score, 4), explanations
