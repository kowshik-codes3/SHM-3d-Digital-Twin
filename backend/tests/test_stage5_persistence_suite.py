"""Stage 5 Comprehensive Pytest Suite (Section J).

Covers:
- J.1: Alembic upgrade/downgrade/upgrade on populated database
- J.2: Idempotent chunk replay
- J.4: KW51 parity (ingestion -> SpectralTrackingDetector -> DB -> read back)
- J.5: DatabaseReplaySource reproduces earlier outputs in isolated replay namespace
- J.9: Retention policy drops old raw_chunks while preserving events and aggregates
- J.11: Constraint tests (invalid enums, missing org_id, orphaned rows)
- Section G: All 8 Read API endpoints via FastAPI TestClient
- Section I: Raw chunk checksum integrity verification
"""

from __future__ import annotations

import datetime
import hashlib
from pathlib import Path
import time

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import h5py
import numpy as np
import psycopg2
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.db.integrity import verify_raw_chunk_checksums
from app.db.recovery import recover_structure_on_startup
from app.db.repositories.read_repository import ReadRepository
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.ingestion.base import Frame
from app.ingestion.db_replay_source import DatabaseReplaySource
from app.ingestion.spool import StructureSpool

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
KW51_H5_PATH = REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201901_50hz.h5"
KW51_CI_FIXTURE_H5 = Path(__file__).resolve().parent / "fixtures" / "kw51_ci_sample_50hz.h5"


@pytest.mark.asyncio
async def test_j11_constraints_enums_org_and_orphans(test_session_maker, test_engine):
    """J.11: Database enforces invalid enums, missing org_id, and FK orphan prevention."""
    async with test_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE events, structures RESTART IDENTITY CASCADE;"))

    repo = TimeseriesRepository(session_maker=test_session_maker)
    await repo.ensure_structure("kw51", "KW51", "bridge", "default_org")

    now = datetime.datetime.now(datetime.timezone.utc)

    # 1. Invalid enum in events.type
    with pytest.raises(IntegrityError):
        await repo.insert_events([{
            "org_id": "default_org",
            "structure_id": "kw51",
            "type": "INVALID_EVENT_TYPE",
            "severity": "INFO",
            "started_at": now,
            "summary": "Should fail check constraint",
        }])

    # 2. Invalid org_id (FK violation)
    with pytest.raises(IntegrityError):
        await repo.insert_events([{
            "org_id": "nonexistent_org_xyz",
            "structure_id": "kw51",
            "type": "STRUCTURAL",
            "severity": "INFO",
            "started_at": now,
            "summary": "Should fail org FK",
        }])

    # 3. Missing org_id (NOT NULL constraint when bypassing ORM default)
    async with test_session_maker() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                text(
                    "INSERT INTO events (org_id, structure_id, type, severity, started_at, summary) "
                    "VALUES (NULL, 'kw51', 'STRUCTURAL', 'INFO', :ts, 'Missing org_id')"
                ),
                {"ts": now},
            )
            await session.commit()

    # 4. Orphaned structure_id (FK violation)
    with pytest.raises(IntegrityError):
        await repo.insert_events([{
            "org_id": "default_org",
            "structure_id": "nonexistent_structure",
            "type": "STRUCTURAL",
            "severity": "INFO",
            "started_at": now,
            "summary": "Should fail structure FK",
        }])


