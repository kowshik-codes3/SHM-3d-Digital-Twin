"""Train and evaluate Waveform AE on realistic data size with corrected promotion gate."""

import os
import sys
import time
import platform
import psutil
import numpy as np
import torch
from pathlib import Path

sys.path.insert(0, os.path.abspath("backend"))

from app.evaluation.loader_protocol_b import ProtocolBSplitsLoader
from app.calibration.pipeline_ae import LightweightWaveformAE, calibrate_waveform_ae

def main():
    print("=== [WAVEFORM AE: REALISTIC DATA SIZE CALIBRATION & EVALUATION] ===")
    hw_info = {
        "platform": platform.platform(),
        "processor": platform.processor(),
        "physical_cores": psutil.cpu_count(logical=False),
        "logical_cores": psutil.cpu_count(logical=True),
        "total_ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
    }
    print(f"Hardware: {hw_info['processor']}, {hw_info['physical_cores']}C/{hw_info['logical_cores']}T, {hw_info['total_ram_gb']} GB RAM")
    
    loader = ProtocolBSplitsLoader()
    train_records = loader.get_recording_ids_for_split("healthy-train")
    val_records = loader.get_recording_ids_for_split("healthy-val")
    holdout_records = loader.get_recording_ids_for_split("healthy-test-cold")
    
    print(f"Loading recordings: Train={len(train_records)}, Val={len(val_records)}, Holdout={len(holdout_records)}")
    
    # Extract 1-second windows (50 samples x 4 channels) from recordings
    # Sample 15 non-overlapping 1-second windows per recording to create realistic datasets
    def extract_windows(records, max_per_rec=15):
        arrays = loader.load_recordings(records)
        windows = []
        for arr in arrays:
            # arr shape: (N_samples, 5), channels 0..3 are vibration
            vib = arr[:, :4]
            total_sec = len(vib) // 50
            n_win = min(max_per_rec, total_sec)
            for i in range(n_win):
                w = vib[i * 50 : (i + 1) * 50]
                if w.shape[0] == 50 and not np.isnan(w).any():
                    # Format as (channels, seq_len) -> (4, 50)
                    windows.append(w.T)
        return np.array(windows, dtype=np.float32)

    t0_extract = time.perf_counter()
    train_wf = extract_windows(train_records, max_per_rec=15)   # ~5,145 windows
    val_wf = extract_windows(val_records, max_per_rec=15)       # ~1,860 windows
    hold_wf = extract_windows(holdout_records, max_per_rec=15)  # ~2,775 windows
    print(f"Extracted windows in {time.perf_counter() - t0_extract:.2f} s:")
    print(f"  Train windows:   {train_wf.shape}")
    print(f"  Val windows:     {val_wf.shape}")
    print(f"  Hold-out windows: {hold_wf.shape}")
    
    # Train and calibrate AE
    t0_train = time.perf_counter()
    ae_bundle = calibrate_waveform_ae(
        train_waveforms=train_wf,
        val_waveforms=val_wf,
        target_far=0.01,
        max_epochs=10,
        batch_size=64,
        device_str="cpu",
    )
    t_total_cal = time.perf_counter() - t0_train
    
    mean_val = ae_bundle["standardization"]["mean"]
    std_val = ae_bundle["standardization"]["std"]
    tau_ae = ae_bundle["operating_threshold"]
    
    # Evaluate on hold-out block
    model = LightweightWaveformAE(in_channels=4, seq_len=50)
    model.load_state_dict(ae_bundle["model_state_dict"])
    model.eval()
    
    X_hold_ae = torch.tensor((hold_wf - mean_val) / std_val, dtype=torch.float32)
    with torch.no_grad():
        hold_recon = model(X_hold_ae)
        hold_errors = torch.mean((hold_recon - X_hold_ae) ** 2, dim=(1, 2)).numpy()
        
    holdout_ae_far = float(np.mean(hold_errors > tau_ae))
    rule_of_three_bound = 3.0 / len(hold_wf)
    
    # Corrected Gate Logic:
    # Any FAR > 1.50% strictly FAILS regardless of sample size!
    if holdout_ae_far > 0.015:
        ae_verdict = "FAIL"
    elif len(hold_wf) < 200:
        ae_verdict = "PASS_WITH_LIMITS"
    else:
        ae_verdict = "PASS"
        
    print("\n--- Waveform AE Measured Results ---")
    print(f"Architecture: 1D Convolutional Autoencoder (LightweightWaveformAE)")
    print(f"  Encoder: Conv1d(4->16, k=5, s=2, p=2) -> GELU -> Conv1d(16->8, k=3, s=2, p=1) -> GELU")
    print(f"  Decoder: ConvTranspose1d(8->16, k=4, s=2, p=1) -> GELU -> ConvTranspose1d(16->4, k=4, s=2, p=1)")
    print(f"Training Time: {ae_bundle['benchmark']['training_time_sec']:.3f} s (10 epochs, batch 64)")
    print(f"Validation Target FAR: {ae_bundle['target_far'] * 100:.2f}% | Measured Val FAR: {ae_bundle['val_far'] * 100:.2f}%")
    print(f"Calibrated Threshold Tau: {tau_ae:.5f}")
    print(f"Inference Latency: p50={ae_bundle['benchmark']['latency_p50_ms']:.3f} ms, p95={ae_bundle['benchmark']['latency_p95_ms']:.3f} ms")
    print(f"Hold-out Windows Evaluated: {len(hold_wf)}")
    print(f"Hold-out FAR: {holdout_ae_far * 100:.2f}% (Rule of Three 95% bound: {rule_of_three_bound * 100:.2f}%)")
    print(f"Gate Verdict: {ae_verdict}")
    print(f"Safety Gate Explanation: FAR threshold is 1.50%. When FAR exceeds 1.50%, verdict is strictly FAIL.")

if __name__ == "__main__":
    main()
