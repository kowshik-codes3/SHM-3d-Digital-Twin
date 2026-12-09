# Stage 6 Round 4 Pre-Registered Criteria & Methodology

**Status**: Pre-Registered & Committed Prior to Any Stage 6 Round 4 Execution  
**Supersedes**: All prior Stage 6 Round 1–3 (`results/calibration/STAGE_6_*`, `results/calibration/round3_*`, `results/eval_v2/*`) metrics computed with positional `[ay, az, ay, az]` channel assumptions or stale artifact precedence.

---

## 0. Development-Exposure & Audit Labeling Policy

1. **`DEVELOPMENT-EXPOSED` Mandatory Tag**: Every metric, plot cell, table row, or alert summary evaluated on **KW51 October 2019 onward** (`2019-10-01` through `2020-01-15`, including `changed-val` `2019-09-27..2019-10-31` and `changed-test` `2019-11-01..2020-01-15`) MUST carry the explicit tag `DEVELOPMENT-EXPOSED` because those months were previously inspected during Round 1–3 / Stage 7 Round 1–4 iterations.
2. **Rolling-Share Advisory Rule (`W=20, threshold=0.65`)**: Pre-registered as **`DEVELOPMENT-EXPOSED`** (parameterized after inspecting KW51 healthy & changed months in Stage 7 Round 4). Its **unexposed independent out-of-distribution structural benchmark** is the **Z24 Bridge Benchmark** (`data/z24/features/`), evaluated once after freezing parameters — **no modifications to `(W=20, threshold=0.65)` or warning ratio (`0.1`) are permitted after viewing Z24 results**.

---

## 1. Axis Map, Parity & Artifact Governance

### 1.1 HDF5-Derived Channel & Axis Mapping
- **Hard Rule**: Channel axis assignments (`az`, `ay`, `temp`) MUST be derived dynamically from HDF5 dataset/group metadata `f.attrs["channels"]` (e.g., matching suffix `Az` $\rightarrow$ `az`, `Ay` $\rightarrow$ `ay`, prefix `t` $\rightarrow$ `temp`) or explicit `StructureConfig.sensors` declarations. Positional hardcoding `[ay, az, ay, az]` is **forbidden**.
- Verified KW51 50 Hz archive schema (`data/kw51/cache_50hz/ambient_*_50hz.h5`):
  - Index `0`: `aBD11Az` (`az`)
  - Index `1`: `aBD17Ay` (`ay`)
  - Index `2`: `aBD17Az` (`az`)
  - Index `3`: `aBD23Az` (`az`)
  - Index `4`: `tVL` (`temp`)
- **Fail-Loud Guard + Negative Control**: Any mismatch between HDF5 channel names (`channels` attribute) and `StructureConfig.sensors[i].id` / `.axis` raises `ValueError` loudly. A negative-control test MUST fail when an axis or channel name is swapped (e.g. assigning `axis: ay` to `aBD11Az`).

### 1.2 Live Runtime Governance (`ACTIVE` `DetectorVersion` vs YAML) & Provenance
- **Precedence Rule**: Whenever an `ACTIVE` `DetectorVersion` exists for `(structure_id, detector_id)` in the lifecycle database and its artifact directory exists on disk (`artifacts/<structure_id>/<detector_id>/<version>/manifest.json` + `model_weights.json`), **the `ACTIVE` artifact thresholds (`tau`, `ewma_tau`), regression coefficients (`regressors`), covariance matrix, and calibration temperature bounds (`temp_min`, `temp_max`) strictly govern live detector runtime**. Values in `configs/<structure>.yaml` serve only as bootstrap fallback (`YAML_DEFAULT`) when no `ACTIVE` artifact is registered.
- **Provenance Contract**:
  - Every `DetectorOutput.provenance` MUST include `artifact_hash` (`model_hash` / SHA-256 of loaded artifact parameters, or `"yaml_default"` hash fallback if `YAML_DEFAULT`), `params_hash`, and `threshold_source` (`"ACTIVE_ARTIFACT"` or `"YAML_DEFAULT"`).
  - Every `AlertCandidateEvent` and persisted `Alert` (plus webhook/email delivery payloads) MUST preserve `detector_version_id`, `artifact_hash`, and `threshold_source` inside `coverage_flags` / `nodes_json` / notification payload metadata.
