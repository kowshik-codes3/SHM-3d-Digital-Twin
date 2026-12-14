# Stage 6 Round 6 Pre-Registered Criteria & Methodology

**Status**: Pre-Registered & Committed Prior to Any Stage 6 Round 6 Code Changes, Evaluation Runs, or Tests  
**Supersedes**: Round 5 rejected active override `v_kw51_r5_htrain_az_ay_az_az` DB state and incomplete promotion/runtime governance checks.

---

## 1. Governance & Audit Fix (No Failed Versions Active/Live)
1. **Audit Trail Rule**: Zero direct ORM/SQL shortcuts may set `DetectorVersion.status = 'ACTIVE'` or overwrite `Structure.active_detector_versions` outside `promote_detector_version()`. Any version failing any mandatory gate remains `CANDIDATE` with `holdout_metrics.recommendation = 'REJECT'` (labeled Rejected).
2. **Promotion Refusal Completeness (`backend/app/lifecycle/promotion.py`)**: Must reject (`ValueError`) on `FAIL` in any of `gate_1_holdout_far`, `gate_1_holdout_far_cold`, `gate_2_temperature_coverage`, `gate_3_modal_stability`, `gate_4_drift_neutrality`, `gate_5_frozen_parity`, `gate_6_champion_comparison`, `gate_7a_empirical_mds`, `gate_7b_changed_state_sensitivity`, `gate_7_sensitivity_mds`, or `sensitivity_companion`, as well as `recommendation == 'REJECT'`.
3. **Runtime Refusal of Non-ACTIVE Versions (`backend/app/detectors/registry.py`)**: `apply_active_detector_version()` MUST verify `status == 'ACTIVE'` when a status attribute/key is present (or default-reject missing/non-ACTIVE ORM rows) and refuse to load `CANDIDATE`, `RETIRED`, `ROLLED_BACK`, or `REJECTED` versions (raising `ValueError` loudly).
4. **Test Fixture Separation**: Unit/DB tests verifying that an `ACTIVE` artifact overrides YAML defaults must use a clearly labelled test fixture (`v_test_fixture_active_governs_yaml_*`) rather than conflating real KW51 promotion state with test overrides.

---

## 2. Gate 5 Independent Reference & Executed Negative Control
1. **Independent Reference (`SpectralTracker_S1`, Protocol B)**: Gate 5 (`gate_5_frozen_parity`) compares `pipeline_s1` candidate predictions/scores against an independent reference implementation — `SpectralTracker_S1` (`backend/app/evaluation/detectors/spectral_tracker_s1.py`) initialized with HDF5-derived `[az, ay, az, az]` axes and fit strictly on the same `healthy-train` recordings (`reference_name = "SpectralTracker_S1 (Protocol B on [az, ay, az, az])"`), NEVER self-comparing `candidate_bundle` against itself.
2. **Always-Executed Negative Control**: `evaluate_holdout_and_parity()` runs the coefficient perturbation negative control (`+0.005` Hz/°C perturbation) inside Gate 5 evaluation and sets `"negative_control_tested": true` plus exact measured `max_diff` in `gate_5_frozen_parity` JSON and Review UI.

---

## 3. Minimum-Sensitivity Companion for Every FAR Gate & Gate 7B Recall Negative Control
1. **Trivial Zero-Firing Rejection Rule**: No FAR gate (`gate_1_holdout_far`, `gate_1_holdout_far_cold`, `z24_second_dataset_check`) may report `PASS` or `PASS_WITH_LIMITS` unless an executed **minimum-sensitivity companion** confirms that at a pre-registered `3.0%` relative modal frequency shift (`K=2` confirmed or benchmark damage separation on Z24), alert-eligible sensitivity is `>= 80.0%` (`min_companion_sensitivity = 0.80`).
2. **Negative Control**: A pathological threshold (`tau_never = 1e9`) yielding `0.0%` holdout FAR MUST fail the companion (`0.0% < 80.0%`) and downgrade the FAR gate to `FAIL`.
3. **Gate 7B Dual Negative Control**: Test BOTH failure branches independently:
   - AUC branch fail: `changed_val_auc = 0.72 < 0.85` (even with `ewma_recall = 0.90`) -> `FAIL`.
   - Recall branch fail: `changed_val_auc = 0.92 >= 0.85` AND `changed_val_ewma_recall = 0.05 < 0.80` -> `FAIL`.

