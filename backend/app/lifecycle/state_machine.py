"""Structure Lifecycle State Machine and Audit Transition Engine.

States:
    SETUP -> LEARNING -> READY_TO_CALIBRATE -> CALIBRATING -> REVIEW -> LIVE
    -> (RECALIBRATING | PAUSED | RETIRED)
    Also: LEARNING_STALLED (data stopped or quality too low).

Rules:
1. Transitions are stored (who, what, when, reason) in audit_log.
2. Illegal transitions are strictly rejected.
3. In SETUP/LEARNING/LEARNING_STALLED/READY_TO_CALIBRATE/CALIBRATING/REVIEW:
   - Structural alarms (WARNING, CRITICAL) are suppressed.
   - Sensor fault / hardware gates remain active.
   - Live telemetry status displays the lifecycle state directly.
4. Combined state in LIVE / RECALIBRATING follows Stage 3A rules with calibration coverage attached.
"""

from __future__ import annotations

import datetime
from enum import Enum
import logging
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, Structure

logger = logging.getLogger("SHM.Lifecycle")


class StructureLifecycleState(str, Enum):
    SETUP = "SETUP"
    LEARNING = "LEARNING"
    LEARNING_STALLED = "LEARNING_STALLED"
    READY_TO_CALIBRATE = "READY_TO_CALIBRATE"
    CALIBRATING = "CALIBRATING"
    REVIEW = "REVIEW"
    LIVE = "LIVE"
    RECALIBRATING = "RECALIBRATING"
    PAUSED = "PAUSED"
    RETIRED = "RETIRED"
    NO_VALID_CALIBRATION = "NO_VALID_CALIBRATION"


class IllegalStateTransitionError(ValueError):
    """Raised when an invalid structure lifecycle state transition is attempted."""

    def __init__(self, from_state: str, to_state: str, allowed: List[str]) -> None:
        self.from_state = from_state
        self.to_state = to_state
        self.allowed = allowed
        super().__init__(
            f"Cannot transition structure from '{from_state}' to '{to_state}'. "
            f"Allowed next states: {allowed or 'None (terminal)'}"
        )


VALID_TRANSITIONS: Dict[StructureLifecycleState, Set[StructureLifecycleState]] = {
    StructureLifecycleState.SETUP: {
        StructureLifecycleState.LEARNING,
    },
    StructureLifecycleState.LEARNING: {
        StructureLifecycleState.READY_TO_CALIBRATE,
        StructureLifecycleState.LEARNING_STALLED,
        StructureLifecycleState.NO_VALID_CALIBRATION,
        StructureLifecycleState.RETIRED,
    },
    StructureLifecycleState.LEARNING_STALLED: {
        StructureLifecycleState.LEARNING,
        StructureLifecycleState.NO_VALID_CALIBRATION,
        StructureLifecycleState.RETIRED,
    },
    StructureLifecycleState.READY_TO_CALIBRATE: {
        StructureLifecycleState.CALIBRATING,
        StructureLifecycleState.LEARNING,
        StructureLifecycleState.NO_VALID_CALIBRATION,
        StructureLifecycleState.RETIRED,
    },
    StructureLifecycleState.CALIBRATING: {
        StructureLifecycleState.REVIEW,
        StructureLifecycleState.LEARNING,
        StructureLifecycleState.READY_TO_CALIBRATE,
        StructureLifecycleState.NO_VALID_CALIBRATION,
    },
    StructureLifecycleState.REVIEW: {
        StructureLifecycleState.LIVE,
        StructureLifecycleState.LEARNING,
        StructureLifecycleState.CALIBRATING,
        StructureLifecycleState.NO_VALID_CALIBRATION,
    },
    StructureLifecycleState.LIVE: {
        StructureLifecycleState.RECALIBRATING,
        StructureLifecycleState.PAUSED,
        StructureLifecycleState.NO_VALID_CALIBRATION,
        StructureLifecycleState.RETIRED,
    },
    StructureLifecycleState.RECALIBRATING: {
        StructureLifecycleState.REVIEW,
        StructureLifecycleState.LIVE,
        StructureLifecycleState.NO_VALID_CALIBRATION,
    },
    StructureLifecycleState.PAUSED: {
        StructureLifecycleState.LIVE,
        StructureLifecycleState.NO_VALID_CALIBRATION,
        StructureLifecycleState.RETIRED,
    },
    StructureLifecycleState.NO_VALID_CALIBRATION: {
        StructureLifecycleState.LEARNING,
        StructureLifecycleState.READY_TO_CALIBRATE,
        StructureLifecycleState.CALIBRATING,
        StructureLifecycleState.RECALIBRATING,
        StructureLifecycleState.RETIRED,
    },
    StructureLifecycleState.RETIRED: set(),  # Terminal state
}


def get_allowed_transitions(current_state: str | StructureLifecycleState) -> List[str]:
    """Return list of allowed target states for a given current state."""
    state_enum = StructureLifecycleState(current_state) if isinstance(current_state, str) else current_state
    allowed = VALID_TRANSITIONS.get(state_enum, set())
    return sorted([s.value for s in allowed])


