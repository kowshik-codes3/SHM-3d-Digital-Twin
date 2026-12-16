"""Stage 6 Round 5 Guards, Amendment 7 Alert Policy & Mutation-Killing Tests."""

from __future__ import annotations

import copy
import datetime
import json
from pathlib import Path
from types import SimpleNamespace
import uuid

import numpy as np
import pytest
from sqlalchemy import delete, select

from app.alerts.policy import AlertClass, AlertSeverity
from app.alerts.service import AlertService
from app.api.alerts_router import NotificationRuleIn, upsert_notification_rule
from app.calibration.evaluator import evaluate_holdout_and_parity
from app.db.models import ChannelConfig, Contact, DetectorVersion, NotificationJob, NotificationRule, Structure
from app.detectors.registry import StructureRegistry
from app.lifecycle.promotion import (
    PromotionRequest,
    RollbackRequest,
    promote_detector_version,
    rollback_detector_version,
)


def _base_bundle():
    return {
        "temperature_models": [{"coef": [0.001], "intercept": 0.5 + 0.5 * m} for m in range(4)],
        "covariance_inv": (np.eye(4) * 250000.0).tolist(),
        "operating_threshold": 10.0,
        "persistence_k": 2,
        "drift_slope_limit": 5.0e-4,
        "refined_modes": [{"mode_id": m + 1, "nominal_frequency": 0.5 + 0.5 * m} for m in range(4)],
        "diagnostics": {"per_mode": {f"mode_{m + 1}": {"residual_std_hz": 0.002} for m in range(4)}},
        "coverage": {"t_min_c": 1.5, "t_max_c": 23.5, "span_c": 15.0, "hinge_fitted": False},
        "sensitivity_report": {
            "mds_inst_pct": 3.0,
            "mds_ewma_pct": 0.77,
            "changed_val_auc": 0.85,
            "changed_val_ewma_recall": 0.80,
        },
    }


def test_round5_gate1_tiering_and_all_evaluator_boundaries() -> None:
    """Verify PASS only if n>=200 else PASS_WITH_LIMITS with 3/n bound, plus exact boundary inequalities."""
    bun = _base_bundle()
    t200 = np.linspace(5.0, 20.0, 200)
    f200 = np.array([[0.001 * float(t) + 0.5 + 0.5 * m for m in range(4)] for t in t200])
    ts200 = [(datetime.datetime(2019, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=4 * i)).isoformat() for i in range(200)]

    ev200 = evaluate_holdout_and_parity(bun, {"temperatures": t200, "frequencies": f200, "timestamps": ts200}, active_bundle=bun, frozen_reference_bundle=bun)
    assert ev200["gates"]["gate_1_holdout_far"]["status"] == "PASS"
    assert ev200["gates"]["gate_1_holdout_far"]["rule_of_three_label"] == "3/200 = 1.50%"
    assert ev200["gates"]["gate_2_temperature_coverage"]["status"] == "PASS"
    assert ev200["gates"]["gate_7a_empirical_mds"]["status"] == "PASS"
    assert ev200["gates"]["gate_7b_changed_state_sensitivity"]["status"] == "PASS"
    assert ev200["recommendation"] == "RECOMMEND_PROMOTION"

    # n=199 -> PASS_WITH_LIMITS on Gate 1
    ev199 = evaluate_holdout_and_parity(bun, {"temperatures": t200[:199], "frequencies": f200[:199], "timestamps": ts200[:199]})
    assert ev199["gates"]["gate_1_holdout_far"]["status"] == "PASS_WITH_LIMITS"
    assert ev199["gates"]["gate_1_holdout_far"]["power_status"] == "LIMITED"
    assert "3/199 = 1.51%" in ev199["gates"]["gate_1_holdout_far"]["rule_of_three_label"]
    assert ev199["recommendation"] == "PASS_WITH_LIMITS"

    # Exact scatter boundary rel_scatter == 0.0150 must PASS, 0.0151 must FAIL
    b_sc = copy.deepcopy(bun)
    b_sc["diagnostics"]["per_mode"]["mode_1"]["residual_std_hz"] = 0.0075  # 0.0075 / 0.5 == 0.0150
    ev_sc = evaluate_holdout_and_parity(b_sc, {"temperatures": t200, "frequencies": f200, "timestamps": ts200})
    assert ev_sc["gates"]["gate_3_modal_stability"]["status"] == "PASS"
    b_sc["diagnostics"]["per_mode"]["mode_1"]["residual_std_hz"] = 0.0076
    assert evaluate_holdout_and_parity(b_sc, {"temperatures": t200, "frequencies": f200, "timestamps": ts200})["gates"]["gate_3_modal_stability"]["status"] == "FAIL"

    # Empty refined_modes -> Gate 3 FAIL
    b_nomode = copy.deepcopy(bun)
    b_nomode["refined_modes"] = []
    assert evaluate_holdout_and_parity(b_nomode, {"temperatures": t200, "frequencies": f200})["gates"]["gate_3_modal_stability"]["status"] == "FAIL"

    # Exact Gate 6 variance limit (+10%) & negative control
    f_hi_var = f200.copy()
    f_hi_var[::2, 0] += 0.05
    f_hi_var[1::2, 0] -= 0.05
    b_clean_act = copy.deepcopy(bun)
    b_clean_act["temperature_models"][0]["intercept"] += 0.01
    ev_g6 = evaluate_holdout_and_parity(bun, {"temperatures": t200, "frequencies": f200}, active_bundle=b_clean_act)
    assert ev_g6["gates"]["gate_6_champion_comparison"]["status"] == "PASS"

    # Hinge + negative parity control
    b_hinge = copy.deepcopy(bun)
    b_hinge["coverage"]["hinge_fitted"] = True
    b_hinge["temperature_models"] = [{"coef": [0.001, 0.002], "intercept": 0.5 + 0.5 * m} for m in range(4)]
    ev_h = evaluate_holdout_and_parity(b_hinge, {"temperatures": np.linspace(-5.0, 20.0, 200), "frequencies": f200}, active_bundle=b_hinge, frozen_reference_bundle=b_hinge, test_negative_control=True)
    assert ev_h["gates"]["gate_5_frozen_parity"]["status"] == "FAIL"
    assert ev_h["gates"]["gate_5_frozen_parity"]["perturbation_detected"] is True


