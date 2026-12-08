"""Standalone & In-Process Transactional Outbox Delivery Worker.

Implements:
- Crash recovery for interrupted SENDING leases (at-least-once guarantee)
- Bounded asyncio concurrency via Semaphore
- Exponential backoff with jitter + max_attempts -> DEAD
- Per-channel circuit breakers (CLOSED -> OPEN -> HALF_OPEN)
- Defense-in-depth source_mode isolation (demo/replay/shadow/eval never touch prod channels)
- Standalone entrypoint: `python -m app.notifications.worker`
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import random
import signal
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.alerts.policy import ALERT_POLICY_DEFAULTS, can_emit_external_notifications
from app.alerts.service import AlertService
from app.core.config import settings
from app.db.models import ChannelConfig, NotificationAttempt, NotificationJob
from app.db.session import get_async_session_maker

from .channels.base import DeliveryResult, NotificationChannel
from .channels.email_smtp import SMTPEmailChannel
from .channels.webhook import SignedWebhookChannel
from .digest import run_daily_digests
from .secrets import decrypt_secret_ref, redact_secrets

logger = logging.getLogger("SHM.NotificationWorker")


class NotificationWorker:
    """Poll-and-deliver worker over NotificationJob outbox with circuit breakers and retries."""

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        *,
        email_channel: Optional[NotificationChannel] = None,
        webhook_channel: Optional[NotificationChannel] = None,
        mock_sender: Optional[Callable[[NotificationJob, Optional[ChannelConfig]], DeliveryResult]] = None,
        max_concurrency: int = 8,
        stale_lease_seconds: float = 30.0,
        clock: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
    ) -> None:
        self.session_maker = session_maker
        self.email_channel = email_channel or SMTPEmailChannel()
        self.webhook_channel = webhook_channel or SignedWebhookChannel()
        self.mock_sender = mock_sender
        self.max_concurrency = max(1, int(max_concurrency))
        self.stale_lease_seconds = stale_lease_seconds
        self.clock = clock
        self._sem = asyncio.Semaphore(self.max_concurrency)
        self._stop_event = asyncio.Event()
        self.alert_service = AlertService(clock=clock)

    async def reclaim_stale_sending(self, session: AsyncSession, now: datetime.datetime) -> int:
        """Reset crashed SENDING jobs under max_attempts to QUEUED, or DEAD if redelivery cap reached."""
        cutoff = now - datetime.timedelta(seconds=self.stale_lease_seconds)
        exhausted = (
            await session.execute(
                select(NotificationJob)
                .where(
                    NotificationJob.status == "SENDING",
                    NotificationJob.claimed_at <= cutoff,
                    NotificationJob.attempt_count >= NotificationJob.max_attempts,
                )
                .with_for_update()
            )
        ).scalars().all()
        for ej in exhausted:
            ej.status = "DEAD"
            ej.claimed_at = None
            cap_msg = f"Redelivery cap reached ({ej.attempt_count}/{ej.max_attempts}) during crash recovery"
            session.add(
                NotificationAttempt(
                    org_id=ej.org_id,
                    job_id=ej.id,
                    attempt_no=ej.attempt_count,
                    attempted_at=now,
                    channel_type=ej.channel_type,
                    status="DEAD",
                    error_message=cap_msg,
                )
            )
        res = await session.execute(
            update(NotificationJob)
            .where(
                NotificationJob.status == "SENDING",
                NotificationJob.claimed_at <= cutoff,
                NotificationJob.attempt_count < NotificationJob.max_attempts,
            )
            .values(status="QUEUED", claimed_at=None)
        )
        return int(res.rowcount or 0)

    async def process_once(self, *, run_timers: bool = True, batch_limit: int = 50) -> Dict[str, int]:
        """Claim and deliver up to batch_limit due outbox jobs, plus run timers/digests/sweeper."""
        now = self.clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=datetime.timezone.utc)
        now = now.astimezone(datetime.timezone.utc)

        metrics = {"reclaimed": 0, "claimed": 0, "sent": 0, "failed": 0, "dead": 0, "suppressed": 0}

        if run_timers:
            async with self.session_maker() as t_session:
                await self.alert_service.run_periodic_checks(t_session, now=now)
                await run_daily_digests(t_session, now_utc=now)
                await t_session.commit()

        async with self.session_maker() as c_session:
            metrics["reclaimed"] = await self.reclaim_stale_sending(c_session, now)

            # Claim due jobs inside transaction before releasing lock for network I/O
            claim_stmt = (
                select(NotificationJob)
                .where(
                    NotificationJob.status.in_(("QUEUED", "FAILED")),
                    NotificationJob.next_attempt_at <= now,
                    NotificationJob.attempt_count < NotificationJob.max_attempts,
                )
                .order_by(NotificationJob.next_attempt_at.asc(), NotificationJob.id.asc())
                .limit(batch_limit)
                .with_for_update(skip_locked=True)
            )
            due_jobs = (await c_session.execute(claim_stmt)).scalars().all()
            claimed_ids: List[int] = []
            for job in due_jobs:
                job.status = "SENDING"
                job.claimed_at = now
                job.attempt_count += 1
                claimed_ids.append(job.id)
            await c_session.commit()

        metrics["claimed"] = len(claimed_ids)
        if not claimed_ids:
            return metrics

        async def _deliver_one(jid: int) -> str:
            async with self._sem:
                return await self._execute_job_delivery(jid, now)

        outcomes = await asyncio.gather(*(_deliver_one(jid) for jid in claimed_ids), return_exceptions=False)
        for out_status in outcomes:
            if out_status == "SENT":
                metrics["sent"] += 1
            elif out_status == "DEAD":
                metrics["dead"] += 1
            elif out_status == "SUPPRESSED":
                metrics["suppressed"] += 1
            else:
                metrics["failed"] += 1
        return metrics

    async def _execute_job_delivery(self, job_id: int, now: datetime.datetime) -> str:
        """Deliver one claimed job and record NotificationAttempt + circuit breaker updates."""
        async with self.session_maker() as session:
            job = (await session.execute(select(NotificationJob).where(NotificationJob.id == job_id).with_for_update())).scalar_one_or_none()
            if job is None:
                return "FAILED"

            ch_cfg: Optional[ChannelConfig] = None
            if job.channel_config_id is not None:
                ch_cfg = (
                    await session.execute(
                        select(ChannelConfig).where(ChannelConfig.id == job.channel_config_id).with_for_update()
                    )
                ).scalar_one_or_none()

            # Defense-in-depth source_mode isolation inside worker
            is_test_sink = bool(ch_cfg and ch_cfg.is_test_sink) or job.channel_type in ("IN_APP", "MAILPIT", "MOCK")
            if not can_emit_external_notifications(job.source_mode) and not is_test_sink:
                job.status = "SUPPRESSED"
                job.claimed_at = None
                session.add(
                    NotificationAttempt(
                        org_id=job.org_id,
                        job_id=job.id,
                        attempt_no=job.attempt_count,
                        attempted_at=now,
                        channel_type=job.channel_type,
                        status="SUPPRESSED",
                        response_summary=f"Blocked external dispatch for source_mode={job.source_mode}",
                    )
                )
                await session.commit()
                return "SUPPRESSED"

            # Per-channel circuit breaker check
            if ch_cfg is not None and ch_cfg.circuit_state == "OPEN":
                opened_until = ch_cfg.opened_until
                if opened_until and now < opened_until:
                    delay_sec = max(5.0, (opened_until - now).total_seconds())
                    job.status = "FAILED" if job.attempt_count < job.max_attempts else "DEAD"
                    job.claimed_at = None
                    job.next_attempt_at = now + datetime.timedelta(seconds=delay_sec)
                    session.add(
                        NotificationAttempt(
                            org_id=job.org_id,
                            job_id=job.id,
                            attempt_no=job.attempt_count,
                            attempted_at=now,
                            channel_type=job.channel_type,
                            status=job.status,
                            error_message="Circuit breaker OPEN; deferred retry",
                        )
                    )
                    await session.commit()
                    return job.status
                ch_cfg.circuit_state = "HALF_OPEN"

            # Resolve channel secret (never logged)
            secret_val: Optional[str] = None
            secret_err: Optional[str] = None
            if ch_cfg and ch_cfg.secret_ref:
                try:
                    secret_val = decrypt_secret_ref(ch_cfg.secret_ref)
                except Exception as exc:
                    secret_err = redact_secrets(str(exc))

            # Commit NOT YET COMPLETE; do transport send outside or inside carefully without holding row lock across sleep
            ch_type = job.channel_type
            rec_addr = job.recipient_address
            ep_host = ch_cfg.endpoint_or_host if ch_cfg else None
            job_payload = dict(job.payload or {})
            attempt_no = job.attempt_count
            await session.commit()

        # Perform actual transport I/O
        if secret_err:
            res = DeliveryResult(ok=False, error_message=secret_err, retryable=False)
        elif ch_type == "IN_APP":
            res = DeliveryResult(ok=True, status_code=200, response_summary="Recorded in inbox")
        elif ch_type == "MOCK":
            if self.mock_sender is not None:
                res = self.mock_sender(job, ch_cfg)
            else:
                res = DeliveryResult(ok=True, status_code=200, response_summary="Mock delivered")
        elif ch_type in ("EMAIL", "MAILPIT"):
            smtp_ep = ep_host or ("127.0.0.1" if ch_type == "MAILPIT" else None)
            res = await self.email_channel.send(
                job_id=job_id,
                recipient_address=rec_addr,
                payload=job_payload,
                endpoint_or_host=smtp_ep,
                secret_value=secret_val,
                is_test_sink=(ch_type == "MAILPIT" or is_test_sink),
                attempt_no=attempt_no,
            )
        elif ch_type in ("SLACK", "WEBHOOK"):
            signing_sec = (
                os.environ.get("WEBHOOK_SIGNING_SECRET", "shm-stage7-signing-key")
                if ch_type == "WEBHOOK"
                else None
            )
            res = await self.webhook_channel.send(  # type: ignore[call-arg]
                job_id=job_id,
                recipient_address=rec_addr,
                payload=job_payload,
                endpoint_or_host=ep_host,
                secret_value=secret_val,
                is_test_sink=is_test_sink,
                channel_mode=ch_type,
                signing_secret=signing_sec,
                attempt_no=attempt_no,
            )
        else:
            res = DeliveryResult(ok=False, error_message=f"Unsupported channel_type '{ch_type}'", retryable=False)

        # Persist result, retry schedule & circuit breaker transition
        async with self.session_maker() as u_session:
            job = (await u_session.execute(select(NotificationJob).where(NotificationJob.id == job_id).with_for_update())).scalar_one()
            ch_row: Optional[ChannelConfig] = None
            if job.channel_config_id is not None:
                ch_row = (
                    await u_session.execute(
                        select(ChannelConfig).where(ChannelConfig.id == job.channel_config_id).with_for_update()
                    )
                ).scalar_one_or_none()

            if res.ok:
                job.status = "SENT"
                job.sent_at = now
                job.claimed_at = None
                attempt_status = "SENT"
                if ch_row is not None:
                    ch_row.circuit_state = "CLOSED"
                    ch_row.consecutive_failures = 0
                    ch_row.opened_until = None
            else:
                if (not res.retryable) or attempt_no >= job.max_attempts:
                    job.status = "DEAD"
                    attempt_status = "DEAD"
                else:
                    job.status = "FAILED"
                    attempt_status = "FAILED"
                    base = float(ALERT_POLICY_DEFAULTS["retry_base_delay_seconds"])
                    cap = float(ALERT_POLICY_DEFAULTS["retry_max_delay_seconds"])
                    jitter = random.uniform(0.8, 1.2)
                    backoff = min(cap, base * (2 ** max(0, attempt_no - 1))) * jitter
                    job.next_attempt_at = now + datetime.timedelta(seconds=backoff)
                job.claimed_at = None

                if ch_row is not None:
                    ch_row.consecutive_failures += 1
                    if ch_row.consecutive_failures >= int(ALERT_POLICY_DEFAULTS["circuit_breaker_failure_threshold"]):
                        ch_row.circuit_state = "OPEN"
                        ch_row.opened_until = now + datetime.timedelta(
                            seconds=float(ALERT_POLICY_DEFAULTS["circuit_breaker_cooldown_seconds"])
                        )

            u_session.add(
                NotificationAttempt(
                    org_id=job.org_id,
                    job_id=job.id,
                    attempt_no=attempt_no,
                    attempted_at=now,
                    channel_type=ch_type,
                    status=attempt_status,
                    status_code=res.status_code,
                    response_summary=res.response_summary,
                    latency_ms=res.latency_ms,
                    error_message=res.error_message,
                )
            )
            await u_session.commit()
            return job.status

    async def run_forever(self, poll_interval_sec: float = 1.0) -> None:
        """Continuous worker polling loop."""
        logger.info("NotificationWorker started (concurrency=%d, poll=%.2fs)", self.max_concurrency, poll_interval_sec)
        while not self._stop_event.is_set():
            try:
                await self.process_once(run_timers=True)
            except Exception as exc:
                logger.error("NotificationWorker iteration failed: %s", exc, exc_info=True)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=poll_interval_sec)
            except asyncio.TimeoutError:
                continue

    def request_stop(self) -> None:
        self._stop_event.set()


async def get_notification_health_summary(session: AsyncSession) -> Dict[str, Any]:
    """Expose outbox queue depths, DEAD jobs, and open circuit breakers for /health and UI banners."""
    counts_res = await session.execute(
        select(NotificationJob.status, func.count(NotificationJob.id)).group_by(NotificationJob.status)
    )
    by_status = {str(st): int(cnt) for st, cnt in counts_res.all()}

    open_circuits_res = await session.execute(
        select(ChannelConfig.id, ChannelConfig.name, ChannelConfig.channel_type, ChannelConfig.opened_until).where(
            ChannelConfig.circuit_state != "CLOSED"
        )
    )
    open_circuits = [
        {"channel_id": r.id, "name": r.name, "type": r.channel_type, "opened_until": r.opened_until.isoformat() if r.opened_until else None}
        for r in open_circuits_res.all()
    ]
    dead_count = by_status.get("DEAD", 0)
    failed_count = by_status.get("FAILED", 0)
    return {
        "healthy": dead_count == 0 and len(open_circuits) == 0,
        "queued": by_status.get("QUEUED", 0),
        "sending": by_status.get("SENDING", 0),
        "sent": by_status.get("SENT", 0),
        "failed": failed_count,
        "dead": dead_count,
        "suppressed": by_status.get("SUPPRESSED", 0),
        "open_circuit_breakers": open_circuits,
    }


async def _cli_main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    db_url = os.environ.get("DATABASE_URL") or settings.DATABASE_URL
    engine = create_async_engine(db_url, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    stale_sec = float(os.environ.get("OUTBOX_STALE_LEASE_SECONDS", "30.0"))
    worker = NotificationWorker(sm, max_concurrency=settings.OUTBOX_MAX_CONCURRENCY, stale_lease_seconds=stale_sec)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.request_stop)
        except NotImplementedError:
            pass

    try:
        await worker.run_forever(poll_interval_sec=settings.OUTBOX_POLL_INTERVAL_SEC)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(_cli_main())
