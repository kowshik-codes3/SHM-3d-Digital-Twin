"""Async Historical Read API Router for Stage 5 TimescaleDB Queries.

Exposes paginated, time-bounded endpoints under `/api/v1/structures/{structure_id}/...`
with OpenAPI schemas and consistent UTC ISO timestamps.
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import AuthPrincipal, get_scoped_session, record_security_event, require_policy
from app.auth.policy import MAINTENANCE_SAFE_EVENT_TYPES, ROLE_MAINTENANCE
from app.db.models import Structure
from app.db.repositories.read_repository import ReadRepository

router = APIRouter(prefix="/api/v1/structures/{structure_id}", tags=["History & Time-Series"])


async def _ensure_structure_in_org(session: AsyncSession, structure_id: str, org_id: str) -> None:
    """Q6 Step 4: verify resource belongs to caller org, returning uniform 404 on missing or cross-tenant."""
    row = (
        await session.execute(
            select(Structure.structure_id).where(
                Structure.org_id == org_id,
                Structure.structure_id == structure_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Resource not found")


def _parse_time_range(
    t_from: Optional[str],
    t_to: Optional[str],
    default_hours: float = 24.0,
    max_days: float = 366.0,
) -> tuple[datetime.datetime, datetime.datetime]:
    now = datetime.datetime.now(datetime.timezone.utc)
    if t_to:
        dt_to = datetime.datetime.fromisoformat(t_to.replace("Z", "+00:00"))
        if dt_to.tzinfo is None:
            dt_to = dt_to.replace(tzinfo=datetime.timezone.utc)
    else:
        dt_to = now

    if t_from:
        dt_from = datetime.datetime.fromisoformat(t_from.replace("Z", "+00:00"))
        if dt_from.tzinfo is None:
            dt_from = dt_from.replace(tzinfo=datetime.timezone.utc)
    else:
        dt_from = dt_to - datetime.timedelta(hours=default_hours)

    if dt_from > dt_to:
        raise HTTPException(status_code=400, detail="'from' timestamp must be <= 'to' timestamp")
    if (dt_to - dt_from).total_seconds() > max_days * 86400.0:
        raise HTTPException(status_code=400, detail=f"Requested range exceeds max allowed {max_days} days")

    return dt_from.astimezone(datetime.timezone.utc), dt_to.astimezone(datetime.timezone.utc)


class TimeSeriesResponse(BaseModel):
    structure_id: str
    agg: Optional[str] = None
    count: int
    items: List[Dict[str, Any]] = Field(default_factory=list)


class RawChunksResponse(BaseModel):
    structure_id: str
    decimate: int
    truncated: bool
    chunk_count: int
    chunks: List[Dict[str, Any]] = Field(default_factory=list)


def _repo() -> ReadRepository:
    return ReadRepository()


@router.get("/frequencies", response_model=TimeSeriesResponse)
async def get_frequencies(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    mode: Optional[str] = Query(None),
    agg: str = Query("auto", pattern="^(auto|raw|5m|1h|1d)$"),
    limit: int = Query(2000, ge=1, le=5000),
    principal: AuthPrincipal = require_policy("history.structural_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts)
    return await _repo().get_frequencies(structure_id, dt_from, dt_to, mode=mode, agg=agg, limit=limit, org_id=principal.org_id)


@router.get("/residuals", response_model=TimeSeriesResponse)
async def get_residuals(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    detector: Optional[str] = Query(None),
    agg: str = Query("auto", pattern="^(auto|raw|5m|1h|1d)$"),
    limit: int = Query(2000, ge=1, le=5000),
    principal: AuthPrincipal = require_policy("history.structural_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts)
    return await _repo().get_residuals(structure_id, dt_from, dt_to, detector_id=detector, agg=agg, limit=limit, org_id=principal.org_id)


@router.get("/temperature", response_model=TimeSeriesResponse)
async def get_temperature(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    agg: str = Query("auto", pattern="^(auto|raw|5m|1h|1d)$"),
    limit: int = Query(2000, ge=1, le=5000),
    principal: AuthPrincipal = require_policy("history.ops_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts)
    return await _repo().get_temperature(structure_id, dt_from, dt_to, agg=agg, limit=limit, org_id=principal.org_id)


@router.get("/states", response_model=TimeSeriesResponse)
async def get_states(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    limit: int = Query(2000, ge=1, le=5000),
    principal: AuthPrincipal = require_policy("history.structural_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts)
    return await _repo().get_states(structure_id, dt_from, dt_to, limit=limit, org_id=principal.org_id)


@router.get("/quality", response_model=TimeSeriesResponse)
async def get_quality(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    sensor: Optional[str] = Query(None),
    agg: str = Query("auto", pattern="^(auto|raw|1h|1d)$"),
    limit: int = Query(2000, ge=1, le=5000),
    principal: AuthPrincipal = require_policy("history.ops_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts)
    return await _repo().get_quality(structure_id, dt_from, dt_to, sensor_id=sensor, agg=agg, limit=limit, org_id=principal.org_id)


@router.get("/events", response_model=TimeSeriesResponse)
async def get_events(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    type: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=2000),
    principal: AuthPrincipal = require_policy("history.ops_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts)
    allowed_ev = sorted(MAINTENANCE_SAFE_EVENT_TYPES) if principal.role == ROLE_MAINTENANCE else None
    if principal.role == ROLE_MAINTENANCE and type and type.upper().strip() not in MAINTENANCE_SAFE_EVENT_TYPES:
        raise HTTPException(status_code=403, detail="Role 'maintenance' cannot query structural event types")
    return await _repo().get_events(
        structure_id,
        dt_from,
        dt_to,
        event_type=type,
        limit=limit,
        org_id=principal.org_id,
        allowed_event_types=allowed_ev,
    )


@router.get("/recordings", response_model=TimeSeriesResponse)
async def get_recordings(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    limit: int = Query(500, ge=1, le=2000),
    principal: AuthPrincipal = require_policy("history.ops_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts)
    return await _repo().get_recordings(structure_id, dt_from, dt_to, limit=limit, org_id=principal.org_id)


@router.get("/raw", response_model=RawChunksResponse)
async def get_raw_samples(
    structure_id: str,
    from_ts: Optional[str] = Query(None, alias="from"),
    to_ts: Optional[str] = Query(None, alias="to"),
    sensors: Optional[str] = Query(None, description="Comma-separated sensor IDs"),
    decimate: int = Query(1, ge=1, le=50),
    principal: AuthPrincipal = require_policy("history.structural_read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    dt_from, dt_to = _parse_time_range(from_ts, to_ts, default_hours=0.1, max_days=2.0)
    sensor_list = [s.strip() for s in sensors.split(",") if s.strip()] if sensors else None
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        actor_api_key_id=principal.api_key_id,
        event_type="RAW_SAMPLES_EXPORT",
        target_type="STRUCTURE",
        target_id=structure_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"sensors": sensor_list, "decimate": decimate},
    )
    return await _repo().get_raw_chunks(
        structure_id,
        dt_from,
        dt_to,
        sensors=sensor_list,
        decimate=decimate,
        max_bytes=10 * 1024 * 1024,
        org_id=principal.org_id,
    )
