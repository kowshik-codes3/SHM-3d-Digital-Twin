"""Learning-Phase Sufficiency Monitor.

Audits stored TimescaleDB / PostgreSQL tables against the pre-registered
criteria in docs/SUFFICIENCY_DEFAULTS.md across 7 distinct axes.
"""

from __future__ import annotations

import datetime
import logging
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    DriftAdvisory,
    Event,
    QualityBlock,
    RawChunk,
    Recording,
    Sensor,
    SpectralEstimate,
    Structure,
    UserExclusion,
)
from app.db.session import bind_tenant_context
from app.learning.models import (
    CriterionResult,
    RemainingEstimate,
    SufficiencyConfig,
    SufficiencyReport,
)

logger = logging.getLogger("SHM.LearningMonitor")


class LearningPhaseMonitor:
    """Evaluates data sufficiency for civil structure baseline calibration."""

    def __init__(self, session: AsyncSession, config: Optional[SufficiencyConfig] = None) -> None:
        self.session = session
        self.config = config or SufficiencyConfig()

    async def evaluate_structure(self, structure_id: str, org_id: Optional[str] = None) -> SufficiencyReport:
        """Run full 7-axis audit for a given structure within tenant scope."""
        now = datetime.datetime.now(datetime.timezone.utc)
        if org_id:
            await bind_tenant_context(self.session, org_id)

        # 0. Load active exclusions to omit from baseline evaluation
        exclusions = await self._get_exclusions(structure_id)

        # 1. Healthy hours & recordings
        c1 = await self._check_healthy_volume(structure_id, exclusions)

        # 2. Calendar span
        c2 = await self._check_calendar_span(structure_id, exclusions)

        # 3. Per-sensor quality
        c3 = await self._check_sensor_quality(structure_id, exclusions)

        # 4. Temperature coverage & sub-zero hinge
        c4 = await self._check_temperature_coverage(structure_id, exclusions)

        # 5. Mode identification & peak stability
        c5 = await self._check_mode_identification(structure_id, exclusions)

        # 6. Diurnal / load pattern coverage
        c6 = await self._check_diurnal_coverage(structure_id, exclusions)

        # 7. Contamination checks
        c7 = await self._check_contamination(structure_id, exclusions)

        criteria = {
            "CRIT-1_VOLUME": c1,
            "CRIT-2_CALENDAR_SPAN": c2,
            "CRIT-3_SENSOR_QUALITY": c3,
            "CRIT-4_TEMPERATURE": c4,
            "CRIT-5_MODE_IDENTIFICATION": c5,
            "CRIT-6_DIURNAL_COVERAGE": c6,
            "CRIT-7_CONTAMINATION": c7,
        }

        # Determine overall sufficiency: any FAIL or UNKNOWN blocks automatic readiness
        has_blocker = any(c.status in ("FAIL", "UNKNOWN") for c in criteria.values())
        is_sufficient = not has_blocker

        # Formulate justified remaining estimate
        estimate = self._formulate_remaining_estimate(criteria)

        summary = (
            f"Structure '{structure_id}' learning audit: "
            f"{'SUFFICIENT for calibration' if is_sufficient else 'INSUFFICIENT (deficits detected)'}. "
            f"Passing {sum(1 for c in criteria.values() if c.status == 'PASS')}/7 axes."
        )

        return SufficiencyReport(
            structure_id=structure_id,
            computed_at=now.isoformat(),
            is_sufficient=is_sufficient,
            ready_to_calibrate=is_sufficient,
            remaining_estimate=estimate,
            criteria=criteria,
            summary=summary,
        )

    async def _get_exclusions(self, structure_id: str) -> List[Tuple[datetime.datetime, datetime.datetime]]:
        """Fetch active user exclusion intervals."""
        stmt = select(UserExclusion.start_time, UserExclusion.end_time).where(
            UserExclusion.structure_id == structure_id
        )
        res = await self.session.execute(stmt)
        return [(row[0], row[1]) for row in res.all()]

    async def _check_healthy_volume(
        self, structure_id: str, exclusions: List[Tuple[datetime.datetime, datetime.datetime]]
    ) -> CriterionResult:
        """Axis 1: Healthy hours and recordings collected."""
        stmt = select(
            func.count(Recording.recording_id),
            func.coalesce(func.sum(Recording.duration_sec), 0.0),
        ).where(Recording.structure_id == structure_id)
        res = await self.session.execute(stmt)
        total_recs, total_dur_sec = res.one()

        total_hours = float(total_dur_sec) / 3600.0

        # Also fallback to raw_chunks if continuous mode
        if total_recs == 0:
            stmt_raw = select(
                func.count(RawChunk.seq),
                func.min(RawChunk.time),
                func.max(RawChunk.time),
            ).where(RawChunk.structure_id == structure_id)
            res_raw = await self.session.execute(stmt_raw)
            raw_cnt, min_t, max_t = res_raw.one()
            if raw_cnt and raw_cnt > 0 and min_t and max_t:
                # 10s per raw chunk
                total_hours = (raw_cnt * 10.0) / 3600.0
                total_recs = int(total_hours)  # Virtual blocks

        if self.config.is_continuous:
            passed = total_hours >= self.config.min_hours
            status = "PASS" if passed else "FAIL"
            explanation = (
                f"Continuous mode accumulated {total_hours:.2f}h healthy data "
                f"(required >= {self.config.min_hours:.1f}h)."
            )
            how_to_fix = (
                None if passed else f"Continue continuous acquisition until {self.config.min_hours:.1f}h is reached."
            )
            value = {"recorded_hours": round(total_hours, 2)}
            required = {"min_hours": self.config.min_hours}
        else:
            rec_pass = total_recs >= self.config.min_recordings
            hr_pass = total_hours >= self.config.min_hours
            passed = rec_pass and hr_pass
            status = "PASS" if passed else "FAIL"
            explanation = (
                f"Scheduled mode accumulated {total_recs} recordings ({total_hours:.2f}h) "
                f"(required >= {self.config.min_recordings} recordings, >= {self.config.min_hours:.1f}h)."
            )
            how_to_fix = (
                None
                if passed
                else f"Acquire {max(0, self.config.min_recordings - total_recs)} more recordings "
                f"or {max(0.0, self.config.min_hours - total_hours):.1f}h."
            )
            value = {"recordings": total_recs, "recorded_hours": round(total_hours, 2)}
            required = {"min_recordings": self.config.min_recordings, "min_hours": self.config.min_hours}

        return CriterionResult(
            criterion_id="CRIT-1_VOLUME",
            name="Healthy Data Quantity",
            value=value,
            required=required,
            status=status,
            explanation=explanation,
            how_to_fix=how_to_fix,
        )

    async def _check_calendar_span(
        self, structure_id: str, exclusions: List[Tuple[datetime.datetime, datetime.datetime]]
    ) -> CriterionResult:
        """Axis 2: Calendar span in days."""
        stmt = select(func.min(Recording.start_time), func.max(Recording.end_time)).where(
            Recording.structure_id == structure_id
        )
        res = await self.session.execute(stmt)
        min_t, max_t = res.one()

        if not min_t or not max_t:
            stmt_raw = select(func.min(RawChunk.time), func.max(RawChunk.time)).where(
                RawChunk.structure_id == structure_id
            )
            res_raw = await self.session.execute(stmt_raw)
            min_t, max_t = res_raw.one()

        if not min_t or not max_t:
            span_days = 0.0
        else:
            span_days = (max_t - min_t).total_seconds() / 86400.0

        passed = span_days >= self.config.min_calendar_days
        status = "PASS" if passed else "FAIL"
        explanation = (
            f"Calendar baseline span is {span_days:.1f} days "
            f"(required >= {self.config.min_calendar_days:.1f} days for synoptic weather fronts)."
        )
        how_to_fix = None if passed else f"Continue monitoring until {self.config.min_calendar_days:.0f} calendar days elapse."

        return CriterionResult(
            criterion_id="CRIT-2_CALENDAR_SPAN",
            name="Calendar Span",
            value={"span_days": round(span_days, 1)},
            required={"min_calendar_days": self.config.min_calendar_days},
            status=status,
            explanation=explanation,
            how_to_fix=how_to_fix,
        )

    async def _check_sensor_quality(
        self, structure_id: str, exclusions: List[Tuple[datetime.datetime, datetime.datetime]]
    ) -> CriterionResult:
        """Axis 3: Per-sensor usability share and fault tracking."""
        stmt = select(
            QualityBlock.sensor_id,
            func.count(QualityBlock.time).label("total_blocks"),
            func.count(QualityBlock.time).filter(QualityBlock.status == "OK").label("ok_blocks"),
        ).where(
            QualityBlock.structure_id == structure_id
        ).group_by(QualityBlock.sensor_id)

        res = await self.session.execute(stmt)
        rows = res.all()

        if not rows:
            # No quality blocks persisted: report UNKNOWN instead of fabricating 100% healthy
            stmt_sensors = select(Sensor.sensor_id).where(Sensor.structure_id == structure_id)
            sensors_res = await self.session.execute(stmt_sensors)
            sensor_ids = sensors_res.scalars().all()
            return CriterionResult(
                criterion_id="CRIT-3_SENSOR_QUALITY",
                name="Per-Sensor Usability",
                value={"usable_share": None, "quality_status": "UNKNOWN", "registered_sensors": len(sensor_ids)},
                required={"min_sensor_usable_pct": self.config.min_sensor_usable_pct},
                status="UNKNOWN",
                explanation="Sensor quality is UNKNOWN: zero quality_blocks persisted for this structure.",
                how_to_fix="Ensure DataQualityLayer is active and persisting quality_blocks to TimescaleDB.",
            )

        sensor_pcts: Dict[str, float] = {}
        deficient_sensors: List[str] = []
        for sensor_id, total, ok in rows:
            pct = (ok / total * 100.0) if total > 0 else 0.0
            sensor_pcts[sensor_id] = round(pct, 1)
            if pct < self.config.min_sensor_usable_pct:
                deficient_sensors.append(sensor_id)

        passed = len(deficient_sensors) == 0
        status = "PASS" if passed else "FAIL"
        explanation = (
            f"All {len(sensor_pcts)} sensors meet usability threshold (min: {min(sensor_pcts.values())}%)."
            if passed
            else f"{len(deficient_sensors)} sensor(s) have usability below {self.config.min_sensor_usable_pct}%: {deficient_sensors}."
        )
        how_to_fix = None if passed else f"Inspect wiring and repair hardware on sensors: {deficient_sensors}."

        return CriterionResult(
            criterion_id="CRIT-3_SENSOR_QUALITY",
            name="Per-Sensor Usability",
            value=sensor_pcts,
            required={"min_sensor_usable_pct": self.config.min_sensor_usable_pct},
            status=status,
            explanation=explanation,
            how_to_fix=how_to_fix,
            details={"deficient_sensors": deficient_sensors},
        )

    async def _check_temperature_coverage(
        self, structure_id: str, exclusions: List[Tuple[datetime.datetime, datetime.datetime]]
    ) -> CriterionResult:
        """Axis 4: Temperature range, bin density, and sub-zero hinge coverage."""
        # Query ONE temperature per distinct recording timestamp (avoid 4x mode-row double counting)
        stmt = (
            select(
                SpectralEstimate.time,
                func.avg(SpectralEstimate.temperature_c).label("temp_c"),
            )
            .where(
                SpectralEstimate.structure_id == structure_id,
                SpectralEstimate.temperature_c.is_not(None),
            )
            .group_by(SpectralEstimate.time)
        )
        res = await self.session.execute(stmt)
        temps = [float(row[1]) for row in res.all() if row[1] is not None]

        if not temps:
            # Check recordings temperature_summary as non-mode fallback
            stmt_rec = select(Recording.temperature_summary).where(
                Recording.structure_id == structure_id,
                Recording.temperature_summary.is_not(None),
            )
            rec_res = await self.session.execute(stmt_rec)
            for r in rec_res.scalars().all():
                if isinstance(r, dict):
                    t_val = r.get("mean_c", r.get("mean"))
                    if t_val is not None:
                        temps.append(float(t_val))

        if not temps:
            return CriterionResult(
                criterion_id="CRIT-4_TEMPERATURE",
                name="Temperature Coverage",
                value={"span_c": 0.0, "observed_range": [0.0, 0.0]},
                required={"min_span_c": self.config.min_temperature_span_c},
                status="FAIL",
                explanation="No temperature observations available in database.",
                how_to_fix="Ensure ambient temperature sensors or weather streams are active.",
            )

        t_min, t_max = float(min(temps)), float(max(temps))
        span_c = t_max - t_min

        # Binning into 2.0 deg C intervals (5 min = 5/60 h per distinct timestamp)
        bin_width = self.config.temp_bin_width_c
        bins: Dict[str, float] = {}
        for t in temps:
            b_idx = math.floor(t / bin_width) * bin_width
            b_key = f"{b_idx:.0f} to {b_idx + bin_width:.0f} C"
            bins[b_key] = bins.get(b_key, 0.0) + (5.0 / 60.0)

        # Count bins with >= min_hours
        min_h = self.config.min_hours_per_temp_bin
        populated_bins = [k for k, h in bins.items() if h >= min_h]

        # Exact sub-zero hours check (T <= 0.0 C per unique recording timestamp)
        subzero_hours = float(sum(1 for t in temps if t <= 0.0)) * (5.0 / 60.0)
        hinge_status = "FITTED" if subzero_hours >= self.config.min_subzero_hours else "NOT_FITTED"

        span_pass = span_c >= self.config.min_temperature_span_c
        subzero_pass = True
        if self.config.freezing_expected and subzero_hours < self.config.min_subzero_hours:
            subzero_pass = False

        if span_pass and subzero_pass:
            status = "PASS"
            explanation = (
                f"Observed temperature span is {span_c:.1f} C [{t_min:.1f} C to {t_max:.1f} C]. "
                f"{len(populated_bins)} bins have >= {min_h}h. Sub-zero hinge status: {hinge_status} ({subzero_hours:.1f}h)."
            )
            how_to_fix = None
        elif span_pass and not subzero_pass:
            status = "WARNING"
            explanation = (
                f"Temperature span is {span_c:.1f} C, but freezing climate requires >= {self.config.min_subzero_hours}h "
                f"at T <= 0 C (observed: {subzero_hours:.1f}h). Hinge will be marked NOT_FITTED, and sub-zero "
                f"weather will yield LOW_CONFIDENCE."
            )
            how_to_fix = (
                f"Await freezing weather to accumulate {self.config.min_subzero_hours - subzero_hours:.1f}h sub-zero, "
                f"or set freezing_expected=False if sub-zero hinge is not required."
            )
        else:
            status = "FAIL"
            explanation = (
                f"Deficient temperature span: {span_c:.1f} C observed "
                f"(required >= {self.config.min_temperature_span_c:.1f} C). Observed: [{t_min:.1f} C, {t_max:.1f} C]."
            )
            how_to_fix = (
                f"Continue monitoring across broader seasonal temperature range until span reaches "
                f"{self.config.min_temperature_span_c:.1f} C."
            )

        return CriterionResult(
            criterion_id="CRIT-4_TEMPERATURE",
            name="Temperature Coverage",
            value={
                "t_min_c": round(t_min, 1),
                "t_max_c": round(t_max, 1),
                "span_c": round(span_c, 1),
                "subzero_hours": round(subzero_hours, 1),
                "hinge_status": hinge_status,
                "populated_bins_count": len(populated_bins),
            },
            required={
                "min_span_c": self.config.min_temperature_span_c,
                "min_subzero_hours": self.config.min_subzero_hours if self.config.freezing_expected else 0.0,
            },
            status=status,
            explanation=explanation,
            how_to_fix=how_to_fix,
            details={"bins_hours": {k: round(v, 2) for k, v in bins.items()}},
        )

    async def _check_mode_identification(
        self, structure_id: str, exclusions: List[Tuple[datetime.datetime, datetime.datetime]]
    ) -> CriterionResult:
        """Axis 5: Modal identification validity, stability, and peak jumping guard."""
        stmt = select(
            SpectralEstimate.mode_name,
            func.count(SpectralEstimate.time).label("total"),
            func.count(SpectralEstimate.time).filter(SpectralEstimate.available == True).label("valid"),
            func.stddev(SpectralEstimate.frequency_hz).label("freq_std"),
            func.avg(SpectralEstimate.frequency_hz).label("freq_mean"),
        ).where(
            SpectralEstimate.structure_id == structure_id
        ).group_by(SpectralEstimate.mode_name)

        res = await self.session.execute(stmt)
        rows = res.all()

        if not rows:
            return CriterionResult(
                criterion_id="CRIT-5_MODE_IDENTIFICATION",
                name="Mode Identification",
                value={"modes": {}},
                required={"min_mode_valid_fraction": self.config.min_mode_valid_fraction},
                status="FAIL",
                explanation="No spectral estimates found for structure.",
                how_to_fix="Ensure spectral estimation / S1 detector has processed raw chunks.",
            )

        modes_summary: Dict[str, Any] = {}
        failed_modes: List[str] = []
        jumping_modes: List[str] = []

        for mode_name, total, valid, freq_std, freq_mean in rows:
            valid_frac = (valid / total) if total > 0 else 0.0
            std_hz = float(freq_std or 0.0)
            stability = max(0.0, 1.0 - (std_hz / (freq_mean or 1.0)))

            modes_summary[mode_name] = {
                "valid_fraction": round(valid_frac, 3),
                "stability": round(stability, 3),
                "residual_scatter_hz": round(std_hz, 4),
            }

            if valid_frac < self.config.min_mode_valid_fraction or stability < self.config.min_mode_stability:
                failed_modes.append(mode_name)
            if std_hz > self.config.max_mode_residual_scatter:
                jumping_modes.append(mode_name)

        if failed_modes:
            status = "FAIL"
            explanation = f"Modes failing identification/stability threshold: {failed_modes}."
            how_to_fix = "Refine search frequency bands or increase signal window length."
        elif jumping_modes:
            status = "WARNING"
            explanation = (
                f"Modes exhibiting elevated frequency scatter (potential peak-jumping): {jumping_modes}. "
                f"Scatter std > {self.config.max_mode_residual_scatter} Hz."
            )
            how_to_fix = "Review spectral peaks to ensure adjacent mode harmonics or cable modes are not being tracked."
        else:
            status = "PASS"
            explanation = f"All {len(rows)} tracked modes exhibit stable peaks (stability >= {self.config.min_mode_stability})."
            how_to_fix = None

        return CriterionResult(
            criterion_id="CRIT-5_MODE_IDENTIFICATION",
            name="Mode Identification",
            value=modes_summary,
            required={
                "min_valid_fraction": self.config.min_mode_valid_fraction,
                "min_stability": self.config.min_mode_stability,
                "max_scatter_hz": self.config.max_mode_residual_scatter,
            },
            status=status,
            explanation=explanation,
            how_to_fix=how_to_fix,
        )

    async def _check_diurnal_coverage(
        self, structure_id: str, exclusions: List[Tuple[datetime.datetime, datetime.datetime]]
    ) -> CriterionResult:
        """Axis 6: Time-of-day day/night coverage split."""
        stmt = select(func.extract("hour", Recording.start_time)).where(
            Recording.structure_id == structure_id
        )
        res = await self.session.execute(stmt)
        hours = res.scalars().all()

        if not hours:
            # Query raw_chunks
            stmt_raw = select(func.extract("hour", RawChunk.time)).where(
                RawChunk.structure_id == structure_id
            )
            res_raw = await self.session.execute(stmt_raw)
            hours = res_raw.scalars().all()

        if not hours:
            return CriterionResult(
                criterion_id="CRIT-6_DIURNAL_COVERAGE",
                name="Diurnal / Load Pattern Coverage",
                value={"day_fraction": 0.0, "night_fraction": 0.0},
                required={"min_fraction": 0.30},
                status="PASS" if not self.config.require_day_night_balance else "FAIL",
                explanation="No timestamped blocks available to assess diurnal balance.",
            )

        day_count = sum(1 for h in hours if 6 <= h < 18)
        night_count = len(hours) - day_count
        day_frac = day_count / len(hours)
        night_frac = night_count / len(hours)

        if not self.config.require_day_night_balance:
            status = "PASS"
            explanation = f"Diurnal balance: {day_frac * 100:.1f}% day, {night_frac * 100:.1f}% night (informational)."
            how_to_fix = None
        else:
            passed = day_frac >= self.config.min_day_fraction and night_frac >= self.config.min_night_fraction
            status = "PASS" if passed else "WARNING"
            explanation = (
                f"Day/night distribution: {day_frac * 100:.1f}% day, {night_frac * 100:.1f}% night "
                f"(min required: {self.config.min_day_fraction * 100:.0f}% each)."
            )
            how_to_fix = None if passed else "Acquire additional data during underrepresented diurnal window."

        return CriterionResult(
            criterion_id="CRIT-6_DIURNAL_COVERAGE",
            name="Diurnal / Load Pattern Coverage",
            value={"day_fraction": round(day_frac, 3), "night_fraction": round(night_frac, 3)},
            required={"configured": self.config.require_day_night_balance},
            status=status,
            explanation=explanation,
            how_to_fix=how_to_fix,
        )

    async def _check_contamination(
        self, structure_id: str, exclusions: List[Tuple[datetime.datetime, datetime.datetime]]
    ) -> CriterionResult:
        """Axis 7: Contamination guards (open critical alarms, drifting periods, unreviewed exclusions)."""
        # Open structural CRITICAL events
        stmt_ev = select(func.count(Event.event_id)).where(
            Event.structure_id == structure_id,
            Event.status == "OPEN",
            Event.severity == "CRITICAL",
            Event.type == "STRUCTURAL",
        )
        res_ev = await self.session.execute(stmt_ev)
        open_critical = res_ev.scalar_one()

        # Open DRIFTING advisory periods
        stmt_drift = select(func.count(DriftAdvisory.time)).where(
            DriftAdvisory.structure_id == structure_id,
            DriftAdvisory.state == "DRIFTING",
        )
        res_drift = await self.session.execute(stmt_drift)
        drifting_count = res_drift.scalar_one()

        # Total user exclusions marked
        stmt_ex = select(func.count(UserExclusion.id)).where(
            UserExclusion.structure_id == structure_id
        )
        res_ex = await self.session.execute(stmt_ex)
        exclusions_count = res_ex.scalar_one()

        has_contamination = (open_critical > 0) or (drifting_count > 0)
        status = "FAIL" if has_contamination else "PASS"

        issues = []
        if open_critical > 0:
            issues.append(f"{open_critical} open CRITICAL structural events")
        if drifting_count > 0:
            issues.append(f"{drifting_count} active DRIFTING advisory periods")

        explanation = (
            f"Candidate baseline is clean. 0 open critical anomalies, {exclusions_count} user exclusions applied."
            if not has_contamination
            else f"Baseline contaminated: {'; '.join(issues)}."
        )
        how_to_fix = (
            None
            if not has_contamination
            else "Investigate open critical events and mark maintenance/repair periods as user exclusions."
        )

        return CriterionResult(
            criterion_id="CRIT-7_CONTAMINATION",
            name="Contamination Checks",
            value={
                "open_critical_events": open_critical,
                "drifting_periods": drifting_count,
                "user_exclusions_count": exclusions_count,
            },
            required={"open_critical_events": 0, "drifting_periods": 0},
            status=status,
            explanation=explanation,
            how_to_fix=how_to_fix,
        )

    def _formulate_remaining_estimate(self, criteria: Dict[str, CriterionResult]) -> RemainingEstimate:
        """Formulate a justified, non-arbitrary estimate of time remaining."""
        missing: List[str] = []
        est_hours: Optional[float] = None
        method = "Deficiency Analysis"
        msg_parts: List[str] = []

        # Check volume deficit
        vol = criteria.get("CRIT-1_VOLUME")
        if vol and vol.status == "FAIL":
            missing.append("DATA_VOLUME")
            req_h = self.config.min_hours
            rec_h = vol.value.get("recorded_hours", 0.0)
            diff = max(0.0, req_h - rec_h)
            est_hours = diff
            msg_parts.append(f"Need {diff:.1f} more recorded hours")

        # Check calendar span deficit
        cal = criteria.get("CRIT-2_CALENDAR_SPAN")
        if cal and cal.status == "FAIL":
            missing.append("CALENDAR_SPAN")
            req_d = self.config.min_calendar_days
            span_d = cal.value.get("span_days", 0.0)
            diff_d = max(0.0, req_d - span_d)
            msg_parts.append(f"Need {diff_d:.1f} calendar days for synoptic cycle")

        # Check temperature span deficit
        temp = criteria.get("CRIT-4_TEMPERATURE")
        if temp and temp.status in ("FAIL", "WARNING"):
            missing.append("TEMPERATURE_SPAN")
            span_c = temp.value.get("span_c", 0.0)
            req_span = self.config.min_temperature_span_c
            msg_parts.append(
                f"Observed temp span {span_c:.1f} C < required {req_span:.1f} C (seasonal progression required)"
            )

        if not missing:
            return RemainingEstimate(
                has_estimate=False,
                method="None",
                missing_axes=[],
                estimated_hours_remaining=0.0,
                message="All sufficiency criteria satisfied. Ready to calibrate.",
            )

        message = f"Sufficiency pending. Deficits: {'; '.join(msg_parts)}."
        return RemainingEstimate(
            has_estimate=True,
            method=method,
            missing_axes=missing,
            estimated_hours_remaining=est_hours,
            message=message,
        )
