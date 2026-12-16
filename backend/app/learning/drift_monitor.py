"""Stage 6 Section G: Operational Drift Monitors & Safe Recalibration Triggering.

Monitors active operational telemetry across four distinct physical & statistical axes:
1. Frequency-vs-temperature relation drift (slope/intercept shifts)
2. Detector novelty score distribution drift (median/tail inflation)
3. Sensor and telemetry data quality drift (packet drop, noise floor)
4. Environmental coverage envelope violations (out-of-bounds temperature)

Implements pre-registered triage states: STABLE, WATCH, REVIEW_RECOMMENDED.
Guarantees the Open-Alert Guard: Baseline recalibration is strictly forbidden
while an unresolved structural WARNING or CRITICAL alert exists.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from scipy import stats
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DetectorVersion, Event, RawChunk, SpectralEstimate, Structure
from app.db.session import bind_tenant_context

logger = logging.getLogger("SHM.DriftMonitor")


class DriftMonitor:
    """Evaluates operational drift and enforces open-alert recalibration guards."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def evaluate_drift(
        self,
        structure_id: str,
        lookback_hours: float = 72.0,
        recent_readings: Optional[Dict[str, Any]] = None,
        active_bundle: Optional[Dict[str, Any]] = None,
        source_mode: str = "live",
        run_namespace: str = "live",
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        """Run full Section G operational drift assessment for a structure."""
        now = datetime.datetime.now(datetime.timezone.utc)
        since_time = now - datetime.timedelta(hours=lookback_hours)
        await bind_tenant_context(self.session, org_id)

        # 1. Fetch active structure and active detector version
        stmt_struct = select(Structure).where(
            Structure.org_id == org_id,
            Structure.structure_id == structure_id,
        )
        res_struct = await self.session.execute(stmt_struct)
        struct = res_struct.scalar_one_or_none()

        if not struct:
            raise ValueError(f"Structure '{structure_id}' not found")

        active_version_name = struct.active_detector_versions.get("spectral_tracking")
        if active_bundle is None:
            active_version = None
            if active_version_name:
                stmt_v = select(DetectorVersion).where(
                    DetectorVersion.org_id == org_id,
                    DetectorVersion.structure_id == structure_id,
                    DetectorVersion.detector_id == "spectral_tracking",
                    DetectorVersion.version == active_version_name,
                )
                res_v = await self.session.execute(stmt_v)
                active_version = res_v.scalar_one_or_none()

            if active_version and active_version.metrics_summary:
                active_bundle = active_version.metrics_summary.get("calibration_bundle")

        # 2. Collect operational data
        # If passed directly (e.g. in test suites or streaming checks), use recent_readings
        if recent_readings is not None:
            temps = np.asarray(recent_readings.get("temperatures", []), dtype=np.float64)
            freqs = np.asarray(recent_readings.get("frequencies", []), dtype=np.float64)
            scores = np.asarray(recent_readings.get("scores", []), dtype=np.float64)
            quality_drop_rate = float(recent_readings.get("drop_rate", 0.0))
        else:
            # Query from DB
            stmt_spec = (
                select(
                    SpectralEstimate.time,
                    SpectralEstimate.temperature_c,
                    SpectralEstimate.frequency_hz,
                    SpectralEstimate.mode_name,
                )
                .where(
                    SpectralEstimate.org_id == org_id,
                    SpectralEstimate.structure_id == structure_id,
                    SpectralEstimate.time >= since_time,
                )
                .order_by(SpectralEstimate.time.asc())
            )
            res_spec = await self.session.execute(stmt_spec)
            rows = res_spec.all()

            if rows:
                time_groups: Dict[datetime.datetime, Dict[str, Any]] = {}
                for t_time, temp_c, freq_hz, mode_name in rows:
                    if temp_c is None or freq_hz is None:
                        continue
                    if t_time not in time_groups:
                        time_groups[t_time] = {"temp": float(temp_c), "freqs": {}}
                    time_groups[t_time]["freqs"][mode_name] = float(freq_hz)

                sorted_times = [t for t in sorted(time_groups.keys()) if "mode_1" in time_groups[t]["freqs"]]
                temps = np.array([time_groups[t]["temp"] for t in sorted_times], dtype=np.float64)
                freqs = np.array([time_groups[t]["freqs"]["mode_1"] for t in sorted_times], dtype=np.float64)
                scores = np.array([], dtype=np.float64)
                quality_drop_rate = 0.0
            else:
                temps = np.array([], dtype=np.float64)
                freqs = np.array([], dtype=np.float64)
                scores = np.array([], dtype=np.float64)
                quality_drop_rate = 0.0

        # Axis A: Frequency-vs-Temperature Relation Check
        freq_temp_status, freq_temp_details = self._check_frequency_temperature_relation(
            temps, freqs, active_bundle
        )

        # Axis B: Score Distribution Drift
        score_status, score_details = self._check_score_distribution(scores, active_bundle)

        # Axis C: Quality Drift
        quality_status, quality_details = self._check_quality_drift(quality_drop_rate)

        # Axis D: Coverage Violations
        coverage_status, coverage_details = self._check_coverage_violations(temps, active_bundle)

        # Aggregate Drift State
        statuses = [freq_temp_status, score_status, quality_status, coverage_status]
        if "REVIEW_RECOMMENDED" in statuses:
            drift_state = "REVIEW_RECOMMENDED"
        elif "WATCH" in statuses:
            drift_state = "WATCH"
        else:
            drift_state = "STABLE"

        # Check Open-Alert Guard for Recalibration
        stmt_alerts = select(func.count(Event.event_id)).where(
            Event.org_id == org_id,
            Event.structure_id == structure_id,
            Event.status == "OPEN",
            Event.severity.in_(["WARNING", "CRITICAL"]),
            Event.type == "STRUCTURAL",
        )
        res_alerts = await self.session.execute(stmt_alerts)
        open_structural_alerts = res_alerts.scalar_one()

        if drift_state == "REVIEW_RECOMMENDED":
            if open_structural_alerts > 0:
                recalibration_recommended = False
                open_alert_blocking = True
                action_recommendation = (
                    f"Recalibration BLOCKED: {open_structural_alerts} open structural alert(s) active. "
                    "Bridge must undergo physical engineering inspection to rule out damage before recalibrating baseline."
                )
            else:
                recalibration_recommended = True
                open_alert_blocking = False
                action_recommendation = (
                    "Recalibration RECOMMENDED: Significant environmental drift observed with 0 open structural alerts. "
                    "Operator review and baseline retraining advised."
                )
        elif drift_state == "WATCH":
            recalibration_recommended = False
            open_alert_blocking = False
            action_recommendation = "WATCH: Mild drift or coverage excursion detected. Continue monitoring."
        else:
            recalibration_recommended = False
            open_alert_blocking = False
            action_recommendation = "STABLE: All operational metrics conform to calibrated baseline."

        # Emit unified Stage 7 ADVISORY alert on REVIEW_RECOMMENDED or clear on STABLE
        if drift_state in ("REVIEW_RECOMMENDED", "STABLE"):
            try:
                from app.alerts.policy import AlertCandidateEvent
                from app.alerts.service import AlertService

                alert_svc = AlertService()
                await alert_svc.ingest_event(
                    self.session,
                    AlertCandidateEvent(
                        org_id=struct.org_id,
                        structure_id=structure_id,
                        structure_name=getattr(struct, "name", structure_id),
                        lifecycle_state=getattr(struct, "lifecycle_state", "LIVE"),
                        detector_state="REVIEW_RECOMMENDED" if drift_state == "REVIEW_RECOMMENDED" else "NORMAL",
                        detector_id="drift_monitor",
                        detector_version=active_version_name,
                        cadence_seconds=86400.0,
                        confirmation_count=1,
                        confirmation_units="evaluations",
                        timestamp=now,
                        evidence_from=since_time,
                        evidence_to=now,
                        alert_subtype="REVIEW_CALIBRATION" if drift_state == "REVIEW_RECOMMENDED" else None,
                        affected_items=["calibration"],
                        coverage_flags={"since": now.isoformat(), "lookback_hours": lookback_hours},
                        summary=action_recommendation,
                        source_mode=source_mode,
                        run_namespace=run_namespace,
                    ),
                )
            except Exception as exc:
                logger.debug("DriftMonitor alert emission skipped/failed for %s: %s", structure_id, exc)

        return {
            "structure_id": structure_id,
            "active_version": active_version_name,
            "drift_state": drift_state,
            "recalibration_recommended": recalibration_recommended,
            "open_alert_blocking_recalibration": open_alert_blocking,
            "open_structural_alerts_count": open_structural_alerts,
            "action_recommendation": action_recommendation,
            "monitors": {
                "frequency_temp_relation": {
                    "status": freq_temp_status,
                    "details": freq_temp_details,
                },
                "score_distribution": {
                    "status": score_status,
                    "details": score_details,
                },
                "quality_drift": {
                    "status": quality_status,
                    "details": quality_details,
                },
                "coverage_violations": {
                    "status": coverage_status,
                    "details": coverage_details,
                },
            },
            "timestamp": now.isoformat(),
        }

    def _check_frequency_temperature_relation(
        self,
        temps: np.ndarray,
        freqs: np.ndarray,
        active_bundle: Optional[Dict[str, Any]],
    ) -> Tuple[str, Dict[str, Any]]:
        """Axis A: Detect slope or baseline shift in frequency vs temperature."""
        if len(temps) < 10 or not active_bundle:
            return "STABLE", {"reason": "Insufficient samples or no active baseline", "sample_count": len(temps)}

        # Baseline expected slope
        models = active_bundle.get("temperature_models", [])
        if not models:
            return "STABLE", {"reason": "No temperature models in active bundle"}

        base_coef = models[0].get("coef", [-0.00045])[0]
        base_intercept = models[0].get("intercept", 0.515)

        # Operational linear fit
        res = stats.linregress(temps, freqs)
        oper_slope = float(res.slope)
        oper_intercept = float(res.intercept)

        slope_delta = abs(oper_slope - base_coef)
        intercept_delta = abs(oper_intercept - base_intercept)

        # Thresholds: slope change > 0.0003 Hz/C or intercept shift > 0.02 Hz triggers REVIEW
        if slope_delta > 0.0003 or intercept_delta > 0.025:
            status = "REVIEW_RECOMMENDED"
            msg = f"Significant relation change detected: slope delta = {slope_delta:.6f} Hz/C, intercept delta = {intercept_delta:.4f} Hz"
        elif slope_delta > 0.00015 or intercept_delta > 0.012:
            status = "WATCH"
            msg = f"Moderate relation deviation: slope delta = {slope_delta:.6f} Hz/C"
        else:
            status = "STABLE"
            msg = "Frequency-temperature relationship matches calibrated baseline."

        return status, {
            "message": msg,
            "baseline_slope": round(float(base_coef), 6),
            "operational_slope": round(oper_slope, 6),
            "slope_delta": round(slope_delta, 6),
            "baseline_intercept": round(float(base_intercept), 4),
            "operational_intercept": round(oper_intercept, 4),
            "intercept_delta": round(intercept_delta, 4),
            "sample_count": len(temps),
        }

    def _check_score_distribution(
        self,
        scores: np.ndarray,
        active_bundle: Optional[Dict[str, Any]],
    ) -> Tuple[str, Dict[str, Any]]:
        """Axis B: Detect anomalous inflation in detector score distribution."""
        if len(scores) < 10 or not active_bundle:
            return "STABLE", {"reason": "Insufficient score samples", "sample_count": len(scores)}

        tau = float(active_bundle.get("operating_threshold", 25.0))
        median_score = float(np.median(scores))
        p90_score = float(np.percentile(scores, 90))
        exceedance_rate = float(np.mean(scores > tau))

        if exceedance_rate > 0.05 or p90_score > tau:
            status = "REVIEW_RECOMMENDED"
            msg = f"Severe score inflation: exceedance rate {exceedance_rate * 100:.1f}% exceeds 5% threshold"
        elif exceedance_rate > 0.02 or p90_score > (0.75 * tau):
            status = "WATCH"
            msg = f"Elevated score distribution: 90th percentile {p90_score:.2f} approaching tau ({tau:.2f})"
        else:
            status = "STABLE"
            msg = "Score distribution stationary."

        return status, {
            "message": msg,
            "median_score": round(median_score, 3),
            "p90_score": round(p90_score, 3),
            "operating_threshold_tau": round(tau, 3),
            "exceedance_rate": round(exceedance_rate, 4),
        }

    def _check_quality_drift(self, drop_rate: float) -> Tuple[str, Dict[str, Any]]:
        """Axis C: Detect data quality, packet loss, and missing chunk drift."""
        if drop_rate > 0.15:
            status = "REVIEW_RECOMMENDED"
            msg = f"Critical quality degradation: packet drop rate {drop_rate * 100:.1f}% > 15%"
        elif drop_rate > 0.05:
            status = "WATCH"
            msg = f"Elevated packet drop rate: {drop_rate * 100:.1f}% > 5%"
        else:
            status = "STABLE"
            msg = f"Data quality normal: packet drop rate {drop_rate * 100:.1f}%"

        return status, {"drop_rate": round(drop_rate, 4), "message": msg}

    def _check_coverage_violations(
        self,
        temps: np.ndarray,
        active_bundle: Optional[Dict[str, Any]],
    ) -> Tuple[str, Dict[str, Any]]:
        """Axis D: Detect out-of-coverage temperature conditions."""
        if len(temps) == 0 or not active_bundle:
            return "STABLE", {"reason": "No temperature readings available"}

        coverage = active_bundle.get("coverage", {})
        t_min_cal = float(coverage.get("t_min_c", -5.0))
        t_max_cal = float(coverage.get("t_max_c", 25.0))
        hinge_fitted = bool(coverage.get("hinge_fitted", True))

        t_min_obs = float(np.min(temps))
        t_max_obs = float(np.max(temps))

        below_min = float(np.mean(temps < t_min_cal))
        above_max = float(np.mean(temps > t_max_cal))
        total_violation_rate = below_min + above_max

        # Severe: over 20% of readings outside calibrated envelope
        if total_violation_rate > 0.20:
            status = "REVIEW_RECOMMENDED"
            msg = (
                f"Severe coverage violation ({total_violation_rate * 100:.1f}% out of bounds). "
                f"Observed: [{t_min_obs:.1f} C, {t_max_obs:.1f} C], Calibrated: [{t_min_cal:.1f} C, {t_max_cal:.1f} C]"
            )
        elif total_violation_rate > 0.05 or (not hinge_fitted and t_min_obs < 0.0):
            status = "WATCH"
            msg = (
                f"Operational conditions expanding beyond calibrated range ({total_violation_rate * 100:.1f}%). "
                f"Observed min {t_min_obs:.1f} C vs calibrated min {t_min_cal:.1f} C"
            )
        else:
            status = "STABLE"
            msg = f"All temperatures within calibrated envelope [{t_min_cal:.1f} C, {t_max_cal:.1f} C]."

        return status, {
            "message": msg,
            "calibrated_range": [round(t_min_cal, 1), round(t_max_cal, 1)],
            "observed_range": [round(t_min_obs, 1), round(t_max_obs, 1)],
            "violation_rate": round(total_violation_rate, 4),
            "hinge_fitted": hinge_fitted,
        }
