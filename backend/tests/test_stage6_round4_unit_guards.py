"""Unit tests for Stage 6 Round 4 guards, Gate 7A/7B promotion rejection, evaluator, and state machine."""

from __future__ import annotations

import copy
import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
import uuid

import numpy as np
import pytest

from app.calibration.evaluator import evaluate_holdout_and_parity
from app.core.config import settings
from app.detectors.registry import StructureRegistry
from app.lifecycle.promotion import (
    PromotionRequest,
    RollbackRequest,
    promote_detector_version,
    rollback_detector_version,
)
from app.lifecycle.state_machine import (
    IllegalStateTransitionError,
    StructureLifecycleState,
    compute_payload_status,
    get_allowed_transitions,
    is_structural_alarm_suppressed,
    transition_structure_lifecycle,
    validate_transition,
)
from app.schemas.structure_config import StructureConfig


class _FakeResult:
    def __init__(self, items: List[Any]) -> None:
        self._items = items

    def scalar_one_or_none(self) -> Any:
        return self._items[0] if self._items else None

    def scalars(self) -> "_FakeScalars":
        return _FakeScalars(self._items)


class _FakeScalars:
    def __init__(self, items: List[Any]) -> None:
        self._items = items

    def all(self) -> List[Any]:
        return list(self._items)

    def first(self) -> Any:
        return self._items[0] if self._items else None


class _FakeAsyncSession:
    """Minimal AsyncSession stub supporting execute() query responses for promotion unit tests."""

    def __init__(self, responses: List[List[Any]]) -> None:
        self._responses = list(responses)
        self.added: List[Any] = []
        self.committed: int = 0

    async def execute(self, stmt: Any) -> _FakeResult:
        items = self._responses.pop(0) if self._responses else []
        return _FakeResult(items)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.committed += 1


def _make_candidate(holdout_metrics: dict, status: str = "CANDIDATE") -> SimpleNamespace:
    return SimpleNamespace(
        id=101,
        org_id="default_org",
        structure_id="kw51",
        detector_id="spectral_tracking",
        version="v_cand",
        artifact_path="",
        params_hash="abc123",
        metrics_summary={
            "calibration_bundle": {
                "covariance_inv": np.eye(4).tolist(),
                "coverage": {"t_min_c": 1.5, "t_max_c": 23.5},
                "axis_map": ["az", "ay", "az", "az"],
                "channel_axes": ["az", "ay", "az", "az"],
            }
        },
        holdout_metrics=holdout_metrics,
        status=status,
        promoted_by=None,
        promoted_at=None,
        promotion_justification=None,
        rollback_reason=None,
        activated_at=None,
    )


def _valid_req(**overrides: Any) -> PromotionRequest:
    base = {
        "user_id": "qa_engineer",
        "justification": "Verified holdout criteria for testing",
        "confirmed_holdout_reviewed": True,
        "shadow_mode_verified": True,
        "bypass_shadow_check": False,
    }
    base.update(overrides)
    return PromotionRequest(**base)


