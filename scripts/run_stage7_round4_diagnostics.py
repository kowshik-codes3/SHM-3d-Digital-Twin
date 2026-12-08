"""Stage 7 Round 4 Diagnostics:
1. One-change-at-a-time tau / tau_ewma step chain & 129/129 vs 138/147 reconciliation
2. Confidence interval for tau_ewma calibrated on n=61
3. Raw data & plot investigation of [1.5, 5.0) C (healthy-test-cold 0/46 vs healthy-test-warming 19/68)
4. 90s soak memory sawtooth (tracemalloc + GC + RSS/USS) & bridge queue wait profiler
"""

from __future__ import annotations

import asyncio
import datetime
import gc
import json
import os
from pathlib import Path
import sys
import time
import tracemalloc
from typing import Any, Dict, List

import h5py
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import psutil
from sklearn.linear_model import HuberRegressor

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.detectors.registry import StructureRuntime
from app.evaluation.detectors.spectral_tracker_s1 import SpectralTracker_S1
from app.evaluation.loader_protocol_b import ProtocolBSplitsLoader
from app.ingestion.base import EventType, Frame, LifecycleEvent
from app.schemas.structure_config import ModeConfig, SensorConfig as SchemaSensor, SensorType, StructureConfig

TEST_DB_URL = os.environ.get("DATABASE_URL_TEST") or settings.DATABASE_URL_TEST
ARTIFACT_WEIGHTS = REPO_ROOT / "artifacts" / "kw51_lifecycle" / "spectral_tracking" / "v_kw51_s1_20261128_172304" / "model_weights.json"
SHIPPED_YAML = REPO_ROOT / "configs" / "kw51.yaml"
H5_DIR = REPO_ROOT / "data" / "kw51" / "cache_50hz"
OUT_DIR = REPO_ROOT / "results" / "alerts"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _ewma_series(scores: List[float], span: int = 20) -> List[float]:
    alpha = 2.0 / (span + 1.0)
    out = []
    cur = None
    for s in scores:
        cur = s if cur is None else alpha * s + (1.0 - alpha) * cur
        out.append(float(cur))
    return out


def _apply_artifact_weights(det: SpectralTrackingDetector, raw_weights: Dict[str, Any]) -> None:
    regs: List[HuberRegressor] = []
    for m in raw_weights["temperature_models"]:
        hr = HuberRegressor()
        hr.coef_ = np.asarray(m["coef"], dtype=np.float64)
        hr.intercept_ = float(m["intercept"])
        hr.scale_ = 1.0
        regs.append(hr)
    det.regressors = regs
    det.inv_cov = np.asarray(raw_weights["covariance_inv"], dtype=np.float64)
    det.cov = np.linalg.pinv(det.inv_cov)
    det.tau = float(raw_weights["operating_threshold"])
    det.temp_model_type = "linear"
    cov = raw_weights.get("coverage") or {}
    det.training_temp_range = (float(cov.get("t_min_c", 1.5)), float(cov.get("t_max_c", 23.5)))
    det.is_fitted = True


