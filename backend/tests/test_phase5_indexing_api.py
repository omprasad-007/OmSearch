from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app


def test_phase5_indexing_api_auth_and_controls():
    client = TestClient(app)
    token = get_settings().OPERATOR_API_KEY
    headers = {"X-Operator-Token": token}

    # Unauthenticated requests rejected
    assert client.get("/api/v1/indexing/overview").status_code == 401
    assert client.post("/api/v1/indexing/pause").status_code == 401
    assert client.post("/api/v1/indexing/reindex", json={"confirm": True}).status_code == 401

    # Overview returns strictly structured real telemetry
    ov = client.get("/api/v1/indexing/overview", headers=headers)
    assert ov.status_code == 200
    data = ov.json()
    for key in (
        "indexing_status",
        "active_workers",
        "configured_workers",
        "index_overview",
        "ingestion",
        "performance",
        "resources",
        "storage",
        "backpressure",
        "recovery",
        "partitions",
    ):
        assert key in data

    # Jobs, batches, partitions endpoints
    assert client.get("/api/v1/indexing/jobs", headers=headers).status_code == 200
    assert client.get("/api/v1/indexing/batches", headers=headers).status_code == 200
    assert client.get("/api/v1/indexing/partitions", headers=headers).status_code == 200

    # Pause & Resume
    assert client.post("/api/v1/indexing/pause", headers=headers).json()["status"] == "PAUSED"
    assert client.post("/api/v1/indexing/resume", headers=headers).json()["status"] == "ACTIVE"

    # Reindex without confirm=true rejected
    assert client.post("/api/v1/indexing/reindex", headers=headers, json={"confirm": False}).status_code == 400

    # Recover stale & reconcile
    assert client.post("/api/v1/indexing/recover", headers=headers).status_code == 200
    assert client.post("/api/v1/indexing/reconcile", headers=headers).status_code == 200

    # Bounded benchmark endpoint
    bench = client.post(
        "/api/v1/indexing/benchmark",
        headers=headers,
        json={"doc_count": 100, "batch_size": 50, "workers": 1},
    )
    assert bench.status_code == 200
    assert bench.json()["indexed_documents"] == 100
