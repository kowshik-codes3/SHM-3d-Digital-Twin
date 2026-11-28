# Database Inventory & SQLite to PostgreSQL/TimescaleDB Migration Specification

## 1. Existing SQLite Database Schema (`data/shm.db`)

### 1.1 Table: `alerts`
- **Total Rows in Production Database (`data/shm.db`):** 567 rows
- **DDL Definition:**
  ```sql
  CREATE TABLE alerts (
      id                    INTEGER PRIMARY KEY AUTOINCREMENT,
      structure_id          TEXT    NOT NULL,
      structure_name        TEXT    NOT NULL,
      timestamp             REAL    NOT NULL,   -- Unix epoch seconds (float)
      system_status         TEXT    NOT NULL,   -- 'WARNING' | 'CRITICAL'
      localized_defect_node TEXT,               -- Sensor node ID or NULL
      nodes_json            TEXT    NOT NULL,   -- JSON blob: per-node snapshot (mse, threshold, ratio, status)
      acknowledged          INTEGER NOT NULL DEFAULT 0, -- 0 = False, 1 = True
      created_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')) -- ISO 8601 UTC string
  );
  ```

### 1.2 Column Specifications
| Column Name | SQLite Type | Nullable | Default | Description & Semantics |
|:---|:---|:---:|:---|:---|
| `id` | `INTEGER` | NO | AUTOINCREMENT | Surrogate primary key. |
| `structure_id` | `TEXT` | NO | None | Unique structure identifier (e.g. `bridge_demo_01`, `kw51`). |
| `structure_name` | `TEXT` | NO | None | Human-readable structure display name. |
| `timestamp` | `REAL` | NO | None | Event occurrence time in POSIX epoch seconds (float64, microsecond precision). |
| `system_status` | `TEXT` | NO | None | Anomaly severity level: `'WARNING'` or `'CRITICAL'`. |
| `localized_defect_node` | `TEXT` | YES | NULL | Sensor identifier of the localized fault epicentre (or NULL if non-localized). |
| `nodes_json` | `TEXT` | NO | None | Stringified JSON dictionary of per-sensor metrics snapshot. |
| `acknowledged` | `INTEGER` | NO | `0` | Boolean flag (0 = unacknowledged, 1 = acknowledged by operator). |
| `created_at` | `TEXT` | NO | Current UTC ISO | Audit timestamp when the row was written to SQLite. |

### 1.3 Indexes
1. `idx_alerts_structure`: `ON alerts(structure_id, timestamp DESC)`
2. `idx_alerts_status`: `ON alerts(system_status, acknowledged)`

### 1.4 Foreign Keys & Constraints
- No foreign keys exist in the SQLite `alerts` table.
- System table `sqlite_sequence` tracks `name = 'alerts'`, `seq = 567`.

---

## 2. Code Touchpoints with SQLite

### 2.1 Direct SQLite References in Codebase
1. **`backend/app/db/database.py`:**
   - Imports `sqlite3`.
   - `DatabaseManager`: Manages connection lifecycle (`sqlite3.connect`), sets `check_same_thread=False`, row factory `sqlite3.Row`.
   - Executes PRAGMAs: `PRAGMA journal_mode=WAL;` and `PRAGMA foreign_keys=ON;`.
   - Contains schema creation DDL in `_create_schema()`.
2. **`backend/app/db/alert_repository.py`:**
   - Implements CRUD operations on `alerts` table.
   - Uses `?` parameter syntax.
   - Relies on `cursor.lastrowid` to retrieve inserted ID.
   - Encodes/decodes JSON strings manually (`json.dumps`, `json.loads`).
   - Translates boolean `acknowledged` to integer `1` / `0`.
   - Aggregation queries:
     - `SUM(CASE WHEN system_status='CRITICAL' THEN 1 ELSE 0 END)`
     - `SUM(CASE WHEN system_status='WARNING' THEN 1 ELSE 0 END)`
     - `SUM(acknowledged)`
     - `SUM(CASE WHEN acknowledged=0 THEN 1 ELSE 0 END)`
3. **`backend/app/main.py`:**
   - Imports `DatabaseManager` and `AlertRepository`.
   - Instantiates `app_state.db` and `app_state.alert_repo`.
   - Lifespan handler calls `app_state.db.init()` and `app_state.db.close()`.
   - Exposes REST endpoints:
     - `GET /api/v1/alerts`
     - `GET /api/v1/alerts/stats`
     - `GET /api/v1/alerts/{alert_id}`
     - `POST /api/v1/alerts/{alert_id}/acknowledge`
4. **`backend/app/core/structure_registry.py`:**
   - Injects `alert_repository: Optional[AlertRepository]`.
   - Deduplicates alert persistence: calls `insert_alert()` only on status escalation (`CRITICAL` or `WARNING`) and prevents duplicate inserts while status remains unchanged.
