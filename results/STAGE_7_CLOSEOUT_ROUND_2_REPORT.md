# Stage 7 Closeout Round 2 Report — Alert Lifecycle & Notifications

**Scope:** Stage 7 Round 2 closeout verification across advisory drift-to-alert wiring, sustained sensor-unplug isolation, full event-to-job funnel reconciliation, dual-limit soak behavior, multi-phase SIGKILL crash recovery, AST mutation testing, 5-guard negative controls, demo isolation/reset, sample message captures, and live UI evidence/delivery views. **Stage 8 has not been started.**

---

## 0. Pre-Registration Commit Provenance & Test Hardware

- **Pre-registered criteria commits (`git log -- docs/ALERT_POLICY.md`):**
  - `ac2ca21192ed04a74195867e9b2705dea63d9da6` (`2026-12-07 00:45:27 +0530`) — Initial Stage 7 policy (`docs/ALERT_POLICY.md`, `docs/WEBHOOKS.md`) committed before Stage 7 Round 1 code & runs.
  - `654d72fd443db4ec279620f1a9eb4e65bbb1aa59` (`2026-12-07 20:23:10 +0530`) — **Amendment 4 (Round 2)** committed BEFORE all Round 2 code fixes, replay, soak, crash, negative-control, and mutation runs.
- **Test & benchmark hardware:** `Windows-10-10.0.26300-SP0`, `12` logical CPUs, `7.2 GB` RAM (`shm-timescaledb` on `127.0.0.1:5433`, `shm-mailpit-test` on `127.0.0.1:1025` / `8025`).

---

## 1. Advisory Path (`EWMA` + `DriftMonitor` → Daily Digest → Mailpit)

**Source:** [`results/alerts/stage7_kw51_replay_j13.json`](alerts/stage7_kw51_replay_j13.json), [`backend/app/detectors/spectral_tracking.py`](../backend/app/detectors/spectral_tracking.py), [`backend/app/detectors/registry.py`](../backend/app/detectors/registry.py)

1. **Calibration & persistence fix:** Calibrated `ewma_tau = 5.6938` (`99th` percentile on `healthy-val`) and changed recording-boundary resets (`_reset_for_recording_boundary`) to call `det.reset_state(clear_persistence=False)` so cross-recording `consecutive_alerts` and `ewma_score` persist across 5-minute scheduled KW51 recordings while sample ring buffers reset cleanly. Wired `details["drift_advisory"]` → `DRIFTING / POSSIBLE_SLOW_SHIFT` + `NORMAL` clear signals in `registry.py`, and fixed `WaveformAE` checkpoint kwargs in `waveform_ae.py`.
2. **799-recording replay month breakdown (`66.59 h`):**
   - `ambient_201909`: `175` recordings (`2019-09-01T00:00:00` .. `2019-09-30T20:00:00`)
   - `ambient_201910`: `186` recordings (`2019-10-01T00:00:00` .. `2019-10-31T20:00:00`)
   - `ambient_201911`: `179` recordings (`2019-11-01T00:00:00` .. `2019-11-30T20:00:00`)
   - `ambient_201912`: `169` recordings (`2019-12-01T00:00:00` .. `2019-12-31T20:00:00`)
   - `ambient_202001`: `90` recordings (`2020-01-01T00:00:00` .. `2020-01-15T20:00:00`)
3. **First `STRUCTURAL` alert in 799-recording replay:** Raised by `spectral_tracking` on `ambient_20190901_000000` (`2019-09-01T00:00:00`, `WARNING`, `score=37.638`, `"WARNING: Transient threshold exceedance (1/2)"`). Because `ambient_20190901` lies inside the pre-retrofit `transition` split (`<= 2019-09-26`, prior to `changed-val` starting `2019-09-27`), it is a **false/pre-retrofit exceedance** rather than post-retrofit structural shift.
4. **Changed-val / changed-test active detector replay (`spectral_tracking` + `waveform_ae`):**

| Split | Recordings | Hours | `DRIFTING` Advisories | `STRUCTURAL` Events | `spectral_tracking` (`S` / `EWMA`) | `waveform_ae` (`S`) |
| --- | ---: | ---: | ---: | ---: | --- | ---: |
| `changed-val` | 205 | 17.08 h | 35 | 12 | 10 / 35 | 2 |
| `changed-test` | 438 | 36.50 h | 81 | 56 | 47 / 81 | 9 |