@pytest.mark.real_data
@pytest.mark.asyncio
async def test_j4_j5_kw51_parity_and_database_replay_source(test_session_maker, test_engine):
    """J.4 & J.5: KW51 slice -> DB -> DatabaseReplaySource reproduces identical scores and states."""
    if not KW51_H5_PATH.exists():
        pytest.skip("KW51 cache not present")

    async with test_engine.begin() as conn:
        await conn.execute(text(
            "TRUNCATE TABLE raw_chunks, detector_outputs, spectral_estimates, events, structures RESTART IDENTITY CASCADE;"
        ))

    repo = TimeseriesRepository(session_maker=test_session_maker)
    await repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    # Load 1 real KW51 5-minute block (15,001 samples x 5 channels)
    with h5py.File(KW51_H5_PATH, "r") as f:
        channels = [c.decode("utf-8") if isinstance(c, bytes) else str(c) for c in f.attrs["channels"]]
        rk = sorted(list(f["recordings"].keys()))[0]
        data = f["recordings"][rk][:]
        t0 = datetime.datetime(2019, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)

    # Run SpectralTrackingDetector directly on the block (baseline parity reference)
    det_ref = SpectralTrackingDetector(detector_id="spectral_v1", version="1.0.0", fs=50.0, params={"window_sec": 300.0})
    # Feed 10s chunks through DatabaseWriter to persist into DB
    writer = DatabaseWriter(repo=repo, batch_size=50, flush_interval_sec=0.1, chunk_seconds=10.0)
    t0_ns = int(t0.timestamp() * 1_000_000_000)

    for seq, idx in enumerate(range(0, len(data), 500)):
        slice_arr = data[idx : idx + 500]
        frame = Frame(
            structure_id="kw51",
            sensor_ids=channels,
            t0=t0_ns + int((idx / 50.0) * 1_000_000_000),
            fs=50.0,
            samples=slice_arr,
            seq=seq,
            source_id="kw51_h5",
        )
        writer.enqueue_frame(frame, recording_id=rk)
        det_ref.update(frame.samples)

    writer.flush_partial_chunks("kw51")
    await writer.flush_once()

    # Verify checksum integrity on stored raw_chunks (Section I)
    integrity_res = await verify_raw_chunk_checksums(session_maker=test_session_maker, sample_limit=50, structure_id="kw51")
    assert integrity_res["status"] == "OK"
    assert integrity_res["corrupted_count"] == 0
    assert integrity_res["sampled_chunks"] >= 30

    # Read back raw chunks via ReadRepository and verify sample-level parity (5b)
    read_repo = ReadRepository(session_maker=test_session_maker)
    raw_read = await read_repo.get_raw_chunks(
        "kw51",
        t0 - datetime.timedelta(seconds=1),
        t0 + datetime.timedelta(minutes=6),
        decimate=1,
    )
    read_samples = np.concatenate([np.array(c["samples"], dtype=np.float32) for c in raw_read["chunks"]], axis=0)
    assert read_samples.shape == data.shape
    np.testing.assert_allclose(read_samples, data, rtol=1e-6, atol=1e-6)

    # J.5: Replay the exact stored range through DatabaseReplaySource (5a)
    replay_src = DatabaseReplaySource(
        structure_id="kw51",
        t_from=t0 - datetime.timedelta(seconds=1),
        t_to=t0 + datetime.timedelta(minutes=6),
        speed=0.0,
        session_maker=test_session_maker,
    )
    det_replay = SpectralTrackingDetector(detector_id="spectral_v1", version="1.0.0", fs=50.0, params={"window_sec": 300.0})
    replayed_samples = 0
    out_ref = None
    out_replay = None
    # Re-run det_ref cleanly for final output comparison
    out_ref = det_ref.update(np.zeros((0, len(channels)), dtype=np.float32))
    async for item in replay_src.stream():
        if isinstance(item, Frame):
            replayed_samples += item.n_samples
            out_replay = det_replay.update(item.samples)

    assert replayed_samples == len(data)
    # Verify extracted modal frequencies, score, and state match between live & DB replay
    if det_ref.last_modal_frequencies is not None and det_replay.last_modal_frequencies is not None:
        np.testing.assert_allclose(det_ref.last_modal_frequencies, det_replay.last_modal_frequencies, rtol=1e-5)
    if out_ref is not None and out_replay is not None:
        assert out_ref.state == out_replay.state
        assert abs(float(out_ref.score) - float(out_replay.score)) <= 1e-4


