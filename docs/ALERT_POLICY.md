# Stage 7 Alert Lifecycle, Routing & Notification Policy

> **Unvalidated Defaults Notice**: **All quantitative timers, windows, thresholds, and rate limits in this document are *unvalidated defaults, no field data* calibrated to operational safety heuristics prior to field deployment.** Any subsequent changes require a labeled **Amendment** with justification before tests depending on them run.

> **Governance Rule**: This policy is committed **before** any Stage 7 code or tests execute against it. No component in `alerts/` or `notifications/` may ever modify detector thresholds, persistence settings, calibration artifacts, model versions, or structure lifecycle states.

---

## A. State-to-Alert Routing & Legacy `system_status` Compatibility

Per-structure overrides are stored in configuration/rules with these system defaults:

| Detector / System State | Emits Alert? | Alert Class | Alert Severity | Notification Mode | Legacy `alerts.system_status` |
| :--- | :---: | :--- | :--- | :--- | :--- |
| `CRITICAL` | Yes | `STRUCTURAL` | `CRITICAL` | Immediate | `CRITICAL` |
| `WARNING` | Yes | `STRUCTURAL` | `WARNING` | Immediate (lower severity) | `WARNING` |
| `DRIFTING` / `POSSIBLE_SLOW_SHIFT` *(EWMA `drift_advisory`, provisional pending Stage 6 Round 4)* | Yes (Advisory) | `ADVISORY` | `INFO` | Daily digest only | `WARNING` *(unused by Stage 7 logic)* |
| `DRIFTING` / `REVIEW_CALIBRATION` *(`DriftMonitor` `REVIEW_RECOMMENDED`, provisional pending Stage 6 Round 4)* | Yes (Advisory) | `ADVISORY` | `INFO` | Daily digest only | `WARNING` *(unused by Stage 7 logic)* |
| `SENSOR_FAULT` (persistent hardware/quality fault) | Yes (Maint.) | `MAINTENANCE` | `WARNING` *(or `CRITICAL` if 0 usable channels)* | Immediate to maintenance contacts | `CRITICAL` if `CRITICAL` else `WARNING` *(unused)* |
| `SOURCE_DOWN` / `DB_DEGRADED` | Yes (Maint.) | `MAINTENANCE` | `CRITICAL` | Immediate to maintenance contacts | `CRITICAL` *(unused)* |
| `LOW_CONFIDENCE` | **No** | — | — | Telemetry / `events` log only | — |
| `TRANSIENT_LOAD` | **No** | — | — | Telemetry / `events` log only | — |
| `NORMAL` | **No** | — | — | Triggers auto-clear counters | — |

### Lifecycle State & Isolation Rules
1. **Structure Lifecycle Suppression**: When `structure.lifecycle_state` is NOT `LIVE` (`SETUP`, `LEARNING`, `LEARNING_STALLED`, `READY_TO_CALIBRATE`, `CALIBRATING`, `REVIEW`, `RECALIBRATING`, `PAUSED`, `RETIRED`), `STRUCTURAL` alerts are strictly suppressed while `MAINTENANCE` (`SENSOR_FAULT`, `SOURCE_DOWN`, `DB_DEGRADED`) alerts remain active.
2. **Legacy `system_status` Invariant**: Constraint `ck_alerts_system_status` (`system_status IN ('WARNING', 'CRITICAL')`) remains unchanged. For non-structural rows (`ADVISORY`, `MAINTENANCE`), `system_status` stores `'CRITICAL'` when `severity == 'CRITICAL'` else `'WARNING'`. Stage 7 filtering, routing, templates, and delivery logic inspect `alert_class` and `severity` only—never `system_status`—on non-structural rows.
3. **Run Isolation (`source_mode` / `run_namespace`)**: Alerts record `source_mode` (`live | demo | replay | shadow | evaluation`) and `run_namespace`. Any alert with `source_mode != 'live'` (`demo`, `replay`, `shadow`, `evaluation`) is **strictly blocked from dispatching to real external channels** (`EMAIL` / `SLACK` / external `WEBHOOK` routes only to `IN_APP`, test `Mailpit`, or `mock` test sinks).

---

## B. Alert Lifecycle State Machine *(unvalidated defaults, no field data)*

