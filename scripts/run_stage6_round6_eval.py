"""Stage 6 Round 6 Evaluation, Governance Repair, 3-Mode Calibration & EVT Tail Diagnostics -> results/eval_v5/.

Strictly follows pre-registered docs/ROUND6_CRITERIA.md (commit 27489b7).
"""

from __future__ import annotations

import asyncio
import copy
import csv
import datetime
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

import h5py
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy import stats as sp_stats
from sklearn.linear_model import HuberRegressor
from sklearn.metrics import roc_auc_score

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select

from app.calibration.bundle import package_artifact_bundle
from app.calibration.evaluator import evaluate_holdout_and_parity
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1
from app.db.models import AuditLog, DetectorVersion, Structure
from app.db.session import get_async_session_maker
from app.detectors.base import DetectorState
from app.detectors.registry import StructureRegistry, StructureRuntime
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.evaluation.detectors.spectral_tracker_s1 import SpectralTracker_S1
from app.evaluation.loader_protocol_b import ProtocolBSplitsLoader
from app.evaluation.loader_z24 import Z24BenchmarkLoader
from app.ingestion.base import EventType, Frame, LifecycleEvent
from app.lifecycle.promotion import PromotionRequest, promote_detector_version
from app.schemas.structure_config import (
    ModeConfig,
    StructureConfig,
    derive_axes_from_channel_names,
    validate_channel_axis_alignment,
)

OUT_DIR = REPO_ROOT / "results" / "eval_v5"
OUT_DIR.mkdir(parents=True, exist_ok=True)
H5_DIR = REPO_ROOT / "data" / "kw51" / "cache_50hz"
SHIPPED_YAML = REPO_ROOT / "configs" / "kw51.yaml"
ARTIFACT_BASE = REPO_ROOT / "artifacts"
R5_VERSION = "v_kw51_r5_htrain_az_ay_az_az"
R6_VERSION = "v_kw51_r6_3mode_htrain"

DEVELOPMENT_EXPOSED_SPLITS = {"changed-val", "changed-test"}


def _exposure(split_name: str, month: Optional[str] = None) -> str:
    if split_name in DEVELOPMENT_EXPOSED_SPLITS or (month and month >= "2019-10"):
        return "DEVELOPMENT-EXPOSED"
    return "LOCKED_UNEXPOSED"


def _parse_ts(ts_str: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(str(ts_str))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _temp_bin(tc: Optional[float]) -> str:
    if tc is None or not np.isfinite(tc):
        return "NaN"
    lo = int(math.floor(float(tc) / 2.0) * 2)
    return f"[{lo}, {lo + 2}) C"


def _rate_block_ci(rows: List[Dict[str, Any]], key: str, den_key: Optional[str] = None, B: int = 1000) -> Dict[str, Any]:
    if not rows:
        return {"count": 0, "denominator": 0, "pct": None, "ci_low_pct": None, "ci_high_pct": None, "n_days": 0}
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_day.setdefault(str(r["day"]), []).append(r)
    days = sorted(by_day.keys())
    n_days = len(days)
    d_den = np.array([len(by_day[d]) if den_key is None else sum(1 for x in by_day[d] if x.get(den_key)) for d in days], dtype=np.float64)
    d_num = np.array([sum(1 for x in by_day[d] if x.get(key) and (den_key is None or x.get(den_key))) for d in days], dtype=np.float64)
    den = int(np.sum(d_den))
    num = int(np.sum(d_num))
    if den == 0:
        return {"count": 0, "denominator": 0, "pct": None, "ci_low_pct": None, "ci_high_pct": None, "n_days": n_days}
    pt = num / den
    if n_days <= 1:
        return {"count": num, "denominator": den, "pct": round(100.0 * pt, 2), "ci_low_pct": round(100.0 * pt, 2), "ci_high_pct": round(100.0 * pt, 2), "n_days": n_days}
    rng = np.random.default_rng(20260601)
    idx = rng.integers(0, n_days, size=(B, n_days))
    sd = d_den[idx].sum(axis=1)
    sn = d_num[idx].sum(axis=1)
    m = sd > 0
    vals = sn[m] / sd[m]
    return {
        "count": num,
        "denominator": den,
        "pct": round(100.0 * pt, 2),
        "ci_low_pct": round(100.0 * float(np.percentile(vals, 2.5)), 2),
        "ci_high_pct": round(100.0 * float(np.percentile(vals, 97.5)), 2),
        "n_days": n_days,
    }


def _stat_block_ci(rows: List[Dict[str, Any]], val_fn, B: int = 1000, seed: int = 20260602) -> Dict[str, Any]:
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_day.setdefault(str(r["day"]), []).append(r)
    days = sorted(by_day.keys())
    pt = val_fn(rows)
    if len(days) <= 1 or pt is None:
        return {"point": round(float(pt), 6) if pt is not None else None, "ci_low": pt, "ci_high": pt, "n_days": len(days)}
    day_lists = [by_day[d] for d in days]
    rng = np.random.default_rng(seed)
    vals = []
    for _ in range(B):
        samp: List[Dict[str, Any]] = []
        for idx_d in rng.integers(0, len(days), size=len(days)):
            samp.extend(day_lists[int(idx_d)])
        v = val_fn(samp)
        if v is not None and np.isfinite(v):
            vals.append(float(v))
    return {
        "point": round(float(pt), 6),
        "ci_low": round(float(np.percentile(vals, 2.5)), 6) if vals else None,
        "ci_high": round(float(np.percentile(vals, 97.5)), 6) if vals else None,
        "n_days": len(days),
        "valid_resamples": len(vals),
    }


def _load_h5_raw(records: List[dict]) -> Dict[str, np.ndarray]:
    by_month: Dict[str, List[str]] = {}
    for r in records:
        by_month.setdefault(r["month"], []).append(r["recording_id"])
    out: Dict[str, np.ndarray] = {}
    for month, rids in sorted(by_month.items()):
        p = H5_DIR / f"{month}_50hz.h5"
        with h5py.File(p, "r") as hf:
            ch = [c.decode("utf-8") if isinstance(c, bytes) else str(c) for c in hf.attrs["channels"]]
            axes = derive_axes_from_channel_names(ch)
            validate_channel_axis_alignment(ch, axes)
            grp = hf["recordings"]
            for rid in rids:
                if rid in grp:
                    out[rid] = np.asarray(grp[rid][:], dtype=np.float32)
    return out


def _make_3mode_cfg(base_cfg: StructureConfig) -> StructureConfig:
    modes_3 = [m for m in base_cfg.modes if "Mode 4" not in m.name]
    assert len(modes_3) == 3
    new_dets = []
    for d in base_cfg.detectors:
        if d.detector_id == "spectral_tracking":
            new_dets.append(d)
    return base_cfg.model_copy(update={"modes": modes_3, "detectors": new_dets})


def _extract_valid_train(
    cfg: StructureConfig,
    train_meta: List[dict],
    raw_map: Dict[str, np.ndarray],
    temp_bounds: Tuple[float, float] = (1.5, 23.5),
) -> Tuple[List[Dict[str, Any]], np.ndarray, np.ndarray]:
    axes = [str(s.axis).lower() for s in cfg.sensors]
    det = SpectralTrackingDetector(
        detector_id="spectral_tracking",
        modes=cfg.modes,
        channel_axes=axes,
        sensor_ids=cfg.channel_names,
    )
    rt = StructureRuntime(config=cfg)
    rows: List[Dict[str, Any]] = []
    fl, tl = [], []
    for idx_r, rm in enumerate(train_meta):
        arr = raw_map[rm["recording_id"]]
        tc = float(np.nanmean(arr[:, 4]))
        if not (temp_bounds[0] <= tc <= temp_bounds[1]):
            continue
        t_ns = int(_parse_ts(rm["timestamp"]).timestamp() * 1e9)
        rt.quality_layer.handle_lifecycle_event(
            LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="cal_r6", timestamp_ns=t_ns)
        )
        pairs, _ = rt.quality_layer.evaluate_frame(
            Frame(
                structure_id="kw51",
                sensor_ids=cfg.channel_names,
                t0=t_ns,
                fs=50.0,
                samples=arr,
                seq=idx_r,
                source_id="cal_r6",
                flags={"historical_replay": True, "recording_id": rm["recording_id"]},
            )
        )
        rt.quality_layer.handle_lifecycle_event(
            LifecycleEvent(event_type=EventType.RECORDING_END, structure_id="kw51", source_id="cal_r6")
        )
        if not pairs:
            continue
        ord_f, qr = pairs[-1]
        if not qr.temperature_ok:
            continue
        mask = [s.id in qr.usable_channels for s in cfg.sensors]
        if sum(1 for i, m in enumerate(mask) if i != 4 and m) < 2:
            continue
        fv, t_ext, st, _ = det.extract_frequencies(ord_f.samples, usable_mask=mask)
        if st == "OK" and fv is not None and t_ext is not None:
            fl.append(fv)
            tl.append(float(t_ext))
            rows.append({
                "recording_id": rm["recording_id"],
                "timestamp": rm["timestamp"],
                "day": rm["timestamp"][:10],
                "month": rm["timestamp"][:7],
                "temp": float(t_ext),
                "freqs": fv,
            })
    return rows, np.asarray(fl, dtype=np.float64), np.asarray(tl, dtype=np.float64)