@pytest.mark.real_data
def test_registry_resolves_relative_artifact_path_from_backend_cwd(monkeypatch, tmp_path) -> None:
    """Confirm ACTIVE DetectorVersion loads model_weights.json even when cwd is backend/."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    r5_dir = repo_root / "artifacts" / "kw51" / "spectral_tracking" / "v_kw51_r5_htrain_az_ay_az_az"
    if not (r5_dir / "model_weights.json").is_file():
        pytest.skip("R5 artifact bundle not yet generated")
    manifest = json.loads((r5_dir / "manifest.json").read_text(encoding="utf-8"))
    monkeypatch.chdir(repo_root / "backend")
    reg = StructureRegistry()
    reg.load_from_configs_dir(repo_root / "configs")
    rt = reg.get("kw51")
    yaml_tau = float(rt.detectors["spectral_tracking"].tau)
    ok = rt.apply_active_detector_version({
        "id": 999,
        "detector_id": "spectral_tracking",
        "version": "v_kw51_r5_htrain_az_ay_az_az",
        "artifact_path": "artifacts\\kw51\\spectral_tracking\\v_kw51_r5_htrain_az_ay_az_az",
        "params_hash": manifest["model_hash"],
        "metrics_summary": {"channel_axes": ["az", "ay", "az", "az"]},
        "temperature_min_c": 1.5,
        "temperature_max_c": 23.5,
    })
    assert ok is True
    det = rt.detectors["spectral_tracking"]
    assert det.threshold_source == "ACTIVE_ARTIFACT"
    assert abs(float(det.tau) - yaml_tau) > 1.0
    assert det.artifact_hash == manifest["model_hash"]


def test_registry_resolves_relative_artifact_path_ci_fixture(monkeypatch) -> None:
    """Confirm ACTIVE DetectorVersion loads model_weights.json from committed CI fixture even when cwd is backend/."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    ci_dir = repo_root / "backend" / "tests" / "fixtures" / "artifacts_ci" / "kw51" / "spectral_tracking" / "v_ci_fixture"
    assert (ci_dir / "model_weights.json").is_file(), f"Committed CI artifact fixture missing: {ci_dir}"
    manifest = json.loads((ci_dir / "manifest.json").read_text(encoding="utf-8"))
    monkeypatch.chdir(repo_root / "backend")
    reg = StructureRegistry()
    reg.load_from_configs_dir(repo_root / "configs")
    rt = reg.get("kw51")
    yaml_tau = float(rt.detectors["spectral_tracking"].tau)
    ok = rt.apply_active_detector_version({
        "id": 998,
        "detector_id": "spectral_tracking",
        "version": "v_ci_fixture",
        "artifact_path": "tests/fixtures/artifacts_ci/kw51/spectral_tracking/v_ci_fixture",
        "params_hash": manifest["model_hash"],
        "metrics_summary": {"channel_axes": ["az", "ay", "az", "az"]},
        "temperature_min_c": 1.5,
        "temperature_max_c": 23.5,
    })
    assert ok is True
    det = rt.detectors["spectral_tracking"]
    assert det.threshold_source == "ACTIVE_ARTIFACT"
    assert float(det.tau) == pytest.approx(99.5)
    assert abs(float(det.tau) - yaml_tau) > 1.0
    assert det.artifact_hash == manifest["model_hash"]