---

## 4. Mode 4 Rule (`3-Mode Configuration`: Exclude Mode 4 Due to Mode 5 Skirt Domination)
1. **Pre-Registered Rule (Chosen From Healthy Spectral Physics Only)**:
   - Under `300 s` deck accelerometer Welch PSD (`nperseg=2048`, `df=0.0244 Hz`), Mode 4 (`[2.35, 2.52] Hz`, `~2.45 Hz` vertical) sits monotonically inside the upper skirt of Arch Mode 5 (`~2.57 Hz`).
   - Primary R6 candidate **`v_kw51_r6_3mode_htrain_az_ay_az`** excludes Mode 4 and operates on Modes 1–3 (`[az, ay, az]`, 3-dim Mahalanobis `p=3`), recalibrated strictly on `healthy-train` (`2018-10..2018-12`, `[1.5, 23.5] °C`) using the Round 5 pooled 5-fold chronological day-block OOF rule (`0.99` quantile).
   - **Pre-Registered Diagnostic Comparison (No Tuning)**: Also evaluate a tightened Mode 4 band `[2.35, 2.48] Hz` strictly on `healthy-train` to document residual clamping at the upper bin `2.466 Hz`.
2. **Per-Mode Contribution & Shifts**: Report whitened Mahalanobis squared contribution `(L^-1 r)_m^2` and variance-normalized share per mode alongside temperature-compensated shifts (`Hz` and `%`) with `B=1000` day-block bootstrap `95% CIs`.

---

## 5. Healthy-Data-Only Threshold Diagnostics & EVT (Zero Changed-State Data)
- Strictly restricted to `healthy-train` OOF (`5` chronological folds), `healthy-val`, and `healthy-test-*`:
  1. ECDF & $\chi^2_p$ QQ diagnostics stratified by calendar month (`2018-10..2019-05`) and `2 °C` temperature bins.
  2. **EVT GPD Tail Fit** (`scipy.stats.genpareto`) above $u = \text{q}_{0.90}(\text{OOF})$ on pooled `healthy-train` OOF scores, reporting shape $\hat{\xi}$, scale $\hat{\sigma}$, implied `q=0.99` threshold, and `B=1000` day-block bootstrap `95% CI`.
  3. **Healthy FAR vs Threshold Curve** evaluated strictly on `healthy-val`.
  4. **Extra Healthy Days Calculation**: Exact calendar days required from empirical valid acquisition yield to reach $n_{\text{valid\_oof}} \ge 300$ (`coverage >= 0.9510`).

---

## 6. Operating-Point Table (Strict Exposure Separation)
- Evaluate candidate healthy-calibrated thresholds (`q=0.90`, `q=0.95`, `q=0.975`, `q=0.99` pooled OOF, `EVT GPD q=0.99`) chosen **solely from `healthy-train` OOF**.
- Report `healthy-val` FAR (`LOCKED_UNEXPOSED`) alongside `changed-val` recall (`DEVELOPMENT-EXPOSED`), explicitly disallowing threshold selection on `changed-*`.

---

## 7. Coverage, AST Mutation Testing & Ledger Update
- Measure branch coverage and run AST mutation testing on:
  - `backend/app/detectors/spectral_tracking.py` (Mahalanobis, EWMA, `drift_advisory`, persistence, `LOW_CONFIDENCE` bounds)
  - `backend/app/detectors/registry.py` (active-version status guard, scoring, persistence reset, EWMA/alert bridge runtime paths)
- Kill or justify every mutant survivor.
- Update `docs/CLAIMS_LEDGER_V3.md`: remove superseded Stage 6 Round 1–4 claims, state `"small-shift detection at calibrated thresholds not achieved on KW51"`, and enumerate requirements for clean confirmation.

All Round 6 outputs write to `results/eval_v5/`.
