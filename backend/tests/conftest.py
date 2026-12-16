"""Pytest Configuration for StructureIQ Tests.

Enforces Rule 4:
- Tests run exclusively on a PostgreSQL database ending with '_test'.
- The test configuration strictly refuses to run against any other database.
- Truncates test database tables before each persistence test.
"""

import os
from pathlib import Path
import sys

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# Ensure backend directory is in sys.path
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings

# Enforce Rule 4: test database URL must end with '_test'
TEST_DB_URL = os.environ.get("DATABASE_URL_TEST") or settings.DATABASE_URL_TEST
db_name = TEST_DB_URL.split("/")[-1].split("?")[0]
if not db_name.endswith("_test"):
    raise RuntimeError(
        f"SAFETY VIOLATION (Rule 4): Tests must run ONLY against a database named '*_test', "
        f"got '{db_name}' (URL: {TEST_DB_URL})"
    )

# Force application settings to use the test database for the entire test session
os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ["DATABASE_URL_SYNC"] = TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql+psycopg2://")
settings.DATABASE_URL = TEST_DB_URL
settings.DATABASE_URL_TEST = TEST_DB_URL
settings.ENVIRONMENT = "test"


@pytest.fixture(scope="session")
def test_async_db_url():
    return TEST_DB_URL


@pytest.fixture(scope="session")
def test_sync_db_url():
    url = TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql://")
    return url


@pytest_asyncio.fixture
async def test_engine():
    """Function-scoped async engine using NullPool so no connections persist across async loops."""
    engine = create_async_engine(
        TEST_DB_URL,
        poolclass=NullPool,
        connect_args={"timeout": 30},
    )
    yield engine
    await engine.dispose()


@pytest.fixture
def test_session_maker(test_engine):
    """Async session maker bound to the test database."""
    return async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )


@pytest_asyncio.fixture(autouse=True)
async def dispose_singleton_engine_after_test():
    """Ensure any global singleton engine in app.db.session is cleanly disposed."""
    yield
    from app.db import session as db_session
    if db_session._engine is not None or db_session._app_engine is not None:
        await db_session.close_database()


@pytest_asyncio.fixture(autouse=False)
async def clean_test_db(test_engine):
    """Truncate tables before test to ensure an isolated clean slate."""
    async with test_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE alerts, structure_configs RESTART IDENTITY CASCADE;"))
        await conn.execute(
            text("INSERT INTO orgs (id, name) VALUES ('default_org', 'Default Organization') ON CONFLICT (id) DO NOTHING;")
        )
    yield


def _ensure_suite_admin_db() -> tuple[str, str]:
    """Idempotently seed a default_org org_admin user for pre-Stage-8 endpoint compatibility tests."""
    import psycopg2
    from app.auth.passwords import hash_password

    email = "suite.admin@default.test"
    pw_plain = "SuiteAdminStrong#2026!"
    pw_hash = hash_password(pw_plain)
    sync_url = TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql://")
    conn = psycopg2.connect(sync_url)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO orgs (id, name, timezone) VALUES ('default_org', 'Default Organization', 'UTC') ON CONFLICT (id) DO NOTHING;")
            cur.execute(
                """
                INSERT INTO users (id, email, full_name, role, org_id, password_hash, is_active, is_verified, failed_login_attempts, locked_until)
                VALUES ('u_test_suite_adm', %s, 'Suite Admin', 'org_admin', 'default_org', %s, true, true, 0, NULL)
                ON CONFLICT (email) DO UPDATE SET
                    password_hash = EXCLUDED.password_hash,
                    is_active = true,
                    failed_login_attempts = 0,
                    locked_until = NULL
                RETURNING id;
                """,
                (email, pw_hash),
            )
            uid = cur.fetchone()[0]
            cur.execute(
                "INSERT INTO org_memberships (org_id, user_id, role) VALUES ('default_org', %s, 'org_admin') ON CONFLICT (org_id, user_id) DO NOTHING;",
                (uid,),
            )
    finally:
        conn.close()
    return email, pw_plain


def login_suite_admin_sync(client) -> str:
    """Authenticate a sync TestClient as default_org org_admin and configure X-CSRF-Token + Bearer headers."""
    from app.auth.rate_limit import rate_limiter

    rate_limiter.reset()
    email, pw = _ensure_suite_admin_db()
    r = client.post("/auth/login", json={"email": email, "password": pw, "org_id": "default_org", "return_tokens_in_body": True})
    assert r.status_code == 200, r.text
    tok = r.json()["access_token"]
    csrf = client.cookies.get("shm_csrf_token") or r.json()["csrf_token"]
    client.headers.update({"X-CSRF-Token": csrf, "Authorization": f"Bearer {tok}"})
    return tok


async def login_suite_admin_async(client) -> str:
    """Authenticate an httpx.AsyncClient as default_org org_admin and configure X-CSRF-Token + Bearer headers."""
    from app.auth.rate_limit import rate_limiter

    rate_limiter.reset()
    email, pw = _ensure_suite_admin_db()
    r = await client.post("/auth/login", json={"email": email, "password": pw, "org_id": "default_org", "return_tokens_in_body": True})
    assert r.status_code == 200, r.text
    tok = r.json()["access_token"]
    csrf = client.cookies.get("shm_csrf_token") or r.json()["csrf_token"]
    client.headers.update({"X-CSRF-Token": csrf, "Authorization": f"Bearer {tok}"})
    return tok
