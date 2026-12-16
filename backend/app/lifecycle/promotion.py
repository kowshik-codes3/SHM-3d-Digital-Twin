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
from sqlalchemy import desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import is_production_env, settings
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
    runtime_registry: Optional[Any] = None,
) -> Dict[str, Any]:
    """Audit candidate against pre-registered criteria and promote to ACTIVE.
    
    Requires explicit operator confirmation and justification note.
    """
    if not request.user_id or not request.user_id.strip():
        raise ValueError("Operator approval requires a valid user identifier.")
    if request.user_id.strip().lower() in ("operator_admin", "anonymous", "guest", "system") or request.user_id.strip().startswith("pre_auth:"):
        raise ValueError("Promotion refused: requires an authenticated human user identifier (placeholder/pre_auth actors rejected).")
    if not request.justification or len(request.justification.strip()) < 5:
        raise ValueError("Operator approval requires an operational justification note (minimum 5 characters).")

    if not request.confirmed_holdout_reviewed:
        raise ValueError("Operator must explicitly confirm review of hold-out evaluation before promotion.")

    # Shadow mode guard & production security enforcement
    if request.bypass_shadow_check:
        env_name = str(getattr(settings, "ENVIRONMENT", "production")).strip().lower()
        if is_production_env(env_name) or env_name not in ("test", "testing"):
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
    if recommendation == "REJECT" or str(candidate.status).upper() == "REJECTED":
        raise ValueError("Promotion refused: Candidate received a REJECT verdict during hold-out evaluation.")

    gates = holdout_metrics.get("gates", {})
    if gates:
        # Check Gate 1: hold-out FAR & minimum-sensitivity companion
        g1 = gates.get("gate_1_holdout_far", {})
        if g1.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 1 (Hold-Out FAR={g1.get('value')} > {g1.get('threshold')}, "
                f"companion={g1.get('sensitivity_companion', {}).get('status')})"
            )
        comp = g1.get("sensitivity_companion") or gates.get("gate_1_sensitivity_companion") or {}
        if comp.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 1 minimum-sensitivity companion "
                f"(recall={comp.get('recall')} < {comp.get('min_recall')})"
            )
        g1_cold = gates.get("gate_1_holdout_far_cold", {})
        if g1_cold.get("status") == "FAIL":
            raise ValueError("Promotion rejected: Candidate failed Gate 1 cold hold-out FAR / sensitivity check.")
        # Check Gate 2: fail only if explicitly FAIL (WARNING caps recommendation at PASS_WITH_LIMITS)
        g2 = gates.get("gate_2_temperature_coverage", {})
        if g2.get("status") == "FAIL":
            raise ValueError(f"Promotion rejected: Candidate failed Gate 2 temperature coverage ({g2.get('value')}).")
        # Check Gate 3: modal residual stability
        g3 = gates.get("gate_3_modal_stability", {})
        if g3.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 3 Modal Stability (limit={g3.get('scatter_limit')})"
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
        # Check Gate 7A: Empirical Minimum Detectable Shift
        g7a = gates.get("gate_7a_empirical_mds")
        if g7a and g7a.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 7A Empirical MDS "
                f"(mds_inst_pct={g7a.get('mds_inst_pct')}, mds_ewma_pct={g7a.get('mds_ewma_pct')})"
            )
        # Check Gate 7B: Changed-State Sensitivity
        g7b = gates.get("gate_7b_changed_state_sensitivity")
        if g7b and g7b.get("status") == "FAIL":
            raise ValueError(
                f"Promotion rejected: Candidate failed Gate 7B Changed-State Sensitivity "
                f"(changed_val_auc={g7b.get('changed_val_auc')}, changed_val_ewma_recall={g7b.get('changed_val_ewma_recall')})"
            )
        # Check combined Gate 7 fallback
        g7 = gates.get("gate_7_sensitivity_mds")
        if g7 and g7.get("status") == "FAIL":
            raise ValueError("Promotion rejected: Candidate failed Gate 7 sensitivity / MDS criteria.")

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

    bind = getattr(session, "bind", None)
    if bind is None:
        try:
            bind = session.get_bind()
        except Exception:
            bind = None
    is_pg = bind is not None and "postgresql" in str(getattr(getattr(bind, "dialect", None), "name", "")).lower()

    if is_pg:
        from sqlalchemy import text as sa_text

        res_sec = await session.execute(
            sa_text(
                "SELECT promote_detector_version_secure(:org_id, :sid, :did, :ver, :actor, :just)"
            ),
            {
                "org_id": candidate.org_id,
                "sid": structure_id,
                "did": detector_id,
                "ver": version,
                "actor": request.user_id,
                "just": request.justification,
            },
        )
        sec_audit_id = res_sec.scalar_one()

        stmt_struct_pg = select(Structure).where(Structure.org_id == candidate.org_id, Structure.structure_id == structure_id)
        struct_pg = (await session.execute(stmt_struct_pg)).scalar_one_or_none()
        cov_pg = None
        if candidate.metrics_summary and isinstance(candidate.metrics_summary, dict):
            cov_pg = candidate.metrics_summary.get("calibrated_coverage") or candidate.metrics_summary.get("coverage")
        if struct_pg is not None and cov_pg is not None:
            cov_map_pg = dict(struct_pg.calibrated_coverage or {})
            cov_map_pg[detector_id] = cov_pg
            struct_pg.calibrated_coverage = cov_map_pg

        stmt_ret = select(DetectorVersion.version).where(
            DetectorVersion.org_id == candidate.org_id,
            DetectorVersion.structure_id == structure_id,
            DetectorVersion.detector_id == detector_id,
            DetectorVersion.status == "RETIRED",
        ).order_by(desc(DetectorVersion.activated_at)).limit(1)
        retired_version_pg = (await session.execute(stmt_ret)).scalar_one_or_none()

        if struct_pg and struct_pg.lifecycle_state in (
            StructureLifecycleState.REVIEW.value,
            StructureLifecycleState.RECALIBRATING.value,
        ):
            await transition_structure_lifecycle(
                session=session,
                structure_id=structure_id,
                target_state=StructureLifecycleState.LIVE,
                user_id=request.user_id,
                reason=f"Model {detector_id}:{version} promoted to LIVE by operator.",
                auth_origin="authenticated",
            )
        else:
            await session.commit()

        await session.refresh(candidate)
        if runtime_registry is not None:
            rt = runtime_registry.get(structure_id)
            if rt is not None:
                rt.apply_active_detector_version(candidate)
        return {
            "status": "PROMOTED",
            "structure_id": structure_id,
            "detector_id": detector_id,
            "version": version,
            "active_version": version,
            "retired_version": retired_version_pg,
            "promoted_by": request.user_id,
            "promoted_at": (candidate.activated_at or now).isoformat(),
            "activated_at": (candidate.activated_at or now).isoformat(),
            "audit_log_id": int(sec_audit_id),
        }

    # 3. Retire current active version if present (unit-test mock session fallback)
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

    # 5. Add immutable Audit Log BEFORE lifecycle commit so status='ACTIVE' and audit_log commit atomically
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
    if hasattr(session, "flush"):
        await session.flush()

    # 6. Update structure record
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

    await session.commit()
    if runtime_registry is not None:
        rt = runtime_registry.get(structure_id)
        if rt is not None:
            rt.apply_active_detector_version(candidate)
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
    runtime_registry: Optional[Any] = None,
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

    # 2. Find and validate fallback version (Q3 preconditions)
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
        # Default: most recently retired version that was previously promoted
        stmt_fallback = (
            select(DetectorVersion)
            .where(
                DetectorVersion.structure_id == structure_id,
                DetectorVersion.detector_id == detector_id,
                DetectorVersion.status == "RETIRED",
                DetectorVersion.promoted_at.is_not(None),
            )
            .order_by(desc(DetectorVersion.activated_at), desc(DetectorVersion.created_at))
        )
        res_fallback = await session.execute(stmt_fallback)
        fallback = res_fallback.scalars().first()

    if not fallback:
        raise ValueError(f"No prior promoted version available for rollback of {detector_id} on structure {structure_id}")

    # Q3 Rollback Safety Guards: previously promoted, non-REJECT, non-SUPERSEDED, matching axis metadata
    if fallback.promoted_at is None:
        raise ValueError(
            f"Rollback refused: target '{detector_id}:{fallback.version}' was never previously promoted."
        )
    fb_holdout = fallback.holdout_metrics or {}
    if str(fb_holdout.get("recommendation", "")).upper() == "REJECT" or str(fallback.status).upper() == "REJECTED":
        raise ValueError(
            f"Rollback refused: target '{detector_id}:{fallback.version}' holds a REJECT verdict."
        )
    if str(fb_holdout.get("status", "")).upper() == "SUPERSEDED":
        raise ValueError(
            f"Rollback refused: target '{detector_id}:{fallback.version}' is marked SUPERSEDED."
        )

    if runtime_registry is not None and detector_id == "spectral_tracking":
        rt_check = runtime_registry.get(structure_id)
        if rt_check is not None:
            rt_check._validate_artifact_axes_and_status(
                detector_id,
                fallback.version,
                weights=(fallback.metrics_summary or {}).get("calibration_bundle"),
                manifest=None,
                metrics_sum=fallback.metrics_summary,
                holdout_metrics=fb_holdout,
            )

    now = datetime.datetime.now(datetime.timezone.utc)

    bind_rb = getattr(session, "bind", None)
    if bind_rb is None:
        try:
            bind_rb = session.get_bind()
        except Exception:
            bind_rb = None
    is_pg_rb = bind_rb is not None and "postgresql" in str(getattr(getattr(bind_rb, "dialect", None), "name", "")).lower()

    if is_pg_rb:
        from sqlalchemy import text as sa_text

        rolled_back_version = active_row.version
        res_rb = await session.execute(
            sa_text(
                "SELECT rollback_detector_version_secure(:org_id, :sid, :did, :ver, :actor, :reason)"
            ),
            {
                "org_id": active_row.org_id,
                "sid": structure_id,
                "did": detector_id,
                "ver": fallback.version,
                "actor": request.user_id,
                "reason": request.reason,
            },
        )
        restored_ver = str(res_rb.scalar_one())
        stmt_struct_rb = select(Structure).where(Structure.org_id == active_row.org_id, Structure.structure_id == structure_id)
        struct_rb = (await session.execute(stmt_struct_rb)).scalar_one_or_none()
        if struct_rb is not None and fallback.metrics_summary and isinstance(fallback.metrics_summary, dict):
            cov_fb = fallback.metrics_summary.get("calibrated_coverage") or fallback.metrics_summary.get("coverage")
            if cov_fb is not None:
                cov_map = dict(struct_rb.calibrated_coverage or {})
                cov_map[detector_id] = cov_fb
                struct_rb.calibrated_coverage = cov_map
        await session.commit()
        await session.refresh(fallback)
        if runtime_registry is not None:
            rt = runtime_registry.get(structure_id)
            if rt is not None:
                rt.apply_active_detector_version(fallback)
        return {
            "status": "ROLLED_BACK",
            "structure_id": structure_id,
            "detector_id": detector_id,
            "active_version": restored_ver,
            "rolled_back_from": rolled_back_version,
            "rolled_back_version": rolled_back_version,
            "restored_version": restored_ver,
            "reason": request.reason,
            "rolled_back_by": request.user_id,
        }

    # 3. Swap statuses (unit-test mock session fallback)
    rolled_back_version = active_row.version
    active_row.status = "ROLLED_BACK"
    active_row.rollback_reason = request.reason

    fallback.status = "ACTIVE"
    fallback.activated_at = now
    fallback.promoted_by = getattr(fallback, "promoted_by", None) or request.user_id
    fallback.promoted_at = getattr(fallback, "promoted_at", None) or now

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
    if runtime_registry is not None:
        rt = runtime_registry.get(structure_id)
        if rt is not None:
            rt.apply_active_detector_version(fallback)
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
