"""
OM Search — Phase 5 Payload-Aware Adaptive Batch Manager
Groups documents into bounded-count and bounded-byte bulk batches,
adapts batch sizes under pressure, persists durable IndexingBatch rows,
and records compact failure summaries without bloating Postgres with page bodies.
"""
import json
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.core.config import Settings, get_settings
from app.indexing.client_manager import BulkIndexResult
from app.repositories.database import IndexingBatch, IndexingBatchStatus, get_db_manager

logger = logging.getLogger("om_indexing.batches")

# OpenSearch bulk action envelope overhead estimate per doc in NDJSON bytes
_ACTION_ENVELOPE_BYTES = 96


@dataclass
class PreparedBatch:
    batch_id: str
    job_id: Optional[str]
    source_type: str
    index_name: str
    index_version: str
    documents: List[Dict[str, Any]]
    payload_bytes: int


def estimate_document_bytes(doc: Dict[str, Any]) -> int:
    """Estimate UTF-8 NDJSON payload bytes for a single document."""
    try:
        return len(json.dumps(doc, ensure_ascii=False).encode("utf-8")) + _ACTION_ENVELOPE_BYTES
    except Exception:
        return 1024


class BatchManager:
    """
    Splits incoming document streams into safe bulk requests bounded by BOTH
    document count and serialized byte size, with optional adaptive sizing.
    """

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.db_mgr = get_db_manager()
        self._lock = threading.Lock()
        self._effective_max_docs = max(1, self.settings.OPENSEARCH_BULK_MAX_DOCS)
        self._min_docs = max(1, min(25, self._effective_max_docs // 2 or 1))

    @property
    def effective_max_docs(self) -> int:
        with self._lock:
            return self._effective_max_docs

    def adapt_batch_size(self, latency_ms: float, failed_ratio: float) -> int:
        """
        Adapt target bulk batch size based on observed latency and rejection/error rate.
        Shrinks aggressively on slow/failing bulks and recovers gradually when healthy.
        """
        if not self.settings.INDEXING_ADAPTIVE_BATCHING:
            return self.effective_max_docs
        with self._lock:
            max_cap = max(1, self.settings.OPENSEARCH_BULK_MAX_DOCS)
            if failed_ratio > 0.1 or latency_ms > 2000.0:
                self._effective_max_docs = max(self._min_docs, int(self._effective_max_docs * 0.6))
            elif failed_ratio == 0.0 and latency_ms < 400.0:
                self._effective_max_docs = min(max_cap, max(self._effective_max_docs + 1, int(self._effective_max_docs * 1.15)))
            return self._effective_max_docs

    def split_into_batches(
        self,
        documents: List[Dict[str, Any]],
        index_name: str,
        source_type: str = "unified_stream",
        job_id: Optional[str] = None,
        index_version: str = "v2",
        max_docs: Optional[int] = None,
        max_bytes: Optional[int] = None,
    ) -> List[PreparedBatch]:
        """Partition documents into bounded PreparedBatch objects."""
        if not documents:
            return []

        doc_cap = max(1, max_docs if max_docs is not None else self.effective_max_docs)
        byte_cap = max(1024, max_bytes if max_bytes is not None else self.settings.OPENSEARCH_BULK_MAX_BYTES)

        batches: List[PreparedBatch] = []
        current_docs: List[Dict[str, Any]] = []
        current_bytes = 0

        for doc in documents:
            doc_bytes = estimate_document_bytes(doc)
            # Flush before exceeding either cap (always allow a single oversized doc in its own batch)
            if current_docs and (len(current_docs) >= doc_cap or (current_bytes + doc_bytes) > byte_cap):
                batches.append(
                    PreparedBatch(
                        batch_id=f"idxb_{uuid.uuid4().hex[:14]}",
                        job_id=job_id,
                        source_type=source_type,
                        index_name=index_name,
                        index_version=index_version,
                        documents=current_docs,
                        payload_bytes=current_bytes,
                    )
                )
                current_docs = []
                current_bytes = 0

            current_docs.append(doc)
            current_bytes += doc_bytes

        if current_docs:
            batches.append(
                PreparedBatch(
                    batch_id=f"idxb_{uuid.uuid4().hex[:14]}",
                    job_id=job_id,
                    source_type=source_type,
                    index_name=index_name,
                    index_version=index_version,
                    documents=current_docs,
                    payload_bytes=current_bytes,
                )
            )
        return batches

    def persist_batch_start(self, batch: PreparedBatch, checkpoint_ref: Optional[str] = None) -> IndexingBatch:
        """Persist a durable IndexingBatch row before sending the bulk request."""
        db = self.db_mgr.get_session()
        try:
            now = datetime.now(timezone.utc)
            row = IndexingBatch(
                batch_id=batch.batch_id,
                job_id=batch.job_id,
                source_type=batch.source_type,
                index_name=batch.index_name,
                index_version=batch.index_version,
                document_count=len(batch.documents),
                payload_bytes=batch.payload_bytes,
                status=IndexingBatchStatus.PROCESSING,
                max_retries=self.settings.OPENSEARCH_BULK_MAX_RETRIES,
                checkpoint_ref=checkpoint_ref or batch.batch_id,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return row
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def record_batch_result(self, batch_id: str, result: BulkIndexResult) -> Optional[str]:
        """Update durable IndexingBatch metadata from a BulkIndexResult."""
        db = self.db_mgr.get_session()
        try:
            row = db.query(IndexingBatch).filter(IndexingBatch.batch_id == batch_id).first()
            if not row:
                return None

            now = datetime.now(timezone.utc)
            row.success_count = result.success_count
            row.failed_count = result.failed_count
            row.retriable_count = len(result.retriable_failures)
            row.permanent_count = len(result.permanent_failures)
            row.conflict_count = len(result.version_conflicts)
            row.retry_count = (row.retry_count or 0) + result.retries_performed
            row.duration_ms = round(result.duration_ms, 2)
            row.updated_at = now

            compact_failures = [
                f.to_compact_dict()
                for f in (result.retriable_failures + result.permanent_failures + result.version_conflicts)[:50]
            ]
            row.failed_docs_json = json.dumps(compact_failures) if compact_failures else None

            if result.failed_count == 0:
                row.status = IndexingBatchStatus.COMPLETED
                row.completed_at = now
                row.error_summary = None
            elif result.success_count > 0:
                row.status = IndexingBatchStatus.PARTIAL_FAILED
                row.error_summary = result.error_message or f"{result.failed_count} item(s) failed in bulk request."
            elif result.retriable_failures and row.retry_count < row.max_retries:
                row.status = IndexingBatchStatus.FAILED
                row.next_retry_at = now + timedelta(seconds=min(300, 10 * (2 ** min(row.retry_count, 5))))
                row.error_summary = result.error_message or f"{len(result.retriable_failures)} retriable failure(s)."
            else:
                row.status = IndexingBatchStatus.DEAD_LETTER if result.permanent_failures else IndexingBatchStatus.FAILED
                row.error_summary = result.error_message or f"Batch failed ({result.failed_count} item(s))."

            db.commit()
            return row.status
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()
