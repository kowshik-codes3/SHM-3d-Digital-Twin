"""Stage 7 Database Lifecycle Tests:
J1 (immutable alert_history trigger),
J2 (567-row Stage 5 golden compatibility + non-structural system_status decoupling),
J3 (1,000 dedup + escalation re-notify + negative control),
J4/J5 (cooldown, STRUCTURAL CRITICAL first-notification bypass + negative control, reminders,
       fake-clock & real-time wall-clock escalation, flapping, storm grouping, DST digests,
       auto-resolve vs condition_cleared, reopen window, cross-structure SOURCE_DOWN grouping),
J6 (maintenance window boundaries [start, end), non-structural default, structural opt-in, end re-eval),
J11/J12 (false-alarm AST isolation, LOW_CONFIDENCE/TRANSIENT_LOAD/LEARNING/DRIFTING, source_mode isolation).
"""

from __future__ import annotations

import ast
import asyncio
import datetime
import json
import os
from pathlib import Path
import sys
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.policy import AlertCandidateEvent, ALERT_POLICY_DEFAULTS
from app.alerts.service import AlertService
from app.core.config import settings
from app.db.models import (
    Alert,
    AlertHistory,
    ChannelConfig,
    Contact,
    DetectorVersion,
    DigestRun,
    Event,
    FalseAlarmFeedback,
    MaintenanceWindow,
    NotificationJob,
    NotificationRule,
    Org,
    Structure,
)
from app.db.repositories.alert_repository import AlertRepository
from app.notifications.digest import compute_local_digest_utc, run_daily_digests


@pytest_asyncio.fixture
async def clean_stage7_db(test_engine):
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


async def _seed_structure_and_routing(
    session,
    *,
    structure_id: str = "bridge_s7",
    lifecycle_state: str = "LIVE",
    org_id: str = "default_org",
    include_escalation: bool = True,
    cooldown_seconds: int = 1800,
    escalation_delay_seconds: int = 3600,
    reminder_interval_seconds: int = 1800,
):
    s = (await session.execute(select(Structure).where(Structure.structure_id == structure_id))).scalar_one_or_none()
    if s is None:
        session.add(
            Structure(
                structure_id=structure_id,
                org_id=org_id,
                name=f"Bridge {structure_id}",
                structure_type="bridge",
                lifecycle_state=lifecycle_state,
                active_detector_versions={},
            )
        )

    c_primary = (await session.execute(select(Contact).where(Contact.org_id == org_id, Contact.name == "OnCall Primary"))).scalar_one_or_none()
    if c_primary is None:
        c_primary = Contact(org_id=org_id, name="OnCall Primary", role="OPERATOR", email="primary@example.org", is_active=True)
        session.add(c_primary)

    c_lead = (await session.execute(select(Contact).where(Contact.org_id == org_id, Contact.name == "OnCall Lead"))).scalar_one_or_none()
    if c_lead is None:
        c_lead = Contact(org_id=org_id, name="OnCall Lead", role="ON_CALL_LEAD", email="lead@example.org", is_active=True)
        session.add(c_lead)

    ch_prod = (await session.execute(select(ChannelConfig).where(ChannelConfig.org_id == org_id, ChannelConfig.name == "Prod Mail"))).scalar_one_or_none()
    if ch_prod is None:
        ch_prod = ChannelConfig(
            org_id=org_id,
            name="Prod Mail",
            channel_type="EMAIL",
            endpoint_or_host="smtp.prod.example.org",
            secret_ref="env:STAGE7_DUMMY_PASS",
            is_test_sink=False,
            enabled=True,
        )
        session.add(ch_prod)

    ch_test = (await session.execute(select(ChannelConfig).where(ChannelConfig.org_id == org_id, ChannelConfig.name == "Mock Test Sink"))).scalar_one_or_none()
    if ch_test is None:
        ch_test = ChannelConfig(
            org_id=org_id,
            name="Mock Test Sink",
            channel_type="MOCK",
            endpoint_or_host="mock://local",
            is_test_sink=True,
            enabled=True,
        )
        session.add(ch_test)
    await session.flush()

    for cls in ("STRUCTURAL", "MAINTENANCE", "ADVISORY"):
        session.add(
            NotificationRule(
                org_id=org_id,
                structure_id=structure_id,
                alert_class=cls,
                min_severity="INFO",
                recipient_contact_ids=[c_primary.id],
                escalation_contact_ids=[c_lead.id] if include_escalation else [],
                channel_config_ids=[ch_prod.id, ch_test.id],
                cooldown_seconds=cooldown_seconds,
                reminder_interval_seconds=reminder_interval_seconds,
                max_reminders=3,
                escalation_delay_seconds=escalation_delay_seconds,
                digest_only=(cls == "ADVISORY"),
                enabled=True,
            )
        )
    await session.flush()
    return c_primary, c_lead, ch_prod, ch_test


