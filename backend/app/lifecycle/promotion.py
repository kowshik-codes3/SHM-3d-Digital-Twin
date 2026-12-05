"""Safe Model Promotion and Sub-Second Rollback Engine.

Enforces pre-registered criteria verification, human approval with audit logs,
and instant reversibility without service interruption.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional
import numpy as np
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import AuditLog, DetectorVersion, Event, Structure
from app.lifecycle.state_machine import StructureLifecycleState, transition_structure_lifecycle

logger = logging.getLogger("SHM.Promotion")


class PromotionRequest(BaseModel):
    """Payload for human operator promotion approval."""
    user_id: str = Field(..., min_length=2, description="Operator ID approving promotion")
    justification: str = Field(..., min_length=5, description="Operational justification note")
    confirmed_holdout_reviewed: bool = Field(
        ...,
        description="Explicit confirmation that hold-out evaluation was reviewed",
    )
    shadow_mode_verified: bool = Field(
        False,
        description="Explicit confirmation that shadow mode was executed without errors",
    )
    bypass_shadow_check: bool = Field(
        False,
        description="Set true only for emergency direct promotions or test mocks",
    )


class RollbackRequest(BaseModel):
    """Payload for rolling back an active detector version."""
    user_id: str = Field(..., description="Operator ID initiating rollback")
    reason: str = Field(..., min_length=5, description="Rollback reason")
    target_version: Optional[str] = Field(
        None,
        description="Optional historical version to restore (defaults to most recently retired)",
    )


async def promote_detector_version(
    session: AsyncSession,
    structure_id: str,
    detector_id: str,
    version: str,
    request: PromotionRequest,
) -> Dict[str, Any]:
    """Audit candidate against pre-registered criteria and promote to ACTIVE.
    
    Requires explicit operator confirmation and justification note.
    """
    if not request.user_id or not request.user_id.strip():
        raise ValueError("Operator approval requires a valid user identifier.")
    if not request.justification or len(request.justification.strip()) < 5:
        raise ValueError("Operator approval requires an operational justification note (minimum 5 characters).")

    if not request.confirmed_holdout_reviewed:
        raise ValueError("Operator must explicitly confirm review of hold-out evaluation before promotion.")

    # Shadow mode guard & production security enforcement
    if request.bypass_shadow_check:
        env_name = str(getattr(settings, "ENVIRONMENT", "production")).lower()
        if env_name not in ("test", "testing"):
            raise ValueError(
                f"Security violation: bypass_shadow_check is strictly rejected in '{env_name}' environment. "
                "Shadow mode verification is mandatory for production promotions."
            )
    if not request.shadow_mode_verified and not request.bypass_shadow_check:
        raise ValueError("Promotion refused: Candidate version has not completed shadow mode verification.")

    # 1. Fetch candidate version
    stmt = select(DetectorVersion).where(
        DetectorVersion.structure_id == structure_id,
        DetectorVersion.detector_id == detector_id,
        DetectorVersion.version == version,
    )
    res = await session.execute(stmt)
    candidate = res.scalar_one_or_none()
    if not candidate:
        raise ValueError(f"Detector version '{version}' not found for structure '{structure_id}'")

    if candidate.status == "ACTIVE":
        return {"status": "ALREADY_ACTIVE", "version": version, "message": "Version is already active."}

    # Open structural alert guard
    stmt_open_alerts = select(Event).where(
        Event.structure_id == structure_id,
        Event.status == "OPEN",
        Event.severity.in_(["WARNING", "CRITICAL"]),
        Event.type == "STRUCTURAL",
    )
    res_alerts = await session.execute(stmt_open_alerts)
    open_alerts = res_alerts.scalars().all()
    if open_alerts:
        raise ValueError(
            f"Promotion refused: Structure '{structure_id}' has {len(open_alerts)} open structural alert(s). "
            "Alarms must be triaged and resolved prior to model promotion."
        )

    # 2. Verify pre-registered criteria from hold-out metrics
    holdout_metrics = candidate.holdout_metrics or {}
    recommendation = holdout_metrics.get("recommendation")
    if recommendation == "REJECT":
        raise ValueError("Promotion refused: Candidate received a REJECT verdict during hold-out evaluation.")

    gates = holdout_metrics.get("gates", {})
    if gates:
        # Check Gate 1: hold-out FAR
        g1 = gates.get("gate_1_holdout_far", {})
        if g1.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 1 (Hold-Out FAR={g1.get('value')} > {g1.get('threshold')})"
            )
        # Check Gate 4: drift slope neutrality
        g4 = gates.get("gate_4_drift_neutrality", {})
        if g4.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 4 (Drift slope={g4.get('slope')} > {g4.get('slope_limit')})"
            )
        # Check Gate 5: frozen baseline parity
        g5 = gates.get("gate_5_frozen_parity", {})
        if g5.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 5 (Parity max diff={g5.get('max_diff')} >= {g5.get('tolerance')})"
            )
        # Check Gate 6: champion comparison
        g6 = gates.get("gate_6_champion_comparison")
        if g6 and g6.get("status") == "FAIL":
            raise ValueError("Promotion rejected: Candidate degraded performance relative to active champion.")

    # 3. Smoke-check execution (auto-reverts on failure)
    try:
        calib_bundle = candidate.metrics_summary.get("calibration_bundle") if candidate.metrics_summary else None
        if calib_bundle and "covariance_inv" in calib_bundle:
            # Verify matrix shapes and non-singular covariance inverse
            cov_inv = np.asarray(calib_bundle.get("covariance_inv", []))
            if (
                cov_inv.size == 0
                or np.any(np.isnan(cov_inv))
                or np.any(np.isinf(cov_inv))
                or cov_inv.ndim != 2
                or cov_inv.shape[0] != cov_inv.shape[1]
                or np.all(cov_inv == 0.0)
            ):
                raise ValueError("Corrupt/singular covariance matrix in candidate bundle")
    except Exception as smoke_err:
        candidate.status = "RETIRED"
        await session.commit()
        raise ValueError(f"Smoke-check failure: Candidate failed post-promotion verification ({smoke_err}); candidate auto-reverted.")

    now = datetime.datetime.now(datetime.timezone.utc)

    # 3. Retire current active version if present
    stmt_active = select(DetectorVersion).where(
        DetectorVersion.structure_id == structure_id,
        DetectorVersion.detector_id == detector_id,
        DetectorVersion.status == "ACTIVE",
    )
    res_active = await session.execute(stmt_active)
    active_incumbent = res_active.scalar_one_or_none()
    retired_version = None
    if active_incumbent:
        active_incumbent.status = "RETIRED"
        retired_version = active_incumbent.version

    # 4. Activate candidate
    candidate.status = "ACTIVE"
    candidate.promoted_by = request.user_id
    candidate.promoted_at = now
    candidate.promotion_justification = request.justification
    candidate.activated_at = now

    # 5. Update structure record
    stmt_struct = select(Structure).where(Structure.structure_id == structure_id)
    res_struct = await session.execute(stmt_struct)
    struct = res_struct.scalar_one_or_none()
    if struct:
        active_map = dict(struct.active_detector_versions or {})
        active_map[detector_id] = version
        struct.active_detector_versions = active_map

        cov_map = dict(struct.calibrated_coverage or {})
        cov_map[detector_id] = candidate.metrics_summary.get("calibration_bundle", {}).get("coverage", {})
        struct.calibrated_coverage = cov_map

        # Move structure to LIVE if in REVIEW or RECALIBRATING
        if struct.lifecycle_state in ("REVIEW", "RECALIBRATING"):
            await transition_structure_lifecycle(
                session=session,
                structure_id=structure_id,
                target_state=StructureLifecycleState.LIVE,
                user_id=request.user_id,
                reason=f"Model {detector_id}:{version} promoted to LIVE by operator.",
            )

    # 6. Immutable Audit Log
    audit_entry = AuditLog(
        org_id=candidate.org_id,
        user_id=request.user_id,
        action="MODEL_PROMOTION",
        target_type="DETECTOR_VERSION",
        target_id=f"{detector_id}:{version}",
        details={
            "structure_id": structure_id,
            "detector_id": detector_id,
            "version": version,
            "previous_active": retired_version,
            "justification": request.justification,
            "holdout_far": holdout_metrics.get("holdout_far"),
            "timestamp": now.isoformat(),
        },
        created_at=now,
    )
    session.add(audit_entry)

    await session.commit()
    logger.info(
        "Promoted model %s:%s to ACTIVE for structure %s (operator=%s)",
        detector_id,
        version,
        structure_id,
        request.user_id,
    )

    return {
        "status": "PROMOTED",
        "structure_id": structure_id,
        "detector_id": detector_id,
        "active_version": version,
        "retired_version": retired_version,
        "promoted_at": now.isoformat(),
    }


async def rollback_detector_version(
    session: AsyncSession,
    structure_id: str,
    detector_id: str,
    request: RollbackRequest,
) -> Dict[str, Any]:
    """Instantly roll back an active model version to a previous stable version.
    
    Guarantees sub-second transition with zero downtime and full audit trail.
    """
    # 1. Fetch current active version
    stmt_active = select(DetectorVersion).where(
        DetectorVersion.structure_id == structure_id,
        DetectorVersion.detector_id == detector_id,
        DetectorVersion.status == "ACTIVE",
    )
    res_active = await session.execute(stmt_active)
    active_row = res_active.scalar_one_or_none()
    if not active_row:
        raise ValueError(f"No active version of detector '{detector_id}' to roll back for structure '{structure_id}'")

    # 2. Find fallback version
    if request.target_version:
        stmt_target = select(DetectorVersion).where(
            DetectorVersion.structure_id == structure_id,
            DetectorVersion.detector_id == detector_id,
            DetectorVersion.version == request.target_version,
        )
        res_target = await session.execute(stmt_target)
        fallback = res_target.scalar_one_or_none()
        if not fallback:
            raise ValueError(f"Target rollback version '{request.target_version}' not found")
    else:
        # Default: most recently retired version
        stmt_fallback = (
            select(DetectorVersion)
            .where(
                DetectorVersion.structure_id == structure_id,
                DetectorVersion.detector_id == detector_id,
                DetectorVersion.status.in_(["RETIRED", "CANDIDATE"]),
            )
            .order_by(desc(DetectorVersion.activated_at), desc(DetectorVersion.created_at))
        )
        res_fallback = await session.execute(stmt_fallback)
        fallback = res_fallback.scalars().first()

    if not fallback:
        raise ValueError(f"No prior version available for rollback of {detector_id} on structure {structure_id}")

    now = datetime.datetime.now(datetime.timezone.utc)

    # 3. Swap statuses
    rolled_back_version = active_row.version
    active_row.status = "ROLLED_BACK"
    active_row.rollback_reason = request.reason

    fallback.status = "ACTIVE"
    fallback.activated_at = now

    # 4. Update structure record
    stmt_struct = select(Structure).where(Structure.structure_id == structure_id)
    res_struct = await session.execute(stmt_struct)
    struct = res_struct.scalar_one_or_none()
    if struct:
        active_map = dict(struct.active_detector_versions or {})
        active_map[detector_id] = fallback.version
        struct.active_detector_versions = active_map

        cov_map = dict(struct.calibrated_coverage or {})
        cov_map[detector_id] = fallback.metrics_summary.get("calibration_bundle", {}).get("coverage", {})
        struct.calibrated_coverage = cov_map

    # 5. Audit Log
    audit_entry = AuditLog(
        org_id=active_row.org_id,
        user_id=request.user_id,
        action="MODEL_ROLLBACK",
        target_type="DETECTOR_VERSION",
        target_id=f"{detector_id}:{rolled_back_version}->{fallback.version}",
        details={
            "structure_id": structure_id,
            "detector_id": detector_id,
            "rolled_back_from": rolled_back_version,
            "restored_version": fallback.version,
            "reason": request.reason,
            "timestamp": now.isoformat(),
        },
        created_at=now,
    )
    session.add(audit_entry)

    await session.commit()
    logger.info(
        "Rolled back detector %s on %s: %s -> %s (reason='%s')",
        detector_id,
        structure_id,
        rolled_back_version,
        fallback.version,
        request.reason,
    )

    return {
        "status": "ROLLED_BACK",
        "structure_id": structure_id,
        "detector_id": detector_id,
        "active_version": fallback.version,
        "rolled_back_version": rolled_back_version,
        "reason": request.reason,
        "restored_at": now.isoformat(),
    }
