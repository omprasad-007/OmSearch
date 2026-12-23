"""
OM Search — Phase 6 Search Intelligence Utilities
- Privacy-safe sliding-window RateLimiter (hashed client keys, never raw IPs stored)
- Minimal SearchAnalyticsService (best-effort DB logging, zero PII, retention pruning)
- Fast related search generation (no expensive LLM/embedding calls per request)
- Lightweight SafeSearch content filter baseline
"""
import hashlib
import logging
import re
import threading
import time
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, List, Optional

from sqlalchemy import func

from app.core.config import get_settings
from app.ranking.query_processor import STOP_WORDS
from app.repositories.database import SearchQueryLog, get_db_manager

logger = logging.getLogger("om_search.intelligence")

_UNSAFE_PATTERNS = re.compile(
    r"\b(xxx|porn|pornography|nsfw|sex-video|hardcore-sex|explicit-adult|escort-service)\b",
    re.IGNORECASE,
)


def passes_safe_search(title: str, url: str, snippet: str) -> bool:
    """Lightweight SafeSearch baseline filtering overt adult keywords."""
    sample = f"{title} {url} {snippet}"
    return _UNSAFE_PATTERNS.search(sample) is None


class SlidingWindowRateLimiter:
    """In-memory per-client sliding-window rate limiter using hashed keys."""

    def __init__(self, max_requests_per_minute: int = 120):
        self.max_requests = max(1, int(max_requests_per_minute))
        self.window_seconds = 60.0
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}

    def _hash_client_key(self, raw_key: str) -> str:
        return hashlib.sha256(f"om_rl_v1:{raw_key}".encode("utf-8")).hexdigest()[:16]

    def allow(self, client_key: str) -> bool:
        hashed = self._hash_client_key(client_key or "anonymous")
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            dq = self._buckets.get(hashed)
            if dq is None:
                dq = deque()
                self._buckets[hashed] = dq
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_requests:
                return False
            dq.append(now)
            # Bound memory footprint
            if len(self._buckets) > 10000:
                oldest = next(iter(self._buckets))
                self._buckets.pop(oldest, None)
            return True


