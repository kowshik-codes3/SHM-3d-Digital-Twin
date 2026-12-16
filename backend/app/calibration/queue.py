"""PostgreSQL-Backed Asynchronous Calibration Job Queue and Worker.

Provides durable, idempotent, cancellable job tracking with heartbeats,
step progress reporting, and safe lifecycle integration.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from pathlib import Path
import traceback
from typing import Any, Callable, Dict, List, Optional
import uuid

import numpy as np
from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.calibration.bundle import package_artifact_bundle
from app.calibration.evaluator import evaluate_holdout_and_parity
from app.calibration.pipeline_ae import calibrate_waveform_ae
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1
from app.calibration.snapshot import create_data_snapshot
from app.db.models import AuditLog, CalibrationJob, DetectorVersion, Recording, SpectralEstimate, Structure
from app.lifecycle.state_machine import StructureLifecycleState, transition_structure_lifecycle

logger = logging.getLogger("SHM.CalibrationQueue")


class CalibrationJobManager:
    """Manages creation, execution, cancellation, and progress of calibration jobs."""

    def __init__(
        self,
        artifacts_dir: Optional[Path] = None,
    ) -> None:
        self.artifacts_dir = artifacts_dir or (Path(__file__).resolve().parent.parent.parent / "artifacts")
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)

    async def enqueue_job(
        self,
        session: AsyncSession,
        structure_id: str,
        detector_id: str,
        target_version: Optional[str] = None,
        config_snapshot: Optional[Dict[str, Any]] = None,
        org_id: str = "default_org",
    ) -> CalibrationJob:
        """Create and persist a new calibration job in PENDING status."""
        job_id = f"calib_{uuid.uuid4().hex[:12]}"
        version = target_version or f"v_{datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d_%H%M%S')}"

        # Transition structure to CALIBRATING if ready
        stmt_struct = select(Structure).where(Structure.structure_id == structure_id)
        res_struct = await session.execute(stmt_struct)
        struct = res_struct.scalar_one_or_none()
        if not struct:
            raise ValueError(f"Structure '{structure_id}' not found")

        # Allow transition through READY_TO_CALIBRATE to CALIBRATING, or LIVE -> RECALIBRATING
        curr_state = struct.lifecycle_state
        if curr_state == "LEARNING":
            await transition_structure_lifecycle(
                session=session,
                structure_id=structure_id,
                target_state=StructureLifecycleState.READY_TO_CALIBRATE,
                user_id="job_manager",
                reason=f"Learning sufficiency evaluated; structure marked ready for calibration job {job_id}",
            )
            curr_state = StructureLifecycleState.READY_TO_CALIBRATE.value

        if curr_state == "READY_TO_CALIBRATE":
            await transition_structure_lifecycle(
                session=session,
                structure_id=structure_id,
                target_state=StructureLifecycleState.CALIBRATING,
                user_id="job_manager",
                reason=f"Started calibration job {job_id} for detector {detector_id}",
            )
        elif curr_state == "LIVE":
            await transition_structure_lifecycle(
                session=session,
                structure_id=structure_id,
                target_state=StructureLifecycleState.RECALIBRATING,
                user_id="job_manager",
                reason=f"Started recalibration job {job_id} for detector {detector_id}",
            )

        now = datetime.datetime.now(datetime.timezone.utc)
        job = CalibrationJob(
            id=job_id,
            org_id=struct.org_id,
            structure_id=structure_id,
            detector_id=detector_id,
            target_version=version,
            status="PENDING",
            progress_pct=0.0,
            current_step="QUEUED",
            config_snapshot=config_snapshot or {},
            dataset_snapshot={},
            results={},
            heartbeat_at=now,
            created_at=now,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)
        logger.info("Enqueued calibration job %s for %s (%s)", job_id, structure_id, detector_id)
        return job

    async def get_job(self, session: AsyncSession, job_id: str) -> Optional[CalibrationJob]:
        """Fetch job details by ID."""
        stmt = select(CalibrationJob).where(CalibrationJob.id == job_id)
        res = await session.execute(stmt)
        return res.scalar_one_or_none()

    async def list_jobs_for_structure(self, session: AsyncSession, structure_id: str) -> List[CalibrationJob]:
        """List all calibration jobs for a structure ordered newest to oldest."""
        stmt = (
            select(CalibrationJob)
            .where(CalibrationJob.structure_id == structure_id)
            .order_by(desc(CalibrationJob.created_at))
        )
        res = await session.execute(stmt)
        return list(res.scalars().all())

    async def cancel_job(self, session: AsyncSession, job_id: str, reason: str = "Operator cancelled") -> bool:
        """Mark a pending or running job as CANCELLED."""
        job = await self.get_job(session, job_id)
        if not job or job.status in ("SUCCEEDED", "FAILED", "CANCELLED"):
            return False

        job.status = "CANCELLED"
        job.error_message = reason
        job.finished_at = datetime.datetime.now(datetime.timezone.utc)
        await session.commit()

        # Revert structure state if calibrating
        stmt_struct = select(Structure).where(Structure.structure_id == job.structure_id)
        res_struct = await session.execute(stmt_struct)
        struct = res_struct.scalar_one_or_none()
        if struct and struct.lifecycle_state in ("CALIBRATING", "RECALIBRATING"):
            prev = "LEARNING" if struct.lifecycle_state == "CALIBRATING" else "LIVE"
            await transition_structure_lifecycle(
                session=session,
                structure_id=job.structure_id,
                target_state=prev,
                user_id="job_manager",
                reason=f"Job {job_id} cancelled: {reason}",
            )
        return True

    async def recover_stale_or_interrupted_jobs(self, session: AsyncSession, timeout_seconds: float = 300.0) -> int:
        """Scan for jobs whose worker died or lost heartbeat, marking them FAILED and restoring structure state."""
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=timeout_seconds)
        stmt = select(CalibrationJob).where(
            CalibrationJob.status == "RUNNING",
            CalibrationJob.heartbeat_at < cutoff,
        )
        res = await session.execute(stmt)
        stale_jobs = res.scalars().all()
        count = 0
        now = datetime.datetime.now(datetime.timezone.utc)
        for job in stale_jobs:
            job.status = "FAILED"
            job.error_message = f"Worker killed mid-job: Heartbeat lost for > {timeout_seconds}s"
            job.finished_at = now
            count += 1

            # Safely revert structure lifecycle state
            stmt_s = select(Structure).where(Structure.structure_id == job.structure_id)
            res_s = await session.execute(stmt_s)
            s = res_s.scalar_one_or_none()
            if s and s.lifecycle_state in ("CALIBRATING", "RECALIBRATING"):
                prev = "LEARNING" if s.lifecycle_state == "CALIBRATING" else "LIVE"
                await transition_structure_lifecycle(
                    session=session,
                    structure_id=job.structure_id,
                    target_state=prev,
                    user_id="job_manager",
                    reason=f"Job {job.id} recovered after worker crash / timeout",
                )
        if count > 0:
            await session.commit()
            logger.warning("Recovered %d stale/interrupted calibration jobs", count)
        return count

    async def run_job(self, session: AsyncSession, job_id: str) -> Dict[str, Any]:
        """Execute a calibration job synchronously through all required steps."""
        job = await self.get_job(session, job_id)
        if not job:
            raise ValueError(f"Job '{job_id}' not found")

        job.status = "RUNNING"
        job.started_at = datetime.datetime.now(datetime.timezone.utc)
        job.heartbeat_at = job.started_at
        await session.commit()

        try:
            # ── Step 1: Snapshot Generation ──
            await self._update_step(session, job, "DATA_SNAPSHOT", 15.0)
            snapshot = await create_data_snapshot(session, job.structure_id)
            job.dataset_snapshot = snapshot

            # Leakage Guard: hold-out ID in fitting fails the job
            train_ids = set(snapshot.get("train_items", []))
            holdout_ids = set(snapshot.get("holdout_items", []))
            overlap = train_ids.intersection(holdout_ids)
            if overlap:
                raise ValueError(
                    f"Leakage guard violation: {len(overlap)} hold-out item(s) present in fitting partition: {overlap}"
                )

            # Contamination Guard: active DRIFTING advisory or open alerts during baseline (bypass strictly refused outside tests)
            if job.config_snapshot.get("bypass_contamination_guard", False):
                from app.core.config import settings
                env_name = str(getattr(settings, "ENVIRONMENT", "production")).strip().lower()
                if env_name not in ("test", "testing"):
                    raise ValueError(
                        f"Security violation: bypass_contamination_guard is strictly rejected in '{env_name}' environment."
                    )
            else:
                from app.learning.monitor import LearningPhaseMonitor
                monitor = LearningPhaseMonitor(session)
                suff_report = await monitor.evaluate_structure(job.structure_id)
                crit7 = suff_report.criteria.get("CRIT-7_CONTAMINATION")
                if crit7 and crit7.status == "FAIL":
                    raise ValueError(f"Contamination guard violation: {crit7.explanation}")

            await session.commit()

            # ── Step 2: Feature Extraction / Data Fetch ──
            await self._update_step(session, job, "FEATURE_EXTRACTION", 35.0)
            train_data, val_data, holdout_data = await self._fetch_split_features(
                session, job.structure_id, job.detector_id, snapshot
            )

            # ── Step 3 & 4: Model Fitting & Validation Tuning ──
            await self._update_step(session, job, "MODEL_CALIBRATION", 65.0)
            if job.detector_id == "spectral_tracking":
                model_bundle = calibrate_spectral_tracker_s1(
                    train_data=train_data,
                    val_data=val_data,
                    structure_config=job.config_snapshot,
                )
            elif job.detector_id == "waveform_ae":
                if "waveforms" not in train_data or "waveforms" not in val_data:
                    raise ValueError(
                        "Cannot calibrate waveform_ae: missing real vibration waveform windows in snapshot. "
                        "Synthetic random fallback is strictly prohibited."
                    )
                model_bundle = calibrate_waveform_ae(
                    train_waveforms=train_data["waveforms"],
                    val_waveforms=val_data["waveforms"],
                    target_far=job.config_snapshot.get("target_far", 0.01),
                )
            else:
                raise ValueError(f"Unsupported detector_id '{job.detector_id}'")

            # ── Step 5: Hold-Out Evaluation & Gate Verification ──
            await self._update_step(session, job, "HOLDOUT_EVALUATION", 85.0)
            # Find active champion if exists
            active_version_res = await session.execute(
                select(DetectorVersion).where(
                    DetectorVersion.structure_id == job.structure_id,
                    DetectorVersion.detector_id == job.detector_id,
                    DetectorVersion.status == "ACTIVE",
                )
            )
            active_row = active_version_res.scalar_one_or_none()
            active_bundle = None
            if active_row and active_row.metrics_summary:
                active_bundle = active_row.metrics_summary.get("calibration_bundle")

            eval_report = evaluate_holdout_and_parity(
                candidate_bundle=model_bundle,
                holdout_data=holdout_data,
                active_bundle=active_bundle,
                target_far=job.config_snapshot.get("target_far", 0.01),
                min_temperature_span=job.config_snapshot.get("min_temperature_span_c", 15.0),
            )

            # ── Step 6: Artifact Package ──
            await self._update_step(session, job, "PACKAGING_BUNDLE", 95.0)
            bundle_dir = package_artifact_bundle(
                base_artifacts_dir=self.artifacts_dir,
                structure_id=job.structure_id,
                detector_id=job.detector_id,
                version=job.target_version,
                model_payload=model_bundle,
                dataset_snapshot_hash=snapshot["snapshot_hash"],
                git_hash="HEAD",
            )

            params_hash = model_bundle.get("params_hash")
            if not params_hash:
                import hashlib, json
                params_hash = hashlib.sha256(json.dumps(model_bundle, sort_keys=True, default=str).encode("utf-8")).hexdigest()

            # ── Step 7: Register Detector Version ──
            det_version = DetectorVersion(
                org_id=job.org_id,
                structure_id=job.structure_id,
                detector_id=job.detector_id,
                version=job.target_version,
                artifact_path=str(bundle_dir),
                artifact_schema_version="1.0",
                training_range_start=datetime.datetime.fromisoformat(snapshot["timeranges"]["train"][0]),
                training_range_end=datetime.datetime.fromisoformat(snapshot["timeranges"]["train"][1]),
                temperature_min_c=model_bundle.get("coverage", {}).get("t_min_c"),
                temperature_max_c=model_bundle.get("coverage", {}).get("t_max_c"),
                calibration_coverage=model_bundle.get("coverage", {}).get("span_c"),
                training_hours=float(snapshot["counts"]["train"]) * (5.0 / 60.0),
                params_hash=params_hash,
                git_hash="HEAD",
                metrics_summary={
                    "calibration_bundle": model_bundle,
                    "holdout_evaluation": eval_report,
                },
                holdout_metrics=eval_report,
                diagnostic_plots={},
                status="CANDIDATE",
            )
            session.add(det_version)

            # Mark job complete
            now = datetime.datetime.now(datetime.timezone.utc)
            job.status = "SUCCEEDED"
            job.progress_pct = 100.0
            job.current_step = "FINISHED"
            job.finished_at = now
            job.results = {
                "version": job.target_version,
                "artifact_path": str(bundle_dir),
                "holdout_evaluation": eval_report,
                "coverage": model_bundle.get("coverage", {}),
            }
            await session.commit()

            # Transition structure state to REVIEW
            await transition_structure_lifecycle(
                session=session,
                structure_id=job.structure_id,
                target_state=StructureLifecycleState.REVIEW,
                user_id="calibration_worker",
                reason=f"Calibration job {job_id} succeeded; candidate version {job.target_version} ready for review.",
            )

            logger.info("Successfully completed calibration job %s", job_id)
            return job.results

        except Exception as exc:
            logger.error("Calibration job %s failed: %s", job_id, exc, exc_info=True)
            job.status = "FAILED"
            job.error_message = f"{exc}\n{traceback.format_exc()}"
            job.finished_at = datetime.datetime.now(datetime.timezone.utc)
            await session.commit()

            # Revert structure lifecycle state
            try:
                stmt_s = select(Structure).where(Structure.structure_id == job.structure_id)
                r_s = await session.execute(stmt_s)
                s = r_s.scalar_one_or_none()
                if s and s.lifecycle_state in ("CALIBRATING", "RECALIBRATING"):
                    prev = "LEARNING" if s.lifecycle_state == "CALIBRATING" else "LIVE"
                    await transition_structure_lifecycle(
                        session=session,
                        structure_id=job.structure_id,
                        target_state=prev,
                        user_id="calibration_worker",
                        reason=f"Calibration job {job_id} failed: {exc}",
                    )
            except Exception as revert_err:
                logger.error("Failed to revert lifecycle state after job failure: %s", revert_err)

            raise

    async def _update_step(self, session: AsyncSession, job: CalibrationJob, step: str, progress: float) -> None:
        """Update job step and heartbeat."""
        now = datetime.datetime.now(datetime.timezone.utc)
        job.current_step = step
        job.progress_pct = progress
        job.heartbeat_at = now
        await session.commit()

    async def _fetch_split_features(
        self,
        session: AsyncSession,
        structure_id: str,
        detector_id: str,
        snapshot: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        """Fetch features (temperature, frequencies) for train, val, and holdout blocks."""
        # Query spectral_estimates
        stmt = (
            select(
                SpectralEstimate.time,
                SpectralEstimate.temperature_c,
                SpectralEstimate.frequency_hz,
                SpectralEstimate.mode_name,
            )
            .where(SpectralEstimate.structure_id == structure_id)
            .order_by(SpectralEstimate.time.asc())
        )
        res = await session.execute(stmt)
        rows = res.all()

        if not rows:
            raise ValueError(
                f"Cannot calibrate detector '{detector_id}' for structure '{structure_id}': "
                "no rows found in spectral_estimates. Fabricated synthetic fallback has been removed."
            )

        # Group by timestamp, keeping only rows with real temperature and complete modes
        time_groups: Dict[datetime.datetime, Dict[str, Any]] = {}
        for t_time, temp_c, freq_hz, mode_name in rows:
            if temp_c is None or freq_hz is None:
                continue
            if t_time not in time_groups:
                time_groups[t_time] = {"temp": float(temp_c), "freqs": {}}
            time_groups[t_time]["freqs"][mode_name] = float(freq_hz)

        sorted_times = sorted(time_groups.keys())
        modes = sorted(list({m for g in time_groups.values() for m in g["freqs"].keys()}))
        if not modes:
            raise ValueError(
                f"Cannot calibrate detector '{detector_id}' for structure '{structure_id}': "
                "no valid modal frequency peaks found."
            )

        valid_times = []
        temps = []
        freq_matrix = []
        for t in sorted_times:
            if all(m in time_groups[t]["freqs"] for m in modes):
                valid_times.append(t.isoformat())
                temps.append(time_groups[t]["temp"])
                freq_matrix.append([time_groups[t]["freqs"][m] for m in modes])

        temps_arr = np.array(temps, dtype=np.float64)
        freqs_arr = np.array(freq_matrix, dtype=np.float64)
        times_arr = np.array(valid_times, dtype=object)

        n_rows = len(temps_arr)
        if n_rows < 5:
            raise ValueError(
                f"Insufficient complete multi-mode estimates for '{structure_id}' "
                f"(found {n_rows}, minimum 5 required)."
            )

        train_ratio = snapshot.get("split_ratios", {}).get("train", 0.70)
        val_ratio = snapshot.get("split_ratios", {}).get("val", 0.15)

        n_train = max(1, int(round(n_rows * train_ratio)))
        n_val = max(1, int(round(n_rows * val_ratio)))
        if n_train + n_val >= n_rows:
            raise ValueError(
                f"Insufficient rows ({n_rows}) to produce non-overlapping train/val/holdout splits."
            )

        train_t, val_t, hold_t = temps_arr[:n_train], temps_arr[n_train : n_train + n_val], temps_arr[n_train + n_val :]
        train_f, val_f, hold_f = freqs_arr[:n_train], freqs_arr[n_train : n_train + n_val], freqs_arr[n_train + n_val :]
        train_ts, val_ts, hold_ts = times_arr[:n_train], times_arr[n_train : n_train + n_val], times_arr[n_train + n_val :]

        return (
            {"temperatures": train_t, "frequencies": train_f, "timestamps": train_ts},
            {"temperatures": val_t, "frequencies": val_f, "timestamps": val_ts},
            {"temperatures": hold_t, "frequencies": hold_f, "timestamps": hold_ts},
        )
