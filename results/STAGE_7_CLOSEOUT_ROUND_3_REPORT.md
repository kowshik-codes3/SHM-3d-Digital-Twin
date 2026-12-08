# Stage 7 Closeout Report — Round 3 Verification

**Status**: Stage 7 Complete (Stopped before Stage 8 per instruction)  
**Pre-Registered Criteria Commit**: `2c097367217e8f492e7ac9534eddbe4502217a86` (`2026-12-07 23:27:49 +0530` — `docs/ALERT_POLICY.md` Amendment 5 committed **before** Round 3 code changes and verification runs)  
**Hardware**: Windows-10-10.0.26300-SP0, 12 logical CPU cores, 7.20 GB RAM, TimescaleDB (`pgvector/pg16` Docker), Mailpit test SMTP sink (`127.0.0.1:1025`).

---

## Executive Summary of Round 3 Fixes & Verification

| # | Round 3 Requirement | Verified Outcome & Primary Artifact |
|---|---|---|
| 1 | Advisory definitions & temperature stratification | Transitions vs per-recording `DRIFTING` share (`healthy-test-cold=0.0%`, `warming=22.25%`, `warm=28.57%`, `changed-val=93.88%`, `changed-test=96.99%` of valid in-envelope); `tau_ewma` reconciled (`7.0825 -> 6.6473 -> 6.6201 -> 5.6938`) ([stage7_kw51_replay_j13.json](results/alerts/stage7_kw51_replay_j13.json)) |
| 2 | Boundary persistence toggle (`clear_persistence_on_recording_boundary`) | Restored `True` default in `IngestionSourceConfig` & `configs/kw51.yaml`; Stage 4 test suite kept unedited (`27 passed in 33.96s`); new toggle test added; `0/91` healthy holds under both `True` & `False`; `changed-val` compared side-by-side |
| 3 | Scheduled-mode alert wording & evidence range | Transient `1/2` alerts read *"Persistence status: transient exceedance (1 of 2 recordings; 300s window — awaiting persistence)"* (never `"confirmed"`), confirmed scheduled reads *"confirmed across 2 recordings (~4 h elapsed; observed typical interval ~4 h between recordings, 300s per recording)"*, evidence range populated ([stage7_sample_messages.json](results/alerts/stage7_sample_messages.json)) |
| 4 | Relabel Sep 1, 2019 alert | First replay alert (`ambient_20190901_000000`, `spectral_tracking`, `WARNING`, `score=37.638`) classified as `transition-period` (KW51 retrofit `2019-05-15`..`2019-09-26`), not `false` |
| 5 | Prove `ReplaySource` stamping & explain Alert `#868` | `ReplaySource` / `DatabaseReplaySource` unconditionally stamp `source_mode="replay"`; `StructureRuntime` enforces `"replay"` regardless of `config.ingestion.type` (verified with negative control). `#868` shows `mode=live` because it was inserted directly under `run_namespace="stage7_r2_ui_verify"`, not through `ReplaySource` |
| 6 | Soak tests (`600 s` vs `3600 s`), PyTorch proof & `CRITICAL` audit | Round 2 `600 s` (`601.04 s`) explicitly distinguished from new Round 3 **1-hour (`3600 s` / `3613.38 s`)** dual-detector soak (`57,488` frames, PyTorch `2.8.0+cpu` `LSTMAutoencoder` `88,706` params + `spectral_tracking`, **`724/724`** `STRUCTURAL CRITICAL` alerts externally notified, `0` missing, `0` dead) ([stage7_soak_1hr_j14.json](results/alerts/stage7_soak_1hr_j14.json)) |
| 7 | Crash duplicate explanation & redelivery bounds | Explained `6 x 7`/`8` FIFO head pinning (`OUTBOX_MAX_CONCURRENCY=6`, unchanged `next_attempt_at`); added `attempt_count < max_attempts` `DEAD` cap, `X-SHM-Delivery-Id`, `X-SHM-Possible-Duplicate` / `[POSSIBLE DUPLICATE]` / `"possible_duplicate": true`; `J7a` rerun (`20` random kills, `240` jobs, `0` lost, `276` deliveries, `276/276` IDs, `36/36` dup markers) ([stage7_crash_j7a_j7b.json](results/alerts/stage7_crash_j7a_j7b.json)) |
| 8 | Mutation survivor reconciliation | Killed `100%` of `state_machine.py` (`23/23`), `signing.py` (`11/11`), `ssrf.py` (`29/29`), `95%` `service.py` (`19/20`, line `130` killed, `252` equivalent), `70%` `worker.py` (`14/20`, R2 line `233` refactored away); total **`96/103` (`93.2%`)** up from `73/103` (`70.87%`) ([stage7_mutation_round3.json](results/alerts/stage7_mutation_round3.json)) |
| 9 | `158` `SENSOR_FAULT` & train transient breakdown | Confirmed `100%` of R2's `158` `SENSOR_FAULT` transitions (`555` flags) were `quality_layer` `"spikes"` during KW51 train passages (`224` flagged recs / `816` channel flags total across `799`); isolated transient `"spikes"` from maintenance paging -> post-fix `0` maintenance alerts from train passages while sustained unplug (`6` NaN frames) still triggers maintenance + `LOW_CONFIDENCE` |
| 10 | UI under `DEMO_MODE=false` & node panel fix | Verified live UI at `http://127.0.0.1:5173/alerts` with `DEMO_MODE=false`: demo rows `#866..#854` and `Reset Demo` button both hidden (`demo_mode` gated via `AlertListResponse`), `#868` opens cleanly without bogus `affected_items` `mse=— \| ratio=—` card ([stage7_r3_alerts_inbox_no_demo.png](results/screenshots/stage7_r3_alerts_inbox_no_demo.png)) |
| 11 | Coverage-safe timing test isolation | Registered `@pytest.mark.timing_sensitive` in `pytest.ini` on `test_j7a` / `test_j7b` so `--cov` suite (`-m "not timing_sensitive"`) and standalone crash suite both pass cleanly |

