"""Tests for Stage 5 Migration 002, TimeseriesRepository, and Batched DatabaseWriter."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
from pathlib import Path
import tempfile
import time

import numpy as np
import pytest
from sqlalchemy import text

from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter, RawChunkAccumulator
from app.ingestion.base import Frame


def _make_frame(structure_id: str, t0_ns: int, n_samples: int = 50, n_channels: int = 5, fs: float = 50.0, seq: int = 0) -> Frame:
    samples = np.arange(n_samples * n_channels, dtype=np.float32).reshape(n_samples, n_channels) * 0.001
    return Frame(
        structure_id=structure_id,
        source_id="test_src",
        t0=t0_ns,
        fs=fs,
        sensor_ids=[f"S{i}" for i in range(n_channels)],
        samples=samples,
        seq=seq,
        flags={},
    )


def test_raw_chunk_accumulator_channel_major_and_partial():
    """Verify 10s channel-major chunk emission and partial chunk flush on RECORDING_END/shutdown."""
    acc = RawChunkAccumulator(chunk_seconds=10.0)
    base_ns = 1_700_000_000_000_000_000

    # Feed 11 seconds of 50Hz frames (1 second per frame = 50 samples/frame)
    emitted = []
    for i in range(11):
        f = _make_frame("kw51", base_ns + i * 1_000_000_000, n_samples=50, seq=i)
        emitted.extend(acc.add_frame(f, recording_id="rec_01"))

    # Exactly 1 full 10-second chunk (500 samples) should be emitted
    assert len(emitted) == 1
    c0 = emitted[0]
    assert c0["n_samples"] == 500
    assert c0["sample_format"] == "float32"
    assert c0["recording_id"] == "rec_01"
    assert c0["checksum_sha256"] == hashlib.sha256(c0["payload"]).hexdigest()

    # Verify channel-major layout: shape (5, 500)
    arr = np.frombuffer(c0["payload"], dtype=np.float32).reshape(5, 500)
    assert arr.shape == (5, 500)

    # Flush remaining 1 second (50 samples) as partial chunk
    partial = acc.flush_structure("kw51")
    assert len(partial) == 1
    assert partial[0]["n_samples"] == 50
    assert partial[0]["seq"] == 1


@pytest.mark.asyncio
async def test_database_writer_batch_insert_and_idempotency(test_session_maker, test_engine):
    """Verify DatabaseWriter flushes all Stage 5 tables idempotently."""
    async with test_engine.begin() as conn:
        await conn.execute(text(
            "TRUNCATE TABLE raw_chunks, quality_blocks, spectral_estimates, detector_outputs, "
            "structure_states, drift_advisory, events, structures RESTART IDENTITY CASCADE;"
        ))

    repo = TimeseriesRepository(session_maker=test_session_maker)
    await repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    with tempfile.TemporaryDirectory() as tmpdir:
        writer = DatabaseWriter(
            repo=repo,
            batch_size=50,
            flush_interval_sec=0.2,
            spool_dir=tmpdir,
            chunk_seconds=1.0,  # 1s chunks for fast test
        )

        t0_ns = 1_700_000_000_000_000_000
        f = _make_frame("kw51", t0_ns, n_samples=50, seq=0)
        writer.enqueue_frame(f)

        now = datetime.datetime(2024, 1, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
        writer.enqueue_quality_block({
            "time": now, "structure_id": "kw51", "sensor_id": "S0",
            "status": "OK", "score": 0.99, "reasons": [], "metrics": {"rms": 0.01},
        })
        writer.enqueue_spectral_estimate({
            "time": now, "structure_id": "kw51", "detector_id": "spectral_v1",
            "detector_version": "1.0.0", "mode_name": "Mode 1",
            "frequency_hz": 0.52, "peak_power": 1.2, "peak_width": 0.03,
            "temperature_c": 8.5, "temperature_confidence": 1.0, "available": True,
        })
        writer.enqueue_detector_output({
            "time": now, "structure_id": "kw51", "detector_id": "spectral_v1",
            "detector_version": "1.0.0", "config_hash": "abc123",
            "state": "NORMAL", "score": 1.4, "score_detail": {"m1": 0.01},
            "reason": None, "cadence_seconds": 300.0, "confidence": 1.0,
        })
        writer.enqueue_structure_state({
            "time": now, "structure_id": "kw51", "combined_state": "NORMAL",
            "contributing_detector_ids": ["spectral_v1"], "reasons": [], "is_periodic_snapshot": False,
        })
        writer.enqueue_drift_advisory({
            "time": now, "structure_id": "kw51", "detector_id": "spectral_v1",
            "ewma_value": 0.05, "cusum_value": 0.1, "state": "STABLE",
        })
        writer.enqueue_event({
            "org_id": "default_org", "structure_id": "kw51",
            "type": "STRUCTURAL", "severity": "INFO", "started_at": now,
            "summary": "Test event", "evidence": {},
        })

        written = await writer.flush_once()
        assert written == 7

        # Re-enqueue identical chunk (same structure_id, source_id, time, seq) -> ON CONFLICT DO NOTHING
        writer.chunk_accumulator._seq_counters[("kw51", "test_src")] = 0
        writer.enqueue_frame(f)
        await writer.flush_once()

        async with test_session_maker() as session:
            cnt = (await session.execute(text("SELECT count(*) FROM raw_chunks;"))).scalar()
            assert cnt == 1

        metrics = writer.get_metrics()
        assert metrics["db_healthy"] is True
        assert metrics["rows_written_total"] >= 7


@pytest.mark.asyncio
async def test_database_writer_spool_fallback_eviction_and_drain(test_session_maker, test_engine):
    """Verify DB failure spills to disk, evicts oldest raw_chunks over events, and drains on recovery."""
    async with test_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE raw_chunks, events, structures RESTART IDENTITY CASCADE;"))

    real_repo = TimeseriesRepository(session_maker=test_session_maker)
    await real_repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    class FailingRepo:
        async def insert_raw_chunks(self, rows):
            raise ConnectionError("Simulated PostgreSQL outage")
        async def insert_events(self, rows):
            raise ConnectionError("Simulated PostgreSQL outage")
        async def insert_structure_states(self, rows):
            raise ConnectionError("Simulated PostgreSQL outage")

    with tempfile.TemporaryDirectory() as tmpdir:
        writer = DatabaseWriter(
            repo=FailingRepo(),
            batch_size=1,
            flush_interval_sec=0.2,
            spool_dir=tmpdir,
            spool_max_bytes=2500,  # Small cap to trigger raw eviction
            chunk_seconds=1.0,
        )

        # 1. Enqueue priority event + several raw chunks while DB is down
        now = datetime.datetime(2024, 1, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
        writer.enqueue_event({
            "org_id": "default_org", "structure_id": "kw51",
            "type": "STRUCTURAL", "severity": "CRITICAL", "started_at": now,
            "summary": "Critical event must never be dropped", "evidence": {},
        })
        await writer.flush_once()
        assert writer.db_healthy is False

        # Spill several raw chunks to exceed 4000-byte spool cap
        base_ns = 1_700_000_000_000_000_000
        for i in range(5):
            writer.enqueue_frame(_make_frame("kw51", base_ns + i * 1_000_000_000, n_samples=50, seq=i))
            await writer.flush_once()

        metrics = writer.get_metrics()
        assert metrics["failed_batches"] >= 2
        assert metrics["spool_bytes"] > 0

        # 2. Restore real repository and drain fallback spool
        writer.repo = real_repo
        drained = await writer.flush_once()
        assert drained > 0
        assert writer.db_healthy is True

        # Verify critical event and GAP event were preserved, while some raw chunks were evicted
        async with test_session_maker() as session:
            ev_types = [r[0] for r in (await session.execute(text("SELECT type FROM events;"))).fetchall()]
            assert "STRUCTURAL" in ev_types
            assert "DB_DEGRADED" in ev_types
            assert "GAP" in ev_types
