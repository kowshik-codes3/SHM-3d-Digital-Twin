"""FastAPI Router for Structure Lifecycle, Sufficiency Auditing, and Calibration Jobs."""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.calibration.queue import CalibrationJobManager
from app.db.models import AuditLog, DetectorVersion, Structure
from app.db.session import get_session
from app.learning.models import SufficiencyReport
from app.learning.monitor import LearningPhaseMonitor
from app.lifecycle.exclusions import (
    UserExclusionCreate,
    UserExclusionResponse,
    create_user_exclusion,
    list_user_exclusions,
)
from app.lifecycle.promotion import (
    PromotionRequest,
    RollbackRequest,
    promote_detector_version,
    rollback_detector_version,
)
from app.lifecycle.state_machine import (
    IllegalStateTransitionError,
    StructureLifecycleState,
    get_allowed_transitions,
    transition_structure_lifecycle,
)

logger = logging.getLogger("SHM.Api.Lifecycle")
router = APIRouter(prefix="/structures", tags=["Lifecycle & Calibration"])

# Shared job manager instance
job_manager = CalibrationJobManager()


class TransitionRequest(BaseModel):
    """Payload to request a structure lifecycle transition."""
    target_state: str = Field(..., description="Target lifecycle state")
    reason: str = Field(..., min_length=3, description="Justification note for audit trail")
    user_id: Optional[str] = Field("operator_admin", description="Operator identifier")


class CalibrateRequest(BaseModel):
    """Payload to launch a detector calibration job."""
    detector_id: str = Field("spectral_tracking", description="Target detector (spectral_tracking or waveform_ae)")
    target_version: Optional[str] = Field(None, description="Optional custom version string")
    config_snapshot: Optional[Dict[str, Any]] = Field(default_factory=dict)


# ── G1. GET /structures/{id}/lifecycle ─────────────────────────────────────────

@router.get("/{structure_id}/lifecycle")
async def get_structure_lifecycle(
    structure_id: str,
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Retrieve current structure lifecycle state, active detector versions, and audit history."""
    stmt = select(Structure).where(Structure.structure_id == structure_id)
    res = await session.execute(stmt)
    struct = res.scalar_one_or_none()
    if not struct:
        raise HTTPException(status_code=404, detail=f"Structure '{structure_id}' not found")

    # Allowed next transitions
    allowed = get_allowed_transitions(struct.lifecycle_state)

    # Fetch last 15 transition audit logs
    stmt_audit = (
        select(AuditLog)
        .where(
            AuditLog.target_type == "STRUCTURE",
            AuditLog.target_id == structure_id,
            AuditLog.action == "LIFECYCLE_TRANSITION",
        )
        .order_by(desc(AuditLog.created_at))
        .limit(15)
    )
    res_audit = await session.execute(stmt_audit)
    history = [
        {
            "id": log.id,
            "user_id": log.user_id,
            "action": log.action,
            "details": log.details,
            "created_at": log.created_at.isoformat(),
        }
        for log in res_audit.scalars().all()
    ]

    return {
        "structure_id": structure_id,
        "structure_name": struct.name,
        "lifecycle_state": struct.lifecycle_state,
        "active_detector_versions": struct.active_detector_versions or {},
        "calibrated_coverage": struct.calibrated_coverage or {},
        "allowed_transitions": allowed,
        "lifecycle_updated_at": struct.lifecycle_updated_at.isoformat() if struct.lifecycle_updated_at else None,
        "transition_history": history,
    }


# ── G2. POST /structures/{id}/lifecycle/transition ─────────────────────────────

@router.post("/{structure_id}/lifecycle/transition")
async def transition_lifecycle(
    structure_id: str,
    payload: TransitionRequest,
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Request a valid state machine transition with justification."""
    operator = x_user_id or payload.user_id or "operator_admin"
    try:
        new_state = await transition_structure_lifecycle(
            session=session,
            structure_id=structure_id,
            target_state=payload.target_state,
            user_id=operator,
            reason=payload.reason,
        )
        return {
            "status": "TRANSITIONED",
            "structure_id": structure_id,
            "new_state": new_state.value,
            "reason": payload.reason,
            "updated_by": operator,
        }
    except IllegalStateTransitionError as err:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(err),
        )
    except ValueError as err:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(err),
        )


# ── G3. GET /structures/{id}/learning/sufficiency ──────────────────────────────

@router.get("/{structure_id}/learning/sufficiency", response_model=SufficiencyReport)
async def get_sufficiency_report(
    structure_id: str,
    session: AsyncSession = Depends(get_session),
) -> SufficiencyReport:
    """Run full 7-axis pre-calibration data sufficiency audit."""
    monitor = LearningPhaseMonitor(session)
    report = await monitor.evaluate_structure(structure_id)
    return report