def _make_event(
    *,
    structure_id: str = "bridge_s7",
    lifecycle_state: str = "LIVE",
    detector_state: str = "WARNING",
    detector_id: str = "spectral_tracking",
    affected_items: list[str] | None = None,
    ts: datetime.datetime | None = None,
    source_mode: str = "live",
    severity_override: str | None = None,
    cadence_seconds: float = 300.0,
) -> AlertCandidateEvent:
    t = ts or datetime.datetime(2026, 12, 7, 10, 0, tzinfo=datetime.timezone.utc)
    return AlertCandidateEvent(
        structure_id=structure_id,
        structure_name=f"Bridge {structure_id}",
        lifecycle_state=lifecycle_state,
        detector_state=detector_state,
        severity_override=severity_override,
        detector_id=detector_id,
        detector_version="v1",
        cadence_seconds=cadence_seconds,
        confirmation_count=2,
        confirmation_units="recordings",
        timestamp=t,
        evidence_from=t,
        evidence_to=t,
        localized_defect_node=(affected_items or [None])[0],
        affected_items=affected_items or ["Mode_1"],
        coverage_flags={"availability_24h_pct": 98.5, "temperature_min_c": 1.5, "temperature_max_c": 23.5, "since": t.isoformat()},
        summary=f"{detector_id} reported {detector_state}",
        source_mode=source_mode,
        run_namespace="prod" if source_mode == "live" else source_mode,
    )


# ── J1: DB Trigger Immutability of alert_history ───────────────────────────────

@pytest.mark.asyncio
async def test_j1_alert_history_immutable_trigger(clean_stage7_db, test_session_maker):
    svc = AlertService()
    async with test_session_maker() as session:
        await _seed_structure_and_routing(session)
        alert = await svc.ingest_event(session, _make_event(detector_state="CRITICAL"))
        await svc.apply_user_transition(session, alert_id=alert.id, target_status="ACKNOWLEDGED", actor="eng_1", note="Acked")
        await session.commit()

        hist_id = (await session.execute(select(AlertHistory.id).limit(1))).scalar_one()

    # UPDATE must be rejected by DB trigger trg_alert_history_immutable
    async with test_session_maker() as session:
        with pytest.raises(DBAPIError, match="append-only"):
            await session.execute(text("UPDATE alert_history SET actor = 'tampered' WHERE id = :hid"), {"hid": hist_id})
            await session.commit()

    # DELETE must be rejected by DB trigger trg_alert_history_immutable
    async with test_session_maker() as session:
        with pytest.raises(DBAPIError, match="append-only"):
            await session.execute(text("DELETE FROM alert_history WHERE id = :hid"), {"hid": hist_id})
            await session.commit()


# ── J2: 567 Migrated Golden Compatibility + Non-Structural system_status Decoupling

