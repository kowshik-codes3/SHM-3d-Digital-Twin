# Data Integrity, Multi-Tenancy & Privacy Specification (Stage 5)

## 1. Multi-Tenancy & Constraints
- All customer-owned tables (`alerts`, `structure_configs`, `users`, `structures`, `sensors`, `detector_versions`, `recordings`, `events`, `audit_log`, `raw_chunks`, `quality_blocks`, `spectral_estimates`, `detector_outputs`, `structure_states`, `drift_advisory`) include a non-null `org_id` column referencing `orgs(id)` (or indexed via `(org_id, structure_id)` on hypertables).
- Enumerated string columns (`system_status`, `type`, `severity`, `status`, `state`, `combined_state`, `sample_format`) are enforced at the database engine level via PostgreSQL `CHECK` constraints.
- All timestamps are stored as `TIMESTAMPTZ` in UTC.

## 2. Raw Chunk Checksums & Verification
- Every `raw_chunks` row stores a SHA-256 digest (`checksum_sha256`) of its channel-major binary `payload`.
- `backend/app/db/integrity.py` provides `verify_raw_chunk_checksums()`, which samples stored `raw_chunks`, validates `len(payload) == n_samples * len(sensor_ids) * bytes_per_sample`, recomputes SHA-256, and verifies `float32`/`int16` array decoding.

## 3. PII Inventory & Secrets Policy
- **PII Stored:** `users.email` and `users.full_name` (minimal user identity table; authentication credentials and tokens are deferred to Stage 8).
- **No Secrets in Database:** Database credentials, MQTT passwords, and API keys (`SHM_API_KEY_*`) are supplied strictly via environment variables (`.env`) and are never persisted in PostgreSQL tables or `structure_configs`.

## 4. Backup & Restore Smoke Test
- Verified `pg_dump` and `pg_restore` round-trip capability against the Docker PostgreSQL 16 + TimescaleDB 2.14.2 container (`shm-timescaledb`).
- Full automated backup scheduling and off-site replication are deferred to Stage 10.
