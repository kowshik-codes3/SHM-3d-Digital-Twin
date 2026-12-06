# Stage 7 Closeout Report — Alert Lifecycle & Notifications

**Status:** COMPLETE — STOPPED BEFORE STAGE 8 (Awaiting User Approval)  
**Pre-Registered Policy Commit:** [`ac2ca21`](../docs/ALERT_POLICY.md) (`2026-12-07 00:45:27 +0530` — `docs/ALERT_POLICY.md` and `docs/WEBHOOKS.md` committed BEFORE Stage 7 implementation, tests, and replay/soak runs)  
**Policy Calibration Label:** All default timers, cooldowns, dedup rules, and limits in [`docs/ALERT_POLICY.md`](../docs/ALERT_POLICY.md) are **unvalidated defaults, no field data**.

---

## 1. Executive Summary & Measured Results Table

| Verification Gate | Command / Script / Source | Measured Result (`N`, Counts, Metrics) | Verdict |
| --- | --- | --- | --- |
| Full Repository Pytest Suite | `pytest backend/tests -v --cov=app.alerts --cov=app.notifications --cov-branch` | **`155 passed`**, `0 failed`, `0 skipped` in `128.82s` (`0:02:08`) | **PASS** |
| Core Safety Branch Coverage | Same `--cov-branch` run | `incident_key.py` **100%** (`21` stmts, `4` br), `state_machine.py` **100%** (`30` stmts, `22` br), `signing.py` **100%** (`27` stmts, `10` br), `ssrf.py` **100%** (`62` stmts, `24` br) | **PASS** |
| Package Overall Coverage | `app.alerts` + `app.notifications` | **`87%`** (`1292` stmts, `131` miss, `392` branches, `67` partial; gate `>= 85%`) | **PASS** |
| J7a Worker `SIGKILL` Crash Test | `test_j7a_worker_sigkill_50_runs_zero_lost_notifications` | `total_jobs=50`, `crash_rounds=50`, `lost=0`, `total_smtp_deliveries=50`, `duplicate_deliveries=0`, `dup_rate=0.0000` | **PASS** |
| J7b Event→Alert Sweeper Crash Test | `test_j7b_sweeper_recovers_missing_alerts_idempotently` | `recovered=3`, `idempotent_rerun=0`, `worst_case_delay_sec=10.00` | **PASS** |
| J13 KW51 Historical Replay | `scripts/run_stage7_kw51_replay_j13.py` (`results/alerts/stage7_kw51_replay_j13.json`) | `recordings_replayed=799`, `events_emitted_total=549`, `alerts_created_total=11` (`STRUCTURAL: 1`, `MAINTENANCE: 10`), `dedup_ratio=49.91`, `confirm_to_enqueue_latency_ms`: `p50=4.8`, `p95=17.47`, `max=303.14`; `jobs_by_status={SENT: 48}`, `mailpit_messages_received=6`, `mock_webhooks_captured=6`, `prod_email_jobs_unblocked=0` | **PASS** |
| J14 1-Hour Flapping Storm Soak | `scripts/run_stage7_soak_3600s_j14.py` (`results/alerts/stage7_soak_3600s_j14.json`) | `duration_sec_target=3600`, `duration_sec_measured=3602.5` (`240` samples @ `15s`, `10` flapping structures, `0.20s` SMTP delay), `alerts_total=40`, `external_jobs_total=67`, `dead_jobs_total=0`, `end_queue_depth=0`, `max_queue_depth=0`, `effective_eps_mean=9.979` (nominal `10.0`), latency `p50=0.278s`, `p95=0.731s`, `max=0.788s`, `rss_mb_start=196.9`, `rss_mb_end=34.8`, `rss_slope_mb_per_hr=-20.38`, `cpu_pct_mean=15.49%` | **PASS** |
| Frontend Build & Live Browser UI | `npm --prefix frontend/shm-dashboard run build` + `browser` subagent | Build exit `0` (`index-DxE9SH89.js 2,071.03 kB`, `17.34s`); `0` console errors, `0` failed HTTP/CORS requests, `MOCK_MATCHES=0` | **PASS** |