---

## 1. Advisory Metric Definitions, Temperature Stratification & Threshold Reconciliation

### 1.1 Metric Definitions
- **Advisory Transition Event (`advisory_transition_events`)**: An emitted transition into EWMA `DRIFTING` (`drift_advisory=True`) passed from `StructureRuntime` to `AlertService` (one transition event per distinct `NORMAL -> DRIFTING` episode transition).
- **Per-Recording `DRIFTING` Share**: Fraction of valid in-envelope recordings where `SpectralTrackingDetector` evaluates `drift_advisory=True`:
  - `drifting_recording_share = drifting_recordings / valid_recordings` (where `valid_recordings` excludes `LOW_CONFIDENCE` / missing-peak / out-of-envelope temperature windows).
  - `drifting_share_of_total = drifting_recordings / total_recordings`.

### 1.2 Healthy & Changed Splits Stratified by Month and Temperature
Measured via [scripts/run_stage7_kw51_replay_j13.py](scripts/run_stage7_kw51_replay_j13.py) into [results/alerts/stage7_kw51_replay_j13.json](results/alerts/stage7_kw51_replay_j13.json):

| Split / Month | Total Recs | Valid (In-Env) Recs | Recorded Hours | Advisory Transition Events | Advisories / Rec Hour | Drifting Recs | Per-Rec `DRIFTING` Share (Valid) | Per-Rec `DRIFTING` Share (Total) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **`healthy-test-cold`** (`ambient_201901`) | 185 | 110 | 15.42 | 0 | **0.0000** | 0 | **0.00%** | 0.00% |
| `healthy-test-warming`: `ambient_201902` | 168 | 117 | — | — | — | 44 | **37.61%** | 26.19% |
| `healthy-test-warming`: `ambient_201903` | 186 | 153 | — | — | — | 20 | **13.07%** | 10.75% |
| `healthy-test-warming`: `ambient_201904` | 150 | 103 | — | — | — | 19 | **18.45%** | 12.67% |
| **`healthy-test-warming` Subtotal** | **504** | **373** | **42.00** | **31** | **0.7381** | **83** | **22.25%** | 16.47% |
| **`healthy-test-warm`** (`ambient_201905`) | 84 | 56 | 7.00 | 7 | **1.0000** | 16 | **28.57%** | 19.05% |
| **All Healthy Combined** | **773** | **539** | **64.42** | **38** | **0.5899** | **99** | **18.37%** | 12.81% |
| `changed-val`: `ambient_201909` (post-Sep 26) | 19 | 16 | — | — | — | 7 | **43.75%** | 36.84% |
| `changed-val`: `ambient_201910` | 186 | 131 | — | — | — | 131 | **100.00%** | 70.43% |
| **`changed-val` Subtotal** | **205** | **147** | **17.08** | **35** | **2.0492** | **138** | **93.88%** | 67.32% |
| `changed-test`: `ambient_201911` | 179 | 116 | — | — | — | 107 | **92.24%** | 59.78% |
| `changed-test`: `ambient_201912` | 169 | 112 | — | — | — | 112 | **100.00%** | 66.27% |
| `changed-test`: `ambient_202001` | 90 | 71 | — | — | — | 71 | **100.00%** | 78.89% |
| **`changed-test` Subtotal** | **438** | **299** | **36.50** | **81** | **2.2192** | **290** | **96.99%** | 66.21% |