5. **`backend/tests/test_phase4_persistence.py`:**
   - 14 tests exercising `DatabaseManager`, `AlertRepository`, schema creation, pagination, filtering, aggregation, and HTTP endpoints.
   - Queries `sqlite_master` directly in `test_schema_created`.

---

## 3. Alert / Incident Ownership, Lifecycle & Presentation

### 3.1 Domain Ownership
- **Persistence Gateway:** `AlertRepository` (`backend/app/db/alert_repository.py`).
- **Trigger Origin:** Anomaly detection engine via `StructureRuntime.process_telemetry()` (`backend/app/core/structure_registry.py`) and pluggable detectors (`spectral_tracking`, `waveform_ae`).

### 3.2 State Machine & Lifecycle
- **Severities:** `WARNING` (transient exceedance, non-critical flare) and `CRITICAL` (confirmed structural anomaly meeting persistence criteria $P \ge 3$ or $K \ge 2$).
- **Workflow State:**
  - `acknowledged = false` (Active unreviewed incident)
  - `acknowledged = true` (Operator reviewed via `POST /api/v1/alerts/{id}/acknowledge`)
- *Note:* In Stage 4, `QualityEvent` records (sensor hardware faults, flatline, clock jumps) were introduced in `backend/app/quality/models.py`. They currently reside in an in-memory ring buffer, preparing for unified event reconciliation in Stage 5.

### 3.3 Frontend Utilization
- **`AlertsInbox.jsx` (Incident Console):** Defcon triage counters, filter tabs (`ALL`, `CRITICAL`, `WARNING`, `UNACK`), search, pagination, and one-click operator acknowledgment.
- **`AlertDetailModal.jsx` (AI Incident Dossier):** Displays per-sensor divergence snapshot, ratio vs. threshold, localized node identification, and emergency mitigation protocols.
- **`FleetGrid.jsx`:** Shows active alert badges and warning pills on fleet structure cards.
- **`LiveTwin.jsx`:** Real-time 3D canvas HUD showing alert flare banners and audio-visual pulses.
- **`AppShell.jsx`:** Top navbar alert badge showing live unacknowledged incident count.

---

## 4. SQLite vs. PostgreSQL/TimescaleDB Discrepancies & Mitigation

| Behavioral Area | SQLite Behavior | PostgreSQL / TimescaleDB Behavior | Mitigation in Ported Codebase |
|:---|:---|:---|:---|
| **Parameter Markers** | `?` positional parameters | `$1, $2, ...` (asyncpg) or `:named` (SQLAlchemy) | Use SQLAlchemy 2.0 async Core/ORM or repository abstraction with `:param` bindings. |
| **Primary Keys** | `INTEGER PRIMARY KEY AUTOINCREMENT`, returns `cursor.lastrowid` | `BIGINT GENERATED ALWAYS AS IDENTITY`, returns `RETURNING id` | Use `bigint` with `Identity()` and `.returning(Table.c.id)` in SQLAlchemy. |
| **Timestamps & Timezones** | Epoch seconds float (`REAL`) or naive text string (`TEXT`) | `TIMESTAMPTZ` (UTC with timezone offset) | Convert float epoch / ISO strings to timezone-aware Python `datetime.datetime` with `timezone.utc`. |
| **JSON Columns** | Plain text (`TEXT`), requiring `json.dumps()`/`json.loads()` | Native binary `JSONB` with indexable containment operators | Use SQLAlchemy `JSONB` or `JSON(none_as_null=True)`; automatic dict serialization. |
| **Booleans** | Integers `0` and `1` | Native `BOOLEAN` (`TRUE` / `FALSE`) | Use Python `bool`; Postgres automatically validates booleans. |
| **String Filtering & Case** | ASCII `LIKE` is case-insensitive | `LIKE` is case-sensitive | Use `ILIKE` or `LOWER(col) = LOWER(:val)` for status filtering. |
| **Boolean Aggregation** | `SUM(acknowledged)` evaluates integer 0/1 | `SUM(bool)` raises type error in Postgres | Use `COUNT(*) FILTER (WHERE acknowledged)` or `SUM(CASE WHEN acknowledged THEN 1 ELSE 0 END)`. |
| **Implicit Ordering** | Falls back to internal `rowid` ordering if omitted | Arbitrary physical page order without explicit `ORDER BY` | Enforce explicit deterministic sorting: `ORDER BY timestamp DESC, id DESC`. |
| **Connection Pooling & Concurrency** | Single-file locking; `asyncio.Lock()` | Robust connection pool (`asyncpg`, pool size 10–20, max overflow 10) | Connection pooling configured via environment variables (`DATABASE_POOL_SIZE`, `DATABASE_MAX_OVERFLOW`). |
| **Foreign Key Enforcement** | Requires `PRAGMA foreign_keys = ON;` per connection | Enforced natively by database engine | Standard relational constraints and cascading rules. |
| **Schema Introspection** | Queries `sqlite_master` | Queries `information_schema` or `pg_catalog` | Abstract schema tests to check database via `inspect(engine)` or portable SQLAlchemy metadata. |
