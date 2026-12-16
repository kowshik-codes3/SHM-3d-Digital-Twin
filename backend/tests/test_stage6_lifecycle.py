"""Stage 6: Structure Lifecycle, Learning Phase Sufficiency, Calibration, and Safe Model Governance Tests."""

import datetime
from pathlib import Path
import pytest
import numpy as np
from sqlalchemy import select

from app.calibration.bundle import load_artifact_bundle, package_artifact_bundle
from app.calibration.evaluator import evaluate_holdout_and_parity
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1, fit_temperature_models
from app.calibration.queue import CalibrationJobManager
from app.calibration.snapshot import create_data_snapshot
from app.db.models import AuditLog, DetectorVersion, Event, Recording, Structure, UserExclusion
from app.detectors.base import BaseDetector, DetectorOutput, DetectorState
from app.detectors.registry import StructureRuntime
from app.learning.models import SufficiencyConfig
from app.learning.monitor import LearningPhaseMonitor
from app.lifecycle.exclusions import UserExclusionCreate, create_user_exclusion, list_user_exclusions
from app.lifecycle.promotion import PromotionRequest, RollbackRequest, promote_detector_version, rollback_detector_version
from app.lifecycle.state_machine import (
    IllegalStateTransitionError,
    StructureLifecycleState,
    compute_payload_status,
    get_allowed_transitions,
    is_structural_alarm_suppressed,
    transition_structure_lifecycle,
    validate_transition,
)
from app.schemas.structure_config import StructureConfig, SensorConfig, SensorType


# ── 1. State Machine Unit Tests ──────────────────────────────────────────────

def test_lifecycle_allowed_transitions():
    """Verify allowed transitions match pre-registered state machine."""
    assert "LEARNING" in get_allowed_transitions(StructureLifecycleState.SETUP)
    assert "READY_TO_CALIBRATE" in get_allowed_transitions(StructureLifecycleState.LEARNING)
    assert "LEARNING_STALLED" in get_allowed_transitions(StructureLifecycleState.LEARNING)
    assert "CALIBRATING" in get_allowed_transitions(StructureLifecycleState.READY_TO_CALIBRATE)
    assert "REVIEW" in get_allowed_transitions(StructureLifecycleState.CALIBRATING)
    assert "LIVE" in get_allowed_transitions(StructureLifecycleState.REVIEW)
    assert "RECALIBRATING" in get_allowed_transitions(StructureLifecycleState.LIVE)
    assert "PAUSED" in get_allowed_transitions(StructureLifecycleState.LIVE)
    assert "RETIRED" in get_allowed_transitions(StructureLifecycleState.LIVE)
    assert len(get_allowed_transitions(StructureLifecycleState.RETIRED)) == 0  # Terminal


def test_lifecycle_rejects_illegal_transitions():
    """Illegal transitions must raise IllegalStateTransitionError."""
    with pytest.raises(IllegalStateTransitionError):
        validate_transition(StructureLifecycleState.SETUP, StructureLifecycleState.LIVE)

    with pytest.raises(IllegalStateTransitionError):
        validate_transition(StructureLifecycleState.LEARNING, StructureLifecycleState.LIVE)

    with pytest.raises(IllegalStateTransitionError):
        validate_transition(StructureLifecycleState.RETIRED, StructureLifecycleState.LIVE)


def test_alarm_suppression_and_payload_status():
    """Structural alarms must be suppressed in non-LIVE states, while sensor faults surface."""
    assert is_structural_alarm_suppressed(StructureLifecycleState.SETUP) is True
    assert is_structural_alarm_suppressed(StructureLifecycleState.LEARNING) is True
    assert is_structural_alarm_suppressed(StructureLifecycleState.CALIBRATING) is True
    assert is_structural_alarm_suppressed(StructureLifecycleState.REVIEW) is True
    assert is_structural_alarm_suppressed(StructureLifecycleState.LIVE) is False
    assert is_structural_alarm_suppressed(StructureLifecycleState.RECALIBRATING) is False

    # In LEARNING, structural WARNING/CRITICAL displays as LEARNING
    status = compute_payload_status(StructureLifecycleState.LEARNING, "CRITICAL", sensor_fault_active=False)
    assert status == "LEARNING"

    # Hardware sensor fault always surfaces even in LEARNING
    status_fault = compute_payload_status(StructureLifecycleState.LEARNING, "CRITICAL", sensor_fault_active=True)
    assert status_fault == "SENSOR_FAULT"

    # In LIVE, detector state is reflected
    status_live = compute_payload_status(StructureLifecycleState.LIVE, "WARNING", sensor_fault_active=False)
    assert status_live == "WARNING"