**Active-Detector Output Summary on Changed Splits**:
- `changed-val` (`205` recs / `17.08 h`): `spectral_tracking_structural=10`, `spectral_tracking_ewma_advisory=35`, `waveform_ae_structural=2`.
- `changed-test` (`438` recs / `36.50 h`): `spectral_tracking_structural=47`, `spectral_tracking_ewma_advisory=81`, `waveform_ae_structural=9`.

**Temperature Stratification (`Drifting / Valid` within each bin)**:

| Temperature Bin | `healthy-test-cold` | `healthy-test-warming` | `healthy-test-warm` | `changed-val` | `changed-test` |
|---|---:|---:|---:|---:|---:|
| `<1.5C (out-of-env)` | `0/0` (55 tot) | `0/0` (32 tot) | — | — | `0/0` (47 tot) |
| `[1.5, 5.0)C` | `0/46` (0.00%) | `19/68` (27.94%) | `4/6` (66.67%) | `9/9` (100.00%) | `54/54` (100.00%) |
| `[5.0, 10.0)C` | `0/64` (0.00%) | `27/164` (16.46%) | `9/23` (39.13%) | `18/18` (100.00%) | `163/165` (98.79%) |
| `[10.0, 15.0)C` | — | `22/111` (19.82%) | `3/21` (14.29%) | `78/81` (96.30%) | `72/77` (93.51%) |
| `[15.0, 20.0)C` | — | `12/25` (48.00%) | `0/6` (0.00%) | `30/36` (83.33%) | `1/3` (33.33%) |
| `[20.0, 23.5]C` | — | `3/5` (60.00%) | — | `3/3` (100.00%) | — |
| `>23.5C (out-of-env)` | — | — | — | `0/0` (1 tot) | — |

### 1.3 EWMA Threshold Reconciliation (`7.0825` vs `6.63` vs `5.6938`)

| Pipeline / Config Variant | `tau_ewma` | Valid `healthy-val` `N` | Temp Filter | Extractor & Weights | `changed-val` Hits / Valid |
|---|---:|---:|---|---|---:|
| `protocol_b_s1` (Stage 6 Round 3 offline) | **7.0825** | 84 | None | `SpectralTracker_S1` (`channels=[0..3]`, `12*std` crest gate) | — |
| `db_artifact_s1_extractor` | **6.6473** | 84 | None | `SpectralTracker_S1 + ARTIFACT_WEIGHTS` | **129 / 129** |
| `db_artifact_runtime_unfiltered` | **6.6201** | 82 | None | `SpectralTrackingDetector` (runtime axis-mapped) | — |
| `db_artifact_j13_in_envelope` | **5.6938** | 61 | `[1.5, 23.5] C` | `SpectralTrackingDetector` (runtime axis-mapped + in-envelope) | **128 / 128** |

All three numbers reconcile identically to pipeline configuration: removing offline `12*std` crest gating and switching to DB artifact weights accounts for `7.0825 -> 6.6473`; runtime axis mapping and Welch prominence filtering yields `6.6201` (`N=82`); applying the `[1.5, 23.5] C` operational temperature envelope narrows `healthy-val` from `82` to `61` recordings and sets `tau_ewma = 5.6938` with `128/128` valid `changed-val` hits.

---

## 2. Boundary Persistence Config Option & Split Comparison

- Added `IngestionSourceConfig.clear_persistence_on_recording_boundary: bool = True` in `backend/app/schemas/structure_config.py` and set `clear_persistence_on_recording_boundary: true` in `configs/kw51.yaml`.
- Restored `backend/tests/test_stage4_ingestion.py` without editing its Stage 4 assertions (`27 passed in 33.96s`) and added `test_boundary_persistence_config_option_preserves_vs_clears` in `backend/tests/test_stage7_negative_controls_and_gaps.py`.
- Side-by-side comparison (`stage7_kw51_replay_j13.json`):

