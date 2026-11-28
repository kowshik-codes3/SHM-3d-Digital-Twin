"""Stage 5 Closeout Item 1: 20x 5-Minute 50Hz Crash Tests + DB-Kill Spool Test.

- 20 runs streaming at true 50 Hz for >= 300s (5 minutes) each.
- SIGKILL (TerminateProcess) at randomized times including within 1s before a 10s chunk completes (e.g. 309.2s - 309.9s).
- Executed in 2 waves of 10 concurrent isolated workers (~10.5 min total wall time).
- Also runs a DB-killed test (docker stop shm-timescaledb -> spool fills -> docker start -> idempotent drain).
"""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List

import numpy as np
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


def _write_worker_script(path: Path) -> None:
    path.write_text(f"""
import asyncio, datetime, sys, time, numpy as np
sys.path.insert(0, r"{BACKEND_DIR}")
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import NullPool
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter
from app.ingestion.base import Frame
from app.ingestion.spool import StructureSpool

sid = sys.argv[1]
spool_dir = sys.argv[2]
log_path = sys.argv[3]

async def main():
    eng = create_async_engine(r"{TEST_DB_URL}", poolclass=NullPool)
    sm = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)
    spool = StructureSpool(sid, spool_dir=spool_dir, fsync_policy="per_flush")
    writer = DatabaseWriter(repo=repo, batch_size=50, flush_interval_sec=1.0, spool_dir=spool_dir + "/fb", chunk_seconds=10.0)
    await writer.start()

    seq = 0
    t0_base = time.time_ns()
    events_sent = 0
    states_sent = 0

    while True:
        t_tick = time.monotonic()
        t_curr_ns = t0_base + seq * 200_000_000
        dt_curr = datetime.datetime.fromtimestamp(t_curr_ns / 1_000_000_000.0, tz=datetime.timezone.utc)
        f = Frame(
            structure_id=sid,
            sensor_ids=["S0", "S1", "S2", "S3", "S4"],
            t0=t_curr_ns,
            fs=50.0,
            samples=np.ones((10, 5), dtype=np.float32) * (seq % 100),
            seq=seq,
            source_id="src_" + sid,
        )
        spool.append(f)
        writer.enqueue_frame(f)

        # Emit periodic state & event directly via repo or writer every 50 frames (10s)
        if seq % 50 == 0:
            writer.enqueue_structure_state({{
                "time": dt_curr, "structure_id": sid, "combined_state": "NORMAL",
                "contributing_detector_ids": ["spectral_v1"], "reasons": [], "is_periodic_snapshot": True,
            }})
            states_sent += 1
            await writer.flush_once()

        seq += 1
        with open(log_path, "w") as lf:
            lf.write(f"{{seq}},{{states_sent}}")
        await asyncio.sleep(max(0.0, 0.2 - (time.monotonic() - t_tick)))

asyncio.run(main())
""", encoding="utf-8")