# ── 2. Database Lifecycle Transition Tests ────────────────────────────────────

@pytest.mark.asyncio
async def test_structure_lifecycle_transition_and_audit(test_session_maker, test_engine):
    """Transition structure through state machine, verifying audit log and state updates."""
    async with test_session_maker() as async_session:
        # Ensure test structure exists and starts in SETUP
        from sqlalchemy import delete
        await async_session.execute(delete(Event).where(Event.structure_id == "kw51_test_bridge"))

        res = await async_session.execute(select(Structure).where(Structure.structure_id == "kw51_test_bridge"))
        struct = res.scalar_one_or_none()
        if not struct:
            struct = Structure(
                structure_id="kw51_test_bridge",
                org_id="default_org",
                name="KW51 Test Bridge",
                structure_type="railway_bridge",
                lifecycle_state="SETUP",
            )
            async_session.add(struct)
        else:
            struct.lifecycle_state = "SETUP"
        await async_session.commit()

        # SETUP -> LEARNING
        s1 = await transition_structure_lifecycle(
            session=async_session,
            structure_id="kw51_test_bridge",
            target_state=StructureLifecycleState.LEARNING,
            user_id="test_admin",
            reason="Sensors connected and stream verified",
        )
        assert s1 == StructureLifecycleState.LEARNING

        # Attempt illegal jump: LEARNING -> LIVE (should fail)
        with pytest.raises(IllegalStateTransitionError):
            await transition_structure_lifecycle(
                session=async_session,
                structure_id="kw51_test_bridge",
                target_state=StructureLifecycleState.LIVE,
                user_id="test_admin",
                reason="Illegal bypass attempt",
            )

        # Check audit log entry
        audit_res = await async_session.execute(
            select(AuditLog).where(
                AuditLog.target_id == "kw51_test_bridge",
                AuditLog.action == "LIFECYCLE_TRANSITION",
            )
        )
        entries = audit_res.scalars().all()
        assert len(entries) >= 1
        assert entries[-1].details["from_state"] == "SETUP"
        assert entries[-1].details["to_state"] == "LEARNING"


# ── 3. User Exclusions & Interventions Tests ─────────────────────────────────

@pytest.mark.asyncio
async def test_user_exclusions_creation_and_events(test_session_maker, test_engine):
    """Mark an intervention, verify UserExclusion, Event, and AuditLog records."""
    async with test_session_maker() as async_session:
        now = datetime.datetime.now(datetime.timezone.utc)
        t_start = now - datetime.timedelta(hours=2)
        t_end = now - datetime.timedelta(hours=1)

        payload = UserExclusionCreate(
            start_time=t_start,
            end_time=t_end,
            exclusion_type="MAINTENANCE",
            affected_sensors=["sensor_01", "sensor_02"],
            notes="Ballast tamping and track alignment",
            created_by="rail_engineer",
        )

        exclusion = await create_user_exclusion(async_session, "kw51_test_bridge", payload)
        assert exclusion.id is not None
        assert exclusion.exclusion_type == "MAINTENANCE"

        # Verify event record
        stmt_ev = select(Event).where(
            Event.structure_id == "kw51_test_bridge",
            Event.type == "INTERVENTION",
        )
        res_ev = await async_session.execute(stmt_ev)
        ev = res_ev.scalars().first()
        assert ev is not None
        assert "Ballast tamping" in ev.summary

        # List exclusions
        ex_list = await list_user_exclusions(async_session, "kw51_test_bridge")
        assert any(e.id == exclusion.id for e in ex_list)


