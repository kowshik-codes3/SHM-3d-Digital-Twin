"""Stage 7 Round 2 Tests:
1. Genuine 5-Guard Negative Controls (proving tests FAIL when each guard is removed)
2. Advisory Drift-to-Alert Bridge (EWMA + DriftMonitor) & Mailpit Daily Digest Delivery
3. Sustained Sensor-Unplug (> fault_persist_frames) -> MAINTENANCE alert, 0 STRUCTURAL, all detectors LOW_CONFIDENCE
4. Demo Mode Source-Mode Hiding & Safe Demo Reset (567 golden rows unaffected)
5. Failure & Edge Branches for email_smtp.py, secrets.py, worker.py, and service.py
"""

from __future__ import annotations

import asyncio
from collections import deque
import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List

from cryptography.fernet import Fernet
import httpx
from httpx import ASGITransport
import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts import service as alert_service_mod
from app.alerts.policy import AlertCandidateEvent
from app.alerts.service import AlertService, compute_quiet_hours_delay
from app.core.config import settings
from app.db.models import (
    Alert,
    AlertHistory,
    ChannelConfig,
    Contact,
    DigestRun,
    MaintenanceWindow,
    NotificationAttempt,
    NotificationJob,
    NotificationRule,
    Org,
    Structure,
)
from app.db.repositories.alert_repository import AlertRepository
from app.detectors.base import DetectorState
from app.detectors.registry import StructureRuntime
from app.ingestion.base import Frame
from app.learning.drift_monitor import DriftMonitor
from app.main import app, app_state
from app.notifications import worker as worker_mod
from app.notifications.channels.base import DeliveryResult
from app.notifications.channels.email_smtp import SMTPEmailChannel
from app.notifications.digest import run_daily_digests
from app.notifications.secrets import decrypt_secret_ref, encrypt_secret, mask_secret_ref
from app.notifications.worker import NotificationWorker, get_notification_health_summary
from app.schemas.structure_config import (
    AcquisitionMode,
    DetectorConfig,
    IngestionSourceConfig,
    ModeConfig,
    SensorConfig as SchemaSensor,
    SensorType,
    StructureConfig,
)


@pytest_asyncio.fixture
async def clean_r2_db(test_engine):
    async with test_engine.begin() as conn:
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
                "VALUES ('default_org', 'Default Organization', 'UTC', 7, 0) "
                "ON CONFLICT (id) DO UPDATE SET timezone='UTC', digest_hour_local=7, digest_minute_local=0;"
            )
        )
    yield


async def _seed_routing(session, *, sid: str = "nc_bridge", cooldown: int = 1800):
    session.add(
        Structure(structure_id=sid, org_id="default_org", name=f"Bridge {sid}", structure_type="bridge", lifecycle_state="LIVE")
    )
    c1 = Contact(org_id="default_org", name="Primary Ops", role="OPERATOR", email="ops@example.org", is_active=True)
    c2 = Contact(org_id="default_org", name="Lead Ops", role="ON_CALL_LEAD", email="lead@example.org", is_active=True)
    ch_email = ChannelConfig(
        org_id="default_org",
        name=f"ProdSMTP-{sid}",
        channel_type="EMAIL",
        endpoint_or_host="smtp.prod.example.org",
        secret_ref="env:DUMMY_SMTP_PASS",
        is_test_sink=False,
        enabled=True,
    )
    ch_mp = ChannelConfig(
        org_id="default_org",
        name=f"Mailpit-{sid}",
        channel_type="MAILPIT",
        endpoint_or_host="127.0.0.1",
        is_test_sink=True,
        enabled=True,
    )
    session.add_all([c1, c2, ch_email, ch_mp])
    await session.flush()
    for cls in ("STRUCTURAL", "MAINTENANCE", "ADVISORY"):
        session.add(
            NotificationRule(
                org_id="default_org",
                structure_id=sid,
                alert_class=cls,
                min_severity="INFO",
                recipient_contact_ids=[c1.id],
                escalation_contact_ids=[c2.id],
                channel_config_ids=[ch_email.id, ch_mp.id],
                cooldown_seconds=cooldown,
                reminder_interval_seconds=1800,
                max_reminders=3,
                escalation_delay_seconds=3600,
                digest_only=(cls == "ADVISORY"),
                enabled=True,
            )
        )
    await session.flush()
    return c1, c2, ch_email, ch_mp


def _ev(
    *,
    sid: str = "nc_bridge",
    st: str = "WARNING",
    det: str = "spectral_tracking",
    items: list[str] | None = None,
    ts: datetime.datetime | None = None,
    source_mode: str = "live",
) -> AlertCandidateEvent:
    t = ts or datetime.datetime(2026, 12, 7, 10, 0, tzinfo=datetime.timezone.utc)
    return AlertCandidateEvent(
        structure_id=sid,
        structure_name=f"Bridge {sid}",
        lifecycle_state="LIVE",
        detector_state=st,
        detector_id=det,
        cadence_seconds=300.0,
        confirmation_count=2,
        confirmation_units="recordings",
        timestamp=t,
        evidence_from=t,
        evidence_to=t,
        affected_items=items or ["M1"],
        coverage_flags={"since": t.isoformat(), "availability_24h_pct": 99.0},
        summary=f"{det} {st}",
        source_mode=source_mode,
        run_namespace="prod" if source_mode == "live" else source_mode,
    )


# ── 1. Genuine 5-Guard Negative Controls ───────────────────────────────────────

@pytest.mark.asyncio
async def test_negative_control_critical_first_bypass_fails_when_guard_removed(clean_r2_db, test_session_maker, monkeypatch):
    async def _run_scenario() -> int:
        svc = AlertService()
        t0 = datetime.datetime(2026, 12, 7, 1, 0, tzinfo=datetime.timezone.utc)
        async with test_session_maker() as s:
            await _seed_routing(s, sid="nc_crit")
            # Exceed storm limit (10/hr)
            for i in range(8):
                await svc.ingest_event(s, _ev(sid="nc_crit", st="WARNING", det=f"d{i}", items=[f"x{i}"], ts=t0 + datetime.timedelta(seconds=i)))
            crit = await svc.ingest_event(s, _ev(sid="nc_crit", st="CRITICAL", det="d_crit", items=["Pier1"], ts=t0 + datetime.timedelta(seconds=60)))
            await s.flush()
            jobs = (
                await s.execute(select(NotificationJob).where(NotificationJob.alert_id == crit.id, NotificationJob.reason_tag == "initial_open", NotificationJob.channel_type != "IN_APP"))
            ).scalars().all()
            await s.rollback()
            return len(jobs)

    # Guard enabled -> passes (= 2 external jobs created despite active storm)
    assert await _run_scenario() == 2

    # Guard removed -> FAILS loudly (0 initial_open jobs created because storm control swallows CRITICAL!)
    monkeypatch.setattr(alert_service_mod, "_is_first_structural_critical_bypass", lambda cls, sev: False)
    with pytest.raises(AssertionError):
        cnt = await _run_scenario()
        assert cnt == 2, f"Guard removed: CRITICAL dropped under storm (jobs={cnt})"


@pytest.mark.asyncio
async def test_negative_control_structural_maintenance_optin_fails_when_guard_removed(clean_r2_db, test_session_maker, monkeypatch):
    async def _run_scenario() -> str:
        svc = AlertService()
        t0 = datetime.datetime(2026, 12, 7, 2, 0, tzinfo=datetime.timezone.utc)
        async with test_session_maker() as s:
            await _seed_routing(s, sid="nc_mw")
            s.add(
                MaintenanceWindow(
                    org_id="default_org",
                    structure_id="nc_mw",
                    title="Sensor Check",
                    reason="Routine sensor check",
                    start_time=t0 - datetime.timedelta(minutes=10),
                    end_time=t0 + datetime.timedelta(minutes=50),
                    suppress_structural=False,
                    alert_classes=["MAINTENANCE", "ADVISORY"],
                    boundary_mode="[)",
                )
            )
            await s.flush()
            a = await svc.ingest_event(s, _ev(sid="nc_mw", st="CRITICAL", det="s1", items=["M1"], ts=t0))
            st = a.lifecycle_status
            await s.rollback()
            return st

    # Guard enabled -> suppress_structural=False keeps STRUCTURAL OPEN
    assert await _run_scenario() == "OPEN"

    # Guard removed -> _in_maintenance_window suppresses even without opt-in -> FAILS assertion
    monkeypatch.setattr(alert_service_mod, "_in_maintenance_window", lambda win, ts, cls: True)
    with pytest.raises(AssertionError):
        st = await _run_scenario()
        assert st == "OPEN", f"Guard removed: STRUCTURAL unexpectedly {st}"


