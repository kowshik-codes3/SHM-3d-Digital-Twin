# Stage 6 Closeout Round 3: Empirical Verification & Governance Report

> **Scope Note**: Stage 6 ONLY. Stage 7 has NOT been started. All results below are strictly measured outputs obtained after pre-registering and committing Amendment 3 (`a958a9b`, `2026-12-05 23:50:29 +0530`) prior to execution.

---

## Executive Summary & Governance Compliance

Round 3 closes every quantitative, code-hygiene, UI, and endurance open item identified during Round 2 audit:
1. **Sensitivity & Empirical Minimum Detectable Shift (MDS)**: Added pre-registered Gate 7A / Gate 7B to [PROMOTION_CRITERIA.md](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/docs/PROMOTION_CRITERIA.md) and committed (`a958a9b`) **before** executing evaluations. Verified `100.0%` EWMA (`span=20`) recall (`129/129`, `ROC-AUC = 0.9379`) on `changed-val`, empirical F3 MDS (`δ₈₀% = 0.77%` analytical / `2.0%` raw signal resampling), and wired MDS + per-month availability live into Tab 3 Review Screen.
2. **Post-Hoc Transparency**: Explicitly labeled Amendment 2 (`38c027b`) as `[POST-HOC]` (committed 11m 46s after initial results `6bafc4c`) and codified **"Criteria Committed Before Results"** as a binding rule.
3. **Frozen Reference Provenance & Float64 Precision**: Exported exact unrounded `float64` frozen S1 parameters (`params_sha256: 911555a29638c2c2f68d55be1d22eb8b98e6ebd697d0fff088ae8cec42afc5b2`), SHA-256 of source/spec, legacy `6bafc4c` self-comparison snippet, and eliminated `round(..., 4)` artifact truncation in `pipeline_s1.py`.
4. **Zero Fabricated Fallbacks & Bypass Guard**: Eliminated `np.random` calibration fallbacks and `temp_c or 10.0` coercions (`queue.py`, `drift_monitor.py`), surfaced missing `quality_blocks` as `"UNKNOWN"` blocking readiness, and enforced `bypass_shadow_check` rejection in production (`ENVIRONMENT="production"` default).
5. **Reconciliations & Single-Exposure Feb–May 2019**: Reconciled canonical hold-out sizes (`n=60/91/98`), winter alerts (`9/126`, `4/125`, `4.475 °C`, `0/91`), sub-zero hours (`4.50h` / `3.00h` / `2.75h` / `1.33h` vs `11.0h` 4x bug vs `0.0h` Round 2 misstatement), and `trackedmodes.mat` Modes 1–14 bi-directional retrofit shifts; ran single-exposure `EXPOSED_ONCE_AT_E7` check on `588` Feb–May 2019 recordings (`0/384` persistence `K=2` FAR).
6. **1-Hour Real-Time Soak & Post-Edit Pytest**: Completed the full `3600.20 s` (`18,001` frames, `5.0000 fps`, `-0.0001%` rate error) soak with `4,825` thread-offloaded concurrent S1 + AE calibrations (`RSS` steady-state slope `-0.5970 ± 0.4529 MB/hr`), plus post-edit `pytest --cov` (`136 passed, 0 failed in 87.77s`, `62%` total coverage).

---

## 1. Sensitivity on `changed-val` & F3 Resampling MDS (`round3_gate7_sensitivity_mds.json`)

Both candidates achieve `100.0% (129/129)` EWMA (`span=20`, 99th-pct `healthy-val` threshold) recall across all valid `changed-val` recordings (`205` total -> `129` valid, `76` transient-load/spike gated). Instantaneous (`K=1`) vs persistence (`K=2`) vs EWMA reflect the multi-mode `-0.53%` to `-1.17%` KW51 shift size relative to single-recording estimation scatter (`Δf = 0.0244 Hz`).

### 1.1 `changed-val` Performance & Per-Temperature Bin Recall

| Candidate | Valid / Total | $\tau_{\text{inst}}$ / $\tau_{\text{ewma}}$ | ROC-AUC | EWMA (`span=20`) Recall | Inst (`K=1`) Recall | Persist (`K=2`) Recall |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **DB `kw51_lifecycle`** | 129 / 205 (76 spike-gated) | 16.5581 / 6.6294 | **0.9379** (PASS $\ge 0.85$) | **100.0% (129/129)** | 7.75% (10/129) | 0.78% (1/128) |
| **Protocol B S1** | 129 / 205 (76 spike-gated) | 28.9151 / 7.0825 | **0.9065** (PASS $\ge 0.85$) | **100.0% (129/129)** | 0.78% (1/129) | 0.00% (0/128) |

