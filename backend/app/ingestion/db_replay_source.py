"""DatabaseReplaySource: Replays stored raw_chunks from PostgreSQL/TimescaleDB.

Implements Stage 5 Section F.3:
- Queries stored raw_chunks for any [t_from, t_to] time range.
- Decodes channel-major float32 binary payloads into Frame objects.
- Replays at configurable speed (1.0x, 10.0x, or 0.0 for max unthrottled speed).
- Tags emitted lifecycle/stream metadata with an isolated `run_namespace`
  (e.g. `replay_<id>`) so replay writes never pollute live production history.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import time
from typing import AsyncIterator, Optional
import uuid

import numpy as np
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import RawChunk
from app.db.session import bind_tenant_context, get_app_session_maker, get_async_session_maker
from app.ingestion.base import EventType, Frame, IngestionSource, IngestionStreamItem, LifecycleEvent

logger = logging.getLogger("SHM.DbReplaySource")


class DatabaseReplaySource(IngestionSource):
    """IngestionSource that streams historical raw_chunks from TimescaleDB."""

    def __init__(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        speed: float = 0.0,  # 0.0 = max speed; 1.0 = real-time
        source_namespace: str = "live",
        replay_namespace: Optional[str] = None,
        session_maker: Optional[async_sessionmaker[AsyncSession]] = None,
        org_id: str = "default_org",
    ) -> None:
        super().__init__(name="db_replay", structure_id=structure_id, source_id=f"db_replay_{structure_id}")
        self.t_from = t_from
        self.t_to = t_to
        self.speed = float(speed)
        self.source_namespace = source_namespace
        self.replay_namespace = replay_namespace or f"replay_{uuid.uuid4().hex[:8]}"
        self.org_id = org_id
        self._session_maker = session_maker or get_app_session_maker()

    async def stop(self) -> None:
        self._is_running = False
        if self._compat_task and not self._compat_task.done():
            self._compat_task.cancel()

    async def stream(self) -> AsyncIterator[IngestionStreamItem]:
        self._is_running = True
        async with self._session_maker() as session:
            await bind_tenant_context(session, getattr(self, "org_id", "default_org"))
            stmt = (
                select(RawChunk)
                .where(RawChunk.org_id == getattr(self, "org_id", "default_org"))
                .where(RawChunk.structure_id == self.structure_id)
                .where(RawChunk.run_namespace == self.source_namespace)
                .where(RawChunk.time >= self.t_from)
                .where(RawChunk.time <= self.t_to)
                .order_by(RawChunk.time.asc(), RawChunk.seq.asc())
            )
            chunks = (await session.execute(stmt)).scalars().all()

        yield LifecycleEvent(
            event_type=EventType.SOURCE_UP,
            structure_id=self.structure_id,
            source_id=self.source_id,
            reason=f"DatabaseReplaySource started ({len(chunks)} chunks, ns={self.replay_namespace})",
            details={"run_namespace": self.replay_namespace, "chunk_count": len(chunks)},
        )

        if not chunks:
            self._is_running = False
            return

        current_rec_id: Optional[str] = None
        prev_t_ns: Optional[int] = None

        for chunk in chunks:
            if not self._is_running:
                break

            rec_id = chunk.recording_id or f"db_replay_{self.structure_id}"
            t0_ns = int(chunk.time.timestamp() * 1_000_000_000)

            if rec_id != current_rec_id:
                if current_rec_id is not None:
                    yield LifecycleEvent(
                        event_type=EventType.RECORDING_END,
                        structure_id=self.structure_id,
                        source_id=self.source_id,
                        timestamp_ns=t0_ns,
                        recording_id=current_rec_id,
                    )
                current_rec_id = rec_id
                yield LifecycleEvent(
                    event_type=EventType.RECORDING_START,
                    structure_id=self.structure_id,
                    source_id=self.source_id,
                    timestamp_ns=t0_ns,
                    recording_id=current_rec_id,
                    details={"run_namespace": self.replay_namespace},
                )

            # Throttle if replay speed > 0
            if self.speed > 0.0 and prev_t_ns is not None:
                dt_sec = max(0.0, (t0_ns - prev_t_ns) / 1_000_000_000.0)
                if dt_sec > 0.0:
                    await asyncio.sleep(min(dt_sec / self.speed, 2.0))
            prev_t_ns = t0_ns

            # Decode channel-major float32 -> [n_samples, n_sensors]
            n_ch = len(chunk.sensor_ids)
            arr_ch_major = np.frombuffer(chunk.payload, dtype=np.float32).reshape(n_ch, chunk.n_samples)
            samples = np.ascontiguousarray(arr_ch_major.T, dtype=np.float32)

            flags = dict(chunk.quality_flags) if chunk.quality_flags else {}
            flags["run_namespace"] = self.replay_namespace
            flags["historical_replay"] = True
            flags["source_mode"] = "replay"

            yield Frame(
                structure_id=self.structure_id,
                sensor_ids=list(chunk.sensor_ids),
                t0=t0_ns,
                fs=float(chunk.fs),
                samples=samples,
                seq=int(chunk.seq),
                source_id=self.source_id,
                flags=flags,
            )

        if current_rec_id is not None:
            yield LifecycleEvent(
                event_type=EventType.RECORDING_END,
                structure_id=self.structure_id,
                source_id=self.source_id,
                timestamp_ns=int(time.time_ns()),
                recording_id=current_rec_id,
            )

        self._is_running = False