- **Negative Control**: A test with YAML `operating_threshold_tau=99.9` and an `ACTIVE` artifact having `tau=18.5` MUST run with `effective_tau=18.5` and `threshold_source="ACTIVE_ARTIFACT"`, and fail if YAML precedence overrides `ACTIVE`.

### 1.3 Stage 6 Parity Check (Corrected `[az, ay, az, az]`)
- Offline evaluation script (`SpectralTracker_S1`) and production `SpectralTrackingDetector` MUST agree within:
  - Per-mode median absolute frequency diff `< 0.01 Hz`
  - Pairwise score Pearson correlation $r \ge 0.9999$
  - Exact identical `WARNING`/`CRITICAL`/`LOW_CONFIDENCE` state classification agreement $= 100.0\%$ (unless explicitly documented).
- **Negative Control**: Perturbing a regression intercept or axis order MUST cause parity assertions to fail loudly.

---

## 2. Sensitivity Re-Baseline & Uncertainty Quantification

### 2.1 Evaluated Splits & Shipped Runtime Configuration
- Evaluated across ALL KW51 recordings in `data/kw51/cache_50hz/`:
  1. `healthy-train` (`2018-10-01..2018-12-31`) — calibration / CV window (reported for calibration diagnostics only, not hold-out performance)
  2. `healthy-test-cold` (`2019-01-01..2019-02-14`)
  3. `healthy-test-warming` (`2019-02-15..2019-03-31`)
  4. `healthy-test-warm` (`2019-04-01..2019-05-15`)
  5. `changed-val` (`2019-09-27..2019-10-31`) — `DEVELOPMENT-EXPOSED`
  6. `changed-test` (`2019-11-01..2020-01-15`) — `DEVELOPMENT-EXPOSED`
- Runtime configuration (`configs/kw51.yaml` shipped behavior):
  - `reset_on_recording_boundary: true`
  - `clear_persistence_on_recording_boundary: false`
  - `carry_spectral_state_across_recordings: true`
  - `detector_state_max_gap_hours: 24.0`
  - `persistence_k: 2`, `operating_threshold_tau: 28.91` (plus explicit comparison row showing `ACTIVE` artifact if different), `slow_drift_ewma_span: 20`.
  - Rolling-share advisory rule (**Amendment prior to Round 4 run, aligned to Stage 7 R4 exact formula**): over sliding window $W=20$ consecutive `valid` (`NORMAL`/`WARNING`/`CRITICAL`) recordings, flag advisory when $\text{fraction}(\text{drift\_advisory} == \text{True}) \ge 0.65$ (i.e., `sum >= ceil(20 * 0.65) = 13`), marked `DEVELOPMENT-EXPOSED`. On static feature benchmarks (Z24) lacking time-ordered streaming `StructureRuntime`, `EWMA` & rolling share are evaluated across the ordered sample sequence using `ewma_tau` calibrated on `healthy-val`.

### 2.2 Dual Reporting & Block Bootstrap CIs
- Every table cell reports: `flagged / denominator` (`rate%`), 95% confidence interval via **calendar recording-day block bootstrap (`B = 1000` resamples with replacement over unique `YYYY-MM-DD` dates in that stratum, seed `20260401`)**, and number of days `n_days`.
- Reported BOTH:
  - **Conditional**: `flagged / valid`
  - **Unconditional**: `flagged / total_recordings`
- Stratified by: split, calendar month (`YYYY-MM`), and `2 °C` temperature bins (`[-4, -2), [-2, 0), [0, 2), [2, 4), ..., [22, 24)`).
- **Time to First Flag (TTF)**: Calendar days elapsed from change boundary (`2019-10-01T00:00:00Z` / retrofit completion) to first flag for Alarm (`WARNING`/`CRITICAL`), `EWMA_DRIFT`, and `ROLLING_SHARE`. Reported with observed TTF AND block-bootstrap distribution (`median`, `p5`, `p95`) over daily blocks.
- **Unified Funnel Table**: Exclusive stage cascade sum-preserving over `total_recordings`:
  `total` $\rightarrow$ `out_of_envelope` $\rightarrow$ `quality_gated` (quality failure before/independent of transient) $\rightarrow$ `TRANSIENT_LOAD` $\rightarrow$ `missing_peaks` $\rightarrow$ `valid` (`NORMAL + WARNING + CRITICAL`).

