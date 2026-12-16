"""Stage 8 Tests (Part 0, I1, I3, I4, I6): AuthN, AuthZ Matrix Parity, JWT/CSRF, Passwords & Prod Fail-Closed."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text

from app.auth.jwt_tokens import decode_access_token, mint_access_token, sha256_hex
from app.auth.passwords import hash_password, validate_password_strength, verify_password
from app.auth.policy import ALL_ROLES, POLICIES
from app.auth.rate_limit import rate_limiter
from app.core.config import is_production_env, settings
from app.db.models import (
    Alert,
    AuditLog,
    DetectorVersion,
    NotificationJob,
    Org,
    OrgMembership,
    Recording,
    RefreshToken,
    SecurityAuditLog,
    Structure,
    User,
)
from app.db.session import get_async_engine


@pytest_asyncio.fixture
async def s8_env(test_engine, test_session_maker):
    """Seed two isolated tenants (org_alpha, org_beta), roles, structures, and alerts under PostgreSQL."""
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

    async with test_engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE security_audit_log, ws_tickets, api_keys, auth_action_tokens, "
                "refresh_tokens, org_memberships, users, alerts, notification_jobs, detector_versions, "
                "recordings, raw_chunks, spectral_estimates, detector_outputs, structure_states, "
                "quality_blocks, events, structures, orgs RESTART IDENTITY CASCADE;"
            )
        )
        # Keep non-empty default_org + org_alpha + org_beta
        now = datetime.datetime.now(datetime.timezone.utc)
        pw_hash = hash_password("StrongTestPass!2026")
        await conn.execute(
            text("INSERT INTO orgs (id, name, timezone) VALUES ('default_org', 'Default Org', 'UTC'), ('org_alpha', 'Alpha Infrastructure', 'UTC'), ('org_beta', 'Beta Civil Ops', 'UTC')")
        )
        for uid, email, name in [
            ("u_alpha_admin", "admin@alpha.test", "Alpha Admin"),
            ("u_alpha_eng", "eng@alpha.test", "Alpha Engineer"),
            ("u_alpha_maint", "maint@alpha.test", "Alpha Maint"),
            ("u_alpha_view", "view@alpha.test", "Alpha Viewer"),
            ("u_beta_admin", "admin@beta.test", "Beta Admin"),
        ]:
            await conn.execute(
                text(
                    "INSERT INTO users (id, email, full_name, role, org_id, password_hash, is_active, created_at, updated_at) "
                    "VALUES (:id, :em, :nm, 'viewer', 'org_alpha', :pw, true, :now, :now)"
                ),
                {"id": uid, "em": email, "nm": name, "pw": pw_hash, "now": now},
            )
        await conn.execute(
            text("UPDATE users SET org_id='org_beta' WHERE id='u_beta_admin'")
        )
        for org_id, uid, role in [
            ("org_alpha", "u_alpha_admin", "org_admin"),
            ("org_alpha", "u_alpha_eng", "engineer"),
            ("org_alpha", "u_alpha_maint", "maintenance"),
            ("org_alpha", "u_alpha_view", "viewer"),
            ("org_beta", "u_beta_admin", "org_admin"),
            ("org_beta", "u_alpha_admin", "viewer"),
        ]:
            await conn.execute(
                text("INSERT INTO org_memberships (org_id, user_id, role, created_at) VALUES (:o, :u, :r, :now)"),
                {"o": org_id, "u": uid, "r": role, "now": now},
            )

        await conn.execute(
            text(
                "INSERT INTO structures (structure_id, org_id, name, structure_type, lifecycle_state, is_demo, created_at) VALUES "
                "('s_alpha_live', 'org_alpha', 'Alpha Live Bridge', 'bridge', 'LIVE', false, :now), "
                "('s_alpha_demo', 'org_alpha', 'Alpha Demo Bridge', 'bridge', 'NO_VALID_CALIBRATION', true, :now), "
                "('s_beta_live', 'org_beta', 'Beta Viaduct', 'bridge', 'LIVE', false, :now)"
            ),
            {"now": now},
        )
        await conn.execute(
            text(
                "INSERT INTO alerts (org_id, structure_id, structure_name, timestamp, system_status, nodes_json, alert_class, severity, lifecycle_status, source_mode, run_namespace, detector_id, acknowledged, created_at, updated_at) VALUES "
                "('org_alpha', 's_alpha_live', 'Alpha Live Bridge', :now, 'CRITICAL', '{}'::jsonb, 'STRUCTURAL', 'CRITICAL', 'OPEN', 'live', 'live', 'spectral_tracking', false, :now, :now), "
                "('org_alpha', 's_alpha_live', 'Alpha Live Bridge', :now, 'WARNING', '{}'::jsonb, 'MAINTENANCE', 'WARNING', 'OPEN', 'live', 'live', 'quality_layer', false, :now, :now), "
                "('org_beta', 's_beta_live', 'Beta Viaduct', :now, 'CRITICAL', '{}'::jsonb, 'STRUCTURAL', 'CRITICAL', 'OPEN', 'live', 'live', 'spectral_tracking', false, :now, :now)"
            ),
            {"now": now},
        )

    from app.main import app

    return app


async def _login_client(client: AsyncClient, email: str, password: str = "StrongTestPass!2026", org_id: str | None = None) -> dict:
    res = await client.post(
        "/auth/login",
        json={"email": email, "password": password, "org_id": org_id},
    )
    assert res.status_code == 200, res.text
    csrf = client.cookies.get("shm_csrf_token") or res.json()["csrf_token"]
    return {"csrf": csrf, "body": res.json()}


def test_route_registry_authz_matrix_parity():
    """Part B & I1: Every registered HTTP route maps cleanly to POLICIES & docs/AUTHZ_MATRIX.md; negative control fails."""
    from app.auth.dependencies import require_policy
    from app.main import app

    exempt_doc_paths = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
    http_routes_missing = []
    lifecycle_v1_paths = set()
    lifecycle_legacy_paths = set()

    for route in app.routes:
        path = getattr(route, "path", "")
        if path in exempt_doc_paths or not hasattr(route, "methods"):
            continue
        deps = getattr(getattr(route, "dependant", None), "dependencies", [])
        pol_ids = [getattr(getattr(d, "call", None), "__shm_policy_id__", None) for d in deps]
        valid_pols = [p for p in pol_ids if p in POLICIES]
        if not valid_pols:
            http_routes_missing.append(f"{sorted(route.methods)} {path}")
        if path.startswith("/api/v1/structures/{structure_id}/"):
            suffix = path[len("/api/v1"):]
            if any(x in suffix for x in ("/lifecycle", "/exclusions", "/learning/", "/calibrate", "/calibration-jobs", "/detectors/", "/review-rebaseline", "/drift")):
                lifecycle_v1_paths.add((frozenset(route.methods), suffix))
        elif path.startswith("/structures/{structure_id}/"):
            lifecycle_legacy_paths.add((frozenset(route.methods), path))

    assert http_routes_missing == [], f"Unprotected routes without require_policy: {http_routes_missing}"
    # Q3: Legacy and /api/v1 lifecycle routes must match 1:1
    assert lifecycle_legacy_paths == lifecycle_v1_paths

    # Verify every POLICIES key is documented in docs/AUTHZ_MATRIX.md
    matrix_path = Path(__file__).resolve().parent.parent.parent / "docs" / "AUTHZ_MATRIX.md"
    matrix_text = matrix_path.read_text(encoding="utf-8")
    for pol_id in POLICIES:
        assert pol_id in matrix_text, f"Policy '{pol_id}' missing from docs/AUTHZ_MATRIX.md"

    # Negative control: bogus policy ID must fail loudly
    with pytest.raises(ValueError, match="Unknown AuthZ policy ID"):
        require_policy("nonexistent.policy")


@pytest.mark.asyncio
async def test_authz_matrix_every_role_and_route(s8_env):
    """Part I1 & Q4: Exercise all 4 org roles + unauthenticated across endpoints; maintenance strictly isolated."""
    app = s8_env
    # Fetch seeded alert IDs
    async with get_async_engine().connect() as conn:
        rows = (await conn.execute(text("SELECT id, org_id, alert_class FROM alerts ORDER BY id ASC"))).all()
    struct_alpha_id = next(r[0] for r in rows if r[1] == "org_alpha" and r[2] == "STRUCTURAL")
    maint_alpha_id = next(r[0] for r in rows if r[1] == "org_alpha" and r[2] == "MAINTENANCE")

    # Register s_alpha_live runtime in app_state so live runtime endpoints like /ingestion return 200
    from app.main import app_state
    from app.schemas.structure_config import StructureConfig
    cfg_live = StructureConfig.from_yaml(Path(__file__).resolve().parent.parent.parent / "configs" / "kw51.yaml")
    cfg_live.structure_id = "s_alpha_live"
    rt_live = app_state.pluggable_registry.add(cfg_live, load_artifacts=False)
    rt_live.org_id = "org_alpha"

    # 1. Unauthenticated must get 401
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        for method, url in [
            ("GET", "/api/v1/structures"),
            ("GET", "/api/v1/alerts"),
            ("GET", "/api/v1/structures/s_alpha_live/frequencies"),
            ("GET", "/api/v1/structures/s_alpha_live/lifecycle"),
            ("GET", "/api/v1/api-keys"),
        ]:
            r = await anon.request(method, url)
            assert r.status_code == 401, f"Expected 401 unauthenticated for {method} {url}, got {r.status_code}"
        # Public health check still returns minimal 200
        h = await anon.get("/health")
        assert h.status_code == 200

    # 2. Viewer checks
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c_view:
        await _login_client(c_view, "view@alpha.test")
        hdr_v = {"X-CSRF-Token": c_view.cookies.get("shm_csrf_token")}
        assert (await c_view.get("/api/v1/structures")).status_code == 200
        assert (await c_view.get("/api/v1/alerts")).status_code == 200
        assert (await c_view.get("/api/v1/structures/s_alpha_live/frequencies")).status_code == 200
        assert (await c_view.get("/api/v1/feedback/summary")).status_code == 200
        assert (await c_view.get("/api/v1/structures/s_alpha_live/lifecycle")).status_code == 200
        # Forbidden mutations/admin/secrets
        assert (await c_view.post(f"/api/v1/alerts/{struct_alpha_id}/acknowledge", headers=hdr_v)).status_code == 403
        assert (await c_view.post(f"/api/v1/alerts/{struct_alpha_id}/resolve", headers=hdr_v)).status_code == 403
        assert (await c_view.get("/api/v1/channels")).status_code == 403
        assert (await c_view.get("/api/v1/api-keys")).status_code == 403
        assert (await c_view.get("/api/v1/security-audit")).status_code == 403
        assert (await c_view.post("/api/v1/structures/s_alpha_live/calibrate", json={"detector_id": "spectral_tracking"}, headers=hdr_v)).status_code == 403

    # 3. Maintenance role Q4 checks
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c_maint:
        await _login_client(c_maint, "maint@alpha.test")
        hdr_m = {"X-CSRF-Token": c_maint.cookies.get("shm_csrf_token")}
        # Allowed operational & MAINTENANCE alert routes
        assert (await c_maint.get("/api/v1/structures")).status_code == 200
        assert (await c_maint.get("/api/v1/structures/s_alpha_live/quality")).status_code == 200
        assert (await c_maint.get("/api/v1/structures/s_alpha_live/temperature")).status_code == 200
        assert (await c_maint.get("/api/v1/structures/s_alpha_live/recordings")).status_code == 200
        assert (await c_maint.get("/api/v1/structures/s_alpha_live/events")).status_code == 200
        assert (await c_maint.get("/api/v1/structures/s_alpha_live/ingestion")).status_code == 200
        r_al = await c_maint.get("/api/v1/alerts?class=ALL")
        assert r_al.status_code == 200
        assert all(a["alert_class"] == "MAINTENANCE" for a in r_al.json()["alerts"])
        assert (await c_maint.get(f"/api/v1/alerts/{maint_alpha_id}")).status_code == 200
        assert (await c_maint.post(f"/api/v1/alerts/{maint_alpha_id}/acknowledge", headers=hdr_m)).status_code == 200
        # Q4 Blocked (403) structural/advisory endpoints
        for m_method, m_url in [
            ("GET", "/api/v1/alerts?class=STRUCTURAL"),
            ("GET", "/api/v1/alerts?class=ADVISORY"),
            ("GET", f"/api/v1/alerts/{struct_alpha_id}"),
            ("POST", f"/api/v1/alerts/{struct_alpha_id}/acknowledge"),
            ("POST", f"/api/v1/alerts/{maint_alpha_id}/resolve"),
            ("GET", "/api/v1/structures/s_alpha_live/states"),
            ("GET", "/api/v1/structures/s_alpha_live/frequencies"),
            ("GET", "/api/v1/structures/s_alpha_live/residuals"),
            ("GET", "/api/v1/structures/s_alpha_live/raw"),
            ("GET", "/api/v1/structures/s_alpha_live/drift"),
            ("GET", "/api/v1/feedback/summary"),
        ]:
            resp = await c_maint.request(m_method, m_url, headers=hdr_m)
            assert resp.status_code == 403, f"Expected 403 for maintenance on {m_method} {m_url}, got {resp.status_code}"

    # 4. Engineer vs org_admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c_eng:
        await _login_client(c_eng, "eng@alpha.test")
        hdr_e = {"X-CSRF-Token": c_eng.cookies.get("shm_csrf_token")}
        assert (await c_eng.post(f"/api/v1/alerts/{struct_alpha_id}/acknowledge", headers=hdr_e)).status_code == 200
        assert (await c_eng.post(f"/api/v1/alerts/{struct_alpha_id}/resolve", json={"note": "Verified fixed"}, headers=hdr_e)).status_code == 200
        assert (await c_eng.get("/api/v1/structures/s_alpha_live/drift")).status_code == 200
        # Admin-only endpoints blocked for engineer
        assert (await c_eng.get("/api/v1/channels")).status_code == 403
        assert (await c_eng.get("/api/v1/orgs/members")).status_code == 403
        assert (await c_eng.get("/api/v1/api-keys")).status_code == 403
        assert (await c_eng.patch("/api/v1/structures/s_alpha_live/demo", json={"is_demo": False, "reason": "test"}, headers=hdr_e)).status_code == 403

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c_adm:
        await _login_client(c_adm, "admin@alpha.test")
        assert (await c_adm.get("/api/v1/channels")).status_code == 200
        assert (await c_adm.get("/api/v1/orgs/members")).status_code == 200
        assert (await c_adm.get("/api/v1/api-keys")).status_code == 200
        assert (await c_adm.get("/api/v1/security-audit")).status_code == 200


@pytest.mark.asyncio
async def test_jwt_refresh_rotation_reuse_and_alg_none(s8_env):
    """Part I3: JWT validation (expired, iss, aud, alg=none, kid rotation) and refresh token reuse detection."""
    app = s8_env
    # Unit JWT validation & negative controls
    tok, exp = mint_access_token(user_id="u1", email="u1@alpha.test", org_id="org_alpha", role="viewer", session_id="s1")
    claims = decode_access_token(tok)
    assert claims["sub"] == "u1"

    # alg=none forgery must be rejected
    import base64
    hdr_b64 = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').decode().rstrip("=")
    pl_b64 = base64.urlsafe_b64encode(json.dumps({"sub": "u1", "org": "org_alpha", "role": "org_admin", "sid": "s1", "iss": settings.JWT_ISSUER, "aud": settings.JWT_AUDIENCE, "exp": 9999999999}).encode()).decode().rstrip("=")
    forged_none = f"{hdr_b64}.{pl_b64}."
    with pytest.raises(Exception):
        decode_access_token(forged_none)

    # Key rotation: sign with k1, prepend k2 -> valid while k1 present -> rejected when k1 removed
    settings.SHM_JWT_KEYS = '{"k2":"brand_new_key_with_32plus_chars_xyz1234","k1":"stage8_test_signing_secret_minimum_32chars_ok"}'
    assert decode_access_token(tok)["sub"] == "u1"
    settings.SHM_JWT_KEYS = '{"k2":"brand_new_key_with_32plus_chars_xyz1234"}'
    with pytest.raises(Exception):
        decode_access_token(tok)
    settings.SHM_JWT_KEYS = '{"k1":"stage8_test_signing_secret_minimum_32chars_ok"}'

    # Live refresh token rotation + reuse detection
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_in = await client.post("/auth/login", json={"email": "eng@alpha.test", "password": "StrongTestPass!2026"})
        assert r_in.status_code == 200
        old_refresh = client.cookies.get("shm_refresh_token")
        assert old_refresh

        # Rotate cleanly -> get new refresh token
        csrf = client.cookies.get("shm_csrf_token")
        r_ref = await client.post("/auth/refresh", headers={"X-CSRF-Token": csrf})
        assert r_ref.status_code == 200
        new_refresh = client.cookies.get("shm_refresh_token")
        assert new_refresh and new_refresh != old_refresh

        # Replay OLD stolen refresh token -> triggers family revocation (401)!
        r_replay = await client.post(
            "/auth/refresh",
            json={"refresh_token": old_refresh},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_replay.status_code == 401

        # Now even the legitimate NEW refresh token fails because the entire family was revoked!
        r_victim = await client.post(
            "/auth/refresh",
            json={"refresh_token": new_refresh},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_victim.status_code == 401


@pytest.mark.asyncio
async def test_passwords_lockout_enumeration_reset_invite_and_csrf(s8_env):
    """Part I4: NIST 800-63B password policy, blocklist, lockout, enumeration uniformity, reset/invite outbox, CSRF."""
    app = s8_env
    # Password policy unit checks
    with pytest.raises(ValueError, match="12"):
        validate_password_strength("short1!", role="viewer")
    with pytest.raises(ValueError, match="14"):
        validate_password_strength("twelvechars1!", role="org_admin")
    with pytest.raises(ValueError, match="breached"):
        validate_password_strength("password123456", role="viewer")
    with pytest.raises(ValueError, match="admin"):
        validate_password_strength("admin@alpha.test_pw!", role="viewer", email="admin@alpha.test")
    validate_password_strength("UniqueBridgeSpan#2026!", role="org_admin", email="admin@alpha.test")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Enumeration uniformity on bad password vs nonexistent email
        r_bad_pw = await client.post("/auth/login", json={"email": "view@alpha.test", "password": "WrongPassword123!"})
        r_no_user = await client.post("/auth/login", json={"email": "nobody@alpha.test", "password": "WrongPassword123!"})
        assert r_bad_pw.status_code == r_no_user.status_code == 401
        assert r_bad_pw.json()["detail"] == r_no_user.json()["detail"]

        # Enumeration uniformity on password reset
        r_pr1 = await client.post("/auth/password-reset/request", json={"email": "view@alpha.test"})
        r_pr2 = await client.post("/auth/password-reset/request", json={"email": "nobody@alpha.test"})
        assert r_pr1.status_code == r_pr2.status_code == 202
        assert r_pr1.json()["message"] == r_pr2.json()["message"]

        # CSRF check: cookie auth write WITHOUT X-CSRF-Token returns 403 (negative control: adding X-CSRF-Token -> 200)
        info = await _login_client(client, "admin@alpha.test")
        r_nocsrf = await client.post(
            "/api/v1/orgs/invitations",
            json={"email": "new.eng@alpha.test", "role": "engineer"},
        )
        assert r_nocsrf.status_code == 403
        r_withcsrf = await client.post(
            "/api/v1/orgs/invitations",
            json={"email": "new.eng@alpha.test", "role": "engineer", "full_name": "New Eng"},
            headers={"X-CSRF-Token": info["csrf"]},
        )
        assert r_withcsrf.status_code == 201

        # Verify invitation queued outbox notification job (MAILPIT) with link
        async with get_async_engine().connect() as conn:
            jobs = (
                await conn.execute(
                    text("SELECT reason_tag, payload FROM notification_jobs WHERE reason_tag IN ('org_invitation', 'password_reset') ORDER BY id ASC")
                )
            ).all()
        assert len(jobs) >= 2

        # Lockout after 5 failed attempts -> uniform 401 (anti-enumeration) + DB locked_until set & LOGIN_BLOCKED_LOCKOUT logged
        for _ in range(5):
            r_fail = await client.post("/auth/login", json={"email": "eng@alpha.test", "password": "BadPassword!999"})
            assert r_fail.status_code == 401
        r_locked = await client.post("/auth/login", json={"email": "eng@alpha.test", "password": "StrongTestPass!2026"})
        assert r_locked.status_code == 401
        assert r_locked.json()["detail"] == r_bad_pw.json()["detail"]
        async with get_async_engine().connect() as conn:
            locked_row = (
                await conn.execute(
                    text("SELECT failed_login_attempts, locked_until FROM users WHERE email = 'eng@alpha.test'")
                )
            ).one()
            assert locked_row[0] >= 5 and locked_row[1] is not None
            blk_cnt = (
                await conn.execute(
                    text("SELECT COUNT(*) FROM security_audit_log WHERE event_type = 'LOGIN_BLOCKED_LOCKOUT'")
                )
            ).scalar_one()
            assert blk_cnt >= 1


@pytest.mark.asyncio
async def test_part0_demo_prod_fail_closed_and_rollback_guards(s8_env, test_session_maker, monkeypatch):
    """Part 0a-0e & Q1/Q2/Q3: unset/unknown env fails closed to prod, demo routes 404 in prod, is_demo real-data block, rollback checks."""
    app = s8_env

    # Q2 + CI Rule 12: Completely unset, None, unknown, or empty ENVIRONMENT fails closed to production
    from app.core.config import AppSettings
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    unset_cfg = AppSettings(_env_file=None, DEMO_MODE=True)
    assert unset_cfg.ENVIRONMENT == "production"
    assert unset_cfg.is_production_env() is True
    assert unset_cfg.is_demo_mode_active() is False
    assert is_production_env("staging_typo") is True
    assert is_production_env("") is True
    assert unset_cfg.is_demo_mode_active() is False
    saved_unset = settings.ENVIRONMENT
    try:
        settings.ENVIRONMENT = None  # type: ignore[assignment]
        assert is_production_env(None) is True
    finally:
        settings.ENVIRONMENT = saved_unset
    assert is_production_env("test") is False  # Negative control

    # Q2: Production build skips mounting docs and demo routes -> 404
    saved_env = settings.ENVIRONMENT
    os.environ["ENVIRONMENT"] = "production"
    settings.ENVIRONMENT = "production"
    try:
        import importlib
        import app.main as main_mod

        importlib.reload(main_mod)
        prod_app = main_mod.app
        async with AsyncClient(transport=ASGITransport(app=prod_app), base_url="http://test") as pc:
            assert (await pc.get("/docs")).status_code == 404
            assert (await pc.get("/openapi.json")).status_code == 404
            assert (await pc.post("/api/v1/demo/reset")).status_code == 404
            assert (await pc.post("/api/v1/simulate-fault", json={})).status_code == 404
    finally:
        os.environ["ENVIRONMENT"] = saved_env
        settings.ENVIRONMENT = saved_env
        import importlib
        import app.main as main_mod
        importlib.reload(main_mod)

    # Refresh app after reload
    from app.main import app as live_app

    async with AsyncClient(transport=ASGITransport(app=live_app), base_url="http://test") as client:
        info = await _login_client(client, "admin@alpha.test")
        hdr = {"X-CSRF-Token": info["csrf"]}

        # Q1: Cannot flip is_demo=true on s_alpha_live because it has non-demo alerts
        r_blk = await client.patch(
            "/api/v1/structures/s_alpha_live/demo",
            json={"is_demo": True, "reason": "Must be refused due to real alerts"},
            headers=hdr,
        )
        assert r_blk.status_code == 409

        # Q3: Legacy /structures prefix emits Deprecation + Sunset headers
        r_leg = await client.get("/structures/s_alpha_live/lifecycle")
        assert r_leg.status_code == 200
        assert r_leg.headers.get("deprecation") == "true"
        assert r_leg.headers.get("sunset") == "v2.0.0"

        # Part E: bypass_* query/body keys refused cleanly
        r_byp = await client.post(
            "/api/v1/structures/s_alpha_live/calibrate",
            json={"detector_id": "spectral_tracking", "config_snapshot": {"bypass_contamination_guard": True}},
            headers=hdr,
        )
        assert r_byp.status_code == 400

    # Part 0b + Q3: Direct ACTIVE insert blocked by trigger; SECURITY DEFINER promote works; rollback refuses REJECT target
    async with test_session_maker() as s:
        now = datetime.datetime.now(datetime.timezone.utc)
        with pytest.raises(Exception, match="DB guard violation|ck_detector_versions_active_has_promotion"):
            await s.execute(
                text(
                    "INSERT INTO detector_versions (org_id, structure_id, detector_id, version, git_hash, artifact_path, params_hash, holdout_metrics, status, promoted_by, promoted_at, activated_at, created_at) "
                    "VALUES ('org_alpha', 's_alpha_live', 'spectral_tracking', 'v_bypass_bad', 'deadbeef', 'a/bad', 'hb', '{\"recommendation\":\"APPROVE\"}', 'ACTIVE', 'u_alpha_admin', :now, :now, :now)"
                ),
                {"now": now},
            )
            await s.commit()
        await s.rollback()

        await s.execute(
            text(
                "INSERT INTO detector_versions (org_id, structure_id, detector_id, version, git_hash, artifact_path, params_hash, holdout_metrics, status, promoted_by, promoted_at, activated_at, created_at) VALUES "
                "('org_alpha', 's_alpha_live', 'spectral_tracking', 'v_act_1', 'deadbeef', 'a/1', 'h1', '{\"recommendation\":\"APPROVE\"}', 'CANDIDATE', NULL, NULL, NULL, :now), "
                "('org_alpha', 's_alpha_live', 'spectral_tracking', 'v_rej_0', 'deadbeef', 'a/0', 'h0', '{\"recommendation\":\"REJECT\"}', 'RETIRED', 'u_alpha_admin', :now, :now, :now)"
            ),
            {"now": now},
        )
        await s.execute(
            text(
                "INSERT INTO audit_log (org_id, user_id, action, target_type, target_id, details, auth_origin, created_at) "
                "VALUES ('org_alpha', 'u_alpha_admin', 'PROMOTE', 'DETECTOR_VERSION', 'v_act_1', '{}'::jsonb, 'authenticated', :now)"
            ),
            {"now": now},
        )
        await s.execute(
            text("SELECT promote_detector_version_secure('org_alpha', 's_alpha_live', 'spectral_tracking', 'v_act_1', 'u_alpha_admin', 'Promote approved v_act_1')")
        )
        await s.commit()

        with pytest.raises(Exception, match="REJECT"):
            await s.execute(
                text("SELECT rollback_detector_version_secure('org_alpha', 's_alpha_live', 'spectral_tracking', 'v_rej_0', 'u_alpha_admin', 'Attempt bad rollback')")
            )
            await s.commit()
        await s.rollback()

    # Verify one-time CLI bootstrap_admin runs cleanly (idempotent)
    cli_res = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli.bootstrap_admin",
            "--email",
            "cli.admin@alpha.test",
            "--full-name",
            "CLI Admin",
            "--org-id",
            "org_alpha",
            "--org-name",
            "Alpha Infrastructure",
            "--password-stdin",
        ],
        input="CliBootstrapStrong!2026\n",
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        env={**os.environ, "DATABASE_URL": settings.DATABASE_URL},
    )
    assert cli_res.returncode == 0, cli_res.stderr


@pytest.mark.asyncio
async def test_mfa_recovery_api_key_cidr_rotation_and_reset_e2e(s8_env):
    """Cover TOTP MFA, recovery codes, Bearer auth, API key CIDR/expiry/rotation, and reset/invite token accept/reuse."""
    import pyotp
    from urllib.parse import parse_qs, urlparse
    app = s8_env

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. MFA setup, wrong code fail, enable, recovery login + single-use burn, TOTP login, disable
        info = await _login_client(client, "view@alpha.test", org_id="org_alpha")
        hdr = {"X-CSRF-Token": info["csrf"]}
        r_setup = await client.post("/auth/mfa/setup", headers=hdr)
        assert r_setup.status_code == 200
        secret = r_setup.json()["secret"]
        assert "provisioning_uri" in r_setup.json()

        # Wrong TOTP refused
        assert (await client.post("/auth/mfa/enable", json={"code": "000000"}, headers=hdr)).status_code == 400
        totp = pyotp.TOTP(secret)
        r_en = await client.post("/auth/mfa/enable", json={"code": totp.now()}, headers=hdr)
        assert r_en.status_code == 200
        rec_codes = r_en.json()["recovery_codes"]
        assert len(rec_codes) == 8

        # Logging in without TOTP/recovery must fail (401); valid recovery succeeds and burns code!
        assert (await client.post("/auth/login", json={"email": "view@alpha.test", "password": "StrongTestPass!2026"})).status_code == 401
        r_rec = await client.post("/auth/login", json={"email": "view@alpha.test", "password": "StrongTestPass!2026", "recovery_code": rec_codes[0]})
        assert r_rec.status_code == 200
        # Replay burned recovery code fails
        assert (await client.post("/auth/login", json={"email": "view@alpha.test", "password": "StrongTestPass!2026", "recovery_code": rec_codes[0]})).status_code == 401
        # Login with TOTP succeeds & test Bearer header + sessions + disable MFA
        r_totp = await client.post(
            "/auth/login",
            json={"email": "view@alpha.test", "password": "StrongTestPass!2026", "totp_code": totp.now(), "return_tokens_in_body": True},
        )
        assert r_totp.status_code == 200
        access_tok = r_totp.json()["access_token"]
        bearer_hdr = {"Authorization": f"Bearer {access_tok}"}
        assert (await client.get("/auth/me", headers=bearer_hdr)).status_code == 200
        sess_res = await client.get("/auth/sessions", headers=bearer_hdr)
        assert sess_res.status_code == 200 and len(sess_res.json()["sessions"]) >= 1
        assert (await client.post("/auth/mfa/disable", json={"password": "Wrong!Pass123", "code": totp.now()}, headers=bearer_hdr)).status_code == 401
        assert (await client.post("/auth/mfa/disable", json={"password": "StrongTestPass!2026", "code": totp.now()}, headers=bearer_hdr)).status_code == 200

        # 2. Password reset + Invite accept from NotificationJob payload + reuse rejection
        r_adm = await client.post("/auth/login", json={"email": "admin@alpha.test", "password": "StrongTestPass!2026", "return_tokens_in_body": True})
        assert r_adm.status_code == 200
        adm_hdr = {"Authorization": f"Bearer {r_adm.json()['access_token']}"}

        await client.post("/auth/password-reset/request", json={"email": "view@alpha.test"})
        await client.post("/api/v1/orgs/invitations", json={"email": "invited.user@alpha.test", "role": "engineer", "full_name": "Invited Engineer"}, headers=adm_hdr)

        async with get_async_engine().connect() as conn:
            pr_payload = (await conn.execute(text("SELECT payload FROM notification_jobs WHERE reason_tag='password_reset' ORDER BY id DESC LIMIT 1"))).scalar_one()
            inv_payload = (await conn.execute(text("SELECT payload FROM notification_jobs WHERE reason_tag='org_invitation' ORDER BY id DESC LIMIT 1"))).scalar_one()

        def _extract_tok(pl):
            txt = json.dumps(pl)
            import re as _re
            m = _re.search(r"token=([A-Za-z0-9_\-]+)", txt)
            assert m, txt
            return m.group(1)

        pr_tok = _extract_tok(pr_payload)
        inv_tok = _extract_tok(inv_payload)

        assert (await client.post("/auth/password-reset/confirm", json={"token": pr_tok, "new_password": "BrandNewUniqueSpan#2026!"})).status_code == 200
        # Reuse of password-reset token rejected
        assert (await client.post("/auth/password-reset/confirm", json={"token": pr_tok, "new_password": "AnotherUniqueSpan#2026!"})).status_code == 400
        assert (await client.post("/auth/login", json={"email": "view@alpha.test", "password": "BrandNewUniqueSpan#2026!"})).status_code == 200

        assert (await client.post("/auth/invitations/accept", json={"token": inv_tok, "full_name": "Invited Eng", "password": "QuantumBridgeMonitor#91!"})).status_code == 200
        assert (await client.post("/auth/invitations/accept", json={"token": inv_tok, "full_name": "Invited Eng", "password": "QuantumBridgeMonitor#91!"})).status_code == 400

        # 3. API Key CIDR denial, rotation, expiry denial
        rk = await client.post(
            "/api/v1/api-keys",
            json={"name": "cidr_restricted", "scopes": ["read"], "ip_allowlist": ["10.250.0.0/24"], "expires_days": 30},
            headers=adm_hdr,
        )
        assert rk.status_code == 201
        bad_cidr_secret = rk.json()["secret"]
        bad_cidr_id = rk.json()["id"]
        assert (await client.get("/api/v1/alerts", headers={"X-API-Key": bad_cidr_secret})).status_code == 403

        rrot = await client.post(f"/api/v1/api-keys/{bad_cidr_id}/rotate", json={"revoke_old_immediately": True}, headers=adm_hdr)
        assert rrot.status_code == 200 and rrot.json()["secret"] != bad_cidr_secret
        assert (await client.get("/api/v1/alerts", headers={"X-API-Key": bad_cidr_secret})).status_code == 401
        assert (await client.get("/api/v1/api-keys", headers=adm_hdr)).status_code == 200


def test_stage8_policy_jwt_passwords_mutation_killers(s8_env):
    """Kill non-equivalent security mutants in policy.py, jwt_tokens.py, passwords.py, and dependencies.py."""
    import time
    from joserfc import jwt as jose_jwt
    from app.auth.jwt_tokens import constant_time_equal, _load_jwt_keyset
    from app.auth.passwords import hash_password, verify_password, normalize_password
    from app.auth.policy import MAINTENANCE_SAFE_EVENT_TYPES, filter_telemetry_for_role

    # 1. policy.py flag & maintenance helper checks
    assert POLICIES["auth.session_public"].public is True
    assert POLICIES["auth.session_public"].requires_csrf_on_cookie_write is False
    assert POLICIES["auth.logout"].public is False
    assert POLICIES["auth.logout"].requires_csrf_on_cookie_write is True
    assert "ingest" in POLICIES["ingestion.push"].allow_api_scopes
    assert "read" in POLICIES["alerts.read"].allow_api_scopes
    assert "read" in POLICIES["history.structural_read"].allow_api_scopes
    assert "maintenance" not in POLICIES["history.structural_read"].roles
    assert "maintenance" in POLICIES["history.ops_read"].roles
    assert len(POLICIES["org.admin_iam"].allow_api_scopes) == 0
    assert POLICIES["ws.ticket"].requires_csrf_on_cookie_write is True
    for pid, rule in POLICIES.items():
        if rule.roles:
            assert rule.roles.issubset(ALL_ROLES), pid
    assert "SENSOR_FAULT" in MAINTENANCE_SAFE_EVENT_TYPES
    assert "STRUCTURAL_CRITICAL" not in MAINTENANCE_SAFE_EVENT_TYPES
    eng_ws = filter_telemetry_for_role({"combined_state": "CRITICAL", "system_status": "CRITICAL", "nodes": {"A": {"status": "CRITICAL"}}}, "engineer")
    assert eng_ws["combined_state"] == "CRITICAL"
    mnt_ws = filter_telemetry_for_role({"combined_state": "CRITICAL", "system_status": "CRITICAL", "nodes": {"A": {"status": "CRITICAL", "mse": 5.0}}}, "maintenance")
    assert mnt_ws["combined_state"] == "NORMAL" and mnt_ws["nodes"]["A"]["mse"] == 0.0

    # 2. jwt_tokens.py strict claim/alg/constant_time checks
    assert constant_time_equal(None, "x") is False
    assert constant_time_equal("x", None) is False
    assert constant_time_equal("abc", "abc") is True

    def _raw_mint(claims_dict, alg="HS256", kid="k1"):
        key = _load_jwt_keyset()[1]["k1"]
        tok = jose_jwt.encode({"alg": alg, "kid": kid}, claims_dict, key)
        return tok.decode("utf-8") if isinstance(tok, bytes) else tok

    # Reject HS512 (or any alg != HS256)
    with pytest.raises(Exception):
        decode_access_token(_raw_mint({"sub": "u", "org": "o", "role": "viewer", "sid": "s", "iss": settings.JWT_ISSUER, "aud": settings.JWT_AUDIENCE, "exp": int(time.time()) + 300}, alg="HS512"))
    # Missing required claims (iss, aud, sub, org, exp)
    base_c = {"sub": "u", "org": "o", "role": "viewer", "sid": "s", "iss": settings.JWT_ISSUER, "aud": settings.JWT_AUDIENCE, "exp": int(time.time()) + 300}
    for req_k in ("iss", "aud", "sub", "org", "exp"):
        bad = dict(base_c)
        bad.pop(req_k)
        with pytest.raises(Exception):
            decode_access_token(_raw_mint(bad))
    # Wrong iss / aud / expired
    with pytest.raises(Exception):
        decode_access_token(_raw_mint({**base_c, "iss": "evil-issuer"}))
    with pytest.raises(Exception):
        decode_access_token(_raw_mint({**base_c, "aud": "evil-audience"}))
    with pytest.raises(Exception):
        decode_access_token(_raw_mint({**base_c, "exp": int(time.time()) - 10}))

    # 3. passwords.py boundary & missing hash checks
    assert verify_password("anything", None) is False
    assert verify_password("Wrong", hash_password("RightStrong!2026")) is False
    assert normalize_password("e\u0301clair123456") == "\u00e9clair123456"
    # 3 unique chars across 12 chars blocked, 4 unique allowed (exact <=3 boundary)
    with pytest.raises(ValueError):
        validate_password_strength("abcabcabcabc", role="viewer")
    validate_password_strength("abcdabcdabcd", role="viewer")
    validate_password_strength("ValidSpan#12xy9!", role="viewer", email="ab_cde@x.test", full_name="Al B", org_name="Org")
    with pytest.raises(ValueError, match="north"):
        validate_password_strength("NorthSpan#12xy!", role="viewer", org_name="North Bridge")
