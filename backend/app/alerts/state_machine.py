"""Enforced Alert Lifecycle State Machine (Target: 100% Line + Branch Coverage)."""

from __future__ import annotations

from typing import Dict, Optional, Set, Tuple

ALLOWED_ALERT_TRANSITIONS: Dict[str, Set[str]] = {
    "OPEN": {"ACKNOWLEDGED", "RESOLVED", "FALSE_ALARM", "SUPPRESSED"},
    "REOPENED": {"ACKNOWLEDGED", "RESOLVED", "FALSE_ALARM", "SUPPRESSED"},
    "ACKNOWLEDGED": {"RESOLVED", "FALSE_ALARM", "SUPPRESSED"},
    "SUPPRESSED": {"OPEN", "RESOLVED"},
    "RESOLVED": {"REOPENED"},
    "FALSE_ALARM": set(),
}

VALID_FALSE_ALARM_REASONS: Set[str] = {
    "TRAIN_PASSAGE",
    "SENSOR_ISSUE",
    "WEATHER",
    "MAINTENANCE",
    "UNKNOWN",
}


def transition_alert_status(
    current_status: str,
    target_status: str,
    *,
    current_acknowledged: bool = False,
    actor: Optional[str] = None,
    reason: Optional[str] = None,
    false_alarm_reason: Optional[str] = None,
    inside_reopen_window: bool = False,
) -> Tuple[str, bool]:
    """Validate and compute the next alert lifecycle status and legacy acknowledged boolean.

    Returns:
        (next_lifecycle_status, next_acknowledged_bool)
    """
    cur = str(current_status).upper().strip()
    nxt = str(target_status).upper().strip()

    if cur not in ALLOWED_ALERT_TRANSITIONS:
        raise ValueError(f"Unknown current alert status: '{current_status}'")
    if nxt not in ALLOWED_ALERT_TRANSITIONS:
        raise ValueError(f"Unknown target alert status: '{target_status}'")
    if nxt not in ALLOWED_ALERT_TRANSITIONS[cur]:
        raise ValueError(f"Illegal alert status transition: '{cur}' -> '{nxt}'")

    if nxt == "FALSE_ALARM":
        code = str(false_alarm_reason or "").upper().strip()
        if code not in VALID_FALSE_ALARM_REASONS:
            raise ValueError(
                f"Marking FALSE_ALARM requires a valid reason code ({sorted(VALID_FALSE_ALARM_REASONS)}), got '{false_alarm_reason}'"
            )

    if cur == "RESOLVED" and nxt == "REOPENED" and not inside_reopen_window:
        raise ValueError("Cannot REOPEN resolved alert outside configured reopen window")

    if nxt in {"ACKNOWLEDGED"}:
        if not actor or not str(actor).strip():
            raise ValueError("Transition to ACKNOWLEDGED requires a non-empty actor")
        return nxt, True

    if nxt in {"OPEN", "REOPENED"}:
        return nxt, False

    if nxt == "FALSE_ALARM":
        return nxt, True

    # RESOLVED or SUPPRESSED preserve prior review state unless resolved by human actor
    if nxt == "RESOLVED" and actor and not str(actor).startswith("system:"):
        return nxt, True

    return nxt, bool(current_acknowledged)