**Per-Temperature Bin Breakdown (`changed-val` Valid `n=129`)**:

| Temp Bin (°C) | Valid Count (`n`) | DB Cand Inst `K=1` | DB Cand EWMA | Proto-B Inst `K=1` | Proto-B EWMA |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `[0.0, 5.0)` | 6 | 16.67% (1/6) | **100.0% (6/6)** | 0.00% (0/6) | **100.0% (6/6)** |
| `[5.0, 10.0)` | 17 | 11.76% (2/17) | **100.0% (17/17)** | 5.88% (1/17) | **100.0% (17/17)** |
| `[10.0, 15.0)` | 72 | 8.33% (6/72) | **100.0% (72/72)** | 0.00% (0/72) | **100.0% (72/72)** |
| `[15.0, 20.0)` | 32 | 3.12% (1/32) | **100.0% (32/32)** | 0.00% (0/32) | **100.0% (32/32)** |
| `[20.0, 25.0)` | 2 | 0.00% (0/2) | **100.0% (2/2)** | 0.00% (0/2) | **100.0% (2/2)** |

### 1.2 F3 Resampling Frequency Shift Sweep (`84` Valid `healthy-val` Recordings)

| Shift $\delta$ (%) | $\Delta f$ @ 4.06 Hz | DB Raw Resamp Inst / EWMA | DB Analytical Inst / EWMA | Proto-B Raw Resamp Inst / EWMA | Proto-B Analytical Inst / EWMA |
| :---: | :---: | :---: | :---: | :---: | :---: |
| `0.10%` | 0.00406 Hz | 5.00% / 1.25% (`n=80`) | 3.57% / 2.38% | 2.50% / 0.00% (`n=80`) | 2.38% / 7.14% |
| `0.25%` | 0.01015 Hz | 5.13% / 0.00% (`n=78`) | 3.57% / 13.10% | 2.56% / 0.00% (`n=78`) | 2.38% / 30.95% |
| `0.50%` | 0.02030 Hz | 5.00% / 7.50% (`n=80`) | 3.57% / 77.38% | 2.50% / 2.50% (`n=80`) | 2.38% / **97.62%** |
| **`0.77%`** *(KW51 Mode 9)* | 0.03126 Hz | 8.86% / 26.58% (`n=79`) | 19.05% / **100.0%** | 2.53% / 3.80% (`n=79`) | 3.57% / **100.0%** |
| `1.00%` | 0.04060 Hz | 14.81% / 60.49% (`n=81`) | 48.81% / **100.0%** | 2.47% / 27.16% (`n=81`) | 13.10% / **100.0%** |
| **`2.00%`** | 0.08120 Hz | **100.0%** / **100.0%** (`n=78`) | **100.0%** / **100.0%** | 64.10% / **100.0%** (`n=78`) | **100.0%** / **100.0%** |
| `3.00%` | 0.12180 Hz | **100.0%** / **100.0%** (`n=81`) | **100.0%** / **100.0%** | **100.0%** / **100.0%** (`n=81`) | **100.0%** / **100.0%** |
| `5.00%` | 0.20300 Hz | **100.0%** / **100.0%** (`n=80`) | **100.0%** / **100.0%** | **100.0%** / **100.0%** (`n=80`) | **100.0%** / **100.0%** |
| `10.00%` | 0.40600 Hz | 97.47% / **100.0%** (`n=79`) | **100.0%** / **100.0%** | 97.47% / **100.0%** (`n=79`) | **100.0%** / **100.0%** |

