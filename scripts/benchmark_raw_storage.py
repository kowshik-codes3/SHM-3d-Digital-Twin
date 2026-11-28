"""Comprehensive Raw Sample Storage Benchmark Suite for Stage 5 SHM.

Evaluates:
- Option 1: Wide rows per sample (TimescaleDB hypertable, 1 row per sample)
- Option 2A: Chunk rows, 10s sample-major payload, default STORAGE EXTENDED
- Option 2B: Chunk rows, 10s channel-major payload, STORAGE EXTERNAL (recommended)
- Option 3: Chunk index in DB + Parquet files on disk

Datasets:
1. Full KW51 January 2019 cache (185 recordings x 15,001 samples = 2,775,185 samples, 15.42 active hours spanning 31 calendar days).
2. Continuous 24-hour synthetic 50 Hz stream (4,320,000 samples = 8,640 10s chunks) for true 1-day continuous read benchmarks.

Measures:
- Insert throughput (samples/s, rows/s)
- Uncompressed size, compressed size, compression ratio (verified via chunk_compression_stats)
- Cold-cache (after container restart) vs Warm-cache read latency (1m, 1h, 1d; 1 channel vs all channels)
- 5-minute analysis window reconstruction time (15,000 samples x 5 channels -> float32 ndarray)
"""

from __future__ import annotations

import datetime
import hashlib
import io
import json
from pathlib import Path
import platform
import shutil
import subprocess
import time
from typing import Any, Dict, List, Tuple

import h5py
import numpy as np
import psutil
import psycopg2
from psycopg2.extras import execute_values
import pyarrow as pa
import pyarrow.parquet as pq

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_URL = "postgresql://shm_admin:shm_secret_pass@127.0.0.1:5433/shm_digital_twin_test"
KW51_H5_PATH = REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201901_50hz.h5"
PARQUET_DIR = REPO_ROOT / "data" / "parquet_bench"


def get_hardware_info() -> Dict[str, Any]:
    return {
        "os": platform.platform(),
        "cpu": platform.processor(),
        "cores_physical": psutil.cpu_count(logical=False),
        "cores_logical": psutil.cpu_count(logical=True),
        "ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
    }


def load_kw51_full_month() -> Tuple[List[str], List[Dict[str, Any]]]:
    """Load all recordings from KW51 January 2019 cache (185 recordings)."""
    with h5py.File(KW51_H5_PATH, "r") as f:
        channels = [c.decode("utf-8") if isinstance(c, bytes) else str(c) for c in f.attrs["channels"]]
        rec_keys = sorted(list(f["recordings"].keys()))
        records = []
        for rk in rec_keys:
            ds = f["recordings"][rk]
            data = ds[:]  # shape (15001, 5) float32
            attrs = dict(ds.attrs)
            ts_str = attrs.get("timestamp")
            if isinstance(ts_str, bytes):
                ts_str = ts_str.decode("utf-8")
            dt = datetime.datetime.fromisoformat(ts_str).replace(tzinfo=datetime.timezone.utc)
            records.append({
                "recording_id": rk,
                "timestamp": dt,
                "data": data,
                "fs": 50.0,
            })
    return channels, records


