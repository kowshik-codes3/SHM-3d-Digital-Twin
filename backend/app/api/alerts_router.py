"""Stage 7 REST API Router for Alert Lifecycle, Notifications, Rules, Channels, Maintenance Windows & Feedback.

Preserves 100% backward compatibility with existing /api/v1/alerts endpoints (including 567 migrated rows),
enforces per-route sliding-window rate limits, masks write-only secrets, and isolates human feedback
from calibration/threshold modules. Designed for drop-in Stage 8 auth dependency substitution.
"""

from __future__ import annotations

import datetime
import hashlib
import time
from collections import defaultdict, deque
from typing import Any, Deque, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.alerts.policy import AlertClass, AlertLifecycleStatus, AlertSeverity, FalseAlarmReason
from app.alerts.service import AlertService
from app.auth.dependencies import (
    AuthPrincipal,
    get_scoped_session,
    record_security_event,
    require_policy,
)
from app.auth.policy import ROLE_MAINTENANCE
from app.core.config import is_production_env, settings
from app.db.models import (
    Alert,
    ChannelConfig,
    Contact,
    DetectorOutputRecord,
    FalseAlarmFeedback,
    MaintenanceWindow,
    NotificationAttempt,
    NotificationJob,
    NotificationRule,
    Recording,
    SpectralEstimate,
    Structure,
)
from app.db.repositories.alert_repository import AlertRepository
from app.db.session import get_app_session_maker
from app.notifications.channels.base import DeliveryResult
from app.notifications.channels.email_smtp import SMTPEmailChannel
from app.notifications.channels.webhook import SignedWebhookChannel
from app.notifications.secrets import (
    decrypt_secret_ref,
    encrypt_secret,
    generate_unsubscribe_token,
    hash_unsubscribe_token,
    mask_secret_ref,
)
from app.notifications.ssrf import SSRFError, validate_and_pin_url

router = APIRouter(prefix="/api/v1", tags=["Stage 7 Alerts & Notifications"])
demo_alerts_router = APIRouter(prefix="/api/v1", tags=["Stage 8 Demo Admin"])