def test_eval_gate7_direct_branches() -> None:
    bundle = {
        "temperature_models": [{"coef": [0.0], "intercept": 0.5 + 0.5 * m} for m in range(4)],
        "covariance_inv": (np.eye(4) * 250000.0).tolist(),
        "operating_threshold": 15.0,
        "refined_modes": [{"mode_id": m + 1, "nominal_frequency": 0.5 + 0.5 * m} for m in range(4)],
        "diagnostics": {"per_mode": {f"mode_{m + 1}": {"residual_std_hz": 0.002} for m in range(4)}},
        "coverage": {"t_min_c": 0.0, "t_max_c": 30.0, "span_c": 22.0, "hinge_fitted": False},
    }
    holdout = {
        "temperatures": np.linspace(5.0, 20.0, 220),
        "frequencies": np.tile([0.5, 1.0, 1.5, 2.0], (220, 1)),
    }
    # Pass both 7A and 7B
    b_ok = {
        **bundle,
        "sensitivity_report": {
            "mds_inst_pct": 2.5,
            "mds_ewma_pct": 0.70,
            "changed_val_auc": 0.90,
            "changed_val_ewma_recall": 0.85,
        },
    }
    ev_ok = evaluate_holdout_and_parity(b_ok, holdout)
    assert ev_ok["gates"]["gate_7a_empirical_mds"]["status"] == "PASS"
    assert ev_ok["gates"]["gate_7b_changed_state_sensitivity"]["status"] == "PASS"
    assert ev_ok["gates"]["gate_7_sensitivity_mds"]["status"] == "PASS"
    assert ev_ok["recommendation"] == "RECOMMEND_PROMOTION"

    # Fail 7A (mds_inst > 3.0)
    b_7a_inst = copy.deepcopy(b_ok)
    b_7a_inst["sensitivity_report"]["mds_inst_pct"] = 3.5
    ev_7a_i = evaluate_holdout_and_parity(b_7a_inst, holdout)
    assert ev_7a_i["gates"]["gate_7a_empirical_mds"]["status"] == "FAIL"
    assert ev_7a_i["recommendation"] == "REJECT"

    # Fail 7A (mds_ewma > 0.77)
    b_7a_ew = copy.deepcopy(b_ok)
    b_7a_ew["sensitivity_report"]["mds_ewma_pct"] = 0.85
    ev_7a_e = evaluate_holdout_and_parity(b_7a_ew, holdout)
    assert ev_7a_e["gates"]["gate_7a_empirical_mds"]["status"] == "FAIL"
    assert ev_7a_e["recommendation"] == "REJECT"

    # Fail 7B (changed_val_auc < 0.85)
    b_7b_auc = copy.deepcopy(b_ok)
    b_7b_auc["sensitivity_report"]["changed_val_auc"] = 0.80
    ev_7b_a = evaluate_holdout_and_parity(b_7b_auc, holdout)
    assert ev_7b_a["gates"]["gate_7b_changed_state_sensitivity"]["status"] == "FAIL"
    assert ev_7b_a["recommendation"] == "REJECT"

    # Boundary checks on envelope, persistence, timestamps, Rule-of-Three N, Gates 1/2/3/4/5/6/7A/7B
    t_exact = np.concatenate([[0.0], np.linspace(2.0, 22.0, 198), [30.0]])  # exact 200 in [0, 30], wait: [2..22] + 0.0 + 30.0 -> 200
    f_exact = np.tile([0.5, 1.0, 1.5, 2.0], (200, 1))
    ts_exact = [
        (datetime.datetime(2019, 1, 1, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=4 * i)).isoformat()
        for i in range(200)
    ]
    # Make first 3 points exceed tau=15.0 (persistence_k=2 -> 2 consecutive exceedances out of 199 pairs -> 2/199 = 0.0101 <= 0.015 PASS)
    f_exact[0, 0] = 0.509  # 250000 * 0.009^2 = 20.25 > 15.0
    f_exact[1, 0] = 0.509
    f_exact[2, 0] = 0.509
    b_exact = copy.deepcopy(b_ok)
    b_exact["coverage"] = {"t_min_c": 0.0, "t_max_c": 30.0, "span_c": 15.0, "hinge_fitted": False}
    b_exact["sensitivity_report"] = {
        "mds_inst_pct": 3.0,
        "mds_ewma_pct": 0.77,
        "changed_val_auc": 0.85,
        "changed_val_ewma_recall": 0.80,
    }
    ev_exact = evaluate_holdout_and_parity(
        b_exact,
        {"temperatures": t_exact, "frequencies": f_exact, "timestamps": ts_exact},
        frozen_reference_bundle=b_exact,
        active_bundle=b_exact,
        test_negative_control=False,
    )
    assert ev_exact["holdout_samples"] == 200
    assert ev_exact["gates"]["gate_1_holdout_far"]["power_status"] == "ADEQUATE"
    assert ev_exact["gates"]["gate_1_holdout_far"]["status"] == "PASS"
    assert ev_exact["gates"]["gate_2_temperature_coverage"]["status"] == "PASS"
    assert ev_exact["gates"]["gate_3_modal_stability"]["status"] == "PASS"
    assert ev_exact["gates"]["gate_5_frozen_parity"]["status"] == "PASS"
    assert ev_exact["gates"]["gate_7a_empirical_mds"]["status"] == "PASS"
    assert ev_exact["gates"]["gate_7b_changed_state_sensitivity"]["status"] == "PASS"

    # Exactly 60 samples -> LIMITED, exactly 59 -> INSUFFICIENT, span=14.9 -> WARNING
    b_warn_span = copy.deepcopy(b_exact)
    b_warn_span["coverage"] = {"t_min_c": None, "t_max_c": None, "span_c": 14.9, "hinge_fitted": False}
    ev_60 = evaluate_holdout_and_parity(
        b_warn_span,
        {"temperatures": np.linspace(0.0, 20.0, 60), "frequencies": np.tile([0.5, 1.0, 1.5, 2.0], (60, 1))},
    )
    assert ev_60["holdout_samples"] == 60
    assert ev_60["gates"]["gate_1_holdout_far"]["power_status"] == "LIMITED"
    assert ev_60["gates"]["gate_2_temperature_coverage"]["status"] == "WARNING"
    assert ev_60["recommendation"] == "PASS_WITH_LIMITS"

    ev_59 = evaluate_holdout_and_parity(
        b_exact,
        {"temperatures": np.full(59, -5.0), "frequencies": np.tile([0.5, 1.0, 1.5, 2.0], (59, 1))},
    )
    assert ev_59["holdout_samples"] == 0
    assert ev_59["holdout_far"] == 0.0
    assert ev_59["gates"]["gate_1_holdout_far"]["power_status"] == "INSUFFICIENT"

    # persistence_k=1 and exact boundary score == tau (must NOT count as exceedance because > tau; use exact binary fraction 1/128)
    b_k1 = copy.deepcopy(b_exact)
    b_k1["persistence_k"] = 1
    b_k1["operating_threshold"] = 15.2587890625  # 250000 * (1/128)^2 exact IEEE-754
    f_eq = np.tile([0.5, 1.0, 1.5, 2.0], (10, 1))
    f_eq[0, 0] = 0.5 + (1.0 / 128.0)  # 0.5078125 exact -> d2 == 15.2587890625 == operating_threshold
    ev_k1 = evaluate_holdout_and_parity(b_k1, {"temperatures": np.linspace(5.0, 15.0, 10), "frequencies": f_eq})
    assert ev_k1["holdout_far"] == 0.0
    # Strict > fails Gate 1 when FAR exceeds 0.015
    f_hi = np.tile([0.5, 1.0, 1.5, 2.0], (10, 1))
    f_hi[:, 0] = 0.510  # 250000 * 0.01^2 = 25.0 > 15.2587890625
    ev_hi = evaluate_holdout_and_parity(b_k1, {"temperatures": np.linspace(5.0, 15.0, 10), "frequencies": f_hi})
    assert ev_hi["gates"]["gate_1_holdout_far"]["status"] == "FAIL"
    assert ev_hi["recommendation"] == "REJECT"

    # Gate 3 scatter > 0.015 -> FAIL
    b_g3 = copy.deepcopy(b_exact)
    b_g3["diagnostics"]["per_mode"]["mode_1"]["residual_std_hz"] = 0.05
    ev_g3 = evaluate_holdout_and_parity(b_g3, {"temperatures": np.linspace(5.0, 15.0, 10), "frequencies": np.tile([0.5, 1.0, 1.5, 2.0], (10, 1))})
    assert ev_g3["gates"]["gate_3_modal_stability"]["status"] == "FAIL"

    # Slope p_value fallback when only 2 points & sample_cadence_days fallback
    ev_2 = evaluate_holdout_and_parity(b_exact, {"temperatures": np.array([5.0, 10.0]), "frequencies": np.tile([0.5, 1.0, 1.5, 2.0], (2, 1))})
    assert ev_2["drift_p_value"] == 1.0

    # Fail 7B (changed_val_ewma_recall < 0.80)
    b_7b_rec = copy.deepcopy(b_ok)
    b_7b_rec["sensitivity_report"]["changed_val_ewma_recall"] = 0.75
    ev_7b_r = evaluate_holdout_and_parity(b_7b_rec, holdout)
    assert ev_7b_r["gates"]["gate_7b_changed_state_sensitivity"]["status"] == "FAIL"
    assert ev_7b_r["recommendation"] == "REJECT"

    # Hinge fitted, envelope filtering, limited/insufficient sample tiers, Gate 6 champion comparison & Gate 5 neg control
    bundle_hinge = {
        "temperature_models": [{"coef": [0.0, 0.0], "intercept": 0.5 + 0.5 * m} for m in range(4)],
        "covariance_inv": (np.eye(4) * 250000.0).tolist(),
        "operating_threshold": 15.0,
        "refined_modes": [{"mode_id": m + 1, "nominal_frequency": 0.5 + 0.5 * m} for m in range(4)],
        "diagnostics": {"per_mode": {f"mode_{m + 1}": {"residual_std_hz": 0.002} for m in range(4)}},
        "coverage": {"t_min_c": 2.0, "t_max_c": 22.0, "span_c": 20.0, "hinge_fitted": True},
    }
    hold_limited = {
        "temperatures": np.concatenate([np.linspace(-2.0, 1.0, 10), np.linspace(3.0, 20.0, 70)]),
        "frequencies": np.tile([0.5, 1.0, 1.5, 2.0], (80, 1)),
    }
    ev_lim = evaluate_holdout_and_parity(
        bundle_hinge,
        hold_limited,
        active_bundle=bundle_hinge,
        frozen_reference_bundle=bundle_hinge,
        test_negative_control=False,
    )
    assert ev_lim["gates"]["gate_1_holdout_far"]["power_status"] == "LIMITED"
    assert ev_lim["gates"]["gate_6_champion_comparison"]["status"] == "PASS"
    assert ev_lim["recommendation"] == "PASS_WITH_LIMITS"

    ev_neg = evaluate_holdout_and_parity(
        bundle_hinge,
        {"temperatures": np.linspace(3.0, 10.0, 20), "frequencies": np.tile([0.5, 1.0, 1.5, 2.0], (20, 1))},
        frozen_reference_bundle=bundle_hinge,
        test_negative_control=True,
    )
    assert ev_neg["gates"]["gate_5_frozen_parity"]["status"] == "FAIL"
    assert ev_neg["gates"]["gate_1_holdout_far"]["power_status"] == "INSUFFICIENT"