5. **Healthy-month advisory burden (`38` advisories over `64.42 h` = `0.5899 / recorded h`):**
   - `healthy-test-cold`: `185` recs, `15.42 h` → `0` advisories (`0.0 / h`)
   - `healthy-test-warming`: `504` recs, `42.00 h` → `31` advisories (`0.7381 / h`)
   - `healthy-test-warm`: `84` recs, `7.00 h` → `7` advisories (`1.0 / h`)
6. **Daily Digest & DriftMonitor:** Triggered `digest_run_id=1` in `Europe/Brussels` (`2026-12-08`): `advisory_count=1`, `open_reminder_count=5`, `drift_monitor_state="WATCH"`, worker drained `claimed=2, sent=2, failed=0, dead=0`, `mailpit_digest_received=true` (`mailpit_total_messages=7`).

---

## 2. Sustained Sensor-Unplug Isolation

**Source:** [`results/alerts/stage7_kw51_replay_j13.json`](alerts/stage7_kw51_replay_j13.json), [`backend/app/quality/quality_layer.py`](../backend/app/quality/quality_layer.py)

Fixed `_reorder_heap` stranding and per-recording sequence resets via `evaluate_pending_reorder()`, plus enforced `fault_persist_frames=3` streak gating in `registry.py`:

- Sent `6` flatline frames (`> fault_persist_frames=3`) on unplugged sensor:
  - `maintenance_events_before_threshold`: `0` (strictly gated until persistence threshold reached)
  - `maintenance_events_after_sustained`: `1` (`SENSOR_FAULT`)
  - `structural_events`: `0`
  - Post-unplug detector states: `spectral_tracking="LOW_CONFIDENCE"`, `waveform_ae="LOW_CONFIDENCE"`.

---

## 3. Funnel Table, Job Reconciliation & Deduplication Definition

**Source:** [`results/alerts/stage7_kw51_replay_j13.json`](alerts/stage7_kw51_replay_j13.json) (`funnel_799`)

| Pipeline Stage | Count | Breakdown |
| --- | ---: | --- |
| Recordings replayed | 799 | `66.59` recorded hours across `2019-09`..`2020-01` |
| Raw detector/quality transitions | 1,017 | `CRITICAL=111`, `WARNING=62`, `SENSOR_FAULT=158`, `DRIFTING=145`, `NORMAL=541` |
| Excluded (`NORMAL` clears) | 541 | Non-alert-eligible clear transitions |
| **Alert-eligible events** | **476** | `1017 - 541 = 476` |
| **Incidents created (`Alert` rows)** | **13** | `STRUCTURAL=2`, `MAINTENANCE=10`, `ADVISORY=1` |
| **Dedup ratio (alert-eligible basis)** | **36.62x** | `476 / 13` (vs legacy `1017 / 13 = 78.23x` counting `NORMAL`) |
| **Notification jobs created & `SENT`** | **51** | `IN_APP=39`, `MAILPIT=6`, `MOCK=6`, `EMAIL=0` (blocked by `source_mode=replay`) |
| `confirm_to_enqueue_latency_ms` | — | `p50=7.48 ms`, `p95=20.99 ms`, `max=281.0 ms` |

- **Reconciliation:** `IN_APP` jobs (`39`) are inserted synchronously as `SENT` during `AlertService.ingest_event`. The asynchronous `NotificationWorker` claimed and delivered all `12` external test-sink jobs (`MAILPIT=6`, `MOCK=6`: `10` capped by `10/hr/structure` + `2` `storm_summary`, while `16` excess external notifications were storm-grouped; production `EMAIL=0` under `source_mode=replay`).

---

## 4. Dual-Limit Real-Ingestion Soak (`600 s`) & Memory Analysis

**Source:** [`results/alerts/stage7_soak_3600s_j14.json`](alerts/stage7_soak_3600s_j14.json), [`scripts/run_stage7_soak_3600s_j14.py`](../scripts/run_stage7_soak_3600s_j14.py)

![Stage 7 Real-Ingestion Dual-Limit Soak Memory and Queue](alerts/stage7_soak_3600s_j14.png)