---

## 3. Placebo, Seasonal & Confound Controls

1. **Same-Season Matched Comparison**: `Jan 2019` (healthy, `2019-01-01..2019-01-31`) vs `Jan 2020` (changed, `2020-01-01..2020-01-15`, `DEVELOPMENT-EXPOSED`), matched within common `2 °C` bins via inverse-bin-size / common-support weighting; report per-bin deltas, pooled temperature-matched difference (percentage points), and 95% day-block-bootstrap CI (`B=1000`).
2. **Healthy-vs-Healthy Seasonal Contrast & Permutation Null**:
   - Temperature-matched healthy contrast (`Jan 2019` vs `Feb–Apr 2019`).
   - **Day-Block Permutation Test (`1,000` permutations, seed `20260402`)**: Under pooled matched healthy days (and separately matched seasonal days), randomly permute daily block labels into pseudo-changed groups of equal day count; report empirical permutation p-value and percentile rank of observed `changed-val`/`changed-test` EWMA and rolling-share flag rates in the null distribution.
3. **Thermometer-Only Control (`B0`)**: Fit temperature-only classifier (logistic / kernel / spline propensity score predicting split/changed from temperature `tVL` alone on training/healthy reference, avoiding label leakage via out-of-fold / seasonal baseline) evaluated on the **identical `2 °C`-matched evaluation subsets**; compare `ROC-AUC` (with `B=1000` day-block bootstrap 95% CI) of `B0(tVL)`, `EWMA score`, `instantaneous score`, and `rolling share`, reporting $\Delta\text{AUC} = \text{AUC}_{\text{detector}} - \text{AUC}_{B0}$.
4. **October 2019 Setup Forensics**:
   - Audit file sizes (`.zip` raw archive ratio vs 50 Hz HDF5 cache size), `channels` attribute, sample vector lengths (`15000` vs `15001`), sampling rate `fs`, DC offset (`mean` per channel), high-frequency noise floor (`> 10 Hz` RMS), broadband RMS, and presence of temporary auxiliary channels in raw `.mat` if cached/documented.
   - If multiple acquisition sub-configurations exist in raw/cached healthy vs changed recordings (e.g. `15000`-sample vs `15001`-sample, or DC-removed vs raw), evaluate the detector on both subsets directly and compare residual distributions and flag rates.
5. **Verdict Rule**: Classify overall evidence plainly into one of: **`STRUCTURAL_CHANGE_SUPPORTED`**, **`SEASONAL_OR_SETUP_ARTIFACT`**, or **`INCONCLUSIVE`**, conditioned strictly on: (i) whether `Jan 2019 vs Jan 2020` `2 °C`-matched effect > healthy-vs-healthy & `B0` temperature baseline with permutation `p < 0.01`, AND (ii) whether Oct 2019 setup differences fail to explain the spectral shift.

---

## 4. Synthetic vs Real Shift Sweep

- Apply multiplicative Fourier-domain frequency shifts $\delta \in \{0.25, 0.50, 0.75, 1.0, 1.5, 2.0, 3.0\}\%$ equally/proportionally to the 4 tracked modes of healthy hold-out recordings (`healthy-test-cold/warming/warm`) under the **shipped detector (`[az, ay, az, az]`, shipped `tau=28.91` and `ACTIVE` baseline)** and measure:
  - Instantaneous `WARNING` / confirmed Alarm recall
  - `EWMA` advisory recall
  - `Rolling-share (W=20, 0.65)` advisory recall
- Compare observed synthetic detection at $\delta \approx 0.6\% \text{ to } 1.2\%$ directly against real KW51 measured modal shifts ($\Delta f / f$ for Modes 1–4 across Oct 2019–Jan 2020 in `changed-val`/`changed-test`, reconciled with Item 3).

---

## 5. False-Alarm Burden, Z24 Independent Check & Threshold Uncertainty

