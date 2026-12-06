"""Stage 7 Alert Lifecycle, Routing, Deduplication & Notification Policy Package."""

from .incident_key import build_incident_key
from .policy import (
    ALERT_POLICY_DEFAULTS,
    AlertCandidateEvent,
    AlertClass,
    AlertLifecycleStatus,
    AlertSeverity,
    AlertSubtype,
    FalseAlarmReason,
    SourceMode,
    can_emit_external_notifications,
    derive_legacy_system_status,
)
from .state_machine import ALLOWED_ALERT_TRANSITIONS, transition_alert_status

__all__ = [
    "ALERT_POLICY_DEFAULTS",
    "ALLOWED_ALERT_TRANSITIONS",
    "AlertCandidateEvent",
    "AlertClass",
    "AlertLifecycleStatus",
    "AlertSeverity",
    "AlertSubtype",
    "FalseAlarmReason",
    "SourceMode",
    "build_incident_key",
    "can_emit_external_notifications",
    "derive_legacy_system_status",
    "transition_alert_status",
]