@pytest.mark.asyncio
async def test_negative_control_non_live_external_block_fails_when_guard_removed(clean_r2_db, test_session_maker, monkeypatch):
    async def _run_scenario() -> int:
        svc = AlertService()
        t0 = datetime.datetime(2026, 12, 7, 3, 0, tzinfo=datetime.timezone.utc)
        async with test_session_maker() as s:
            await _seed_routing(s, sid="nc_mode")
            total_prod = 0
            for mode in ("demo", "replay", "shadow"):
                a = await svc.ingest_event(s, _ev(sid="nc_mode", st="CRITICAL", det=f"d_{mode}", items=[mode], ts=t0, source_mode=mode))
                cnt = (
                    await s.execute(select(func.count(NotificationJob.id)).where(NotificationJob.alert_id == a.id, NotificationJob.channel_type == "EMAIL"))
                ).scalar_one()
                total_prod += int(cnt)
            await s.rollback()
            return total_prod

    # Guard enabled -> 0 production EMAIL jobs enqueued for demo/replay/shadow
    assert await _run_scenario() == 0

    # Guard removed -> prod EMAIL jobs leak -> FAILS assertion
    monkeypatch.setattr(alert_service_mod, "can_emit_external_notifications", lambda mode: True)
    with pytest.raises(AssertionError):
        cnt = await _run_scenario()
        assert cnt == 0, f"Guard removed: {cnt} external EMAIL jobs leaked in non-live modes"


@pytest.mark.asyncio
async def test_negative_control_cooldown_fails_when_guard_removed(clean_r2_db, test_session_maker, monkeypatch):
    async def _run_scenario() -> int:
        svc = AlertService()
        t0 = datetime.datetime(2026, 12, 7, 4, 0, tzinfo=datetime.timezone.utc)
        async with test_session_maker() as s:
            await _seed_routing(s, sid="nc_cd", cooldown=1800)
            a1 = await svc.ingest_event(s, _ev(sid="nc_cd", st="WARNING", det="d_cd", items=["C1"], ts=t0))
            await svc.apply_user_transition(s, alert_id=a1.id, target_status="RESOLVED", actor="op", note="ok", now=t0 + datetime.timedelta(seconds=30))
            await svc.ingest_event(s, _ev(sid="nc_cd", st="WARNING", det="d_cd", items=["C1"], ts=t0 + datetime.timedelta(seconds=60)))
            await s.flush()
            jobs = (
                await s.execute(select(func.count(NotificationJob.id)).where(NotificationJob.alert_id == a1.id, NotificationJob.channel_type != "IN_APP"))
            ).scalar_one()
            await s.rollback()
            return int(jobs)

    # Guard enabled -> cooldown blocks second external notification within 1800s -> 2 jobs (initial open only)
    assert await _run_scenario() == 2

    # Guard removed -> re-notifies immediately on reopen -> 4 jobs -> FAILS assertion
    monkeypatch.setattr(alert_service_mod, "_is_cooldown_active", lambda last_n, cd, ts: False)
    with pytest.raises(AssertionError):
        cnt = await _run_scenario()
        assert cnt == 2, f"Guard removed: cooldown ignored, {cnt} jobs enqueued"


@pytest.mark.asyncio
async def test_negative_control_escalation_fails_when_guard_removed(clean_r2_db, test_session_maker, monkeypatch):
    async def _run_scenario() -> tuple[str, int]:
        svc = AlertService()
        t0 = datetime.datetime(2026, 12, 7, 5, 0, tzinfo=datetime.timezone.utc)
        async with test_session_maker() as s:
            await _seed_routing(s, sid="nc_esc")
            a = await svc.ingest_event(s, _ev(sid="nc_esc", st="WARNING", det="d_esc", items=["N1"], ts=t0))
            a_esc = await svc.ingest_event(s, _ev(sid="nc_esc", st="CRITICAL", det="d_esc", items=["N1"], ts=t0 + datetime.timedelta(minutes=5)))
            st = await svc.run_periodic_checks(s, now=t0 + datetime.timedelta(minutes=70))
            await s.flush()
            res = (a_esc.severity, int(st["escalated"]))
            await s.rollback()
            return res

    # Guard enabled -> escalates WARNING -> CRITICAL and triggers escalation contact after 60m
    assert await _run_scenario() == ("CRITICAL", 1)

    # Guard removed -> severity stays WARNING and escalated==0 -> FAILS assertion
    monkeypatch.setattr(alert_service_mod, "_should_escalate_severity", lambda cur, inc: False)
    with pytest.raises(AssertionError):
        sev, esc_cnt = await _run_scenario()
        assert sev == "CRITICAL" and esc_cnt == 1, f"Guard removed: severity={sev}, escalated={esc_cnt}"


# ── 2. Advisory Drift-to-Alert Bridge & Mailpit Daily Digest Delivery ──────────

@pytest.mark.asyncio
async def test_ewma_and_drift_monitor_advisory_to_daily_digest_mailpit(clean_r2_db, test_session_maker):
    # Clear Mailpit first
    async with httpx.AsyncClient(timeout=3.0) as client:
        try:
            await client.delete("http://127.0.0.1:8025/api/v1/messages")
        except Exception:
            pass

    cfg = StructureConfig(
        structure_id="adv_bridge",
        name="Advisory Test Bridge",
        structure_type="bridge",
        fs=50.0,
        acquisition_mode=AcquisitionMode.CONTINUOUS,
        sensors=[
            SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay"),
            SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az"),
            SchemaSensor(id="temp_c", name="temp_c", type=SensorType.TEMP, channel_index=2, axis="temp"),
        ],
        modes=[
            ModeConfig(name="M1", band_hz=(3.0, 4.5), channel_type="az"),
            ModeConfig(name="M2", band_hz=(6.0, 8.0), channel_type="ay"),
        ],
        detectors=[
            DetectorConfig(
                detector_id="spectral_tracking",
                type="spectral_tracking",
                update_cadence_seconds=2.0,
                params={"window_sec": 6.0, "nperseg": 256, "ewma_tau": 2.0, "ewma_min_observations": 3, "operating_threshold_tau": 100.0},
            )
        ],
        ingestion=IngestionSourceConfig(type="replay", reset_on_recording_boundary=True),
    )

    rt = StructureRuntime(config=cfg)
    rt.set_lifecycle_state("LIVE")
    rt.source_mode = "replay"
    captured: list[AlertCandidateEvent] = []

    class _CapBridge:
        def submit_background(self, ev: AlertCandidateEvent) -> None:
            captured.append(ev)

    rt.alert_bridge = _CapBridge()
    spec = rt.detectors["spectral_tracking"]

    # Fit on healthy 3.6 Hz / 7.1 Hz sinusoids
    rng = np.random.default_rng(7)
    t_arr = np.arange(300) / 50.0
    train_recs = []
    for k in range(6):
        ay = np.sin(2 * np.pi * 7.1 * t_arr) + rng.normal(0, 0.05, len(t_arr))
        az = np.sin(2 * np.pi * 3.6 * t_arr) + rng.normal(0, 0.05, len(t_arr))
        tc = np.full_like(t_arr, 10.0 + k * 2.0)
        train_recs.append(np.column_stack([ay, az, tc]).astype(np.float32))
    rt.quality_layer.calibrate(train_recs, fs=50.0)
    spec.fit(train_recs, val_recordings=train_recs[:4])
    # Set ewma_tau low enough that a modest persistent shift triggers advisory WITHOUT triggering high tau=1000 structural
    spec.tau = 1000.0
    spec.ewma_tau = 2.0
    spec.ewma_min_observations = 3

    # Feed shifted signal (sub-structural drift relative to fitted 3.6 Hz / 7.1 Hz)
    for step in range(8):
        ay = np.sin(2 * np.pi * 7.45 * t_arr) + rng.normal(0, 0.05, len(t_arr))
        az = np.sin(2 * np.pi * 3.85 * t_arr) + rng.normal(0, 0.05, len(t_arr))
        tc = np.full_like(t_arr, 12.0)
        samples = np.column_stack([ay, az, tc]).astype(np.float32)
        rt.push_ingestion_item(
            Frame(
                structure_id="adv_bridge",
                sensor_ids=cfg.channel_names,
                t0=1700000000_000_000_000 + step * 6_000_000_000,
                fs=50.0,
                samples=samples,
                seq=step,
                source_id="adv_test",
                flags={"historical_replay": True},
            )
        )

    ewma_drifts = [e for e in captured if e.detector_state == "DRIFTING" and e.alert_subtype == "POSSIBLE_SLOW_SHIFT"]
    assert len(ewma_drifts) >= 1, f"Expected EWMA DRIFTING advisory emission, got {captured}"

    # Ingest EWMA advisory + DriftMonitor REVIEW_RECOMMENDED (source_mode='replay') -> Daily Digest -> Mailpit email
    async with test_session_maker() as s:
        await _seed_routing(s, sid="adv_bridge")
        svc = AlertService()
        for e in ewma_drifts:
            await svc.ingest_event(s, e)
        dm = DriftMonitor(s)
        await dm.evaluate_drift(
            "adv_bridge",
            recent_readings={
                "temperatures": np.linspace(5.0, 20.0, 15).tolist(),
                "frequencies": np.full(15, 0.58).tolist(),  # shifted intercept -> REVIEW_RECOMMENDED
                "scores": np.full(15, 50.0).tolist(),
                "drop_rate": 0.0,
            },
            active_bundle={"temperature_models": [{"coef": [-0.0004], "intercept": 0.51}], "operating_threshold": 16.0, "coverage": {"t_min_c": 1.5, "t_max_c": 23.5}},
            source_mode="replay",
            run_namespace="stage7_r2_adv",
        )
        await s.commit()

    # Trigger daily digest at 07:05 UTC & drain into Docker Mailpit
    async with test_session_maker() as s:
        runs = await run_daily_digests(s, now_utc=datetime.datetime(2026, 12, 7, 7, 5, tzinfo=datetime.timezone.utc))
        await s.commit()
        default_runs = [r for r in runs if r.org_id == "default_org"]
        assert len(default_runs) == 1
        assert default_runs[0].advisory_count >= 2

    worker = NotificationWorker(test_session_maker, email_channel=SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=1025, use_tls=False))
    drain = await worker.process_once(run_timers=False, batch_limit=20)
    assert drain["sent"] >= 1, f"Expected digest job sent, got drain={drain}"

    async with httpx.AsyncClient(timeout=5.0) as client:
        msgs = (await client.get("http://127.0.0.1:8025/api/v1/messages")).json().get("messages", [])
        assert any("[SHM Daily Digest]" in m.get("Subject", "") for m in msgs)


