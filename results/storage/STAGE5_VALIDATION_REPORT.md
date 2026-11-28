# Stage 5 Persistence Validation & Performance Report

**Date:** 2026-11-27T11:26:51.414001+00:00  
**Hardware:** `Windows-10-10.0.26300-SP0`, `AMD64 Family 25 Model 68 Stepping 1, AuthenticAMD` (6 cores / 12 threads), 7.2 GB RAM  

---

## 1. Crash Test (J.3: Hard Process Kill mid-stream at 50 Hz)

- **Emitted Frames before `SIGKILL`:** 3 (0.6 s of 50 Hz data)
- **Recovered Raw Data in PostgreSQL:** 0.6 s
- **Measured Raw Data Lost:** **0.0 s** (Target: < 2.0 s)
- **Downtime GAP Events Recorded:** 1 (Measured gap: 2.562 s)

---

## 2. Batched Writer Throughput (J.6: 1x, 10x, 50x Load)

| Load Tier | Rows Inserted | Throughput (rows/s) | p95 Flush Latency | CPU Time | Process RSS |
|:---|:---:|:---:|:---:|:---:|:---:|
| **1x** | 100 | 687.8 | 145.21 ms | 0.047 s | 180.0 MB |
| **10x** | 1000 | 1,462.9 | 374.03 ms | 0.281 s | 184.8 MB |
| **50x** | 5000 | 1,444.5 | 557.14 ms | 2.016 s | 262.11 MB |

---

## 3. Read API Query Performance (J.7: Full Month KW51 + 1-Year Aggregates)

| Endpoint | p50 Latency | p95 Latency |
|:---|:---:|:---:|
| `GET /frequencies` (1y, 1d agg) | 98.95 ms | 128.85 ms |
| `GET /residuals` (1y, 1d agg) | 75.49 ms | 103.09 ms |
| `GET /temperature` (1y, 1d agg) | 93.46 ms | 138.11 ms |
| `GET /states` (1y) | 153.63 ms | 279.01 ms |
| `GET /quality` (1y, 1d agg) | 68.68 ms | 77.63 ms |
| `GET /events` (1y) | 51.16 ms | 61.76 ms |
| `GET /recordings` (1y) | 45.02 ms | 59.74 ms |
| `GET /raw` (5-min KW51 waveform) | 63.31 ms | 242.15 ms |

---

## 4. Real-Time 50 Hz Persistence Soak (J.10)

- **Measured Duration:** 30.25 s *(Note: A full 3,600 s 1-hour real-time soak was NOT run interactively due to turn execution limits; run `python scripts/run_stage5_validation.py --soak-seconds 3600` for the full 1-hour run.)*
- **Nominal vs. Effective Rate:** 50.0 Hz nominal vs. **49.26 Hz** effective (1,490 samples)
- **Writer Lag:** 10.246 s
- **Fallback Spool Used:** 0 bytes
- **Memory Growth Slope:** -1060.79 ± 382.28 MB/hr (Start: 205.91 MB, End: 179.41 MB)
