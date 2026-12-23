"""
OM Search — Phase 5 Indexing Coordinator
Coordinates validated document batches through bounded worker concurrency,
payload-aware batching, backpressure throttling, durable PostgreSQL/SQLite
job & batch state, OpenSearch bulk indexing (with offline FTS5 fallback),
pause/resume controls, and graceful worker shutdown.
"""
import concurrent.futures
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.core.config import Settings, get_settings
from app.indexing.batch_manager import BatchManager, PreparedBatch
from app.indexing.client_manager import BulkIndexResult, OpenSearchClientManager, get_client_manager
from app.indexing.metrics import IndexMetricsService, get_index_metrics_service
from app.indexing.partition_manager import IndexPartitionManager
from app.indexing.recovery_manager import IndexRecoveryManager
from app.ingestion.backpressure import BackpressureMonitor
from app.repositories.database import IndexingJob, IndexingJobStatus, get_db_manager
from app.repositories.opensearch_repo import OpenSearchRepository, get_opensearch_repo
from app.schemas.document import DocumentModel

logger = logging.getLogger("om_indexing.coordinator")


class IndexingCoordinator:
    """
    Bounded, resumable bulk indexing orchestrator sitting behind the Unified
    Ingestion Coordinator and SharedIndexingGateway.
    """

    def __init__(
        self,
        settings: Optional[Settings] = None,
        client_manager: Optional[OpenSearchClientManager] = None,
        batch_manager: Optional[BatchManager] = None,
        partition_manager: Optional[IndexPartitionManager] = None,
        recovery_manager: Optional[IndexRecoveryManager] = None,
        metrics_service: Optional[IndexMetricsService] = None,
        backpressure: Optional[BackpressureMonitor] = None,
        os_repo: Optional[OpenSearchRepository] = None,
    ):
        self.settings = settings or get_settings()
        self.client_mgr = client_manager or get_client_manager()
        self.batch_mgr = batch_manager or BatchManager(settings=self.settings)
        self.partition_mgr = partition_manager or IndexPartitionManager(
            settings=self.settings, client_manager=self.client_mgr
        )
        self.os_repo = os_repo or get_opensearch_repo()
        self.recovery_mgr = recovery_manager or IndexRecoveryManager(
            os_repo=self.os_repo,
            client_manager=self.client_mgr,
            partition_manager=self.partition_mgr,
        )
        self.metrics = metrics_service or get_index_metrics_service()
        self.backpressure = backpressure or BackpressureMonitor()
        self.db_mgr = get_db_manager()

        self._lock = threading.Lock()
        self._paused = False
        self._shutdown_requested = False
        self._active_workers = 0
        self._inflight_semaphore = threading.BoundedSemaphore(max(1, self.settings.OPENSEARCH_BULK_MAX_INFLIGHT))

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def active_workers(self) -> int:
        with self._lock:
            return self._active_workers

    def pause(self) -> None:
        with self._lock:
            self._paused = True
        logger.warning("Phase 5 IndexingCoordinator paused; pending jobs remain durable.")

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            self._shutdown_requested = False
        logger.info("Phase 5 IndexingCoordinator resumed.")

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown_requested = True
        logger.info("Phase 5 IndexingCoordinator shutdown requested; draining active batches.")

    def _create_or_get_job(
        self,
        source_type: str,
        index_name: str,
        total_documents: int,
        batch_count: int,
        idempotency_key: Optional[str] = None,
    ) -> tuple[IndexingJob, bool]:
        """Idempotently create an IndexingJob row. Returns (job, is_duplicate)."""
        db = self.db_mgr.get_session()
        try:
            if idempotency_key:
                existing = db.query(IndexingJob).filter(IndexingJob.idempotency_key == idempotency_key).first()
                if existing:
                    return existing, True

            now = datetime.now(timezone.utc)
            job = IndexingJob(
                job_id=f"idxj_{uuid.uuid4().hex[:14]}",
                idempotency_key=idempotency_key,
                source_type=source_type,
                index_name=index_name,
                index_version="v2",
                status=IndexingJobStatus.PAUSED if self.is_paused else IndexingJobStatus.RUNNING,
                total_documents=total_documents,
                batch_count=batch_count,
                config_json=json.dumps({
                    "max_docs_per_batch": self.batch_mgr.effective_max_docs,
                    "max_bytes_per_batch": self.settings.OPENSEARCH_BULK_MAX_BYTES,
                    "worker_count": self.settings.INDEXING_WORKER_COUNT,
                }),
                created_at=now,
                updated_at=now,
            )
            db.add(job)
            db.commit()
            db.refresh(job)
            return job, False
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _execute_batch(self, batch: PreparedBatch) -> BulkIndexResult:
        """Execute a single PreparedBatch with bounded in-flight semaphore & backpressure tracking."""
        self.batch_mgr.persist_batch_start(batch)

        with self._inflight_semaphore:
            with self._lock:
                self._active_workers += 1
            try:
                if self.client_mgr.is_reachable():
                    result = self.client_mgr.bulk_index(
                        index_name=batch.index_name,
                        documents=batch.documents,
                    )
                else:
                    # Honest fallback: write directly to SQLite FTS5 when OpenSearch is offline
                    import time
                    t0 = time.perf_counter()
                    models_count = self.os_repo._fts_repo.index_documents_bulk(batch.documents)
                    duration_ms = (time.perf_counter() - t0) * 1000.0
                    result = BulkIndexResult(
                        index_name="sqlite_fts5_fallback",
                        total_docs=len(batch.documents),
                        success_count=models_count,
                        failed_count=max(0, len(batch.documents) - models_count),
                        duration_ms=duration_ms,
                        used_backend="sqlite_fts5_fallback",
                    )

                self.batch_mgr.record_batch_result(batch.batch_id, result)
                failed_ratio = result.failed_count / max(1, result.total_docs)
                self.backpressure.record_operation_latency("opensearch", result.duration_ms)
                self.batch_mgr.adapt_batch_size(result.duration_ms, failed_ratio)
                self.metrics.record_bulk(
                    success_docs=result.success_count,
                    failed_docs=result.failed_count,
                    retries=result.retries_performed,
                    latency_ms=result.duration_ms,
                )
                return result
            finally:
                with self._lock:
                    self._active_workers -= 1

    def index_documents(
        self,
        documents: List[Dict[str, Any] | DocumentModel],
        source_type: str = "unified_stream",
        index_name: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        max_workers: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Validate, batch, and bulk-index documents using bounded concurrency.
        Guarantees durable job/batch tracking and partial-failure reporting.
        """
        normalized_docs: List[Dict[str, Any]] = []
        for d in documents:
            if isinstance(d, DocumentModel):
                normalized_docs.append(d.to_opensearch_dict())
            elif isinstance(d, dict):
                normalized_docs.append(d)

        if not normalized_docs:
            return {"status": "empty", "total_documents": 0, "success_count": 0, "failed_count": 0}

        target_index = index_name or self.partition_mgr.get_write_index()
        batches = self.batch_mgr.split_into_batches(
            documents=normalized_docs,
            index_name=target_index,
            source_type=source_type,
        )

        job, is_duplicate = self._create_or_get_job(
            source_type=source_type,
            index_name=target_index,
            total_documents=len(normalized_docs),
            batch_count=len(batches),
            idempotency_key=idempotency_key,
        )
        if is_duplicate:
            return {
                "job_id": job.job_id,
                "status": "duplicate_ignored",
                "existing_status": job.status,
                "total_documents": job.total_documents,
            }

        for b in batches:
            b.job_id = job.job_id

        if self.is_paused or self._shutdown_requested:
            for b in batches:
                db = self.db_mgr.get_session()
                try:
                    from app.repositories.database import IndexingBatch, IndexingBatchStatus
                    now = datetime.now(timezone.utc)
                    db.add(
                        IndexingBatch(
                            batch_id=b.batch_id,
                            job_id=job.job_id,
                            source_type=b.source_type,
                            index_name=b.index_name,
                            index_version=b.index_version,
                            document_count=len(b.documents),
                            payload_bytes=b.payload_bytes,
                            status=IndexingBatchStatus.PENDING,
                            max_retries=self.settings.OPENSEARCH_BULK_MAX_RETRIES,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    db.commit()
                finally:
                    db.close()
            return {
                "job_id": job.job_id,
                "status": IndexingJobStatus.PAUSED,
                "total_documents": len(normalized_docs),
                "batch_count": len(batches),
                "success_count": 0,
                "failed_count": 0,
            }

        base_workers = max(1, max_workers or self.settings.INDEXING_WORKER_COUNT)
        effective_workers = min(
            len(batches),
            self.backpressure.get_adjusted_concurrency(base_workers),
        )

        success_total = 0
        failed_total = 0
        retriable_total = 0
        permanent_total = 0
        conflict_total = 0
        retry_total = 0
        completed_batches = 0
        last_checkpoint = None
        used_backends: set[str] = set()

        with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as executor:
            future_map = {executor.submit(self._execute_batch, b): b for b in batches}
            for fut in concurrent.futures.as_completed(future_map):
                batch = future_map[fut]
                res = fut.result()
                success_total += res.success_count
                failed_total += res.failed_count
                retriable_total += len(res.retriable_failures)
                permanent_total += len(res.permanent_failures)
                conflict_total += len(res.version_conflicts)
                retry_total += res.retries_performed
                completed_batches += 1
                last_checkpoint = batch.batch_id
                used_backends.add(res.used_backend)

        if failed_total == 0:
            final_status = IndexingJobStatus.COMPLETED
        elif success_total > 0:
            final_status = IndexingJobStatus.PARTIAL_FAILED
        else:
            final_status = IndexingJobStatus.FAILED

        db = self.db_mgr.get_session()
        try:
            job_row = db.query(IndexingJob).filter(IndexingJob.job_id == job.job_id).first()
            if job_row:
                now = datetime.now(timezone.utc)
                job_row.status = final_status
                job_row.success_count = success_total
                job_row.failed_count = failed_total
                job_row.retriable_failed_count = retriable_total
                job_row.permanent_failed_count = permanent_total
                job_row.conflict_count = conflict_total
                job_row.completed_batches = completed_batches
                job_row.retry_count = retry_total
                job_row.last_checkpoint = last_checkpoint
                job_row.updated_at = now
                job_row.finished_at = now
                db.commit()
        finally:
            db.close()

        return {
            "job_id": job.job_id,
            "index_name": target_index,
            "status": final_status,
            "used_backends": sorted(used_backends),
            "total_documents": len(normalized_docs),
            "batch_count": len(batches),
            "completed_batches": completed_batches,
            "success_count": success_total,
            "failed_count": failed_total,
            "retriable_failed_count": retriable_total,
            "permanent_failed_count": permanent_total,
            "conflict_count": conflict_total,
            "retry_count": retry_total,
            "effective_workers": effective_workers,
            "last_checkpoint": last_checkpoint,
        }

    def get_overview(self) -> Dict[str, Any]:
        """Compile real Phase 5 operational overview (no fabricated/demo values)."""
        cluster = self.client_mgr.get_cluster_overview()
        db_jobs = self.metrics.get_db_job_summary()
        perf = self.metrics.get_rolling_performance()
        resources = self.metrics.get_process_resources()
        storage = self.metrics.get_storage_and_doc_stats()
        recovery = self.recovery_mgr.get_recovery_summary()
        partitions = self.partition_mgr.list_partitions()

        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "indexing_status": "PAUSED" if self.is_paused else "ACTIVE",
            "active_workers": self.active_workers,
            "configured_workers": self.settings.INDEXING_WORKER_COUNT,
            "effective_max_batch_docs": self.batch_mgr.effective_max_docs,
            "max_batch_bytes": self.settings.OPENSEARCH_BULK_MAX_BYTES,
            "max_inflight_batches": self.settings.OPENSEARCH_BULK_MAX_INFLIGHT,
            "index_overview": cluster,
            "ingestion": db_jobs,
            "performance": perf,
            "resources": resources,
            "storage": storage,
            "backpressure": self.backpressure.get_metrics(),
            "recovery": recovery,
            "partitions": partitions,
        }


_coordinator_singleton: Optional[IndexingCoordinator] = None


def get_indexing_coordinator() -> IndexingCoordinator:
    global _coordinator_singleton
    if _coordinator_singleton is None:
        _coordinator_singleton = IndexingCoordinator()
    return _coordinator_singleton
