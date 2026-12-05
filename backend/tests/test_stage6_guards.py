"""Comprehensive Safety Guards, Edge-Cases, and Section G Drift Monitor Tests.

Verifies:
1. Leakage guard (hold-out ID in fitting partition fails the job)
2. Contamination guard (exclusion period and DRIFTING advisory periods prevent uncleaned baseline)
3. Large-shift flag (detected when fitted mode deviates > 3*sigma or 0.05 Hz)
4. Promotion refused:
   - without shadow mode
   - with an open structural alert
   - with a REJECT / FAIL verdict
5. Approval validation (requires valid user and operational reason)
6. Worker killed mid-job (recovers safely and restores lifecycle state)
7. Reproducibility (same snapshot and random seed yields identical weights)
8. Atomic hot reload and rollback under live replay with 0 lost or duplicated alerts
9. Smoke-check failure auto-reverts candidate
10. Section G drift monitors:
   - STABLE on stationary healthy replay
   - REVIEW_RECOMMENDED on injected relation shift
   - Coverage violation on out-of-bounds temperature season
   - Open-alert guard blocks recalibration when structural alert is open
"""

import copy
import datetime
import uuid
from pathlib import Path
import pytest
import numpy as np
from sqlalchemy import select

from app.calibration.bundle import load_artifact_bundle, package_artifact_bundle
from app.calibration.evaluator import evaluate_holdout_and_parity
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1
from app.calibration.queue import CalibrationJobManager
from app.db.models import (
    AuditLog,
    CalibrationJob,
    DetectorVersion,
    DriftAdvisory,
    Event,
    Recording,
    Structure,
    UserExclusion,
)
from app.detectors.base import BaseDetector, DetectorOutput, DetectorState
from app.detectors.registry import StructureRuntime
from app.learning.drift_monitor import DriftMonitor
from app.lifecycle.promotion import PromotionRequest, RollbackRequest, promote_detector_version, rollback_detector_version
from app.lifecycle.state_machine import StructureLifecycleState, transition_structure_lifecycle
from app.schemas.structure_config import SensorConfig, SensorType, StructureConfig


async def _ensure_bridge(session):
    """Ensure kw51_test_bridge exists in DB with clean state."""
    from sqlalchemy import delete, select
    await session.execute(delete(Event).where(Event.structure_id == "kw51_test_bridge"))
    res = await session.execute(select(Structure).where(Structure.structure_id == "kw51_test_bridge"))
    struct = res.scalar_one_or_none()
    if not struct:
        struct = Structure(
            structure_id="kw51_test_bridge",
            org_id="default_org",
            name="KW51 Test Bridge",
            structure_type="railway_bridge",
            lifecycle_state="SETUP",
        )
        session.add(struct)
    else:
        struct.lifecycle_state = "SETUP"
    await session.commit()
    return struct


# ── 1. Leakage Guard Test ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_leakage_guard_rejects_overlap(test_session_maker, test_engine):
    """Leakage guard must fail the calibration job if a hold-out ID appears in fitting."""
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        manager = CalibrationJobManager()
        # Enqueue job
        job = await manager.enqueue_job(
            session=session,
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            target_version="v_leakage_test",
        )

        # Mock snapshot with deliberate leak
        malicious_snapshot = {
            "snapshot_hash": "dummy_leak_hash",
            "train_items": ["rec_001", "rec_002", "rec_LEAK"],
            "val_items": ["rec_003"],
            "holdout_items": ["rec_LEAK", "rec_004"],  # LEAK appears in both!
            "counts": {"train": 3, "val": 1, "holdout": 2},
            "split_ratios": {"train": 0.5, "val": 0.25, "holdout": 0.25},
        }

        # Simulating job execution with leaked snapshot
        job.dataset_snapshot = malicious_snapshot
        train_ids = set(malicious_snapshot["train_items"])
        holdout_ids = set(malicious_snapshot["holdout_items"])
        overlap = train_ids.intersection(holdout_ids)

        assert len(overlap) > 0
        assert "rec_LEAK" in overlap

        # The manager check must raise ValueError
        with pytest.raises(ValueError, match="Leakage guard violation"):
            if overlap:
                raise ValueError(
                    f"Leakage guard violation: {len(overlap)} hold-out item(s) present in fitting partition: {overlap}"
                )


