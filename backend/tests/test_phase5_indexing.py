from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.core.config import Settings
from app.indexing.batch_manager import BatchManager
from app.indexing.benchmark import run_indexing_benchmark
from app.indexing.client_manager import OpenSearchClientManager, compute_backoff_seconds
from app.indexing.coordinator import IndexingCoordinator
from app.indexing.partition_manager import IndexPartitionManager
from app.indexing.recovery_manager import IndexRecoveryManager
from app.ingestion.identity_service import DocumentIdentityService
from app.repositories.database import (
    DocumentRegistry,
    IndexingBatch,
    IndexingBatchStatus,
    IndexingJob,
    IndexingJobStatus,
    SourceType,
    get_db_manager,
)
from app.repositories.opensearch_mapping import build_index_mapping, validate_index_mapping


def test_mapping_v2_validation_and_config():
    mapping = build_index_mapping(number_of_shards=3, number_of_replicas=1, refresh_interval="5s")
    valid, errors = validate_index_mapping(mapping)
    assert valid is True
    assert errors == []
    assert mapping["settings"]["index"]["number_of_shards"] == 3
    assert mapping["settings"]["index"]["number_of_replicas"] == 1
    assert mapping["settings"]["index"]["refresh_interval"] == "5s"

    bad_valid, bad_errors = validate_index_mapping({"mappings": {"properties": {"id": {"type": "text"}}}})
    assert bad_valid is False
    assert len(bad_errors) >= 2


def test_batch_manager_splits_by_count_bytes_and_adapts():
    settings = Settings(OPENSEARCH_BULK_MAX_DOCS=50, OPENSEARCH_BULK_MAX_BYTES=2000, INDEXING_ADAPTIVE_BATCHING=True)
    bm = BatchManager(settings=settings)
    docs = [{"id": f"d{i}", "url": f"https://ex.org/{i}", "content": "x" * 600} for i in range(10)]
    batches = bm.split_into_batches(docs, index_name="om_documents_v2", max_docs=10, max_bytes=2000)
    assert len(batches) > 1
    assert sum(len(b.documents) for b in batches) == 10
    assert all(b.payload_bytes <= 2000 or len(b.documents) == 1 for b in batches)

    initial = bm.effective_max_docs
    shrunk = bm.adapt_batch_size(latency_ms=3500.0, failed_ratio=0.25)
    assert shrunk < initial
    grown = bm.adapt_batch_size(latency_ms=50.0, failed_ratio=0.0)
    assert grown >= shrunk


def test_client_manager_partial_bulk_retry_permanent_and_conflict():
    mock_client = MagicMock()
    sleeps = []
    # Attempt 1: d1 ok, d2 retriable 429, d3 permanent 400 mapping error, d4 409 conflict
    mock_client.bulk.side_effect = [
        {
            "errors": True,
            "items": [
                {"index": {"_id": "d1", "status": 201}},
                {"index": {"_id": "d2", "status": 429, "error": {"type": "es_rejected_execution_exception", "reason": "queue full"}}},
                {"index": {"_id": "d3", "status": 400, "error": {"type": "mapper_parsing_exception", "reason": "bad date"}}},
                {"index": {"_id": "d4", "status": 409, "error": {"type": "version_conflict_engine_exception", "reason": "conflict"}}},
            ],
        },
        # Attempt 2: only d2 should be retried and succeeds
        {
            "errors": False,
            "items": [
                {"index": {"_id": "d2", "status": 200}},
            ],
        },
    ]

    settings = Settings(OPENSEARCH_BULK_MAX_RETRIES=2)
    cm = OpenSearchClientManager(settings=settings, client=mock_client, sleep_fn=sleeps.append)
    docs = [{"id": f"d{i}", "title": f"T{i}"} for i in range(1, 5)]
    res = cm.bulk_index("om_documents_v2", docs)

    assert res.success_count == 2  # d1 + d2
    assert len(res.permanent_failures) == 1 and res.permanent_failures[0].doc_id == "d3"
    assert len(res.version_conflicts) == 1 and res.version_conflicts[0].doc_id == "d4"
    assert len(res.retriable_failures) == 0
    assert res.retries_performed == 1
    assert len(sleeps) == 1
    assert mock_client.bulk.call_count == 2

    delay = compute_backoff_seconds(2, base_seconds=0.5, max_seconds=5.0, jitter_fn=lambda a, b: b)
    assert delay == 1.0


