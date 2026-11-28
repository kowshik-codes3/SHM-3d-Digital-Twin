# Pre-Registered Model Promotion Criteria (`PROMOTION_CRITERIA.md`)

**Initial Registration Date**: 2026-11-28  
**Amendment 1 Date**: 2026-11-28 (Committed BEFORE Stage 6 Closeout Calibration Re-Runs)  
**Status**: PRE-REGISTERED & AMENDED  
**Author**: Antigravity SHM Safe Model Lifecycle Engine  
**Applicability**: Multi-structure SHM digital twin runtime, spectral tracking (S1) and waveform autoencoders (AE).

---

## Formal Amendments Log

### Amendment 1 (2026-11-28)
1. **Minimum Hold-Out Size Requirement (Rule of Three)**:
   - *Statistical Reasoning*: When evaluating false alarms over $n$ hold-out recordings where 0 false alarms are observed, the one-sided 95% confidence upper bound for the true false alarm rate is approximately $3/n$ (the Rule of Three derived from $(1-p)^n = 0.05 \implies n \ln(1-p) \approx -n p = -2.996 \implies p \approx 3/n$).
   - *Thresholds*:
     - If $n < 60$ recordings, an empirical FAR of 0.0% only bounds the true FAR to $3/60 = 5.0\%$, which cannot mathematically substantiate a target FAR $\le 1.5\%$.
     - **Rule**: Minimum hold-out size $N_{\text{holdout, min}} = 60$ recordings. Any candidate evaluated on $n_{\text{holdout}} < 60$ recordings is strictly capped at `PASS_WITH_LIMITS` (or `FAIL`), never full `PASS`. Full `PASS` requires $n_{\text{holdout}} \ge 200$ recordings ($3/200 = 1.50\%$).
     - The original 19-recording KW51 run is classified as a preliminary development run capped at `PASS_WITH_LIMITS` (95% upper bound $3/19 \approx 15.8\%$).
2. **Replacement of p-Value Drift Check with Slope + Confidence Interval**:
   - *Status of Prior Threshold*: The $p(\beta_{\text{time}} = 0) > 0.01$ criterion was pre-registered in the initial specification.
   - *Reason for Replacement*: P-values conflate sample size and effect size. Small sample sizes or noisy series fail to reject severe real drifts ($p > 0.01$), whereas large samples reject physically inconsequential micro-drifts ($p < 0.01$).
   - *New Pre-Registered Gate 4*: Replaces hypothesis testing with an effect-size threshold on the Huber linear slope $\hat{\beta}_{\text{time}}$ and its 95% confidence interval $[\beta_{\text{lower}}, \beta_{\text{upper}}]$. The slope must satisfy $|\hat{\beta}_{\text{time}}| \le 5.0 \times 10^{-4}\text{ Hz / day}$ (residual frequency drift per day) and the 95% CI must not indicate statistically significant drift exceeding the boundary.

### Amendment 2 (2026-11-28 - Stage 6 Closeout Round 2)
1. **Replacement of $1 - \text{CV}$ with Relative Residual Scatter Tied to Minimum Detectable Shift (MDS)**:
   - *Limitation of $1 - \text{CV}$*: Raw frequency CV conflates seasonal thermal movement with structural tracking noise.
   - *New Pre-Registered Gate 3 Criterion*: Mode stability is evaluated via **relative residual scatter after temperature regression**:
     $$\text{RelScatter}_m = \frac{\sigma_{\text{resid}, m}}{\mu_m}$$
     where $\sigma_{\text{resid}, m} = \text{std}(f_m - \hat{f}_m(T))$.
   - *Pre-Registered Bound*: On KW51, the documented target retrofit damage shift is $|\Delta f_{\text{retrofit}, 1}| = 0.00445\text{ Hz}$ ($0.87\%$). To guarantee $\ge 90\%$ detection power without masking physical damage by regression noise, the limit is frozen at:
     $$\text{RelScatter}_m \le 0.0150\text{ (1.50\%) } \quad \forall m \in \{1, \dots, M\}$$
2. **Definition of Large-Shift Flag Relative to MDS**:
   - A large shift warning is triggered if nominal mode peak moves by:
     $$|\Delta f_{\text{nominal}, m}| > 1.0 \times \text{MDS}_m$$
     where $\text{MDS} = [0.004, 0.010, 0.012, 0.020]\text{ Hz}$ for Modes 1–4.
