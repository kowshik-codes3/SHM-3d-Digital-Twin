"""Main FastAPI Application Server for Multi-Structure SHM Digital Twin Telemetry.

Manages application lifecycle, StructureRegistry, per-structure artifact loading,
sub-second streaming inference, REST management endpoints, and WebGL WebSocket pub/sub.
"""

import asyncio
import contextlib
import hmac
import logging
import json
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any, Dict, List, Optional
import uuid

from pydantic import BaseModel, Field
import torch

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware

from app.models3d.job_manager import ModelJobManager
from app.models3d.procedural import ProceduralModelGenerator

from app.core.artifact_manager import ArtifactManager
from app.core.config import is_production_env, settings
from app.core.connection_manager import ConnectionManager
from app.core.structure_registry import StructureRegistry
from app.detectors.registry import StructureRegistry as PluggableStructureRegistry
from app.core.structures import (
    DEFAULT_BRIDGE_CONFIG,
    SensorDefinition,
    SensorType,
    StructureConfig,
    StructureType,
)
from app.auth.dependencies import AuthPrincipal, get_scoped_session, record_security_event, require_policy
from app.auth.jwt_tokens import sha256_hex
from app.auth.policy import ROLE_MAINTENANCE
from app.api.auth_router import router as auth_router
from app.api.alerts_router import demo_alerts_router, router as alerts_router
from app.api.history_router import router as history_router
from app.api.lifecycle_router import router as lifecycle_router
from app.alerts.runtime_bridge import RuntimeAlertBridge
from app.notifications.worker import NotificationWorker, get_notification_health_summary
from app.db.models import Alert as DBAlert, AuditLog as DBAuditLog, DetectorVersion as DBDetectorVersion, RawChunk as DBRawChunk, Recording as DBRecording, RefreshToken as DBRefreshToken, Structure as DBStructure
from app.db.repositories.alert_repository import AlertRepository
from app.db.repositories.config_repository import StructureConfigRepository
from app.db.session import bind_tenant_context, check_db_health, close_database, get_app_session_maker, get_async_engine, get_async_session_maker
from app.db.writer import DatabaseWriter
from app.ingestion.base import Frame
from app.ingestion.factory import IngestionFactory
from app.ingestion.http_source import HTTPSource
from app.ingestion.protocol import decode_frame_binary
from app.ingestion.simulator_source import SimulatorSource
from app.ml.telemetry_formatter import TelemetryFormatter
import numpy as np

# Configure structured logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("SHM.Server")

# Global Application State
class AppState:
    artifact_manager: ArtifactManager = ArtifactManager()
    structure_registry: StructureRegistry = StructureRegistry(artifact_manager)
    pluggable_registry: PluggableStructureRegistry = PluggableStructureRegistry()
    http_ingest_sources: Dict[str, HTTPSource] = {}
    model_job_manager: ModelJobManager = ModelJobManager()
    conn_manager: ConnectionManager = ConnectionManager()
    alert_repo: AlertRepository = AlertRepository(session_maker=get_app_session_maker())
    config_repo: StructureConfigRepository = StructureConfigRepository()
    db_writer: DatabaseWriter = DatabaseWriter()
    alert_bridge: RuntimeAlertBridge = RuntimeAlertBridge()
    outbox_worker: Optional[NotificationWorker] = None
    outbox_worker_task: Optional[asyncio.Task[Any]] = None
    device: torch.device = torch.device("cpu")
    start_time: float = time.time()


app_state = AppState()