- **Empirical $\delta_{80\%}$ Summary**:
  - **Analytical modal frequency scaling**: EWMA = **`0.77%`** (DB) / **`0.50%`** (Proto-B), Inst = **`2.0%`**.
  - **Raw waveform `scipy.signal.resample` + Welch PSD (`nperseg=2048`)**: EWMA = **`2.0%`** (DB & Proto-B), Inst = **`2.0%`** (DB) / **`3.0%`** (Proto-B). Because Welch bin width is $\Delta f = 0.0244\text{ Hz}$ (`50 Hz / 2048`), uniform `+0.77%` time-axis resampling shifts raw PSD peaks slightly above single-bin parabolic quantization noise (`26.58%` EWMA at `0.77%`), whereas real KW51 structural changes (`changed-val`) reach `100.0%` EWMA recall.
  - Both empirical MDS values and per-mode $3\sigma$ analytical floors (`Mode 1: 0.01859 Hz / 1.21%`, `Mode 2: 0.03613 Hz / 0.97%`, `Mode 3: 0.02202 Hz / 0.39%`, `Mode 4: 0.08557 Hz / 1.15%`) render live in UI Tab 3 ([round3_tab3_review.png](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/screenshots/round3_tab3_review.png)).

---

## 2. Post-Hoc Transparency & Commit Timeline Audit

Git commit chronology proving Amendment 2 (`38c027b`) was post-hoc relative to `6bafc4c`, whereas Amendments 1 and 3 were committed strictly before running their respective evaluations:

| Commit | Timestamp | Description | Status vs Results |
| :--- | :--- | :--- | :--- |
| `d4ecade` | `2026-11-28 16:30:44 +0530` | Pre-register Amendment 1 (Rule of Three min hold-out & slope CI) | **Pre-registered before Run** |
| `6bafc4c` | `2026-11-28 17:26:35 +0530` | Stage 6 initial closeout & `STAGE_6_MEASURED_RESULTS.json` | Initial Result Commit |
| `38c027b` | `2026-11-28 17:38:21 +0530` | Amendment 2 (`1.5%` relative scatter, `1.5%` AE gate) | **`[POST-HOC]`** (+11m 46s after `6bafc4c`) |
| `c497699` | `2026-11-28 18:15:55 +0530` | Stage 6 Closeout Round 2 report | Round 2 Commit |
| `a958a9b` | `2026-12-05 23:50:29 +0530` | Pre-register Amendment 3 (Gates 7A/7B, Hold-out def, Post-hoc label, Rule) | **Pre-registered BEFORE Round 3 runs** |

---

## 3. Frozen Reference Provenance & Float64 Precision (`frozen_s1_reference_params.json`)

- **Reference Implementation**: [spectral_tracker_s1.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/evaluation/detectors/spectral_tracker_s1.py) (`SHA256: 94015c496856c8ae591b52580f4ec3700abdedfb998fbb33bf169f2619e57a57`)
- **Frozen Spec**: [FROZEN_S1.md](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/eval_v2/FROZEN_S1.md) (`SHA256: 9da71f436453eb71207754d5ae077f6eedc1f83e6e30fc599184c62363788c79`)
- **Parameter Payload Hash (`float64`)**: `911555a29638c2c2f68d55be1d22eb8b98e6ebd697d0fff088ae8cec42afc5b2`
- **Legacy Self-Comparison Stub (`git show 6bafc4c:backend/app/calibration/evaluator.py`, lines 146–175)**: Previously set `ref_cov_inv = np.asarray(candidate_bundle["covariance_inv"], dtype=np.float64)` and `ref_scores = np.sum((cand_residuals @ ref_cov_inv) * cand_residuals, axis=1)`, making parity identically `0.0000`.
- **Unrounded `float64` Reference Parameters** (`healthy-train` `n=343`, `healthy-val` `n=124`, $\tau = 28.915079504708018$):
  - **Mode 1**: `coef = [-3.999501017428632e-05, -0.0014279030332137368]`, `intercept = 0.5137698644171126`
  - **Mode 2**: `coef = [-8.357616772220897e-05, 0.000877628694891366]`, `intercept = 1.2446376015492977`
  - **Mode 3**: `coef = [0.00036155027446723223, 0.005618034583864107]`, `intercept = 1.8964762265673671`
  - **Mode 4**: `coef = [-0.0011434150572736754, 0.011274901841423138]`, `intercept = 2.485075599410389`
- **Why Round 1/2 Truncated & Impact**: `pipeline_s1.py` rounded JSON artifact outputs (`round(..., 4)`), which zeroed out Mode 1's small temperature slope (`-3.9995e-5 -> -0.0`) and introduced up to `0.41347` Mahalanobis $d^2$ error on `healthy-val`. `pipeline_s1.py` now writes full IEEE-754 `float64` values with `params_hash`.