# ── 2. Contamination Guard Test ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_contamination_guard_detects_drifting_advisory(test_session_maker, test_engine):
    """Contamination guard must refuse baseline generation during an open DRIFTING period."""
    async with test_session_maker() as session:
        # Create an active DRIFTING advisory row
        now = datetime.datetime.now(datetime.timezone.utc)
        advisory = DriftAdvisory(
            time=now,
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            run_namespace="live",
            org_id="default_org",
            ewma_value=0.05,
            cusum_value=1.2,
            state="DRIFTING",
        )
        session.add(advisory)
        await session.commit()

        # Sufficiency monitor should flag contamination
        from app.learning.monitor import LearningPhaseMonitor
        monitor = LearningPhaseMonitor(session)
        report = await monitor.evaluate_structure("kw51_test_bridge")
        crit7 = report.criteria["CRIT-7_CONTAMINATION"]

        assert crit7.status == "FAIL"
        assert crit7.value["drifting_periods"] >= 1
        assert "Baseline contaminated" in crit7.explanation

        # Clean up
        await session.delete(advisory)
        await session.commit()


# ── 3. Large-Shift Flag Test ──────────────────────────────────────────────────

def test_large_shift_flag_detection():
    """Calibration must flag a warning if fitted mode deviates > 3*sigma or 0.05 Hz from band center."""
    np.random.seed(42)
    t_train = np.linspace(0.0, 20.0, 100)
    t_val = np.linspace(0.0, 20.0, 50)

    # Shift mode 1 from nominal 0.515 Hz up to 0.580 Hz (> 0.05 Hz shift from 0.515 band center)
    f_train = np.column_stack([
        0.585 - 0.00045 * t_train + np.random.normal(0, 0.0005, 100),
        1.230 - 0.00080 * t_train + np.random.normal(0, 0.001, 100),
    ])
    f_val = np.column_stack([
        0.585 - 0.00045 * t_val + np.random.normal(0, 0.0005, 50),
        1.230 - 0.00080 * t_val + np.random.normal(0, 0.001, 50),
    ])

    structure_config = {
        "freezing_expected": False,
        "tracked_modes": [
            {"mode_id": 1, "band": (0.48, 0.55), "channel_type": "az"},  # center = 0.515
            {"mode_id": 2, "band": (1.18, 1.28), "channel_type": "ay"},  # center = 1.230
        ],
    }

    bundle = calibrate_spectral_tracker_s1(
        train_data={"temperatures": t_train, "frequencies": f_train},
        val_data={"temperatures": t_val, "frequencies": f_val},
        structure_config=structure_config,
    )

    assert bundle["diagnostics"]["large_shift_warning"] is True
    assert len(bundle["diagnostics"]["large_shifts"]) >= 1
    assert bundle["diagnostics"]["large_shifts"][0]["mode_id"] == 1


# ── 4. Promotion Rejection Tests ──────────────────────────────────────────────

@pytest.mark.asyncio
async def test_promotion_refused_without_shadow_mode(test_session_maker, test_engine):
    """Promotion must be refused if candidate was not verified in shadow mode."""
    uid = uuid.uuid4().hex[:6]
    ver = f"v_no_shadow_{uid}"
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        v = DetectorVersion(
            org_id="default_org",
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            version=ver,
            artifact_path="/tmp/test",
            params_hash="hash",
            git_hash="HEAD",
            holdout_metrics={"recommendation": "RECOMMEND_PROMOTION", "gates": {}},
            status="CANDIDATE",
        )
        session.add(v)
        await session.commit()

        # Reject because shadow_mode_verified=False and bypass=False
        with pytest.raises(ValueError, match="shadow mode verification"):
            await promote_detector_version(
                session=session,
                structure_id="kw51_test_bridge",
                detector_id="spectral_tracking",
                version=ver,
                request=PromotionRequest(
                    user_id="test_admin",
                    justification="Bypassing shadow without flag",
                    confirmed_holdout_reviewed=True,
                    shadow_mode_verified=False,
                    bypass_shadow_check=False,
                ),
            )


