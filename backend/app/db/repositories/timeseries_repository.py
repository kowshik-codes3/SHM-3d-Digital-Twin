"""Async Repository for Stage 5 Time-Series Hypertables and Metadata Tables."""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy import desc, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    DetectorOutputRecord,
    DriftAdvisory,
    Event,
    QualityBlock,
    RawChunk,
    Recording,
    Sensor,
    SpectralEstimate,
    Structure,
    StructureStateRecord,
)
from app.db.session import get_async_session_maker

logger = logging.getLogger("SHM.TimeseriesRepo")


class TimeseriesRepository:
    """Async repository encapsulating bulk idempotent writes for Stage 5 tables."""

    def __init__(self, session_maker: Optional[async_sessionmaker[AsyncSession]] = None) -> None:
        self._session_maker = session_maker or get_async_session_maker()

    async def ensure_structure(
        self,
        structure_id: str,
        name: str,
        structure_type: str = "bridge",
        org_id: str = "default_org",
        sensors: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Idempotently register a structure and its sensors in PostgreSQL."""
        async with self._session_maker() as session:
            stmt = (
                pg_insert(Structure)
                .values(
                    structure_id=structure_id,
                    org_id=org_id,
                    name=name,
                    structure_type=structure_type,
                )
                .on_conflict_do_nothing(index_elements=["structure_id"])
            )
            await session.execute(stmt)

            if sensors:
                sensor_rows = [
                    {
                        "structure_id": structure_id,
                        "sensor_id": s["sensor_id"],
                        "org_id": org_id,
                        "name": s.get("name", s["sensor_id"]),
                        "sensor_type": s.get("sensor_type", "accel"),
                        "axis": s.get("axis"),
                        "unit": s.get("unit", "g"),
                        "sampling_rate_hz": float(s.get("sampling_rate_hz", 50.0)),
                        "position_xyz": s.get("position_xyz"),
                        "mesh_name": s.get("mesh_name"),
                        "is_active": bool(s.get("is_active", True)),
                    }
                    for s in sensors
                ]
                s_stmt = (
                    pg_insert(Sensor)
                    .values(sensor_rows)
                    .on_conflict_do_nothing(index_elements=["structure_id", "sensor_id"])
                )
                await session.execute(s_stmt)

            await session.commit()

    async def insert_raw_chunks(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        async with self._session_maker() as session:
            stmt = (
                pg_insert(RawChunk)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["structure_id", "source_id", "time", "seq"])
            )
            res = await session.execute(stmt)
            await session.commit()
            return res.rowcount or len(rows)

    async def insert_quality_blocks(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        async with self._session_maker() as session:
            stmt = (
                pg_insert(QualityBlock)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["structure_id", "sensor_id", "run_namespace", "time"])
            )
            res = await session.execute(stmt)
            await session.commit()
            return res.rowcount or len(rows)

    async def insert_spectral_estimates(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        async with self._session_maker() as session:
            stmt = (
                pg_insert(SpectralEstimate)
                .values(rows)
                .on_conflict_do_nothing(
                    index_elements=["structure_id", "detector_id", "detector_version", "mode_name", "run_namespace", "time"]
                )
            )
            res = await session.execute(stmt)
            await session.commit()
            return res.rowcount or len(rows)

    async def insert_detector_outputs(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        async with self._session_maker() as session:
            stmt = (
                pg_insert(DetectorOutputRecord)
                .values(rows)
                .on_conflict_do_nothing(
                    index_elements=["structure_id", "detector_id", "detector_version", "run_namespace", "time"]
                )
            )
            res = await session.execute(stmt)
            await session.commit()
            return res.rowcount or len(rows)

    async def insert_structure_states(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        async with self._session_maker() as session:
            stmt = (
                pg_insert(StructureStateRecord)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["structure_id", "run_namespace", "time"])
            )
            res = await session.execute(stmt)
            await session.commit()
            return res.rowcount or len(rows)

    async def insert_drift_advisories(self, rows: List[Dict[str, Any]]) -> int:
        if not rows:
            return 0
        async with self._session_maker() as session:
            stmt = (
                pg_insert(DriftAdvisory)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["structure_id", "detector_id", "run_namespace", "time"])
            )
            res = await session.execute(stmt)
            await session.commit()
            return res.rowcount or len(rows)

    async def insert_events(self, rows: List[Dict[str, Any]]) -> List[int]:
        if not rows:
            return []
        async with self._session_maker() as session:
            stmt = pg_insert(Event).values(rows).returning(Event.event_id)
            res = await session.execute(stmt)
            ids = [r[0] for r in res.fetchall()]
            await session.commit()
            return ids

    async def insert_recording(self, rec: Dict[str, Any]) -> None:
        async with self._session_maker() as session:
            stmt = (
                pg_insert(Recording)
                .values(rec)
                .on_conflict_do_update(
                    index_elements=["recording_id"],
                    set_={
                        "end_time": rec["end_time"],
                        "duration_sec": rec["duration_sec"],
                        "temperature_summary": rec.get("temperature_summary", {}),
                        "quality_summary": rec.get("quality_summary", {}),
                    },
                )
            )
            await session.execute(stmt)
            await session.commit()

    async def get_latest_raw_chunk_time(
        self, structure_id: str, run_namespace: str = "live"
    ) -> Optional[datetime.datetime]:
        async with self._session_maker() as session:
            stmt = (
                select(RawChunk.time)
                .where(RawChunk.structure_id == structure_id)
                .where(RawChunk.run_namespace == run_namespace)
                .order_by(desc(RawChunk.time))
                .limit(1)
            )
            res = await session.execute(stmt)
            return res.scalar_one_or_none()