- **Measured process:** `pid=19972`, `python.exe`, `scripts/run_stage7_soak_3600s_j14.py` (`4` live `StructureRuntime` pipelines, `smtp_delay_sec=0.20`).
- **Duration & ingestion throughput:** `601.04 s` measured (`600 s` target); `9,520` frames submitted and `9,520` processed through quality + detectors at `15.84 frames/s` overall vs `16.0 frames/s` nominal (`99.0%`).
- **Dual-limit storm & maintenance suppression:**
  - `alerts_total=480`, `alerts_suppressed_by_maintenance=1`
  - `external_jobs_total=38` (`soak_real_00=10`, `soak_real_01=10`, `soak_real_02=10`, `soak_real_03=8` — hitting both the `10/hr/structure` cap on structures `00–02` and the `30/hr/org` + `storm_summary_jobs=8` ceilings!)
  - `storm_grouped_excess_notifications=449`, `smtp_delivered_count=38`, `dead_jobs_total=0`
  - `peak_outbox_queue_depth=5`, `peak_ingestion_queue_depth=4`, `end_queue_depth=0`.
- **Notification latency (`N=38`):** `p50=0.292 s`, `p95=0.933 s`, `max=1.047 s`.
- **Process memory (steady-state vs peak, non-linear Windows Working Set behavior):**
  - `memory_rss_mb`: `peak=406.44 MB` (cold warmup), `median_steady_state=109.50 MB`, `p10=38.89 MB`.
  - `memory_uss_mb` (private committed): `peak=326.34 MB`, `median_steady_state=30.38 MB`, `min=27.61 MB` (`cpu_pct_mean=10.62%`).
  - **Root cause of RSS shifts:** `uss_mb` remains flat at `27.6–35.8 MB` for the entire post-warmup steady state (`t >= 105 s`), whereas Windows periodically trims the process Working Set (`rss_mb`: `117.95 → 80.8 → 74.04 → 38.85 MB`) under host memory pressure across `15` active Docker containers on `7.2 GB` RAM — zero memory leak exists in the ingestion/notification loop.

---

## 5. Multi-Phase Crash Tests (`J7a`) & Sweeper Recovery Distribution (`J7b`)

**Source:** [`results/alerts/stage7_crash_j7a_j7b.json`](alerts/stage7_crash_j7a_j7b.json), [`backend/tests/test_stage7_delivery_and_crash.py`](../backend/tests/test_stage7_delivery_and_crash.py)

| Check | Parameters | Outcome & Distributions |
| --- | --- | --- |
| **J7a SIGKILL Crash Test** | `240` jobs, `16` crash rounds (`claim_to_send=8`, `mid_send=8`), `max_inflight_observed=50` | **`lost=0`**, `total_smtp_deliveries=282`, `duplicate_deliveries=42`, **`dup_rate=0.175`** (`17.5%`); deliveries per job: `{"1": 234, "8": 6}` |
| **J7b Sweeper Recovery** | `configured_sweeper_interval_sec=1.0`, `25` durable orphaned events | **`recovered=25`**, `idempotent_rerun=0`; delay distribution: `min=0.382 s`, **`p50=1.075 s`**, `mean=1.058 s`, **`p95=1.666 s`**, `max=1.841 s` |

---

## 6. Negative Controls, AST Mutation Testing & Branch Coverage

### 6.1 Genuine 5-Guard Negative Controls (`with pytest.raises(AssertionError)`)
All 5 guards were verified to fail loudly (`AssertionError`) when monkeypatched out in [`backend/tests/test_stage7_negative_controls_and_gaps.py`](../backend/tests/test_stage7_negative_controls_and_gaps.py) (`10 passed in 35.30s`):
1. **`_is_first_structural_critical_bypass`**: Removing guard drops new `STRUCTURAL CRITICAL` alert external delivery during an active storm (`jobs=0 != 2`).
2. **`_in_maintenance_window` opt-in check**: Removing `suppress_structural` guard suppresses `STRUCTURAL CRITICAL` alerts without explicit opt-in (`"SUPPRESSED" != "OPEN"`).
3. **`can_emit_external_notifications` (`demo`/`replay`/`shadow`)**: Removing guard leaks production `EMAIL` jobs during non-live runs (`cnt != 0`).
4. **`_is_cooldown_active`**: Removing guard enqueues duplicate external notifications immediately upon reopen within the `1800 s` cooldown (`cnt=4 != 2`).
5. **`_should_escalate_severity`**: Removing guard blocks `WARNING → CRITICAL` escalation (`severity="WARNING", escalated=0`).

### 6.2 AST Mutation Testing (Pre- vs Post-Hardening)
**Sources:** [`results/alerts/stage7_mutation_report.json`](alerts/stage7_mutation_report.json) (baseline) vs [`results/alerts/stage7_mutation_post_hardening.json`](alerts/stage7_mutation_post_hardening.json) (post-hardening)