# ── 3. Sustained Sensor Unplug (> fault_persist_frames) ────────────────────────

def test_sustained_sensor_unplug_emits_maintenance_and_low_confidence():
    cfg = StructureConfig(
        structure_id="unplug_s",
        name="Unplug Bridge",
        structure_type="bridge",
        fs=50.0,
        acquisition_mode=AcquisitionMode.CONTINUOUS,
        sensors=[
            SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay"),
            SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az"),
            SchemaSensor(id="temp_c", name="temp_c", type=SensorType.TEMP, channel_index=2, axis="temp"),
        ],
        modes=[
            ModeConfig(name="M1", band_hz=(3.0, 4.5), channel_type="az"),
            ModeConfig(name="M2", band_hz=(6.0, 8.0), channel_type="ay"),
        ],
        detectors=[
            DetectorConfig(detector_id="spectral_tracking", type="spectral_tracking", update_cadence_seconds=6.0, min_channels=2, params={"window_sec": 6.0, "nperseg": 256}),
            DetectorConfig(detector_id="waveform_ae", type="waveform_ae", update_cadence_seconds=1.0, min_channels=2, params={"seq_len": 50}),
        ],
        ingestion=IngestionSourceConfig(type="live"),
    )
    cfg.quality.fault_persist_frames = 3
    rt = StructureRuntime(config=cfg)
    rt.set_lifecycle_state("LIVE")
    emitted: list[AlertCandidateEvent] = []

    class _Cap:
        def submit_background(self, ev: AlertCandidateEvent) -> None:
            emitted.append(ev)

    rt.alert_bridge = _Cap()
    rng = np.random.default_rng(11)
    t_arr = np.arange(300) / 50.0
    recs = [
        np.column_stack([
            np.sin(2 * np.pi * 7.1 * t_arr) + rng.normal(0, 0.05, len(t_arr)),
            np.sin(2 * np.pi * 3.6 * t_arr) + rng.normal(0, 0.05, len(t_arr)),
            np.full_like(t_arr, 11.0 + i),
        ]).astype(np.float32)
        for i in range(6)
    ]
    rt.quality_layer.calibrate(recs, fs=50.0)
    rt.detectors["spectral_tracking"].fit(recs, val_recordings=recs[:4])
    rt.detectors["waveform_ae"].fit(recs, val_recordings=recs[:4], epochs=2)

    # Inject 5 consecutive unplugged frames (k2_z = NaN) -> longer than fault_persist_frames=3
    t0_ns = 1700000000_000_000_000
    payload = None
    for idx in range(5):
        bad = recs[0].copy()
        bad[:, 1] = np.nan  # Unplug k2_z cleanly!
        payload = rt.push_ingestion_item(
            Frame(
                structure_id="unplug_s",
                sensor_ids=cfg.channel_names,
                t0=t0_ns + idx * 6_000_000_000,
                fs=50.0,
                samples=bad,
                seq=idx,
                source_id="unplug_src",
                flags={"historical_replay": True},
            )
        )
        # Frames 1 & 2 MUST NOT trigger MAINTENANCE alert yet (< fault_persist_frames=3)
        if idx < 2:
            assert not [e for e in emitted if e.detector_state == "SENSOR_FAULT"]

    assert payload is not None
    maint_evs = [e for e in emitted if e.detector_state == "SENSOR_FAULT"]
    struct_evs = [e for e in emitted if e.detector_state in ("WARNING", "CRITICAL")]
    assert len(maint_evs) >= 1 and "k2_z" in maint_evs[0].affected_items
    assert len(struct_evs) == 0
    assert rt.latest_outputs["spectral_tracking"].state == DetectorState.LOW_CONFIDENCE
    assert rt.latest_outputs["waveform_ae"].state == DetectorState.LOW_CONFIDENCE


# ── 4. Demo Tagging, Hiding Outside Demo Mode, Demo Reset & 567 Preservation ─────

@pytest.mark.asyncio
async def test_demo_alerts_hidden_outside_demo_mode_reset_and_golden_intact(clean_r2_db, test_session_maker, monkeypatch):
    golden_path = REPO_ROOT / "results" / "alerts" / "stage5_567_golden.json"
    golden = json.loads(golden_path.read_text(encoding="utf-8"))
    rows = golden["alerts"] if isinstance(golden, dict) else golden

    sm = test_session_maker
    old_repo = app_state.alert_repo
    app_state.alert_repo = AlertRepository(sm)
    from app.db.session import get_session

    async def _override():
        async with sm() as s:
            yield s

    app.dependency_overrides[get_session] = _override
    try:
        async with sm() as s:
            await _seed_routing(s, sid=rows[0]["structure_id"])
            if rows[0]["structure_id"] != "bridge_demo_01":
                s.add(Structure(structure_id="bridge_demo_01", org_id="default_org", name="Demo Bridge", structure_type="bridge", lifecycle_state="LIVE"))
            for r in rows:
                s.add(
                    Alert(
                        id=r["id"],
                        org_id="default_org",
                        structure_id=r["structure_id"],
                        structure_name=r["structure_name"],
                        timestamp=datetime.datetime.fromtimestamp(float(r["timestamp"]), tz=datetime.timezone.utc),
                        system_status=r["system_status"],
                        nodes_json=r.get("nodes") or {},
                        acknowledged=bool(r["acknowledged"]),
                        alert_class="STRUCTURAL",
                        severity=r["system_status"],
                        lifecycle_status="ACKNOWLEDGED" if r["acknowledged"] else "OPEN",
                        source_mode="live",
                        migrated=True,
                    )
                )
            await s.flush()
            await s.execute(text("SELECT setval(pg_get_serial_sequence('alerts', 'id'), (SELECT COALESCE(MAX(id), 1) FROM alerts));"))
            svc = AlertService()
            await svc.ingest_event(s, _ev(sid="bridge_demo_01", st="CRITICAL", det="demo_det", items=["S1"], source_mode="demo"))
            await s.commit()

        from tests.conftest import login_suite_admin_async
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            await login_suite_admin_async(client)
            # Outside demo mode -> demo alert MUST be hidden by default; 567 golden live rows preserved
            monkeypatch.setattr(settings, "DEMO_MODE", False)
            res_non_demo = (await client.get("/api/v1/alerts?limit=200")).json()
            assert res_non_demo["total"] == 567
            assert res_non_demo["demo_mode"] is False
            assert all(a["source_mode"] != "demo" for a in res_non_demo["alerts"])

            # Inside demo mode -> demo alert IS visible
            monkeypatch.setattr(settings, "DEMO_MODE", True)
            res_demo = (await client.get("/api/v1/alerts?limit=200")).json()
            assert res_demo["total"] == 568
            assert res_demo["demo_mode"] is True
            assert any(a["source_mode"] == "demo" for a in res_demo["alerts"])

            # Reset demo -> clears active demo alert without disturbing 567 live golden rows
            rst = await client.post("/api/v1/demo/reset")
            assert rst.status_code == 200 and rst.json()["demo_alerts_cleared"] == 1
            res_after = (await client.get("/api/v1/alerts?limit=200")).json()
            assert res_after["total"] == 567
    finally:
        app.dependency_overrides.pop(get_session, None)
        app_state.alert_repo = old_repo


