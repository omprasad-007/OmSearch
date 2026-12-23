"""
OM Search — Phase 5 Index Recovery & Consistency Manager
Handles crash recovery, incomplete job/batch detection, retry scheduling,
DocumentRegistry <-> Search Index reconciliation, tombstone deletion flushing,
and controlled reindexing. Uses recoverable at-least-once semantics with
idempotent document IDs. Never wipes or rebuilds production index on startup.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.indexing.client_manager import OpenSearchClientManager, get_client_manager
from app.indexing.partition_manager import IndexPartitionManager
from app.repositories.database import (
    DocumentRegistry,
    DriveUploadBatch,
    HistoricalCapture,
    IndexingBatch,
    IndexingBatchStatus,
    IndexingJob,
    IndexingJobStatus,
    SourceType,
    get_db_manager,
)
from app.repositories.opensearch_repo import OpenSearchRepository, get_opensearch_repo
from app.schemas.document import DocumentModel

logger = logging.getLogger("om_indexing.recovery")


class IndexRecoveryManager:
    """
    Reconciles incomplete indexing state across PostgreSQL/SQLite, OpenSearch,
    and Google Drive without losing durable progress.
    """

    def __init__(
        self,
        os_repo: Optional[OpenSearchRepository] = None,
        client_manager: Optional[OpenSearchClientManager] = None,
        partition_manager: Optional[IndexPartitionManager] = None,
    ):
        self.db_mgr = get_db_manager()
        self.os_repo = os_repo or get_opensearch_repo()
        self.client_mgr = client_manager or get_client_manager()
        self.partition_mgr = partition_manager or IndexPartitionManager(client_manager=self.client_mgr)
        self.last_reconciliation_at: Optional[datetime] = None

    def recover_stale_batches_and_jobs(self, stale_minutes: int = 15) -> Dict[str, Any]:
        """
        Detect batches stuck in 'processing' (e.g. worker crash / Render restart)
        and reset them to 'pending' so they can be safely retried idempotently.
        """
        db = self.db_mgr.get_session()
        recovered_batches = 0
        recovered_jobs = 0
        try:
            now = datetime.now(timezone.utc)
            cutoff = now - timedelta(minutes=stale_minutes)

            processing_batches = (
                db.query(IndexingBatch)
                .filter(IndexingBatch.status == IndexingBatchStatus.PROCESSING)
                .all()
            )
            for b in processing_batches:
                updated = b.updated_at or b.created_at
                if updated and updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if updated and updated < cutoff:
                    b.status = IndexingBatchStatus.PENDING
                    b.error_summary = "Reset to pending after stale processing lease recovery."
                    b.updated_at = now
                    recovered_batches += 1

            running_jobs = (
                db.query(IndexingJob)
                .filter(IndexingJob.status == IndexingJobStatus.RUNNING)
                .all()
            )
            for j in running_jobs:
                updated = j.updated_at or j.created_at
                if updated and updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if updated and updated < cutoff:
                    j.status = IndexingJobStatus.FAILED
                    j.error_details_json = '{"reason": "Worker interrupted or exceeded stale timeout."}'
                    j.updated_at = now
                    recovered_jobs += 1

            if recovered_batches or recovered_jobs:
                db.commit()
                logger.info(
                    "Recovered %d stale indexing batch(es) and %d stale job(s).",
                    recovered_batches, recovered_jobs,
                )
            return {
                "recovered_batches": recovered_batches,
                "recovered_jobs": recovered_jobs,
            }
        except Exception as exc:
            db.rollback()
            logger.error("Error recovering stale batches/jobs: %s", exc)
            return {"recovered_batches": 0, "recovered_jobs": 0, "error": str(exc)}
        finally:
            db.close()

    def retry_batch(self, batch_id: str) -> Dict[str, Any]:
        """Re-queue a failed, partial_failed, or dead-letter batch for retry."""
        db = self.db_mgr.get_session()
        try:
            batch = db.query(IndexingBatch).filter(IndexingBatch.batch_id == batch_id).first()
            if not batch:
                return {"success": False, "error": f"Batch '{batch_id}' not found."}
            if batch.status == IndexingBatchStatus.COMPLETED:
                return {"success": True, "message": "Batch already completed.", "status": batch.status}
            batch.status = IndexingBatchStatus.PENDING
            batch.next_retry_at = datetime.now(timezone.utc)
            batch.updated_at = datetime.now(timezone.utc)
            batch.error_summary = None
            db.commit()
            return {"success": True, "batch_id": batch_id, "status": batch.status}
        except Exception as exc:
            db.rollback()
            return {"success": False, "error": str(exc)}
        finally:
            db.close()

    def reconcile_registry_and_tombstones(self, limit: int = 200) -> Dict[str, Any]:
        """
        Reconcile DocumentRegistry records whose index state is out of sync:
        - Re-indexes 'pending_index' and 'failed' rows from their active HistoricalCapture.
        - Propagates 'pending_delete' tombstone deletions to OpenSearch / fallback store.
        - Also surfaces Drive-archived batches whose indexing_status is still pending/failed.
        """
        db = self.db_mgr.get_session()
        reindexed = 0
        deleted = 0
        errors = 0
        drive_unindexed = 0
        try:
            now = datetime.now(timezone.utc)
            # 1. Re-index pending_index / failed documents
            pending_rows = (
                db.query(DocumentRegistry)
                .filter(
                    DocumentRegistry.is_deleted == 0,
                    DocumentRegistry.reconciliation_status.in_(["pending_index", "failed"]),
                )
                .limit(limit)
                .all()
            )
            models: List[DocumentModel] = []
            synced_rows: List[DocumentRegistry] = []
            for rec in pending_rows:
                capture = (
                    db.query(HistoricalCapture)
                    .filter(HistoricalCapture.capture_id == rec.active_capture_id)
                    .first()
                )
                if not capture:
                    continue
                content = capture.content or capture.snippet or ""
                models.append(
                    DocumentModel(
                        id=rec.doc_id,
                        url=rec.primary_url,
                        canonical_url=rec.canonical_url,
                        domain=rec.domain,
                        title=capture.title or rec.domain,
                        content=content,
                        snippet=capture.snippet or "",
                        language="en",
                        fetched_at=rec.live_fetched_at or now,
                        indexed_at=now,
                        content_hash=rec.current_content_hash or "",
                        http_status=capture.http_status or 200,
                        document_type=(
                            "archive_doc"
                            if rec.active_source_type == SourceType.ARCHIVE_IMPORTER
                            else "webpage"
                        ),
                        source_type=rec.active_source_type,
                        version_sequence=rec.version_sequence or 1,
                        pagerank=float(rec.quality_score or 0.0),
                        is_deleted=False,
                    )
                )
                synced_rows.append(rec)

            if models:
                try:
                    self.os_repo.index_documents_bulk(models)
                    for rec in synced_rows:
                        rec.reconciliation_status = "synced"
                        rec.indexed_at = now
                        reindexed += 1
                except Exception as exc:
                    errors += len(models)
                    logger.warning("Reconciliation bulk re-index error: %s", exc)

            # 2. Propagate tombstones (pending_delete)
            tombstones = (
                db.query(DocumentRegistry)
                .filter(
                    DocumentRegistry.is_deleted == 1,
                    DocumentRegistry.reconciliation_status == "pending_delete",
                )
                .limit(limit)
                .all()
            )
            if tombstones:
                doc_ids = [t.doc_id for t in tombstones]
                write_index = self.partition_mgr.get_write_index()
                if self.client_mgr.is_reachable():
                    del_res = self.client_mgr.bulk_delete(write_index, doc_ids)
                    if del_res.failed_count == 0:
                        for t in tombstones:
                            t.reconciliation_status = "deleted"
                            deleted += 1
                    else:
                        errors += del_res.failed_count
                else:
                    # Offline SQLite FTS5 deletion fallback
                    try:
                        fts_conn = self.os_repo._fts_repo._get_connection()
                        with fts_conn:
                            for did in doc_ids:
                                fts_conn.execute("DELETE FROM documents WHERE id = ?", (did,))
                        for t in tombstones:
                            t.reconciliation_status = "deleted"
                            deleted += 1
                    except Exception as exc:
                        errors += len(doc_ids)
                        logger.warning("Tombstone SQLite cleanup error: %s", exc)

            # 3. Count Drive-uploaded batches that still need indexing
            drive_unindexed = (
                db.query(DriveUploadBatch)
                .filter(
                    DriveUploadBatch.upload_status == "verified",
                    DriveUploadBatch.indexing_status.in_(["pending", "failed"]),
                )
                .count()
            )

            db.commit()
            self.last_reconciliation_at = now
            return {
                "status": "completed",
                "reindexed_documents": reindexed,
                "deleted_tombstones": deleted,
                "errors": errors,
                "drive_uploaded_unindexed_batches": drive_unindexed,
                "reconciled_at": now.isoformat(),
            }
        except Exception as exc:
            db.rollback()
            logger.error("Reconciliation error: %s", exc)
            return {"status": "failed", "error": str(exc)}
        finally:
            db.close()

    def get_recovery_summary(self) -> Dict[str, Any]:
        """Return honest counts of failed/incomplete work and last reconciliation timestamp."""
        db = self.db_mgr.get_session()
        try:
            failed_batches = (
                db.query(IndexingBatch)
                .filter(
                    IndexingBatch.status.in_([
                        IndexingBatchStatus.FAILED,
                        IndexingBatchStatus.PARTIAL_FAILED,
                        IndexingBatchStatus.DEAD_LETTER,
                    ])
                )
                .order_by(IndexingBatch.updated_at.desc())
                .limit(20)
                .all()
            )
            incomplete_jobs = (
                db.query(IndexingJob)
                .filter(
                    IndexingJob.status.in_([
                        IndexingJobStatus.PENDING,
                        IndexingJobStatus.RUNNING,
                        IndexingJobStatus.PARTIAL_FAILED,
                        IndexingJobStatus.FAILED,
                    ])
                )
                .count()
            )
            retry_total = sum(int(b.retry_count or 0) for b in failed_batches)
            return {
                "failed_batch_count": len(failed_batches),
                "incomplete_job_count": incomplete_jobs,
                "retry_operations_on_failed": retry_total,
                "last_reconciliation_at": (
                    self.last_reconciliation_at.isoformat() if self.last_reconciliation_at else None
                ),
                "recent_failed_batches": [
                    {
                        "batch_id": b.batch_id,
                        "job_id": b.job_id,
                        "status": b.status,
                        "document_count": b.document_count,
                        "failed_count": b.failed_count,
                        "retry_count": b.retry_count,
                        "error_summary": b.error_summary,
                        "updated_at": b.updated_at.isoformat() if b.updated_at else None,
                    }
                    for b in failed_batches
                ],
            }
        finally:
            db.close()
