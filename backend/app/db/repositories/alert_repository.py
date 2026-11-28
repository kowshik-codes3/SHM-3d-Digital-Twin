"""PostgreSQL / TimescaleDB Repository for Structural Anomaly Alerts."""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import desc, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Alert
from app.db.session import get_async_session_maker

logger = logging.getLogger("SHM.AlertRepository")


@dataclass
class AlertRecord:
    """Lightweight alert row for list responses."""
    id: int
    structure_id: str
    structure_name: str
    timestamp: float
    system_status: str
    localized_defect_node: Optional[str]
    acknowledged: bool
    created_at: str


@dataclass
class AlertDetail(AlertRecord):
    """Full alert with per-node sensor snapshot included."""
    nodes: Dict[str, Any]


@dataclass
class AlertStats:
    """Summary counts per structure."""
    structure_id: str
    total: int
    critical: int
    warning: int
    acknowledged: int
    unacknowledged: int


def _to_dt(ts: float | datetime.datetime) -> datetime.datetime:
    """Convert float epoch seconds or naive datetime to timezone-aware UTC datetime."""
    if isinstance(ts, (int, float)):
        return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    if isinstance(ts, datetime.datetime):
        if ts.tzinfo is None:
            return ts.replace(tzinfo=datetime.timezone.utc)
        return ts.astimezone(datetime.timezone.utc)
    raise ValueError(f"Cannot convert timestamp of type {type(ts)}: {ts!r}")


def _format_created_at(dt: datetime.datetime | str) -> str:
    """Format datetime as ISO 8601 UTC string."""
    if isinstance(dt, datetime.datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        else:
            dt = dt.astimezone(datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(dt)


class AlertRepository:
    """Async repository gateway for the PostgreSQL `alerts` table."""

    def __init__(
        self,
        session_maker: Optional[async_sessionmaker[AsyncSession]] = None,
    ) -> None:
        self._session_maker = session_maker or get_async_session_maker()

    async def insert_alert(
        self,
        structure_id: str,
        structure_name: str,
        timestamp: float | datetime.datetime,
        system_status: str,
        localized_defect_node: Optional[str],
        nodes: Dict[str, Any],
        org_id: str = "default_org",
        event_id: Optional[int] = None,
    ) -> int:
        """Persist a new alert event and return the inserted bigint ID."""
        dt_ts = _to_dt(timestamp)
        clean_status = system_status.upper().strip()

        stmt = (
            insert(Alert)
            .values(
                org_id=org_id,
                structure_id=structure_id,
                structure_name=structure_name,
                timestamp=dt_ts,
                system_status=clean_status,
                localized_defect_node=localized_defect_node,
                nodes_json=nodes,
                acknowledged=False,
                event_id=event_id,
            )
            .returning(Alert.id)
        )

        async with self._session_maker() as session:
            result = await session.execute(stmt)
            await session.commit()
            alert_id = int(result.scalar_one())

        logger.info(
            f"Alert #{alert_id} persisted in PostgreSQL: [{clean_status}] "
            f"{structure_id} -> {localized_defect_node}"
        )
        return alert_id

    async def acknowledge_alert(self, alert_id: int) -> bool:
        """Mark an alert as acknowledged. Returns True if a row was updated."""
        stmt = (
            update(Alert)
            .where(Alert.id == alert_id)
            .values(
                acknowledged=True,
                updated_at=func.now(),
            )
        )
        async with self._session_maker() as session:
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount > 0

    async def get_alerts(
        self,
        structure_id: Optional[str] = None,
        status: Optional[str] = None,
        acknowledged: Optional[bool] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[AlertRecord], int]:
        """Fetch paginated alert list with optional filters and total count."""
        conditions = []
        if structure_id:
            conditions.append(Alert.structure_id == structure_id)
        if status:
            conditions.append(func.lower(Alert.system_status) == status.lower().strip())
        if acknowledged is not None:
            conditions.append(Alert.acknowledged == bool(acknowledged))

        count_stmt = select(func.count(Alert.id))
        if conditions:
            count_stmt = count_stmt.where(*conditions)

        select_stmt = select(Alert)
        if conditions:
            select_stmt = select_stmt.where(*conditions)
        select_stmt = (
            select_stmt.order_by(desc(Alert.timestamp), desc(Alert.id))
            .limit(limit)
            .offset(offset)
        )

        async with self._session_maker() as session:
            count_res = await session.execute(count_stmt)
            total = int(count_res.scalar() or 0)

            rows_res = await session.execute(select_stmt)
            rows = rows_res.scalars().all()

        records = [
            AlertRecord(
                id=r.id,
                structure_id=r.structure_id,
                structure_name=r.structure_name,
                timestamp=r.timestamp.timestamp(),
                system_status=r.system_status,
                localized_defect_node=r.localized_defect_node,
                acknowledged=r.acknowledged,
                created_at=_format_created_at(r.created_at),
            )
            for r in rows
        ]
        return records, total

    async def get_alert(self, alert_id: int) -> Optional[AlertDetail]:
        """Fetch full alert detail including per-node snapshot."""
        stmt = select(Alert).where(Alert.id == alert_id)
        async with self._session_maker() as session:
            res = await session.execute(stmt)
            row = res.scalar_one_or_none()

        if row is None:
            return None

        return AlertDetail(
            id=row.id,
            structure_id=row.structure_id,
            structure_name=row.structure_name,
            timestamp=row.timestamp.timestamp(),
            system_status=row.system_status,
            localized_defect_node=row.localized_defect_node,
            acknowledged=row.acknowledged,
            created_at=_format_created_at(row.created_at),
            nodes=row.nodes_json,
        )

    async def get_stats(self, structure_id: Optional[str] = None) -> List[AlertStats]:
        """Return alert count breakdown (total, critical, warning, acknowledged) per structure."""
        stmt = select(
            Alert.structure_id,
            func.count(Alert.id).label("total"),
            func.count(Alert.id).filter(Alert.system_status == "CRITICAL").label("critical"),
            func.count(Alert.id).filter(Alert.system_status == "WARNING").label("warning"),
            func.count(Alert.id).filter(Alert.acknowledged.is_(True)).label("acknowledged"),
            func.count(Alert.id).filter(Alert.acknowledged.is_(False)).label("unacknowledged"),
        ).group_by(Alert.structure_id)

        if structure_id:
            stmt = stmt.where(Alert.structure_id == structure_id)

        async with self._session_maker() as session:
            res = await session.execute(stmt)
            rows = res.all()

        return [
            AlertStats(
                structure_id=r.structure_id,
                total=int(r.total or 0),
                critical=int(r.critical or 0),
                warning=int(r.warning or 0),
                acknowledged=int(r.acknowledged or 0),
                unacknowledged=int(r.unacknowledged or 0),
            )
            for r in rows
        ]