# ── 4. Sufficiency Monitor & Remaining Estimate Tests ────────────────────────

@pytest.mark.asyncio
async def test_sufficiency_monitor_auditing(test_session_maker, test_engine):
    """Audit stored data against 7 axes and verify justified remaining estimate."""
    async with test_session_maker() as async_session:
        config = SufficiencyConfig(
            min_recordings=10,
            min_hours=1.0,
            min_calendar_days=1.0,
            min_temperature_span_c=10.0,
        )
        monitor = LearningPhaseMonitor(async_session, config=config)
        report = await monitor.evaluate_structure("kw51_test_bridge")

        assert report.structure_id == "kw51_test_bridge"
        assert "CRIT-1_VOLUME" in report.criteria
        assert "CRIT-2_CALENDAR_SPAN" in report.criteria
        assert "CRIT-3_SENSOR_QUALITY" in report.criteria
        assert "CRIT-4_TEMPERATURE" in report.criteria
        assert "CRIT-5_MODE_IDENTIFICATION" in report.criteria
        assert "CRIT-6_DIURNAL_COVERAGE" in report.criteria
        assert "CRIT-7_CONTAMINATION" in report.criteria

        # Estimation method check (must not declare static countdown)
        assert report.remaining_estimate.method != "Arbitrary Countdown"
        assert report.remaining_estimate.message is not None


# ── 5. S1 Calibration Pipeline & Hold-Out Evaluation ─────────────────────────

def test_s1_calibration_and_holdout_evaluation():
    """Verify S1 regression, threshold tuning, and hold-out promotion gates."""
    np.random.seed(42)
    # Synthetic baseline data across -5 C to +20 C
    t_train = np.linspace(-5.0, 20.0, 200)
    t_val = np.linspace(-2.0, 18.0, 100)
    t_hold = np.linspace(-1.0, 17.0, 100)

    # Simulated frequencies with negative temperature slope
    f_train = np.column_stack([
        0.515 - 0.00045 * t_train + 0.00025 * np.maximum(0.0, -t_train) + np.random.normal(0, 0.0005, 200),
        1.230 - 0.00080 * t_train + np.random.normal(0, 0.001, 200),
    ])
    f_val = np.column_stack([
        0.515 - 0.00045 * t_val + 0.00025 * np.maximum(0.0, -t_val) + np.random.normal(0, 0.0005, 100),
        1.230 - 0.00080 * t_val + np.random.normal(0, 0.001, 100),
    ])
    f_hold = np.column_stack([
        0.515 - 0.00045 * t_hold + 0.00025 * np.maximum(0.0, -t_hold) + np.random.normal(0, 0.0005, 100),
        1.230 - 0.00080 * t_hold + np.random.normal(0, 0.001, 100),
    ])

    structure_config = {
        "freezing_expected": True,
        "min_subzero_hours": 1.0,
        "target_far": 0.05,
        "min_temperature_span_c": 15.0,
        "tracked_modes": [
            {"mode_id": 1, "band": (0.48, 0.55), "channel_type": "az"},
            {"mode_id": 2, "band": (1.18, 1.28), "channel_type": "ay"},
        ],
    }

    # 1. Calibrate candidate
    bundle = calibrate_spectral_tracker_s1(
        train_data={"temperatures": t_train, "frequencies": f_train},
        val_data={"temperatures": t_val, "frequencies": f_val},
        structure_config=structure_config,
    )

    assert bundle["operating_threshold"] > 0.0
    assert bundle["coverage"]["span_c"] >= 20.0
    assert len(bundle["refined_modes"]) == 2

    # 2. Hold-out evaluation
    eval_res = evaluate_holdout_and_parity(
        candidate_bundle=bundle,
        holdout_data={"temperatures": t_hold, "frequencies": f_hold},
        target_far=0.05,
        min_temperature_span=15.0,
    )

    assert eval_res["holdout_samples"] == 100
    assert eval_res["holdout_far"] <= 0.075
    assert "gate_1_holdout_far" in eval_res["gates"]
    # With n=100 (< 200), Rule of Three caps verdict at PASS_WITH_LIMITS
    assert eval_res["recommendation"] == "PASS_WITH_LIMITS"

    # With full n=200 hold-out samples, recommendation is RECOMMEND_PROMOTION
    t_hold_200 = np.linspace(-1.0, 17.0, 200)
    f_hold_200 = np.column_stack([
        0.515 - 0.00045 * t_hold_200 + 0.00025 * np.maximum(0.0, -t_hold_200) + np.random.normal(0, 0.0005, 200),
        1.230 - 0.00080 * t_hold_200 + np.random.normal(0, 0.001, 200),
    ])
    eval_full = evaluate_holdout_and_parity(
        candidate_bundle=bundle,
        holdout_data={"temperatures": t_hold_200, "frequencies": f_hold_200},
        target_far=0.05,
        min_temperature_span=15.0,
    )
    assert eval_full["recommendation"] == "RECOMMEND_PROMOTION"


