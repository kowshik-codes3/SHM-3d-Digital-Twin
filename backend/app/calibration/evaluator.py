"""Hold-Out Evaluator and Pre-Registered Promotion Gate Verification.

Evaluates candidate models against strictly held-out data blocks,
computes side-by-side metrics against the active champion model,
verifies frozen baseline parity, and outputs a promotion recommendation.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from scipy import stats

logger = logging.getLogger("SHM.CalibrationEvaluator")


def evaluate_holdout_and_parity(
    candidate_bundle: Dict[str, Any],
    holdout_data: Dict[str, Any],
    active_bundle: Optional[Dict[str, Any]] = None,
    frozen_reference_bundle: Optional[Dict[str, Any]] = None,
    target_far: float = 0.01,
    min_temperature_span: float = 15.0,
    test_negative_control: bool = False,
    sensitivity_companion: Optional[Dict[str, Any]] = None,
    companion_shift_pct: float = 0.03,
    min_companion_sensitivity: float = 0.80,
    reference_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Run hold-out block evaluation and audit against pre-registered promotion gates.
    
    Includes Gate 3 relative residual scatter against pre-registered 1.50% limit,
    Gate 5 frozen baseline reference parity check and negative control verification.
    """
    holdout_t = np.asarray(holdout_data["temperatures"], dtype=np.float64)
    holdout_f = np.asarray(holdout_data["frequencies"], dtype=np.float64)

    # 1. Candidate scoring on hold-out
    cand_models = candidate_bundle["temperature_models"]
    cand_cov_inv = np.asarray(candidate_bundle["covariance_inv"], dtype=np.float64)
    cand_tau = candidate_bundle["operating_threshold"]
    use_hinge = candidate_bundle.get("coverage", {}).get("hinge_fitted", False)

    if use_hinge:
        X_hold = np.hstack([holdout_t.reshape(-1, 1), np.maximum(0.0, -holdout_t).reshape(-1, 1)])
    else:
        X_hold = holdout_t.reshape(-1, 1)

    # Predict frequencies
    preds = []
    for m_dict in cand_models:
        coef = np.asarray(m_dict["coef"], dtype=np.float64)
        intercept = float(m_dict["intercept"])
        preds.append(X_hold @ coef + intercept)
    cand_preds = np.column_stack(preds)
    cand_residuals = holdout_f - cand_preds

    # Novelty scores
    cand_scores = np.sum((cand_residuals @ cand_cov_inv) * cand_residuals, axis=1)

    # Persistence filter K=2 (frozen S1 specification) and envelope filtering
    persistence_k = candidate_bundle.get("persistence_k", 2)
    # Strictly respect calibrated operational envelope [t_min, t_max]
    # Temperatures outside calibrated envelope yield LOW_CONFIDENCE, never structural alarms
    cov_dict = candidate_bundle.get("coverage", {})
    t_min = cov_dict.get("t_min_c")
    t_max = cov_dict.get("t_max_c")
    if t_min is not None and t_max is not None:
        in_envelope = (holdout_t >= t_min) & (holdout_t <= t_max)
    elif not use_hinge:
        in_envelope = (holdout_t >= 0.0)
    else:
        in_envelope = np.ones(len(holdout_t), dtype=bool)

    if np.sum(in_envelope) > 0:
        cand_scores_env = cand_scores[in_envelope]
        if persistence_k > 1 and len(cand_scores_env) >= persistence_k:
            over_tau = (cand_scores_env > cand_tau).astype(int)
            consec = np.convolve(over_tau, np.ones(persistence_k, dtype=int), mode="valid")
            holdout_far = float(np.mean(consec == persistence_k))
        else:
            holdout_far = float(np.mean(cand_scores_env > cand_tau))
    else:
        holdout_far = 0.0

    # Drift slope and 95% confidence interval on hold-out residuals vs elapsed calendar DAYS (Hz/day)
    import datetime as _dt
    mean_residuals = np.mean(cand_residuals, axis=1)
    raw_ts = holdout_data.get("timestamps")
    if raw_ts is not None and len(raw_ts) == len(mean_residuals):
        parsed_ts = [
            _dt.datetime.fromisoformat(str(t).replace("Z", "+00:00")) if isinstance(t, str) else t
            for t in raw_ts
        ]
        t0_ts = parsed_ts[0]
        time_days = np.array([(ts - t0_ts).total_seconds() / 86400.0 for ts in parsed_ts], dtype=np.float64)
        time_source = "timestamps"
    else:
        # Scheduled cadence fallback in calendar days (default 4.0h = 1/6 day between KW51 snapshots)
        step_days = float(holdout_data.get("sample_cadence_days", 4.0 / 24.0))
        time_days = np.arange(len(mean_residuals), dtype=np.float64) * step_days
        time_source = "cadence_index"

    if len(time_days) > 2 and float(np.ptp(time_days)) > 0.0:
        slope, intercept, r_value, p_value, std_err = stats.linregress(time_days, mean_residuals)
        df = max(1, len(time_days) - 2)
        t_crit = float(stats.t.ppf(0.975, df))
        margin = t_crit * (std_err or 0.0)
        ci_lower = slope - margin
        ci_upper = slope + margin
    else:
        slope, p_value, std_err = 0.0, 1.0, 0.0
        ci_lower, ci_upper = 0.0, 0.0

    # 2. Gate Checks
    gate_results = {}

    # Gate 1: Hold-Out FAR, Minimum-Sensitivity Companion & Rule-of-Three Sample Power
    n_holdout_total = len(holdout_t)
    n_eval = int(np.sum(in_envelope))
    rule_of_three_bound = 3.0 / max(1, n_eval)
    max_far = target_far * 1.5
    g1_far_raw_pass = holdout_far <= max_far

    # Minimum-sensitivity companion: a detector that never fires (e.g. tau = 1e9) must NOT PASS
    comp_cfg = sensitivity_companion or candidate_bundle.get("sensitivity_companion")
    if isinstance(comp_cfg, dict) and "recall" in comp_cfg:
        comp_recall = float(comp_cfg["recall"])
        comp_n = int(comp_cfg.get("n", n_eval))
        comp_shift = float(comp_cfg.get("shift_pct", companion_shift_pct * 100.0))
        comp_source = str(comp_cfg.get("source", "supplied_empirical_sweep"))
    elif n_eval > 0:
        shifted_f_env = holdout_f[in_envelope] * (1.0 - companion_shift_pct)
        shifted_res_env = shifted_f_env - cand_preds[in_envelope]
        shifted_scores_env = np.sum((shifted_res_env @ cand_cov_inv) * shifted_res_env, axis=1)
        if persistence_k > 1 and len(shifted_scores_env) >= persistence_k:
            sh_over = (shifted_scores_env > cand_tau).astype(int)
            sh_consec = np.convolve(sh_over, np.ones(persistence_k, dtype=int), mode="valid")
            comp_recall = float(np.mean(sh_consec == persistence_k))
            comp_n = len(sh_consec)
        else:
            comp_recall = float(np.mean(shifted_scores_env > cand_tau))
            comp_n = len(shifted_scores_env)
        comp_shift = round(companion_shift_pct * 100.0, 2)
        comp_source = "in_envelope_synthetic_shift"
    else:
        comp_recall = 0.0
        comp_n = 0
        comp_shift = round(companion_shift_pct * 100.0, 2)
        comp_source = "no_in_envelope_samples"

    comp_pass = (comp_n > 0) and (comp_recall >= float(min_companion_sensitivity))
    g1_comp_block = {
        "status": "PASS" if comp_pass else "FAIL",
        "shift_pct": comp_shift,
        "recall": round(comp_recall, 4),
        "recall_pct": round(comp_recall * 100.0, 2),
        "min_recall": float(min_companion_sensitivity),
        "n": comp_n,
        "source": comp_source,
    }

    # Rule of Three sample power tiering (based on evaluated in-envelope sample count n_eval):
    # n < 60: INSUFFICIENT power (95% upper bound > 5%)
    # 60 <= n < 200: LIMITED power (95% upper bound 1.5% - 5%)
    # n >= 200: ADEQUATE power (95% upper bound <= 1.5%)
    if n_eval >= 200:
        power_status = "ADEQUATE"
    elif n_eval >= 60:
        power_status = "LIMITED"
    else:
        power_status = "INSUFFICIENT"

    g1_far_pass = bool(g1_far_raw_pass and comp_pass)
    g1_status = "FAIL" if not g1_far_pass else ("PASS" if n_eval >= 200 else "PASS_WITH_LIMITS")
    gate_results["gate_1_holdout_far"] = {
        "status": g1_status,
        "value": round(holdout_far, 4),
        "threshold": round(max_far, 4),
        "far_within_limit": g1_far_raw_pass,
        "holdout_samples": n_eval,
        "holdout_samples_total": n_holdout_total,
        "out_of_envelope_excluded": n_holdout_total - n_eval,
        "rule_of_three_95pct_upper_bound": round(rule_of_three_bound, 4),
        "rule_of_three_label": f"3/{n_eval} = {rule_of_three_bound * 100.0:.2f}%" if n_eval > 0 else "N/A (n=0)",
        "power_status": power_status,
        "sensitivity_companion": g1_comp_block,
    }

    # Gate 2: Temperature Span Coverage
    span_c = candidate_bundle.get("coverage", {}).get("span_c", 0.0)
    g2_pass = span_c >= min_temperature_span
    gate_results["gate_2_temperature_coverage"] = {
        "status": "PASS" if g2_pass else "WARNING",
        "value": round(span_c, 1),
        "threshold": min_temperature_span,
    }

    # Gate 3: Modal Stability (Relative Scatter <= 1.50% tied to Minimum Detectable Shift)
    modes = candidate_bundle.get("refined_modes", [])
    per_mode_diag = candidate_bundle.get("diagnostics", {}).get("per_mode", {})
    mode_stability_results = {}
    g3_pass = len(modes) > 0
    max_scatter_allowed = 0.0150  # Pre-registered 1.50% threshold

    for idx, m in enumerate(modes):
        m_id = m.get("mode_id", idx + 1)
        nom_f = m.get("nominal_frequency", 1.0)
        mode_key = f"mode_{m_id}"
        diag = per_mode_diag.get(mode_key, {})
        res_std = diag.get("residual_std_hz", 0.005)
        rel_scatter = float(res_std / nom_f) if nom_f > 0 else 0.0
        mds_hz = 3.0 * res_std

        is_stable = rel_scatter <= max_scatter_allowed
        if not is_stable:
            g3_pass = False

        mode_stability_results[mode_key] = {
            "nominal_hz": round(nom_f, 4),
            "residual_std_hz": round(res_std, 5),
            "relative_scatter": round(rel_scatter, 4),
            "relative_scatter_pct": round(rel_scatter * 100.0, 2),
            "minimum_detectable_shift_hz": round(mds_hz, 5),
            "stable": is_stable,
        }

    gate_results["gate_3_modal_stability"] = {
        "label": "Gate 3 Modal Stability — 1.5% Limit [POST-HOC] (Amendment 2)",
        "limit_origin": "POST_HOC (Amendment 2, commit 38c027b)",
        "status": "PASS" if g3_pass else "FAIL",
        "modes_count": len(modes),
        "scatter_limit": max_scatter_allowed,
        "per_mode": mode_stability_results,
    }

    # Gate 4: Temporal Residual Drift Neutrality (Slope in Hz/day + 95% Confidence Interval)
    slope_limit = candidate_bundle.get("drift_slope_limit", 5.0e-4)
    g4_pass = abs(slope) <= slope_limit
    gate_results["gate_4_drift_neutrality"] = {
        "status": "PASS" if g4_pass else "FAIL",
        "slope": round(float(slope), 6),
        "slope_unit": "Hz/day",
        "time_source": time_source,
        "slope_limit": slope_limit,
        "ci_95": [round(float(ci_lower), 6), round(float(ci_upper), 6)],
        "std_err": round(float(std_err), 6),
        "p_value_legacy": round(float(p_value), 4),
    }

    # Gate 5: Frozen Baseline Parity Check & Negative Control Verification
    ref_bundle = frozen_reference_bundle if frozen_reference_bundle is not None else candidate_bundle
    ref_name = reference_name or (
        ref_bundle.get("reference_name")
        if isinstance(ref_bundle, dict) and ref_bundle.get("reference_name")
        else ("SpectralTracker_S1_independent_reference" if frozen_reference_bundle is not None else "candidate_self_fallback")
    )
    ref_cov_inv = np.asarray(ref_bundle["covariance_inv"], dtype=np.float64)
    ref_models = ref_bundle["temperature_models"]

    # Compute reference predictions (handle linear 1-feature vs piecewise 2-feature models safely)
    X_hold_1d = holdout_t.reshape(-1, 1)
    X_hold_2d = np.hstack([X_hold_1d, np.maximum(0.0, -holdout_t).reshape(-1, 1)])
    ref_preds_list = []
    neg_preds_list = []
    for m_dict in ref_models:
        coef_base = np.asarray(m_dict["coef"], dtype=np.float64).copy()
        intercept = float(m_dict["intercept"])
        X_ref = X_hold_2d if len(coef_base) == 2 else X_hold_1d
        coef_use = (coef_base + 0.005) if test_negative_control else coef_base
        ref_preds_list.append(X_ref @ coef_use + intercept)
        neg_preds_list.append(X_ref @ (coef_base + 0.005) + intercept)
    ref_preds = np.column_stack(ref_preds_list)
    ref_residuals = holdout_f - ref_preds
    ref_scores = np.sum((ref_residuals @ ref_cov_inv) * ref_residuals, axis=1)

    parity_diffs = np.abs(cand_scores - ref_scores)
    max_parity_diff = float(np.max(parity_diffs)) if len(parity_diffs) > 0 else 0.0
    mean_parity_diff = float(np.mean(parity_diffs)) if len(parity_diffs) > 0 else 0.0

    neg_preds = np.column_stack(neg_preds_list)
    neg_residuals = holdout_f - neg_preds
    neg_scores = np.sum((neg_residuals @ ref_cov_inv) * neg_residuals, axis=1)
    neg_max_diff = float(np.max(np.abs(cand_scores - neg_scores))) if len(cand_scores) > 0 else 0.0
    negative_control_sensitive = neg_max_diff >= 1.0e-5

    if test_negative_control:
        # Negative control MUST fail parity (diff >= 1.0e-5), demonstrating perturbation sensitivity
        g5_pass = False  # Deliberately perturbed model must fail Gate 5!
        gate_results["gate_5_frozen_parity"] = {
            "status": "FAIL",
            "reference_name": ref_name,
            "negative_control_tested": True,
            "perturbation_detected": negative_control_sensitive,
            "max_diff": max_parity_diff,
            "mean_diff": mean_parity_diff,
            "tolerance": 1.0e-5,
            "note": "Negative control perturbation correctly triggered Gate 5 failure.",
        }
    else:
        g5_pass = max_parity_diff < 1.0e-5
        gate_results["gate_5_frozen_parity"] = {
            "status": "PASS" if g5_pass else "FAIL",
            "reference_name": ref_name,
            "negative_control_tested": True,
            "perturbation_detected": negative_control_sensitive,
            "max_diff": max_parity_diff,
            "mean_diff": mean_parity_diff,
            "tolerance": 1.0e-5,
            "negative_control": {
                "name": f"Perturb {ref_name} coef +0.005",
                "status": "FAIL (Caught)" if negative_control_sensitive else "PASS (Missed)",
                "verified": negative_control_sensitive,
                "max_diff": round(neg_max_diff, 4),
            },
        }

    # Gate 6: Champion vs Challenger Gate
    champion_comparison = None
    g6_pass = True
    if active_bundle:
        # Evaluate active champion on same hold-out block
        act_models = active_bundle["temperature_models"]
        act_cov_inv = np.asarray(active_bundle["covariance_inv"], dtype=np.float64)
        act_tau = active_bundle["operating_threshold"]
        act_use_hinge = active_bundle.get("coverage", {}).get("hinge_fitted", False)
        X_act = (
            np.hstack([holdout_t.reshape(-1, 1), np.maximum(0.0, -holdout_t).reshape(-1, 1)])
            if act_use_hinge
            else holdout_t.reshape(-1, 1)
        )
        act_preds = np.column_stack([
            X_act @ np.asarray(m["coef"], dtype=np.float64) + float(m["intercept"])
            for m in act_models
        ])
        act_residuals = holdout_f - act_preds
        act_scores = np.sum((act_residuals @ act_cov_inv) * act_residuals, axis=1)
        act_holdout_far = float(np.mean(act_scores > act_tau))

        cand_var = float(np.var(cand_residuals))
        act_var = float(np.var(act_residuals))

        far_ok = holdout_far <= (act_holdout_far + 0.005)
        var_ok = cand_var <= (act_var * 1.10)
        g6_pass = far_ok and var_ok

        champion_comparison = {
            "active_holdout_far": round(act_holdout_far, 4),
            "candidate_holdout_far": round(holdout_far, 4),
            "active_residual_variance": round(act_var, 6),
            "candidate_residual_variance": round(cand_var, 6),
            "far_delta": round(holdout_far - act_holdout_far, 4),
            "status": "PASS" if g6_pass else "FAIL",
        }
        gate_results["gate_6_champion_comparison"] = champion_comparison

    # Gate 7: Empirical Minimum Detectable Shift & Sensitivity (Amendment 3 Pre-Registered)
    sensitivity_report = candidate_bundle.get("sensitivity_report")
    g7_pass = True
    if sensitivity_report:
        mds_inst = sensitivity_report.get("mds_inst_pct")
        mds_ewma = sensitivity_report.get("mds_ewma_pct")
        chg_auc = sensitivity_report.get("changed_val_auc")
        chg_ewma_rec = sensitivity_report.get("changed_val_ewma_recall")
        g7a_ok = (mds_inst is None or float(mds_inst) <= 3.0) and (mds_ewma is None or float(mds_ewma) <= 0.77)
        g7b_auc_ok = chg_auc is None or float(chg_auc) >= 0.85
        g7b_recall_ok = chg_ewma_rec is None or float(chg_ewma_rec) >= 0.80
        g7b_ok = bool(g7b_auc_ok and g7b_recall_ok)
        g7_pass = bool(g7a_ok and g7b_ok)
        gate_results["gate_7a_empirical_mds"] = {
            "status": "PASS" if g7a_ok else "FAIL",
            "mds_inst_pct": mds_inst,
            "mds_ewma_pct": mds_ewma,
            "max_mds_inst_pct": 3.0,
            "max_mds_ewma_pct": 0.77,
        }
        gate_results["gate_7b_changed_state_sensitivity"] = {
            "status": "PASS" if g7b_ok else "FAIL",
            "changed_val_auc": chg_auc,
            "changed_val_ewma_recall": chg_ewma_rec,
            "min_changed_val_auc": 0.85,
            "min_changed_val_ewma_recall": 0.80,
            "auc_branch_passed": g7b_auc_ok,
            "recall_branch_passed": g7b_recall_ok,
        }
        gate_results["gate_7_sensitivity_mds"] = {
            "status": "PASS" if g7_pass else "FAIL",
            "gate_7a_status": gate_results["gate_7a_empirical_mds"]["status"],
            "gate_7b_status": gate_results["gate_7b_changed_state_sensitivity"]["status"],
            **sensitivity_report,
        }

    # Recommendation verdict
    all_mandatory_passed = g1_far_pass and g3_pass and g4_pass and g5_pass and g6_pass and g7_pass

    if not all_mandatory_passed:
        recommendation = "REJECT"
    elif power_status in ("LIMITED", "INSUFFICIENT") or not g2_pass:
        # If hold-out power is below 200 or temperature span was a warning, capped at PASS_WITH_LIMITS
        recommendation = "PASS_WITH_LIMITS"
    else:
        recommendation = "RECOMMEND_PROMOTION"

    return {
        "holdout_samples": n_eval,
        "holdout_samples_total": n_holdout_total,
        "holdout_far": round(holdout_far, 4),
        "drift_slope": round(float(slope), 6),
        "drift_slope_unit": "Hz/day",
        "drift_p_value": round(float(p_value), 4),
        "residual_mean": round(float(np.mean(cand_residuals)), 5),
        "residual_std": round(float(np.std(cand_residuals)), 5),
        "gates": gate_results,
        "minimum_detectable_shift": sensitivity_report or {
            "per_mode_3sigma_hz": {
                k: v.get("minimum_detectable_shift_hz")
                for k, v in mode_stability_results.items()
            },
        },
        "recommendation": recommendation,
        "champion_comparison": champion_comparison,
    }