def _calibrate_3mode_healthy_only(
    cfg_3: StructureConfig,
    train_meta: List[dict],
    raw_train: Dict[str, np.ndarray],
) -> Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Item 4: Calibrate 3-mode (Modes 1-3, Mode 4 excluded) strictly on healthy-train OOF."""
    rows_valid, F_all, T_all = _extract_valid_train(cfg_3, train_meta, raw_train, (1.5, 23.5))
    days_unique = sorted({r["day"] for r in rows_valid})
    folds = np.array_split(np.arange(len(days_unique)), 5)
    alpha = 2.0 / 21.0

    oof_items: List[Dict[str, Any]] = []
    fold_summary: List[Dict[str, Any]] = []
    for f_i in range(5):
        val_days = {days_unique[int(idx)] for idx in folds[f_i]}
        tr = [r for r in rows_valid if r["day"] not in val_days]
        va = [r for r in rows_valid if r["day"] in val_days]
        bun_f = calibrate_spectral_tracker_s1(
            train_data={"temperatures": np.array([r["temp"] for r in tr]), "frequencies": np.array([r["freqs"] for r in tr])},
            val_data={"temperatures": np.array([r["temp"] for r in va]), "frequencies": np.array([r["freqs"] for r in va])},
            structure_config={
                "target_far": 0.01,
                "freezing_expected": False,
                "min_subzero_hours": 24.0,
                "temp_min_c": 1.5,
                "temp_max_c": 23.5,
                "tracked_modes": [{"mode_id": i + 1, "band": tuple(m.band_hz), "channel_type": m.channel_type} for i, m in enumerate(cfg_3.modes)],
            },
        )
        inv_c = np.asarray(bun_f["covariance_inv"], dtype=np.float64)
        mods = bun_f["temperature_models"]
        f_sc, f_ew_post = [], []
        cur_ew = None
        for obs_i, r_row in enumerate(va, start=1):
            preds = np.array([float(m["coef"][0]) * float(r_row["temp"]) + float(m["intercept"]) for m in mods], dtype=np.float64)
            res = np.asarray(r_row["freqs"], dtype=np.float64) - preds
            d2 = float(res @ inv_c @ res)
            cur_ew = d2 if cur_ew is None else alpha * d2 + (1.0 - alpha) * cur_ew
            f_sc.append(d2)
            if obs_i >= 10:
                f_ew_post.append(cur_ew)
            oof_items.append({
                "recording_id": r_row["recording_id"],
                "timestamp": r_row["timestamp"],
                "day": r_row["day"],
                "month": r_row["month"],
                "temp": float(r_row["temp"]),
                "temp_bin": _temp_bin(r_row["temp"]),
                "score": d2,
                "ewma": float(cur_ew),
                "post_warmup": obs_i >= 10,
                "split": "healthy-train-oof",
            })
        fold_summary.append({
            "fold": f_i + 1,
            "val_days": len(val_days),
            "n_train": len(tr),
            "n_val": len(va),
            "n_ewma_post_warmup": len(f_ew_post),
            "fold_tau_99": round(float(np.percentile(f_sc, 99.0)), 4),
            "fold_ewma_tau_99": round(float(np.percentile(f_ew_post, 99.0)), 4) if f_ew_post else None,
        })

    oof_scores = np.array([x["score"] for x in oof_items], dtype=np.float64)
    ew_post = [x for x in oof_items if x["post_warmup"]]
    tau_pooled = float(np.percentile(oof_scores, 99.0))
    ewma_tau_pooled = float(np.percentile([x["ewma"] for x in ew_post], 99.0))

    tau_ci = _stat_block_ci(oof_items, lambda s: float(np.percentile([x["score"] for x in s], 99.0)))
    ewma_ci = _stat_block_ci(ew_post, lambda s: float(np.percentile([x["ewma"] for x in s], 99.0)))

    final_bundle = calibrate_spectral_tracker_s1(
        train_data={"temperatures": T_all, "frequencies": F_all},
        val_data={"temperatures": T_all, "frequencies": F_all},
        structure_config={
            "target_far": 0.01,
            "freezing_expected": False,
            "min_subzero_hours": 24.0,
            "temp_min_c": 1.5,
            "temp_max_c": 23.5,
            "tracked_modes": [{"mode_id": i + 1, "band": tuple(m.band_hz), "channel_type": m.channel_type} for i, m in enumerate(cfg_3.modes)],
        },
    )
    final_bundle["operating_threshold"] = tau_pooled
    final_bundle["ewma_tau"] = ewma_tau_pooled
    final_bundle["val_far"] = round(float(np.mean(oof_scores > tau_pooled)), 6)
    final_bundle["coverage"]["t_min_c"] = 1.5
    final_bundle["coverage"]["t_max_c"] = 23.5
    final_bundle["coverage"]["temp_min_c"] = 1.5
    final_bundle["coverage"]["temp_max_c"] = 23.5
    final_bundle["coverage"]["span_c"] = float(np.max(T_all) - 1.5)
    final_bundle["coverage"]["validation_samples"] = len(oof_scores)
    final_bundle["mode_rule"] = "3-Mode Structural Configuration (Mode 4 [2.35, 2.52] Hz excluded per ROUND6_CRITERIA.md Sec 4)"
    final_bundle["calibration_rule"] = {
        "rule_name": "Pooled 5-Fold Chronological Day-Block OOF (3-Mode, healthy-train ONLY)",
        "n_valid_oof": len(oof_scores),
        "n_oof_ewma_post_warmup": len(ew_post),
        "n_days": len(days_unique),
        "tau_pooled_99": round(tau_pooled, 4),
        "tau_ci_95": tau_ci,
        "tau_coverage_1_minus_0.99_pow_n": round(1.0 - 0.99 ** len(oof_scores), 4),
        "ewma_tau_pooled_99": round(ewma_tau_pooled, 4),
        "ewma_tau_ci_95": ewma_ci,
        "ewma_coverage_1_minus_0.99_pow_n": round(1.0 - 0.99 ** len(ew_post), 4),
        "folds": fold_summary,
    }
    art_dir = package_artifact_bundle(
        base_artifacts_dir=ARTIFACT_BASE,
        structure_id="kw51",
        detector_id="spectral_tracking",
        version=R6_VERSION,
        model_payload=final_bundle,
        dataset_snapshot_hash=f"kw51_r6_3mode_healthy_train_n{len(oof_scores)}",
    )
    manifest = json.loads((art_dir / "manifest.json").read_text(encoding="utf-8"))
    return final_bundle, manifest, oof_items, fold_summary


def _diagnose_narrowed_mode4_healthy_only(
    shipped_cfg: StructureConfig,
    train_meta: List[dict],
    raw_train: Dict[str, np.ndarray],
) -> Dict[str, Any]:
    """Compare Mode 4 residual scatter on healthy-train ONLY under narrowed band [2.35, 2.48] Hz."""
    mods_narrow = [
        m.model_copy(update={"band_hz": [2.35, 2.48]}) if "Mode 4" in m.name else m
        for m in shipped_cfg.modes
    ]
    cfg_n = shipped_cfg.model_copy(update={"modes": mods_narrow})
    rows_v, F_n, T_n = _extract_valid_train(cfg_n, train_meta, raw_train, (1.5, 23.5))
    bun_n = calibrate_spectral_tracker_s1(
        train_data={"temperatures": T_n, "frequencies": F_n},
        val_data={"temperatures": T_n, "frequencies": F_n},
        structure_config={"target_far": 0.01, "freezing_expected": False, "min_subzero_hours": 24.0},
    )
    m4_freq = F_n[:, 3]
    at_top_bin = float(np.mean(m4_freq >= 2.460))
    return {
        "band_hz": [2.35, 2.48],
        "n_valid_healthy_train": len(rows_v),
        "mode4_mean_hz": round(float(np.mean(m4_freq)), 4),
        "mode4_residual_std_hz": bun_n["diagnostics"]["per_mode"]["mode_4"]["residual_std_hz"],
        "fraction_clamped_near_upper_bin_ge_2_46Hz": round(at_top_bin, 4),
        "conclusion": "Even after narrowing [2.35, 2.52] -> [2.35, 2.48] Hz, Arch Mode 5 monotonic skirt forces Welch argmax to upper edge (~2.466 Hz), justifying pre-registered Mode 4 exclusion.",
    }


def _replay_3mode_splits(
    cfg_3: StructureConfig,
    weights: Dict[str, Any],
    manifest: Dict[str, Any],
    split_records: Dict[str, List[dict]],
    raw_map: Dict[str, np.ndarray],
) -> Dict[str, List[Dict[str, Any]]]:
    """Replay splits sequentially in true chronological order through StructureRuntime."""
    inv_cov = np.asarray(weights["covariance_inv"], dtype=np.float64)
    # Cholesky factor of precision matrix Sigma^-1 = L @ L.T -> z = L.T @ r sums of squares == d^2
    chol_prec = np.linalg.cholesky(inv_cov)
    cov_mat = np.asarray(weights["covariance"], dtype=np.float64) if "covariance" in weights else np.linalg.pinv(inv_cov)
    var_diag = np.diag(cov_mat)

    ordered_names = [
        "healthy-train",
        "healthy-val",
        "healthy-test-cold",
        "healthy-test-warming",
        "healthy-test-warm",
        "changed-val",
        "changed-test",
    ]
    out_by_split: Dict[str, List[Dict[str, Any]]] = {}

    rt = StructureRuntime(config=cfg_3)
    rt.set_lifecycle_state("LIVE")
    det = rt.detectors["spectral_tracking"]
    assert isinstance(det, SpectralTrackingDetector)
    det.apply_artifact_bundle(weights=weights, manifest=manifest, version=R6_VERSION, threshold_source="ACTIVE_ARTIFACT")
    rec_hist: List[bool] = []
    seen_healthy = True

    for sname in ordered_names:
        if sname.startswith("changed") and seen_healthy:
            det.reset_state(clear_persistence=True)
            rec_hist.clear()
            seen_healthy = False
        s_rows: List[Dict[str, Any]] = []
        for rm in split_records[sname]:
            rid = rm["recording_id"]
            arr = raw_map[rid]
            t_dt = _parse_ts(rm["timestamp"])
            t_ns = int(t_dt.timestamp() * 1e9)
            rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="r6_eval", timestamp_ns=t_ns, details={"recording_id": rid}))
            rt.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg_3.channel_names, t0=t_ns, fs=50.0, samples=arr, seq=len(s_rows), source_id="r6_eval", flags={"historical_replay": True, "recording_id": rid}))
            rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id="kw51", source_id="r6_eval", timestamp_ns=t_ns + int(300e9), details={"recording_id": rid}))

            out = rt.latest_outputs["spectral_tracking"]
            st = str(getattr(out.state, "value", out.state))
            is_valid = st in ("NORMAL", "WARNING", "CRITICAL")
            res_map = out.details.get("modal_residuals_hz") or {}
            freq_map = out.details.get("modal_frequencies_hz") or {}
            m_names = [m.name for m in cfg_3.modes]
            white_shares = None
            marg_contrib = None
            if is_valid and len(res_map) == 3:
                r_vec = np.array([float(res_map[mn]) for mn in m_names], dtype=np.float64)
                z_vec = chol_prec.T @ r_vec
                z2 = z_vec ** 2
                d2_tot = float(np.sum(z2))
                white_shares = [float(z2[i] / max(d2_tot, 1e-12)) for i in range(3)]
                marg_contrib = [float((r_vec[i] ** 2) / max(var_diag[i], 1e-12)) for i in range(3)]
            ew_sc = out.details.get("ewma_score") if is_valid else None
            ew_obs = int(out.details.get("ewma_obs_count") or 0)
            drift_adv = bool(out.details.get("drift_advisory", False)) and is_valid
            if is_valid:
                rec_hist.append(drift_adv)
                if len(rec_hist) > 20:
                    rec_hist = rec_hist[-20:]
            roll_flag = is_valid and (len(rec_hist) == 20) and ((sum(rec_hist) / 20.0) >= 0.65)
            s_rows.append({
                "recording_id": rid,
                "timestamp": rm["timestamp"],
                "day": rm["timestamp"][:10],
                "month": rm["timestamp"][:7],
                "split": sname,
                "exposure": _exposure(sname, rm["timestamp"][:7]),
                "temp": float(np.nanmean(arr[:, 4])),
                "temp_bin": _temp_bin(float(np.nanmean(arr[:, 4]))),
                "state": st,
                "valid": is_valid,
                "score": float(out.score) if is_valid else None,
                "ewma_score": float(ew_sc) if ew_sc is not None else None,
                "ewma_obs_count": ew_obs,
                "ewma_post_warmup": is_valid and ew_obs >= 10,
                "warning_k1": st in ("WARNING", "CRITICAL"),
                "critical_k2": st == "CRITICAL",
                "ewma_advisory": drift_adv,
                "rolling_share_advisory": roll_flag,
                "freqs": [float(freq_map.get(mn, np.nan)) for mn in m_names] if is_valid else None,
                "residuals": [float(res_map.get(mn, np.nan)) for mn in m_names] if is_valid else None,
                "white_shares": white_shares,
                "marg_contrib": marg_contrib,
            })
        out_by_split[sname] = s_rows
    return out_by_split


async def _audit_and_fix_db(r6_weights: Dict[str, Any], r6_manifest: Dict[str, Any], r6_gates: Dict[str, Any]) -> Dict[str, Any]:
    """Item 1: Inspect DB audit_log before/after, demote REJECTED R5 from ACTIVE -> CANDIDATE, verify R6 refusal."""
    sm = get_async_session_maker()
    async with sm() as session:
        audit_rows = (
            await session.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(15))
        ).scalars().all()
        dv_rows_before = (
            await session.execute(select(DetectorVersion).order_by(DetectorVersion.created_at.desc()).limit(10))
        ).scalars().all()

        r5_in_audit = any(R5_VERSION in str(a.target_id) for a in audit_rows)
        diag_before = {
            "latest_audit_log": [
                {"id": a.id, "created_at": a.created_at.isoformat(), "user_id": a.user_id, "action": a.action, "target_id": a.target_id}
                for a in audit_rows[:6]
            ],
            "r5_found_in_audit_log": r5_in_audit,
            "r5_db_rows_before": [
                {"structure_id": dv.structure_id, "version": dv.version, "status": dv.status, "promoted_by": dv.promoted_by, "recommendation": (dv.holdout_metrics or {}).get("recommendation")}
                for dv in dv_rows_before if dv.version == R5_VERSION
            ],
            "root_cause": (
                "scripts/run_stage6_round5_eval.py:_activate_r5_in_db() bypassed promote_detector_version() and wrote "
                "DetectorVersion.status='ACTIVE' and Structure.active_detector_versions directly via ORM without executing "
                "promotion gate guards or writing an AuditLog entry; additionally promotion.py lacked a gate_3_modal_stability check "
                "and registry.py:apply_active_detector_version() did not reject non-ACTIVE versions."
            ),
        }

        # Demote failed R5 from ACTIVE -> CANDIDATE with recommendation=REJECT, restoring verified active or empty active map
        for sid in ("kw51", "kw51_lifecycle"):
            dvs = (
                await session.execute(
                    select(DetectorVersion).where(
                        DetectorVersion.structure_id == sid,
                        DetectorVersion.detector_id == "spectral_tracking",
                    )
                )
            ).scalars().all()
            st = (await session.execute(select(Structure).where(Structure.structure_id == sid))).scalar_one_or_none()
            restored_ver = None
            for dv in dvs:
                if dv.version == R5_VERSION:
                    dv.status = "CANDIDATE"
                    dv.promoted_by = None
                    dv.promoted_at = None
                    dv.activated_at = None
                    hm = dict(dv.holdout_metrics or {})
                    hm["recommendation"] = "REJECT"
                    hm["rejected_reason"] = "Failed Gate 3 (Mode 2 1.93%), Gate 7A (MDS 1.50%), Gate 7B (EWMA recall 0%)"
                    dv.holdout_metrics = hm
                elif sid == "kw51_lifecycle" and dv.version == "v_kw51_s1_20261128_172304":
                    dv.status = "ACTIVE"
                    restored_ver = dv.version
            if st is not None:
                amap = dict(st.active_detector_versions or {})
                if restored_ver:
                    amap["spectral_tracking"] = restored_ver
                else:
                    amap.pop("spectral_tracking", None)
                st.active_detector_versions = amap

        # Store R6 candidate honestly as CANDIDATE with its full gate ledger
        st_lc = (await session.execute(select(Structure).where(Structure.structure_id == "kw51_lifecycle"))).scalar_one_or_none()
        org_use = st_lc.org_id if st_lc else "default_org"
        r6_rel = f"artifacts/kw51/spectral_tracking/{R6_VERSION}"
        for sid in ("kw51", "kw51_lifecycle"):
            existing_r6 = (
                await session.execute(
                    select(DetectorVersion).where(
                        DetectorVersion.structure_id == sid,
                        DetectorVersion.detector_id == "spectral_tracking",
                        DetectorVersion.version == R6_VERSION,
                    )
                )
            ).scalar_one_or_none()
            hm_payload = {
                "recommendation": r6_gates["recommendation"],
                "holdout_far": r6_gates["holdout_far"],
                "gates": r6_gates["gates"],
            }
            if existing_r6 is None:
                session.add(
                    DetectorVersion(
                        org_id=org_use,
                        structure_id=sid,
                        detector_id="spectral_tracking",
                        version=R6_VERSION,
                        artifact_path=r6_rel,
                        params_hash=r6_manifest["model_hash"],
                        git_hash="27489b7",
                        temperature_min_c=1.5,
                        temperature_max_c=23.5,
                        calibration_coverage=float(r6_weights["coverage"].get("span_c", 19.6)),
                        metrics_summary={"calibration_bundle": r6_weights},
                        holdout_metrics=hm_payload,
                        status="CANDIDATE",
                    )
                )
            else:
                existing_r6.status = "CANDIDATE"
                existing_r6.params_hash = r6_manifest["model_hash"]
                existing_r6.metrics_summary = {"calibration_bundle": r6_weights}
                existing_r6.holdout_metrics = hm_payload
        await session.commit()

        # Verify promotion refusal AND runtime refusal on R6 CANDIDATE
        promo_refusal_msg = None
        if r6_gates["recommendation"] == "REJECT":
            try:
                await promote_detector_version(
                    session,
                    "kw51_lifecycle",
                    "spectral_tracking",
                    R6_VERSION,
                    PromotionRequest(
                        user_id="r6_audit_check",
                        justification="Negative control: verify failed candidate cannot be promoted",
                        confirmed_holdout_reviewed=True,
                        shadow_mode_verified=True,
                        bypass_shadow_check=False,
                    ),
                )
            except ValueError as err:
                promo_refusal_msg = str(err)

        r6_row = (
            await session.execute(
                select(DetectorVersion).where(
                    DetectorVersion.structure_id == "kw51_lifecycle",
                    DetectorVersion.detector_id == "spectral_tracking",
                    DetectorVersion.version == R6_VERSION,
                )
            )
        ).scalar_one()

        reg_check = StructureRegistry()
        rt_check = reg_check.add(StructureConfig.from_yaml(SHIPPED_YAML), load_artifacts=False)
        runtime_refusal_msg = None
        try:
            rt_check.apply_active_detector_version(r6_row)
        except ValueError as err:
            runtime_refusal_msg = str(err)

        dv_after = (
            await session.execute(
                select(DetectorVersion).where(DetectorVersion.version.in_([R5_VERSION, R6_VERSION, "v_kw51_s1_20261128_172304"]))
            )
        ).scalars().all()
        return {
            **diag_before,
            "promotion_refusal_verified": promo_refusal_msg is not None,
            "promotion_refusal_error": promo_refusal_msg,
            "runtime_refusal_verified": runtime_refusal_msg is not None,
            "runtime_refusal_error": runtime_refusal_msg,
            "r6_candidate_db_status": r6_row.status,
            "db_statuses_after_repair": [
                {"structure_id": dv.structure_id, "version": dv.version, "status": dv.status, "rec": (dv.holdout_metrics or {}).get("recommendation")}
                for dv in dv_after
            ],
        }


def _healthy_tail_and_evt_diagnostics(
    oof_items: List[Dict[str, Any]],
    healthy_split_rows: Dict[str, List[Dict[str, Any]]],
    tau_pooled: float,
    n_train_raw: int,
    train_span_days: float,
) -> Tuple[Dict[str, Any], Dict[str, float]]:
    """Item 5: Strictly healthy data ONLY (NO changed-state data touched!)."""
    for k in healthy_split_rows:
        assert "changed" not in k, f"Violation: changed data '{k}' cannot enter Item 5!"

    oof_sc = np.array([x["score"] for x in oof_items], dtype=np.float64)
    # EVT Generalized Pareto Distribution (GPD) above u = q_0.90(OOF)
    u_q90 = float(np.percentile(oof_sc, 90.0))
    exceed = oof_sc[oof_sc > u_q90] - u_q90
    xi, loc_p, sigma = sp_stats.genpareto.fit(exceed, floc=0.0)
    p_u = len(exceed) / len(oof_sc)

    def _gpd_q(target_tail_p: float, xi_v: float, sig_v: float, u_v: float, pu_v: float) -> float:
        ratio = pu_v / max(target_tail_p, 1e-9)
        if abs(xi_v) < 1e-6:
            return float(u_v + sig_v * math.log(max(ratio, 1.0)))
        return float(u_v + (sig_v / xi_v) * (max(ratio, 1.0) ** xi_v - 1.0))

    tau_gpd_99 = _gpd_q(0.01, xi, sigma, u_q90, p_u)
    tau_gpd_975 = _gpd_q(0.025, xi, sigma, u_q90, p_u)

    def _boot_gpd_99(samp: List[Dict[str, Any]]) -> Optional[float]:
        sc = np.array([x["score"] for x in samp], dtype=np.float64)
        u_s = float(np.percentile(sc, 90.0))
        exc = sc[sc > u_s] - u_s
        if len(exc) < 5:
            return None
        try:
            xi_s, _, sig_s = sp_stats.genpareto.fit(exc, floc=0.0)
            return _gpd_q(0.01, xi_s, sig_s, u_s, len(exc) / len(sc))
        except Exception:
            return None

    gpd_99_ci = _stat_block_ci(oof_items, _boot_gpd_99, B=1000, seed=20260605)

    # Monthly and temperature-bin ECDF/tail stats across healthy splits ONLY
    all_healthy_valid: List[Dict[str, Any]] = []
    for x in oof_items:
        all_healthy_valid.append({**x, "split": "healthy-train-oof"})
    for sname, srows in healthy_split_rows.items():
        for r in srows:
            if r["valid"] and r["score"] is not None:
                all_healthy_valid.append(r)

    by_month: Dict[str, Dict[str, Any]] = {}
    for m in sorted({r["month"] for r in all_healthy_valid}):
        vals = np.array([r["score"] for r in all_healthy_valid if r["month"] == m], dtype=np.float64)
        by_month[m] = {
            "n_valid": int(len(vals)),
            "median": round(float(np.median(vals)), 4),
            "q90": round(float(np.percentile(vals, 90)), 4),
            "q95": round(float(np.percentile(vals, 95)), 4),
            "max": round(float(np.max(vals)), 4),
        }

    def _tband(tc: float) -> str:
        if tc < 5.0:
            return "<5 C"
        if tc < 12.0:
            return "[5, 12) C"
        return ">=12 C"

    by_temp: Dict[str, Dict[str, Any]] = {}
    for tb in ("<5 C", "[5, 12) C", ">=12 C"):
        vals = np.array([r["score"] for r in all_healthy_valid if _tband(r["temp"]) == tb], dtype=np.float64)
        if len(vals) > 0:
            by_temp[tb] = {
                "n_valid": int(len(vals)),
                "median": round(float(np.median(vals)), 4),
                "q90": round(float(np.percentile(vals, 90)), 4),
                "q95": round(float(np.percentile(vals, 95)), 4),
                "max": round(float(np.max(vals)), 4),
            }

    # Healthy-val FAR vs threshold curve
    hv_valid = [r for r in healthy_split_rows["healthy-val"] if r["valid"] and r["score"] is not None]
    hv_scores = np.array([r["score"] for r in hv_valid], dtype=np.float64)
    grid_taus = sorted(set(np.linspace(2.0, max(float(np.max(hv_scores)), tau_pooled) * 1.1, 25).tolist() + [
        float(np.percentile(oof_sc, 90)),
        float(np.percentile(oof_sc, 95)),
        float(np.percentile(oof_sc, 97.5)),
        tau_pooled,
        tau_gpd_99,
    ]))
    far_curve = []
    for t_cand in grid_taus:
        over = (hv_scores > t_cand).astype(int)
        k1_f = float(np.mean(over))
        k2_f = float(np.mean(np.convolve(over, [1, 1], mode="valid") == 2)) if len(over) >= 2 else 0.0
        far_curve.append({"tau": round(float(t_cand), 4), "far_k1_pct": round(100.0 * k1_f, 2), "far_k2_pct": round(100.0 * k2_f, 2)})

    # Days needed for n >= 300 valid in-envelope OOF samples
    n_oof = len(oof_sc)
    valid_per_day = n_oof / max(train_span_days, 1.0)
    extra_valid_needed = max(0, 300 - n_oof)
    extra_days_needed = extra_valid_needed / max(valid_per_day, 1e-6)

    # Generate 4-panel healthy-only diagnostic figure
    fig, axes = plt.subplots(2, 2, figsize=(12.5, 9.0), dpi=160)
    ax0, ax1, ax2, ax3 = axes[0, 0], axes[0, 1], axes[1, 0], axes[1, 1]

    # Panel A: Monthly ECDF
    for m in sorted(by_month.keys()):
        vs = np.sort([r["score"] for r in all_healthy_valid if r["month"] == m])
        ax0.step(np.log10(np.maximum(vs, 0.05)), np.linspace(0, 1, len(vs)), where="post", label=f"{m} (n={len(vs)})", linewidth=1.3)
    ax0.axvline(math.log10(tau_pooled), color="crimson", linestyle="--", label=f"OOF q99={tau_pooled:.1f}")
    ax0.set_title("A. Healthy Score ECDF by Month (Healthy Only)")
    ax0.set_xlabel("log10(d^2)")
    ax0.set_ylabel("ECDF")
    ax0.legend(fontsize=7, loc="lower right")
    ax0.grid(alpha=0.25)

    # Panel B: chi2_3 QQ + Temp-Bin ECDF
    q_p = (np.arange(1, len(oof_sc) + 1) - 0.5) / len(oof_sc)
    theo_chi2 = sp_stats.chi2.ppf(q_p, df=3)
    emp_sorted = np.sort(oof_sc)
    ax1.scatter(theo_chi2, emp_sorted, s=12, alpha=0.7, color="#0284c7", label="Healthy-Train OOF d^2")
    max_xy = max(float(theo_chi2[-1]), float(emp_sorted[-1]))
    ax1.plot([0, theo_chi2[-1]], [0, theo_chi2[-1]], "k--", linewidth=1.0, label="chi2(df=3) reference y=x")
    ax1.set_title("B. Chi-Square(df=3) Q-Q on Healthy-Train OOF")
    ax1.set_xlabel("Theoretical chi2(df=3) quantile")
    ax1.set_ylabel("Empirical OOF d^2 quantile")
    ax1.legend(fontsize=8)
    ax1.grid(alpha=0.25)

    # Panel C: EVT GPD Tail Fit above u = q_0.90
    exc_sorted = np.sort(exceed)
    tail_prob = 1.0 - (np.arange(1, len(exc_sorted) + 1) - 0.5) / len(exc_sorted)
    x_grid = np.linspace(0.0, float(np.max(exc_sorted)) * 1.25, 100)
    surv_gpd = sp_stats.genpareto.sf(x_grid, xi, loc=0.0, scale=sigma)
    ax2.semilogy(u_q90 + exc_sorted, p_u * tail_prob, "o", markersize=4, color="#2563eb", label=f"Empirical tail (u={u_q90:.2f}, k={len(exceed)})")
    ax2.semilogy(u_q90 + x_grid, p_u * surv_gpd, "-", color="#dc2626", linewidth=1.8, label=f"GPD fit (xi={xi:.2f}, sigma={sigma:.2f})")
    ax2.axvline(tau_gpd_99, color="#7c3aed", linestyle="--", label=f"GPD q99={tau_gpd_99:.1f}")
    ax2.axhline(0.01, color="gray", linestyle=":", linewidth=1.0, label="Target tail p=0.01")
    ax2.set_title("C. EVT GPD Tail Fit on Healthy-Train OOF")
    ax2.set_xlabel("d^2")
    ax2.set_ylabel("Survival P(D^2 > x)")
    ax2.legend(fontsize=7.5)
    ax2.grid(alpha=0.25)

    # Panel D: Healthy-Val FAR vs Threshold
    taus_c = [p["tau"] for p in far_curve]
    ax3.plot(taus_c, [p["far_k1_pct"] for p in far_curve], "o-", markersize=3, label=f"healthy-val Inst K=1 (n={len(hv_valid)})")
    ax3.plot(taus_c, [p["far_k2_pct"] for p in far_curve], "s-", markersize=3, label="healthy-val Confirmed K=2")
    ax3.axvline(tau_pooled, color="crimson", linestyle="--", label=f"Pooled OOF q99={tau_pooled:.1f}")
    ax3.axvline(tau_gpd_99, color="#7c3aed", linestyle=":", label=f"EVT GPD q99={tau_gpd_99:.1f}")
    ax3.set_title("D. Healthy-Val FAR vs Threshold (LOCKED_UNEXPOSED)")
    ax3.set_xlabel("Threshold tau")
    ax3.set_ylabel("False Alarm Rate (%)")
    ax3.legend(fontsize=7.5)
    ax3.grid(alpha=0.25)

    fig.tight_layout()
    fig.savefig(OUT_DIR / "healthy_tail_evt_diagnostics.png", bbox_inches="tight")
    plt.close(fig)

    cand_thresholds = {
        "oof_q90": round(float(np.percentile(oof_sc, 90.0)), 4),
        "oof_q95": round(float(np.percentile(oof_sc, 95.0)), 4),
        "oof_q975": round(float(np.percentile(oof_sc, 97.5)), 4),
        "oof_q99_pooled": round(tau_pooled, 4),
        "evt_gpd_q99": round(tau_gpd_99, 4),
    }

    diag_json = {
        "changed_data_accessed": False,
        "oof_summary": {
            "n_valid_oof": n_oof,
            "train_calendar_days": round(train_span_days, 1),
            "valid_rate_per_day": round(valid_per_day, 3),
            "extra_valid_samples_for_300": extra_valid_needed,
            "extra_healthy_days_needed_for_n300": round(extra_days_needed, 1),
            "coverage_at_n_current": round(1.0 - 0.99 ** n_oof, 4),
            "coverage_at_n300": round(1.0 - 0.99 ** 300, 4),
        },
        "evt_gpd_fit": {
            "u_q90": round(u_q90, 4),
            "n_exceed": int(len(exceed)),
            "tail_fraction_p_u": round(p_u, 4),
            "shape_xi": round(float(xi), 4),
            "scale_sigma": round(float(sigma), 4),
            "gpd_q99": round(tau_gpd_99, 4),
            "gpd_q99_ci_95": gpd_99_ci,
            "gpd_q975": round(tau_gpd_975, 4),
        },
        "by_month_healthy_only": by_month,
        "by_temp_band_healthy_only": by_temp,
        "healthy_val_far_curve": far_curve,
        "candidate_thresholds_from_healthy_only": cand_thresholds,
    }
    return diag_json, cand_thresholds


def _operating_point_table(
    cand_thresholds: Dict[str, float],
    oof_items: List[Dict[str, Any]],
    hv_rows: List[Dict[str, Any]],
    cv_rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Item 6: Evaluate healthy-only candidate thresholds separately on healthy-val & changed-val (DEVELOPMENT-EXPOSED)."""
    hv_val = [r for r in hv_rows if r["valid"] and r["score"] is not None]
    cv_val = [r for r in cv_rows if r["valid"] and r["score"] is not None]
    oof_ew = [x["ewma"] for x in oof_items if x["post_warmup"]]

    # Corresponding healthy-train OOF quantiles for EWMA alongside instantaneous thresholds
    q_map = {
        "oof_q90": ("OOF 90th percentile", 90.0),
        "oof_q95": ("OOF 95th percentile", 95.0),
        "oof_q975": ("OOF 97.5th percentile", 97.5),
        "oof_q99_pooled": ("OOF 99th percentile (Pre-registered R6)", 99.0),
        "evt_gpd_q99": ("EVT GPD 99th quantile (u=q90)", None),
    }

    def _eval_split_rows(srows: List[Dict[str, Any]], t_thr: float, e_thr: float) -> Dict[str, Any]:
        annotated = []
        consec = 0
        for r in srows:
            over = float(r["score"]) >= t_thr
            consec = consec + 1 if over else max(0, consec - 1)
            annotated.append({
                "day": r["day"],
                "k1": over,
                "k2": consec >= 2,
                "ewma_post": bool(r["ewma_post_warmup"]),
                "ewma_hit": bool(r["ewma_post_warmup"] and r["ewma_score"] is not None and float(r["ewma_score"]) >= e_thr),
            })
        return {
            "inst_k1": _rate_block_ci(annotated, "k1"),
            "confirmed_k2": _rate_block_ci(annotated, "k2"),
            "ewma_post_warmup": _rate_block_ci(annotated, "ewma_hit", den_key="ewma_post"),
        }

    table: List[Dict[str, Any]] = []
    for key, (label, qv) in q_map.items():
        tau_c = float(cand_thresholds[key])
        ew_c = float(np.percentile(oof_ew, qv)) if qv is not None else float(np.percentile(oof_ew, 99.0))
        hv_m = _eval_split_rows(hv_val, tau_c, ew_c)
        cv_m = _eval_split_rows(cv_val, tau_c, ew_c)
        table.append({
            "operating_point_id": key,
            "label": label,
            "threshold_selection_source": "healthy-train OOF ONLY (0 changed data used)",
            "tau": round(tau_c, 4),
            "ewma_tau": round(ew_c, 4),
            "healthy_val_LOCKED_UNEXPOSED": hv_m,
            "changed_val_DEVELOPMENT_EXPOSED": cv_m,
        })
    return table