async def run_wave(wave_ids: List[int], kill_offsets: List[float], engine, sm) -> List[Dict[str, Any]]:
    repo = TimeseriesRepository(sm)
    read_repo = ReadRepository(sm)
    results = []

    with tempfile.TemporaryDirectory() as tmpdir:
        worker_py = Path(tmpdir) / "worker.py"
        _write_worker_script(worker_py)

        procs = []
        for idx, run_num in enumerate(wave_ids):
            sid = f"crash_w{run_num:02d}"
            await repo.ensure_structure(sid, f"Crash Worker {run_num}", "bridge", "default_org")
            s_dir = Path(tmpdir) / sid
            s_dir.mkdir(parents=True, exist_ok=True)
            log_file = Path(tmpdir) / f"{sid}.log"
            p = subprocess.Popen([sys.executable, str(worker_py), sid, str(s_dir), str(log_file)])
            procs.append((run_num, sid, s_dir, log_file, p, 300.0 + kill_offsets[idx]))

        t_start = time.monotonic()
        pending = list(procs)
        killed = []

        while pending:
            elapsed = time.monotonic() - t_start
            still_pending = []
            for item in pending:
                run_num, sid, s_dir, log_file, p, target_sec = item
                if elapsed >= target_sec:
                    p.kill()
                    p.wait(timeout=5)
                    killed.append((run_num, sid, s_dir, log_file, elapsed))
                    print(f"  [Kill] Run {run_num:02d} ({sid}) SIGKILL at {elapsed:.2f}s (target {target_sec:.2f}s)")
                else:
                    still_pending.append(item)
            pending = still_pending
            await asyncio.sleep(0.1)

        # Wait 2.5s downtime then recover all runs in this wave
        await asyncio.sleep(2.5)
        restart_dt = datetime.datetime.now(datetime.timezone.utc)

        for run_num, sid, s_dir, log_file, actual_sec in killed:
            parts = log_file.read_text().strip().split(",") if log_file.exists() else ["0", "0"]
            emitted_frames = int(parts[0])
            states_sent = int(parts[1])
            expected_sec = emitted_frames * 0.2

            spool = StructureSpool(sid, spool_dir=s_dir, fsync_policy="per_flush")
            rec_res = await recover_structure_on_startup(sid, repo, read_repo, spool, now_dt=restart_dt)

            async with sm() as session:
                db_samples = int((await session.execute(
                    text("SELECT COALESCE(SUM(n_samples), 0) FROM raw_chunks WHERE structure_id = :sid;"),
                    {"sid": sid},
                )).scalar() or 0)
                db_states = int((await session.execute(
                    text("SELECT count(*) FROM structure_states WHERE structure_id = :sid;"),
                    {"sid": sid},
                )).scalar() or 0)
                gap_cnt = int((await session.execute(
                    text("SELECT count(*) FROM events WHERE structure_id = :sid AND type = 'GAP';"),
                    {"sid": sid},
                )).scalar() or 0)

            recovered_sec = db_samples / 50.0
            lost_sec = max(0.0, expected_sec - recovered_sec)
            states_lost = max(0, states_sent - db_states)

            results.append({
                "run": run_num,
                "duration_sec": round(actual_sec, 2),
                "emitted_sec": round(expected_sec, 2),
                "recovered_sec": round(recovered_sec, 2),
                "lost_raw_seconds": round(lost_sec, 3),
                "states_sent": states_sent,
                "states_db": db_states,
                "states_lost": states_lost,
                "gap_events": gap_cnt,
            })

    return results