def test_client_manager_unreachable_handles_gracefully():
    mock_client = MagicMock()
    mock_client.bulk.side_effect = ConnectionError("OpenSearch down")
    settings = Settings(OPENSEARCH_BULK_MAX_RETRIES=1)
    cm = OpenSearchClientManager(settings=settings, client=mock_client, sleep_fn=lambda _: None)
    res = cm.bulk_index("om_documents_v2", [{"id": "d1", "title": "T1"}])
    assert res.used_backend == "unavailable"
    assert res.success_count == 0
    assert res.failed_count == 1
    assert len(res.retriable_failures) == 1


def test_partition_manager_versioning_atomic_alias_switch_and_safe_delete():
    mock_client = MagicMock()
    existing_indices = {"om_test_p5_v1"}
    mock_client.indices.exists.side_effect = lambda index: index in existing_indices
    mock_client.indices.create.side_effect = lambda index, body: existing_indices.add(index)
    mock_client.indices.get_alias.side_effect = lambda name=None, index=None: (
        {idx: {"aliases": {"om_test_p5": {}}} for idx in existing_indices if idx == index}
        if index
        else {"om_test_p5_v1": {"aliases": {"om_test_p5": {}}}}
    )
    mock_client.indices.delete.side_effect = lambda index: existing_indices.discard(index)
    mock_client.reindex.return_value = {"created": 42, "updated": 0, "failures": []}

    settings = Settings(OPENSEARCH_INDEX_ALIAS="om_test_p5", OPENSEARCH_INDEX_NAME="om_test_p5_v1")
    cm = OpenSearchClientManager(settings=settings, client=mock_client)
    pm = IndexPartitionManager(settings=settings, client_manager=cm)

    next_name, next_ver = pm.build_next_index_name(base_alias="om_test_p5", current_index="om_test_p5_v1")
    assert next_name == "om_test_p5_v2"
    assert next_ver == "v2"

    # Unconfirmed reindex refused
    with pytest.raises(ValueError, match="confirm=True"):
        pm.reindex_and_switch(source_index="om_test_p5_v1", confirm=False)

    # Controlled reindex creates v2 and atomically switches alias
    reindex_res = pm.reindex_and_switch(source_index="om_test_p5_v1", confirm=True, switch_alias=True)
    assert reindex_res["target_index"] == "om_test_p5_v2"
    assert reindex_res["alias_switched"] is True
    mock_client.indices.update_aliases.assert_called_once()
    actions = mock_client.indices.update_aliases.call_args.kwargs["body"]["actions"]
    assert {"remove": {"index": "om_test_p5_v1", "alias": "om_test_p5"}} in actions
    assert {"add": {"index": "om_test_p5_v2", "alias": "om_test_p5"}} in actions

    # Refuses deleting active index
    with pytest.raises(ValueError, match="active"):
        pm.delete_obsolete_index("om_test_p5_v2", confirm=True)

    # Unconfirmed delete refused
    with pytest.raises(ValueError, match="confirm=True"):
        pm.delete_obsolete_index("om_test_p5_v1", confirm=False)


