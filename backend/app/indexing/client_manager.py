"""
OM Search — Phase 5 OpenSearch Client Manager
Manages pooled OpenSearch connections, bulk NDJSON indexing with per-item partial
failure classification, exponential backoff with jitter, bulk tombstone deletes,
and honest cluster/index health & shard storage inspection.
"""
import json
import logging
import random
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from opensearchpy import OpenSearch

from app.core.config import Settings, get_settings

logger = logging.getLogger("om_indexing.client")

RETRIABLE_HTTP_STATUSES = {408, 429, 502, 503, 504}
RETRIABLE_ERROR_TYPES = {
    "es_rejected_execution_exception",
    "rejected_execution_exception",
    "cluster_block_exception",
    "unavailable_shards_exception",
    "timeout_exception",
    "node_disconnected_exception",
}
PERMANENT_ERROR_TYPES = {
    "mapper_parsing_exception",
    "strict_dynamic_mapping_exception",
    "illegal_argument_exception",
    "document_parsing_exception",
    "parsing_exception",
}


@dataclass
class BulkItemFailure:
    doc_id: str
    status: int
    error_type: str
    reason: str
    category: str  # "retriable", "permanent", "conflict"

    def to_compact_dict(self) -> Dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "status": self.status,
            "error_type": self.error_type,
            "reason": self.reason[:300],
            "category": self.category,
        }


@dataclass
class BulkIndexResult:
    index_name: str
    total_docs: int = 0
    success_count: int = 0
    failed_count: int = 0
    retriable_failures: List[BulkItemFailure] = field(default_factory=list)
    permanent_failures: List[BulkItemFailure] = field(default_factory=list)
    version_conflicts: List[BulkItemFailure] = field(default_factory=list)
    retries_performed: int = 0
    duration_ms: float = 0.0
    used_backend: str = "opensearch"  # "opensearch" or "unavailable"
    error_message: Optional[str] = None

    @property
    def has_failures(self) -> bool:
        return self.failed_count > 0

    def summary(self) -> Dict[str, Any]:
        return {
            "index_name": self.index_name,
            "total_docs": self.total_docs,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "retriable_count": len(self.retriable_failures),
            "permanent_count": len(self.permanent_failures),
            "conflict_count": len(self.version_conflicts),
            "retries_performed": self.retries_performed,
            "duration_ms": round(self.duration_ms, 2),
            "used_backend": self.used_backend,
            "error_message": self.error_message,
        }


def classify_bulk_item_error(status_code: int, error_obj: Any) -> str:
    """Classify an individual OpenSearch bulk item error."""
    if status_code == 409:
        return "conflict"
    err_type = ""
    if isinstance(error_obj, dict):
        err_type = str(error_obj.get("type", "")).lower()
    if err_type in PERMANENT_ERROR_TYPES:
        return "permanent"
    if err_type in RETRIABLE_ERROR_TYPES or status_code in RETRIABLE_HTTP_STATUSES:
        return "retriable"
    if 400 <= status_code < 500:
        return "permanent"
    return "retriable"


def compute_backoff_seconds(
    attempt: int,
    base_seconds: float = 0.5,
    max_seconds: float = 15.0,
    jitter_fn: Optional[Callable[[float, float], float]] = None,
) -> float:
    """Bounded exponential backoff with full jitter to avoid thundering herds."""
    exp = min(max_seconds, base_seconds * (2 ** max(0, attempt - 1)))
    rng = jitter_fn or random.uniform
    return round(rng(0.0, exp), 4)