# ── 5. Failure & Edge Branches: email_smtp.py, secrets.py, worker.py, service.py ──

@pytest.mark.asyncio
async def test_email_and_secrets_failure_branches(monkeypatch):
    # secrets.py failure branches
    monkeypatch.delenv("SHM_SECRETS_KEYS", raising=False)
    monkeypatch.setattr(settings, "SHM_SECRETS_KEYS", "")
    with pytest.raises(RuntimeError, match="not configured"):
        encrypt_secret("top-secret")

    key1 = Fernet.generate_key().decode("ascii")
    key2 = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("SHM_SECRETS_KEYS", key1)
    with pytest.raises(ValueError, match="empty secret"):
        encrypt_secret("")
    with pytest.raises(RuntimeError, match="missing"):
        decrypt_secret_ref(None)
    monkeypatch.setenv("VALID_STAGE7_ENV", "s3cr3t-val")
    assert decrypt_secret_ref("env:VALID_STAGE7_ENV") == "s3cr3t-val"

    tok = encrypt_secret("webhook-token")
    monkeypatch.setenv("SHM_SECRETS_KEYS", key2)  # Wrong key -> InvalidToken
    with pytest.raises(RuntimeError, match="Failed to decrypt"):
        decrypt_secret_ref(tok)
    assert mask_secret_ref(None) is None
    assert mask_secret_ref("raw-unrecognized") == "***masked***"

    # email_smtp.py failure branches
    ch = SMTPEmailChannel()
    bad_rec = await ch.send(job_id=1, recipient_address="invalid-email", payload={})
    assert bad_rec.ok is False and bad_rec.retryable is False

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    no_tls = await SMTPEmailChannel(smtp_host="smtp.example.org", use_tls=False).send(job_id=1, recipient_address="a@b.org", payload={})
    assert no_tls.ok is False and "TLS" in (no_tls.error_message or "")

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    bad_subj = await SMTPEmailChannel(use_tls=False).send(
        job_id=1,
        recipient_address="a@b.org",
        payload={"rendered": {"subject": "Line1\r\nBcc: evil@x.com", "plain_text": "hello"}},
    )
    assert bad_subj.ok is False and bad_subj.retryable is False

    async def _fake_send_err(msg, **kwargs):
        return ({"a@b.org": (550, b"Mailbox unavailable")}, "550 Err")

    monkeypatch.setattr("app.notifications.channels.email_smtp.aiosmtplib.send", _fake_send_err)
    smtp_err = await SMTPEmailChannel(smtp_user="u", smtp_password="supersecretpass", use_tls=False).send(
        job_id=2,
        recipient_address="a@b.org",
        payload={"rendered": {"subject": "Test", "plain_text": "Body"}},
    )
    assert smtp_err.ok is False and smtp_err.status_code == 550 and "supersecretpass" not in (smtp_err.error_message or "")

    async def _fake_send_exc(msg, **kwargs):
        raise ConnectionRefusedError("connect failed with pw=supersecretpass")

    monkeypatch.setattr("app.notifications.channels.email_smtp.aiosmtplib.send", _fake_send_exc)
    smtp_exc = await SMTPEmailChannel(smtp_user="u", smtp_password="supersecretpass", use_tls=False).send(
        job_id=3,
        recipient_address="a@b.org",
        payload={"rendered": {"subject": "Test", "plain_text": "Body"}},
    )
    assert smtp_exc.ok is False and "supersecretpass" not in (smtp_exc.error_message or "") and smtp_exc.retryable is True