**Hardware Measured On:** `Windows-10-10.0.26300-SP0`, `12` logical CPUs, `7.2 GB` RAM, TimescaleDB container `shm-timescaledb` (`127.0.0.1:5433`, `max_connections=50`), Mailpit container `shm-mailpit-test` (`127.0.0.1:1025` SMTP / `127.0.0.1:8025` API).

---

## 2. Pre-Registration & Commit Timeline Evidence

Stage 7 policies and wire/security specifications were committed **before** Stage 7 implementation, tests, replay runs, and soak runs:

```text
ac2ca21 2026-12-07 00:45:27 +0530 docs(stage7): Pre-register ALERT_POLICY.md and WEBHOOKS.md BEFORE Stage 7 code and tests
0dce768 2026-12-07 00:38:28 +0530 chore(rules,results): persist evidence-over-narrative rule and Mode 1 spread plot
09014ce 2026-12-06 02:21:40 +0530 feat & results: complete Stage 6 closeout Round 3 empirical evaluations, hardening, and 3600s soak
```

All threshold values, dedup windows, cooldowns, escalation timers (`30 min` reminders max `3`, `60 min` escalation for `STRUCTURAL CRITICAL`), auto-resolve periods (`N x detector update interval`), digest DST behavior, and SSRF/HMAC contracts live in [`docs/ALERT_POLICY.md`](../docs/ALERT_POLICY.md) and [`docs/WEBHOOKS.md`](../docs/WEBHOOKS.md).

---

## 3. Verification & Coverage Breakdown (`155 passed`, `87%` Overall, `100%` Safety Modules)

Command executed against the final codebase:

```powershell
$env:PYTHONPATH=".;backend"; pytest backend/tests -v --cov=app.alerts --cov=app.notifications --cov-branch --cov-report=term-missing
```

```text
Name                                               Stmts   Miss Branch BrPart  Cover   Missing
----------------------------------------------------------------------------------------------
backend\app\alerts\__init__.py                         4      0      0      0   100%
backend\app\alerts\incident_key.py                    21      0      4      0   100%
backend\app\alerts\policy.py                          74      0      0      0   100%
backend\app\alerts\runtime_bridge.py                  53      3     10      0    95%   65-66, 83
backend\app\alerts\service.py                        409     38    152     22    88%   70, 96, 105, 124-142, 181, 185, 194->218, 247->255, 347-354, 444->450, 468->480, 502, 555->569, 743->747, 798, 801, 816, 931-933, 1031, 1054->1029, 1187, 1220->1157
backend\app\alerts\state_machine.py                   30      0     22      0   100%
backend\app\alerts\templates.py                       93      4     22      3    94%   47-48, 140, 157
backend\app\notifications\__init__.py                  4      0      0      0   100%
backend\app\notifications\channels\__init__.py         4      0      0      0   100%
backend\app\notifications\channels\base.py            16      0      0      0   100%
backend\app\notifications\channels\email_smtp.py      62     10      8      4    80%   56, 67, 76-77, 94-95, 99, 113-115
backend\app\notifications\channels\webhook.py         95      9     32     10    85%   67, 71-72, 79->84, 94->97, 98->101, 109, 112->exit, 128, 130, 142, 181-182
backend\app\notifications\digest.py                   70      4     24      6    89%   53, 69, 138->197, 154->197, 161, 164
backend\app\notifications\secrets.py                  62      8     22      6    83%   22, 31, 40, 47, 53-54, 61, 67
backend\app\notifications\signing.py                  27      0     10      0   100%
backend\app\notifications\ssrf.py                     62      0     24      0   100%
backend\app\notifications\worker.py                  206     55     62     16    71%   ...
----------------------------------------------------------------------------------------------
TOTAL                                               1292    131    392     67    87%
======================= 155 passed in 128.82s (0:02:08) =======================
```

### Stage 7 Test Matrix (J1–J16 + Negative Controls)

