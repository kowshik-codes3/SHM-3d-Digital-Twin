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
        self._critical_queue: Optional[asyncio.Queue[AlertCandidateEvent]] = None
        self._drain_task: Optional[asyncio.Task[None]] = None
        self._lock: Optional[asyncio.Lock] = None
        self.dropped_non_critical: int = 0
        self.dropped_critical: int = 0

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

    @staticmethod
    def _is_priority_critical(ev: AlertCandidateEvent) -> bool:
        st = str(ev.detector_state).upper().strip()
        sev_ov = str(ev.severity_override or "").upper().strip()
        return st == "CRITICAL" or sev_ov == "CRITICAL"

    def submit_background(self, ev: AlertCandidateEvent) -> None:
        """Non-blocking queued submission prioritizing CRITICAL structural events ahead of normal/storm volume."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        if self._critical_queue is None:
            self._critical_queue = asyncio.Queue(maxsize=max(self._max_queue_size * 4, 5000))
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = loop.create_task(self._drain_loop())
        if self._is_priority_critical(ev):
            try:
                self._critical_queue.put_nowait(ev)
            except asyncio.QueueFull:
                self.dropped_critical += 1
                logger.error("AlertBridge critical queue full (max=%d); dropping critical event for %s", self._critical_queue.maxsize, ev.structure_id)
            return
        try:
            self._queue.put_nowait(ev)
        except asyncio.QueueFull:
            self.dropped_non_critical += 1
            logger.warning("AlertBridge queue full (max=%d); dropping overflow event for %s", self._max_queue_size, ev.structure_id)

    async def _drain_loop(self) -> None:
        assert self._queue is not None and self._critical_queue is not None
        while not self._critical_queue.empty() or not self._queue.empty():
            if not self._critical_queue.empty():
                ev = await self._critical_queue.get()
                q_used = self._critical_queue
            else:
                ev = await self._queue.get()
                q_used = self._queue
            try:
                await self.handle_candidate(ev)
            except Exception as exc:
                logger.warning("AlertBridge failed for %s (%s): %s", ev.structure_id, ev.detector_state, exc)
            finally:
                q_used.task_done()