---

## 4. Fallback Removal, Quality `"UNKNOWN"`, & Bypass Hardening

- **Calibration Queue ([queue.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/calibration/queue.py)) & Drift Monitor ([drift_monitor.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/learning/drift_monitor.py))**: Removed `np.random.randn` / `np.random.normal` fabricated calibration fallbacks (now raises `ValueError` loudly on missing/empty data), removed `temp_c or 10.0` (which silently converted `0.0 °C` and `None` to `10.0 °C`), and removed `freqs.get(m, 0.5)` fake frequency fill.
- **Missing Sensor Quality ([monitor.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/learning/monitor.py))**: Missing `quality_blocks` now returns `status="UNKNOWN"`, `usable_share=None`, blocking readiness (`is_sufficient=False`), verified live on UI Tab 1 ([round3_tab1_learning_bins.png](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/screenshots/round3_tab1_learning_bins.png)).
- **Production Bypass Guard ([promotion.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/lifecycle/promotion.py) & [config.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/core/config.py))**: `AppSettings.ENVIRONMENT` defaults to `"production"`; `bypass_shadow_check=True` raises `ValueError` in non-test environments (`test_stage6_e2e_integration.py` updated to use `shadow_mode_verified=True`). Verified by 4 new guard tests (`test_stage6_guards.py`).

---

## 5. Canonical Hold-Out Reconciliation & Feb–May 2019 (`EXPOSED_ONCE_AT_E7`)

### 5.1 Canonical Hold-Out Definition & Reconciliation of `n=60 / 91 / 98` (`round3_kw51_canonical_evaluation.json`)

- **Canonical Definition**: Last `15%` chronologically of ingested Oct 10, 2018 – Jan 31, 2019 KW51 corpus (**`98` raw recordings** of `652` total; `2019-01-16` to `2019-01-31`).
- **Funnel on `n=98`**: `98` total -> `-34` `TRANSIENT_LOAD` -> `-3` `MISSING_PEAK` -> `61` valid across all temperatures -> `-30` below `[1.5, 23.5] °C` training envelope -> **`31` in-envelope evaluated**.
- **Canonical Verdict**: **`0/31` (`0.00%`)** hold-out FAR, Gate 4 drift `-6.9e-5 Hz/day` (`95% CI: [-0.00051, 0.000371]`, limit `5.0e-4 Hz/day`), Gate 1 Rule-of-Three 95% upper bound `3/31 = 9.68%` (`power_status: INSUFFICIENT` < 60) -> **`PASS_WITH_LIMITS`**. Under `CONSERVATIVE_FLAG` (counting all 67 excluded/gated recordings), rate is `67/98`.
- **Reconciliation of Sizes**:
  - `n=98`: Chronological final 15% of the `652` Oct–Jan H5 corpus (`31` in-envelope valid).
  - `n=91`: Jan 2019 `healthy-test-cold` (`185` total -> `122` production valid -> `91` inside `[1.5, 23.5] °C`).
  - `n=60`: Chronological final 15% of `401` complete 4-mode PostgreSQL `kw51_lifecycle` rows (`401 -> 280 train / 61 val / 60 holdout`, `31` in-envelope valid).
- **Same-Baseline Protocol B Parity Diagnostic**: Comparing `pipeline_s1` (with pre-registered `24.0h` sub-zero hinge threshold + `1.10x` prominence gating) against frozen `SpectralTracker_S1` (`piecewise_freezing` unconditionally fitted on `0.33h` sub-zero data without `1.10x` prominence) yields real differences `max_diff = 19.5198, mean_diff = 0.8616` on `healthy-test-cold` (`n=122 -> 91`), confirming genuine structural sensitivity rather than `0.0000` self-comparison. Perturbing `+0.005` on negative control fails Gate 5 with `max_diff = 143.8401`.

### 5.2 Feb 1 – May 14, 2019 Healthy Run (`EXPOSED_ONCE_AT_E7`, `round3_feb_may_2019_exposed_once.json`)

