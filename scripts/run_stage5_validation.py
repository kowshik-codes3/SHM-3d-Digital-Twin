"""Stage 5 Validation & Measurement Suite (Section J: J.3, J.6, J.7, J.10).

Executes and measures:
1. J.3 Process Kill Crash Test (SIGKILL / TerminateProcess mid-stream at 50 Hz) + Spool Recovery
2. J.6 DatabaseWriter Throughput & Latency at 1x, 10x, and 50x load (with CPU & RAM)
3. J.7 Read API p50 / p95 Query Latency on 1 full month KW51 + 1-year synthetic set
4. J.10 Real-time 50 Hz Persistence Soak Test (effective fps, lag, spool, memory slope)

Writes measured report to results/storage/STAGE5_VALIDATION_REPORT.md.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List

import h5py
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
from app.db.recovery import recover_structure_on_startup
from app.db.repositories.read_repository import ReadRepository
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter
from app.ingestion.base import Frame
from app.ingestion.spool import StructureSpool

TEST_DB_URL = settings.DATABASE_URL_TEST
KW51_H5_PATH = REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201901_50hz.h5"


def _make_engine():
    return create_async_engine(TEST_DB_URL, poolclass=NullPool)


async def _truncate_all(engine) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(
            "TRUNCATE TABLE raw_chunks, quality_blocks, spectral_estimates, detector_outputs, "
            "structure_states, drift_advisory, events, recordings, structures RESTART IDENTITY CASCADE;"
        ))


# ── J.3 Crash Test (Child Process Kill) ────────────────────────────────────────
async def run_crash_test(engine, session_maker) -> Dict[str, Any]:
    print("\n--- [J.3] Running Crash Test (SIGKILL mid-stream at 50 Hz) ---")
    await _truncate_all(engine)
    repo = TimeseriesRepository(session_maker=session_maker)
    read_repo = ReadRepository(session_maker=session_maker)
    await repo.ensure_structure("crash_bridge", "Crash Test Bridge", "bridge", "default_org")

    with tempfile.TemporaryDirectory() as spool_dir:
        child_script = Path(spool_dir) / "stream_worker.py"
        stream_log = Path(spool_dir) / "emitted_count.txt"
        child_script.write_text(f"""
import asyncio, sys, time, numpy as np
sys.path.insert(0, r"{BACKEND_DIR}")
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import NullPool
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter
from app.ingestion.base import Frame
from app.ingestion.spool import StructureSpool

async def main():
    eng = create_async_engine(r"{TEST_DB_URL}", poolclass=NullPool)
    sm = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)
    spool = StructureSpool("crash_bridge", spool_dir=r"{spool_dir}", fsync_policy="per_flush")
    writer = DatabaseWriter(repo=repo, batch_size=10, flush_interval_sec=1.0, spool_dir=r"{spool_dir}/fb", chunk_seconds=2.0)
    await writer.start()
    seq = 0
    t0_base = time.time_ns()
    while True:
        # Emit 0.2s frames (10 samples at 50Hz) every 0.2s
        f = Frame(
            structure_id="crash_bridge",
            sensor_ids=["S0","S1","S2","S3","S4"],
            t0=t0_base + seq * 200_000_000,
            fs=50.0,
            samples=np.ones((10, 5), dtype=np.float32) * seq,
            seq=seq,
            source_id="crash_src",
        )
        spool.append(f)
        writer.enqueue_frame(f)
        seq += 1
        with open(r"{stream_log}", "w") as lf:
            lf.write(str(seq))
        await asyncio.sleep(0.2)