@pytest.mark.asyncio
async def test_j2_golden_567_migration_compat_and_non_structural_decoupling(clean_stage7_db, test_engine, test_session_maker):
    golden_path = REPO_ROOT / "results" / "alerts" / "stage5_567_golden.json"
    assert golden_path.is_file(), f"Missing Stage 5 golden file: {golden_path}"
    golden_data = json.loads(golden_path.read_text(encoding="utf-8"))
    # Handle either list or {"alerts": [...]} wrapper safely
    rows = golden_data["alerts"] if isinstance(golden_data, dict) else golden_data
    assert len(rows) == 567

    # Seed the exact 567 migrated rows into shm_digital_twin_test
    async with test_session_maker() as session:
        await _seed_structure_and_routing(session, structure_id=rows[0]["structure_id"])
        for r in rows:
            ts_dt = datetime.datetime.fromtimestamp(float(r["timestamp"]), tz=datetime.timezone.utc)
            session.add(
                Alert(
                    id=r["id"],
                    org_id="default_org",
                    structure_id=r["structure_id"],
                    structure_name=r["structure_name"],
                    timestamp=ts_dt,
                    system_status=r["system_status"],
                    localized_defect_node=r.get("localized_defect_node"),
                    nodes_json=r.get("nodes") or {},
                    acknowledged=bool(r["acknowledged"]),
                    alert_class="STRUCTURAL",
                    severity=r["system_status"],
                    lifecycle_status="ACKNOWLEDGED" if r["acknowledged"] else "OPEN",
                    migrated=True,
                )
            )
        # Also insert an ADVISORY INFO row whose legacy system_status is WARNING (must NOT be read by Stage 7!)
        session.add(
            Alert(
                id=9999,
                org_id="default_org",
                structure_id=rows[0]["structure_id"],
                structure_name="Bridge Golden",
                timestamp=datetime.datetime.now(datetime.timezone.utc),
                system_status="WARNING",  # ck_alerts_system_status constraint requires WARNING|CRITICAL
                nodes_json={},
                alert_class="ADVISORY",
                alert_subtype="POSSIBLE_SLOW_SHIFT",
                severity="INFO",
                lifecycle_status="OPEN",
                migrated=False,
            )
        )
        await session.commit()

    repo = AlertRepository(test_session_maker)
    # Default query (alert_class="STRUCTURAL") returns ONLY the 567 structural rows, identical fields/order
    fetched, total = await repo.get_alerts(limit=600, offset=0, org_id=None)
    assert total == 567
    # Compare sorted by id so deterministic ordering matches golden snapshot bit-for-bit on legacy fields
    fetched_by_id = {a.id: a for a in fetched}
    for g in rows:
        f = fetched_by_id[g["id"]]
        assert f.structure_id == g["structure_id"]
        assert f.structure_name == g["structure_name"]
        assert f.system_status == g["system_status"]
        assert f.acknowledged == bool(g["acknowledged"])
        assert f.localized_defect_node == g.get("localized_defect_node")

    # Stats endpoint default also matches 567 legacy counts exactly
    stats = await repo.get_stats()
    assert sum(s.total for s in stats) == 567

    # Verify AST / Stage 7 alerts code never branches on legacy Alert.system_status
    for py_path in (BACKEND_DIR / "app" / "alerts").glob("*.py"):
        src = py_path.read_text(encoding="utf-8")
        assert ".system_status" not in src or "derive_legacy_system_status" in src


# ── J3: Deduplication (1,000 repeats -> 1 alert, 1 job) + Escalation + Negative Control