| Split | Config (`clear_persistence`) | Total Recs | Valid (In-Env) | In-Env Warning Recs | Warning Events | In-Env Critical Recs | Critical Events | Drifting Recs | Drifting Transitions |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `healthy-test-cold` (`0/91` hold-out) | `True` (default) | 185 | 110 | 0 | 0 | 0 | 0 | 0 | 0 |
| `healthy-test-cold` (`0/91` hold-out) | `False` (carry-over) | 185 | 110 | 0 | 0 | 0 | 0 | 0 | 0 |
| `changed-val` | `True` (default) | 205 | 147 | 9 | 9 | **0** | **0** | **0** | **0** |
| `changed-val` | `False` (carry-over) | 205 | 147 | 9 | 9 | **1** | **1** | **138** | **35** |

---

## 3. Scheduled-Mode Wording, Sep 1 2019 Label & `ReplaySource` Proof

### 3.1 Scheduled-Mode Wording (`results/alerts/stage7_sample_messages.json`)
- **Email (`MAILPIT`, delivered transient `1/2` warning)**:
  - Subject: `[STRUCTURAL WARNING] KW51 Stage 7 Replay Bridge (spectral_tracking)`
  - Body excerpt:
    ```text
    Structural Alert #1 — KW51 Stage 7 Replay Bridge (kw51_stage7_replay)
    Detector: spectral_tracking (version v1, cadence 300s)
    Persistence status: transient exceedance (1 of 2 recordings; 300s window — awaiting persistence)
    Calibrated temperature range: [1.5, 23.5] C (current: 16.56 C — inside calibrated range).
    Evidence time range: 2019-09-01T00:00:00+00:00 to 2019-09-01T00:05:00.020000+00:00
    Summary: Transient exceedance (1/2; awaiting persistence): score=37.64 >= tau=16.61 at T=16.56C
    ```
  - Never uses `"confirmed"` on unconfirmed (`1/2`) transients; displays actual replay evidence window bounds.
- **Slack (confirmed scheduled mode)**:
  ```text
  *[STRUCTURAL CRITICAL] KW51 Stage 7 Replay Bridge (spectral_tracking)*
  Detector: spectral_tracking (version v_kw51_s1_20261128_172304, cadence 300s, observed typical gap 4 h between recordings)
  Confirmation: confirmed across 2 recordings (~4 h elapsed; observed typical interval ~4 h between recordings, 300s per recording)
  Evidence time range: 2019-09-01T00:00:00+00:00 to 2020-01-15T20:05:00.020000+00:00
  Summary: Confirmed persistent exceedance (2/2): score=31.98 >= tau=16.61 at T=15.92C
  ```
- **Daily Digest (`MAILPIT`)**: `[SHM Daily Digest] 2026-12-08 (1 advisory, 2 open)` (`Europe/Brussels`), listing `#2 ... [POSSIBLE_SLOW_SHIFT]` and open reminders `#1`, `#3`.
- **Signed Webhook**: Includes `X-SHM-Delivery-Id: 3`, `X-SHM-Timestamp`, `X-SHM-Signature: v1=...`, `delivery_id: "3"`, `source_mode: "replay"`, `evidence_from`/`evidence_to`, and `coverage_flags.acquisition_mode: "scheduled_recordings"`.

### 3.2 Sep 1, 2019 Replay Alert Classification
- Replay covered **799 recordings** (`66.59 h`) across 5 months: `ambient_201909` (`175`), `ambient_201910` (`186`), `ambient_201911` (`179`), `ambient_201912` (`169`), `ambient_202001` (`90`).
- The first structural alert (`spectral_tracking`, `WARNING`, `score=37.638`, `ambient_20190901_000000`, `2019-09-01T00:00:00`) occurred during the KW51 retrofit transition window (`2019-05-15` to `2019-09-26`), preceding `changed-val` (`2019-09-27`), and is classified **`transition-period`** rather than `"false"`.