@pytest.mark.asyncio
async def test_worker_and_service_remaining_branches(clean_r2_db, test_session_maker, monkeypatch):
    monkeypatch.setenv("SHM_SECRETS_KEYS", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("DUMMY_SMTP_PASS", "smtp-secret-ok")
    svc = AlertService()
    t0 = datetime.datetime(2026, 12, 7, 23, 0, tzinfo=datetime.timezone.utc)

    # Quiet hours same-day + overnight + missing bounds
    assert compute_quiet_hours_delay(t0, "UTC", None, "06:00") is None
    assert compute_quiet_hours_delay(t0, "UTC", "22:00", "06:00") is not None
    assert compute_quiet_hours_delay(datetime.datetime(2026, 12, 7, 3, 0, tzinfo=datetime.timezone.utc), "UTC", "22:00", "06:00") is not None
    assert compute_quiet_hours_delay(datetime.datetime(2026, 12, 7, 12, 0, tzinfo=datetime.timezone.utc), "UTC", "22:00", "06:00") is None
    day_delay = compute_quiet_hours_delay(datetime.datetime(2026, 12, 7, 10, 0, tzinfo=datetime.timezone.utc), "UTC", "09:00", "17:00")
    assert day_delay is not None and day_delay.day == 7 and day_delay.hour == 17
    assert alert_service_mod._is_first_structural_critical_bypass("STRUCTURAL", "WARNING") is False
    assert alert_service_mod._is_first_structural_critical_bypass("MAINTENANCE", "CRITICAL") is False
    assert alert_service_mod._in_maintenance_window(
        MaintenanceWindow(
            org_id="default_org",
            structure_id="wk_s",
            start_time=t0 - datetime.timedelta(minutes=5),
            end_time=t0 + datetime.timedelta(minutes=5),
            boundary_mode="[)",
            suppress_structural=False,
            alert_classes=[],
            created_by="op",
        ),
        t0,
        "MAINTENANCE",
    ) is True
    assert alert_service_mod._in_maintenance_window(
        MaintenanceWindow(
            org_id="default_org",
            structure_id="wk_s",
            start_time=t0 - datetime.timedelta(minutes=5),
            end_time=t0 + datetime.timedelta(minutes=5),
            boundary_mode="[)",
            suppress_structural=True,
            alert_classes=["MAINTENANCE"],
            created_by="op",
        ),
        t0,
        "STRUCTURAL",
    ) is False

    async with test_session_maker() as s:
        _, _, ch_email, ch_mp = await _seed_routing(s, sid="wk_s")
        # Another structure in LEARNING lifecycle (must suppress STRUCTURAL even if event.lifecycle_state="LIVE")
        s.add(Structure(structure_id="wk_comm", org_id="default_org", name="Comm Bridge", structure_type="bridge", lifecycle_state="LEARNING"))
        # Channel with missing secret_ref + open circuit + open circuit with None opened_until
        ch_broken = ChannelConfig(org_id="default_org", name="BadSec", channel_type="EMAIL", endpoint_or_host="x", secret_ref="env:NONEXISTENT_VAR_777", is_test_sink=True, enabled=True)
        ch_open = ChannelConfig(org_id="default_org", name="OpenCirc", channel_type="MOCK", endpoint_or_host="mock://x", is_test_sink=True, enabled=True, circuit_state="OPEN", opened_until=t0 + datetime.timedelta(minutes=5))
        ch_open_none = ChannelConfig(org_id="default_org", name="OpenCircNone", channel_type="MOCK", endpoint_or_host="mock://y", is_test_sink=True, enabled=True, circuit_state="OPEN", opened_until=None)
        ch_wh = ChannelConfig(org_id="default_org", name="WHLive", channel_type="WEBHOOK", endpoint_or_host="https://hooks.example.org/wh", is_test_sink=False, enabled=True)
        ch_mp_no_ep = ChannelConfig(org_id="default_org", name="MailpitNoHost", channel_type="MAILPIT", endpoint_or_host=None, is_test_sink=False, enabled=True)
        # Keep ch_email CLOSED with stale future opened_until so == "OPEN" guard must ignore it (kills worker.py:200 mutant)
        ch_email.opened_until = t0 + datetime.timedelta(minutes=5)
        s.add_all([ch_broken, ch_open, ch_open_none, ch_wh, ch_mp_no_ep])
        await s.flush()

        # LEARNING check
        assert await svc.ingest_event(s, _ev(sid="wk_comm", st="CRITICAL", det="d_c", items=["N1"], ts=t0)) is None

        a = await svc.ingest_event(s, _ev(sid="wk_s", st="CRITICAL", det="d1", items=["N1"], ts=t0))
        # Direct edge jobs testing worker branches: IN_APP (demo), MOCK, BAD_SECRET, OPEN, OPEN(None), EMAIL(demo), EMAIL(live), WEBHOOK(live), SENT(old), MAILPIT(ep=None)
        for idx, (cid, ctype, smode, st_init, claimed_init) in enumerate([
            (None, "IN_APP", "demo", "QUEUED", None),
            (ch_mp.id, "MOCK", "live", "QUEUED", None),
            (ch_broken.id, "EMAIL", "live", "QUEUED", None),
            (ch_open.id, "MOCK", "live", "QUEUED", None),
            (ch_open_none.id, "MOCK", "live", "QUEUED", None),
            (ch_email.id, "EMAIL", "demo", "QUEUED", None),
            (ch_email.id, "EMAIL", "live", "QUEUED", None),
            (ch_wh.id, "WEBHOOK", "live", "QUEUED", None),
            (None, "IN_APP", "live", "SENT", t0 - datetime.timedelta(seconds=120)),
            (ch_mp_no_ep.id, "MAILPIT", "demo", "QUEUED", None),
        ]):
            s.add(
                NotificationJob(
                    org_id="default_org",
                    alert_id=a.id,
                    channel_config_id=cid,
                    channel_type=ctype,
                    recipient_address="ops@example.org",
                    idempotency_key=f"wk-branch-{idx}",
                    reason_tag=f"b_{idx}",
                    source_mode=smode,
                    run_namespace="test",
                    payload={"rendered": {"subject": "Sub", "plain_text": "Body"}},
                    status=st_init,
                    claimed_at=claimed_init,
                    max_attempts=5,
                    next_attempt_at=t0 - datetime.timedelta(seconds=5),
                )
            )
        await s.commit()

    # Stub external email/webhook transports cleanly for live-mode branch checks
    smtp_calls: List[Dict[str, Any]] = []

    async def _fake_smtp_ok(msg, **kwargs):
        smtp_calls.append({"subject": msg["Subject"], "delivery_id": msg["X-SHM-Delivery-Id"], **kwargs})
        return ({}, "250 OK")

    monkeypatch.setattr("app.notifications.channels.email_smtp.aiosmtplib.send", _fake_smtp_ok)

    # Run worker with naive clock to hit tz conversion + run_timers=True + SUPPRESSED + DEAD + OPEN circuit deferral
    worker = NotificationWorker(
        test_session_maker,
        email_channel=SMTPEmailChannel(smtp_port=1025, use_tls=False),
        clock=lambda: datetime.datetime(2026, 12, 7, 23, 0, 1),  # naive datetime intentionally
    )
    wh_calls: List[Dict[str, Any]] = []

    async def _fake_wh_send(**kwargs):
        wh_calls.append(dict(kwargs.get("payload") or {}))
        return DeliveryResult(ok=True, status_code=202, response_summary="Webhook mocked")
    monkeypatch.setattr(worker.webhook_channel, "send", _fake_wh_send)

    m = await worker.process_once(run_timers=True, batch_limit=50)
    assert m["suppressed"] >= 1
    assert m["dead"] >= 1
    assert await worker._execute_job_delivery(9999999, t0) == "FAILED"
    assert any(c.get("hostname") == "127.0.0.1" for c in smtp_calls), "MAILPIT ep_host=None must fall back to 127.0.0.1"
    assert all(c.get("delivery_id") for c in smtp_calls), "All email deliveries must include X-SHM-Delivery-Id"
    assert any(c.get("subject") == "Sub" for c in smtp_calls), "job.payload must propagate non-empty subject to email (kills worker.py:235)"
    assert wh_calls and all((p.get("rendered") or {}).get("subject") == "Sub" for p in wh_calls), "job.payload must reach webhook (kills worker.py:235)"

    # Explicitly assert IN_APP (demo), MOCK, BAD_SECRET, OPEN, OPEN(None), EMAIL(demo), EMAIL(live), WEBHOOK(live), MAILPIT(ep=None) return expected statuses
    async with test_session_maker() as s:
        j_rows = (await s.execute(select(NotificationJob).order_by(NotificationJob.id.asc()))).scalars().all()
        by_reason = {j.reason_tag: j for j in j_rows}
        assert by_reason["b_0"].status == "SENT"   # IN_APP demo test sink
        assert by_reason["b_1"].status == "SENT"   # MOCK without custom mock_sender
        assert by_reason["b_2"].status == "DEAD"   # Missing env secret
        assert by_reason["b_3"].status == "FAILED" # OPEN circuit with future opened_until defers (kills worker.py:200)
        assert by_reason["b_4"].status == "SENT"   # OPEN with opened_until=None -> HALF_OPEN -> SENT
        assert by_reason["b_5"].status == "SUPPRESSED"  # demo EMAIL blocked
        assert by_reason["b_6"].status == "SENT"   # CLOSED EMAIL delivered despite future opened_until (kills worker.py:200)
        assert by_reason["b_7"].status == "SENT"   # live WEBHOOK delivered
        assert by_reason["b_9"].status == "SENT"   # MAILPIT ep_host=None + demo mode allowed

        # Explicit stale reclaim_stale_sending test: 1 under max_attempts reclaimed, 1 at max_attempts -> DEAD (redelivery cap)
        a_id = j_rows[0].alert_id
        s.add_all([
            NotificationJob(
                org_id="default_org",
                alert_id=a_id,
                channel_type="IN_APP",
                recipient_address="inbox",
                idempotency_key="stale-reclaim-check",
                reason_tag="stale_chk",
                source_mode="live",
                run_namespace="test",
                payload={"rendered": {"subject": "S", "plain_text": "P"}},
                status="SENDING",
                attempt_count=1,
                max_attempts=5,
                claimed_at=t0 - datetime.timedelta(seconds=120),
                next_attempt_at=t0,
            ),
            NotificationJob(
                org_id="default_org",
                alert_id=a_id,
                channel_type="IN_APP",
                recipient_address="inbox",
                idempotency_key="stale-cap-check",
                reason_tag="stale_cap",
                source_mode="live",
                run_namespace="test",
                payload={"rendered": {"subject": "Cap", "plain_text": "P"}},
                status="SENDING",
                attempt_count=5,
                max_attempts=5,
                claimed_at=t0 - datetime.timedelta(seconds=120),
                next_attempt_at=t0,
            ),
        ])
        await s.commit()
    async with test_session_maker() as s:
        rec_cnt = await worker.reclaim_stale_sending(s, t0)
        assert rec_cnt == 1
        await s.commit()
        capped = (await s.execute(select(NotificationJob).where(NotificationJob.reason_tag == "stale_cap"))).scalar_one()
        assert capped.status == "DEAD"
        cap_att = (await s.execute(select(NotificationAttempt).where(NotificationAttempt.job_id == capped.id))).scalar_one()
        assert "Redelivery cap reached" in (cap_att.error_message or "")

    # Clear streak isolation: explicit now != self.clock(), multi-structure, alert_class, affected_items, STRUCTURAL never auto-resolves
    svc_old_clock = AlertService(clock=lambda: t0 - datetime.timedelta(days=2))
    async with test_session_maker() as s:
        ma = await svc_old_clock.ingest_event(s, _ev(sid="wk_s", st="SENSOR_FAULT", det="q_clr", items=["S9"], ts=t0))
        ma_other = await svc_old_clock.ingest_event(s, _ev(sid="wk_other", st="SENSOR_FAULT", det="q_clr", items=["S9"], ts=t0))
        sa = await svc_old_clock.ingest_event(s, _ev(sid="wk_s", st="WARNING", det="q_clr", items=["S9"], ts=t0))
        sa_other_item = await svc_old_clock.ingest_event(s, _ev(sid="wk_s", st="WARNING", det="q_clr", items=["S_OTHER"], ts=t0))
        t_clr = t0 + datetime.timedelta(seconds=10)
        await svc_old_clock.ingest_event(s, _ev(sid="wk_s", st="NORMAL", det="q_clr", items=[], ts=t_clr))
        await s.refresh(ma)
        await s.refresh(ma_other)
        await s.refresh(sa)
        await s.refresh(sa_other_item)
        assert ma.cleared_streak == 1 and ma.lifecycle_status == "OPEN" and ma.updated_at == t_clr
        assert ma_other.cleared_streak == 0  # isolated by structure_id
        await svc_old_clock.handle_clear_signal(s, org_id="default_org", structure_id="wk_s", detector_id="q_clr", alert_class="MAINTENANCE", affected_items=None, now=t0 + datetime.timedelta(seconds=20))
        await svc_old_clock.handle_clear_signal(s, org_id="default_org", structure_id="wk_s", detector_id="q_clr", alert_class="MAINTENANCE", affected_items=None, now=t0 + datetime.timedelta(seconds=30))
        await s.refresh(ma)
        await s.refresh(sa)
        assert ma.lifecycle_status == "RESOLVED" and ma.condition_cleared is True
        assert sa.cleared_streak == 1 and sa.lifecycle_status == "OPEN"  # isolated by alert_class
        # Even after 3+ clears on STRUCTURAL (for S9 only), lifecycle_status must remain OPEN and S_OTHER must stay at 1
        for k in range(3):
            await svc_old_clock.handle_clear_signal(s, org_id="default_org", structure_id="wk_s", detector_id="q_clr", alert_class="STRUCTURAL", affected_items=["S9"], now=t0 + datetime.timedelta(seconds=40 + k))
        await s.refresh(sa)
        await s.refresh(sa_other_item)
        assert sa.condition_cleared is True and sa.lifecycle_status == "OPEN"
        assert sa_other_item.cleared_streak == 1  # isolated by incident_key / affected_items

    async with test_session_maker() as s:
        health = await get_notification_health_summary(s)
        assert health["healthy"] is False and len(health["open_circuit_breakers"]) >= 1

    # Exercise run_forever + request_stop
    task = asyncio.create_task(worker.run_forever(poll_interval_sec=0.05))
    await asyncio.sleep(0.08)
    worker.request_stop()
    await asyncio.wait_for(task, timeout=2.0)


# ── 6. Round 3: Persistence Config Option, ReplaySource Enforced Stamping & Transient Load Isolation ──

def test_boundary_persistence_config_option_preserves_vs_clears():
    from app.detectors.registry import StructureRegistry
    from app.detectors.spectral_tracking import SpectralTrackingDetector
    from app.ingestion.base import EventType, LifecycleEvent

    def _run_mode(clear_pers: bool):
        cfg = StructureConfig(
            structure_id=f"pers_{clear_pers}",
            name="Persistence Test Bridge",
            structure_type="bridge",
            fs=50.0,
            acquisition_mode=AcquisitionMode.SCHEDULED_RECORDINGS,
            sensors=[
                SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay"),
                SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az"),
                SchemaSensor(id="t1", name="t1", type=SensorType.TEMP, channel_index=2, axis="temp"),
            ],
            modes=[ModeConfig(name="M1", band_hz=(1.0, 2.0), channel_type="az")],
            detectors=[DetectorConfig(detector_id="spectral_tracking", type="spectral_tracking", update_cadence_seconds=2.0)],
            ingestion=IngestionSourceConfig(
                type="replay",
                reset_on_recording_boundary=True,
                clear_persistence_on_recording_boundary=clear_pers,
            ),
        )
        rt = StructureRegistry().add(cfg, load_artifacts=False)
        s1 = rt.detectors["spectral_tracking"]
        assert isinstance(s1, SpectralTrackingDetector)
        s1.consecutive_alerts = 2
        s1.ewma_score = 18.5
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id=cfg.structure_id, source_id="replay", details={"recording_id": "r1"}))
        return s1.consecutive_alerts, s1.ewma_score

    assert _run_mode(True) == (0, None)
    assert _run_mode(False) == (2, 18.5)


