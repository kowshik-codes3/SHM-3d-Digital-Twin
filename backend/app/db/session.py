"""Async database engine and session factory for PostgreSQL/TimescaleDB."""

from __future__ import annotations

import logging
from typing import AsyncIterator, Optional
from urllib.parse import urlparse, urlunparse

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
_app_engine: Optional[AsyncEngine] = None
_app_session_maker: Optional[async_sessionmaker[AsyncSession]] = None


def get_database_url(url: Optional[str] = None) -> str:
    """Resolve database URL ensuring asyncpg driver prefix."""
    raw = url or settings.DATABASE_URL
    if raw.startswith("postgres://"):
        return raw.replace("postgres://", "postgresql+asyncpg://", 1)
    if raw.startswith("postgresql://") and not raw.startswith("postgresql+asyncpg://"):
        return raw.replace("postgresql://", "postgresql+asyncpg://", 1)
    return raw


def get_app_database_url(url: Optional[str] = None) -> str:
    """Resolve runtime database URL substituting non-superuser shm_app role when enabled."""
    base_url = get_database_url(url)
    if not settings.DATABASE_USE_APP_ROLE:
        return base_url
    parsed = urlparse(base_url)
    host_port = parsed.hostname or "127.0.0.1"
    if parsed.port:
        host_port = f"{host_port}:{parsed.port}"
    user = settings.DATABASE_APP_USER or "shm_app"
    pwd = settings.DATABASE_APP_PASSWORD or "shm_app_pass"
    netloc = f"{user}:{pwd}@{host_port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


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


def get_app_async_engine(db_url: Optional[str] = None) -> AsyncEngine:
    """Get or create non-superuser shm_app async engine (enforces PostgreSQL RLS & privileges)."""
    global _app_engine
    resolved_url = get_app_database_url(db_url)
    if _app_engine is None or str(_app_engine.url) != resolved_url:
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
        _app_engine = create_async_engine(
            resolved_url,
            pool_pre_ping=True,
            echo=False,
            **pool_kwargs,
        )
    return _app_engine


def get_app_session_maker(db_url: Optional[str] = None) -> async_sessionmaker[AsyncSession]:
    """Session maker backed by non-superuser shm_app role."""
    global _app_session_maker
    eng = get_app_async_engine(db_url)
    if _app_session_maker is None or _app_session_maker.kw.get("bind") != eng:
        _app_session_maker = async_sessionmaker(
            bind=eng,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
    return _app_session_maker


async def bind_tenant_context(session: AsyncSession, org_id: Optional[str]) -> None:
    """Bind app.current_org_id strictly to the current transaction via SET LOCAL."""
    val = str(org_id or "")
    await session.execute(text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": val})


async def get_app_session(org_id: Optional[str] = None) -> AsyncIterator[AsyncSession]:
    """Yield an shm_app session inside an explicit transaction with SET LOCAL app.current_org_id."""
    sm = get_app_session_maker()
    async with sm() as session:
        async with session.begin():
            await bind_tenant_context(session, org_id)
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
    global _engine, _session_maker, _app_engine, _app_session_maker
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_maker = None
    if _app_engine is not None:
        await _app_engine.dispose()
        _app_engine = None
        _app_session_maker = None
    logger.info("Database engine pools disposed.")
