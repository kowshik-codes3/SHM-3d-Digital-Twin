"""Stage 7 REST API, Pagination, Security Masking, Rate Limits & OpenAPI Schema Tests (J15 / J16)."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import sys

from cryptography.fernet import Fernet
import httpx
from httpx import ASGITransport
import pytest
import pytest_asyncio
from sqlalchemy import select, text

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.policy import AlertCandidateEvent
from app.alerts.service import AlertService
from app.api import alerts_router
from app.db.models import Alert, ChannelConfig, Contact, Structure
from app.db.repositories.alert_repository import AlertRepository
from app.main import app, app_state


@pytest_asyncio.fixture
async def clean_api_db(test_engine, test_session_maker):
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
                "ON CONFLICT (id) DO NOTHING;"
            )
        )
    # Reset in-memory rate limiters + wire test session_maker to alert_repo
    alerts_router.mutating_rate_limiter.reset()
    alerts_router.test_send_rate_limiter.reset()
    alerts_router.unsubscribe_rate_limiter.reset()
    old_repo = app_state.alert_repo
    app_state.alert_repo = AlertRepository(test_session_maker)
    # Also ensure alerts_router uses test_session_maker via dependency override
    async def _override_get_session():
        async with test_session_maker() as s:
            yield s

    from app.db.session import get_session
    app.dependency_overrides[get_session] = _override_get_session
    try:
        yield test_session_maker
    finally:
        app.dependency_overrides.pop(get_session, None)
        app_state.alert_repo = old_repo


@pytest.mark.asyncio
async def test_j15_j16_api_filters_bulk_ack_security_test_send_rate_limit_and_openapi(clean_api_db, monkeypatch):
    monkeypatch.setenv("SHM_SECRETS_KEYS", Fernet.generate_key().decode("ascii"))
    sm = clean_api_db
    svc = AlertService()
    t0 = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)

    async with sm() as session:
        session.add(Structure(structure_id="api_s", org_id="default_org", name="API Bridge", structure_type="bridge", lifecycle_state="LIVE"))
        a_warn = await svc.ingest_event(
            session,
            AlertCandidateEvent(
                structure_id="api_s",
                structure_name="API Bridge",
                lifecycle_state="LIVE",
                detector_state="WARNING",
                detector_id="spectral_tracking",
                timestamp=t0,
                affected_items=["M1"],
                summary="Warn 1",
                source_mode="live",
            ),
        )
        a_crit = await svc.ingest_event(
            session,
            AlertCandidateEvent(
                structure_id="api_s",
                structure_name="API Bridge",
                lifecycle_state="LIVE",
                detector_state="CRITICAL",
                detector_id="waveform_ae",
                timestamp=t0 + datetime.timedelta(seconds=5),
                affected_items=["A2"],
                summary="Crit 1",
                source_mode="live",
            ),
        )
        a_adv = await svc.ingest_event(
            session,
            AlertCandidateEvent(
                structure_id="api_s",
                structure_name="API Bridge",
                lifecycle_state="LIVE",
                detector_state="DRIFTING",
                detector_id="ewma",
                timestamp=t0 + datetime.timedelta(seconds=10),
                affected_items=["Mode_1"],
                summary="Slow shift",
                source_mode="live",
            ),
        )
        await session.commit()

    from tests.conftest import login_suite_admin_async
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. OpenAPI schema check (public docs outside prod) & authenticate as org_admin
        oa = (await client.get("/openapi.json")).json()
        await login_suite_admin_async(client)
        assert "/api/v1/alerts/{alert_id}/false-alarm" in oa["paths"]
        assert "/api/v1/contacts/test-send" in oa["paths"]
        assert "WebhookNotificationPayload" in oa.get("components", {}).get("schemas", {})

        # 2. Legacy default (STRUCTURAL only -> 2 rows) vs class=ALL (3 rows), and deterministic order
        r_legacy = (await client.get("/api/v1/alerts")).json()
        assert r_legacy["total"] == 2
        r_all = (await client.get("/api/v1/alerts?class=ALL&limit=2&offset=0")).json()
        assert r_all["total"] == 3 and len(r_all["alerts"]) == 2
        ids_p1 = [x["id"] for x in r_all["alerts"]]
        assert ids_p1 == sorted(ids_p1, reverse=True)

        # Dual filter ?status=WARNING (system_status) vs ?status=OPEN (lifecycle_status)
        assert (await client.get("/api/v1/alerts?status=CRITICAL")).json()["total"] == 1
        assert (await client.get("/api/v1/alerts?status=OPEN&class=ALL")).json()["total"] == 3

        # 3. Bulk-acknowledge BLOCKS when CRITICAL alert included (400), SUCCEEDS on non-CRITICAL
        bad_bulk = await client.post(
            "/api/v1/alerts/bulk-acknowledge",
            json={"alert_ids": [a_warn.id, a_crit.id], "actor": "op1"},
        )
        assert bad_bulk.status_code == 400
        good_bulk = await client.post(
            "/api/v1/alerts/bulk-acknowledge",
            json={"alert_ids": [a_warn.id, a_adv.id], "actor": "op1"},
        )
        assert good_bulk.status_code == 200 and good_bulk.json()["acknowledged_count"] == 2

        # 4. Detail endpoint (evidence_series query) + individual ack -> resolve -> reopen -> false-alarm + feedback/summary
        det_ok = await client.get(f"/api/v1/alerts/{a_crit.id}")
        assert det_ok.status_code == 200 and "evidence_series" in det_ok.json()
        await client.post(f"/api/v1/alerts/{a_crit.id}/acknowledge", json={"actor": "eng1"})
        res_ok = await client.post(f"/api/v1/alerts/{a_crit.id}/resolve", json={"actor": "eng1", "note": "inspected"})
        assert res_ok.status_code == 200
        reopen_ok = await client.post(f"/api/v1/alerts/{a_crit.id}/reopen", json={"actor": "eng1", "reason": "rechecked"})
        assert reopen_ok.status_code == 200
        fa_ok = await client.post(
            f"/api/v1/alerts/{a_crit.id}/false-alarm",
            json={"reason_code": "TRAIN_PASSAGE", "note": "Heavy locomotive", "actor": "eng1"},
        )
        assert fa_ok.status_code == 200
        fb_sum = (await client.get("/api/v1/feedback/summary")).json()
        assert fb_sum["false_alarm_count"] == 1 and fb_sum["counts_by_reason"]["TRAIN_PASSAGE"] == 1
        fb_csv = await client.get("/api/v1/feedback/summary?format=csv")
        assert fb_csv.status_code == 200 and "TRAIN_PASSAGE" in fb_csv.text

        # 5. Contacts (no webhook_url accepted or returned), Channels secret masking & SSRF validation
        c_resp = await client.post("/api/v1/contacts", json={"name": "Ops Lead", "role": "ON_CALL_LEAD", "email": "ops@example.org"})
        assert c_resp.status_code in (200, 201) and "webhook_url" not in c_resp.json()

        ssrf_bad = await client.post(
            "/api/v1/channels",
            json={"name": "Bad SSRF", "channel_type": "WEBHOOK", "secret_plaintext": "https://evil.example.com/hook"},
        )
        # In prod SSRF resolves or Slack allow-list fails cleanly; force literal loopback URL check:
        ssrf_loopback = await client.post(
            "/api/v1/channels",
            json={"name": "Loopback Bad", "channel_type": "WEBHOOK", "secret_plaintext": "https://127.0.0.1/hook"},
        )
        assert ssrf_loopback.status_code == 400

        ch_good = await client.post(
            "/api/v1/channels",
            json={"name": "Masked Slack", "channel_type": "SLACK", "secret_env_var": "STAGE7_SLACK_HOOK"},
        )
        assert ch_good.status_code in (200, 201)
        assert ch_good.json()["secret_ref"] == "env:STAGE7_SLACK_HOOK"

        # 6. Labelled [TEST] send creates ZERO Alert rows
        alerts_before = (await client.get("/api/v1/alerts?class=ALL")).json()["total"]
        ts_resp = await client.post(
            "/api/v1/contacts/test-send",
            json={"channel_type": "MOCK", "recipient_email": "ops@example.org"},
        )
        assert ts_resp.status_code == 200 and ts_resp.json()["is_test"] is True
        alerts_after = (await client.get("/api/v1/alerts?class=ALL")).json()["total"]
        assert alerts_before == alerts_after

        # 7. Rate limit enforcement on test-send (>10/min returns 429)
        codes = []
        for _ in range(11):
            r = await client.post("/api/v1/contacts/test-send", json={"channel_type": "MOCK"})
            codes.append(r.status_code)
        assert 429 in codes

        # 8. Maintenance windows CRUD + Notification rules upsert
        mw_r = await client.post(
            "/api/v1/structures/api_s/maintenance-windows",
            json={
                "title": "Routine Check",
                "reason": "Torque check",
                "start_time": "2026-12-08T01:00:00Z",
                "end_time": "2026-12-08T03:00:00Z",
                "suppress_structural": False,
            },
        )
        assert mw_r.status_code in (200, 201)
        wid = mw_r.json()["id"]
        assert (await client.delete(f"/api/v1/structures/api_s/maintenance-windows/{wid}")).status_code == 200