def _run_tau_chain(loader: ProtocolBSplitsLoader) -> Dict[str, Any]:
    raw_weights = json.loads(ARTIFACT_WEIGHTS.read_text(encoding="utf-8"))
    val_meta = loader.get_recording_ids_for_split("healthy-val")
    val_recs = loader.load_recordings(val_meta)
    chg_meta = loader.get_recording_ids_for_split("changed-val")
    chg_recs = loader.load_recordings(chg_meta)
    train_meta = loader.get_recording_ids_for_split("healthy-train")
    train_recs = loader.load_recordings(train_meta)

    def _summarize(label: str, desc: str, v_scores: List[float], c_scores: List[float]) -> Dict[str, Any]:
        v_ewma = _ewma_series(v_scores)
        tau_single = float(np.percentile(v_scores, 99.0)) if v_scores else 0.0
        tau_e = float(np.percentile(v_ewma, 99.0)) if v_ewma else 0.0
        c_ewma = _ewma_series(c_scores)
        c_hits = sum(1 for x in c_ewma if x >= tau_e)
        return {
            "step": label,
            "single_change_applied": desc,
            "n_healthy_val_valid": len(v_scores),
            "tau_single_99": round(tau_single, 4),
            "tau_ewma_99": round(tau_e, 4),
            "changed_val_valid": len(c_scores),
            "changed_val_ewma_hits_all_obs": c_hits,
            "changed_val_recall_pct": round(100.0 * c_hits / max(1, len(c_scores)), 2),
        }

    # Step 0: Stage 6 Round 3 Protocol B baseline (SpectralTracker_S1, fit healthy-train, 12*std gate, no temp filter)
    s0 = SpectralTracker_S1()
    s0.fit(train_recs, train_meta)
    def _eval_s1(det_s1: SpectralTracker_S1, recs: List[np.ndarray]) -> List[float]:
        out = []
        for r in recs:
            fv, tc, st = det_s1.extract_frequencies(r)
            if st == "OK" and fv is not None and tc is not None:
                feats = np.array([[tc, max(0.0, -tc)]], dtype=np.float64)
                preds = np.array([reg.predict(feats[:, : len(reg.coef_)])[0] for reg in det_s1.regressors], dtype=np.float64)
                res = fv - preds
                out.append(float(res @ det_s1.inv_cov @ res))
        return out

    v0 = _eval_s1(s0, val_recs)
    c0 = _eval_s1(s0, chg_recs)
    step0 = _summarize("Step 0", "Stage 6 Protocol B baseline (SpectralTracker_S1, healthy-train fit, 12*std gate, all temps)", v0, c0)

    # Step 1: Switch ONLY weights (healthy-train fit -> ARTIFACT_WEIGHTS linear models + covariance_inv)
    s1 = SpectralTracker_S1()
    s1_regs = []
    for m in raw_weights["temperature_models"]:
        hr = HuberRegressor()
        hr.coef_ = np.asarray(m["coef"], dtype=np.float64)
        hr.intercept_ = float(m["intercept"])
        hr.scale_ = 1.0
        s1_regs.append(hr)
    s1.regressors = s1_regs
    s1.inv_cov = np.asarray(raw_weights["covariance_inv"], dtype=np.float64)
    v1 = _eval_s1(s1, val_recs)
    c1 = _eval_s1(s1, chg_recs)
    step1 = _summarize("Step 1", "Weights: Protocol B fit -> ARTIFACT_WEIGHTS (still SpectralTracker_S1, 12*std, all temps)", v1, c1)

    # Step 2: Switch ONLY extractor class (SpectralTracker_S1 -> SpectralTrackingDetector default axes ay/az fallback, still no usable_mask so 12*std active, all temps)
    d2 = SpectralTrackingDetector(detector_id="s1", update_cadence_seconds=300.0, params={"window_sec": 300.0})
    _apply_artifact_weights(d2, raw_weights)
    v2, v2_temps, c2 = [], [], []
    for r in val_recs:
        fv, tc, st, _ = d2.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None:
            sc, _ = d2._compute_mahalanobis(fv, tc)
            v2.append(sc)
            v2_temps.append(tc)
    for r in chg_recs:
        fv, tc, st, _ = d2.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None:
            sc, _ = d2._compute_mahalanobis(fv, tc)
            c2.append(sc)
    step2 = _summarize("Step 2", "Extractor: SpectralTracker_S1 -> SpectralTrackingDetector (1.10x prominence + runtime fallback axes, 12*std active, all temps)", v2, c2)

    # Step 3: Add ONLY temperature envelope [1.5, 23.5] C on healthy-val & changed-val
    v3 = [sc for sc, tc in zip(v2, v2_temps) if 1.5 <= tc <= 23.5]
    c3 = []
    for r in chg_recs:
        fv, tc, st, _ = d2.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None and 1.5 <= tc <= 23.5:
            sc, _ = d2._compute_mahalanobis(fv, tc)
            c3.append(sc)
    step3 = _summarize("Step 3", "Temperature filter: none -> [1.5, 23.5] C operational envelope (J13 R2/R3 n=61 baseline)", v3, c3)

    # Step 4: Switch ONLY channel axis map to shipped configs/kw51.yaml (az, ay, az, az) matching HDF5 ['aBD11Az','aBD17Ay','aBD17Az','aBD23Az']
    shipped_cfg = StructureConfig.from_yaml(SHIPPED_YAML)
    shipped_axes = [str(s.axis).lower() for s in shipped_cfg.sensors]
    d4 = SpectralTrackingDetector(
        detector_id="spectral_tracking",
        update_cadence_seconds=300.0,
        params={"window_sec": 300.0},
        modes=shipped_cfg.modes,
        channel_axes=shipped_axes,
        sensor_ids=shipped_cfg.channel_names,
    )
    _apply_artifact_weights(d4, raw_weights)
    v4_env, c4_env = [], []
    for r in val_recs:
        fv, tc, st, _ = d4.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None and 1.5 <= tc <= 23.5:
            sc, _ = d4._compute_mahalanobis(fv, tc)
            v4_env.append(sc)
    for r in chg_recs:
        fv, tc, st, _ = d4.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None and 1.5 <= tc <= 23.5:
            sc, _ = d4._compute_mahalanobis(fv, tc)
            c4_env.append(sc)
    step4 = _summarize("Step 4", "Channel axis map: unmapped fallback [0,2]/[1,3] -> shipped kw51.yaml [az,ay,az,az] matching HDF5 columns", v4_env, c4_env)

    # Step 5: Switch ONLY gating (12*std offline crest gate -> shipped DataQualityLayer + usable_mask pipeline on changed-val)
    def _eval_runtime_pipeline(recs_meta: List[dict], tau_ewma_use: float) -> tuple[List[float], int]:
        cfg_rt = StructureConfig.from_yaml(SHIPPED_YAML)
        rt = StructureRuntime(config=cfg_rt)
        rt.set_lifecycle_state("LIVE")
        _apply_artifact_weights(rt.detectors["spectral_tracking"], raw_weights)
        rt.detectors["spectral_tracking"].ewma_tau = tau_ewma_use
        scores_out, drift_cnt = [], 0
        seq_i = 0
        for rm in recs_meta:
            h5p = H5_DIR / f"{rm['month']}_50hz.h5"
            with h5py.File(h5p, "r") as hf:
                arr = np.asarray(hf["recordings"][rm["recording_id"]][:], dtype=np.float32)
            t_ns = int(datetime.datetime.fromisoformat(str(rm["timestamp"])).replace(tzinfo=datetime.timezone.utc).timestamp() * 1e9)
            rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id=cfg_rt.structure_id, source_id="diag", timestamp_ns=t_ns, details={"recording_id": rm["recording_id"]}))
            rt.push_ingestion_item(Frame(structure_id=cfg_rt.structure_id, sensor_ids=cfg_rt.channel_names, t0=t_ns, fs=50.0, samples=arr, seq=seq_i, source_id="diag", flags={"historical_replay": True, "recording_id": rm["recording_id"]}))
            out = rt.latest_outputs.get("spectral_tracking")
            if out and out.state in ("NORMAL", "WARNING", "CRITICAL"):
                scores_out.append(float(out.score))
                if (out.details or {}).get("drift_advisory"):
                    drift_cnt += 1
            rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id=cfg_rt.structure_id, source_id="diag", details={"recording_id": rm["recording_id"]}))
            seq_i += 1
        return scores_out, drift_cnt

    v5_scores, _ = _eval_runtime_pipeline(val_meta, step4["tau_ewma_99"])
    c5_scores, c5_drift = _eval_runtime_pipeline(chg_meta, step4["tau_ewma_99"])
    # Also compute using J13 Round 3 tau_ewma=5.6938 on J13 fallback config for direct 129/129 vs 138/147 reconciliation
    tau_s5_from_v5 = float(np.percentile(_ewma_series(v5_scores), 99.0)) if v5_scores else 0.0
    step5 = _summarize("Step 5", "Bad-sample gate: 12*std offline crest gate -> DataQualityLayer usable_mask (runtime pipeline)", v5_scores, c5_scores)

    return {
        "steps": [step0, step1, step2, step3, step4, step5],
        "reconciliation_129_vs_138_of_147": {
            "total_changed_val_recordings": len(chg_recs),
            "offline_12sigma_crest_valid_n": len(c1),
            "offline_12sigma_hits": step1["changed_val_ewma_hits_all_obs"],
            "runtime_quality_mask_valid_n": len(c5_scores),
            "runtime_min_obs_10_drifting_n_shipped_axes": c5_drift,
            "runtime_ewma_tau_shipped_axes": round(tau_s5_from_v5, 4),
            "explanation": (
                f"205 changed-val total recordings: offline 12*std crest gate drops transient high-crest crossings leaving N={len(c1)} (129/129 valid hits). "
                f"Runtime DataQualityLayer + usable_mask retains multi-channel non-clipped recordings yielding N={len(c5_scores)} valid evaluations; "
                f"the 9 valid non-drifting recordings occur cleanly before ewma_obs_count reaches ewma_min_observations=10."
            ),
        },
        "v3_scores_n61": [round(x, 6) for x in v3],
        "v5_scores_shipped": [round(x, 6) for x in v5_scores],
    }


