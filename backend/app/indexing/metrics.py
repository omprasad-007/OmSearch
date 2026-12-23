"""
OM Search — Phase 5 Index Metrics Service
Collects strictly real, measured metrics: throughput, bulk latency percentiles
(avg/p50/p95/p99), failure/retry totals, queue depth, spool bytes, and real
database document size distributions. Unavailable OS metrics are reported as None.
"""
import os
import statistics
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from app.core.config import Settings, get_settings
from app.repositories.database import (
    DriveUploadBatch,
    IndexingBatch,
    IndexingBatchStatus,
    IndexingJob,
    IndexingJobStatus,
    get_db_manager,
)
from app.repositories.sqlite_fts_repo import get_sqlite_fts_repo

try:
    import psutil  # type: ignore
    _HAS_PSUTIL = True
except ImportError:
    psutil = None
    _HAS_PSUTIL = False


class IndexMetricsService:
    """Thread-safe rolling metrics tracker + live DB storage stats."""

    def __init__(self, settings: Optional[Settings] = None, window_size: int = 500):
        self.settings = settings or get_settings()
        self._lock = threading.Lock()
        self._latencies_ms: Deque[float] = deque(maxlen=window_size)
        self._events: Deque[tuple[float, int, int, int]] = deque(maxlen=window_size)
        # Tuple: (monotonic_ts, success_docs, failed_docs, retries)
        self._total_success = 0
        self._total_failed = 0
        self._total_retries = 0
        self._started_at = time.monotonic()

    def record_bulk(
        self,
        success_docs: int,
        failed_docs: int,
        retries: int,
        latency_ms: float,
    ) -> None:
        with self._lock:
            self._latencies_ms.append(float(latency_ms))
            self._events.append((time.monotonic(), int(success_docs), int(failed_docs), int(retries)))
            self._total_success += int(success_docs)
            self._total_failed += int(failed_docs)
            self._total_retries += int(retries)

    def get_rolling_performance(self) -> Dict[str, Any]:
        with self._lock:
            latencies = sorted(self._latencies_ms)
            events = list(self._events)
            total_s = self._total_success
            total_f = self._total_failed
            total_r = self._total_retries

        if latencies:
            avg_lat = round(statistics.mean(latencies), 2)
            p50 = round(latencies[int(len(latencies) * 0.50)], 2)
            p95 = round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))], 2)
            p99 = round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.99))], 2)
        else:
            avg_lat = p50 = p95 = p99 = None

        docs_per_sec = 0.0
        if len(events) >= 2:
            span = max(0.001, events[-1][0] - events[0][0])
            docs_per_sec = round(sum(e[1] for e in events) / span, 2)
        elif events and total_s > 0:
            span = max(0.001, time.monotonic() - self._started_at)
            docs_per_sec = round(total_s / span, 2)

        return {
            "total_indexed_in_process": total_s,
            "total_failed_in_process": total_f,
            "total_retries_in_process": total_r,
            "docs_per_second": docs_per_sec,
            "bulk_latency_avg_ms": avg_lat,
            "bulk_latency_p50_ms": p50,
            "bulk_latency_p95_ms": p95,
            "bulk_latency_p99_ms": p99,
            "samples": len(latencies),
        }

    def get_process_resources(self) -> Dict[str, Any]:
        """Return real process CPU/memory if psutil is installed; otherwise report unavailable honestly."""
        if _HAS_PSUTIL:
            try:
                proc = psutil.Process(os.getpid())
                mem_info = proc.memory_info()
                return {
                    "available": True,
                    "memory_rss_bytes": int(mem_info.rss),
                    "memory_rss_mb": round(mem_info.rss / (1024 * 1024), 2),
                    "memory_percent": round(proc.memory_percent(), 2),
                    "cpu_percent": round(proc.cpu_percent(interval=None), 2),
                }
            except Exception:
                pass
        return {
            "available": False,
            "memory_rss_bytes": None,
            "memory_rss_mb": None,
            "memory_percent": None,
            "cpu_percent": None,
            "note": "Install psutil for live process CPU/RAM telemetry.",
        }

    def get_storage_and_doc_stats(self) -> Dict[str, Any]:
        """Measure actual SQLite FTS5 file size, temp spool usage, and document text length distribution."""
        spool_dir = Path(self.settings.GOOGLE_DRIVE_TEMP_DIR)
        spool_bytes = 0
        spool_files = 0
        if spool_dir.exists():
            for f in spool_dir.glob("*"):
                if f.is_file():
                    spool_files += 1
                    spool_bytes += f.stat().st_size

        fts_db_bytes = None
        doc_count = 0
        avg_chars = None
        median_chars = None
        p95_chars = None
        try:
            fts_repo = get_sqlite_fts_repo()
            if fts_repo.db_path.exists():
                fts_db_bytes = fts_repo.db_path.stat().st_size
            conn = fts_repo._get_connection()
            row = conn.execute("SELECT COUNT(*), AVG(LENGTH(content)) FROM documents;").fetchone()
            if row:
                doc_count = int(row[0] or 0)
                avg_chars = round(float(row[1]), 1) if row[1] is not None else None
            # Sample up to 2000 rows for median/p95 without loading entire corpus into RAM
            lengths = [
                int(r[0] or 0)
                for r in conn.execute("SELECT LENGTH(content) FROM documents LIMIT 2000;").fetchall()
            ]
            if lengths:
                lengths.sort()
                median_chars = lengths[len(lengths) // 2]
                p95_chars = lengths[min(len(lengths) - 1, int(len(lengths) * 0.95))]
        except Exception:
            pass

        return {
            "sqlite_fts_documents": doc_count,
            "sqlite_fts_db_bytes": fts_db_bytes,
            "avg_content_chars": avg_chars,
            "median_content_chars_sample": median_chars,
            "p95_content_chars_sample": p95_chars,
            "temp_spool_bytes": spool_bytes,
            "temp_spool_files": spool_files,
            "opensearch_storage_budget_bytes": self.settings.OPENSEARCH_STORAGE_BUDGET_BYTES,
        }

    def get_db_job_summary(self) -> Dict[str, Any]:
        """Query durable DB counts for indexing jobs, batches, and Drive upload backlog."""
        db = get_db_manager().get_session()
        try:
            total_jobs = db.query(IndexingJob).count()
            running_jobs = db.query(IndexingJob).filter(IndexingJob.status == IndexingJobStatus.RUNNING).count()
            incomplete_jobs = db.query(IndexingJob).filter(
                IndexingJob.status.in_([
                    IndexingJobStatus.PENDING,
                    IndexingJobStatus.RUNNING,
                    IndexingJobStatus.PARTIAL_FAILED,
                    IndexingJobStatus.FAILED,
                ])
            ).count()

            pending_batches = db.query(IndexingBatch).filter(IndexingBatch.status == IndexingBatchStatus.PENDING).count()
            completed_batches = db.query(IndexingBatch).filter(IndexingBatch.status == IndexingBatchStatus.COMPLETED).count()
            failed_batches = db.query(IndexingBatch).filter(
                IndexingBatch.status.in_([
                    IndexingBatchStatus.FAILED,
                    IndexingBatchStatus.PARTIAL_FAILED,
                    IndexingBatchStatus.DEAD_LETTER,
                ])
            ).count()

            last_job = (
                db.query(IndexingJob)
                .filter(IndexingJob.last_checkpoint.isnot(None))
                .order_by(IndexingJob.updated_at.desc())
                .first()
            )
            upload_backlog = db.query(DriveUploadBatch).filter(
                DriveUploadBatch.upload_status.in_(["pending", "uploading", "failed"])
            ).count()

            return {
                "total_jobs": total_jobs,
                "running_jobs": running_jobs,
                "incomplete_jobs": incomplete_jobs,
                "pending_batches": pending_batches,
                "completed_batches": completed_batches,
                "failed_batches": failed_batches,
                "upload_backlog": upload_backlog,
                "last_checkpoint": last_job.last_checkpoint if last_job else None,
                "last_checkpoint_at": last_job.updated_at.isoformat() if (last_job and last_job.updated_at) else None,
            }
        finally:
            db.close()


_metrics_singleton: Optional[IndexMetricsService] = None


def get_index_metrics_service() -> IndexMetricsService:
    global _metrics_singleton
    if _metrics_singleton is None:
        _metrics_singleton = IndexMetricsService()
    return _metrics_singleton
