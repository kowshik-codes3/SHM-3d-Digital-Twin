# Pre-Registered Model Promotion Criteria (`PROMOTION_CRITERIA.md`)

**Initial Registration Date**: 2026-11-28  
**Amendment 1 Date**: 2026-11-28 (`d4ecade` — Committed BEFORE Closeout Calibration Re-Runs)  
**Amendment 2 Date**: 2026-11-28 (`38c027b` — **Labeled `[POST-HOC]`** relative to `6bafc4c`)  
**Amendment 3 Date**: 2026-12-05 (Pre-Registered BEFORE Stage 6 Closeout Round 3 Evaluations)  
**Status**: PRE-REGISTERED & AMENDED  
**Author**: Antigravity SHM Safe Model Lifecycle Engine  
**Applicability**: Multi-structure SHM digital twin runtime, spectral tracking (S1) and waveform autoencoders (AE).

---

## Formal Amendments Log

### Amendment 1 (2026-11-28 — Pre-Registered in `d4ecade`)
1. **Minimum Hold-Out Size Requirement (Rule of Three)**:
   - *Statistical Reasoning*: When evaluating false alarms over $n$ hold-out recordings where 0 false alarms are observed, the one-sided 95% confidence upper bound for the true false alarm rate is approximately $3/n$ (the Rule of Three derived from $(1-p)^n = 0.05 \implies n \ln(1-p) \approx -n p = -2.996 \implies p \approx 3/n$).
   - *Thresholds*:
     - If $n < 60$ recordings, an empirical FAR of 0.0% only bounds the true FAR to $3/60 = 5.0\%$, which cannot mathematically substantiate a target FAR $\le 1.5\%$.
     - **Rule**: Minimum hold-out size $N_{\text{holdout, min}} = 60$ recordings. Any candidate evaluated on $n_{\text{holdout}} < 60$ recordings is strictly capped at `PASS_WITH_LIMITS` (or `FAIL`), never full `PASS`. Full `PASS` requires $n_{\text{holdout}} \ge 200$ recordings ($3/200 = 1.50\%$).
     - The original 19-recording KW51 run is classified as a preliminary development run capped at `PASS_WITH_LIMITS` (95% upper bound $3/19 \approx 15.8\%$).
2. **Replacement of p-Value Drift Check with Slope + Confidence Interval**:
   - *Status of Prior Threshold*: The $p(\beta_{\text{time}} = 0) > 0.01$ criterion was pre-registered in the initial specification.
   - *Reason for Replacement*: P-values conflate sample size and effect size. Small sample sizes or noisy series fail to reject severe real drifts ($p > 0.01$), whereas large samples reject physically inconsequential micro-drifts ($p < 0.01$).
   - *New Pre-Registered Gate 4*: Replaces hypothesis testing with an effect-size threshold on the linear residual slope $\hat{\beta}_{\text{time}}$ vs elapsed calendar days and its 95% confidence interval $[\beta_{\text{lower}}, \beta_{\text{upper}}]$. The slope must satisfy $|\hat{\beta}_{\text{time}}| \le 5.0 \times 10^{-4}\text{ Hz / day}$ (residual frequency drift per calendar day).

### Amendment 2 (2026-11-28 in `38c027b`) — **[POST-HOC LABELING NOTICE]**
> [!CAUTION]
> **Post-Hoc Classification Notice**: Commit `38c027b` (`2026-11-28 17:38:21 +0530`) was committed **after** the initial Stage 6 Closeout results were generated and committed in `6bafc4c` (`2026-11-28 17:26:35 +0530`). Although Round 2 re-runs (`c497699` at `2026-11-28 18:15:55 +0530`) executed after `38c027b`, the numeric thresholds introduced in Amendment 2 ($\text{RelScatter} \le 1.50\%$ after observing Mode 1 $1.18\%$ scatter, Waveform AE $1.50\%$ strict enforcement after observing $2.67\%$ FAR, and Gate 5 negative control after observing stubbed $0.0000$) were formulated after seeing `6bafc4c` outcomes and are hereby permanently labeled **`[POST-HOC]`** with respect to the KW51 Oct 2018 – Jan 2019 development/closeout dataset.

