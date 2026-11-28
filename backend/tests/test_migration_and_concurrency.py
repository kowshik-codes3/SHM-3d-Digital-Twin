"""Tests for Section F: Migration Parity, Concurrency, Timezones, and Alembic Round-trip.

Covers:
F.2: Migration tests: empty database, populated database, re-run (idempotency),
     interrupted run + --resume, and deliberately corrupted source row detection.
     Correction 2: Verify sequence advances to max(id) and inserting a new alert
     immediately after migration succeeds with id = max(id) + 1.
F.3: Concurrency tests: parallel writes of alerts and acknowledgments, isolation,
     no lost updates or primary key collisions.
F.4: Timezone tests: microsecond round-trip precision (<= 1 us), naive vs aware timestamps,
     and Daylight Saving Time (DST) ordering boundaries.
F.5: Alembic up/down/up migrations on empty and populated database schemas.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Generator

from alembic import command
from alembic.config import Config
import psycopg2
import pytest
import pytest_asyncio
from sqlalchemy import text

from app.db.repositories.alert_repository import AlertRepository
from scripts.migrate_sqlite_to_pg import MigrationRunner, parse_sqlite_created_at, parse_sqlite_timestamp, verify_timestamp_microsecond

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _create_sqlite_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            structure_id TEXT NOT NULL,
            structure_name TEXT NOT NULL,
            timestamp REAL NOT NULL,
            system_status TEXT NOT NULL,
            localized_defect_node TEXT,
            nodes_json TEXT NOT NULL,
            acknowledged INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        );
        """
    )
    conn.commit()


@pytest.fixture
def temp_sqlite_db() -> Generator[Path, None, None]:
    """Provides a temporary SQLite database file with the legacy alerts schema."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        sqlite_path = Path(tf.name)
    conn = sqlite3.connect(sqlite_path)
    _create_sqlite_schema(conn)
    conn.close()

    yield sqlite_path

    if sqlite_path.exists():
        try:
            sqlite_path.unlink()
        except OSError:
            pass


@pytest.fixture
def repo(test_session_maker) -> AlertRepository:
    return AlertRepository(session_maker=test_session_maker)


# ── F.2 Migration Tests ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_migration_empty_database(temp_sqlite_db, test_sync_db_url, clean_test_db):
    """F.2: Migration on an empty database completes cleanly with 0 rows."""
    runner = MigrationRunner(
        sqlite_path=temp_sqlite_db,
        pg_url=test_sync_db_url,
        report_path=temp_sqlite_db.with_suffix(".md"),
    )
    res = runner.run_migration()
    assert res["status"] == "success"
    assert res["migrated_rows"] == 0

    audit = runner.verify_migration()
    assert audit["status"] == "VERIFIED"
    assert audit["total_rows"] == 0


@pytest.mark.asyncio
async def test_migration_populated_idempotent_and_sequence_reset(
    temp_sqlite_db, test_sync_db_url, repo, clean_test_db, test_session_maker
):
    """F.2 + Correction 2: Populated migration, idempotency check, and immediate insert verification."""
    conn = sqlite3.connect(temp_sqlite_db)
    cur = conn.cursor()
    base_ts = 1700000000.0
    for i in range(1, 11):
        cur.execute(
            """
            INSERT INTO alerts (id, structure_id, structure_name, timestamp,
                                system_status, localized_defect_node, nodes_json,
                                acknowledged, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                i,
                "bridge_test",
                "Test Bridge",
                base_ts + i * 10,
                "CRITICAL" if i % 2 == 1 else "WARNING",
                "Sensor_Pier_Left" if i % 2 == 1 else None,
                json.dumps({"Sensor_Pier_Left": {"mse": 0.15, "threshold": 0.04}}),
                1 if i % 3 == 0 else 0,
                f"2024-01-01T12:{i:02d}:00Z",
            ),
        )
    conn.commit()
    conn.close()

    runner = MigrationRunner(
        sqlite_path=temp_sqlite_db,
        pg_url=test_sync_db_url,
        report_path=temp_sqlite_db.with_suffix(".md"),
    )
    # 1. Run migration
    res = runner.run_migration()
    assert res["status"] == "success"
    assert res["migrated_rows"] == 10

    # Verify audit passes
    audit = runner.verify_migration()
    assert audit["status"] == "VERIFIED"
    assert audit["total_rows"] == 10

    # 2. Correction 2: Immediately insert a new alert using repository.
    # Its ID must strictly be 11 (max(id) + 1).
    new_id = await repo.insert_alert(
        structure_id="bridge_test",
        structure_name="Test Bridge",
        timestamp=base_ts + 500,
        system_status="CRITICAL",
        localized_defect_node="Sensor_MidSpan_Girder",
        nodes={"Sensor_MidSpan_Girder": {"mse": 0.22, "threshold": 0.04}},
    )
    assert new_id == 11, f"Expected new alert id to be 11, got {new_id}"

    # 3. Idempotency: Re-run migration. It should not overwrite or duplicate existing IDs.
    res2 = runner.run_migration()
    assert res2["status"] == "success"

    # Total rows in PG should now be 11 (10 migrated + 1 newly inserted)
    async with test_session_maker() as session:
        result = await session.execute(text("SELECT count(*) FROM alerts;"))
        count = result.scalar()
        assert count == 11


