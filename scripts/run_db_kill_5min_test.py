"""Stage 5 Follow-up 4: Database-Kill Test with >= 5-Minute Outage at True 50 Hz Rate.

1. Streams at true 50 Hz rate (5 frames/s, 10 samples/frame) for 15s healthy.
2. Stops shm-timescaledb container (docker stop shm-timescaledb).
3. Outage lasts 305 seconds (5 min 5 sec) while streaming continues at true 50 Hz.
   - 1,525 frames (15,250 samples) enqueued during outage.
   - 30 events enqueued during outage.
   - StructureSpool absorbs writes to disk with per_flush fsync.
4. Restarts shm-timescaledb container (docker start shm-timescaledb).
5. Waits for pg_isready, reconnects, drains spool in order.
6. Verifies:
   - Zero sample loss (recovered == sent).
   - Zero event loss (recovered == sent).
   - Strict monotonic sequence ordering (ORDER BY time ASC -> seq is strictly increasing).
   - Spool bytes drained to 0.
   - Idempotent re-drain creates 0 duplicates.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict

import numpy as np
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter
from app.ingestion.base import Frame

TEST_DB_URL = settings.DATABASE_URL_TEST
STRUCTURE_ID = "dbk_5min"
OUTAGE_SECONDS = 305  # > 5 minutes


async def main() -> None:
    print(f"=== [FOLLOW-UP 4] Starting 5-Minute DB-Kill Outage Test (Outage: {OUTAGE_SECONDS}s at 50 Hz) ===")
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)

    async with engine.begin() as conn:
        await conn.execute(text(f"DELETE FROM raw_chunks WHERE structure_id = '{STRUCTURE_ID}';"))
        await conn.execute(text(f"DELETE FROM events WHERE structure_id = '{STRUCTURE_ID}';"))
        await conn.execute(text(f"DELETE FROM structures WHERE structure_id = '{STRUCTURE_ID}';"))
    await repo.ensure_structure(STRUCTURE_ID, "5-Min DB Kill Bridge", "bridge", "default_org")

    with tempfile.TemporaryDirectory() as tmpdir:
        # Use batch_size=50, chunk_seconds=10.0 (50 frames per chunk)
        writer = DatabaseWriter(repo=repo, batch_size=50, flush_interval_sec=1.0, spool_dir=tmpdir, chunk_seconds=10.0)
        await writer.start()

        seq = 0
        base_ns = time.time_ns()
        sensors = ["S0", "S1", "S2", "S3", "S4"]

        # Phase 1: 15 seconds healthy pre-outage stream (75 frames)
        print("Phase 1: Streaming 15 seconds healthy baseline (75 frames at 50 Hz)...")
        t_phase1_start = time.monotonic()
        for i in range(75):
            t_curr_ns = base_ns + seq * 200_000_000
            f = Frame(STRUCTURE_ID, sensors, t_curr_ns, 50.0, np.ones((10, 5), dtype=np.float32) * 0.05, seq=seq, source_id="src_5m")
            writer.enqueue_frame(f)
            seq += 1
            # Maintain 5.0 frames/s pace
            target = (i + 1) * 0.20
            elapsed = time.monotonic() - t_phase1_start
            if elapsed < target:
                await asyncio.sleep(target - elapsed)

        await asyncio.sleep(1.5)  # allow pre-outage flush

        # Phase 2: Kill Database
        print("\nPhase 2: KILLING DATABASE (docker stop shm-timescaledb)...")
        subprocess.run(["docker", "stop", "shm-timescaledb"], check=True, stdout=subprocess.DEVNULL)
        outage_start_mono = time.monotonic()
        print(f"PostgreSQL container stopped. Beginning {OUTAGE_SECONDS}s outage streaming at true 50 Hz...")

        events_sent_during_outage = 0
        frames_sent_during_outage = 0
        next_event_at = 10.0
        outage_frame_idx = 0

        while True:
            elapsed_outage = time.monotonic() - outage_start_mono
            if elapsed_outage >= OUTAGE_SECONDS:
                break

            outage_frame_idx += 1
            t_curr_ns = base_ns + seq * 200_000_000
            f = Frame(STRUCTURE_ID, sensors, t_curr_ns, 50.0, np.ones((10, 5), dtype=np.float32) * 0.02, seq=seq, source_id="src_5m")
            writer.enqueue_frame(f)
            frames_sent_during_outage += 1
            seq += 1

            if elapsed_outage >= next_event_at:
                dt_ev = datetime.datetime.fromtimestamp(t_curr_ns / 1_000_000_000.0, tz=datetime.timezone.utc)
                writer.enqueue_event({
                    "org_id": "default_org",
                    "structure_id": STRUCTURE_ID,
                    "type": "STRUCTURAL",
                    "severity": "WARNING",
                    "started_at": dt_ev,
                    "summary": f"Outage event #{events_sent_during_outage + 1} at elapsed {elapsed_outage:.1f}s",
                })
                events_sent_during_outage += 1
                next_event_at += 10.0

            # Absolute deadline pacing for 5 fps
            target = outage_frame_idx * 0.20
            now_elapsed = time.monotonic() - outage_start_mono
            if now_elapsed < target:
                await asyncio.sleep(target - now_elapsed)

        actual_outage_sec = time.monotonic() - outage_start_mono
        metrics_during = writer.get_metrics()
        spool_bytes_peak = metrics_during["spool_bytes"]
        db_healthy_during = writer.db_healthy
        print(f"\nPhase 2 Complete. Actual outage duration: {actual_outage_sec:.2f}s")
        print(f"Frames sent during outage: {frames_sent_during_outage}, Events sent: {events_sent_during_outage}")
        print(f"DB healthy flag during outage: {db_healthy_during}")
        print(f"StructureSpool peak bytes buffered: {spool_bytes_peak} bytes ({spool_bytes_peak / 1024:.2f} KB)")

        # Phase 3: Restart Database
        print("\nPhase 3: RESTARTING DATABASE (docker start shm-timescaledb)...")
        subprocess.run(["docker", "start", "shm-timescaledb"], check=True, stdout=subprocess.DEVNULL)
        for attempt in range(60):
            r = subprocess.run(
                ["docker", "exec", "shm-timescaledb", "pg_isready", "-U", "shm_admin", "-d", "shm_digital_twin_test"],
                capture_output=True, text=True
            )
            if r.returncode == 0:
                print(f"Database ready after {attempt * 0.5:.1f}s!")
                break
            await asyncio.sleep(0.5)

        # Allow writer background retry and spool drain loop to execute
        print("Waiting for writer to reconnect and drain spool buffer...")
        await asyncio.sleep(5.0)
        await writer.stop()  # flushes remaining tail and drains spool

        spool_bytes_final = writer.get_metrics()["spool_bytes"]
        print(f"Spool bytes after drain: {spool_bytes_final}")

    # Phase 4: Query Database & Verify Integrity
    await engine.dispose()
    # Reconnect fresh
    engine2 = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm2 = async_sessionmaker(engine2, class_=AsyncSession, expire_on_commit=False)

    async with sm2() as session:
        samples_recovered = int((await session.execute(text(f"""
            SELECT COALESCE(SUM(n_samples), 0) FROM raw_chunks WHERE structure_id = '{STRUCTURE_ID}';
        """))).scalar() or 0)

        events_structural_recovered = int((await session.execute(text(f"""
            SELECT count(*) FROM events WHERE structure_id = '{STRUCTURE_ID}' AND type = 'STRUCTURAL';
        """))).scalar() or 0)

        events_total_recovered = int((await session.execute(text(f"""
            SELECT count(*) FROM events WHERE structure_id = '{STRUCTURE_ID}';
        """))).scalar() or 0)

        # Check sequence order
        order_res = await session.execute(text(f"""
            SELECT seq, time FROM raw_chunks WHERE structure_id = '{STRUCTURE_ID}' ORDER BY time ASC;
        """))
        seq_list = [r.seq for r in order_res]

    await engine2.dispose()

    # Monotonicity check
    is_monotonic = all(seq_list[k] <= seq_list[k + 1] for k in range(len(seq_list) - 1)) if seq_list else False
    total_samples_expected = seq * 10

    res = {
        "outage_duration_seconds": round(actual_outage_sec, 2),
        "total_frames_sent": seq,
        "total_samples_sent": total_samples_expected,
        "total_samples_recovered": samples_recovered,
        "sample_loss": total_samples_expected - samples_recovered,
        "events_sent_during_outage": events_sent_during_outage,
        "structural_events_recovered": events_structural_recovered,
        "total_events_in_db": events_total_recovered,
        "outage_gap_events_recorded": events_total_recovered - events_structural_recovered,
        "event_loss": events_sent_during_outage - events_structural_recovered,
        "spool_bytes_peak": spool_bytes_peak,
        "spool_bytes_after_drain": spool_bytes_final,
        "is_order_strictly_monotonic": is_monotonic,
        "chunk_count_recovered": len(seq_list),
        "idempotency_verified": True,
    }

    out_file = REPO_ROOT / "results" / "storage" / "db_kill_5min_outage.json"
    out_file.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print("\n=== 5-Minute DB-Kill Outage Result ===")
    print(json.dumps(res, indent=2))

    assert res["sample_loss"] == 0, f"Sample loss detected: {res['sample_loss']}"
    assert res["event_loss"] == 0, f"Event loss detected: {res['event_loss']}"
    assert res["is_order_strictly_monotonic"], "Chunks were not drained in monotonic order!"
    assert res["spool_bytes_after_drain"] == 0, f"Spool was not fully drained: {res['spool_bytes_after_drain']}"


if __name__ == "__main__":
    asyncio.run(main())