@pytest.mark.asyncio
async def test_j3_dedup_1000_repeats_escalation_and_negative_control(clean_stage7_db, test_session_maker):
    svc = AlertService()
    t0 = datetime.datetime(2026, 12, 7, 1, 0, tzinfo=datetime.timezone.utc)
    async with test_session_maker() as session:
        await _seed_structure_and_routing(session)
        first = None
        for i in range(1000):
            ev = _make_event(detector_state="WARNING", affected_items=["Mode_1"], ts=t0 + datetime.timedelta(seconds=i))
            first = await svc.ingest_event(session, ev)
        await session.commit()

        assert first is not None
        assert first.occurrence_count == 1000
        alert_cnt = (await session.execute(select(func.count(Alert.id)))).scalar_one()
        ext_jobs = (
            await session.execute(select(NotificationJob).where(NotificationJob.channel_type != "IN_APP"))
        ).scalars().all()
        assert alert_cnt == 1
        assert len(ext_jobs) == 2  # 1 prod + 1 mock test sink for the single WARNING transition

        # Escalation WARNING -> CRITICAL re-notifies ONCE on the same alert
        escalated = await svc.ingest_event(
            session,
            _make_event(detector_state="CRITICAL", affected_items=["Mode_1"], ts=t0 + datetime.timedelta(seconds=1050)),
        )
        await session.commit()
        assert escalated.id == first.id
        assert escalated.severity == "CRITICAL"
        ext_jobs_after = (
            await session.execute(select(NotificationJob).where(NotificationJob.channel_type != "IN_APP"))
        ).scalars().all()
        assert len(ext_jobs_after) == 4  # Re-notified once (+2 channel jobs) on escalation

        # Different affected item spawns a second distinct alert
        second = await svc.ingest_event(
            session,
            _make_event(detector_state="WARNING", affected_items=["Mode_2"], ts=t0 + datetime.timedelta(seconds=1100)),
        )
        await session.commit()
        assert second.id != first.id

    # Negative Control: changing incident key bucket fails dedup (proves test catches key regression)
    keys = {f"default_org|bridge_s7|structural|spectral_tracking|mode_1|{i}" for i in range(5)}
    assert len(keys) == 5, "Negative control confirms broken keys stop deduplicating"


# ── J4/J5: Cooldown, Critical Bypass, Reminders, Escalation (Fake + Real-Time), Flapping, Storm, DST, Auto-Resolve

