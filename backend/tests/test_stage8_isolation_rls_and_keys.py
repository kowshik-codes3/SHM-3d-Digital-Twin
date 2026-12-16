"""Stage 8 Tests (Part 0c-0d, I2, I5, Q4 WS, Q5, Q6): Tenant Isolation, RLS Negative Controls, Timescale Views, API Keys & Mosquitto ACLs."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import QueuePool

from app.alerts.policy import AlertCandidateEvent
from app.alerts.service import AlertService
from app.auth.jwt_tokens import sha256_hex
from app.auth.passwords import hash_password
from app.auth.rate_limit import rate_limiter
from app.core.config import settings
from app.schemas.structure_config import StructureConfig
from app.db.repositories.alert_repository import AlertRepository
from app.db.repositories.read_repository import ReadRepository
from app.db.session import bind_tenant_context, get_app_database_url, get_app_session_maker
from app.detectors.registry import StructureRegistry as PluggableStructureRegistry
from app.ingestion.base import EventType, Frame, LifecycleEvent
from app.ingestion.db_replay_source import DatabaseReplaySource


@pytest.fixture
def s8_iso_seed(test_engine):
    """Synchronously reset and seed two isolated tenants (org_alpha, org_beta) via superuser engine."""
    import asyncio

    async def _setup():
        rate_limiter._hits.clear()
        os.environ["ENVIRONMENT"] = "test"
        settings.ENVIRONMENT = "test"
        os.environ["DEMO_MODE"] = "true"
        settings.DEMO_MODE = True
        os.environ["SHM_JWT_KEYS"] = '{"k1":"stage8_test_signing_secret_minimum_32chars_ok"}'
        settings.SHM_JWT_KEYS = os.environ["SHM_JWT_KEYS"]
        os.environ["SHM_SECRETS_KEYS"] = "sO8qX5X6mS-u6i04fG0V6o7t1fD9H0Z4X7B5vL8bK1Q="
        settings.SHM_SECRETS_KEYS = os.environ["SHM_SECRETS_KEYS"]
        os.environ["PUBLIC_BASE_URL"] = "http://localhost:5173"
        settings.PUBLIC_BASE_URL = "http://localhost:5173"

        pw = hash_password("StrongTestPass!2026")
        now = datetime.datetime.now(datetime.timezone.utc)
        async with test_engine.begin() as conn:
            await conn.execute(
                text(
                    "TRUNCATE TABLE security_audit_log, ws_tickets, api_keys, auth_action_tokens, "
                    "refresh_tokens, org_memberships, users, alerts, notification_jobs, maintenance_windows, "
                    "contacts, channel_configs, detector_versions, recordings, raw_chunks, spectral_estimates, "
                    "detector_outputs, structure_states, quality_blocks, events, structures, orgs RESTART IDENTITY CASCADE;"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO orgs (id, name, timezone) VALUES "
                    "('default_org', 'Default Org', 'UTC'), "
                    "('org_alpha', 'Alpha Ops', 'UTC'), "
                    "('org_beta', 'Beta Ops', 'UTC')"
                )
            )
            for uid, em, org_id, role in [
                ("u_a_adm", "a_admin@alpha.test", "org_alpha", "org_admin"),
                ("u_a_eng", "a_eng@alpha.test", "org_alpha", "engineer"),
                ("u_a_mnt", "a_maint@alpha.test", "org_alpha", "maintenance"),
                ("u_b_adm", "b_admin@beta.test", "org_beta", "org_admin"),
            ]:
                await conn.execute(
                    text(
                        "INSERT INTO users (id, email, full_name, role, org_id, password_hash, is_active, created_at, updated_at) "
                        "VALUES (:id, :em, :id, :r, :o, :pw, true, :now, :now)"
                    ),
                    {"id": uid, "em": em, "r": role, "o": org_id, "pw": pw, "now": now},
                )
                await conn.execute(
                    text("INSERT INTO org_memberships (org_id, user_id, role, created_at) VALUES (:o, :u, :r, :now)"),
                    {"o": org_id, "u": uid, "r": role, "now": now},
                )

            await conn.execute(
                text(
                    "INSERT INTO structures (structure_id, org_id, name, structure_type, lifecycle_state, is_demo, created_at) VALUES "
                    "('s_alpha_1', 'org_alpha', 'Alpha Bridge 1', 'bridge', 'LIVE', false, :now), "
                    "('s_beta_1', 'org_beta', 'Beta Tower 1', 'tower', 'LIVE', false, :now)"
                ),
                {"now": now},
            )
            await conn.execute(
                text(
                    "INSERT INTO alerts (org_id, structure_id, structure_name, timestamp, system_status, nodes_json, alert_class, severity, lifecycle_status, source_mode, run_namespace, detector_id, acknowledged, created_at, updated_at) VALUES "
                    "('org_alpha', 's_alpha_1', 'Alpha Bridge 1', :now, 'CRITICAL', '{}'::jsonb, 'STRUCTURAL', 'CRITICAL', 'OPEN', 'live', 'live', 'spectral_tracking', false, :now, :now), "
                    "('org_beta', 's_beta_1', 'Beta Tower 1', :now, 'WARNING', '{}'::jsonb, 'STRUCTURAL', 'WARNING', 'OPEN', 'live', 'live', 'spectral_tracking', false, :now, :now)"
                ),
                {"now": now},
            )
            await conn.execute(
                text(
                    "INSERT INTO channel_configs (org_id, name, channel_type, secret_ref, is_test_sink, enabled, created_at) VALUES "
                    "('org_alpha', 'Alpha Slack', 'SLACK', 'enc:test_cipher', true, true, :now), "
                    "('org_beta', 'Beta Mailpit', 'MAILPIT', NULL, true, true, :now)"
                ),
                {"now": now},
            )
            # Timescale hypertable data in both orgs
            await conn.execute(
                text(
                    "INSERT INTO spectral_estimates (time, org_id, structure_id, detector_id, detector_version, run_namespace, mode_name, frequency_hz, peak_power, peak_width, temperature_c, available) VALUES "
                    "(:now, 'org_alpha', 's_alpha_1', 'spectral_tracking', 'v1', 'live', 'mode_1', 0.521, 1.0, 0.01, 14.0, true), "
                    "(:now, 'org_beta', 's_beta_1', 'spectral_tracking', 'v1', 'live', 'mode_1', 1.981, 1.0, 0.01, 16.0, true)"
                ),
                {"now": now},
            )
            await conn.execute(
                text(
                    "INSERT INTO raw_chunks (time, org_id, structure_id, source_id, run_namespace, seq, fs, n_samples, sensor_ids, sample_format, payload, quality_flags, checksum_sha256) VALUES "
                    "(:now, 'org_alpha', 's_alpha_1', 'src1', 'live', 1, 50.0, 1, ARRAY['ch1'], 'float32', E'\\\\x789c6360000000020001', '{}'::jsonb, repeat('a', 64)), "
                    "(:now, 'org_beta', 's_beta_1', 'src2', 'live', 2, 50.0, 1, ARRAY['ch1'], 'float32', E'\\\\x789c6360000000020001', '{}'::jsonb, repeat('b', 64))"
                ),
                {"now": now},
            )

    asyncio.get_event_loop().run_until_complete(_setup())
    from app.main import app
    return app


@pytest.mark.asyncio
async def test_tenant_isolation_idor_pooled_rls_and_negative_control(s8_iso_seed, test_engine):
    """Part I2, Q5, Q6: IDOR uniform 404, QueuePool non-leakage, AND negative control with RLS disabled."""
    app = s8_iso_seed
    async with test_engine.connect() as conn:
        rows = (await conn.execute(text("SELECT id, org_id FROM alerts ORDER BY id ASC"))).all()
    alpha_alert_id = next(r[0] for r in rows if r[1] == "org_alpha")
    beta_alert_id = next(r[0] for r in rows if r[1] == "org_beta")

    # 1. HTTP Cross-tenant IDOR must yield identical 404 body to nonexistent ID
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as cb:
        r_login = await cb.post("/auth/login", json={"email": "b_admin@beta.test", "password": "StrongTestPass!2026"})
        assert r_login.status_code == 200
        csrf_b = cb.cookies.get("shm_csrf_token") or r_login.json()["csrf_token"]

        r_idor_alert = await cb.get(f"/api/v1/alerts/{alpha_alert_id}")
        r_miss_alert = await cb.get("/api/v1/alerts/9999999")
        assert r_idor_alert.status_code == 404
        assert r_miss_alert.status_code == 404
        assert r_idor_alert.json() == r_miss_alert.json()

        r_idor_struct = await cb.get("/api/v1/structures/s_alpha_1")
        r_miss_struct = await cb.get("/api/v1/structures/nonexistent_struct")
        assert r_idor_struct.status_code == 404
        assert r_miss_struct.status_code == 404
        assert r_idor_struct.json() == r_miss_struct.json()

        assert (await cb.get("/api/v1/structures/s_alpha_1/frequencies")).status_code == 404
        assert (await cb.get("/api/v1/structures/s_alpha_1/lifecycle")).status_code == 404
        assert (await cb.post(f"/api/v1/alerts/{alpha_alert_id}/acknowledge", headers={"X-CSRF-Token": csrf_b})).status_code == 404

        # List silently filters to org_beta only
        s_list = await cb.get("/api/v1/structures")
        assert [s["structure_id"] for s in s_list.json()] == ["s_beta_1"]
        a_list = await cb.get("/api/v1/alerts?class=ALL")
        assert [a["id"] for a in a_list.json()["alerts"]] == [beta_alert_id]

    # 2. Pooled connection reuse (pool_size=1) SET LOCAL must NOT leak org_alpha context into next tx
    pooled_eng = create_async_engine(get_app_database_url(settings.DATABASE_URL), poolclass=QueuePool, pool_size=1, max_overflow=0)
    pooled_sm = async_sessionmaker(bind=pooled_eng, class_=AsyncSession, expire_on_commit=False)
    try:
        async with pooled_sm() as s1:
            async with s1.begin():
                await bind_tenant_context(s1, "org_alpha")
                c1 = (await s1.execute(text("SELECT COUNT(*) FROM alerts"))).scalar_one()
                assert c1 == 1
        # Reuse the EXACT SAME physical pooled connection without setting org_id -> MUST return 0!
        async with pooled_sm() as s2:
            async with s2.begin():
                c_none = (await s2.execute(text("SELECT COUNT(*) FROM alerts"))).scalar_one()
                assert c_none == 0, "SET LOCAL leaked across pooled connection reuse!"
                await bind_tenant_context(s2, "org_beta")
                c2 = (await s2.execute(text("SELECT COUNT(*) FROM alerts"))).scalar_one()
                assert c2 == 1

        # 3. RLS Negative Control: disabling RLS on alerts causes cross-tenant raw shm_app read to leak ALL rows!
        async with test_engine.begin() as su:
            await su.execute(text("ALTER TABLE alerts DISABLE ROW LEVEL SECURITY"))
        try:
            async with pooled_sm() as s3:
                async with s3.begin():
                    await bind_tenant_context(s3, "org_alpha")
                    leaked_count = (await s3.execute(text("SELECT COUNT(*) FROM alerts"))).scalar_one()
                    assert leaked_count == 2, "Expected negative control to fail (leak both orgs) when RLS disabled"
        finally:
            async with test_engine.begin() as su:
                await su.execute(text("ALTER TABLE alerts ENABLE ROW LEVEL SECURITY"))
                await su.execute(text("ALTER TABLE alerts FORCE ROW LEVEL SECURITY"))
    finally:
        await pooled_eng.dispose()


@pytest.mark.asyncio
async def test_timescaledb_security_barrier_views_and_cagg_isolation(s8_iso_seed):
    """Q5: Verify Timescale 2.14.2 cagg direct SELECT revoked from shm_app & _tenant_v / ReadRepo / DbReplaySource isolate tenants."""
    app_sm = get_app_session_maker(settings.DATABASE_URL)

    # 1. Direct SELECT on raw continuous aggregate must be denied for shm_app
    async with app_sm() as s:
        with pytest.raises(Exception, match="permission denied"):
            await s.execute(text("SELECT * FROM spectral_5m_agg LIMIT 1"))
        await s.rollback()

    # 2. _tenant_v security_barrier view returns ONLY the bound tenant
    async with app_sm() as s:
        async with s.begin():
            await bind_tenant_context(s, "org_beta")
            rows = (await s.execute(text("SELECT org_id, structure_id FROM spectral_estimates_tenant_v"))).all()
            assert len(rows) == 1
            assert rows[0][0] == "org_beta" and rows[0][1] == "s_beta_1"

    # 3. ReadRepository & DatabaseReplaySource refuse cross-org data even if structure_id is passed
    repo = ReadRepository(session_maker=app_sm)
    now = datetime.datetime.now(datetime.timezone.utc)
    res_cross = await repo.get_frequencies("s_alpha_1", now - datetime.timedelta(hours=1), now + datetime.timedelta(hours=1), agg="raw", org_id="org_beta")
    assert res_cross["count"] == 0
    res_own = await repo.get_frequencies("s_alpha_1", now - datetime.timedelta(hours=1), now + datetime.timedelta(hours=1), agg="raw", org_id="org_alpha")
    assert res_own["count"] == 1

    # Replay source bound to org_beta cannot replay org_alpha chunks
    replay = DatabaseReplaySource("s_alpha_1", now - datetime.timedelta(hours=1), now + datetime.timedelta(hours=1), org_id="org_beta", session_maker=app_sm)
    items = []
    async for item in replay.stream():
        if isinstance(item, Frame):
            items.append(item)
    assert len(items) == 0


@pytest.mark.asyncio
async def test_db_role_hardening_and_missing_axis_fail_closed(s8_iso_seed, test_engine):
    """Part 0b & 0c: shm_app cannot UPDATE/DELETE audit_log/alert_history or detector_versions.status; missing-axis artifact refused."""
    app_sm = get_app_session_maker(settings.DATABASE_URL)
    async with test_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO audit_log (org_id, user_id, action, target_type, target_id, details, created_at) "
                "VALUES ('org_alpha', 'u_a_adm', 'TEST', 'STRUCTURE', 's_alpha_1', '{}', now())"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO detector_versions (org_id, structure_id, detector_id, version, git_hash, artifact_path, params_hash, status, created_at) "
                "VALUES ('org_alpha', 's_alpha_1', 'spectral_tracking', 'v_cand_h', 'deadbeef', 'artifacts/x', 'ph1', 'CANDIDATE', now())"
            )
        )

    # shm_app blocked from direct UPDATE on detector_versions and DELETE on audit_log
    async with app_sm() as s:
        await bind_tenant_context(s, "org_alpha")
        with pytest.raises(Exception):
            await s.execute(text("UPDATE detector_versions SET status='ACTIVE' WHERE version='v_cand_h'"))
            await s.commit()
        await s.rollback()

        await bind_tenant_context(s, "org_alpha")
        with pytest.raises(Exception):
            await s.execute(text("DELETE FROM audit_log"))
            await s.commit()
        await s.rollback()

    # Part 0c: Runtime refuses artifact without axis metadata (fail closed!)
    cfg = StructureConfig.from_yaml(Path(__file__).resolve().parent.parent.parent / "configs" / "kw51.yaml")
    reg = PluggableStructureRegistry()
    rt = reg.add(cfg, load_artifacts=False)
    bad_bundle = {
        "temperature_models": [{"coef": [0.0], "intercept": 1.0}] * 4,
        "covariance_inv": np.eye(4).tolist(),
        "operating_threshold": 20.0,
        # Intentionally OMITTING channel_axes / axis_map!
    }
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        (p / "calibration_bundle.json").write_text(json.dumps(bad_bundle))
        class _FakeDV:
            detector_id = "spectral_tracking"
            status = "ACTIVE"
            version = "v_missing_axis"
            artifact_path = str(p)
            params_hash = "abc"
            holdout_metrics = {"recommendation": "APPROVE"}
            metrics_summary = {"calibration_bundle": bad_bundle}
        with pytest.raises(ValueError, match="no axis map metadata|missing axis metadata"):
            rt.apply_active_detector_version(_FakeDV())


@pytest.mark.asyncio
async def test_part0d_kw51_no_valid_calibration_and_sensor_unplug(s8_iso_seed, test_session_maker):
    """Part 0d: KW51 under NO_VALID_CALIBRATION produces 0 STRUCTURAL alerts, raises MAINTENANCE on unplug, and shows banner."""
    cfg = StructureConfig.from_yaml(Path(__file__).resolve().parent.parent.parent / "configs" / "kw51.yaml")
    cfg.structure_id = "kw51_nvc_s8"
    reg = PluggableStructureRegistry()
    rt = reg.add(cfg, load_artifacts=False)
    rt.org_id = "org_alpha"
    rt.source_mode = "replay"
    rt.enter_no_valid_calibration("Round 7/8 NO_VALID_CALIBRATION enforced: no valid ACTIVE calibration")

    captured = []
    class _SyncBridge:
        def submit_background(self, ev):
            captured.append(ev)
    rt.alert_bridge = _SyncBridge()

    t0_ns = int(datetime.datetime(2019, 10, 15, 12, 0, tzinfo=datetime.timezone.utc).timestamp() * 1e9)
    # 1. Healthy frames under NO_VALID_CALIBRATION -> ZERO structural alerts
    rng = np.random.default_rng(1)
    for k in range(3):
        samples = rng.normal(0, 0.01, (512, cfg.num_channels)).astype(np.float32)
        samples[:, -1] = 12.0
        rt.push_ingestion_item(Frame(structure_id=cfg.structure_id, sensor_ids=cfg.channel_names, t0=t0_ns + k * 60_000_000_000, fs=cfg.effective_native_fs, samples=samples, seq=k, flags={"historical_replay": True}), spool_write=False)

    assert not any(ev.detector_state in ("WARNING", "CRITICAL") for ev in captured)

    # 2. Sustained sensor unplug (ch0 constant NaN/flatline > fault_persist_frames=3) -> MAINTENANCE alert raised, still 0 structural!
    for k in range(3, 8):
        samples = rng.normal(0, 0.01, (512, cfg.num_channels)).astype(np.float32)
        samples[:, 0] = 0.0  # Flatlined/unplugged channel 0
        samples[:, -1] = 12.0
        rt.push_ingestion_item(Frame(structure_id=cfg.structure_id, sensor_ids=cfg.channel_names, t0=t0_ns + k * 60_000_000_000, fs=cfg.effective_native_fs, samples=samples, seq=k, flags={"historical_replay": True}), spool_write=False)

    assert any(ev.detector_state == "SENSOR_FAULT" for ev in captured)
    assert not any(ev.detector_state in ("WARNING", "CRITICAL") for ev in captured)
    telemetry = rt.format_telemetry(samples[-1])
    assert telemetry["lifecycle_state"] == "NO_VALID_CALIBRATION"
    assert telemetry["structural_alarms_suppressed"] is True
    assert "NO_VALID_CALIBRATION" in str(telemetry["low_confidence_reason"])


def test_websocket_ticket_reuse_rejection_and_maintenance_role_filter(s8_iso_seed):
    """Part D, I2, Q4: Single-use ws_ticket (JWT in URL blocked, ticket reuse blocked), AND maintenance WS payload strips structural scores/node colors."""
    app = s8_iso_seed
    with TestClient(app) as client:
        # Inject mock live runtime for s_alpha_1 in app_state so WS connects
        from app.main import app_state
        from app.core.structures import DEFAULT_BRIDGE_CONFIG
        import dataclasses
        cfg_a = dataclasses.replace(DEFAULT_BRIDGE_CONFIG, structure_id="s_alpha_1", name="Alpha Bridge 1")
        rt_a = app_state.structure_registry.register_structure(cfg_a, version="v1", broadcast_fn=app_state.conn_manager.broadcast)
        rt_a.org_id = "org_alpha"

        # 1. Long-lived ?token= in URL rejected cleanly (4401)
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/s_alpha_1/telemetry?token=fakejwt"):
                pass

        # 2. Engineer obtains single-use ticket, then maintenance obtains single-use ticket (single TestClient lifespan)
        client.post("/auth/login", json={"email": "a_eng@alpha.test", "password": "StrongTestPass!2026"})
        csrf_e = client.cookies.get("shm_csrf_token")
        t_eng_res = client.post("/api/v1/ws-ticket", json={"structure_id": "s_alpha_1"}, headers={"X-CSRF-Token": csrf_e})
        assert t_eng_res.status_code == 200
        eng_ticket = t_eng_res.json()["ticket"]

        client.post("/auth/login", json={"email": "a_maint@alpha.test", "password": "StrongTestPass!2026"})
        csrf_m = client.cookies.get("shm_csrf_token")
        t_mnt_res = client.post("/api/v1/ws-ticket", json={"structure_id": "s_alpha_1"}, headers={"X-CSRF-Token": csrf_m})
        assert t_mnt_res.status_code == 200
        mnt_ticket = t_mnt_res.json()["ticket"]

        with client.websocket_connect(f"/ws/s_alpha_1/telemetry?ticket={eng_ticket}") as ws_eng:
            with client.websocket_connect(f"/ws/s_alpha_1/telemetry?ticket={mnt_ticket}") as ws_mnt:
                # Reuse attempt of eng_ticket must fail
                with pytest.raises(Exception):
                    with client.websocket_connect(f"/ws/s_alpha_1/telemetry?ticket={eng_ticket}"):
                        pass

                # Broadcast CRITICAL structural defect with colored twin nodes
                defect_payload = {
                    "org_id": "org_alpha",
                    "structure_id": "s_alpha_1",
                    "combined_state": "CRITICAL",
                    "system_status": "CRITICAL",
                    "localized_defect_node": "Sensor_MidSpan_Girder",
                    "detectors": {"spectral_tracking": {"state": "CRITICAL", "score": 32.5}},
                    "nodes": {
                        "Sensor_MidSpan_Girder": {"mse": 9.8, "threshold": 0.5, "ratio": 19.6, "status": "CRITICAL"},
                        "Sensor_Pier_Faulted": {"mse": 0.0, "threshold": 0.0, "ratio": 0.0, "status": "SENSOR_FAULT"},
                    },
                }
                ws_eng.send_text("ping")
                assert ws_eng.receive_text() == "pong"
                ws_eng.portal.call(app_state.conn_manager.broadcast, defect_payload, "s_alpha_1")

                msg_eng = ws_eng.receive_json()
                msg_mnt = ws_mnt.receive_json()

                # Engineer sees CRITICAL + node colors; maintenance sees stripped structural data!
                assert msg_eng["combined_state"] == "CRITICAL"
                assert msg_eng["nodes"]["Sensor_MidSpan_Girder"]["status"] == "CRITICAL"
                assert msg_mnt["combined_state"] == "NORMAL"
                assert msg_mnt["localized_defect_node"] is None
                assert msg_mnt["detectors"] == {}
                assert msg_mnt["nodes"]["Sensor_MidSpan_Girder"]["status"] == "NORMAL"
                assert msg_mnt["nodes"]["Sensor_MidSpan_Girder"]["mse"] == 0.0
                # Non-structural sensor fault node STILL visible to maintenance!
                assert msg_mnt["nodes"]["Sensor_Pier_Faulted"]["status"] == "SENSOR_FAULT"


@pytest.mark.asyncio
async def test_api_keys_and_mosquitto_acl_isolation(s8_iso_seed, test_engine):
    """Part I5 & Part D: API keys scoped to org/structure/scopes/CIDR/expiry/revoke + live Mosquitto topic ACL enforcement."""
    app = s8_iso_seed
    from app.main import app_state
    from app.schemas.structure_config import StructureConfig
    cfg = StructureConfig.from_yaml(Path(__file__).resolve().parent.parent.parent / "configs" / "kw51.yaml")
    cfg.structure_id = "s_alpha_1"
    rt = app_state.pluggable_registry.add(cfg, load_artifacts=False)
    rt.org_id = "org_alpha"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/auth/login", json={"email": "a_admin@alpha.test", "password": "StrongTestPass!2026"})
        csrf = client.cookies.get("shm_csrf_token")

        # 1. Create ingest-only API key scoped to s_alpha_1
        r_key = await client.post(
            "/api/v1/api-keys",
            json={"name": "alpha_gw", "structure_id": "s_alpha_1", "scopes": ["ingest"], "ip_allowlist": ["127.0.0.1/32"]},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_key.status_code == 201
        raw_key = r_key.json()["secret"]
        key_id = r_key.json()["id"]

        # Verify only SHA-256 hash stored in DB (no plaintext)
        async with test_engine.connect() as conn:
            k_hash_db = (await conn.execute(text("SELECT key_hash FROM api_keys WHERE id=:kid"), {"kid": key_id})).scalar_one()
        assert k_hash_db == sha256_hex(raw_key)
        assert raw_key not in k_hash_db

    # Use API key anonymously on separate client
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as gw:
        # Allowed: push frame to s_alpha_1
        r_ok = await gw.post(
            "/api/v1/structures/s_alpha_1/frames",
            headers={"X-API-Key": raw_key},
            json={"t0": 1700000000000000000, "fs": 50.0, "samples": np.zeros((10, cfg.num_channels)).tolist()},
        )
        assert r_ok.status_code == 200
        # Denied: wrong scope (GET alerts needs 'read')
        assert (await gw.get("/api/v1/alerts", headers={"X-API-Key": raw_key})).status_code == 403
        # Denied: bound to different structure
        assert (await gw.post("/api/v1/structures/s_beta_1/frames", headers={"X-API-Key": raw_key}, json={"t0": 1, "samples": [[0]]})).status_code == 403

        # Revoke -> immediate 401
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as adm:
            await adm.post("/auth/login", json={"email": "a_admin@alpha.test", "password": "StrongTestPass!2026"})
            c2 = adm.cookies.get("shm_csrf_token")
            assert (await adm.delete(f"/api/v1/api-keys/{key_id}", headers={"X-CSRF-Token": c2})).status_code == 200
        assert (await gw.post("/api/v1/structures/s_alpha_1/frames", headers={"X-API-Key": raw_key}, json={"t0": 1, "samples": [[0]]})).status_code == 401

    # 2. Live Mosquitto ACL check via MQTT v5 (CI Mosquitto service or Docker Compose on MQTT_HOST:MQTT_PORT)
    import paho.mqtt.client as mqtt_cli
    from paho.mqtt.enums import CallbackAPIVersion, MQTTProtocolVersion

    mqtt_host = os.environ.get("MQTT_HOST", settings.MQTT_HOST or "127.0.0.1")
    mqtt_port = int(os.environ.get("MQTT_PORT", str(settings.MQTT_PORT or 1883)))
    kw51_pwd = os.environ.get("TEST_MQTT_KW51_PASSWORD")
    if not kw51_pwd:
        creds_path = Path(__file__).resolve().parent.parent / "data" / ".test_mqtt_creds.json"
        if not creds_path.is_file():
            raise RuntimeError("Missing TEST_MQTT_KW51_PASSWORD env var and backend/data/.test_mqtt_creds.json")
        kw51_pwd = json.loads(creds_path.read_text(encoding="utf-8"))["gw_kw51"]

    def _mqtt_probe(username: str | None, password: str | None, topic: str, payload: str) -> tuple[int, str]:
        state = {"conn_rc": None, "pub_rc": None, "pub_done": False}
        cli = mqtt_cli.Client(
            CallbackAPIVersion.VERSION2,
            protocol=MQTTProtocolVersion.MQTTv5,
        )
        if username is not None:
            cli.username_pw_set(username, password)

        def on_connect(client, userdata, flags, rc, properties=None):
            rc_val = int(getattr(rc, "value", rc))
            state["conn_rc"] = rc_val
            if rc_val == 0:
                client.publish(topic, payload=payload, qos=1)

        def on_publish(client, userdata, mid, reason_code, properties=None):
            state["pub_rc"] = int(getattr(reason_code, "value", reason_code))
            state["pub_done"] = True

        cli.on_connect = on_connect
        cli.on_publish = on_publish
        cli.connect(mqtt_host, mqtt_port, keepalive=15)
        cli.loop_start()
        try:
            import time as _t
            deadline = _t.monotonic() + 5.0
            while _t.monotonic() < deadline:
                if state["conn_rc"] is not None and state["conn_rc"] != 0:
                    break
                if state["pub_done"]:
                    break
                _t.sleep(0.05)
        finally:
            cli.loop_stop()
            cli.disconnect()
        return int(state["conn_rc"] if state["conn_rc"] is not None else -1), str(state["pub_rc"])

    conn_anon, _ = _mqtt_probe(None, None, "shm/kw51/raw", "anon")
    assert conn_anon != 0, f"Expected anonymous MQTT connection rejected, got rc={conn_anon}"

    conn_ok, pub_ok = _mqtt_probe("gw_kw51", kw51_pwd, "shm/kw51/raw", "ok")
    # MQTT v5 PUBACK: 0 = Success, 16 (0x10) = No matching subscribers (both mean ACL allowed publish)
    assert conn_ok == 0 and pub_ok in ("0", "16"), f"Expected gw_kw51 allowed on shm/kw51/raw, got conn={conn_ok} pub={pub_ok}"

    conn_cross, pub_cross = _mqtt_probe("gw_kw51", kw51_pwd, "shm/kw51_lifecycle/raw", "cross")
    # MQTT v5 PUBACK: 135 (0x87) = Not authorized
    assert conn_cross == 0 and int(pub_cross) == 135, (
        f"Expected gw_kw51 denied (MQTTv5 Not authorized=135) on shm/kw51_lifecycle/raw, got conn={conn_cross} pub={pub_cross}"
    )


@pytest.mark.asyncio
async def test_config_repository_tenant_isolation_direct(s8_iso_seed):
    """Verify StructureConfigRepository enforces org_id scoping directly (and kills mutants on config_repository.py)."""
    from app.db.repositories.config_repository import StructureConfigRepository
    from app.db.session import get_app_session_maker

    repo = StructureConfigRepository(session_maker=get_app_session_maker(settings.DATABASE_URL))
    v1, chg1 = await repo.sync_structure_config("s_alpha_1", "sampling: 50\n", org_id="org_alpha")
    assert chg1 is True and v1 == 1
    v_same, chg_same = await repo.sync_structure_config("s_alpha_1", "sampling: 50\n", org_id="org_alpha")
    assert chg_same is False and v_same == 1
    v2, chg2 = await repo.sync_structure_config("s_alpha_1", "sampling: 100\n", org_id="org_alpha")
    assert chg2 is True and v2 == 2

    own = await repo.get_latest_snapshot("s_alpha_1", org_id="org_alpha")
    assert own is not None and own.version == 2 and "100" in own.config_yaml
    cross = await repo.get_latest_snapshot("s_alpha_1", org_id="org_beta")
    assert cross is None