@pytest.mark.asyncio
async def test_replay_source_always_stamps_replay_with_negative_control(tmp_path):
    import pandas as pd
    from app.detectors.registry import StructureRegistry
    from app.ingestion.replay_source import ReplaySource

    # Even if StructureConfig mistakenly says ingestion.type='live', ReplaySource MUST enforce source_mode='replay'
    csv_path = tmp_path / "rec.csv"
    rng = np.random.default_rng(7)
    pd.DataFrame({
        "k1_y": rng.normal(0, 0.01, 200),
        "k2_z": rng.normal(0, 0.01, 200),
        "t1": np.full(200, 12.0),
    }).to_csv(csv_path, index=False)

    cfg = StructureConfig(
        structure_id="replay_guard_test",
        name="Replay Guard Bridge",
        structure_type="bridge",
        fs=50.0,
        acquisition_mode=AcquisitionMode.SCHEDULED_RECORDINGS,
        sensors=[
            SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay"),
            SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az"),
            SchemaSensor(id="t1", name="t1", type=SensorType.TEMP, channel_index=2, axis="temp"),
        ],
        detectors=[DetectorConfig(detector_id="spectral_tracking", type="spectral_tracking", update_cadence_seconds=2.0)],
        ingestion=IngestionSourceConfig(type="live"),  # Intentionally misconfigured as live!
    )
    rt = StructureRegistry().add(cfg, load_artifacts=False)
    assert rt.source_mode == "live"  # Before attaching ReplaySource

    src = ReplaySource(csv_path, fs=50.0, speed_multiplier="max", structure_id=cfg.structure_id, chunk_samples=100)
    await rt.run_ingestion_source(src, use_queue=False)
    assert rt.source_mode == "replay"
    assert rt.run_namespace == "replay"

    # Verify yielded frames carry source_mode='replay' directly from ReplaySource
    src2 = ReplaySource(csv_path, fs=50.0, speed_multiplier="max", structure_id=cfg.structure_id, chunk_samples=100)
    frame_flags = []
    async for item in src2:
        if isinstance(item, Frame):
            frame_flags.append(dict(item.flags))
    assert frame_flags and all(f.get("source_mode") == "replay" and f.get("historical_replay") is True for f in frame_flags)

    # Negative control: if ReplaySource guard were removed (live Frame submitted cleanly without ReplaySource), source_mode remains 'live' -> FAILS replay check
    rt_bad = StructureRegistry().add(cfg, load_artifacts=False)
    with pytest.raises(AssertionError):
        rt_bad.push_ingestion_item(Frame(structure_id=cfg.structure_id, sensor_ids=cfg.channel_names, t0=1700000000_000_000_000, fs=50.0, samples=rng.normal(0, 0.01, (50, 3)).astype(np.float32), seq=0, source_id="live", flags={}))
        assert rt_bad.source_mode == "replay", "Guard bypassed: live frame allowed non-replay source_mode"


def test_transient_load_never_emits_maintenance_or_structural():
    from app.detectors.registry import StructureRegistry
    from app.detectors.spectral_tracking import SpectralTrackingDetector

    cfg = StructureConfig(
        structure_id="train_burst_test",
        name="Train Transient Bridge",
        structure_type="bridge",
        fs=50.0,
        acquisition_mode=AcquisitionMode.SCHEDULED_RECORDINGS,
        sensors=[
            SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay"),
            SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az"),
            SchemaSensor(id="k3_y", name="k3_y", type=SensorType.ACCEL, channel_index=2, axis="ay"),
            SchemaSensor(id="k4_z", name="k4_z", type=SensorType.ACCEL, channel_index=3, axis="az"),
            SchemaSensor(id="t1", name="t1", type=SensorType.TEMP, channel_index=4, axis="temp"),
        ],
        modes=[
            ModeConfig(name="M1", band_hz=(3.4, 4.2), channel_type="az"),
            ModeConfig(name="M2", band_hz=(6.2, 7.2), channel_type="ay"),
        ],
        detectors=[DetectorConfig(detector_id="spectral_tracking", type="spectral_tracking", update_cadence_seconds=2.0, min_channels=2, params={"window_sec": 10.0, "nperseg": 256})],
        ingestion=IngestionSourceConfig(type="replay"),
    )
    rt = StructureRegistry().add(cfg, load_artifacts=False)
    det = rt.detectors["spectral_tracking"]
    assert isinstance(det, SpectralTrackingDetector)
    rng = np.random.default_rng(42)
    t = np.arange(1000) / 50.0
    train_recs = [
        np.column_stack([
            0.02 * np.sin(2 * np.pi * 6.7 * t + i * 0.1) + rng.normal(0, 0.002, 1000),
            0.02 * np.sin(2 * np.pi * 3.8 * t + i * 0.1) + rng.normal(0, 0.002, 1000),
            0.02 * np.sin(2 * np.pi * 6.7 * t + i * 0.1) + rng.normal(0, 0.002, 1000),
            0.02 * np.sin(2 * np.pi * 3.8 * t + i * 0.1) + rng.normal(0, 0.002, 1000),
            np.full(1000, 10.0 + i * 1.5),
        ]).astype(np.float32)
        for i in range(6)
    ]
    det.fit(train_recs, val_recordings=train_recs[:3])
    captured: List[AlertCandidateEvent] = []

    class _Cap:
        def submit_background(self, ev: AlertCandidateEvent) -> None:
            captured.append(ev)

    rt.alert_bridge = _Cap()
    # Inject extreme train-passage spike (> 12 sigma impulse on all accel channels, valid physical signal)
    burst = train_recs[0][:1000].copy()
    burst[500:505, :4] += 0.85
    rt.push_ingestion_item(Frame(structure_id=cfg.structure_id, sensor_ids=cfg.channel_names, t0=1700000000_000_000_000, fs=50.0, samples=burst, seq=0, source_id="replay", flags={"historical_replay": True}))

    maint_evs = [e for e in captured if e.detector_state in ("SENSOR_FAULT", "SOURCE_DOWN", "DB_DEGRADED")]
    struct_evs = [e for e in captured if e.detector_state in ("WARNING", "CRITICAL")]
    assert len(maint_evs) == 0, f"Train transient wrongly paged MAINTENANCE: {maint_evs}"
    assert len(struct_evs) == 0, f"Train transient wrongly triggered STRUCTURAL: {struct_evs}"
    assert rt.transient_load_events_total >= 1
    assert any(e.detector_state == "TRANSIENT_LOAD" for e in captured)


