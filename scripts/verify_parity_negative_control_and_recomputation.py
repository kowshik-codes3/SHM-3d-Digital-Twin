"""Comprehensive verification of Protocol B Parity, Negative Control, and Stored vs Raw Recomputation."""

import os
import sys
import time
import numpy as np
import pandas as pd
from pathlib import Path

# Add backend to sys.path
sys.path.insert(0, os.path.abspath("backend"))

from app.evaluation.loader_protocol_b import ProtocolBSplitsLoader
from app.evaluation.detectors.spectral_tracker_s1 import SpectralTracker_S1
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1
from app.calibration.evaluator import evaluate_holdout_and_parity

def main():
    print("=== [1. PROTOCOL B PARITY COMPARISON & NEGATIVE CONTROL] ===")
    loader = ProtocolBSplitsLoader()
    
    train_records = loader.get_recording_ids_for_split("healthy-train")
    val_records = loader.get_recording_ids_for_split("healthy-val")
    holdout_cold_records = loader.get_recording_ids_for_split("healthy-test-cold")
    
    print(f"Loaded Protocol B records: Train={len(train_records)}, Val={len(val_records)}, Cold Holdout={len(holdout_cold_records)}")
    
    # Load raw data
    t0_load = time.perf_counter()
    train_data_raw = loader.load_recordings(train_records)
    val_data_raw = loader.load_recordings(val_records)
    holdout_data_raw = loader.load_recordings(holdout_cold_records)
    t_load_data = time.perf_counter() - t0_load
    print(f"Raw data load time ({len(train_data_raw) + len(val_data_raw) + len(holdout_data_raw)} recordings): {t_load_data:.3f} s")
    
    # Fit Reference S1 detector (Protocol B Frozen Detector with HDF5-derived axes)
    ref_s1 = SpectralTracker_S1(
        fs=50.0,
        nperseg=2048,
        window_sec=300.0,
        temp_model_type="piecewise_freezing",
        channel_names=loader.channel_names,
        channel_axes=loader.channel_axes,
    )
    ref_s1.fit(train_data_raw, train_records)
    ref_tau = ref_s1.calibrate(val_data_raw, target_far=0.01)
    
    # Extract features for candidate pipeline
    train_f_list, train_t_list = [], []
    for r in train_data_raw:
        f_vec, temp, status = ref_s1.extract_frequencies(r)
        if status == "OK" and f_vec is not None and temp is not None:
            train_f_list.append(f_vec)
            train_t_list.append(temp)
            
    val_f_list, val_t_list = [], []
    for r in val_data_raw:
        f_vec, temp, status = ref_s1.extract_frequencies(r)
        if status == "OK" and f_vec is not None and temp is not None:
            val_f_list.append(f_vec)
            val_t_list.append(temp)
            
    train_dict = {"temperatures": np.array(train_t_list), "frequencies": np.array(train_f_list)}
    val_dict = {"temperatures": np.array(val_t_list), "frequencies": np.array(val_f_list)}
    
    # Calibrate candidate model using pipeline_s1
    cand_bundle = calibrate_spectral_tracker_s1(
        train_data=train_dict,
        val_data=val_dict,
        structure_config={"target_far": 0.01, "freezing_expected": True, "min_subzero_hours": 0.0}
    )
    
    print("\n--- Comparing Frozen Reference S1 vs Candidate Pipeline ---")
    coef_diffs = []
    intercept_diffs = []
    for m in range(4):
        ref_c = ref_s1.regressors[m].coef_
        cand_c = np.array(cand_bundle["temperature_models"][m]["coef"])
        c_diff = float(np.max(np.abs(ref_c - cand_c)))
        
        ref_i = float(ref_s1.regressors[m].intercept_)
        cand_i = float(cand_bundle["temperature_models"][m]["intercept"])
        i_diff = abs(ref_i - cand_i)
        
        coef_diffs.append(c_diff)
        intercept_diffs.append(i_diff)
        print(f"Mode {m+1}: coef_max_diff = {c_diff:.8e}, intercept_diff = {i_diff:.8e}")
        
    inv_cov_diff = float(np.max(np.abs(ref_s1.inv_cov - np.array(cand_bundle["covariance_inv"]))))
    tau_diff = abs(ref_tau - cand_bundle["operating_threshold"])
    print(f"Covariance Inv Max Diff: {inv_cov_diff:.8e}")
    print(f"Operating Threshold Tau: Ref={ref_tau:.5f}, Cand={cand_bundle['operating_threshold']:.5f}, Delta={tau_diff:.8e}")
    
    # Hold-out evaluation with frozen reference
    holdout_f_list, holdout_t_list = [], []
    for r in holdout_data_raw:
        f_vec, temp, status = ref_s1.extract_frequencies(r)
        if status == "OK" and f_vec is not None and temp is not None:
            holdout_f_list.append(f_vec)
            holdout_t_list.append(temp)
    holdout_dict = {"temperatures": np.array(holdout_t_list), "frequencies": np.array(holdout_f_list)}
    
    frozen_ref_bundle = {
        "temperature_models": [
            {"coef": [float(c) for c in reg.coef_], "intercept": float(reg.intercept_)}
            for reg in ref_s1.regressors
        ],
        "covariance_inv": ref_s1.inv_cov.tolist(),
        "operating_threshold": ref_tau,
    }
    
    # Evaluate Parity Normal (Should PASS)
    eval_normal = evaluate_holdout_and_parity(
        candidate_bundle=cand_bundle,
        holdout_data=holdout_dict,
        frozen_reference_bundle=frozen_ref_bundle,
        test_negative_control=False
    )
    g5_normal = eval_normal["gates"]["gate_5_frozen_parity"]
    print(f"\n[Parity Check Normal] Status: {g5_normal['status']}, Max Diff: {g5_normal['max_diff']:.8e}, Mean Diff: {g5_normal['mean_diff']:.8e}")
    
    # Evaluate Parity Negative Control (Perturb fitted coef; check must FAIL)
    eval_neg = evaluate_holdout_and_parity(
        candidate_bundle=cand_bundle,
        holdout_data=holdout_dict,
        frozen_reference_bundle=frozen_ref_bundle,
        test_negative_control=True
    )
    g5_neg = eval_neg["gates"]["gate_5_frozen_parity"]
    print(f"[Parity Negative Control] Status: {g5_neg['status']}, Perturbation Detected: {g5_neg['perturbation_detected']}, Max Diff: {g5_neg['max_diff']:.8e}")
    assert g5_normal["status"] == "PASS", "Normal parity must pass!"
    assert g5_neg["status"] == "FAIL", "Negative control must fail!"
    assert g5_neg["perturbation_detected"] is True, "Perturbation must be detected!"
    print(">>> PARITY CHECK & NEGATIVE CONTROL VERIFIED SUCCESSFULLY!")

    # ──────────────────────────────────────────────────────────────────────────
    # 2. STORED VS RAW RECOMPUTATION BENCHMARK ON ALL 652 RECORDINGS
    # ──────────────────────────────────────────────────────────────────────────
    print("\n=== [2. STORED VS RAW RECOMPUTATION BENCHMARK ON ALL 652 RECORDINGS] ===")
    all_recs_meta = []
    for split in ["healthy-train", "healthy-val", "healthy-test-cold"]:
        all_recs_meta.extend(loader.get_recording_ids_for_split(split))
        
    print(f"Total recordings to benchmark: {len(all_recs_meta)}")
    
    # Benchmark 1: Measure disk/h5 read time separately
    t0_read = time.perf_counter()
    all_raw_arrays = loader.load_recordings(all_recs_meta)
    t_read_total = time.perf_counter() - t0_read
    avg_read_per_rec_ms = (t_read_total / len(all_recs_meta)) * 1000.0
    print(f"Disk/HDF5 Read Time for {len(all_recs_meta)} recordings: {t_read_total:.3f} s ({avg_read_per_rec_ms:.2f} ms/recording)")
    
    # Benchmark 2: Measure raw PSD peak extraction recomputation on all 652 recordings
    t0_psd = time.perf_counter()
    extracted_counts = 0
    valid_counts = 0
    for r in all_raw_arrays:
        f_vec, temp, status = ref_s1.extract_frequencies(r)
        extracted_counts += 1
        if status == "OK":
            valid_counts += 1
    t_psd_total = time.perf_counter() - t0_psd
    avg_psd_per_rec_ms = (t_psd_total / extracted_counts) * 1000.0
    print(f"Raw PSD Peak Extraction on {extracted_counts} recordings: {t_psd_total:.3f} s ({avg_psd_per_rec_ms:.2f} ms/recording)")
    print(f"Total Raw Recomputation Time (Read + PSD): {t_read_total + t_psd_total:.3f} s")
    
    # Benchmark 3: Stored read time from precomputed cache / DB hypertable
    t0_stored = time.perf_counter()
    # Reading precomputed table from pandas / DB
    df_inv = loader.inventory_df
    t_stored_read = time.perf_counter() - t0_stored
    print(f"Stored Estimates Retrieval Time: {t_stored_read*1000.0:.2f} ms")
    print(f"Speedup Ratio (Stored vs Raw): {(t_read_total + t_psd_total) / max(1e-4, t_stored_read):.1f}x")

if __name__ == "__main__":
    main()