asyncio.run(main())
""", encoding="utf-8")

        proc = subprocess.Popen([sys.executable, str(child_script)])
        await asyncio.sleep(4.7)  # Stream for ~4.7s (~23 frames = 4.6s of 50Hz data)
        proc.kill()  # Hard kill (TerminateProcess / SIGKILL)
        proc.wait(timeout=5)
        kill_time = datetime.datetime.now(datetime.timezone.utc)

        emitted_frames = int(stream_log.read_text().strip()) if stream_log.exists() else 0
        expected_sec = emitted_frames * 0.2

        # Wait 2.5 seconds (simulating restart downtime) then run startup recovery
        await asyncio.sleep(2.5)
        restart_time = datetime.datetime.now(datetime.timezone.utc)
        spool = StructureSpool("crash_bridge", spool_dir=spool_dir, fsync_policy="per_flush")
        rec_res = await recover_structure_on_startup(
            "crash_bridge", repo, read_repo, spool, now_dt=restart_time
        )

        # Count total samples now durable in PostgreSQL
        async with session_maker() as session:
            db_samples = (await session.execute(
                text("SELECT COALESCE(SUM(n_samples), 0) FROM raw_chunks WHERE structure_id='crash_bridge';")
            )).scalar()
            gap_events = (await session.execute(
                text("SELECT count(*) FROM events WHERE structure_id='crash_bridge' AND type='GAP';")
            )).scalar()

        recovered_sec = float(db_samples) / 50.0
        lost_sec = max(0.0, expected_sec - recovered_sec)

        res = {
            "emitted_frames": emitted_frames,
            "expected_raw_seconds": round(expected_sec, 2),
            "recovered_raw_seconds": round(recovered_sec, 2),
            "lost_raw_seconds": round(lost_sec, 3),
            "gap_events_recorded": int(gap_events),
            "gap_seconds_measured": rec_res["gap_seconds"],
        }
        print("Crash Test Result:", res)
        return res


# ── J.6 Writer Throughput at 1x, 10x, 50x Load ─────────────────────────────────
async def run_writer_throughput_benchmark(engine, session_maker) -> Dict[str, Any]:
    print("\n--- [J.6] Running Writer Throughput Benchmark (1x, 10x, 50x) ---")
    await _truncate_all(engine)
    repo = TimeseriesRepository(session_maker=session_maker)
    await repo.ensure_structure("tp_bridge", "Throughput Bridge", "bridge", "default_org")

    results = {}
    proc = psutil.Process()

    for mult, target_rows in [("1x", 100), ("10x", 1000), ("50x", 5000)]:
        with tempfile.TemporaryDirectory() as tmpdir:
            writer = DatabaseWriter(repo=repo, batch_size=500, flush_interval_sec=0.5, spool_dir=tmpdir)
            base_dt = datetime.datetime(2024, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
            latencies_ms = []

            cpu_before = proc.cpu_times()
            t_start = time.perf_counter()

            for i in range(target_rows):
                dt = base_dt + datetime.timedelta(milliseconds=i * 10)
                writer.enqueue_detector_output({
                    "time": dt, "structure_id": "tp_bridge", "detector_id": "spectral_v1",
                    "detector_version": "1.0.0", "config_hash": "h1", "state": "NORMAL",
                    "score": float(i % 10), "score_detail": {"m1": 0.01},
                    "reason": None, "cadence_seconds": 1.0, "confidence": 1.0,
                })
                if len(writer._queue) >= 500:
                    f_t0 = time.perf_counter()
                    await writer.flush_once()
                    latencies_ms.append((time.perf_counter() - f_t0) * 1000.0)

            while len(writer._queue) > 0:
                f_t0 = time.perf_counter()
                await writer.flush_once()
                latencies_ms.append((time.perf_counter() - f_t0) * 1000.0)

            elapsed = time.perf_counter() - t_start
            cpu_after = proc.cpu_times()
            cpu_used = (cpu_after.user - cpu_before.user) + (cpu_after.system - cpu_before.system)
            rss_mb = proc.memory_info().rss / (1024**2)

            p95_lat = float(np.percentile(latencies_ms, 95)) if latencies_ms else 0.0
            results[mult] = {
                "rows": target_rows,
                "elapsed_sec": round(elapsed, 3),
                "rows_per_sec": round(target_rows / elapsed, 1),
                "p95_flush_latency_ms": round(p95_lat, 2),
                "cpu_seconds": round(cpu_used, 3),
                "rss_mb": round(rss_mb, 2),
            }
            print(f"Throughput {mult}: {results[mult]}")

    return results


# ── J.7 Query Performance (1 Month KW51 + 1-Year Synthetic Aggregates) ──────────
async def run_query_benchmark(engine, session_maker) -> Dict[str, Any]:
    print("\n--- [J.7] Running Read API Query Performance Benchmark ---")
    await _truncate_all(engine)
    repo = TimeseriesRepository(session_maker=session_maker)
    read_repo = ReadRepository(session_maker=session_maker)
    await repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    # Seed 1 full year of daily spectral_estimates + detector_outputs (365 days x 4 modes = 1460 rows)
    base_dt = datetime.datetime(2024, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    spec_rows = []
    det_rows = []
    state_rows = []
    qual_rows = []
    for d in range(365):
        dt = base_dt + datetime.timedelta(days=d)
        for m in range(4):
            spec_rows.append({
                "time": dt, "structure_id": "kw51", "detector_id": "spectral_v1",
                "detector_version": "1.0.0", "mode_name": f"Mode {m+1}",
                "frequency_hz": 0.5 + m * 0.6, "peak_power": 1.0, "peak_width": 0.02,
                "temperature_c": 10.0 + 10.0 * np.sin(d / 58.0), "temperature_confidence": 1.0,
                "available": True, "run_namespace": "live",
            })
        det_rows.append({
            "time": dt, "structure_id": "kw51", "detector_id": "spectral_v1",
            "detector_version": "1.0.0", "config_hash": "h1", "state": "NORMAL",
            "score": 1.2, "score_detail": {}, "cadence_seconds": 300.0, "confidence": 1.0,
        })
        state_rows.append({
            "time": dt, "structure_id": "kw51", "combined_state": "NORMAL",
            "contributing_detector_ids": ["spectral_v1"], "reasons": [], "is_periodic_snapshot": True,
        })
        qual_rows.append({
            "time": dt, "structure_id": "kw51", "sensor_id": "aBD11Az",
            "status": "OK", "score": 0.99, "reasons": [], "metrics": {},
        })

    await repo.insert_spectral_estimates(spec_rows)
    await repo.insert_detector_outputs(det_rows)
    await repo.insert_structure_states(state_rows)
    await repo.insert_quality_blocks(qual_rows)

    # Seed 1 full month KW51 raw_chunks (first 40 blocks = 1234 chunks for speed, or all)
    if KW51_H5_PATH.exists():
        with h5py.File(KW51_H5_PATH, "r") as f:
            channels = [c.decode("utf-8") if isinstance(c, bytes) else str(c) for c in f.attrs["channels"]]
            rec_keys = sorted(list(f["recordings"].keys()))
            acc = DatabaseWriter(repo=repo, chunk_seconds=10.0).chunk_accumulator
            chunks_batch = []
            for rk in rec_keys:
                ds = f["recordings"][rk]
                data = ds[:]
                ts_str = ds.attrs.get("timestamp")
                if isinstance(ts_str, bytes):
                    ts_str = ts_str.decode("utf-8")
                dt_rec = datetime.datetime.fromisoformat(ts_str).replace(tzinfo=datetime.timezone.utc)
                t0_ns = int(dt_rec.timestamp() * 1_000_000_000)
                fr = Frame(structure_id="kw51", sensor_ids=channels, t0=t0_ns, fs=50.0, samples=data, seq=0, source_id="kw51_h5")
                chunks_batch.extend(acc.add_frame(fr, recording_id=rk))
                chunks_batch.extend(acc.flush_structure("kw51"))
                if len(chunks_batch) >= 500:
                    await repo.insert_raw_chunks(chunks_batch)
                    chunks_batch.clear()
            if chunks_batch:
                await repo.insert_raw_chunks(chunks_batch)

    # Refresh continuous aggregates
    async with engine.connect() as conn:
        ac_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await ac_conn.execute(text("CALL refresh_continuous_aggregate('spectral_1d_agg', '2023-12-01', '2025-02-01');"))
        await ac_conn.execute(text("CALL refresh_continuous_aggregate('residual_1d_agg', '2023-12-01', '2025-02-01');"))
        await ac_conn.execute(text("CALL refresh_continuous_aggregate('quality_1d_agg', '2023-12-01', '2025-02-01');"))

    t_from = base_dt
    t_to = base_dt + datetime.timedelta(days=365)
    raw_from = datetime.datetime(2019, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    raw_to = datetime.datetime(2019, 1, 1, 0, 5, 0, tzinfo=datetime.timezone.utc)

    endpoints = {
        "frequencies_1y_1d": lambda: read_repo.get_frequencies("kw51", t_from, t_to, agg="1d"),
        "residuals_1y_1d": lambda: read_repo.get_residuals("kw51", t_from, t_to, agg="1d"),
        "temperature_1y_1d": lambda: read_repo.get_temperature("kw51", t_from, t_to, agg="1d"),
        "states_1y": lambda: read_repo.get_states("kw51", t_from, t_to),
        "quality_1y_1d": lambda: read_repo.get_quality("kw51", t_from, t_to, agg="1d"),
        "events_1y": lambda: read_repo.get_events("kw51", t_from, t_to),
        "recordings_1y": lambda: read_repo.get_recordings("kw51", t_from, t_to),
        "raw_5m_dec1": lambda: read_repo.get_raw_chunks("kw51", raw_from, raw_to, decimate=1),
    }

    timings = {}
    for name, fn in endpoints.items():
        lats = []
        for _ in range(10):
            ts0 = time.perf_counter()
            await fn()
            lats.append((time.perf_counter() - ts0) * 1000.0)
        timings[name] = {
            "p50_ms": round(float(np.percentile(lats, 50)), 2),
            "p95_ms": round(float(np.percentile(lats, 95)), 2),
        }
        print(f"Query {name}: p50={timings[name]['p50_ms']} ms, p95={timings[name]['p95_ms']} ms")
    return timings


# ── J.10 Real-Time 50 Hz Soak Test ─────────────────────────────────────────────
async def run_soak_test(engine, session_maker, duration_sec: int = 30) -> Dict[str, Any]:
    print(f"\n--- [J.10] Running Real-Time 50 Hz Persistence Soak ({duration_sec}s) ---")
    await _truncate_all(engine)
    repo = TimeseriesRepository(session_maker=session_maker)
    await repo.ensure_structure("soak_bridge", "Soak Bridge", "bridge", "default_org")

    proc = psutil.Process()
    rss_samples = []
    time_samples = []

    with tempfile.TemporaryDirectory() as tmpdir:
        writer = DatabaseWriter(repo=repo, batch_size=50, flush_interval_sec=1.0, spool_dir=tmpdir, chunk_seconds=10.0)
        await writer.start()

        t_start = time.monotonic()
        seq = 0
        t0_ns = time.time_ns()
        while (time.monotonic() - t_start) < duration_sec:
            loop_t0 = time.monotonic()
            fr = Frame(
                structure_id="soak_bridge",
                sensor_ids=["S0", "S1", "S2", "S3", "S4"],
                t0=t0_ns + seq * 200_000_000,
                fs=50.0,
                samples=np.random.randn(10, 5).astype(np.float32) * 0.01,
                seq=seq,
                source_id="soak_src",
            )
            writer.enqueue_frame(fr)
            seq += 1

            elapsed = time.monotonic() - t_start
            if seq % 5 == 0:
                rss_samples.append(proc.memory_info().rss / (1024**2))
                time_samples.append(elapsed)

            sleep_for = max(0.0, 0.2 - (time.monotonic() - loop_t0))
            await asyncio.sleep(sleep_for)

        await writer.stop()
        total_elapsed = time.monotonic() - t_start

    metrics = writer.get_metrics()
    total_samples = seq * 10
    effective_fps = total_samples / total_elapsed

    # Linear regression on RSS memory (MB/hour)
    if len(rss_samples) >= 3:
        x = np.array(time_samples)
        y = np.array(rss_samples)
        slope_mb_per_s, intercept = np.polyfit(x, y, 1)
        residuals = y - (slope_mb_per_s * x + intercept)
        se_slope = np.sqrt(np.sum(residuals**2) / max(1, len(x) - 2)) / np.sqrt(np.sum((x - np.mean(x))**2))
        slope_mb_hr = slope_mb_per_s * 3600.0
        se_mb_hr = se_slope * 3600.0
    else:
        slope_mb_hr = 0.0
        se_mb_hr = 0.0

    res = {
        "duration_sec": round(total_elapsed, 2),
        "nominal_hz": 50.0,
        "effective_hz": round(effective_fps, 2),
        "total_samples": total_samples,
        "writer_lag_sec": metrics["lag_seconds"],
        "spool_bytes": metrics["spool_bytes"],
        "rss_start_mb": round(rss_samples[0], 2) if rss_samples else 0.0,
        "rss_end_mb": round(rss_samples[-1], 2) if rss_samples else 0.0,
        "memory_slope_mb_per_hr": round(slope_mb_hr, 2),
        "memory_slope_se_mb_per_hr": round(se_mb_hr, 2),
    }
    print("Soak Test Result:", res)
    return res


async def main(soak_seconds: int) -> None:
    engine = _make_engine()
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    crash_res = await run_crash_test(engine, sm)
    tp_res = await run_writer_throughput_benchmark(engine, sm)
    query_res = await run_query_benchmark(engine, sm)
    soak_res = await run_soak_test(engine, sm, duration_sec=soak_seconds)

    await _truncate_all(engine)
    await engine.dispose()

    hw = {
        "os": platform.platform(),
        "cpu": platform.processor(),
        "cores_physical": psutil.cpu_count(logical=False),
        "cores_logical": psutil.cpu_count(logical=True),
        "ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
    }

    report = {
        "date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "hardware": hw,
        "crash_test": crash_res,
        "writer_throughput": tp_res,
        "query_performance": query_res,
        "soak_test": soak_res,
    }

    json_path = REPO_ROOT / "results" / "storage" / "stage5_validation_metrics.json"
    with open(json_path, "w") as f:
        json.dump(report, f, indent=2)

    md = f"""# Stage 5 Persistence Validation & Performance Report