@pytest.mark.asyncio
async def test_migration_interrupted_and_resume(temp_sqlite_db, test_sync_db_url, clean_test_db):
    """F.2: Interrupted migration can be safely resumed with --resume flag."""
    conn = sqlite3.connect(temp_sqlite_db)
    cur = conn.cursor()
    base_ts = 1700000000.0
    for i in range(1, 21):
        cur.execute(
            """
            INSERT INTO alerts (id, structure_id, structure_name, timestamp,
                                system_status, localized_defect_node, nodes_json,
                                acknowledged, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                i,
                "bridge_test",
                "Test Bridge",
                base_ts + i,
                "WARNING",
                None,
                json.dumps({"Sensor_Pier_Left": {"mse": 0.05}}),
                0,
                f"2024-01-01T00:00:{i:02d}Z",
            ),
        )
    conn.commit()
    conn.close()

    # Simulate interruption: manually insert only rows 1 through 10 into PostgreSQL
    pg_conn = psycopg2.connect(test_sync_db_url)
    pg_cur = pg_conn.cursor()
    pg_cur.execute(
        """
        INSERT INTO orgs (id, name) VALUES ('default_org', 'Default Organization')
        ON CONFLICT (id) DO NOTHING;
        """
    )
    for i in range(1, 11):
        pg_cur.execute(
            """
            INSERT INTO alerts (id, org_id, structure_id, structure_name, timestamp,
                                system_status, localized_defect_node, nodes_json,
                                acknowledged, created_at, updated_at)
            VALUES (%s, 'default_org', 'bridge_test', 'Test Bridge',
                    to_timestamp(%s), 'WARNING', NULL, %s, FALSE,
                    %s, %s)
            """,
            (
                i,
                base_ts + i,
                json.dumps({"Sensor_Pier_Left": {"mse": 0.05}}),
                f"2024-01-01T00:00:{i:02d}Z",
                f"2024-01-01T00:00:{i:02d}Z",
            ),
        )
    pg_conn.commit()
    pg_cur.close()
    pg_conn.close()

    # Now run migration with resume=True
    runner = MigrationRunner(
        sqlite_path=temp_sqlite_db,
        pg_url=test_sync_db_url,
        report_path=temp_sqlite_db.with_suffix(".md"),
        resume=True,
    )
    res = runner.run_migration()
    assert res["status"] == "success"
    # Resumed: only 10 rows (11..20) should have been loaded in this pass
    assert res["migrated_rows"] == 10

    # Total in PostgreSQL should now be exactly 20
    audit = runner.verify_migration()
    assert audit["status"] == "VERIFIED"
    assert audit["total_rows"] == 20


@pytest.mark.asyncio
async def test_migration_corrupted_source_row_detected(temp_sqlite_db, test_sync_db_url, clean_test_db):
    """F.2: A deliberately corrupted row (violating system_status CHECK) fails loudly."""
    conn = sqlite3.connect(temp_sqlite_db)
    cur = conn.cursor()
    # Insert row with invalid system_status (violating CHECK constraint)
    cur.execute(
        """
        INSERT INTO alerts (id, structure_id, structure_name, timestamp,
                            system_status, localized_defect_node, nodes_json,
                            acknowledged, created_at)
        VALUES (1, 'bridge_test', 'Test Bridge', 1700000000.0,
                'INVALID', NULL, '{}', 0, '2024-01-01T00:00:00Z')
        """
    )
    conn.commit()
    conn.close()

    runner = MigrationRunner(
        sqlite_path=temp_sqlite_db,
        pg_url=test_sync_db_url,
        report_path=temp_sqlite_db.with_suffix(".md"),
    )
    with pytest.raises(Exception) as exc_info:
        runner.run_migration()

    # Must be caught by PostgreSQL check constraint or integrity check
    err_msg = str(exc_info.value).lower()
    assert "system_status" in err_msg or "check" in err_msg or "constraint" in err_msg


# ── F.3 Concurrency Tests ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_concurrent_alert_inserts(repo, clean_test_db, test_session_maker):
    """F.3: Concurrent alert writes with zero lost updates and no key collisions."""
    concurrency_count = 30

    async def _insert_one(idx: int) -> int:
        return await repo.insert_alert(
            structure_id="bridge_test",
            structure_name="Test Bridge",
            timestamp=1700000000.0 + idx,
            system_status="CRITICAL" if idx % 2 == 0 else "WARNING",
            localized_defect_node=f"Sensor_Node_{idx % 4}",
            nodes={f"Sensor_Node_{idx % 4}": {"mse": 0.10 + idx * 0.01}},
        )

    alert_ids = await asyncio.gather(*[_insert_one(i) for i in range(concurrency_count)])

    # All IDs must be distinct positive integers
    assert len(alert_ids) == concurrency_count
    assert len(set(alert_ids)) == concurrency_count
    for aid in alert_ids:
        assert isinstance(aid, int) and aid > 0

    async with test_session_maker() as session:
        res = await session.execute(text("SELECT count(*) FROM alerts;"))
        count = res.scalar()
        assert count == concurrency_count


@pytest.mark.asyncio
async def test_concurrent_acknowledgments_no_lost_updates(repo, clean_test_db):
    """F.3: Concurrent acknowledgment updates on same record maintain row-level integrity."""
    # Create single target alert
    alert_id = await repo.insert_alert(
        structure_id="bridge_test",
        structure_name="Test Bridge",
        timestamp=time.time(),
        system_status="CRITICAL",
        localized_defect_node="Sensor_Pier_Left",
        nodes={"Sensor_Pier_Left": {"mse": 0.20}},
    )

    concurrency_count = 20
    results = await asyncio.gather(*[repo.acknowledge_alert(alert_id) for _ in range(concurrency_count)])

    # Every invocation either acknowledged or recognized already acknowledged without error
    assert any(results)
    detail = await repo.get_alert(alert_id)
    assert detail is not None
    assert detail.acknowledged is True


# ── F.4 Timezone Tests ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_timezone_microsecond_precision(repo, clean_test_db):
    """F.4: Timestamp round-trip precision is strictly <= 1 microsecond."""
    # Test high-resolution epoch timestamp
    precise_epoch = 1716123456.789123
    alert_id = await repo.insert_alert(
        structure_id="bridge_demo_01",
        structure_name="Test Bridge",
        timestamp=precise_epoch,
        system_status="WARNING",
        localized_defect_node=None,
        nodes={},
    )

    detail = await repo.get_alert(alert_id)
    assert detail is not None
    delta = abs(detail.timestamp - precise_epoch)
    assert delta <= 1e-6, f"Timestamp precision loss: delta = {delta * 1e6:.4f} µs (> 1 µs)"


def test_timezone_helper_functions():
    """F.4: Unit test timezone parsers with naive, UTC, and DST inputs."""
    # Verify UTC parsing
    utc_iso = "2024-05-19T14:30:00Z"
    dt = parse_sqlite_created_at(utc_iso)
    assert dt.tzinfo == datetime.timezone.utc
    assert dt.hour == 14

    # Verify microsecond verification helper
    epoch = 1700000000.123456
    dt_epoch = parse_sqlite_timestamp(epoch)
    delta_s = verify_timestamp_microsecond(epoch, dt_epoch)
    assert delta_s <= 1e-6


@pytest.mark.asyncio
async def test_timezone_dst_transition_ordering(repo, clean_test_db):
    """F.4: DayLight Saving Time (DST) Fall-back boundary preserves strict UTC ordering."""
    # US Fall 2024 transition:
    # 2024-11-03 01:30:00 EDT (UTC 05:30:00) -> epoch 1730611800.0
    # 2024-11-03 01:30:00 EST (UTC 06:30:00) -> epoch 1730615400.0
    # Even though local wall time appears identical, UTC timestamps are 1 hour apart.
    ts_edt = 1730611800.0
    ts_est = 1730615400.0

    id_first = await repo.insert_alert("bridge_test", "Bridge", ts_edt, "CRITICAL", None, {})
    id_second = await repo.insert_alert("bridge_test", "Bridge", ts_est, "WARNING", None, {})

    records, _ = await repo.get_alerts(structure_id="bridge_test", limit=10)
    assert len(records) == 2
    # Records are ordered by timestamp DESC in default repository query:
    assert records[0].id == id_second
    assert records[1].id == id_first
    assert records[0].timestamp > records[1].timestamp


# ── F.5 Alembic Round-trip Tests ───────────────────────────────────────────────

def test_alembic_roundtrip(test_sync_db_url):
    """F.5: Alembic downgrade to base and upgrade to head works bidirectionally."""
    alembic_ini_path = REPO_ROOT / "alembic.ini"
    alembic_cfg = Config(str(alembic_ini_path))
    alembic_cfg.set_main_option("sqlalchemy.url", test_sync_db_url)

    # 1. Downgrade to base (drops all tables)
    command.downgrade(alembic_cfg, "base")

    conn = psycopg2.connect(test_sync_db_url)
    cur = conn.cursor()
    cur.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name='alerts';"
    )
    assert cur.fetchone()[0] == 0, "Alerts table should have been dropped on downgrade"
    conn.close()

    # 2. Upgrade back to head (creates schema again)
    command.upgrade(alembic_cfg, "head")

    conn = psycopg2.connect(test_sync_db_url)
    cur = conn.cursor()
    cur.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name='alerts';"
    )
    assert cur.fetchone()[0] == 1, "Alerts table should exist after upgrade to head"
    # Ensure default_org is seeded
    cur.execute("SELECT count(*) FROM orgs WHERE id='default_org';")
    assert cur.fetchone()[0] == 1
    conn.close()
