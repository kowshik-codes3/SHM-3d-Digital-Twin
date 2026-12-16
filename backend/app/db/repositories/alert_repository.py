"""PostgreSQL / TimescaleDB Repository for Structural, Advisory & Maintenance Alerts."""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.alerts.policy import AlertCandidateEvent
from app.core.config import settings
from app.db.models import Alert, AlertHistory, NotificationJob
from app.db.session import bind_tenant_context, get_app_session_maker, get_async_session_maker

logger = logging.getLogger("SHM.AlertRepository")

LIFECYCLE_STATUS_VALUES = frozenset({"OPEN", "ACKNOWLEDGED", "RESOLVED", "FALSE_ALARM", "SUPPRESSED", "REOPENED"})
LEGACY_SYSTEM_STATUS_VALUES = frozenset({"WARNING", "CRITICAL"})


@dataclass
class AlertRecord:
    """Alert list row preserving Stage 5 fields plus additive Stage 7 metadata."""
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


@dataclass
class AlertDetail(AlertRecord):
    """Full alert dossier with node snapshot, evidence window, coverage flags & history."""
    nodes: Dict[str, Any] = field(default_factory=dict)
    affected_items: List[str] = field(default_factory=list)
    coverage_flags: Dict[str, Any] = field(default_factory=dict)
    evidence_from: Optional[str] = None
    evidence_to: Optional[str] = None
    event_id: Optional[int] = None
    history: List[Dict[str, Any]] = field(default_factory=list)
    notification_jobs: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class AlertStats:
    """Summary counts per structure (preserves legacy Stage 5 shape cleanly)."""
    structure_id: str
    total: int
    critical: int
    warning: int
    acknowledged: int
    unacknowledged: int


def _to_dt(ts: float | datetime.datetime) -> datetime.datetime:
    if isinstance(ts, (int, float)):
        return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    if isinstance(ts, datetime.datetime):
        return ts.replace(tzinfo=datetime.timezone.utc) if ts.tzinfo is None else ts.astimezone(datetime.timezone.utc)
    raise ValueError(f"Cannot convert timestamp of type {type(ts)}: {ts!r}")


def _fmt_iso(dt: Optional[datetime.datetime | str]) -> Optional[str]:
    if dt is None:
        return None
    if isinstance(dt, datetime.datetime):
        d = dt.replace(tzinfo=datetime.timezone.utc) if dt.tzinfo is None else dt.astimezone(datetime.timezone.utc)
        return d.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(dt)


def _row_to_record(r: Alert) -> AlertRecord:
    return AlertRecord(
        id=r.id,
        structure_id=r.structure_id,
        structure_name=r.structure_name,
        timestamp=r.timestamp.timestamp(),
        system_status=r.system_status,
        localized_defect_node=r.localized_defect_node,
        acknowledged=r.acknowledged,
        created_at=_fmt_iso(r.created_at) or "",
        alert_class=r.alert_class,
        alert_subtype=r.alert_subtype,
        severity=r.severity,
        lifecycle_status=r.lifecycle_status,
        condition_cleared=r.condition_cleared,
        is_flapping=r.is_flapping,
        flapping_count=r.flapping_count,
        occurrence_count=r.occurrence_count,
        first_seen=_fmt_iso(r.first_seen),
        last_seen=_fmt_iso(r.last_seen),
        detector_id=r.detector_id,
        detector_version=r.detector_version,
        config_version=r.config_version,
        source_mode=r.source_mode,
        run_namespace=r.run_namespace,
        suppressed_reason=r.suppressed_reason,
        migrated=r.migrated,
    )


