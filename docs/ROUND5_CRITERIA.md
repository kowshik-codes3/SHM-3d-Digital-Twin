# Stage 6 Round 5 Pre-Registered Criteria & Methodology

**Status**: Pre-Registered & Committed Prior to Any Stage 6 Round 5 Calibration, Evaluation, or Test Execution  
**Supersedes**: All prior Stage 6 Round 1–4 (`results/calibration/*`, `results/eval_v2/*`, `results/eval_v3/*`, legacy `tau=28.91` YAML fallback runs, and `v_kw51_r4_az_ay_az_az` val-exposed bundle) metrics once the freshly frozen healthy-train-only `ACTIVE` version is generated and evaluated.

---

## 0. Mandatory Exposure & Dataset Labeling Policy

1. **`DEVELOPMENT-EXPOSED` Tag (KW51 Oct 2019+)**: Every table, plot, metric cell, and UI badge involving KW51 Oct 2019 onward (`changed-val` `2019-09-27..2019-10-31`, `changed-test` `2019-11-01..2020-01-15`) and the rolling-share rule `(W=20, threshold=0.65)` MUST be labeled **`DEVELOPMENT-EXPOSED`**.
2. **Z24 Benchmark Re-Labeling**: Z24 (`data/z24/features/`) MUST be labeled **`Previously evaluated second dataset`** (`PREVIOUSLY_EVALUATED_SECOND_DATASET`) across all docs, JSONs, API payloads, and UI components. Do **NOT** label Z24 `"UNEXPOSED_INDEPENDENT_CHECK"`. Make **zero claims about small-shift detection** on Z24 (`n_val = 9`, Rule-of-Three 95% upper bound `3/9 = 33.33%`).

---

## 1. Fresh Healthy-Train-Only Active Calibration (`[az, ay, az, az]`)

### 1.1 Zero Legacy Weights & Zero Old-Axis Thresholds
- Input data: strictly **`healthy-train`** (`2018-10-01..2018-12-31`, `343` recordings) loaded from `data/kw51/cache_50hz/` using HDF5-derived channel/axis alignment `['aBD11Az', 'aBD17Ay', 'aBD17Az', 'aBD23Az', 'tVL'] -> ['az', 'ay', 'az', 'az', 'temp']`.
- Filter pipeline: `StructureRuntime` `DataQualityLayer` (`temperature_ok`, `>= 2` usable accel channels, no fault/transient) + in-envelope temperature bounds `[1.5, 23.5] C` (`min_subzero_hours=24.0` not reached) + valid 4-mode spectral peak extraction (`n = 214` valid healthy-train recordings across `n_days` chronological days). **Zero** `healthy-val`, `healthy-test-*`, or `changed-*` recordings enter calibration or threshold selection.

### 1.2 Pre-Registered Pooled Time-Blocked Rule (Threshold Calibration)
- **Partitioning**: Group all valid in-envelope `healthy-train` recordings chronologically by calendar date (`YYYY-MM-DD`) and split into **$K = 5$ contiguous chronological day blocks** (via `numpy.array_split` on sorted unique calendar dates).
- **Out-of-Fold (OOF) Scoring**: For each fold $k \in \{1, \dots, 5\}$:
  - Fit Huber regressions (`epsilon=1.35`, `alpha=1e-4`, linear `[T]`, `[1.5, 23.5] C`) and regularized covariance inverse ($\Sigma_{\text{reg}} = \Sigma_{\text{res}} + 10^{-6} I$) strictly on the other $K-1$ chronological day blocks.
  - Compute instantaneous Mahalanobis scores $d^2_i$ strictly on the held-out block $k$ in true chronological recording order.
  - Compute EWMA slow-drift scores ($\text{span} = 20$, $\alpha = 2/21$, matching `SpectralTrackingDetector.slow_drift_ewma_span = 20`, reset at the start of fold $k$) sequentially across held-out block $k$.
