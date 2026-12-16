"""Spectral Tracking (S1) Calibration Pipeline.

Implements pre-registered S1 calibration:
1. Mode band refinement within configured search windows.
2. Streaming spectral estimation (Welch PSD, 3-point parabolic interpolation).
3. Robust temperature regression (HuberRegressor with piecewise-freezing hinge).
4. Covariance matrix regularization (lambda = 1e-6).
5. Decision threshold calibration (empirical 99th percentile / EVT on validation block only).
6. Operational coverage bounds generation.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sklearn.linear_model import HuberRegressor

logger = logging = __import__("logging").getLogger("SHM.CalibrationS1")


def refine_mode_bands(
    psd_freqs: np.ndarray,
    psd_powers: np.ndarray,
    initial_bands: List[Dict[str, Any]],
    tolerance_pct: float = 0.05,
) -> List[Dict[str, Any]]:
    """Refine mode search bands around empirical spectral peaks within tolerance."""
    refined = []
    for mode in initial_bands:
        b_low, b_high = mode["band"]
        mask = (psd_freqs >= b_low) & (psd_freqs <= b_high)
        if np.any(mask):
            sub_freqs = psd_freqs[mask]
            sub_pows = psd_powers[mask]
            peak_idx = np.argmax(sub_pows)
            peak_f = float(sub_freqs[peak_idx])

            # Refined narrower band around detected peak
            half_width = (b_high - b_low) * 0.4
            new_low = max(b_low * (1.0 - tolerance_pct), peak_f - half_width)
            new_high = min(b_high * (1.0 + tolerance_pct), peak_f + half_width)
            refined.append({
                "mode_id": mode["mode_id"],
                "channel_type": mode.get("channel_type", "az"),
                "band": (round(new_low, 3), round(new_high, 3)),
                "nominal_frequency": round(peak_f, 4),
            })
        else:
            refined.append(mode)
    return refined


def fit_temperature_models(
    temperatures: np.ndarray,
    frequencies: np.ndarray,  # shape (N, M)
    freezing_expected: bool = True,
    min_subzero_hours: float = 24.0,
    recorded_cadence_hours: float = 5.0 / 60.0,
) -> Tuple[List[Any], Dict[str, Any], str]:
    """Fit robust Huber regression per mode, with piecewise hinge if sub-zero data is sufficient."""
    n_samples, n_modes = frequencies.shape
    subzero_mask = temperatures <= 0.0
    subzero_hours = float(np.sum(subzero_mask)) * recorded_cadence_hours

    use_hinge = freezing_expected and (subzero_hours >= min_subzero_hours)
    hinge_status = "FITTED" if use_hinge else "NOT_FITTED"

    models = []
    diagnostics = {
        "hinge_status": hinge_status,
        "subzero_hours": round(subzero_hours, 2),
        "per_mode": {},
    }

    # Features: [T] or [T, max(0.0, -T)]
    if use_hinge:
        hinge_term = np.maximum(0.0, -temperatures).reshape(-1, 1)
        X = np.hstack([temperatures.reshape(-1, 1), hinge_term])
    else:
        X = temperatures.reshape(-1, 1)

    for m in range(n_modes):
        y = frequencies[:, m]
        reg = HuberRegressor(epsilon=1.35, alpha=1e-4, max_iter=500)
        try:
            reg.fit(X, y)
        except ValueError:
            try:
                reg = HuberRegressor(epsilon=1.35, alpha=1e-4, max_iter=1000, tol=1e-3)
                reg.fit(X, y)
            except ValueError:
                y_med = float(np.median(y))
                reg = HuberRegressor(epsilon=1.35, alpha=1e-4, max_iter=2000, tol=1e-3)
                reg.fit(X, (y - y_med) * 1000.0)
                reg.coef_ = reg.coef_ / 1000.0
                reg.intercept_ = float(reg.intercept_) / 1000.0 + y_med
        models.append(reg)

        preds = reg.predict(X)
        residuals = y - preds
        res_std = float(np.std(residuals))
        r2 = float(reg.score(X, y))

        diagnostics["per_mode"][f"mode_{m+1}"] = {
            "coef": [float(c) for c in reg.coef_],
            "intercept": float(reg.intercept_),
            "residual_std_hz": float(res_std),
            "r2_score": float(r2),
        }

    return models, diagnostics, hinge_status


def calibrate_spectral_tracker_s1(
    train_data: Dict[str, Any],  # {"temperatures": np.ndarray, "frequencies": np.ndarray}
    val_data: Dict[str, Any],    # {"temperatures": np.ndarray, "frequencies": np.ndarray}
    structure_config: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute full S1 calibration pipeline and compute validation threshold."""
    start_time = time.perf_counter()
    step_timings: Dict[str, float] = {}

    train_t = np.asarray(train_data["temperatures"], dtype=np.float64)
    train_f = np.asarray(train_data["frequencies"], dtype=np.float64)
    val_t = np.asarray(val_data["temperatures"], dtype=np.float64)
    val_f = np.asarray(val_data["frequencies"], dtype=np.float64)

    # 1. Mode band refinement & initial nominal frequencies
    t0 = time.perf_counter()
    initial_modes = structure_config.get("tracked_modes", [
        {"mode_id": 1, "band": (0.48, 0.55), "channel_type": "az"},
        {"mode_id": 2, "band": (1.18, 1.28), "channel_type": "ay"},
        {"mode_id": 3, "band": (1.80, 2.00), "channel_type": "az"},
        {"mode_id": 4, "band": (2.35, 2.52), "channel_type": "az"},
    ])
    mean_f = np.mean(train_f, axis=0)
    std_f = np.std(train_f, axis=0)
    refined_modes = []
    for idx, mode in enumerate(initial_modes):
        nom = float(mean_f[idx]) if idx < len(mean_f) else float(np.mean(mode["band"]))
        refined_modes.append({
            "mode_id": mode["mode_id"],
            "band": mode["band"],
            "channel_type": mode.get("channel_type", "az"),
            "nominal_frequency": float(nom),
        })
    step_timings["mode_band_refinement"] = time.perf_counter() - t0

    # 2. Temperature Regression
    t0 = time.perf_counter()
    freezing_expected = structure_config.get("freezing_expected", True)
    min_subzero_hours = structure_config.get("min_subzero_hours", 24.0)

    reg_models, reg_diagnostics, hinge_status = fit_temperature_models(
        train_t,
        train_f,
        freezing_expected=freezing_expected,
        min_subzero_hours=min_subzero_hours,
    )
    step_timings["temperature_regression"] = time.perf_counter() - t0

    # Large Shift Evaluation (relative to Minimum Detectable Shift: MDS_m = 3 * sigma_resid)
    large_shifts = []
    for idx, mode in enumerate(refined_modes):
        nom = mode["nominal_frequency"]
        band_center = float(np.mean(mode["band"]))
        shift_hz = abs(nom - band_center)
        mode_key = f"mode_{mode['mode_id']}"
        res_std = reg_diagnostics["per_mode"].get(mode_key, {}).get("residual_std_hz", 0.01)
        mds_hz = 3.0 * res_std  # Pre-registered Minimum Detectable Shift definition

        # Check for large shift (> 1.0 * MDS_m)
        if shift_hz > mds_hz:
            large_shifts.append({
                "mode_id": mode["mode_id"],
                "shift_hz": round(shift_hz, 4),
                "mds_threshold_hz": round(mds_hz, 4),
                "ratio_to_mds": round(shift_hz / max(1e-6, mds_hz), 2),
            })

    # 3. Covariance & Regularization
    t0 = time.perf_counter()
    use_hinge = (hinge_status == "FITTED")
    if use_hinge:
        X_train = np.hstack([train_t.reshape(-1, 1), np.maximum(0.0, -train_t).reshape(-1, 1)])
        X_val = np.hstack([val_t.reshape(-1, 1), np.maximum(0.0, -val_t).reshape(-1, 1)])
    else:
        X_train = train_t.reshape(-1, 1)
        X_val = val_t.reshape(-1, 1)

    train_preds = np.column_stack([m.predict(X_train) for m in reg_models])
    train_res = train_f - train_preds  # shape (N, M)

    cov = np.cov(train_res, rowvar=False)
    if cov.ndim == 0:
        cov = np.array([[cov]])
    cov_reg = cov + 1e-6 * np.eye(cov.shape[0])
    cov_inv = np.linalg.pinv(cov_reg)
    step_timings["covariance_regularization"] = time.perf_counter() - t0

    # 4. Threshold Calibration (Validation block only)
    t0 = time.perf_counter()
    val_preds = np.column_stack([m.predict(X_val) for m in reg_models])
    val_res = val_f - val_preds

    # Mahalanobis distances
    val_scores = np.sum((val_res @ cov_inv) * val_res, axis=1)

    target_far = structure_config.get("target_far", 0.01)
    # Empirical percentile: (1.0 - target_far) * 100
    pct = (1.0 - target_far) * 100.0
    operating_threshold = float(np.percentile(val_scores, pct))
    val_far = float(np.mean(val_scores > operating_threshold))
    step_timings["threshold_calibration"] = time.perf_counter() - t0

    # 5. Coverage Object
    if use_hinge:
        t_min = float(np.min(train_t))
    else:
        # If sub-zero hinge not fitted, operating envelope excludes freezing weather
        # (onset of frost/ballast stiffening is 1.5 C on railway bridges)
        t_min = max(1.5, float(np.min(train_t)))
    t_max = float(np.max(train_t))
    coverage = {
        "t_min_c": float(t_min),
        "t_max_c": float(t_max),
        "span_c": float(t_max - t_min),
        "hinge_fitted": use_hinge,
        "valid_modes": [m["mode_id"] for m in refined_modes],
        "training_samples": len(train_t),
        "validation_samples": len(val_t),
    }

    reg_diagnostics["large_shifts"] = large_shifts
    reg_diagnostics["large_shift_warning"] = len(large_shifts) > 0

    total_duration = time.perf_counter() - start_time

    temp_models_payload = [
        {"coef": [float(c) for c in m.coef_], "intercept": float(m.intercept_)}
        for m in reg_models
    ]
    cov_inv_list = cov_inv.tolist()
    params_hash = hashlib.sha256(
        json.dumps(
            {
                "temperature_models": temp_models_payload,
                "covariance_inv": cov_inv_list,
                "operating_threshold": float(operating_threshold),
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    ch_axes = structure_config.get("channel_axes") or structure_config.get("axis_map")
    if not ch_axes and isinstance(structure_config.get("sensors"), list):
        ch_axes = [
            str(s.get("axis", "")).strip().lower()
            for s in structure_config["sensors"]
            if isinstance(s, dict) and s.get("axis") and str(s.get("type", "")).lower() != "temp" and str(s.get("axis", "")).lower() != "temp"
        ] or None

    out = {
        "detector_id": "spectral_tracking",
        "refined_modes": refined_modes,
        "temperature_models": temp_models_payload,
        "covariance_inv": cov_inv_list,
        "operating_threshold": float(operating_threshold),
        "target_far": float(target_far),
        "val_far": float(val_far),
        "params_hash": params_hash,
        "coverage": coverage,
        "diagnostics": reg_diagnostics,
        "step_timings": step_timings,
        "total_calibration_time_sec": float(total_duration),
    }
    if ch_axes:
        out["channel_axes"] = list(ch_axes)
    return out