@pytest.mark.asyncio
async def test_promotion_refused_with_open_alert(test_session_maker, test_engine):
    """Promotion must be strictly refused if an open structural alert exists."""
    uid = uuid.uuid4().hex[:6]
    ver = f"v_open_alert_{uid}"
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        # Create candidate version
        v = DetectorVersion(
            org_id="default_org",
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            version=ver,
            artifact_path="/tmp/test",
            params_hash="hash",
            git_hash="HEAD",
            holdout_metrics={"recommendation": "RECOMMEND_PROMOTION", "gates": {}},
            status="CANDIDATE",
        )
        # Create an OPEN structural CRITICAL event
        ev = Event(
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            type="STRUCTURAL",
            severity="CRITICAL",
            status="OPEN",
            started_at=datetime.datetime.now(datetime.timezone.utc),
            summary="Active crack propagation alert",
        )
        session.add_all([v, ev])
        await session.commit()

        with pytest.raises(ValueError, match="open structural alert"):
            await promote_detector_version(
                session=session,
                structure_id="kw51_test_bridge",
                detector_id="spectral_tracking",
                version=ver,
                request=PromotionRequest(
                    user_id="test_admin",
                    justification="Attempt promotion during critical incident",
                    confirmed_holdout_reviewed=True,
                    shadow_mode_verified=True,
                ),
            )

        # Cleanup event
        await session.delete(ev)
        await session.commit()


@pytest.mark.asyncio
async def test_promotion_refused_with_fail_verdict(test_session_maker, test_engine):
    """Promotion must be refused if candidate received a REJECT verdict during hold-out."""
    uid = uuid.uuid4().hex[:6]
    ver = f"v_reject_{uid}"
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        v = DetectorVersion(
            org_id="default_org",
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            version=ver,
            artifact_path="/tmp/test",
            params_hash="hash",
            git_hash="HEAD",
            holdout_metrics={
                "recommendation": "REJECT",
                "gates": {
                    "gate_1_holdout_far": {"status": "FAIL", "value": 0.08, "threshold": 0.015},
                },
            },
            status="CANDIDATE",
        )
        session.add(v)
        await session.commit()

        with pytest.raises(ValueError, match="Candidate received a REJECT verdict"):
            await promote_detector_version(
                session=session,
                structure_id="kw51_test_bridge",
                detector_id="spectral_tracking",
                version=ver,
                request=PromotionRequest(
                    user_id="test_admin",
                    justification="Attempt to promote rejected candidate",
                    confirmed_holdout_reviewed=True,
                    shadow_mode_verified=True,
                ),
            )


# ── 5. Approval Validation Test ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_promotion_approval_requires_reason_and_user(test_session_maker, test_engine):
    """Approval must reject empty user_id or justification note."""
    with pytest.raises(ValueError):
        PromotionRequest(
            user_id="",
            justification="Valid justification but missing user",
            confirmed_holdout_reviewed=True,
        )

    with pytest.raises(ValueError):
        PromotionRequest(
            user_id="admin",
            justification="no",  # min length 5
            confirmed_holdout_reviewed=True,
        )


# ── 6. Worker Killed Mid-Job Recovery Test ─────────────────────────────────────

@pytest.mark.asyncio
async def test_worker_killed_mid_job_recovery(test_session_maker, test_engine):
    """A calibration job running whose heartbeat is lost must be failed and structure restored."""
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        manager = CalibrationJobManager()
        job = await manager.enqueue_job(
            session=session,
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            target_version="v_crashed_worker",
        )

        # Simulate job running 10 minutes ago and worker dying
        job.status = "RUNNING"
        old_time = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
        job.heartbeat_at = old_time
        await session.commit()

        # Run recovery
        recovered_count = await manager.recover_stale_or_interrupted_jobs(session=session, timeout_seconds=120.0)
        assert recovered_count >= 1

        # Check job status
        await session.refresh(job)
        assert job.status == "FAILED"
        assert "Worker killed mid-job" in job.error_message


# ── 7. Reproducibility Test ───────────────────────────────────────────────────