class AlertRepository:
    """Async repository gateway for PostgreSQL `alerts` + Stage 7 lifecycle queries."""

    def __init__(self, session_maker: Optional[async_sessionmaker[AsyncSession]] = None) -> None:
        self._session_maker = session_maker or get_app_session_maker()
        self._service: Optional[Any] = None

    @property
    def service(self) -> Any:
        if self._service is None:
            from app.alerts.service import AlertService
            self._service = AlertService()
        return self._service

    async def insert_alert(
        self,
        structure_id: str,
        structure_name: str,
        timestamp: float | datetime.datetime,
        system_status: str,
        localized_defect_node: Optional[str],
        nodes: Dict[str, Any],
        org_id: str = "default_org",
        event_id: Optional[int] = None,
        source_mode: str = "live",
        run_namespace: str = "live",
    ) -> int:
        """Persist a single legacy/direct alert row preserving Stage 4/5 row-insert semantics."""
        dt_ts = _to_dt(timestamp)
        st_norm = system_status.upper().strip()
        row = Alert(
            org_id=org_id,
            structure_id=structure_id,
            structure_name=structure_name,
            timestamp=dt_ts,
            system_status=st_norm,
            localized_defect_node=localized_defect_node,
            nodes_json=nodes,
            acknowledged=False,
            event_id=event_id,
            alert_class="STRUCTURAL",
            severity=st_norm if st_norm in ("WARNING", "CRITICAL") else "WARNING",
            lifecycle_status="OPEN",
            incident_key=None,
            first_seen=dt_ts,
            last_seen=dt_ts,
            occurrence_count=1,
            source_mode=source_mode,
            run_namespace=run_namespace,
            detector_id="legacy_runtime",
            affected_items=[localized_defect_node] if localized_defect_node else [],
            migrated=False,
            created_at=dt_ts,
            updated_at=dt_ts,
        )
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return int(row.id)

    async def acknowledge_alert(
        self,
        alert_id: int,
        actor: str = "operator",
        note: Optional[str] = None,
        org_id: Optional[str] = "default_org",
        auth_origin: str = "authenticated",
    ) -> bool:
        """Mark an alert ACKNOWLEDGED via Stage 7 state machine (recording audit history)."""
        async with self._session_maker() as session:
            if org_id:
                await bind_tenant_context(session, org_id)
                row_check = (
                    await session.execute(select(Alert.id).where(Alert.id == alert_id, Alert.org_id == org_id))
                ).scalar_one_or_none()
                if row_check is None:
                    return False
            try:
                await self.service.apply_user_transition(
                    session,
                    alert_id=alert_id,
                    target_status="ACKNOWLEDGED",
                    actor=actor,
                    note=note,
                    auth_origin=auth_origin,
                )
                await session.commit()
                return True
            except LookupError:
                return False
            except ValueError:
                # Preserve legacy idempotent behavior if already acknowledged
                stmt_chk = select(Alert).where(Alert.id == alert_id)
                if org_id:
                    stmt_chk = stmt_chk.where(Alert.org_id == org_id)
                row = (await session.execute(stmt_chk)).scalar_one_or_none()
                if row is not None and row.acknowledged:
                    return True
                raise

    async def get_alerts(
        self,
        structure_id: Optional[str] = None,
        status: Optional[str] = None,
        acknowledged: Optional[bool] = None,
        limit: int = 50,
        offset: int = 0,
        alert_class: Optional[str] = "STRUCTURAL",
        lifecycle_status: Optional[str] = None,
        severity: Optional[str] = None,
        from_ts: Optional[datetime.datetime] = None,
        to_ts: Optional[datetime.datetime] = None,
        q: Optional[str] = None,
        org_id: Optional[str] = "default_org",
        include_demo: Optional[bool] = None,
        source_mode: Optional[str] = None,
        include_reset_demo: bool = False,
        allowed_classes: Optional[List[str]] = None,
    ) -> Tuple[List[AlertRecord], int]:
        """Fetch paginated alert list. Legacy callers default to alert_class='STRUCTURAL' and hide demo outside DEMO_MODE."""
        conditions = []
        if org_id:
            conditions.append(Alert.org_id == org_id)
        if allowed_classes is not None:
            conditions.append(Alert.alert_class.in_([c.upper().strip() for c in allowed_classes]))
        if source_mode:
            conditions.append(Alert.source_mode == source_mode.lower().strip())
        else:
            show_demo = settings.DEMO_MODE if include_demo is None else bool(include_demo)
            if not show_demo:
                conditions.append(Alert.source_mode != "demo")
        if not include_reset_demo:
            conditions.append(Alert.run_namespace != "demo_reset")
        if structure_id:
            conditions.append(Alert.structure_id == structure_id)
        if alert_class and alert_class.upper().strip() != "ALL":
            conditions.append(Alert.alert_class == alert_class.upper().strip())

        if status:
            st_up = status.upper().strip()
            if st_up in LEGACY_SYSTEM_STATUS_VALUES:
                conditions.append(Alert.system_status == st_up)
            elif st_up in LIFECYCLE_STATUS_VALUES:
                conditions.append(Alert.lifecycle_status == st_up)
            else:
                conditions.append(Alert.lifecycle_status == st_up)

        if lifecycle_status:
            conditions.append(Alert.lifecycle_status == lifecycle_status.upper().strip())
        if severity:
            conditions.append(Alert.severity == severity.upper().strip())
        if acknowledged is not None:
            conditions.append(Alert.acknowledged == bool(acknowledged))
        if from_ts is not None:
            conditions.append(Alert.timestamp >= from_ts)
        if to_ts is not None:
            conditions.append(Alert.timestamp <= to_ts)
        if q:
            like_q = f"%{q.strip()}%"
            conditions.append(
                or_(
                    Alert.structure_id.ilike(like_q),
                    Alert.structure_name.ilike(like_q),
                    Alert.localized_defect_node.ilike(like_q),
                    Alert.detector_id.ilike(like_q),
                    Alert.suppressed_reason.ilike(like_q),
                )
            )

        count_stmt = select(func.count(Alert.id))
        if conditions:
            count_stmt = count_stmt.where(*conditions)

        select_stmt = select(Alert)
        if conditions:
            select_stmt = select_stmt.where(*conditions)
        select_stmt = select_stmt.order_by(desc(Alert.timestamp), desc(Alert.id)).limit(limit).offset(offset)

        async with self._session_maker() as session:
            if org_id:
                await bind_tenant_context(session, org_id)
            total = int((await session.execute(count_stmt)).scalar() or 0)
            rows = (await session.execute(select_stmt)).scalars().all()

        return [_row_to_record(r) for r in rows], total

    async def get_alert(
        self,
        alert_id: int,
        org_id: Optional[str] = "default_org",
        allowed_classes: Optional[List[str]] = None,
    ) -> Optional[AlertDetail]:
        """Fetch full alert detail within tenant scope. Raises PermissionError if outside allowed_classes."""
        async with self._session_maker() as session:
            if org_id:
                await bind_tenant_context(session, org_id)
            stmt_a = select(Alert).where(Alert.id == alert_id)
            if org_id:
                stmt_a = stmt_a.where(Alert.org_id == org_id)
            row = (await session.execute(stmt_a)).scalar_one_or_none()
            if row is None:
                return None
            if allowed_classes is not None and row.alert_class not in {c.upper().strip() for c in allowed_classes}:
                raise PermissionError(f"Role cannot access alert class '{row.alert_class}'")
            hist_rows = (
                await session.execute(
                    select(AlertHistory).where(AlertHistory.alert_id == alert_id).order_by(AlertHistory.created_at.asc(), AlertHistory.id.asc())
                )
            ).scalars().all()
            job_rows = (
                await session.execute(
                    select(NotificationJob).where(NotificationJob.alert_id == alert_id).order_by(NotificationJob.id.asc())
                )
            ).scalars().all()

        rec = _row_to_record(row)
        return AlertDetail(
            **rec.__dict__,
            nodes=row.nodes_json,
            affected_items=list(row.affected_items or []),
            coverage_flags=dict(row.coverage_flags or {}),
            evidence_from=_fmt_iso(row.evidence_from),
            evidence_to=_fmt_iso(row.evidence_to),
            event_id=row.event_id,
            history=[
                {
                    "id": h.id,
                    "actor": h.actor,
                    "from_status": h.from_status,
                    "to_status": h.to_status,
                    "reason": h.reason,
                    "note": h.note,
                    "details": h.details,
                    "created_at": _fmt_iso(h.created_at),
                }
                for h in hist_rows
            ],
            notification_jobs=[
                {
                    "id": j.id,
                    "channel_type": j.channel_type,
                    "recipient_address": j.recipient_address,
                    "reason_tag": j.reason_tag,
                    "status": j.status,
                    "attempt_count": j.attempt_count,
                    "sent_at": _fmt_iso(j.sent_at),
                }
                for j in job_rows
            ],
        )

    async def get_stats(
        self,
        structure_id: Optional[str] = None,
        alert_class: Optional[str] = "STRUCTURAL",
        include_demo: Optional[bool] = None,
        source_mode: Optional[str] = None,
        include_reset_demo: bool = False,
        org_id: Optional[str] = "default_org",
        allowed_classes: Optional[List[str]] = None,
    ) -> List[AlertStats]:
        """Return summary counts per structure (defaults to alert_class='STRUCTURAL' for legacy parity)."""
        stmt = select(
            Alert.structure_id,
            func.count(Alert.id).label("total"),
            func.count(Alert.id).filter(Alert.system_status == "CRITICAL").label("critical"),
            func.count(Alert.id).filter(Alert.system_status == "WARNING").label("warning"),
            func.count(Alert.id).filter(Alert.acknowledged.is_(True)).label("acknowledged"),
            func.count(Alert.id).filter(Alert.acknowledged.is_(False)).label("unacknowledged"),
        ).group_by(Alert.structure_id)

        if org_id:
            stmt = stmt.where(Alert.org_id == org_id)
        if allowed_classes is not None:
            stmt = stmt.where(Alert.alert_class.in_([c.upper().strip() for c in allowed_classes]))
        if structure_id:
            stmt = stmt.where(Alert.structure_id == structure_id)
        if alert_class and alert_class.upper().strip() != "ALL":
            stmt = stmt.where(Alert.alert_class == alert_class.upper().strip())
        if source_mode:
            stmt = stmt.where(Alert.source_mode == source_mode.lower().strip())
        else:
            show_demo = settings.DEMO_MODE if include_demo is None else bool(include_demo)
            if not show_demo:
                stmt = stmt.where(Alert.source_mode != "demo")
        if not include_reset_demo:
            stmt = stmt.where(Alert.run_namespace != "demo_reset")

        async with self._session_maker() as session:
            if org_id:
                await bind_tenant_context(session, org_id)
            rows = (await session.execute(stmt)).all()

        return [
            AlertStats(
                structure_id=r.structure_id,
                total=int(r.total or 0),
                critical=int(r.critical or 0),
                warning=int(r.warning or 0),
                acknowledged=int(r.acknowledged or 0),
                unacknowledged=int(r.unacknowledged or 0),
            )
            for r in rows
        ]