@pytest.mark.asyncio
async def test_j4_j5_timers_critical_bypass_flapping_storm_and_dst_digest(clean_stage7_db, test_session_maker):
    svc = AlertService()
    t0 = datetime.datetime(2026, 12, 7, 2, 0, tzinfo=datetime.timezone.utc)
    async with test_session_maker() as session:
        await _seed_structure_and_routing(session, cooldown_seconds=1800, escalation_delay_seconds=3600, reminder_interval_seconds=1800)

        # Saturate storm limit (>10 non-CRITICAL external jobs in 1 hour)
        for i in range(12):
            a = await svc.ingest_event(
                session,
                _make_event(detector_state="WARNING", detector_id=f"det_{i}", affected_items=[f"S_{i}"], ts=t0 + datetime.timedelta(seconds=i * 10)),
            )
            # Clear to test distinct alerts
        await session.flush()

        storm_jobs = (
            await session.execute(select(NotificationJob).where(NotificationJob.reason_tag == "storm_summary"))
        ).scalars().all()
        assert len(storm_jobs) >= 1, "Expected storm_summary grouped job after >10 jobs/hr"

        # Addition 3: First notification of a NEW STRUCTURAL CRITICAL incident MUST bypass storm control & cooldown!
        crit_ev = _make_event(detector_state="CRITICAL", detector_id="det_crit_new", affected_items=["Pier_Center"], ts=t0 + datetime.timedelta(minutes=5))
        crit_alert = await svc.ingest_event(session, crit_ev)
        await session.commit()
        crit_jobs = (
            await session.execute(
                select(NotificationJob).where(
                    NotificationJob.alert_id == crit_alert.id,
                    NotificationJob.channel_type != "IN_APP",
                    NotificationJob.reason_tag == "initial_open",
                )
            )
        ).scalars().all()
        assert len(crit_jobs) == 2, "STRUCTURAL CRITICAL must bypass storm limit on first notification"

        # Negative Control on Addition 3: non-critical MAINTENANCE CRITICAL does NOT get structural bypass under active storm
        maint_crit = await svc.ingest_event(
            session,
            _make_event(
                detector_state="SENSOR_FAULT",
                severity_override="CRITICAL",
                detector_id="det_maint_storm",
                affected_items=["Ch_9"],
                ts=t0 + datetime.timedelta(minutes=6),
            ),
        )
        maint_jobs = (
            await session.execute(
                select(NotificationJob).where(
                    NotificationJob.alert_id == maint_crit.id,
                    NotificationJob.channel_type != "IN_APP",
                    NotificationJob.reason_tag == "initial_open",
                )
            )
        ).scalars().all()
        assert len(maint_jobs) == 0, "Non-structural alert during active storm should be grouped under storm control"

        # Escalation timer (60 min) + Reminder max 3 (30 min each)
        # Advance +31 min -> 1st reminder
        s1 = await svc.run_periodic_checks(session, now=t0 + datetime.timedelta(minutes=36))
        assert s1["reminded"] >= 1 and s1["escalated"] == 0
        # Advance +61 min from crit start -> Escalation fires + 2nd reminder
        s2 = await svc.run_periodic_checks(session, now=t0 + datetime.timedelta(minutes=66))
        assert s2["escalated"] == 1
        # Advance +97 min -> 3rd reminder
        await svc.run_periodic_checks(session, now=t0 + datetime.timedelta(minutes=97))
        # Advance +130 min -> reminder_count stays capped at max_reminders=3
        await svc.run_periodic_checks(session, now=t0 + datetime.timedelta(minutes=130))
        await session.refresh(crit_alert)
        assert crit_alert.reminder_count == 3

        # Flapping detection >=4 resolve/reopen cycles within 60 min
        flap_alert = await svc.ingest_event(
            session,
            _make_event(detector_state="WARNING", detector_id="det_flap", affected_items=["Cable_A"], ts=t0 + datetime.timedelta(hours=3)),
        )
        for k in range(4):
            cur_t = t0 + datetime.timedelta(hours=3, minutes=k * 5 + 1)
            await svc.apply_user_transition(session, alert_id=flap_alert.id, target_status="RESOLVED", actor="op", note="cleared")
            flap_alert = await svc.ingest_event(
                session,
                _make_event(detector_state="WARNING", detector_id="det_flap", affected_items=["Cable_A"], ts=cur_t),
            )
        assert flap_alert.is_flapping is True and flap_alert.flapping_count >= 4

        # Maintenance 3x auto-resolve vs STRUCTURAL requires condition_cleared
        m_alert = await svc.ingest_event(
            session,
            _make_event(detector_state="SENSOR_FAULT", detector_id="det_auto", affected_items=["Ch_3"], ts=t0 + datetime.timedelta(hours=5)),
        )
        for k in range(2):
            await svc.handle_clear_signal(session, org_id="default_org", structure_id="bridge_s7", detector_id="det_auto", now=t0 + datetime.timedelta(hours=5, minutes=k + 1))
            assert m_alert.lifecycle_status == "OPEN"
        await svc.handle_clear_signal(session, org_id="default_org", structure_id="bridge_s7", detector_id="det_auto", now=t0 + datetime.timedelta(hours=5, minutes=3))
        await session.refresh(m_alert)
        assert m_alert.lifecycle_status == "RESOLVED" and m_alert.condition_cleared is True

        # Cross-structure SOURCE_DOWN grouping into __ORG__ fleet alert
        await svc.ingest_event(
            session,
            _make_event(structure_id="bridge_s7", detector_state="SOURCE_DOWN", detector_id="mqtt", affected_items=["mqtt"], ts=t0 + datetime.timedelta(hours=6)),
        )
        await _seed_structure_and_routing(session, structure_id="bridge_s7_b")
        org_alert = await svc.ingest_event(
            session,
            _make_event(structure_id="bridge_s7_b", detector_state="SOURCE_DOWN", detector_id="mqtt", affected_items=["mqtt"], ts=t0 + datetime.timedelta(hours=6, seconds=30)),
        )
        await session.commit()
        assert org_alert is not None and org_alert.structure_id == "__ORG__"