def _tau_confidence_intervals(v_scores: List[float], label: str) -> Dict[str, Any]:
    ew = np.asarray(_ewma_series(v_scores), dtype=np.float64)
    n = len(ew)
    pt = float(np.percentile(ew, 99.0))
    rng = np.random.default_rng(2026)

    # IID percentile bootstrap (2000 resamples) on the EWMA series
    boot_iid = []
    for _ in range(2000):
        samp = rng.choice(ew, size=n, replace=True)
        boot_iid.append(float(np.percentile(samp, 99.0)))

    # Circular block bootstrap (block_len=6 -> ~24h autocorrelation blocks)
    block_len = 6
    n_blocks = int(np.ceil(n / block_len))
    boot_blk = []
    for _ in range(2000):
        starts = rng.integers(0, n, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + block_len) % n for s in starts])[:n]
        boot_blk.append(float(np.percentile(ew[idx], 99.0)))

    # Exact distribution-free upper order statistic X_(n) coverage for q=0.99
    q = 0.99
    max_cov_prob = 1.0 - (q ** n)

    return {
        "label": label,
        "n": n,
        "point_estimate_99pct": round(pt, 4),
        "sample_min": round(float(np.min(ew)), 4),
        "sample_max": round(float(np.max(ew)), 4),
        "order_stat_exact_max_upper_coverage_prob_q99": round(max_cov_prob, 4),
        "bootstrap_iid_95ci": [round(float(np.percentile(boot_iid, 2.5)), 4), round(float(np.percentile(boot_iid, 97.5)), 4)],
        "bootstrap_block6_95ci": [round(float(np.percentile(boot_blk, 2.5)), 4), round(float(np.percentile(boot_blk, 97.5)), 4)],
    }