- **States**: `OPEN`, `ACKNOWLEDGED`, `RESOLVED`, `FALSE_ALARM` (terminal), `SUPPRESSED`, `REOPENED`.
- **Legal Transitions**:
  - `OPEN -> ACKNOWLEDGED | RESOLVED | FALSE_ALARM | SUPPRESSED`
  - `REOPENED -> ACKNOWLEDGED | RESOLVED | FALSE_ALARM | SUPPRESSED`
  - `ACKNOWLEDGED -> RESOLVED | FALSE_ALARM | SUPPRESSED`
  - `SUPPRESSED -> OPEN` *(auto re-evaluated when maintenance window ends and condition remains active)* | `RESOLVED` *(when condition clears)*
  - `RESOLVED -> REOPENED` *(only if same incident key triggers again within `reopen_window_hours = 24.0` hours; otherwise a fresh `OPEN` alert is created)*
  - `FALSE_ALARM -> {}` *(strictly terminal; transitions from `FALSE_ALARM` fail)*
- **Append-Only Audit Trail**: Every transition inserts an immutable row in `alert_history` (`actor`, `from_status`, `to_status`, `reason`, `note`, `metadata`, `created_at`). PostgreSQL triggers forbid `UPDATE` or `DELETE` on `alert_history`.
- **Migrated Baseline Handling**: Existing Stage 5 rows (`567` migrated SQLite alerts) map `acknowledged = false -> OPEN`, `acknowledged = true -> ACKNOWLEDGED`, `migrated = true`, keeping `acknowledged` synchronized on `ACKNOWLEDGED` (`True`) vs `OPEN`/`REOPENED` (`False`). Zero synthetic `alert_history` timestamps or actors are invented.
- **Auto-Resolve & Auto-Clear**:
  - Clear streak threshold: **`N = 3`** consecutive evaluation intervals (`3 × detector.update_cadence_seconds` continuous, or `3` recordings in scheduled mode) without anomaly.
  - `MAINTENANCE` and `ADVISORY` automatically transition to `RESOLVED` (`actor = 'system:auto_resolve'`).
  - `STRUCTURAL` alerts **never** auto-resolve; after `3` clear intervals they set `condition_cleared = True` (visible in UI) and require human `RESOLVE`.

---

## C. Deduplication, Cooldown, Flapping, Storm & Maintenance Rules *(unvalidated defaults, no field data)*

| Policy Parameter | Default Value | Description |
| :--- | :--- | :--- |
| **Incident Key** | `(org_id, structure_id, alert_class, detector_id, sorted(affected_items))` | One open/acknowledged/reopened incident per key; repeats increment `occurrence_count` & `last_seen`. |
| **Escalation on Open Incident** | `WARNING -> CRITICAL` | Escalates severity atomically, keeps open incident ID, re-notifies **once**; never de-escalates silently. |
| **Cooldown Window** | `30 minutes (1800 s)` | Minimum time between routine re-notifications for the same incident (bypassed on escalation). |
| **First `STRUCTURAL CRITICAL` Guarantee** | **Bypass-Immune** | Cooldowns and storm rate limits **NEVER** block the first notification of a newly opened `STRUCTURAL CRITICAL` incident. |
| **Unack `CRITICAL` Reminders** | Every `30 minutes (1800 s)`, `max_reminders = 3` | Periodic reminder until acknowledged or max count reached. |
| **`STRUCTURAL CRITICAL` Escalation Timer** | `60 minutes (3600 s)` | If unacknowledged after 60 min, notify escalation contacts once. |
| **Reopen Window** | `24 hours (86400 s)` | Recurring condition after `RESOLVED` reopens prior incident inside 24h; creates new incident after 24h. |
| **Flapping Threshold** | `>= 4` open/close cycles inside `60 minutes` | Collapses flapping cycles into one active incident (`is_flapping = True`) and emits one flapping summary notice. |
| **Per-Structure Storm Limit** | `10` notifications / `60 minutes` | Excess non-critical / repeat notifications queued into a single storm summary with visible `storm_grouped_count`. |
| **Per-Org Storm Limit** | `30` notifications / `60 minutes` | Org-level rate ceiling with grouped summary; new `STRUCTURAL CRITICAL` first alerts exempt. |
| **Cross-Structure Grouping** | `>= 2` structures in `5 minutes (300 s)` | Identical system fault (`SOURCE_DOWN` / `DB_DEGRADED`) across structures in one org emits one org-level system alert. |
| **Maintenance Window Scope** | `MAINTENANCE` & `ADVISORY` only | Boundary: `[start_time, end_time)` (start inclusive, end exclusive). `STRUCTURAL` suppressed **only** with explicit `suppress_structural = True` opt-in. Re-evaluated at `end_time`. |
| **Durable-State Sweeper Interval** | `10 seconds` | Recovers alerts from committed `events`/`detector_outputs` if process crashed prior to `alerts` commit. |