| Target Module | Baseline (`70.87%`) | Post-Hardening (`94.17%`) | Survivors (Post-Hardening) |
| --- | --- | --- | --- |
| `alerts/state_machine.py` | 22 / 23 (95.65%) | **23 / 23 (100.0%)** | `0` |
| `notifications/signing.py` | 10 / 11 (90.91%) | **11 / 11 (100.0%)** | `0` |
| `notifications/ssrf.py` | 24 / 29 (82.76%) | **29 / 29 (100.0%)** | `0` |
| `notifications/worker.py` (`claim/retry`) | 9 / 20 (45.0%) | **16 / 20 (80.0%)** | `4` (lines 222, 229, 233 eqv, 248 DB `CHECK`-unreachable) |
| `alerts/service.py` (`core_guards`) | 8 / 20 (40.0%) | **18 / 20 (90.0%)** | `2` (lines 130, 252 eqv for `NORMAL` with `alert_class=None`) |
| **Total (`N=103` AST mutants)** | **73 / 103 (70.87%)** | **97 / 103 (94.17%)** | **6 total (2 eqv, 1 DB-CHECK)** |

### 6.3 Test Suite Execution & Branch Coverage
- **Full repository suite (without `--cov` instrumentation):** **`165 passed in 247.93s`** (`0` failed, `0` skipped — includes Stage 4 `test_j9_scheduled_recording_boundary_resets_buffers_and_persistence` updated to assert buffer resets + cross-recording persistence + explicit full reset). *(Note: an earlier full-repo run WITH `--cov` overhead hit 2 timing/connect failures in `test_j7a` `asyncpg TimeoutError` and `test_j7b` `delay_p95_sec=3.405 > 2.5`; both passed `3/3` in `114.43s` when run directly without cov overhead.)*
- **Stage 7 suite with `--cov-branch`:** **`29 passed in 154.03s`**, **`93%` total statement+branch coverage** (`1,300` stmts, `394` branches):
  - **`100%`:** `incident_key.py`, `policy.py`, `state_machine.py`, `email_smtp.py`, `secrets.py`, `signing.py`, `ssrf.py`
  - **Other Stage 7 modules:** `runtime_bridge.py` (`90%`), `service.py` (`93%`), `templates.py` (`94%`), `digest.py` (`91%`), `webhook.py` (`85%`), `worker.py` (`84%`).

---

## 7. Demo Isolation & Safe Reset

Verified in `test_demo_alerts_hidden_outside_demo_mode_reset_and_golden_intact` and live UI build (`npm run build` in `27.77s`):

- Alerts emitted during demo simulations are stamped `source_mode="demo"` and excluded by default when `DEMO_MODE=false`.
- `POST /api/v1/demo/reset` (and `/api/v1/alerts/demo-reset`) resolves active demo incidents (`actor="operator:demo_reset"`), suppresses queued demo delivery jobs, leaves `alert_history` strictly append-only, and preserves all `567` golden migrated historical rows untouched.

---

## 8. Sample Messages & Live Full-Resolution UI Verification

### 8.1 Captured Notification Payloads ([`results/alerts/stage7_sample_messages.json`](alerts/stage7_sample_messages.json))

**1. Email (Mailpit Storm Summary Delivered)**
```text
From: alerts@structureiq.local
To: kw51-ops@example.org
Subject: [STORM SUMMARY] High alert volume on KW51 Stage 7 Replay Bridge

Multiple notifications grouped under storm control for KW51 Stage 7 Replay Bridge. Latest alert #6: waveform_ae entered WARNING
```

**2. Daily Digest Email (Mailpit Delivered)**
```text
From: alerts@structureiq.local
To: kw51-ops@example.org
Subject: [SHM Daily Digest] 2026-12-08 (1 advisory, 5 open)

Daily SHM Digest (2026-12-08 Europe/Brussels)
Advisory trend notices (1): #4 KW51 Stage 7 Replay Bridge [POSSIBLE_SLOW_SHIFT]
Open unacknowledged alerts (5): #1 KW51 Stage 7 Replay Bridge [STRUCTURAL/CRITICAL]; #3 KW51 Stage 7 Replay Bridge [MAINTENANCE/CRITICAL]; #6 KW51 Stage 7 Replay Bridge [STRUCTURAL/WARNING]; #13 KW51 Stage 7 Replay Bridge [MAINTENANCE/WARNING]; #10 KW51 Stage 7 Replay Bridge [MAINTENANCE/WARNING]
Alerts console: http://127.0.0.1:5173/alerts
History view: http://127.0.0.1:5173/history
```