| IDs | Test File / Case | Verified Guarantees |
| --- | --- | --- |
| **Core Units & Security** | `backend/tests/test_stage7_core_units.py` (7 tests) | 100% branch coverage on `state_machine.py`, `incident_key.py`, `ssrf.py`, `signing.py`; HTML/Slack escaping & honest wording; `MultiFernet` key rotation & loud config failures (`PUBLIC_BASE_URL` in `production`); no `TwilioSMSChannel` stub (`"unvalidated defaults, no field data"` checks). |
| **J1, J2** | `test_j1_alert_history_immutable_trigger`, `test_j2_golden_567_migration_compat_and_non_structural_decoupling` | `alert_history` DB trigger blocks updates/deletes; legacy list/stats endpoints default `alert_class=STRUCTURAL` and match `results/alerts/stage5_567_golden.json`; no logic reads `system_status` for non-structural rows. |
| **J3** | `test_j3_dedup_1000_repeats_escalation_and_negative_control` | 1000 repeat events collapse into 1 active incident (`uq_alerts_active_incident_key`), severity escalation fires re-notification, plus negative control verifying dedup guard fails if incident key differs. |
| **J4, J5** | `test_j4_j5_timers_critical_bypass_flapping_storm_and_dst_digest`, `test_j4_realtime_wallclock_escalation_and_dst_digests` | `30 min` reminders (max `3`), `60 min` `STRUCTURAL CRITICAL` escalation (never throttled during flapping storms), `N x detector update interval` auto-resolve, per-org IANA timezone & DST spring-forward/fall-back digest scheduling. |
| **J6** | `test_j6_maintenance_window_boundaries_and_reeval` | Maintenance windows suppress `MAINTENANCE`/`ADVISORY` by default, require explicit opt-in for `STRUCTURAL`, and re-evaluate upon expiry/cancellation. |
| **J7a, J7b** | `backend/tests/test_stage7_delivery_and_crash.py` | **J7a:** `[J7a_CRASH_METRICS] total_jobs=50 crash_rounds=50 lost=0 total_smtp_deliveries=50 duplicate_deliveries=0 dup_rate=0.0000` (real subprocess `SIGKILL`). **J7b:** `[J7b_SWEEPER_METRICS] recovered=3 idempotent_rerun=0 worst_case_delay_sec=10.00`. |
| **J8, J9** | `test_j8_j9_mailpit_real_and_webhook_failures_ssrf_circuit_breaker` | Real SMTP delivery to Docker Mailpit, HTTP 500 retry/dead-letter handling, SSRF IP/DNS-rebinding/redirect rejection, and per-channel circuit breaker. |
| **J11, J12** | `test_j11_j12_feedback_isolation_routing_and_source_mode`, `test_runtime_bridge_serialized_background_queue` | False-alarm feedback stored for human review without touching detector thresholds/versions; `replay`/`demo`/`shadow` blocked from external channels with negative control; bounded serialized `RuntimeAlertBridge` eliminates 50 Hz concurrent unique-key collisions. |
| **J15, J16** | `backend/tests/test_stage7_api_endpoints.py` | Filters (`alert_class`, `lifecycle_status`, `system_status`), bulk-acknowledge blocking `CRITICAL` (`acknowledged_count`), write-only masked secrets, rate-limited test-send, and `GET /api/v1/notifications/webhook-schema` OpenAPI export. |

---

## 4. Measured KW51 Replay (`J13`), 1-Hour Soak (`J14`), & Sample Captures