1. **`[POST-HOC]` Replacement of $1 - \text{CV}$ with Relative Residual Scatter Tied to Minimum Detectable Shift (MDS)**:
   - Mode stability evaluated via **relative residual scatter after temperature regression**:
     $$\text{RelScatter}_m = \frac{\sigma_{\text{resid}, m}}{\mu_m} \le 0.0150\text{ (1.50\%)}$$
2. **`[POST-HOC]` Definition of Large-Shift Flag Relative to MDS**:
   - Triggered if $|\Delta f_{\text{nominal}, m}| > 1.0 \times \text{MDS}_m$, where nominal shift limit is tied to residual standard deviation ($\text{MDS}_m = 3 \times \sigma_{\text{resid}, m}$ in `pipeline_s1.py`).
3. **`[POST-HOC]` Parity Check Negative Control Requirement (Gate 5)**:
   - Perturbing any model coefficient by $\ge 0.001$ must cause Gate 5 to strictly `FAIL` ($\max |\Delta| \ge 1.0 \times 10^{-5}$).
4. **`[POST-HOC]` Waveform AE Safety Gate Enforcement**:
   - Hold-out FAR $> 1.50\%$ strictly receives `FAIL`/`REJECT`, regardless of hold-out sample size.

### Amendment 3 (2026-12-05 — Pre-Registered PRIOR to Stage 6 Closeout Round 3 Runs)
1. **Formal Adoption of Binding Governance Rule — "Criteria Committed Before Results"**:
   - **Rule**: Quantitative promotion gates, sample-power rules, sensitivity targets, and evaluation splits MUST be committed to git **before** executing the corresponding calibration or evaluation run. Any threshold adjusted or added after observing test/hold-out results MUST be tagged **`[POST-HOC]`** and cannot be cited as a pre-registered pass.
