"""
OM Search — Phase 5 Indexing Infrastructure Control Plane Router
Protected administrative endpoints for monitoring OpenSearch cluster/shard health,
indexing jobs/batches/partitions, pause/resume, recovery, reconciliation,
controlled zero-downtime reindexing, and bounded benchmarking.
"""
import hmac
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.indexing.benchmark import run_indexing_benchmark
from app.indexing.coordinator import get_indexing_coordinator
from app.repositories.database import IndexingBatch, IndexingJob, get_db_manager


def _verify_operator_token(
    x_operator_token: Optional[str] = Header(None, alias="X-Operator-Token"),
) -> str:
    settings = get_settings()
    if not x_operator_token or not hmac.compare_digest(x_operator_token, settings.OPERATOR_API_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized operator credentials: invalid or missing X-Operator-Token header",
        )
    return x_operator_token


router = APIRouter(
    prefix="/api/v1/indexing",
    tags=["Phase 5 Indexing Infrastructure"],
    dependencies=[Depends(_verify_operator_token)],
)


class ReindexRequest(BaseModel):
    source_index: Optional[str] = Field(None, description="Source index name (defaults to active write index)")
    target_index: Optional[str] = Field(None, description="Optional target versioned index name")
    switch_alias: bool = Field(True, description="Atomically switch search alias on zero-failure completion")
    confirm: bool = Field(False, description="Explicit confirmation required for reindex operation")


class BenchmarkRequest(BaseModel):
    doc_count: int = Field(1000, ge=100, le=5000, description="Bounded document count for API benchmark (use CLI for 10K-1M)")
    batch_size: int = Field(250, ge=50, le=1000)
    workers: int = Field(2, ge=1, le=4)


@router.get("/overview")
def get_indexing_overview() -> Dict[str, Any]:
    """Return real Phase 5 overview (index health, shards, jobs, metrics, recovery, storage)."""
    return get_indexing_coordinator().get_overview()


@router.get("/jobs")
def list_indexing_jobs(
    status_filter: Optional[str] = Query(None, alias="status"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> Dict[str, Any]:
    """List durable Phase 5 indexing jobs."""
    db = get_db_manager().get_session()
    try:
        q = db.query(IndexingJob)
        if status_filter:
            q = q.filter(IndexingJob.status == status_filter)
        total = q.count()
        rows = q.order_by(IndexingJob.id.desc()).offset(offset).limit(limit).all()
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "jobs": [
                {
                    "job_id": r.job_id,
                    "source_type": r.source_type,
                    "index_name": r.index_name,
                    "index_version": r.index_version,
                    "status": r.status,
                    "total_documents": r.total_documents,
                    "success_count": r.success_count,
                    "failed_count": r.failed_count,
                    "retriable_failed_count": r.retriable_failed_count,
                    "permanent_failed_count": r.permanent_failed_count,
                    "conflict_count": r.conflict_count,
                    "batch_count": r.batch_count,
                    "completed_batches": r.completed_batches,
                    "retry_count": r.retry_count,
                    "last_checkpoint": r.last_checkpoint,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                }
                for r in rows
            ],
        }
    finally:
        db.close()


@router.get("/batches")
def list_indexing_batches(
    job_id: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> Dict[str, Any]:
    """List durable Phase 5 bulk indexing batches."""
    db = get_db_manager().get_session()
    try:
        q = db.query(IndexingBatch)
        if job_id:
            q = q.filter(IndexingBatch.job_id == job_id)
        if status_filter:
            q = q.filter(IndexingBatch.status == status_filter)
        total = q.count()
        rows = q.order_by(IndexingBatch.id.desc()).offset(offset).limit(limit).all()
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "batches": [
                {
                    "batch_id": r.batch_id,
                    "job_id": r.job_id,
                    "source_type": r.source_type,
                    "index_name": r.index_name,
                    "document_count": r.document_count,
                    "payload_bytes": r.payload_bytes,
                    "success_count": r.success_count,
                    "failed_count": r.failed_count,
                    "retriable_count": r.retriable_count,
                    "permanent_count": r.permanent_count,
                    "conflict_count": r.conflict_count,
                    "status": r.status,
                    "retry_count": r.retry_count,
                    "duration_ms": r.duration_ms,
                    "checkpoint_ref": r.checkpoint_ref,
                    "error_summary": r.error_summary,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                }
                for r in rows
            ],
        }
    finally:
        db.close()


@router.get("/partitions")
def list_index_partitions() -> Dict[str, Any]:
    """Inspect registered index partitions and live OpenSearch cluster status."""
    coord = get_indexing_coordinator()
    return {
        "partitions": coord.partition_mgr.list_partitions(),
        "cluster": coord.client_mgr.get_cluster_overview(),
    }


@router.post("/pause")
def pause_indexing() -> Dict[str, Any]:
    """Pause bulk indexing without losing durable queue state."""
    coord = get_indexing_coordinator()
    coord.pause()
    return {"status": "PAUSED", "message": "Indexing paused. Pending batches remain durable."}


@router.post("/resume")
def resume_indexing() -> Dict[str, Any]:
    """Resume bulk indexing."""
    coord = get_indexing_coordinator()
    coord.resume()
    return {"status": "ACTIVE", "message": "Indexing resumed."}


@router.post("/batches/{batch_id}/retry")
def retry_indexing_batch(batch_id: str) -> Dict[str, Any]:
    """Re-queue a failed or partial-failed indexing batch."""
    res = get_indexing_coordinator().recovery_mgr.retry_batch(batch_id)
    if not res.get("success"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=res.get("error", "Retry failed"))
    return res


@router.post("/recover")
def recover_incomplete_indexing(stale_minutes: int = Query(15, ge=1, le=1440)) -> Dict[str, Any]:
    """Reset stale processing batches and interrupted jobs for safe retry."""
    return get_indexing_coordinator().recovery_mgr.recover_stale_batches_and_jobs(stale_minutes=stale_minutes)


@router.post("/reconcile")
def reconcile_index_state(limit: int = Query(200, ge=1, le=1000)) -> Dict[str, Any]:
    """Reconcile pending_index documents and pending_delete tombstones."""
    return get_indexing_coordinator().recovery_mgr.reconcile_registry_and_tombstones(limit=limit)


@router.post("/reindex")
def start_controlled_reindex(req: ReindexRequest) -> Dict[str, Any]:
    """Trigger a controlled zero-downtime OpenSearch _reindex (requires confirm=true)."""
    if not req.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Controlled reindex requires explicit confirm=true.",
        )
    coord = get_indexing_coordinator()
    if not coord.client_mgr.is_reachable():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OpenSearch is not reachable; cannot execute _reindex.",
        )
    source = req.source_index or coord.partition_mgr.get_write_index()
    try:
        return coord.partition_mgr.reindex_and_switch(
            source_index=source,
            target_index=req.target_index,
            confirm=True,
            switch_alias=req.switch_alias,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/benchmark")
def run_bounded_benchmark(req: BenchmarkRequest) -> Dict[str, Any]:
    """Run an isolated, bounded indexing benchmark (100-5000 docs) without touching production indexes."""
    return run_indexing_benchmark(
        doc_count=req.doc_count,
        batch_size=req.batch_size,
        workers=req.workers,
    )