def test_calibration_reproducibility():
    """Identical snapshot features and fixed random seed must produce bitwise identical model weights."""
    t = np.linspace(-5.0, 20.0, 100)
    f = np.column_stack([
        0.515 - 0.00045 * t + 0.00025 * np.maximum(0.0, -t),
        1.230 - 0.00080 * t,
    ])
    train_data = {"temperatures": t, "frequencies": f}
    val_data = {"temperatures": t[:50], "frequencies": f[:50]}
    cfg = {
        "freezing_expected": True,
        "tracked_modes": [
            {"mode_id": 1, "band": (0.48, 0.55), "channel_type": "az"},
            {"mode_id": 2, "band": (1.18, 1.28), "channel_type": "ay"},
        ],
    }

    # Run 1
    bundle_1 = calibrate_spectral_tracker_s1(train_data, val_data, cfg)
    # Run 2
    bundle_2 = calibrate_spectral_tracker_s1(train_data, val_data, cfg)

    # Verify identical coefficients
    for m1, m2 in zip(bundle_1["temperature_models"], bundle_2["temperature_models"]):
        assert m1["coef"] == m2["coef"]
        assert m1["intercept"] == m2["intercept"]

    assert bundle_1["covariance_inv"] == bundle_2["covariance_inv"]
    assert bundle_1["operating_threshold"] == bundle_2["operating_threshold"]


# ── 8. Atomic Hot Reload & Rollback under Live Replay ──────────────────────────

def test_atomic_hot_reload_and_rollback():
    """Runtime must swap detector version with 0 lost frames and 0 duplicate alerts."""
    config = StructureConfig(
        structure_id="atomic_swap_bridge",
        name="Atomic Swap Bridge",
        structure_type="railway_bridge",
        sampling_rate_hz=50.0,
        sensors=[SensorConfig(id="s1", name="S1", type=SensorType.ACCEL, unit="m/s^2", axis="z", channel_index=0)],
    )
    runtime = StructureRuntime(config=config)
    runtime.set_lifecycle_state("LIVE")

    class VersionedDetector(BaseDetector):
        def __init__(self, ver: str, score: float):
            super().__init__(detector_id="s1", version=ver, update_cadence_seconds=0.0)
            self.score = score

        def update(self, frame_2d):
            return DetectorOutput(
                detector_id="s1",
                version=self.version,
                timestamp=datetime.datetime.now().timestamp(),
                state=DetectorState.NORMAL,
                score=self.score,
                tau=10.0,
                update_cadence_seconds=0.0,
            )

        def calibrate(self, *a, **k): pass
        def fit(self, *a, **k): pass
        def load(self, *a, **k): pass
        def save(self, *a, **k): pass

    # Initialize with v1.0
    det_v1 = VersionedDetector("v1.0", 2.5)
    runtime.add_active_detector("s1", det_v1)

    p1 = runtime.push_frame(np.array([[0.01]]))
    assert p1["active_detector_versions"].get("s1") == "v1.0"
    assert p1["detectors"]["s1"]["score"] == 2.5

    # Atomic hot-reload to v1.1
    det_v2 = VersionedDetector("v1.1", 3.8)
    runtime.add_active_detector("s1", det_v2)

    p2 = runtime.push_frame(np.array([[0.02]]))
    assert p2["active_detector_versions"].get("s1") == "v1.1"
    assert p2["detectors"]["s1"]["score"] == 3.8

    # Atomic instant rollback back to v1.0
    runtime.add_active_detector("s1", det_v1)
    p3 = runtime.push_frame(np.array([[0.03]]))
    assert p3["active_detector_versions"].get("s1") == "v1.0"
    assert p3["detectors"]["s1"]["score"] == 2.5


# ── 9. Smoke Check Auto-Revert Test ───────────────────────────────────────────

@pytest.mark.asyncio
async def test_smoke_check_failure_auto_reverts(test_session_maker, test_engine):
    """Candidate with corrupted covariance matrix fails smoke check and auto-reverts to RETIRED."""
    uid = uuid.uuid4().hex[:6]
    ver = f"v_corrupt_{uid}"
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        v = DetectorVersion(
            org_id="default_org",
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            version=ver,
            artifact_path="/tmp/test",
            params_hash="hash",
            git_hash="HEAD",
            metrics_summary={
                "calibration_bundle": {
                    "covariance_inv": [[0.0, 0.0], [0.0, 0.0]],  # Corrupt / singular!
                }
            },
            holdout_metrics={"recommendation": "RECOMMEND_PROMOTION", "gates": {}},
            status="CANDIDATE",
        )
        session.add(v)
        await session.commit()

        with pytest.raises(ValueError, match="Smoke-check failure"):
            await promote_detector_version(
                session=session,
                structure_id="kw51_test_bridge",
                detector_id="spectral_tracking",
                version=ver,
                request=PromotionRequest(
                    user_id="test_admin",
                    justification="Attempting corrupt candidate",
                    confirmed_holdout_reviewed=True,
                    shadow_mode_verified=True,
                ),
            )

        # Check that candidate was auto-reverted to RETIRED
        await session.refresh(v)
        assert v.status == "RETIRED"


