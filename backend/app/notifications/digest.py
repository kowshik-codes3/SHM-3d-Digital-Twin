"""Per-Org IANA Timezone DST-Safe Daily Digest Scheduler & Builder."""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import desc, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.alerts.policy import can_emit_external_notifications
from app.core.config import settings
from app.db.models import (
    Alert,
    ChannelConfig,
    Contact,
    DigestRun,
    NotificationJob,
    NotificationRule,
    Org,
)


def compute_local_digest_utc(
    local_date: datetime.date,
    tz_name: str,
    hour: int,
    minute: int,
) -> datetime.datetime:
    """Compute exact UTC trigger timestamp for a local calendar date/time, handling DST transitions safely."""
    tz = ZoneInfo(tz_name or "UTC")
    naive = datetime.datetime(local_date.year, local_date.month, local_date.day, hour, minute, 0)
    candidate_fold0 = naive.replace(tzinfo=tz, fold=0)
    # Check if wall-clock time fell into a DST spring-forward gap (roundtrip changes hour/minute)
    roundtrip = candidate_fold0.astimezone(datetime.timezone.utc).astimezone(tz)
    if (roundtrip.hour, roundtrip.minute) != (hour, minute):
        # Advance forward cleanly to the first post-gap valid minute
        return roundtrip.astimezone(datetime.timezone.utc)
    return candidate_fold0.astimezone(datetime.timezone.utc)


async def run_daily_digests(
    session: AsyncSession,
    *,
    now_utc: Optional[datetime.datetime] = None,
    source_mode_filter: Optional[str] = None,
) -> List[DigestRun]:
    """Execute due daily digests once per local calendar date per org."""
    ts = now_utc or datetime.datetime.now(datetime.timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    ts = ts.astimezone(datetime.timezone.utc)

    orgs = (await session.execute(select(Org))).scalars().all()
    executed: List[DigestRun] = []
    public_base = settings.get_public_base_url()

    for org in orgs:
        tz_name = org.timezone or "UTC"
        tz = ZoneInfo(tz_name)
        local_now = ts.astimezone(tz)
        local_date = local_now.date()
        local_date_str = local_date.isoformat()

        sched_utc = compute_local_digest_utc(local_date, tz_name, int(org.digest_hour_local), int(org.digest_minute_local))
        if ts < sched_utc:
            continue

        # Already executed for this org + local_date?
        exists = (
            await session.execute(
                select(DigestRun.id).where(
                    DigestRun.org_id == org.id,
                    DigestRun.scheduled_for_local_date == local_date_str,
                )
            )
        ).scalar_one_or_none()
        if exists is not None:
            continue

        # Collect open ADVISORY alerts & unacknowledged active STRUCTURAL/MAINTENANCE open reminders
        advisories = (
            await session.execute(
                select(Alert)
                .where(
                    Alert.org_id == org.id,
                    Alert.alert_class == "ADVISORY",
                    Alert.lifecycle_status.in_(("OPEN", "REOPENED")),
                )
                .order_by(desc(Alert.timestamp))
            )
        ).scalars().all()

        open_alerts = (
            await session.execute(
                select(Alert)
                .where(
                    Alert.org_id == org.id,
                    Alert.alert_class != "ADVISORY",
                    Alert.lifecycle_status.in_(("OPEN", "REOPENED")),
                )
                .order_by(desc(Alert.timestamp))
            )
        ).scalars().all()

        summary_lines = [
            f"Daily SHM Digest ({local_date_str} {tz_name})",
            f"Advisory trend notices ({len(advisories)}): " + (
                "; ".join(f"#{a.id} {a.structure_name} [{a.alert_subtype}]" for a in advisories[:10]) or "None"
            ),
            f"Open unacknowledged alerts ({len(open_alerts)}): " + (
                "; ".join(f"#{a.id} {a.structure_name} [{a.alert_class}/{a.severity}]" for a in open_alerts[:10]) or "None"
            ),
            f"Alerts console: {public_base}/alerts",
            f"History view: {public_base}/history",
        ]
        plain_text = "\n".join(summary_lines)
        html_body = "<html><body>" + "".join(f"<p>{line}</p>" for line in summary_lines) + "</body></html>"

        run_row = DigestRun(
            org_id=org.id,
            timezone_name=tz_name,
            scheduled_for_local_date=local_date_str,
            scheduled_for_utc=sched_utc,
            executed_at=ts,
            advisory_count=len(advisories),
            open_reminder_count=len(open_alerts),
            status="SUCCEEDED",
            summary={"advisory_ids": [a.id for a in advisories], "open_ids": [a.id for a in open_alerts]},
            created_at=ts,
        )
        session.add(run_row)
        await session.flush()

        # Enqueue outbox jobs for ADVISORY rules in this org
        if advisories or open_alerts:
            rules = (
                await session.execute(
                    select(NotificationRule).where(
                        NotificationRule.org_id == org.id,
                        NotificationRule.alert_class == "ADVISORY",
                        NotificationRule.enabled.is_(True),
                    )
                )
            ).scalars().all()
            c_ids: set[int] = set()
            ch_ids: set[int] = set()
            for r in rules:
                c_ids.update(r.recipient_contact_ids or [])
                ch_ids.update(r.channel_config_ids or [])

            if c_ids and ch_ids:
                contacts = (await session.execute(select(Contact).where(Contact.id.in_(c_ids), Contact.is_active.is_(True)))).scalars().all()
                channels = (await session.execute(select(ChannelConfig).where(ChannelConfig.id.in_(ch_ids), ChannelConfig.enabled.is_(True)))).scalars().all()
                src_mode = source_mode_filter or (advisories[0].source_mode if advisories else open_alerts[0].source_mode)
                allow_ext = can_emit_external_notifications(src_mode)
                for contact in contacts:
                    if "ADVISORY" in (contact.opted_out_classes or []):
                        continue
                    for ch in channels:
                        if not allow_ext and not (ch.is_test_sink or ch.channel_type in ("IN_APP", "MAILPIT", "MOCK")):
                            continue
                        idem = f"digest:{run_row.id}:{contact.id}:{ch.id}"
                        ins = (
                            pg_insert(NotificationJob)
                            .values(
                                org_id=org.id,
                                digest_run_id=run_row.id,
                                contact_id=contact.id,
                                channel_config_id=ch.id,
                                channel_type=ch.channel_type,
                                recipient_address=contact.email or contact.slack_handle or contact.name,
                                idempotency_key=idem,
                                reason_tag="daily_digest",
                                source_mode=src_mode,
                                run_namespace="digest",
                                payload={
                                    "event_type": "DAILY_DIGEST",
                                    "digest_run_id": run_row.id,
                                    "rendered": {
                                        "subject": f"[SHM Daily Digest] {local_date_str} ({len(advisories)} advisory, {len(open_alerts)} open)",
                                        "plain_text": plain_text,
                                        "html_body": html_body,
                                    },
                                },
                                status="QUEUED",
                                attempt_count=0,
                                max_attempts=5,
                                next_attempt_at=ts,
                                created_at=ts,
                            )
                            .on_conflict_do_nothing(index_elements=["idempotency_key"])
                        )
                        await session.execute(ins)
        executed.append(run_row)

    await session.flush()
    return executed