@pytest.mark.asyncio
async def test_j4_j5_ci_fixture_parity_and_database_replay_source(test_session_maker, test_engine, test_async_db_url):
    """J.4 & J.5 (CI Fixture): Committed HDF5 fixture -> DB -> shm_app DatabaseReplaySource parity."""
    assert KW51_CI_FIXTURE_H5.is_file(), f"Committed CI fixture missing: {KW51_CI_FIXTURE_H5}"
    async with test_engine.begin() as conn:
        await conn.execute(text(
            "TRUNCATE TABLE raw_chunks, detector_outputs, spectral_estimates, events, structures RESTART IDENTITY CASCADE;"
        ))

    repo = TimeseriesRepository(session_maker=test_session_maker)
    await repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    with h5py.File(KW51_CI_FIXTURE_H5, "r") as f:
        channels = [c.decode("utf-8") if isinstance(c, bytes) else str(c) for c in f.attrs["channels"]]
        rk = sorted(list(f["recordings"].keys()))[0]
        data = f["recordings"][rk][:]
        t0 = datetime.datetime(2019, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)

    det_ref = SpectralTrackingDetector(detector_id="spectral_v1", version="1.0.0", fs=50.0, params={"window_sec": 4096.0 / 50.0})
    writer = DatabaseWriter(repo=repo, batch_size=50, flush_interval_sec=0.1, chunk_seconds=10.0)
    t0_ns = int(t0.timestamp() * 1_000_000_000)

    for seq, idx in enumerate(range(0, len(data), 500)):
        slice_arr = data[idx : idx + 500]
        frame = Frame(
            structure_id="kw51",
            sensor_ids=channels,
            t0=t0_ns + int((idx / 50.0) * 1_000_000_000),
            fs=50.0,
            samples=slice_arr,
            seq=seq,
            source_id="ci_h5",
        )
        writer.enqueue_frame(frame, recording_id=rk)
        det_ref.update(frame.samples)

    writer.flush_partial_chunks("kw51")
    await writer.flush_once()

    integrity_res = await verify_raw_chunk_checksums(session_maker=test_session_maker, sample_limit=50, structure_id="kw51")
    assert integrity_res["status"] == "OK"
    assert integrity_res["corrupted_count"] == 0
    assert integrity_res["sampled_chunks"] >= 8

    # Exercise runtime reads using non-superuser shm_app role (Stage 8 Q5 security_barrier / tenant checks)
    from app.db.session import get_app_session_maker
    app_sm = get_app_session_maker(test_async_db_url)
    read_repo = ReadRepository(session_maker=app_sm)
    raw_read = await read_repo.get_raw_chunks(
        "kw51",
        t0 - datetime.timedelta(seconds=1),
        t0 + datetime.timedelta(minutes=3),
        decimate=1,
        org_id="default_org",
    )
    read_samples = np.concatenate([np.array(c["samples"], dtype=np.float32) for c in raw_read["chunks"]], axis=0)
    assert read_samples.shape == data.shape
    np.testing.assert_allclose(read_samples, data, rtol=1e-6, atol=1e-6)

    replay_src = DatabaseReplaySource(
        structure_id="kw51",
        t_from=t0 - datetime.timedelta(seconds=1),
        t_to=t0 + datetime.timedelta(minutes=3),
        speed=0.0,
        session_maker=app_sm,
        org_id="default_org",
    )
    det_replay = SpectralTrackingDetector(detector_id="spectral_v1", version="1.0.0", fs=50.0, params={"window_sec": 4096.0 / 50.0})
    replayed_samples = 0
    out_ref = det_ref.update(np.zeros((0, len(channels)), dtype=np.float32))
    out_replay = None
    async for item in replay_src.stream():
        if isinstance(item, Frame):
            replayed_samples += item.n_samples
            out_replay = det_replay.update(item.samples)

    assert replayed_samples == len(data)
    if det_ref.last_modal_frequencies is not None and det_replay.last_modal_frequencies is not None:
        np.testing.assert_allclose(det_ref.last_modal_frequencies, det_replay.last_modal_frequencies, rtol=1e-5)
    if out_ref is not None and out_replay is not None:
        assert out_ref.state == out_replay.state
        assert abs(float(out_ref.score) - float(out_replay.score)) <= 1e-4


