"""Startup Recovery, Gap Detection, Detector State Restoration, and Backfill Engine.

Implements Stage 5 Section F:
1. Scans StructureSpool for un-persisted frames newer than the latest DB raw_chunks
   timestamp, packages them into partial chunks, and writes them idempotently.
2. Marks any elapsed downtime between last persisted/spooled sample and startup as a
   GAP event in `events` (never fabricating samples).
3. Detector State Invalidation Rule:
   - If downtime gap < 2 * detector.window_sec (e.g. < 600s for 5-min spectral tracking),
     previous EWMA/CUSUM and persistence counters may be restored.
   - If downtime gap >= 2 * detector.window_sec, detector EWMA/CUSUM and persistence
     counters are invalidated back to baseline to avoid false drift alarms across gaps.
4. Backfill/Reprocess job: re-runs a detector over a stored raw_chunks time range and
   persists its outputs under that detector version + run_namespace without modifying originals.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional

import numpy as np

from app.db.repositories.read_repository import ReadRepository
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import RawChunkAccumulator
from app.detectors.base import BaseDetector
from app.ingestion.db_replay_source import DatabaseReplaySource
from app.ingestion.spool import StructureSpool

logger = logging.getLogger("SHM.Recovery")


async def recover_structure_on_startup(
    structure_id: str,
    ts_repo: TimeseriesRepository,
    read_repo: ReadRepository,
    spool: StructureSpool,
    now_dt: Optional[datetime.datetime] = None,
    detector_window_sec: float = 300.0,
    org_id: str = "default_org",
) -> Dict[str, Any]:
    """Recover un-persisted spool frames to DB, mark downtime GAP, and determine state validity."""
    curr_dt = now_dt or datetime.datetime.now(datetime.timezone.utc)
    latest_db_dt = await ts_repo.get_latest_raw_chunk_time(structure_id, run_namespace="live")

    min_t0_ns = int(latest_db_dt.timestamp() * 1_000_000_000) if latest_db_dt else 0
    unpersisted_frames = spool.read_since(min_t0_ns=min_t0_ns)

    recovered_chunks = 0
    last_seen_dt = latest_db_dt

    if unpersisted_frames:
        acc = RawChunkAccumulator(chunk_seconds=10.0)
        chunks_to_write: List[Dict[str, Any]] = []
        for f in unpersisted_frames:
            # Skip frames strictly older than last DB chunk start if already persisted
            if latest_db_dt and f.t0 <= min_t0_ns:
                continue
            chunks_to_write.extend(acc.add_frame(f, org_id=org_id, run_namespace="live"))
            f_end_dt = datetime.datetime.fromtimestamp(f.t_end / 1_000_000_000.0, tz=datetime.timezone.utc)
            if last_seen_dt is None or f_end_dt > last_seen_dt:
                last_seen_dt = f_end_dt

        # Flush tail as partial chunk
        chunks_to_write.extend(acc.flush_structure(structure_id))
        if chunks_to_write:
            recovered_chunks = await ts_repo.insert_raw_chunks(chunks_to_write)
            logger.info(f"[{structure_id}] Recovered {recovered_chunks} partial/full chunks from spool to PostgreSQL.")

    gap_seconds = 0.0
    gap_recorded = False
    state_invalidated = False

    if last_seen_dt is not None:
        gap_seconds = max(0.0, (curr_dt - last_seen_dt).total_seconds())
        # Mark GAP if downtime exceeds 2 seconds
        if gap_seconds > 2.0:
            await ts_repo.insert_events([{
                "org_id": org_id,
                "structure_id": structure_id,
                "type": "GAP",
                "severity": "INFO",
                "started_at": last_seen_dt,
                "ended_at": curr_dt,
                "summary": f"Service restart downtime GAP of {gap_seconds:.2f}s",
                "evidence": {
                    "last_seen_utc": last_seen_dt.isoformat(),
                    "restarted_utc": curr_dt.isoformat(),
                    "gap_seconds": round(gap_seconds, 3),
                    "recovered_chunks": recovered_chunks,
                },
            }])
            gap_recorded = True

        # State invalidation rule: gap >= 2 * window_sec invalidates EWMA/CUSUM & persistence counters
        if gap_seconds >= 2.0 * detector_window_sec:
            state_invalidated = True

    return {
        "structure_id": structure_id,
        "recovered_chunks": recovered_chunks,
        "gap_seconds": round(gap_seconds, 3),
        "gap_recorded": gap_recorded,
        "state_invalidated": state_invalidated,
    }


async def backfill_detector_version(
    structure_id: str,
    detector: BaseDetector,
    t_from: datetime.datetime,
    t_to: datetime.datetime,
    ts_repo: TimeseriesRepository,
    config_hash: str = "backfill",
    run_namespace: Optional[str] = None,
    org_id: str = "default_org",
) -> Dict[str, Any]:
    """Re-run a detector version over stored raw_chunks and persist under an isolated namespace."""
    ns = run_namespace or f"backfill_{detector.detector_id}_{detector.version}"
    source = DatabaseReplaySource(
        structure_id=structure_id,
        t_from=t_from,
        t_to=t_to,
        speed=0.0,
        source_namespace="live",
        replay_namespace=ns,
    )

    outputs_batch: List[Dict[str, Any]] = []
    from app.ingestion.base import Frame

    async for item in source.stream():
        if isinstance(item, Frame):
            out = detector.update(item.samples)
            if out is not None:
                out_dt = datetime.datetime.fromtimestamp(out.timestamp, tz=datetime.timezone.utc)
                outputs_batch.append({
                    "time": out_dt,
                    "structure_id": structure_id,
                    "detector_id": detector.detector_id,
                    "detector_version": str(detector.version),
                    "run_namespace": ns,
                    "org_id": org_id,
                    "config_hash": config_hash,
                    "state": str(out.state),
                    "score": float(out.score),
                    "score_detail": dict(out.details),
                    "reason": out.reason,
                    "cadence_seconds": float(out.update_cadence_seconds),
                    "confidence": float(out.provenance.get("confidence", 1.0)),
                })

    inserted = await ts_repo.insert_detector_outputs(outputs_batch)
    return {
        "structure_id": structure_id,
        "detector_id": detector.detector_id,
        "version": str(detector.version),
        "run_namespace": ns,
        "outputs_generated": len(outputs_batch),
        "outputs_inserted": inserted,
    }