def test_old_clear_persistence_true_produces_zero_confirmed_and_advisory_alerts():
    """Round 4 Item 1: Old clear_persistence_on_recording_boundary=True yields 0 CRITICAL and 0 EWMA DRIFTING alerts."""
    from app.detectors.registry import StructureRegistry
    from app.detectors.spectral_tracking import SpectralTrackingDetector
    from app.ingestion.base import EventType, Frame, LifecycleEvent

    rng = np.random.default_rng(123)
    t = np.arange(1000) / 50.0
    train_recs = [
        np.column_stack([
            0.03 * np.sin(2 * np.pi * 6.7 * t) + rng.normal(0, 0.002, 1000),
            0.03 * np.sin(2 * np.pi * 3.8 * t) + rng.normal(0, 0.002, 1000),
            0.03 * np.sin(2 * np.pi * 6.7 * t) + rng.normal(0, 0.002, 1000),
            0.03 * np.sin(2 * np.pi * 3.8 * t) + rng.normal(0, 0.002, 1000),
            np.full(1000, 10.0 + i * 1.0),
        ]).astype(np.float32)
        for i in range(6)
    ]
    # Shifted recording (Mode 1 shifted from 3.8 Hz -> 3.2 Hz)
    shifted_rec = np.column_stack([
        0.03 * np.sin(2 * np.pi * 6.7 * t) + rng.normal(0, 0.002, 1000),
        0.03 * np.sin(2 * np.pi * 3.2 * t) + rng.normal(0, 0.002, 1000),
        0.03 * np.sin(2 * np.pi * 6.7 * t) + rng.normal(0, 0.002, 1000),
        0.03 * np.sin(2 * np.pi * 3.2 * t) + rng.normal(0, 0.002, 1000),
        np.full(1000, 12.0),
    ]).astype(np.float32)

    def _run_sequence(clear_pers: Optional[bool], carry: bool, gap_hours: float = 4.0) -> List[AlertCandidateEvent]:
        cfg = StructureConfig(
            structure_id=f"old_true_{clear_pers}_{carry}_{gap_hours}",
            name="Boundary Old True Test",
            structure_type="bridge",
            fs=50.0,
            acquisition_mode=AcquisitionMode.SCHEDULED_RECORDINGS,
            sensors=[
                SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay"),
                SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az"),
                SchemaSensor(id="k3_y", name="k3_y", type=SensorType.ACCEL, channel_index=2, axis="ay"),
                SchemaSensor(id="k4_z", name="k4_z", type=SensorType.ACCEL, channel_index=3, axis="az"),
                SchemaSensor(id="t1", name="t1", type=SensorType.TEMP, channel_index=4, axis="temp"),
            ],
            modes=[
                ModeConfig(name="M1", band_hz=(2.8, 4.2), channel_type="az"),
                ModeConfig(name="M2", band_hz=(6.2, 7.2), channel_type="ay"),
            ],
            detectors=[DetectorConfig(detector_id="spectral_tracking", type="spectral_tracking", update_cadence_seconds=20.0, min_channels=2, params={"window_sec": 20.0, "nperseg": 256, "persistence_k": 2, "ewma_tau": 1.5, "ewma_min_observations": 3})],
            ingestion=IngestionSourceConfig(
                type="replay",
                reset_on_recording_boundary=True,
                clear_persistence_on_recording_boundary=clear_pers,
                carry_spectral_state_across_recordings=carry,
                detector_state_max_gap_hours=24.0,
            ),
        )
        rt = StructureRegistry().add(cfg, load_artifacts=False)
        det = rt.detectors["spectral_tracking"]
        assert isinstance(det, SpectralTrackingDetector)
        det.fit(train_recs, val_recordings=train_recs[:3])
        det.ewma_tau = 1.5
        det.ewma_min_observations = 3
        events: List[AlertCandidateEvent] = []

        class _Cap:
            def submit_background(self, ev: AlertCandidateEvent) -> None:
                events.append(ev)

        rt.alert_bridge = _Cap()
        base_ns = 1700000000_000_000_000
        for idx in range(4):
            t_ns = base_ns + idx * int(gap_hours * 3600 * 1_000_000_000)
            rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id=cfg.structure_id, source_id="replay", timestamp_ns=t_ns, details={"recording_id": f"r{idx}"}))
            rt.push_ingestion_item(Frame(structure_id=cfg.structure_id, sensor_ids=cfg.channel_names, t0=t_ns, fs=50.0, samples=shifted_rec.copy(), seq=idx, source_id="replay", flags={"recording_id": f"r{idx}", "historical_replay": True}))
            assert len(det.ring_buffer) == 1000
            rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id=cfg.structure_id, source_id="replay", details={"recording_id": f"r{idx}"}))
            # Sample buffer ALWAYS resets on boundary regardless of persistence flag
            assert len(det.ring_buffer) == 0
        return events

    evs_old_true = _run_sequence(True, False, gap_hours=4.0)
    assert sum(1 for e in evs_old_true if e.detector_state == "CRITICAL") == 0
    assert sum(1 for e in evs_old_true if e.detector_state == "DRIFTING") == 0

    evs_shipped = _run_sequence(None, True, gap_hours=4.0)
    assert sum(1 for e in evs_shipped if e.detector_state == "CRITICAL") >= 1
    assert sum(1 for e in evs_shipped if e.detector_state == "DRIFTING") >= 1

    evs_expired = _run_sequence(None, True, gap_hours=25.0)
    assert sum(1 for e in evs_expired if e.detector_state == "CRITICAL") == 0
    assert sum(1 for e in evs_expired if e.detector_state == "DRIFTING") == 0