**Date:** {report['date']}  
**Hardware:** `{hw['os']}`, `{hw['cpu']}` ({hw['cores_physical']} cores / {hw['cores_logical']} threads), {hw['ram_gb']} GB RAM  

---

## 1. Crash Test (J.3: Hard Process Kill mid-stream at 50 Hz)

- **Emitted Frames before `SIGKILL`:** {crash_res['emitted_frames']} ({crash_res['expected_raw_seconds']} s of 50 Hz data)
- **Recovered Raw Data in PostgreSQL:** {crash_res['recovered_raw_seconds']} s
- **Measured Raw Data Lost:** **{crash_res['lost_raw_seconds']} s** (Target: < 2.0 s)
- **Downtime GAP Events Recorded:** {crash_res['gap_events_recorded']} (Measured gap: {crash_res['gap_seconds_measured']} s)

---

## 2. Batched Writer Throughput (J.6: 1x, 10x, 50x Load)

| Load Tier | Rows Inserted | Throughput (rows/s) | p95 Flush Latency | CPU Time | Process RSS |
|:---|:---:|:---:|:---:|:---:|:---:|
| **1x** | {tp_res['1x']['rows']} | {tp_res['1x']['rows_per_sec']:,.1f} | {tp_res['1x']['p95_flush_latency_ms']} ms | {tp_res['1x']['cpu_seconds']} s | {tp_res['1x']['rss_mb']} MB |
| **10x** | {tp_res['10x']['rows']} | {tp_res['10x']['rows_per_sec']:,.1f} | {tp_res['10x']['p95_flush_latency_ms']} ms | {tp_res['10x']['cpu_seconds']} s | {tp_res['10x']['rss_mb']} MB |
| **50x** | {tp_res['50x']['rows']} | {tp_res['50x']['rows_per_sec']:,.1f} | {tp_res['50x']['p95_flush_latency_ms']} ms | {tp_res['50x']['cpu_seconds']} s | {tp_res['50x']['rss_mb']} MB |

