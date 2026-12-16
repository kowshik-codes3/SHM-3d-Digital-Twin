"""Stage 6 Section G: Drift Monitor and Recalibration Guard Test Suite.

Verifies:
1. Stationary healthy replay produces STABLE status with zero false triggers.
2. Injected frequency-temperature relation change triggers WATCH or REVIEW_RECOMMENDED.
3. Out-of-coverage temperature season triggers coverage violation and WATCH/REVIEW_RECOMMENDED.
4. Recalibration trigger is strictly blocked when an unresolved WARNING/CRITICAL alert exists.
5. GET /structures/{id}/drift endpoint returns complete 4-axis assessment.
"""

import datetime
import numpy as np
import pytest
from httpx import AsyncClient, ASGITransport
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.db.models import Event, Org, Structure
from app.learning.drift_monitor import DriftMonitor
from app.main import app


async def get_test_db_session():
    test_url = settings.DATABASE_URL_TEST
    engine = create_async_engine(test_url, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, sm


async def ensure_kw51_structure(session: AsyncSession):
    org_res = await session.execute(text("SELECT id FROM orgs WHERE id = 'default_org'"))
    if not org_res.scalar_one_or_none():
        session.add(Org(id="default_org", name="Default Organization"))
        await session.commit()

    s_res = await session.execute(text("SELECT structure_id FROM structures WHERE structure_id = 'kw51_lifecycle'"))
    if not s_res.scalar_one_or_none():
        struct = Structure(
            structure_id="kw51_lifecycle",
            org_id="default_org",
            name="KW51 Lifecycle Test Bridge",
            structure_type="railway_bridge",
            lifecycle_state="LIVE",
            active_detector_versions={"spectral_tracking": "v_test_s1"},
            calibrated_coverage={"spectral_tracking": {"t_min_c": 1.5, "t_max_c": 23.5}},
        )
        session.add(struct)
        await session.commit()


@pytest.mark.asyncio
async def test_drift_stationary_healthy_replay_no_false_trigger():
    """Stationary healthy telemetry matching baseline produces STABLE status and no recalibration trigger."""
    engine, sm = await get_test_db_session()
    async with sm() as session:
        await ensure_kw51_structure(session)
        monitor = DriftMonitor(session)
        active_bundle = {
            "temperature_models": [{"coef": [-0.00045], "intercept": 0.515}],
            "operating_threshold": 28.91,
            "coverage": {"t_min_c": 1.5, "t_max_c": 23.5, "hinge_fitted": False},
        }

        np.random.seed(42)
        temps = np.linspace(5.0, 20.0, 50)
        freqs = 0.515 - 0.00045 * temps + np.random.normal(0, 0.0008, 50)
        scores = np.random.uniform(5.0, 18.0, 50)

        readings = {
            "temperatures": temps,
            "frequencies": freqs,
            "scores": scores,
            "drop_rate": 0.01,
        }

        report = await monitor.evaluate_drift(
            structure_id="kw51_lifecycle",
            recent_readings=readings,
            active_bundle=active_bundle,
        )

        assert report["drift_state"] == "STABLE"
        assert report["recalibration_recommended"] is False
        assert report["monitors"]["frequency_temp_relation"]["status"] == "STABLE"
        assert report["monitors"]["score_distribution"]["status"] == "STABLE"
        assert report["monitors"]["quality_drift"]["status"] == "STABLE"
        assert report["monitors"]["coverage_violations"]["status"] == "STABLE"
    await engine.dispose()


@pytest.mark.asyncio
async def test_drift_injected_relation_change_triggers_watch_or_review():
    """Injected relation shift (simulating stiffness loss or retrofit) triggers REVIEW_RECOMMENDED."""
    engine, sm = await get_test_db_session()
    async with sm() as session:
        await ensure_kw51_structure(session)
        monitor = DriftMonitor(session)
        active_bundle = {
            "temperature_models": [{"coef": [-0.00045], "intercept": 0.515}],
            "operating_threshold": 28.91,
            "coverage": {"t_min_c": 1.5, "t_max_c": 23.5, "hinge_fitted": False},
        }

        np.random.seed(42)
        temps = np.linspace(5.0, 20.0, 50)
        freqs = (0.515 - 0.030) - 0.00045 * temps + np.random.normal(0, 0.0008, 50)
        scores = np.random.uniform(10.0, 22.0, 50)

        readings = {
            "temperatures": temps,
            "frequencies": freqs,
            "scores": scores,
            "drop_rate": 0.02,
        }

        report = await monitor.evaluate_drift(
            structure_id="kw51_lifecycle",
            recent_readings=readings,
            active_bundle=active_bundle,
        )

        assert report["monitors"]["frequency_temp_relation"]["status"] == "REVIEW_RECOMMENDED"
        assert report["drift_state"] in ("WATCH", "REVIEW_RECOMMENDED")
        assert report["recalibration_recommended"] is True
    await engine.dispose()


@pytest.mark.asyncio
async def test_drift_out_of_coverage_season_triggers_alert():
    """Sub-zero winter temperatures outside [1.5, 23.5] C trigger coverage violations."""
    engine, sm = await get_test_db_session()
    async with sm() as session:
        await ensure_kw51_structure(session)
        monitor = DriftMonitor(session)
        active_bundle = {
            "temperature_models": [{"coef": [-0.00045], "intercept": 0.515}],
            "operating_threshold": 28.91,
            "coverage": {"t_min_c": 1.5, "t_max_c": 23.5, "hinge_fitted": False},
        }

        temps = np.linspace(-6.0, 1.0, 40)
        freqs = 0.520 + np.random.normal(0, 0.001, 40)
        scores = np.random.uniform(5.0, 15.0, 40)

        readings = {
            "temperatures": temps,
            "frequencies": freqs,
            "scores": scores,
            "drop_rate": 0.02,
        }

        report = await monitor.evaluate_drift(
            structure_id="kw51_lifecycle",
            recent_readings=readings,
            active_bundle=active_bundle,
        )

        assert report["monitors"]["coverage_violations"]["status"] == "REVIEW_RECOMMENDED"
        assert report["monitors"]["coverage_violations"]["details"]["violation_rate"] == 1.0
    await engine.dispose()


@pytest.mark.asyncio
async def test_recalibration_trigger_open_alert_guard():
    """Open-Alert Guard: Recalibration trigger is blocked while unresolved structural alerts exist."""
    engine, sm = await get_test_db_session()
    async with sm() as session:
        await ensure_kw51_structure(session)
        monitor = DriftMonitor(session)
        active_bundle = {
            "temperature_models": [{"coef": [-0.00045], "intercept": 0.515}],
            "operating_threshold": 28.91,
            "coverage": {"t_min_c": 1.5, "t_max_c": 23.5, "hinge_fitted": False},
        }

        event = Event(
            org_id="default_org",
            structure_id="kw51_lifecycle",
            type="STRUCTURAL",
            severity="CRITICAL",
            started_at=datetime.datetime.now(datetime.timezone.utc),
            status="OPEN",
            summary="Novelty score threshold exceedance",
            evidence={"score": 42.5, "threshold": 28.91},
        )
        session.add(event)
        await session.commit()

        try:
            readings = {
                "temperatures": np.linspace(5.0, 20.0, 50),
                "frequencies": 0.480 - 0.00045 * np.linspace(5.0, 20.0, 50),
                "scores": np.random.uniform(10.0, 25.0, 50),
                "drop_rate": 0.02,
            }

            report = await monitor.evaluate_drift(
                structure_id="kw51_lifecycle",
                recent_readings=readings,
                active_bundle=active_bundle,
            )

            assert report["open_alert_blocking_recalibration"] is True
            assert report["recalibration_recommended"] is False
            assert "Recalibration BLOCKED" in report["action_recommendation"]
        finally:
            await session.delete(event)
            await session.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_get_drift_endpoint():
    """Verify GET /structures/{id}/drift endpoint returns complete 4-axis assessment."""
    engine, sm = await get_test_db_session()
    async with sm() as session:
        await ensure_kw51_structure(session)
    await engine.dispose()

    from tests.conftest import login_suite_admin_async
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await login_suite_admin_async(client)
        res = await client.get("/structures/kw51_lifecycle/drift")
        assert res.status_code == 200
        data = res.json()
        assert "drift_state" in data
        assert "monitors" in data
        assert "frequency_temp_relation" in data["monitors"]
        assert "score_distribution" in data["monitors"]
        assert "quality_drift" in data["monitors"]
        assert "coverage_violations" in data["monitors"]
        assert "open_alert_blocking_recalibration" in data