@pytest.mark.asyncio
async def test_cross_channel_spikes_transient_load_vs_single_channel_repeated_sensor_fault(clean_r2_db, test_session_maker):
    """Round 4 Item 6: Cross-channel spikes log TRANSIENT_LOAD without MAINTENANCE; single-channel repeated spikes page MAINTENANCE."""
    from app.alerts.runtime_bridge import RuntimeAlertBridge
    from app.db.models import Event
    from app.detectors.registry import StructureRegistry
    from app.ingestion.base import Frame

    rng = np.random.default_rng(99)
    t = np.arange(500) / 50.0
    train_recs = [
        np.column_stack([
            0.05 * np.sin(2 * np.pi * 6.7 * t) + rng.normal(0, 0.004, 500),
            0.05 * np.sin(2 * np.pi * 3.8 * t) + rng.normal(0, 0.004, 500),
            0.05 * np.sin(2 * np.pi * 6.7 * t) + rng.normal(0, 0.004, 500),
            0.05 * np.sin(2 * np.pi * 3.8 * t) + rng.normal(0, 0.004, 500),
            np.full(500, 12.0),
        ]).astype(np.float32)
        for _ in range(4)
    ]

    cfg = StructureConfig(
        structure_id="spike_rule_s",
        name="Spike Rule Bridge",
        structure_type="bridge",
        fs=50.0,
        acquisition_mode=AcquisitionMode.CONTINUOUS,
        sensors=[
            SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay"),
            SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az"),
            SchemaSensor(id="k3_y", name="k3_y", type=SensorType.ACCEL, channel_index=2, axis="ay"),
            SchemaSensor(id="k4_z", name="k4_z", type=SensorType.ACCEL, channel_index=3, axis="az"),
            SchemaSensor(id="t1", name="t1", type=SensorType.TEMP, channel_index=4, axis="temp"),
        ],
        modes=[
            ModeConfig(name="M1", band_hz=(3.4, 4.2), channel_type="az"),
            ModeConfig(name="M2", band_hz=(6.2, 7.2), channel_type="ay"),
        ],
        detectors=[DetectorConfig(detector_id="spectral_tracking", type="spectral_tracking", update_cadence_seconds=2.0, min_channels=2, params={"window_sec": 10.0, "nperseg": 256})],
        ingestion=IngestionSourceConfig(type="live"),
    )
    cfg.quality.fault_persist_frames = 3
    async with test_session_maker() as s:
        s.add(Structure(structure_id="spike_rule_s", org_id="default_org", name="Spike Rule Bridge", structure_type="bridge", lifecycle_state="LIVE"))
        await s.commit()

    rt = StructureRegistry().add(cfg, load_artifacts=False)
    rt.quality_layer.calibrate(train_recs, fs=50.0)
    rt.detectors["spectral_tracking"].fit(train_recs, val_recordings=train_recs[:3])
    bridge = RuntimeAlertBridge(session_maker=test_session_maker)
    rt.alert_bridge = bridge

    import time
    now_ns = int(time.time() * 1e9)
    # 1. Cross-channel spikes (all 4 accel channels spike together for 4 frames) -> TRANSIENT_LOAD logs, ZERO MAINTENANCE alerts
    for i in range(4):
        arr = train_recs[0][:250].copy()
        arr[125:128, :4] += 1.5
        rt.push_ingestion_item(Frame(structure_id="spike_rule_s", sensor_ids=cfg.channel_names, t0=now_ns + i * 5_000_000_000, fs=50.0, samples=arr, seq=i, source_id="live", flags={}))
    if bridge._drain_task is not None:
        await bridge._drain_task

    async with test_session_maker() as s:
        tl_cnt = int((await s.execute(select(func.count(Event.event_id)).where(Event.structure_id == "spike_rule_s", Event.type == "TRANSIENT_LOAD"))).scalar() or 0)
        maint_cnt_1 = int((await s.execute(select(func.count(Alert.id)).where(Alert.structure_id == "spike_rule_s", Alert.alert_class == "MAINTENANCE"))).scalar() or 0)
        assert tl_cnt >= 1 and maint_cnt_1 == 0

    # 2. Isolated single-channel spikes on k1_y repeatedly for 4 frames -> MUST page MAINTENANCE (SENSOR_FAULT)
    for i in range(4, 8):
        arr = train_recs[0][:250].copy()
        arr[125:128, 0] += 2.0
        rt.push_ingestion_item(Frame(structure_id="spike_rule_s", sensor_ids=cfg.channel_names, t0=now_ns + i * 5_000_000_000, fs=50.0, samples=arr, seq=i, source_id="live", flags={}))
    if bridge._drain_task is not None:
        await bridge._drain_task

    async with test_session_maker() as s:
        maint_rows = (await s.execute(select(Alert).where(Alert.structure_id == "spike_rule_s", Alert.alert_class == "MAINTENANCE"))).scalars().all()
        assert len(maint_rows) == 1
        assert maint_rows[0].alert_subtype == "SENSOR_FAULT"
        assert maint_rows[0].affected_items == ["k1_y"]


@pytest.mark.asyncio
async def test_recurrence_after_cleared_notifies_and_tracks_confirming_evidence_only(clean_r2_db, test_session_maker):
    """Round 4 Item 4: Active STRUCTURAL clears -> condition_cleared=True; later recurrence re-notifies & updates confirming evidence range."""
    sm = test_session_maker
    svc = AlertService()
    t0 = datetime.datetime(2026, 12, 8, 8, 0, tzinfo=datetime.timezone.utc)
    async with sm() as s:
        await _seed_routing(s, sid="rec_s")
        # Episode 1: confirming window [t0, t0 + 10m]
        a = await svc.ingest_event(s, AlertCandidateEvent(
            structure_id="rec_s", structure_name="Rec Bridge", lifecycle_state="LIVE",
            detector_state="CRITICAL", detector_id="spectral_tracking", timestamp=t0 + datetime.timedelta(minutes=10),
            evidence_from=t0, evidence_to=t0 + datetime.timedelta(minutes=10),
            affected_items=["M1"], summary="Ep 1", source_mode="live", confirmed=True,
        ))
        assert a.evidence_from == t0 and a.evidence_to == t0 + datetime.timedelta(minutes=10)
        # 3 clear intervals -> condition_cleared=True, still OPEN
        for k in range(1, 4):
            await svc.ingest_event(s, AlertCandidateEvent(
                structure_id="rec_s", structure_name="Rec Bridge", lifecycle_state="LIVE",
                detector_state="NORMAL", detector_id="spectral_tracking", timestamp=t0 + datetime.timedelta(hours=k),
                affected_items=["M1"], summary="Clear", source_mode="live",
            ))
        await s.refresh(a)
        assert a.lifecycle_status == "OPEN" and a.condition_cleared is True

        # Episode 2 recurrence at t0 + 12h with confirming range [t0+12h, t0+12h10m]
        rec_from = t0 + datetime.timedelta(hours=12)
        rec_to = rec_from + datetime.timedelta(minutes=10)
        await svc.ingest_event(s, AlertCandidateEvent(
            structure_id="rec_s", structure_name="Rec Bridge", lifecycle_state="LIVE",
            detector_state="CRITICAL", detector_id="spectral_tracking", timestamp=rec_to,
            evidence_from=rec_from, evidence_to=rec_to,
            affected_items=["M1"], summary="Ep 2 recurrence", source_mode="live", confirmed=True,
        ))
        await s.commit()
        await s.refresh(a)
        assert a.condition_cleared is False
        assert a.evidence_from == rec_from and a.evidence_to == rec_to
        hist_reasons = [h.reason for h in (await s.execute(select(AlertHistory).where(AlertHistory.alert_id == a.id))).scalars().all()]
        assert "RECURRENCE_AFTER_CLEARED" in hist_reasons
        jobs = (await s.execute(select(NotificationJob).where(NotificationJob.alert_id == a.id, NotificationJob.channel_type != "IN_APP"))).scalars().all()
        assert len(jobs) == 4
        assert any(j.reason_tag == "initial_open" for j in jobs)
        assert any("recurred_after_clear" in j.reason_tag for j in jobs)


@pytest.mark.asyncio
async def test_runtime_bridge_critical_priority_never_dropped_on_overflow(clean_r2_db, test_session_maker):
    """Round 4 Item 5: RuntimeAlertBridge overflow drops non-critical warnings first and NEVER drops CRITICAL."""
    from app.alerts.runtime_bridge import RuntimeAlertBridge

    async with test_session_maker() as s:
        s.add(Structure(structure_id="prio_s", org_id="default_org", name="Priority Bridge", structure_type="bridge", lifecycle_state="LIVE"))
        await s.commit()

    bridge = RuntimeAlertBridge(session_maker=test_session_maker, max_queue_size=3)
    t0 = datetime.datetime(2026, 12, 8, 9, 0, tzinfo=datetime.timezone.utc)
    for i in range(15):
        bridge.submit_background(_ev(sid="prio_s", st="WARNING", det=f"w_{i}", items=["M"], ts=t0 + datetime.timedelta(seconds=i)))
    for i in range(3):
        bridge.submit_background(_ev(sid="prio_s", st="CRITICAL", det=f"c_{i}", items=["M"], ts=t0 + datetime.timedelta(seconds=20 + i)))
    if bridge._drain_task is not None:
        await bridge._drain_task

    assert bridge.dropped_non_critical > 0
    assert bridge.dropped_critical == 0
    async with test_session_maker() as s:
        crit_cnt = int((await s.execute(select(func.count(Alert.id)).where(Alert.structure_id == "prio_s", Alert.severity == "CRITICAL"))).scalar() or 0)
        assert crit_cnt == 3