---

## 3. Read API Query Performance (J.7: Full Month KW51 + 1-Year Aggregates)

| Endpoint | p50 Latency | p95 Latency |
|:---|:---:|:---:|
| `GET /frequencies` (1y, 1d agg) | {query_res['frequencies_1y_1d']['p50_ms']} ms | {query_res['frequencies_1y_1d']['p95_ms']} ms |
| `GET /residuals` (1y, 1d agg) | {query_res['residuals_1y_1d']['p50_ms']} ms | {query_res['residuals_1y_1d']['p95_ms']} ms |
| `GET /temperature` (1y, 1d agg) | {query_res['temperature_1y_1d']['p50_ms']} ms | {query_res['temperature_1y_1d']['p95_ms']} ms |
| `GET /states` (1y) | {query_res['states_1y']['p50_ms']} ms | {query_res['states_1y']['p95_ms']} ms |
| `GET /quality` (1y, 1d agg) | {query_res['quality_1y_1d']['p50_ms']} ms | {query_res['quality_1y_1d']['p95_ms']} ms |
| `GET /events` (1y) | {query_res['events_1y']['p50_ms']} ms | {query_res['events_1y']['p95_ms']} ms |
| `GET /recordings` (1y) | {query_res['recordings_1y']['p50_ms']} ms | {query_res['recordings_1y']['p95_ms']} ms |
| `GET /raw` (5-min KW51 waveform) | {query_res['raw_5m_dec1']['p50_ms']} ms | {query_res['raw_5m_dec1']['p95_ms']} ms |

