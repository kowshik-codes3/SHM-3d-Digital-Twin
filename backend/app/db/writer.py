"""Batched Asynchronous Database Writer with Backpressure & Disk Spool Fallback.

Implements Stage 5 Section D:
1. Buffers writes per table and flushes on batch size OR time deadline (default 1.0s).
2. Accumulates incoming 50 Hz frames into 10-second channel-major float32 raw_chunks
   (plus partial chunks on RECORDING_END or graceful shutdown).
3. Non-blocking enqueue API so ingestion and detectors never stall.
4. Bounded in-memory queue with local disk spool fallback (data/spool/_db_fallback)
   when PostgreSQL is slow or unreachable, draining idempotently on reconnect.
5. Evicts oldest raw_chunks first if spool cap is exceeded, never dropping events
   or structure_states, and emits a GAP event.
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

from app.core.config import settings
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.ingestion.base import Frame

logger = logging.getLogger("SHM.DatabaseWriter")


class RawChunkAccumulator:
    """Accumulates streaming Frames into 10-second channel-major float32 chunks."""

    def __init__(self, chunk_seconds: float = 10.0) -> None:
        self.chunk_seconds = float(chunk_seconds)
        # Key: (structure_id, source_id, run_namespace) -> dict state
        self._buffers: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._seq_counters: Dict[Tuple[str, str], int] = {}

    def add_frame(
        self,
        frame: Frame,
        org_id: str = "default_org",
        run_namespace: str = "live",
        recording_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Append frame samples and return 0 or more completed 10s raw_chunks dicts."""
        key = (frame.structure_id, frame.source_id, run_namespace)
        target_samples = max(1, int(round(frame.fs * self.chunk_seconds)))

        buf = self._buffers.get(key)
        if buf is None:
            buf = {
                "t0_ns": frame.t0,
                "fs": float(frame.fs),
                "sensor_ids": list(frame.sensor_ids),
                "org_id": org_id,
                "recording_id": recording_id,
                "arrays": [],
                "n_samples": 0,
                "quality_flags": dict(frame.flags) if frame.flags else {},
            }
            self._buffers[key] = buf

        # If sensor list or fs changed mid-stream, flush partial first
        if buf["sensor_ids"] != list(frame.sensor_ids) or abs(buf["fs"] - float(frame.fs)) > 1e-3:
            emitted = self.flush_key(key)
            buf = {
                "t0_ns": frame.t0,
                "fs": float(frame.fs),
                "sensor_ids": list(frame.sensor_ids),
                "org_id": org_id,
                "recording_id": recording_id,
                "arrays": [np.asarray(frame.samples, dtype=np.float32)],
                "n_samples": frame.n_samples,
                "quality_flags": dict(frame.flags) if frame.flags else {},
            }
            self._buffers[key] = buf
            return emitted

        arr = np.asarray(frame.samples, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        buf["arrays"].append(arr)
        buf["n_samples"] += arr.shape[0]
        if frame.flags:
            buf["quality_flags"].update(frame.flags)
        if recording_id is not None:
            buf["recording_id"] = recording_id

        completed: List[Dict[str, Any]] = []
        while buf["n_samples"] >= target_samples:
            combined = np.concatenate(buf["arrays"], axis=0)
            chunk_arr = combined[:target_samples]
            rem_arr = combined[target_samples:]

            completed.append(self._build_chunk_row(key, buf, chunk_arr))

            # Advance buffer to remainder
            if len(rem_arr) > 0:
                advance_ns = int(round((target_samples / buf["fs"]) * 1_000_000_000))
                buf["t0_ns"] += advance_ns
                buf["arrays"] = [rem_arr]
                buf["n_samples"] = rem_arr.shape[0]
            else:
                self._buffers.pop(key, None)
                break

        return completed

    def flush_key(self, key: Tuple[str, str, str]) -> List[Dict[str, Any]]:
        """Flush any partial chunk for a specific (structure_id, source_id, run_namespace)."""
        buf = self._buffers.pop(key, None)
        if not buf or buf["n_samples"] == 0:
            return []
        combined = np.concatenate(buf["arrays"], axis=0)
        return [self._build_chunk_row(key, buf, combined)]

    def flush_structure(self, structure_id: str) -> List[Dict[str, Any]]:
        """Flush all partial chunks for a structure (called on RECORDING_END or shutdown)."""
        keys = [k for k in list(self._buffers.keys()) if k[0] == structure_id]
        out: List[Dict[str, Any]] = []
        for k in keys:
            out.extend(self.flush_key(k))
        return out

    def flush_all(self) -> List[Dict[str, Any]]:
        """Flush all partial chunks across all structures."""
        out: List[Dict[str, Any]] = []
        for k in list(self._buffers.keys()):
            out.extend(self.flush_key(k))
        return out

    def _build_chunk_row(
        self,
        key: Tuple[str, str, str],
        buf: Dict[str, Any],
        arr_samples_x_ch: np.ndarray,
    ) -> Dict[str, Any]:
        structure_id, source_id, run_namespace = key
        seq_key = (structure_id, source_id)
        seq = self._seq_counters.get(seq_key, 0)
        self._seq_counters[seq_key] = seq + 1

        # Channel-major float32 layout: shape (n_channels, n_samples) contiguous bytes
        chan_major = np.ascontiguousarray(arr_samples_x_ch.T, dtype=np.float32)
        payload = chan_major.tobytes()
        checksum = hashlib.sha256(payload).hexdigest()
        t0_dt = datetime.datetime.fromtimestamp(buf["t0_ns"] / 1_000_000_000.0, tz=datetime.timezone.utc)

        return {
            "time": t0_dt,
            "structure_id": structure_id,
            "source_id": source_id,
            "seq": seq,
            "org_id": buf["org_id"],
            "fs": float(buf["fs"]),
            "n_samples": int(arr_samples_x_ch.shape[0]),
            "sensor_ids": list(buf["sensor_ids"]),
            "sample_format": "float32",
            "payload": payload,
            "quality_flags": dict(buf["quality_flags"]),
            "recording_id": buf["recording_id"],
            "run_namespace": run_namespace,
            "checksum_sha256": checksum,
        }


class DatabaseWriter:
    """Async batched persistence worker with bounded queue and disk spool fallback."""

    def __init__(
        self,
        repo: Optional[TimeseriesRepository] = None,
        batch_size: Optional[int] = None,
        flush_interval_sec: Optional[float] = None,
        queue_max_size: Optional[int] = None,
        spool_dir: Optional[Path | str] = None,
        spool_max_bytes: Optional[int] = None,
        fsync_policy: Optional[str] = None,
        chunk_seconds: Optional[float] = None,
    ) -> None:
        self.repo = repo or TimeseriesRepository()
        self.batch_size = int(batch_size or settings.WRITER_BATCH_SIZE)
        self.flush_interval_sec = float(flush_interval_sec or settings.WRITER_FLUSH_INTERVAL_SEC)
        self.queue_max_size = int(queue_max_size or settings.WRITER_QUEUE_MAX_SIZE)
        self.spool_dir = Path(spool_dir or settings.DB_SPOOL_DIR)
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.spool_max_bytes = int(spool_max_bytes or settings.DB_SPOOL_MAX_BYTES)
        self.fsync_policy = str(fsync_policy or settings.SPOOL_FSYNC_POLICY)
        self.chunk_accumulator = RawChunkAccumulator(chunk_seconds=chunk_seconds or settings.RAW_CHUNK_SECONDS)

        self._queue: Deque[Tuple[str, Dict[str, Any]]] = deque()
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._flush_event: Optional[asyncio.Event] = None

        # Health & Metrics
        self.db_healthy: bool = True
        self._rows_written_total: int = 0
        self._failed_batches: int = 0
        self._last_flush_latency_ms: float = 0.0
        self._latencies_ms: Deque[float] = deque(maxlen=200)
        self._lag_seconds: float = 0.0
        self._start_time: float = time.monotonic()
        self._spool_seq: int = 0

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._start_time = time.monotonic()
        self._flush_event = asyncio.Event()
        self._task = asyncio.create_task(self._worker_loop(), name="DatabaseWriterLoop")
        logger.info(
            f"DatabaseWriter started (batch_size={self.batch_size}, "
            f"flush_interval={self.flush_interval_sec}s, queue_max={self.queue_max_size})"
        )

    async def stop(self) -> None:
        if not self._running:
            return
        # Flush any partial raw chunks cleanly before shutting down
        for row in self.chunk_accumulator.flush_all():
            self._enqueue_item("raw_chunks", row)

        self._running = False
        if self._flush_event is not None:
            self._flush_event.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=10.0)
            except asyncio.TimeoutError:
                self._task.cancel()
        self._task = None
        self._flush_event = None
        # Final synchronous drain attempt
        await self.flush_once()
        logger.info("DatabaseWriter stopped cleanly.")

    # ── Non-Blocking Enqueue API ───────────────────────────────────────────────

    def enqueue_frame(
        self,
        frame: Frame,
        org_id: str = "default_org",
        run_namespace: str = "live",
        recording_id: Optional[str] = None,
    ) -> None:
        """Accumulate incoming frame; emit completed 10s chunks non-blockingly."""
        chunks = self.chunk_accumulator.add_frame(
            frame, org_id=org_id, run_namespace=run_namespace, recording_id=recording_id
        )
        for chunk in chunks:
            self._enqueue_item("raw_chunks", chunk)

    def flush_partial_chunks(self, structure_id: str) -> None:
        """Emit partial chunks on RECORDING_END or structure shutdown."""
        for chunk in self.chunk_accumulator.flush_structure(structure_id):
            self._enqueue_item("raw_chunks", chunk)

    def enqueue_quality_block(self, row: Dict[str, Any]) -> None:
        self._enqueue_item("quality_blocks", row)

    def enqueue_spectral_estimate(self, row: Dict[str, Any]) -> None:
        self._enqueue_item("spectral_estimates", row)

    def enqueue_detector_output(self, row: Dict[str, Any]) -> None:
        self._enqueue_item("detector_outputs", row)

    def enqueue_structure_state(self, row: Dict[str, Any]) -> None:
        self._enqueue_item("structure_states", row)

    def enqueue_drift_advisory(self, row: Dict[str, Any]) -> None:
        self._enqueue_item("drift_advisory", row)

    def enqueue_event(self, row: Dict[str, Any]) -> None:
        self._enqueue_item("events", row)

    def _enqueue_item(self, table: str, row: Dict[str, Any]) -> None:
        """Non-blocking enqueue; spills to disk if in-memory queue hits capacity."""
        if len(self._queue) >= self.queue_max_size:
            # Spill oldest batch from memory queue to disk to relieve pressure
            spilled: Dict[str, List[Dict[str, Any]]] = {}
            drain_count = min(len(self._queue), max(1, self.batch_size // 2))
            for _ in range(drain_count):
                t, r = self._queue.popleft()
                spilled.setdefault(t, []).append(r)
            self._spill_to_disk(spilled)

        self._queue.append((table, row))
        if len(self._queue) >= self.batch_size and self._flush_event is not None:
            self._flush_event.set()

    # ── Background Flush Worker ────────────────────────────────────────────────

    async def _worker_loop(self) -> None:
        while self._running or len(self._queue) > 0:
            if self._flush_event is not None:
                try:
                    await asyncio.wait_for(self._flush_event.wait(), timeout=self.flush_interval_sec)
                except asyncio.TimeoutError:
                    pass
                self._flush_event.clear()
            else:
                await asyncio.sleep(self.flush_interval_sec)
            await self.flush_once()

    async def flush_once(self) -> int:
        """Flush pending disk spool (if any) and current in-memory queue batch."""
        total_flushed = 0

        # 1. Drain disk fallback spool first if files exist
        if self._has_spool_files():
            drained = await self._drain_spool_files()
            total_flushed += drained
            if not self.db_healthy:
                # Still offline; spill current in-memory items too if queue growing
                if len(self._queue) >= self.batch_size:
                    batch = self._pop_batch()
                    self._spill_to_disk(batch)
                return total_flushed

        # 2. Drain in-memory queue
        if not self._queue:
            return total_flushed

        batch = self._pop_batch()
        t_start = time.perf_counter()
        try:
            written = await self._write_batch_to_db(batch)
            latency_ms = (time.perf_counter() - t_start) * 1000.0
            self._last_flush_latency_ms = latency_ms
            self._latencies_ms.append(latency_ms)
            self._rows_written_total += written
            self.db_healthy = True
            self._update_lag(batch)
            total_flushed += written
        except Exception as exc:
            self._failed_batches += 1
            was_healthy = self.db_healthy
            self.db_healthy = False
            logger.error(f"DatabaseWriter batch flush failed (spilling to disk): {exc}")
            self._spill_to_disk(batch)
            if was_healthy:
                # Record DB_DEGRADED event into fallback spool
                self._spill_to_disk({
                    "events": [{
                        "org_id": self._infer_org_id(batch),
                        "structure_id": self._infer_structure_id(batch),
                        "type": "DB_DEGRADED",
                        "severity": "CRITICAL",
                        "started_at": datetime.datetime.now(datetime.timezone.utc),
                        "summary": f"Database flush failed: {exc}",
                        "evidence": {"error": str(exc)},
                    }]
                })

        return total_flushed

    def _pop_batch(self) -> Dict[str, List[Dict[str, Any]]]:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        count = 0
        while self._queue and count < self.batch_size:
            table, row = self._queue.popleft()
            grouped.setdefault(table, []).append(row)
            count += 1
        return grouped

    async def _write_batch_to_db(self, grouped: Dict[str, List[Dict[str, Any]]]) -> int:
        """Persist grouped batches to PostgreSQL in dependency-safe order."""
        total = 0
        if "events" in grouped:
            ids = await self.repo.insert_events(grouped["events"])
            total += len(ids)
        if "raw_chunks" in grouped:
            total += await self.repo.insert_raw_chunks(grouped["raw_chunks"])
        if "quality_blocks" in grouped:
            total += await self.repo.insert_quality_blocks(grouped["quality_blocks"])
        if "spectral_estimates" in grouped:
            total += await self.repo.insert_spectral_estimates(grouped["spectral_estimates"])
        if "detector_outputs" in grouped:
            total += await self.repo.insert_detector_outputs(grouped["detector_outputs"])
        if "structure_states" in grouped:
            total += await self.repo.insert_structure_states(grouped["structure_states"])
        if "drift_advisory" in grouped:
            total += await self.repo.insert_drift_advisories(grouped["drift_advisory"])
        return total

    # ── Disk Fallback Spool (Serialization, Eviction, Drain) ───────────────────

    def _serialize_row(self, table: str, row: Dict[str, Any]) -> str:
        clean = {}
        for k, v in row.items():
            if isinstance(v, datetime.datetime):
                clean[k] = {"__dt__": v.isoformat()}
            elif isinstance(v, (bytes, bytearray)):
                clean[k] = {"__bytes__": base64.b64encode(bytes(v)).decode("ascii")}
            else:
                clean[k] = v
        return json.dumps({"table": table, "row": clean})

    def _deserialize_row(self, line: str) -> Tuple[str, Dict[str, Any]]:
        obj = json.loads(line)
        row = {}
        for k, v in obj["row"].items():
            if isinstance(v, dict) and "__dt__" in v:
                row[k] = datetime.datetime.fromisoformat(v["__dt__"])
            elif isinstance(v, dict) and "__bytes__" in v:
                row[k] = base64.b64decode(v["__bytes__"])
            else:
                row[k] = v
        return obj["table"], row

    def _spill_to_disk(self, grouped: Dict[str, List[Dict[str, Any]]]) -> None:
        """Write failed/overflow batches to local fallback spool with priority preservation."""
        self._enforce_spool_cap()
        self._spool_seq += 1
        # Priority tags in filename so raw_chunks can be evicted before events/states
        has_raw_only = list(grouped.keys()) == ["raw_chunks"]
        prefix = "raw" if has_raw_only else "prio"
        fname = self.spool_dir / f"{int(time.time() * 1000)}_{self._spool_seq:06d}_{prefix}.jsonl"

        with open(fname, "w", encoding="utf-8") as f:
            for table, rows in grouped.items():
                for r in rows:
                    f.write(self._serialize_row(table, r) + "\n")
            if self.fsync_policy in ("per_flush", "per_chunk"):
                f.flush()
                os.fsync(f.fileno())

    def _enforce_spool_cap(self) -> None:
        """If fallback spool exceeds max_bytes, drop oldest raw_chunks files first, never events/states."""
        files = sorted(self.spool_dir.glob("*.jsonl"))
        total_size = sum(f.stat().st_size for f in files)
        if total_size < self.spool_max_bytes:
            return

        dropped_raw_files = 0
        affected_structure_id = "system"
        for f in files:
            if total_size < self.spool_max_bytes:
                break
            if f.name.endswith("_raw.jsonl"):
                try:
                    first_line = f.read_text(encoding="utf-8").splitlines()[0]
                    _, row = self._deserialize_row(first_line)
                    if "structure_id" in row:
                        affected_structure_id = str(row["structure_id"])
                except Exception:
                    pass
                sz = f.stat().st_size
                f.unlink(missing_ok=True)
                total_size -= sz
                dropped_raw_files += 1

        if dropped_raw_files > 0:
            logger.warning(
                f"Fallback spool exceeded cap ({self.spool_max_bytes} bytes); "
                f"evicted {dropped_raw_files} oldest raw_chunks spool files and recorded GAP event."
            )
            # Record GAP event directly to prio spool
            self._spool_seq += 1
            gap_fname = self.spool_dir / f"{int(time.time() * 1000)}_{self._spool_seq:06d}_prio.jsonl"
            gap_row = {
                "org_id": "default_org",
                "structure_id": affected_structure_id,
                "type": "GAP",
                "severity": "WARNING",
                "started_at": datetime.datetime.now(datetime.timezone.utc),
                "summary": f"Fallback spool limit reached: evicted {dropped_raw_files} raw_chunk batches",
                "evidence": {"evicted_raw_files": dropped_raw_files},
            }
            with open(gap_fname, "w", encoding="utf-8") as gf:
                gf.write(self._serialize_row("events", gap_row) + "\n")

    def _has_spool_files(self) -> bool:
        return any(self.spool_dir.glob("*.jsonl"))

    async def _drain_spool_files(self) -> int:
        files = sorted(self.spool_dir.glob("*.jsonl"))
        total_drained = 0
        for f in files:
            grouped: Dict[str, List[Dict[str, Any]]] = {}
            with open(f, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    t, r = self._deserialize_row(line)
                    grouped.setdefault(t, []).append(r)
            try:
                written = await self._write_batch_to_db(grouped)
                f.unlink(missing_ok=True)
                self._rows_written_total += written
                self.db_healthy = True
                total_drained += written
            except Exception as exc:
                self.db_healthy = False
                self._failed_batches += 1
                logger.warning(f"Spool drain paused (DB still unavailable): {exc}")
                break
        return total_drained

    def _infer_structure_id(self, grouped: Dict[str, List[Dict[str, Any]]]) -> str:
        for rows in grouped.values():
            if rows and "structure_id" in rows[0]:
                return str(rows[0]["structure_id"])
        return "system"

    def _infer_org_id(self, grouped: Dict[str, List[Dict[str, Any]]]) -> str:
        for rows in grouped.values():
            if rows and "org_id" in rows[0]:
                return str(rows[0]["org_id"])
        return "default_org"

    def _update_lag(self, grouped: Dict[str, List[Dict[str, Any]]]) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        latest_ts: Optional[datetime.datetime] = None
        for rows in grouped.values():
            for r in rows:
                ts = r.get("time") or r.get("started_at")
                if isinstance(ts, datetime.datetime):
                    if latest_ts is None or ts > latest_ts:
                        latest_ts = ts
        if latest_ts is not None:
            self._lag_seconds = max(0.0, (now - latest_ts).total_seconds())

    def get_metrics(self) -> Dict[str, Any]:
        elapsed = max(0.001, time.monotonic() - self._start_time)
        spool_bytes = sum(f.stat().st_size for f in self.spool_dir.glob("*.jsonl"))
        p95_ms = float(np.percentile(list(self._latencies_ms), 95)) if self._latencies_ms else 0.0
        return {
            "db_healthy": self.db_healthy,
            "rows_written_total": self._rows_written_total,
            "rows_per_second": round(self._rows_written_total / elapsed, 2),
            "queue_depth": len(self._queue),
            "last_flush_latency_ms": round(self._last_flush_latency_ms, 2),
            "p95_flush_latency_ms": round(p95_ms, 2),
            "spool_bytes": spool_bytes,
            "failed_batches": self._failed_batches,
            "lag_seconds": round(self._lag_seconds, 3),
        }
