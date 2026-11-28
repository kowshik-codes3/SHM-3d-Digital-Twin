"""002_stage5_timescale_schema: Stage 5 relational tables, TimescaleDB hypertables, and alerts FK.

Revision ID: 002_stage5_timescale_schema
Revises: 001_baseline_schema
Create Date: 2026-11-27
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "002_stage5_timescale_schema"
down_revision: Union[str, None] = "001_baseline_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── 1. Regular Relational Tables ───────────────────────────────────────────

    op.create_table(
        "users",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("email", sa.String(255), nullable=False, unique=True),
        sa.Column("full_name", sa.String(255), nullable=False),
        sa.Column("role", sa.String(32), nullable=False, server_default="OPERATOR"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_users_org", "users", ["org_id"])

    op.create_table(
        "structures",
        sa.Column("structure_id", sa.String(64), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("structure_type", sa.String(64), nullable=False),
        sa.Column("location", postgresql.JSONB, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_structures_org_struct", "structures", ["org_id", "structure_id"])

    op.create_table(
        "sensors",
        sa.Column("structure_id", sa.String(64), sa.ForeignKey("structures.structure_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("sensor_id", sa.String(64), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("sensor_type", sa.String(32), nullable=False),
        sa.Column("axis", sa.String(8), nullable=True),
        sa.Column("unit", sa.String(16), nullable=False),
        sa.Column("sampling_rate_hz", sa.Float, nullable=False),
        sa.Column("position_xyz", postgresql.JSONB, nullable=True),
        sa.Column("mesh_name", sa.String(128), nullable=True),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_sensors_org_struct", "sensors", ["org_id", "structure_id"])

    op.create_table(
        "detector_versions",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("structure_id", sa.String(64), sa.ForeignKey("structures.structure_id", ondelete="CASCADE"), nullable=False),
        sa.Column("detector_id", sa.String(64), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("artifact_path", sa.Text, nullable=False),
        sa.Column("training_range_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("training_range_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("temperature_min_c", sa.Float, nullable=True),
        sa.Column("temperature_max_c", sa.Float, nullable=True),
        sa.Column("calibration_coverage", sa.Float, nullable=True),
        sa.Column("training_hours", sa.Float, nullable=True),
        sa.Column("params_hash", sa.String(64), nullable=False),
        sa.Column("git_hash", sa.String(40), nullable=False),
        sa.Column("metrics_summary", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('CANDIDATE', 'ACTIVE', 'RETIRED')", name="ck_detector_versions_status"),
        sa.UniqueConstraint("structure_id", "detector_id", "version", name="uq_detector_version"),
    )
    op.create_index("idx_detector_versions_org_struct", "detector_versions", ["org_id", "structure_id"])

    op.create_table(
        "recordings",
        sa.Column("recording_id", sa.String(128), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("structure_id", sa.String(64), sa.ForeignKey("structures.structure_id", ondelete="CASCADE"), nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_sec", sa.Float, nullable=False),
        sa.Column("state_label", sa.String(64), nullable=True),
        sa.Column("temperature_summary", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("quality_summary", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_recordings_org_struct", "recordings", ["org_id", "structure_id"])
    op.create_index("idx_recordings_struct_start", "recordings", ["structure_id", sa.text("start_time DESC")])

    op.create_table(
        "events",
        sa.Column("event_id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("structure_id", sa.String(64), sa.ForeignKey("structures.structure_id", ondelete="CASCADE"), nullable=False),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detector_id", sa.String(64), nullable=True),
        sa.Column("sensor_id", sa.String(64), nullable=True),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("evidence", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("status", sa.String(32), nullable=False, server_default="OPEN"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "type IN ('STRUCTURAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE', 'SOURCE_DOWN', 'DB_DEGRADED', 'GAP')",
            name="ck_events_type",
        ),
        sa.CheckConstraint("severity IN ('INFO', 'WARNING', 'CRITICAL')", name="ck_events_severity"),
    )
    op.create_index("idx_events_org_struct", "events", ["org_id", "structure_id"])
    op.create_index("idx_events_struct_started", "events", ["structure_id", sa.text("started_at DESC")])
    op.create_index("idx_events_type_sev", "events", ["type", "severity"])

    # Link existing alerts table to events without cascading deletes (Rule 1 from Stage 5.0)
    op.create_foreign_key(
        "fk_alerts_event",
        "alerts",
        "events",
        ["event_id"],
        ["event_id"],
        ondelete="RESTRICT",
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("user_id", sa.String(64), nullable=True),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_type", sa.String(64), nullable=False),
        sa.Column("target_id", sa.String(128), nullable=False),
        sa.Column("details", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_audit_org_created", "audit_log", ["org_id", sa.text("created_at DESC")])
    op.create_index("idx_audit_target", "audit_log", ["target_type", "target_id"])

    # ── 2. TimescaleDB Hypertables ─────────────────────────────────────────────

    op.create_table(
        "raw_chunks",
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("source_id", sa.String(64), nullable=False),
        sa.Column("seq", sa.BigInteger, nullable=False),
        sa.Column("org_id", sa.String(64), nullable=False, server_default="default_org"),
        sa.Column("fs", sa.Float, nullable=False),
        sa.Column("n_samples", sa.Integer, nullable=False),
        sa.Column("sensor_ids", postgresql.ARRAY(sa.Text), nullable=False),
        sa.Column("sample_format", sa.String(16), nullable=False, server_default="float32"),
        sa.Column("payload", sa.LargeBinary, nullable=False),
        sa.Column("quality_flags", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("recording_id", sa.String(128), nullable=True),
        sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"),
        sa.Column("checksum_sha256", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("structure_id", "source_id", "time", "seq", name="pk_raw_chunks"),
        sa.CheckConstraint("sample_format IN ('float32', 'int16', 'int32')", name="ck_raw_chunks_sample_format"),
    )
    op.execute("ALTER TABLE raw_chunks ALTER COLUMN payload SET STORAGE EXTERNAL;")
    op.execute("SELECT create_hypertable('raw_chunks', 'time', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE);")
    op.create_index("idx_raw_chunks_org_struct", "raw_chunks", ["org_id", "structure_id"])
    op.create_index("idx_raw_chunks_struct_time", "raw_chunks", ["structure_id", sa.text("time DESC")])

    op.create_table(
        "quality_blocks",
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("sensor_id", sa.String(64), nullable=False),
        sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"),
        sa.Column("org_id", sa.String(64), nullable=False, server_default="default_org"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("score", sa.Float, nullable=False),
        sa.Column("reasons", postgresql.ARRAY(sa.Text), nullable=False, server_default="{}"),
        sa.Column("metrics", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.PrimaryKeyConstraint("structure_id", "sensor_id", "run_namespace", "time", name="pk_quality_blocks"),
        sa.CheckConstraint("status IN ('OK', 'DEGRADED', 'FAULT', 'OFFLINE')", name="ck_quality_blocks_status"),
    )
    op.execute("SELECT create_hypertable('quality_blocks', 'time', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE);")
    op.create_index("idx_quality_blocks_org_struct", "quality_blocks", ["org_id", "structure_id"])
    op.create_index("idx_quality_blocks_struct_sensor_time", "quality_blocks", ["structure_id", "sensor_id", sa.text("time DESC")])

    op.create_table(
        "spectral_estimates",
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("detector_id", sa.String(64), nullable=False),
        sa.Column("detector_version", sa.String(32), nullable=False),
        sa.Column("mode_name", sa.String(64), nullable=False),
        sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"),
        sa.Column("org_id", sa.String(64), nullable=False, server_default="default_org"),
        sa.Column("frequency_hz", sa.Float, nullable=False),
        sa.Column("peak_power", sa.Float, nullable=False),
        sa.Column("peak_width", sa.Float, nullable=False),
        sa.Column("temperature_c", sa.Float, nullable=True),
        sa.Column("temperature_confidence", sa.Float, nullable=True),
        sa.Column("available", sa.Boolean, nullable=False, server_default="true"),
        sa.PrimaryKeyConstraint("structure_id", "detector_id", "detector_version", "mode_name", "run_namespace", "time", name="pk_spectral_estimates"),
    )
    op.execute("SELECT create_hypertable('spectral_estimates', 'time', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE);")
    op.create_index("idx_spectral_estimates_org_struct", "spectral_estimates", ["org_id", "structure_id"])
    op.create_index("idx_spectral_estimates_mode_time", "spectral_estimates", ["structure_id", "mode_name", sa.text("time DESC")])

    op.create_table(
        "detector_outputs",
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("detector_id", sa.String(64), nullable=False),
        sa.Column("detector_version", sa.String(32), nullable=False),
        sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"),
        sa.Column("org_id", sa.String(64), nullable=False, server_default="default_org"),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("score", sa.Float, nullable=False),
        sa.Column("score_detail", postgresql.JSONB, nullable=False, server_default="{}"),
        sa.Column("reason", sa.Text, nullable=True),
        sa.Column("cadence_seconds", sa.Float, nullable=False),
        sa.Column("confidence", sa.Float, nullable=False, server_default="1.0"),
        sa.PrimaryKeyConstraint("structure_id", "detector_id", "detector_version", "run_namespace", "time", name="pk_detector_outputs"),
        sa.CheckConstraint(
            "state IN ('NORMAL', 'WARNING', 'CRITICAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE')",
            name="ck_detector_outputs_state",
        ),
    )
    op.execute("SELECT create_hypertable('detector_outputs', 'time', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE);")
    op.create_index("idx_detector_outputs_org_struct", "detector_outputs", ["org_id", "structure_id"])
    op.create_index("idx_detector_outputs_struct_state_time", "detector_outputs", ["structure_id", "state", sa.text("time DESC")])

    op.create_table(
        "structure_states",
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"),
        sa.Column("org_id", sa.String(64), nullable=False, server_default="default_org"),
        sa.Column("combined_state", sa.String(16), nullable=False),
        sa.Column("contributing_detector_ids", postgresql.ARRAY(sa.Text), nullable=False, server_default="{}"),
        sa.Column("reasons", postgresql.ARRAY(sa.Text), nullable=False, server_default="{}"),
        sa.Column("is_periodic_snapshot", sa.Boolean, nullable=False, server_default="false"),
        sa.PrimaryKeyConstraint("structure_id", "run_namespace", "time", name="pk_structure_states"),
        sa.CheckConstraint(
            "combined_state IN ('NORMAL', 'WARNING', 'CRITICAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE')",
            name="ck_structure_states_state",
        ),
    )
    op.execute("SELECT create_hypertable('structure_states', 'time', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE);")
    op.create_index("idx_structure_states_org_struct", "structure_states", ["org_id", "structure_id"])
    op.create_index("idx_structure_states_struct_time", "structure_states", ["structure_id", sa.text("time DESC")])

    op.create_table(
        "drift_advisory",
        sa.Column("time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("detector_id", sa.String(64), nullable=False),
        sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"),
        sa.Column("org_id", sa.String(64), nullable=False, server_default="default_org"),
        sa.Column("ewma_value", sa.Float, nullable=False),
        sa.Column("cusum_value", sa.Float, nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("structure_id", "detector_id", "run_namespace", "time", name="pk_drift_advisory"),
        sa.CheckConstraint("state IN ('STABLE', 'DRIFTING')", name="ck_drift_advisory_state"),
    )
    op.execute("SELECT create_hypertable('drift_advisory', 'time', chunk_time_interval => INTERVAL '7 days', if_not_exists => TRUE);")
    op.create_index("idx_drift_advisory_org_struct", "drift_advisory", ["org_id", "structure_id"])
    op.create_index("idx_drift_advisory_struct_state_time", "drift_advisory", ["structure_id", "state", sa.text("time DESC")])


def downgrade() -> None:
    # 1. Remove FK from alerts
    op.drop_constraint("fk_alerts_event", "alerts", type_="foreignkey")

    # 2. Drop Hypertables
    op.drop_table("drift_advisory")
    op.drop_table("structure_states")
    op.drop_table("detector_outputs")
    op.drop_table("spectral_estimates")
    op.drop_table("quality_blocks")
    op.drop_table("raw_chunks")

    # 3. Drop Regular Tables in reverse dependency order
    op.drop_table("audit_log")
    op.drop_table("events")
    op.drop_table("recordings")
    op.drop_table("detector_versions")
    op.drop_table("sensors")
    op.drop_table("structures")
    op.drop_table("users")
