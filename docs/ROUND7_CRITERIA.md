# Stage 6 Round 7 Pre-Registered Criteria & Methodology

**Status**: Pre-Registered & Committed Prior to Any Stage 6 Round 7 Code Changes, Migrations, or Verification Runs  
**Scope**: Closeout governance & runtime integrity (`results/eval_v6/`), `NO_VALID_CALIBRATION` safety state, PostgreSQL `ACTIVE` promotion-audit constraint/trigger, J7b isolated timing bound, and post-hoc Gate 3 disclosure.

---

## 1. Active Versions Inventory, `NO_VALID_CALIBRATION` Safety State, and Axis-Map Mismatch Refusal
1. **Complete Inventory**:
   - Inspect and record every configured YAML structure and DB structure (`bridge_demo_01`, `bridge_demo`, `building_demo`, `kw51`, `kw51_lifecycle`) in `results/eval_v6/active_versions_inventory.json`: `structure_id`, `detector_id`, active `version` (if any), `status`, stored `axis_map` / config `channel_axes`, `artifact_hash`, `threshold_source`, `promoted_by`, `promoted_at`, and `calibration_provenance` (including Round 4 `SUPERSEDED` flag).
   - Explicitly document `kw51_lifecycle`'s incumbent `v_kw51_s1_20261128_172304` (`model_hash=8e6078bf...`), marked `SUPERSEDED` in Round 4 (`results/eval_v3/superseded_manifest.json`) due to legacy `[ay, az, ay, az]` axes vs HDF5 `[az, ay, az, az]`.
2. **Invalidation & `NO_VALID_CALIBRATION` State**:
   - Add `NO_VALID_CALIBRATION` to `StructureLifecycleState`, `VALID_TRANSITIONS`, `STRUCTURAL_SUPPRESSED_STATES`, and PostgreSQL `ck_structures_lifecycle_state`.
   - Retire `v_kw51_s1_20261128_172304` with an explicit audit record (`MODEL_ROLLBACK` / superseded invalidation reason), clear invalid `active_detector_versions`, and set any structure with no valid calibrated `ACTIVE` version (`kw51`, `kw51_lifecycle`, and uncalibrated runtimes missing an `ACTIVE` validated model) into **`NO_VALID_CALIBRATION`**.
   - Transitions allowed FROM `NO_VALID_CALIBRATION`: `{LEARNING, READY_TO_CALIBRATE, CALIBRATING, RECALIBRATING, RETIRED}` (NEVER directly to `LIVE`).
   - Behavior in `NO_VALID_CALIBRATION`:
     - **Structural alarms OFF**: `is_structural_alarm_suppressed("NO_VALID_CALIBRATION") == True`; `AlertService` suppresses `STRUCTURAL` alerts while keeping `MAINTENANCE` (`SENSOR_FAULT`, `SOURCE_DOWN`, `DB_DEGRADED`) active; structural detector outputs cannot emit `WARNING`/`CRITICAL` and emit `LOW_CONFIDENCE`.
     - **Data-quality and source alerts ON**: `QualityLayer`, sensor fault checks, and source/DB alerts remain fully active; `compute_payload_status` returns `SENSOR_FAULT` when faulted and surfaces `LOW_CONFIDENCE` / `NO_VALID_CALIBRATION` otherwise.
     - **Explicit `LOW_CONFIDENCE` Reason in Payload & UI**: Telemetry payload, `GET /api/v1/structures`, `GET /api/v1/structures/{id}/lifecycle`, and the frontend UI (`AppShell.jsx`, `LiveTwin.jsx`, `StatusPanel.jsx`, `LifecycleView.jsx`) display `NO_VALID_CALIBRATION` and the explicit `low_confidence_reason`.
