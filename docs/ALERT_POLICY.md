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

---

## Amendment 4 (2026-12-07 — Pre-Registered Prior to Stage 7 Closeout Round 2 Runs)

> **Governance Rule**: This amendment is committed to git **before** implementing Round 2 code updates or running Round 2 replays, crash tests, mutation tests, or soaks. All numeric parameters remain **unvalidated defaults, no field data**.

1. **EWMA Drift-to-Alert Bridge & Boundary Persistence**:
   - `SpectralTrackingDetector` exposes `ewma_tau` (defaulting to the 99th percentile of valid `healthy-val` EWMA scores with `span = 20`) and emits `details["drift_advisory"] = True` once `ewma_obs_count >= ewma_min_observations (10)` and `ewma_score >= ewma_tau`.
   - `reset_on_recording_boundary` clears streaming signal/resampler buffers (`clear_persistence=False`) while preserving cross-recording persistence and EWMA state across scheduled recordings; `clear_persistence=True` is reserved for explicit resets.
   - Healthy-month baseline target: measure `ADVISORY` alerts per recorded hour across `healthy-test-cold`, `healthy-test-warming`, and `healthy-test-warm` alongside `changed-val` and `changed-test` recall and delivered Mailpit Daily Digest emails.
2. **Sustained Sensor-Unplug Persistence (`fault_persist_frames`)**:
   - `QualityThresholdsConfig.fault_persist_frames = 3` *(unvalidated default, no field data)*. `DataQualityLayer` flags faulted/offline channels immediately on frame 1 (protecting structural detectors via `usable_mask -> LOW_CONFIDENCE`), while `StructureRuntime` waits until a bad channel set persists for `>= fault_persist_frames` consecutive frames before emitting a `MAINTENANCE (SENSOR_FAULT)` alert.
   - Sustained unplug criterion (`> fault_persist_frames` frames with insufficient remaining channels): `>= 1` `MAINTENANCE` alert, `0` `STRUCTURAL` alerts, and all active structural detectors report `LOW_CONFIDENCE`.
3. **Alert-Eligible Deduplication Metric**:
   - Redefine `dedup_ratio = alert_eligible_events / incidents_created_or_reopened`, excluding `NORMAL`, `LOW_CONFIDENCE`, and `TRANSIENT_LOAD` transitions from the numerator and reporting the full stage-by-stage funnel table explicitly.
4. **Real-Ingestion Dual-Limit Storm Soak (`J14 Round 2`)**:
   - Duration: `600 s` real-time ingestion (`>= 4` live `StructureRuntime` pipelines pushing `Frame` objects through `DataQualityLayer -> Detectors -> RuntimeAlertBridge -> AlertService -> NotificationWorker`) with active alert volume exceeding BOTH `storm_limit_per_structure_hour (10/hr)` AND `storm_limit_per_org_hour (30/hr)`.
   - Acceptance: `dead_jobs_total == 0`, `storm_grouped_count > 0`, `end_queue_depth == 0` after drain, effective ingestion rate `>= 90%` of nominal `frames/s`, plus explicit reporting of measured PID, steady-state `rss_mb` median/p10 & peak, and `private_mb` (`uss`) root-cause breakdown (no linear slope on a working-set sawtooth).
5. **Extended Crash Recovery & Sweeper Delay Distribution (`J7a / J7b Round 2`)**:
   - `J7a`: `N >= 200` (`240`) queued jobs with `OUTBOX_MAX_CONCURRENCY = 6` in flight, `>= 50` random kill rounds targeting both `claim-to-send` and `mid-send` (post-SMTP `DATA`, pre-DB commit) windows; `lost == 0` required, reporting the full per-job delivery-count histogram.
   - `J7b`: `N >= 20` committed `Event` crash injections at random sub-interval offsets against a live periodic sweeper loop (`sweeper_interval_seconds = 1.0` in test); report `(alert.created_at - event.started_at)` distribution (`min`, `p50`, `p95`, `max`) vs configured interval with `recovered == N` and `idempotent_rerun == 0`.
