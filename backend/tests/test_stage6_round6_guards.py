"""Stage 6 Round 6 Pre-Registered Governance, Parity, Sensitivity & Runtime Mutation Guards."""

from __future__ import annotations

import copy
import datetime
from types import SimpleNamespace
import uuid

import numpy as np
import pytest
from sqlalchemy import select

from app.calibration.evaluator import evaluate_holdout_and_parity
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1
from app.schemas.structure_config import ModeConfig, StructureConfig
from app.db.models import AuditLog, DetectorVersion, Structure
from app.detectors.base import DetectorState
from app.detectors.registry import StructureRegistry, StructureRuntime
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.evaluation.detectors.spectral_tracker_s1 import SpectralTracker_S1
from app.ingestion.base import EventType, Frame, LifecycleEvent
from app.lifecycle.promotion import PromotionRequest, promote_detector_version


def _make_clean_kw51_window(
    n_samples: int = 15000,
    fs: float = 50.0,
    temp_c: float = 10.0,
    freqs_hz: tuple[float, float, float] = (0.51, 1.23, 1.89),
    rng_seed: int = 42,
) -> np.ndarray:
    rng = np.random.default_rng(rng_seed)
    t = np.arange(n_samples, dtype=np.float64) / fs
    f1, f2, f3 = freqs_hz
    s_z1 = 0.05 * np.sin(2.0 * np.pi * f1 * t) + 0.05 * np.sin(2.0 * np.pi * f3 * t)
    s_y2 = 0.05 * np.sin(2.0 * np.pi * f2 * t)
    noise = rng.normal(0.0, 0.002, size=(n_samples, 4))
    arr = np.zeros((n_samples, 5), dtype=np.float32)
    arr[:, 0] = (s_z1 + noise[:, 0]).astype(np.float32)
    arr[:, 1] = (s_y2 + noise[:, 1]).astype(np.float32)
    arr[:, 2] = (s_z1 + noise[:, 2]).astype(np.float32)
    arr[:, 3] = (s_z1 + noise[:, 3]).astype(np.float32)
    arr[:, 4] = np.float32(temp_c)
    return arr


def _calibrated_3mode_bundle() -> tuple[dict, dict]:
    temps_tr = np.linspace(2.0, 22.0, 80)
    temps_va = np.linspace(3.0, 21.0, 40)
    rng = np.random.default_rng(123)
    f_tr = np.column_stack([
        0.512 - 0.0004 * temps_tr + rng.normal(0, 0.0008, len(temps_tr)),
        1.235 - 0.0008 * temps_tr + rng.normal(0, 0.0012, len(temps_tr)),
        1.895 - 0.0011 * temps_tr + rng.normal(0, 0.0015, len(temps_tr)),
    ])
    f_va = np.column_stack([
        0.512 - 0.0004 * temps_va + rng.normal(0, 0.0008, len(temps_va)),
        1.235 - 0.0008 * temps_va + rng.normal(0, 0.0012, len(temps_va)),
        1.895 - 0.0011 * temps_va + rng.normal(0, 0.0015, len(temps_va)),
    ])
    bun = calibrate_spectral_tracker_s1(
        train_data={"temperatures": temps_tr, "frequencies": f_tr},
        val_data={"temperatures": temps_va, "frequencies": f_va},
        structure_config={
            "target_far": 0.05,
            "freezing_expected": False,
            "min_subzero_hours": 24.0,
            "temp_min_c": 1.5,
            "temp_max_c": 23.5,
            "tracked_modes": [
                {"mode_id": 1, "band": (0.48, 0.55), "channel_type": "az"},
                {"mode_id": 2, "band": (1.18, 1.28), "channel_type": "ay"},
                {"mode_id": 3, "band": (1.80, 2.00), "channel_type": "az"},
            ],
        },
    )
    hold = {"temperatures": temps_va, "frequencies": f_va}
    return bun, hold


