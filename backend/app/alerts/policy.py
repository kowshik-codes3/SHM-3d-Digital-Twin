"""Alert Policy Constants, Unified Event Schema & Routing Defaults.

All quantitative timers, thresholds, and limits below match docs/ALERT_POLICY.md
and are labeled "unvalidated defaults, no field data" until field tuning.
"""

from __future__ import annotations

import datetime
from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class AlertClass(str, Enum):
    STRUCTURAL = "STRUCTURAL"
    ADVISORY = "ADVISORY"
    MAINTENANCE = "MAINTENANCE"


class AlertSubtype(str, Enum):
    POSSIBLE_SLOW_SHIFT = "POSSIBLE_SLOW_SHIFT"  # provisional pending Stage 6 Round 4
    REVIEW_CALIBRATION = "REVIEW_CALIBRATION"    # provisional pending Stage 6 Round 4


class AlertSeverity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


class AlertLifecycleStatus(str, Enum):
    OPEN = "OPEN"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    RESOLVED = "RESOLVED"
    FALSE_ALARM = "FALSE_ALARM"
    SUPPRESSED = "SUPPRESSED"
    REOPENED = "REOPENED"


class FalseAlarmReason(str, Enum):
    TRAIN_PASSAGE = "TRAIN_PASSAGE"
    SENSOR_ISSUE = "SENSOR_ISSUE"
    WEATHER = "WEATHER"
    MAINTENANCE = "MAINTENANCE"
    UNKNOWN = "UNKNOWN"


class SourceMode(str, Enum):
    LIVE = "live"
    DEMO = "demo"
    REPLAY = "replay"
    SHADOW = "shadow"
    EVALUATION = "evaluation"


# Pre-registered defaults (unvalidated defaults, no field data — see docs/ALERT_POLICY.md)
ALERT_POLICY_DEFAULTS: Dict[str, Any] = {
    "policy_note": "unvalidated defaults, no field data",
    "cooldown_seconds": 1800,               # 30 min
    "reminder_interval_seconds": 1800,      # 30 min
    "max_reminders": 3,
    "escalation_delay_seconds": 3600,       # 60 min (STRUCTURAL CRITICAL)
    "reopen_window_hours": 24.0,
    "flapping_threshold_cycles": 4,
    "flapping_window_minutes": 60,
    "storm_limit_per_structure_hour": 10,
    "storm_limit_per_org_hour": 30,
    "auto_resolve_clear_streaks": 3,        # N x detector interval / N recordings
    "cross_structure_min_count": 2,
    "cross_structure_window_seconds": 300,  # 5 min
    "low_availability_pct_threshold": 80.0,
    "sweeper_interval_seconds": 10.0,
    "digest_default_hour_local": 7,
    "digest_default_minute_local": 0,
    "retry_base_delay_seconds": 5.0,
    "retry_max_delay_seconds": 300.0,
    "retry_max_attempts": 5,
    "circuit_breaker_failure_threshold": 5,
    "circuit_breaker_cooldown_seconds": 120.0,
}

SILENT_LOG_ONLY_STATES = frozenset({"LOW_CONFIDENCE", "TRANSIENT_LOAD", "NORMAL"})
NON_EXTERNAL_SOURCE_MODES = frozenset({
    SourceMode.DEMO.value,
    SourceMode.REPLAY.value,
    SourceMode.SHADOW.value,
    SourceMode.EVALUATION.value,
})


def can_emit_external_notifications(source_mode: str) -> bool:
    """Only live production runs may target real external webhooks/SMTP; non-live modes stay isolated."""
    return str(source_mode).lower().strip() == SourceMode.LIVE.value


def derive_legacy_system_status(severity: str) -> str:
    """Compute legacy alerts.system_status column ('WARNING' | 'CRITICAL') without altering ck_alerts_system_status.

    Used strictly to satisfy Stage 5 legacy schema constraint on non-structural rows.
    Stage 7 routing, triage, and templates must NEVER inspect system_status on non-structural rows.
    """
    return "CRITICAL" if str(severity).upper().strip() == "CRITICAL" else "WARNING"


def severity_rank(severity: str) -> int:
    mapping = {"INFO": 1, "WARNING": 2, "CRITICAL": 3}
    return mapping.get(str(severity).upper().strip(), 0)


class AlertCandidateEvent(BaseModel):
    """Unified internal event type connecting both StructureRuntime and PluggableStructureRuntime to AlertService."""

    org_id: str = "default_org"
    structure_id: str
    structure_name: str
    lifecycle_state: str = "LIVE"
    detector_state: str  # CRITICAL | WARNING | DRIFTING | SENSOR_FAULT | SOURCE_DOWN | DB_DEGRADED | NORMAL | LOW_CONFIDENCE | TRANSIENT_LOAD
    alert_subtype: Optional[str] = None
    severity_override: Optional[str] = None
    detector_id: str
    detector_version: Optional[str] = None
    detector_version_id: Optional[int] = None
    config_version: Optional[int] = None
    cadence_seconds: float = 300.0
    confirmation_units: str = "recordings"
    confirmation_count: int = 2
    timestamp: datetime.datetime = Field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc))
    evidence_from: Optional[datetime.datetime] = None
    evidence_to: Optional[datetime.datetime] = None
    localized_defect_node: Optional[str] = None
    affected_items: List[str] = Field(default_factory=list)
    nodes_json: Dict[str, Any] = Field(default_factory=dict)
    coverage_flags: Dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    event_id: Optional[int] = None
    score: Optional[float] = None
    temperature_c: Optional[float] = None
    source_mode: str = SourceMode.LIVE.value
    run_namespace: str = "live"
    measurement_details: Dict[str, Any] = Field(default_factory=dict)
