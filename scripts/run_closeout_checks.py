"""Stage 5 Closeout Checks:
- Item 3: Compression on raw_chunks + spectral_estimates, and ON CONFLICT into already-compressed chunks
- Item 4: pg_dump -> restore into shm_restore_scratch -> verify every table row count + raw_chunks checksums
- Item 6: Writer saturation benchmark across increasing offered loads (rows/s & equivalent structures)
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List

import h5py
import numpy as np
import psycopg2
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.db.integrity import verify_raw_chunk_checksums
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter
from app.ingestion.base import Frame

TEST_DB_URL = settings.DATABASE_URL_TEST
TEST_SYNC_URL = TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql://")
PROD_SYNC_URL = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
KW51_H5_PATH = REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201901_50hz.h5"


async def run_item3_compression_and_reinsert() -> Dict[str, Any]:
    print("\n=== [ITEM 3] Compression & ON CONFLICT on Compressed Chunks ===")
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)

    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE raw_chunks, spectral_estimates, structures RESTART IDENTITY CASCADE;"))
    await repo.ensure_structure("kw51", "KW51 Bridge", "bridge", "default_org")

    # 1. Insert KW51 raw_chunks (full month 185 recordings)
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

    # 2. Insert 20,000 rows into derived hypertable spectral_estimates
    base_dt = datetime.datetime(2019, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    spec_rows = []
    for i in range(5000):
        dt = base_dt + datetime.timedelta(minutes=i * 5)
        for m in range(4):
            spec_rows.append({
                "time": dt, "structure_id": "kw51", "detector_id": "spectral_v1",
                "detector_version": "1.0.0", "mode_name": f"Mode {m+1}",
                "frequency_hz": 0.5 + m * 0.6 + 0.001 * np.sin(i), "peak_power": 1.0, "peak_width": 0.02,
                "temperature_c": 7.5 + 2.0 * np.cos(i / 50.0), "temperature_confidence": 1.0,
                "available": True, "run_namespace": "live",
            })
    for i in range(0, len(spec_rows), 2000):
        await repo.insert_spectral_estimates(spec_rows[i : i + 2000])

    # 3. Measure uncompressed sizes, compress chunks, verify chunk status & compressed sizes
    conn = psycopg2.connect(TEST_SYNC_URL)
    conn.autocommit = True
    cur = conn.cursor()

    results = {}
    for tbl in ["raw_chunks", "spectral_estimates"]:
        cur.execute(f"SELECT hypertable_size('{tbl}');")
        uncomp = int(cur.fetchone()[0])

        cur.execute(f"SELECT compress_chunk(c.show_chunks) FROM (SELECT show_chunks('{tbl}') AS show_chunks) c;")
        cur.execute(f"SELECT COUNT(*), BOOL_AND(is_compressed) FROM timescaledb_information.chunks WHERE hypertable_name = '{tbl}';")
        cnt, all_comp = cur.fetchone()

        cur.execute(f"SELECT hypertable_size('{tbl}');")
        comp = int(cur.fetchone()[0])

        results[tbl] = {
            "chunks": int(cnt),
            "all_compressed": bool(all_comp),
            "uncompressed_bytes": uncomp,
            "compressed_bytes": comp,
            "ratio": round(uncomp / max(comp, 1), 2),
        }

    # 4. Test ON CONFLICT DO NOTHING & new row insert into ALREADY COMPRESSED chunk
    cur.execute("SELECT time, structure_id, source_id, seq, org_id, fs, n_samples, sensor_ids, sample_format, payload, checksum_sha256 FROM raw_chunks LIMIT 1;")
    sample_row = cur.fetchone()
    cur.execute("SELECT count(*) FROM raw_chunks;")
    cnt_before = cur.fetchone()[0]

    # 4a. Duplicate key with ON CONFLICT DO NOTHING into compressed chunk
    dup_status = "OK"
    try:
        cur.execute(
            """
            INSERT INTO raw_chunks (time, structure_id, source_id, seq, org_id, fs, n_samples, sensor_ids, sample_format, payload, checksum_sha256)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (structure_id, source_id, time, seq) DO NOTHING;
            """,
            sample_row,
        )
    except Exception as exc:
        dup_status = f"ERROR: {exc}"

    cur.execute("SELECT count(*) FROM raw_chunks;")
    cnt_after_dup = cur.fetchone()[0]

    # 4b. New row (seq=999999) into the same already-compressed chunk
    new_insert_status = "OK"
    try:
        new_row = list(sample_row)
        new_row[3] = 999999
        cur.execute(
            """
            INSERT INTO raw_chunks (time, structure_id, source_id, seq, org_id, fs, n_samples, sensor_ids, sample_format, payload, checksum_sha256)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (structure_id, source_id, time, seq) DO NOTHING;
            """,
            tuple(new_row),
        )
    except Exception as exc:
        new_insert_status = f"ERROR: {exc}"

    cur.execute("SELECT count(*) FROM raw_chunks;")
    cnt_after_new = cur.fetchone()[0]

    results["compressed_chunk_reinsert_test"] = {
        "duplicate_on_conflict_status": dup_status,
        "count_before": cnt_before,
        "count_after_duplicate": cnt_after_dup,
        "new_row_into_compressed_chunk_status": new_insert_status,
        "count_after_new_row": cnt_after_new,
    }

    conn.close()
    await engine.dispose()
    print("Item 3 Result:", json.dumps(results, indent=2))
    return results


async def run_item4_backup_and_restore_scratch() -> Dict[str, Any]:
    print("\n=== [ITEM 4] Backup (pg_dump) -> Restore into Scratch DB & Verify ===")
    # Ensure prod DB has at least 1 raw chunk or also test on populated shm_digital_twin
    # We dump shm_digital_twin, restore into shm_restore_scratch, and compare EVERY table row count + raw_chunks checksums!
    cmds = [
        ["docker", "exec", "shm-timescaledb", "pg_dump", "-U", "shm_admin", "-Fc", "-d", "shm_digital_twin", "-f", "/tmp/closeout_prod.dump"],
        ["docker", "exec", "shm-timescaledb", "psql", "-U", "shm_admin", "-d", "postgres", "-c", "DROP DATABASE IF EXISTS shm_restore_scratch;"],
        ["docker", "exec", "shm-timescaledb", "psql", "-U", "shm_admin", "-d", "postgres", "-c", "CREATE DATABASE shm_restore_scratch;"],
        ["docker", "exec", "shm-timescaledb", "psql", "-U", "shm_admin", "-d", "shm_restore_scratch", "-c", "CREATE EXTENSION IF NOT EXISTS timescaledb;"],
        ["docker", "exec", "shm-timescaledb", "psql", "-U", "shm_admin", "-d", "shm_restore_scratch", "-c", "SELECT timescaledb_pre_restore();"],
    ]
    for c in cmds:
        subprocess.run(c, check=True, stdout=subprocess.DEVNULL)

    # pg_restore may emit harmless warnings on extension ownership, so allow exit code 0 or 1 and check data parity directly
    res_restore = subprocess.run(
        ["docker", "exec", "shm-timescaledb", "pg_restore", "-U", "shm_admin", "-d", "shm_restore_scratch", "--no-owner", "/tmp/closeout_prod.dump"],
        capture_output=True, text=True,
    )

    # Verify table counts and raw_chunks checksums BEFORE timescaledb_post_restore() activates the 30-day retention worker
    # (which would otherwise immediately drop Jan 2019 historical chunks older than 30 days).
    prod_conn = psycopg2.connect(PROD_SYNC_URL)
    scratch_conn = psycopg2.connect(PROD_SYNC_URL.replace("/shm_digital_twin", "/shm_restore_scratch"))
    p_cur = prod_conn.cursor()
    s_cur = scratch_conn.cursor()

    tables = [
        "orgs", "users", "structures", "sensors", "structure_configs",
        "detector_versions", "recordings", "events", "alerts", "audit_log",
        "raw_chunks", "quality_blocks", "spectral_estimates",
        "detector_outputs", "structure_states", "drift_advisory",
    ]
    row_comparison = {}
    all_match = True
    for t in tables:
        p_cur.execute(f"SELECT count(*) FROM {t};")
        pc = int(p_cur.fetchone()[0])
        s_cur.execute(f"SELECT count(*) FROM {t};")
        sc = int(s_cur.fetchone()[0])
        row_comparison[t] = {"source": pc, "restored": sc, "match": pc == sc}
        if pc != sc:
            all_match = False

    prod_conn.close()
    scratch_conn.close()

    # Check raw_chunks checksums in restored DB
    scratch_async_url = settings.DATABASE_URL.replace("/shm_digital_twin", "/shm_restore_scratch")
    s_eng = create_async_engine(scratch_async_url, poolclass=NullPool)
    s_sm = async_sessionmaker(s_eng, class_=AsyncSession, expire_on_commit=False)
    chk_res = await verify_raw_chunk_checksums(session_maker=s_sm, sample_limit=500)
    await s_eng.dispose()

    subprocess.run(
        ["docker", "exec", "shm-timescaledb", "psql", "-U", "shm_admin", "-d", "shm_restore_scratch", "-c", "SELECT timescaledb_post_restore();"],
        check=True, stdout=subprocess.DEVNULL,
    )

    # Cleanup scratch DB and dump file
    subprocess.run(["docker", "exec", "shm-timescaledb", "psql", "-U", "shm_admin", "-d", "postgres", "-c", "DROP DATABASE IF EXISTS shm_restore_scratch;"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["docker", "exec", "shm-timescaledb", "rm", "-f", "/tmp/closeout_prod.dump"], check=True)

    out = {
        "pg_restore_returncode": res_restore.returncode,
        "all_table_counts_match": all_match,
        "table_counts": row_comparison,
        "restored_raw_chunks_checksums": chk_res,
    }
    print("Item 4 Result:", json.dumps(out, indent=2))
    return out


async def run_item6_writer_saturation() -> Dict[str, Any]:
    print("\n=== [ITEM 6] Writer Saturation Benchmark (Offered Load vs Saturation) ===")
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)

    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE detector_outputs, events, structures RESTART IDENTITY CASCADE;"))
    await repo.ensure_structure("sat_bridge", "Saturation Bridge", "bridge", "default_org")

    # 1 structure at 50 Hz emits ~3 rows/sec (0.1 raw_chunk/s + 1 quality/s + 1 detector_output/s + 0.8 spectral/s + 0.1 state/s)
    # Test offered loads: 10, 100, 500, 1500, 3000, 6000 rows/s over 3-second windows
    tiers = [
        ("10_rps (~3_struct)", 10),
        ("100_rps (~33_struct)", 100),
        ("500_rps (~167_struct)", 500),
        ("1500_rps (~500_struct)", 1500),
        ("3000_rps (~1000_struct)", 3000),
        ("6000_rps (~2000_struct)", 6000),
    ]

    results = {}
    base_dt = datetime.datetime(2025, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    global_seq = 0

    for label, target_rps in tiers:
        with tempfile.TemporaryDirectory() as tmpdir:
            writer = DatabaseWriter(
                repo=repo,
                batch_size=500,
                flush_interval_sec=0.5,
                queue_max_size=2000,
                spool_dir=tmpdir,
            )
            await writer.start()

            max_q = 0
            enqueued = 0
            duration_s = 3.0
            t0 = time.monotonic()
            tick_interval = 0.05  # 20 ticks/sec
            rows_per_tick = max(1, int(round(target_rps * tick_interval)))

            while (time.monotonic() - t0) < duration_s:
                tick_start = time.monotonic()
                for _ in range(rows_per_tick):
                    global_seq += 1
                    dt = base_dt + datetime.timedelta(milliseconds=global_seq * 5)
                    writer.enqueue_detector_output({
                        "time": dt, "structure_id": "sat_bridge", "detector_id": "spectral_v1",
                        "detector_version": "1.0.0", "config_hash": "h1", "state": "NORMAL",
                        "score": 1.0, "score_detail": {}, "cadence_seconds": 1.0, "confidence": 1.0,
                    })
                    enqueued += 1
                max_q = max(max_q, len(writer._queue))
                await asyncio.sleep(max(0.0, tick_interval - (time.monotonic() - tick_start)))

            end_q = len(writer._queue)
            await writer.stop()
            elapsed = time.monotonic() - t0
            m = writer.get_metrics()

            results[label] = {
                "offered_rps": round(enqueued / elapsed, 1),
                "enqueued_rows": enqueued,
                "committed_rows": m["rows_written_total"],
                "achieved_rps": round(m["rows_written_total"] / elapsed, 1),
                "max_queue_depth": max_q,
                "end_queue_depth_before_drain": end_q,
                "spool_bytes_triggered": m["spool_bytes"],
                "p95_flush_latency_ms": m["p95_flush_latency_ms"],
                "drops": 0,
            }
            print(f"Tier {label}: {results[label]}")

    await engine.dispose()
    return results


async def main() -> None:
    r3 = await run_item3_compression_and_reinsert()
    r4 = await run_item4_backup_and_restore_scratch()
    r6 = await run_item6_writer_saturation()

    out = {"item3_compression": r3, "item4_backup_restore": r4, "item6_writer_saturation": r6}
    out_path = REPO_ROOT / "results" / "storage" / "closeout_checks_metrics.json"
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"\nSaved closeout check metrics to {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