---

## D. Message Wording & Template Contract

1. **`STRUCTURAL` Alerts Must Include**:
   - Detector identifier/name and evaluation cadence (e.g., `300 s` / recording interval)
   - Explicit confirmation statement: `"confirmed after about <N> minutes/recordings"`
   - Calibrated temperature range (`[T_min, T_max] °C`) and whether the current condition was inside or outside range
   - Evidence time range (`evidence_from` to `evidence_to` UTC) and deep links to alert & history
2. **`ADVISORY` (`DRIFTING`) Alerts Must Include**:
   - Explicit statement that it is a multi-day trend advisory, **not** an immediate structural alarm
   - Provisional label (`POSSIBLE_SLOW_SHIFT` / `REVIEW_CALIBRATION` — *provisional pending Stage 6 Round 4*)
   - Measured shift magnitude, uncertainty/CI, unsubscribe/preferences link
3. **`MAINTENANCE` Alerts Must Include**:
   - Specific affected sensor ID(s) or data source ID and `"since <timestamp> UTC"`
   - Zero structural damage wording; includes unsubscribe/preferences link
4. **Low-Availability Coverage Banner**: Included automatically whenever 24h informative coverage `< 80.0%` *(unvalidated default, no field data)*: `"Detector was informative for <X>% of the last 24 h"`.
5. **Forbidden Phrases (Checked Automatically in Template Tests)**:
   - `"instant detection"`, `"guaranteed damage"`, `"AI confidence"`, `"neural network confident"`, `"defcon"`, `"100% certain"`, `"structural collapse imminent"`.

---

## E. Delivery Worker, Outbox, Retries, Circuit Breakers & Security

- **Outbox Atomicity**: Alert inserts/escalations and `notification_jobs` writes occur inside the same PostgreSQL transaction with unique `idempotency_key = f"{alert_id}:{contact_id}:{channel_config_id}:{reason_tag}"`.
- **Worker Execution**: Standalone worker `python -m app.notifications.worker` in production (`OUTBOX_IN_PROCESS_WORKER=false` default); in-process asyncio task enabled only when explicitly configured in dev/demo. Bounded concurrency (`OUTBOX_MAX_CONCURRENCY=8`).
- **Retry Backoff & Dead-Letter**: Delay $= \min(300,\; 5 \cdot 2^{\text{attempt}-1}) \times (1 \pm 0.2\text{ jitter})$ seconds; `max_attempts = 5`; exhausted jobs transition to `DEAD` and increment failure telemetry surfaced in `/health` and UI.
- **Circuit Breaker (Per Channel)**: Opens after `5` consecutive delivery failures for `120 s`; probes once in `HALF_OPEN` before closing or re-opening.
- **Daily Digest Schedule**: Runs at `07:00` local time in the org's configured IANA timezone (via `zoneinfo`, fallback `"UTC"`), verified across DST spring-forward/fall-back boundaries.
- **Security Controls**:
  - `PUBLIC_BASE_URL` required when `ENVIRONMENT == 'production'`.
  - Secrets resolved only via `env:<VAR>` or `MultiFernet` encrypted ciphertext (`SHM_SECRETS_KEYS`).
  - Unsubscribe tokens stored strictly as SHA-256 hashes; unsubscribe endpoint rate-limited (`<= 10 req/min` per IP/token).
  - SSRF protection on outgoing HTTP webhooks: HTTPS required in production, single DNS resolution with private/loopback/link-local/metadata IP blocking and **direct IP pinning**, `follow_redirects=False` with manual per-hop re-validation (`max_redirects=2`), `timeout=5.0 s`, `max_response_bytes=65536`.
  - Slack endpoints restricted to `hooks.slack.com` / `hooks.slack-gov.com` in production.
  - Email headers validated against CR/LF (`\r`, `\n`) injection; HTML templates escape all dynamic inputs.
- **Retention**: `notification_attempts` pruned after `90 days`; `alert_history` is retained indefinitely (`0` deletes).

---

## F. Stage 7 Test Coverage Targets

| Scope | Target Metric | Threshold |
| :--- | :--- | :---: |
| `app/alerts/state_machine.py` | Line + Branch Coverage | **100.0%** |
| `app/alerts/incident_key.py` | Line + Branch Coverage | **100.0%** |
| `app/notifications/ssrf.py` | Line + Branch Coverage | **100.0%** |
| `app/notifications/signing.py` | Line + Branch Coverage | **100.0%** |
| All modules under `app/alerts/` and `app/notifications/` | Aggregate Statement Coverage | **$\ge 85.0\%$** |
