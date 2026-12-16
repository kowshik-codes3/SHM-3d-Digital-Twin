# Key Management, Rotation Runbook & Leaked-Key Incident Checklist

**Stage:** Stage 8 — Users, Roles, Tenant Isolation & API Keys  
**References:** `docs/AUTH_POLICY.md`, `backend/app/auth/jwt_tokens.py`, `backend/app/notifications/secrets.py`  

---

## 1. Key Inventory & Storage Rules

| Key / Secret | Env Variable / Store | Purpose | Format & Multi-Key Rotation |
|---|---|---|---|
| **JWT Signing Keys** | `SHM_JWT_KEYS` | HS256 access tokens (`kid`-tagged header) | JSON object `{"kid1":"secret1","kid2":"secret2"}`; first entry signs, all verify. |
| **Fernet Secret Encryption Keys** | `SHM_SECRETS_KEYS` | `MultiFernet` at-rest encryption (`ChannelConfig.secret_ref`, `User.mfa_secret_enc`) | Comma-separated URL-safe base64 32-byte Fernet keys; first key encrypts, all keys decrypt. |
| **Database App Role** | `DATABASE_APP_URL` / `SHM_APP_DB_PASSWORD` | Non-superuser runtime DB role `shm_app` (`NOSUPERUSER NOBYPASSRLS`) | Postgres SCRAM-SHA-256 role password in secret store. |
| **Admin Bootstrap Credentials** | Interactive / Env `SHM_ADMIN_EMAIL` | One-time `bootstrap_admin` CLI | Hashed immediately via Argon2id (`users.password_hash`); never stored plaintext. |
| **Sensor / Integration API Keys** | `api_keys.key_hash` | Gateway ingest & integration reads | Shown once (`shmk_<prefix>_<secret>`); stored ONLY as SHA-256 hash. |
| **Mosquitto MQTT Passwords** | `mosquitto/pwfile` | Per-structure broker authentication | Generated via `mosquitto_passwd -b` (PBKDF2-SHA512 salted hashes); ACL in `mosquitto/acl_file`. |

---

## 2. Routine Zero-Downtime Key Rotation Procedure

### A. JWT Signing Key Rotation (90-day cadence)
1. Generate a strong new key: `python -c "import secrets; print(f'k2:{secrets.token_urlsafe(48)}')"`
2. Prepend the new `"kid": "secret"` BEFORE the current key in `SHM_JWT_KEYS` (e.g., `{"k2":"<new>","k1":"<old>"}`).
3. Rolling-restart backend API workers; new tokens use `kid=k2`, existing <=15m access tokens with `kid=k1` remain valid.
4. Wait > 15 minutes (`JWT_ACCESS_TTL_SECONDS`), remove `k1` from `SHM_JWT_KEYS`, and reload workers.

### B. `SHM_SECRETS_KEYS` (`MultiFernet`) Rotation
1. Generate new Fernet key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
2. Prepend to `SHM_SECRETS_KEYS`: `<new_fernet>,<old_fernet>` and restart backend + notification worker.
3. Re-encrypt active `channel_configs.secret_ref` (`enc:...`) and `users.mfa_secret_enc` rows using `MultiFernet.rotate(...)` inside a maintenance transaction.
4. Once zero ciphertext tokens depend on `<old_fernet>`, remove `<old_fernet>` from `SHM_SECRETS_KEYS`.

### C. Sensor API Key Rotation (Zero-Downtime Overlap)
1. Call `POST /api/v1/api-keys/{key_id}/rotate` (`revoke_old_immediately=false` for overlap, or `true` if compromised).
2. Provision the newly returned `secret` into the field edge gateway / ingestion config.
3. Confirm ingestion succeeds with the new `key_id`, then delete/revoke the old key via `DELETE /api/v1/api-keys/{old_key_id}`.

---

## 3. Leaked-Key Incident Response Checklist

Execute immediately upon suspected compromise of an API key, MQTT password, user session, or signing key:

1. **Contain Immediately (T+0 to 5 min)**
   - **Leaked API key:** `DELETE /api/v1/api-keys/{key_id}` (sets `revoked_at=now()`; effective immediately on next HTTP check).
   - **Leaked user password / stolen refresh cookie:** `DELETE /auth/sessions/{id}` or `POST /auth/logout-all`, disable user `users.is_active=false`, rotate password via reset flow.
   - **Leaked JWT signing secret:** Remove compromised `kid` from `SHM_JWT_KEYS` immediately (invalidates all active access tokens using that `kid` within seconds) and revoke affected refresh token families in `refresh_tokens`.
   - **Leaked `SHM_SECRETS_KEYS`:** Rotate `SHM_SECRETS_KEYS` + rotate downstream Slack/webhook URLs, SMTP credentials, and MFA secrets immediately.
   - **Leaked MQTT gateway password:** Regenerate hash in `mosquitto/pwfile` with `mosquitto_passwd -b`, remove stale ACL entry if needed, reload `mosquitto` (`SIGHUP`).
2. **Assess Blast Radius (T+5 to 30 min)**
   - Query `GET /api/v1/security-audit` (`security_audit_log`) for `actor_api_key_id`, `actor_user_id`, and caller IP addresses.
   - Inspect `raw_chunks`, `events`, and `alerts` created during the exposure window by timestamp/namespace; verify `audit_log` & `detector_versions` integrity.
3. **Eradicate, Re-Issue & Document**
   - Verify no leaked secret exists in git history, logs, Mailpit, or database JSONB fields (`redact_secrets` audit).
   - Issue fresh keys with strict `ip_allowlist` CIDRs and narrow `scopes` (`ingest` OR `read`).
   - Record post-incident review note referencing immutable `security_audit_log` event IDs.
