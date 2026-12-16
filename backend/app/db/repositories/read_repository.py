"""Async Read Repository for Stage 5 Time-Series, Continuous Aggregates & Events."""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional

import numpy as np
from sqlalchemy import desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import (
    DetectorOutputRecord,
    DetectorVersion,
    DriftAdvisory,
    Event,
    QualityBlock,
    RawChunk,
    Recording,
    SpectralEstimate,
    StructureStateRecord,
)
from app.db.session import bind_tenant_context, get_app_session_maker, get_async_session_maker

logger = logging.getLogger("SHM.ReadRepo")


def _iso(dt: Optional[datetime.datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc).isoformat()


class ReadRepository:
    """Encapsulates all paginated, time-bounded read queries across hypertables and caggs."""

    def __init__(self, session_maker: Optional[async_sessionmaker[AsyncSession]] = None) -> None:
        self._session_maker = session_maker or get_app_session_maker()

    def _resolve_agg(self, agg: str, t_from: datetime.datetime, t_to: datetime.datetime, allowed: tuple[str, ...]) -> str:
        """Auto-upgrade to an aggregate if time span is large and agg is 'auto' or 'raw'."""
        span_hours = max(0.0, (t_to - t_from).total_seconds() / 3600.0)
        if agg == "auto":
            if span_hours > 24 * 14 and "1d" in allowed:
                return "1d"
            if span_hours > 12 and "1h" in allowed:
                return "1h"
            if span_hours > 2 and "5m" in allowed:
                return "5m"
            return "raw" if "raw" in allowed else allowed[0]
        if agg not in allowed:
            return allowed[0]
        return agg

    async def get_frequencies(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        mode: Optional[str] = None,
        agg: str = "auto",
        limit: int = 2000,
        run_namespace: str = "live",
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        eff_agg = self._resolve_agg(agg, t_from, t_to, ("raw", "5m", "1h", "1d"))
        limit = min(max(1, int(limit)), 5000)

        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            if eff_agg == "raw":
                stmt = (
                    select(SpectralEstimate)
                    .where(SpectralEstimate.org_id == org_id)
                    .where(SpectralEstimate.structure_id == structure_id)
                    .where(SpectralEstimate.run_namespace == run_namespace)
                    .where(SpectralEstimate.time >= t_from)
                    .where(SpectralEstimate.time <= t_to)
                    .order_by(SpectralEstimate.time.asc())
                    .limit(limit)
                )
                if mode:
                    stmt = stmt.where(SpectralEstimate.mode_name == mode)
                rows = (await session.execute(stmt)).scalars().all()
                items = [
                    {
                        "time": _iso(r.time),
                        "detector_id": r.detector_id,
                        "detector_version": r.detector_version,
                        "mode_name": r.mode_name,
                        "frequency_hz": r.frequency_hz,
                        "peak_power": r.peak_power,
                        "peak_width": r.peak_width,
                        "temperature_c": r.temperature_c,
                        "temperature_confidence": r.temperature_confidence,
                        "available": r.available,
                    }
                    for r in rows
                ]
            else:
                view_name = f"spectral_{eff_agg}_agg"
                mode_clause = "AND mode_name = :mode" if mode else ""
                sql = text(f"""
                    SELECT bucket, detector_id, mode_name, freq_mean, freq_min, freq_max, freq_std,
                           freq_count, temp_mean, temp_min, temp_max
                    FROM {view_name}_tenant_v
                    WHERE org_id = :org_id AND structure_id = :sid AND bucket >= :t_from AND bucket <= :t_to
                    {mode_clause}
                    ORDER BY bucket ASC
                    LIMIT :lim;
                """)
                params: Dict[str, Any] = {"org_id": org_id, "sid": structure_id, "t_from": t_from, "t_to": t_to, "lim": limit}
                if mode:
                    params["mode"] = mode
                rows = (await session.execute(sql, params)).fetchall()
                items = [
                    {
                        "time": _iso(r[0]),
                        "detector_id": r[1],
                        "mode_name": r[2],
                        "frequency_hz": float(r[3]) if r[3] is not None else None,
                        "freq_min": float(r[4]) if r[4] is not None else None,
                        "freq_max": float(r[5]) if r[5] is not None else None,
                        "freq_std": float(r[6]) if r[6] is not None else 0.0,
                        "count": int(r[7]),
                        "temperature_c": float(r[8]) if r[8] is not None else None,
                        "temp_min": float(r[9]) if r[9] is not None else None,
                        "temp_max": float(r[10]) if r[10] is not None else None,
                    }
                    for r in rows
                ]

        return {"structure_id": structure_id, "agg": eff_agg, "count": len(items), "items": items}

    async def get_residuals(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        detector_id: Optional[str] = None,
        agg: str = "auto",
        limit: int = 2000,
        run_namespace: str = "live",
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        eff_agg = self._resolve_agg(agg, t_from, t_to, ("raw", "5m", "1h", "1d"))
        limit = min(max(1, int(limit)), 5000)

        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            if eff_agg == "raw":
                stmt = (
                    select(DetectorOutputRecord)
                    .where(DetectorOutputRecord.org_id == org_id)
                    .where(DetectorOutputRecord.structure_id == structure_id)
                    .where(DetectorOutputRecord.run_namespace == run_namespace)
                    .where(DetectorOutputRecord.time >= t_from)
                    .where(DetectorOutputRecord.time <= t_to)
                    .order_by(DetectorOutputRecord.time.asc())
                    .limit(limit)
                )
                if detector_id:
                    stmt = stmt.where(DetectorOutputRecord.detector_id == detector_id)
                rows = (await session.execute(stmt)).scalars().all()
                items = [
                    {
                        "time": _iso(r.time),
                        "detector_id": r.detector_id,
                        "detector_version": r.detector_version,
                        "state": r.state,
                        "score": r.score,
                        "score_detail": r.score_detail,
                        "reason": r.reason,
                        "confidence": r.confidence,
                    }
                    for r in rows
                ]
            else:
                view_name = f"residual_{eff_agg}_agg"
                det_clause = "AND detector_id = :did" if detector_id else ""
                sql = text(f"""
                    SELECT bucket, detector_id, score_mean, score_min, score_max, score_std,
                           sample_count, warning_count, critical_count
                    FROM {view_name}_tenant_v
                    WHERE org_id = :org_id AND structure_id = :sid AND bucket >= :t_from AND bucket <= :t_to
                    {det_clause}
                    ORDER BY bucket ASC
                    LIMIT :lim;
                """)
                params: Dict[str, Any] = {"org_id": org_id, "sid": structure_id, "t_from": t_from, "t_to": t_to, "lim": limit}
                if detector_id:
                    params["did"] = detector_id
                rows = (await session.execute(sql, params)).fetchall()
                items = [
                    {
                        "time": _iso(r[0]),
                        "detector_id": r[1],
                        "score": float(r[2]) if r[2] is not None else None,
                        "score_min": float(r[3]) if r[3] is not None else None,
                        "score_max": float(r[4]) if r[4] is not None else None,
                        "score_std": float(r[5]) if r[5] is not None else 0.0,
                        "count": int(r[6]),
                        "warning_count": int(r[7]),
                        "critical_count": int(r[8]),
                    }
                    for r in rows
                ]

        return {"structure_id": structure_id, "agg": eff_agg, "count": len(items), "items": items}

    async def get_temperature(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        agg: str = "auto",
        limit: int = 2000,
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        freq_data = await self.get_frequencies(structure_id, t_from, t_to, agg=agg, limit=limit, org_id=org_id)
        # Deduplicate by timestamp (since multiple modes share the same ambient temperature)
        seen = set()
        items = []
        for it in freq_data["items"]:
            t = it["time"]
            if t in seen or it.get("temperature_c") is None:
                continue
            seen.add(t)
            items.append({
                "time": t,
                "temperature_c": it["temperature_c"],
                "temp_min": it.get("temp_min"),
                "temp_max": it.get("temp_max"),
            })
        return {"structure_id": structure_id, "agg": freq_data["agg"], "count": len(items), "items": items}

    async def get_states(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        limit: int = 2000,
        run_namespace: str = "live",
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        limit = min(max(1, int(limit)), 5000)
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            stmt = (
                select(StructureStateRecord)
                .where(StructureStateRecord.org_id == org_id)
                .where(StructureStateRecord.structure_id == structure_id)
                .where(StructureStateRecord.run_namespace == run_namespace)
                .where(StructureStateRecord.time >= t_from)
                .where(StructureStateRecord.time <= t_to)
                .order_by(StructureStateRecord.time.asc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            items = [
                {
                    "time": _iso(r.time),
                    "combined_state": r.combined_state,
                    "contributing_detector_ids": r.contributing_detector_ids,
                    "reasons": r.reasons,
                    "is_periodic_snapshot": r.is_periodic_snapshot,
                }
                for r in rows
            ]
        return {"structure_id": structure_id, "count": len(items), "items": items}

    async def get_quality(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        sensor_id: Optional[str] = None,
        agg: str = "auto",
        limit: int = 2000,
        run_namespace: str = "live",
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        eff_agg = self._resolve_agg(agg, t_from, t_to, ("raw", "1h", "1d"))
        limit = min(max(1, int(limit)), 5000)

        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            if eff_agg == "raw":
                stmt = (
                    select(QualityBlock)
                    .where(QualityBlock.org_id == org_id)
                    .where(QualityBlock.structure_id == structure_id)
                    .where(QualityBlock.run_namespace == run_namespace)
                    .where(QualityBlock.time >= t_from)
                    .where(QualityBlock.time <= t_to)
                    .order_by(QualityBlock.time.asc())
                    .limit(limit)
                )
                if sensor_id:
                    stmt = stmt.where(QualityBlock.sensor_id == sensor_id)
                rows = (await session.execute(stmt)).scalars().all()
                items = [
                    {
                        "time": _iso(r.time),
                        "sensor_id": r.sensor_id,
                        "status": r.status,
                        "score": r.score,
                        "reasons": r.reasons,
                        "metrics": r.metrics,
                    }
                    for r in rows
                ]
            else:
                view_name = f"quality_{eff_agg}_agg"
                sens_clause = "AND sensor_id = :sens" if sensor_id else ""
                sql = text(f"""
                    SELECT bucket, sensor_id, score_mean, score_min, fault_count, degraded_count, total_blocks
                    FROM {view_name}_tenant_v
                    WHERE org_id = :org_id AND structure_id = :sid AND bucket >= :t_from AND bucket <= :t_to
                    {sens_clause}
                    ORDER BY bucket ASC
                    LIMIT :lim;
                """)
                params: Dict[str, Any] = {"org_id": org_id, "sid": structure_id, "t_from": t_from, "t_to": t_to, "lim": limit}
                if sensor_id:
                    params["sens"] = sensor_id
                rows = (await session.execute(sql, params)).fetchall()
                items = [
                    {
                        "time": _iso(r[0]),
                        "sensor_id": r[1],
                        "score": float(r[2]) if r[2] is not None else None,
                        "score_min": float(r[3]) if r[3] is not None else None,
                        "fault_count": int(r[4]),
                        "degraded_count": int(r[5]),
                        "total_blocks": int(r[6]),
                    }
                    for r in rows
                ]
        return {"structure_id": structure_id, "agg": eff_agg, "count": len(items), "items": items}

    async def get_events(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        event_type: Optional[str] = None,
        limit: int = 500,
        org_id: str = "default_org",
        allowed_event_types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        limit = min(max(1, int(limit)), 2000)
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            stmt = (
                select(Event)
                .where(Event.org_id == org_id)
                .where(Event.structure_id == structure_id)
                .where(Event.started_at >= t_from)
                .where(Event.started_at <= t_to)
                .order_by(desc(Event.started_at))
                .limit(limit)
            )
            if event_type:
                stmt = stmt.where(Event.type == event_type)
            if allowed_event_types is not None:
                stmt = stmt.where(Event.type.in_(allowed_event_types))
            if event_type:
                stmt = stmt.where(Event.type == event_type.upper())
            rows = (await session.execute(stmt)).scalars().all()
            items = [
                {
                    "event_id": r.event_id,
                    "structure_id": r.structure_id,
                    "type": r.type,
                    "severity": r.severity,
                    "started_at": _iso(r.started_at),
                    "ended_at": _iso(r.ended_at),
                    "detector_id": r.detector_id,
                    "sensor_id": r.sensor_id,
                    "summary": r.summary,
                    "evidence": r.evidence,
                    "status": r.status,
                }
                for r in rows
            ]
        return {"structure_id": structure_id, "count": len(items), "items": items}

    async def get_recordings(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        limit: int = 500,
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        limit = min(max(1, int(limit)), 2000)
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            stmt = (
                select(Recording)
                .where(Recording.org_id == org_id)
                .where(Recording.structure_id == structure_id)
                .where(Recording.start_time >= t_from)
                .where(Recording.start_time <= t_to)
                .order_by(desc(Recording.start_time))
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            items = [
                {
                    "recording_id": r.recording_id,
                    "structure_id": r.structure_id,
                    "start_time": _iso(r.start_time),
                    "end_time": _iso(r.end_time),
                    "duration_sec": r.duration_sec,
                    "state_label": r.state_label,
                    "temperature_summary": r.temperature_summary,
                    "quality_summary": r.quality_summary,
                }
                for r in rows
            ]
        return {"structure_id": structure_id, "count": len(items), "items": items}

    async def get_raw_chunks(
        self,
        structure_id: str,
        t_from: datetime.datetime,
        t_to: datetime.datetime,
        sensors: Optional[List[str]] = None,
        decimate: int = 1,
        max_bytes: int = 10 * 1024 * 1024,
        run_namespace: str = "live",
        org_id: str = "default_org",
    ) -> Dict[str, Any]:
        """Fetch raw waveform samples, supporting channel slicing, decimation, and byte limits."""
        decimate = max(1, int(decimate))
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            stmt = (
                select(RawChunk)
                .where(RawChunk.org_id == org_id)
                .where(RawChunk.structure_id == structure_id)
                .where(RawChunk.run_namespace == run_namespace)
                .where(RawChunk.time >= t_from)
                .where(RawChunk.time <= t_to)
                .order_by(RawChunk.time.asc(), RawChunk.seq.asc())
            )
            rows = (await session.execute(stmt)).scalars().all()

        chunks_out = []
        total_bytes = 0
        truncated = False

        for r in rows:
            n_ch = len(r.sensor_ids)
            arr = np.frombuffer(r.payload, dtype=np.float32).reshape(n_ch, r.n_samples)
            sel_sensors = r.sensor_ids
            if sensors:
                idxs = [i for i, s in enumerate(r.sensor_ids) if s in sensors]
                if not idxs:
                    continue
                arr = arr[idxs, :]
                sel_sensors = [r.sensor_ids[i] for i in idxs]

            if decimate > 1:
                arr = arr[:, ::decimate]

            # Estimate serialized JSON/array footprint against max_bytes limit
            est_bytes = arr.nbytes * 2
            if total_bytes + est_bytes > max_bytes and len(chunks_out) > 0:
                truncated = True
                break
            total_bytes += est_bytes

            chunks_out.append({
                "t0": _iso(r.time),
                "fs": r.fs / decimate,
                "n_samples": int(arr.shape[1]),
                "sensor_ids": sel_sensors,
                "samples": arr.T.tolist(),  # [n_samples, n_sensors]
            })

        return {
            "structure_id": structure_id,
            "decimate": decimate,
            "truncated": truncated,
            "chunk_count": len(chunks_out),
            "chunks": chunks_out,
        }

    async def get_active_detector_versions(self, structure_id: str, org_id: str = "default_org") -> List[Dict[str, Any]]:
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            stmt = (
                select(DetectorVersion)
                .where(DetectorVersion.org_id == org_id)
                .where(DetectorVersion.structure_id == structure_id)
                .where(DetectorVersion.status == "ACTIVE")
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [
                {
                    "detector_id": r.detector_id,
                    "version": r.version,
                    "artifact_path": r.artifact_path,
                    "params_hash": r.params_hash,
                    "git_hash": r.git_hash,
                    "calibration_coverage": r.calibration_coverage,
                }
                for r in rows
            ]

    async def get_latest_detector_state(
        self, structure_id: str, detector_id: str, run_namespace: str = "live", org_id: str = "default_org"
    ) -> Optional[Dict[str, Any]]:
        async with self._session_maker() as session:
            await bind_tenant_context(session, org_id)
            stmt_out = (
                select(DetectorOutputRecord)
                .where(DetectorOutputRecord.org_id == org_id)
                .where(DetectorOutputRecord.structure_id == structure_id)
                .where(DetectorOutputRecord.detector_id == detector_id)
                .where(DetectorOutputRecord.run_namespace == run_namespace)
                .order_by(desc(DetectorOutputRecord.time))
                .limit(1)
            )
            out_row = (await session.execute(stmt_out)).scalars().first()

            stmt_drift = (
                select(DriftAdvisory)
                .where(DriftAdvisory.org_id == org_id)
                .where(DriftAdvisory.structure_id == structure_id)
                .where(DriftAdvisory.detector_id == detector_id)
                .where(DriftAdvisory.run_namespace == run_namespace)
                .order_by(desc(DriftAdvisory.time))
                .limit(1)
            )
            drift_row = (await session.execute(stmt_drift)).scalars().first()

        if out_row is None and drift_row is None:
            return None
        return {
            "last_output_time": out_row.time if out_row else None,
            "last_state": out_row.state if out_row else None,
            "last_score": out_row.score if out_row else None,
            "ewma_value": drift_row.ewma_value if drift_row else None,
            "cusum_value": drift_row.cusum_value if drift_row else None,
        }