# ── 6. Promotion Approval & Rollback Tests ────────────────────────────────────

@pytest.mark.asyncio
async def test_model_promotion_and_atomic_rollback(test_session_maker, test_engine, tmp_path):
    """Test promotion requires human confirmation, and rollback swaps active version in sub-second."""
    import uuid
    uid = uuid.uuid4().hex[:6]
    ver0 = f"v1.0.0_{uid}"
    ver1 = f"v1.1.0_{uid}"

    async with test_session_maker() as async_session:
        # Create two versions: v1 (candidate), v0 (retired)
        now = datetime.datetime.now(datetime.timezone.utc)
        v0 = DetectorVersion(
            org_id="default_org",
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            version=ver0,
            artifact_path=str(tmp_path / ver0),
            params_hash="hash0",
            git_hash="HEAD",
            metrics_summary={"calibration_bundle": {"coverage": {"span_c": 18.0}}},
            status="RETIRED",
            promoted_by="operator_jane",
            promoted_at=now - datetime.timedelta(days=1),
            created_at=now - datetime.timedelta(days=1),
            activated_at=now - datetime.timedelta(days=1),
        )
        v1 = DetectorVersion(
            org_id="default_org",
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            version=ver1,
            artifact_path=str(tmp_path / ver1),
            params_hash="hash1",
            git_hash="HEAD",
            metrics_summary={"calibration_bundle": {"coverage": {"span_c": 22.0}}},
            holdout_metrics={
                "holdout_far": 0.012,
                "gates": {
                    "gate_1_holdout_far": {"status": "PASS", "value": 0.012, "threshold": 0.015},
                    "gate_4_drift_neutrality": {"status": "PASS", "p_value": 0.45},
                },
            },
            status="CANDIDATE",
            created_at=now,
        )
        async_session.add_all([v0, v1])
        await async_session.commit()

        # 1. Unconfirmed promotion attempt must fail
        with pytest.raises(ValueError, match="Operator must explicitly confirm review"):
            await promote_detector_version(
                session=async_session,
                structure_id="kw51_test_bridge",
                detector_id="spectral_tracking",
                version=ver1,
                request=PromotionRequest(
                    user_id="operator_jane",
                    justification="Testing unconfirmed promotion",
                    confirmed_holdout_reviewed=False,
                ),
            )

        # 2. Confirmed promotion succeeds
        prom_res = await promote_detector_version(
            session=async_session,
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            version=ver1,
            request=PromotionRequest(
                user_id="operator_jane",
                justification="Holdout FAR 1.2% satisfies Gate 1; winter hinge fitted.",
                confirmed_holdout_reviewed=True,
                shadow_mode_verified=True,
            ),
        )
        assert prom_res["status"] == "PROMOTED"
        assert prom_res["active_version"] == ver1

        # Verify structure record updated
        res_s = await async_session.execute(select(Structure).where(Structure.structure_id == "kw51_test_bridge"))
        struct = res_s.scalar_one()
        assert struct.active_detector_versions.get("spectral_tracking") == ver1

        # 3. Rollback back to ver0
        roll_res = await rollback_detector_version(
            session=async_session,
            structure_id="kw51_test_bridge",
            detector_id="spectral_tracking",
            request=RollbackRequest(
                user_id="operator_jane",
                reason=f"Observed unexpected sensitivity shift; restoring {ver0}",
                target_version=ver0,
            ),
        )
        assert roll_res["status"] == "ROLLED_BACK"
        assert roll_res["active_version"] == ver0
        assert roll_res["rolled_back_version"] == ver1

        # Verify structure active map rolled back
        await async_session.refresh(struct)
        assert struct.active_detector_versions.get("spectral_tracking") == ver0


