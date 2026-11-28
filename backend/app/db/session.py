"""Async database engine and session factory for PostgreSQL/TimescaleDB."""

from __future__ import annotations

import logging
from typing import AsyncIterator, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings

logger = logging.getLogger("SHM.Database")

_engine: Optional[AsyncEngine] = None
_session_maker: Optional[async_sessionmaker[AsyncSession]] = None


def get_database_url(url: Optional[str] = None) -> str:
    """Resolve database URL ensuring asyncpg driver prefix."""
    raw = url or settings.DATABASE_URL
    if raw.startswith("postgres://"):
        return raw.replace("postgres://", "postgresql+asyncpg://", 1)
    if raw.startswith("postgresql://") and not raw.startswith("postgresql+asyncpg://"):
        return raw.replace("postgresql://", "postgresql+asyncpg://", 1)
    return raw


def get_async_engine(db_url: Optional[str] = None) -> AsyncEngine:
    """Get or create singleton async engine with connection pooling."""
    global _engine
    resolved_url = get_database_url(db_url)
    if _engine is None or str(_engine.url) != resolved_url:
        # Use NullPool for test databases to avoid connection leaks across test event loops
        from sqlalchemy.pool import NullPool
        db_name = resolved_url.split("/")[-1].split("?")[0]
        if db_name.endswith("_test"):
            pool_kwargs = {"poolclass": NullPool}
        else:
            pool_kwargs = {
                "pool_size": settings.DATABASE_POOL_SIZE,
                "max_overflow": settings.DATABASE_MAX_OVERFLOW,
                "pool_timeout": settings.DATABASE_POOL_TIMEOUT,
                "pool_recycle": settings.DATABASE_POOL_RECYCLE,
            }
        _engine = create_async_engine(
            resolved_url,
            pool_pre_ping=True,
            echo=False,
            **pool_kwargs,
        )
    return _engine


def get_async_session_maker(
    engine: Optional[AsyncEngine] = None,
) -> async_sessionmaker[AsyncSession]:
    """Get or create singleton async session maker."""
    global _session_maker
    eng = engine or get_async_engine()
    if _session_maker is None or _session_maker.kw.get("bind") != eng:
        _session_maker = async_sessionmaker(
            bind=eng,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    return _session_maker


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding an async database session."""
    session_maker = get_async_session_maker()
    async with session_maker() as session:
        yield session


async def check_db_health(engine: Optional[AsyncEngine] = None) -> bool:
    """Run a lightweight probe to verify database connectivity and health."""
    try:
        eng = engine or get_async_engine()
        async with eng.connect() as conn:
            res = await conn.execute(text("SELECT 1"))
            return res.scalar() == 1
    except Exception as exc:
        logger.error(f"Database health check failed: {exc}")
        return False


async def close_database() -> None:
    """Dispose of engine and connection pool on shutdown."""
    global _engine, _session_maker
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_maker = None
        logger.info("Database engine pool disposed.")