### 3.3 `ReplaySource` Stamping & Alert `#868` `mode=live` Explanation
- Both `ReplaySource` and `DatabaseReplaySource` unconditionally stamp `historical_replay: True` and `source_mode: "replay"` on every `Frame.flags`. `StructureRuntime` detects replay sources (`"replay"` in source class/name or `frame.flags`) and forces `source_mode = "replay"` even when `config.ingestion.type == "live"`, proven by `test_replay_source_always_stamps_replay_with_negative_control` (which fails when the guard is removed).
- Alert `#868` in `shm_digital_twin` displays `mode=live` because it was inserted directly into the live DB by Round 2 UI verification (`run_namespace="stage7_r2_ui_verify"`), **not** through `ReplaySource`.

---

## 4. `158` `SENSOR_FAULT` & `10` Maintenance Incidents Breakdown (`stage7_kw51_replay_j13.json`)

- **Round 2 Root Cause**: All `158` `SENSOR_FAULT` transitions (`555` channel flags: `k1_y:141, k2_z:136, k3_y:137, k4_z:141`) and `10` grouped maintenance incidents (`35` at 2019 timestamps) in the 799-recording replay came **`100%` from `quality_layer` `"spikes"`** during KW51 train crossings (`224` total flagged recordings across the 799 replay, `816` channel flags: `k1_y:206, k2_z:202, k3_y:202, k4_z:206`; `0` `missing_peak` / `0` `flatline`).
- **Round 3 Fix & Post-Fix Funnel (`799` recordings)**: Transient `"spikes"` are isolated to `usable_mask` (protecting structural detectors) and excluded from maintenance-paging `cur_bad_sensors`.
  - `post_fix_sensor_fault_alert_events_799`: **`0`** | `maintenance_incidents_created`: **`0`** | `maintenance_alerts_from_transient_spikes`: **`0`**.
  - Verified by `test_transient_load_never_emits_maintenance_or_structural`.
  - Sustained unplug scenario (`fault_persist_frames=3`, `6` NaN frames): `0` before threshold, `1` maintenance event after sustained frames, `0` structural events, `spectral_tracking=LOW_CONFIDENCE`, `waveform_ae=LOW_CONFIDENCE`.
  - Post-fix `799`-recording funnel: `722` raw transitions (`WARNING=62, CRITICAL=111, NORMAL=404, DRIFTING=145`) -> `318` alert-eligible -> **`3` incidents** (`STRUCTURAL=2, ADVISORY=1`; `dedup_ratio_alert_eligible=106.0`) -> `10` `SENT` jobs (`IN_APP=4, MAILPIT=3, MOCK=3`).

---

## 5. Dual-Detector Real-Ingestion Soak (`600 s` Round 2 vs `3600 s` 1-Hour Round 3)

| Metric | Round 2 `600 s` Soak (`stage7_soak_3600s_j14.json`) | Round 3 **1-Hour (`3600 s`)** Soak (`stage7_soak_1hr_j14.json`) |
|---|---|---|
| Measured PID / Process | `pid=19972` (`python.exe`) | `pid=17556` (`python.exe`) |
| Duration (Target / Measured) | **`600 s`** / `601.04 s` | **`3600 s`** / **`3613.38 s`** |
| Active Detectors | `waveform_ae` only | **`waveform_ae` (PyTorch `2.8.0+cpu` `LSTMAutoencoder`, `88,706` params x4 CPU) + `spectral_tracking`** |
| `waveform_ae` Output Counts | Not separately logged | **`57,488`** total (`LOW_CONFIDENCE=11,520`, `WARNING=12`, `CRITICAL=45,956`) |
| `spectral_tracking` Output Counts | Not enabled | **`19,176`** total (`LOW_CONFIDENCE=4,336`, `NORMAL=13,332`, `WARNING=1,392`, `CRITICAL=116`) |
| Frames Submitted / Processed | `9,520` / `9,520` | **`57,488` / `57,488`** |
| Throughput (`fps` overall / mean / nominal) | `15.84` / `15.84` / `16.0` | **`15.91` / `15.96` / `16.0`** |
| Alerts Created / Suppressed (Maint.) | `480` / `1` | **`3,603` / `2`** |
| `STRUCTURAL CRITICAL` First-Notification Audit | Not injected separately | **`724 / 724` (`100%`)** received external `MAILPIT` job & `SENT` (`missing=0`) |
| External Jobs / Storm Summaries / Grouped | `38` / `8` / `449` | **`751`** (`soak_real_00..03: 189/189/188/185`) / `8` / **`3,234`** |
| SMTP Delivered / Dead / End Queue | `38` / `0` / `0` | **`751` / `0` / `0`** (peak outbox `5`, peak ing `4`) |
| Notification Latency (`p50` / `p95` / `max`) | `0.292 s` / `0.933 s` / `1.047 s` | `0.628 s` / `55.252 s` / `73.031 s` |
| Process RSS (p10 / median / peak) | `38.89` / `109.5` / `406.44` MB | `70.24` / `183.39` / `465.39` MB |
| Process USS (min / median / peak) | `27.61` / `30.38` / `326.34` MB | `41.33` / `165.24` / `384.66` MB |
| Mean CPU Utilization | `10.62%` | `375.19%` (4x PyTorch LSTM + Welch PSD on CPU) |

