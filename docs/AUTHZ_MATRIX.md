# StructureIQ Authorization Matrix (`docs/AUTHZ_MATRIX.md`)

**Stage:** Stage 8 — Users, Roles, Tenant Isolation & API Keys  
**Status:** Pre-Registered Policy Matrix (Committed BEFORE Stage 8 implementation and tests)  
**Machine Enforcement:** Every registered FastAPI route (excluding non-mounted prod docs/demo routes) MUST appear in this matrix and carry an explicit FastAPI security dependency checked by `test_route_registry_authz_matrix_parity`.

## Role Definitions
- **`org_admin`**: Full organization control (users, roles, memberships, org settings/MFA/retention, structures create/delete/`is_demo`, API keys, notification channels & test-send, demo fault injection in non-prod, security audit viewer, all engineer capabilities).
- **`engineer`**: Structure start/stop/sensors/CAD model upload, structural/advisory/maintenance alerts ack/bulk-ack/resolve/false-alarm/reopen, notification rules/contacts, maintenance windows, calibration jobs, user exclusions, promote/rollback (with reason & valid verdict), full history/drift/frequency/residual read.
- **`maintenance`**: Read structures, quality events, sensor health, ingestion health, recordings metadata, temperatures, non-structural events (`SENSOR_FAULT`, `LOW_CONFIDENCE`, `SOURCE_DOWN`, `DB_DEGRADED`, `GAP`, `TRANSIENT_LOAD`), maintenance windows/rules view, `MAINTENANCE` alerts list/detail, and **acknowledge `MAINTENANCE` alerts ONLY** (`403` on structural/advisory alerts, resolve/false-alarm/reopen, states, frequencies, residuals, raw, drift). WebSocket streams strip structural defect-node colors & structural detector scores for `maintenance`.
- **`viewer`**: Read-only non-secret tenant visibility across structures, alerts inbox/detail/stats, notifications delivery metadata, feedback summary, history reads, and lifecycle/versions/drift reports (`403` on all writes, secrets, fault injection, test-send, approvals).
- **`api_key:ingest`**: Ingestion push (`POST /api/v1/structures/{id}/frames`, `telemetry`) scoped to `org_id` + optional `structure_id` + optional IP allowlist.
- **`api_key:read`**: Read-only structure/history/alerts GET routes scoped to `org_id` + optional `structure_id` + optional IP allowlist.
- **`public` / `token`**: Unauthenticated liveness (`/health`), single-purpose signed unsubscribe links (`/api/v1/contacts/unsubscribe`), and rate-limited auth entrypoints (`/auth/login`, `/auth/refresh`, `/auth/password-reset/*`, `/auth/invitations/accept`).

---

## Canonical Route x Role Matrix (`89` Existing + `23` Stage 8 = `112` Routes)

