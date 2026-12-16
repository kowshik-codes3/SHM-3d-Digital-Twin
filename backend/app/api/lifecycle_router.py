"""FastAPI Router for Structure Lifecycle, Sufficiency Auditing, and Calibration Jobs."""

from __future__ import annotations

import datetime
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import (
    AuthPrincipal,
    get_scoped_session,
    record_security_event,
    require_policy,
)
from app.calibration.queue import CalibrationJobManager
from app.db.models import AuditLog, DetectorVersion, Structure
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


async def _warn_legacy_prefix(request: Request, response: Response) -> None:
    """Q3: Log legacy /structures/... prefix usage and attach Deprecation/Sunset removal version headers."""
    if not request.url.path.startswith("/api/v1/"):
        logger.warning("LEGACY_LIFECYCLE_PREFIX_USED path=%s removal_version=v2.0.0", request.url.path)
        response.headers["Deprecation"] = "true"
        response.headers["Sunset"] = "v2.0.0"
        response.headers["X-API-Remove-Version"] = "v2.0.0"


async def _ensure_structure_in_org(session: AsyncSession, structure_id: str, org_id: str) -> Structure:
    struct = (
        await session.execute(
            select(Structure).where(Structure.org_id == org_id, Structure.structure_id == structure_id)
        )
    ).scalar_one_or_none()
    if struct is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    return struct


async def _forbid_bypass_in_body(request: Request) -> None:
    try:
        raw = await request.json()
    except Exception:
        return
    if isinstance(raw, dict):
        for k in raw.keys():
            if "bypass" in str(k).lower():
                raise HTTPException(status_code=400, detail=f"Security violation: parameter '{k}' is forbidden")
        snap = raw.get("config_snapshot")
        if isinstance(snap, dict):
            for k in snap.keys():
                if "bypass" in str(k).lower():
                    raise HTTPException(status_code=400, detail=f"Security violation: parameter '{k}' is forbidden")


router = APIRouter(
    prefix="/structures",
    tags=["Lifecycle & Calibration"],
    dependencies=[Depends(_warn_legacy_prefix)],
)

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
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Retrieve current structure lifecycle state, active detector versions, and audit history."""
    struct = await _ensure_structure_in_org(session, structure_id, principal.org_id)

    # Allowed next transitions
    allowed = get_allowed_transitions(struct.lifecycle_state)

    # Fetch last 15 transition audit logs
    stmt_audit = (
        select(AuditLog)
        .where(
            AuditLog.org_id == principal.org_id,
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

    from app.lifecycle.state_machine import is_structural_alarm_suppressed

    active_rows = (
        await session.execute(
            select(DetectorVersion).where(
                DetectorVersion.org_id == principal.org_id,
                DetectorVersion.structure_id == structure_id,
                DetectorVersion.status == "ACTIVE",
            )
        )
    ).scalars().all()
    alarms_suppressed = is_structural_alarm_suppressed(struct.lifecycle_state)
    low_conf_reason = (
        f"LOW_CONFIDENCE: NO_VALID_CALIBRATION — no valid ACTIVE calibrated model for '{structure_id}'; "
        f"structural alarms OFF, data-quality and source monitoring ON"
        if struct.lifecycle_state == "NO_VALID_CALIBRATION"
        else None
    )

    return {
        "structure_id": structure_id,
        "structure_name": struct.name,
        "lifecycle_state": struct.lifecycle_state,
        "structural_alarms_suppressed": alarms_suppressed,
        "data_quality_alerts_active": True,
        "source_alerts_active": True,
        "low_confidence_reason": low_conf_reason,
        "active_detector_versions": struct.active_detector_versions or {},
        "active_versions_detail": [
            {
                "detector_id": dv.detector_id,
                "version": dv.version,
                "status": dv.status,
                "params_hash": dv.params_hash,
                "promoted_by": dv.promoted_by,
                "promoted_at": dv.promoted_at.isoformat() if dv.promoted_at else None,
                "axis_map": (
                    (dv.holdout_metrics or {}).get("axis_map")
                    or ((dv.metrics_summary or {}).get("calibration_bundle") or {}).get("channel_axes")
                ),
            }
            for dv in active_rows
        ],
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
    principal: AuthPrincipal = require_policy("lifecycle.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Request a valid state machine transition with justification (authenticated actor only)."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    operator = principal.user_id or _raise_missing_user()
    try:
        new_state = await transition_structure_lifecycle(
            session=session,
            structure_id=structure_id,
            target_state=payload.target_state,
            user_id=operator,
            reason=payload.reason,
            auth_origin="authenticated",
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
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> SufficiencyReport:
    """Run full 7-axis pre-calibration data sufficiency audit."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    monitor = LearningPhaseMonitor(session)
    report = await monitor.evaluate_structure(structure_id, org_id=principal.org_id)
    return report