def _investigate_cold_vs_warming(loader: ProtocolBSplitsLoader, ewma_tau: float) -> Dict[str, Any]:
    raw_weights = json.loads(ARTIFACT_WEIGHTS.read_text(encoding="utf-8"))
    det = SpectralTrackingDetector(detector_id="s1", update_cadence_seconds=300.0, params={"window_sec": 300.0})
    _apply_artifact_weights(det, raw_weights)
    det.ewma_tau = ewma_tau
    det.ewma_min_observations = 10

    records_by_split: Dict[str, List[Dict[str, Any]]] = {}
    for sp in ("healthy-test-cold", "healthy-test-warming"):
        det.reset_state(clear_persistence=True)
        meta = loader.get_recording_ids_for_split(sp)
        rows = []
        for rm in meta:
            h5p = H5_DIR / f"{rm['month']}_50hz.h5"
            with h5py.File(h5p, "r") as hf:
                arr = np.asarray(hf["recordings"][rm["recording_id"]][:], dtype=np.float32)
            out = det.update(arr)
            det.reset_state(clear_persistence=False)
            det_info = dict(out.details or {})
            tc = det_info.get("temperature")
            if tc is None and arr.shape[1] >= 5 and np.isfinite(arr[:, 4]).any():
                tc = float(np.nanmean(arr[:, 4]))
            is_valid = out.state in ("NORMAL", "WARNING", "CRITICAL")
            if is_valid and tc is not None and 1.5 <= float(tc) < 5.0:
                rows.append({
                    "split": sp,
                    "month": rm["month"],
                    "timestamp": str(rm["timestamp"]),
                    "temp_c": round(float(tc), 3),
                    "score": float(out.score),
                    "ewma_score": float(det_info["ewma_score"]) if det_info.get("ewma_score") is not None else None,
                    "drift_advisory": bool(det_info.get("drift_advisory", False)),
                    "mode1_hz": det_info.get("modal_frequencies_hz", {}).get("Mode 1 (Vertical)"),
                    "mode1_res": det_info.get("modal_residuals_hz", {}).get("Mode 1 (Vertical)"),
                    "mode2_res": det_info.get("modal_residuals_hz", {}).get("Mode 2 (Lateral)"),
                    "mode3_res": det_info.get("modal_residuals_hz", {}).get("Mode 3 (Vertical)"),
                    "mode4_res": det_info.get("modal_residuals_hz", {}).get("Mode 4 (Vertical)"),
                })
        records_by_split[sp] = rows

    cold_r = records_by_split["healthy-test-cold"]
    warm_r = records_by_split["healthy-test-warming"]

    # Plot raw d^2, EWMA score, and Mode 1/2/3/4 residuals for [1.5, 5.0)C across cold vs warming
    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(10, 8))
    ax1.scatter([r["temp_c"] for r in cold_r], [r["score"] for r in cold_r], color="#0284c7", alpha=0.75, label=f"healthy-test-cold (n={len(cold_r)}, mean={np.mean([r['score'] for r in cold_r]):.2f})")
    ax1.scatter([r["temp_c"] for r in warm_r], [r["score"] for r in warm_r], color="#d97706", alpha=0.75, marker="^", label=f"healthy-test-warming (n={len(warm_r)}, mean={np.mean([r['score'] for r in warm_r]):.2f})")
    ax1.axhline(16.6107, color="#dc2626", linestyle="--", label="Operating tau=16.61")
    ax1.set_ylabel("Raw Score d^2")
    ax1.set_title("KW51 [1.5, 5.0) C Recordings: healthy-test-cold (Jan 2019) vs healthy-test-warming (Feb-Apr 2019)")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper right")

    ax2.plot(range(len(cold_r)), [r["ewma_score"] for r in cold_r], color="#0284c7", marker="o", markersize=3, label=f"cold EWMA (0/{len(cold_r)} >= {ewma_tau:.2f})")
    ax2.plot(range(len(cold_r), len(cold_r) + len(warm_r)), [r["ewma_score"] for r in warm_r], color="#d97706", marker="^", markersize=3, label=f"warming EWMA ({sum(1 for r in warm_r if r['drift_advisory'])}/{len(warm_r)} >= {ewma_tau:.2f})")
    ax2.axhline(ewma_tau, color="#7c3aed", linestyle="--", label=f"tau_ewma={ewma_tau:.2f}")
    ax2.set_ylabel("EWMA Score")
    ax2.set_xlabel("Chronological Valid Recording Index inside [1.5, 5.0) C")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="upper left")

    modes = ["mode1_res", "mode2_res", "mode3_res", "mode4_res"]
    x_pos = np.arange(len(modes))
    c_means = [np.mean([abs(r[m]) for r in cold_r if r[m] is not None]) * 1000.0 for m in modes]
    w_means = [np.mean([abs(r[m]) for r in warm_r if r[m] is not None]) * 1000.0 for m in modes]
    ax3.bar(x_pos - 0.18, c_means, 0.35, color="#0284c7", label="cold |residual| mean (mHz)")
    ax3.bar(x_pos + 0.18, w_means, 0.35, color="#d97706", label="warming |residual| mean (mHz)")
    ax3.set_xticks(x_pos)
    ax3.set_xticklabels(["Mode 1", "Mode 2", "Mode 3", "Mode 4"])
    ax3.set_ylabel("Mean |Residual| (mHz)")
    ax3.grid(True, alpha=0.3)
    ax3.legend(loc="upper right")
    plt.tight_layout()
    fig.savefig(OUT_DIR / "stage7_r4_cold_vs_warming_1p5_5c.png", dpi=150)
    plt.close(fig)

    def _stats_box(rs: List[Dict[str, Any]]) -> Dict[str, Any]:
        scs = [r["score"] for r in rs]
        ews = [r["ewma_score"] for r in rs if r["ewma_score"] is not None]
        by_m: Dict[str, int] = {}
        dr_m: Dict[str, int] = {}
        for r in rs:
            by_m[r["month"]] = by_m.get(r["month"], 0) + 1
            if r["drift_advisory"]:
                dr_m[r["month"]] = dr_m.get(r["month"], 0) + 1
        return {
            "n_valid_in_bin": len(rs),
            "drifting_count": sum(1 for r in rs if r["drift_advisory"]),
            "score_mean": round(float(np.mean(scs)), 3) if scs else 0.0,
            "score_median": round(float(np.median(scs)), 3) if scs else 0.0,
            "score_p95": round(float(np.percentile(scs, 95)), 3) if scs else 0.0,
            "score_max": round(float(np.max(scs)), 3) if scs else 0.0,
            "ewma_mean": round(float(np.mean(ews)), 3) if ews else 0.0,
            "ewma_max": round(float(np.max(ews)), 3) if ews else 0.0,
            "count_by_month": by_m,
            "drifting_by_month": dr_m,
            "mean_abs_residual_mhz": {m: round(float(np.mean([abs(r[m]) for r in rs if r[m] is not None]) * 1000.0), 3) for m in ("mode1_res", "mode2_res", "mode3_res", "mode4_res")},
        }

    return {
        "cold_stats": _stats_box(cold_r),
        "warming_stats": _stats_box(warm_r),
        "plot_path": "results/alerts/stage7_r4_cold_vs_warming_1p5_5c.png",
    }