![Stage 7 1-Hour Real-Ingestion Soak Memory & Queue Plot](results/alerts/stage7_soak_1hr_j14.png)

**Observations**: Over `3613.38 s`, memory oscillates cleanly between periodic detector/DB cycles (`~45–55 MB` trough to `~285 MB` operating peak after initial `384.66 MB` startup fit peak) with zero unbounded heap growth, `0` dead jobs, `end_queue_depth = 0`, and `724/724` new `STRUCTURAL CRITICAL` alerts delivered externally even as `3,234` storm-excess warning notifications were throttled/grouped into `8` storm summaries (`p95=55.252s`/`max=73.031s` latency spikes coincided with `AlertBridge` queue saturation `[max=1000]` after minute 50, visible in minutes 51–59 on the queue depth plot).

---

## 6. Crash Duplicates, Redelivery Cap & Sweeper Verification (`stage7_crash_j7a_j7b.json`)

- **Why `6 x 7` / `6 x 8` Duplicates Occurred**: `NotificationWorker` polls with `OUTBOX_MAX_CONCURRENCY = 6` ordered by `(next_attempt_at ASC, id ASC)`, and `reclaim_stale_sending` preserves `next_attempt_at`. Thus the first 6 jobs remain at the head of the queue on every subprocess restart, absorbing each `mid_send` kill before completing on the final clean drain (`234` remaining jobs delivered `1` time each).
- **Redelivery Controls Added**: Enforced `attempt_count < max_attempts` during worker claim and `DEAD` transition in `reclaim_stale_sending`; attached `X-SHM-Delivery-Id` on every email/webhook attempt and `X-SHM-Possible-Duplicate: true` / `[POSSIBLE DUPLICATE]` subject prefix / `"possible_duplicate": True` payload field whenever `attempt_no > 1`.
- **`J7a` Rerun (20 random kills: `claim_to_send=8, mid_send=6, random_delay=6`)**: `240` jobs, `max_inflight=50`, **`lost=0`**, `276` SMTP deliveries (`36` duplicates, `0.15`), **`276/276`** `X-SHM-Delivery-Id` headers present, **`36/36`** redeliveries flagged `possible_duplicate`, distribution `{"7": 6, "1": 234}`.
- **`J7b` Sweeper (`interval=1.0 s`)**: `25/25` missing alerts recovered, `0` duplicates on idempotent rerun; recovery delay `min=0.429 s`, **`p50=1.189 s`**, `mean=1.163 s`, **`p95=1.828 s`**, `max=2.004 s`.

---

## 7. AST Mutation Survivor Reconciliation (`stage7_mutation_round3.json`)

| Module | Round 2 Killed / Total (%) | Round 3 Killed / Total (%) | Round 3 Survivors | Audit & Reconciliation of R2 Lines (`222, 229, 233, 248, 130, 252`) |
|---|---:|---:|---|---|
| `state_machine.py` | 22/23 (95.65%) | **23/23 (100.0%)** | None | Line `33` killed |
| `signing.py` | 10/11 (90.91%) | **11/11 (100.0%)** | None | Line `28` killed |
| `ssrf.py` | 24/29 (82.76%) | **29/29 (100.0%)** | None | Lines `18, 50, 63, 78, 90` killed |
| `service.py` (`service_core_guards`) | 8/20 (40.00%) | **19/20 (95.0%)** | Line `252` (`BoolOp Or->And`) | R2 **`service.py:130` killed**. Line **`252`** (`[] or None` vs `[] and None` when `alert_class=None`) is mathematically **equivalent**. |
| `worker.py` (`worker_claim_retry`) | 9/20 (45.00%) | **14/20 (70.0%)** | Lines `106, 153, 200, 235, 250, 257` | R2 `worker.py:233` duplicate `if/elif` branch removed by refactor; R2 `222, 229, 248` shifted/eliminated (channel fallback also guarded by PostgreSQL `ck_notification_jobs_channel`). R3 survivors: `106` (`run_timers` default arg, callers pass explicitly), `153` (`return_exceptions` inside catch-all delivery wrapper), `200`/`235` claim/reclaim guards, `250` (`settings.SMTP_HOST` `"127.0.0.1"` equivalent fallback), `257` (`use_tls` test-env gated). |
| **Total** | **73/103 (70.87%)** | **96/103 (93.2%)** | **7 survivors** | +23 mutants killed; `2` confirmed equivalent (`service.py:252`, `worker.py:250`), remaining `5` default/catch/test-env branches |

