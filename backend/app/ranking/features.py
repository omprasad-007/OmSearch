import math
import re
from dataclasses import dataclass
from typing import Dict, Any, List, Optional
from datetime import datetime

from app.ranking.query_processor import ProcessedQuery
from app.ranking.freshness import FreshnessScorer
from app.ranking.quality import QualityAnalyzer


@dataclass
class CandidateFeatures:
    doc_id: str
    url: str
    bm25_raw: float
    bm25_norm: float
    title_coverage: float
    exact_title_match: float
    phrase_match: float
    keyword_coverage: float
    authority: float
    freshness: float
    quality: float
    spam_risk: float
    url_match: float = 0.0
    heading_match: float = 0.0
    semantic_score: float = 0.0

    def to_dict(self) -> Dict[str, float]:
        return {
            "bm25_raw": round(self.bm25_raw, 3),
            "bm25_norm": round(self.bm25_norm, 3),
            "title_coverage": round(self.title_coverage, 3),
            "exact_title_match": round(self.exact_title_match, 3),
            "phrase_match": round(self.phrase_match, 3),
            "keyword_coverage": round(self.keyword_coverage, 3),
            "url_match": round(self.url_match, 3),
            "heading_match": round(self.heading_match, 3),
            "semantic_score": round(self.semantic_score, 3),
            "authority": round(self.authority, 3),
            "freshness": round(self.freshness, 3),
            "quality": round(self.quality, 3),
            "spam_risk": round(self.spam_risk, 3),
        }


class FeatureExtractor:
    """
    Extracts normalized, bounded feature vectors from candidate documents.
    """

    def __init__(self, freshness_half_life_days: float = 30.0):
        self.freshness_scorer = FreshnessScorer(half_life_days=freshness_half_life_days)
        self.quality_analyzer = QualityAnalyzer()

    def extract(
        self,
        candidate: Dict[str, Any],
        query: ProcessedQuery,
        authority_lookup: Optional[Dict[str, float]] = None,
    ) -> CandidateFeatures:
        doc_id = candidate.get("id") or candidate.get("url", "")
        url = candidate.get("url", "")
        title = candidate.get("title", "")
        content = candidate.get("content", "")
        snippet = candidate.get("snippet", "")
        # Prefer pure BM25 score when supplied separately from SQL composite sort score
        raw_score = float(
            candidate.get("_raw_bm25")
            if candidate.get("_raw_bm25") is not None
            else (candidate.get("_score") or candidate.get("score") or 0.0)
        )

        # 1. Bounded BM25 transform: log(1 + score) normalized assuming typical top BM25 is ~10-30
        bm25_norm = min(1.0, math.log1p(max(0.0, raw_score)) / 3.5)

        # Focus coverage checks on substantive content tokens (ignore stop words like "the", "how", "to")
        eval_tokens = query.content_tokens or query.tokens

        # 2. Title term coverage (word-boundary token matching avoids "go" matching "good")
        title_lower = title.lower()
        title_tokens = set(re.findall(r"\b\w+\b", title_lower))
        if eval_tokens:
            overlap = sum(
                1 for t in eval_tokens
                if t in title_tokens or re.search(rf"\b{re.escape(t)}\b", title_lower)
            )
            title_coverage = overlap / len(eval_tokens)
        else:
            title_coverage = 0.0

        # 3. Exact title match
        exact_title_match = 1.0 if query.normalized_query and query.normalized_query in title_lower else 0.0

        # 4. Phrase match
        phrase_match = 0.0
        content_lower = content.lower()
        if query.quoted_phrases:
            matched_phrases = sum(
                1 for qp in query.quoted_phrases
                if qp.lower() in title_lower or qp.lower() in content_lower
            )
            phrase_match = matched_phrases / len(query.quoted_phrases)
        elif len(query.tokens) > 1 and query.normalized_query in content_lower:
            phrase_match = 0.5

        # 4b. Specific Keyword Coverage across entire document using word boundaries (accepts synonyms)
        doc_full_text = f"{title} {snippet} {content}".lower()
        doc_word_set = set(re.findall(r"\b\w+\b", doc_full_text))
        if eval_tokens:
            syn_set = set(s.lower() for s in (query.expanded_synonyms or []))
            matched_kws = 0
            for t in eval_tokens:
                if t in doc_word_set or re.search(rf"\b{re.escape(t)}\b", doc_full_text):
                    matched_kws += 1
                elif syn_set and any(s in doc_word_set for s in syn_set):
                    matched_kws += 1
            keyword_coverage = matched_kws / len(eval_tokens)
        else:
            keyword_coverage = 1.0

        # 5. Link authority (PageRank table first, falling back to document-level pagerank)
        pr_map = authority_lookup or {}
        raw_pr = pr_map.get(url)
        if raw_pr is None or raw_pr <= 0:
            raw_pr = float(candidate.get("pagerank") or 0.0)
        # Log-scaled PageRank normalization
        authority = min(1.0, math.log1p(raw_pr * 100.0) / 2.0) if raw_pr > 0 else 0.05

        # 6. Freshness
        pub_at = candidate.get("published_at")
        if isinstance(pub_at, str):
            try:
                pub_at = datetime.fromisoformat(pub_at.replace("Z", "+00:00"))
            except Exception:
                pub_at = None

        freshness = self.freshness_scorer.compute_score(
            published_at=pub_at,
            query_intent=query.intent,
        )

        # 7. Quality and Spam
        quality_res = self.quality_analyzer.analyze(title=title, content=content)
        quality = quality_res["quality_score"]
        spam_risk = quality_res["spam_risk"]

        # 8. URL path match signal (strong navigational indicator)
        url_lower = url.lower()
        url_match = 0.0
        if eval_tokens:
            url_hits = sum(1 for t in eval_tokens if re.search(rf"(?:[/_\-.]|^){re.escape(t)}(?:[/_\-.]|$)", url_lower))
            url_match = min(1.0, url_hits / len(eval_tokens))

        # 9. Heading match signal (when headings metadata is available)
        headings_val = candidate.get("headings") or []
        if isinstance(headings_val, str):
            headings_text = headings_val.lower()
        else:
            headings_text = " ".join(str(h) for h in headings_val).lower()
        heading_match = 0.0
        if headings_text and eval_tokens:
            h_hits = sum(1 for t in eval_tokens if re.search(rf"\b{re.escape(t)}\b", headings_text))
            heading_match = min(1.0, h_hits / len(eval_tokens))

        # 10. Semantic similarity signal (0.0 when running pure keyword search)
        semantic_score = max(0.0, min(1.0, float(candidate.get("_semantic_score") or 0.0)))

        return CandidateFeatures(
            doc_id=doc_id,
            url=url,
            bm25_raw=raw_score,
            bm25_norm=bm25_norm,
            title_coverage=title_coverage,
            exact_title_match=exact_title_match,
            phrase_match=phrase_match,
            keyword_coverage=keyword_coverage,
            authority=authority,
            freshness=freshness,
            quality=quality,
            spam_risk=spam_risk,
            url_match=url_match,
            heading_match=heading_match,
            semantic_score=semantic_score,
        )
