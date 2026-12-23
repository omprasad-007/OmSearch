"""
OM Search — Phase 5 Massive-Scale Indexing Infrastructure Package.
Provides modular, testable, bounded-memory components for:
- OpenSearch pooled bulk indexing with per-item partial failure inspection
- Payload-aware adaptive batching with durable batch metadata
- Versioned index partitioning and zero-downtime alias switching
- Recoverable at-least-once indexing jobs, retries, and reconciliation
- Real measured throughput, latency, and storage telemetry
"""
from app.indexing.client_manager import BulkIndexResult, BulkItemFailure, OpenSearchClientManager, get_client_manager
from app.indexing.batch_manager import BatchManager, PreparedBatch
from app.indexing.partition_manager import IndexPartitionManager
from app.indexing.metrics import IndexMetricsService, get_index_metrics_service
from app.indexing.recovery_manager import IndexRecoveryManager
from app.indexing.coordinator import IndexingCoordinator, get_indexing_coordinator

__all__ = [
    "BulkIndexResult",
    "BulkItemFailure",
    "OpenSearchClientManager",
    "get_client_manager",
    "BatchManager",
    "PreparedBatch",
    "IndexPartitionManager",
    "IndexMetricsService",
    "get_index_metrics_service",
    "IndexRecoveryManager",
    "IndexingCoordinator",
    "get_indexing_coordinator",
]