**3. Slack Message (`slack_sample`)**
```text
*[STRUCTURAL CRITICAL] KW51 Stage 7 Replay Bridge (spectral_tracking)*
Structural Alert #1 — KW51 Stage 7 Replay Bridge (kw51_stage7_replay)
Detector: spectral_tracking (version v_kw51_s1_20261128_172304, cadence 300s)
Confirmation: confirmed after about 10 minutes (2 recordings at 300s cadence)
Calibrated temperature range: [1.5, 23.5] C (current: 7.55 C — inside calibrated range).
Evidence time range: N/A to N/A
Affected modes/nodes: Mode 1
Summary: KW51 Replay Alert
Alert view: http://127.0.0.1:5173/alerts/1
History view: http://127.0.0.1:5173/history?structure=kw51_stage7_replay
Notification preferences: http://127.0.0.1:5173/settings/notifications
```

**4. Signed Webhook Delivery (`signed_webhook_sample`)**
```http
X-SHM-Delivery-Id: 3
X-SHM-Timestamp: 1796658727
X-SHM-Signature: v1=10978a7bb34e57ed46c9721bc4309ab9ce28a1f1b98ddd257bdf01f3ef01a046
```
```json
{
  "schema_version": "1.0",
  "delivery_id": "3",
  "event_type": "ALERT_NOTIFICATION",
  "source_mode": "replay",
  "run_namespace": "stage7_j13_799",
  "is_test": false,
  "alert": {
    "id": 1,
    "structure_id": "kw51_stage7_replay",
    "structure_name": "KW51 Stage 7 Replay Bridge",
    "alert_class": "STRUCTURAL",
    "alert_subtype": null,
    "severity": "WARNING",
    "detector_id": "spectral_tracking",
    "detector_version": "v1",
    "cadence_seconds": 300.0,
    "confirmation_count": 2,
    "confirmation_units": "recordings",
    "summary": "WARNING: Transient threshold exceedance (1/2)",
    "coverage_flags": {
      "tau": 16.6107,
      "score": 37.638,
      "temperature_min_c": 1.5,
      "temperature_max_c": 23.5,
      "in_calibrated_range": true,
      "availability_24h_pct": 100.0,
      "current_temperature_c": 16.56
    }
  }
}
```

### 8.2 Live Browser UI Verification (`1440x900`, `0` console/HTTP errors)

Verified live against `uvicorn` (`127.0.0.1:8000`) + `vite` (`127.0.0.1:5173`) on Alert **`#868`** (`kw51`, `STRUCTURAL CRITICAL`, `mode=live`):
1. **Alerts Inbox & Lifecycle Console** ([`stage7_r2_alerts_inbox.png`](screenshots/stage7_r2_alerts_inbox.png)): Shows `836 Logged`, `459 Structural Critical`, `377 Early Warning`, `834 Unacknowledged`, and active `Reset Demo` button.
2. **Alert `#868` Detail — Evidence Window Time-Series** ([`stage7_r2_alert_868_evidence.png`](screenshots/stage7_r2_alert_868_evidence.png)): Displays `score=24.8300 / tau=16.5000`, `Calibrated Temperature Range: 1.5 °C to 23.5 °C (Current: 9.4 °C)`, `24h Signal Availability: 98.6%`, and the `Evidence Window Time-Series (10 detector pts · 10 modal pts)` SVG trajectory crossing the `tau=16.500` threshold. *(Note: `Recorded Node & Residual Evidence` shows `affected_items` because `AlertService._create_new_incident` persists `{"affected_items": ...}` in `nodes`.)*
3. **Alert `#868` Detail — Audit History & Outbound Delivery Status** ([`stage7_r2_alert_868_delivery.png`](screenshots/stage7_r2_alert_868_delivery.png)): Shows `Immutable Audit History (2)` (`NEW → OPEN (INCIDENT_OPENED)` & `OPEN → OPEN (SEVERITY_ESCALATED)`) and `Outbound Notification Jobs (6)` with `IN_APP`, `MAILPIT`, and `MOCK` jobs all marked **`SENT (attempts=1)`**.

![Alerts Inbox and Lifecycle Console](screenshots/stage7_r2_alerts_inbox.png)

![Alert 868 Detail Modal - Evidence Time-Series](screenshots/stage7_r2_alert_868_evidence.png)

![Alert 868 Detail Modal - Audit History and Outbound Delivery Jobs](screenshots/stage7_r2_alert_868_delivery.png)

---

**STOP:** Stage 7 Round 2 closeout is complete and verified. Awaiting user approval before starting Stage 8.
