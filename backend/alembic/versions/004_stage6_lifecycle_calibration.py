"""004_stage6_lifecycle_calibration: Structure lifecycle state machine, calibration jobs, user exclusions, and enhanced detector versioning.

Revision ID: 004_stage6_lifecycle_calibration
Revises: 003_stage5_caggs_policies
Create Date: 2026-11-28
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "004_stage6_lifecycle_calibration"
down_revision: Union[str, None] = "003_stage5_caggs_policies"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── 1. Structures Table: Lifecycle & Active Version Tracking ──────────────
    op.add_column(
        "structures",
        sa.Column(
            "lifecycle_state",
            sa.String(32),
            nullable=False,
            server_default="SETUP",
        ),
    )
    op.add_column(
        "structures",
        sa.Column(
            "active_detector_versions",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "structures",
        sa.Column(
            "calibrated_coverage",
            postgresql.JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.add_column(
        "structures",
        sa.Column(
            "lifecycle_updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_check_constraint(
        "ck_structures_lifecycle_state",
        "structures",
        "lifecycle_state IN ('SETUP', 'LEARNING', 'LEARNING_STALLED', 'READY_TO_CALIBRATE', "
        "'CALIBRATING', 'REVIEW', 'LIVE', 'RECALIBRATING', 'PAUSED', 'RETIRED')",
    )

    # ── 2. Calibration Jobs Queue Table ──────────────────────────────────────
    op.create_table(
        "calibration_jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(64),
            sa.ForeignKey("orgs.id", ondelete="RESTRICT"),
            nullable=False,
            server_default="default_org",
        ),
        sa.Column(
            "structure_id",
            sa.String(64),
            sa.ForeignKey("structures.structure_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("detector_id", sa.String(64), nullable=False),
        sa.Column("target_version", sa.String(32), nullable=True),
        sa.Column(
            "status",
            sa.String(32),
            nullable=False,
            server_default="PENDING",
        ),
        sa.Column("progress_pct", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("current_step", sa.String(64), nullable=False, server_default="QUEUED"),
        sa.Column("step_timings", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("config_snapshot", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("dataset_snapshot", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("results", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_calibration_jobs_status",
        "calibration_jobs",
        "status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED')",
    )
    op.create_index("idx_calibration_jobs_struct_status", "calibration_jobs", ["structure_id", "status"])
    op.create_index("idx_calibration_jobs_org", "calibration_jobs", ["org_id"])

    # ── 3. User Exclusions & Interventions Table ─────────────────────────────
    op.create_table(
        "user_exclusions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column(
            "org_id",
            sa.String(64),
            sa.ForeignKey("orgs.id", ondelete="RESTRICT"),
            nullable=False,
            server_default="default_org",
        ),
        sa.Column(
            "structure_id",
            sa.String(64),
            sa.ForeignKey("structures.structure_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("exclusion_type", sa.String(64), nullable=False),
        sa.Column("affected_sensors", postgresql.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(64), nullable=False, server_default="operator_admin"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_check_constraint(
        "ck_user_exclusions_timerange",
        "user_exclusions",
        "end_time > start_time",
    )
    op.create_index("idx_user_exclusions_struct_time", "user_exclusions", ["structure_id", "start_time", "end_time"])
    op.create_index("idx_user_exclusions_org", "user_exclusions", ["org_id"])

    # ── 4. Detector Versions Enhancements ────────────────────────────────────
    op.add_column(
        "detector_versions",
        sa.Column("artifact_schema_version", sa.String(16), nullable=False, server_default="1.0"),
    )
    op.add_column(
        "detector_versions",
        sa.Column("holdout_metrics", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column(
        "detector_versions",
        sa.Column("diagnostic_plots", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )
    op.add_column(
        "detector_versions",
        sa.Column("promoted_by", sa.String(64), nullable=True),
    )
    op.add_column(
        "detector_versions",
        sa.Column("promoted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "detector_versions",
        sa.Column("promotion_justification", sa.Text(), nullable=True),
    )
    op.add_column(
        "detector_versions",
        sa.Column("rollback_reason", sa.Text(), nullable=True),
    )

    # Update status check constraint to include 'ROLLED_BACK'
    op.drop_constraint("ck_detector_versions_status", "detector_versions", type_="check")
    op.create_check_constraint(
        "ck_detector_versions_status",
        "detector_versions",
        "status IN ('CANDIDATE', 'ACTIVE', 'RETIRED', 'ROLLED_BACK')",
    )

    # ── 5. Events Table: Add USER_EXCLUSION & INTERVENTION Types ──────────────
    op.drop_constraint("ck_events_type", "events", type_="check")
    op.create_check_constraint(
        "ck_events_type",
        "events",
        "type IN ('STRUCTURAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE', 'SOURCE_DOWN', 'DB_DEGRADED', 'GAP', "
        "'USER_EXCLUSION', 'INTERVENTION')",
    )


def downgrade() -> None:
    # ── Revert Events Constraint ──
    op.execute("DELETE FROM events WHERE type IN ('USER_EXCLUSION', 'INTERVENTION')")
    op.drop_constraint("ck_events_type", "events", type_="check")
    op.create_check_constraint(
        "ck_events_type",
        "events",
        "type IN ('STRUCTURAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE', 'SOURCE_DOWN', 'DB_DEGRADED', 'GAP')",
    )

    # ── Revert Detector Versions ──
    op.execute("UPDATE detector_versions SET status = 'RETIRED' WHERE status = 'ROLLED_BACK'")
    op.drop_constraint("ck_detector_versions_status", "detector_versions", type_="check")
    op.create_check_constraint(
        "ck_detector_versions_status",
        "detector_versions",
        "status IN ('CANDIDATE', 'ACTIVE', 'RETIRED')",
    )
    op.drop_column("detector_versions", "rollback_reason")
    op.drop_column("detector_versions", "promotion_justification")
    op.drop_column("detector_versions", "promoted_at")
    op.drop_column("detector_versions", "promoted_by")
    op.drop_column("detector_versions", "diagnostic_plots")
    op.drop_column("detector_versions", "holdout_metrics")
    op.drop_column("detector_versions", "artifact_schema_version")

    # ── Drop User Exclusions Table ──
    op.drop_table("user_exclusions")

    # ── Drop Calibration Jobs Table ──
    op.drop_table("calibration_jobs")

    # ── Revert Structures Table ──
    op.drop_constraint("ck_structures_lifecycle_state", "structures", type_="check")
    op.drop_column("structures", "lifecycle_updated_at")
    op.drop_column("structures", "calibrated_coverage")
    op.drop_column("structures", "active_detector_versions")
    op.drop_column("structures", "lifecycle_state")