3. **Runtime Axis-Map Mismatch Refusal + Negative Controls**:
   - `apply_active_detector_version()` and `load_detector_artifacts()` in `backend/app/detectors/registry.py` extract the config accelerometer axis map `[s.axis for s in config.sensors if s.axis is not None]` (falling back to HDF5 channel-name derivation when configured) and compare against artifact `channel_axes` / `axis_map` / `refined_modes` / `holdout_metrics`.
   - Refuse loudly (`ValueError`) whenever:
     - artifact axis map differs from structure config axis map (e.g., `[ay, az, ay, az]` vs `[az, ay, az, az]`, or `[az, ay, az]` vs `[az, ay, az, az]`);
     - `refined_modes` references an axis absent from config channel axes or channel dimensions mismatch covariance/regressors;
     - artifact metadata / manifest is marked `SUPERSEDED` or non-`ACTIVE`.
   - When startup DB loading (`load_active_versions_from_db`) rejects or finds no valid `ACTIVE` version for a structure, that structure enters `NO_VALID_CALIBRATION` with explicit `LOW_CONFIDENCE` reason.
   - Negative-control tests prove axis mismatch fails loudly and uncalibrated structures suppress structural alerts while firing data-quality/source alerts.

---

## 2. Database-Level Constraint & Trigger on `detector_versions` Activation
- Deliver Alembic migration `007_round7_db_guards.py` (taking a pre-migration `pg_dump` backup first):
  1. Extend `ck_structures_lifecycle_state` CHECK constraint with `'NO_VALID_CALIBRATION'`.
  2. Add `CHECK` constraint `ck_detector_versions_active_has_promotion` on `detector_versions`:
     `status <> 'ACTIVE' OR (promoted_by IS NOT NULL AND length(btrim(promoted_by)) > 0 AND promoted_at IS NOT NULL)`.
  3. Add PostgreSQL PL/pgSQL **`DEFERRABLE INITIALLY DEFERRED` constraint trigger** `trg_detector_versions_require_promotion_audit` (`AFTER INSERT OR UPDATE FOR EACH ROW WHEN (NEW.status = 'ACTIVE')`) requiring an existing row in `audit_log` with `target_type = 'DETECTOR_VERSION'`, matching `structure_id`, and either `(action = 'MODEL_PROMOTION' AND target_id = NEW.detector_id || ':' || NEW.version)` or `(action = 'MODEL_ROLLBACK' AND target_id LIKE NEW.detector_id || ':%->' || NEW.version)`.
- Verify both DB constraints in PostgreSQL: prove a direct `INSERT`/`UPDATE` setting `status = 'ACTIVE'` without promotion fields or without a matching `audit_log` row is rejected at the database level.

---

## 3. J7b Sweeper Bound & Isolated Verification (`ALERT_POLICY.md` Amendment 8)
- Update `test_j7b_sweeper_recovers_missing_alerts_idempotently` assertion from fixed `configured_interval_sec + 1.5` (`2.5 s`) to `4.0 * configured_sweeper_interval_sec` (`4.0 s` when `interval = 1.0 s`) per `docs/ALERT_POLICY.md` Amendment 8.
- Run `J7b` in isolation (`python -m pytest backend/tests/test_stage7_delivery_and_crash.py::test_j7b_sweeper_recovers_missing_alerts_idempotently -v`) and report measured `recovered`, `idempotent_rerun`, and `(min, p50, mean, p95, max)` recovery delays.

---

## 4. Post-Hoc Gate 3 (`1.5%` Limit) Labeling
- Explicitly label Gate 3 Residual Scatter `1.5%` (`scatter_limit = 0.015`) as **`[POST-HOC] (Amendment 2)`** (`limit_origin: "POST_HOC (Amendment 2, commit 38c027b)"`) in `backend/app/calibration/evaluator.py`, `backend/app/api/lifecycle_router.py`, `frontend/shm-dashboard/src/components/LifecycleView.jsx` Review screen, and `docs/CLAIMS_LEDGER_V3.md`.

All Round 7 evidence outputs write to `results/eval_v6/`.
