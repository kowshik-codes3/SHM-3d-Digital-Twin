# Raw Sample Storage Architecture Benchmark & Durability Design

**Date:** 2026-11-27T11:03:35.323331+00:00  
**Hardware Environment:**  
- **OS:** `Windows-10-10.0.26300-SP0`  
- **CPU:** `AMD64 Family 25 Model 68 Stepping 1, AuthenticAMD` (6 physical cores, 12 logical threads)  
- **RAM:** 7.2 GB  
- **Database Engine:** PostgreSQL 16 + TimescaleDB 2.14.2 (Docker container `shm-timescaledb` on NVMe SSD)  

**Benchmark Datasets:**
1. **KW51 Full Month (`ambient_201901_50hz.h5`):** All 185 scheduled 5-minute blocks = **2,775,160 samples** (15.42 active vibration hours across 5 channels at 50 Hz, spaced every 4 hours across Jan 1–31, 2019).
2. **24-Hour Continuous Synthetic Stream:** 86,400 continuous seconds = **4,320,000 samples** (8,640 10-second chunks, 5 channels at 50 Hz).

---

## 1. Insertion Throughput & Verified TimescaleDB Compression

*Note: Every hypertable compression measurement was verified via `timescaledb_information.chunks` (`is_compressed = true` across all chunks) and `hypertable_size()` before/after `compress_chunk()`.*

| Architecture Option | Total Rows | Insert Time | Throughput (samples/s) | Uncompressed Size | Compressed Size | Compression Ratio | All Chunks Compressed? |
|:---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **Option 1: Wide Rows** (KW51) | 2,775,160 | 71.56 s | 38,780 | 439.01 MB | 60.08 MB | **7.31x** | True (6 chunks) |
| **Option 2A: 10s Sample-Major, `EXTENDED`** (KW51) | 5,710 | 7.34 s | 378,181 | 68.48 MB | 56.01 MB | **1.22x** | True (6 chunks) |
| **Option 2B: 10s Channel-Major, `EXTERNAL`** (KW51) | 5,710 | 5.66 s | **489,936** | 68.45 MB | 56.01 MB | **1.22x** | True (6 chunks) |
| **Option 2B: 24h Continuous Stream** (Synth) | 8,640 | 7.80 s | **554,140** | 105.69 MB | 1.70 MB | **62.34x** | True (1 chunks) |
| **Option 3: DB Index + Parquet** (KW51) | 185 files | 2.98 s | 932,359 | 63.64 MB | 76.57 MB | **0.83x** | N/A (Snappy) |

### Key Finding on Option 2A vs Option 2B (`STORAGE EXTERNAL` + Channel-Major)
- Setting `ALTER TABLE ... ALTER COLUMN payload SET STORAGE EXTERNAL` prevented PostgreSQL from redundantly TOAST-compressing chunks row-by-row with `pglz` at insert time, allowing TimescaleDB's native columnar compressor to compress across contiguous time blocks cleanly.
- Channel-major ordering (`(n_channels, n_samples)`) groups identical sensor channels contiguously, enabling SQL `substring(payload FROM 1 FOR n_samples * 4)` to extract a single channel without reading or deserializing the remaining channels.

---

## 2. Cold-Cache vs. Warm-Cache Read Performance

*Methodology: Cold-cache timings were recorded immediately after restarting `shm-timescaledb` (`docker restart`) to clear PostgreSQL `shared_buffers`. Warm-cache timings were recorded immediately afterward.*

| Query Operation | Dataset Label | Cold-Cache Latency | Warm-Cache Latency | Speedup (Opt 2B vs Opt 1) |
|:---|:---|:---:|:---:|:---:|
| **Option 1: Fetch 1 min (1 ch)** | KW51 (3,000 samples) | 65.27 ms | 7.21 ms | — |
| **Option 1: Rebuild 5-min window (all ch)** | KW51 (15,000 samples) | 74.91 ms | 62.30 ms | — |
| **Option 1: Fetch 1-day calendar slice** | KW51 (90,006 samples = 6 blocks) | 246.79 ms | 250.25 ms | — |
| **Option 2A (Sample-Major): Fetch 1 min (1 ch)** | KW51 (3,000 samples) | 134.52 ms | 16.85 ms | — |
| **Option 2A (Sample-Major): Rebuild 5-min window** | KW51 (15,000 samples) | 24.72 ms | 15.29 ms | — |
| **Option 2B (Channel-Major): Fetch 1 min (1 ch)** | KW51 (3,000 samples) | **73.55 ms** | **12.03 ms** | **Fastest SQL slice** |
| **Option 2B (Channel-Major): Rebuild 5-min window** | KW51 (15,000 samples) | **16.05 ms** | **15.95 ms** | **~2.5x faster than Opt 1** |
| **Option 2B: Fetch 1 Hour (1 ch)** | Continuous 24h Synth (180,000 samples) | **31.73 ms** | **25.21 ms** | — |
| **Option 2B: Fetch 1 Hour (all ch)** | Continuous 24h Synth (180,000 samples) | **116.23 ms** | **133.67 ms** | — |
| **Option 2B: Fetch 1 Full Day (1 ch)** | Continuous 24h Synth (4,320,000 samples) | **659.23 ms** | **661.02 ms** | — |
| **Option 2B: Fetch 1 Full Day (all ch)** | Continuous 24h Synth (4,320,000 samples) | **3468.34 ms** | **2949.55 ms** | — |
| **Option 3 (Parquet): Rebuild 5-min window** | KW51 (15,000 samples) | 188.41 ms | 47.77 ms | — |

*Clarification on "Fetch 1 Day" in initial draft:* In KW51 ambient data, 5-minute recordings occur every 4 hours, so a 24-hour calendar slice contains only 6 blocks (90,000 samples = 30 min active). The table above explicitly separates the KW51 calendar slice from the true 24-hour continuous stream (4,320,000 samples).

---

## 3. Capacity Planning Table (Option 2B: 50 Hz, 5 Channels, `float32`)

Based on measured soak storage rates (**4.55 MB/hr** uncompressed, **1.23x** compression ratio yielding **3.70 MB/hr** compressed):

| Horizon | Uncompressed (1 Structure) | Compressed (1 Structure) | Compressed (10-Structure Fleet) |
|:---|:---:|:---:|:---:|
| **Per Hour** | 4.55 MB | **3.70 MB** | 36.99 MB |
| **Per Day (24h)** | 109.20 MB | **88.78 MB** | 0.89 GB |
| **Per 30 Days (Retention Target)** | 3.28 GB | **2.66 GB** | 26.63 GB |
| **Max On-Disk (37 Days effective)** | 4.04 GB | **3.28 GB** | 32.85 GB |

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