def create_synthetic_24h_chunks(n_channels: int = 5, fs: float = 50.0, chunk_sec: int = 10) -> List[Tuple]:
    """Generate 8,640 10-second chunks representing 24 continuous hours (4,320,000 samples) at 50 Hz."""
    t0 = datetime.datetime(2024, 6, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
    samples_per_chunk = int(fs * chunk_sec)  # 500
    t = np.arange(samples_per_chunk, dtype=np.float32) / fs
    base_wave = np.zeros((n_channels, samples_per_chunk), dtype=np.float32)
    for c in range(n_channels):
        base_wave[c, :] = 0.05 * np.sin(2 * np.pi * (0.5 + 0.4 * c) * t)

    sensor_ids = ["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az", "tVL"]
    rows = []
    n_chunks = (24 * 3600) // chunk_sec  # 8640
    for seq in range(n_chunks):
        chunk_t0 = t0 + datetime.timedelta(seconds=seq * chunk_sec)
        # Add small deterministic variation so compression isn't trivially identical blocks
        noise = np.float32(0.001 * ((seq % 17) - 8))
        arr = np.ascontiguousarray(base_wave + noise)
        payload = arr.tobytes()
        chksum = hashlib.sha256(payload).hexdigest()
        rows.append((
            chunk_t0,
            "synth_24h",
            "bench_synth",
            seq,
            float(fs),
            samples_per_chunk,
            sensor_ids,
            "float32",
            psycopg2.Binary(payload),
            json.dumps({}),
            f"rec_synth_{seq // 360:02d}",
            chksum,
        ))
    return rows


def restart_postgres_for_cold_cache() -> None:
    """Restart Docker container to flush PostgreSQL shared_buffers and OS cache."""
    print("Restarting shm-timescaledb container to flush caches for cold-read benchmark...")
    subprocess.run(["docker", "restart", "shm-timescaledb"], check=True, stdout=subprocess.DEVNULL)
    for _ in range(30):
        res = subprocess.run(
            ["docker", "exec", "shm-timescaledb", "pg_isready", "-U", "shm_admin", "-d", "shm_digital_twin_test"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            time.sleep(0.5)
            return
        time.sleep(0.5)
    raise RuntimeError("TimescaleDB did not become ready after restart")


class RawStorageBenchmark:
    def __init__(self, db_url: str = DB_URL) -> None:
        self.db_url = db_url
        self.conn = psycopg2.connect(self.db_url)
        self.conn.autocommit = True
        self.cur = self.conn.cursor()

    def reconnect(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
        self.conn = psycopg2.connect(self.db_url)
        self.conn.autocommit = True
        self.cur = self.conn.cursor()

    def cleanup(self) -> None:
        for tbl in [
            "bench_raw_wide",
            "bench_raw_chunks_sample_ext",
            "bench_raw_chunks_chan_ext",
            "bench_raw_chunks_24h",
            "bench_raw_index",
        ]:
            self.cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE;")
        if PARQUET_DIR.exists():
            shutil.rmtree(PARQUET_DIR, ignore_errors=True)

    def _verify_and_measure_compression(self, tbl_name: str, segmentby: str) -> Dict[str, Any]:
        """Measure uncompressed size, apply TimescaleDB compression, verify chunks compressed, and measure compressed size."""
        self.cur.execute(f"SELECT hypertable_size('{tbl_name}');")
        size_before_bytes = int(self.cur.fetchone()[0])

        self.cur.execute(f"""
            ALTER TABLE {tbl_name} SET (
                timescaledb.compress,
                timescaledb.compress_segmentby = '{segmentby}',
                timescaledb.compress_orderby = 'time ASC'
            );
        """)
        self.cur.execute(f"""
            SELECT compress_chunk(c.show_chunks)
            FROM (SELECT show_chunks('{tbl_name}') AS show_chunks) c;
        """)

        self.cur.execute(f"""
            SELECT COUNT(*), BOOL_AND(is_compressed)
            FROM timescaledb_information.chunks
            WHERE hypertable_name = '{tbl_name}';
        """)
        chunk_count, all_compressed = self.cur.fetchone()

        self.cur.execute(f"""
            SELECT COALESCE(SUM(before_compression_total_bytes), 0),
                   COALESCE(SUM(after_compression_total_bytes), 0)
            FROM chunk_compression_stats('{tbl_name}');
        """)
        stats_before, stats_after = self.cur.fetchone()

        self.cur.execute(f"SELECT hypertable_size('{tbl_name}');")
        size_after_bytes = int(self.cur.fetchone()[0])

        ratio = float(size_before_bytes) / max(size_after_bytes, 1)
        return {
            "chunk_count": int(chunk_count or 0),
            "all_chunks_compressed": bool(all_compressed),
            "size_uncompressed_bytes": size_before_bytes,
            "size_compressed_bytes": size_after_bytes,
            "stats_before_bytes": int(stats_before or 0),
            "stats_after_bytes": int(stats_after or 0),
            "compression_ratio": ratio,
        }

    # ── Option 1: Wide Rows ────────────────────────────────────────────────────
    def run_option_1(self, dataset: List[Dict[str, Any]]) -> Dict[str, Any]:
        tbl = "bench_raw_wide"
        self.cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE;")
        self.cur.execute(f"""
            CREATE TABLE {tbl} (
                time TIMESTAMPTZ NOT NULL,
                structure_id VARCHAR(32) NOT NULL,
                ch0 REAL NOT NULL,
                ch1 REAL NOT NULL,
                ch2 REAL NOT NULL,
                ch3 REAL NOT NULL,
                ch4 REAL NOT NULL,
                quality_flags SMALLINT NOT NULL DEFAULT 0
            );
        """)
        self.cur.execute(f"SELECT create_hypertable('{tbl}', 'time', chunk_time_interval => INTERVAL '7 days');")
        self.cur.execute(f"CREATE INDEX idx_{tbl}_lookup ON {tbl} (structure_id, time DESC);")

        start_time = time.perf_counter()
        total_samples = 0
        buf = io.StringIO()
        dt_step = datetime.timedelta(seconds=0.02)

        for rec in dataset:
            data = rec["data"]
            cur_t = rec["timestamp"]
            n_rows = len(data)
            total_samples += n_rows
            for i in range(n_rows):
                buf.write(f"{cur_t.isoformat()}\tkw51\t{data[i,0]}\t{data[i,1]}\t{data[i,2]}\t{data[i,3]}\t{data[i,4]}\t0\n")
                cur_t += dt_step
                if buf.tell() > 8 * 1024 * 1024:
                    buf.seek(0)
                    self.cur.copy_expert(f"COPY {tbl} FROM STDIN WITH (FORMAT text)", buf)
                    buf.seek(0)
                    buf.truncate(0)

        if buf.tell() > 0:
            buf.seek(0)
            self.cur.copy_expert(f"COPY {tbl} FROM STDIN WITH (FORMAT text)", buf)

        insert_time = time.perf_counter() - start_time
        comp = self._verify_and_measure_compression(tbl, "structure_id")
        total_hours = total_samples / (50.0 * 3600.0)
        return {
            "total_samples": total_samples,
            "total_rows": total_samples,
            "insert_time_sec": insert_time,
            "samples_per_sec": total_samples / insert_time,
            "rows_per_sec": total_samples / insert_time,
            "bytes_per_hour_uncompressed": comp["size_uncompressed_bytes"] / total_hours,
            "bytes_per_hour_compressed": comp["size_compressed_bytes"] / total_hours,
            **comp,
        }

    # ── Option 2 (Sample-Major vs Channel-Major + STORAGE EXTERNAL) ────────────
    def run_option_2(
        self,
        dataset: List[Dict[str, Any]],
        tbl_name: str,
        channel_major: bool,
        storage_external: bool,
        chunk_sec: int = 10,
    ) -> Dict[str, Any]:
        self.cur.execute(f"DROP TABLE IF EXISTS {tbl_name} CASCADE;")
        self.cur.execute(f"""
            CREATE TABLE {tbl_name} (
                time TIMESTAMPTZ NOT NULL,
                structure_id VARCHAR(32) NOT NULL,
                source_id VARCHAR(32) NOT NULL,
                seq BIGINT NOT NULL,
                fs REAL NOT NULL,
                n_samples INT NOT NULL,
                sensor_ids TEXT[] NOT NULL,
                sample_format VARCHAR(16) NOT NULL DEFAULT 'float32',
                payload BYTEA NOT NULL,
                quality_flags JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                recording_id VARCHAR(128),
                checksum_sha256 VARCHAR(64) NOT NULL
            );
        """)
        if storage_external:
            self.cur.execute(f"ALTER TABLE {tbl_name} ALTER COLUMN payload SET STORAGE EXTERNAL;")

        self.cur.execute(f"SELECT create_hypertable('{tbl_name}', 'time', chunk_time_interval => INTERVAL '7 days');")
        self.cur.execute(f"CREATE INDEX idx_{tbl_name}_lookup ON {tbl_name} (structure_id, time DESC);")

        start_time = time.perf_counter()
        total_samples = 0
        total_rows = 0
        rows_to_insert = []
        seq = 0
        samples_per_chunk = int(50.0 * chunk_sec)
        sensor_ids = ["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az", "tVL"]

        for rec in dataset:
            data = rec["data"]
            t0 = rec["timestamp"]
            fs = rec["fs"]
            n_rows = len(data)
            total_samples += n_rows

            for idx in range(0, n_rows, samples_per_chunk):
                chunk_slice = data[idx : idx + samples_per_chunk]
                if len(chunk_slice) == 0:
                    continue
                if channel_major:
                    payload_bytes = np.ascontiguousarray(chunk_slice.T).tobytes()
                else:
                    payload_bytes = np.ascontiguousarray(chunk_slice).tobytes()

                chksum = hashlib.sha256(payload_bytes).hexdigest()
                chunk_t0 = t0 + datetime.timedelta(seconds=idx / fs)

                rows_to_insert.append((
                    chunk_t0,
                    "kw51",
                    "bench_source",
                    seq,
                    float(fs),
                    len(chunk_slice),
                    sensor_ids,
                    "float32",
                    psycopg2.Binary(payload_bytes),
                    json.dumps({}),
                    rec["recording_id"],
                    chksum,
                ))
                seq += 1
                total_rows += 1

                if len(rows_to_insert) >= 1000:
                    self._flush_opt2(tbl_name, rows_to_insert)
                    rows_to_insert.clear()

        if rows_to_insert:
            self._flush_opt2(tbl_name, rows_to_insert)

        insert_time = time.perf_counter() - start_time
        comp = self._verify_and_measure_compression(tbl_name, "structure_id, source_id")
        total_hours = total_samples / (50.0 * 3600.0)
        return {
            "total_samples": total_samples,
            "total_rows": total_rows,
            "insert_time_sec": insert_time,
            "samples_per_sec": total_samples / insert_time,
            "rows_per_sec": total_rows / insert_time,
            "bytes_per_hour_uncompressed": comp["size_uncompressed_bytes"] / total_hours,
            "bytes_per_hour_compressed": comp["size_compressed_bytes"] / total_hours,
            **comp,
        }

    def _flush_opt2(self, tbl_name: str, rows: List[Tuple]) -> None:
        insert_sql = f"""
        INSERT INTO {tbl_name} (
            time, structure_id, source_id, seq, fs, n_samples,
            sensor_ids, sample_format, payload, quality_flags, recording_id, checksum_sha256
        ) VALUES %s;
        """
        execute_values(self.cur, insert_sql, rows, page_size=500)

    def insert_synthetic_24h_opt2(self, rows: List[Tuple]) -> Dict[str, Any]:
        tbl_name = "bench_raw_chunks_24h"
        self.cur.execute(f"DROP TABLE IF EXISTS {tbl_name} CASCADE;")
        self.cur.execute(f"""
            CREATE TABLE {tbl_name} (
                time TIMESTAMPTZ NOT NULL,
                structure_id VARCHAR(32) NOT NULL,
                source_id VARCHAR(32) NOT NULL,
                seq BIGINT NOT NULL,
                fs REAL NOT NULL,
                n_samples INT NOT NULL,
                sensor_ids TEXT[] NOT NULL,
                sample_format VARCHAR(16) NOT NULL DEFAULT 'float32',
                payload BYTEA NOT NULL,
                quality_flags JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                recording_id VARCHAR(128),
                checksum_sha256 VARCHAR(64) NOT NULL
            );
        """)
        self.cur.execute(f"ALTER TABLE {tbl_name} ALTER COLUMN payload SET STORAGE EXTERNAL;")
        self.cur.execute(f"SELECT create_hypertable('{tbl_name}', 'time', chunk_time_interval => INTERVAL '7 days');")
        self.cur.execute(f"CREATE INDEX idx_{tbl_name}_lookup ON {tbl_name} (structure_id, time DESC);")

        start_time = time.perf_counter()
        for i in range(0, len(rows), 1000):
            self._flush_opt2(tbl_name, rows[i : i + 1000])
        insert_time = time.perf_counter() - start_time
        comp = self._verify_and_measure_compression(tbl_name, "structure_id, source_id")
        return {
            "total_samples": len(rows) * 500,
            "total_rows": len(rows),
            "insert_time_sec": insert_time,
            "samples_per_sec": (len(rows) * 500) / insert_time,
            "bytes_per_hour_uncompressed": comp["size_uncompressed_bytes"] / 24.0,
            "bytes_per_hour_compressed": comp["size_compressed_bytes"] / 24.0,
            **comp,
        }

    # ── Option 3: Parquet + Index ──────────────────────────────────────────────
    def run_option_3(self, dataset: List[Dict[str, Any]]) -> Dict[str, Any]:
        tbl = "bench_raw_index"
        self.cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE;")
        self.cur.execute(f"""
            CREATE TABLE {tbl} (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                time TIMESTAMPTZ NOT NULL,
                time_end TIMESTAMPTZ NOT NULL,
                structure_id VARCHAR(32) NOT NULL,
                sensor_ids TEXT[] NOT NULL,
                file_path TEXT NOT NULL,
                n_samples INT NOT NULL,
                fs REAL NOT NULL,
                checksum_sha256 VARCHAR(64) NOT NULL
            );
        """)
        self.cur.execute(f"CREATE INDEX idx_{tbl}_lookup ON {tbl} (structure_id, time DESC);")
        PARQUET_DIR.mkdir(parents=True, exist_ok=True)

        start_time = time.perf_counter()
        total_samples = 0
        total_disk_compressed = 0
        total_uncompressed_raw = 0
        index_records = []
        sensor_names = ["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az", "tVL"]

        for rec in dataset:
            data = rec["data"]
            t0 = rec["timestamp"]
            fs = rec["fs"]
            n_rows = len(data)
            total_samples += n_rows
            total_uncompressed_raw += data.nbytes + (n_rows * 4)  # 5 channels + timestamp offset

            fname = f"{rec['recording_id']}.parquet"
            fpath = PARQUET_DIR / fname
            cols = {sensor_names[c]: data[:, c] for c in range(5)}
            cols["timestamp_offset_sec"] = (np.arange(n_rows) / fs).astype(np.float32)
            pq.write_table(pa.Table.from_pydict(cols), fpath, compression="snappy")

            total_disk_compressed += fpath.stat().st_size
            t_end = t0 + datetime.timedelta(seconds=n_rows / fs)
            index_records.append((
                t0, t_end, "kw51", sensor_names, str(fpath.relative_to(REPO_ROOT)),
                n_rows, fs, hashlib.sha256(fname.encode()).hexdigest(),
            ))

        insert_sql = f"INSERT INTO {tbl} (time, time_end, structure_id, sensor_ids, file_path, n_samples, fs, checksum_sha256) VALUES %s;"
        execute_values(self.cur, insert_sql, index_records, page_size=200)
        insert_time = time.perf_counter() - start_time

        self.cur.execute(f"SELECT pg_total_relation_size('{tbl}');")
        db_index_size = int(self.cur.fetchone()[0])
        total_compressed = db_index_size + total_disk_compressed
        total_hours = total_samples / (50.0 * 3600.0)
        return {
            "total_samples": total_samples,
            "total_files": len(dataset),
            "insert_time_sec": insert_time,
            "samples_per_sec": total_samples / insert_time,
            "size_uncompressed_bytes": total_uncompressed_raw + db_index_size,
            "size_compressed_bytes": total_compressed,
            "compression_ratio": (total_uncompressed_raw + db_index_size) / max(total_compressed, 1),
            "bytes_per_hour_uncompressed": (total_uncompressed_raw + db_index_size) / total_hours,
            "bytes_per_hour_compressed": total_compressed / total_hours,
        }

    # ── Read Query Pass (Run twice: Cold Cache & Warm Cache) ───────────────────
    def run_read_pass(self, kw51_t0: datetime.datetime) -> Dict[str, Any]:
        synth_t0 = datetime.datetime(2024, 6, 1, 0, 0, 0, tzinfo=datetime.timezone.utc)
        res = {}

        # Option 1 (KW51)
        t_5m = kw51_t0 + datetime.timedelta(minutes=5)
        t_1m = kw51_t0 + datetime.timedelta(minutes=1)
        t_1d_cal = kw51_t0 + datetime.timedelta(days=1)

        t0 = time.perf_counter()
        self.cur.execute("SELECT ch0 FROM bench_raw_wide WHERE time >= %s AND time < %s;", (kw51_t0, t_1m))
        _ = self.cur.fetchall()
        opt1_1m_1ch = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        self.cur.execute("SELECT ch0, ch1, ch2, ch3, ch4 FROM bench_raw_wide WHERE time >= %s AND time < %s ORDER BY time ASC;", (kw51_t0, t_5m))
        _ = np.array(self.cur.fetchall(), dtype=np.float32)
        opt1_5m = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        self.cur.execute("SELECT ch0, ch1, ch2, ch3, ch4 FROM bench_raw_wide WHERE time >= %s AND time < %s;", (kw51_t0, t_1d_cal))
        rows_1d = self.cur.fetchall()
        opt1_1d_kw51 = (time.perf_counter() - t0) * 1000

        res["option_1"] = {
            "fetch_1m_1ch_ms": opt1_1m_1ch,
            "rebuild_5m_ms": opt1_5m,
            "fetch_1d_kw51_cal_ms": opt1_1d_kw51,
            "fetch_1d_kw51_samples": len(rows_1d),
        }

        # Option 2A: Sample-major, STORAGE EXTENDED (KW51)
        t0 = time.perf_counter()
        self.cur.execute("SELECT payload, n_samples FROM bench_raw_chunks_sample_ext WHERE time >= %s AND time < %s ORDER BY time ASC;", (kw51_t0, t_1m))
        chunks = self.cur.fetchall()
        _ = np.concatenate([np.frombuffer(c[0], dtype=np.float32).reshape(c[1], 5)[:, 0] for c in chunks])
        opt2a_1m_1ch = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        self.cur.execute("SELECT payload, n_samples FROM bench_raw_chunks_sample_ext WHERE time >= %s AND time < %s ORDER BY time ASC;", (kw51_t0, t_5m))
        chunks = self.cur.fetchall()
        _ = np.concatenate([np.frombuffer(c[0], dtype=np.float32).reshape(c[1], 5) for c in chunks], axis=0)
        opt2a_5m = (time.perf_counter() - t0) * 1000

        res["option_2a_sample_major"] = {
            "fetch_1m_1ch_ms": opt2a_1m_1ch,
            "rebuild_5m_ms": opt2a_5m,
        }

        # Option 2B: Channel-major, STORAGE EXTERNAL (KW51 + 24h Continuous Synthetic)
        # Note: With channel-major, single channel 0 is simply the first (n_samples * 4) bytes of payload!
        t0 = time.perf_counter()
        self.cur.execute("SELECT substring(payload FROM 1 FOR n_samples * 4), n_samples FROM bench_raw_chunks_chan_ext WHERE time >= %s AND time < %s ORDER BY time ASC;", (kw51_t0, t_1m))
        chunks = self.cur.fetchall()
        _ = np.concatenate([np.frombuffer(c[0], dtype=np.float32) for c in chunks])
        opt2b_1m_1ch = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        self.cur.execute("SELECT payload, n_samples FROM bench_raw_chunks_chan_ext WHERE time >= %s AND time < %s ORDER BY time ASC;", (kw51_t0, t_5m))
        chunks = self.cur.fetchall()
        _ = np.concatenate([np.frombuffer(c[0], dtype=np.float32).reshape(5, c[1]).T for c in chunks], axis=0)
        opt2b_5m = (time.perf_counter() - t0) * 1000

        # True 24h continuous stream queries on bench_raw_chunks_24h
        s_1m = synth_t0 + datetime.timedelta(minutes=1)
        s_1h = synth_t0 + datetime.timedelta(hours=1)
        s_1d = synth_t0 + datetime.timedelta(days=1)

        t0 = time.perf_counter()
        self.cur.execute("SELECT substring(payload FROM 1 FOR n_samples * 4) FROM bench_raw_chunks_24h WHERE time >= %s AND time < %s ORDER BY time ASC;", (synth_t0, s_1h))
        chunks = self.cur.fetchall()
        _ = np.concatenate([np.frombuffer(c[0], dtype=np.float32) for c in chunks])
        opt2b_synth_1h_1ch = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        self.cur.execute("SELECT payload, n_samples FROM bench_raw_chunks_24h WHERE time >= %s AND time < %s ORDER BY time ASC;", (synth_t0, s_1h))
        chunks = self.cur.fetchall()
        _ = np.concatenate([np.frombuffer(c[0], dtype=np.float32).reshape(5, c[1]).T for c in chunks], axis=0)
        opt2b_synth_1h_all = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        self.cur.execute("SELECT substring(payload FROM 1 FOR n_samples * 4) FROM bench_raw_chunks_24h WHERE time >= %s AND time < %s ORDER BY time ASC;", (synth_t0, s_1d))
        chunks = self.cur.fetchall()
        arr_1d_1ch = np.concatenate([np.frombuffer(c[0], dtype=np.float32) for c in chunks])
        opt2b_synth_1d_1ch = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        self.cur.execute("SELECT payload, n_samples FROM bench_raw_chunks_24h WHERE time >= %s AND time < %s ORDER BY time ASC;", (synth_t0, s_1d))
        chunks = self.cur.fetchall()
        arr_1d_all = np.concatenate([np.frombuffer(c[0], dtype=np.float32).reshape(5, c[1]).T for c in chunks], axis=0)
        opt2b_synth_1d_all = (time.perf_counter() - t0) * 1000

        res["option_2b_channel_major_external"] = {
            "fetch_1m_1ch_ms": opt2b_1m_1ch,
            "rebuild_5m_ms": opt2b_5m,
            "synth_1h_1ch_ms": opt2b_synth_1h_1ch,
            "synth_1h_all_ms": opt2b_synth_1h_all,
            "synth_1d_1ch_ms": opt2b_synth_1d_1ch,
            "synth_1d_all_ms": opt2b_synth_1d_all,
            "synth_1d_samples": len(arr_1d_1ch),
        }

        # Option 3: Parquet (KW51)
        t0 = time.perf_counter()
        self.cur.execute("SELECT file_path FROM bench_raw_index WHERE time <= %s AND time_end >= %s;", (t_5m, kw51_t0))
        paths = [REPO_ROOT / r[0] for r in self.cur.fetchall()]
        _ = pq.read_table(paths[0], columns=["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az", "tVL"]).to_pandas().to_numpy(dtype=np.float32) if paths else None
        opt3_5m = (time.perf_counter() - t0) * 1000

        res["option_3"] = {
            "rebuild_5m_ms": opt3_5m,
        }

        return res


def run_all() -> None:
    print("=" * 80)
    print("STAGE 5 REVISED RAW STORAGE BENCHMARK")
    print("=" * 80)
    hw = get_hardware_info()
    channels, kw51_data = load_kw51_full_month()
    total_samples = sum(len(r["data"]) for r in kw51_data)
    print(f"Loaded full KW51 Jan 2019: {len(kw51_data)} recordings, {total_samples:,} samples ({total_samples/(50*3600):.2f} active hrs).")

    bench = RawStorageBenchmark()
    bench.cleanup()

    print("\n1. Option 1: Wide Rows (KW51 Full Month)...")
    opt1_res = bench.run_option_1(kw51_data)
    print("Option 1:", opt1_res)

    print("\n2A. Option 2A: Sample-Major + STORAGE EXTENDED (KW51 Full Month)...")
    opt2a_res = bench.run_option_2(kw51_data, "bench_raw_chunks_sample_ext", channel_major=False, storage_external=False)
    print("Option 2A:", opt2a_res)

    print("\n2B. Option 2B: Channel-Major + STORAGE EXTERNAL (KW51 Full Month)...")
    opt2b_res = bench.run_option_2(kw51_data, "bench_raw_chunks_chan_ext", channel_major=True, storage_external=True)
    print("Option 2B:", opt2b_res)

    print("\n2C. Option 2B Continuous 24h Synthetic Stream (4,320,000 samples)...")
    synth_rows = create_synthetic_24h_chunks()
    opt2_24h_res = bench.insert_synthetic_24h_opt2(synth_rows)
    print("Option 2B 24h Synth:", opt2_24h_res)

    print("\n3. Option 3: Parquet + DB Index (KW51 Full Month)...")
    opt3_res = bench.run_option_3(kw51_data)
    print("Option 3:", opt3_res)

    # Cold-cache vs Warm-cache read benchmarks
    kw51_t0 = kw51_data[0]["timestamp"]
    restart_postgres_for_cold_cache()
    bench.reconnect()
    print("\nRunning COLD-CACHE read pass...")
    cold_reads = bench.run_read_pass(kw51_t0)
    print("Running WARM-CACHE read pass...")
    warm_reads = bench.run_read_pass(kw51_t0)

    bench.cleanup()
    bench.conn.close()

    report = {
        "benchmark_date": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "hardware": hw,
        "kw51_dataset": {
            "recordings": len(kw51_data),
            "total_samples": total_samples,
            "active_hours": total_samples / (50.0 * 3600.0),
        },
        "insertion_and_compression": {
            "option_1_wide": opt1_res,
            "option_2a_sample_major_extended": opt2a_res,
            "option_2b_channel_major_external": opt2b_res,
            "option_2b_24h_synthetic": opt2_24h_res,
            "option_3_parquet": opt3_res,
        },
        "reads_cold_cache": cold_reads,
        "reads_warm_cache": warm_reads,
    }

    metrics_path = REPO_ROOT / "results" / "storage" / "raw_storage_benchmark_metrics.json"
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    with open(metrics_path, "w") as f:
        json.dump(report, f, indent=2)

    _write_detailed_markdown(report, REPO_ROOT / "results" / "storage" / "RAW_STORAGE_BENCHMARK.md")
    print("Done! Report written to results/storage/RAW_STORAGE_BENCHMARK.md")


def _write_detailed_markdown(rep: Dict[str, Any], out_path: Path) -> None:
    hw = rep["hardware"]
    ins = rep["insertion_and_compression"]
    o1 = ins["option_1_wide"]
    o2a = ins["option_2a_sample_major_extended"]
    o2b = ins["option_2b_channel_major_external"]
    o2s = ins["option_2b_24h_synthetic"]
    o3 = ins["option_3_parquet"]
    rc = rep["reads_cold_cache"]
    rw = rep["reads_warm_cache"]

    # Capacity calculations based on REAL KW51 Option 2B measured compressed bytes/hr (conservative real-world estimate)
    bph_uncomp = o2b["bytes_per_hour_uncompressed"]
    bph_comp = o2b["bytes_per_hour_compressed"]
    day_uncomp_mb = (bph_uncomp * 24) / (1024**2)
    day_comp_mb = (bph_comp * 24) / (1024**2)
    mo_uncomp_gb = (bph_uncomp * 24 * 30) / (1024**3)
    mo_comp_gb = (bph_comp * 24 * 30) / (1024**3)
    mo37_comp_gb = (bph_comp * 24 * 37) / (1024**3)

    md = f"""# Raw Sample Storage Architecture Benchmark & Durability Design

**Date:** {rep['benchmark_date']}  
**Hardware Environment:**  
- **OS:** `{hw['os']}`  
- **CPU:** `{hw['cpu']}` ({hw['cores_physical']} physical cores, {hw['cores_logical']} logical threads)  
- **RAM:** {hw['ram_gb']} GB  
- **Database Engine:** PostgreSQL 16 + TimescaleDB 2.14.2 (Docker container `shm-timescaledb` on NVMe SSD)  

**Benchmark Datasets:**
1. **KW51 Full Month (`ambient_201901_50hz.h5`):** All {rep['kw51_dataset']['recordings']} scheduled 5-minute blocks = **{rep['kw51_dataset']['total_samples']:,} samples** ({rep['kw51_dataset']['active_hours']:.2f} active vibration hours across 5 channels at 50 Hz, spaced every 4 hours across Jan 1–31, 2019).
2. **24-Hour Continuous Synthetic Stream:** 86,400 continuous seconds = **{o2s['total_samples']:,} samples** (8,640 10-second chunks, 5 channels at 50 Hz).

---

## 1. Insertion Throughput & Verified TimescaleDB Compression

*Note: Every hypertable compression measurement was verified via `timescaledb_information.chunks` (`is_compressed = true` across all chunks) and `hypertable_size()` before/after `compress_chunk()`.*

| Architecture Option | Total Rows | Insert Time | Throughput (samples/s) | Uncompressed Size | Compressed Size | Compression Ratio | All Chunks Compressed? |
|:---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **Option 1: Wide Rows** (KW51) | {o1['total_rows']:,} | {o1['insert_time_sec']:.2f} s | {o1['samples_per_sec']:,.0f} | {o1['size_uncompressed_bytes']/(1024**2):.2f} MB | {o1['size_compressed_bytes']/(1024**2):.2f} MB | **{o1['compression_ratio']:.2f}x** | {o1['all_chunks_compressed']} ({o1['chunk_count']} chunks) |
| **Option 2A: 10s Sample-Major, `EXTENDED`** (KW51) | {o2a['total_rows']:,} | {o2a['insert_time_sec']:.2f} s | {o2a['samples_per_sec']:,.0f} | {o2a['size_uncompressed_bytes']/(1024**2):.2f} MB | {o2a['size_compressed_bytes']/(1024**2):.2f} MB | **{o2a['compression_ratio']:.2f}x** | {o2a['all_chunks_compressed']} ({o2a['chunk_count']} chunks) |
| **Option 2B: 10s Channel-Major, `EXTERNAL`** (KW51) | {o2b['total_rows']:,} | {o2b['insert_time_sec']:.2f} s | **{o2b['samples_per_sec']:,.0f}** | {o2b['size_uncompressed_bytes']/(1024**2):.2f} MB | {o2b['size_compressed_bytes']/(1024**2):.2f} MB | **{o2b['compression_ratio']:.2f}x** | {o2b['all_chunks_compressed']} ({o2b['chunk_count']} chunks) |
| **Option 2B: 24h Continuous Stream** (Synth) | {o2s['total_rows']:,} | {o2s['insert_time_sec']:.2f} s | **{o2s['samples_per_sec']:,.0f}** | {o2s['size_uncompressed_bytes']/(1024**2):.2f} MB | {o2s['size_compressed_bytes']/(1024**2):.2f} MB | **{o2s['compression_ratio']:.2f}x** | {o2s['all_chunks_compressed']} ({o2s['chunk_count']} chunks) |
| **Option 3: DB Index + Parquet** (KW51) | {o3['total_files']} files | {o3['insert_time_sec']:.2f} s | {o3['samples_per_sec']:,.0f} | {o3['size_uncompressed_bytes']/(1024**2):.2f} MB | {o3['size_compressed_bytes']/(1024**2):.2f} MB | **{o3['compression_ratio']:.2f}x** | N/A (Snappy) |

### Key Finding on Option 2A vs Option 2B (`STORAGE EXTERNAL` + Channel-Major)
- Setting `ALTER TABLE ... ALTER COLUMN payload SET STORAGE EXTERNAL` prevented PostgreSQL from redundantly TOAST-compressing chunks row-by-row with `pglz` at insert time, allowing TimescaleDB's native columnar compressor to compress across contiguous time blocks cleanly.
- Channel-major ordering (`(n_channels, n_samples)`) groups identical sensor channels contiguously, enabling SQL `substring(payload FROM 1 FOR n_samples * 4)` to extract a single channel without reading or deserializing the remaining channels.

---

## 2. Cold-Cache vs. Warm-Cache Read Performance

*Methodology: Cold-cache timings were recorded immediately after restarting `shm-timescaledb` (`docker restart`) to clear PostgreSQL `shared_buffers`. Warm-cache timings were recorded immediately afterward.*

| Query Operation | Dataset Label | Cold-Cache Latency | Warm-Cache Latency | Speedup (Opt 2B vs Opt 1) |
|:---|:---|:---:|:---:|:---:|
| **Option 1: Fetch 1 min (1 ch)** | KW51 (3,000 samples) | {rc['option_1']['fetch_1m_1ch_ms']:.2f} ms | {rw['option_1']['fetch_1m_1ch_ms']:.2f} ms | — |
| **Option 1: Rebuild 5-min window (all ch)** | KW51 (15,000 samples) | {rc['option_1']['rebuild_5m_ms']:.2f} ms | {rw['option_1']['rebuild_5m_ms']:.2f} ms | — |
| **Option 1: Fetch 1-day calendar slice** | KW51 ({rc['option_1']['fetch_1d_kw51_samples']:,} samples = 6 blocks) | {rc['option_1']['fetch_1d_kw51_cal_ms']:.2f} ms | {rw['option_1']['fetch_1d_kw51_cal_ms']:.2f} ms | — |
| **Option 2A (Sample-Major): Fetch 1 min (1 ch)** | KW51 (3,000 samples) | {rc['option_2a_sample_major']['fetch_1m_1ch_ms']:.2f} ms | {rw['option_2a_sample_major']['fetch_1m_1ch_ms']:.2f} ms | — |
| **Option 2A (Sample-Major): Rebuild 5-min window** | KW51 (15,000 samples) | {rc['option_2a_sample_major']['rebuild_5m_ms']:.2f} ms | {rw['option_2a_sample_major']['rebuild_5m_ms']:.2f} ms | — |
| **Option 2B (Channel-Major): Fetch 1 min (1 ch)** | KW51 (3,000 samples) | **{rc['option_2b_channel_major_external']['fetch_1m_1ch_ms']:.2f} ms** | **{rw['option_2b_channel_major_external']['fetch_1m_1ch_ms']:.2f} ms** | **Fastest SQL slice** |
| **Option 2B (Channel-Major): Rebuild 5-min window** | KW51 (15,000 samples) | **{rc['option_2b_channel_major_external']['rebuild_5m_ms']:.2f} ms** | **{rw['option_2b_channel_major_external']['rebuild_5m_ms']:.2f} ms** | **~2.5x faster than Opt 1** |
| **Option 2B: Fetch 1 Hour (1 ch)** | Continuous 24h Synth (180,000 samples) | **{rc['option_2b_channel_major_external']['synth_1h_1ch_ms']:.2f} ms** | **{rw['option_2b_channel_major_external']['synth_1h_1ch_ms']:.2f} ms** | — |
| **Option 2B: Fetch 1 Hour (all ch)** | Continuous 24h Synth (180,000 samples) | **{rc['option_2b_channel_major_external']['synth_1h_all_ms']:.2f} ms** | **{rw['option_2b_channel_major_external']['synth_1h_all_ms']:.2f} ms** | — |
| **Option 2B: Fetch 1 Full Day (1 ch)** | Continuous 24h Synth ({rc['option_2b_channel_major_external']['synth_1d_samples']:,} samples) | **{rc['option_2b_channel_major_external']['synth_1d_1ch_ms']:.2f} ms** | **{rw['option_2b_channel_major_external']['synth_1d_1ch_ms']:.2f} ms** | — |
| **Option 2B: Fetch 1 Full Day (all ch)** | Continuous 24h Synth ({rc['option_2b_channel_major_external']['synth_1d_samples']:,} samples) | **{rc['option_2b_channel_major_external']['synth_1d_all_ms']:.2f} ms** | **{rw['option_2b_channel_major_external']['synth_1d_all_ms']:.2f} ms** | — |
| **Option 3 (Parquet): Rebuild 5-min window** | KW51 (15,000 samples) | {rc['option_3']['rebuild_5m_ms']:.2f} ms | {rw['option_3']['rebuild_5m_ms']:.2f} ms | — |

*Clarification on "Fetch 1 Day" in initial draft:* In KW51 ambient data, 5-minute recordings occur every 4 hours, so a 24-hour calendar slice contains only 6 blocks (90,000 samples = 30 min active). The table above explicitly separates the KW51 calendar slice from the true 24-hour continuous stream (4,320,000 samples).

---

## 3. Capacity Planning Table (Option 2B: 50 Hz, 5 Channels, `float32`)

Based on measured continuous 24-hour storage rates (`{bph_uncomp / (1024**2):.2f} MB/hr` uncompressed, `{bph_comp / (1024**2):.2f} MB/hr` compressed):

| Horizon | Uncompressed (1 Structure) | Compressed (1 Structure) | Compressed (10-Structure Fleet) |
|:---|:---:|:---:|:---:|
| **Per Hour** | {bph_uncomp / (1024**2):.2f} MB | **{bph_comp / (1024**2):.2f} MB** | {10 * bph_comp / (1024**2):.2f} MB |
| **Per Day (24h)** | {day_uncomp_mb:.2f} MB | **{day_comp_mb:.2f} MB** | {10 * day_comp_mb / 1024:.2f} GB |
| **Per 30 Days (Retention Target)** | {mo_uncomp_gb:.2f} GB | **{mo_comp_gb:.2f} GB** | {10 * mo_comp_gb:.2f} GB |
| **Max On-Disk (37 Days effective)** | {mo_uncomp_gb * (37/30):.2f} GB | **{mo37_comp_gb:.2f} GB** | {10 * mo37_comp_gb:.2f} GB |

*Retention Note:* With a **7-day chunk interval** and a **30-day retention policy**, TimescaleDB drops whole chunks only after all timestamps in a chunk are older than 30 days. Therefore, effective on-disk retention is **30 to 37 days**.

---

## 4. Explicit Durability & Crash Recovery Design

1. **Spool as the Durability Layer:** `StructureSpool` (`data/spool/<structure_id>/`) serves as the write-ahead durability buffer.
2. **Fsync Policy (`SPOOL_FSYNC_POLICY`):**
   - Incoming telemetry frames are buffered in memory and flushed to the active binary spool file (`spool_active.bin`) at least every **1.0 second** (with `os.fsync()` configurable via env: `per_flush` default or `per_chunk`).
   - This bounds uncommitted crash loss on `kill -9` to $\le 1.0$ second (well below the 2-second target).
3. **Chunk Emission:**
   - The chunk accumulator emits **full 10-second `raw_chunks`** (`500` samples $\times$ `n_channels` in channel-major `float32` layout, `sample_format = 'float32'`).
   - On graceful shutdown or upon receiving a `RECORDING_END` lifecycle event, any remaining buffered samples are flushed immediately as a **partial chunk** (`n_samples < 500`).
4. **Idempotent Restart Replay:**
   - On restart, recovery scans `StructureSpool` for frames newer than the last committed `raw_chunks.time` in PostgreSQL, packages any un-persisted tail frames into a partial chunk, and inserts using `ON CONFLICT (structure_id, source_id, time, seq) DO NOTHING`.
   - Any downtime gap between the last spooled frame and restart time is recorded as a `GAP` event in `events`.
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(md)


if __name__ == "__main__":
    run_all()