3. **Parity Check Negative Control Requirement (Gate 5)**:
   - Gate 5 must execute against frozen Protocol B reference vectors. A mandatory negative control check must verify that perturbing any model coefficient by $\ge 0.001$ causes Gate 5 to strictly `FAIL` ($\max |\Delta| \ge 1.0 \times 10^{-5}$).
4. **Waveform AE Safety Gate Enforcement**:
   - Hold-out FAR $\le 1.50 \times \text{target\_FAR}$ is a strict safety prerequisite for all detectors. A candidate with $\text{FAR} > 1.50\%$ strictly receives `FAIL` (or `REJECT`), regardless of whether $n_{\text{holdout}} < 200$. Small sample size only caps passing models at `PASS_WITH_LIMITS`.

---

## 1. Governance Principles

1. **Human in the Loop**: The calibration engine never silently promotes a model candidate to `ACTIVE`. The engine produces a recommendation and a comprehensive hold-out report; human operator review and explicit approval (`POST /structures/{id}/detectors/{detector_id}/versions/{version}/promote`) are mandatory.
2. **Strict Pre-Registration**: The quantitative thresholds defined herein are frozen prior to running any Stage 6 calibration pipeline. Results may not be used to tune or relax these thresholds post-hoc.
3. **Traceability & Immutability**: Every candidate model artifact must reference an immutable data snapshot hash, git commit hash, exact configuration hash, and diagnostic summary. Mismatched schemas or modified weights invalidate promotion.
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

### Gate 3: Modal Identification Stability
- **Criterion**: For all configured structural modes $m \in \{1, \dots, M\}$:
  - Valid peak identification fraction in training/validation: $\ge 70.0\%$.
  - Peak frequency stability metric: $\ge 0.85$.
  - Post-temperature residual scatter: $\sigma_{\text{resid}, m} \le 2.50 \times \hat{\sigma}_{\text{Huber}, m}$ with no bimodal residual distribution (prevents peak-jumping or non-structural tracking).

### Gate 4: Temporal Residual Drift Neutrality (Slope & 95% Confidence Interval)
- **Criterion**: Linear regression slope of standardized score residuals over elapsed time across the training/validation period must be bounded:
  $$|\hat{\beta}_{\text{time}}| \le 5.0 \times 10^{-4}\text{ / day}$$
  and the 95% confidence interval $[\hat{\beta}_{\text{time}} - t_{0.975} \cdot \text{SE}, \hat{\beta}_{\text{time}} + t_{0.975} \cdot \text{SE}]$ must not exclude zero in a direction exceeding the tolerance limit.
- **Ground**: Replaces the unadjusted p-value ($p > 0.01$) to prevent sample-size artifacts while guaranteeing physical stability over time.

### Gate 5: Parity with Frozen Baseline
- **Criterion**: When evaluated on standardized frozen reference test vectors (synthetic and reference KW51 frames):
  $$\max |\text{score}(M_{\text{cand}}) - \text{score}(M_{\text{frozen}})| < 1.0 \times 10^{-5}$$
- **Ground**: Algorithmic refactoring must never alter numerical detector outputs.

### Gate 6: Champion vs Challenger Gate (Active Model Comparison)
If an active model $M_{\text{active}}$ already exists for the detector and structure:
1. **Hold-Out FAR Constraint**:
   $$\text{FAR}(M_{\text{cand}}, D_{\text{holdout}}) \le \text{FAR}(M_{\text{active}}, D_{\text{holdout}}) + 0.50\%$$
2. **Residual Variance Constraint**:
   $$\text{Var}(\text{Resid}(M_{\text{cand}})) \le 1.10 \times \text{Var}(\text{Resid}(M_{\text{active}}))$$
3. A challenger candidate that degrades performance relative to the incumbent champion cannot be recommended for promotion.

---

## 3. Evaluation Protocol

1. **Split Ordering**: Data is partitioned chronologically into Training (70%), Validation (15%), and Hold-Out (15%). No random shuffling or cross-fold leaking is permitted.
2. **Hold-Out Isolation**: The hold-out block is isolated prior to fitting. Fitting routines (mode refinement, Huber regression, covariance estimation, threshold tuning) must have zero visibility into the hold-out block.
3. **Audit Trail**: Every promotion decision (timestamp, operator ID, candidate version, champion version, hold-out report JSON, justification note) is recorded in `audit_log`.
