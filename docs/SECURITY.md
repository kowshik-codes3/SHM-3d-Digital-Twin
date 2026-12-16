# StructureIQ Security Architecture & Threat Model (`docs/SECURITY.md`)

**Stage:** Stage 8 — Users, Roles, Tenant Isolation & API Keys  
**Last Updated:** 2026-12-15  

---

## 1. System Trust Boundaries

```
  [Browser Dashboard]         [Edge DAQ / Gateway]         [MQTT Sensor]
   HttpOnly JWT + CSRF         X-API-Key (ingest)           Mosquitto ACL
          |                             |                  shm/<sid>/raw ONLY
          v                             v                         |
  +----------------------------------------------------------------------+
  | FastAPI Edge: CORS allowlist + SecurityHeaders + MaxBodySize (25 MiB)  |
  | Route AuthZ: 1) Authenticate (401) -> 2) Org Membership (403)        |
  |              3) Role / Scope Policy (403) -> 4) Org-Scoped Lookup 404|
  +----------------------------------------------------------------------+
          |
          v  (shm_app: NOSUPERUSER NOBYPASSRLS + SET LOCAL app.current_org_id)
  +----------------------------------------------------------------------+
  | PostgreSQL 16 + TimescaleDB 2.14.2:                                  |
  | - FORCE ROW LEVEL SECURITY on all 23 relational tenant tables         |
  | - security_barrier=true `_tenant_v` views + mandatory org_id on      |
  |   compressed hypertables & continuous aggregates                     |
  | - Append-only triggers on alert_history, audit_log, security_audit_log|
  | - SECURITY DEFINER functions for promote/rollback & token lookup      |
  +----------------------------------------------------------------------+
```

---

## 2. Threat Model & Mitigations

| Threat / Attack Vector | Mitigation Implemented | Verification Test |
|---|---|---|
| Unauthenticated API / WS access | All non-public HTTP routes enforce `require_policy(...)`; WS requires single-use 30s `ws_ticket` (JWT in URL rejected 4401). | `test_authz_matrix`, `test_ws_security` |
| Privilege escalation (`viewer` / `maintenance`) | Strict RBAC policy per route; `maintenance` receives `403` on structural alerts/history/drift/lifecycle and stripped WS payloads (`nodes`, `combined_state`). | `test_maintenance_role_isolation` |
| Cross-tenant IDOR / pooled session leak | Org-scoped repository filters + `FORCE ROW LEVEL SECURITY` driven by `SET LOCAL app.current_org_id` + `after_begin` rebind + uniform `404` on other-org IDs. | `test_tenant_isolation_and_rls_negative_control` |
| TimescaleDB compressed hypertable / cagg leak | Empirical check confirmed TimescaleDB 2.14.2 blocks native `ENABLE ROW LEVEL SECURITY` on compressed hypertables/caggs; mitigated via `security_barrier=true` `_tenant_v` views, `REVOKE SELECT` on raw caggs from `shm_app`, and mandatory `WHERE org_id = :org_id`. | `test_timescaledb_tenant_isolation` |
| Two-step DB model promotion bypass | `shm_app` lacks `UPDATE` privilege on `detector_versions.status` and `audit_log`; triggers reject manual `AuditLog` + direct `UPDATE` unless `app.promotion_via_secdef='on'` set inside `promote_detector_version_secure` (`SECURITY DEFINER`, `search_path = pg_catalog, public`, non-`REJECT`). | `test_db_guard_hardening` |
| JWT tampering / `alg=none` / key rotation | `joserfc` enforces `HS256` explicitly, validates `iss`/`aud`/`kid`/`exp`, checks `RefreshToken.revoked_at`. | `test_jwt_and_refresh_security` |
| Refresh token theft / replay | Refresh tokens stored SHA-256 hashed; rotation revokes old token immediately; reuse of an already-rotated token revokes the entire `family_id`. | `test_jwt_and_refresh_security` |
| Credential stuffing / password guessing | Argon2id (`time_cost=3, memory_cost=65536`), constant-time dummy verification on missing email, NIST 800-63B length/context/blocklist checks, sliding-window lockout (`5 failures -> 15 min`), uniform response text. | `test_password_lockout_and_enumeration` |
| CSRF on cookie sessions | `shm_csrf_token` readable cookie matched via constant-time compare against `X-CSRF-Token` on all mutating cookie requests (`SameSite=Lax`, `HttpOnly` auth cookies). | `test_csrf_protection` |
| SSRF / webhook abuse / secret exfil | Channel URLs/secrets encrypted with `MultiFernet` or stored as `env:` references, SSRF IP pinning + redirect revalidation + Slack host allowlist, secret redaction in logs/responses. | `test_stage7_channels` |
| MQTT spoofing / cross-structure inject | Mosquitto `allow_anonymous false`, `mosquitto_passwd` hashes in `pwfile`, per-structure `acl_file` restricting gateways strictly to `shm/<structure_id>/raw`. | `test_mosquitto_acl_isolation` |
| Production exposure of demo/docs | Unknown `ENVIRONMENT` fails closed to `production`; OpenAPI (`/docs`, `/redoc`, `/openapi.json`) and demo fault/reset routes are unmounted (`404`). | `test_part0_demo_and_prod_fail_closed` |

---

## 3. Known Limitations & Out-of-Scope Items

1. **TLS Termination & WAF**: Local Compose development runs plain HTTP/WS (`localhost:8000` / `:5173`); production deployment MUST terminate TLS 1.3 at a reverse proxy (Caddy/NGINX/ALB) with `ENVIRONMENT=production` so `Secure` cookies and HSTS take effect.
2. **Distributed Rate Limiting**: In-memory sliding-window rate limiter applies per worker process; multi-worker production deployments require Redis-backed counters.
3. **Database Encryption at Rest & KMS**: PostgreSQL volume encryption and automated envelope-key KMS rotation rely on infrastructure/cloud provider configuration (`SHM_SECRETS_KEYS` / `SHM_JWT_KEYS` support zero-downtime multi-key rotation).
4. **In-App / Backend SMS & Hardware HSM**: Twilio SMS remains an unimplemented abstract stub (`SMSChannel`), and JWT/Fernet keys reside in process environment variables rather than a hardware HSM.