def test_r6_gate1_sensitivity_companion_rejects_trivial_zero_firing_and_gate7b_dual_neg_controls() -> None:
    """Item 3: Zero-firing tau=1e9 MUST FAIL Gate 1 even with 0% FAR; Gate 7B rejects BOTH AUC & recall branches."""
    bun, hold = _calibrated_3mode_bundle()
    bun["sensitivity_report"] = {
        "mds_inst_pct": 2.0,
        "mds_ewma_pct": 0.6,
        "changed_val_auc": 0.92,
        "changed_val_ewma_recall": 0.85,
    }
    ev_normal = evaluate_holdout_and_parity(bun, hold, frozen_reference_bundle=bun, target_far=0.05)
    assert ev_normal["gates"]["gate_1_holdout_far"]["far_within_limit"] is True
    assert ev_normal["gates"]["gate_1_holdout_far"]["sensitivity_companion"]["status"] == "PASS"
    assert ev_normal["gates"]["gate_1_holdout_far"]["sensitivity_companion"]["recall"] >= 0.80
    assert ev_normal["gates"]["gate_1_holdout_far"]["status"] in ("PASS", "PASS_WITH_LIMITS")

    # Negative control 1 (Trivial zero-firing detector tau = 1e9): 0% FAR -> Gate 1 MUST FAIL
    b_zero = copy.deepcopy(bun)
    b_zero["operating_threshold"] = 1.0e9
    ev_zero = evaluate_holdout_and_parity(b_zero, hold, frozen_reference_bundle=b_zero, target_far=0.05)
    assert ev_zero["holdout_far"] == 0.0
    assert ev_zero["gates"]["gate_1_holdout_far"]["far_within_limit"] is True
    assert ev_zero["gates"]["gate_1_holdout_far"]["sensitivity_companion"]["recall"] == 0.0
    assert ev_zero["gates"]["gate_1_holdout_far"]["sensitivity_companion"]["status"] == "FAIL"
    assert ev_zero["gates"]["gate_1_holdout_far"]["status"] == "FAIL"
    assert ev_zero["recommendation"] == "REJECT"

    # Negative control 2 (Gate 7B AUC branch fails even when recall passes)
    b_auc_fail = copy.deepcopy(bun)
    b_auc_fail["sensitivity_report"] = {
        "mds_inst_pct": 2.0,
        "mds_ewma_pct": 0.6,
        "changed_val_auc": 0.72,
        "changed_val_ewma_recall": 0.90,
    }
    ev_auc = evaluate_holdout_and_parity(b_auc_fail, hold)
    g7b_a = ev_auc["gates"]["gate_7b_changed_state_sensitivity"]
    assert g7b_a["status"] == "FAIL"
    assert g7b_a["auc_branch_passed"] is False
    assert g7b_a["recall_branch_passed"] is True

    # Negative control 3 (Gate 7B Recall branch fails even when AUC passes >= 0.85)
    b_rec_fail = copy.deepcopy(bun)
    b_rec_fail["sensitivity_report"] = {
        "mds_inst_pct": 2.0,
        "mds_ewma_pct": 0.6,
        "changed_val_auc": 0.92,
        "changed_val_ewma_recall": 0.05,
    }
    ev_rec = evaluate_holdout_and_parity(b_rec_fail, hold)
    g7b_r = ev_rec["gates"]["gate_7b_changed_state_sensitivity"]
    assert g7b_r["status"] == "FAIL"
    assert g7b_r["auc_branch_passed"] is True
    assert g7b_r["recall_branch_passed"] is False
    assert ev_rec["recommendation"] == "REJECT"


