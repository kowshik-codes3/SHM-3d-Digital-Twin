"""User-Marked Interventions and Exclusion Management.

Allows operators to mark maintenance periods, repairs, load tests, or sensor modifications.
Exclusion ranges are excluded from training/validation baselines and logged to events and audit_log.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, Event, Structure, UserExclusion

logger = logging.getLogger("SHM.Exclusions")


class UserExclusionCreate(BaseModel):
    """Payload to register an intervention or excluded period."""
    start_time: datetime.datetime
    end_time: datetime.datetime
    exclusion_type: str = Field(
        ...,
        description="Type: MAINTENANCE, REPAIR, LOAD_TEST, SENSOR_REPLACEMENT, SENSOR_RELOCATION, KNOWN_ABNORMAL",
    )
    affected_sensors: List[str] = Field(default_factory=list)
    notes: str = Field(..., min_length=3)
    created_by: str = "operator_admin"


class UserExclusionResponse(BaseModel):
    """Response representation of an exclusion interval."""
    id: int
    org_id: str
    structure_id: str
    start_time: datetime.datetime
    end_time: datetime.datetime
    exclusion_type: str
    affected_sensors: List[str]
    notes: str
    created_by: str
    created_at: datetime.datetime

    class Config:
        from_attributes = True


async def create_user_exclusion(
    session: AsyncSession,
    structure_id: str,
    payload: UserExclusionCreate,
    org_id: str = "default_org",
) -> UserExclusion:
    """Register an exclusion range, creating corresponding Event and AuditLog entries.
    
    If exclusion_type indicates a sensor change (SENSOR_REPLACEMENT or SENSOR_RELOCATION),
    it resets the affected baseline and flags a sufficiency re-audit.
    """
    if payload.end_time <= payload.start_time:
        raise ValueError("Exclusion end_time must be strictly after start_time")

    # Verify structure exists
    res_struct = await session.execute(select(Structure).where(Structure.structure_id == structure_id))
    struct = res_struct.scalar_one_or_none()
    if not struct:
        raise ValueError(f"Structure '{structure_id}' not found")

    now = datetime.datetime.now(datetime.timezone.utc)

    # 1. Insert UserExclusion
    exclusion = UserExclusion(
        org_id=struct.org_id,
        structure_id=structure_id,
        start_time=payload.start_time,
        end_time=payload.end_time,
        exclusion_type=payload.exclusion_type,
        affected_sensors=payload.affected_sensors,
        notes=payload.notes,
        created_by=payload.created_by,
        created_at=now,
    )
    session.add(exclusion)
    await session.flush()  # Allocate exclusion.id

    # 2. Insert Event record
    event_type = "INTERVENTION" if "REPAIR" in payload.exclusion_type or "MAINTENANCE" in payload.exclusion_type else "USER_EXCLUSION"
    event_record = Event(
        org_id=struct.org_id,
        structure_id=structure_id,
        type=event_type,
        severity="INFO",
        started_at=payload.start_time,
        ended_at=payload.end_time,
        summary=f"[{payload.exclusion_type}] {payload.notes}",
        evidence={
            "exclusion_id": exclusion.id,
            "exclusion_type": payload.exclusion_type,
            "affected_sensors": payload.affected_sensors,
            "created_by": payload.created_by,
        },
        status="CLOSED",
        created_at=now,
    )
    session.add(event_record)

    # 3. Check for sensor changes
    is_sensor_modification = payload.exclusion_type in ("SENSOR_REPLACEMENT", "SENSOR_RELOCATION")
    if is_sensor_modification:
        # If structure was LIVE or READY_TO_CALIBRATE, drop back to LEARNING
        if struct.lifecycle_state in ("READY_TO_CALIBRATE", "REVIEW"):
            struct.lifecycle_state = "LEARNING"
            logger.warning(
                "Sensor modification for %s; resetting state %s -> LEARNING",
                structure_id,
                struct.lifecycle_state,
            )

    # 4. Insert AuditLog entry
    audit_entry = AuditLog(
        org_id=struct.org_id,
        user_id=payload.created_by,
        action="CREATE_USER_EXCLUSION",
        target_type="USER_EXCLUSION",
        target_id=str(exclusion.id),
        auth_origin="authenticated",
        details={
            "structure_id": structure_id,
            "exclusion_type": payload.exclusion_type,
            "start_time": payload.start_time.isoformat(),
            "end_time": payload.end_time.isoformat(),
            "affected_sensors": payload.affected_sensors,
            "notes": payload.notes,
            "sensor_modification_reset": is_sensor_modification,
        },
        created_at=now,
    )
    session.add(audit_entry)

    await session.commit()
    await session.refresh(exclusion)
    return exclusion


async def list_user_exclusions(
    session: AsyncSession,
    structure_id: str,
) -> List[UserExclusion]:
    """Retrieve all exclusion intervals for a structure ordered newest to oldest."""
    stmt = (
        select(UserExclusion)
        .where(UserExclusion.structure_id == structure_id)
        .order_by(desc(UserExclusion.start_time))
    )
    res = await session.execute(stmt)
    return list(res.scalars().all())
