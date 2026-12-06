"""006_stage7_alert_lifecycle_notifications: Stage 7 alert lifecycle, outbox, channels, feedback & audit triggers.

Revision ID: 006_stage7_alert_lifecycle_notifications
Revises: 005_add_transient_load_state
Create Date: 2026-12-07
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "006_stage7_alerts"
down_revision: Union[str, None] = "005_add_transient_load_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── 1. Extend orgs with per-org IANA timezone & digest schedule ──────────
    op.add_column("orgs", sa.Column("timezone", sa.String(64), nullable=False, server_default="UTC"))
    op.add_column("orgs", sa.Column("digest_hour_local", sa.Integer, nullable=False, server_default="7"))
    op.add_column("orgs", sa.Column("digest_minute_local", sa.Integer, nullable=False, server_default="0"))

    # ── 2. Create Stage 7 supporting tables (maintenance_windows before alerts FK) ──
    op.create_table(
        "maintenance_windows",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("structure_id", sa.String(64), nullable=True),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("suppress_structural", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("alert_classes", postgresql.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{MAINTENANCE,ADVISORY}'")),
        sa.Column("boundary_mode", sa.String(8), nullable=False, server_default="[)"),
        sa.Column("created_by", sa.String(64), nullable=False, server_default="operator"),
        sa.Column("reevaluated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("end_time > start_time", name="ck_maintenance_windows_timerange"),
        sa.CheckConstraint("boundary_mode IN ('[)', '[]')", name="ck_maintenance_windows_boundary"),
    )
    op.create_index("idx_maintenance_windows_active", "maintenance_windows", ["org_id", "structure_id", "start_time", "end_time"])

    op.create_table(
        "contacts",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("role", sa.String(64), nullable=False, server_default="OPERATOR"),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("slack_handle", sa.String(128), nullable=True),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("unsubscribe_token_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("opted_out_classes", postgresql.ARRAY(sa.Text), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("oncall_schedule", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_contacts_org_role", "contacts", ["org_id", "role", "is_active"])

    op.create_table(
        "channel_configs",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("channel_type", sa.String(24), nullable=False),
        sa.Column("endpoint_or_host", sa.String(255), nullable=True),
        sa.Column("secret_ref", sa.Text, nullable=True),
        sa.Column("is_test_sink", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("circuit_state", sa.String(16), nullable=False, server_default="CLOSED"),
        sa.Column("consecutive_failures", sa.Integer, nullable=False, server_default="0"),
        sa.Column("opened_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("channel_type IN ('IN_APP', 'EMAIL', 'SLACK', 'WEBHOOK', 'MAILPIT', 'MOCK')", name="ck_channel_configs_type"),
        sa.CheckConstraint("circuit_state IN ('CLOSED', 'OPEN', 'HALF_OPEN')", name="ck_channel_configs_circuit"),
        sa.UniqueConstraint("org_id", "name", name="uq_channel_configs_org_name"),
    )

    op.create_table(
        "notification_rules",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("structure_id", sa.String(64), nullable=True),
        sa.Column("alert_class", sa.String(24), nullable=False),
        sa.Column("min_severity", sa.String(16), nullable=False, server_default="INFO"),
        sa.Column("recipient_contact_ids", postgresql.ARRAY(sa.BigInteger), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("escalation_contact_ids", postgresql.ARRAY(sa.BigInteger), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("channel_config_ids", postgresql.ARRAY(sa.BigInteger), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("quiet_hours_start", sa.String(8), nullable=True),
        sa.Column("quiet_hours_end", sa.String(8), nullable=True),
        sa.Column("critical_overrides_quiet", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("cooldown_seconds", sa.Integer, nullable=False, server_default="1800"),
        sa.Column("reminder_interval_seconds", sa.Integer, nullable=False, server_default="1800"),
        sa.Column("max_reminders", sa.Integer, nullable=False, server_default="3"),
        sa.Column("escalation_delay_seconds", sa.Integer, nullable=False, server_default="3600"),
        sa.Column("digest_only", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("alert_class IN ('STRUCTURAL', 'ADVISORY', 'MAINTENANCE')", name="ck_notification_rules_class"),
        sa.CheckConstraint("min_severity IN ('INFO', 'WARNING', 'CRITICAL')", name="ck_notification_rules_sev"),
    )
    op.create_index("idx_notification_rules_lookup", "notification_rules", ["org_id", "structure_id", "alert_class", "enabled"])

    op.create_table(
        "digest_runs",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("timezone_name", sa.String(64), nullable=False, server_default="UTC"),
        sa.Column("scheduled_for_local_date", sa.String(16), nullable=False),
        sa.Column("scheduled_for_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("advisory_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("open_reminder_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(24), nullable=False, server_default="SUCCEEDED"),
        sa.Column("summary", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("org_id", "scheduled_for_local_date", name="uq_digest_runs_org_local_date"),
        sa.CheckConstraint("status IN ('PENDING', 'SUCCEEDED', 'FAILED', 'SKIPPED')", name="ck_digest_runs_status"),
    )

    # ── 3. Extend alerts table additively (keep ck_alerts_system_status & existing rows) ──
    op.add_column("alerts", sa.Column("alert_class", sa.String(24), nullable=False, server_default="STRUCTURAL"))
    op.add_column("alerts", sa.Column("alert_subtype", sa.String(64), nullable=True))
    op.add_column("alerts", sa.Column("severity", sa.String(16), nullable=False, server_default="WARNING"))
    op.add_column("alerts", sa.Column("lifecycle_status", sa.String(24), nullable=False, server_default="OPEN"))
    op.add_column("alerts", sa.Column("condition_cleared", sa.Boolean, nullable=False, server_default=sa.text("false")))
    op.add_column("alerts", sa.Column("cleared_streak", sa.Integer, nullable=False, server_default="0"))
    op.add_column("alerts", sa.Column("is_flapping", sa.Boolean, nullable=False, server_default=sa.text("false")))
    op.add_column("alerts", sa.Column("flapping_count", sa.Integer, nullable=False, server_default="0"))
    op.add_column("alerts", sa.Column("incident_key", sa.String(255), nullable=True))
    op.add_column("alerts", sa.Column("first_seen", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("last_seen", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("occurrence_count", sa.Integer, nullable=False, server_default="1"))
    op.add_column("alerts", sa.Column("source_mode", sa.String(24), nullable=False, server_default="live"))
    op.add_column("alerts", sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"))
    op.add_column("alerts", sa.Column("detector_id", sa.String(64), nullable=True))
    op.add_column("alerts", sa.Column("detector_version_id", sa.BigInteger, sa.ForeignKey("detector_versions.id", ondelete="RESTRICT", name="fk_alerts_detector_version"), nullable=True))
    op.add_column("alerts", sa.Column("detector_version", sa.String(32), nullable=True))
    op.add_column("alerts", sa.Column("config_version", sa.Integer, nullable=True))
    op.add_column("alerts", sa.Column("evidence_from", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("evidence_to", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("affected_items", postgresql.JSONB, nullable=False, server_default=sa.text("'[]'")))
    op.add_column("alerts", sa.Column("coverage_flags", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'")))
    op.add_column("alerts", sa.Column("suppressed_reason", sa.Text, nullable=True))
    op.add_column("alerts", sa.Column("suppressed_by_window_id", sa.BigInteger, sa.ForeignKey("maintenance_windows.id", ondelete="RESTRICT", name="fk_alerts_suppression_window"), nullable=True))
    op.add_column("alerts", sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("reminder_count", sa.Integer, nullable=False, server_default="0"))
    op.add_column("alerts", sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("alerts", sa.Column("migrated", sa.Boolean, nullable=False, server_default=sa.text("false")))

    # Backfill existing migrated rows without inventing actors/timestamps in alert_history
    op.execute("""
        UPDATE alerts
        SET
            alert_class = 'STRUCTURAL',
            severity = system_status,
            lifecycle_status = CASE WHEN acknowledged THEN 'ACKNOWLEDGED' ELSE 'OPEN' END,
            first_seen = timestamp,
            last_seen = timestamp,
            occurrence_count = 1,
            migrated = TRUE
        WHERE migrated = FALSE;
    """)

    op.create_check_constraint("ck_alerts_class", "alerts", "alert_class IN ('STRUCTURAL', 'ADVISORY', 'MAINTENANCE')")
    op.create_check_constraint("ck_alerts_severity", "alerts", "severity IN ('INFO', 'WARNING', 'CRITICAL')")
    op.create_check_constraint("ck_alerts_lifecycle_status", "alerts", "lifecycle_status IN ('OPEN', 'ACKNOWLEDGED', 'RESOLVED', 'FALSE_ALARM', 'SUPPRESSED', 'REOPENED')")
    op.create_check_constraint("ck_alerts_source_mode", "alerts", "source_mode IN ('live', 'demo', 'replay', 'shadow', 'evaluation')")

    op.create_index("idx_alerts_inbox_query", "alerts", ["org_id", "alert_class", "lifecycle_status", "severity", sa.text("timestamp DESC"), sa.text("id DESC")])
    op.create_index(
        "uq_alerts_active_incident_key",
        "alerts",
        ["org_id", "incident_key"],
        unique=True,
        postgresql_where=sa.text("incident_key IS NOT NULL AND lifecycle_status IN ('OPEN', 'ACKNOWLEDGED', 'REOPENED', 'SUPPRESSED')"),
    )

    # ── 4. Create append-only alert_history + PostgreSQL UPDATE/DELETE block trigger ──
    op.create_table(
        "alert_history",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("alert_id", sa.BigInteger, sa.ForeignKey("alerts.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("actor", sa.String(64), nullable=True),
        sa.Column("from_status", sa.String(24), nullable=True),
        sa.Column("to_status", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(128), nullable=True),
        sa.Column("note", sa.Text, nullable=True),
        sa.Column("details", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("to_status IN ('OPEN', 'ACKNOWLEDGED', 'RESOLVED', 'FALSE_ALARM', 'SUPPRESSED', 'REOPENED')", name="ck_alert_history_to_status"),
    )
    op.create_index("idx_alert_history_alert_created", "alert_history", ["alert_id", "created_at", "id"])

    op.execute("""
        CREATE OR REPLACE FUNCTION forbid_alert_history_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'alert_history is strictly append-only; UPDATE and DELETE are forbidden.';
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER trg_alert_history_immutable
        BEFORE UPDATE OR DELETE ON alert_history
        FOR EACH ROW EXECUTE FUNCTION forbid_alert_history_mutation();
    """)

    # ── 5. Outbox tables & False-Alarm Feedback ───────────────────────────────
    op.create_table(
        "notification_jobs",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("alert_id", sa.BigInteger, sa.ForeignKey("alerts.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("digest_run_id", sa.BigInteger, sa.ForeignKey("digest_runs.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("contact_id", sa.BigInteger, sa.ForeignKey("contacts.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("channel_config_id", sa.BigInteger, sa.ForeignKey("channel_configs.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("channel_type", sa.String(24), nullable=False),
        sa.Column("recipient_address", sa.String(255), nullable=True),
        sa.Column("idempotency_key", sa.String(255), nullable=False, unique=True),
        sa.Column("reason_tag", sa.String(64), nullable=False),
        sa.Column("source_mode", sa.String(24), nullable=False, server_default="live"),
        sa.Column("run_namespace", sa.String(64), nullable=False, server_default="live"),
        sa.Column("payload", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("status", sa.String(24), nullable=False, server_default="QUEUED"),
        sa.Column("attempt_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default="5"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("channel_type IN ('IN_APP', 'EMAIL', 'SLACK', 'WEBHOOK', 'MAILPIT', 'MOCK')", name="ck_notification_jobs_channel"),
        sa.CheckConstraint("status IN ('QUEUED', 'SENDING', 'SENT', 'FAILED', 'DEAD', 'SUPPRESSED')", name="ck_notification_jobs_status"),
    )
    op.create_index("idx_notification_jobs_poll", "notification_jobs", ["status", "next_attempt_at"])
    op.create_index("idx_notification_jobs_org_status", "notification_jobs", ["org_id", "status", sa.text("created_at DESC")])
    op.create_index("idx_notification_jobs_alert", "notification_jobs", ["alert_id"])

    op.create_table(
        "notification_attempts",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("job_id", sa.BigInteger, sa.ForeignKey("notification_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("attempt_no", sa.Integer, nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("channel_type", sa.String(24), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("status_code", sa.Integer, nullable=True),
        sa.Column("response_summary", sa.Text, nullable=True),
        sa.Column("latency_ms", sa.Float, nullable=True),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.CheckConstraint("status IN ('SENT', 'FAILED', 'DEAD', 'SUPPRESSED')", name="ck_notification_attempts_status"),
    )
    op.create_index("idx_notification_attempts_job", "notification_attempts", ["job_id"])
    op.create_index("idx_notification_attempts_retention", "notification_attempts", ["attempted_at"])

    op.create_table(
        "false_alarm_feedback",
        sa.Column("id", sa.BigInteger, sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("alert_id", sa.BigInteger, sa.ForeignKey("alerts.id", ondelete="RESTRICT"), nullable=False, unique=True),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("detector_id", sa.String(64), nullable=True),
        sa.Column("detector_version_id", sa.BigInteger, sa.ForeignKey("detector_versions.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("reason_code", sa.String(32), nullable=False),
        sa.Column("note", sa.Text, nullable=True),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("score_snapshot", sa.Float, nullable=True),
        sa.Column("temperature_c", sa.Float, nullable=True),
        sa.Column("state_history", postgresql.JSONB, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("coverage_flags", postgresql.JSONB, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("reason_code IN ('TRAIN_PASSAGE', 'SENSOR_ISSUE', 'WEATHER', 'MAINTENANCE', 'UNKNOWN')", name="ck_false_alarm_feedback_reason"),
    )
    op.create_index("idx_false_alarm_feedback_det", "false_alarm_feedback", ["structure_id", "detector_id", "detector_version_id"])

    # ── 6. Extend events.type constraint for DRIFTING and TRANSIENT_LOAD ────
    op.drop_constraint("ck_events_type", "events", type_="check")
    op.create_check_constraint(
        "ck_events_type",
        "events",
        "type IN ('STRUCTURAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE', 'SOURCE_DOWN', 'DB_DEGRADED', 'GAP', 'USER_EXCLUSION', 'INTERVENTION', 'DRIFTING', 'TRANSIENT_LOAD')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_events_type", "events", type_="check")
    op.create_check_constraint(
        "ck_events_type",
        "events",
        "type IN ('STRUCTURAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE', 'SOURCE_DOWN', 'DB_DEGRADED', 'GAP', 'USER_EXCLUSION', 'INTERVENTION')",
    )

    op.drop_table("false_alarm_feedback")
    op.drop_table("notification_attempts")
    op.drop_table("notification_jobs")
    op.execute("DROP TRIGGER IF EXISTS trg_alert_history_immutable ON alert_history;")
    op.execute("DROP FUNCTION IF EXISTS forbid_alert_history_mutation();")
    op.drop_table("alert_history")

    op.drop_index("uq_alerts_active_incident_key", table_name="alerts")
    op.drop_index("idx_alerts_inbox_query", table_name="alerts")
    for cname in ("ck_alerts_source_mode", "ck_alerts_lifecycle_status", "ck_alerts_severity", "ck_alerts_class"):
        op.drop_constraint(cname, "alerts", type_="check")
    for col in (
        "migrated", "escalated_at", "reminder_count", "last_notified_at",
        "suppressed_by_window_id", "suppressed_reason", "coverage_flags", "affected_items",
        "evidence_to", "evidence_from", "config_version", "detector_version",
        "detector_version_id", "detector_id", "run_namespace", "source_mode",
        "occurrence_count", "last_seen", "first_seen", "incident_key",
        "flapping_count", "is_flapping", "cleared_streak", "condition_cleared",
        "lifecycle_status", "severity", "alert_subtype", "alert_class",
    ):
        op.drop_column("alerts", col)

    op.drop_table("digest_runs")
    op.drop_table("notification_rules")
    op.drop_table("channel_configs")
    op.drop_table("contacts")
    op.drop_table("maintenance_windows")
    op.drop_column("orgs", "digest_minute_local")
    op.drop_column("orgs", "digest_hour_local")
    op.drop_column("orgs", "timezone")