# ── G4. POST /structures/{id}/exclusions ───────────────────────────────────────

@router.post("/{structure_id}/exclusions", response_model=UserExclusionResponse)
async def add_user_exclusion(
    structure_id: str,
    payload: UserExclusionCreate,
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    session: AsyncSession = Depends(get_session),
) -> UserExclusionResponse:
    """Record an operator intervention or excluded anomaly interval."""
    if x_user_id:
        payload.created_by = x_user_id
    try:
        exclusion = await create_user_exclusion(session, structure_id, payload)
        return UserExclusionResponse.model_validate(exclusion)
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


# ── G5. GET /structures/{id}/exclusions ────────────────────────────────────────

@router.get("/{structure_id}/exclusions", response_model=List[UserExclusionResponse])
async def list_exclusions(
    structure_id: str,
    session: AsyncSession = Depends(get_session),
) -> List[UserExclusionResponse]:
    """List all registered exclusion intervals."""
    exclusions = await list_user_exclusions(session, structure_id)
    return [UserExclusionResponse.model_validate(ex) for ex in exclusions]


# ── G6. POST /structures/{id}/calibrate ────────────────────────────────────────

@router.post("/{structure_id}/calibrate")
async def trigger_calibration(
    structure_id: str,
    payload: CalibrateRequest,
    execute_sync: bool = Query(False, description="Whether to execute job synchronously before returning"),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Dispatch an asynchronous calibration job."""
    try:
        job = await job_manager.enqueue_job(
            session=session,
            structure_id=structure_id,
            detector_id=payload.detector_id,
            target_version=payload.target_version,
            config_snapshot=payload.config_snapshot,
        )
        if execute_sync:
            results = await job_manager.run_job(session, job.id)
            return {
                "job_id": job.id,
                "status": "SUCCEEDED",
                "results": results,
            }
        return {
            "job_id": job.id,
            "status": job.status,
            "target_version": job.target_version,
            "message": "Calibration job enqueued successfully.",
        }
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


# ── G7. GET /structures/{id}/calibration-jobs/{job_id} ─────────────────────────

@router.get("/{structure_id}/calibration-jobs/{job_id}")
async def get_calibration_job_status(
    structure_id: str,
    job_id: str,
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Retrieve execution progress, step timings, and results for a calibration job."""
    job = await job_manager.get_job(session, job_id)
    if not job or job.structure_id != structure_id:
        raise HTTPException(status_code=404, detail=f"Calibration job '{job_id}' not found")

    return {
        "job_id": job.id,
        "structure_id": job.structure_id,
        "detector_id": job.detector_id,
        "target_version": job.target_version,
        "status": job.status,
        "progress_pct": job.progress_pct,
        "current_step": job.current_step,
        "step_timings": job.step_timings,
        "results": job.results,
        "error_message": job.error_message,
        "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
        "created_at": job.created_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


# ── G8. GET /structures/{id}/detectors/{detector_id}/versions ──────────────────

@router.get("/{structure_id}/detectors/{detector_id}/versions")
async def list_detector_versions(
    structure_id: str,
    detector_id: str,
    session: AsyncSession = Depends(get_session),
) -> List[Dict[str, Any]]:
    """List all registered candidate, active, and retired detector versions."""
    stmt = (
        select(DetectorVersion)
        .where(
            DetectorVersion.structure_id == structure_id,
            DetectorVersion.detector_id == detector_id,
        )
        .order_by(desc(DetectorVersion.created_at))
    )
    res = await session.execute(stmt)
    versions = res.scalars().all()

    return [
        {
            "version": v.version,
            "status": v.status,
            "artifact_path": v.artifact_path,
            "artifact_schema_version": v.artifact_schema_version,
            "temperature_min_c": v.temperature_min_c,
            "temperature_max_c": v.temperature_max_c,
            "calibration_coverage": v.calibration_coverage,
            "training_hours": v.training_hours,
            "created_at": v.created_at.isoformat(),
            "activated_at": v.activated_at.isoformat() if v.activated_at else None,
            "promoted_by": v.promoted_by,
            "holdout_far": (v.holdout_metrics or {}).get("holdout_far"),
        }
        for v in versions
    ]


# ── G9. GET /structures/{id}/detectors/{detector_id}/versions/{version}/report ──

@router.get("/{structure_id}/detectors/{detector_id}/versions/{version}/report")
async def get_version_evaluation_report(
    structure_id: str,
    detector_id: str,
    version: str,
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Retrieve full evaluation report, diagnostics, hold-out verification, and champion comparison."""
    stmt = select(DetectorVersion).where(
        DetectorVersion.structure_id == structure_id,
        DetectorVersion.detector_id == detector_id,
        DetectorVersion.version == version,
    )
    res = await session.execute(stmt)
    v = res.scalar_one_or_none()
    if not v:
        raise HTTPException(
            status_code=404,
            detail=f"Version '{version}' for detector '{detector_id}' not found",
        )

    # Fetch per-month recording availability (valid spectral estimates / total recordings per month)
    from sqlalchemy import func as sa_func
    from app.db.models import Recording, SpectralEstimate
    stmt_rec_months = (
        select(
            sa_func.to_char(Recording.start_time, "YYYY-MM").label("month"),
            sa_func.count(Recording.recording_id).label("total"),
        )
        .where(Recording.structure_id == structure_id)
        .group_by("month")
        .order_by("month")
    )
    stmt_spec_months = (
        select(
            sa_func.to_char(SpectralEstimate.time, "YYYY-MM").label("month"),
            sa_func.count(sa_func.distinct(SpectralEstimate.time)).label("valid"),
        )
        .where(
            SpectralEstimate.structure_id == structure_id,
            SpectralEstimate.available == True,
        )
        .group_by("month")
    )
    rec_m_rows = (await session.execute(stmt_rec_months)).all()
    spec_m_map = {r[0]: r[1] for r in (await session.execute(stmt_spec_months)).all()}
    per_month_availability = [
        {
            "month": m,
            "total_recordings": int(tot),
            "informative_recordings": int(spec_m_map.get(m, 0)),
            "availability_pct": round(100.0 * spec_m_map.get(m, 0) / max(1, tot), 2),
        }
        for m, tot in rec_m_rows
    ]

    metrics_sum = v.metrics_summary or {}
    calib_bundle = metrics_sum.get("calibration_bundle", {})
    holdout_metrics = v.holdout_metrics or {}
    mds_summary = (
        holdout_metrics.get("minimum_detectable_shift")
        or calib_bundle.get("sensitivity_report")
        or metrics_sum.get("minimum_detectable_shift")
    )

    return {
        "structure_id": structure_id,
        "detector_id": detector_id,
        "version": v.version,
        "status": v.status,
        "coverage": {
            "temperature_min_c": v.temperature_min_c,
            "temperature_max_c": v.temperature_max_c,
            "span_c": v.calibration_coverage,
            "training_hours": v.training_hours,
        },
        "holdout_evaluation": v.holdout_metrics,
        "minimum_detectable_shift": mds_summary,
        "per_month_availability": per_month_availability,
        "diagnostics": calib_bundle.get("diagnostics", {}),
        "promoted_by": v.promoted_by,
        "promoted_at": v.promoted_at.isoformat() if v.promoted_at else None,
        "promotion_justification": v.promotion_justification,
        "rollback_reason": v.rollback_reason,
    }


# ── G10. POST /promote & POST /rollback ────────────────────────────────────────

@router.post("/{structure_id}/detectors/{detector_id}/versions/{version}/promote")
async def promote_version(
    structure_id: str,
    detector_id: str,
    version: str,
    payload: PromotionRequest,
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Human approval endpoint to promote a candidate version to ACTIVE."""
    if x_user_id:
        payload.user_id = x_user_id
    try:
        result = await promote_detector_version(
            session=session,
            structure_id=structure_id,
            detector_id=detector_id,
            version=version,
            request=payload,
        )
        return result
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


@router.post("/{structure_id}/detectors/{detector_id}/rollback")
async def rollback_version(
    structure_id: str,
    detector_id: str,
    payload: RollbackRequest,
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Sub-second atomic rollback to prior active version."""
    if x_user_id:
        payload.user_id = x_user_id
    try:
        result = await rollback_detector_version(
            session=session,
            structure_id=structure_id,
            detector_id=detector_id,
            request=payload,
        )
        return result
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


# ── G11. GET /structures/{structure_id}/drift ───────────────────────────────────

@router.get("/{structure_id}/drift")
async def get_structure_drift(
    structure_id: str,
    lookback_hours: float = Query(72.0, ge=1.0, le=720.0, description="Audit lookback window in hours"),
    session: AsyncSession = Depends(get_session),
) -> Dict[str, Any]:
    """Section G: Operational drift monitor and open-alert safe recalibration guard."""
    from app.learning.drift_monitor import DriftMonitor
    monitor = DriftMonitor(session=session)
    try:
        return await monitor.evaluate_drift(structure_id=structure_id, lookback_hours=lookback_hours)
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