class OpenSearchClientManager:
    """
    Thread-safe manager owning a single pooled OpenSearch client.
    Provides real _bulk execution, partial failure parsing, transient retries,
    and honest health/storage inspection.
    """

    def __init__(
        self,
        settings: Optional[Settings] = None,
        client: Optional[Any] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ):
        self.settings = settings or get_settings()
        self._client: Optional[Any] = client
        self._injected_client: bool = client is not None
        self._lock = threading.Lock()
        self._sleep = sleep_fn or time.sleep
        self._last_online_check: float = 0.0
        self._cached_online: Optional[bool] = True if client is not None else None

    def get_client(self) -> Any:
        with self._lock:
            if self._client is None:
                auth = (
                    (self.settings.OPENSEARCH_USERNAME, self.settings.OPENSEARCH_PASSWORD)
                    if self.settings.OPENSEARCH_USERNAME
                    else None
                )
                self._client = OpenSearch(
                    hosts=[{
                        "host": self.settings.OPENSEARCH_HOST,
                        "port": self.settings.OPENSEARCH_PORT,
                    }],
                    http_auth=auth,
                    use_ssl=self.settings.OPENSEARCH_USE_SSL,
                    verify_certs=self.settings.OPENSEARCH_VERIFY_CERTS,
                    ssl_show_warn=False,
                    timeout=self.settings.OPENSEARCH_BULK_TIMEOUT_SECONDS,
                    maxsize=self.settings.OPENSEARCH_POOL_MAXSIZE,
                    max_retries=0,  # Explicit retry/jitter handled by bulk_index()
                    retry_on_timeout=False,
                )
            return self._client

    def is_reachable(self, cache_ttl_seconds: float = 5.0) -> bool:
        """Fast TCP + ping check cached briefly to prevent repeated timeouts."""
        if self._injected_client:
            return self._cached_online is not False

        now = time.monotonic()
        if self._cached_online is not None and (now - self._last_online_check) < cache_ttl_seconds:
            return self._cached_online

        reachable = False
        try:
            with socket.create_connection(
                (self.settings.OPENSEARCH_HOST, self.settings.OPENSEARCH_PORT),
                timeout=0.25,
            ):
                reachable = bool(self.get_client().ping())
        except Exception:
            reachable = False

        self._cached_online = reachable
        self._last_online_check = now
        return reachable

    def bulk_index(
        self,
        index_name: str,
        documents: List[Dict[str, Any]],
        max_retries: Optional[int] = None,
        refresh: bool = False,
    ) -> BulkIndexResult:
        """
        Execute OpenSearch _bulk API for a list of document dicts.
        Inspects every individual item result—never treats HTTP 200 as all-success.
        Retries only transient/retriable failures using exponential backoff with jitter.
        """
        t0 = time.perf_counter()
        result = BulkIndexResult(index_name=index_name, total_docs=len(documents))
        if not documents:
            return result

        retries_limit = self.settings.OPENSEARCH_BULK_MAX_RETRIES if max_retries is None else max_retries
        pending_docs: List[Dict[str, Any]] = list(documents)
        client = self.get_client()

        for attempt in range(retries_limit + 1):
            # Build NDJSON payload lines: {index action}\n{doc}\n
            body_lines: List[str] = []
            for doc in pending_docs:
                doc_id = str(doc.get("id") or doc.get("url") or "")
                action: Dict[str, Any] = {"index": {"_index": index_name}}
                if doc_id:
                    action["index"]["_id"] = doc_id
                body_lines.append(json.dumps(action, ensure_ascii=False))
                body_lines.append(json.dumps(doc, ensure_ascii=False))
            ndjson_payload = "\n".join(body_lines) + "\n"

            try:
                kwargs: Dict[str, Any] = {"body": ndjson_payload}
                if refresh:
                    kwargs["refresh"] = "wait_for"
                resp = client.bulk(**kwargs)
            except Exception as exc:
                result.error_message = str(exc)
                if attempt < retries_limit:
                    result.retries_performed += 1
                    delay = compute_backoff_seconds(
                        attempt + 1,
                        base_seconds=self.settings.OPENSEARCH_BULK_BACKOFF_BASE_SECONDS,
                        max_seconds=self.settings.OPENSEARCH_BULK_BACKOFF_MAX_SECONDS,
                    )
                    logger.warning(
                        "OpenSearch bulk request error (attempt %d/%d, retry in %.2fs): %s",
                        attempt + 1, retries_limit + 1, delay, exc,
                    )
                    self._sleep(delay)
                    continue
                # Exhausted retries: classify all remaining docs as retriable failures
                for doc in pending_docs:
                    doc_id = str(doc.get("id") or doc.get("url") or "unknown")
                    result.retriable_failures.append(
                        BulkItemFailure(
                            doc_id=doc_id,
                            status=503,
                            error_type="connection_error",
                            reason=str(exc),
                            category="retriable",
                        )
                    )
                result.failed_count = (
                    len(result.retriable_failures)
                    + len(result.permanent_failures)
                    + len(result.version_conflicts)
                )
                result.used_backend = "unavailable"
                result.duration_ms = (time.perf_counter() - t0) * 1000.0
                self._cached_online = False
                self._last_online_check = time.monotonic()
                return result

            items = resp.get("items", []) if isinstance(resp, dict) else []
            retry_docs: List[Dict[str, Any]] = []
            round_retriable: List[BulkItemFailure] = []

            for idx, item in enumerate(items):
                op_result = item.get("index") or item.get("create") or item.get("update") or item.get("delete") or {}
                status_code = int(op_result.get("status", 500))
                doc_obj = pending_docs[idx] if idx < len(pending_docs) else {}
                doc_id = str(op_result.get("_id") or doc_obj.get("id") or doc_obj.get("url") or f"idx_{idx}")

                if 200 <= status_code < 300 and not op_result.get("error"):
                    result.success_count += 1
                    continue

                err_obj = op_result.get("error") or {}
                err_type = str(err_obj.get("type", "unknown_error")) if isinstance(err_obj, dict) else str(err_obj)
                err_reason = str(err_obj.get("reason", err_type)) if isinstance(err_obj, dict) else str(err_obj)
                category = classify_bulk_item_error(status_code, err_obj)
                failure = BulkItemFailure(
                    doc_id=doc_id,
                    status=status_code,
                    error_type=err_type,
                    reason=err_reason,
                    category=category,
                )

                if category == "conflict":
                    result.version_conflicts.append(failure)
                elif category == "permanent":
                    result.permanent_failures.append(failure)
                else:
                    round_retriable.append(failure)
                    if idx < len(pending_docs):
                        retry_docs.append(pending_docs[idx])

            if not retry_docs:
                # No transient failures left to retry
                break

            if attempt < retries_limit:
                result.retries_performed += 1
                pending_docs = retry_docs
                delay = compute_backoff_seconds(
                    attempt + 1,
                    base_seconds=self.settings.OPENSEARCH_BULK_BACKOFF_BASE_SECONDS,
                    max_seconds=self.settings.OPENSEARCH_BULK_BACKOFF_MAX_SECONDS,
                )
                logger.warning(
                    "Retrying %d retriable bulk item(s) (attempt %d/%d, delay %.2fs)",
                    len(retry_docs), attempt + 1, retries_limit + 1, delay,
                )
                self._sleep(delay)
            else:
                result.retriable_failures.extend(round_retriable)
                break

        result.failed_count = (
            len(result.retriable_failures)
            + len(result.permanent_failures)
            + len(result.version_conflicts)
        )
        result.duration_ms = (time.perf_counter() - t0) * 1000.0
        result.used_backend = "opensearch"
        return result

    def bulk_delete(self, index_name: str, doc_ids: List[str]) -> BulkIndexResult:
        """Delete tombstone document IDs from OpenSearch via _bulk API."""
        t0 = time.perf_counter()
        result = BulkIndexResult(index_name=index_name, total_docs=len(doc_ids))
        if not doc_ids:
            return result

        body_lines = [
            json.dumps({"delete": {"_index": index_name, "_id": str(did)}})
            for did in doc_ids
        ]
        ndjson_payload = "\n".join(body_lines) + "\n"
        try:
            resp = self.get_client().bulk(body=ndjson_payload)
            for item in resp.get("items", []):
                op = item.get("delete") or {}
                status_code = int(op.get("status", 500))
                did = str(op.get("_id") or "")
                # 404 on delete is idempotently treated as already absent
                if 200 <= status_code < 300 or status_code == 404:
                    result.success_count += 1
                else:
                    err = op.get("error") or {}
                    cat = classify_bulk_item_error(status_code, err)
                    failure = BulkItemFailure(
                        doc_id=did,
                        status=status_code,
                        error_type=str(err.get("type", "delete_error")) if isinstance(err, dict) else str(err),
                        reason=str(err.get("reason", "delete failed")) if isinstance(err, dict) else str(err),
                        category=cat,
                    )
                    if cat == "permanent":
                        result.permanent_failures.append(failure)
                    elif cat == "conflict":
                        result.version_conflicts.append(failure)
                    else:
                        result.retriable_failures.append(failure)
            result.failed_count = (
                len(result.retriable_failures)
                + len(result.permanent_failures)
                + len(result.version_conflicts)
            )
            result.used_backend = "opensearch"
        except Exception as exc:
            result.used_backend = "unavailable"
            result.error_message = str(exc)
            result.failed_count = len(doc_ids)
        result.duration_ms = (time.perf_counter() - t0) * 1000.0
        return result

    def get_cluster_overview(self) -> Dict[str, Any]:
        """
        Fetch real OpenSearch cluster, shard, JVM heap, and index storage metrics.
        Honestly reports available=False when OpenSearch is unreachable (no fake numbers).
        """
        if not self.is_reachable():
            return {
                "available": False,
                "status": "unreachable",
                "endpoint": self.settings.opensearch_url,
                "cluster_name": None,
                "active_indexes": None,
                "active_primary_shards": None,
                "active_replica_shards": None,
                "total_indexed_documents": None,
                "store_size_bytes": None,
                "primary_store_size_bytes": None,
                "jvm_heap_used_percent": None,
                "jvm_heap_used_bytes": None,
                "jvm_heap_max_bytes": None,
                "indexes": [],
            }

        try:
            client = self.get_client()
            health = client.cluster.health()
            stats = client.indices.stats(index="_all", metric="docs,store")
            indices_map = stats.get("indices", {})

            index_rows: List[Dict[str, Any]] = []
            total_docs = 0
            total_store = 0
            primary_store = 0
            for idx_name, idx_data in indices_map.items():
                if idx_name.startswith("."):
                    continue
                t_docs = int(idx_data.get("total", {}).get("docs", {}).get("count", 0))
                t_bytes = int(idx_data.get("total", {}).get("store", {}).get("size_in_bytes", 0))
                p_bytes = int(idx_data.get("primaries", {}).get("store", {}).get("size_in_bytes", 0))
                total_docs += t_docs
                total_store += t_bytes
                primary_store += p_bytes
                index_rows.append({
                    "index_name": idx_name,
                    "doc_count": t_docs,
                    "store_bytes": t_bytes,
                    "primary_store_bytes": p_bytes,
                })

            heap_pct = None
            heap_used = None
            heap_max = None
            try:
                node_stats = client.nodes.stats(metric="jvm")
                nodes = list(node_stats.get("nodes", {}).values())
                if nodes:
                    used_sum = sum(int(n.get("jvm", {}).get("mem", {}).get("heap_used_in_bytes", 0)) for n in nodes)
                    max_sum = sum(int(n.get("jvm", {}).get("mem", {}).get("heap_max_in_bytes", 0)) for n in nodes)
                    heap_used = used_sum
                    heap_max = max_sum
                    if max_sum > 0:
                        heap_pct = round((used_sum / max_sum) * 100.0, 2)
            except Exception:
                pass

            active_shards = int(health.get("active_shards", 0))
            active_primaries = int(health.get("active_primary_shards", 0))
            return {
                "available": True,
                "status": health.get("status", "unknown"),
                "endpoint": self.settings.opensearch_url,
                "cluster_name": health.get("cluster_name"),
                "number_of_nodes": health.get("number_of_nodes"),
                "active_indexes": len(index_rows),
                "active_primary_shards": active_primaries,
                "active_replica_shards": max(0, active_shards - active_primaries),
                "total_indexed_documents": total_docs,
                "store_size_bytes": total_store,
                "primary_store_size_bytes": primary_store,
                "replica_store_size_bytes": max(0, total_store - primary_store),
                "jvm_heap_used_percent": heap_pct,
                "jvm_heap_used_bytes": heap_used,
                "jvm_heap_max_bytes": heap_max,
                "indexes": sorted(index_rows, key=lambda r: r["index_name"]),
            }
        except Exception as exc:
            logger.warning("Failed to inspect OpenSearch cluster overview: %s", exc)
            return {
                "available": False,
                "status": "error",
                "error": str(exc),
                "endpoint": self.settings.opensearch_url,
            }


_client_manager_singleton: Optional[OpenSearchClientManager] = None


def get_client_manager() -> OpenSearchClientManager:
    global _client_manager_singleton
    if _client_manager_singleton is None:
        _client_manager_singleton = OpenSearchClientManager()
    return _client_manager_singleton