async def run_db_kill_test(engine, sm) -> Dict[str, Any]:
    print("\n=== [ITEM 1B] Running Database-Killed Test (docker stop -> spool -> docker start -> drain) ===")
    repo = TimeseriesRepository(sm)
    await repo.ensure_structure("db_kill_bridge", "DB Kill Bridge", "bridge", "default_org")

    with tempfile.TemporaryDirectory() as tmpdir:
        writer = DatabaseWriter(repo=repo, batch_size=20, flush_interval_sec=0.5, spool_dir=tmpdir, chunk_seconds=2.0)
        await writer.start()

        base_ns = time.time_ns()
        seq = 0
        # 1. Stream 4 seconds healthy
        for _ in range(20):
            f = Frame("db_kill_bridge", ["S0", "S1", "S2", "S3", "S4"], base_ns + seq * 200_000_000, 50.0, np.ones((10, 5), dtype=np.float32), seq=seq, source_id="dbk")
            writer.enqueue_frame(f)
            seq += 1
            await asyncio.sleep(0.1)

        # 2. Stop PostgreSQL container
        print("  Stopping shm-timescaledb container...")
        subprocess.run(["docker", "stop", "shm-timescaledb"], check=True, stdout=subprocess.DEVNULL)

        # 3. Continue streaming for 8 seconds while DB is down (spool fills!)
        events_during_outage = 0
        for i in range(40):
            f = Frame("db_kill_bridge", ["S0", "S1", "S2", "S3", "S4"], base_ns + seq * 200_000_000, 50.0, np.ones((10, 5), dtype=np.float32), seq=seq, source_id="dbk")
            writer.enqueue_frame(f)
            if i % 10 == 0:
                writer.enqueue_event({
                    "org_id": "default_org", "structure_id": "db_kill_bridge",
                    "type": "STRUCTURAL", "severity": "WARNING",
                    "started_at": datetime.datetime.now(datetime.timezone.utc),
                    "summary": f"Outage event {i}",
                })
                events_during_outage += 1
            seq += 1
            await asyncio.sleep(0.15)

        spool_bytes_peak = writer.get_metrics()["spool_bytes"]
        db_healthy_during_outage = writer.db_healthy
        print(f"  During DB outage: db_healthy={db_healthy_during_outage}, spool_bytes={spool_bytes_peak}")

        # 4. Restart PostgreSQL container and wait for ready
        print("  Restarting shm-timescaledb container...")
        subprocess.run(["docker", "start", "shm-timescaledb"], check=True, stdout=subprocess.DEVNULL)
        for _ in range(30):
            r = subprocess.run(["docker", "exec", "shm-timescaledb", "pg_isready", "-U", "shm_admin", "-d", "shm_digital_twin_test"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if r.returncode == 0:
                break
            await asyncio.sleep(0.5)
        await asyncio.sleep(1.0)

        # 5. Drain spool idempotently
        await writer.stop()
        spool_bytes_after = writer.get_metrics()["spool_bytes"]

    async with sm() as session:
        samples_total = int((await session.execute(text("SELECT COALESCE(SUM(n_samples), 0) FROM raw_chunks WHERE structure_id='db_kill_bridge';"))).scalar() or 0)
        ev_total = int((await session.execute(text("SELECT count(*) FROM events WHERE structure_id='db_kill_bridge' AND type='STRUCTURAL';"))).scalar() or 0)

    res = {
        "total_samples_sent": seq * 10,
        "total_samples_recovered": samples_total,
        "events_sent_during_outage": events_during_outage,
        "events_recovered": ev_total,
        "db_healthy_during_outage": db_healthy_during_outage,
        "spool_bytes_peak": spool_bytes_peak,
        "spool_bytes_after_drain": spool_bytes_after,
    }
    print("DB Kill Test Result:", res)
    return res


async def main() -> None:
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE raw_chunks, structure_states, events, structures RESTART IDENTITY CASCADE;"))

    # 20 runs: 10 in wave 1, 10 in wave 2; include >= 6 runs within 1s before a 10s chunk completes (9.0-9.8s)
    offsets_w1 = [1.3, 4.7, 9.2, 9.5, 9.8, 2.4, 6.1, 9.1, 3.8, 9.7]
    offsets_w2 = [5.2, 9.4, 0.8, 7.6, 9.6, 3.1, 8.3, 9.9, 2.0, 6.7]

    print("=== [ITEM 1A] Wave 1: Runs 1-10 (5+ minutes at 50 Hz) ===")
    w1_res = await run_wave(list(range(1, 11)), offsets_w1, engine, sm)
    print("=== [ITEM 1A] Wave 2: Runs 11-20 (5+ minutes at 50 Hz) ===")
    w2_res = await run_wave(list(range(11, 21)), offsets_w2, engine, sm)

    all_runs = w1_res + w2_res
    losses = [r["lost_raw_seconds"] for r in all_runs]
    summary_20 = {
        "runs_count": len(all_runs),
        "fsync_policy": "per_flush (os.fsync on every frame append to StructureSpool)",
        "max_lost_raw_sec": float(np.max(losses)),
        "median_lost_raw_sec": float(np.median(losses)),
        "p95_lost_raw_sec": float(np.percentile(losses, 95)),
        "total_states_lost": sum(r["states_lost"] for r in all_runs),
        "runs_with_gap_event": sum(1 for r in all_runs if r["gap_events"] >= 1),
        "runs": all_runs,
    }
    print("\n20-Run Crash Summary:", json.dumps({k: v for k, v in summary_20.items() if k != "runs"}, indent=2))

    db_kill_res = await run_db_kill_test(engine, sm)
    await engine.dispose()

    out = {"crash_20_runs": summary_20, "db_kill_test": db_kill_res}
    out_path = REPO_ROOT / "results" / "storage" / "crash_test_20_runs.json"
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Saved crash test results to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