2. **Gate 7A: Empirical Minimum Detectable Shift ($\delta_{80\%}$) via Sub-Stage F3 Resampling Sweep**:
   - **Protocol**: Apply Fourier time-axis resampling $t' = t(1 + \delta)$ across perturbation sweep $\delta \in \{0.1, 0.25, 0.5, 0.77, 1.0, 2.0, 3.0, 5.0, 10.0\}\%$ to clean unperturbed healthy recordings (`healthy-val` / `healthy-test-cold`).
   - **Definition**: Empirical Minimum Detectable Shift $\delta_{80\%}$ is the smallest perturbation $\delta$ reaching $\text{Recall}(\delta) \ge 0.80$ at the candidate's calibrated 1% FAR operating threshold $\tau$.
   - **Pre-Registered Acceptance Targets (S1 Spectral Tracker)**:
     - Instantaneous 5-min window ($K=1$): $\delta_{80\%, \text{inst}} \le 3.0\%$
     - EWMA slow-drift layer ($\text{span}=20$): $\delta_{80\%, \text{EWMA}} \le 0.77\%$ (sub-bin resolution at or below KW51's $0.77\%$ Mode 9 / $0.87\%$ Mode 1 retrofit magnitude)
   - **Pre-Registered Acceptance Target (Waveform AE)**:
     - Frequency-shift blindness ($\delta_{80\%} > 10\%$) is expected and accepted within Waveform AE's transient-shock scope; however, Waveform AE MUST pass an **injected-impulse sensitivity test** achieving **$\text{Recall} \ge 0.80$** on synthetic broadband impact bursts ($\ge 10\times$ baseline channel RMS).
3. **Gate 7B: Changed-State Empirical Sensitivity Audit (`changed-val`)**:
   - When a labeled changed-state benchmark split (`changed-val`) exists for audit:
     - Report exact counts (`detected / evaluated / total`), per-temperature bin recall, **ROC-AUC** (`changed-val` vs `healthy-val`), instantaneous ($K=1$ & $K=2$) recall, and EWMA ($\text{span}=20$) recall.
     - **Pre-Registered Acceptance Target (S1)**: $\text{ROC-AUC}(\text{changed-val vs healthy-val}) \ge 0.85$ AND $\text{EWMA Recall} \ge 80.0\%$.
4. **Canonical Hold-Out Definition & Multi-Season Verification (`EXPOSED_ONCE_AT_E7`)**:
   - **Canonical Stage 6 Hold-Out**: One locked chronological hold-out block is defined for the promotion verdict (`Last 15% of ingested Oct 2018 – Jan 2019 recordings`, with complete funnel counts separating valid in-envelope recordings $n_{\text{eval}}$ from `TRANSIENT_LOAD` / `MISSING_PEAK` / `LOW_CONFIDENCE` out-of-envelope recordings). Statistical power tiering applies strictly to $n_{\text{eval}}$ (in-envelope evaluated count).
   - **Multi-Season Hold-Out Check (Feb–May 2019)**: Evaluating the candidate on Feb 1 – May 14, 2019 (`healthy-test-warming` + `healthy-test-warm`, $n = 588$ recordings) is permanently labeled **`EXPOSED_ONCE_AT_E7`** in all reports and must achieve in-envelope $\text{FAR} \le 2.0\%$ with full per-month availability reported.
5. **Gate 4 Drift Unit & Justification Correction**:
   - Gate 4 linear slope $\hat{\beta}_{\text{time}}$ MUST be computed against **elapsed calendar days** (unit: $\text{Hz/day}$), NOT sample index.
   - *Corrected Justification*: Over a 7-day validation or hold-out block, $|\hat{\beta}_{\text{time}}| \le 5.0 \times 10^{-4}\text{ Hz/day}$ guarantees cumulative non-stationary drift cannot exceed $\pm 0.0035\text{ Hz}$, remaining strictly below the $0.00445\text{ Hz}$ Mode 1 retrofit signal floor.

---

## 1. Governance Principles

1. **Human in the Loop**: The calibration engine never silently promotes a model candidate to `ACTIVE`. The engine produces a recommendation and a comprehensive hold-out report; human operator review and explicit approval (`POST /structures/{id}/detectors/{detector_id}/versions/{version}/promote`) are mandatory.
2. **Strict Pre-Registration ("Criteria Committed Before Results")**: The quantitative thresholds defined herein must be committed to git prior to running any evaluation or calibration pipeline. Any threshold tuned or added after observing outcomes must be tagged **`[POST-HOC]`**.
3. **Traceability & Immutability**: Every candidate model artifact must reference an immutable data snapshot hash, git commit hash, exact configuration hash, full `float64` unrounded parameters, and diagnostic summary. Mismatched schemas or modified weights invalidate promotion.
4. **Instant Reversibility**: Any active model version must be instantly rollback-capable (`POST /structures/{id}/detectors/{detector_id}/rollback`) with zero service downtime (< 1 second).

---

## 2. Quantitative Acceptance Thresholds

A candidate model version $M_{\text{cand}}$ must satisfy all of the following gates evaluated against the strictly held-out dataset block $D_{\text{holdout}}$:

### Gate 1: Hold-Out False Alarm Rate (FAR) and Sample Power
- **Criterion**: $\text{FAR}(M_{\text{cand}}, D_{\text{holdout}}) \le 1.50 \times \text{target\_FAR}$.
- **Target FAR**: Defined per detector config (default $1.00\% = 0.01$).
- **Maximum Permissible Hold-Out FAR**: $\le 1.50\%$.
- **Minimum Hold-Out Sample Size ($N_{\text{holdout, min}}$)**:
  - $N_{\text{holdout, min}} = 60$ recordings ($3/60 = 5.0\%$ 95% upper bound).
  - Any evaluation with $n_{\text{holdout}} < 60$ recordings is capped at **`PASS_WITH_LIMITS`** with a mandatory notification of limited statistical power.
  - To achieve an unqualified **`PASS`**, $n_{\text{holdout}} \ge 200$ recordings ($3/200 = 1.50\%$) is required.

### Gate 2: Operational Temperature Range Coverage
- **Criterion**: $\text{Span}(T_{\text{calibrated}}) \ge \Delta T_{\min}$ specified in structure profile (default $\ge 15.0^\circ\text{C}$).
- **Sub-Zero Coverage**: If `freezing_expected = True`, the calibrated model must have at least 24 healthy recorded hours across sub-zero bins ($T \le 0^\circ\text{C}$) to fit the piecewise-freezing hinge. If $< 24\text{ h}$ sub-zero are available, the hinge must be explicitly flagged as `NOT_FITTED`, and the operational envelope restricted to $T \ge 0^\circ\text{C}$ (temperatures $< 0^\circ\text{C}$ strictly yield `LOW_CONFIDENCE`).

### Gate 3: Modal Identification Stability (`[POST-HOC]` Amended Metric)
- **Criterion**: For all configured structural modes $m \in \{1, \dots, M\}$:
  - Valid peak identification fraction in training/validation: $\ge 70.0\%$.
  - Relative residual scatter after temperature regression: $\text{RelScatter}_m = \sigma_{\text{resid}, m} / \mu_m \le 0.0150$ ($1.50\%$).

### Gate 4: Temporal Residual Drift Neutrality (Slope & 95% Confidence Interval)
- **Criterion**: Linear regression slope of temperature-compensated mean modal residuals over elapsed **calendar days** must be bounded:
  $$|\hat{\beta}_{\text{time}}| \le 5.0 \times 10^{-4}\text{ Hz / day}$$
  and the 95% confidence interval $[\hat{\beta}_{\text{time}} - t_{0.975} \cdot \text{SE}, \hat{\beta}_{\text{time}} + t_{0.975} \cdot \text{SE}]$ must not exclude zero beyond $\pm 5.0 \times 10^{-4}\text{ Hz / day}$.
- **Ground**: Over a 7-day validation/hold-out block, cumulative residual drift at the boundary is $\le \pm 0.0035\text{ Hz}$, below the $0.00445\text{ Hz}$ Mode 1 retrofit signal floor.

### Gate 5: Parity with Frozen Baseline & Negative Control
- **Criterion**: When evaluated on standardized frozen Protocol B reference parameters (`backend/app/evaluation/detectors/spectral_tracker_s1.py`):
  $$\max |\text{score}(M_{\text{cand}}) - \text{score}(M_{\text{frozen}})| < 1.0 \times 10^{-5}$$
  A negative control perturbation ($\ge 0.001$ shift to any fitted coefficient) must cause Gate 5 to strictly `FAIL`.
- **Ground**: Algorithmic refactoring must never alter numerical detector outputs silently.

### Gate 6: Champion vs Challenger Gate (Active Model Comparison)
If an active model $M_{\text{active}}$ already exists for the detector and structure:
1. **Hold-Out FAR Constraint**:
   $$\text{FAR}(M_{\text{cand}}, D_{\text{holdout}}) \le \text{FAR}(M_{\text{active}}, D_{\text{holdout}}) + 0.50\%$$
2. **Residual Variance Constraint**:
   $$\text{Var}(\text{Resid}(M_{\text{cand}})) \le 1.10 \times \text{Var}(\text{Resid}(M_{\text{active}}))$$
3. A challenger candidate that degrades performance relative to the incumbent champion cannot be recommended for promotion.

### Gate 7: Physical Sensitivity & Empirical Minimum Detectable Shift (`Amendment 3 — Pre-Registered`)
1. **Gate 7A — Empirical MDS ($\delta_{80\%}$) via F3 Fourier Resampling Sweep**:
   - Applied across $\delta \in \{0.1, 0.25, 0.5, 0.77, 1.0, 2.0, 3.0, 5.0, 10.0\}\%$ on healthy held-out recordings:
   - Instantaneous S1 ($K=1$): $\delta_{80\%, \text{inst}} \le 3.0\%$.
   - EWMA S1 ($\text{span}=20$): $\delta_{80\%, \text{EWMA}} \le 0.77\%$.
   - Waveform AE: Injected transient impulse sensitivity $\ge 80.0\%$ recall ($\ge 10\times$ baseline RMS burst).
2. **Gate 7B — Changed-State Sensitivity (`changed-val`, when benchmark split is present)**:
   - $\text{ROC-AUC}(\text{changed-val vs healthy-val}) \ge 0.85$ and $\text{EWMA Recall} \ge 80.0\%$.
   - Must report exact detection/valid/excluded counts overall and per temperature bin, plus both instantaneous and EWMA recall.

---

## 3. Evaluation Protocol

1. **Split Ordering**: Data is partitioned chronologically into Training (70%), Validation (15%), and Hold-Out (15%). No random shuffling or cross-fold leaking is permitted. One canonical chronological hold-out block governs the promotion verdict.
2. **Hold-Out Isolation**: The hold-out block is isolated prior to fitting. Fitting routines (mode refinement, Huber regression, covariance estimation, threshold tuning) must have zero visibility into the hold-out block.
3. **Audit Trail**: Every promotion decision (timestamp, operator ID, candidate version, champion version, hold-out report JSON, justification note) is recorded in `audit_log`.
