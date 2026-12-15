# StructureIQ Authentication, Authorization & Tenant Isolation Policy (`docs/AUTH_POLICY.md`)

**Stage:** Stage 8 — Users, Roles, Tenant Isolation & API Keys  
**Status:** Pre-Registered Criteria (Committed BEFORE Stage 8 implementation and test runs)  
**Compliance Standard:** NIST SP 800-63B (Password Length & Blocklist), OWASP ASVS v4 (Session, CSRF, Access Control), PostgreSQL Row-Level Security Defence-in-Depth.

---

## 1. Environment Modes & Fail-Closed Production Behaviour (Q1 & Q2)

- **`ENVIRONMENT` Resolution:** Allowed explicit non-production values are strictly `{"development", "dev", "staging", "test", "testing"}` (case-insensitive). **Any unknown or unrecognized `ENVIRONMENT` string fails closed to `production` semantics** (`is_production_env() -> True`).
- **Demo Mode (`is_demo` & `DEMO_MODE`):**
  - Demo structural simulation/alerting is active **only** when BOTH `DEMO_MODE=true` AND `not is_production_env()` AND target `Structure.is_demo == True` (seeded true for `bridge_demo`, `bridge_demo_01`, `building_demo`; `kw51` and `kw51_lifecycle` remain `is_demo=False`, `NO_VALID_CALIBRATION`).
  - Demo-generated structural alerts carry `source_mode="demo"`, `IN_APP` delivery only (never SMTP/Slack/Webhook), and explicit `DEMO` badges across API payloads and UI screens.
  - Flipping `Structure.is_demo` requires `org_admin` authentication and writes an immutable `AuditLog` (`STRUCTURE_DEMO_FLAG_CHANGED`). Any structure having non-demo recordings, raw chunks, live/replay alerts, or calibrated detector versions **cannot** be changed to `is_demo=true`.
- **Production Route & Docs Restriction:**
  - Demo endpoints (`/api/v1/demo/reset`, `/api/v1/alerts/demo-reset`, `/api/v1/simulate-fault`, `/api/v1/reset-faults`, `/api/v1/structures/{id}/simulate-fault`, `/api/v1/structures/{id}/reset-faults`) and OpenAPI/Swagger/Redoc (`/openapi.json`, `/docs`, `/docs/oauth2-redirect`, `/redoc`) are **not mounted in production** (return `404 Not Found`). Outside production, demo routes require `org_admin` + `DEMO_MODE=true`.

## 2. Password & Hashing Policy (Q7)

- **Hashing Library & Parameters:** `argon2-cffi==23.1.0` (`argon2-cffi-bindings==21.2.0`), algorithm `Argon2id` (`Type.ID`), `time_cost=3`, `memory_cost=65536` (64 MiB), `parallelism=4`, `hash_len=32`, `salt_len=16`.
- **NIST SP 800-63B Length & Context Policy:**
  - Minimum length: **12 characters** (standard roles) and **14 characters** for `org_admin`; maximum **128 characters**; Unicode NFC normalized; no arbitrary composition rules.
  - Rejects any sequential/single-char repetition (`>= 6` identical chars) and context tokens (user email local-part, full name tokens, active org ID/name, `"structureiq"`, `"digitaltwin"`, `"kw51"`).
- **Offline Breached / Common Password Blocklist:**
  - Bundled at `backend/app/auth/common_passwords.txt` (zero runtime external calls).
  - **Source & Licence:** Curated subset of universally breached passwords adapted from **OWASP SecLists (`danielmiessler/SecLists` common passwords, MIT License)** plus NCSC top common patterns and domain-specific dictionary terms.

## 3. Sessions, JWT, Refresh Rotation, CSRF, Invites & MFA

- **Access Tokens:** Short-lived JWT signed via `joserfc==1.7.4` with `kid` keyset from `SHM_JWT_KEYS` (`HS256` default in dev/test; rotatable JSON key map in prod). Strictly checks `iss="structureiq-api"`, `aud="structureiq-dashboard"`, rejects `alg="none"`, `exp <= now` (TTL = **900 s / 15 min**). Stored in `HttpOnly; SameSite=Lax` (`Secure` in prod) cookie `shm_access_token` (or explicit `Authorization: Bearer` header for non-browser API automation — **never `localStorage`**).
- **Refresh Tokens & Reuse Detection:** Random 48-byte URL-safe opaque secret (`secrets.token_urlsafe(48)`), stored SHA-256 hashed in `refresh_tokens` with `family_id`, `expires_at` (**7 days / 604,800 s**), rotated single-use on `/auth/refresh`. Any reuse of a previously rotated or revoked token **immediately revokes the entire `family_id`** and writes a `REFRESH_TOKEN_REUSE_DETECTED` security audit event.
- **CSRF Protection:** Double-submit CSRF cookie (`shm_csrf_token`, non-HttpOnly) matched identically against `X-CSRF-Token` header (constant-time `hmac.compare_digest`) on all cookie-authenticated unsafe mutations (`POST`, `PUT`, `PATCH`, `DELETE`). Exempt only for pure `X-API-Key` machine ingestion calls or non-cookie login/reset/accept endpoints.
- **Account Lockout & Anti-Enumeration:** `5` consecutive failed login attempts lock the account for **15 minutes** (`locked_until`). Unknown email vs wrong password vs locked account return uniform HTTP status (`401`) and uniform message, running dummy Argon2id verification on missing accounts to equalize timing.
- **Invitations & Password Resets:** Random 32-byte tokens stored SHA-256 hashed in `auth_action_tokens`, single-use (`used_at`), TTL **48 hours** (`INVITE`) / **1 hour** (`PASSWORD_RESET`), dispatched via Stage 7 `NotificationWorker` outbox.
- **TOTP MFA (`pyotp==2.9.0`):** Optional per user, enforceable per org (`orgs.require_admin_mfa=true` forces MFA for `org_admin`). Secret encrypted at rest via Stage 7 `MultiFernet` (`cryptography==46.0.1`); `8` single-use SHA-256 hashed recovery codes stored in `user_recovery_codes`.

