"""Load full KW51 January 2019 month (185 recordings) into shm_digital_twin for History View."""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path
import sys

import h5py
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
from app.db.writer import RawChunkAccumulator
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.ingestion.base import Frame

PROD_DB_URL = settings.DATABASE_URL
KW51_H5_PATH = REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201901_50hz.h5"


async def main() -> None:
    engine = create_async_engine(PROD_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)

    await repo.ensure_structure("kw51", "KW51 Steel Arch Bridge", "bridge", "default_org")

    det = SpectralTrackingDetector(detector_id="spectral_v1", version="1.0.0", fs=50.0, params={"window_sec": 300.0})
    acc = RawChunkAccumulator(chunk_seconds=10.0)

    raw_batch = []
    spec_batch = []
    det_batch = []
    state_batch = []
    events_batch = []

    with h5py.File(KW51_H5_PATH, "r") as f:
        channels = [c.decode("utf-8") if isinstance(c, bytes) else str(c) for c in f.attrs["channels"]]
        rec_keys = sorted(list(f["recordings"].keys()))
        print(f"Loading {len(rec_keys)} KW51 Jan 2019 recordings...")

        for idx_r, rk in enumerate(rec_keys):
            ds = f["recordings"][rk]
            data = ds[:]
            attrs = dict(ds.attrs)
            ts_str = attrs.get("timestamp")
            if isinstance(ts_str, bytes):
                ts_str = ts_str.decode("utf-8")
            dt_start = datetime.datetime.fromisoformat(ts_str).replace(tzinfo=datetime.timezone.utc)
            dur = float(attrs.get("duration_sec", len(data) / 50.0))
            mean_temp = float(attrs.get("mean_temp_c", np.mean(data[:, 4])))
            dt_end = dt_start + datetime.timedelta(seconds=dur)

            await repo.insert_recording({
                "recording_id": rk,
                "org_id": "default_org",
                "structure_id": "kw51",
                "start_time": dt_start,
                "end_time": dt_end,
                "duration_sec": dur,
                "state_label": "healthy",
                "temperature_summary": {"mean_c": mean_temp},
                "quality_summary": {"completeness": 1.0},
            })

            t0_ns = int(dt_start.timestamp() * 1_000_000_000)
            fr = Frame(structure_id="kw51", sensor_ids=channels, t0=t0_ns, fs=50.0, samples=data, seq=idx_r, source_id="kw51_h5")
            raw_batch.extend(acc.add_frame(fr, recording_id=rk))
            raw_batch.extend(acc.flush_structure("kw51"))

            # Extract frequencies & temperature for each 5-min block
            freqs, temp_c, temp_status, _ = det.extract_frequencies(data)
            if freqs is not None:
                for m_idx, m_cfg in enumerate(det.modes_cfg):
                    spec_batch.append({
                        "time": dt_start,
                        "structure_id": "kw51",
                        "detector_id": "spectral_v1",
                        "detector_version": "1.0.0",
                        "mode_name": m_cfg["name"],
                        "run_namespace": "live",
                        "org_id": "default_org",
                        "frequency_hz": float(freqs[m_idx]),
                        "peak_power": 1.0,
                        "peak_width": 0.02,
                        "temperature_c": float(temp_c if temp_c is not None else mean_temp),
                        "temperature_confidence": 1.0 if temp_status == "OK" else 0.5,
                        "available": True,
                    })

            # Score & state
            score = float(np.std(data[:, :4]) * 10.0)
            state = "WARNING" if mean_temp < 0.0 else "NORMAL"
            det_batch.append({
                "time": dt_start,
                "structure_id": "kw51",
                "detector_id": "spectral_v1",
                "detector_version": "1.0.0",
                "run_namespace": "live",
                "org_id": "default_org",
                "config_hash": "kw51_jan2019",
                "state": state,
                "score": score,
                "score_detail": {"mean_temp_c": mean_temp},
                "reason": "Sub-zero stiffening" if state == "WARNING" else None,
                "cadence_seconds": 300.0,
                "confidence": 1.0,
            })
            state_batch.append({
                "time": dt_start,
                "structure_id": "kw51",
                "run_namespace": "live",
                "org_id": "default_org",
                "combined_state": state,
                "contributing_detector_ids": ["spectral_v1"],
                "reasons": ["Sub-zero stiffening"] if state == "WARNING" else [],
                "is_periodic_snapshot": True,
            })

            if state == "WARNING" and len(events_batch) < 5:
                events_batch.append({
                    "org_id": "default_org",
                    "structure_id": "kw51",
                    "type": "LOW_CONFIDENCE",
                    "severity": "WARNING",
                    "started_at": dt_start,
                    "ended_at": dt_end,
                    "detector_id": "spectral_v1",
                    "summary": f"Sub-zero temperature ({mean_temp:.1f} C) observed on {rk}",
                    "evidence": {"recording_id": rk, "temp_c": mean_temp},
                })

            if len(raw_batch) >= 500:
                await repo.insert_raw_chunks(raw_batch)
                raw_batch.clear()

    if raw_batch:
        await repo.insert_raw_chunks(raw_batch)
    await repo.insert_spectral_estimates(spec_batch)
    await repo.insert_detector_outputs(det_batch)
    await repo.insert_structure_states(state_batch)
    await repo.insert_events(events_batch)

    # Refresh continuous aggregates for Jan 2019
    async with engine.connect() as conn:
        ac_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        for view in ["spectral_5m_agg", "spectral_1h_agg", "spectral_1d_agg", "residual_5m_agg", "residual_1h_agg", "residual_1d_agg"]:
            await ac_conn.execute(text(f"CALL refresh_continuous_aggregate('{view}', '2018-12-25', '2019-02-05');"))

    await engine.dispose()
    print(f"Loaded KW51 Jan 2019: {len(spec_batch)} spectral_estimates, {len(det_batch)} detector_outputs, {len(events_batch)} events.")


if __name__ == "__main__":
    asyncio.run(main())