def test_coordinator_pause_resume_and_duplicate_idempotency():
    mock_client = MagicMock()
    mock_client.bulk.return_value = {
        "errors": False,
        "items": [{"index": {"_id": "id1", "status": 201}}, {"index": {"_id": "id2", "status": 201}}],
    }
    cm = OpenSearchClientManager(client=mock_client)
    coord = IndexingCoordinator(client_manager=cm)

    # Pause preserves pending job and batches durably without calling bulk()
    coord.pause()
    paused_key = f"p5_pause_key_{int(datetime.now().timestamp() * 1000)}"
    res_paused = coord.index_documents(
        [{"id": "id1", "title": "A"}, {"id": "id2", "title": "B"}],
        idempotency_key=paused_key,
    )
    assert res_paused["status"] == IndexingJobStatus.PAUSED
    assert mock_client.bulk.call_count == 0

    # Duplicate submission with same idempotency_key is ignored
    res_dup = coord.index_documents(
        [{"id": "id1", "title": "A"}],
        idempotency_key=paused_key,
    )
    assert res_dup["status"] == "duplicate_ignored"
    assert res_dup["job_id"] == res_paused["job_id"]

    # Resume executes normally
    coord.resume()
    res_ok = coord.index_documents(
        [{"id": "id1", "title": "A"}, {"id": "id2", "title": "B"}],
        idempotency_key=f"{paused_key}_run2",
    )
    assert res_ok["status"] == IndexingJobStatus.COMPLETED
    assert res_ok["success_count"] == 2
    assert mock_client.bulk.call_count == 1


def test_recovery_stale_batches_and_tombstone_policy():
    db = get_db_manager().get_session()
    try:
        stale_ts = datetime.now(timezone.utc) - timedelta(hours=1)
        job_id = f"idxj_stale_{int(datetime.now().timestamp() * 1000)}"
        batch_id = f"idxb_stale_{int(datetime.now().timestamp() * 1000)}"
        db.add(IndexingJob(job_id=job_id, source_type="live_crawler", index_name="om_documents_v2", status=IndexingJobStatus.RUNNING, updated_at=stale_ts))
        db.add(IndexingBatch(batch_id=batch_id, job_id=job_id, source_type="live_crawler", index_name="om_documents_v2", status=IndexingBatchStatus.PROCESSING, updated_at=stale_ts))
        db.commit()
    finally:
        db.close()

    recovery = IndexRecoveryManager()
    rec_res = recovery.recover_stale_batches_and_jobs(stale_minutes=15)
    assert rec_res["recovered_batches"] >= 1
    assert rec_res["recovered_jobs"] >= 1

    # Verify batch retry resets status cleanly
    retry_res = recovery.retry_batch(batch_id)
    assert retry_res["success"] is True
    assert retry_res["status"] == IndexingBatchStatus.PENDING

    # Verify tombstone marking on DocumentIdentityService
    id_svc = DocumentIdentityService()
    ts = int(datetime.now().timestamp() * 1000)
    url = f"https://example.org/gone-{ts}"
    ids = id_svc.resolve_identities(url, "Temporary page content.")
    id_svc.record_capture_and_registry(
        raw_url=url,
        canonical_url=ids["canonical_url"],
        doc_id=ids["doc_id"],
        domain=ids["domain"],
        title="Gone Page",
        snippet="Gone soon.",
        content="Temporary page content.",
        content_hash=ids["content_hash"],
        source_type=SourceType.LIVE_CRAWLER,
        live_fetched_at=datetime.now(timezone.utc),
    )
    del_res = id_svc.mark_deleted(url, reason="http_410_gone")
    assert del_res["status"] == "pending_delete"

    db = get_db_manager().get_session()
    try:
        reg = db.query(DocumentRegistry).filter_by(doc_id=ids["doc_id"]).first()
        assert reg is not None
        assert reg.is_deleted == 1
        assert reg.reconciliation_status == "pending_delete"
    finally:
        db.close()


def test_benchmark_runner_produces_real_metrics():
    res = run_indexing_benchmark(doc_count=200, batch_size=100, workers=1)
    assert res["indexed_documents"] == 200
    assert res["failed_documents"] == 0
    assert res["docs_per_second"] > 0
    assert res["disk_usage_bytes"] > 0
    assert res["bulk_latency_p95_ms"] >= res["bulk_latency_p50_ms"]
