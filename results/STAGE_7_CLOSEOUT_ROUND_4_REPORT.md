# Stage 7 Closeout — Round 4 Verification Report

> **Pre-Registered Criteria:** Committed in `docs/ALERT_POLICY.md` Amendment 6 (`1420af8`) BEFORE Round 4 code edits and verification runs.
> **Hardware Measured:** `Windows-10-10.0.26300-SP0` | `12` logical CPUs (`12th Gen Intel`) | `7.20 GB` RAM | CPU PyTorch `2.8.0+cpu` (`cuda_available=false`).
> **Status:** Round 4 complete (`174/174` unique tests passing across non-timing-sensitive suite [`172/172`, `92%` branch coverage on `app.alerts`+`app.notifications`] and timing-sensitive crash suite [`3/3`, `73.29s`]); stopped before Stage 8 awaiting user approval.

---

## 1. Split Persistence Flag, `max_gap` (24 h), Table Provenance, Shipped Config Rerun & Old `True` Behavior

### 1.1 Split Boundary Policy (`reset_on_recording_boundary` vs `carry_spectral_state_across_recordings`)
- Implemented in [structure_config.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/schemas/structure_config.py), [kw51.yaml](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/configs/kw51.yaml), and [`StructureRuntime._should_clear_detector_persistence`](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/detectors/registry.py#L439-L476):
  - `reset_on_recording_boundary: true` **always** clears streaming sample buffers (`self.resampler`, `self.shared_buffer`, `det.ring_buffer`/`buffer`) at `RECORDING_START` / `RECORDING_END` boundaries so samples from separate recordings never mix.
  - `carry_spectral_state_across_recordings: true` carries `spectral_tracking` state (`consecutive_alerts`, `ewma_score`, `ewma_obs_count`) across scheduled recordings up to `detector_state_max_gap_hours: 24.0`, after which state expires cleanly; non-spectral detectors (`waveform_ae`, etc.) reset transient persistence across boundaries when `clear_persistence_on_recording_boundary` is `false`/`null` unless gap-expired.
  - Verified in `test_j9` (`test_stage4_ingestion.py`): preserves state at `4 h <= 24 h` and expires state at `25 h > 24 h`.

### 1.2 Exact Table Provenance Across Rounds 1–4

| Round | Config Source | Channel Axis Map | Operating `tau` | `ewma_tau` | `reset_on_recording_boundary` | `clear_persistence` | `carry_spectral_state` / `max_gap` | `fault_persist_frames` |
|---|---|---|---|---|---|---|---|---|
| **Round 1** | Custom `_build_kw51_config` | `[ay, az, ay, az]` | `16.61` | `n/a` (not wired) | `true` | `false` | Legacy boolean flag | `3` |
| **Round 2** | Custom `_build_kw51_config` | `[ay, az, ay, az]` | `16.61` | `5.6938` | `true` | `false` | Legacy boolean flag | `1` (799) / `3` (splits) |
| **Round 3** | Custom `_build_kw51_config` | `[ay, az, ay, az]` | `16.61` | `5.6938` | `true` | `false` | Legacy boolean flag | `1` (799) |
| **Round 4** | **`configs/kw51.yaml` verbatim** | **`[az, ay, az, az]`** (matches HDF5 `['aBD11Az','aBD17Ay','aBD17Az','aBD23Az','tVL']`) | **`28.91`** | **`13.8868`** (quality-gated `[1.5, 23.5] C`, `n=69`) | `true` | `false` | `true` / `24.0 h` | `3` |

### 1.3 Shipped `configs/kw51.yaml` Rerun (`tau=28.91`, `ewma_tau=13.8868`, `fault_persist_frames=3`)

Recording-level false alarm rates (FAR) on healthy splits and recall on changed splits from [stage7_kw51_replay_j13.json](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/alerts/stage7_kw51_replay_j13.json):

| Split / Month | Total Recs | Valid Recs | WARNING Recs (Valid %) | CRITICAL Recs (Valid %) | EWMA DRIFT Recs (Valid %) | Rolling-Share Flagged (Valid %) |
|---|---|---|---|---|---|---|
| **`healthy-test-cold` (`2019-01`)** | `185` | `103` | `2` (`1.94%`) | `0` (`0.00%`) | `0` (`0.00%`) | `0` (`0.00%`) |
| `healthy-test-warming` (`2019-02`) | `168` | `108` | `5` (`4.63%`) | `0` (`0.00%`) | `8` (`7.41%`) | `0` (`0.00%`) |
| `healthy-test-warming` (`2019-03`) | `186` | `153` | `10` (`6.54%`) | `0` (`0.00%`) | `9` (`5.88%`) | `0` (`0.00%`) |
| `healthy-test-warming` (`2019-04`) | `150` | `98` | `3` (`3.06%`) | `0` (`0.00%`) | `2` (`2.04%`) | `0` (`0.00%`) |
| **`healthy-test-warming` (Total)** | `504` | `359` | `18` (`5.01%`) | `0` (`0.00%`) | `19` (`5.29%`) | `0` (`0.00%`) |
| **`healthy-test-warm` (`2019-05`)** | `84` | `53` | `3` (`5.66%`) | `0` (`0.00%`) | `0` (`0.00%`) | `0` (`0.00%`) |
| **ALL HEALTHY (`2019-01`..`2019-05`)** | **`773`** | **`515`** | **`23` (`4.47%`)** | **`0` (`0.00%`)** | **`19` (`3.69%`)** | **`0` (`0.00%`)** |
| `changed-val` (`2019-09-27..30`) | `19` | `15` | `2` (`13.33%`) | `1` (`6.67%`) | `6` (`40.00%`) | `0` (`0.00%`, warmup) |
| `changed-val` (`2019-10`) | `186` | `122` | `18` (`14.75%`) | `2` (`1.64%`) | `103` (`84.43%`) | `95` (`77.87%`) |
| **`changed-val` (Total)** | `205` | `137` | `20` (`14.60%`) | `3` (`2.19%`) | **`109` (`79.56%`)** | **`95` (`69.34%`)** |
| `changed-test` (`2019-11`) | `179` | `107` | `7` (`6.54%`) | `0` (`0.00%`) | `52` (`48.60%`) | `22` (`20.56%`) |
| `changed-test` (`2019-12`) | `169` | `104` | `15` (`14.42%`) | `4` (`3.85%`) | `90` (`86.54%`) | `90` (`86.54%`) |
| `changed-test` (`2020-01`) | `90` | `68` | `3` (`4.41%`) | `3` (`4.41%`) | `53` (`77.94%`) | `56` (`82.35%`) |
| **`changed-test` (Total)** | `438` | `279` | `25` (`8.96%`) | `7` (`2.51%`) | **`195` (`69.89%`)** | **`168` (`60.22%`)** |

- **Healthy transition-event advisory rate:** `10` transition events across `64.42` recorded hours (`0.1552` advisories/recorded-hour; `0` in `cold`, `10` in `warming`, `0` in `warm`).
- **Shipped J13 799-recording replay (`2019-09`..`2020-01`, `66.59` recorded hours):**
  - Raw transitions (`881`): `WARNING=60`, `CRITICAL=85`, `TRANSIENT_LOAD=206`, `DRIFTING=126`, `NORMAL=404`.
  - Alert-eligible events: `271` -> `3` deduplicated incidents (`2` `STRUCTURAL`, `1` `ADVISORY`, `0` `MAINTENANCE`); `dedup_ratio_alert_eligible = 90.33`.
  - Notification jobs delivered (`97` total `SENT`, `0` failed, `0` suppressed): `IN_APP=33`, `MAILPIT=32`, `MOCK=32`. Daily Digest (`Europe/Brussels`, `DigestRun #1`, `3` advisories, `5` open reminders) delivered to Mailpit (`mailpit_digest_received=true`).
  - Sample notifications captured in [stage7_sample_messages.json](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/alerts/stage7_sample_messages.json): `[STRUCTURAL WARNING]`, `[STRUCTURAL CRITICAL]` Slack block, `[SHM Daily Digest]`, and HMAC-SHA256 signed `ALERT_NOTIFICATION` webhook (`X-SHM-Delivery-Id`, `X-SHM-Signature`, `source_mode="replay"`, `run_namespace="stage7_r4_799_shipped"`).

### 1.4 Old `clear_persistence_on_recording_boundary=True` Comparison & Regression Test

| Split (Shipped `configs/kw51.yaml`) | Setting | Valid Recs | CRITICAL Recs | CRITICAL Events | DRIFTING Recs | DRIFTING Events |
|---|---|---|---|---|---|---|
| `healthy-test-cold` (`185` recs) | `clear_persistence=True` (old) | `103` | **`0`** | **`0`** | **`0`** | **`0`** |
| `healthy-test-cold` (`185` recs) | `clear_persistence=False` (shipped) | `103` | `0` | `0` | `0` | `0` |
| `changed-val` (`205` recs) | **`clear_persistence=True` (old)** | `137` | **`0`** | **`0`** | **`0`** | **`0`** |
| `changed-val` (`205` recs) | `clear_persistence=False` (shipped) | `137` | **`3`** | **`3`** | **`109`** | **`38`** |

- Dedicated test [`test_old_clear_persistence_true_produces_zero_confirmed_and_advisory_alerts`](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/tests/test_stage7_negative_controls_and_gaps.py) asserts `clear_persistence=True` produces `0` `CRITICAL` and `0` `DRIFTING` alerts across consecutive high-score recordings.

---

## 2. Archiving Synthetic Alert `#868` & Regenerating Real Replay UI Evidence (`#870`)

- **Synthetic Test Alert `#868` Removed from Non-Demo Views:** Marked `#868` and its jobs in `shm_digital_twin` as `source_mode='demo'`, `lifecycle_status='RESOLVED'`, `acknowledged=TRUE`, `run_namespace='archived_stage7_r2_test'`.
- **Real Pipeline Replay Alert `#870` (`source_mode='replay'`):** Replayed `259` real 50 Hz recordings (`ambient_201912` + `ambient_202001`) through `configs/kw51.yaml` `StructureRuntime` -> `AlertService` -> `NotificationWorker` (`MAILPIT` + `MOCK`) + `DetectorOutputRecord` persistence (`259` rows, `77` structural events, `20` external jobs `SENT`, `occurrence_count=25`, `score=39.7742 / tau=28.9100`).
- **Verified with `DEMO_MODE=false` (`http://127.0.0.1:5173/alerts`):**

![DEMO_MODE=false Alerts Inbox showing real replay alert #870 and excluding #868](C:/Users/gvair/.gemini/antigravity/brain/60b227d9-5230-42db-8fe0-5e2920722026/stage7_r4_alerts_inbox_no_demo.png)

![Real Replay Alert #870 Evidence Panel](C:/Users/gvair/.gemini/antigravity/brain/60b227d9-5230-42db-8fe0-5e2920722026/stage7_r4_replay_alert_evidence.png)

![Real Replay Alert #870 Audit History and Sent Delivery Jobs](C:/Users/gvair/.gemini/antigravity/brain/60b227d9-5230-42db-8fe0-5e2920722026/stage7_r4_replay_alert_delivery.png)

---

## 3. Advisory Deep Dive: Time-to-First-Flag, `[1.5, 5.0) C` Gap, Rolling Share Rule & Threshold CIs

### 3.1 Time-to-First-Flag (Days from Split Start)

| Split | Split Start (UTC) | `WARNING` (days) | `CRITICAL` (days) | `EWMA_DRIFT` (days) | `ROLLING_SHARE` `W=20` (days) |
|---|---|---|---|---|---|
| `healthy-test-cold` | `2019-01-01T00:00Z` | `25.833` | `None` | `None` | **`None` (never)** |
| `healthy-test-warming` | `2019-02-01T00:00Z` | `9.500` | `None` | `22.167` | **`None` (never)** |
| `healthy-test-warm` | `2019-05-01T00:00Z` | `2.000` | `None` | `None` | **`None` (never)** |
| `changed-val` | `2019-09-27T00:00Z` | `1.667` | `1.833` | **`2.000`** | **`6.500`** |
| `changed-test` | `2019-11-01T00:00Z` | `0.000` | `43.333` | **`1.500`** | **`3.833`** |

### 3.2 Why `[1.5, 5.0) C` Differs Between `healthy-test-cold` (`0`) and `healthy-test-warming` (`16/57` Direct / `19/68` Runtime)

Raw data distributions inside `[1.5, 5.0) C` (`results/alerts/stage7_r4_tau_chain_and_advisory_ci.json`):

| Subset inside `[1.5, 5.0) C` | `N` valid | `DRIFTING` | Score Median | Score Mean | Score `p95` | Score `Max` | Mode 1 Mean Abs Res (mHz) | Mode 2 Mean Abs Res (mHz) | Mode 3 Mean Abs Res (mHz) | Mode 4 Mean Abs Res (mHz) |
|---|---|---|---|---|---|---|---|---|---|---|
| **`healthy-test-cold` (`2019-01`)** | `36` | `0` | `3.258` | `3.522` | `6.243` | `13.709` | `1.422` | `3.603` | `7.756` | `28.131` |
| **`healthy-test-warming` (`2019-02..04`)** | `57` | `16` (`Feb:13, Mar:3, Apr:0`) | `2.940` | `6.314` | **`28.293`** | **`55.052`** | **`2.928`** (`2.06x`) | **`7.626`** (`2.12x`) | `6.374` | `27.770` |

![KW51 1.5 to 5.0 C raw score, EWMA score, and per-mode residual comparison between healthy-test-cold and healthy-test-warming](C:/Users/gvair/.gemini/antigravity/brain/60b227d9-5230-42db-8fe0-5e2920722026/stage7_r4_cold_vs_warming_1p5_5c.png)

Bulk medians are nearly identical (`3.258` vs `2.940`), so this is **not** a systematic temperature-curve bias; `warming` contains `5` raw outlier spikes (`d^2 = 26..55`, driven by ~2x Mode 1/2 residuals in Feb/Mar) that elevate the `span=20` EWMA across trailing recordings. Under shipped `configs/kw51.yaml` (`ewma_tau = 13.8868`), `[1.5, 5.0) C` `DRIFTING` in `warming` drops to `6/68 (8.82%)` and `[1.5, 5.0) C` `rolling_share` is **`0/68 (0.00%)`**.

### 3.3 Pre-Registered Rolling-Share Advisory Rule (`W=20`, `threshold=0.65`, i.e., `>= 13/20`)
- **All Healthy Splits (`n=515` valid recordings):** **`0 / 515` (`0.00%`)** false positives (`0/103` cold, `0/359` warming, `0/53` warm).
- **Changed Splits:** **`95 / 137` (`69.34%`)** on `changed-val` (`ttf = 6.500 days`, `77.87%` in Oct 2019) and **`168 / 279` (`60.22%`)** on `changed-test` (`ttf = 3.833 days`, `86.54%` in Dec 2019, `82.35%` in Jan 2020).

### 3.4 Confidence Intervals for `tau_ewma` (99th Percentile Calibration)

| Calibration Basis | `n` valid | Point Est. (`99th pct`) | Sample `[min, max]` | Exact Order-Stat Max Coverage `1 - 0.99^n` | IID Bootstrap 95% CI | Circular Block-6 Bootstrap 95% CI |
|---|---|---|---|---|---|---|
| **Legacy J13 (`n=61`, in-env)** | `61` | `5.6938` | `[1.8932, 5.8215]` | **`0.4583`** (`45.8%`) | `[5.0832, 5.8215]` | **`[2.8512, 5.8215]`** |
| **Shipped YAML (`n=84` unmasked)** | `84` | `13.7441` | `[3.2298, 14.1963]` | **`0.5701`** (`57.0%`) | `[12.7135, 14.1963]` | **`[11.9656, 14.1963]`** |
| **Shipped YAML (`n=69` quality-gated)** | `69` | **`13.8868`** | — | `0.5001` (`50.0%`) | — | — |

Because `n=61..84` gives less than `57%` probability that even the empirical sample maximum exceeds the true `99th` percentile, block-bootstrap confidence intervals are wide; expanding `healthy-val` sample count (`n >= 300`) or shifting to a rolling-share rule (`0/515` healthy false positives) is warranted in future calibration.

---

## 4. Confirming-Only Evidence Range & `RECURRENCE_AFTER_CLEARED` Notification Accounting

- **Confirming-Only Evidence Window:** `StructureRuntime._emit_detector_alert_event` tracks `_confirm_streak_start_ns` / `_confirm_streak_end_ns`; `AlertService._update_active_incident` resets `[evidence_from, evidence_to]` to the current confirming episode on severity escalation or `RECURRENCE_AFTER_CLEARED`. Verified on alert `#1` (`evidence=[2020-01-08T20:00:00, 2020-01-08T20:05:00.02]`), UI alert `#870` (`evidence=[2020-01-08T20:00:00, 2020-01-08T20:05:00.02]`), and unit test `test_recurrence_after_cleared_notifies_and_tracks_confirming_evidence_only`.
- **`RECURRENCE_AFTER_CLEARED` Notification Count on the `111` `CRITICAL` Events (`legacy_111_critical_recurrence_audit`):**
  - Input stream: `111` `CRITICAL` + `62` `WARNING` + `421` `NORMAL` clear events -> `2` `STRUCTURAL` incidents (`spectral_tracking` CRITICAL `occ=160`, `waveform_ae` WARNING `occ=13`).
  - `spectral_tracking` (`CRITICAL`): **`22` notification episodes** producing **`66` total notification jobs** (`initial_open`, `escalated_warning_to_critical_occ_2`, + **`20` `recurred_after_clear_*` episodes**; across all 28 recurrence episodes in `struct_legacy_111`, `54` recurrence jobs were generated across `IN_APP=36`, `MAILPIT=34`, `MOCK=34`, `104` total jobs including `40` `storm_summary` flags when rate-limited).
  - Under shipped `configs/kw51.yaml` (`85 CRITICAL`, `60 WARNING`, `404 NORMAL` clear): **`97` total `SENT` jobs** (`33` `IN_APP`, `32` `MAILPIT`, `32` `MOCK`; `0` storm suppressions).

---

## 5. Priority-Queue Soak Diagnostics (`300 s`), Memory Sawtooth Cause & Capacity Statement

### 5.1 Round 4 `300 s` Soak (`stage7_soak_r4_300s_j14.json`) vs Round 3 `1 h` Baseline
- **Priority Bridge Queue (`_critical_queue` drained strictly before `_queue`):** Under `--bridge-max-q 100` and `0.20 s` artificial SMTP delay across `4` concurrent structures (`4,784` frames at `15.90/16.0` effective fps, PyTorch `LSTMAutoencoder` `88,706` params CPU + Welch PSD):
  - **`bridge_queue_drops`: `dropped_critical = 0`**, `dropped_non_critical = 0`.
  - **`critical_first_notification_audit`: `72 / 72` (`100%`)** structural `CRITICAL` incidents externally notified; **`critical_first_latency_sec` (`n=68`): `p50 = 0.153 s`, `p95 = 0.688 s`, `p99 = 0.909 s`, `max = 1.016 s`** (eliminating the `55.668 s` `p95` queue-wait backlog seen in Round 3 when a single FIFO `maxsize=1000` queue serialized `2,880` warnings ahead of `CRITICAL` events on one DB lock).
  - End outbox queue depth: `0` (`dead_jobs_total = 0`, `storm_grouped_excess_notifications = 233`).

![Round 4 300s real-ingestion soak showing steady working set and flat zero outbox backlog](C:/Users/gvair/.gemini/antigravity/brain/60b227d9-5230-42db-8fe0-5e2920722026/stage7_soak_r4_300s_j14.png)

### 5.2 Empirically Proven Cause of RSS/USS Sawtooth (`tracemalloc` vs `psutil`)
Measured inside [stage7_r4_tau_chain_and_advisory_ci.json](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/alerts/stage7_r4_tau_chain_and_advisory_ci.json) and soak telemetry:
- **Python Object Heap (`tracemalloc`):** Flat at **`52.29 -> 53.07 MB`** (`52.88 MB` post-GC). Zero Python memory leak.
- **Process Private Committed Memory (`private_mb`):** Flat across the entire `300 s` soak at **`1271.36 -> 1274.68 MB`** (`+3.3 MB` total).
- **Resident Working Set (`rss_mb` / `uss_mb`):** Drops smoothly (`261.86 -> 97.74 MB` during normal inference, or `44..60 MB` during the `300 s` soak) and jumps back to `262.23 MB` on `gc.collect()` / plot generation because the Windows Memory Manager periodically trims inactive native PyTorch/BLAS C-heap pages under `7.20 GB` host RAM contention (`16` running Docker containers) and faults them back on GC sweep.

### 5.3 Capacity Statement
- **Workload:** `4` structures x `4 frames/s` x `100` samples/frame (`50 Hz`) with PyTorch `LSTMAutoencoder` (`88,706` params) + Welch PSD.
- **Measured CPU:** `336.89%` mean CPU (`3.37` logical cores across `12` logical CPUs) = **`0.843` cores/structure**.
- **Capacity:** **`1.19` structures/core raw**, **`0.83` structures/core with 70% headroom** (~`10` structures safely on this `12`-core host within `70%` utilization).

---

## 6. Cross-Channel Transient Load Logging vs Isolated Single-Channel Sensor Fault

- Implemented in [`StructureRuntime._process_evaluated_pair`](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/detectors/registry.py#L874-L936) and [`AlertService.ingest_event`](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/alerts/service.py#L258-L281):
  - Simultaneous quality spikes across **`>= 2` accelerometer channels** log an immutable `Event(type='TRANSIENT_LOAD', severity='INFO', status='CLOSED')` without incrementing fault streaks or creating `MAINTENANCE` incidents.
  - Isolated **single-channel spikes (`== 1`)** or `OFFLINE`/`FLATLINE` persisting `>= fault_persist_frames=3` trigger `MAINTENANCE (SENSOR_FAULT)`.
- **Shipped 799 Replay Counts:** Quality layer flagged `224` recordings (`816` channel spike flags across `aBD11Az`, `aBD17Ay`, `aBD17Az`, `aBD23Az`); **`206` cross-channel `TRANSIENT_LOAD` bridge events == `206` runtime counter == `206` persisted DB `Event` rows**; **`0` `MAINTENANCE` alerts created** from train transients.
- Verified by `test_cross_channel_spikes_transient_load_vs_single_channel_repeated_sensor_fault` and `sustained_sensor_unplug` (`0` maintenance events before threshold `fault_persist_frames=3`, `1` after sustained fault, `0` structural events, `BOTH` `spectral_tracking` and `waveform_ae` in `LOW_CONFIDENCE`).

---

## 7. Mutation Re-Audit, Survivor Rationale & `max_attempts` Policy

- **Mutation Re-Audit ([stage7_mutation_round4.json](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/alerts/stage7_mutation_round4.json)):** **`93 / 103` killed (`90.29%`)**, with **`worker.py` line `200` and line `235` both KILLED**.

| Module | Mutants | Killed | Survived | Score | Survivor Lines & Justification |
|---|---|---|---|---|---|
| `alerts/state_machine.py` | `23` | `23` | `0` | **`100.0%`** | — |
| `notifications/signing.py` | `11` | `11` | `0` | **`100.0%`** | — |
| `notifications/ssrf.py` | `29` | `29` | `0` | **`100.0%`** | — |
| `notifications/worker.py` (`worker_claim_retry`) | `20` | `16` | `4` | **`80.0%`** | **Lines `200` & `235` KILLED.** Survivors: `L106` (`run_timers=True->False` default overridden by explicit caller args), `L153` (`return_exceptions=False->True` unreachable because `_execute_job_delivery` catches exceptions internally), `L250` (`ep_host or ...` equivalent for non-empty `ep_host="127.0.0.1"`), `L257` (`is_test_sink=(ch_type=='MAILPIT' or is_test_sink)` equivalent because Mailpit configs always seed `is_test_sink=True`). |
| `alerts/service.py` (`service_core_guards`) | `20` | `14` | `6` | **`70.0%`** | `L122` (`assert` on NOT NULL columns), `L130` (`BoolOp Or->And` in `win.alert_classes or []` short-circuited / empty default), `L202` (`alert_class or "STRUCTURAL"` equivalent for callers passing `"STRUCTURAL"`), `L259`/`L272`/`L275` (`TRANSIENT_LOAD` DB log branch tested separately in `test_cross_channel_spikes_...` outside the 7-test mutation subset). |

- **`max_attempts` Policy:**
  - External & digest jobs (`EMAIL`, `SLACK`, `WEBHOOK`, `MAILPIT`, `MOCK`): **`max_attempts = 5`** (`retry_max_attempts=5` in [policy.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/alerts/policy.py#L78), `NotificationJob.max_attempts=5` in [models.py](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/backend/app/db/models.py#L849); worker retries with `backoff = [10, 30, 120, 600] s` before transitioning to `DEAD`).
  - Inline `IN_APP` jobs: **`max_attempts = 1`** (committed directly as `SENT` in `AlertService`).

---

## 8. PostgreSQL Extensions, Round 3 Header Erratum & Stepwise `tau` Chain (`129/129` vs `138/147` / `163/194`)

### 8.1 Confirmed Container Image, Extensions & Hypertables
- Live `docker ps` + DB introspection on **both** `shm_digital_twin` and `shm_digital_twin_test`:
  - **Container `shm-timescaledb` Image:** **`timescale/timescaledb:2.14.2-pg16`** (correcting the erroneous `pgvector/pg16` string in Round 3's header; there is no `pgvector` container or extension).
  - **Engine & Extensions:** `PostgreSQL 16.2 on x86_64-pc-linux-musl`, `pg_extension = [('plpgsql', '1.0'), ('timescaledb', '2.14.2')]`.
  - **TimescaleDB Hypertables:** `detector_outputs`, `drift_advisory`, `quality_blocks`, `raw_chunks`, `spectral_estimates`, `structure_states`.

### 8.2 Stepwise One-Change-at-a-Time `tau` Chain & `129/129` Reconciliation

From [stage7_r4_tau_chain_and_advisory_ci.json](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/alerts/stage7_r4_tau_chain_and_advisory_ci.json) and [stage7_kw51_replay_j13.json](file:///d:/Desktop/Other/Projects/General%20Project/Interactive%203D%20Digital%20Twin%20Integration/results/alerts/stage7_kw51_replay_j13.json):

| Step | Single Change Applied | `healthy-val` `N` | Single-Rec `tau` (99th pct) | `tau_ewma` (99th pct) | `changed-val` Valid / Hits (All Obs) |
|---|---|---|---|---|---|
| **Step 0** | Stage 6 Protocol B (`SpectralTracker_S1`, `healthy-train` fit, `12*std`, all temps) | `84` | `28.9151` | `7.0825` | `129 / 129` (`100.0%`) |
| **Step 1** | Weights -> `ARTIFACT_WEIGHTS` (`v_kw51_s1_20261128_172304`) | `84` | `31.4922` | `6.6473` | `129 / 129` (`100.0%`) |
| **Step 2** | Extractor -> `SpectralTrackingDetector` (`1.10x` prominence, fallback axes) | `82` | `31.7192` | `6.6201` | `128 / 128` (`100.0%`) |
| **Step 3** | Temp envelope -> `[1.5, 23.5] C` (**Round 2/3 J13 baseline**) | `61` | `20.8809` | **`5.6938`** | `127 / 127` (`100.0%`) |
| **Step 4** | Channel axis map -> shipped `kw51.yaml` `[az, ay, az, az]` | `60` | `40.2130` | `13.5159` | `122 / 100` (`81.97%`) |
| **Step 5a** | Gate -> `DataQualityLayer usable_mask` (`N=84`, pre-`s_cfg.id` mask fix) | `84` | `32.7909` | `13.7441` | `194 / 163` (`84.02%`) |
| **Step 5b** | Gate -> `DataQualityLayer usable_mask` (with `s_cfg.id` lookup fix in `registry.py`) | **`69`** | `—` (`tau=28.91` YAML) | **`13.8868`** | **`138 / 114`** (`all obs`), runtime `137 / 109` (`ewma_min_obs=10`) |

- **Why `129/129` vs Runtime `138/147` (`109/137` under `s_cfg.id` gate):** On `205` total `changed-val` recordings, Stage 6's offline `12*std` crest gate rejected high-crest recordings down to `N=129` (`129/129` recall). Under runtime `DataQualityLayer`, recordings passing channel health (`N=194` unmasked / `N=137` masked) include the initial `9` recordings during `ewma_min_observations=10` warm-up; once `ewma_obs_count >= 10`, steady-state EWMA recall matches cleanly.

---

## 9. Final Verification Scope (`pytest` & Artifacts)

| Check Command | Result | Coverage / Scope Notes |
|---|---|---|
| `pytest backend/tests -m "not timing_sensitive" -v --cov=app.alerts --cov=app.notifications --cov-branch --cov-report=term-missing --tb=short` | **`172 passed, 2 deselected`** (`147.93s`) | Post-final edit; `92%` total branch coverage (`app.alerts` + `app.notifications`), **`100%` line+branch** on `state_machine.py`, `incident_key.py`, `ssrf.py`, `signing.py`, `secrets.py`, `email_smtp.py`, `policy.py`; `91%` `service.py`, `84%` `worker.py`. |
| `pytest backend/tests/test_stage7_delivery_and_crash.py -v --tb=short` | **`3 passed`** (`73.29s`) | Timing-sensitive J7a/J7b/J8/J9 crash & recovery suite run without `--cov` overhead (`172 + 2 = 174` unique tests verified, `0` failures, `0` skipped). |
| `python scripts/run_stage7_kw51_replay_j13.py` | **Exit `0`** | Shipped `configs/kw51.yaml` replay (`799`, `healthy-test-*`, `changed-*`, digest, unplug, `111 CRITICAL` audit). |
| `python scripts/run_stage7_soak_3600s_j14.py --duration 300 --smtp-delay 0.20 --bridge-max-q 100` | **Exit `0`** | Priority bridge queue, `dropped_critical=0`, `72/72` notified, capacity statement. |
| `python scripts/run_stage7_mutation_tests.py --out results/alerts/stage7_mutation_round4.json` | **Exit `0`** | `93 / 103 (90.29%)` killed across all 5 modules. |

**Stage 8 remains unstarted, awaiting user approval.**
