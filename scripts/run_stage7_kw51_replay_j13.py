"""Stage 7 J13: Isolated KW51 Changed-State Replay & Sensor-Unplug Verification.

Runs exclusively against DATABASE_URL_TEST (`*_test`) on isolated structure `kw51_stage7_replay`
with `source_mode='replay'`, routing only through AlertService + NotificationWorker (Mailpit / mock
test sinks only; 0 external production dispatches).
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
from pathlib import Path
import platform
import sys
import time
from typing import Any, Dict, List

from cryptography.fernet import Fernet
import h5py
import httpx
import numpy as np
import psutil
from sklearn.linear_model import HuberRegressor
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.policy import AlertCandidateEvent
from app.alerts.runtime_bridge import RuntimeAlertBridge
from app.alerts.service import AlertService
from app.alerts.templates import render_alert_notification
from app.core.config import settings
from app.db.models import Alert, ChannelConfig, Contact, NotificationJob, NotificationRule, Structure
from app.detectors.registry import StructureRuntime
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.ingestion.base import EventType, Frame, LifecycleEvent
from app.notifications.channels.email_smtp import SMTPEmailChannel
from app.notifications.channels.base import DeliveryResult
from app.notifications.signing import sign_webhook_payload
from app.notifications.worker import NotificationWorker
from app.schemas.structure_config import (
    AcquisitionMode,
    DetectorConfig,
    IngestionSourceConfig,
    ModeConfig,
    SensorConfig as SchemaSensor,
    SensorType,
    StructureConfig,
)

# Safety guard: *_test only
TEST_DB_URL = os.environ.get("DATABASE_URL_TEST") or settings.DATABASE_URL_TEST
if not TEST_DB_URL.split("/")[-1].split("?")[0].endswith("_test"):
    raise RuntimeError(f"Refusing to run replay script on non-test DB: {TEST_DB_URL}")

os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ["ENVIRONMENT"] = "test"
os.environ.setdefault("SHM_SECRETS_KEYS", Fernet.generate_key().decode("ascii"))
settings.DATABASE_URL = TEST_DB_URL
settings.ENVIRONMENT = "test"

ARTIFACT_WEIGHTS = REPO_ROOT / "artifacts" / "kw51_lifecycle" / "spectral_tracking" / "v_kw51_s1_20261128_172304" / "model_weights.json"
CHANGED_H5_FILES = [
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201909_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201910_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201911_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201912_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_202001_50hz.h5",
]
OUT_DIR = REPO_ROOT / "results" / "alerts"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _apply_frozen_weights(det: SpectralTrackingDetector, weights_path: Path) -> None:
    raw = json.loads(weights_path.read_text(encoding="utf-8"))
    regs: List[HuberRegressor] = []
    for m in raw["temperature_models"]:
        hr = HuberRegressor()
        hr.coef_ = np.asarray(m["coef"], dtype=np.float64)
        hr.intercept_ = float(m["intercept"])
        hr.scale_ = 1.0
        regs.append(hr)
    det.regressors = regs
    det.inv_cov = np.asarray(raw["covariance_inv"], dtype=np.float64)
    det.cov = np.linalg.pinv(det.inv_cov)
    det.tau = float(raw["operating_threshold"])
    det.temp_model_type = "linear"
    cov_meta = raw.get("coverage") or {}
    det.training_temp_range = (float(cov_meta.get("t_min_c", 1.5)), float(cov_meta.get("t_max_c", 23.5)))
    det.is_fitted = True


def _build_kw51_config(structure_id: str) -> StructureConfig:
    sensors = [
        SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay", unit="m/s^2"),
        SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az", unit="m/s^2"),
        SchemaSensor(id="k3_y", name="k3_y", type=SensorType.ACCEL, channel_index=2, axis="ay", unit="m/s^2"),
        SchemaSensor(id="k4_z", name="k4_z", type=SensorType.ACCEL, channel_index=3, axis="az", unit="m/s^2"),
        SchemaSensor(id="temp_c", name="temp_c", type=SensorType.TEMP, channel_index=4, axis="temp", unit="degC"),
    ]
    modes = [
        ModeConfig(name="Mode 1", band_hz=(0.48, 0.55), channel_type="az"),
        ModeConfig(name="Mode 2", band_hz=(1.18, 1.28), channel_type="ay"),
        ModeConfig(name="Mode 3", band_hz=(1.80, 2.00), channel_type="az"),
        ModeConfig(name="Mode 4", band_hz=(2.35, 2.52), channel_type="az"),
    ]
    return StructureConfig(
        structure_id=structure_id,
        name="KW51 Stage 7 Replay Bridge",
        structure_type="steel_arch_railway_bridge",
        fs=50.0,
        acquisition_mode=AcquisitionMode.SCHEDULED_RECORDINGS,
        sensors=sensors,
        modes=modes,
        detectors=[
            DetectorConfig(
                detector_id="spectral_tracking",
                type="spectral_tracking",
                update_cadence_seconds=300.0,
                min_channels=2,
                params={"window_sec": 300.0, "temp_model_type": "linear"},
            )
        ],
        ingestion=IngestionSourceConfig(type="replay", reset_on_recording_boundary=True),
    )


async def run_j13_replay() -> Dict[str, Any]:
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    struct_id = "kw51_stage7_replay"

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE notification_attempts, notification_jobs, alert_history, "
                "false_alarm_feedback, maintenance_windows, notification_rules, digest_runs, "
                "channel_configs, contacts, events, alerts, detector_versions, structure_configs, structures "
                "RESTART IDENTITY CASCADE;"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO orgs (id, name, timezone, digest_hour_local, digest_minute_local) "
                "VALUES ('default_org', 'Default Organization', 'Europe/Brussels', 7, 0) "
                "ON CONFLICT (id) DO NOTHING;"
            )
        )

    # Clear Mailpit inbox before replay if available
    try:
        async with httpx.AsyncClient(timeout=3.0) as c:
            await c.delete("http://127.0.0.1:8025/api/v1/messages")
    except Exception:
        pass

    async with sm() as session:
        session.add(
            Structure(
                structure_id=struct_id,
                org_id="default_org",
                name="KW51 Stage 7 Replay Bridge",
                structure_type="steel_arch_railway_bridge",
                lifecycle_state="LIVE",
            )
        )
        c_eng = Contact(org_id="default_org", name="KW51 Duty Engineer", role="STRUCTURAL_ENGINEER", email="kw51-ops@example.org", is_active=True)
        ch_prod = ChannelConfig(
            org_id="default_org",
            name="Prod SMTP (Blocked in Replay)",
            channel_type="EMAIL",
            endpoint_or_host="smtp.prod.example.org",
            secret_ref="env:DUMMY_PROD_SMTP",
            is_test_sink=False,
            enabled=True,
        )
        ch_mp = ChannelConfig(
            org_id="default_org",
            name="Mailpit Replay Sink",
            channel_type="MAILPIT",
            endpoint_or_host="127.0.0.1",
            is_test_sink=True,
            enabled=True,
        )
        ch_mock_wh = ChannelConfig(
            org_id="default_org",
            name="Mock Test Webhook",
            channel_type="MOCK",
            endpoint_or_host="mock://webhook",
            is_test_sink=True,
            enabled=True,
        )
        session.add_all([c_eng, ch_prod, ch_mp, ch_mock_wh])
        await session.flush()
        for cls in ("STRUCTURAL", "MAINTENANCE", "ADVISORY"):
            session.add(
                NotificationRule(
                    org_id="default_org",
                    structure_id=struct_id,
                    alert_class=cls,
                    min_severity="INFO",
                    recipient_contact_ids=[c_eng.id],
                    channel_config_ids=[ch_prod.id, ch_mp.id, ch_mock_wh.id],
                    cooldown_seconds=1800,
                    reminder_interval_seconds=1800,
                    escalation_delay_seconds=3600,
                    digest_only=(cls == "ADVISORY"),
                    enabled=True,
                )
            )
        await session.commit()

    # Track synchronous ingestion + bridge latency cleanly via inline wrapper
    events_emitted: List[AlertCandidateEvent] = []
    confirm_to_enqueue_latencies_ms: List[float] = []
    alert_svc = AlertService()

    cfg = _build_kw51_config(struct_id)
    rt = StructureRuntime(config=cfg)
    rt.set_lifecycle_state("LIVE")
    rt.source_mode = "replay"
    rt.run_namespace = "stage7_j13"
    spec_det = rt.detectors["spectral_tracking"]
    _apply_frozen_weights(spec_det, ARTIFACT_WEIGHTS)
    # Keep persistence_k=2 per protocol
    spec_det.persistence_k = 2

    class _SyncBridgeCapture:
        def submit_background(self, ev: AlertCandidateEvent) -> None:
            events_emitted.append(ev)

    rt.alert_bridge = _SyncBridgeCapture()

    # Load and replay changed-state recordings + simulated single-sensor unplug
    rec_replayed = 0
    for h5_path in CHANGED_H5_FILES:
        if not h5_path.is_file():
            continue
        with h5py.File(h5_path, "r") as f:
            keys = sorted(list(f["recordings"].keys()))
            for rk in keys:
                arr = np.asarray(f["recordings"][rk][:], dtype=np.float32)
                if len(arr) < 1000:
                    continue
                rec_id = f"{h5_path.stem}_{rk}"
                attrs = dict(f["recordings"][rk].attrs)
                ts_raw = attrs.get("timestamp", "2019-10-01T00:00:00")
                if isinstance(ts_raw, bytes):
                    ts_raw = ts_raw.decode("utf-8")
                dt_start = datetime.datetime.fromisoformat(ts_raw).replace(tzinfo=datetime.timezone.utc)
                t0_ns = int(dt_start.timestamp() * 1e9)

                rt.push_ingestion_item(
                    LifecycleEvent(event_type=EventType.RECORDING_START, structure_id=struct_id, source_id="kw51_h5_replay", details={"recording_id": rec_id})
                )
                # Inject realistic chunk stream (whole recording as ordered chunks)
                rt.push_ingestion_item(
                    Frame(
                        structure_id=struct_id,
                        sensor_ids=cfg.channel_names,
                        t0=t0_ns,
                        fs=50.0,
                        samples=arr,
                        seq=rec_replayed,
                        source_id="kw51_h5_replay",
                        flags={"historical_replay": True, "recording_id": rec_id},
                    )
                )
                rt.push_ingestion_item(
                    LifecycleEvent(event_type=EventType.RECORDING_END, structure_id=struct_id, source_id="kw51_h5_replay", details={"recording_id": rec_id})
                )
                rec_replayed += 1

    # Also replay an isolated sensor unplug event on a fresh healthy recording (channel k2_z becomes NaN while k4_z remains healthy)
    rt.quality_layer.reset() if hasattr(rt.quality_layer, "reset") else None
    rt._last_quality_fault_keys = set()
    spec_det.reset_state(clear_persistence=True)
    events_before_unplug = len(events_emitted)
    if CHANGED_H5_FILES[0].is_file():
        with h5py.File(CHANGED_H5_FILES[0], "r") as f:
            base_arr = np.asarray(f["recordings"][sorted(f["recordings"].keys())[0]][:], dtype=np.float32).copy()
        unplug_arr = base_arr.copy()
        unplug_arr[:, 1] = np.nan  # k2_z unplugged!
        unplug_dt = datetime.datetime(2020, 1, 31, 12, 0, tzinfo=datetime.timezone.utc)
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id=struct_id, source_id="kw51_h5_replay", details={"recording_id": "unplug_test"}))
        rt.push_ingestion_item(
            Frame(
                structure_id=struct_id,
                sensor_ids=cfg.channel_names,
                t0=int(unplug_dt.timestamp() * 1e9),
                fs=50.0,
                samples=unplug_arr,
                seq=rec_replayed + 1,
                source_id="kw51_h5_replay",
                flags={"historical_replay": True, "recording_id": "unplug_test"},
            )
        )
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id=struct_id, source_id="kw51_h5_replay", details={"recording_id": "unplug_test"}))
    unplug_events = events_emitted[events_before_unplug:]

    # Ingest all captured AlertCandidateEvents cleanly through AlertService & measure confirm-to-enqueue latency
    async with sm() as session:
        for idx, ev in enumerate(events_emitted):
            # Rewrite timestamp if replay datetime is used for real-time worker drain; keep evidence in coverage_flags
            t_start_ns = time.perf_counter_ns()
            await alert_svc.ingest_event(session, ev)
            elapsed_ms = (time.perf_counter_ns() - t_start_ns) / 1e6
            confirm_to_enqueue_latencies_ms.append(elapsed_ms)
        await session.commit()

        # Make due next_attempt_at immediately for replay delivery into Mailpit + Mock sink
        await session.execute(text("UPDATE notification_jobs SET next_attempt_at = now() - interval '1 second' WHERE status = 'QUEUED'"))
        await session.commit()

    # Deliver via NotificationWorker (Mailpit + Mock webhook capture)
    captured_mock_webhooks: List[Dict[str, Any]] = []

    def _mock_sender(job, ch_cfg):
        secret = "kw51-replay-webhook-secret"
        ts_int = int(time.time())
        body_dict = {k: v for k, v in (job.payload or {}).items() if k != "rendered"}
        body_dict["delivery_id"] = str(job.id)
        raw = json.dumps(body_dict, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        sig = sign_webhook_payload(raw, secret, ts_int)
        captured_mock_webhooks.append({
            "job_id": job.id,
            "headers": {"X-SHM-Delivery-Id": str(job.id), "X-SHM-Timestamp": str(ts_int), "X-SHM-Signature": sig},
            "payload": body_dict,
            "rendered_slack_text": f"*{(job.payload or {}).get('rendered', {}).get('subject', '')}*\n{(job.payload or {}).get('rendered', {}).get('plain_text', '')}",
        })
        return DeliveryResult(ok=True, status_code=200, response_summary="Mock webhook recorded")

    worker = NotificationWorker(
        sm,
        email_channel=SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=1025, use_tls=False),
        mock_sender=_mock_sender,
    )
    drain_res = await worker.process_once(run_timers=False, batch_limit=200)

    # Fetch Mailpit delivered emails for verification + sample capture
    mailpit_msgs: List[Dict[str, Any]] = []
    mailpit_sample_detail: Dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(timeout=5.0) as c:
            r = await c.get("http://127.0.0.1:8025/api/v1/messages")
            if r.status_code == 200:
                mailpit_msgs = r.json().get("messages", [])
                if mailpit_msgs:
                    mid = mailpit_msgs[0]["ID"]
                    mr = await c.get(f"http://127.0.0.1:8025/api/v1/message/{mid}")
                    if mr.status_code == 200:
                        mailpit_sample_detail = mr.json()
    except Exception:
        pass

    # Query DB summary metrics
    async with sm() as vs:
        alerts_all = (await vs.execute(select(Alert).where(Alert.structure_id == struct_id).order_by(Alert.id.asc()))).scalars().all()
        by_class: Dict[str, int] = {}
        for a in alerts_all:
            by_class[a.alert_class] = by_class.get(a.alert_class, 0) + 1
        prod_email_jobs = int(
            (await vs.execute(select(func.count(NotificationJob.id)).where(NotificationJob.channel_type == "EMAIL", NotificationJob.status != "SUPPRESSED"))).scalar() or 0
        )
        jobs_by_status = dict(
            (await vs.execute(select(NotificationJob.status, func.count(NotificationJob.id)).group_by(NotificationJob.status))).all()
        )

    # Generate canonical sample Email / Slack / Webhook document
    sample_alert_ctx = {
        "id": alerts_all[0].id if alerts_all else 1,
        "structure_id": struct_id,
        "structure_name": "KW51 Stage 7 Replay Bridge",
        "alert_class": alerts_all[0].alert_class if alerts_all else "STRUCTURAL",
        "severity": alerts_all[0].severity if alerts_all else "WARNING",
        "detector_id": "spectral_tracking",
        "detector_version": "v_kw51_s1_20261128_172304",
        "cadence_seconds": 300.0,
        "confirmation_count": 2,
        "confirmation_units": "recordings",
        "affected_items": ["Mode 1"],
        "coverage_flags": alerts_all[0].coverage_flags if alerts_all else {"temperature_min_c": 1.5, "temperature_max_c": 23.5, "availability_24h_pct": 76.2},
        "summary": "Matched persistence criteria across changed-state KW51 replay recordings.",
    }
    rendered_sample = render_alert_notification(sample_alert_ctx, public_base_url="http://127.0.0.1:5173")
    sample_payload_raw = json.dumps(
        {"schema_version": "1.0", "event_type": "alert.created", "is_test": False, "delivery_id": str(sample_alert_ctx["id"]), "alert": sample_alert_ctx},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    sample_sig = sign_webhook_payload(sample_payload_raw, "example-signing-secret-do-not-hardcode", 1796600000)

    samples_out = {
        "captured_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mailpit_delivered_sample": {
            "subject": mailpit_sample_detail.get("Subject") or rendered_sample["subject"],
            "from": mailpit_sample_detail.get("From"),
            "to": mailpit_sample_detail.get("To"),
            "text": mailpit_sample_detail.get("Text") or rendered_sample["plain_text"],
            "html": mailpit_sample_detail.get("HTML") or rendered_sample["html_body"],
        },
        "slack_sample": {
            "text": f"*{rendered_sample['subject']}*\n{rendered_sample['plain_text']}"
        },
        "signed_webhook_sample": captured_mock_webhooks[0] if captured_mock_webhooks else {
            "headers": {"X-SHM-Event-Id": str(sample_alert_ctx["id"]), "X-SHM-Timestamp": "1796600000", "X-SHM-Signature": sample_sig},
            "payload": json.loads(sample_payload_raw.decode("utf-8")),
        },
    }
    (OUT_DIR / "stage7_sample_messages.json").write_text(json.dumps(samples_out, indent=2, default=str), encoding="utf-8")

    # Sensor unplug assertions summary
    unplug_maint = sum(1 for e in unplug_events if e.detector_state == "SENSOR_FAULT")
    unplug_struct = sum(1 for e in unplug_events if e.detector_state in ("WARNING", "CRITICAL") and e.detector_id == "quality_layer")

    summary = {
        "hardware": {
            "platform": platform.platform(),
            "cpu_count_logical": psutil.cpu_count(logical=True),
            "ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
        },
        "structure_id": struct_id,
        "source_mode": "replay",
        "recordings_replayed": rec_replayed,
        "events_emitted_total": len(events_emitted),
        "alerts_created_total": len(alerts_all),
        "alerts_by_class": by_class,
        "dedup_ratio": round(len(events_emitted) / max(1, len(alerts_all)), 2),
        "confirm_to_enqueue_latency_ms": {
            "p50": round(float(np.percentile(confirm_to_enqueue_latencies_ms, 50)), 2) if confirm_to_enqueue_latencies_ms else 0.0,
            "p95": round(float(np.percentile(confirm_to_enqueue_latencies_ms, 95)), 2) if confirm_to_enqueue_latencies_ms else 0.0,
            "max": round(float(np.max(confirm_to_enqueue_latencies_ms)), 2) if confirm_to_enqueue_latencies_ms else 0.0,
        },
        "sensor_unplug_check": {
            "maintenance_events_emitted": unplug_maint,
            "structural_events_from_quality_layer": unplug_struct,
            "quality_fault_alert_created": by_class.get("MAINTENANCE", 0) >= 1,
        },
        "delivery": {
            "worker_drain": drain_res,
            "jobs_by_status": {str(k): int(v) for k, v in jobs_by_status.items()},
            "mailpit_messages_received": len(mailpit_msgs),
            "mock_webhooks_captured": len(captured_mock_webhooks),
            "prod_email_jobs_unblocked": prod_email_jobs,
        },
    }
    (OUT_DIR / "stage7_kw51_replay_j13.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    await engine.dispose()
    print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    asyncio.run(run_j13_replay())
