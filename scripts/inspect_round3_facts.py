import hashlib
import os
import datetime
import h5py
import numpy as np
import pandas as pd
from pathlib import Path

print("=== 1. INVENTORY & H5 SUBZERO RECONCILIATION ===")
inv = pd.read_csv("results/data/inventory_50hz.csv")
inv["ts"] = pd.to_datetime(inv["timestamp"])
print("Inventory columns:", list(inv.columns))

splits = {
    "healthy-train (Oct10-Dec10)": (inv["ts"] >= "2018-10-10") & (inv["ts"] <= "2018-12-10 23:59:59"),
    "healthy-val (Dec11-Dec31)": (inv["ts"] >= "2018-12-11") & (inv["ts"] <= "2018-12-31 23:59:59"),
    "healthy-test-cold (Jan1-Jan31)": (inv["ts"] >= "2019-01-01") & (inv["ts"] <= "2019-01-31 23:59:59"),
    "Oct-Jan Combined (652 recs)": (inv["ts"] >= "2018-10-10") & (inv["ts"] <= "2019-01-31 23:59:59"),
    "Feb-May14 Healthy (588 recs)": (inv["ts"] >= "2019-02-01") & (inv["ts"] <= "2019-05-14 23:59:59"),
    "changed-val (Sep27-Oct31)": (inv["ts"] >= "2019-09-27") & (inv["ts"] <= "2019-10-31 23:59:59"),
}

for name, mask in splits.items():
    sub = inv[mask]
    # Note check column names
    t_col = "temp_mean_c" if "temp_mean_c" in sub.columns else ("mean_temp_c" if "mean_temp_c" in sub.columns else None)
    if t_col:
        sz = (sub[t_col] <= 0.0).sum()
        print(f"{name:32s}: N={len(sub):4d}, sz_recs={sz:3d} ({sz*5/60:.2f}h), minT={sub[t_col].min():.2f}, maxT={sub[t_col].max():.2f}")

# Also compute directly from H5 files for Oct 2018 - Jan 2019 (exact sample/recording temps)
h5_files = [
    Path("data/kw51/cache_50hz/ambient_201810_50hz.h5"),
    Path("data/kw51/cache_50hz/ambient_201811_50hz.h5"),
    Path("data/kw51/cache_50hz/ambient_201812_50hz.h5"),
    Path("data/kw51/cache_50hz/ambient_201901_50hz.h5"),
]

import sys
sys.path.insert(0, os.path.abspath("backend"))
from app.evaluation.detectors.spectral_tracker_s1 import SpectralTracker_S1
s1_ref = SpectralTracker_S1()

rows_all = []
for p in h5_files:
    with h5py.File(p, "r") as f:
        for rk in sorted(f["recordings"].keys()):
            ds = f["recordings"][rk]
            arr = ds[:]
            attrs = dict(ds.attrs)
            ts = attrs.get("timestamp")
            if isinstance(ts, bytes):
                ts = ts.decode("utf-8")
            mean_t = float(np.nanmean(arr[:, 4]))
            f_vec, t_s1, st = s1_ref.extract_frequencies(arr)
            rows_all.append({
                "file": p.name,
                "rk": rk,
                "ts": pd.to_datetime(ts),
                "mean_t": mean_t,
                "status": st,
                "valid": st == "OK",
            })

df_h5 = pd.DataFrame(rows_all).sort_values("ts").reset_index(drop=True)
print(f"\nH5 Oct-Jan total rows: {len(df_h5)}")
print(f"Total subzero (<=0C) across all 652: {(df_h5['mean_t'] <= 0.0).sum()} recs ({(df_h5['mean_t'] <= 0.0).sum()*5/60:.2f} h)")
print(f"Total valid S1 across all 652: {df_h5['valid'].sum()} recs, of which subzero (<=0C): {((df_h5['mean_t'] <= 0.0) & df_h5['valid']).sum()} recs ({((df_h5['mean_t'] <= 0.0) & df_h5['valid']).sum()*5/60:.2f} h)")

# Protocol B splits on H5:
pb_train = df_h5[(df_h5["ts"] >= "2018-10-10") & (df_h5["ts"] <= "2018-12-10 23:59:59")]
pb_val = df_h5[(df_h5["ts"] >= "2018-12-11") & (df_h5["ts"] <= "2018-12-31 23:59:59")]
pb_cold = df_h5[(df_h5["ts"] >= "2019-01-01") & (df_h5["ts"] <= "2019-01-31 23:59:59")]

# 70/15/15 on all 652 vs 70/15/15 on 401 valid
valid_df = df_h5[df_h5["valid"]].reset_index(drop=True)
print(f"\n70/15/15 on ALL 652 recordings: Train={int(round(652*0.7))} (subzero={int((df_h5.iloc[:456]['mean_t']<=0).sum())} total / {int((df_h5.iloc[:456]['valid'] & (df_h5.iloc[:456]['mean_t']<=0)).sum())} valid)")
print(f"  Train range (all 652[:456]): {df_h5.iloc[0]['ts']} -> {df_h5.iloc[455]['ts']}")
print(f"  Val range   (all 652[456:554]): {df_h5.iloc[456]['ts']} -> {df_h5.iloc[553]['ts']} (N=98)")
print(f"  Hold range  (all 652[554:]): {df_h5.iloc[554]['ts']} -> {df_h5.iloc[-1]['ts']} (N={len(df_h5)-554})")

print(f"\n70/15/15 on VALID 401 recordings: Train=281 (subzero={(valid_df.iloc[:281]['mean_t']<=0).sum()} -> {(valid_df.iloc[:281]['mean_t']<=0).sum()*5/60:.2f}h, range {valid_df.iloc[0]['ts']} -> {valid_df.iloc[280]['ts']})")
print(f"  Val 401[281:341] (N=60): {valid_df.iloc[281]['ts']} -> {valid_df.iloc[340]['ts']}, subzero={(valid_df.iloc[281:341]['mean_t']<=0).sum()}")
print(f"  Hold 401[341:]   (N={len(valid_df)-341}): {valid_df.iloc[341]['ts']} -> {valid_df.iloc[-1]['ts']}, subzero={(valid_df.iloc[341:]['mean_t']<=0).sum()}")

for name, sub in [("PB healthy-train (Oct10-Dec10)", pb_train), ("PB healthy-val (Dec11-Dec31)", pb_val), ("PB healthy-test-cold (Jan)", pb_cold)]:
    sz_all = (sub["mean_t"] <= 0.0).sum()
    sz_val = ((sub["mean_t"] <= 0.0) & sub["valid"]).sum()
    print(f"{name:32s}: total={len(sub)}, valid={sub['valid'].sum()}, sz_all={sz_all} ({sz_all*5/60:.2f}h), sz_valid={sz_val} ({sz_val*5/60:.2f}h), minT_all={sub['mean_t'].min():.2f}, minT_valid={sub[sub['valid']]['mean_t'].min():.2f}")

# Check SHA256 hashes of frozen reference files
for fpath in ["backend/app/evaluation/detectors/spectral_tracker_s1.py", "results/eval_v2/FROZEN_S1.md"]:
    h = hashlib.sha256(Path(fpath).read_bytes()).hexdigest()
    print(f"\nSHA256({fpath}) = {h}")