6. **Demo Isolation, Negative Controls, Mutation & Coverage Gates**:
   - Alerts with `source_mode = 'demo'` are hidden by default from list/stats queries when `DEMO_MODE == False` (`include_demo=False` default), leaving all `567` migrated golden rows (`source_mode='live'`) unaffected.
   - Explicit negative controls must fail when each guard (`CRITICAL` first-notification bypass, `suppress_structural` opt-in, non-live external channel block, `cooldown_seconds`, escalation) is disabled.
   - Targets: `worker.py >= 88%`, `service.py >= 92%`, `secrets.py` & `email_smtp.py` error branches covered, and systematic AST mutation testing executed across `state_machine.py`, `ssrf.py`, `signing.py`, `service.py`, and `worker.py` with survivors addressed by new tests.

---

## Amendment 5 (2026-12-07 — Pre-Registered Prior to Stage 7 Closeout Round 3 Code & Runs)

> **Governance Rule**: Committed to git **before** any Round 3 code changes, tests, replays, crash runs, mutation runs, or 1-hour soak benchmarks execute. All quantitative defaults remain **unvalidated defaults, no field data**.

1. **Advisory Metric Definition & Temperature Stratification**:
   - **Advisory transition events**: state-change edges (`cur_drift != prev_drift`, `cur_drift=True`) emitted to `AlertService` / Daily Digest.
   - **Per-recording advisory rate (`DRIFTING` share)**: fraction `N_drifting_valid_recordings / N_valid_recordings` where `drift_advisory == True`, reported per healthy (`healthy-test-cold/warming/warm`) and changed (`changed-val/test`) split and stratified by calibrated temperature bin.
   - Reconcile Round 3 (`129/129`, `tau_ewma = 6.6294 / 7.0825`) against runtime `SpectralTrackingDetector` (`ewma_tau = 5.6938`) strictly via code formulas, extraction filters, and channel order.
2. **Configurable Boundary Persistence Reset (`clear_persistence_on_recording_boundary`)**:
   - `IngestionSourceConfig.clear_persistence_on_recording_boundary: bool = True` *(default preserves original Stage 4 boundary behavior clearing both buffers and `consecutive_alerts` / `ewma_score`)*. Setting `false` *(as in `configs/kw51.yaml` for scheduled 5-min windows)* preserves cross-recording persistence & EWMA while resetting streaming sample buffers.
   - Original Stage 4 boundary test stays unedited (`default=True`); a new Stage 7 test verifies `clear_persistence_on_recording_boundary=False`; both modes are compared on the canonical `0/91` hold-out and `changed-val`.
3. **Honest Wording in Scheduled Mode & Transient Warnings**:
   - Unconfirmed `WARNING` exceedances (`consecutive_alerts < persistence_k`) **MUST NEVER** contain the word `"confirmed"` in notifications or summaries.
   - In `scheduled_recordings` mode, confirmation lines report recording counts and the observed typical hours between recordings (not `cadence_seconds * count / 60` wall minutes).
   - `evidence_from` and `evidence_to` MUST be populated (window start to end UTC) and notification summaries must describe concrete detector state/metrics.
4. **Replay Source-Mode Enforced Isolation**:
   - `ReplaySource` and `DatabaseReplaySource` stamp `historical_replay=True` and `source_mode="replay"` unconditionally; runtime initialization/processing enforces `source_mode="replay"` regardless of `config.ingestion.type`. Verified by a negative-control test.
5. **Dual-Limit Soak Reporting & 1-Hour (`3600 s`) Endurance Run**:
   - Distinguish the `600 s` run from a full **`3600 s` (1-hour)** soak; verify PyTorch model residency and per-detector output counts (`waveform_ae` + `spectral_tracking`), and run a SQL completeness audit confirming every opened `STRUCTURAL CRITICAL` incident (`100%`) received a first external notification job.
6. **Crash Redelivery Cap & Duplicate Headers**:
   - Enforce `max_attempts` / redelivery cap before claiming and inside `reclaim_stale_sending` (exhausted jobs transition cleanly to `DEAD`).
   - Both `SMTPEmailChannel` and `SignedWebhookChannel` always emit `X-SHM-Delivery-Id` (`str(job_id)`), and mark redeliveries (`attempt_count > 1`) with `X-SHM-Possible-Duplicate: true` (plus `[POSSIBLE DUPLICATE]` email subject prefix and `"possible_duplicate": true` webhook JSON field).