async def broadcast_telemetry(payload: Dict[str, Any]) -> None:
    """Broadcast telemetry payload to connected clients on structure_id."""
    structure_id = payload.get("structure_id", "bridge_demo_01")
    await app_state.conn_manager.broadcast(payload, structure_id=structure_id)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    """FastAPI Lifespan Context Manager handling startup & shutdown procedures."""
    logger.info("=" * 60)
    logger.info("STARTING MULTI-STRUCTURE SHM DIGITAL TWIN FASTAPI SERVER")
    logger.info("=" * 60)

    # 1. Device selection
    configured_device = settings.DEVICE.lower()
    if configured_device == "cuda" and torch.cuda.is_available():
        app_state.device = torch.device("cuda")
    else:
        app_state.device = torch.device("cpu")
    logger.info(f"PyTorch Execution Device: {app_state.device} (configured: {settings.DEVICE})")

    # 2. Verify PostgreSQL / TimescaleDB persistence layer & sync structure configs
    db_ok = await check_db_health()
    if db_ok:
        logger.info("✅ PostgreSQL / TimescaleDB database pool online.")
    else:
        logger.warning("⚠️ PostgreSQL / TimescaleDB health probe failed at startup.")

    # 3. Load YAML structure configurations into PluggableRegistry & record DB snapshot
    configs_dir = Path(__file__).resolve().parent.parent.parent / "configs"
    loaded_cnt = app_state.pluggable_registry.load_from_configs_dir(configs_dir)
    if db_ok:
        try:
            sm = get_async_session_maker()
            async with sm() as session:
                applied_cnt = await app_state.pluggable_registry.load_active_versions_from_db(session)
                logger.info("Applied %d ACTIVE DetectorVersion artifacts (governing over YAML defaults).", applied_cnt)
        except Exception as exc:
            logger.warning("Failed to apply ACTIVE DetectorVersion records on startup: %s", exc)
    if configs_dir.is_dir():
        for yaml_path in configs_dir.glob("*.yaml"):
            try:
                sid = yaml_path.stem
                raw_yaml = yaml_path.read_text(encoding="utf-8")
                await app_state.config_repo.sync_structure_config(sid, raw_yaml)
            except Exception as exc:
                logger.warning(f"Failed to record config snapshot for {yaml_path.name}: {exc}")
    for sid, p_rt in app_state.pluggable_registry.runtimes.items():
        p_rt.broadcast_fn = broadcast_telemetry
        p_rt.alert_bridge = app_state.alert_bridge
        app_state.http_ingest_sources[sid] = HTTPSource(
            channel_names=p_rt.config.channel_names,
            structure_id=sid,
            fs=p_rt.config.effective_detector_fs,
            queue_maxsize=p_rt.config.ingestion.max_queue_size,
            rate_limit_rps=settings.HTTP_RATE_LIMIT_RPS,
            idempotency_ttl_seconds=settings.IDEMPOTENCY_TTL_SECONDS,
        )
        rec_frames, gap_ev = p_rt.spool.recover()
        if rec_frames or gap_ev:
            logger.info("Recovering %d spooled frames for structure '%s'...", len(rec_frames), sid)
            for rec_item in rec_frames:
                p_rt.push_ingestion_item(rec_item, spool_write=False)
            if gap_ev is not None:
                p_rt.push_ingestion_item(gap_ev, spool_write=False)
            p_rt.spool.clear()
        src_cfg = p_rt.config.ingestion
        if src_cfg.type == "simulator" and not settings.DEMO_MODE:
            logger.info("Skipping simulator source for '%s' because DEMO_MODE=false", sid)
            await p_rt.start_worker()
        elif src_cfg.params.get("autostart", False):
            try:
                src = IngestionFactory.create(
                    src_cfg.type,
                    channel_names=p_rt.config.channel_names,
                    config={**src_cfg.params, "structure_id": sid, "fs": p_rt.config.effective_native_fs},
                )
                p_rt._source_task = asyncio.create_task(p_rt.run_ingestion_source(src))
            except Exception as exc:
                logger.warning("Failed to autostart source for '%s': %s", sid, exc)
                await p_rt.start_worker()
        else:
            await p_rt.start_worker()
    logger.info(f"Loaded {loaded_cnt} YAML structure configs into PluggableRegistry.")

    # 4. Register default bridge structure (Simulator only when DEMO_MODE=true AND not production)
    if settings.is_demo_mode_active():
        default_source = SimulatorSource(fs=DEFAULT_BRIDGE_CONFIG.fs, base_temp=26.0)
    else:
        default_source = HTTPSource(
            channel_names=DEFAULT_BRIDGE_CONFIG.channel_names,
            structure_id=DEFAULT_BRIDGE_CONFIG.structure_id,
            fs=DEFAULT_BRIDGE_CONFIG.fs,
        )
    runtime = app_state.structure_registry.register_structure(
        config=DEFAULT_BRIDGE_CONFIG,
        version="v1",
        ingestion_source=default_source,
        broadcast_fn=broadcast_telemetry,
        device=app_state.device,
        alert_repository=app_state.alert_repo,
        alert_bridge=app_state.alert_bridge,
    )
    logger.info("✅ Default bridge registered in StructureRegistry.")

    # Ensure startup YAML + default structures exist idempotently in DB under DEFAULT_ORG_ID
    try:
        from sqlalchemy.dialects.postgresql import insert as _pg_insert
        from app.db.models import Org as _DBOrg

        async with get_async_session_maker()() as s_seed:
            async with s_seed.begin():
                await s_seed.execute(
                    _pg_insert(_DBOrg).values(id=settings.DEFAULT_ORG_ID, name="Default Organization", timezone="UTC").on_conflict_do_nothing(index_elements=["id"])
                )
                for p_rt in app_state.pluggable_registry.runtimes.values():
                    p_cfg = p_rt.config
                    lc_val = p_rt.lifecycle_state.value if hasattr(p_rt.lifecycle_state, "value") else str(p_rt.lifecycle_state or "LIVE")
                    st_val = p_cfg.structure_type.value if hasattr(p_cfg.structure_type, "value") else str(p_cfg.structure_type)
                    await s_seed.execute(
                        _pg_insert(DBStructure).values(
                            structure_id=p_cfg.structure_id,
                            org_id=settings.DEFAULT_ORG_ID,
                            name=p_cfg.name,
                            structure_type=st_val,
                            lifecycle_state=lc_val,
                            is_demo=bool(p_cfg.structure_id in ("bridge_demo", "building_demo", "bridge_demo_01")),
                        ).on_conflict_do_nothing(index_elements=["structure_id"])
                    )
                def_st_val = DEFAULT_BRIDGE_CONFIG.structure_type.value if hasattr(DEFAULT_BRIDGE_CONFIG.structure_type, "value") else str(DEFAULT_BRIDGE_CONFIG.structure_type)
                await s_seed.execute(
                    _pg_insert(DBStructure).values(
                        structure_id=DEFAULT_BRIDGE_CONFIG.structure_id,
                        org_id=settings.DEFAULT_ORG_ID,
                        name=DEFAULT_BRIDGE_CONFIG.name,
                        structure_type=def_st_val,
                        lifecycle_state="LIVE",
                        is_demo=True,
                    ).on_conflict_do_nothing(index_elements=["structure_id"])
                )
    except Exception as _seed_exc:
        logger.warning(f"Startup DB structure seed skipped: {_seed_exc}")

    # Validate production PUBLIC_BASE_URL requirement
    settings.get_public_base_url()

    # 5. Start batched database writer & ingestion for all structures
    await app_state.db_writer.start()
    await app_state.structure_registry.start_all()
    if settings.OUTBOX_IN_PROCESS_WORKER:
        app_state.outbox_worker = NotificationWorker(
            get_async_session_maker(),
            max_concurrency=settings.OUTBOX_MAX_CONCURRENCY,
        )
        app_state.outbox_worker_task = asyncio.create_task(
            app_state.outbox_worker.run_forever(poll_interval_sec=settings.OUTBOX_POLL_INTERVAL_SEC)
        )
        logger.info("In-process NotificationWorker started (dev/demo mode).")
    logger.info("✅ Ingestion pipelines and DatabaseWriter active.")

    yield

    # Shutdown
    logger.info("Halting structure runtimes...")
    if app_state.outbox_worker is not None:
        app_state.outbox_worker.request_stop()
    if app_state.outbox_worker_task is not None and not app_state.outbox_worker_task.done():
        app_state.outbox_worker_task.cancel()
        try:
            await app_state.outbox_worker_task
        except (asyncio.CancelledError, Exception):
            pass
    for p_rt in app_state.pluggable_registry.runtimes.values():
        await p_rt.stop_pipeline()
    await app_state.structure_registry.stop_all_async()
    await app_state.db_writer.stop()
    await close_database()
    logger.info("FastAPI Server shutdown complete.")


# Instantiate FastAPI Application (Q2: fail-closed docs & OpenAPI in production or unknown ENVIRONMENT)
_IS_PROD = is_production_env()
app = FastAPI(
    title="Multi-Structure SHM Digital Twin Telemetry API",
    description="Sub-Second Anomaly Detection & WebGL WebSocket Streaming Backend",
    version="2.0.0",
    lifespan=lifespan,
    docs_url=None if _IS_PROD else "/docs",
    redoc_url=None if _IS_PROD else "/redoc",
    openapi_url=None if _IS_PROD else "/openapi.json",
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Enforce baseline browser security headers across HTTP responses."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; connect-src 'self' ws: wss:; frame-ancestors 'none'",
        )
        if is_production_env():
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response


class MaxBodySizeMiddleware(BaseHTTPMiddleware):
    """Reject oversized HTTP request payloads early before JSON parsing."""

    async def dispatch(self, request: Request, call_next):
        if request.url.path.endswith("/model"):
            return await call_next(request)
        cl = request.headers.get("content-length")
        if cl:
            try:
                if int(cl) > int(settings.MAX_REQUEST_BODY_BYTES):
                    return JSONResponse(status_code=413, content={"detail": "Request body too large"})
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
        return await call_next(request)


app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(MaxBodySizeMiddleware)
app.include_router(auth_router)
app.include_router(alerts_router)
app.include_router(history_router)
app.include_router(lifecycle_router)
app.include_router(lifecycle_router, prefix="/api/v1")
if not _IS_PROD and settings.DEMO_MODE:
    app.include_router(demo_alerts_router)

# Strict CORS for WebGL Frontend Access
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-Org-Id", "X-API-Key", "Idempotency-Key"],
)


class DemoToggleRequest(BaseModel):
    is_demo: bool
    reason: str = Field(..., min_length=3, max_length=500)