- **Pooling & Quantile Rule**:
  - Pool all out-of-fold instantaneous scores $\{d^2_i\}_{i=1}^{N_{\text{oof}}}$ across all $K=5$ folds (`N_oof = 214 >= 200`):
    - `tau` = empirical **`99.0th` percentile** (`np.percentile(oof_scores, 99.0)`).
  - Pool all out-of-fold post-warmup EWMA scores (`ewma_obs_count >= ewma_min_observations = 10` matching runtime emission logic in `SpectralTrackingDetector.update()`) across folds (`N_oof_ewma` reported with exact count and `1 - 0.99^N` coverage):
    - `ewma_tau` = empirical **`99.0th` percentile** (`np.percentile(oof_ewma_post_warmup, 99.0)`). *(Note: if `N_oof_ewma < 200`, finite-sample coverage $1 - 0.99^N$ and Rule-of-Three $3/N$ are reported explicitly.)*
- **Final Frozen Artifact & Live Activation**:
  - Refit Huber temperature models and regularized covariance inverse on all valid `healthy-train` recordings (`n = 214`), freeze `operating_threshold = tau` and `ewma_tau = ewma_tau` from the pooled OOF rule above, package and SHA-256 hash into `artifacts/kw51/spectral_tracking/v_kw51_r5_htrain_az_ay_az_az/`.
  - Promote/set `v_kw51_r5_htrain_az_ay_az_az` as `ACTIVE` in PostgreSQL (`DetectorVersion` + `Structure.active_detector_versions`), verify runtime loads it (`threshold_source == "ACTIVE_ARTIFACT"`, matching exact `model_hash`, NOT `configs/kw51.yaml` `tau=28.91`), and rerun ALL KW51 analyses (funnel, WARNING/CRITICAL, EWMA, rolling share, Jan 19 vs Jan 20 matched, healthy placebo, 1,000-permutation null, `B0`, burden). Mark earlier `results/eval_v3/` tables and `v_kw51_r4_az_ay_az_az` `SUPERSEDED`.

---

## 2. Gate Screen Discipline, Negative Controls & Split Verdicts

1. **Sample-Size Tiering (`n >= 200` Rule)**:
   - Any gate evaluated on a sample count $n$ may receive unqualified **`PASS`** **ONLY when $n \ge 200$** ($3/n \le 1.50\%$).
   - When the metric passes threshold on $n < 200$, its status MUST read **`PASS_WITH_LIMITS`** with the exact Rule-of-Three 95% upper bound `3/n` displayed (e.g., `n=103 -> 3/103 = 2.91%`; `n=9 -> 3/9 = 33.33%`).
2. **Per-Gate Negative Control Requirement**:
   - Every gate on the Review screen (`Gate 1`, `Gate 2`, `Gate 3`, `Gate 4`, `Gate 5`, `Gate 6`, `Gate 7A`, `Gate 7B`, plus `Z24 Second-Dataset Sanity`) MUST show an executed negative control verifying the gate rejects/fails loudly when violated.
3. **Split Verdicts & Label Fixes**:
   - Display **Research Verdict** (`STRUCTURAL_CHANGE_SUPPORTED` [`DEVELOPMENT-EXPOSED`]) strictly separate from **Promotion Verdict** (`PASS` / `PASS_WITH_LIMITS` / `REJECT` / `REQUIRES_HUMAN_APPROVAL`).
   - Fix all UI/API label mismatches: separate Confirmed `CRITICAL` (`K=2`) from `WARNING+CRITICAL`; label `healthy-test-warming` distinctly from `healthy-test-warm`; match Gate 7B units cleanly (`[0, 1]` vs `%`); label active R5 artifact version instead of hardcoded `"R4 Active"`.

---

## 3. Gap-Free Synthetic Sweep, Detection Delay & Recomputed MDS (50% & 80%)