def validate_transition(
    current_state: str | StructureLifecycleState,
    target_state: str | StructureLifecycleState,
) -> None:
    """Validate that moving from current_state to target_state is permitted."""
    src = StructureLifecycleState(current_state) if isinstance(current_state, str) else current_state
    dst = StructureLifecycleState(target_state) if isinstance(target_state, str) else target_state

    allowed = VALID_TRANSITIONS.get(src, set())
    if dst not in allowed:
        raise IllegalStateTransitionError(
            from_state=src.value,
            to_state=dst.value,
            allowed=sorted([s.value for s in allowed]),
        )


def is_structural_alarm_suppressed(lifecycle_state: str | StructureLifecycleState) -> bool:
    """Return True if structural alarms (WARNING/CRITICAL) should be suppressed."""
    state_val = lifecycle_state.value if isinstance(lifecycle_state, StructureLifecycleState) else str(lifecycle_state)
    # Alarms only evaluate when LIVE or RECALIBRATING
    return state_val not in (StructureLifecycleState.LIVE.value, StructureLifecycleState.RECALIBRATING.value)


def compute_payload_status(
    lifecycle_state: str | StructureLifecycleState,
    combined_detector_state: str,
    sensor_fault_active: bool = False,
) -> str:
    """Determine the effective top-level status reported to dashboards and WebSocket clients.
    
    In non-LIVE states:
    - Data quality and sensor faults stay ON and surface immediately.
    - Otherwise, structural alarms are OFF and state is reported as the lifecycle state.
    
    In LIVE / RECALIBRATING states:
    - Follows detector aggregation (NORMAL, LOW_CONFIDENCE, WARNING, CRITICAL, SENSOR_FAULT).
    """
    state_val = lifecycle_state.value if isinstance(lifecycle_state, StructureLifecycleState) else str(lifecycle_state)

    # Data quality and sensor-fault checks stay strictly ON in all lifecycle states
    if sensor_fault_active:
        return "SENSOR_FAULT"
    if combined_detector_state in ("SENSOR_FAULT", "LOW_CONFIDENCE", "TRANSIENT_LOAD"):
        return combined_detector_state

    if state_val in (StructureLifecycleState.LIVE.value, StructureLifecycleState.RECALIBRATING.value):
        return combined_detector_state

    if state_val == StructureLifecycleState.NO_VALID_CALIBRATION.value:
        return "LOW_CONFIDENCE"

    return state_val


async def transition_structure_lifecycle(
    session: AsyncSession,
    structure_id: str,
    target_state: str | StructureLifecycleState,
    user_id: str,
    reason: str,
    metadata: Optional[Dict[str, Any]] = None,
    auth_origin: str = "authenticated",
) -> StructureLifecycleState:
    """Safely transition a structure's lifecycle state with transactional audit logging.
    
    Args:
        session: Active SQLAlchemy async session.
        structure_id: ID of the structure asset.
        target_state: Destination lifecycle state.
        user_id: ID of operator, worker, or automated agent requesting the transition.
        reason: Justification note for the audit log.
        metadata: Optional contextual attributes.
        
    Returns:
        The newly applied StructureLifecycleState.
        
    Raises:
        IllegalStateTransitionError: If the transition violates state machine rules.
        ValueError: If structure is not found.
    """
    stmt = select(Structure).where(Structure.structure_id == structure_id)
    result = await session.execute(stmt)
    struct = result.scalar_one_or_none()
    if not struct:
        raise ValueError(f"Structure with ID '{structure_id}' not found")

    current_state_enum = StructureLifecycleState(struct.lifecycle_state)
    target_state_enum = (
        StructureLifecycleState(target_state) if isinstance(target_state, str) else target_state
    )

    if current_state_enum == target_state_enum:
        logger.info("Structure %s already in state %s; no transition needed", structure_id, target_state_enum.value)
        return current_state_enum

    # Enforce state machine rules
    validate_transition(current_state_enum, target_state_enum)

    now = datetime.datetime.now(datetime.timezone.utc)

    # Update structure record
    struct.lifecycle_state = target_state_enum.value
    struct.lifecycle_updated_at = now

    # Write immutable audit log entry
    audit_entry = AuditLog(
        org_id=struct.org_id,
        user_id=user_id,
        action="LIFECYCLE_TRANSITION",
        target_type="STRUCTURE",
        target_id=structure_id,
        auth_origin=auth_origin,
        details={
            "from_state": current_state_enum.value,
            "to_state": target_state_enum.value,
            "reason": reason,
            "metadata": metadata or {},
            "timestamp": now.isoformat(),
        },
        created_at=now,
    )
    session.add(audit_entry)
    await session.commit()

    logger.info(
        "Transitioned structure %s: %s -> %s (by=%s, reason='%s')",
        structure_id,
        current_state_enum.value,
        target_state_enum.value,
        user_id,
        reason,
    )
    return target_state_enum