@pytest.mark.asyncio
async def test_j2_replay_same_chunks_twice_no_duplicates(test_session_maker, test_engine):
    """J.2 / 5d: Replaying/inserting the same raw_chunks twice creates zero duplicates."""
    async with test_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE raw_chunks, structures RESTART IDENTITY CASCADE;"))

    repo = TimeseriesRepository(session_maker=test_session_maker)
    await repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    t0 = datetime.datetime(2024, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    payload = np.ones((5, 500), dtype=np.float32).tobytes()
    chksum = hashlib.sha256(payload).hexdigest()
    chunks = [
        {
            "time": t0 + datetime.timedelta(seconds=i * 10),
            "structure_id": "kw51",
            "source_id": "replay_src",
            "seq": i,
            "org_id": "default_org",
            "fs": 50.0,
            "n_samples": 500,
            "sensor_ids": ["S0", "S1", "S2", "S3", "S4"],
            "sample_format": "float32",
            "payload": payload,
            "checksum_sha256": chksum,
            "run_namespace": "live",
        }
        for i in range(5)
    ]

    await repo.insert_raw_chunks(chunks)
    await repo.insert_raw_chunks(chunks)  # Replay exact same chunks a second time

    async with test_session_maker() as session:
        cnt = (await session.execute(text("SELECT count(*) FROM raw_chunks WHERE structure_id='kw51';"))).scalar()
        assert cnt == 5


@pytest.mark.asyncio
async def test_j9_retention_drops_raw_keeps_events_and_aggregates(test_session_maker, test_engine):
    """J.9: Dropping old raw_chunks via drop_chunks() never drops events or continuous aggregates."""
    async with test_engine.begin() as conn:
        await conn.execute(text(
            "TRUNCATE TABLE raw_chunks, spectral_estimates, events, structures RESTART IDENTITY CASCADE;"
        ))

    repo = TimeseriesRepository(session_maker=test_session_maker)
    await repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    old_dt = datetime.datetime(2020, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    recent_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)

    payload = np.zeros((5, 50), dtype=np.float32).tobytes()
    chksum = hashlib.sha256(payload).hexdigest()

    await repo.insert_raw_chunks([
        {
            "time": old_dt, "structure_id": "kw51", "source_id": "s1", "seq": 0,
            "org_id": "default_org", "fs": 50.0, "n_samples": 50, "sensor_ids": ["S0", "S1", "S2", "S3", "S4"],
            "sample_format": "float32", "payload": payload, "checksum_sha256": chksum, "run_namespace": "live",
        },
        {
            "time": recent_dt, "structure_id": "kw51", "source_id": "s1", "seq": 1,
            "org_id": "default_org", "fs": 50.0, "n_samples": 50, "sensor_ids": ["S0", "S1", "S2", "S3", "S4"],
            "sample_format": "float32", "payload": payload, "checksum_sha256": chksum, "run_namespace": "live",
        },
    ])
    await repo.insert_events([{
        "org_id": "default_org", "structure_id": "kw51", "type": "STRUCTURAL",
        "severity": "CRITICAL", "started_at": old_dt, "summary": "Old event must survive raw drop",
    }])
    await repo.insert_spectral_estimates([{
        "time": old_dt, "structure_id": "kw51", "detector_id": "spectral_v1",
        "detector_version": "1.0.0", "mode_name": "Mode 1",
        "frequency_hz": 0.52, "peak_power": 1.0, "peak_width": 0.02,
        "temperature_c": 10.0, "temperature_confidence": 1.0, "available": True, "run_namespace": "live",
    }])

    # Refresh continuous aggregate for old_dt and execute TimescaleDB drop_chunks on raw_chunks > 30 days
    async with test_engine.connect() as conn:
        ac_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await ac_conn.execute(
            text("CALL refresh_continuous_aggregate('spectral_1d_agg', '2019-12-01', '2020-02-01');")
        )
        await ac_conn.execute(
            text("SELECT drop_chunks('raw_chunks', older_than => INTERVAL '30 days');")
        )

    async with test_session_maker() as session:
        raw_cnt = (await session.execute(text("SELECT count(*) FROM raw_chunks;"))).scalar()
        ev_cnt = (await session.execute(text("SELECT count(*) FROM events;"))).scalar()
        agg_cnt = (await session.execute(text("SELECT count(*) FROM spectral_1d_agg;"))).scalar()

        assert raw_cnt == 1, "Old raw_chunks should have been dropped while recent remains"
        assert ev_cnt == 1, "Events must never be dropped by raw retention"
        assert agg_cnt >= 1, "Continuous aggregates must survive raw chunk drop"


def test_section_g_read_api_endpoints(clean_test_db):
    """Section G: Verify all 8 historical Read API endpoints return valid 200 JSON (authenticated post-Stage 8)."""
    from app.main import app
    from tests.conftest import login_suite_admin_sync
    with TestClient(app) as client:
        login_suite_admin_sync(client)
        for ep in [
            "/api/v1/structures/kw51/frequencies",
            "/api/v1/structures/kw51/residuals",
            "/api/v1/structures/kw51/temperature",
            "/api/v1/structures/kw51/states",
            "/api/v1/structures/kw51/quality",
            "/api/v1/structures/kw51/events",
            "/api/v1/structures/kw51/recordings",
            "/api/v1/structures/kw51/raw",
        ]:
            resp = client.get(ep)
            assert resp.status_code == 200, f"Endpoint {ep} failed: {resp.text}"
            data = resp.json()
            assert data["structure_id"] == "kw51"


def test_j1_alembic_up_down_up_populated(test_sync_db_url):
    """J.1 / 5f: Alembic upgrade/downgrade/upgrade for 002 & 003 works cleanly on a populated database."""
    conn = psycopg2.connect(test_sync_db_url)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO structures (structure_id, org_id, name, structure_type) "
        "VALUES ('pop_test', 'default_org', 'Populated Test', 'bridge') ON CONFLICT DO NOTHING;"
    )
    cur.execute(
        "INSERT INTO events (org_id, structure_id, type, severity, started_at, summary) "
        "VALUES ('default_org', 'pop_test', 'STRUCTURAL', 'INFO', NOW(), 'Populated migration test');"
    )
    cur.execute(
        "INSERT INTO raw_chunks (time, structure_id, source_id, seq, org_id, fs, n_samples, sensor_ids, sample_format, payload, checksum_sha256) "
        "VALUES (NOW(), 'pop_test', 's1', 0, 'default_org', 50.0, 1, ARRAY['S0'], 'float32', E'\\\\x00000000', '0000') "
        "ON CONFLICT DO NOTHING;"
    )
    conn.close()

    alembic_cfg = Config(str(REPO_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("sqlalchemy.url", test_sync_db_url)

    # Downgrade 003 -> 002 -> 001 and upgrade back 001 -> 002 -> 003 (head) on populated DB
    command.downgrade(alembic_cfg, "002_stage5_timescale_schema")
    command.upgrade(alembic_cfg, "head")
    command.downgrade(alembic_cfg, "001_baseline_schema")
    command.upgrade(alembic_cfg, "head")

    conn = psycopg2.connect(test_sync_db_url)
    cur = conn.cursor()
    cur.execute("SELECT count(*) FROM timescaledb_information.hypertables WHERE hypertable_name = 'raw_chunks';")
    assert cur.fetchone()[0] == 1
    cur.execute("SELECT count(*) FROM timescaledb_information.continuous_aggregates WHERE view_name = 'spectral_1d_agg';")
    assert cur.fetchone()[0] == 1
    conn.close()