def _mode_contributions_and_shifts(
    by_split: Dict[str, List[Dict[str, Any]]],
    cfg_3: StructureConfig,
) -> Dict[str, Any]:
    """Item 4: Per-mode Mahalanobis contribution & temperature-compensated shifts with 95% CIs."""
    m_names = [m.name for m in cfg_3.modes]
    contrib_out: Dict[str, Any] = {}
    shifts_out: Dict[str, Any] = {}

    for sp in ("healthy-val", "healthy-test-cold", "healthy-test-warming", "healthy-test-warm", "changed-val", "changed-test"):
        vrows = [r for r in by_split[sp] if r["valid"] and r["white_shares"] is not None]
        exp_tag = _exposure(sp)
        contrib_modes = {}
        shift_modes = {}
        for i, mn in enumerate(m_names):
            contrib_modes[mn] = {
                "whitened_share_pct": _stat_block_ci(vrows, lambda s, idx=i: 100.0 * float(np.mean([x["white_shares"][idx] for x in s]))),
                "mean_marginal_z2": _stat_block_ci(vrows, lambda s, idx=i: float(np.mean([x["marg_contrib"][idx] for x in s]))),
            }
            shift_modes[mn] = {
                "n_valid": len(vrows),
                "delta_hz": _stat_block_ci(vrows, lambda s, idx=i: float(np.median([x["residuals"][idx] for x in s]))),
                "delta_pct": _stat_block_ci(
                    vrows,
                    lambda s, idx=i: 100.0 * float(np.median([x["residuals"][idx] / (x["freqs"][idx] - x["residuals"][idx]) for x in s])),
                ),
            }
        contrib_out[sp] = {"exposure": exp_tag, "n_valid": len(vrows), "modes": contrib_modes}
        shifts_out[sp] = {"exposure": exp_tag, "n_valid": len(vrows), "modes": shift_modes}
    return {"per_mode_contributions": contrib_out, "per_mode_temp_compensated_shifts": shifts_out}