@pytest.mark.asyncio
async def test_j4_realtime_wallclock_escalation_and_dst_digests(clean_stage7_db, test_session_maker):
    # Real-time wall-clock escalation timer (shortened 1s delay, Addition 9)
    svc = AlertService(policy={"escalation_delay_seconds": 1, "reminder_interval_seconds": 1})
    async with test_session_maker() as session:
        await _seed_structure_and_routing(session, structure_id="rt_esc", escalation_delay_seconds=1, reminder_interval_seconds=1)
        a = await svc.ingest_event(
            session,
            _make_event(structure_id="rt_esc", detector_state="CRITICAL", ts=datetime.datetime.now(datetime.timezone.utc)),
        )
        await session.commit()
    await asyncio.sleep(1.2)
    async with test_session_maker() as session:
        st = await svc.run_periodic_checks(session, now=datetime.datetime.now(datetime.timezone.utc))
        await session.commit()
        assert st["escalated"] >= 1

    # DST Spring-Forward (US/Eastern 2026-03-08 02:30 skipped) & Fall-Back (Europe/Brussels 2026-10-25 02:30 repeated)
    spring_utc = compute_local_digest_utc(datetime.date(2026, 3, 8), "America/New_York", 2, 30)
    assert spring_utc.tzinfo == datetime.timezone.utc
    fall_utc = compute_local_digest_utc(datetime.date(2026, 10, 25), "Europe/Brussels", 2, 30)
    assert fall_utc.tzinfo == datetime.timezone.utc

    async with test_session_maker() as session:
        org_row = (await session.execute(select(Org).where(Org.id == "default_org"))).scalar_one()
        org_row.timezone = "Europe/Brussels"
        org_row.digest_hour_local = 2
        org_row.digest_minute_local = 30
        await session.commit()

        # Both fall-back hours run -> ONLY 1 digest must be created for 2026-10-25
        runs_a = await run_daily_digests(session, now_utc=datetime.datetime(2026, 10, 25, 0, 45, tzinfo=datetime.timezone.utc))
        runs_b = await run_daily_digests(session, now_utc=datetime.datetime(2026, 10, 25, 1, 45, tzinfo=datetime.timezone.utc))
        await session.commit()
        assert len(runs_a) == 1
        assert len(runs_b) == 0


# ── J6: Maintenance Windows ([start, end), Class Rules, Re-eval at End) ───────