def test_r6_gate5_independent_protocol_b_reference_and_always_tested_neg_control() -> None:
    """Item 2: Gate 5 compares against independent SpectralTracker_S1 reference & always sets negative_control_tested=True."""
    temps = np.linspace(3.0, 21.0, 60)
    rng = np.random.default_rng(77)
    freqs = np.column_stack([
        0.512 - 0.0004 * temps + rng.normal(0, 0.0008, len(temps)),
        1.235 - 0.0008 * temps + rng.normal(0, 0.0012, len(temps)),
        1.895 - 0.0011 * temps + rng.normal(0, 0.0015, len(temps)),
    ])
    # Fit independent Protocol B SpectralTracker_S1 reference on identical [az, ay, az] pre-extracted features
    s1_ref = SpectralTracker_S1(
        temp_model_type="linear",
        channel_names=["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az", "tVL"],
        channel_axes=["az", "ay", "az", "az", "temp"],
    )
    from sklearn.linear_model import HuberRegressor as _HR
    X = temps.reshape(-1, 1)
    s1_mods, s1_res = [], []
    for m in range(3):
        reg = _HR(epsilon=1.35, alpha=1e-4, max_iter=500).fit(X, freqs[:, m])
        s1_mods.append({"coef": [float(c) for c in reg.coef_], "intercept": float(reg.intercept_)})
        s1_res.append(freqs[:, m] - reg.predict(X))
    R = np.column_stack(s1_res)
    cov_inv = np.linalg.pinv(np.cov(R, rowvar=False) + np.eye(3) * 1e-6)
    ref_bundle = {
        "reference_name": "SpectralTracker_S1 (Protocol B on [az, ay, az])",
        "temperature_models": s1_mods,
        "covariance_inv": cov_inv.tolist(),
    }

    cand_bundle = calibrate_spectral_tracker_s1(
        train_data={"temperatures": temps, "frequencies": freqs},
        val_data={"temperatures": temps, "frequencies": freqs},
        structure_config={"target_far": 0.05, "freezing_expected": False, "min_subzero_hours": 24.0},
    )
    ev = evaluate_holdout_and_parity(
        cand_bundle,
        {"temperatures": temps, "frequencies": freqs},
        frozen_reference_bundle=ref_bundle,
    )
    g5 = ev["gates"]["gate_5_frozen_parity"]
    assert g5["status"] == "PASS"
    assert g5["max_diff"] < 1e-5
    assert g5["negative_control_tested"] is True
    assert g5["perturbation_detected"] is True
    assert g5["negative_control"]["verified"] is True
    assert "SpectralTracker_S1" in g5["reference_name"]


@pytest.mark.asyncio
async def test_r6_runtime_refuses_non_active_and_promotion_refuses_gate3_or_companion_failure(test_session_maker) -> None:
    """Item 1: Runtime rejects non-ACTIVE records cleanly; promotion refuses Gate 3 FAIL / zero-firing Gate 1 FAIL and leaves status CANDIDATE."""
    cfg = StructureConfig.from_yaml("configs/kw51.yaml")
    reg = StructureRegistry()
    rt = reg.add(cfg, load_artifacts=False)
    yaml_tau = float(rt.detectors["spectral_tracking"].tau)

    for bad_status in ("CANDIDATE", "RETIRED", "ROLLED_BACK", "REJECTED"):
        bad_rec = SimpleNamespace(
            id=999,
            detector_id="spectral_tracking",
            version=f"v_bad_{bad_status.lower()}",
            status=bad_status,
            artifact_path=None,
            params_hash="deadbeef",
            metrics_summary={
                "calibration_bundle": {
                    "temperature_models": [{"coef": [0.0], "intercept": 0.5 + 0.5 * m} for m in range(4)],
                    "covariance_inv": (np.eye(4) * 250000.0).tolist(),
                    "operating_threshold": 12.34,
                }
            },
            temperature_min_c=1.5,
            temperature_max_c=23.5,
        )
        with pytest.raises(ValueError, match="Runtime refusal: cannot apply non-ACTIVE"):
            rt.apply_active_detector_version(bad_rec)
        # Runtime remains YAML_DEFAULT and untouched
        assert float(rt.detectors["spectral_tracking"].tau) == pytest.approx(yaml_tau)
        assert rt.detector_threshold_sources["spectral_tracking"] == "YAML_DEFAULT"

    # Promotion must refuse Gate 3 FAIL even if recommendation was spoofed, keeping candidate status CANDIDATE
    async with test_session_maker() as session:
        sid = "kw51_r6_gov_test"
        existing = (await session.execute(select(Structure).where(Structure.structure_id == sid))).scalar_one_or_none()
        if existing is None:
            session.add(Structure(structure_id=sid, org_id="default_org", name="Gov Bridge", structure_type="bridge", lifecycle_state="REVIEW"))
            await session.commit()

        ver_g3 = f"v_g3_fail_{uuid.uuid4().hex[:6]}"
        dv = DetectorVersion(
            org_id="default_org",
            structure_id=sid,
            detector_id="spectral_tracking",
            version=ver_g3,
            artifact_path="artifacts/kw51/nonexistent",
            params_hash=f"h_{ver_g3}",
            git_hash="HEAD",
            holdout_metrics={
                "recommendation": "PASS_WITH_LIMITS",  # spoofed missing Gate 3 guard check
                "gates": {
                    "gate_1_holdout_far": {"status": "PASS", "value": 0.0, "threshold": 0.015, "sensitivity_companion": {"status": "PASS", "recall": 1.0, "min_recall": 0.8}},
                    "gate_3_modal_stability": {"status": "FAIL", "scatter_limit": 0.015},
                },
            },
            metrics_summary={"calibration_bundle": {"covariance_inv": (np.eye(3) * 1e5).tolist()}},
            status="CANDIDATE",
        )
        session.add(dv)
        await session.commit()

        with pytest.raises(ValueError, match="Gate 3 Modal Stability"):
            await promote_detector_version(
                session,
                sid,
                "spectral_tracking",
                ver_g3,
                PromotionRequest(
                    user_id="qa_auditor",
                    justification="Attempting to promote failed Gate 3 candidate",
                    confirmed_holdout_reviewed=True,
                    shadow_mode_verified=True,
                    bypass_shadow_check=False,
                ),
            )
        refreshed = (
            await session.execute(
                select(DetectorVersion).where(DetectorVersion.structure_id == sid, DetectorVersion.version == ver_g3)
            )
        ).scalar_one()
        assert refreshed.status == "CANDIDATE"

        # Companion failure must also be refused
        ver_comp = f"v_comp_fail_{uuid.uuid4().hex[:6]}"
        dv2 = DetectorVersion(
            org_id="default_org",
            structure_id=sid,
            detector_id="spectral_tracking",
            version=ver_comp,
            artifact_path="artifacts/kw51/nonexistent",
            params_hash=f"h_{ver_comp}",
            git_hash="HEAD",
            holdout_metrics={
                "recommendation": "RECOMMEND_PROMOTION",
                "gates": {
                    "gate_1_holdout_far": {
                        "status": "PASS",
                        "value": 0.0,
                        "threshold": 0.015,
                        "sensitivity_companion": {"status": "FAIL", "recall": 0.0, "min_recall": 0.8},
                    },
                },
            },
            metrics_summary={"calibration_bundle": {"covariance_inv": (np.eye(3) * 1e5).tolist()}},
            status="CANDIDATE",
        )
        session.add(dv2)
        await session.commit()
        with pytest.raises(ValueError, match="minimum-sensitivity companion"):
            await promote_detector_version(
                session,
                sid,
                "spectral_tracking",
                ver_comp,
                PromotionRequest(
                    user_id="qa_auditor",
                    justification="Attempting to promote zero-firing candidate",
                    confirmed_holdout_reviewed=True,
                    shadow_mode_verified=True,
                    bypass_shadow_check=False,
                ),
            )