## 4. Request Check Order, Tenant Isolation (RLS) & TimescaleDB 2.14.2 Verification (Q5 & Q6)

- **Mandatory Check Order (Q6):** Every protected endpoint executes:
  1. **Authenticate** (`401 Unauthorized` if missing/invalid/expired/revoked session or key)
  2. **Membership in requested/active org** (`403 Forbidden` if user lacks membership in target org)
  3. **Route Role Policy Check** (`403 Forbidden` if role lacks policy grant in `AUTHZ_MATRIX.md`)
  4. **Org-Scoped Lookup** (`404 Not Found` with uniform body and comparable query shape for missing vs cross-tenant object IDs; collection endpoints filter silently to active `org_id`).
- **Database Role & Governance Hardening (`008_stage8_auth_rls_hardening.py`):**
  - Runtime SQLAlchemy pool connects as non-superuser `shm_app` (`NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`). `shm_admin` owns DDL, Alembic migrations, and `SECURITY DEFINER` functions (`promote_detector_version_secure`, `rollback_detector_version_secure`) with fixed `SET search_path = pg_catalog, public` and explicit caller `org_id` + non-`REJECT` verdict + non-`SUPERSEDED` validation.
  - `shm_app` has no `UPDATE` privilege on `detector_versions.status` and no `UPDATE`/`DELETE` on `audit_log`, `alert_history`, or `security_audit_log` (additionally enforced via append-only DB triggers).
  - **PostgreSQL `FORCE ROW LEVEL SECURITY`:** Enabled on all 27 relational tenant tables (`alerts`, `alert_history`, `structure_configs`, `structures`, `sensors`, `detector_versions`, `calibration_jobs`, `user_exclusions`, `recordings`, `events`, `audit_log`, `maintenance_windows`, `contacts`, `channel_configs`, `notification_rules`, `digest_runs`, `notification_jobs`, `notification_attempts`, `false_alarm_feedback`, `users`, `org_memberships`, `refresh_tokens`, `auth_action_tokens`, `user_recovery_codes`, `ws_tickets`, `api_keys`, `security_audit_log`), driven per DB transaction via `SET LOCAL app.current_org_id = '<org_id>'`.
  - **TimescaleDB 2.14.2 Empirical Finding (Compressed Hypertables & Continuous Aggregates):** Tested directly against `timescale/timescaledb:2.14.2-pg16`: `ALTER TABLE ... ENABLE ROW LEVEL SECURITY` fails on all 6 compressed hypertables (`operation not supported on hypertables that have compression enabled`) and on all 9 continuous aggregates (`cannot be performed on relation`). Defence-in-depth for those 15 Timescale objects is enforced by: (a) DB `WITH (security_barrier = true)` views (`<rel>_tenant_v`) filtering `org_id = NULLIF(current_setting('app.current_org_id', true), '')` with direct `SELECT` revoked from `shm_app`, plus (b) mandatory `org_id` predicates on all repository and continuous aggregate queries, verified by cross-tenant isolation tests.

## 5. WebSockets, API Keys, MQTT ACLs & Deprecation Policy (Q3 & Part D)

- **WebSockets:** Single-use ticket (`POST /api/v1/ws-ticket`, TTL **30 s**, SHA-256 hashed in `ws_tickets`, bound to `user_id`, `org_id`, `role`, `structure_id`). Maximum **5** active WS connections per user; server re-validates session revocation every `10 s`. `maintenance` role receives filtered WS telemetry omitting structural defect node colors, spectral frequencies, residuals, and structural scores.
- **API Keys:** Prefix `shmk_` (`12`-char indexed prefix + 32-byte secret), SHA-256 hashed at rest, shown once on creation, scoped to `(org_id, optional structure_id, scopes=['ingest'|'read'], optional CIDR ip_allowlist)`, rotatable (`24 h` default overlap or immediate revoke), separate principal from human sessions.
- **MQTT ACL (`mosquitto/`):** `allow_anonymous false`; per-structure gateway credentials in `pwfile` and topic ACLs restricting each client strictly to `shm/<structure_id>/raw|meta|status`.
- **Legacy Lifecycle Prefix Deprecation (Q3):** Canonical prefix `/api/v1/structures/...`; legacy un-prefixed `/structures/...` logs warning `LEGACY_LIFECYCLE_PREFIX_USED`, emits `Deprecation: true`, and has target removal release **`v2.0.0`**.
- **Rollback Preconditions (Q3):** Target version must belong to caller org, be non-`REJECT`, not marked `SUPERSEDED` (`holdout_metrics.status`), have previously been promoted (`promoted_at IS NOT NULL`), and have matching channel/axis metadata against the active structure config.

## 6. Dependencies Pinned for Stage 8 (Q7)

- Runtime (`backend/requirements.txt`): `argon2-cffi==23.1.0`, `argon2-cffi-bindings==21.2.0`, `cryptography==46.0.1`, `joserfc==1.7.4`, `pyotp==2.9.0`.
- Dev / Security (`backend/requirements-dev.txt`): `pytest==8.3.4`, `pytest-asyncio==1.3.0`, `pytest-cov==7.1.0`, `bandit==1.8.3`, `pip-audit==2.9.0`.
