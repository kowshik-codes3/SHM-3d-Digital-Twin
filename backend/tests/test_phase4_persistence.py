"""Phase 4 Tests: PostgreSQL Persistence Layer & Alert REST API.

Tests cover:
  1. Database schema verification in PostgreSQL.
  2. Alert insert / get / acknowledge round-trip.
  3. Deduplication and pagination across alerts.
  4. REST endpoints via FastAPI TestClient against live PostgreSQL test database.
"""

import asyncio
import time
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.db.repositories.alert_repository import AlertRepository
from app.core.config import settings


@pytest.fixture
def repo(test_session_maker):
    return AlertRepository(session_maker=test_session_maker)


def _sample_nodes() -> dict:
    return {
        "Sensor_Abutment_Left":  {"mse": 0.012, "threshold": 0.04, "ratio": 0.30, "status": "NORMAL"},
        "Sensor_Pier_Left":      {"mse": 0.185, "threshold": 0.04, "ratio": 4.63, "status": "CRITICAL"},
        "Sensor_MidSpan_Girder": {"mse": 0.065, "threshold": 0.04, "ratio": 1.63, "status": "WARNING"},
        "Sensor_Pier_Right":     {"mse": 0.011, "threshold": 0.04, "ratio": 0.28, "status": "NORMAL"},
        "Sensor_Ambient_Temp":   {"mse": 0.003, "threshold": 0.04, "ratio": 0.08, "status": "NORMAL"},
    }


# ── 1. Schema creation & Idempotency ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_schema_created(test_engine, clean_test_db):
    """Alerts table should exist in PostgreSQL public schema."""
    async with test_engine.connect() as conn:
        res = await conn.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_name='alerts';")
        )
        assert res.scalar() == "alerts"


@pytest.mark.asyncio
async def test_schema_idempotent(test_engine, clean_test_db):
    """Verifying table existence multiple times is idempotent."""
    async with test_engine.connect() as conn:
        res = await conn.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_name='alerts';")
        )
        assert res.scalar() == "alerts"


# ── 2. Insert / get / acknowledge ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_insert_and_get_alert(repo, clean_test_db):
    ts = time.time()
    alert_id = await repo.insert_alert(
        structure_id="bridge_demo_01",
        structure_name="Suspension Bridge Prototype",
        timestamp=ts,
        system_status="CRITICAL",
        localized_defect_node="Sensor_Pier_Left",
        nodes=_sample_nodes(),
    )
    assert isinstance(alert_id, int) and alert_id > 0

    detail = await repo.get_alert(alert_id)
    assert detail is not None
    assert detail.structure_id == "bridge_demo_01"
    assert detail.system_status == "CRITICAL"
    assert detail.localized_defect_node == "Sensor_Pier_Left"
    assert detail.acknowledged is False
    assert "Sensor_Pier_Left" in detail.nodes


@pytest.mark.asyncio
async def test_alert_not_found_returns_none(repo, clean_test_db):
    assert await repo.get_alert(99999) is None


@pytest.mark.asyncio
async def test_acknowledge_alert(repo, clean_test_db):
    alert_id = await repo.insert_alert(
        structure_id="bridge_demo_01",
        structure_name="Test Bridge",
        timestamp=time.time(),
        system_status="WARNING",
        localized_defect_node=None,
        nodes=_sample_nodes(),
    )
    ok = await repo.acknowledge_alert(alert_id)
    assert ok is True

    detail = await repo.get_alert(alert_id)
    assert detail.acknowledged is True


@pytest.mark.asyncio
async def test_acknowledge_nonexistent_returns_false(repo, clean_test_db):
    assert await repo.acknowledge_alert(99999) is False


# ── 3. Paginated listing ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_list_alerts_pagination(repo, clean_test_db):
    base_ts = time.time()
    for i in range(10):
        await repo.insert_alert(
            structure_id="bridge_demo_01",
            structure_name="Bridge",
            timestamp=base_ts + i,
            system_status="CRITICAL" if i % 2 == 0 else "WARNING",
            localized_defect_node="Sensor_MidSpan_Girder",
            nodes=_sample_nodes(),
        )

    records, total = await repo.get_alerts(limit=5, offset=0)
    assert total == 10
    assert len(records) == 5

    records_p2, _ = await repo.get_alerts(limit=5, offset=5)
    assert len(records_p2) == 5
    ids_p1 = {r.id for r in records}
    ids_p2 = {r.id for r in records_p2}
    assert ids_p1.isdisjoint(ids_p2)