@pytest.mark.asyncio
async def test_promotion_guards_mock_session() -> None:
    cand_ok = _make_candidate({"recommendation": "RECOMMEND_PROMOTION", "gates": {}})
    # Missing confirmation / shadow check
    with pytest.raises(ValueError, match="confirm review"):
        await promote_detector_version(_FakeAsyncSession([]), "kw51", "spectral_tracking", "v_cand", _valid_req(confirmed_holdout_reviewed=False))
    with pytest.raises(ValueError, match="shadow mode verification"):
        await promote_detector_version(_FakeAsyncSession([]), "kw51", "spectral_tracking", "v_cand", _valid_req(shadow_mode_verified=False))

    # Rejects missing candidate / already active / open alerts
    with pytest.raises(ValueError, match="not found"):
        await promote_detector_version(_FakeAsyncSession([[]]), "kw51", "spectral_tracking", "v_cand", _valid_req())
    already = _make_candidate({"recommendation": "RECOMMEND_PROMOTION", "gates": {}}, status="ACTIVE")
    res_al = await promote_detector_version(_FakeAsyncSession([[already]]), "kw51", "spectral_tracking", "v_cand", _valid_req())
    assert res_al["status"] == "ALREADY_ACTIVE"

    with pytest.raises(ValueError, match="open structural alert"):
        await promote_detector_version(_FakeAsyncSession([[cand_ok], [SimpleNamespace(id=1)]]), "kw51", "spectral_tracking", "v_cand", _valid_req())

    # Rejects empty user/justification, prod bypass, REJECT verdict, and corrupt covariance smoke-check
    with pytest.raises(ValueError, match="valid user identifier"):
        await promote_detector_version(_FakeAsyncSession([]), "kw51", "spectral_tracking", "v_cand", _valid_req(user_id="   "))
    with pytest.raises(ValueError, match="operational justification"):
        await promote_detector_version(_FakeAsyncSession([]), "kw51", "spectral_tracking", "v_cand", PromotionRequest.model_construct(user_id="qa", justification="abc", confirmed_holdout_reviewed=True, shadow_mode_verified=True, bypass_shadow_check=False))
    orig_env = settings.ENVIRONMENT
    try:
        settings.ENVIRONMENT = "production"
        with pytest.raises(ValueError, match="bypass_shadow_check"):
            await promote_detector_version(_FakeAsyncSession([]), "kw51", "spectral_tracking", "v_cand", _valid_req(bypass_shadow_check=True, shadow_mode_verified=False))
    finally:
        settings.ENVIRONMENT = orig_env

    rej_c = _make_candidate({"recommendation": "REJECT", "gates": {}})
    with pytest.raises(ValueError, match="REJECT verdict"):
        await promote_detector_version(_FakeAsyncSession([[rej_c], []]), "kw51", "spectral_tracking", "v_cand", _valid_req())

    corrupt_c = _make_candidate({"recommendation": "RECOMMEND_PROMOTION", "gates": {}})
    corrupt_c.metrics_summary["calibration_bundle"]["covariance_inv"] = [[0.0, 0.0], [0.0, 0.0]]
    with pytest.raises(ValueError, match="Smoke-check failure"):
        await promote_detector_version(_FakeAsyncSession([[corrupt_c], []]), "kw51", "spectral_tracking", "v_cand", _valid_req())

    # Rejects each gate failure (1, 4, 5, 6, 7A, 7B, combined 7)
    for key, msg in [
        ("gate_1_holdout_far", "Gate 1"),
        ("gate_4_drift_neutrality", "Gate 4"),
        ("gate_5_frozen_parity", "Gate 5"),
        ("gate_6_champion_comparison", "degraded"),
        ("gate_7a_empirical_mds", "Gate 7A Empirical MDS"),
        ("gate_7b_changed_state_sensitivity", "Gate 7B Changed-State Sensitivity"),
        ("gate_7_sensitivity_mds", "Gate 7 sensitivity"),
    ]:
        bad_c = _make_candidate({"recommendation": "PASS", "gates": {key: {"status": "FAIL"}}})
        sess = _FakeAsyncSession([[bad_c], []])
        with pytest.raises(ValueError, match=msg):
            await promote_detector_version(sess, "kw51", "spectral_tracking", "v_cand", _valid_req())

    # Happy path with runtime_registry active hot-swap check
    good_c = _make_candidate({
        "recommendation": "RECOMMEND_PROMOTION",
        "holdout_far": 0.0,
        "gates": {
            "gate_1_holdout_far": {"status": "PASS"},
            "gate_7a_empirical_mds": {"status": "PASS"},
            "gate_7b_changed_state_sensitivity": {"status": "PASS"},
        },
    })
    good_c.metrics_summary["calibration_bundle"]["temperature_models"] = [{"coef": [0.0], "intercept": 0.5 + 0.5 * m} for m in range(4)]
    good_c.metrics_summary["calibration_bundle"]["operating_threshold"] = 17.77
    reg = StructureRegistry()
    cfg = StructureConfig.from_yaml(Path(__file__).resolve().parents[2] / "configs" / "kw51.yaml")
    rt = reg.add(cfg, load_artifacts=False)
    struct = SimpleNamespace(
        structure_id="kw51",
        org_id="default_org",
        active_detector_versions={},
        calibrated_coverage={},
        lifecycle_state="REVIEW",
        lifecycle_updated_at=None,
    )
    sess_ok = _FakeAsyncSession([[good_c], [], [], [struct], [struct]])
    # 5-char boundary justification must be accepted (kills len < 5 vs len <= 5 mutant)
    res_5ch = await promote_detector_version(
        _FakeAsyncSession([[copy.deepcopy(good_c)], [], [], [copy.deepcopy(struct)], [copy.deepcopy(struct)]]),
        "kw51",
        "spectral_tracking",
        "v_cand",
        _valid_req(justification="valid"),
    )
    assert res_5ch["status"] == "PROMOTED"
    res_ok = await promote_detector_version(sess_ok, "kw51", "spectral_tracking", "v_cand", _valid_req(), runtime_registry=reg)
    assert res_ok["status"] == "PROMOTED"
    assert rt.detectors["spectral_tracking"].tau == pytest.approx(17.77)
    assert rt.detectors["spectral_tracking"].threshold_source == "ACTIVE_ARTIFACT"