- Construct a chronological **gap-free** stream of clean `healthy-test-warming` recordings (`n >= 60` valid recordings assigned contiguous `4.0 h` timestamps `dt = 4h` so `detector_state_max_gap_hours = 24.0` never resets state spuriously).
- Apply Fourier resampling shifts $\delta \in \{0.25, 0.50, 0.75, 1.0, 1.5, 2.0, 3.0\}\%$ through the frozen `ACTIVE` R5 detector (`v_kw51_r5_htrain_az_ay_az_az`), reporting:
  - Steady-state recall for instantaneous (`K=1`), confirmed (`K=2`), `EWMA` (`obs >= 10`), and `Rolling Share` (`W=20, >=0.65`, post-W20);
  - **Detection delay vs shift**: recordings to first flag (`n_rec`) and elapsed calendar hours/days (`n_rec * 4h`);
  - **Recomputed `MDS_50` and `MDS_80`** (smallest $\delta$ reaching $\ge 50\%$ and $\ge 80\%$ steady-state recall) for Instantaneous, Confirmed `K=2`, EWMA, and Rolling Share.

---

## 4. Mode 4 Reconciliation & Temperature-Compensated Modal Shifts

- Reconcile Round 4 Mode 4 runtime shift (`+1.28%` to `+1.48%` across `changed-*` and `+1.26%` even in `healthy-test-warming`) against `data/kw51/trackedmodes.mat` (`-1.17%`) via primary spectral evidence (raw `[az, ay, az, az]` Welch PSD bin structure around `2.35–2.65 Hz` showing Mode 5 skirt encroachment at bin `102–103` `2.490–2.515 Hz`, contrasted against legacy `[ay, az, ay, az]` weights).
- Report temperature-compensated shifts (`Hz` and `%`, with `B=1000` day-block bootstrap 95% CIs) for all 4 modes on both:
  1. Active R5 runtime (`[az, ay, az, az]`, calibrated strictly on `healthy-train`);
  2. KU Leuven OMA `trackedmodes.mat` (Modes 1–4 temperature-compensated via `healthy-train` Huber linear model on `tVL`).

---

## 5. October 2019 Acquisition Forensics

- Verify directly against `data/kw51/readme.txt` (`546` bytes), Zenodo DOI `10.5281/zenodo.3745914` metadata, local `data/kw51/ambient_201906/`, and raw `ambient_201910/ambient_20191001_000000.mat` fetched directly from Zenodo, correcting any prior unverified narrative and explicitly stating **what could NOT be verified** across un-downloaded monthly archives.

---

## 6. Z24 Regularization (`epsilon`) Reconciliation & Honest Bounds

- Document both $\epsilon = 10^{-6}$ (`pipeline_s1.py` / `spectral_tracking.py` / `FROZEN_S1.md`) and $\epsilon = 10^{-4}$ (`recompute_f6_z24.py` / Round 4 / `FINAL_V2.md`) alongside Z24's rank-deficient sample geometry ($n_{\text{train}}=27, p=906 \implies \text{rank} \le 26$), showing exact $\tau$ scaling ($\sim 100\times$) vs identical rank/AUC ordering.
- Report Z24 healthy-validation FAR with explicit `n=9`, `3/9 = 33.33%` 95% upper bound (`PASS_WITH_LIMITS`), and zero small-shift claims.

---

## 7. Full Docker-Backed Pytest Suite, Branch Coverage & AST Mutation Testing

- Bring up Docker Compose `timescaledb` (`127.0.0.1:5433`) and `mailpit`, run **every test file** in `backend/tests/` with **0 deselections** (explicitly reporting pass/fail/skip counts), measure branch coverage (`--cov=app --cov-branch`), and run AST mutation testing for `backend/app/lifecycle/promotion.py` and `backend/app/calibration/evaluator.py` against the **full relevant DB + unit test suites**, killing or justifying every survivor.

---

## 8. Notification Policy (`WARNING` In-App Only; External Reserved for Confirmed `CRITICAL` & Daily Digest)

- Under **Amendment 7** of `docs/ALERT_POLICY.md`, external notification channels (`email`, `slack`, `webhook`) are restricted strictly to confirmed `CRITICAL` alerts and the Daily `ADVISORY` Digest (plus persistent `MAINTENANCE` faults); unconfirmed 1-of-2 structural `WARNING` alerts emit **`IN_APP`** notifications only (`0` external jobs).
- Report weekly alert & notification counts by channel on healthy hold-out months (`2019-01..2019-05`, `19.119` weeks) under this policy with the frozen `ACTIVE` R5 model.
