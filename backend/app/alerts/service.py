"""Core Alert Lifecycle Service: Routing, Deduplication, Cooldown, Storm Control, Maintenance Windows & Sweeper.

Zero coupling back to calibration, promotion, or detector threshold mutation.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import (
    Alert,
    AlertHistory,
    ChannelConfig,
    Contact,
    DetectorVersion,
    DigestRun,
    Event,
    FalseAlarmFeedback,
    MaintenanceWindow,
    NotificationJob,
    NotificationRule,
    Org,
    Structure,
)

from .incident_key import build_incident_key
from .policy import (
    ALERT_POLICY_DEFAULTS,
    SILENT_LOG_ONLY_STATES,
    AlertCandidateEvent,
    AlertClass,
    AlertSeverity,
    AlertSubtype,
    can_emit_external_notifications,
    derive_legacy_system_status,
    severity_rank,
)
from .state_machine import transition_alert_status
from .templates import render_alert_notification

logger = logging.getLogger("SHM.AlertService")

STRUCTURAL_SUPPRESSED_STATES = frozenset({
    "SETUP",
    "LEARNING",
    "LEARNING_STALLED",
    "READY_TO_CALIBRATE",
    "CALIBRATING",
    "REVIEW",
    "RECALIBRATING",
    "PAUSED",
    "RETIRED",
    "NO_VALID_CALIBRATION",
})

ACTIVE_ALERT_STATUSES = ("OPEN", "ACKNOWLEDGED", "REOPENED", "SUPPRESSED")


def _ensure_utc(dt: Optional[datetime.datetime]) -> Optional[datetime.datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _classify_event(ev: AlertCandidateEvent) -> Optional[Tuple[str, Optional[str], str]]:
    """Map detector/system state to (alert_class, alert_subtype, severity), or None for log-only states."""
    st = str(ev.detector_state).upper().strip()
    if st in SILENT_LOG_ONLY_STATES:
        return None
    if st == "CRITICAL":
        return AlertClass.STRUCTURAL.value, None, AlertSeverity.CRITICAL.value
    if st == "WARNING":
        return AlertClass.STRUCTURAL.value, None, AlertSeverity.WARNING.value
    if st in ("DRIFTING", "POSSIBLE_SLOW_SHIFT", "REVIEW_CALIBRATION", "REVIEW_RECOMMENDED"):
        subtype = ev.alert_subtype or (
            AlertSubtype.REVIEW_CALIBRATION.value
            if st in ("REVIEW_CALIBRATION", "REVIEW_RECOMMENDED")
            else AlertSubtype.POSSIBLE_SLOW_SHIFT.value
        )
        return AlertClass.ADVISORY.value, subtype, AlertSeverity.INFO.value
    if st == "SENSOR_FAULT":
        sev = (ev.severity_override or AlertSeverity.WARNING.value).upper()
        return AlertClass.MAINTENANCE.value, "SENSOR_FAULT", sev
    if st in ("SOURCE_DOWN", "DB_DEGRADED"):
        sev = (ev.severity_override or AlertSeverity.CRITICAL.value).upper()
        return AlertClass.MAINTENANCE.value, st, sev
    raise ValueError(f"Unsupported detector_state for alert classification: '{ev.detector_state}'")


def _is_first_structural_critical_bypass(alert_class: str, severity: str) -> bool:
    """Guard: first notification of a new STRUCTURAL CRITICAL alert bypasses cooldown & storm limits."""
    return alert_class == AlertClass.STRUCTURAL.value and severity == AlertSeverity.CRITICAL.value


def _is_cooldown_active(last_notified_at: Optional[datetime.datetime], cooldown_seconds: int, ts: datetime.datetime) -> bool:
    """Guard: suppress routine duplicate notifications while within configured cooldown window."""
    if last_notified_at is None or cooldown_seconds <= 0:
        return False
    last_n = _ensure_utc(last_notified_at)
    assert last_n is not None
    return (ts - last_n).total_seconds() < int(cooldown_seconds)


def _should_escalate_severity(current_severity: str, incoming_severity: str) -> bool:
    """Guard: permit incident escalation only strictly upward (e.g. WARNING -> CRITICAL)."""
    return severity_rank(incoming_severity) > severity_rank(current_severity)


def _in_maintenance_window(win: MaintenanceWindow, ts: datetime.datetime, alert_class: str) -> bool:
    """Evaluate boundary rules and class opt-in for a maintenance window."""
    start = _ensure_utc(win.start_time)
    end = _ensure_utc(win.end_time)
    assert start is not None and end is not None
    if win.boundary_mode == "[]":
        in_range = start <= ts <= end
    else:
        in_range = start <= ts < end
    if not in_range:
        return False
    if alert_class == AlertClass.STRUCTURAL.value:
        return bool(win.suppress_structural) and (AlertClass.STRUCTURAL.value in (win.alert_classes or []))
    return alert_class in (win.alert_classes or ["MAINTENANCE", "ADVISORY"])


def compute_quiet_hours_delay(
    now_utc: datetime.datetime,
    tz_name: str,
    quiet_start: Optional[str],
    quiet_end: Optional[str],
) -> Optional[datetime.datetime]:
    """If now falls inside [quiet_start, quiet_end) in org IANA timezone, return UTC end time; else None."""
    if not quiet_start or not quiet_end:
        return None
    tz = ZoneInfo(tz_name or "UTC")
    local_now = now_utc.astimezone(tz)
    sh, sm = (int(x) for x in quiet_start.split(":", 1))
    eh, em = (int(x) for x in quiet_end.split(":", 1))

    start_today = local_now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end_today = local_now.replace(hour=eh, minute=em, second=0, microsecond=0)

    if (sh, sm) < (eh, em):
        if start_today <= local_now < end_today:
            return end_today.astimezone(datetime.timezone.utc)
        return None
    # Overnight window e.g. 22:00 -> 06:00
    if local_now >= start_today:
        next_day_end = (start_today + datetime.timedelta(days=1)).replace(hour=eh, minute=em)
        return next_day_end.astimezone(datetime.timezone.utc)
    if local_now < end_today:
        return end_today.astimezone(datetime.timezone.utc)
    return None


class AlertService:
    """Unified Stage 7 Alert Lifecycle & Outbox Notification Manager."""

    def __init__(
        self,
        clock: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
        policy: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.clock = clock
        self.policy = dict(ALERT_POLICY_DEFAULTS)
        if policy:
            self.policy.update(policy)

    async def handle_clear_signal(
        self,
        session: AsyncSession,
        *,
        org_id: str,
        structure_id: str,
        detector_id: str,
        alert_class: Optional[str] = None,
        affected_items: Optional[Sequence[str]] = None,
        now: Optional[datetime.datetime] = None,
    ) -> List[int]:
        """Increment clear streaks when detector/quality reports NORMAL; auto-resolve non-structural or mark condition_cleared."""
        ts = _ensure_utc(now or self.clock())
        assert ts is not None
        required_streaks = int(self.policy["auto_resolve_clear_streaks"])

        conds = [
            Alert.org_id == org_id,
            Alert.structure_id == structure_id,
            Alert.detector_id == detector_id,
            Alert.lifecycle_status.in_(ACTIVE_ALERT_STATUSES),
        ]
        if alert_class:
            conds.append(Alert.alert_class == alert_class)
        if affected_items is not None:
            inc_key = build_incident_key(org_id, structure_id, alert_class or "STRUCTURAL", detector_id, affected_items)
            if alert_class:
                conds.append(Alert.incident_key == inc_key)

        res = await session.execute(select(Alert).where(*conds).order_by(Alert.id.asc()).with_for_update())
        updated_ids: List[int] = []
        for alert in res.scalars().all():
            alert.cleared_streak += 1
            alert.updated_at = ts
            if alert.cleared_streak >= required_streaks:
                alert.condition_cleared = True
                if alert.alert_class != AlertClass.STRUCTURAL.value and alert.lifecycle_status != "RESOLVED":
                    nxt, ack_bool = transition_alert_status(
                        alert.lifecycle_status,
                        "RESOLVED",
                        current_acknowledged=alert.acknowledged,
                        actor="system:auto_resolve",
                        reason=f"Condition cleared for {alert.cleared_streak} consecutive intervals",
                    )
                    prev = alert.lifecycle_status
                    alert.lifecycle_status = nxt
                    alert.acknowledged = ack_bool
                    session.add(
                        AlertHistory(
                            org_id=alert.org_id,
                            alert_id=alert.id,
                            actor="system:auto_resolve",
                            from_status=prev,
                            to_status=nxt,
                            reason="AUTO_RESOLVED",
                            note=f"Auto-resolved after {alert.cleared_streak} consecutive clear checks.",
                            details={"cleared_streak": alert.cleared_streak},
                            created_at=ts,
                        )
                    )
            updated_ids.append(alert.id)
        await session.flush()
        return updated_ids

    async def ingest_event(self, session: AsyncSession, ev: AlertCandidateEvent) -> Optional[Alert]:
        """Process one unified AlertCandidateEvent idempotently inside the caller's transaction."""
        ts = _ensure_utc(ev.timestamp) or _ensure_utc(self.clock())
        assert ts is not None

        st_upper = str(ev.detector_state).upper().strip()
        if st_upper == "NORMAL":
            await self.handle_clear_signal(
                session,
                org_id=ev.org_id,
                structure_id=ev.structure_id,
                detector_id=ev.detector_id,
                affected_items=ev.affected_items or None,
                now=ts,
            )
            return None

        if st_upper == "TRANSIENT_LOAD":
            if ev.structure_id and ev.structure_id != "__ORG__":
                has_struct = (
                    await session.execute(select(Structure.structure_id).where(Structure.structure_id == ev.structure_id))
                ).scalar_one_or_none()
                if has_struct:
                    from app.db.models import Event
                    session.add(
                        Event(
                            org_id=ev.org_id,
                            structure_id=ev.structure_id,
                            type="TRANSIENT_LOAD",
                            severity="INFO",
                            started_at=_ensure_utc(ev.evidence_from) or ts,
                            ended_at=_ensure_utc(ev.evidence_to) or ts,
                            detector_id=ev.detector_id,
                            sensor_id=(ev.affected_items[0] if len(ev.affected_items) == 1 else None),
                            summary=ev.summary or f"Transient load spikes across {', '.join(ev.affected_items)}",
                            evidence={"affected_items": list(ev.affected_items), "coverage_flags": dict(ev.coverage_flags or {})},
                            status="CLOSED",
                        )
                    )
                    await session.flush()
            return None

        classified = _classify_event(ev)
        if classified is None:
            return None

        alert_class, alert_subtype, severity = classified

        # Lifecycle state gating: non-LIVE suppresses STRUCTURAL alerts only; MAINTENANCE remains enabled
        if alert_class == AlertClass.STRUCTURAL.value:
            ev_lc = str(ev.lifecycle_state).upper()
            effective_lc = ev_lc
            if ev.structure_id and ev.structure_id != "__ORG__":
                db_lc = (
                    await session.execute(
                        select(Structure.lifecycle_state).where(Structure.structure_id == ev.structure_id)
                    )
                ).scalar_one_or_none()
                if db_lc:
                    effective_lc = str(db_lc).upper()
            if ev_lc in STRUCTURAL_SUPPRESSED_STATES or effective_lc in STRUCTURAL_SUPPRESSED_STATES:
                logger.debug(
                    "Suppressing STRUCTURAL alert for '%s' (ev_lc='%s', db_lc='%s')",
                    ev.structure_id,
                    ev_lc,
                    effective_lc,
                )
                return None

        # Cross-structure system fault grouping (SOURCE_DOWN / DB_DEGRADED across >= 2 structures in org)
        if alert_class == AlertClass.MAINTENANCE.value and alert_subtype in ("SOURCE_DOWN", "DB_DEGRADED") and ev.structure_id != "__ORG__":
            grouped = await self._maybe_group_cross_structure(session, ev, alert_subtype, severity, ts)
            if grouped is not None:
                return grouped

        inc_key = build_incident_key(
            ev.org_id,
            ev.structure_id,
            alert_class,
            ev.detector_id,
            ev.affected_items,
            alert_subtype=alert_subtype,
        )

        # 1. Check active incident with same key (dedup + escalation)
        active_res = await session.execute(
            select(Alert)
            .where(
                Alert.org_id == ev.org_id,
                Alert.incident_key == inc_key,
                Alert.lifecycle_status.in_(ACTIVE_ALERT_STATUSES),
            )
            .with_for_update()
        )
        existing = active_res.scalar_one_or_none()
        if existing is not None:
            return await self._update_active_incident(session, existing, ev, alert_class, severity, ts)

        # 2. Check resolved incident inside reopen window
        reopen_cutoff = ts - datetime.timedelta(hours=float(self.policy["reopen_window_hours"]))
        resolved_res = await session.execute(
            select(Alert)
            .where(
                Alert.org_id == ev.org_id,
                Alert.incident_key == inc_key,
                Alert.lifecycle_status == "RESOLVED",
                func.coalesce(Alert.last_seen, Alert.updated_at) >= reopen_cutoff,
            )
            .order_by(desc(Alert.id))
            .limit(1)
            .with_for_update()
        )
        prior_resolved = resolved_res.scalar_one_or_none()

        # Check active maintenance window suppression
        matched_window = await self._find_matching_maintenance_window(session, ev.org_id, ev.structure_id, ts, alert_class)

        if prior_resolved is not None:
            return await self._reopen_incident(session, prior_resolved, ev, alert_class, severity, matched_window, ts)

        # 3. Create brand-new incident
        return await self._create_new_incident(
            session,
            ev=ev,
            inc_key=inc_key,
            alert_class=alert_class,
            alert_subtype=alert_subtype,
            severity=severity,
            matched_window=matched_window,
            ts=ts,
        )

    async def _maybe_group_cross_structure(
        self,
        session: AsyncSession,
        ev: AlertCandidateEvent,
        fault_code: str,
        severity: str,
        ts: datetime.datetime,
    ) -> Optional[Alert]:
        """Group multi-structure system outages (e.g. broker down) into one org-level alert."""
        win_sec = int(self.policy["cross_structure_window_seconds"])
        cutoff = ts - datetime.timedelta(seconds=win_sec)
        org_key = build_incident_key(ev.org_id, "__org__", AlertClass.MAINTENANCE.value, "system", [fault_code])

        # Check existing org-level active alert first
        org_alert_res = await session.execute(
            select(Alert)
            .where(
                Alert.org_id == ev.org_id,
                Alert.incident_key == org_key,
                Alert.lifecycle_status.in_(ACTIVE_ALERT_STATUSES),
            )
            .with_for_update()
        )
        org_alert = org_alert_res.scalar_one_or_none()
        if org_alert is not None:
            items = sorted({*(org_alert.affected_items or []), ev.structure_id})
            org_alert.affected_items = items
            org_alert.occurrence_count += 1
            org_alert.last_seen = ts
            org_alert.evidence_to = _ensure_utc(ev.evidence_to) or ts
            org_alert.updated_at = ts
            await session.flush()
            return org_alert

        # Check peer open structure alerts with same fault in window
        peer_res = await session.execute(
            select(Alert).where(
                Alert.org_id == ev.org_id,
                Alert.alert_class == AlertClass.MAINTENANCE.value,
                Alert.alert_subtype == fault_code,
                Alert.structure_id != ev.structure_id,
                Alert.structure_id != "__ORG__",
                Alert.lifecycle_status.in_(ACTIVE_ALERT_STATUSES),
                func.coalesce(Alert.last_seen, Alert.created_at) >= cutoff,
            )
        )
        peers = peer_res.scalars().all()
        distinct_structs = sorted({ev.structure_id, *(p.structure_id for p in peers)})
        if len(distinct_structs) < int(self.policy["cross_structure_min_count"]):
            return None

        org_ev = AlertCandidateEvent(
            org_id=ev.org_id,
            structure_id="__ORG__",
            structure_name=f"Org {ev.org_id} Fleet",
            lifecycle_state="LIVE",
            detector_state=ev.detector_state,
            alert_subtype=fault_code,
            severity_override=severity,
            detector_id="system",
            cadence_seconds=ev.cadence_seconds,
            confirmation_count=1,
            timestamp=ts,
            evidence_from=cutoff,
            evidence_to=ts,
            affected_items=distinct_structs,
            coverage_flags={"since": ts.isoformat(), "affected_structures": distinct_structs, **ev.coverage_flags},
            summary=f"Org-wide system fault {fault_code} affecting structures: {', '.join(distinct_structs)}",
            event_id=ev.event_id,
            source_mode=ev.source_mode,
            run_namespace=ev.run_namespace,
        )
        return await self._create_new_incident(
            session,
            ev=org_ev,
            inc_key=org_key,
            alert_class=AlertClass.MAINTENANCE.value,
            alert_subtype=fault_code,
            severity=severity,
            matched_window=None,
            ts=ts,
        )

    async def _find_matching_maintenance_window(
        self,
        session: AsyncSession,
        org_id: str,
        structure_id: str,
        ts: datetime.datetime,
        alert_class: str,
    ) -> Optional[MaintenanceWindow]:
        res = await session.execute(
            select(MaintenanceWindow)
            .where(
                MaintenanceWindow.org_id == org_id,
                or_(MaintenanceWindow.structure_id == structure_id, MaintenanceWindow.structure_id.is_(None)),
                MaintenanceWindow.start_time <= ts,
                MaintenanceWindow.end_time >= ts,
            )
            .order_by(desc(MaintenanceWindow.id))
        )
        for win in res.scalars().all():
            if _in_maintenance_window(win, ts, alert_class):
                return win
        return None

    async def _update_active_incident(
        self,
        session: AsyncSession,
        alert: Alert,
        ev: AlertCandidateEvent,
        alert_class: str,
        incoming_severity: str,
        ts: datetime.datetime,
    ) -> Alert:
        was_cleared = bool(alert.condition_cleared)
        alert.occurrence_count += 1
        alert.last_seen = ts
        escalated = _should_escalate_severity(alert.severity, incoming_severity)
        # Keep evidence range restricted to the confirming recordings of the current active/recurring episode
        ev_from_utc = _ensure_utc(ev.evidence_from) or ts
        ev_to_utc = _ensure_utc(ev.evidence_to) or ts
        if was_cleared or (escalated and ev.evidence_from is not None):
            alert.evidence_from = ev_from_utc
        alert.evidence_to = ev_to_utc
        alert.timestamp = ts
        alert.cleared_streak = 0
        alert.condition_cleared = False
        alert.updated_at = ts
        if ev.coverage_flags:
            merged_cov = dict(alert.coverage_flags or {})
            merged_cov.update(ev.coverage_flags)
            if alert.severity == "CRITICAL" or escalated:
                merged_cov["confirmed"] = True
            alert.coverage_flags = merged_cov

        # Check escalation ONLY upward: WARNING -> CRITICAL
        if escalated:
            old_sev = alert.severity
            alert.severity = incoming_severity
            alert.system_status = derive_legacy_system_status(incoming_severity)
            esc_cov = dict(alert.coverage_flags or {})
            if incoming_severity == "CRITICAL":
                esc_cov["confirmed"] = True
            alert.coverage_flags = esc_cov
            if ev.summary:
                nj = dict(alert.nodes_json or {})
                nj["summary"] = ev.summary
                alert.nodes_json = nj
            session.add(
                AlertHistory(
                    org_id=alert.org_id,
                    alert_id=alert.id,
                    actor="system:escalation",
                    from_status=alert.lifecycle_status,
                    to_status=alert.lifecycle_status,
                    reason="SEVERITY_ESCALATED",
                    note=f"Escalated open incident severity {old_sev} -> {incoming_severity}.",
                    details={"from_severity": old_sev, "to_severity": incoming_severity},
                    created_at=ts,
                )
            )
            if alert.lifecycle_status != "SUPPRESSED":
                await self._enqueue_notifications(
                    session,
                    alert=alert,
                    ev=ev,
                    reason_tag=f"escalated_{old_sev.lower()}_to_{incoming_severity.lower()}_occ_{alert.occurrence_count}",
                    is_first_structural_critical=(alert_class == AlertClass.STRUCTURAL.value and incoming_severity == "CRITICAL"),
                    bypass_cooldown=True,
                    ts=ts,
                )
                alert.last_notified_at = ts
        elif was_cleared and alert_class == AlertClass.STRUCTURAL.value and alert.lifecycle_status != "SUPPRESSED":
            # Recurrence-after-cleared rule: re-notify operators when a cleared structural condition returns
            if ev.summary:
                nj = dict(alert.nodes_json or {})
                nj["summary"] = f"[RECURRENCE] {ev.summary}"
                alert.nodes_json = nj
            session.add(
                AlertHistory(
                    org_id=alert.org_id,
                    alert_id=alert.id,
                    actor="system:recurrence",
                    from_status=alert.lifecycle_status,
                    to_status=alert.lifecycle_status,
                    reason="RECURRENCE_AFTER_CLEARED",
                    note=f"Cleared structural incident recurred at {incoming_severity} (occ #{alert.occurrence_count}).",
                    details={"incoming_severity": incoming_severity, "occurrence_count": alert.occurrence_count},
                    created_at=ts,
                )
            )
            is_crit_rec = incoming_severity == "CRITICAL"
            jobs = await self._enqueue_notifications(
                session,
                alert=alert,
                ev=ev,
                reason_tag=f"recurred_after_clear_occ_{alert.occurrence_count}",
                is_first_structural_critical=is_crit_rec,
                bypass_cooldown=is_crit_rec,
                ts=ts,
            )
            if jobs:
                alert.last_notified_at = ts

        await session.flush()
        return alert

    async def _reopen_incident(
        self,
        session: AsyncSession,
        alert: Alert,
        ev: AlertCandidateEvent,
        alert_class: str,
        severity: str,
        matched_window: Optional[MaintenanceWindow],
        ts: datetime.datetime,
    ) -> Alert:
        target_status = "SUPPRESSED" if matched_window is not None else "REOPENED"
        nxt, ack_bool = transition_alert_status(
            alert.lifecycle_status,
            "REOPENED",
            current_acknowledged=alert.acknowledged,
            actor="system:reopen",
            inside_reopen_window=True,
        )
        if matched_window is not None:
            nxt, ack_bool = transition_alert_status(
                nxt,
                "SUPPRESSED",
                current_acknowledged=ack_bool,
                actor="system:maintenance_window",
                reason=matched_window.reason,
            )

        # Flapping detection across flapping_window_minutes
        flap_cutoff = ts - datetime.timedelta(minutes=int(self.policy["flapping_window_minutes"]))
        cycles_res = await session.execute(
            select(func.count(AlertHistory.id)).where(
                AlertHistory.alert_id == alert.id,
                AlertHistory.to_status.in_(("RESOLVED", "REOPENED", "OPEN")),
                AlertHistory.created_at >= flap_cutoff,
            )
        )
        cycle_count = int(cycles_res.scalar() or 0) + 1
        became_flapping = cycle_count >= int(self.policy["flapping_threshold_cycles"])

        prev_status = alert.lifecycle_status
        alert.lifecycle_status = nxt
        alert.acknowledged = ack_bool
        alert.severity = severity if severity_rank(severity) > severity_rank(alert.severity) else alert.severity
        alert.system_status = derive_legacy_system_status(alert.severity)
        alert.occurrence_count += 1
        alert.last_seen = ts
        alert.evidence_to = _ensure_utc(ev.evidence_to) or ts
        alert.timestamp = ts
        alert.cleared_streak = 0
        alert.condition_cleared = False
        alert.suppressed_by_window_id = matched_window.id if matched_window else None
        alert.suppressed_reason = matched_window.reason if matched_window else None
        if became_flapping:
            alert.is_flapping = True
            alert.flapping_count = cycle_count
        alert.updated_at = ts

        session.add(
            AlertHistory(
                org_id=alert.org_id,
                alert_id=alert.id,
                actor="system:reopen",
                from_status=prev_status,
                to_status=nxt,
                reason="FLAPPING_MERGED" if became_flapping else "REOPENED_WITHIN_WINDOW",
                note=f"Incident recurred within {self.policy['reopen_window_hours']}h reopen window (cycle #{cycle_count}).",
                details={"flapping": became_flapping, "cycle_count": cycle_count},
                created_at=ts,
            )
        )
        await session.flush()

        if nxt != "SUPPRESSED":
            reason_tag = f"flapping_{cycle_count}" if became_flapping else f"reopened_{alert.occurrence_count}"
            await self._enqueue_notifications(
                session,
                alert=alert,
                ev=ev,
                reason_tag=reason_tag,
                is_first_structural_critical=False,
                bypass_cooldown=became_flapping and not alert.last_notified_at,
                ts=ts,
            )
            alert.last_notified_at = ts
            await session.flush()

        return alert

    async def _create_new_incident(
        self,
        session: AsyncSession,
        *,
        ev: AlertCandidateEvent,
        inc_key: str,
        alert_class: str,
        alert_subtype: Optional[str],
        severity: str,
        matched_window: Optional[MaintenanceWindow],
        ts: datetime.datetime,
    ) -> Alert:
        lifecycle_status = "SUPPRESSED" if matched_window is not None else "OPEN"
        legacy_sys_status = derive_legacy_system_status(severity)

        nj_init = dict(ev.nodes_json or {})
        if ev.summary and "summary" not in nj_init:
            nj_init["summary"] = ev.summary
        if "affected_items" not in nj_init and ev.affected_items:
            nj_init["affected_items"] = ev.affected_items

        alert = Alert(
            org_id=ev.org_id,
            structure_id=ev.structure_id,
            structure_name=ev.structure_name,
            timestamp=ts,
            system_status=legacy_sys_status,
            localized_defect_node=ev.localized_defect_node,
            nodes_json=nj_init,
            acknowledged=False,
            event_id=ev.event_id,
            alert_class=alert_class,
            alert_subtype=alert_subtype,
            severity=severity,
            lifecycle_status=lifecycle_status,
            condition_cleared=False,
            cleared_streak=0,
            is_flapping=False,
            flapping_count=0,
            incident_key=inc_key,
            first_seen=ts,
            last_seen=ts,
            occurrence_count=1,
            source_mode=str(ev.source_mode).lower(),
            run_namespace=ev.run_namespace,
            detector_id=ev.detector_id,
            detector_version_id=ev.detector_version_id,
            detector_version=ev.detector_version,
            config_version=ev.config_version,
            evidence_from=_ensure_utc(ev.evidence_from) or ts,
            evidence_to=_ensure_utc(ev.evidence_to) or ts,
            affected_items=list(ev.affected_items),
            coverage_flags=dict(ev.coverage_flags or {}),
            suppressed_reason=matched_window.reason if matched_window else None,
            suppressed_by_window_id=matched_window.id if matched_window else None,
            migrated=False,
            created_at=ts,
            updated_at=ts,
        )
        session.add(alert)
        await session.flush()

        session.add(
            AlertHistory(
                org_id=ev.org_id,
                alert_id=alert.id,
                actor="system:detector" if lifecycle_status == "OPEN" else "system:maintenance_window",
                from_status=None,
                to_status=lifecycle_status,
                reason="MAINTENANCE_WINDOW_SUPPRESSED" if matched_window else "INCIDENT_OPENED",
                note=matched_window.reason if matched_window else ev.summary,
                details={"incident_key": inc_key, "source_mode": ev.source_mode, "run_namespace": ev.run_namespace},
                created_at=ts,
            )
        )

        if lifecycle_status == "OPEN":
            is_first_crit = _is_first_structural_critical_bypass(alert_class, severity)
            await self._enqueue_notifications(
                session,
                alert=alert,
                ev=ev,
                reason_tag="initial_open",
                is_first_structural_critical=is_first_crit,
                bypass_cooldown=is_first_crit,
                ts=ts,
            )
            alert.last_notified_at = ts

        await session.flush()
        return alert

    async def _enqueue_notifications(
        self,
        session: AsyncSession,
        *,
        alert: Alert,
        ev: Optional[AlertCandidateEvent],
        reason_tag: str,
        is_first_structural_critical: bool,
        bypass_cooldown: bool,
        ts: datetime.datetime,
        explicit_contact_ids: Optional[List[int]] = None,
    ) -> List[NotificationJob]:
        """Transactionally write IN_APP inbox job + external channel outbox jobs with storm/cooldown/source_mode rules."""
        public_base = settings.get_public_base_url()
        alert_ctx = {
            "id": alert.id,
            "structure_id": alert.structure_id,
            "structure_name": alert.structure_name,
            "alert_class": alert.alert_class,
            "alert_subtype": alert.alert_subtype,
            "severity": alert.severity,
            "detector_id": alert.detector_id or "system",
            "detector_version": alert.detector_version or "unversioned",
            "cadence_seconds": ev.cadence_seconds if ev else 300.0,
            "confirmation_count": ev.confirmation_count if ev else 2,
            "confirmation_units": ev.confirmation_units if ev else "recordings",
            "coverage_flags": dict(alert.coverage_flags or {}),
            "evidence_from": alert.evidence_from.isoformat() if alert.evidence_from else None,
            "evidence_to": alert.evidence_to.isoformat() if alert.evidence_to else None,
            "first_seen": alert.first_seen.isoformat() if alert.first_seen else None,
            "last_seen": alert.last_seen.isoformat() if alert.last_seen else None,
            "affected_items": alert.affected_items or [],
            "summary": (ev.summary if ev else None) or (alert.nodes_json or {}).get("summary", "Operational event detected."),
        }

        allow_real_external = can_emit_external_notifications(alert.source_mode)
        is_demo_alert = str(alert.source_mode).lower().strip() == "demo"
        if is_demo_alert:
            alert_ctx["is_demo"] = True
            alert_ctx["demo_label"] = "DEMO"
            alert_ctx["summary"] = f"[DEMO] {alert_ctx['summary']}" if not str(alert_ctx["summary"]).startswith("[DEMO]") else alert_ctx["summary"]

        base_rendered = render_alert_notification(alert_ctx, public_base_url=public_base)
        if is_demo_alert and not str(base_rendered.get("subject", "")).startswith("[DEMO]"):
            base_rendered["subject"] = f"[DEMO] {base_rendered.get('subject', '')}"

        jobs_created: List[NotificationJob] = []

        # Always guarantee IN_APP alert inbox job regardless of external failures/advisory mode
        in_app_key = f"{alert.id}:0:0:in_app:{reason_tag}"
        in_app_job = NotificationJob(
            org_id=alert.org_id,
            alert_id=alert.id,
            contact_id=None,
            channel_config_id=None,
            channel_type="IN_APP",
            recipient_address="alerts_inbox",
            idempotency_key=in_app_key,
            reason_tag=reason_tag,
            source_mode=alert.source_mode,
            run_namespace=alert.run_namespace,
            payload={"rendered": base_rendered, "alert": alert_ctx},
            status="SENT",
            attempt_count=1,
            max_attempts=1,
            next_attempt_at=ts,
            sent_at=ts,
            created_at=ts,
        )
        stmt = pg_insert(NotificationJob).values(
            org_id=in_app_job.org_id,
            alert_id=in_app_job.alert_id,
            channel_type=in_app_job.channel_type,
            recipient_address=in_app_job.recipient_address,
            idempotency_key=in_app_job.idempotency_key,
            reason_tag=in_app_job.reason_tag,
            source_mode=in_app_job.source_mode,
            run_namespace=in_app_job.run_namespace,
            payload=in_app_job.payload,
            status=in_app_job.status,
            attempt_count=1,
            max_attempts=1,
            next_attempt_at=ts,
            sent_at=ts,
            created_at=ts,
        ).on_conflict_do_nothing(index_elements=["idempotency_key"])
        await session.execute(stmt)

        # ADVISORY alerts go ONLY to the Daily Digest (never immediate external alerts)
        if alert.alert_class == AlertClass.ADVISORY.value:
            return jobs_created
        # Part 0a (Q1): Demo alerts are strictly IN_APP only (never external or Mailpit/Mock)
        if is_demo_alert:
            return jobs_created

        # Check cooldown unless bypassed (first STRUCTURAL CRITICAL or escalation)
        if not bypass_cooldown and not is_first_structural_critical:
            if _is_cooldown_active(alert.last_notified_at, int(self.policy["cooldown_seconds"]), ts):
                return jobs_created

        # Check Storm Control limits (never block first notification of a new STRUCTURAL CRITICAL incident!)
        storm_exceeded = False
        if not is_first_structural_critical:
            one_hr_ago = ts - datetime.timedelta(hours=1)
            struct_cnt_res = await session.execute(
                select(func.count(NotificationJob.id))
                .join(Alert, Alert.id == NotificationJob.alert_id)
                .where(
                    NotificationJob.org_id == alert.org_id,
                    Alert.structure_id == alert.structure_id,
                    NotificationJob.channel_type != "IN_APP",
                    NotificationJob.created_at >= one_hr_ago,
                )
            )
            org_cnt_res = await session.execute(
                select(func.count(NotificationJob.id)).where(
                    NotificationJob.org_id == alert.org_id,
                    NotificationJob.channel_type != "IN_APP",
                    NotificationJob.created_at >= one_hr_ago,
                )
            )
            s_cnt = int(struct_cnt_res.scalar() or 0)
            o_cnt = int(org_cnt_res.scalar() or 0)
            if s_cnt >= int(self.policy["storm_limit_per_structure_hour"]) or o_cnt >= int(self.policy["storm_limit_per_org_hour"]):
                storm_exceeded = True

        # Fetch matching rules & channels
        rules_res = await session.execute(
            select(NotificationRule).where(
                NotificationRule.org_id == alert.org_id,
                NotificationRule.alert_class == alert.alert_class,
                NotificationRule.enabled.is_(True),
                or_(NotificationRule.structure_id == alert.structure_id, NotificationRule.structure_id.is_(None)),
            )
        )
        rules = [r for r in rules_res.scalars().all() if severity_rank(alert.severity) >= severity_rank(r.min_severity)]
        if not rules:
            return jobs_created

        org_row = (await session.execute(select(Org).where(Org.id == alert.org_id))).scalar_one_or_none()
        org_tz = org_row.timezone if org_row else "UTC"

        contact_ids = set(explicit_contact_ids or [])
        channel_ids: set[int] = set()
        quiet_delay: Optional[datetime.datetime] = None
        for r in rules:
            if explicit_contact_ids is None:
                contact_ids.update(r.recipient_contact_ids or [])
            channel_ids.update(r.channel_config_ids or [])
            if not (r.critical_overrides_quiet and alert.severity == "CRITICAL"):
                q = compute_quiet_hours_delay(ts, org_tz, r.quiet_hours_start, r.quiet_hours_end)
                if q and (quiet_delay is None or q > quiet_delay):
                    quiet_delay = q

        if not contact_ids or not channel_ids:
            return jobs_created

        contacts = (
            await session.execute(select(Contact).where(Contact.id.in_(contact_ids), Contact.is_active.is_(True)))
        ).scalars().all()
        channels = (
            await session.execute(select(ChannelConfig).where(ChannelConfig.id.in_(channel_ids), ChannelConfig.enabled.is_(True)))
        ).scalars().all()

        allow_real_external = can_emit_external_notifications(alert.source_mode)
        send_at = quiet_delay or ts

        for contact in contacts:
            # Skip opted-out contacts for non-CRITICAL or non-structural classes
            if alert.alert_class != AlertClass.STRUCTURAL.value and alert.alert_class in (contact.opted_out_classes or []):
                continue
            for ch in channels:
                # Non-live isolation: demo/replay/shadow/eval runs ONLY dispatch to IN_APP/MAILPIT/MOCK test sinks!
                if not allow_real_external and not (ch.is_test_sink or ch.channel_type in ("IN_APP", "MAILPIT", "MOCK")):
                    continue

                if storm_exceeded:
                    hour_bucket = ts.strftime("%Y%m%d%H")
                    idem = f"storm:{alert.org_id}:{alert.structure_id}:{contact.id}:{ch.id}:{hour_bucket}"
                    storm_payload = {
                        "event_type": "STORM_SUMMARY",
                        "alert": alert_ctx,
                        "rendered": {
                            "subject": f"[STORM SUMMARY] High alert volume on {alert.structure_name}",
                            "plain_text": f"Multiple notifications grouped under storm control for {alert.structure_name}. Latest alert #{alert.id}: {alert_ctx['summary']}",
                            "html_body": f"<p>Multiple notifications grouped under storm control for <b>{alert.structure_name}</b>. Latest alert #{alert.id}.</p>",
                        },
                        "storm_grouped_count": 1,
                    }
                    # Increment existing queued storm summary or insert one per hour bucket
                    existing_storm = (
                        await session.execute(select(NotificationJob).where(NotificationJob.idempotency_key == idem))
                    ).scalar_one_or_none()
                    if existing_storm is not None:
                        p = dict(existing_storm.payload or {})
                        p["storm_grouped_count"] = int(p.get("storm_grouped_count", 1)) + 1
                        existing_storm.payload = p
                        continue
                    job = NotificationJob(
                        org_id=alert.org_id,
                        alert_id=alert.id,
                        contact_id=contact.id,
                        channel_config_id=ch.id,
                        channel_type=ch.channel_type,
                        recipient_address=contact.email or contact.slack_handle or contact.name,
                        idempotency_key=idem,
                        reason_tag="storm_summary",
                        source_mode=alert.source_mode,
                        run_namespace=alert.run_namespace,
                        payload=storm_payload,
                        status="QUEUED",
                        attempt_count=0,
                        max_attempts=int(self.policy["retry_max_attempts"]),
                        next_attempt_at=send_at,
                        created_at=ts,
                    )
                    session.add(job)
                    jobs_created.append(job)
                    continue

                idem = f"{alert.id}:{contact.id}:{ch.id}:{reason_tag}"
                rendered = render_alert_notification(alert_ctx, public_base_url=public_base)
                job_payload = {
                    "schema_version": "1.0",
                    "event_type": "ALERT_NOTIFICATION",
                    "is_test": False,
                    "source_mode": alert.source_mode,
                    "run_namespace": alert.run_namespace,
                    "alert": alert_ctx,
                    "rendered": rendered,
                    "links": {
                        "alert_url": rendered["alert_link"],
                        "history_url": rendered["history_link"],
                        "unsubscribe_url": rendered["unsubscribe_link"],
                    },
                }
                ins = (
                    pg_insert(NotificationJob)
                    .values(
                        org_id=alert.org_id,
                        alert_id=alert.id,
                        contact_id=contact.id,
                        channel_config_id=ch.id,
                        channel_type=ch.channel_type,
                        recipient_address=contact.email or contact.slack_handle or contact.name,
                        idempotency_key=idem,
                        reason_tag=reason_tag,
                        source_mode=alert.source_mode,
                        run_namespace=alert.run_namespace,
                        payload=job_payload,
                        status="QUEUED",
                        attempt_count=0,
                        max_attempts=int(self.policy["retry_max_attempts"]),
                        next_attempt_at=send_at,
                        created_at=ts,
                    )
                    .on_conflict_do_nothing(index_elements=["idempotency_key"])
                )
                await session.execute(ins)

        return jobs_created

    async def apply_user_transition(
        self,
        session: AsyncSession,
        *,
        alert_id: int,
        target_status: str,
        actor: str,
        reason: Optional[str] = None,
        note: Optional[str] = None,
        false_alarm_reason: Optional[str] = None,
        now: Optional[datetime.datetime] = None,
        auth_origin: str = "authenticated",
    ) -> Alert:
        """Apply human lifecycle transition (acknowledge / resolve / false-alarm / reopen) atomically."""
        ts = _ensure_utc(now or self.clock())
        assert ts is not None
        alert = (
            await session.execute(select(Alert).where(Alert.id == alert_id).with_for_update())
        ).scalar_one_or_none()
        if alert is None:
            raise LookupError(f"Alert #{alert_id} not found")

        inside_reopen = False
        if alert.lifecycle_status == "RESOLVED" and target_status.upper().strip() == "REOPENED":
            ref_time = _ensure_utc(alert.last_seen or alert.updated_at)
            assert ref_time is not None
            inside_reopen = (ts - ref_time).total_seconds() <= float(self.policy["reopen_window_hours"]) * 3600.0

        nxt, ack_bool = transition_alert_status(
            alert.lifecycle_status,
            target_status,
            current_acknowledged=alert.acknowledged,
            actor=actor,
            reason=reason,
            false_alarm_reason=false_alarm_reason,
            inside_reopen_window=inside_reopen,
        )

        prev = alert.lifecycle_status
        alert.lifecycle_status = nxt
        alert.acknowledged = ack_bool
        alert.updated_at = ts

        session.add(
            AlertHistory(
                org_id=alert.org_id,
                alert_id=alert.id,
                actor=actor,
                from_status=prev,
                to_status=nxt,
                reason=false_alarm_reason or reason or nxt,
                note=note,
                details={"false_alarm_reason": false_alarm_reason} if false_alarm_reason else {},
                auth_origin=auth_origin,
                created_at=ts,
            )
        )

        if nxt == "FALSE_ALARM":
            hist_rows = (
                await session.execute(
                    select(AlertHistory).where(AlertHistory.alert_id == alert.id).order_by(AlertHistory.id)
                )
            ).scalars().all()
            state_hist = [
                {
                    "from": h.from_status,
                    "to": h.to_status,
                    "actor": h.actor,
                    "reason": h.reason,
                    "at": h.created_at.isoformat(),
                }
                for h in hist_rows
            ]
            cov = dict(alert.coverage_flags or {})
            session.add(
                FalseAlarmFeedback(
                    org_id=alert.org_id,
                    alert_id=alert.id,
                    structure_id=alert.structure_id,
                    detector_id=alert.detector_id,
                    detector_version_id=alert.detector_version_id,
                    reason_code=str(false_alarm_reason).upper().strip(),
                    note=note,
                    actor=actor,
                    score_snapshot=cov.get("score"),
                    temperature_c=cov.get("current_temperature_c"),
                    state_history=state_hist,
                    coverage_flags=cov,
                    created_at=ts,
                )
            )

        await session.flush()
        return alert

    async def run_periodic_checks(self, session: AsyncSession, now: Optional[datetime.datetime] = None) -> Dict[str, int]:
        """Run escalation timers, critical reminders, maintenance window end re-evaluations, and durable sweeper."""
        ts = _ensure_utc(now or self.clock())
        assert ts is not None
        stats = {"escalated": 0, "reminded": 0, "windows_reevaluated": 0, "sweeper_recovered": 0}

        # 1. Re-evaluate expired maintenance windows with active suppressed alerts
        exp_wins = (
            await session.execute(
                select(MaintenanceWindow).where(
                    MaintenanceWindow.end_time <= ts,
                    MaintenanceWindow.reevaluated_at.is_(None),
                ).with_for_update()
            )
        ).scalars().all()
        for win in exp_wins:
            sup_alerts = (
                await session.execute(
                    select(Alert)
                    .where(
                        Alert.suppressed_by_window_id == win.id,
                        Alert.lifecycle_status == "SUPPRESSED",
                    )
                    .order_by(Alert.id.asc())
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
            for a in sup_alerts:
                if a.condition_cleared:
                    nxt, ack_bool = transition_alert_status(
                        "SUPPRESSED", "RESOLVED", current_acknowledged=a.acknowledged, actor="system:window_end"
                    )
                else:
                    nxt, ack_bool = transition_alert_status(
                        "SUPPRESSED", "OPEN", current_acknowledged=a.acknowledged, actor="system:window_end"
                    )
                a.lifecycle_status = nxt
                a.acknowledged = ack_bool
                a.suppressed_by_window_id = None
                a.updated_at = ts
                session.add(
                    AlertHistory(
                        org_id=a.org_id,
                        alert_id=a.id,
                        actor="system:window_end",
                        from_status="SUPPRESSED",
                        to_status=nxt,
                        reason="MAINTENANCE_WINDOW_ENDED",
                        note=f"Maintenance window #{win.id} ended at {win.end_time.isoformat()}.",
                        created_at=ts,
                    )
                )
                if nxt == "OPEN":
                    await self._enqueue_notifications(
                        session,
                        alert=a,
                        ev=None,
                        reason_tag=f"window_ended_{win.id}",
                        is_first_structural_critical=False,
                        bypass_cooldown=True,
                        ts=ts,
                    )
                    a.last_notified_at = ts
            win.reevaluated_at = ts
            stats["windows_reevaluated"] += 1

        # 2. Escalation timer for unack STRUCTURAL CRITICAL (>= escalation_delay_seconds)
        unack_crits = (
            await session.execute(
                select(Alert)
                .where(
                    Alert.alert_class == AlertClass.STRUCTURAL.value,
                    Alert.severity == "CRITICAL",
                    Alert.lifecycle_status.in_(("OPEN", "REOPENED")),
                    Alert.migrated.is_(False),
                )
                .order_by(Alert.id.asc())
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()

        for alert in unack_crits:
            # Find rule overrides if present
            rule_res = (
                await session.execute(
                    select(NotificationRule).where(
                        NotificationRule.org_id == alert.org_id,
                        NotificationRule.alert_class == "STRUCTURAL",
                        NotificationRule.enabled.is_(True),
                        or_(NotificationRule.structure_id == alert.structure_id, NotificationRule.structure_id.is_(None)),
                    ).order_by(NotificationRule.structure_id.is_(None))
                )
            ).scalars().all()
            esc_delay = rule_res[0].escalation_delay_seconds if rule_res else int(self.policy["escalation_delay_seconds"])
            rem_interval = rule_res[0].reminder_interval_seconds if rule_res else int(self.policy["reminder_interval_seconds"])
            max_rems = rule_res[0].max_reminders if rule_res else int(self.policy["max_reminders"])
            esc_contacts: List[int] = []
            for r in rule_res:
                esc_contacts.extend(r.escalation_contact_ids or [])

            ref_start = _ensure_utc(alert.first_seen or alert.created_at)
            assert ref_start is not None
            if alert.escalated_at is None and esc_contacts and (ts - ref_start).total_seconds() >= esc_delay:
                alert.escalated_at = ts
                alert.updated_at = ts
                await self._enqueue_notifications(
                    session,
                    alert=alert,
                    ev=None,
                    reason_tag="escalation_timeout",
                    is_first_structural_critical=False,
                    bypass_cooldown=True,
                    ts=ts,
                    explicit_contact_ids=list(set(esc_contacts)),
                )
                stats["escalated"] += 1

            # 3. Unack CRITICAL periodic reminder
            last_n = _ensure_utc(alert.last_notified_at or alert.first_seen or alert.created_at)
            assert last_n is not None
            if alert.reminder_count < max_rems and (ts - last_n).total_seconds() >= rem_interval:
                alert.reminder_count += 1
                alert.last_notified_at = ts
                alert.updated_at = ts
                await self._enqueue_notifications(
                    session,
                    alert=alert,
                    ev=None,
                    reason_tag=f"critical_reminder_{alert.reminder_count}",
                    is_first_structural_critical=False,
                    bypass_cooldown=True,
                    ts=ts,
                )
                stats["reminded"] += 1

        # 4. Durable-state sweeper: recover alerts from committed Events lacking an alert
        stats["sweeper_recovered"] = await self.run_sweeper(session, now=ts)
        await session.flush()
        return stats

    async def run_sweeper(self, session: AsyncSession, now: Optional[datetime.datetime] = None) -> int:
        """Idempotently create missing alerts for committed durable Events lacking a linked/matching Alert."""
        ts = _ensure_utc(now or self.clock())
        assert ts is not None
        stmt = (
            select(Event)
            .where(
                Event.type.in_(("STRUCTURAL", "SENSOR_FAULT", "SOURCE_DOWN", "DB_DEGRADED", "DRIFTING")),
                Event.status == "OPEN",
            )
            .order_by(Event.started_at.asc(), Event.event_id.asc())
            .limit(100)
        )
        events = (await session.execute(stmt)).scalars().all()
        recovered = 0
        for ev_row in events:
            linked = (
                await session.execute(select(Alert.id).where(Alert.event_id == ev_row.event_id).limit(1))
            ).scalar_one_or_none()
            if linked is not None:
                continue

            ev_meta = dict(ev_row.evidence or {})
            cand_key = build_incident_key(
                ev_row.org_id,
                ev_row.structure_id,
                AlertClass.STRUCTURAL.value if ev_row.type == "STRUCTURAL" else (
                    AlertClass.ADVISORY.value if ev_row.type == "DRIFTING" else AlertClass.MAINTENANCE.value
                ),
                ev_row.detector_id or "system",
                ev_meta.get("affected_items") or ([ev_row.sensor_id] if ev_row.sensor_id else []),
                alert_subtype=ev_meta.get("alert_subtype") or (None if ev_row.type == "STRUCTURAL" else ev_row.type),
            )
            ev_ts = _ensure_utc(ev_row.started_at) or ts
            already = (
                await session.execute(
                    select(Alert.id).where(
                        Alert.org_id == ev_row.org_id,
                        Alert.incident_key == cand_key,
                        Alert.lifecycle_status.in_(ACTIVE_ALERT_STATUSES),
                        Alert.last_seen >= ev_ts,
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if already is not None:
                continue

            struct_row = (
                await session.execute(select(Structure).where(Structure.structure_id == ev_row.structure_id))
            ).scalar_one_or_none()
            l_state = struct_row.lifecycle_state if struct_row else "LIVE"
            s_name = struct_row.name if struct_row else ev_row.structure_id
            det_state = ev_meta.get("detector_state") or (
                ev_row.severity if ev_row.type == "STRUCTURAL" else ev_row.type
            )
            cand = AlertCandidateEvent(
                org_id=ev_row.org_id,
                structure_id=ev_row.structure_id,
                structure_name=s_name,
                lifecycle_state=l_state,
                detector_state=det_state,
                alert_subtype=ev_meta.get("alert_subtype"),
                severity_override=ev_row.severity if ev_row.type != "STRUCTURAL" else None,
                detector_id=ev_row.detector_id or "system",
                detector_version=ev_meta.get("detector_version"),
                cadence_seconds=float(ev_meta.get("cadence_seconds", 300.0)),
                confirmation_count=int(ev_meta.get("confirmation_count", 2)),
                timestamp=_ensure_utc(ev_row.started_at) or ts,
                evidence_from=_ensure_utc(ev_row.started_at) or ts,
                evidence_to=_ensure_utc(ev_row.ended_at or ev_row.started_at) or ts,
                affected_items=list(ev_meta.get("affected_items") or ([ev_row.sensor_id] if ev_row.sensor_id else [])),
                coverage_flags=dict(ev_meta.get("coverage_flags") or {}),
                summary=ev_row.summary,
                event_id=ev_row.event_id,
                source_mode=str(ev_meta.get("source_mode") or "live"),
                run_namespace=str(ev_meta.get("run_namespace") or "live"),
            )
            created_or_updated = await self.ingest_event(session, cand)
            if created_or_updated is not None:
                recovered += 1
        return recovered