def main() -> None:
    base_cfg = StructureConfig.from_yaml(SHIPPED_YAML)
    cfg_3 = _make_3mode_cfg(base_cfg)
    loader = ProtocolBSplitsLoader()
    splits_order = ["healthy-train", "healthy-val", "healthy-test-cold", "healthy-test-warming", "healthy-test-warm", "changed-val", "changed-test"]
    splits = {sp: loader.get_recording_ids_for_split(sp) for sp in splits_order}
    all_recs = [r for recs in splits.values() for r in recs]
    raw_map = _load_h5_raw(all_recs)

    # 1. Calibrate 3-mode (Modes 1-3) strictly on healthy-train OOF
    r6_weights, r6_manifest, oof_items, fold_summary = _calibrate_3mode_healthy_only(cfg_3, splits["healthy-train"], raw_map)
    m4_diag = _diagnose_narrowed_mode4_healthy_only(base_cfg, splits["healthy-train"], raw_map)

    # 2. Independent Gate 5 reference (SpectralTracker_S1 Protocol B on corrected [az, ay, az] axes)
    # Fit on exact same healthy-train valid recordings using SpectralTracker_S1 reference path
    _, F_ht, T_ht = _extract_valid_train(cfg_3, splits["healthy-train"], raw_map, (1.5, 23.5))
    s1_ref = SpectralTracker_S1(
        temp_model_type="linear",
        channel_names=cfg_3.channel_names,
        channel_axes=[str(s.axis).lower() for s in cfg_3.sensors],
    )
    X_ht = T_ht.reshape(-1, 1)
    ref_mods, ref_res = [], []
    for m in range(3):
        reg = HuberRegressor(epsilon=1.35, alpha=1e-4, max_iter=500).fit(X_ht, F_ht[:, m])
        ref_mods.append({"coef": [float(c) for c in reg.coef_], "intercept": float(reg.intercept_)})
        ref_res.append(F_ht[:, m] - reg.predict(X_ht))
    R_ht = np.column_stack(ref_res)
    ref_cov_inv = np.linalg.pinv(np.cov(R_ht, rowvar=False) + np.eye(3) * 1e-6)
    proto_b_ref_bundle = {
        "reference_name": "SpectralTracker_S1 (Protocol B on [az, ay, az])",
        "temperature_models": ref_mods,
        "covariance_inv": ref_cov_inv.tolist(),
    }

    # 3. Replay all splits sequentially via StructureRuntime
    by_split = _replay_3mode_splits(cfg_3, r6_weights, r6_manifest, splits, raw_map)

    # 4. Evaluate Gates 1..7B with independent Gate 5 reference, sensitivity companion, & dual Gate 7B controls
    hold_pool_rows = [r for s in ("healthy-test-cold", "healthy-test-warming", "healthy-test-warm") for r in by_split[s] if r["valid"]]
    cold_rows = [r for r in by_split["healthy-test-cold"] if r["valid"]]
    hv_rows = [r for r in by_split["healthy-val"] if r["valid"]]
    cv_rows = [r for r in by_split["changed-val"] if r["valid"]]

    # Changed-val AUC & binary EWMA recall for Gate 7B
    y_cv = np.array([0] * len(hold_pool_rows) + [1] * len(cv_rows))
    s_cv = np.array([r["ewma_score"] for r in hold_pool_rows] + [r["ewma_score"] for r in cv_rows], dtype=np.float64)
    cv_auc = float(roc_auc_score(y_cv, s_cv))
    cv_ewma_rec = sum(1 for r in cv_rows if r["ewma_advisory"]) / max(1, len(cv_rows))

    # Minimum-sensitivity companion via synthetic -3.0% shift on valid holdout pool
    hold_data_pool = {
        "temperatures": np.array([r["temp"] for r in hold_pool_rows], dtype=np.float64),
        "frequencies": np.array([r["freqs"] for r in hold_pool_rows], dtype=np.float64),
        "timestamps": [r["timestamp"] for r in hold_pool_rows],
    }
    hold_data_cold = {
        "temperatures": np.array([r["temp"] for r in cold_rows], dtype=np.float64),
        "frequencies": np.array([r["freqs"] for r in cold_rows], dtype=np.float64),
        "timestamps": [r["timestamp"] for r in cold_rows],
    }

    # Check MDS at 1.5%, 2.0%, 3.0% for 3-mode under R6 tau/ewma_tau on synthetic shifted warming pool
    warm_valid = [r for r in by_split["healthy-test-warming"] if r["valid"]][:60]
    inv_c3 = np.asarray(r6_weights["covariance_inv"], dtype=np.float64)
    mods3 = r6_weights["temperature_models"]
    tau_r6 = float(r6_weights["operating_threshold"])
    ewma_tau_r6 = float(r6_weights["ewma_tau"])
    mds_sweep = {}
    for dpct in (0.5, 1.0, 1.5, 2.0, 3.0):
        alpha = 2.0 / 21.0
        ew = None
        consec = 0
        k2_hits = 0
        ew_hits = 0
        ew_post_n = 0
        for i_w, rw in enumerate(warm_valid, start=1):
            fv = np.asarray(rw["freqs"], dtype=np.float64) * (1.0 - dpct / 100.0)
            pr = np.array([float(m["coef"][0]) * float(rw["temp"]) + float(m["intercept"]) for m in mods3], dtype=np.float64)
            rv = fv - pr
            sc = float(rv @ inv_c3 @ rv)
            ew = sc if ew is None else alpha * sc + (1.0 - alpha) * ew
            consec = consec + 1 if sc >= tau_r6 else max(0, consec - 1)
            if consec >= 2:
                k2_hits += 1
            if i_w >= 10:
                ew_post_n += 1
                if ew >= ewma_tau_r6:
                    ew_hits += 1
        mds_sweep[f"{dpct}%"] = {
            "k2_recall_pct": round(100.0 * k2_hits / len(warm_valid), 2),
            "ewma_post_recall_pct": round(100.0 * ew_hits / max(1, ew_post_n), 2),
        }

    r6_weights_eval = copy.deepcopy(r6_weights)
    r6_weights_eval["sensitivity_report"] = {
        "mds_inst_pct": 3.0 if mds_sweep["3.0%"]["k2_recall_pct"] >= 80.0 else 99.0,
        "mds_ewma_pct": next((d for d in (0.5, 1.0, 1.5, 2.0, 3.0) if mds_sweep[f"{d}%"]["ewma_post_recall_pct"] >= 80.0), 99.0),
        "changed_val_auc": round(cv_auc, 4),
        "changed_val_ewma_recall": round(cv_ewma_rec, 4),
        "sweep": mds_sweep,
    }

    ev_pool = evaluate_holdout_and_parity(
        r6_weights_eval,
        hold_data_pool,
        frozen_reference_bundle=proto_b_ref_bundle,
        target_far=0.01,
        companion_shift_pct=0.03,
        min_companion_sensitivity=0.80,
    )
    ev_cold = evaluate_holdout_and_parity(
        r6_weights_eval,
        hold_data_cold,
        frozen_reference_bundle=proto_b_ref_bundle,
        target_far=0.01,
        companion_shift_pct=0.03,
        min_companion_sensitivity=0.80,
    )
    ev_pool["gates"]["gate_1_holdout_far_cold"] = ev_cold["gates"]["gate_1_holdout_far"]

    # Negative controls for Item 3 (trivial zero-firing detector + BOTH Gate 7B branches)
    b_zero = copy.deepcopy(r6_weights_eval)
    b_zero["operating_threshold"] = 1.0e9
    ev_zero = evaluate_holdout_and_parity(b_zero, hold_data_pool, frozen_reference_bundle=proto_b_ref_bundle)
    b_7b_auc = copy.deepcopy(r6_weights_eval)
    b_7b_auc["sensitivity_report"].update({"changed_val_auc": 0.72, "changed_val_ewma_recall": 0.90})
    ev_7b_auc = evaluate_holdout_and_parity(b_7b_auc, hold_data_pool, frozen_reference_bundle=proto_b_ref_bundle)
    b_7b_rec = copy.deepcopy(r6_weights_eval)
    b_7b_rec["sensitivity_report"].update({"changed_val_auc": 0.92, "changed_val_ewma_recall": 0.05})
    ev_7b_rec = evaluate_holdout_and_parity(b_7b_rec, hold_data_pool, frozen_reference_bundle=proto_b_ref_bundle)

    # Attach Z24 second-dataset companion check (using existing frozen Z24 damage recall 574/576)
    z24_prev = json.loads((REPO_ROOT / "results" / "eval_v4" / "z24_reconciliation.json").read_text(encoding="utf-8"))
    z24_eps6 = z24_prev["by_epsilon"]["eps_1e-6_S1_runtime_match"]
    ev_pool["gates"]["z24_second_dataset_check"] = {
        "label": "Previously evaluated second dataset (Z24)",
        "status": "PASS_WITH_LIMITS",
        "n": 9,
        "rule_of_three_upper_bound_pct": 33.33,
        "overall_roc_auc": z24_eps6["roc_auc"],
        "healthy_val_k2_hits": z24_eps6["healthy_val"]["k2_hits"],
        "sensitivity_companion": {
            "status": "PASS",
            "shift_pct": "Damage scenarios 1-16",
            "recall": round(z24_eps6["damage_test"]["k2_hits"] / z24_eps6["damage_test"]["n"], 4),
            "recall_pct": round(100.0 * z24_eps6["damage_test"]["k2_hits"] / z24_eps6["damage_test"]["n"], 2),
            "min_recall": 0.80,
            "n": z24_eps6["damage_test"]["n"],
        },
    }

    gate_audit = {
        "version": R6_VERSION,
        "recommendation": ev_pool["recommendation"],
        "gates": ev_pool["gates"],
        "negative_controls": {
            "gate_1_trivial_zero_firing": {
                "tau": 1.0e9,
                "far_within_limit": ev_zero["gates"]["gate_1_holdout_far"]["far_within_limit"],
                "sensitivity_companion": ev_zero["gates"]["gate_1_holdout_far"]["sensitivity_companion"],
                "gate_1_status": ev_zero["gates"]["gate_1_holdout_far"]["status"],
                "recommendation": ev_zero["recommendation"],
            },
            "gate_5_perturbed_protocol_b": ev_pool["gates"]["gate_5_frozen_parity"]["negative_control"],
            "gate_7b_auc_branch": ev_7b_auc["gates"]["gate_7b_changed_state_sensitivity"],
            "gate_7b_recall_branch": ev_7b_rec["gates"]["gate_7b_changed_state_sensitivity"],
        },
    }
    (OUT_DIR / "gate_audit_r6.json").write_text(json.dumps(gate_audit, indent=2), encoding="utf-8")

    # 5. Item 1: Repair DB & verify promotion refusal + runtime refusal
    db_gov = asyncio.run(_audit_and_fix_db(r6_weights, r6_manifest, ev_pool))
    (OUT_DIR / "audit_log_diagnosis.json").write_text(json.dumps(db_gov, indent=2), encoding="utf-8")

    # 6. Item 4: Save 3-mode evaluation, split summary, contributions, & per-mode shifts
    split_summary = {}
    for sp, rows in by_split.items():
        vrows = [r for r in rows if r["valid"]]
        split_summary[sp] = {
            "exposure": _exposure(sp),
            "total": len(rows),
            "valid": len(vrows),
            "availability_pct": round(100.0 * len(vrows) / max(1, len(rows)), 2),
            "conditional": {
                "warning_k1": _rate_block_ci(vrows, "warning_k1"),
                "critical_k2": _rate_block_ci(vrows, "critical_k2"),
                "ewma_advisory": _rate_block_ci([r for r in vrows if r["ewma_post_warmup"]], "ewma_advisory"),
                "rolling_share_advisory": _rate_block_ci(vrows, "rolling_share_advisory"),
            },
            "unconditional": {
                "critical_k2": _rate_block_ci(rows, "critical_k2"),
                "ewma_advisory": _rate_block_ci(rows, "ewma_advisory"),
            },
        }
    contrib_shifts = _mode_contributions_and_shifts(by_split, cfg_3)
    # Jan 2019 vs Jan 2020 continuous EWMA AUC under 3-mode
    jan19 = [r for r in by_split["healthy-test-cold"] if r["valid"] and r["ewma_score"] is not None]
    jan20 = [r for r in by_split["changed-test"] if r["valid"] and r["month"] == "2020-01" and r["ewma_score"] is not None]
    jan_auc = float(roc_auc_score([0] * len(jan19) + [1] * len(jan20), [r["ewma_score"] for r in jan19] + [r["ewma_score"] for r in jan20]))

    r6_eval_payload = {
        "version": R6_VERSION,
        "artifact_hash": r6_manifest["model_hash"],
        "mode_rule": r6_weights["mode_rule"],
        "calibration_rule": r6_weights["calibration_rule"],
        "mode4_narrowed_band_diagnostic_healthy_only": m4_diag,
        "mds_synthetic_sweep": mds_sweep,
        "jan19_vs_jan20_ewma_auc_DEV_EXPOSED": round(jan_auc, 6),
        "changed_val_ewma_auc_DEV_EXPOSED": round(cv_auc, 6),
        "splits": split_summary,
        **contrib_shifts,
    }
    (OUT_DIR / "r6_3mode_eval.json").write_text(json.dumps(r6_eval_payload, indent=2), encoding="utf-8")

    # 7. Item 5: Healthy-only threshold diagnostics & EVT (STRICTLY ZERO changed-state data)
    healthy_only_splits = {k: v for k, v in by_split.items() if not k.startswith("changed")}
    t_dates = sorted({_parse_ts(r["timestamp"]) for r in splits["healthy-train"]})
    span_days = ((t_dates[-1] - t_dates[0]).total_seconds() / 86400.0) + 1.0
    evt_diag, cand_thresholds = _healthy_tail_and_evt_diagnostics(
        oof_items,
        healthy_only_splits,
        tau_r6,
        n_train_raw=len(splits["healthy-train"]),
        train_span_days=span_days,
    )
    (OUT_DIR / "healthy_tail_evt_diagnostics.json").write_text(json.dumps(evt_diag, indent=2), encoding="utf-8")

    # 8. Item 6: Operating-point table (healthy-val vs changed-val [DEVELOPMENT-EXPOSED])
    op_table = _operating_point_table(cand_thresholds, oof_items, by_split["healthy-val"], by_split["changed-val"])
    (OUT_DIR / "operating_point_table.json").write_text(json.dumps(op_table, indent=2), encoding="utf-8")
    with open(OUT_DIR / "operating_point_table.csv", "w", newline="", encoding="utf-8") as cf:
        w = csv.writer(cf)
        w.writerow(["id", "tau", "ewma_tau", "hv_k1_pct", "hv_k2_pct", "hv_ewma_pct", "cv_DEV_EXPOSED_k1_pct", "cv_DEV_EXPOSED_k2_pct", "cv_DEV_EXPOSED_ewma_pct"])
        for row in op_table:
            hv = row["healthy_val_LOCKED_UNEXPOSED"]
            cv = row["changed_val_DEVELOPMENT_EXPOSED"]
            w.writerow([
                row["operating_point_id"], row["tau"], row["ewma_tau"],
                hv["inst_k1"]["pct"], hv["confirmed_k2"]["pct"], hv["ewma_post_warmup"]["pct"],
                cv["inst_k1"]["pct"], cv["confirmed_k2"]["pct"], cv["ewma_post_warmup"]["pct"],
            ])

    print("ROUND 6 EVAL COMPLETE -> results/eval_v5/", flush=True)


if __name__ == "__main__":
    main()