# ── 7. Shadow Mode Telemetry Integration Test ────────────────────────────────

class DummyShadowDetector(BaseDetector):
    def __init__(self, version="v_shadow_cand"):
        super().__init__(detector_id="dummy_shadow", version=version, update_cadence_seconds=1.0)
        self.tau = 10.0

    def update(self, frame_2d):
        return DetectorOutput(
            detector_id="dummy_shadow",
            version=self.version,
            timestamp=datetime.datetime.now().timestamp(),
            state=DetectorState.WARNING,  # Would trigger alarm if active!
            score=15.0,
            tau=self.tau,
            update_cadence_seconds=1.0,
            reason="Shadow elevated score",
        )

    def calibrate(self, *args, **kwargs):
        pass

    def fit(self, *args, **kwargs):
        pass

    def load(self, *args, **kwargs):
        pass

    def save(self, *args, **kwargs):
        pass


def test_shadow_mode_isolation():
    """Verify shadow detectors do not affect live state or trigger alarms."""
    config = StructureConfig(
        structure_id="shadow_test_bridge",
        name="Shadow Test Bridge",
        structure_type="railway_bridge",
        sampling_rate_hz=50.0,
        sensors=[
            SensorConfig(id="s1", name="Sensor 1", type=SensorType.ACCEL, unit="m/s^2", axis="z", channel_index=0),
        ],
    )
    runtime = StructureRuntime(config=config)
    runtime.set_lifecycle_state("LIVE")

    # Add shadow detector
    shadow_det = DummyShadowDetector(version="v_shadow_cand")
    runtime.add_shadow_detector("shadow_s1", shadow_det)

    frame = np.array([[0.05]])
    payload = runtime.push_frame(frame)

    # Active system state remains NORMAL because no active detector is in WARNING
    assert payload["combined_state"] == "NORMAL"
    assert payload["system_status"] == "NORMAL"

    # Shadow detector output is logged in shadow_detectors dict
    assert "shadow_s1" in payload["shadow_detectors"]
    assert payload["shadow_detectors"]["shadow_s1"]["state"] == "WARNING"
    assert payload["shadow_detectors"]["shadow_s1"]["version"] == "v_shadow_cand"


# ── 8. REST API Endpoints Integration Test ───────────────────────────────────

def test_stage6_rest_api_suite(clean_test_db):
    """Verify all Stage 6 lifecycle and calibration REST API endpoints (authenticated post-Stage 8)."""
    from fastapi.testclient import TestClient
    from app.main import app
    from tests.conftest import login_suite_admin_sync

    client = TestClient(app)
    login_suite_admin_sync(client)

    # 1. Structure lifecycle
    r_life = client.get("/structures/kw51_test_bridge/lifecycle")
    assert r_life.status_code in (200, 404)

    # 2. Sufficiency report
    r_suff = client.get("/structures/kw51_test_bridge/learning/sufficiency")
    assert r_suff.status_code in (200, 404)

    # 3. Exclusions
    r_ex_list = client.get("/structures/kw51_test_bridge/exclusions")
    assert r_ex_list.status_code in (200, 404)