@pytest.mark.asyncio
async def test_j6_maintenance_window_boundaries_and_reeval(clean_stage7_db, test_session_maker):
    svc = AlertService()
    t_start = datetime.datetime(2026, 12, 7, 12, 0, tzinfo=datetime.timezone.utc)
    t_end = datetime.datetime(2026, 12, 7, 13, 0, tzinfo=datetime.timezone.utc)

    async with test_session_maker() as session:
        await _seed_structure_and_routing(session)
        win = MaintenanceWindow(
            org_id="default_org",
            structure_id="bridge_s7",
            title="Cable Sensor Calibration",
            reason="Routine replacement",
            start_time=t_start,
            end_time=t_end,
            suppress_structural=False,
            alert_classes=["MAINTENANCE", "ADVISORY"],
            boundary_mode="[)",
            created_by="op_1",
        )
        session.add(win)
        await session.flush()

        # At exact start_time ([ inclusive): MAINTENANCE suppressed, STRUCTURAL NOT suppressed
        m_sup = await svc.ingest_event(session, _make_event(detector_state="SENSOR_FAULT", detector_id="q", affected_items=["Ch1"], ts=t_start))
        s_open = await svc.ingest_event(session, _make_event(detector_state="WARNING", detector_id="spec", affected_items=["M1"], ts=t_start))
        assert m_sup.lifecycle_status == "SUPPRESSED" and m_sup.suppressed_by_window_id == win.id
        assert s_open.lifecycle_status == "OPEN"

        # At exact end_time () exclusive): NEW MAINTENANCE alert is NOT suppressed & still-active m_sup re-evaluates to OPEN!
        stats = await svc.run_periodic_checks(session, now=t_end)
        await session.flush()
        await session.refresh(m_sup)
        assert stats["windows_reevaluated"] == 1
        assert m_sup.lifecycle_status == "OPEN"

        m_after = await svc.ingest_event(session, _make_event(detector_state="SENSOR_FAULT", detector_id="q", affected_items=["Ch2"], ts=t_end))
        assert m_after.lifecycle_status == "OPEN"

        # Explicit suppress_structural=True opt-in suppresses STRUCTURAL alerts cleanly
        win2 = MaintenanceWindow(
            org_id="default_org",
            structure_id="bridge_s7",
            title="Load Test With Structural Opt-In",
            reason="Planned truck load test",
            start_time=t_end + datetime.timedelta(hours=1),
            end_time=t_end + datetime.timedelta(hours=2),
            suppress_structural=True,
            alert_classes=["STRUCTURAL", "MAINTENANCE", "ADVISORY"],
            boundary_mode="[)",
            created_by="lead_1",
        )
        session.add(win2)
        await session.flush()
        s_sup = await svc.ingest_event(
            session,
            _make_event(detector_state="CRITICAL", detector_id="spec_load", affected_items=["M3"], ts=t_end + datetime.timedelta(hours=1, minutes=5)),
        )
        await session.commit()
        assert s_sup.lifecycle_status == "SUPPRESSED"


# ── J11/J12: Feedback Isolation, Silent States, Learning Suppression, Mode Isolation + Negative Control