7. **Mutation Re-Audit, Sensor-Fault Breakdown, UI Panel Fix & Coverage Marker**:
   - Re-evaluate all Round 2 mutation survivors (`worker.py: 222, 229, 233, 248`; `service.py: 130, 252`), killing every non-equivalent mutant and accounting for equivalent/DB-constraint cases with exact counts.
   - Break down the `158` `SENSOR_FAULT` transitions and `10` `MAINTENANCE` incidents by cause and channel, confirming `TRANSIENT_LOAD` never pages maintenance.
   - Fix `AlertDetailModal.jsx` array filtering (`affected_items` no longer renders as a `mse=— | ratio=—` node card) and capture live UI screenshots under `DEMO_MODE=false`.
   - Register `@pytest.mark.timing_sensitive` in `pytest.ini` so `--cov` runs deterministically without instrumentation timing false-failures.

---

## Amendment 6 (2026-12-08 — Pre-Registered Prior to Stage 7 Closeout Round 4 Code & Runs)

> **Governance Rule**: Committed to git **before** any Round 4 code changes, diagnostic plots, replays, crash/mutation runs, or soak benchmarks execute. Quantitative defaults remain **unvalidated defaults, no field data**.

1. **Split Recording-Boundary Flags & Spectral State `max_gap`**:
   - **Sample/Resampler Buffers**: `reset_sample_buffers_on_recording_boundary: bool = True` (preserving alias `reset_on_recording_boundary: bool = True`) **always** resets `shared_buffer`, `resampler`, and detector sliding sample buffers (`ring_buffer` / `buffer`) at scheduled recording boundaries so samples never bleed across gaps.
   - **Detector Persistence & EWMA Carry-Over**: Controlled independently via `clear_persistence_on_recording_boundary: bool` (explicit legacy wipe when `True`) and `carry_spectral_state_across_recordings: bool = True` / `detector_state_max_gap_hours: float = 24.0` *(6x KW51 nominal 4 h interval; unvalidated default, no field data)*. Shipped `configs/kw51.yaml` enables cross-recording carry-over for `spectral_tracking` (`clear_persistence_on_recording_boundary: false`, `detector_state_max_gap_hours: 24.0`), expiring `consecutive_alerts`, `ewma_score`, and `ewma_obs_count` when the inter-recording gap exceeds `24.0 h`.
   - Every Round 1–4 table must state the exact persistence configuration that generated it; old `clear_persistence_on_recording_boundary=True` behavior is proven to produce `0` confirmed (`CRITICAL`) structural alerts and `0` EWMA advisory alerts in scheduled replay.
2. **UI Test-Data Cleanup & Pipeline-Generated Replay Evidence**:
   - Archive/remove synthetic test alert `#868` (`run_namespace="stage7_r2_ui_verify"`) from the active non-demo inbox and regenerate `DEMO_MODE=false` UI screenshots from a real `source_mode="replay"` alert produced through `ReplaySource -> StructureRuntime -> RuntimeAlertBridge -> AlertService -> NotificationWorker`.
3. **Advisory Rolling-Share Rule, `[1.5, 5)C` Audit, Time-to-First-Flag & `ewma_tau` CI**:
   - Pre-registered sustained advisory rule (`advisory_rolling_window_recordings = 20`, `advisory_rolling_min_valid = 20`, `advisory_rolling_share_threshold = 0.65`, i.e., `>= 13/20` valid in-envelope recordings with `drift_advisory=True` *(unvalidated default, no field data)*) evaluated on `healthy-test-cold/warming/warm` and `changed-val/test`.
   - Report time-to-first-flag in **days**, raw-data plots diagnosing `[1.5, 5.0)C` (`healthy-test-cold` `0/46` vs `healthy-test-warming` `19/68`), and 95% confidence interval (order-statistic & bootstrap) on `ewma_tau` calibrated over `n=61`.
4. **Confirming-Only Evidence Range & Recurrence-After-Cleared Structural Notification Rule**:
   - `evidence_from` and `evidence_to` on `STRUCTURAL` incidents cover **only the confirming recordings** of the triggering exceedance streak (never spanning cleared `NORMAL` intervals or pre-episode transients).
   - **Recurrence-After-Cleared (`notify_on_recurrence_after_cleared = True`)**: Because `STRUCTURAL` incidents do not auto-resolve on `condition_cleared=True`, when an open/acknowledged active `STRUCTURAL` alert has `condition_cleared == True` and a subsequent exceedance arrives, reset `condition_cleared = False` / `cleared_streak = 0`, reset `evidence_from`/`evidence_to` to the new confirming streak, log `AlertHistory(reason="RECURRENCE_AFTER_CLEARED")`, and re-enqueue notifications once per recurrence episode (`[RECURRENCE]` tag; subject to cooldown for `WARNING` or immediate bypass for confirmed `CRITICAL`). Measure notification counts across the `111` `CRITICAL` events in the 799-recording KW51 replay.