### 4.1 KW51 Historical Replay (`J13`) — [`results/alerts/stage7_kw51_replay_j13.json`](alerts/stage7_kw51_replay_j13.json)
- **Run namespace / mode:** `kw51_stage7_replay`, `source_mode="replay"` on `shm_digital_twin_test` (`shm-mailpit-test` SMTP `1025`).
- **Event → Alert Funnel:** `799` recordings replayed → `549` detector/quality events emitted → **`11` alerts created** (`STRUCTURAL: 1`, `MAINTENANCE: 10`), dedup ratio **`49.91`**.
- **Confirm → Enqueue Latency:** `p50 = 4.8 ms`, `p95 = 17.47 ms`, `max = 303.14 ms`.
- **Notification Routing:** `worker_drain = {reclaimed: 0, claimed: 12, sent: 12, failed: 0, dead: 0, suppressed: 0}`; total `jobs_by_status = {SENT: 48}`; `mailpit_messages_received = 6`, `mock_webhooks_captured = 6`, `prod_email_jobs_unblocked = 0` (`replay` isolation verified).
- **Sensor Fault / Unplug Behavior:** KW51 sensor `k2_z` faults produced Maintenance Alert `#6` (`occurrence_count=14`), whereas the single injected frame `sensor_unplug_check` emitted `maintenance_events_emitted: 0` and `structural_events_from_quality_layer: 0` (expected because `QualityLayer` requires multi-frame `fault_persist_frames` persistence, and zero false structural alerts fired).
- **Sample Captures:** Real Email (Mailpit), Slack Block Payload, and HMAC-SHA256 Signed Webhook captured verbatim in [`results/alerts/stage7_sample_messages.json`](alerts/stage7_sample_messages.json) (`3,893` bytes).

### 4.2 1-Hour Real-Time Flapping Storm Soak (`J14`) — [`results/alerts/stage7_soak_3600s_j14.json`](alerts/stage7_soak_3600s_j14.json)

![J14 1-Hour Soak Plot](alerts/stage7_soak_3600s_j14.png)

- **Duration & Load:** `3600s` target / `3602.5s` measured (`240` samples @ `15s` intervals), `10` flapping structures, `10.0` nominal EPS (`effective_eps_mean = 9.979`), simulated `0.20s` slow SMTP delay.
- **Counts & Queue Stability:** `alerts_total = 40`, `external_jobs_total = 67`, `dead_jobs_total = 0`, `max_queue_depth = 0`, `end_queue_depth = 0`.
- **Notification Latency (`N = 67`):** `p50 = 0.278s`, `p95 = 0.731s`, `max = 0.788s`.
- **Resource Usage:** `rss_mb_start = 196.9 MB`, `rss_mb_end = 34.8 MB`, `rss_slope_mb_per_hr (t >= 600s) = -20.38 MB/hr`, `cpu_pct_mean = 15.49%`.

---

## 5. Frontend UI Verification (Live PostgreSQL + FastAPI)

- **Build:** `npm --prefix frontend/shm-dashboard run build` exited `0` (`dist/assets/index-DxE9SH89.js 2,071.03 kB`, `17.34s`).
- **Zero Mocks Check:** Recursive scan of `frontend/shm-dashboard/src` for `Persistent WAL SQLite Log`, `98.4% Confidence`, `#EV-4092`, `RULE-01` returned `MOCK_MATCHES=0`.
- **Browser Audit (`http://127.0.0.1:5173/` against live `uvicorn`):** `0` console errors, `0` failed HTTP 4xx/5xx/CORS requests; class tabs (`ALL | STRUCTURAL | ADVISORY | MAINTENANCE`), bulk-acknowledge guard (`CRITICAL` blocked, `WARNING` allowed), detail modal timeline + delivery jobs + false-alarm feedback (`GET /api/v1/alerts/854` -> HTTP `200`), and Settings contacts / write-only masked channels / maintenance window structural-opt-in warning banner verified visually.

| Alerts Inbox | Alert Detail Modal | Settings & Maintenance |
| --- | --- | --- |
| ![Alerts Inbox](screenshots/stage7_alerts_inbox.png) | ![Alert Detail](screenshots/stage7_alert_detail.png) | ![Settings & Maintenance](screenshots/stage7_settings_maintenance.png) |

---

## 6. Deferred / Not-Measured Scope

1. **No SMS Channel (`TwilioSMSChannel`):** Intentionally omitted per Addition 4 (Email/SMTP, Slack webhook, and Signed Generic Webhook implemented and verified).
2. **Multi-Host Worker Clustering:** Durability and concurrency were measured with single-host multi-process `SIGKILL` (`50` rounds) and a `3602.5s` storm soak; multi-host HA scheduling was not benchmarked in this stage.
3. **Field Calibration:** As required by Q3 and `docs/ALERT_POLICY.md`, all numeric policy parameters remain **unvalidated defaults, no field data**.