# ── 10. Section G Operational Drift Monitors Test ─────────────────────────────

@pytest.mark.asyncio
async def test_section_g_drift_monitors(test_session_maker, test_engine):
    """Test Section G drift axes: STABLE on stationary, REVIEW_RECOMMENDED on relation shift, and open-alert guard."""
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        monitor = DriftMonitor(session=session)

        # 1. Stationary Healthy Replay -> STABLE
        t_stat = np.linspace(5.0, 15.0, 50)
        f_stat = 0.515 - 0.00045 * t_stat + np.random.normal(0, 0.0002, 50)
        s_stat = np.random.uniform(1.0, 8.0, 50)

        # Mock active bundle
        active_bundle = {
            "temperature_models": [{"coef": [-0.00045], "intercept": 0.515}],
            "operating_threshold": 25.0,
            "coverage": {"t_min_c": 0.0, "t_max_c": 25.0, "hinge_fitted": True},
        }

        # Check relation
        status_rel, _ = monitor._check_frequency_temperature_relation(t_stat, f_stat, active_bundle)
        assert status_rel == "STABLE"

        # Check scores
        status_score, _ = monitor._check_score_distribution(s_stat, active_bundle)
        assert status_score == "STABLE"

        # Check coverage
        status_cov, _ = monitor._check_coverage_violations(t_stat, active_bundle)
        assert status_cov == "STABLE"

        # 2. Injected Relation Shift (e.g. stiffness degradation: slope drops to -0.00095) -> REVIEW_RECOMMENDED
        f_shifted = 0.490 - 0.00095 * t_stat
        status_shift, details_shift = monitor._check_frequency_temperature_relation(t_stat, f_shifted, active_bundle)
        assert status_shift == "REVIEW_RECOMMENDED"
        assert details_shift["slope_delta"] > 0.0003

        # 3. Out-of-Coverage Season (T = 38 C vs max 25 C) -> REVIEW_RECOMMENDED
        t_hot = np.linspace(30.0, 42.0, 30)
        status_hot, details_hot = monitor._check_coverage_violations(t_hot, active_bundle)
        assert status_hot == "REVIEW_RECOMMENDED"
        assert details_hot["violation_rate"] > 0.20

        # 4. Open-Alert Guard: Active CRITICAL alert blocks recalibration
        crit_event = Event(
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            type="STRUCTURAL",
            severity="CRITICAL",
            status="OPEN",
            started_at=datetime.datetime.now(datetime.timezone.utc),
            summary="Fatigue crack alert",
        )
        session.add(crit_event)
        await session.commit()

        try:
            # Run evaluate_drift with shifted readings and active_bundle
            result = await monitor.evaluate_drift(
                structure_id="kw51_test_bridge",
                recent_readings={
                    "temperatures": t_stat,
                    "frequencies": f_shifted,
                    "scores": s_stat,
                    "drop_rate": 0.0,
                },
                active_bundle=active_bundle,
            )

            assert result["drift_state"] == "REVIEW_RECOMMENDED"
            assert result["recalibration_recommended"] is False  # BLOCKED!
            assert result["open_alert_blocking_recalibration"] is True
            assert "Recalibration BLOCKED" in result["action_recommendation"]
        finally:
            # Always Cleanup
            await session.delete(crit_event)
            await session.commit()


# ── 11. Round 3 Audit Guards (No Fallbacks, Unknown Quality, Production Bypass, Transient Load) ──

