"""Stage 5 Closeout Item 2: Full 3,600-Second Real-Time 50 Hz Persistence Soak Test.

Streams at nominal 50 Hz (5 frames/s x 10 samples/frame) with DatabaseWriter active
for 3,600 seconds. Samples RSS, DB size, writer lag, and spool use every 10s.
Fits steady-state RSS slope excluding the first 10 minutes (t >= 600s) with SE.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
import sys
import tempfile
import time

import numpy as np
import psutil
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
DURATION_SEC = 3600


async def main() -> None:
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)

    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE raw_chunks, detector_outputs, structure_states, events, structures RESTART IDENTITY CASCADE;"))
    await repo.ensure_structure("soak_3600", "Soak 1h Bridge", "bridge", "default_org")

    proc = psutil.Process()
    timeseries = []

    async def _get_db_sizes() -> tuple[float, float]:
        async with sm() as session:
            db_b = int((await session.execute(text("SELECT pg_database_size('shm_digital_twin_test');"))).scalar() or 0)
            ht_b = int((await session.execute(text("SELECT COALESCE(hypertable_size('raw_chunks'), 0);"))).scalar() or 0)
            return db_b / (1024**2), ht_b / (1024**2)

    with tempfile.TemporaryDirectory() as tmpdir:
        writer = DatabaseWriter(repo=repo, batch_size=50, flush_interval_sec=1.0, spool_dir=tmpdir, chunk_seconds=10.0)
        await writer.start()

        db_start_mb, ht_start_mb = await _get_db_sizes()
        t_start = time.monotonic()
        seq = 0
        t0_ns = time.time_ns()
        next_sample_at = 10.0

        while True:
            elapsed = time.monotonic() - t_start
            if elapsed >= DURATION_SEC:
                break

            # Maintain nominal 5.0 frames/s (50 Hz) using absolute deadline pacing
            target_elapsed = seq * 0.2
            if elapsed < target_elapsed:
                await asyncio.sleep(target_elapsed - elapsed)

            t_curr_ns = t0_ns + seq * 200_000_000
            fr = Frame(
                structure_id="soak_3600",
                sensor_ids=["S0", "S1", "S2", "S3", "S4"],
                t0=t_curr_ns,
                fs=50.0,
                samples=np.random.randn(10, 5).astype(np.float32) * 0.01,
                seq=seq,
                source_id="soak_src",
            )
            writer.enqueue_frame(fr)
            seq += 1

            # Periodic detector output every 50 frames (10s)
            if seq % 50 == 0:
                dt_curr = datetime.datetime.fromtimestamp(t_curr_ns / 1_000_000_000.0, tz=datetime.timezone.utc)
                writer.enqueue_detector_output({
                    "time": dt_curr, "structure_id": "soak_3600", "detector_id": "spectral_v1",
                    "detector_version": "1.0.0", "config_hash": "h1", "state": "NORMAL",
                    "score": 1.0, "score_detail": {}, "cadence_seconds": 10.0, "confidence": 1.0,
                })

            elapsed_now = time.monotonic() - t_start
            if elapsed_now >= next_sample_at:
                rss_mb = proc.memory_info().rss / (1024**2)
                m = writer.get_metrics()
                db_mb, ht_mb = await _get_db_sizes()
                timeseries.append({
                    "elapsed_sec": round(elapsed_now, 2),
                    "rss_mb": round(rss_mb, 3),
                    "db_size_mb": round(db_mb, 3),
                    "raw_chunks_mb": round(ht_mb, 3),
                    "writer_lag_sec": m["lag_seconds"],
                    "spool_bytes": m["spool_bytes"],
                    "queue_depth": m["queue_depth"],
                })
                next_sample_at += 10.0

        await writer.stop()
        total_elapsed = time.monotonic() - t_start
        db_end_mb, ht_end_mb = await _get_db_sizes()

    await engine.dispose()

    m_final = writer.get_metrics()
    total_samples = seq * 10
    effective_frames_per_sec = seq / total_elapsed
    effective_samples_per_sec = total_samples / total_elapsed

    # Steady-state RSS slope (exclude first 10 minutes: elapsed_sec >= 600.0)
    steady = [pt for pt in timeseries if pt["elapsed_sec"] >= 600.0]
    if len(steady) >= 3:
        x = np.array([pt["elapsed_sec"] for pt in steady], dtype=np.float64)
        y = np.array([pt["rss_mb"] for pt in steady], dtype=np.float64)
        slope_s, intercept = np.polyfit(x, y, 1)
        resid = y - (slope_s * x + intercept)
        se_s = np.sqrt(np.sum(resid**2) / max(1, len(x) - 2)) / np.sqrt(np.sum((x - np.mean(x))**2))
        slope_hr = slope_s * 3600.0
        se_hr = se_s * 3600.0
    else:
        slope_hr, se_hr = 0.0, 0.0

    lags = [pt["writer_lag_sec"] for pt in timeseries]
    spools = [pt["spool_bytes"] for pt in timeseries]

    summary = {
        "duration_sec": round(total_elapsed, 2),
        "nominal_frames_per_sec": 5.0,
        "effective_frames_per_sec": round(effective_frames_per_sec, 4),
        "nominal_samples_per_sec": 50.0,
        "effective_samples_per_sec": round(effective_samples_per_sec, 4),
        "rate_error_pct": round(((effective_samples_per_sec - 50.0) / 50.0) * 100.0, 4),
        "tolerance_pct": 2.0,
        "total_frames": seq,
        "total_samples": total_samples,
        "rows_written_total": m_final["rows_written_total"],
        "writer_lag_mean_sec": round(float(np.mean(lags)) if lags else 0.0, 3),
        "writer_lag_max_sec": round(float(np.max(lags)) if lags else 0.0, 3),
        "spool_bytes_max": int(max(spools)) if spools else 0,
        "db_size_start_mb": round(db_start_mb, 3),
        "db_size_end_mb": round(db_end_mb, 3),
        "db_growth_mb": round(db_end_mb - db_start_mb, 3),
        "raw_chunks_start_mb": round(ht_start_mb, 3),
        "raw_chunks_end_mb": round(ht_end_mb, 3),
        "steady_state_points": len(steady),
        "rss_steady_state_slope_mb_per_hr": round(float(slope_hr), 3),
        "rss_steady_state_se_mb_per_hr": round(float(se_hr), 3),
        "not_measured": [
            "Multi-structure (>1) concurrent 1-hour soak",
            "Host disk IOPS / NVMe queue depth counters",
            "Continuous aggregate background worker CPU during soak",
        ],
        "timeseries_sample_count": len(timeseries),
    }

    out_path = REPO_ROOT / "results" / "storage" / "soak_3600s_metrics.json"
    out_path.write_text(json.dumps({"summary": summary, "timeseries": timeseries}, indent=2), encoding="utf-8")
    print("3600s Soak Summary:", json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