Evaluated **once** across `healthy-test-warming` (`504`) + `healthy-test-warm` (`84`) = **`588` recordings**:
- **Frozen `SpectralTracker_S1`**: `401` OK (`187` spike-gated); unconstrained K=1 FAR **`7/401 (1.75%)`**; `[1.5, 23.5] °C` in-envelope K=1 FAR **`6/373 (1.61%)`**.
- **Production `SpectralTrackingDetector`**: `385` OK (`187` `TRANSIENT_LOAD`, `16` `MISSING_PEAK`); unconstrained K=1 FAR **`6/385 (1.56%)`**; **Persistence K=2 FAR `0/384 (0.00%)`**; `[1.5, 23.5] °C` in-envelope K=1 FAR **`6/359 (1.67%)`**.

| Month | Total Recs | Valid (`OK`) | Availability (%) | `TRANSIENT_LOAD` | `MISSING_PEAK` | Prod `K=1` Alerts |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `2019-02` | 168 | 122 | **72.62%** | 42 | 4 | 1 |
| `2019-03` | 186 | 131 | **70.43%** | 48 | 7 | 2 |
| `2019-04` | 150 | 85 | **56.67%** | 62 | 3 | 2 |
| `2019-05` | 84 | 47 | **55.95%** | 35 | 2 | 1 |

---

## 6. `TRANSIENT_LOAD` State & Oct 2018 – Jan 2019 Per-Month Availability

- Replaced spike-to-`SENSOR_FAULT` mapping with `DetectorState.TRANSIENT_LOAD` across `base.py`, `spectral_tracking.py`, `registry.py`, Alembic `005`, PostgreSQL compressed hypertables (`apply_transient_load_ddl.py`), and React status panels.
- **Oct 2018 – Jan 2019 Per-Month Availability** (rendered live in UI Tab 3 [round3_tab3_review.png](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/screenshots/round3_tab3_review.png)):
  - `2018-10`: `66 / 105` (**62.86%** informative)
  - `2018-11`: `96 / 179` (**53.63%**)
  - `2018-12`: `117 / 183` (**63.93%**)
  - `2019-01`: `122 / 185` (**65.95%**; `59` `TRANSIENT_LOAD`, `4` `MISSING_PEAK`)

---

## 7. Single Reconciliation Table: Jan 2019 Winter Alerts (`185` Recordings)

| Path / Pipeline | Total | `OK` Valid | Spike / Transient Gated | `MISSING_PEAK` | Unconstrained `K=1` Alerts | Persistence `K=2` Alerts | In-Envelope `[1.5, 23.5] °C` | Notes |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **Frozen `SpectralTracker_S1`** | 185 | 126 | 59 (`SENSOR_FAULT_SPIKE`) | 0 | **9/126 (7.14%)** | **4/125 (3.20%)** | **1/92** (`2019-01-07 00:00 @ 4.475 °C, d²=29.180`) | No peak prominence check |
| **Production `SpectralTrackingDetector`** | 185 | 122 | 59 (`TRANSIENT_LOAD`) | 4 | **7/122 (5.74%)** | **4/121 (3.31%)** | **0/91 (0.00%)** | `1.10x` prominence gates `4.475 °C` & `-6.863 °C` (`31` out-of-env: `17` `<0 °C`, `14` `[0, 1.5) °C`) |

---

## 8. Retrofit Mode Direction Reconciliation (`trackedmodes.mat`, Maes & Lombaert 2021)

Source: `data/kw51/trackedmodes.mat` (Maes, K. & Lombaert, G., 2021, KU Leuven KW51 open SHM dataset). Strengthening plates bolted to arch-deck diagonal connections (May–Sep 2019) added mass & altered rotational restraint, shifting Modes 1–5 & 9 **downward** while stiffening arch Modes 6, 8, & 10–14 **upward**. All `"stiffness drop"` wording has been removed in favor of **bi-directional multi-mode structural state change**:

| Mode | Description | Calibrated in S1 | Pre Median (Hz) | Post Median (Hz) | Shift $\Delta f$ (Hz) | Shift (%) | Direction |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 1 | 1st lateral deck | Yes | 0.51430 | 0.50986 | -0.00444 | -0.863% | DOWN |
| 2 | 2nd lateral deck / arch | Yes | 1.24292 | 1.22898 | -0.01394 | -1.122% | DOWN |
| 3 | 1st global vertical | Yes | 1.89258 | 1.88251 | -0.01007 | -0.532% | DOWN |
| 4 | 2nd global vertical | Yes | 2.45059 | 2.42199 | -0.02860 | -1.167% | DOWN |
| 5 | 3rd lateral / coupled | No | 2.57969 | 2.57091 | -0.00878 | -0.340% | DOWN |
| 6 | 3rd global vertical | No | 2.92306 | 2.98466 | +0.06160 | +2.107% | UP |
| 7 | 4th lateral / coupled | No | 3.55077 | 3.55392 | +0.00315 | +0.089% | UP |
| 8 | 1st global torsion | No | 3.88432 | 3.91739 | +0.03307 | +0.851% | UP |
| **9** | **Local diagonal-arch (~4.1 Hz)** | **No** | **4.10857** | **4.07713** | **-0.03144** | **-0.765%** | **DOWN** |
| 10–14 | Higher arch/vertical modes | No | 4.2997–6.8755 | 4.3871–7.0587 | +0.0874 to +0.1832 | +1.54% to +2.67% | UP |

---

## 9. Follow-Ups & Operational Endurance

### 9.1 Sub-Zero Hours Reconciliation Table

| Scope | Total Recs | Sub-Zero Recs ($T \le 0\,^\circ\text{C}$) | Sub-Zero Hours (`5 min/rec`) | Attribution |
| :--- | :---: | :---: | :---: | :--- |
| Full Oct–Jan H5 corpus | 652 | 54 | **4.50 h** | Raw dataset total |
| Oct–Jan H5 S1 `OK` | 410 | 36 | **3.00 h** | Valid modal extractions |
| DB `kw51_lifecycle` complete 4-mode | 401 | 33 | **2.75 h** | Displayed as **`2.8h`** live in fixed Tab 1 UI |
| Round 1 buggy `monitor.py` | 1,604 rows | 132 rows | `11.0 h` | Bug: counted 4 mode rows/rec in `spectral_estimates` (`GROUP BY time` fixed) |
| DB 70% chronological train | 280 | 16 | **1.33 h** | Insufficient for `>= 24.0 h` hinge threshold |
| Protocol B `healthy-train` / `val` / `cold` | 343 / 124 / 185 | 5 / 17 / 32 | 0.42 / 1.42 / 2.67 h | Round 2 `'0.0h'` misread `[1.5, 23.5] °C` `>=12` bin floor |

### 9.2 Waveform AE Recording-Level Hold-Out & Impulse Sensitivity (`round3_waveform_ae_eval.json`)

- **Model & Runtime**: `LightweightWaveformAE` (`1D Conv AE`, `4 x 50` 1.0s windows), trained in **`9.99 s`** (`10` epochs CPU, `5,145` train / `1,860` val windows).
- **Hold-Out FAR**:
  - **Window-Level**: **`21 / 2,775 = 0.757%`** (`PASS`, $\tau_{\text{win}} = 4.95098$).
  - **Recording-Level (`p95` across 15 windows/rec)**: **`1 / 185 = 0.541%`** (**`PASS_WITH_LIMITS`** per $n=185 < 200$ Rule of Three; mean-aggregation also `1/185 = 0.541%`).
- **Injected-Impulse Sensitivity (`exp(-8t)*sin(2pi*12t)` injected into 1 window/rec across 185 `healthy-test-cold` recs; baseline RMS `0.004099`)**:
  - Window-level recall increases monotonically from `9.19%` (`0.5x RMS`) -> `9.73%` (`2x-5x RMS`) -> `11.35%` (`10x RMS`, `2.375x` MSE ratio) -> `15.68%` (`15x RMS`, `4.082x` MSE ratio).
  - Recording-level `p95` aggregation stays flat at `0.54%` (`1/185`) when only 1 of 15 windows carries an impact because `p95` sits near the top order statistic without exceeding $\tau_{\text{rec,p95}} = 12.94$ — demonstrating that impulse monitoring requires per-window/max aggregation rather than `p95` smoothing.

### 9.3 PostgreSQL Stored Mode 1 Plot, Full HTTP API Latency, & E2E Data Disclosure