@pytest.mark.asyncio
async def test_lifecycle_state_machine_legal_and_illegal_transitions() -> None:
    struct = SimpleNamespace(structure_id="kw51", org_id="default_org", lifecycle_state="REVIEW", lifecycle_updated_at=None)
    sess = _FakeAsyncSession([[struct]])
    ns = await transition_structure_lifecycle(sess, "kw51", StructureLifecycleState.LIVE, "qa", "Approved promotion")
    assert ns == StructureLifecycleState.LIVE
    assert sess.committed == 1

    # Illegal transition RETIRED -> LIVE, missing structure, no-op same state
    with pytest.raises(ValueError, match="not found"):
        await transition_structure_lifecycle(_FakeAsyncSession([[]]), "missing", StructureLifecycleState.LIVE, "qa", "Missing")
    assert (await transition_structure_lifecycle(_FakeAsyncSession([[SimpleNamespace(structure_id="kw51", org_id="default_org", lifecycle_state="LIVE", lifecycle_updated_at=None)]]), "kw51", "LIVE", "qa", "Noop")) == StructureLifecycleState.LIVE
    retired = SimpleNamespace(structure_id="kw51", org_id="default_org", lifecycle_state="RETIRED", lifecycle_updated_at=None)
    with pytest.raises(IllegalStateTransitionError):
        await transition_structure_lifecycle(_FakeAsyncSession([[retired]]), "kw51", StructureLifecycleState.LIVE, "qa", "Invalid")

    assert "LIVE" in get_allowed_transitions(StructureLifecycleState.REVIEW)
    assert get_allowed_transitions("RETIRED") == []
    assert is_structural_alarm_suppressed("LEARNING") is True
    assert is_structural_alarm_suppressed("LIVE") is False
    assert compute_payload_status("LIVE", "CRITICAL") == "CRITICAL"
    assert compute_payload_status("LEARNING", "CRITICAL") == "LEARNING"
    assert compute_payload_status("LEARNING", "CRITICAL", sensor_fault_active=True) == "SENSOR_FAULT"
    assert compute_payload_status("LEARNING", "LOW_CONFIDENCE") == "LOW_CONFIDENCE"

    # Rollback guard + happy path mock check
    active_row = SimpleNamespace(id=2, org_id="default_org", structure_id="kw51", detector_id="spectral_tracking", version="v2", status="ACTIVE", rollback_reason=None)
    fallback_row = SimpleNamespace(
        id=1,
        org_id="default_org",
        structure_id="kw51",
        detector_id="spectral_tracking",
        version="v1",
        status="RETIRED",
        holdout_metrics={"recommendation": "APPROVE"},
        promoted_at=datetime.datetime.now(datetime.timezone.utc),
        activated_at=None,
        artifact_path="",
        params_hash="h1",
        metrics_summary={
            "calibration_bundle": {
                "temperature_models": [{"coef": [0.0], "intercept": 0.5 + 0.5 * m} for m in range(4)],
                "covariance_inv": np.eye(4).tolist(),
                "operating_threshold": 14.2,
                "coverage": {"t_min_c": 1.5, "t_max_c": 23.5},
                "axis_map": ["az", "ay", "az", "az"],
                "channel_axes": ["az", "ay", "az", "az"],
            }
        },
    )
    struct_rb = SimpleNamespace(structure_id="kw51", active_detector_versions={}, calibrated_coverage={})
    reg_rb = StructureRegistry()
    cfg_rb = StructureConfig.from_yaml(Path(__file__).resolve().parents[2] / "configs" / "kw51.yaml")
    rt_rb = reg_rb.add(cfg_rb, load_artifacts=False)
    rb_res = await rollback_detector_version(
        _FakeAsyncSession([[active_row], [fallback_row], [struct_rb]]),
        "kw51",
        "spectral_tracking",
        RollbackRequest(user_id="qa", reason="Revert to prior stable v1"),
        runtime_registry=reg_rb,
    )
    assert rb_res["active_version"] == "v1"
    assert rt_rb.detectors["spectral_tracking"].tau == pytest.approx(14.2)
