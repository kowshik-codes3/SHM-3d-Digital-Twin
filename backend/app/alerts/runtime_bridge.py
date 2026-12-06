"""Unified Runtime-to-AlertService Bridge for StructureRuntime and PluggableStructureRuntime.

Guarantees:
1. Both legacy simulator runtimes and Stage 4-6 pluggable runtimes emit the identical
   AlertCandidateEvent into AlertService.
2. Serializes concurrent frame events cleanly through a single bounded asyncio queue so
   high-rate streams (e.g. 50 Hz) never race or deadlock on unique active incident keys.
3. Runs strictly as an isolated persistence/notification observer; never mutates
   detector thresholds, model versions, or telemetry states.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
from typing import Callable, Optional

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import get_async_session_maker

from .policy import AlertCandidateEvent
from .service import AlertService

logger = logging.getLogger("SHM.AlertBridge")


class RuntimeAlertBridge:
    """Async bridge dispatching unified AlertCandidateEvent objects cleanly to PostgreSQL AlertService."""

    def __init__(
        self,
        session_maker: Optional[async_sessionmaker[AsyncSession]] = None,
        clock: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
        max_queue_size: int = 1000,
    ) -> None:
        self._session_maker = session_maker
        self.service = AlertService(clock=clock)
        self._max_queue_size = max_queue_size
        self._queue: Optional[asyncio.Queue[AlertCandidateEvent]] = None
        self._drain_task: Optional[asyncio.Task[None]] = None
        self._lock: Optional[asyncio.Lock] = None

    def _get_sm(self) -> async_sessionmaker[AsyncSession]:
        if self._session_maker is None:
            self._session_maker = get_async_session_maker()
        return self._session_maker

    async def handle_candidate(self, ev: AlertCandidateEvent) -> Optional[int]:
        """Persist event through AlertService inside a serialized transaction."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            sm = self._get_sm()
            async with sm() as session:
                alert = await self.service.ingest_event(session, ev)
                await session.commit()
                return alert.id if alert is not None else None

    def submit_background(self, ev: AlertCandidateEvent) -> None:
        """Non-blocking queued submission from synchronous detector/streaming frame callbacks."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = loop.create_task(self._drain_loop())
        try:
            self._queue.put_nowait(ev)
        except asyncio.QueueFull:
            logger.warning("AlertBridge queue full (max=%d); dropping overflow event for %s", self._max_queue_size, ev.structure_id)

    async def _drain_loop(self) -> None:
        assert self._queue is not None
        while not self._queue.empty():
            ev = await self._queue.get()
            try:
                await self.handle_candidate(ev)
            except Exception as exc:
                logger.warning("AlertBridge failed for %s (%s): %s", ev.structure_id, ev.detector_state, exc)
            finally:
                self._queue.task_done()