1. **Healthy Alert Burden**: Replay `healthy-test-cold`, `healthy-test-warming`, and `healthy-test-warm` through production `AlertService` + outbox channel policy (`docs/ALERT_POLICY.md`): report `alerts / calendar_week` and `notification_jobs / calendar_week` broken down by channel (`in_app`, `email`, `slack`, `webhook`) and severity/class (`WARNING`, `CRITICAL`, `ADVISORY`, `MAINTENANCE`).
2. **Rolling-Share Maximum on Healthy & Frozen Z24 Check**:
   - Report maximum rolling share ($W=20$) observed across ALL healthy KW51 recordings (`healthy-train` + `healthy-test-*`), explicitly marked **`DEVELOPMENT-EXPOSED`**.
   - **Frozen Rule on Z24 (`data/z24/features/`)**: Apply `EWMA` drift advisory and `(W=20, threshold=0.65)` rolling share + alarm detector on Z24 healthy baseline (`labels==0`) vs damage scenarios (`labels!=0`), with Mahalanobis / spectral distance calibrated strictly on Z24 healthy training set — **zero tuning after seeing Z24 test metrics**.
3. **Time-Blocked Cross-Validation & Uncertainty on `Oct–Dec 2018` (`healthy-train`)**:
   - Use $K=5$ contiguous chronological day blocks across `2018-10-01..2018-12-31` to compute out-of-fold empirical calibration quantiles (`tau`, `ewma_tau`) + fold mean/SD/range + day-block-bootstrap 95% CIs (`B=1000`).
   - **Small-Sample Rule**: Never label an empirical 99th quantile / `max` from $n < 300$ samples as an unconditional `"99th percentile"` without explicitly stating its finite-sample coverage $1 - 0.99^n$ and tolerance-interval upper bound.
4. **Overlapping Sub-Window Stability**: Refit temperature model & `tau`/`ewma_tau` independently on `Oct–Nov 2018`, `Nov–Dec 2018`, and `Oct–Dec 2018`, reporting drift in intercept, cold/warm slopes, hinge temperature, `tau`, and `ewma_tau`.

---

## 6. Review Screen, Claims Ledger V3 & Gate 7 Enforcement

1. **Review Screen (`LifecycleView.jsx` Tab 3 & `/api/v1/lifecycle/review`)**: Must display explicitly:
   - Shipped Alarm-path recall (`2–3%` on KW51 retrofit data) + exact counts
   - Advisory recall (**conditional** and **unconditional**)
   - Time to first flag in days (bootstrap median / CI)
   - Informative availability (`valid / total %`)
   - Prominent non-alarm notice: `"Advisory is a multi-day trend indicator, not a structural alarm"`
   - `artifact_hash` / `threshold_source` provenance + `DEVELOPMENT-EXPOSED` banner where KW51 Oct-2019+ data is shown.
2. **`docs/CLAIMS_LEDGER_V3.md`**: Audit every Round 1–3 claim against Stage 6 Round 4 evidence (`results/eval_v3/`), tagging each `SUPPORTED`, `PARTIALLY_SUPPORTED`, or `NOT_SUPPORTED / SUPERSEDED`.
3. **Explicit `Gate 7A` & `Gate 7B` Enforcement (`evaluator.py` + `promotion.py`)**:
   - `gate_7a_empirical_mds`: enforced in `evaluator.py` (`mds_inst_pct <= 3.0`, `mds_ewma_pct <= 0.77`, failing when thresholds exceeded or missing when required) and checked strictly in `promotion.py`.
   - `gate_7b_changed_state_sensitivity`: enforced in `evaluator.py` (`changed_val_auc >= 0.85`, `changed_val_ewma_recall >= 0.80`) and checked strictly in `promotion.py`.
   - **Negative Controls**: Purpose-built tests verify both `Gate 7A` and `Gate 7B` FAIL loudly when injected violations occur, and that disabling either guard causes the negative-control check to fail.
4. **Sub-Zero Hours Definition & Housekeeping**:
   - Report one canonical sub-zero hours table across all splits & months with exact denominator (`recording_duration_s / 3600`, out-of-envelope hours `< 1.5 °C`, below-0 hours `< 0.0 °C`, missing-temperature hours).
   - Branch coverage reported for `promotion.py`, `evaluator.py`, `state_machine.py`, `monitor.py`, and `queue.py`.
   - AST mutation testing on `backend/app/lifecycle/promotion.py` and `backend/app/calibration/evaluator.py`.
   - Any edited Stage 4 test (if touched at all) requires an explicit `git diff` labeled as an **Amendment**.