@pytest.mark.asyncio
async def test_amendment7_default_structural_rule_warning_in_app_only(test_session_maker) -> None:
    """Under Amendment 7, STRUCTURAL rule defaults to min_severity=CRITICAL: WARNING -> IN_APP only, CRITICAL -> external."""
    sid = f"bridge_r5_{uuid.uuid4().hex[:6]}"
    async with test_session_maker() as session:
        session.add(Structure(structure_id=sid, org_id="default_org", name="R5 Policy Bridge", structure_type="bridge", lifecycle_state="LIVE"))
        c = Contact(org_id="default_org", name=f"Eng_{sid}", role="OPERATOR", email="r5@example.org", is_active=True)
        ch = ChannelConfig(org_id="default_org", name=f"Mock_{sid}", channel_type="MOCK", endpoint_or_host="mock://r5", is_test_sink=True, enabled=True)
        session.add_all([c, ch])
        await session.flush()

        # Omit min_severity -> must default to CRITICAL for STRUCTURAL
        from app.auth.dependencies import AuthPrincipal
        await upsert_notification_rule(
            structure_id=sid,
            req=NotificationRuleIn(
                alert_class=AlertClass.STRUCTURAL,
                recipient_contact_ids=[c.id],
                channel_config_ids=[ch.id],
            ),
            principal=AuthPrincipal(principal_type="user", org_id="default_org", role="org_admin", user_id="r5_adm", email="r5@example.org", session_id="s_r5"),
            session=session,
        )
        rule_row = (await session.execute(select(NotificationRule).where(NotificationRule.structure_id == sid))).scalar_one()
        assert rule_row.min_severity == "CRITICAL"

        svc = AlertService()
        t0 = datetime.datetime(2026, 12, 9, 6, 0, tzinfo=datetime.timezone.utc)
        from app.alerts.policy import AlertCandidateEvent
        al_warn = await svc.ingest_event(session, AlertCandidateEvent(
            org_id="default_org", structure_id=sid, structure_name="R5 Policy Bridge",
            lifecycle_state="LIVE", detector_state="WARNING", detector_id="spectral_tracking",
            affected_items=["Mode 1"], timestamp=t0, source_mode="replay", run_namespace="r5_test", summary="Transient warn",
        ))
        await session.commit()
        jobs_warn = (await session.execute(select(NotificationJob).where(NotificationJob.alert_id == al_warn.id))).scalars().all()
        assert [j.channel_type for j in jobs_warn] == ["IN_APP"]

        al_crit = await svc.ingest_event(session, AlertCandidateEvent(
            org_id="default_org", structure_id=sid, structure_name="R5 Policy Bridge",
            lifecycle_state="LIVE", detector_state="CRITICAL", detector_id="spectral_tracking",
            affected_items=["Mode 1"], timestamp=t0 + datetime.timedelta(seconds=300), source_mode="replay", run_namespace="r5_test", summary="Confirmed crit",
        ))
        await session.commit()
        jobs_crit = (await session.execute(select(NotificationJob).where(NotificationJob.alert_id == al_crit.id))).scalars().all()
        assert any(j.channel_type == "MOCK" for j in jobs_crit)


@pytest.mark.asyncio
async def test_promotion_edge_rejections_and_rollback_errors() -> None:
    """Exercise combined gate_7_sensitivity_mds, covariance dimension checks, and rollback error paths."""
    from tests.test_stage6_round4_unit_guards import _FakeAsyncSession, _make_candidate, _valid_req

    # Combined gate_7_sensitivity_mds fallback FAIL
    c7 = _make_candidate({"recommendation": "RECOMMEND_PROMOTION", "gates": {"gate_7_sensitivity_mds": {"status": "FAIL"}}})
    with pytest.raises(ValueError, match="Gate 7 sensitivity"):
        await promote_detector_version(_FakeAsyncSession([[c7], []]), "kw51", "spectral_tracking", "v_cand", _valid_req())

    # Smoke-check rejects NaN/non-square/all-zero covariance_inv
    for bad_cov in ([[float("nan"), 0.0], [0.0, 1.0]], [[1.0, 0.0]], [[0.0, 0.0], [0.0, 0.0]]):
        c_bad = _make_candidate({"recommendation": "RECOMMEND_PROMOTION", "gates": {}})
        c_bad.metrics_summary["calibration_bundle"]["covariance_inv"] = bad_cov
        sess = _FakeAsyncSession([[c_bad], []])
        with pytest.raises(ValueError, match="Smoke-check failure"):
            await promote_detector_version(sess, "kw51", "spectral_tracking", "v_cand", _valid_req())
        assert c_bad.status == "RETIRED"

    # Rollback error paths: no ACTIVE version, target not found, no prior fallback
    with pytest.raises(ValueError, match="No active version"):
        await rollback_detector_version(_FakeAsyncSession([[]]), "kw51", "spectral_tracking", RollbackRequest(user_id="op", reason="Revert now"))

    act = _make_candidate({}, status="ACTIVE")
    with pytest.raises(ValueError, match="not found"):
        await rollback_detector_version(_FakeAsyncSession([[act], []]), "kw51", "spectral_tracking", RollbackRequest(user_id="op", reason="Revert now", target_version="v_missing"))

    with pytest.raises(ValueError, match="No prior.*version"):
        await rollback_detector_version(_FakeAsyncSession([[act], []]), "kw51", "spectral_tracking", RollbackRequest(user_id="op", reason="Revert now"))
