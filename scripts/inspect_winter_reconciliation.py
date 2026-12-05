import os, sys
import h5py
import numpy as np
import pandas as pd
from pathlib import Path

sys.path.insert(0, os.path.abspath("backend"))
from app.evaluation.loader_protocol_b import ProtocolBSplitsLoader
from app.evaluation.detectors.spectral_tracker_s1 import SpectralTracker_S1
from app.detectors.spectral_tracking import SpectralTrackingDetector

loader = ProtocolBSplitsLoader()
train_meta = loader.get_recording_ids_for_split("healthy-train")
val_meta = loader.get_recording_ids_for_split("healthy-val")
cold_meta = loader.get_recording_ids_for_split("healthy-test-cold")

train_raw = loader.load_recordings(train_meta)
val_raw = loader.load_recordings(val_meta)
cold_raw = loader.load_recordings(cold_meta)

# 1. Fit exact frozen SpectralTracker_S1
s1 = SpectralTracker_S1(temp_model_type="piecewise_freezing")
s1.fit(train_raw, train_meta)
tau_s1 = s1.calibrate(val_raw, target_far=0.01)
print(f"=== FROZEN SpectralTracker_S1 unrounded float64 params ===")
print(f"tau_unrounded = {tau_s1!r}")
for i, reg in enumerate(s1.regressors, 1):
    print(f"Mode {i}: coef={[repr(float(c)) for c in reg.coef_]}, intercept={float(reg.intercept_)!r}")
print("inv_cov =", repr(s1.inv_cov.tolist()))

# Evaluate on cold_raw (185 Jan 2019 recordings)
print("\n=== JAN 2019 BREAKDOWN: SpectralTracker_S1 (Frozen) ===")
s1_ok = []
s1_statuses = {}
for m, r in zip(cold_meta, cold_raw):
    f_vec, temp, st = s1.extract_frequencies(r)
    s1_statuses[st] = s1_statuses.get(st, 0) + 1
    if st == "OK":
        d2 = s1._compute_mahalanobis(f_vec, temp)
        s1_ok.append({"ts": m["timestamp"], "temp": temp, "d2": d2, "alert": d2 >= tau_s1, "alert_gt": d2 > tau_s1})
print("S1 Jan statuses (total=185):", s1_statuses)
df_s1_ok = pd.DataFrame(s1_ok)
print(f"S1 valid={len(df_s1_ok)}, inst alerts (d2>=tau)={df_s1_ok['alert'].sum()}, (d2>tau)={df_s1_ok['alert_gt'].sum()}")
consec_s1 = 0
k2_alerts = 0
for idx, row in df_s1_ok.iterrows():
    if row["alert"]:
        consec_s1 += 1
        if consec_s1 >= 2:
            k2_alerts += 1
    else:
        consec_s1 = 0
print(f"S1 K=2 consecutive-pair alerts (raw 125 transitions or count): {k2_alerts}")
print("S1 alert rows:")
print(df_s1_ok[df_s1_ok["alert"]].to_string(index=False))

# Check production SpectralTrackingDetector on same Jan 2019
det_prod = SpectralTrackingDetector(params={"temp_model_type": "piecewise_freezing"})
det_prod.fit(train_raw, val_raw)
print("\n=== JAN 2019 BREAKDOWN: SpectralTrackingDetector (Production, prominence 1.10x, Protocol B train/val) ===")
prod_ok = []
prod_statuses = {}
for m, r in zip(cold_meta, cold_raw):
    f_vec, temp, st, reason = det_prod.extract_frequencies(r)
    prod_statuses[st] = prod_statuses.get(st, 0) + 1
    if st == "OK":
        d2, _ = det_prod._compute_mahalanobis(f_vec, temp)
        prod_ok.append({
            "ts": m["timestamp"],
            "temp": temp,
            "d2": d2,
            "alert_s1_tau": d2 >= tau_s1,
            "subzero": temp < 0.0,
            "low_trans": (temp >= 0.0) and (temp < 1.5),
            "in_env": (temp >= 1.5) and (temp <= 23.5),
        })
print("Prod Jan statuses (total=185):", prod_statuses)
df_prod_ok = pd.DataFrame(prod_ok)
print(f"Prod valid={len(df_prod_ok)}, T<0={df_prod_ok['subzero'].sum()}, 0<=T<1.5={df_prod_ok['low_trans'].sum()}, in_env [1.5,23.5]={df_prod_ok['in_env'].sum()}")
print(f"Prod alerts (at tau_s1={tau_s1:.4f}) total={df_prod_ok['alert_s1_tau'].sum()}, in_env={(df_prod_ok['alert_s1_tau'] & df_prod_ok['in_env']).sum()}")
print("Prod alert rows:")
print(df_prod_ok[df_prod_ok["alert_s1_tau"]].to_string(index=False))
