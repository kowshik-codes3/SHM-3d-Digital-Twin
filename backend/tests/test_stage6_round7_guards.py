"""Stage 6 Round 7 Governance, NO_VALID_CALIBRATION, Axis-Map Refusal, DB Trigger, and Post-Hoc Label Tests."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import sys
import uuid

import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy import text

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.policy import AlertCandidateEvent
from app.alerts.service import AlertService
from app.calibration.evaluator import evaluate_holdout_and_parity
from app.core.structure_registry import DEFAULT_BRIDGE_CONFIG
from app.db.models import AuditLog, Base, DetectorVersion, Structure
from app.detectors.registry import StructureRegistry, StructureRuntime
from app.lifecycle.state_machine import (
    IllegalStateTransitionError,
    StructureLifecycleState,
    compute_payload_status,
    is_structural_alarm_suppressed,
    validate_transition,
)
from app.schemas.structure_config import (
    DetectorConfig,
    ModeConfig,
    SensorConfig,
    SensorType,
    StructureConfig,
)


def _kw51_test_config(sid: str = "kw51") -> StructureConfig:
    return StructureConfig(
        structure_id=sid,
        name=f"KW51 Test ({sid})",
        structure_type="bridge",
        fs=50.0,
        sensors=[
            SensorConfig(id="aBD11Az", name="Pier11_Vertical_Az", type=SensorType.ACCEL, unit="m/s^2", axis="az", channel_index=0),
            SensorConfig(id="aBD17Ay", name="Pier17_Lateral_Ay", type=SensorType.ACCEL, unit="m/s^2", axis="ay", channel_index=1),
            SensorConfig(id="aBD17Az", name="Pier17_Vertical_Az", type=SensorType.ACCEL, unit="m/s^2", axis="az", channel_index=2),
            SensorConfig(id="aBD23Az", name="Pier23_Vertical_Az", type=SensorType.ACCEL, unit="m/s^2", axis="az", channel_index=3),
            SensorConfig(id="tVL", name="Ambient_Temp", type=SensorType.TEMP, unit="degC", channel_index=4),
        ],
        modes=[
            ModeConfig(name="Mode 1 (Vertical)", band_hz=(0.48, 0.55), channel_type="az"),
            ModeConfig(name="Mode 2 (Lateral)", band_hz=(1.18, 1.28), channel_type="ay"),
            ModeConfig(name="Mode 3 (Vertical)", band_hz=(1.80, 2.00), channel_type="az"),
            ModeConfig(name="Mode 4 (Vertical)", band_hz=(2.35, 2.52), channel_type="az"),
        ],
        detectors=[DetectorConfig(detector_id="spectral_tracking", type="spectral_tracking", update_cadence_seconds=300.0)],
    )


@pytest_asyncio.fixture
async def clean_r7_db(test_engine, test_session_maker):
    async with test_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text(
                "TRUNCATE TABLE false_alarm_feedback, notification_attempts, notification_jobs, "
                "alert_history, alerts, events, maintenance_windows, detector_versions, structures, audit_log "
                "RESTART IDENTITY CASCADE;"
            )
        )
    async with test_session_maker() as session:
        await session.execute(
            text(
                "INSERT INTO orgs (id, name, timezone, digest_hour_local, digest_minute_local) "
                "VALUES ('default_org', 'Default Org', 'UTC', 7, 0) ON CONFLICT (id) DO NOTHING;"
            )
        )
        await session.commit()
    yield


@pytest.mark.asyncio
async def test_db_trigger_and_constraint_reject_unaudited_active_version(clean_r7_db, test_session_maker):
    """Item 2: Direct SQL/ORM INSERT/UPDATE setting status='ACTIVE' without promotion/audit fails at DB level."""
    sid = f"r7_db_{uuid.uuid4().hex[:6]}"
    async with test_session_maker() as s:
        s.add(Structure(structure_id=sid, org_id="default_org", name="DB Guard Bridge", structure_type="bridge", lifecycle_state="REVIEW"))
        await s.flush()
        s.add(
            DetectorVersion(
                org_id="default_org",
                structure_id=sid,
                detector_id="spectral_tracking",
                version="v_cand_1",
                artifact_path="artifacts/test/v_cand_1",
                params_hash="a" * 64,
                git_hash="HEAD",
                status="CANDIDATE",
            )
        )
        await s.commit()

    # 1. Negative control A: Direct UPDATE setting status='ACTIVE' with NULL promoted_by -> CHECK fails immediately
    async with test_session_maker() as s1:
        with pytest.raises(Exception) as exc1:
            await s1.execute(text("UPDATE detector_versions SET status='ACTIVE' WHERE structure_id=:sid AND version='v_cand_1'"), {"sid": sid})
            await s1.commit()
        assert "ck_detector_versions_active_has_promotion" in str(exc1.value) or "CHECK" in str(exc1.value).upper()
        await s1.rollback()

    # 2. Negative control B: Direct UPDATE WITH promoted_by & promoted_at, but NO matching AuditLog -> Trigger fails!
    async with test_session_maker() as s2:
        await s2.execute(
            text(
                "UPDATE detector_versions SET status='ACTIVE', promoted_by='rogue_sql', promoted_at=now() "
                "WHERE structure_id=:sid AND version='v_cand_1'"
            ),
            {"sid": sid},
        )
        with pytest.raises(Exception) as exc2:
            await s2.commit()
        assert "DB guard violation" in str(exc2.value)
        await s2.rollback()

    # 3. Stage 8 Part 0b negative control: Two-step bypass (manual AuditLog + direct UPDATE status='ACTIVE') MUST fail
    async with test_session_maker() as s3:
        now = datetime.datetime.now(datetime.timezone.utc)
        s3.add(
            AuditLog(
                org_id="default_org",
                user_id="lead_eng",
                action="MODEL_PROMOTION",
                target_type="DETECTOR_VERSION",
                target_id="spectral_tracking:v_cand_1",
                details={"structure_id": sid, "detector_id": "spectral_tracking", "version": "v_cand_1"},
                created_at=now,
            )
        )
        await s3.flush()
        with pytest.raises(Exception) as exc3:
            await s3.execute(
                text(
                    "UPDATE detector_versions SET status='ACTIVE', promoted_by='lead_eng', promoted_at=:ts "
                    "WHERE structure_id=:sid AND version='v_cand_1'"
                ),
                {"sid": sid, "ts": now},
            )
            await s3.commit()
        assert "promote_detector_version_secure" in str(exc3.value) or "DB guard violation" in str(exc3.value)
        await s3.rollback()

    # 4. Positive control: SECURITY DEFINER promote_detector_version_secure promotes + inserts audit atomically
    async with test_session_maker() as s4:
        res_aud = await s4.execute(
            text(
                "SELECT promote_detector_version_secure('default_org', :sid, 'spectral_tracking', 'v_cand_1', 'lead_eng', 'Authorized Stage 6/8 test promotion')"
            ),
            {"sid": sid},
        )
        audit_id = res_aud.scalar_one()
        assert int(audit_id) > 0
        await s4.commit()


def test_runtime_refuses_axis_map_mismatch_and_superseded_artifacts(tmp_path):
    """Item 1: Runtime refuses artifacts with mismatched channel_axes, mismatched mode axis, or SUPERSEDED status."""
    cfg = _kw51_test_config("kw51")
    rt = StructureRuntime(cfg)

    base_bundle = {
        "temperature_models": [{"coef": [0.0], "intercept": float(x)} for x in (0.51, 1.24, 1.90, 2.45)],
        "covariance_inv": np.eye(4).tolist(),
        "operating_threshold": 22.0,
    }

    # Negative control 1: Legacy wrong [ay, az, ay, az] axes vs config [az, ay, az, az] -> MUST fail
    with pytest.raises(ValueError, match="axis map"):
        rt.apply_active_detector_version({
            "detector_id": "spectral_tracking",
            "version": "v_bad_legacy_axes",
            "status": "ACTIVE",
            "metrics_summary": {"calibration_bundle": {**base_bundle, "channel_axes": ["ay", "az", "ay", "az"]}},
        })

    # Negative control 2: 3-channel axis map [az, ay, az] on 4-channel config [az, ay, az, az] -> MUST fail
    with pytest.raises(ValueError, match="axis map"):
        rt.apply_active_detector_version({
            "detector_id": "spectral_tracking",
            "version": "v_bad_len_axes",
            "status": "ACTIVE",
            "metrics_summary": {"calibration_bundle": {**base_bundle, "channel_axes": ["az", "ay", "az"]}},
        })

    # Negative control 3: SUPERSEDED status in holdout_metrics -> MUST fail
    with pytest.raises(ValueError, match="SUPERSEDED"):
        rt.apply_active_detector_version({
            "detector_id": "spectral_tracking",
            "version": "v_kw51_s1_20261128_172304",
            "status": "ACTIVE",
            "holdout_metrics": {"status": "SUPERSEDED"},
            "metrics_summary": {"calibration_bundle": {**base_bundle, "channel_axes": ["az", "ay", "az", "az"]}},
        })

    # Negative control 4: Disk artifact metadata with wrong axes -> load_detector_artifacts MUST fail
    art_dir = tmp_path / "kw51" / "spectral_tracking" / "v_bad_disk"
    art_dir.mkdir(parents=True)
    rt.artifacts_base_dir = tmp_path
    (art_dir / "metadata.json").write_text(json.dumps({"fs": 50.0, "channel_axes": ["ay", "az", "ay", "az"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="axis map"):
        rt.load_detector_artifacts(version="v_bad_disk")

    # Positive control: Valid ACTIVE bundle with exact matching [az, ay, az, az] loads cleanly
    ok = rt.apply_active_detector_version({
        "detector_id": "spectral_tracking",
        "version": "v_good_axes",
        "status": "ACTIVE",
        "metrics_summary": {"calibration_bundle": {**base_bundle, "channel_axes": ["az", "ay", "az", "az"]}},
    })
    assert ok is True
    assert rt.detector_axis_maps["spectral_tracking"] == ["az", "ay", "az", "az"]


@pytest.mark.asyncio
async def test_no_valid_calibration_suppresses_structural_keeps_quality_and_surfaces_reason(clean_r7_db, test_session_maker):
    """Item 1: Structure with zero valid ACTIVE versions enters NO_VALID_CALIBRATION; structural OFF, quality/source ON, LOW_CONFIDENCE reason visible."""
    cfg = _kw51_test_config("kw51")
    reg = StructureRegistry()
    rt = reg.add(cfg, load_artifacts=False)

    async with test_session_maker() as session:
        session.add(Structure(structure_id="kw51", org_id="default_org", name="KW51", structure_type="bridge", lifecycle_state="LIVE"))
        await session.commit()

        applied = await reg.load_active_versions_from_db(session)
        assert applied == 0

    # Entered NO_VALID_CALIBRATION cleanly
    assert rt.lifecycle_state == StructureLifecycleState.NO_VALID_CALIBRATION.value
    assert is_structural_alarm_suppressed(rt.lifecycle_state) is True
    assert compute_payload_status("NO_VALID_CALIBRATION", "CRITICAL", sensor_fault_active=False) == "LOW_CONFIDENCE"
    assert compute_payload_status("NO_VALID_CALIBRATION", "CRITICAL", sensor_fault_active=True) == "SENSOR_FAULT"

    # Cannot jump directly NO_VALID_CALIBRATION -> LIVE
    with pytest.raises(IllegalStateTransitionError):
        validate_transition(StructureLifecycleState.NO_VALID_CALIBRATION, StructureLifecycleState.LIVE)

    # Detector spectral_tracking returns LOW_CONFIDENCE instead of firing YAML structural alarms
    t_vec = np.arange(250) / 50.0
    frame = np.zeros((250, 5), dtype=np.float32)
    frame[:, 0] = 0.05 * np.sin(2 * np.pi * 0.51 * t_vec)
    frame[:, 1] = 0.05 * np.sin(2 * np.pi * 1.24 * t_vec)
    frame[:, 2] = 0.05 * np.sin(2 * np.pi * 1.90 * t_vec)
    frame[:, 3] = 0.05 * np.sin(2 * np.pi * 2.45 * t_vec)
    frame[:, 4] = 10.0
    det_out = rt.detectors["spectral_tracking"].update(frame)
    rt.latest_outputs["spectral_tracking"] = det_out
    assert (det_out.state.value if hasattr(det_out.state, "value") else str(det_out.state)) == "LOW_CONFIDENCE"

    payload = rt.format_telemetry(frame[-1])
    assert payload["lifecycle_state"] == "NO_VALID_CALIBRATION"
    assert payload["combined_state"] == "LOW_CONFIDENCE"
    assert payload["structural_alarms_suppressed"] is True
    assert payload["data_quality_alerts_active"] is True
    assert payload["source_alerts_active"] is True
    assert "NO_VALID_CALIBRATION" in str(payload["low_confidence_reason"])
    assert "LOW_CONFIDENCE" in str(payload["low_confidence_reason"])

    # AlertService gating under NO_VALID_CALIBRATION: STRUCTURAL suppressed; SENSOR_FAULT / SOURCE_DOWN fire MAINTENANCE
    svc = AlertService()
    now = datetime.datetime.now(datetime.timezone.utc)
    async with test_session_maker() as session:
        a_struct = await svc.ingest_event(
            session,
            AlertCandidateEvent(
                structure_id="kw51",
                structure_name="KW51",
                lifecycle_state="NO_VALID_CALIBRATION",
                detector_state="CRITICAL",
                detector_id="spectral_tracking",
                timestamp=now,
                affected_items=["Mode 1"],
                summary="Suppressed structural alert test",
                source_mode="live",
            ),
        )
        assert a_struct is None

        a_fault = await svc.ingest_event(
            session,
            AlertCandidateEvent(
                structure_id="kw51",
                structure_name="KW51",
                lifecycle_state="NO_VALID_CALIBRATION",
                detector_state="SENSOR_FAULT",
                detector_id="quality_layer",
                timestamp=now,
                affected_items=["aBD17Ay"],
                summary="Single-channel flatline during NO_VALID_CALIBRATION",
                source_mode="live",
            ),
        )
        assert a_fault is not None and a_fault.alert_class == "MAINTENANCE"

        a_src = await svc.ingest_event(
            session,
            AlertCandidateEvent(
                structure_id="kw51",
                structure_name="KW51",
                lifecycle_state="NO_VALID_CALIBRATION",
                detector_state="SOURCE_DOWN",
                detector_id="ingestion_source",
                timestamp=now,
                affected_items=["ingestion"],
                summary="Source stream interrupted during NO_VALID_CALIBRATION",
                source_mode="live",
            ),
        )
        assert a_src is not None and a_src.alert_class == "MAINTENANCE"


def test_gate_3_marked_post_hoc_amendment_2():
    """Item 4: Gate 3 1.5% scatter limit explicitly carries POST-HOC Amendment 2 provenance."""
    rng = np.random.default_rng(7)
    T = np.linspace(1.5, 22.0, 220)
    slopes = [0.0001, -0.0002, 0.0003]
    intercepts = [0.51, 1.24, 1.90]
    F = np.column_stack([s * T + b + rng.normal(0, 0.002, len(T)) for s, b in zip(slopes, intercepts)])
    bundle = {
        "temperature_models": [{"coef": [s], "intercept": b} for s, b in zip(slopes, intercepts)],
        "covariance_inv": (np.eye(3) * 250000.0).tolist(),
        "operating_threshold": 16.0,
        "ewma_tau": 6.0,
        "coverage": {"temp_min_c": 1.5, "temp_max_c": 22.0, "hinge_fitted": False},
    }
    t0_dt = datetime.datetime(2019, 1, 1, tzinfo=datetime.timezone.utc)
    res = evaluate_holdout_and_parity(
        bundle,
        {
            "temperatures": T,
            "frequencies": F,
            "timestamps": [t0_dt + datetime.timedelta(minutes=10 * k) for k in range(len(T))],
        },
    )
    g3 = res["gates"]["gate_3_modal_stability"]
    assert "[POST-HOC]" in g3["label"]
    assert "Amendment 2" in g3["label"]
    assert "POST_HOC (Amendment 2" in g3["limit_origin"]