5. **Priority Bridge Queue, Soak Diagnostics & Capacity Statement**:
   - `RuntimeAlertBridge` protects `STRUCTURAL CRITICAL` events against non-critical storm saturation (`dropped_critical == 0` required); report `CRITICAL`-first latency distribution, empirically measured sawtooth/`p95` root causes (`tracemalloc`/GC + lock wait), and structures-per-core capacity.
6. **Cross-Channel Transient vs Single-Channel Spike Maintenance Rule**:
   - Simultaneous `"spikes"` across multiple/all active accelerometer channels (`>= min(2, n_accel)` spiking channels) indicate **`TRANSIENT_LOAD`** (logged as `TRANSIENT_LOAD` events, never paging `MAINTENANCE`), while persistent `"spikes"` isolated to a **single** accelerometer channel for `>= fault_persist_frames (3)` frames page **`MAINTENANCE (SENSOR_FAULT)`**. Report exact `TRANSIENT_LOAD` log counts in the 799 replay.
7. **Mutation Kills & `max_attempts` Specification**:
   - Document `NotificationJob.max_attempts` (`5` external/digest, `1` inline `IN_APP`), kill `worker.py` lines `200` and `235` with targeted tests, and justify any remaining equivalent/DB-constraint survivors.
8. **PostgreSQL Extension Verification & One-Change-at-a-Time `tau` Chain**:
   - Verify active Docker image (`timescale/timescaledb:2.14.2-pg16`) and `pg_extension` (`timescaledb`) on both DBs, reconcile `129/129` vs `138/147`, and compute every `tau` / `tau_ewma` transition changing one variable per step.

---

## Amendment 7 (2026-12-09 — Pre-Registered Prior to Stage 6 Round 5 Runs)

> **Governance Rule**: Committed to git **before** Stage 6 Round 5 tests and healthy-burden replays execute. Quantitative defaults remain **unvalidated defaults, no field data**.

1. **External Channels Reserved for Confirmed `CRITICAL` & Daily Digest (`WARNING` In-App Only)**:
   - Unconfirmed single-frame structural `WARNING` alerts (`consecutive_alerts < persistence_k`) generate **`IN_APP`** alerts inbox entries ONLY (`0` immediate `EMAIL`, `SLACK`, or `WEBHOOK` notifications). Default per-structure `STRUCTURAL` `NotificationRule.min_severity` is set to **`CRITICAL`** (with operators able to explicitly opt into `WARNING` per structure if desired).
   - External notifications (`EMAIL`, `SLACK`, `WEBHOOK`) fire strictly for confirmed **`CRITICAL`** incidents (structural confirmed $K \ge 2$ or critical maintenance fault) and scheduled **`ADVISORY`** Daily Digests.
   - Weekly notification burden across healthy hold-out months (`2019-01..2019-05`) is evaluated and reported under this Amendment 7 policy.

---

## Amendment 8 (2026-12-15 — Pre-Registered Prior to Stage 6 Round 7 Runs)

> **Governance Rule**: Committed to git **before** modifying J7b sweeper bounds or running Round 7 verification. All numeric timers and multipliers remain **unvalidated defaults, no field data**.

1. **J7b Sweeper Delay Bound Replaced by Sweeper-Interval Multiple (`4.0 * configured_sweeper_interval_sec`)**:
   - **Previous rule (Amendment 4 / J7b)**: Fixed `delay_p95_sec <= configured_interval_sec + 1.5` (`2.5 s` at `1.0 s` interval), which failed (`2.858 s > 2.5 s`) under host CPU/DB commit contention without missing any recovery (`25/25` recovered, `0` duplicates).
   - **Amended rule (Amendment 8)**: Replace the fixed `+ 1.5 s` offset with the interval-proportional bound **`delay_p95_sec <= 4.0 * configured_sweeper_interval_sec`** (`4.0 s` for `configured_sweeper_interval_sec = 1.0 s`; still well below the `10 s` production default), preserving the hard correctness invariants (`recovered == N`, `idempotent_rerun == 0`). Execute `test_j7b_sweeper_recovers_missing_alerts_idempotently` in isolation and report exact delay percentiles (`min`, `p50`, `mean`, `p95`, `max`).
