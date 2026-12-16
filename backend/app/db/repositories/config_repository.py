"""Repository for versioned snapshots of structure configurations."""

from __future__ import annotations

import hashlib
import logging
from typing import Optional

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import StructureConfigSnapshot
from app.db.session import bind_tenant_context, get_app_session_maker, get_async_session_maker

logger = logging.getLogger("SHM.ConfigRepository")


def compute_config_hash(yaml_content: str) -> str:
    """Compute deterministic SHA-256 hash of YAML string."""
    return hashlib.sha256(yaml_content.strip().encode("utf-8")).hexdigest()


class StructureConfigRepository:
    """Manages versioned structure configuration snapshots in PostgreSQL."""

    def __init__(
        self,
        session_maker: Optional[async_sessionmaker[AsyncSession]] = None,
    ) -> None:
        self._session_maker = session_maker or get_app_session_maker()

    async def get_latest_snapshot(
        self,
        structure_id: str,
        org_id: str = "default_org",
    ) -> Optional[StructureConfigSnapshot]:
        """Fetch the most recent configuration snapshot for a given structure within org scope."""
        stmt = (
            select(StructureConfigSnapshot)
            .where(
                StructureConfigSnapshot.org_id == org_id,
                StructureConfigSnapshot.structure_id == structure_id,
            )
            .order_by(desc(StructureConfigSnapshot.version))
            .limit(1)
        )
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            res = await session.execute(stmt)
            return res.scalar_one_or_none()

    async def sync_structure_config(
        self,
        structure_id: str,
        config_yaml: str,
        org_id: str = "default_org",
    ) -> tuple[int, bool]:
        """Sync a structure configuration YAML against PostgreSQL.

        Precedence rule:
            YAML is the source of truth. If the YAML hash differs from the
            latest stored database snapshot, YAML wins and a new version
            snapshot is inserted into `structure_configs`.

        Returns:
            Tuple of (version: int, created_new_version: bool).
        """
        config_hash = compute_config_hash(config_yaml)
        latest = await self.get_latest_snapshot(structure_id, org_id=org_id)

        if latest is not None and latest.config_hash == config_hash:
            logger.debug(
                f"Structure {structure_id!r} config is up-to-date in database (v{latest.version})."
            )
            return latest.version, False

        new_version = (latest.version + 1) if latest is not None else 1

        new_snapshot = StructureConfigSnapshot(
            org_id=org_id,
            structure_id=structure_id,
            version=new_version,
            config_hash=config_hash,
            config_yaml=config_yaml,
        )

        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            session.add(new_snapshot)
            await session.commit()

        logger.info(
            f"Recorded new config snapshot for {structure_id!r}: "
            f"version={new_version}, hash={config_hash[:12]}..."
        )
        return new_version, True