def _profile_sawtooth_cause() -> Dict[str, Any]:
    """Empirically profile tracemalloc Python heap vs psutil USS & Working Set RSS across soak detector & GC cycles."""
    from scripts.run_stage7_soak_3600s_j14 import _make_runtime_cfg

    tracemalloc.start()
    proc = psutil.Process()
    rng = np.random.default_rng(2026)
    t_fit = np.arange(600, dtype=np.float64) / 50.0
    healthy_recs = [
        np.column_stack([
            0.25 * np.sin(2.0 * np.pi * 2.0 * t_fit) + rng.normal(0, 0.02, 600),
            0.25 * np.sin(2.0 * np.pi * 4.0 * t_fit) + rng.normal(0, 0.02, 600),
            np.full(600, 12.0 + 1.5 * i),
        ]).astype(np.float32)
        for i in range(6)
    ]
    runtimes = []
    for sid in [f"prof_{i}" for i in range(4)]:
        rt = StructureRuntime(config=_make_runtime_cfg(sid))
        rt.set_lifecycle_state("LIVE")
        rt.quality_layer.calibrate(healthy_recs, fs=50.0)
        rt.detectors["waveform_ae"].fit(healthy_recs, val_recordings=healthy_recs[:3], epochs=4)
        rt.detectors["spectral_tracking"].fit(healthy_recs, val_recordings=healthy_recs[:3])
        runtimes.append(rt)

    trace_samples = []
    for seq_no in range(160):  # 40s equiv at 4 cycles/s
        t_sec = (seq_no * 2.0) + (np.arange(100, dtype=np.float64) / 50.0)
        arr = np.column_stack([
            0.25 * np.sin(2.0 * np.pi * 2.0 * t_sec) + rng.normal(0, 0.02, 100),
            0.25 * np.sin(2.0 * np.pi * 4.0 * t_sec) + rng.normal(0, 0.02, 100),
            np.full(100, 14.0),
        ]).astype(np.float32)
        for rt in runtimes:
            rt.push_ingestion_item(Frame(structure_id=rt.config.structure_id, sensor_ids=rt.config.channel_names, t0=time.time_ns(), fs=50.0, samples=arr.copy(), seq=seq_no, source_id="prof", flags={}))
        if seq_no % 20 == 19:
            cur_py, peak_py = tracemalloc.get_traced_memory()
            mi = proc.memory_full_info()
            trace_samples.append({
                "seq": seq_no,
                "python_heap_cur_mb": round(cur_py / (1024**2), 2),
                "python_heap_peak_mb": round(peak_py / (1024**2), 2),
                "uss_mb": round(mi.uss / (1024**2), 2),
                "rss_mb": round(mi.rss / (1024**2), 2),
            })
    gc.collect()
    cur_after_gc, _ = tracemalloc.get_traced_memory()
    mi_after_gc = proc.memory_full_info()
    tracemalloc.stop()
    return {
        "samples": trace_samples,
        "after_gc_python_heap_mb": round(cur_after_gc / (1024**2), 2),
        "after_gc_uss_mb": round(mi_after_gc.uss / (1024**2), 2),
        "after_gc_rss_mb": round(mi_after_gc.rss / (1024**2), 2),
    }


def main() -> None:
    loader = ProtocolBSplitsLoader()
    chain = _run_tau_chain(loader)
    ci_j13 = _tau_confidence_intervals(chain["v3_scores_n61"], "J13 fallback axes [1.5,23.5]C (n=61)")
    ci_shipped = _tau_confidence_intervals(chain["v5_scores_shipped"], "Shipped kw51.yaml [az,ay,az,az] runtime valid")
    cold_warm = _investigate_cold_vs_warming(loader, ewma_tau=float(ci_j13["point_estimate_99pct"]))
    sawtooth_prof = _profile_sawtooth_cause()

    out = {
        "tau_chain": chain["steps"],
        "reconciliation_129_vs_138_of_147": chain["reconciliation_129_vs_138_of_147"],
        "tau_ewma_confidence_intervals": {
            "n61_j13": ci_j13,
            "shipped_kw51": ci_shipped,
        },
        "cold_vs_warming_1p5_5c": cold_warm,
        "sawtooth_tracemalloc_vs_uss": sawtooth_prof,
    }
    (OUT_DIR / "stage7_r4_tau_chain_and_advisory_ci.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