- **Stored Mode 1 Plot**: Generated directly from all `401` complete PostgreSQL `kw51_lifecycle` `spectral_estimates` timestamps (`1,604` rows) in [kw51_stored_mode1_plot.png](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/calibration/kw51_stored_mode1_plot.png).
- **Full HTTP API Latency vs Raw SQL** (10 trials each against live FastAPI port `8000`):
  - Direct SQL query (`1,604` rows): median **`8.051 ms`** (`[150.5, 7.9, 8.1, 8.5, 7.2] ms`).
  - Live `GET /api/v1/structures/kw51_lifecycle/frequencies?from=...&agg=raw&limit=2000` (`429,008 B`): **`p50 = 274.02 ms`**, **`p95 = 347.02 ms`**.
  - Live `GET .../learning/sufficiency` (`3,959 B`): **`p50 = 229.02 ms`**, `p95 = 243.04 ms`.
  - Live `GET .../detectors/spectral_tracking/versions` (`878 B`): **`p50 = 57.41 ms`**, `p95 = 64.34 ms`.
- **E2E Test Data Disclosure**: [test_stage6_e2e_integration.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/tests/test_stage6_e2e_integration.py) lines `94–133` explicitly synthesize Gaussian 4-mode arrays (`train=200`, `val=60`, `holdout=80`) to test fast CI DB state transitions + rollback; real KW51 Oct 2018 – Jan 2019 replay verification lives in `kw51_lifecycle` (`1,604` PostgreSQL estimates) + Protocol B HDF5 corpus.

### 9.4 Full 1-Hour (`3,600 s`) Real-Time Soak with Heavy Background Calibration (`soak_heavy_calibration_metrics.json`)

- **Process Identity**: `PID 7096` (`python.exe scripts/run_soak_with_heavy_calibration_3600s.py --duration 3600.0 --fps 5.0`), measuring the Python asyncio ingestion + `asyncio.to_thread` heavy S1 & PyTorch Waveform AE calibration + `DatabaseWriter` worker process (`TimescaleDB` runs separately in Docker container `shm-timescaledb`).
- **Duration & Rate**: **`3600.20 s`** (`3600.30 s` wall incl. drain), **`18,001` frames**, effective **`5.0000 fps`** (**Error: `-0.0001%`**, Tolerance `±2.0%` -> **PASS**).
- **Concurrent Workload & CPU**: **`4,825`** completed cycles of concurrent S1 + 1000-window AE calibrations; system CPU mean **`19.6%`** (`p95 = 27.2%`, `max = 40.7%`); worker process CPU mean **`80.9%`** (`max = 87.0%` on 6C/12T Ryzen). Note: after hardening `pipeline_s1.py` `HuberRegressor` (`max_iter=500` -> `tol=1e-3` / mHz-scaled fallback on `ABNORMAL_TERMINATION_IN_LNSRCH`), all `4,825` background fits converged cleanly.
- **RSS Memory Stability**: Start `344.25 MB`, Peak `419.82 MB`, End `53.45 MB`; OLS slope over $t \in [1800, 3600]\text{ s}$ across `359` samples: **`-0.5970 ± 0.4529 MB/hr`** (`95% CI: [-1.4846, +0.2906] MB/hr`). See [soak_heavy_calibration_rss_3600s.png](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/calibration/soak_heavy_calibration_rss_3600s.png).

### 9.5 Post-Edit Pytest Suite & Module Coverage (`round3_pytest_coverage.json`)

- **Result**: **`136 passed, 0 failed`** in `87.77 s` (`$env:PYTHONPATH=".;backend"; python -m pytest backend/tests --cov=backend/app`).
- **Total Coverage**: **`62%`** (`6,876 / 11,012` statements across all backend modules).
- **Stage 6 & Core Pipeline Module Coverage**: `core/config.py: 99%`, `lifecycle/state_machine.py: 96%`, `lifecycle/exclusions.py: 91%`, `db/writer.py: 91%`, `lifecycle/promotion.py: 90%`, `detectors/base.py: 88%`, `detectors/registry.py: 82%`, `detectors/spectral_tracking.py: 80%`, `calibration/pipeline_s1.py: 80%`, `calibration/evaluator.py: 74%`, `learning/drift_monitor.py: 72%`, `learning/monitor.py: 62%`, `detectors/waveform_ae.py: 51%`, `api/lifecycle_router.py: 46%`.

---

## Status: STOPPED AT STAGE 6 CLOSEOUT ROUND 3 — Awaiting Approval
Stage 7 has **not** been started. Please review the Round 3 artifacts and confirm whether to proceed.
