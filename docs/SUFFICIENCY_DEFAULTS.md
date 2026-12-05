# Learning Phase Sufficiency Defaults & Empirical Evidence (`SUFFICIENCY_DEFAULTS.md`)

**Date**: 2026-11-28  
**Applicability**: Pre-calibration data sufficiency auditing for civil structures.  
**Evidence Corpus**: KW51 Railway Bridge multi-season continuous and scheduled dataset (Oct 2018 – Aug 2019), Z24 benchmark.

---

## 1. Sufficiency Criteria Matrix

| Criterion ID | Criterion Name | Scheduled Mode Default | Continuous Mode Default | Evidence Base / Grounding |
| :--- | :--- | :--- | :--- | :--- |
| **CRIT-1** | Healthy Data Quantity | $\ge 200$ recordings ($> 16.0$ recorded hours) | $\ge 336.0$ healthy hours ($14.0$ days) | **KW51 Protocol B**: $n = 343$ training files ($28.6$ recorded hours) yielded stable covariance conditioning ($\kappa < 10^4$). $16$ recorded hours is the empirical threshold preventing ill-conditioned covariance inversion. |
| **CRIT-2** | Calendar Span | $\ge 30$ calendar days | $\ge 30$ calendar days | **Synoptic Meteorological Cycles**: Captures at least 4 synoptic weather fronts, weekday/weekend traffic variance, and day/night diurnal variations. |
| **CRIT-3** | Per-Sensor Usability | $\ge 90.0\%$ usable time | $\ge 90.0\%$ usable time | **KW51 Sensor Audit**: Observed channel fault/dropout rate was $< 2.0\%$ under normal operation. A $90\%$ threshold accommodates intermittent network packet loss while detecting failing instrumentation. |
| **CRIT-4A** | Temperature Span | $\ge 15.0^\circ\text{C}$ range | $\ge 15.0^\circ\text{C}$ range | **KW51 Thermal Audit**: Baseline Oct–Dec 2018 spanned $-3.2^\circ\text{C}$ to $+21.5^\circ\text{C}$ ($\Delta T = 24.7^\circ\text{C}$). A $15.0^\circ\text{C}$ range provides sufficient leverage for linear slope estimation ($\sigma_{\beta} < 0.0003$). |
| **CRIT-4B** | Temperature Bin Density | $\ge 4.0\text{ h}$ per $2.0^\circ\text{C}$ bin across central range | $\ge 4.0\text{ h}$ per $2.0^\circ\text{C}$ bin across central range | Prevents isolated single-point leverage spikes from dominating Huber loss minimization. |
| **CRIT-4C** | Sub-Zero Freezing Region | $\ge 24.0\text{ h}$ at $T \le 0^\circ\text{C}$ (if `freezing_expected=True`) | $\ge 24.0\text{ h}$ at $T \le 0^\circ\text{C}$ (if `freezing_expected=True`) | **KW51 Winter Freezing**: Without sub-zero data, unhinged linear fits incur $7.94\%$ winter FAR. Fitting the piecewise hinge requires $\ge 24\text{ h}$ sub-zero. If unfulfilled, hinge is marked `NOT_FITTED` and $T < 0^\circ\text{C}$ triggers `LOW_CONFIDENCE`. |
| **CRIT-5A** | Mode Peak Fraction | $\ge 70.0\%$ valid peak fraction | $\ge 70.0\%$ valid peak fraction | **KW51 Modal Validation**: Baseline Oct–Dec had $> 78\%$ valid mode detections. January winter had $65.95\%$ due to amplitude/traffic dampening. $70\%$ ensures reliable identification. |
| **CRIT-5B** | Mode Residual Scatter (`[POST-HOC]` Amendment 2) | Relative residual scatter $\frac{\sigma_{\text{resid}}}{\mu} \le 1.50\%$ | Relative residual scatter $\le 1.50\%$ | **Tied to KW51 Retrofit Shift (`[POST-HOC]` relative to `6bafc4c`)**: Mode 1 shifted by $-0.87\%$ ($-0.00445\text{ Hz}$ from added steel mass/modification). Pre-registered Round 3 Gate 7 adds empirical MDS $\delta_{80\%}$ sweep directly. |
| **CRIT-5C** | Peak-Jumping Guard | Residual scatter $\sigma_{\text{resid}} \le 2.5\times \hat{\sigma}_{\text{Huber}}$ | Residual scatter $\sigma_{\text{resid}} \le 2.5\times \hat{\sigma}_{\text{Huber}}$ | **KW51 Mode 1 Scatter Reconciliation**: Full 4-month Oct–Jan baseline ($401$ valid recs) has Mode 1 $\sigma = 0.00604\text{ Hz}$ (January alone $122$ recs: $0.00461\text{ Hz}$). Multimodal spread indicates mode-jumping to non-structural peaks. |
| **CRIT-6** | Diurnal / Traffic Split | Day $\ge 30\%$, Night $\ge 30\%$ | Day $\ge 30\%$, Night $\ge 30\%$ | Unvalidated default. Prevents calibrating exclusively on quiet overnight periods or exclusively on rush-hour traffic. |
| **CRIT-7** | Contamination Gate | 0 open `CRITICAL` events; 0 `DRIFTING` periods; 0 unreviewed exclusions | 0 open `CRITICAL` events; 0 `DRIFTING` periods; 0 unreviewed exclusions | Ensures abnormal states, ongoing structural degradation, sensor re-cabling, or maintenance activities are never incorporated into baseline weights. |

---

## 2. Estimation Methodology for Remaining Learning Duration

1. The monitor **never** outputs an arbitrary fixed day count (e.g., "14 days remaining").
2. **Deficiency Diagnosis**:
   - The monitor evaluates deficits across each axis: volume deficit (hours remaining), sensor downtime deficit, and missing temperature bins.
3. **Projection Model**:
   - If only data volume is lacking:
     $$\text{Estimated Time Remaining} = \frac{\text{Required Hours} - \text{Accumulated Hours}}{\text{Mean Ingestion Rate (hours/day)}}$$
   - If temperature coverage is lacking:
     The monitor identifies unpopulated temperature bins (e.g. $[20^\circ\text{C}, 24^\circ\text{C}]$) and compares against rolling 7-day ambient forecast/trends. If ambient temperatures are outside the required bins, the monitor outputs:
     `"DEFICIENT_TEMPERATURE_SPAN: Need 4.0h in [18-20C, 20-22C]. Seasonal progression required."`