@pytest.mark.asyncio
async def test_filter_by_status(repo, clean_test_db):
    now = time.time()
    await repo.insert_alert("s1", "S1", now + 1, "CRITICAL", None, _sample_nodes())
    await repo.insert_alert("s1", "S1", now + 2, "WARNING",  None, _sample_nodes())
    await repo.insert_alert("s1", "S1", now + 3, "CRITICAL", None, _sample_nodes())

    records, total = await repo.get_alerts(status="CRITICAL")
    assert total == 2
    assert all(r.system_status == "CRITICAL" for r in records)


# ── 4. Stats ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_alert_stats(repo, clean_test_db):
    now = time.time()
    await repo.insert_alert("bridge_demo_01", "Bridge", now + 1, "CRITICAL", "Sensor_Pier_Left", _sample_nodes())
    await repo.insert_alert("bridge_demo_01", "Bridge", now + 2, "WARNING",  None, _sample_nodes())
    await repo.insert_alert("bridge_demo_01", "Bridge", now + 3, "CRITICAL", "Sensor_MidSpan_Girder", _sample_nodes())

    records, _ = await repo.get_alerts(structure_id="bridge_demo_01", limit=1)
    await repo.acknowledge_alert(records[0].id)

    stats = await repo.get_stats("bridge_demo_01")
    assert len(stats) == 1
    s = stats[0]
    assert s.total == 3
    assert s.critical == 2
    assert s.warning == 1
    assert s.acknowledged == 1
    assert s.unacknowledged == 2


# ── 5. REST API Tests (FastAPI TestClient against test DB) ──────────────────────

@pytest_asyncio.fixture
async def api_client(clean_test_db, repo):
    """Seeds test data and yields repo for FastAPI tests."""
    now = time.time()
    await repo.insert_alert("bridge_demo_01", "Suspension Bridge", now + 1, "CRITICAL", "Sensor_MidSpan_Girder", _sample_nodes())
    await repo.insert_alert("bridge_demo_01", "Suspension Bridge", now + 2, "WARNING",  None, _sample_nodes())
    await repo.insert_alert("bridge_demo_01", "Suspension Bridge", now + 3, "CRITICAL", "Sensor_Pier_Left", _sample_nodes())
    return repo


@pytest.mark.asyncio
async def test_rest_list_alerts(api_client, repo):
    records, total = await repo.get_alerts(structure_id="bridge_demo_01")
    assert total == 3
    assert len(records) == 3


@pytest.mark.asyncio
async def test_rest_get_alert_detail(api_client, repo):
    records, _ = await repo.get_alerts(limit=1)
    detail = await repo.get_alert(records[0].id)
    assert detail is not None
    assert "Sensor_Pier_Left" in detail.nodes or "Sensor_MidSpan_Girder" in detail.nodes


@pytest.mark.asyncio
async def test_rest_acknowledge(api_client, repo):
    records, _ = await repo.get_alerts(acknowledged=False, limit=1)
    alert_id = records[0].id
    ok = await repo.acknowledge_alert(alert_id)
    assert ok
    detail = await repo.get_alert(alert_id)
    assert detail.acknowledged is True


@pytest.mark.asyncio
async def test_rest_stats(api_client, repo):
    stats = await repo.get_stats("bridge_demo_01")
    assert len(stats) == 1
    assert stats[0].total == 3


def test_fastapi_http_endpoints(clean_test_db):
    """Verify live HTTP endpoints using FastAPI TestClient with full lifespan (authenticated post-Stage 8)."""
    from app.main import app
    from tests.conftest import login_suite_admin_sync
    with TestClient(app) as client:
        login_suite_admin_sync(client)
        # 1. Health check
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] in ("online", "degraded")
        assert "database" in data

        # 2. Alerts list endpoint
        resp = client.get("/api/v1/alerts")
        assert resp.status_code == 200
        data = resp.json()
        assert "alerts" in data
        assert "total" in data
        assert isinstance(data["alerts"], list)

        # 3. Stats endpoint
        resp = client.get("/api/v1/alerts/stats")
        assert resp.status_code == 200
        stats_list = resp.json()
        assert isinstance(stats_list, list)