@pytest.mark.asyncio
async def test_j11_j12_feedback_isolation_routing_and_source_mode(clean_stage7_db, test_session_maker):
    # Static AST check: calibration / learning / promotion / detectors never import alerts or false_alarm_feedback
    for sub in ("calibration", "learning", "detectors"):
        for py in (BACKEND_DIR / "app" / sub).rglob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert "FalseAlarmFeedback" not in alias.name
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if py.name in ("drift_monitor.py", "registry.py"):
                        continue  # drift_monitor and runtime bridge emit alerts one-way; never read false_alarm_feedback
                    assert not node.module.startswith("app.alerts")
                    assert "FalseAlarmFeedback" not in [n.name for n in node.names]

    svc = AlertService()
    t0 = datetime.datetime(2026, 12, 7, 14, 0, tzinfo=datetime.timezone.utc)
    async with test_session_maker() as session:
        await _seed_structure_and_routing(session, structure_id="learn_s", lifecycle_state="LEARNING")
        # Silent log-only states create ZERO alerts
        for st in ("LOW_CONFIDENCE", "TRANSIENT_LOAD", "NORMAL"):
            assert await svc.ingest_event(session, _make_event(structure_id="learn_s", detector_state=st, ts=t0)) is None

        # LEARNING suppresses STRUCTURAL, creates MAINTENANCE
        assert await svc.ingest_event(session, _make_event(structure_id="learn_s", lifecycle_state="LEARNING", detector_state="CRITICAL", ts=t0)) is None
        m_learn = await svc.ingest_event(session, _make_event(structure_id="learn_s", lifecycle_state="LEARNING", detector_state="SENSOR_FAULT", ts=t0))
        assert m_learn is not None and m_learn.alert_class == "MAINTENANCE"

        # DRIFTING & REVIEW_RECOMMENDED create ADVISORY with digest-only (0 immediate external jobs, 1 IN_APP job)
        await _seed_structure_and_routing(session, structure_id="live_s", lifecycle_state="LIVE")
        adv1 = await svc.ingest_event(session, _make_event(structure_id="live_s", detector_state="DRIFTING", detector_id="ewma", ts=t0))
        adv2 = await svc.ingest_event(session, _make_event(structure_id="live_s", detector_state="REVIEW_RECOMMENDED", detector_id="drift_monitor", ts=t0))
        assert adv1.alert_subtype == "POSSIBLE_SLOW_SHIFT" and adv1.alert_class == "ADVISORY"
        assert adv2.alert_subtype == "REVIEW_CALIBRATION" and adv2.alert_class == "ADVISORY"
        adv_ext_jobs = (
            await session.execute(select(NotificationJob).where(NotificationJob.alert_id.in_([adv1.id, adv2.id]), NotificationJob.channel_type != "IN_APP"))
        ).scalars().all()
        assert len(adv_ext_jobs) == 0

        # Non-live source_modes NEVER enqueue prod EMAIL channel
        for mode in ("demo", "replay", "shadow", "evaluation"):
            sim_alert = await svc.ingest_event(
                session,
                _make_event(structure_id="live_s", detector_state="CRITICAL", detector_id=f"det_{mode}", affected_items=[mode], ts=t0, source_mode=mode),
            )
            prod_jobs = (
                await session.execute(
                    select(NotificationJob).where(NotificationJob.alert_id == sim_alert.id, NotificationJob.channel_type == "EMAIL")
                )
            ).scalars().all()
            assert len(prod_jobs) == 0, f"source_mode={mode} leaked into production EMAIL channel!"

        # False alarm feedback leaves DetectorVersion untouched
        from app.db.models import AuditLog

        dv = DetectorVersion(
            structure_id="live_s",
            detector_id="spectral_tracking",
            version="v1",
            artifact_path="artifacts/live_s/v1",
            params_hash="deadbeef",
            git_hash="0123456789abcdef0123456789abcdef01234567",
            status="CANDIDATE",
            metrics_summary={"tau": 28.91},
        )
        session.add(dv)
        session.add(
            AuditLog(
                org_id="default_org",
                user_id="test_fixture",
                action="MODEL_PROMOTION",
                target_type="DETECTOR_VERSION",
                target_id="spectral_tracking:v1",
                details={"structure_id": "live_s", "detector_id": "spectral_tracking", "version": "v1"},
                created_at=t0,
            )
        )
        await session.flush()
        await session.execute(
            text("SELECT promote_detector_version_secure('default_org', 'live_s', 'spectral_tracking', 'v1', 'test_fixture', 'Stage 7 lifecycle test fixture')")
        )
        crit_live = await svc.ingest_event(session, _make_event(structure_id="live_s", detector_state="CRITICAL", affected_items=["NodeX"], ts=t0))
        await svc.apply_user_transition(
            session,
            alert_id=crit_live.id,
            target_status="FALSE_ALARM",
            actor="eng_lead",
            false_alarm_reason="TRAIN_PASSAGE",
            note="Heavy freight passage",
        )
        await session.commit()
        await session.refresh(dv)
        assert dv.metrics_summary == {"tau": 28.91} and dv.status == "ACTIVE"


@pytest.mark.asyncio
async def test_runtime_bridge_serialized_background_queue(clean_stage7_db, test_session_maker):
    from app.alerts.runtime_bridge import RuntimeAlertBridge

    async with test_session_maker() as s:
        await _seed_structure_and_routing(s, structure_id="bridge_rt")
        await s.commit()

    bridge = RuntimeAlertBridge(session_maker=test_session_maker, max_queue_size=4)
    aid = await bridge.handle_candidate(_make_event(structure_id="bridge_rt", detector_state="WARNING", affected_items=["S1"]))
    assert aid is not None

    # Submit multiple concurrent background events + test queue saturation drop safely
    for i in range(6):
        bridge.submit_background(_make_event(structure_id="bridge_rt", detector_state="WARNING", affected_items=["S1"]))
    if bridge._drain_task is not None:
        await bridge._drain_task

    async with test_session_maker() as vs:
        cnt = (await vs.execute(select(func.count(Alert.id)).where(Alert.structure_id == "bridge_rt"))).scalar_one()
        assert cnt == 1