| Method & Path | Policy ID | Public / Auth Type | Roles / Scopes Allowed | Cross-Tenant Behavior | Notes |
|---|---|---|---|---|---|
| `GET /openapi.json`, `/docs`, `/docs/oauth2-redirect`, `/redoc` | `docs.openapi` | Public in dev/test; unmounted (`404`) in prod | Public (non-prod only) | N/A | Q2 fail-closed unknown env |
| `GET /health` | `system.health` | Public (minimal) | Public (`status`, `db`) | N/A | Detailed internal diagnostics only for authenticated `viewer+` |
| `GET`, `POST /api/v1/contacts/unsubscribe` | `contacts.unsubscribe` | Signed URL token | Single-use HMAC/SHA-256 token | Uniform invalid token | Excludes CRITICAL |
| `POST /auth/login`, `/auth/refresh` | `auth.session_public` | Public (rate-limited) | Public | N/A | Uniform anti-enum + reuse revocation |
| `POST /auth/logout`, `/auth/logout-all` *(Amendment 1)* | `auth.logout` | User Session + CSRF | All authenticated roles (`viewer+`) | Own session / family only | Separated from `auth.session_public` so CSRF + active session are strictly enforced |
| `POST /auth/password-reset/request`, `/confirm`, `/invitations/accept` | `auth.recovery_invite` | Public (rate-limited, SHA-256 token) | Public / Token holder | N/A | Stage 7 outbox dispatch |
| `GET /auth/me`, `/auth/sessions`, `DELETE /auth/sessions/{id}`, `POST /auth/switch-org` | `auth.self_session` | User Session (+CSRF on mut.) | All authenticated roles (`viewer+`) | Own user only | Instant session revocation |
| `POST /auth/mfa/setup`, `/auth/mfa/enable`, `/auth/mfa/disable` | `auth.self_mfa` | User Session + CSRF | All authenticated roles (`viewer+`) | Own user only | Encrypts secret w/ MultiFernet |
| `GET`, `POST`, `PATCH`, `DELETE /api/v1/orgs/members`, `/api/v1/orgs/invitations`, `PATCH /api/v1/orgs/settings` | `org.admin_iam` | User Session + CSRF | `org_admin` | `404` / `403` | Cannot self-demote last admin |
| `GET`, `POST /api/v1/api-keys`, `POST /api/v1/api-keys/{id}/rotate`, `DELETE /api/v1/api-keys/{id}` | `org.api_keys` | User Session + CSRF | `org_admin` | `404` | Secret shown once on create/rotate |
| `GET /api/v1/security-audit` | `org.security_audit` | User Session | `org_admin` | `403` / org-filtered | Immutable audit events |
| `POST /api/v1/ws-ticket` | `ws.ticket` | User Session + CSRF | `viewer+` (`org_admin`, `engineer`, `maintenance`, `viewer`) | `404` if structure missing | Single-use 30 s ticket bound to structure + role |
| `WS /ws/{structure_id}/telemetry`, `/ws/telemetry/{structure_id}`, `/ws/telemetry` | `ws.stream` | Single-use `ws_ticket` | `viewer+` (ticket role checked; payload filtered for `maintenance`) | Reject close `1008`/`4401` | Re-checks session revocation |
| `GET /api/v1/structures`, `/{id}`, `/{id}/detectors`, `/{id}/model`, `/{id}/model/parts`, `/{id}/model/status/{job_id}`, `/{id}/ingestion`, `/{id}/quality/events` | `structures.read` | User Session or `api_key:read` | `org_admin`, `engineer`, `maintenance`, `viewer`, `api_key:read` | `404` (`GET /structures` silent filter) | Structure reads |
| `POST /api/v1/structures`, `DELETE /api/v1/structures/{id}`, `PATCH /api/v1/structures/{id}/demo` | `structures.admin_write` | User Session + CSRF | `org_admin` | `404` | `is_demo` audited & blocks real-data structures |
| `PUT /api/v1/structures/{id}/sensors`, `POST /.../model`, `POST /.../sensors/{sid}/position`, `POST /.../start`, `POST /.../stop` | `structures.operate` | User Session + CSRF | `org_admin`, `engineer` | `404` | `maintenance` & `viewer` -> `403` |
| `POST /api/v1/structures/{id}/telemetry`, `POST /api/v1/structures/{id}/frames` | `ingestion.push` | `api_key:ingest` or User Session | `api_key:ingest`, `org_admin`, `engineer` | `404` / `403` | Scoped to org & key structure |
| `POST /api/v1/demo/reset`, `/api/v1/alerts/demo-reset`, `/api/v1/simulate-fault`, `/api/v1/reset-faults`, `/api/v1/structures/{id}/simulate-fault`, `/.../reset-faults` | `demo.actions` | User Session + CSRF (Unmounted in Prod) | `org_admin` (AND `DEMO_MODE=true` AND `not prod`) | `404` | Hard-disabled in production |
| `GET /api/v1/alerts`, `GET /api/v1/alerts/stats`, `GET /api/v1/alerts/{alert_id}` | `alerts.read` | User Session or `api_key:read` | `org_admin`, `engineer`, `viewer` (all classes); `maintenance` (`MAINTENANCE` class ONLY, `403` on `STRUCTURAL`/`ADVISORY` detail) | `404` | `maintenance` blocked from non-maint |
| `POST /api/v1/alerts/{alert_id}/acknowledge` | `alerts.acknowledge` | User Session + CSRF | `org_admin`, `engineer` (all classes); `maintenance` (`MAINTENANCE` class ONLY -> `403` otherwise) | `404` | `viewer` -> `403` |
| `POST /api/v1/alerts/bulk-acknowledge`, `/{id}/resolve`, `/{id}/false-alarm`, `/{id}/reopen` | `alerts.lifecycle_write` | User Session + CSRF | `org_admin`, `engineer` | `404` | `maintenance` & `viewer` -> `403` |
| `GET /api/v1/structures/{id}/notification-rules`, `GET /.../maintenance-windows`, `GET /api/v1/contacts`, `GET /api/v1/notifications`, `GET /api/v1/notifications/webhook-schema` | `alerts.config_read` | User Session or `api_key:read` | `org_admin`, `engineer`, `viewer`, `maintenance` | `404` | No secrets returned |
| `GET /api/v1/feedback/summary` *(Amendment 2)* | `alerts.feedback_read` | User Session or `api_key:read` | `org_admin`, `engineer`, `viewer`, `api_key:read` (`maintenance` -> `403`) | `404` | Separated from `alerts.config_read` to enforce Q4 block cleanly |
| `PUT/POST /.../notification-rules`, `POST/DELETE /.../maintenance-windows`, `POST /api/v1/contacts` | `alerts.config_write` | User Session + CSRF | `org_admin`, `engineer` | `404` | `maintenance` & `viewer` -> `403` |
| `GET /api/v1/channels`, `POST /api/v1/channels`, `POST /api/v1/contacts/test-send` | `channels.admin` | User Session + CSRF | `org_admin` | `404` | Write-only masked secrets |
| `GET /api/v1/structures/{id}/quality`, `/recordings`, `/temperature`, `/events` | `history.ops_read` | User Session or `api_key:read` | `org_admin`, `engineer`, `maintenance`, `viewer`, `api_key:read` (`maintenance` sees only non-structural event types) | `404` | Q4 maintenance safe slice |
| `GET /api/v1/structures/{id}/frequencies`, `/residuals`, `/states`, `/raw` | `history.structural_read` | User Session or `api_key:read` | `org_admin`, `engineer`, `viewer`, `api_key:read` (`maintenance` -> `403`) | `404` | `raw` audited in `security_audit_log` |
| `GET {/api/v1,}/structures/{id}/lifecycle`, `/learning/sufficiency`, `/exclusions`, `/calibration-jobs/{job_id}`, `/detectors/{did}/versions`, `/.../report`, `/review-rebaseline`, `/drift` *(x2 prefixes)* | `lifecycle.read` | User Session or `api_key:read` | `org_admin`, `engineer`, `viewer`, `api_key:read` (`maintenance` -> `403` on `/drift` & `/review-rebaseline` & versions; `lifecycle`/`exclusions` `viewer+` excluding `maintenance` metrics per Q4 -> `403` for `maintenance`) | `404` | Legacy `/structures` logs deprecation |
| `POST {/api/v1,}/structures/{id}/lifecycle/transition`, `/exclusions`, `/calibrate`, `/detectors/{did}/versions/{ver}/promote`, `/rollback` *(x2 prefixes)* | `lifecycle.operate` | User Session + CSRF | `org_admin`, `engineer` | `404` | Authenticated `actor`, `SECURITY DEFINER`, `bypass_*` forbidden |