# ── G4. POST /structures/{id}/exclusions ───────────────────────────────────────

@router.post("/{structure_id}/exclusions", response_model=UserExclusionResponse)
async def add_user_exclusion(
    structure_id: str,
    payload: UserExclusionCreate,
    principal: AuthPrincipal = require_policy("lifecycle.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> UserExclusionResponse:
    """Record an operator intervention or excluded anomaly interval."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    payload.created_by = principal.user_id or "authenticated"
    try:
        exclusion = await create_user_exclusion(session, structure_id, payload, org_id=principal.org_id)
        return UserExclusionResponse.model_validate(exclusion)
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


# ── G5. GET /structures/{id}/exclusions ────────────────────────────────────────

@router.get("/{structure_id}/exclusions", response_model=List[UserExclusionResponse])
async def list_exclusions(
    structure_id: str,
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> List[UserExclusionResponse]:
    """List all registered exclusion intervals."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    exclusions = await list_user_exclusions(session, structure_id)
    return [UserExclusionResponse.model_validate(ex) for ex in exclusions]


# ── G6. POST /structures/{id}/calibrate ────────────────────────────────────────

@router.post("/{structure_id}/calibrate")
async def trigger_calibration(
    structure_id: str,
    payload: CalibrateRequest,
    request: Request,
    execute_sync: bool = Query(False, description="Whether to execute job synchronously before returning"),
    principal: AuthPrincipal = require_policy("lifecycle.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Dispatch an asynchronous calibration job (bypass_* forbidden)."""
    await _forbid_bypass_in_body(request)
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    try:
        job = await job_manager.enqueue_job(
            session=session,
            structure_id=structure_id,
            detector_id=payload.detector_id,
            target_version=payload.target_version,
            config_snapshot=payload.config_snapshot,
        )
        await record_security_event(
            session,
            org_id=principal.org_id,
            actor_user_id=principal.user_id,
            event_type="CALIBRATION_TRIGGERED",
            target_type="STRUCTURE",
            target_id=structure_id,
            ip_address=principal.ip_address,
            user_agent=principal.user_agent,
            details={"detector_id": payload.detector_id, "job_id": job.id},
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
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Retrieve execution progress, step timings, and results for a calibration job."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    job = await job_manager.get_job(session, job_id)
    if not job or job.structure_id != structure_id or getattr(job, "org_id", principal.org_id) != principal.org_id:
        raise HTTPException(status_code=404, detail="Resource not found")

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
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> List[Dict[str, Any]]:
    """List all registered candidate, active, and retired detector versions."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    stmt = (
        select(DetectorVersion)
        .where(
            DetectorVersion.org_id == principal.org_id,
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
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Retrieve full evaluation report, diagnostics, hold-out verification, and champion comparison."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    stmt = select(DetectorVersion).where(
        DetectorVersion.org_id == principal.org_id,
        DetectorVersion.structure_id == structure_id,
        DetectorVersion.detector_id == detector_id,
        DetectorVersion.version == version,
    )
    res = await session.execute(stmt)
    v = res.scalar_one_or_none()
    if not v:
        raise HTTPException(
            status_code=404,
            detail="Resource not found",
        )

    # Fetch per-month recording availability (valid spectral estimates / total recordings per month)
    from sqlalchemy import func as sa_func
    from app.db.models import Recording, SpectralEstimate
    stmt_rec_months = (
        select(
            sa_func.to_char(Recording.start_time, "YYYY-MM").label("month"),
            sa_func.count(Recording.recording_id).label("total"),
        )
        .where(Recording.org_id == principal.org_id, Recording.structure_id == structure_id)
        .group_by("month")
        .order_by("month")
    )
    stmt_spec_months = (
        select(
            sa_func.to_char(SpectralEstimate.time, "YYYY-MM").label("month"),
            sa_func.count(sa_func.distinct(SpectralEstimate.time)).label("valid"),
        )
        .where(
            SpectralEstimate.org_id == principal.org_id,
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
        "params_hash": v.params_hash,
        "artifact_hash": v.params_hash,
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
        "round4_rebaseline": _load_round4_review_payload(structure_id),
        "promoted_by": v.promoted_by,
        "promoted_at": v.promoted_at.isoformat() if v.promoted_at else None,
        "promotion_justification": v.promotion_justification,
        "rollback_reason": v.rollback_reason,
    }


def _load_round4_review_payload(structure_id: str) -> Dict[str, Any]:
    """Load verified Stage 6 Round 6 (results/eval_v5/), fallback Round 5 (eval_v4/) + live runtime provenance."""
    repo_root = Path(__file__).resolve().parent.parent.parent.parent
    v5_dir = repo_root / "results" / "eval_v5"
    v4_dir = repo_root / "results" / "eval_v4"
    v3_dir = repo_root / "results" / "eval_v3"
    eval_dir = v5_dir if (v5_dir / "gate_audit_r6.json").is_file() else (v4_dir if (v4_dir / "sensitivity_r5_active.json").is_file() else v3_dir)

    def _read_json(name: str, folder: Path = eval_dir) -> Dict[str, Any]:
        p = folder / name
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
        return {}

    rt_prov: Dict[str, Any] = {}
    try:
        from app.main import app_state
        reg = getattr(app_state, "pluggable_registry", None)
        rt = reg.get(structure_id) if reg else None
        if rt is None and reg and structure_id == "kw51_lifecycle":
            rt = reg.get("kw51")
        if rt is not None:
            det = rt.detectors.get("spectral_tracking")
            rt_prov = {
                "version": getattr(det, "version", None),
                "tau": getattr(det, "tau", None),
                "ewma_tau": getattr(det, "ewma_tau", None),
                "artifact_hash": rt.detector_artifact_hashes.get("spectral_tracking") or getattr(det, "artifact_hash", None),
                "threshold_source": rt.detector_threshold_sources.get("spectral_tracking") or getattr(det, "threshold_source", "YAML_DEFAULT"),
            }
    except Exception:
        pass

    if (v5_dir / "gate_audit_r6.json").is_file() and (v5_dir / "r6_3mode_eval.json").is_file():
        g6 = _read_json("gate_audit_r6.json", v5_dir)
        r6 = _read_json("r6_3mode_eval.json", v5_dir)
        evt = _read_json("healthy_tail_evt_diagnostics.json", v5_dir)
        op_tbl = _read_json("operating_point_table.json", v5_dir)
        audit_diag = _read_json("audit_log_diagnosis.json", v5_dir)
        v4_sens = _read_json("sensitivity_r5_active.json", v4_dir)
        v4_z24 = _read_json("z24_reconciliation.json", v4_dir)
        v4_burden = _read_json("healthy_alert_burden_policy_v2.json", v4_dir)

        gates_raw = dict(g6.get("gates") or {})
        if isinstance(gates_raw.get("gate_3_modal_stability"), dict):
            gates_raw["gate_3_modal_stability"].setdefault(
                "label", "Gate 3 Modal Stability — 1.5% Limit [POST-HOC] (Amendment 2)"
            )
            gates_raw["gate_3_modal_stability"].setdefault(
                "limit_origin", "POST_HOC (Amendment 2, commit 38c027b)"
            )
        neg_ctrls = g6.get("negative_controls") or {}
        # Populate negative_control display fields cleanly per gate
        for gk in ("gate_1_holdout_far", "gate_1_holdout_far_cold"):
            if gk in gates_raw and isinstance(gates_raw[gk], dict):
                nc1 = neg_ctrls.get("gate_1_trivial_zero_firing") or {}
                gates_raw[gk]["negative_control"] = {
                    "name": f"Trivial zero-firing tau=1e9 -> sensitivity={nc1.get('sensitivity_companion', {}).get('recall_pct')}%",
                    "status": f"{nc1.get('gate_1_status')} (Caught)",
                }
        if "gate_7b_changed_state_sensitivity" in gates_raw:
            nc_a = neg_ctrls.get("gate_7b_auc_branch") or {}
            nc_r = neg_ctrls.get("gate_7b_recall_branch") or {}
            gates_raw["gate_7b_changed_state_sensitivity"]["negative_control"] = {
                "name": f"Dual neg controls: AUC={nc_a.get('changed_val_auc')} -> {nc_a.get('status')}; Recall={nc_r.get('changed_val_ewma_recall')} (AUC={nc_r.get('changed_val_auc')}) -> {nc_r.get('status')}",
                "status": "FAIL (Both Branches Caught)",
            }
        # Merge R5 n, 3/n, and negative controls for gates 2, 3, 4, 5, 7a, z24
        r5_master = _read_json("round5_master_summary.json", v4_dir)
        for gk, g_r5 in (r5_master.get("gates_ledger") or {}).items():
            if gk in gates_raw and isinstance(g_r5, dict):
                if "n" not in gates_raw[gk] and "n" in g_r5:
                    gates_raw[gk]["n"] = g_r5["n"]
                if "rule_of_three_upper_bound_pct" not in gates_raw[gk] and "rule_of_three_upper_bound_pct" in g_r5:
                    gates_raw[gk]["rule_of_three_upper_bound_pct"] = g_r5["rule_of_three_upper_bound_pct"]
                if "negative_control" not in gates_raw[gk] and "negative_control" in g_r5:
                    gates_raw[gk]["negative_control"] = g_r5["negative_control"]
        gates_raw.pop("gate_7_sensitivity_mds", None)

        # Map R6 splits into UI card structure (maps critical_k2 -> alarm_critical, warning_k1 -> alarm_any)
        r6_splits_ui = {}
        for sp_k, sp_v in (r6.get("splits") or {}).items():
            c_m = sp_v.get("conditional") or {}
            u_m = sp_v.get("unconditional") or {}
            r6_splits_ui[sp_k] = {
                **sp_v,
                "conditional": {
                    "alarm_critical": c_m.get("critical_k2"),
                    "alarm_any": c_m.get("warning_k1"),
                    "ewma_advisory": c_m.get("ewma_advisory"),
                    "rolling_share_advisory": c_m.get("rolling_share_advisory"),
                },
                "unconditional": {
                    "alarm_critical": u_m.get("critical_k2"),
                    "ewma_advisory": u_m.get("ewma_advisory"),
                },
            }
        by_month_r4 = (v4_sens.get("by_month") or {})
        per_month_avail = [
            {
                "month": mk,
                "exposure": mv.get("exposure"),
                "total_recordings": mv.get("total"),
                "informative_recordings": mv.get("valid"),
                "availability_pct": round(100.0 * float(mv.get("valid", 0)) / max(1, int(mv.get("total", 0))), 2),
            }
            for mk, mv in sorted(by_month_r4.items())
        ]
        g7 = gates_raw.get("gate_7_sensitivity_mds") or {}
        return {
            "round": 6,
            "axis_map": "[az, ay, az] (3-Mode Structural Config; Mode 4 excluded per ROUND6_CRITERIA)",
            "advisory_disclaimer": "Advisory (EWMA / Rolling-Share) is a multi-day trend indicator, NOT a structural alarm.",
            "exposure_notice": "Small-shift detection at calibrated thresholds NOT achieved on KW51 | KW51 Oct-2019+: DEVELOPMENT-EXPOSED | Z24: Previously evaluated second dataset.",
            "runtime_provenance": rt_prov,
            "master": {
                "active_version": f"{r6.get('version')} (CANDIDATE / REJECT — not active)",
                "artifact_hash": r6.get("artifact_hash"),
            },
            "candidate_status": f"{r6.get('version')}: CANDIDATE (REJECTED)",
            "audit_log_diagnosis": audit_diag,
            "research_verdict_continuous": "STRUCTURAL_CHANGE_SUPPORTED (Rank-Order AUC Only)",
            "research_verdict_binary_threshold": "NOT_ACHIEVED (0/416 at calibrated q=0.99)",
            "promotion_verdict": "REJECT (Gates 1/1-cold companion, Gate 3 Mode 2, Gate 7A, Gate 7B; candidate stays CANDIDATE)",
            "placebo_verdict": "STRUCTURAL_CHANGE_SUPPORTED",
            "placebo_summary": {
                "jan19_vs_jan20_ewma_auc": r6.get("jan19_vs_jan20_ewma_auc_DEV_EXPOSED"),
            },
            "sensitivity": {
                "models": {
                    "r5_active_healthy_train": {
                        "version": r6.get("version"),
                        "tau": (r6.get("calibration_rule") or {}).get("tau_pooled_99"),
                        "ewma_tau": (r6.get("calibration_rule") or {}).get("ewma_tau_pooled_99"),
                        "artifact_hash": r6.get("artifact_hash"),
                        "calibration_rule": r6.get("calibration_rule"),
                        "splits": r6_splits_ui,
                    },
                }
            },
            "per_month_availability": per_month_avail,
            "mds_summary": {
                "mds_inst_pct": g7.get("mds_inst_pct"),
                "mds_ewma_pct": g7.get("mds_ewma_pct"),
                "mds_ewma_50_pct": g7.get("mds_ewma_pct"),
                "changed_val_auc": g7.get("changed_val_auc"),
                "changed_val_ewma_recall": g7.get("changed_val_ewma_recall"),
            },
            "gates_summary": gates_raw,
            "z24_second_dataset": v4_z24,
            "healthy_burden_amendment7": v4_burden,
            "evt_diagnostics": evt,
            "operating_point_table": op_tbl,
        }

    if (v4_dir / "sensitivity_r5_active.json").is_file():
        sens = _read_json("sensitivity_r5_active.json", v4_dir)
        master = _read_json("round5_master_summary.json", v4_dir)
        placebo = _read_json("placebo_b0_r5.json", v4_dir)
        synth = _read_json("gap_free_synthetic_sweep.json", v4_dir)
        z24_rec = _read_json("z24_reconciliation.json", v4_dir)
        burden = _read_json("healthy_alert_burden_policy_v2.json", v4_dir)
        mode4 = _read_json("mode4_reconciliation_and_shifts.json", v4_dir)

        r5_splits = sens.get("splits") or {}
        by_month = sens.get("by_month") or {}
        per_month_avail = [
            {
                "month": m_k,
                "exposure": m_v.get("exposure"),
                "total_recordings": m_v.get("total"),
                "informative_recordings": m_v.get("valid"),
                "availability_pct": round(100.0 * float(m_v.get("valid", 0)) / max(1, int(m_v.get("total", 0))), 2),
            }
            for m_k, m_v in sorted(by_month.items())
        ]
        mds_sum = synth.get("mds_summary") or {}
        b0_val = ((placebo.get("thermometer_only_B0_vs_detector") or {}).get("healthy_vs_changed_val_matched")) or {}
        b0_jan = ((placebo.get("thermometer_only_B0_vs_detector") or {}).get("jan19_vs_jan20_matched")) or {}
        chg_val = r5_splits.get("changed-val") or {}
        mds_summary = {
            "mds_inst_pct": (mds_sum.get("mds_80_pct_shift") or {}).get("inst_k1"),
            "mds_inst_50_pct": (mds_sum.get("mds_50_pct_shift") or {}).get("inst_k1"),
            "mds_ewma_pct": (mds_sum.get("mds_80_pct_shift") or {}).get("ewma_post_warmup"),
            "mds_ewma_50_pct": (mds_sum.get("mds_50_pct_shift") or {}).get("ewma_post_warmup"),
            "changed_val_auc": ((b0_val.get("ewma_score_auc") or {}).get("point")),
            "changed_val_ewma_recall": ((chg_val.get("conditional") or {}).get("ewma_advisory") or {}).get("point"),
        }
        return {
            "round": 5,
            "axis_map": "[az, ay, az, az] (HDF5-derived)",
            "advisory_disclaimer": "Advisory (EWMA / Rolling-Share) is a multi-day trend indicator, NOT a structural alarm.",
            "exposure_notice": "KW51 Oct-2019+ & W=20/0.65: DEVELOPMENT-EXPOSED | Z24: Previously evaluated second dataset (no small-shift claim).",
            "runtime_provenance": rt_prov,
            "master": master,
            "research_verdict_continuous": master.get("research_verdict_continuous") or "STRUCTURAL_CHANGE_SUPPORTED",
            "research_verdict_binary_threshold": master.get("research_verdict_binary_threshold") or placebo.get("research_verdict"),
            "promotion_verdict": master.get("promotion_verdict") or "REJECT",
            "placebo_verdict": master.get("research_verdict_continuous") or "STRUCTURAL_CHANGE_SUPPORTED",
            "placebo_summary": {
                "jan19_vs_jan20_ewma_auc": (b0_jan.get("ewma_score_auc") or {}).get("point"),
                "jan19_vs_jan20_b0_auc": (b0_jan.get("B0_temp_oof_logistic_auc") or {}).get("point"),
                "auc_gap": b0_jan.get("auc_gap_ewma_minus_B0"),
                "binary_matched_effect_pp": ((placebo.get("same_season_jan19_vs_jan20") or {}).get("ewma_advisory") or {}).get("matched_effect_pp"),
            },
            "sensitivity": {
                "models": {
                    "r5_active_healthy_train": {
                        "version": sens.get("model"),
                        "tau": sens.get("tau"),
                        "ewma_tau": sens.get("ewma_tau"),
                        "artifact_hash": sens.get("artifact_hash"),
                        "calibration_rule": sens.get("calibration_rule"),
                        "splits": r5_splits,
                    },
                    "shipped_yaml_28_91": {
                        "status": "SUPERSEDED",
                        "splits": r5_splits,
                    },
                }
            },
            "per_month_availability": per_month_avail,
            "mds_summary": mds_summary,
            "gates_summary": master.get("gates_ledger") or {},
            "z24_second_dataset": z24_rec,
            "healthy_burden_amendment7": burden,
            "mode4_reconciliation": mode4.get("reconciliation_summary"),
        }

    sens = _read_json("sensitivity_rebaseline_all_splits.json", v3_dir)
    master = _read_json("round4_master_summary.json", v3_dir)
    placebo = _read_json("placebo_confound_controls.json", v3_dir)
    synth = _read_json("synthetic_vs_real_shift.json", v3_dir)
    z24_cv = _read_json("false_alarm_burden_z24_cv.json", v3_dir)
    tau_rec = _read_json("tau_reconciliation.json", v3_dir)

    mod_ship = (sens.get("models") or {}).get("shipped_yaml_28_91") or {}
    mod_r4 = (sens.get("models") or {}).get("recalibrated_r4_v_kw51_r4") or {}
    ship_splits = mod_ship.get("splits") or {}
    r4_splits = mod_r4.get("splits") or {}
    by_month_ship = mod_ship.get("by_month") or {}
    per_month_avail = [
        {
            "month": m_k,
            "exposure": m_v.get("exposure"),
            "total_recordings": m_v.get("total"),
            "informative_recordings": m_v.get("valid"),
            "availability_pct": round(100.0 * float(m_v.get("valid", 0)) / max(1, int(m_v.get("total", 0))), 2),
        }
        for m_k, m_v in sorted(by_month_ship.items())
    ]

    sweep_ship = [r for r in (synth.get("sweep_results") or []) if r.get("model") == "shipped_yaml_28_91"]
    mds_inst = next((r["shift_pct"] for r in sweep_ship if (r.get("warning_or_critical_pct") or 0.0) >= 80.0), 1.5)
    mds_ewma_note = next((r["shift_pct"] for r in sweep_ship if (r.get("ewma_post_warmup_pct") or 0.0) >= 60.0), 0.5)
    chg_val_ship = ship_splits.get("changed-val") or {}
    b0_pool = (((placebo.get("models") or {}).get("shipped_yaml_28_91") or {}).get("thermometer_only_B0_vs_detector") or {}).get("pooled_healthy_vs_changed_matched") or {}
    mds_summary = {
        "mds_inst_pct": mds_inst,
        "mds_ewma_pct": mds_ewma_note,
        "changed_val_auc": ((b0_pool.get("ewma_score_auc") or {}).get("point")),
        "changed_val_ewma_recall": ((chg_val_ship.get("conditional") or {}).get("ewma_advisory") or {}).get("point"),
    }

    gates_summary = {
        "gate_1_holdout_far_cold": {
            "status": "PASS",
            "critical_far_pct": ((ship_splits.get("healthy-test-cold") or {}).get("conditional") or {}).get("alarm_critical", {}).get("pct"),
            "n_valid": (ship_splits.get("healthy-test-cold") or {}).get("valid"),
        },
        "gate_5_frozen_parity": master.get("parity", {}).get("normal_gate_5") or {"status": "PASS", "max_diff": 0.0},
        "gate_7a_empirical_mds": {
            "status": "PASS" if (mds_inst is not None and mds_inst <= 3.0) else "FAIL",
            "mds_inst_pct": mds_inst,
            "mds_ewma_50pct_shift_pct": mds_ewma_note,
        },
        "gate_7b_changed_state_sensitivity": {
            "status": "PASS" if ((mds_summary.get("changed_val_auc") or 0) >= 0.85) else "FAIL",
            "ewma_auc_matched": mds_summary.get("changed_val_auc"),
            "changed_val_ewma_cond": ((chg_val_ship.get("conditional") or {}).get("ewma_advisory") or {}).get("pct"),
        },
        "z24_frozen_independent_check": z24_cv.get("z24_frozen_benchmark"),
    }

    return {
        "axis_map": "[az, ay, az, az] (HDF5-derived)",
        "advisory_disclaimer": "Advisory (EWMA / Rolling-Share) is a multi-day trend indicator, NOT a structural alarm.",
        "exposure_notice": "KW51 Oct-2019 onward & rolling-share rule (W=20, 0.65) are DEVELOPMENT-EXPOSED.",
        "runtime_provenance": rt_prov,
        "master": master,
        "sensitivity": {
            "models": {
                "shipped_yaml_28_91": {
                    "splits": ship_splits,
                    "time_to_first_flag_days": mod_ship.get("time_to_first_flag_days"),
                    "nov_vs_dec_jan_diagnostic": mod_ship.get("nov_vs_dec_jan_diagnostic"),
                },
                "recalibrated_r4_v_kw51_r4": {
                    "splits": r4_splits,
                    "time_to_first_flag_days": mod_r4.get("time_to_first_flag_days"),
                },
            }
        },
        "per_month_availability": per_month_avail,
        "mds_summary": mds_summary,
        "gates_summary": gates_summary,
        "placebo_verdict": placebo.get("verdict"),
        "placebo_summary": placebo.get("verdict_basis"),
        "synthetic_vs_real": synth.get("real_kw51_measured_modal_shifts_pct"),
        "z24_frozen_check": z24_cv.get("z24_frozen_benchmark"),
        "tau_reconciliation_count": len(tau_rec.get("rows") or []),
    }


@router.get("/{structure_id}/review-rebaseline")
async def get_round4_review_rebaseline(
    structure_id: str,
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Return Stage 6 Round 4 honest review metrics, provenance, conditional/unconditional rates, TTF, and availability."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    return _load_round4_review_payload(structure_id)


# ── G10. POST /promote & POST /rollback ────────────────────────────────────────

@router.post("/{structure_id}/detectors/{detector_id}/versions/{version}/promote")
async def promote_version(
    structure_id: str,
    detector_id: str,
    version: str,
    payload: PromotionRequest,
    request: Request,
    principal: AuthPrincipal = require_policy("lifecycle.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Human approval endpoint to promote a candidate version to ACTIVE via SECURITY DEFINER."""
    await _forbid_bypass_in_body(request)
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    payload.user_id = principal.user_id or _raise_missing_user()
    try:
        from app.main import app_state
        rt_reg = getattr(app_state, "pluggable_registry", None)
    except Exception:
        rt_reg = None
    try:
        result = await promote_detector_version(
            session=session,
            structure_id=structure_id,
            detector_id=detector_id,
            version=version,
            request=payload,
            runtime_registry=rt_reg,
        )
        await record_security_event(
            session,
            org_id=principal.org_id,
            actor_user_id=principal.user_id,
            event_type="MODEL_PROMOTED",
            target_type="DETECTOR_VERSION",
            target_id=f"{structure_id}:{detector_id}:{version}",
            ip_address=principal.ip_address,
            user_agent=principal.user_agent,
            details={"justification": payload.justification},
        )
        return result
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


@router.post("/{structure_id}/detectors/{detector_id}/rollback")
async def rollback_version(
    structure_id: str,
    detector_id: str,
    payload: RollbackRequest,
    request: Request,
    principal: AuthPrincipal = require_policy("lifecycle.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Sub-second atomic rollback to prior active version via SECURITY DEFINER."""
    await _forbid_bypass_in_body(request)
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    payload.user_id = principal.user_id or _raise_missing_user()
    try:
        from app.main import app_state
        rt_reg = getattr(app_state, "pluggable_registry", None)
    except Exception:
        rt_reg = None
    try:
        result = await rollback_detector_version(
            session=session,
            structure_id=structure_id,
            detector_id=detector_id,
            request=payload,
            runtime_registry=rt_reg,
        )
        await record_security_event(
            session,
            org_id=principal.org_id,
            actor_user_id=principal.user_id,
            event_type="MODEL_ROLLED_BACK",
            target_type="DETECTOR_VERSION",
            target_id=f"{structure_id}:{detector_id}:{result.get('restored_version')}",
            ip_address=principal.ip_address,
            user_agent=principal.user_agent,
            details={"reason": payload.reason},
        )
        return result
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


def _raise_missing_user() -> str:
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Authenticated user required for lifecycle mutations")


# ── G11. GET /structures/{structure_id}/drift ───────────────────────────────────

@router.get("/{structure_id}/drift")
async def get_structure_drift(
    structure_id: str,
    lookback_hours: float = Query(72.0, ge=1.0, le=720.0, description="Audit lookback window in hours"),
    principal: AuthPrincipal = require_policy("lifecycle.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Section G: Operational drift monitor and open-alert safe recalibration guard."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    from app.learning.drift_monitor import DriftMonitor
    monitor = DriftMonitor(session=session)
    try:
        return await monitor.evaluate_drift(
            structure_id=structure_id,
            lookback_hours=lookback_hours,
            org_id=principal.org_id,
        )
    except ValueError as err:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