class SearchAnalyticsService:
    """
    Privacy-minimal search analytics.
    Logs only normalized query, mode, result count, latency, zero-result flag, and error flag.
    Never throws into user search path.
    """

    def __init__(self):
        self.settings = get_settings()
        self.db_mgr = get_db_manager()

    def log_query(
        self,
        query: str,
        mode: str,
        result_count: int,
        took_ms: float,
        had_error: bool = False,
    ) -> None:
        if not self.settings.SEARCH_ANALYTICS_ENABLED:
            return
        clean_q = " ".join(query.strip().lower().split())[:255]
        if not clean_q:
            return
        try:
            db = self.db_mgr.get_session()
            try:
                db.add(
                    SearchQueryLog(
                        query_normalized=clean_q,
                        mode=mode,
                        result_count=int(result_count),
                        took_ms=round(float(took_ms), 2),
                        is_zero_result=1 if result_count == 0 else 0,
                        had_error=1 if had_error else 0,
                        created_at=datetime.now(timezone.utc),
                    )
                )
                db.commit()
            finally:
                db.close()
        except Exception as exc:
            logger.debug("Search analytics log skipped (non-fatal): %s", exc)

    def get_popular_queries(self, prefix: Optional[str] = None, limit: int = 8) -> List[str]:
        """Return recent popular non-zero-result queries (privacy-safe aggregate)."""
        try:
            db = self.db_mgr.get_session()
            try:
                q = (
                    db.query(SearchQueryLog.query_normalized, func.count(SearchQueryLog.id).label("cnt"))
                    .filter(SearchQueryLog.is_zero_result == 0, SearchQueryLog.had_error == 0)
                )
                if prefix:
                    clean_p = prefix.strip().lower()
                    q = q.filter(SearchQueryLog.query_normalized.like(f"{clean_p}%"))
                rows = (
                    q.group_by(SearchQueryLog.query_normalized)
                    .order_by(func.count(SearchQueryLog.id).desc())
                    .limit(limit)
                    .all()
                )
                return [r[0] for r in rows if r[0]]
            finally:
                db.close()
        except Exception:
            return []

    def get_summary(self, days: int = 7) -> Dict[str, Any]:
        """Aggregate zero-result rate, error rate, avg latency, mode distribution, and top queries."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, days))
        db = self.db_mgr.get_session()
        try:
            rows = db.query(SearchQueryLog).filter(SearchQueryLog.created_at >= cutoff).all()
            total = len(rows)
            if total == 0:
                return {
                    "window_days": days,
                    "total_queries": 0,
                    "zero_result_rate": 0.0,
                    "error_rate": 0.0,
                    "avg_latency_ms": 0.0,
                    "mode_breakdown": {},
                    "top_queries": [],
                    "top_zero_result_queries": [],
                }
            zero_cnt = sum(1 for r in rows if r.is_zero_result == 1)
            err_cnt = sum(1 for r in rows if r.had_error == 1)
            latencies = sorted(float(r.took_ms or 0.0) for r in rows)
            modes: Dict[str, int] = {}
            q_counter: Counter = Counter()
            zero_counter: Counter = Counter()
            for r in rows:
                modes[r.mode] = modes.get(r.mode, 0) + 1
                q_counter[r.query_normalized] += 1
                if r.is_zero_result == 1:
                    zero_counter[r.query_normalized] += 1
            return {
                "window_days": days,
                "total_queries": total,
                "zero_result_rate": round(zero_cnt / total, 4),
                "error_rate": round(err_cnt / total, 4),
                "avg_latency_ms": round(sum(latencies) / total, 2),
                "p50_latency_ms": round(latencies[len(latencies) // 2], 2),
                "p95_latency_ms": round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))], 2),
                "mode_breakdown": modes,
                "top_queries": [{"query": q, "count": c} for q, c in q_counter.most_common(10)],
                "top_zero_result_queries": [{"query": q, "count": c} for q, c in zero_counter.most_common(10)],
            }
        finally:
            db.close()

    def prune_old_logs(self, retention_days: Optional[int] = None) -> int:
        days = retention_days if retention_days is not None else self.settings.SEARCH_ANALYTICS_RETENTION_DAYS
        cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, days))
        db = self.db_mgr.get_session()
        try:
            deleted = db.query(SearchQueryLog).filter(SearchQueryLog.created_at < cutoff).delete()
            db.commit()
            return int(deleted or 0)
        except Exception:
            db.rollback()
            return 0
        finally:
            db.close()


def generate_related_searches(
    query: str,
    titles: List[str],
    popular_queries: Optional[List[str]] = None,
    limit: int = 5,
) -> List[str]:
    """
    Fast, deterministic related-query suggestions derived from co-occurring
    terms in top result titles + matching popular queries. Zero LLM overhead.
    """
    clean_q = " ".join(query.strip().lower().split())
    q_tokens = set(re.findall(r"[a-z0-9]+", clean_q))
    related: List[str] = []

    # 1. Popular queries sharing a substantive token with query
    for pq in (popular_queries or []):
        p_clean = pq.strip().lower()
        if p_clean == clean_q or not p_clean:
            continue
        p_tokens = set(re.findall(r"[a-z0-9]+", p_clean)) - STOP_WORDS
        if p_tokens.intersection(q_tokens - STOP_WORDS) and p_clean not in related:
            related.append(p_clean)
        if len(related) >= limit:
            return related

    # 2. Extract high-frequency companion terms from top result titles
    term_counts: Counter = Counter()
    for title in titles[:10]:
        for word in re.findall(r"[a-zA-Z]{4,}", title.lower()):
            if word in STOP_WORDS or word in q_tokens or word in ("wikipedia", "docs", "official", "documentation"):
                continue
            term_counts[word] += 1

    base_kw = next((t for t in re.findall(r"[a-z0-9]+", clean_q) if t not in STOP_WORDS), clean_q)
    for companion, _ in term_counts.most_common(limit * 2):
        candidate = f"{base_kw} {companion}".strip()
        if candidate != clean_q and candidate not in related:
            related.append(candidate)
        if len(related) >= limit:
            break

    return related[:limit]


_search_analytics_singleton: Optional[SearchAnalyticsService] = None


def get_search_analytics_service() -> SearchAnalyticsService:
    global _search_analytics_singleton
    if _search_analytics_singleton is None:
        _search_analytics_singleton = SearchAnalyticsService()
    return _search_analytics_singleton