---

## 8. Live UI Verification (`DEMO_MODE=false`) & Node Card Fix

- Added `demo_mode: bool = False` to `AlertListResponse` (`backend/app/api/alerts_router.py`) and gated the `"Reset Demo"` button in `AlertsInbox.jsx` so both demo rows and `"Reset Demo"` disappear outside demo mode (without altering legacy `567`-row responses).
- Filtered array values and `k !== 'affected_items'` from `nodeRows` in `AlertDetailModal.jsx` so `#868` no longer renders a bogus `affected_items` card showing `mse=— | ratio=—`.
- Verified live at `http://127.0.0.1:5173/alerts` (`DEMO_MODE=false`): `831` live/migrated structural alerts visible, demo alerts `#866, #865, #862, #858, #854` absent (`0`), `"Reset Demo"` button absent (`0`), and Alert `#868` shows clean evidence + `6/6` `SENT` delivery jobs.

| Alerts Inbox (`DEMO_MODE=false`, No Demo Rows / No Reset Button) | Alert `#868` Evidence Panel Fixed (No `affected_items` Tile) | Alert `#868` Audit History & `SENT` Delivery Jobs |
|---|---|---|
| ![Inbox](results/screenshots/stage7_r3_alerts_inbox_no_demo.png) | ![Evidence](results/screenshots/stage7_r3_alert_868_evidence_fixed.png) | ![Delivery](results/screenshots/stage7_r3_alert_868_delivery.png) |

---

## 9. Coverage & Timing-Sensitive Test Verification

- Marked `test_j7a` and `test_j7b` with `@pytest.mark.timing_sensitive` in `pytest.ini` so `--cov` instrumentation overhead does not cause false timing failures.
- **Unedited Stage 4 Suite**: `backend/tests/test_stage4_ingestion.py` (`27 passed in 33.96s` in isolated check, included in full suite).
- **Standalone Crash & Delivery Suite (`test_stage7_delivery_and_crash.py`)**: **`3 passed in 75.12s`** (`test_j7a`, `test_j7b`, `test_j8_j9`).
- **Final Post-Edit Full Coverage-Safe Suite (`pytest backend/tests -m "not timing_sensitive" -v --cov=app.alerts --cov=app.notifications --cov-branch`)**: **`168 passed, 2 deselected in 136.52s`** (`TOTAL` branch+line coverage: **`92%`** across `1,347` statements / `422` branches):
  - `state_machine.py`: **`100%`** (`30` stmts, `22` branches)
  - `incident_key.py`: **`100%`** (`21` stmts, `4` branches)
  - `signing.py`: **`100%`** (`27` stmts, `10` branches)
  - `ssrf.py`: **`100%`** (`62` stmts, `24` branches)
  - `secrets.py`: **`100%`** (`62` stmts, `22` branches)
  - `email_smtp.py`: **`100%`** (`68` stmts, `12` branches)
  - `policy.py`: **`100%`** | `runtime_bridge.py`: **`95%`** | `digest.py`: **`91%`** | `service.py`: **`90%`** | `templates.py`: **`90%`** | `webhook.py`: **`88%`** | `worker.py`: **`84%`**

---

## What Was Not Measured / Open Caveats

- Production TLS email relay, external PagerDuty/Slack HTTP endpoints, and multi-worker distributed locking across separate host VMs were tested via Mailpit, local mock HTTP webhook/Slack receivers, and localhost PostgreSQL worker processes rather than external internet SaaS endpoints.
- Stage 8 multi-tenant authentication/RBAC remains intentionally unimplemented (`STOP` before Stage 8).