async def _ensure_structure_in_org(session: AsyncSession, structure_id: str, org_id: str) -> None:
    row = (
        await session.execute(
            select(Structure.structure_id).where(Structure.org_id == org_id, Structure.structure_id == structure_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Resource not found")


def _principal_actor(principal: AuthPrincipal) -> str:
    return principal.user_id or (f"apikey:{principal.api_key_id}" if principal.api_key_id else "authenticated")


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter dependency for mutating and sensitive routes."""

    def __init__(self, max_requests: int = 60, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        self._hits.clear()

    def check(self, key: str) -> None:
        now = time.monotonic()
        dq = self._hits[key]
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= self.max_requests:
            raise HTTPException(status_code=429, detail=f"Rate limit exceeded ({self.max_requests} requests/{int(self.window_seconds)}s)")
        dq.append(now)


mutating_rate_limiter = SlidingWindowRateLimiter(max_requests=60, window_seconds=60.0)
test_send_rate_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60.0)
unsubscribe_rate_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=60.0)


def _rate_limit_mutating(request: Request) -> None:
    client = request.client.host if request.client else "local"
    p: Optional[AuthPrincipal] = getattr(request.state, "auth_principal", None)
    actor = p.user_id if p and p.user_id else (p.api_key_id if p else "anon")
    mutating_rate_limiter.check(f"mut:{client}:{actor}")


def _rate_limit_test_send(request: Request) -> None:
    client = request.client.host if request.client else "local"
    p: Optional[AuthPrincipal] = getattr(request.state, "auth_principal", None)
    actor = p.user_id if p and p.user_id else "anon"
    test_send_rate_limiter.check(f"test:{client}:{actor}")


def _rate_limit_unsubscribe(request: Request) -> None:
    client = request.client.host if request.client else "local"
    unsubscribe_rate_limiter.check(f"unsub:{client}")


# ── OpenAPI Pydantic Schemas ───────────────────────────────────────────────────


class AlertRecordResponse(BaseModel):
    id: int
    structure_id: str
    structure_name: str
    timestamp: float
    system_status: str
    localized_defect_node: Optional[str]
    acknowledged: bool
    created_at: str
    alert_class: str = "STRUCTURAL"
    alert_subtype: Optional[str] = None
    severity: str = "WARNING"
    lifecycle_status: str = "OPEN"
    condition_cleared: bool = False
    is_flapping: bool = False
    flapping_count: int = 0
    occurrence_count: int = 1
    first_seen: Optional[str] = None
    last_seen: Optional[str] = None
    detector_id: Optional[str] = None
    detector_version: Optional[str] = None
    config_version: Optional[int] = None
    source_mode: str = "live"
    run_namespace: str = "live"
    suppressed_reason: Optional[str] = None
    migrated: bool = False


class AlertDetailResponse(AlertRecordResponse):
    nodes: Dict[str, Any]
    affected_items: List[str] = Field(default_factory=list)
    coverage_flags: Dict[str, Any] = Field(default_factory=dict)
    evidence_from: Optional[str] = None
    evidence_to: Optional[str] = None
    event_id: Optional[int] = None
    history: List[Dict[str, Any]] = Field(default_factory=list)
    notification_jobs: List[Dict[str, Any]] = Field(default_factory=list)
    evidence_series: Dict[str, Any] = Field(default_factory=dict)


class AlertListResponse(BaseModel):
    alerts: List[AlertRecordResponse]
    total: int
    limit: int
    offset: int
    demo_mode: bool = False


class AlertStatsResponse(BaseModel):
    structure_id: str
    total: int
    critical: int
    warning: int
    acknowledged: int
    unacknowledged: int


class AcknowledgeRequest(BaseModel):
    actor: Optional[str] = None
    note: Optional[str] = None


class BulkAcknowledgeRequest(BaseModel):
    alert_ids: List[int] = Field(..., min_length=1, max_length=200)
    actor: Optional[str] = None
    note: Optional[str] = None


class ResolveRequest(BaseModel):
    note: Optional[str] = None
    actor: Optional[str] = None


class FalseAlarmRequest(BaseModel):
    reason_code: FalseAlarmReason
    note: Optional[str] = Field(None, min_length=1, max_length=2000)
    actor: Optional[str] = None


class ReopenRequest(BaseModel):
    reason: Optional[str] = None
    note: Optional[str] = None
    actor: Optional[str] = None


class NotificationRuleIn(BaseModel):
    alert_class: AlertClass
    min_severity: Optional[AlertSeverity] = None
    recipient_contact_ids: List[int] = Field(default_factory=list)
    escalation_contact_ids: List[int] = Field(default_factory=list)
    channel_config_ids: List[int] = Field(default_factory=list)
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    critical_overrides_quiet: bool = True
    cooldown_seconds: int = Field(1800, ge=0, le=86400)
    reminder_interval_seconds: int = Field(1800, ge=60, le=86400)
    max_reminders: int = Field(3, ge=0, le=20)
    escalation_delay_seconds: int = Field(3600, ge=60, le=86400)
    digest_only: bool = False
    enabled: bool = True


class MaintenanceWindowIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    reason: str = Field(..., min_length=1, max_length=2000)
    start_time: datetime.datetime
    end_time: datetime.datetime
    suppress_structural: bool = False
    alert_classes: List[str] = Field(default_factory=lambda: ["MAINTENANCE", "ADVISORY"])
    boundary_mode: str = Field("[)", pattern="^(\\[\\)|\\[\\])$")


class ContactIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    role: str = Field("OPERATOR", max_length=64)
    email: Optional[str] = None
    slack_handle: Optional[str] = None
    is_active: bool = True
    oncall_schedule: Dict[str, Any] = Field(default_factory=dict)


class ChannelConfigIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    channel_type: str = Field(..., pattern="^(IN_APP|EMAIL|SLACK|WEBHOOK|MAILPIT|MOCK)$")
    endpoint_or_host: Optional[str] = None
    secret_env_var: Optional[str] = Field(None, description="Env var name e.g. SLACK_WEBHOOK_OPS")
    secret_plaintext: Optional[str] = Field(None, description="Write-only secret/webhook URL; MultiFernet-encrypted at rest")
    is_test_sink: bool = False
    enabled: bool = True


class TestSendRequest(BaseModel):
    channel_config_id: Optional[int] = None
    contact_id: Optional[int] = None
    recipient_email: Optional[str] = None
    webhook_url: Optional[str] = None
    channel_type: str = Field("MAILPIT", pattern="^(EMAIL|SLACK|WEBHOOK|MAILPIT|MOCK)$")


class WebhookNotificationPayload(BaseModel):
    """OpenAPI documented schema for outbound signed webhooks (see docs/WEBHOOKS.md)."""
    schema_version: str = "1.0"
    event_type: str
    is_test: bool = False
    delivery_id: str
    source_mode: str = "live"
    run_namespace: str = "live"
    alert: Dict[str, Any]
    links: Dict[str, Optional[str]]


# ── Helper Time Parsing ────────────────────────────────────────────────────────


def _parse_iso_opt(raw: Optional[str]) -> Optional[datetime.datetime]:
    if not raw:
        return None
    dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _get_repo() -> AlertRepository:
    return AlertRepository()


# ── Alerts List, Stats, Detail & Lifecycle Transitions ─────────────────────────


@router.get("/alerts", response_model=AlertListResponse, summary="List Anomaly & Operational Alerts")
async def list_alerts(
    structure: Optional[str] = Query(None, description="Filter by structure ID (alias)"),
    structure_id: Optional[str] = Query(None, description="Filter by structure ID"),
    status: Optional[str] = Query(None, description="WARNING|CRITICAL (system_status) OR OPEN|ACKNOWLEDGED|RESOLVED|FALSE_ALARM|SUPPRESSED|REOPENED (lifecycle_status)"),
    lifecycle_status: Optional[str] = Query(None, description="Explicit lifecycle status filter"),
    alert_class: Optional[str] = Query(None, alias="class", description="STRUCTURAL|ADVISORY|MAINTENANCE|ALL (defaults to STRUCTURAL when unspecified for legacy compatibility)"),
    severity: Optional[str] = Query(None, description="INFO|WARNING|CRITICAL"),
    acknowledged: Optional[bool] = Query(None),
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    q: Optional[str] = Query(None, description="Search structure, node, detector, or suppression reason"),
    include_demo: Optional[bool] = Query(None, description="Include source_mode='demo' alerts (defaults to is_demo_mode_active)"),
    source_mode: Optional[str] = Query(None, description="Filter by source_mode (live|demo|replay|shadow|evaluation)"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    principal: AuthPrincipal = require_policy("alerts.read"),
) -> AlertListResponse:
    """Returns deterministically ordered paginated alerts scoped strictly to authenticated org & role."""
    target_struct = structure or structure_id
    if principal.role == ROLE_MAINTENANCE:
        if alert_class and alert_class.upper().strip() in ("STRUCTURAL", "ADVISORY"):
            raise HTTPException(status_code=403, detail="Role 'maintenance' cannot access STRUCTURAL or ADVISORY alerts")
        resolved_class = "MAINTENANCE"
        allowed_classes: Optional[List[str]] = ["MAINTENANCE"]
    else:
        resolved_class = alert_class
        if resolved_class is None and severity is None and lifecycle_status is None and from_ts is None and to_ts is None and q is None and source_mode is None and include_demo is None:
            if not (status and status.upper().strip() in ("OPEN", "ACKNOWLEDGED", "RESOLVED", "FALSE_ALARM", "SUPPRESSED", "REOPENED")):
                resolved_class = "STRUCTURAL"
        if resolved_class is None:
            resolved_class = "ALL"
        allowed_classes = None

    records, total = await _get_repo().get_alerts(
        structure_id=target_struct,
        status=status,
        acknowledged=acknowledged,
        limit=limit,
        offset=offset,
        alert_class=resolved_class,
        lifecycle_status=lifecycle_status,
        severity=severity,
        from_ts=_parse_iso_opt(from_ts),
        to_ts=_parse_iso_opt(to_ts),
        q=q,
        org_id=principal.org_id,
        include_demo=include_demo if settings.is_demo_mode_active() else False,
        source_mode=source_mode,
        allowed_classes=allowed_classes,
    )
    return AlertListResponse(
        alerts=[AlertRecordResponse(**r.__dict__) for r in records],
        total=total,
        limit=limit,
        offset=offset,
        demo_mode=bool(settings.is_demo_mode_active()),
    )


@router.get("/alerts/stats", response_model=List[AlertStatsResponse], summary="Alert Summary Stats")
async def get_alert_stats(
    structure_id: Optional[str] = Query(None),
    alert_class: Optional[str] = Query("STRUCTURAL", alias="class"),
    include_demo: Optional[bool] = Query(None),
    source_mode: Optional[str] = Query(None),
    principal: AuthPrincipal = require_policy("alerts.read"),
) -> List[AlertStatsResponse]:
    """Returns alert count breakdown per structure scoped strictly to caller org and role."""
    if principal.role == ROLE_MAINTENANCE:
        if alert_class and alert_class.upper().strip() in ("STRUCTURAL", "ADVISORY"):
            raise HTTPException(status_code=403, detail="Role 'maintenance' cannot access STRUCTURAL or ADVISORY stats")
        eff_class: Optional[str] = "MAINTENANCE"
        allowed_classes: Optional[List[str]] = ["MAINTENANCE"]
    else:
        eff_class = alert_class
        allowed_classes = None

    stats = await _get_repo().get_stats(
        structure_id=structure_id,
        alert_class=eff_class,
        include_demo=include_demo if settings.is_demo_mode_active() else False,
        source_mode=source_mode,
        org_id=principal.org_id,
        allowed_classes=allowed_classes,
    )
    return [AlertStatsResponse(**s.__dict__) for s in stats]


@demo_alerts_router.post("/demo/reset", dependencies=[Depends(_rate_limit_mutating)], summary="Reset Demo Mode Alerts Safely")
@demo_alerts_router.post("/alerts/demo-reset", dependencies=[Depends(_rate_limit_mutating)], summary="Reset Demo Mode Alerts Safely")
async def reset_demo_alerts(
    principal: AuthPrincipal = require_policy("demo.actions"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Safely resolves active source_mode='demo' alerts (org_admin + DEMO_MODE=true + non-prod only)."""
    if is_production_env() or not settings.is_demo_mode_active():
        raise HTTPException(status_code=404, detail="Not found")
    actor = _principal_actor(principal)
    org_id = principal.org_id
    svc = AlertService()
    now = datetime.datetime.now(datetime.timezone.utc)
    demo_alerts = (
        await session.execute(
            select(Alert).where(
                Alert.org_id == org_id,
                Alert.source_mode == "demo",
                Alert.run_namespace != "demo_reset",
            ).order_by(Alert.id.asc())
        )
    ).scalars().all()

    resolved_count = 0
    for a in demo_alerts:
        if a.lifecycle_status in ("OPEN", "ACKNOWLEDGED", "REOPENED", "SUPPRESSED"):
            await svc.apply_user_transition(
                session,
                alert_id=a.id,
                target_status="RESOLVED",
                actor=actor,
                reason="DEMO_RESET",
                note="Reset via demo reset action",
                now=now,
                auth_origin="authenticated",
            )
            resolved_count += 1
        a.run_namespace = "demo_reset"
        a.updated_at = now

    pending_jobs = (
        await session.execute(
            select(NotificationJob).where(
                NotificationJob.org_id == org_id,
                NotificationJob.source_mode == "demo",
                NotificationJob.status.in_(("QUEUED", "FAILED", "SENDING")),
            )
        )
    ).scalars().all()
    suppressed_jobs = 0
    for j in pending_jobs:
        j.status = "SUPPRESSED"
        j.claimed_at = None
        suppressed_jobs += 1

    # Also reset simulator faults on active demo runtimes if running in FastAPI
    try:
        from app.main import app_state
        from app.ingestion.simulator_source import SimulatorSource

        for rt in app_state.structure_registry._runtimes.values():
            if getattr(rt, "source_mode", "live") == "demo":
                if isinstance(rt.ingestion_source, SimulatorSource):
                    rt.ingestion_source.clear_faults()
                rt.state_machine.reset()
                rt._last_persisted_status = "NORMAL"
    except Exception:
        pass

    await session.flush()
    return {
        "status": "reset",
        "demo_alerts_cleared": len(demo_alerts),
        "active_resolved": resolved_count,
        "jobs_suppressed": suppressed_jobs,
    }


@router.get("/alerts/{alert_id}", response_model=AlertDetailResponse, summary="Get Alert Detail & History")
async def get_alert_detail(
    alert_id: int,
    principal: AuthPrincipal = require_policy("alerts.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> AlertDetailResponse:
    """Returns full alert detail, history timeline, delivery status, and evidence series snippet."""
    allowed_cls = ["MAINTENANCE"] if principal.role == ROLE_MAINTENANCE else None
    try:
        detail = await _get_repo().get_alert(alert_id, org_id=principal.org_id, allowed_classes=allowed_cls)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if detail is None:
        raise HTTPException(status_code=404, detail="Resource not found")

    evidence_series: Dict[str, Any] = {"frequencies": [], "detector_scores": []}
    if detail.evidence_from and detail.evidence_to and principal.role != ROLE_MAINTENANCE:
        t0 = _parse_iso_opt(detail.evidence_from) - datetime.timedelta(minutes=30)  # type: ignore[operator]
        t1 = _parse_iso_opt(detail.evidence_to) + datetime.timedelta(minutes=30)    # type: ignore[operator]
        spec_rows = (
            await session.execute(
                select(SpectralEstimate.time, SpectralEstimate.mode_name, SpectralEstimate.frequency_hz, SpectralEstimate.temperature_c)
                .where(
                    SpectralEstimate.org_id == principal.org_id,
                    SpectralEstimate.structure_id == detail.structure_id,
                    SpectralEstimate.time >= t0,
                    SpectralEstimate.time <= t1,
                )
                .order_by(SpectralEstimate.time.asc())
                .limit(200)
            )
        ).all()
        det_rows = (
            await session.execute(
                select(DetectorOutputRecord.time, DetectorOutputRecord.detector_id, DetectorOutputRecord.score, DetectorOutputRecord.score_detail, DetectorOutputRecord.state)
                .where(
                    DetectorOutputRecord.org_id == principal.org_id,
                    DetectorOutputRecord.structure_id == detail.structure_id,
                    DetectorOutputRecord.time >= t0,
                    DetectorOutputRecord.time <= t1,
                )
                .order_by(DetectorOutputRecord.time.asc())
                .limit(200)
            )
        ).all()
        evidence_series = {
            "frequencies": [
                {"time": r.time.isoformat(), "mode": r.mode_name, "hz": r.frequency_hz, "temp_c": r.temperature_c}
                for r in spec_rows
            ],
            "detector_scores": [
                {"time": r.time.isoformat(), "detector_id": r.detector_id, "score": r.score, "tau": (r.score_detail or {}).get("tau"), "state": r.state}
                for r in det_rows
            ],
        }

    return AlertDetailResponse(**detail.__dict__, evidence_series=evidence_series)


@router.post("/alerts/{alert_id}/acknowledge", dependencies=[Depends(_rate_limit_mutating)], summary="Acknowledge Alert")
async def acknowledge_alert(
    alert_id: int,
    body: Optional[AcknowledgeRequest] = None,
    principal: AuthPrincipal = require_policy("alerts.acknowledge"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    existing = (
        await session.execute(select(Alert).where(Alert.id == alert_id, Alert.org_id == principal.org_id))
    ).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    if principal.role == ROLE_MAINTENANCE and existing.alert_class != "MAINTENANCE":
        raise HTTPException(status_code=403, detail="Role 'maintenance' can only acknowledge MAINTENANCE alerts")

    resolved_actor = _principal_actor(principal)
    note = body.note if body else None
    svc = AlertService()
    try:
        alert = await svc.apply_user_transition(
            session,
            alert_id=alert_id,
            target_status="ACKNOWLEDGED",
            actor=resolved_actor,
            note=note,
            auth_origin="authenticated",
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Resource not found")
    except ValueError as err:
        if existing.acknowledged:
            return {"status": "success", "alert_id": alert_id, "acknowledged": True, "lifecycle_status": existing.lifecycle_status}
        raise HTTPException(status_code=400, detail=str(err))
    return {"status": "success", "alert_id": alert_id, "acknowledged": True, "lifecycle_status": alert.lifecycle_status}


@router.post("/alerts/bulk-acknowledge", dependencies=[Depends(_rate_limit_mutating)], summary="Bulk Acknowledge Non-Critical Alerts")
async def bulk_acknowledge_alerts(
    req: BulkAcknowledgeRequest,
    principal: AuthPrincipal = require_policy("alerts.lifecycle_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Bulk acknowledge non-CRITICAL alerts within org; CRITICAL alerts must be reviewed individually."""
    rows = (
        await session.execute(select(Alert).where(Alert.org_id == principal.org_id, Alert.id.in_(req.alert_ids)))
    ).scalars().all()
    if not rows:
        raise HTTPException(status_code=404, detail="Resource not found")
    crit_ids = [r.id for r in rows if r.severity == "CRITICAL"]
    if crit_ids:
        raise HTTPException(status_code=400, detail=f"Bulk acknowledge forbidden for CRITICAL alerts: {crit_ids}")
    svc = AlertService()
    actor = _principal_actor(principal)
    updated = []
    for r in rows:
        if r.lifecycle_status in ("OPEN", "REOPENED"):
            await svc.apply_user_transition(
                session,
                alert_id=r.id,
                target_status="ACKNOWLEDGED",
                actor=actor,
                note=req.note or "Bulk acknowledged",
                auth_origin="authenticated",
            )
            updated.append(r.id)
    return {"status": "success", "acknowledged_ids": updated, "acknowledged_count": len(updated)}


@router.post("/alerts/{alert_id}/resolve", dependencies=[Depends(_rate_limit_mutating)], summary="Resolve Alert")
async def resolve_alert(
    alert_id: int,
    req: Optional[ResolveRequest] = None,
    principal: AuthPrincipal = require_policy("alerts.lifecycle_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    existing = (
        await session.execute(select(Alert.id).where(Alert.id == alert_id, Alert.org_id == principal.org_id))
    ).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    svc = AlertService()
    try:
        alert = await svc.apply_user_transition(
            session,
            alert_id=alert_id,
            target_status="RESOLVED",
            actor=_principal_actor(principal),
            note=req.note if req else None,
            auth_origin="authenticated",
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Resource not found")
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    return {"status": "success", "alert_id": alert_id, "lifecycle_status": alert.lifecycle_status}


@router.post("/alerts/{alert_id}/false-alarm", dependencies=[Depends(_rate_limit_mutating)], summary="Mark Alert as False Alarm")
async def mark_false_alarm(
    alert_id: int,
    req: FalseAlarmRequest,
    principal: AuthPrincipal = require_policy("alerts.lifecycle_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Marks alert FALSE_ALARM (terminal) and records immutable feedback for human review only."""
    existing = (
        await session.execute(select(Alert.id).where(Alert.id == alert_id, Alert.org_id == principal.org_id))
    ).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    svc = AlertService()
    try:
        alert = await svc.apply_user_transition(
            session,
            alert_id=alert_id,
            target_status="FALSE_ALARM",
            actor=_principal_actor(principal),
            false_alarm_reason=req.reason_code.value if hasattr(req.reason_code, "value") else str(req.reason_code),
            note=req.note,
            auth_origin="authenticated",
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Resource not found")
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    return {"status": "success", "alert_id": alert_id, "lifecycle_status": alert.lifecycle_status}


@router.post("/alerts/{alert_id}/reopen", dependencies=[Depends(_rate_limit_mutating)], summary="Reopen Resolved Alert")
async def reopen_alert(
    alert_id: int,
    req: Optional[ReopenRequest] = None,
    principal: AuthPrincipal = require_policy("alerts.lifecycle_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    existing = (
        await session.execute(select(Alert.id).where(Alert.id == alert_id, Alert.org_id == principal.org_id))
    ).scalar_one_or_none()
    if existing is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    svc = AlertService()
    try:
        alert = await svc.apply_user_transition(
            session,
            alert_id=alert_id,
            target_status="REOPENED",
            actor=_principal_actor(principal),
            reason=req.reason if req else None,
            note=req.note if req else None,
            auth_origin="authenticated",
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Resource not found")
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    return {"status": "success", "alert_id": alert_id, "lifecycle_status": alert.lifecycle_status}


# ── Notification Rules & Maintenance Windows ─────────────────────────────────


@router.get("/structures/{structure_id}/notification-rules", summary="List Structure Notification Rules")
async def list_notification_rules(
    structure_id: str,
    principal: AuthPrincipal = require_policy("alerts.config_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> List[Dict[str, Any]]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rows = (
        await session.execute(
            select(NotificationRule).where(
                NotificationRule.org_id == principal.org_id,
                NotificationRule.structure_id == structure_id,
            ).order_by(NotificationRule.id.asc())
        )
    ).scalars().all()
    return [
        {
            "id": r.id,
            "structure_id": r.structure_id,
            "alert_class": r.alert_class,
            "min_severity": r.min_severity,
            "recipient_contact_ids": r.recipient_contact_ids,
            "escalation_contact_ids": r.escalation_contact_ids,
            "channel_config_ids": r.channel_config_ids,
            "quiet_hours_start": r.quiet_hours_start,
            "quiet_hours_end": r.quiet_hours_end,
            "critical_overrides_quiet": r.critical_overrides_quiet,
            "cooldown_seconds": r.cooldown_seconds,
            "reminder_interval_seconds": r.reminder_interval_seconds,
            "max_reminders": r.max_reminders,
            "escalation_delay_seconds": r.escalation_delay_seconds,
            "digest_only": r.digest_only,
            "enabled": r.enabled,
        }
        for r in rows
    ]


@router.post("/structures/{structure_id}/notification-rules", dependencies=[Depends(_rate_limit_mutating)], summary="Create Structure Notification Rule")
@router.put("/structures/{structure_id}/notification-rules", dependencies=[Depends(_rate_limit_mutating)], summary="Upsert Structure Notification Rule")
async def upsert_notification_rule(
    structure_id: str,
    req: NotificationRuleIn,
    principal: AuthPrincipal = require_policy("alerts.config_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    org_id = principal.org_id
    effective_min_sev = (
        req.min_severity.value
        if req.min_severity is not None
        else (AlertSeverity.CRITICAL.value if req.alert_class == AlertClass.STRUCTURAL else AlertSeverity.INFO.value)
    )
    existing = (
        await session.execute(
            select(NotificationRule).where(
                NotificationRule.org_id == org_id,
                NotificationRule.structure_id == structure_id,
                NotificationRule.alert_class == req.alert_class.value,
            )
        )
    ).scalar_one_or_none()
    if existing:
        existing.min_severity = effective_min_sev
        existing.recipient_contact_ids = list(req.recipient_contact_ids)
        existing.escalation_contact_ids = list(req.escalation_contact_ids)
        existing.channel_config_ids = list(req.channel_config_ids)
        existing.quiet_hours_start = req.quiet_hours_start
        existing.quiet_hours_end = req.quiet_hours_end
        existing.critical_overrides_quiet = req.critical_overrides_quiet
        existing.cooldown_seconds = req.cooldown_seconds
        existing.reminder_interval_seconds = req.reminder_interval_seconds
        existing.max_reminders = req.max_reminders
        existing.escalation_delay_seconds = req.escalation_delay_seconds
        existing.digest_only = req.digest_only
        existing.enabled = req.enabled
        row = existing
    else:
        row = NotificationRule(
            org_id=org_id,
            structure_id=structure_id,
            alert_class=req.alert_class.value,
            min_severity=effective_min_sev,
            recipient_contact_ids=list(req.recipient_contact_ids),
            escalation_contact_ids=list(req.escalation_contact_ids),
            channel_config_ids=list(req.channel_config_ids),
            quiet_hours_start=req.quiet_hours_start,
            quiet_hours_end=req.quiet_hours_end,
            critical_overrides_quiet=req.critical_overrides_quiet,
            cooldown_seconds=req.cooldown_seconds,
            reminder_interval_seconds=req.reminder_interval_seconds,
            max_reminders=req.max_reminders,
            escalation_delay_seconds=req.escalation_delay_seconds,
            digest_only=req.digest_only,
            enabled=req.enabled,
        )
        session.add(row)
    await session.flush()
    return {"status": "saved", "id": row.id, "structure_id": structure_id, "alert_class": row.alert_class}


@router.get("/structures/{structure_id}/maintenance-windows", summary="List Maintenance Windows")
async def list_maintenance_windows(
    structure_id: str,
    principal: AuthPrincipal = require_policy("alerts.config_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> List[Dict[str, Any]]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rows = (
        await session.execute(
            select(MaintenanceWindow).where(
                MaintenanceWindow.org_id == principal.org_id,
                MaintenanceWindow.structure_id == structure_id,
            ).order_by(desc(MaintenanceWindow.start_time))
        )
    ).scalars().all()
    return [
        {
            "id": w.id,
            "structure_id": w.structure_id,
            "title": w.title,
            "reason": w.reason,
            "start_time": w.start_time.isoformat(),
            "end_time": w.end_time.isoformat(),
            "suppress_structural": w.suppress_structural,
            "alert_classes": w.alert_classes,
            "boundary_mode": w.boundary_mode,
            "created_by": w.created_by,
        }
        for w in rows
    ]


@router.post("/structures/{structure_id}/maintenance-windows", dependencies=[Depends(_rate_limit_mutating)], summary="Create Maintenance Window")
async def create_maintenance_window(
    structure_id: str,
    req: MaintenanceWindowIn,
    principal: AuthPrincipal = require_policy("alerts.config_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    actor = _principal_actor(principal)
    org_id = principal.org_id
    st = req.start_time.replace(tzinfo=datetime.timezone.utc) if req.start_time.tzinfo is None else req.start_time.astimezone(datetime.timezone.utc)
    et = req.end_time.replace(tzinfo=datetime.timezone.utc) if req.end_time.tzinfo is None else req.end_time.astimezone(datetime.timezone.utc)
    if et <= st:
        raise HTTPException(status_code=400, detail="end_time must be strictly after start_time")
    classes = list(req.alert_classes)
    if req.suppress_structural and "STRUCTURAL" not in classes:
        classes.append("STRUCTURAL")
    win = MaintenanceWindow(
        org_id=org_id,
        structure_id=structure_id,
        title=req.title,
        reason=req.reason,
        start_time=st,
        end_time=et,
        suppress_structural=req.suppress_structural,
        alert_classes=classes,
        boundary_mode=req.boundary_mode,
        created_by=actor,
    )
    session.add(win)
    await session.flush()
    return {"status": "created", "id": win.id, "suppress_structural": win.suppress_structural}


@router.delete("/structures/{structure_id}/maintenance-windows/{window_id}", dependencies=[Depends(_rate_limit_mutating)], summary="Delete Maintenance Window")
async def delete_maintenance_window(
    structure_id: str,
    window_id: int,
    principal: AuthPrincipal = require_policy("alerts.config_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    win = (
        await session.execute(
            select(MaintenanceWindow).where(
                MaintenanceWindow.id == window_id,
                MaintenanceWindow.structure_id == structure_id,
                MaintenanceWindow.org_id == principal.org_id,
            )
        )
    ).scalar_one_or_none()
    if win is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    await session.delete(win)
    await session.flush()
    return {"status": "deleted", "id": window_id}


# ── Contacts, Write-Only Masked Channels, Unsubscribe & Test Send ─────────────


@router.get("/contacts", summary="List Contacts")
async def list_contacts(
    principal: AuthPrincipal = require_policy("alerts.config_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> List[Dict[str, Any]]:
    rows = (
        await session.execute(select(Contact).where(Contact.org_id == principal.org_id).order_by(Contact.id.asc()))
    ).scalars().all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "role": c.role,
            "email": c.email,
            "slack_handle": c.slack_handle,
            "is_active": c.is_active,
            "opted_out_classes": c.opted_out_classes,
            "oncall_schedule": c.oncall_schedule,
        }
        for c in rows
    ]


@router.post("/contacts", dependencies=[Depends(_rate_limit_mutating)], summary="Create Notification Contact")
async def create_contact(
    req: ContactIn,
    principal: AuthPrincipal = require_policy("alerts.config_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    org_id = principal.org_id
    raw_token, token_hash = generate_unsubscribe_token()
    c = Contact(
        org_id=org_id,
        name=req.name,
        role=req.role,
        email=req.email,
        slack_handle=req.slack_handle,
        is_active=req.is_active,
        unsubscribe_token_hash=token_hash,
        oncall_schedule=req.oncall_schedule,
    )
    session.add(c)
    await session.flush()
    return {
        "id": c.id,
        "name": c.name,
        "role": c.role,
        "email": c.email,
        "unsubscribe_token_once": raw_token,
    }


@router.get("/contacts/unsubscribe", dependencies=[Depends(_rate_limit_unsubscribe)], summary="Unsubscribe Contact From Non-Critical Class")
@router.post("/contacts/unsubscribe", dependencies=[Depends(_rate_limit_unsubscribe)], summary="Unsubscribe Contact From Non-Critical Class")
async def unsubscribe_contact(
    token: str = Query(..., min_length=16),
    alert_class: str = Query("ADVISORY", pattern="^(ADVISORY|MAINTENANCE)$"),
    _pub: Any = require_policy("contacts.unsubscribe"),
) -> Dict[str, Any]:
    token_hash = hash_unsubscribe_token(token)
    from sqlalchemy import text as sa_text
    sm = get_app_session_maker()
    async with sm() as session:
        async with session.begin():
            row = (
                await session.execute(
                    sa_text("SELECT resolve_unsubscribe_contact(:th, :cls) AS cid"),
                    {"th": token_hash, "cls": alert_class},
                )
            ).mappings().first()
            if row is None or row["cid"] is None:
                raise HTTPException(status_code=404, detail="Invalid or expired unsubscribe token")
            return {"status": "unsubscribed", "contact_id": int(row["cid"]), "opted_out_class": alert_class}


@router.get("/channels", summary="List Channel Configs (Secrets Masked)")
async def list_channels(
    principal: AuthPrincipal = require_policy("channels.admin"),
    session: AsyncSession = Depends(get_scoped_session),
) -> List[Dict[str, Any]]:
    rows = (
        await session.execute(select(ChannelConfig).where(ChannelConfig.org_id == principal.org_id).order_by(ChannelConfig.id.asc()))
    ).scalars().all()
    return [
        {
            "id": ch.id,
            "name": ch.name,
            "channel_type": ch.channel_type,
            "endpoint_or_host": ch.endpoint_or_host if ch.channel_type not in ("SLACK", "WEBHOOK") else "***masked_url***",
            "secret_ref": mask_secret_ref(ch.secret_ref),
            "is_test_sink": ch.is_test_sink,
            "enabled": ch.enabled,
            "circuit_state": ch.circuit_state,
            "consecutive_failures": ch.consecutive_failures,
        }
        for ch in rows
    ]


@router.post("/channels", dependencies=[Depends(_rate_limit_mutating)], summary="Register Channel Config (Write-Only Secret)")
async def create_channel(
    req: ChannelConfigIn,
    principal: AuthPrincipal = require_policy("channels.admin"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    org_id = principal.org_id
    secret_ref: Optional[str] = None
    if req.secret_env_var:
        secret_ref = f"env:{req.secret_env_var.strip()}"
    elif req.secret_plaintext:
        # Validate SSRF if Slack/Webhook URL supplied
        if req.channel_type in ("SLACK", "WEBHOOK"):
            try:
                validate_and_pin_url(
                    req.secret_plaintext,
                    channel_type=req.channel_type,
                    environment=settings.ENVIRONMENT,
                    allow_test_http=req.is_test_sink,
                )
            except SSRFError as exc:
                raise HTTPException(status_code=400, detail=f"URL rejected by SSRF policy: {exc}")
        secret_ref = encrypt_secret(req.secret_plaintext)

    ch = ChannelConfig(
        org_id=org_id,
        name=req.name,
        channel_type=req.channel_type,
        endpoint_or_host=None if req.channel_type in ("SLACK", "WEBHOOK") else req.endpoint_or_host,
        secret_ref=secret_ref,
        is_test_sink=req.is_test_sink or req.channel_type in ("MAILPIT", "MOCK", "IN_APP"),
        enabled=req.enabled,
    )
    session.add(ch)
    await session.flush()
    await record_security_event(
        session,
        org_id=org_id,
        actor_user_id=principal.user_id,
        event_type="CHANNEL_CONFIG_CREATED",
        target_type="CHANNEL",
        target_id=str(ch.id),
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"channel_type": ch.channel_type, "is_test_sink": ch.is_test_sink},
    )
    return {
        "id": ch.id,
        "name": ch.name,
        "channel_type": ch.channel_type,
        "secret_ref": mask_secret_ref(ch.secret_ref),
    }


@router.post("/contacts/test-send", dependencies=[Depends(_rate_limit_test_send)], summary="Send Labelled TEST Notification (Never Logged As Alert)")
async def send_test_notification(
    req: TestSendRequest,
    principal: AuthPrincipal = require_policy("channels.admin"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Send an explicit [TEST] notification cleanly without writing an Alert row."""
    now = datetime.datetime.now(datetime.timezone.utc)
    pub = settings.get_public_base_url()
    payload = {
        "schema_version": "1.0",
        "event_type": "TEST_NOTIFICATION",
        "is_test": True,
        "alert": {
            "id": 0,
            "structure_id": "test",
            "structure_name": "Test Configuration Verification",
            "alert_class": "MAINTENANCE",
            "severity": "INFO",
            "summary": "Operator initiated channel delivery test (no structural condition).",
        },
        "rendered": {
            "subject": "[TEST] StructureIQ Notification Channel Check",
            "plain_text": f"[TEST] StructureIQ notification transport check at {now.isoformat()}.\nDashboard: {pub}/settings",
            "html_body": f"<p><b>[TEST]</b> StructureIQ notification channel verification at {now.isoformat()}.</p>",
        },
        "links": {"alert_url": f"{pub}/alerts", "history_url": f"{pub}/history", "unsubscribe_url": None},
    }

    target_url = req.webhook_url
    target_email = req.recipient_email
    ch_type = req.channel_type
    is_test_sink = ch_type in ("MAILPIT", "MOCK")
    secret_val: Optional[str] = None

    if req.channel_config_id is not None:
        ch = (
            await session.execute(
                select(ChannelConfig).where(ChannelConfig.org_id == principal.org_id, ChannelConfig.id == req.channel_config_id)
            )
        ).scalar_one_or_none()
        if ch is None:
            raise HTTPException(status_code=404, detail="Resource not found")
        ch_type = ch.channel_type
        is_test_sink = ch.is_test_sink or ch_type in ("MAILPIT", "MOCK")
        if ch.secret_ref:
            secret_val = decrypt_secret_ref(ch.secret_ref)
            if ch_type in ("SLACK", "WEBHOOK"):
                target_url = secret_val
        elif ch.endpoint_or_host:
            target_url = ch.endpoint_or_host

    if req.contact_id is not None and not target_email:
        contact = (
            await session.execute(select(Contact).where(Contact.org_id == principal.org_id, Contact.id == req.contact_id))
        ).scalar_one_or_none()
        if contact is None:
            raise HTTPException(status_code=404, detail="Resource not found")
        target_email = contact.email

    res: DeliveryResult
    if ch_type in ("EMAIL", "MAILPIT"):
        res = await SMTPEmailChannel().send(
            job_id=0,
            recipient_address=target_email,
            payload=payload,
            secret_value=secret_val,
            is_test_sink=is_test_sink,
        )
    elif ch_type in ("SLACK", "WEBHOOK"):
        res = await SignedWebhookChannel().send(
            job_id=0,
            recipient_address="test",
            payload=payload,
            endpoint_or_host=target_url,
            secret_value=target_url,
            is_test_sink=is_test_sink,
            channel_mode=ch_type,
        )
    else:
        res = DeliveryResult(ok=True, status_code=200, response_summary="MOCK test delivery OK")

    return {
        "is_test": True,
        "channel_type": ch_type,
        "ok": res.ok,
        "status_code": res.status_code,
        "latency_ms": res.latency_ms,
        "response_summary": res.response_summary,
        "error_message": res.error_message,
    }


# ── Delivery Logs & Feedback Summary ───────────────────────────────────────────


@router.get("/notifications", summary="List Outbox Delivery Jobs & Attempts")
async def list_notifications(
    status: Optional[str] = Query(None, pattern="^(QUEUED|SENDING|SENT|FAILED|DEAD|SUPPRESSED)$"),
    alert_id: Optional[int] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    principal: AuthPrincipal = require_policy("alerts.config_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    org_id = principal.org_id
    conds = [NotificationJob.org_id == org_id]
    if principal.role == ROLE_MAINTENANCE:
        conds.append(NotificationJob.alert_id.in_(select(Alert.id).where(Alert.org_id == org_id, Alert.alert_class == "MAINTENANCE")))
    if status:
        conds.append(NotificationJob.status == status)
    if alert_id is not None:
        conds.append(NotificationJob.alert_id == alert_id)

    total = int((await session.execute(select(func.count(NotificationJob.id)).where(*conds))).scalar() or 0)
    jobs = (
        await session.execute(
            select(NotificationJob).where(*conds).order_by(desc(NotificationJob.created_at), desc(NotificationJob.id)).limit(limit).offset(offset)
        )
    ).scalars().all()

    job_ids = [j.id for j in jobs]
    attempts_by_job: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    if job_ids:
        att_rows = (
            await session.execute(
                select(NotificationAttempt).where(NotificationAttempt.job_id.in_(job_ids)).order_by(NotificationAttempt.attempt_no.asc())
            )
        ).scalars().all()
        for a in att_rows:
            attempts_by_job[a.job_id].append({
                "attempt_no": a.attempt_no,
                "attempted_at": a.attempted_at.isoformat(),
                "status": a.status,
                "status_code": a.status_code,
                "response_summary": a.response_summary,
                "latency_ms": a.latency_ms,
                "error_message": a.error_message,
            })

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": j.id,
                "alert_id": j.alert_id,
                "channel_type": j.channel_type,
                "recipient_address": j.recipient_address,
                "reason_tag": j.reason_tag,
                "source_mode": j.source_mode,
                "status": j.status,
                "attempt_count": j.attempt_count,
                "max_attempts": j.max_attempts,
                "created_at": j.created_at.isoformat(),
                "sent_at": j.sent_at.isoformat() if j.sent_at else None,
                "attempts": attempts_by_job[j.id],
            }
            for j in jobs
        ],
    }


@router.get("/notifications/webhook-schema", response_model=WebhookNotificationPayload, summary="Outbound Signed Webhook Payload Schema")
async def get_webhook_payload_schema(
    _principal: AuthPrincipal = require_policy("alerts.config_read"),
) -> WebhookNotificationPayload:
    """Returns canonical Stage 7 signed webhook payload schema documented in OpenAPI."""
    return WebhookNotificationPayload(
        event_type="alert.created",
        is_test=False,
        delivery_id="0",
    )


@router.get("/feedback/summary", summary="False-Alarm Human Feedback Summary (Isolated From Detector Calibration)")
async def get_feedback_summary(
    structure_id: Optional[str] = Query(None),
    detector_id: Optional[str] = Query(None),
    format: str = Query("json", pattern="^(json|csv)$"),
    principal: AuthPrincipal = require_policy("alerts.feedback_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Any:
    """Summarize operator FALSE_ALARM labels by reason code & detector; read-only human review only."""
    fb_conds = [FalseAlarmFeedback.org_id == principal.org_id]
    al_conds = [Alert.org_id == principal.org_id, Alert.migrated.is_(False)]
    rec_conds = [Recording.org_id == principal.org_id]
    if structure_id:
        await _ensure_structure_in_org(session, structure_id, principal.org_id)
        fb_conds.append(FalseAlarmFeedback.structure_id == structure_id)
        al_conds.append(Alert.structure_id == structure_id)
        rec_conds.append(Recording.structure_id == structure_id)
    if detector_id:
        fb_conds.append(FalseAlarmFeedback.detector_id == detector_id)
        al_conds.append(Alert.detector_id == detector_id)

    fb_rows = (await session.execute(select(FalseAlarmFeedback).where(*fb_conds).order_by(desc(FalseAlarmFeedback.created_at)))).scalars().all()
    total_alerts = int((await session.execute(select(func.count(Alert.id)).where(*al_conds))).scalar() or 0)
    total_hours = float((await session.execute(select(func.sum(Recording.duration_sec) / 3600.0).where(*rec_conds))).scalar() or 0.0)

    by_reason: Dict[str, int] = defaultdict(int)
    for r in fb_rows:
        by_reason[r.reason_code] += 1

    if format == "csv":
        await record_security_event(
            session,
            org_id=principal.org_id,
            actor_user_id=principal.user_id,
            actor_api_key_id=principal.api_key_id,
            event_type="FEEDBACK_CSV_EXPORT",
            target_type="FEEDBACK",
            target_id=structure_id or "*",
            ip_address=principal.ip_address,
            user_agent=principal.user_agent,
        )
        lines = ["id,alert_id,structure_id,detector_id,detector_version_id,reason_code,actor,score,temperature_c,created_at"]
        for r in fb_rows:
            lines.append(
                f"{r.id},{r.alert_id},{r.structure_id},{r.detector_id or ''},{r.detector_version_id or ''},{r.reason_code},{r.actor},{r.score_snapshot or ''},{r.temperature_c or ''},{r.created_at.isoformat()}"
            )
        return Response(content="\n".join(lines), media_type="text/csv")

    return {
        "structure_id": structure_id,
        "detector_id": detector_id,
        "false_alarm_count": len(fb_rows),
        "total_non_migrated_alerts": total_alerts,
        "share_marked_false": round(len(fb_rows) / total_alerts, 4) if total_alerts > 0 else 0.0,
        "recorded_hours": round(total_hours, 2),
        "alerts_per_recorded_hour": round(total_alerts / total_hours, 4) if total_hours > 0 else None,
        "counts_by_reason": dict(by_reason),
        "items": [
            {
                "id": r.id,
                "alert_id": r.alert_id,
                "structure_id": r.structure_id,
                "detector_id": r.detector_id,
                "detector_version_id": r.detector_version_id,
                "reason_code": r.reason_code,
                "note": r.note,
                "actor": r.actor,
                "score_snapshot": r.score_snapshot,
                "temperature_c": r.temperature_c,
                "created_at": r.created_at.isoformat(),
            }
            for r in fb_rows
        ],
    }