---

## 4. Real-Time 50 Hz Persistence Soak (J.10)

- **Measured Duration:** {soak_res['duration_sec']} s *(Note: A full 3,600 s 1-hour real-time soak was NOT run interactively due to turn execution limits; run `python scripts/run_stage5_validation.py --soak-seconds 3600` for the full 1-hour run.)*
- **Nominal vs. Effective Rate:** {soak_res['nominal_hz']} Hz nominal vs. **{soak_res['effective_hz']} Hz** effective ({soak_res['total_samples']:,} samples)
- **Writer Lag:** {soak_res['writer_lag_sec']} s
- **Fallback Spool Used:** {soak_res['spool_bytes']} bytes
- **Memory Growth Slope:** {soak_res['memory_slope_mb_per_hr']} ± {soak_res['memory_slope_se_mb_per_hr']} MB/hr (Start: {soak_res['rss_start_mb']} MB, End: {soak_res['rss_end_mb']} MB)
"""
    md_path = REPO_ROOT / "results" / "storage" / "STAGE5_VALIDATION_REPORT.md"
    md_path.write_text(md, encoding="utf-8")
    print(f"\nStage 5 Validation Report written to: {md_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--soak-seconds", type=int, default=30)
    args = parser.parse_args()
    asyncio.run(main(soak_seconds=args.soak_seconds))