async def _ensure_structure_in_org(session: AsyncSession, structure_id: str, org_id: str) -> DBStructure:
    row = (
        await session.execute(
            select(DBStructure).where(DBStructure.org_id == org_id, DBStructure.structure_id == structure_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    return row


# Pydantic Schemas for Request/Response Validation
class FaultInjectionRequest(BaseModel):
    node_id: Optional[str] = Field("Sensor_MidSpan_Girder", example="Sensor_MidSpan_Girder", description="Target channel node ID")
    fault_type: str = Field("stiffness_loss", example="stiffness_loss", description="Fault type")
    severity: float = Field(0.65, ge=0.1, le=2.0, description="Severity multiplier")


class FaultInjectionResponse(BaseModel):
    status: str
    message: str
    structure_id: str
    node_id: str
    severity: float


class SensorPositionUpdateRequest(BaseModel):
    position_xyz: List[float] = Field(..., min_length=3, max_length=3, description="[x, y, z] coordinate in meters")
    mesh_name: Optional[str] = Field(None, description="Optional target 3D part mesh name")


class SensorCreateSchema(BaseModel):
    channel_name: str
    sensor_type: str = "ACCELEROMETER"
    coordinates_3d: List[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    threshold_tau: float = 0.04


class IngestionConfigSchema(BaseModel):
    type: str = "simulator"  # simulator | replay | mqtt | kafka | http
    params: Dict[str, Any] = Field(default_factory=dict)


class StructureCreateRequest(BaseModel):
    structure_id: str = Field(..., description="Unique alphanumeric identifier")
    name: str = Field(..., description="Display name for the civil asset")
    structure_type: str = Field("BRIDGE", description="BRIDGE, BUILDING, DAM, WIND_TURBINE, TUNNEL, OFFSHORE")
    fs: float = Field(50.0, ge=1.0, le=1000.0, description="Sampling rate in Hz")
    sensors: List[SensorCreateSchema] = Field(..., min_length=1)
    ingestion: IngestionConfigSchema = Field(default_factory=IngestionConfigSchema)


class StructureActionResponse(BaseModel):
    status: str
    structure_id: str
    message: str


class TelemetryPushRequest(BaseModel):
    frame: Optional[List[float]] = None
    channels: Optional[Dict[str, float]] = None
    values: Optional[List[float]] = None


# REST Endpoints
@app.get("/health", summary="System Health & Diagnostic Status")
async def health_check(_pub: Any = require_policy("system.health")) -> Dict[str, Any]:
    """Returns backend system status and DB/outbox liveness (minimal unauthenticated surface)."""
    db_ok = await check_db_health()
    writer_metrics = app_state.db_writer.get_metrics()
    notif_health: Dict[str, Any] = {"healthy": True}
    if db_ok:
        try:
            async with get_async_session_maker()() as h_sess:
                full_notif = await get_notification_health_summary(h_sess)
                notif_health = {"healthy": bool(full_notif.get("healthy", True)), "dead": int(full_notif.get("dead", 0))}
        except Exception:
            notif_health = {"healthy": False}
    overall_ok = db_ok and writer_metrics["db_healthy"]
    return {
        "status": "online" if overall_ok else "degraded",
        "database": "online" if overall_ok else "degraded",
        "notifications": notif_health,
        "uptime_seconds": round(time.time() - app_state.start_time, 2),
    }


@app.get("/api/v1/structures", summary="List All Registered Structures")
async def list_structures(
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> List[Dict[str, Any]]:
    """Returns catalog of civil structures strictly scoped to caller's organization and role."""
    from app.lifecycle.state_machine import is_structural_alarm_suppressed

    demo_active = settings.is_demo_mode_active()
    db_res = await session.execute(select(DBStructure).where(DBStructure.org_id == principal.org_id))
    db_structs_by_id: Dict[str, DBStructure] = {s.structure_id: s for s in db_res.scalars().all()}

    dv_res = await session.execute(
        select(DBDetectorVersion).where(
            DBDetectorVersion.org_id == principal.org_id,
            DBDetectorVersion.status == "ACTIVE",
        )
    )
    active_by_sid: Dict[str, Dict[str, str]] = {}
    for dv in dv_res.scalars().all():
        active_by_sid.setdefault(dv.structure_id, {})[dv.detector_id] = dv.version

    legacy_by_id = {s["structure_id"]: s for s in app_state.structure_registry.list_structures()}
    plug_by_id = {s["structure_id"]: s for s in app_state.pluggable_registry.list()}

    results: List[Dict[str, Any]] = []
    for sid, db_s in db_structs_by_id.items():
        p_rt = app_state.pluggable_registry.get(sid)
        is_demo_flag = bool(getattr(db_s, "is_demo", False))
        demo_label = "DEMO" if (is_demo_flag and demo_active) else None

        if sid in legacy_by_id:
            item = dict(legacy_by_id[sid])
        elif sid in plug_by_id:
            p_struct = plug_by_id[sid]
            item = {
                "structure_id": sid,
                "name": p_struct["name"],
                "structure_type": p_struct["structure_type"],
                "num_channels": p_struct["num_channels"],
                "channels": [s["name"] for s in p_struct["sensors"]],
                "sensors": [
                    {
                        "id": s["id"],
                        "name": s["name"],
                        "channel_name": s["name"],
                        "type": str(s["type"]),
                        "sensor_type": str(s["type"]),
                        "coordinates_3d": s.get("position_xyz") or [0.0, 0.0, 0.0],
                        "position_xyz": s.get("position_xyz") or [0.0, 0.0, 0.0],
                        "threshold_tau": 0.04,
                    }
                    for s in p_struct["sensors"]
                ],
                "detectors": p_struct.get("detectors", []),
                "axis_map": p_rt.expected_channel_axes() if p_rt else [],
                "is_running": True,
                "inferences_executed": p_rt.frame_counter if p_rt else 0,
            }
        else:
            item = {
                "structure_id": sid,
                "name": db_s.name,
                "structure_type": db_s.structure_type,
                "num_channels": 4,
                "channels": ["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az"],
                "sensors": [
                    {"id": "aBD11Az", "name": "aBD11Az", "channel_name": "aBD11Az", "type": "ACCELEROMETER", "sensor_type": "ACCELEROMETER", "coordinates_3d": [-28.0, 3.2, 0.0], "position_xyz": [-28.0, 3.2, 0.0], "threshold_tau": 0.04},
                    {"id": "aBD17Ay", "name": "aBD17Ay", "channel_name": "aBD17Ay", "type": "ACCELEROMETER", "sensor_type": "ACCELEROMETER", "coordinates_3d": [12.5, 3.2, -1.0], "position_xyz": [12.5, 3.2, -1.0], "threshold_tau": 0.04},
                    {"id": "aBD17Az", "name": "aBD17Az", "channel_name": "aBD17Az", "type": "ACCELEROMETER", "sensor_type": "ACCELEROMETER", "coordinates_3d": [12.5, 3.2, 1.0], "position_xyz": [12.5, 3.2, 1.0], "threshold_tau": 0.04},
                    {"id": "aBD23Az", "name": "aBD23Az", "channel_name": "aBD23Az", "type": "ACCELEROMETER", "sensor_type": "ACCELEROMETER", "coordinates_3d": [28.0, 3.2, 0.0], "position_xyz": [28.0, 3.2, 0.0], "threshold_tau": 0.04},
                ],
                "detectors": ["spectral_tracking"],
                "axis_map": ["az", "ay", "az", "az"],
                "is_running": True,
                "inferences_executed": 0,
            }

        act_vers = active_by_sid.get(sid) or (dict(db_s.active_detector_versions) if db_s.active_detector_versions else {})
        if p_rt is not None and p_rt.lifecycle_state == "NO_VALID_CALIBRATION":
            lc = "NO_VALID_CALIBRATION"
        elif db_s.lifecycle_state:
            lc = db_s.lifecycle_state
        elif p_rt is not None:
            lc = p_rt.lifecycle_state
        else:
            lc = "NO_VALID_CALIBRATION" if not act_vers else "LIVE"

        item["org_id"] = principal.org_id
        item["is_demo"] = is_demo_flag
        item["label"] = demo_label
        item["demo_mode"] = bool(is_demo_flag and demo_active)
        item["active_detector_versions"] = {} if principal.role == ROLE_MAINTENANCE else act_vers
        item["lifecycle_state"] = lc
        item["structural_alarms_suppressed"] = is_structural_alarm_suppressed(lc)
        item["data_quality_alerts_active"] = True
        item["source_alerts_active"] = True
        if lc == "NO_VALID_CALIBRATION":
            reason = (
                f"LOW_CONFIDENCE: NO_VALID_CALIBRATION — "
                f"{(p_rt.calibration_invalid_reason if p_rt and p_rt.calibration_invalid_reason else 'no valid ACTIVE calibrated detector version')}; "
                f"structural alarms OFF, data-quality and source alerts ON"
            )
            item["combined_state"] = "SENSOR_FAULT" if (p_rt and p_rt.hardware_fault_reason) else "LOW_CONFIDENCE"
            item["system_status"] = item["combined_state"]
            item["low_confidence_reason"] = reason
            item["primary_reason"] = reason
        else:
            st_val = "NORMAL" if principal.role == ROLE_MAINTENANCE else item.get("combined_state", "NORMAL")
            item["combined_state"] = st_val
            item["system_status"] = st_val
            item.setdefault("low_confidence_reason", None)
        results.append(item)

    return results


@app.get("/api/v1/structures/{structure_id}", summary="Get Structure Details & Sensors")
async def get_structure_details(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Returns detailed configuration and sensor coordinates strictly within caller org."""
    db_s = await _ensure_structure_in_org(session, structure_id, principal.org_id)
    p_rt = app_state.pluggable_registry.get(structure_id)
    if p_rt is not None:
        cfg = p_rt.config
        dets = (
            []
            if principal.role == ROLE_MAINTENANCE
            else [
                {
                    "detector_id": d_id,
                    "type": d.__class__.__name__,
                    "cadence_seconds": d.update_cadence_seconds,
                    "is_fitted": d.is_fitted,
                    "tau": d.tau,
                }
                for d_id, d in p_rt.detectors.items()
            ]
        )
        return {
            "org_id": principal.org_id,
            "is_demo": bool(db_s.is_demo),
            "label": "DEMO" if (db_s.is_demo and settings.is_demo_mode_active()) else None,
            "structure_id": cfg.structure_id,
            "name": cfg.name,
            "structure_type": cfg.structure_type,
            "description": cfg.description,
            "fs": cfg.fs,
            "sensors": [
                {
                    "id": s.id,
                    "name": s.name,
                    "type": str(s.type),
                    "unit": s.unit,
                    "position_xyz": s.position_xyz,
                    "channel_index": s.channel_index,
                    "description": s.description,
                }
                for s in cfg.sensors
            ],
            "detectors": dets,
            "inferences_executed": p_rt.frame_counter,
            "active_connections": app_state.conn_manager.active_count(structure_id),
        }

    rt = app_state.structure_registry.get(structure_id)
    if rt is not None:
        cfg = rt.config
        return {
            "org_id": principal.org_id,
            "is_demo": bool(db_s.is_demo),
            "label": "DEMO" if (db_s.is_demo and settings.is_demo_mode_active()) else None,
            "structure_id": cfg.structure_id,
            "name": cfg.name,
            "structure_type": cfg.structure_type.value,
            "description": cfg.description,
            "fs": cfg.fs,
            "window_size": cfg.window_size,
            "sensors": [
                {
                    "id": s.id,
                    "name": s.name,
                    "type": s.type.value,
                    "unit": s.unit,
                    "position_xyz": s.position_xyz,
                    "channel_index": s.channel_index,
                    "description": s.description,
                }
                for s in cfg.sensors
            ],
            "inferences_executed": rt.inference_count,
            "active_connections": app_state.conn_manager.active_count(structure_id),
        }

    return {
        "org_id": principal.org_id,
        "is_demo": bool(db_s.is_demo),
        "label": "DEMO" if (db_s.is_demo and settings.is_demo_mode_active()) else None,
        "structure_id": db_s.structure_id,
        "name": db_s.name,
        "structure_type": db_s.structure_type,
        "lifecycle_state": db_s.lifecycle_state,
        "sensors": [],
        "detectors": [],
        "inferences_executed": 0,
        "active_connections": app_state.conn_manager.active_count(structure_id),
    }


@app.get("/api/v1/structures/{structure_id}/detectors", summary="Get Detector Statuses for Structure")
async def get_structure_detectors(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Returns per-detector metadata (structural scores/thresholds stripped for maintenance role)."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    if principal.role == ROLE_MAINTENANCE:
        return {"structure_id": structure_id, "detectors": [], "note": "Structural detector scores restricted for maintenance role"}

    p_rt = app_state.pluggable_registry.get(structure_id)
    if p_rt is None:
        legacy_rt = app_state.structure_registry.get(structure_id)
        if not legacy_rt:
            return {"structure_id": structure_id, "detectors": []}
        return {
            "structure_id": structure_id,
            "detectors": [
                {
                    "detector_id": "waveform_ae_legacy",
                    "type": "WaveformAEDetector",
                    "version": "v1",
                    "cadence_seconds": 1.0,
                    "is_fitted": True,
                    "tau": 0.04,
                    "training_temp_range": [-1.2, 25.1],
                    "healthy_hours_trained": 10.3,
                    "latest_state": "NORMAL",
                    "latest_score": 0.012,
                    "reason": None,
                }
            ],
        }

    detectors_info = []
    for d_id, det in p_rt.detectors.items():
        latest_out = p_rt.latest_outputs.get(d_id)
        detectors_info.append({
            "detector_id": d_id,
            "type": det.__class__.__name__,
            "version": det.version,
            "cadence_seconds": det.update_cadence_seconds,
            "is_fitted": det.is_fitted,
            "tau": det.tau,
            "training_temp_range": list(det.training_temp_range),
            "healthy_hours_trained": det.healthy_hours_trained,
            "latest_state": latest_out.state.value if latest_out else "NORMAL",
            "latest_score": latest_out.score if latest_out else None,
            "reason": latest_out.reason if latest_out else None,
        })

    return {
        "structure_id": structure_id,
        "detectors": detectors_info,
    }


@app.put("/api/v1/structures/{structure_id}/sensors", summary="Update Structure Sensors")
async def update_structure_sensors(
    structure_id: str,
    sensors: List[Dict[str, Any]],
    principal: AuthPrincipal = require_policy("structures.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Updates physical 3D placement coordinates and sensor definitions for a structure."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rt = app_state.structure_registry.get(structure_id)
    if not rt:
        raise HTTPException(status_code=404, detail="Resource not found")

    new_sensor_defs = []
    for idx, s in enumerate(sensors):
        ch_name = s.get("channel_name") or s.get("name") or f"Sensor_Node_{idx+1}"
        s_type_raw = s.get("sensor_type") or s.get("type", "ACCELEROMETER")
        try:
            stype = SensorType[str(s_type_raw).upper()]
        except KeyError:
            stype = SensorType.ACCELEROMETER

        coords = s.get("coordinates_3d") or s.get("position_xyz") or [0.0, 0.0, 0.0]
        coords_tuple = tuple(coords) if len(coords) == 3 else (0.0, 0.0, 0.0)

        new_sensor_defs.append(
            SensorDefinition(
                id=s.get("id") or f"{structure_id}_s{idx+1}",
                name=ch_name,
                type=stype,
                unit="°C" if stype == SensorType.TEMPERATURE else "m/s²",
                position_xyz=coords_tuple,
                fs=rt.config.fs,
                channel_index=idx,
                description=f"Sensor node {ch_name}",
            )
        )

    rt.config.sensors = new_sensor_defs
    if structure_id in app_state.structure_registry._configs:
        app_state.structure_registry._configs[structure_id].sensors = new_sensor_defs
    return {
        "status": "success",
        "structure_id": structure_id,
        "sensors_count": len(new_sensor_defs),
        "message": f"Updated {len(new_sensor_defs)} sensors for {structure_id}.",
    }


# ── 3D Model Import & Geometry Management ────────────────────────────────────────

@app.post("/api/v1/structures/{structure_id}/model", summary="Upload CAD/BIM File for 3D Conversion")
async def upload_structure_model(
    structure_id: str,
    file: UploadFile = File(...),
    principal: AuthPrincipal = require_policy("structures.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Upload CAD file (IFC, STEP, GLB, OBJ, FBX) and launch background conversion job."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rt = app_state.pluggable_registry.get(structure_id) or app_state.structure_registry.get(structure_id)
    if rt is None:
        raise HTTPException(status_code=404, detail="Resource not found")

    suffix = Path(file.filename).suffix
    temp_dir = Path(tempfile.gettempdir()) / "shm_cad_uploads"
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_path = temp_dir / f"{uuid.uuid4()}_{file.filename}"

    try:
        with open(temp_path, "wb") as f_out:
            shutil.copyfileobj(file.file, f_out)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to write uploaded file: {exc}")

    job = app_state.model_job_manager.create_job(
        structure_id=structure_id,
        source_filename=file.filename,
        temp_file_path=temp_path,
    )

    return {
        "job_id": job.job_id,
        "structure_id": structure_id,
        "status": job.status,
        "source_filename": job.source_filename,
        "source_file_type": job.source_file_type,
        "error_message": job.error_message,
        "logs": job.logs,
    }


@app.get("/api/v1/structures/{structure_id}/model/status/{job_id}", summary="Get Model Conversion Status")
async def get_model_conversion_status(
    structure_id: str,
    job_id: str,
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Poll job status, progress percentage, conversion logs, and validation report."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    job = app_state.model_job_manager.get_job(job_id)
    if not job or job.structure_id != structure_id:
        raise HTTPException(status_code=404, detail="Resource not found")
    return job.model_dump()


@app.get("/api/v1/structures/{structure_id}/model", summary="Get Active 3D GLB Model")
async def get_structure_model(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
):
    """Serves the active, optimized GLB 3D model for the structure (or procedural fallback)."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    active_dir = app_state.model_job_manager.get_active_model_dir(structure_id)
    if active_dir and (active_dir / "model.glb").is_file():
        return FileResponse(
            str(active_dir / "model.glb"),
            media_type="model/gltf-binary",
            filename=f"{structure_id}_model.glb",
        )

    # Generate procedural model fallback
    rt = app_state.pluggable_registry.get(structure_id) or app_state.structure_registry.get(structure_id)
    stype = getattr(rt.config, "structure_type", "bridge") if rt else "bridge"

    procedural_dir = app_state.model_job_manager.base_storage_dir / structure_id / "procedural"
    procedural_glb = procedural_dir / "model.glb"
    parts_json = procedural_dir / "parts.json"

    if not procedural_glb.is_file():
        procedural_dir.mkdir(parents=True, exist_ok=True)
        raw_proc = procedural_dir / "raw.glb"
        ProceduralModelGenerator.generate_for_structure(stype, {}, raw_proc)
        app_state.model_job_manager.optimizer.optimize(raw_proc, procedural_glb, parts_json)
        if raw_proc.exists():
            raw_proc.unlink()

    return FileResponse(
        str(procedural_glb),
        media_type="model/gltf-binary",
        filename=f"{structure_id}_model.glb",
    )


@app.get("/api/v1/structures/{structure_id}/model/parts", summary="Get 3D Model Parts & Validation Report")
async def get_structure_model_parts(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Returns semantic part breakdown and validation report for the structure."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    active_dir = app_state.model_job_manager.get_active_model_dir(structure_id)
    if not active_dir:
        await get_structure_model(structure_id, principal=principal, session=session)
        active_dir = app_state.model_job_manager.base_storage_dir / structure_id / "procedural"

    parts_file = active_dir / "parts.json"
    report_file = active_dir / "validation_report.json"

    parts_data = []
    if parts_file.is_file():
        try:
            parts_data = json.loads(parts_file.read_text())
        except Exception:
            pass

    report_data = {}
    if report_file.is_file():
        try:
            report_data = json.loads(report_file.read_text())
        except Exception:
            pass

    return {
        "structure_id": structure_id,
        "parts": parts_data,
        "validation_report": report_data,
    }


@app.post("/api/v1/structures/{structure_id}/sensors/{sensor_id}/position", summary="Update Sensor 3D Position")
async def update_sensor_position(
    structure_id: str,
    sensor_id: str,
    req: SensorPositionUpdateRequest,
    principal: AuthPrincipal = require_policy("structures.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Update sensor 3D placement coordinates and assigned 3D mesh part name."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rt_pluggable = app_state.pluggable_registry.get(structure_id)
    updated = False

    if rt_pluggable:
        for s in rt_pluggable.config.sensors:
            if s.id == sensor_id:
                s.position_xyz = tuple(req.position_xyz)
                if req.mesh_name:
                    s.mesh_name = req.mesh_name
                updated = True
                break

    rt_legacy = app_state.structure_registry.get(structure_id)
    if rt_legacy:
        for s in rt_legacy.config.sensors:
            if s.id == sensor_id:
                s.position_xyz = tuple(req.position_xyz)
                updated = True
                break

    if not updated:
        raise HTTPException(status_code=404, detail=f"Sensor '{sensor_id}' not found in structure '{structure_id}'.")

    # Persist change back to configs/<structure_id>.yaml if it exists
    cfg_file = Path("configs") / f"{structure_id}.yaml"
    if not cfg_file.is_file():
        for candidate in Path("configs").glob("*.yaml"):
            try:
                import yaml
                data = yaml.safe_load(candidate.read_text())
                if data and data.get("structure_id") == structure_id:
                    cfg_file = candidate
                    break
            except Exception:
                pass

    if cfg_file.is_file() and rt_pluggable:
        try:
            import yaml
            # Use model_dump_json() then json.loads() to ensure clean standard Python types without !!python/tuple
            cfg_dict = json.loads(rt_pluggable.config.model_dump_json())
            cfg_file.write_text(yaml.dump(cfg_dict, sort_keys=False))
        except Exception as exc:
            logger.warning(f"Could not persist sensor position to {cfg_file}: {exc}")

    return {
        "status": "success",
        "structure_id": structure_id,
        "sensor_id": sensor_id,
        "position_xyz": req.position_xyz,
        "mesh_name": req.mesh_name,
    }


@app.post("/api/v1/structures", status_code=201, summary="Register New Structure Runtime")
async def create_structure(
    req: StructureCreateRequest,
    principal: AuthPrincipal = require_policy("structures.admin_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Dynamically register a new structure runtime scoped to caller's organization."""
    existing = (
        await session.execute(select(DBStructure.structure_id).where(DBStructure.structure_id == req.structure_id))
    ).scalar_one_or_none()
    if app_state.structure_registry.get(req.structure_id) is not None or existing is not None:
        raise HTTPException(status_code=400, detail=f"Structure '{req.structure_id}' is already registered.")

    # Validate structure type
    try:
        st_enum = StructureType[req.structure_type.upper()]
    except KeyError:
        try:
            st_enum = StructureType(req.structure_type.lower())
        except ValueError:
            st_enum = StructureType.BRIDGE

    # Build sensors list
    sensors = []
    for idx, s in enumerate(req.sensors):
        try:
            stype = SensorType[s.sensor_type.upper()]
        except KeyError:
            try:
                stype = SensorType(s.sensor_type.lower())
            except ValueError:
                stype = SensorType.ACCELEROMETER

        coords = tuple(s.coordinates_3d) if len(s.coordinates_3d) == 3 else (0.0, 0.0, 0.0)
        unit = "°C" if stype == SensorType.TEMPERATURE else "m/s²"
        sensors.append(
            SensorDefinition(
                id=f"{req.structure_id}_s{idx+1}",
                name=s.channel_name,
                type=stype,
                unit=unit,
                position_xyz=coords,
                fs=req.fs,
                channel_index=idx,
                description=f"Auto-registered sensor {s.channel_name}",
            )
        )

    config = StructureConfig(
        structure_id=req.structure_id,
        name=req.name,
        structure_type=st_enum,
        fs=req.fs,
        sensors=sensors,
    )

    # Create ingestion source via IngestionFactory
    try:
        source = IngestionFactory.create_source(
            source_type=req.ingestion.type,
            params=req.ingestion.params,
            channel_names=config.channel_names,
            fs=config.fs,
            structure_id=config.structure_id,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to create ingestion source: {exc}")

    runtime = app_state.structure_registry.register_structure(
        config=config,
        ingestion_source=source,
        broadcast_fn=broadcast_telemetry,
        device=app_state.device,
        alert_repository=app_state.alert_repo,
        alert_bridge=app_state.alert_bridge,
    )
    runtime.org_id = principal.org_id

    session.add(
        DBStructure(
            org_id=principal.org_id,
            structure_id=config.structure_id,
            name=config.name,
            structure_type=config.structure_type.value,
            lifecycle_state="LEARNING",
            is_demo=False,
        )
    )
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="STRUCTURE_CREATED",
        target_type="STRUCTURE",
        target_id=config.structure_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    await runtime.start()

    return {
        "status": "created",
        "org_id": principal.org_id,
        "structure_id": config.structure_id,
        "name": config.name,
        "structure_type": config.structure_type.value,
        "num_channels": config.num_channels,
        "channels": config.channel_names,
        "ingestion_source": source.name,
        "is_running": runtime.ingestion_source.is_running,
    }


@app.patch("/api/v1/structures/{structure_id}/demo", summary="Toggle Structure is_demo Flag (Audited, Blocks Real Data)")
async def toggle_structure_demo(
    structure_id: str,
    req: DemoToggleRequest,
    principal: AuthPrincipal = require_policy("structures.admin_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Q1: org_admin may toggle is_demo with audit entry; structures with real telemetry/recordings cannot become demo."""
    db_s = await _ensure_structure_in_org(session, structure_id, principal.org_id)
    prev_val = bool(db_s.is_demo)
    if req.is_demo and not prev_val:
        has_real_rec = (
            await session.execute(
                select(DBRecording.recording_id)
                .where(DBRecording.org_id == principal.org_id, DBRecording.structure_id == structure_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        has_real_raw = (
            await session.execute(
                select(DBRawChunk.seq)
                .where(
                    DBRawChunk.org_id == principal.org_id,
                    DBRawChunk.structure_id == structure_id,
                    DBRawChunk.run_namespace != "demo",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        has_real_alert = (
            await session.execute(
                select(DBAlert.id)
                .where(
                    DBAlert.org_id == principal.org_id,
                    DBAlert.structure_id == structure_id,
                    DBAlert.source_mode != "demo",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if has_real_rec is not None or has_real_raw is not None or has_real_alert is not None:
            raise HTTPException(
                status_code=409,
                detail="Structure already contains non-demo telemetry/recordings/alerts and cannot become is_demo=true",
            )

    db_s.is_demo = bool(req.is_demo)
    p_rt = app_state.pluggable_registry.get(structure_id)
    if p_rt is not None:
        p_rt.is_demo = bool(req.is_demo)
    session.add(
        DBAuditLog(
            org_id=principal.org_id,
            user_id=principal.user_id,
            action="STRUCTURE_IS_DEMO_UPDATED",
            target_type="STRUCTURE",
            target_id=structure_id,
            auth_origin="authenticated",
            details={"previous": prev_val, "new": bool(req.is_demo), "reason": req.reason},
        )
    )
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="STRUCTURE_IS_DEMO_UPDATED",
        target_type="STRUCTURE",
        target_id=structure_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"previous": prev_val, "new": bool(req.is_demo), "reason": req.reason},
    )
    return {"status": "updated", "structure_id": structure_id, "is_demo": bool(db_s.is_demo)}


@app.delete("/api/v1/structures/{structure_id}", response_model=StructureActionResponse, summary="Unregister Structure")
async def delete_structure(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.admin_write"),
    session: AsyncSession = Depends(get_scoped_session),
) -> StructureActionResponse:
    """Stops ingestion and unregisters a structure from the runtime registry."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    if structure_id == "bridge_demo_01":
        raise HTTPException(status_code=400, detail="Cannot delete default demo structure 'bridge_demo_01'.")

    ok = app_state.structure_registry.unregister_structure(structure_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Resource not found")

    await session.execute(
        delete(DBStructure).where(DBStructure.org_id == principal.org_id, DBStructure.structure_id == structure_id)
    )

    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="STRUCTURE_DELETED",
        target_type="STRUCTURE",
        target_id=structure_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    return StructureActionResponse(
        status="success",
        structure_id=structure_id,
        message=f"Structure '{structure_id}' unmounted and deleted successfully.",
    )


@app.post("/api/v1/structures/{structure_id}/start", response_model=StructureActionResponse, summary="Start Ingestion Stream")
async def start_structure_ingestion(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> StructureActionResponse:
    """Resumes or starts telemetry ingestion for a structure."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rt = app_state.structure_registry.get(structure_id)
    if not rt:
        raise HTTPException(status_code=404, detail="Resource not found")
    await rt.start()
    return StructureActionResponse(
        status="success",
        structure_id=structure_id,
        message=f"Ingestion started for '{structure_id}'.",
    )


@app.post("/api/v1/structures/{structure_id}/stop", response_model=StructureActionResponse, summary="Stop Ingestion Stream")
async def stop_structure_ingestion(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.operate"),
    session: AsyncSession = Depends(get_scoped_session),
) -> StructureActionResponse:
    """Pauses or halts telemetry ingestion for a structure."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rt = app_state.structure_registry.get(structure_id)
    if not rt:
        raise HTTPException(status_code=404, detail="Resource not found")
    rt.stop()
    return StructureActionResponse(
        status="success",
        structure_id=structure_id,
        message=f"Ingestion stopped for '{structure_id}'.",
    )


@app.post("/api/v1/structures/{structure_id}/telemetry", summary="Push Telemetry Frame (HTTP)")
async def push_telemetry(
    structure_id: str,
    req: TelemetryPushRequest,
    principal: AuthPrincipal = require_policy("ingestion.push"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """HTTP push ingestion endpoint for edge DAQs and field gateways."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    p_rt = app_state.pluggable_registry.get(structure_id)
    if p_rt is not None:
        payload = req.frame or req.values or req.channels
        if payload is None:
            raise HTTPException(status_code=400, detail="Missing telemetry frame, values, or channels in request.")
        if isinstance(payload, dict):
            vals = [float(payload[ch]) for ch in p_rt.config.channel_names if ch in payload]
            if len(vals) != p_rt.config.num_channels:
                raise HTTPException(status_code=400, detail=f"Payload missing required channels: {p_rt.config.channel_names}")
            arr = np.array(vals, dtype=np.float32)
        elif isinstance(payload, list):
            if len(payload) != p_rt.config.num_channels:
                raise HTTPException(status_code=400, detail=f"Expected {p_rt.config.num_channels} values, got {len(payload)}")
            arr = np.array(payload, dtype=np.float32)
        else:
            raise HTTPException(status_code=400, detail="Invalid payload format.")

        p_rt.push_frame(arr)
        return {"status": "accepted", "structure_id": structure_id}

    rt = app_state.structure_registry.get(structure_id)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Structure '{structure_id}' not found.")

    payload = req.frame or req.values or req.channels
    if payload is None:
        raise HTTPException(status_code=400, detail="Missing telemetry frame, values, or channels in request.")

    if isinstance(rt.ingestion_source, HTTPSource):
        pushed = rt.ingestion_source.push_frame(payload)
        if not pushed:
            raise HTTPException(status_code=400, detail="Failed to ingest frame: channel mismatch or invalid shape.")
    else:
        if isinstance(payload, dict):
            vals = [float(payload[ch]) for ch in rt.config.channel_names if ch in payload]
            if len(vals) != rt.config.num_channels:
                raise HTTPException(status_code=400, detail=f"Payload missing required channels: {rt.config.channel_names}")
            arr = np.array(vals, dtype=np.float32)
        elif isinstance(payload, list):
            if len(payload) != rt.config.num_channels:
                raise HTTPException(status_code=400, detail=f"Expected {rt.config.num_channels} values, got {len(payload)}")
            arr = np.array(payload, dtype=np.float32)
        else:
            raise HTTPException(status_code=400, detail="Invalid payload format.")

        event = rt.push_frame(arr)
        if event and rt.broadcast_fn:
            formatted = TelemetryFormatter.format(event, structure_id=structure_id)
            asyncio.create_task(rt.broadcast_fn(formatted))

    return {"status": "accepted", "structure_id": structure_id}


def _get_or_create_http_source(structure_id: str, p_rt: Any) -> HTTPSource:
    src = app_state.http_ingest_sources.get(structure_id)
    if src is None:
        src = HTTPSource(
            channel_names=p_rt.config.channel_names,
            structure_id=structure_id,
            fs=p_rt.config.effective_detector_fs,
            queue_maxsize=p_rt.config.ingestion.max_queue_size,
            rate_limit_rps=settings.HTTP_RATE_LIMIT_RPS,
            idempotency_ttl_seconds=settings.IDEMPOTENCY_TTL_SECONDS,
        )
        app_state.http_ingest_sources[structure_id] = src
    return src


@app.post("/api/v1/structures/{structure_id}/frames", summary="Ingest Batch Sensor Frames (HTTP Binary or JSON)")
async def ingest_frames_http(
    structure_id: str,
    request: Request,
    principal: AuthPrincipal = require_policy("ingestion.push"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    """Authenticated (DB-hashed API key or engineer session), idempotent, size- and rate-limited batch frame endpoint."""
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    p_rt = app_state.pluggable_registry.get(structure_id)
    if p_rt is None:
        raise HTTPException(status_code=404, detail="Resource not found")

    idempotency_key = request.headers.get("idempotency-key")

    raw_body = await request.body()
    if len(raw_body) > settings.MAX_FRAME_PAYLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Payload {len(raw_body)} bytes exceeds limit {settings.MAX_FRAME_PAYLOAD_BYTES} bytes.",
        )

    http_src = _get_or_create_http_source(structure_id, p_rt)
    if not http_src.check_rate_limit():
        raise HTTPException(status_code=429, detail="HTTP ingestion rate limit exceeded.")

    content_type = request.headers.get("content-type", "").lower()
    frames_to_ingest: List[Frame] = []
    try:
        if "octet-stream" in content_type or raw_body[:4] == b"SHMF":
            frame = decode_frame_binary(
                raw_body,
                max_bytes=settings.MAX_FRAME_PAYLOAD_BYTES,
            )
            if frame.structure_id and frame.structure_id != structure_id:
                raise ValueError(
                    f"Frame structure_id {frame.structure_id!r} != endpoint {structure_id!r}"
                )
            frame.structure_id = structure_id
            if not frame.source_id or frame.source_id == "unknown":
                frame.source_id = "http_binary"
            frames_to_ingest.append(frame)
        else:
            payload = json.loads(raw_body.decode("utf-8"))
            raw_list = payload.get("frames") if isinstance(payload, dict) and "frames" in payload else [payload]
            for idx, item in enumerate(raw_list):
                arr = np.asarray(item["samples"], dtype=np.float32)
                if arr.ndim == 1:
                    arr = arr.reshape(1, -1)
                frames_to_ingest.append(
                    Frame(
                        structure_id=item.get("structure_id", structure_id),
                        sensor_ids=list(item.get("sensor_ids") or p_rt.config.channel_names[: arr.shape[1]]),
                        t0=int(item["t0"]),
                        fs=float(item.get("fs", p_rt.config.effective_native_fs)),
                        samples=arr,
                        seq=int(item.get("seq", idx)),
                        source_id=str(item.get("source_id", "http_json")),
                        flags=dict(item.get("flags") or {}),
                    )
                )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Malformed frame payload: {exc}")

    # Idempotency check & synchronous processing through Stage 4 pipeline
    accepted_count = 0
    duplicate_count = 0
    latest_telemetry: Optional[Dict[str, Any]] = None
    for idx, frame in enumerate(frames_to_ingest):
        item_key = f"{idempotency_key}:{idx}" if (idempotency_key and len(frames_to_ingest) > 1) else idempotency_key
        if item_key and http_src.is_duplicate_key(item_key):
            duplicate_count += 1
            continue
        latest_telemetry = p_rt.push_ingestion_item(frame, spool_write=False)
        accepted_count += 1

    return {
        "status": "duplicate_ignored" if (accepted_count == 0 and duplicate_count > 0) else "accepted",
        "structure_id": structure_id,
        "frames_accepted": accepted_count,
        "duplicates_ignored": duplicate_count,
        "combined_state": latest_telemetry.get("combined_state") if latest_telemetry else None,
    }


@app.get("/api/v1/structures/{structure_id}/ingestion", summary="Get Ingestion Throughput, Lag & Quality Summary")
async def get_structure_ingestion_health(
    structure_id: str,
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    p_rt = app_state.pluggable_registry.get(structure_id)
    if p_rt is not None:
        return p_rt.get_ingestion_health()

    rt = app_state.structure_registry.get(structure_id)
    if rt is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    return {
        "structure_id": structure_id,
        "source_type": rt.ingestion_source.__class__.__name__ if rt.ingestion_source else "unknown",
        "source_status": "UP" if rt.is_running else "IDLE",
        "frames_processed": rt.inference_count,
    }


@app.get("/api/v1/structures/{structure_id}/quality/events", summary="Get Isolated Data-Quality Events")
async def get_structure_quality_events(
    structure_id: str,
    limit: int = Query(100, ge=1, le=1000),
    unresolved_only: bool = Query(False),
    principal: AuthPrincipal = require_policy("structures.read"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    p_rt = app_state.pluggable_registry.get(structure_id)
    if p_rt is None:
        return {"structure_id": structure_id, "count": 0, "events": [], "quality": None}
    events = [e.model_dump() for e in p_rt.quality_layer.get_events(limit=limit, unresolved_only=unresolved_only)]
    return {
        "structure_id": structure_id,
        "count": len(events),
        "events": events,
        "quality": p_rt.last_quality_report.model_dump() if p_rt.last_quality_report else None,
    }


async def simulate_fault_for_structure(
    structure_id: str,
    req: FaultInjectionRequest,
    principal: AuthPrincipal = require_policy("demo.actions"),
    session: AsyncSession = Depends(get_scoped_session),
) -> FaultInjectionResponse:
    """Injects fault on a specific demo structure (non-prod + DEMO_MODE + org_admin only)."""
    if is_production_env() or not settings.is_demo_mode_active():
        raise HTTPException(status_code=404, detail="Not found")
    db_s = await _ensure_structure_in_org(session, structure_id, principal.org_id)
    if not db_s.is_demo:
        raise HTTPException(status_code=403, detail="Fault injection allowed ONLY on is_demo=true structures")
    rt = app_state.structure_registry.get(structure_id)
    if not rt:
        raise HTTPException(status_code=404, detail="Resource not found")

    if req.fault_type.lower() == "reset":
        if isinstance(rt.ingestion_source, SimulatorSource):
            rt.ingestion_source.clear_faults()
        rt.state_machine.reset()
        rt._last_persisted_status = "NORMAL"
        return FaultInjectionResponse(
            status="success",
            message=f"All faults reset to baseline for '{structure_id}'.",
            structure_id=structure_id,
            node_id=req.node_id or (rt.config.channel_names[0] if rt.config.channel_names else "all"),
            severity=0.0,
        )

    fault_map = {
        "structural_degradation": ("Sensor_MidSpan_Girder", "stiffness_loss", 0.65),
        "foundation_settlement":  ("Sensor_Abutment_Left",  "settlement",     0.50),
        "dynamic_impulse":        ("Sensor_MidSpan_Girder", "spike",          0.85),
    }

    if req.fault_type in fault_map:
        default_node, actual_fault, default_sev = fault_map[req.fault_type]
        target_node = req.node_id if (req.node_id and req.node_id in rt.config.channel_names) else default_node
        actual_fault_type = actual_fault
        actual_sev = req.severity if req.severity != 0.5 else default_sev
    else:
        target_node = req.node_id or "Sensor_MidSpan_Girder"
        actual_fault_type = req.fault_type
        actual_sev = req.severity

    if target_node not in rt.config.channel_names:
        target_node = rt.config.channel_names[0]

    if not isinstance(rt.ingestion_source, SimulatorSource):
        raise HTTPException(status_code=400, detail="Fault injection is only supported on Simulator sources.")

    rt.ingestion_source.inject_fault(node_id=target_node, fault_type=actual_fault_type, severity=actual_sev)
    return FaultInjectionResponse(
        status="success",
        message=f"Fault '{actual_fault_type}' injected on {structure_id}:{target_node}",
        structure_id=structure_id,
        node_id=target_node,
        severity=actual_sev,
    )


async def reset_faults_for_structure(
    structure_id: str,
    principal: AuthPrincipal = require_policy("demo.actions"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, str]:
    """Clears all injected faults on a specific demo structure."""
    if is_production_env() or not settings.is_demo_mode_active():
        raise HTTPException(status_code=404, detail="Not found")
    await _ensure_structure_in_org(session, structure_id, principal.org_id)
    rt = app_state.structure_registry.get(structure_id)
    if not rt:
        raise HTTPException(status_code=404, detail="Resource not found")

    if isinstance(rt.ingestion_source, SimulatorSource):
        rt.ingestion_source.clear_faults()
    rt.state_machine.reset()
    return {"status": "success", "message": f"Faults cleared for structure '{structure_id}'."}


async def legacy_simulate_fault(
    req: FaultInjectionRequest,
    principal: AuthPrincipal = require_policy("demo.actions"),
    session: AsyncSession = Depends(get_scoped_session),
) -> FaultInjectionResponse:
    return await simulate_fault_for_structure("bridge_demo_01", req, principal=principal, session=session)


async def legacy_reset_faults(
    principal: AuthPrincipal = require_policy("demo.actions"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, str]:
    return await reset_faults_for_structure("bridge_demo_01", principal=principal, session=session)


# Q2: Demo fault routes mounted ONLY outside production AND when DEMO_MODE=true
if not _IS_PROD and settings.DEMO_MODE:
    app.add_api_route("/api/v1/structures/{structure_id}/simulate-fault", simulate_fault_for_structure, methods=["POST"], response_model=FaultInjectionResponse)
    app.add_api_route("/api/v1/structures/{structure_id}/reset-faults", reset_faults_for_structure, methods=["POST"])
    app.add_api_route("/api/v1/simulate-fault", legacy_simulate_fault, methods=["POST"], response_model=FaultInjectionResponse)
    app.add_api_route("/api/v1/reset-faults", legacy_reset_faults, methods=["POST"])


# Multi-Structure & Legacy WebSocket Routes (Part D: single-use ticket + role filter + revocation)
async def _authenticate_ws_ticket(websocket: WebSocket, structure_id: str) -> Optional[Dict[str, Any]]:
    """Reject raw JWT in URL; consume single-use WsTicket and verify session/org before accept()."""
    if websocket.query_params.get("token") or websocket.query_params.get("jwt") or websocket.query_params.get("access_token"):
        await websocket.close(code=4401, reason="Long-lived tokens in URL forbidden; use ws_ticket")
        return None
    raw_ticket = (websocket.query_params.get("ticket") or "").strip()
    if len(raw_ticket) < 16:
        await websocket.close(code=4401, reason="Missing or malformed ws_ticket")
        return None

    th = sha256_hex(raw_ticket)
    sm = get_app_session_maker()
    async with sm() as session:
        async with session.begin():
            row = (
                await session.execute(text("SELECT * FROM resolve_ws_ticket_by_hash(:th)"), {"th": th})
            ).mappings().first()
            if row is None or str(row["structure_id"]) != structure_id:
                await websocket.close(code=4401, reason="Invalid, expired, or reused ws_ticket")
                return None

            sess_id = row["session_id"]
            if sess_id:
                s_row = (
                    await session.execute(select(DBRefreshToken).where(DBRefreshToken.id == sess_id))
                ).scalar_one_or_none()
                if s_row is None or s_row.revoked_at is not None:
                    await websocket.close(code=4401, reason="Session revoked")
                    return None

            await bind_tenant_context(session, row["org_id"])
            st_row = (
                await session.execute(
                    select(DBStructure.structure_id).where(
                        DBStructure.org_id == row["org_id"],
                        DBStructure.structure_id == structure_id,
                    )
                )
            ).scalar_one_or_none()
            if st_row is None:
                await websocket.close(code=4404, reason="Structure not found in organization")
                return None

            return {
                "user_id": str(row["user_id"]),
                "org_id": str(row["org_id"]),
                "role": str(row["role"]),
                "session_id": str(sess_id) if sess_id else None,
                "expires_at": time.time() + float(settings.JWT_ACCESS_TTL_SECONDS),
            }


@app.websocket("/ws/{structure_id}/telemetry")
async def websocket_structure_telemetry_standard(websocket: WebSocket, structure_id: str):
    """Standardized WebSocket telemetry route /ws/{structure_id}/telemetry."""
    await websocket_structure_telemetry(websocket, structure_id=structure_id)


@app.websocket("/ws/telemetry/{structure_id}")
async def websocket_structure_telemetry(websocket: WebSocket, structure_id: str):
    """WebSocket streaming org-isolated, role-filtered real-time JSON telemetry."""
    rt = app_state.structure_registry.get(structure_id) or app_state.pluggable_registry.get(structure_id)
    if rt is None:
        await websocket.close(code=1008)
        return

    meta = await _authenticate_ws_ticket(websocket, structure_id)
    if meta is None:
        return

    client_id = await app_state.conn_manager.connect(
        websocket,
        structure_id=structure_id,
        org_id=meta["org_id"],
        role=meta["role"],
        user_id=meta["user_id"],
        session_id=meta["session_id"],
        expires_at=meta["expires_at"],
    )
    if client_id is None:
        return

    sm = get_app_session_maker()
    try:
        while True:
            try:
                message = await asyncio.wait_for(websocket.receive_text(), timeout=15.0)
            except asyncio.TimeoutError:
                message = None

            if time.time() >= float(meta["expires_at"]):
                await websocket.close(code=4401, reason="Token expired")
                break

            if meta["session_id"]:
                async with sm() as chk_sess:
                    rev = (
                        await chk_sess.execute(
                            select(DBRefreshToken.revoked_at).where(DBRefreshToken.id == meta["session_id"])
                        )
                    ).scalar_one_or_none()
                    if rev is not None:
                        await websocket.close(code=4401, reason="Session revoked")
                        break

            if message == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        logger.info(f"Client {client_id} disconnected cleanly from {structure_id}.")
    except Exception as err:
        logger.warning(f"WebSocket client loop exception ({client_id}): {err}")
    finally:
        await app_state.conn_manager.disconnect(client_id, structure_id=structure_id)


@app.websocket("/ws/telemetry")
async def legacy_websocket_telemetry(websocket: WebSocket):
    """Backwards-compatible legacy route defaulting to bridge_demo_01."""
    await websocket_structure_telemetry(websocket, structure_id="bridge_demo_01")