def test_r6_spectral_tracking_and_registry_runtime_boundaries_and_ewma_persistence() -> None:
    """Item 7: Tight boundary & AST mutation-killing tests on SpectralTrackingDetector & StructureRuntime."""

    det = SpectralTrackingDetector(
        detector_id="spectral_tracking",
        update_cadence_seconds=300.0,
        modes=[
            ModeConfig(name="Mode 1 (Vertical)", band_hz=(0.48, 0.55), channel_type="az"),
            ModeConfig(name="Mode 2 (Lateral)", band_hz=(1.18, 1.28), channel_type="ay"),
            ModeConfig(name="Mode 3 (Vertical)", band_hz=(1.80, 2.00), channel_type="az"),
        ],
        channel_axes=["az", "ay", "az", "az", "temp"],
        sensor_ids=["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az", "tVL"],
        params={
            "operating_threshold_tau": 10.0,
            "ewma_tau": 5.0,
            "ewma_min_observations": 10,
            "persistence_k": 2,
            "slow_drift_ewma_span": 20,
            "window_sec": 300.0,
            "fs": 50.0,
        },
    )
    bundle = {
        "temperature_models": [
            {"coef": [0.0], "intercept": 0.51},
            {"coef": [0.0], "intercept": 1.23},
            {"coef": [0.0], "intercept": 1.89},
        ],
        "covariance_inv": (np.eye(3) * 1.0e5).tolist(),
        "operating_threshold": 10.0,
        "ewma_tau": 5.0,
        "coverage": {"t_min_c": 1.5, "t_max_c": 23.5, "healthy_hours": 50.0},
    }
    det.apply_artifact_bundle(bundle, manifest={"version": "v_r6_unit", "model_hash": "h123"})

    # Temperature boundaries: exactly 1.5 and 23.5 are inside; 1.49 and 23.51 -> LOW_CONFIDENCE
    out_lo = det.update(_make_clean_kw51_window(temp_c=1.49))
    assert out_lo.state == DetectorState.LOW_CONFIDENCE
    det.reset_state()
    out_hi = det.update(_make_clean_kw51_window(temp_c=23.51))
    assert out_hi.state == DetectorState.LOW_CONFIDENCE

    # Exact t_min = 1.50 and t_max = 23.50 are valid
    det.reset_state()
    out_edge_lo = det.update(_make_clean_kw51_window(temp_c=1.50))
    assert out_edge_lo.state in (DetectorState.NORMAL, DetectorState.WARNING)
    det.reset_state()
    out_edge_hi = det.update(_make_clean_kw51_window(temp_c=23.50))
    assert out_edge_hi.state in (DetectorState.NORMAL, DetectorState.WARNING)

    # EWMA min_observations == 10 warmup guard and drift_advisory flip at exact observation 10
    det.reset_state()
    shifted_win = _make_clean_kw51_window(temp_c=10.0, freqs_hz=(0.500, 1.210, 1.860))
    for i in range(1, 10):
        o = det.update(shifted_win)
        assert o.details["ewma_obs_count"] == i
        assert o.details["drift_advisory"] is False  # < 10 must NEVER raise drift_advisory
    o10 = det.update(shifted_win)
    assert o10.details["ewma_obs_count"] == 10
    assert o10.details["ewma_score"] >= 5.0
    assert o10.details["drift_advisory"] is True

    # Persistence exact equality (score >= tau) vs decay (max(0, c-1)) and K=2 CRITICAL transition
    det.reset_state()
    det.tau = float(det._compute_mahalanobis(np.array([0.505, 1.225, 1.885]), 10.0)[0])
    # Mock window whose extracted frequencies hit exact above tau -> WARNING -> CRITICAL
    win_above = _make_clean_kw51_window(temp_c=10.0, freqs_hz=(0.495, 1.200, 1.850))
    o1 = det.update(win_above)
    assert o1.state == DetectorState.WARNING
    assert o1.details["consecutive_alerts"] == 1
    o2 = det.update(win_above)
    assert o2.state == DetectorState.CRITICAL
    assert o2.details["consecutive_alerts"] == 2
    # Normal step decays consecutive_alerts 2 -> 1 (WARNING), then 1 -> 0 (NORMAL)
    win_norm = _make_clean_kw51_window(temp_c=10.0, freqs_hz=(0.510, 1.230, 1.890))
    o3 = det.update(win_norm)
    assert o3.details["consecutive_alerts"] == 1
    assert o3.state == DetectorState.WARNING
    o4 = det.update(win_norm)
    assert o4.details["consecutive_alerts"] == 0
    assert o4.state == DetectorState.NORMAL

    # Runtime max_gap expiry check on StructureRuntime
    cfg = StructureConfig.from_yaml("configs/kw51.yaml")
    rt = StructureRuntime(config=cfg)
    rt.detectors["spectral_tracking"] = det
    det.reset_state()
    t0 = datetime.datetime(2019, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)
    # Feed 2 recordings separated by 4h (<= 24h) -> state carries over
    for r_i, h_off in enumerate([0.0, 4.0]):
        t_ns = int((t0 + datetime.timedelta(hours=h_off)).timestamp() * 1e9)
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="s1", timestamp_ns=t_ns, details={"recording_id": f"r{r_i}"}))
        rt.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_ns, fs=50.0, samples=win_above, seq=r_i, source_id="s1", flags={"historical_replay": True, "recording_id": f"r{r_i}"}))
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id="kw51", source_id="s1", timestamp_ns=t_ns + int(300e9), details={"recording_id": f"r{r_i}"}))
    assert det.consecutive_alerts == 2
    assert det.ewma_obs_count == 2

    # Feed recording separated by 25h (> 24h) -> resets persistence & EWMA
    t_gap_ns = int((t0 + datetime.timedelta(hours=29.5)).timestamp() * 1e9)
    rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="s1", timestamp_ns=t_gap_ns, details={"recording_id": "r_gap"}))
    assert det.consecutive_alerts == 0
    assert det.ewma_obs_count == 0