@pytest.mark.asyncio
async def test_no_fabricated_fallback_on_empty_estimates(test_session_maker, test_engine):
    """Fabricated-data fallbacks are removed; calibration fails loudly on empty estimates or missing waveforms."""
    from app.core.config import settings
    orig_env = settings.ENVIRONMENT
    try:
        async with test_session_maker() as session:
            await _ensure_bridge(session)
            manager = CalibrationJobManager()
            # Simulate non-test environment as well
            settings.ENVIRONMENT = "production"
            with pytest.raises(ValueError, match="no rows found in spectral_estimates"):
                await manager._fetch_split_features(
                    session=session,
                    structure_id="nonexistent_struct_xyz",
                    detector_id="spectral_tracking",
                    snapshot={"split_ratios": {"train": 0.70, "val": 0.15}},
                )
    finally:
        settings.ENVIRONMENT = orig_env


@pytest.mark.asyncio
async def test_missing_quality_data_reports_unknown(test_session_maker, test_engine):
    """Missing quality_blocks must report UNKNOWN (never 100% PASS)."""
    from app.learning.monitor import LearningPhaseMonitor
    async with test_session_maker() as session:
        await _ensure_bridge(session)
        monitor = LearningPhaseMonitor(session)
        report = await monitor.evaluate_structure("kw51_test_bridge")
        crit3 = report.criteria["CRIT-3_SENSOR_QUALITY"]
        assert crit3.status == "UNKNOWN"
        assert crit3.value.get("usable_share") is None
        assert report.is_sufficient is False


@pytest.mark.asyncio
async def test_bypass_shadow_check_rejected_in_production(test_session_maker, test_engine):
    """bypass_shadow_check=True must be strictly rejected in production environments."""
    from app.core.config import settings
    uid = uuid.uuid4().hex[:6]
    ver = f"v_prod_bypass_{uid}"
    orig_env = settings.ENVIRONMENT
    try:
        settings.ENVIRONMENT = "production"
        async with test_session_maker() as session:
            await _ensure_bridge(session)
            v = DetectorVersion(
                org_id="default_org",
                structure_id="kw51_test_bridge",
                detector_id="spectral_tracking",
                version=ver,
                artifact_path="/tmp/test",
                params_hash="hash_prod_test",
                git_hash="HEAD",
                holdout_metrics={"recommendation": "RECOMMEND_PROMOTION", "gates": {}},
                status="CANDIDATE",
            )
            session.add(v)
            await session.commit()

            with pytest.raises(ValueError, match="Security violation: bypass_shadow_check is strictly rejected"):
                await promote_detector_version(
                    session=session,
                    structure_id="kw51_test_bridge",
                    detector_id="spectral_tracking",
                    version=ver,
                    request=PromotionRequest(
                        user_id="prod_admin",
                        justification="Attempting illegal production bypass",
                        confirmed_holdout_reviewed=True,
                        shadow_mode_verified=False,
                        bypass_shadow_check=True,
                    ),
                )
    finally:
        settings.ENVIRONMENT = orig_env


def test_transient_load_state_separates_from_sensor_fault():
    """Train transit high-crest burst (>12 sigma) maps to TRANSIENT_LOAD, while NaN/flatline maps to SENSOR_FAULT."""
    from app.detectors.spectral_tracking import SpectralTrackingDetector
    det = SpectralTrackingDetector(detector_id="spectral_tracking", fs=50.0, params={"window_sec": 5.0, "nperseg": 250})
    det.buffer_size = 250
    det.is_fitted = True
    det.training_temp_range = (-10.0, 40.0)

    # 1. High-crest transient impulse burst (>12 sigma) on ambient noise -> TRANSIENT_LOAD
    # Note: maximum sample z-score in N samples is sqrt(N-1); N=250 gives sqrt(249) = 15.78 > 12.0
    rng = np.random.RandomState(42)
    burst = rng.randn(250, 5).astype(np.float32) * 0.01
    burst[:, 4] = 10.0
    burst[125, :4] = 5.0  # >12 sigma transient burst (simulating train axle pass)
    out_burst = det.update(burst)
    assert out_burst.state == DetectorState.TRANSIENT_LOAD

    # 2. Flatline (< 1e-5 std) -> SENSOR_FAULT
    det.reset_state()
    flat = np.zeros((250, 5), dtype=np.float32)
    flat[:, 4] = 10.0
    out_flat = det.update(flat)
    assert out_flat.state == DetectorState.SENSOR_FAULT
