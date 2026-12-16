"""008_stage8_auth_rls_hardening: Stage 8 Identity, RBAC, Non-Superuser shm_app, SECURITY DEFINER, FORCE RLS & Timescale Security-Barrier Views.

Revision ID: 008_stage8_auth_rls_hardening
Revises: 007_round7_db_guards
Create Date: 2026-12-15
"""

from __future__ import annotations

import os
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "008_stage8_auth_rls_hardening"
down_revision: Union[str, None] = "007_round7_db_guards"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Relational tenant tables protected by PostgreSQL ENABLE + FORCE ROW LEVEL SECURITY
RLS_ORG_TABLES: tuple[str, ...] = (
    "alerts",
    "alert_history",
    "structure_configs",
    "structures",
    "sensors",
    "detector_versions",
    "calibration_jobs",
    "user_exclusions",
    "recordings",
    "events",
    "audit_log",
    "maintenance_windows",
    "contacts",
    "channel_configs",
    "notification_rules",
    "digest_runs",
    "notification_jobs",
    "notification_attempts",
    "false_alarm_feedback",
    "auth_action_tokens",
    "ws_tickets",
    "api_keys",
    "security_audit_log",
)

TIMESCALE_HYPERTABLES: tuple[str, ...] = (
    "raw_chunks",
    "quality_blocks",
    "spectral_estimates",
    "detector_outputs",
    "structure_states",
    "drift_advisory",
)

TIMESCALE_CAGGS: tuple[str, ...] = (
    "spectral_5m_agg",
    "spectral_1h_agg",
    "spectral_1d_agg",
    "residual_5m_agg",
    "residual_1h_agg",
    "residual_1d_agg",
    "quality_1h_agg",
    "quality_1d_agg",
    "state_1d_agg",
)


def upgrade() -> None:
    # 1. Create non-superuser runtime role shm_app (NOBYPASSRLS) idempotently without clobbering existing CI/prod password
    app_pwd = os.environ.get("DATABASE_APP_PASSWORD", "shm_app_pass").replace("'", "''")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'shm_app') THEN
                CREATE ROLE shm_app LOGIN PASSWORD '{app_pwd}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            ELSE
                ALTER ROLE shm_app WITH LOGIN PASSWORD '{app_pwd}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;
            END IF;
        END $$;
        """
    )

    # 2. Extend existing tables (orgs, structures, users, audit_log, alert_history)
    op.add_column("orgs", sa.Column("require_admin_mfa", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("orgs", sa.Column("retention_raw_days", sa.Integer(), nullable=False, server_default=sa.text("30")))
    op.add_column("orgs", sa.Column("updated_by", sa.String(length=128), nullable=True))

    op.add_column("structures", sa.Column("is_demo", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.execute(
        "UPDATE structures SET is_demo = true WHERE structure_id IN ('bridge_demo', 'bridge_demo_01', 'building_demo');"
    )

    op.add_column("users", sa.Column("password_hash", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")))
    op.add_column("users", sa.Column("is_verified", sa.Boolean(), nullable=False, server_default=sa.text("true")))
    op.add_column("users", sa.Column("mfa_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")))
    op.add_column("users", sa.Column("mfa_secret_enc", sa.Text(), nullable=True))
    op.add_column("users", sa.Column("failed_login_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")))
    op.add_column("users", sa.Column("locked_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "users",
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    # Part 0e: Backfill existing placeholder audit_log & alert_history rows as pre_auth without inventing timestamps
    op.execute(
        """
        UPDATE audit_log
        SET user_id = 'pre_auth:' || user_id,
            details = COALESCE(details, '{}'::jsonb) || '{"auth_origin":"pre_auth"}'::jsonb
        WHERE user_id IS NOT NULL
          AND user_id NOT LIKE 'pre_auth:%'
          AND user_id NOT LIKE 'system:%';
        """
    )
    op.add_column("audit_log", sa.Column("auth_origin", sa.String(length=24), nullable=False, server_default="pre_auth"))
    op.alter_column("audit_log", "auth_origin", server_default="authenticated")

    # Adding NOT NULL column with server_default marks existing alert_history rows 'pre_auth' without violating UPDATE trigger
    op.add_column("alert_history", sa.Column("auth_origin", sa.String(length=24), nullable=False, server_default="pre_auth"))
    op.alter_column("alert_history", "auth_origin", server_default="authenticated")

    # 3. Create 7 new Stage 8 identity / session / key / security audit tables
    op.create_table(
        "org_memberships",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(length=64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("user_id", sa.String(length=64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(length=24), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("role IN ('org_admin', 'engineer', 'maintenance', 'viewer')", name="ck_org_memberships_role"),
        sa.UniqueConstraint("org_id", "user_id", name="uq_org_memberships_org_user"),
    )
    op.create_index("idx_org_memberships_user", "org_memberships", ["user_id"])

    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("family_id", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.String(length=64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("active_org_id", sa.String(length=64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("csrf_token_hash", sa.String(length=64), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.String(length=128), nullable=True),
        sa.Column("replaced_by_id", sa.String(length=64), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
    )
    op.create_index("idx_refresh_tokens_family", "refresh_tokens", ["family_id"])
    op.create_index("idx_refresh_tokens_org_user", "refresh_tokens", ["active_org_id", "user_id", "revoked_at"])

    op.create_table(
        "auth_action_tokens",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("token_type", sa.String(length=24), nullable=False),
        sa.Column("org_id", sa.String(length=64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("user_id", sa.String(length=64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("invited_role", sa.String(length=24), nullable=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("token_type IN ('INVITE', 'PASSWORD_RESET')", name="ck_auth_action_tokens_type"),
        sa.CheckConstraint(
            "invited_role IS NULL OR invited_role IN ('org_admin', 'engineer', 'maintenance', 'viewer')",
            name="ck_auth_action_tokens_role",
        ),
    )
    op.create_index("idx_auth_action_tokens_org_email", "auth_action_tokens", ["org_id", "email"])

    op.create_table(
        "user_recovery_codes",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("user_id", sa.String(length=64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_user_recovery_codes_user", "user_recovery_codes", ["user_id"])

    op.create_table(
        "ws_tickets",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("ticket_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("user_id", sa.String(length=64), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("org_id", sa.String(length=64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("structure_id", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=24), nullable=False),
        sa.Column("session_id", sa.String(length=64), sa.ForeignKey("refresh_tokens.id", ondelete="CASCADE"), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("role IN ('org_admin', 'engineer', 'maintenance', 'viewer')", name="ck_ws_tickets_role"),
    )
    op.create_index("idx_ws_tickets_org_user", "ws_tickets", ["org_id", "user_id"])

    op.create_table(
        "api_keys",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("org_id", sa.String(length=64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("structure_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("key_prefix", sa.String(length=24), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{ingest}'")),
        sa.Column("ip_allowlist", postgresql.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_by_user_id", sa.String(length=64), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_reason", sa.String(length=255), nullable=True),
        sa.Column("rotated_from_id", sa.String(length=64), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_ip", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_api_keys_prefix", "api_keys", ["key_prefix"])
    op.create_index("idx_api_keys_org_struct", "api_keys", ["org_id", "structure_id"])

    op.create_table(
        "security_audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(length=64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("actor_user_id", sa.String(length=64), nullable=True),
        sa.Column("actor_api_key_id", sa.String(length=64), nullable=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=64), nullable=True),
        sa.Column("target_id", sa.String(length=128), nullable=True),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=512), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=False, server_default="SUCCESS"),
        sa.Column("details", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("outcome IN ('SUCCESS', 'FAILURE', 'DENIED')", name="ck_security_audit_outcome"),
    )
    op.create_index("idx_security_audit_org_created", "security_audit_log", ["org_id", sa.text("created_at DESC"), sa.text("id DESC")])

    # 4. Append-only triggers on audit_log & security_audit_log (Part 0b & Part F)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION forbid_audit_log_mutation()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION 'audit_log is append-only: UPDATE and DELETE are forbidden (table=%)', TG_TABLE_NAME;
        END;
        $$ LANGUAGE plpgsql;

        CREATE TRIGGER trg_audit_log_immutable
        BEFORE UPDATE OR DELETE ON audit_log
        FOR EACH ROW EXECUTE FUNCTION forbid_audit_log_mutation();

        CREATE TRIGGER trg_security_audit_log_immutable
        BEFORE UPDATE OR DELETE ON security_audit_log
        FOR EACH ROW EXECUTE FUNCTION forbid_audit_log_mutation();
        """
    )

    # 5. Part 0b: Harden enforce_detector_version_active_audit() + add SECURITY DEFINER functions
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_detector_version_active_audit()
        RETURNS TRIGGER AS $$
        DECLARE
            has_audit BOOLEAN;
            secdef_ctx TEXT;
            rec_val TEXT;
            hm_status TEXT;
        BEGIN
            IF NEW.status = 'ACTIVE' THEN
                secdef_ctx := COALESCE(current_setting('app.promotion_via_secdef', true), '');
                IF secdef_ctx <> 'on' THEN
                    RAISE EXCEPTION
                        'DB guard violation: direct status=ACTIVE write forbidden outside SECURITY DEFINER promotion/rollback functions (structure=%, detector=%, version=%)',
                        NEW.structure_id, NEW.detector_id, NEW.version;
                END IF;

                rec_val := UPPER(COALESCE(NEW.holdout_metrics->>'recommendation', ''));
                hm_status := UPPER(COALESCE(NEW.holdout_metrics->>'status', ''));
                IF rec_val = 'REJECT' OR hm_status = 'SUPERSEDED' THEN
                    RAISE EXCEPTION
                        'DB guard violation: cannot activate REJECT or SUPERSEDED detector version (structure=%, detector=%, version=%)',
                        NEW.structure_id, NEW.detector_id, NEW.version;
                END IF;

                SELECT EXISTS (
                    SELECT 1
                    FROM audit_log a
                    WHERE a.org_id = NEW.org_id
                      AND a.target_type = 'DETECTOR_VERSION'
                      AND (
                          (a.action = 'MODEL_PROMOTION' AND a.target_id = NEW.detector_id || ':' || NEW.version)
                          OR (a.action = 'MODEL_ROLLBACK' AND a.target_id LIKE NEW.detector_id || ':%->' || NEW.version)
                      )
                      AND (
                          a.details->>'structure_id' IS NULL
                          OR a.details->>'structure_id' = NEW.structure_id
                      )
                ) INTO has_audit;

                IF NOT has_audit THEN
                    RAISE EXCEPTION
                        'DB guard violation: cannot set detector_versions (structure=%, detector=%, version=%) status=ACTIVE without a matching audit_log record',
                        NEW.structure_id, NEW.detector_id, NEW.version;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        CREATE OR REPLACE FUNCTION promote_detector_version_secure(
            p_org_id TEXT,
            p_structure_id TEXT,
            p_detector_id TEXT,
            p_version TEXT,
            p_actor TEXT,
            p_justification TEXT
        )
        RETURNS BIGINT
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        LANGUAGE plpgsql AS $$
        DECLARE
            v_cand RECORD;
            v_prev_ver TEXT;
            v_audit_id BIGINT;
            v_now TIMESTAMPTZ := now();
        BEGIN
            IF p_org_id IS NULL OR length(btrim(p_org_id)) = 0 THEN
                RAISE EXCEPTION 'Security violation: org_id is required for promotion.';
            END IF;
            IF p_actor IS NULL OR length(btrim(p_actor)) = 0 OR p_actor LIKE 'pre_auth:%' THEN
                RAISE EXCEPTION 'Security violation: authenticated actor is required for promotion.';
            END IF;

            SELECT * INTO v_cand
            FROM detector_versions
            WHERE org_id = p_org_id
              AND structure_id = p_structure_id
              AND detector_id = p_detector_id
              AND version = p_version
            FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'DetectorVersion %/%:% not found in org %', p_structure_id, p_detector_id, p_version, p_org_id;
            END IF;

            IF UPPER(COALESCE(v_cand.holdout_metrics->>'recommendation', '')) = 'REJECT' THEN
                RAISE EXCEPTION 'Promotion refused: Candidate received a REJECT verdict.';
            END IF;
            IF UPPER(COALESCE(v_cand.holdout_metrics->>'status', '')) = 'SUPERSEDED' THEN
                RAISE EXCEPTION 'Promotion refused: Candidate is marked SUPERSEDED.';
            END IF;

            SELECT version INTO v_prev_ver
            FROM detector_versions
            WHERE org_id = p_org_id
              AND structure_id = p_structure_id
              AND detector_id = p_detector_id
              AND status = 'ACTIVE'
            LIMIT 1;

            UPDATE detector_versions
            SET status = 'RETIRED'
            WHERE org_id = p_org_id
              AND structure_id = p_structure_id
              AND detector_id = p_detector_id
              AND status = 'ACTIVE';

            PERFORM set_config('app.promotion_via_secdef', 'on', true);

            INSERT INTO audit_log (org_id, user_id, action, target_type, target_id, auth_origin, details, created_at)
            VALUES (
                p_org_id,
                p_actor,
                'MODEL_PROMOTION',
                'DETECTOR_VERSION',
                p_detector_id || ':' || p_version,
                'authenticated',
                jsonb_build_object(
                    'structure_id', p_structure_id,
                    'detector_id', p_detector_id,
                    'version', p_version,
                    'previous_active', v_prev_ver,
                    'justification', p_justification,
                    'timestamp', v_now
                ),
                v_now
            ) RETURNING id INTO v_audit_id;

            UPDATE detector_versions
            SET status = 'ACTIVE',
                promoted_by = p_actor,
                promoted_at = v_now,
                promotion_justification = p_justification,
                activated_at = v_now
            WHERE id = v_cand.id;

            UPDATE structures
            SET active_detector_versions = COALESCE(active_detector_versions, '{}'::jsonb) || jsonb_build_object(p_detector_id, p_version)
            WHERE org_id = p_org_id AND structure_id = p_structure_id;

            RETURN v_audit_id;
        END;
        $$;

        CREATE OR REPLACE FUNCTION rollback_detector_version_secure(
            p_org_id TEXT,
            p_structure_id TEXT,
            p_detector_id TEXT,
            p_target_version TEXT,
            p_actor TEXT,
            p_reason TEXT
        )
        RETURNS TEXT
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        LANGUAGE plpgsql AS $$
        DECLARE
            v_active RECORD;
            v_target RECORD;
            v_now TIMESTAMPTZ := now();
        BEGIN
            IF p_org_id IS NULL OR length(btrim(p_org_id)) = 0 THEN
                RAISE EXCEPTION 'Security violation: org_id is required for rollback.';
            END IF;
            IF p_actor IS NULL OR length(btrim(p_actor)) = 0 OR p_actor LIKE 'pre_auth:%' THEN
                RAISE EXCEPTION 'Security violation: authenticated actor is required for rollback.';
            END IF;

            SELECT * INTO v_active
            FROM detector_versions
            WHERE org_id = p_org_id
              AND structure_id = p_structure_id
              AND detector_id = p_detector_id
              AND status = 'ACTIVE'
            LIMIT 1
            FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'No active version of % to roll back on %', p_detector_id, p_structure_id;
            END IF;

            IF p_target_version IS NOT NULL AND length(btrim(p_target_version)) > 0 THEN
                SELECT * INTO v_target
                FROM detector_versions
                WHERE org_id = p_org_id
                  AND structure_id = p_structure_id
                  AND detector_id = p_detector_id
                  AND version = p_target_version
                FOR UPDATE;
            ELSE
                SELECT * INTO v_target
                FROM detector_versions
                WHERE org_id = p_org_id
                  AND structure_id = p_structure_id
                  AND detector_id = p_detector_id
                  AND status = 'RETIRED'
                  AND promoted_at IS NOT NULL
                ORDER BY activated_at DESC NULLS LAST, created_at DESC
                LIMIT 1
                FOR UPDATE;
            END IF;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'No eligible fallback version found for % on %', p_detector_id, p_structure_id;
            END IF;
            IF v_target.promoted_at IS NULL THEN
                RAISE EXCEPTION 'Rollback refused: target % was never previously promoted.', v_target.version;
            END IF;
            IF UPPER(COALESCE(v_target.holdout_metrics->>'recommendation', '')) = 'REJECT' THEN
                RAISE EXCEPTION 'Rollback refused: target % holds a REJECT verdict.', v_target.version;
            END IF;
            IF UPPER(COALESCE(v_target.holdout_metrics->>'status', '')) = 'SUPERSEDED' THEN
                RAISE EXCEPTION 'Rollback refused: target % is marked SUPERSEDED.', v_target.version;
            END IF;

            PERFORM set_config('app.promotion_via_secdef', 'on', true);

            INSERT INTO audit_log (org_id, user_id, action, target_type, target_id, auth_origin, details, created_at)
            VALUES (
                p_org_id,
                p_actor,
                'MODEL_ROLLBACK',
                'DETECTOR_VERSION',
                p_detector_id || ':' || v_active.version || '->' || v_target.version,
                'authenticated',
                jsonb_build_object(
                    'structure_id', p_structure_id,
                    'detector_id', p_detector_id,
                    'rolled_back_from', v_active.version,
                    'restored_version', v_target.version,
                    'reason', p_reason,
                    'timestamp', v_now
                ),
                v_now
            );

            UPDATE detector_versions
            SET status = 'ROLLED_BACK',
                rollback_reason = p_reason
            WHERE id = v_active.id;

            UPDATE detector_versions
            SET status = 'ACTIVE',
                activated_at = v_now
            WHERE id = v_target.id;

            UPDATE structures
            SET active_detector_versions = COALESCE(active_detector_versions, '{}'::jsonb) || jsonb_build_object(p_detector_id, v_target.version)
            WHERE org_id = p_org_id AND structure_id = p_structure_id;

            RETURN v_target.version;
        END;
        $$;

        -- Minimal pre-tenant lookup helpers so api_keys / ws_tickets / auth_action_tokens keep strict FORCE RLS
        CREATE OR REPLACE FUNCTION resolve_api_key_by_hash(p_key_hash TEXT)
        RETURNS TABLE(
            id VARCHAR(64),
            org_id VARCHAR(64),
            structure_id VARCHAR(64),
            name VARCHAR(128),
            scopes TEXT[],
            ip_allowlist TEXT[],
            expires_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ
        )
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        LANGUAGE sql AS $$
            SELECT k.id, k.org_id, k.structure_id, k.name, k.scopes, k.ip_allowlist, k.expires_at, k.revoked_at
            FROM api_keys k
            WHERE k.key_hash = p_key_hash
            LIMIT 1;
        $$;

        CREATE OR REPLACE FUNCTION resolve_ws_ticket_by_hash(p_ticket_hash TEXT)
        RETURNS TABLE(
            id BIGINT,
            user_id VARCHAR(64),
            org_id VARCHAR(64),
            structure_id VARCHAR(64),
            role VARCHAR(24),
            session_id VARCHAR(64),
            expires_at TIMESTAMPTZ,
            used_at TIMESTAMPTZ
        )
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        LANGUAGE plpgsql AS $$
        BEGIN
            RETURN QUERY
            UPDATE ws_tickets wt
            SET used_at = now()
            WHERE wt.ticket_hash = p_ticket_hash
              AND wt.used_at IS NULL
              AND wt.expires_at > now()
            RETURNING wt.id, wt.user_id, wt.org_id, wt.structure_id, wt.role, wt.session_id, wt.expires_at, wt.used_at;
        END;
        $$;

        CREATE OR REPLACE FUNCTION resolve_auth_action_token_by_hash(p_token_hash TEXT)
        RETURNS TABLE(
            id BIGINT,
            token_type VARCHAR(24),
            org_id VARCHAR(64),
            user_id VARCHAR(64),
            email VARCHAR(255),
            invited_role VARCHAR(24),
            expires_at TIMESTAMPTZ,
            used_at TIMESTAMPTZ
        )
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        LANGUAGE sql AS $$
            SELECT t.id, t.token_type, t.org_id, t.user_id, t.email, t.invited_role, t.expires_at, t.used_at
            FROM auth_action_tokens t
            WHERE t.token_hash = p_token_hash
            LIMIT 1;
        $$;

        CREATE OR REPLACE FUNCTION record_security_audit_event(
            p_org_id TEXT,
            p_actor_user_id TEXT,
            p_actor_api_key_id TEXT,
            p_event_type TEXT,
            p_target_type TEXT,
            p_target_id TEXT,
            p_ip_address TEXT,
            p_user_agent TEXT,
            p_outcome TEXT,
            p_details JSONB
        )
        RETURNS BIGINT
        SECURITY DEFINER
        SET search_path = pg_catalog, public
        LANGUAGE plpgsql AS $$
        DECLARE
            v_id BIGINT;
        BEGIN
            INSERT INTO security_audit_log (
                org_id, actor_user_id, actor_api_key_id, event_type, target_type, target_id,
                ip_address, user_agent, outcome, details
            ) VALUES (
                p_org_id, p_actor_user_id, p_actor_api_key_id, p_event_type, p_target_type, p_target_id,
                p_ip_address, p_user_agent, p_outcome, COALESCE(p_details, '{}'::jsonb)
            ) RETURNING id INTO v_id;
            RETURN v_id;
        END;
        $$;
        """
    )

    # 6. Enable & FORCE PostgreSQL RLS across all 23 relational tenant tables
    for tbl in RLS_ORG_TABLES:
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_policy ON {tbl};")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_policy ON {tbl}
            USING (org_id = NULLIF(current_setting('app.current_org_id', true), ''))
            WITH CHECK (org_id = NULLIF(current_setting('app.current_org_id', true), ''));
            """
        )

    # 7. TimescaleDB 2.14.2: compressed hypertables & continuous aggregates reject ENABLE ROW LEVEL SECURITY.
    #    Create security_barrier=true views (<name>_tenant_v) for all 6 hypertables and 9 continuous aggregates.
    for rel in (*TIMESCALE_HYPERTABLES, *TIMESCALE_CAGGS):
        op.execute(
            f"""
            CREATE OR REPLACE VIEW {rel}_tenant_v WITH (security_barrier = true) AS
            SELECT * FROM {rel}
            WHERE org_id = NULLIF(current_setting('app.current_org_id', true), '');
            """
        )

    # 8. Least-privilege grants for shm_app (NO direct UPDATE on detector_versions.status; NO UPDATE/DELETE on audit logs; NO raw cagg SELECT)
    op.execute(
        """
        GRANT USAGE ON SCHEMA public TO shm_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO shm_app;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO shm_app;
        REVOKE UPDATE ON detector_versions FROM shm_app;
        GRANT UPDATE (metrics_summary, holdout_metrics, diagnostic_plots) ON detector_versions TO shm_app;
        REVOKE UPDATE, DELETE ON audit_log, alert_history, security_audit_log FROM shm_app;
        GRANT EXECUTE ON FUNCTION promote_detector_version_secure(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) TO shm_app;
        GRANT EXECUTE ON FUNCTION rollback_detector_version_secure(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT) TO shm_app;
        GRANT EXECUTE ON FUNCTION resolve_api_key_by_hash(TEXT) TO shm_app;
        GRANT EXECUTE ON FUNCTION resolve_ws_ticket_by_hash(TEXT) TO shm_app;
        GRANT EXECUTE ON FUNCTION resolve_auth_action_token_by_hash(TEXT) TO shm_app;
        GRANT EXECUTE ON FUNCTION record_security_audit_event(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, JSONB) TO shm_app;
        """
    )
    for cagg in TIMESCALE_CAGGS:
        op.execute(f"REVOKE SELECT ON {cagg} FROM shm_app;")
        op.execute(f"GRANT SELECT ON {cagg}_tenant_v TO shm_app;")
    for ht in TIMESCALE_HYPERTABLES:
        op.execute(f"GRANT SELECT ON {ht}_tenant_v TO shm_app;")


def downgrade() -> None:
    for rel in (*TIMESCALE_CAGGS, *TIMESCALE_HYPERTABLES):
        op.execute(f"DROP VIEW IF EXISTS {rel}_tenant_v;")

    for tbl in RLS_ORG_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_policy ON {tbl};")
        op.execute(f"ALTER TABLE {tbl} NO FORCE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY;")

    op.execute("REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM shm_app;")
    op.execute("REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM shm_app;")
    op.execute("REVOKE USAGE ON SCHEMA public FROM shm_app;")

    op.execute("DROP FUNCTION IF EXISTS record_security_audit_event(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, TEXT, JSONB);")
    op.execute("DROP FUNCTION IF EXISTS resolve_auth_action_token_by_hash(TEXT);")
    op.execute("DROP FUNCTION IF EXISTS resolve_ws_ticket_by_hash(TEXT);")
    op.execute("DROP FUNCTION IF EXISTS resolve_api_key_by_hash(TEXT);")
    op.execute("DROP FUNCTION IF EXISTS rollback_detector_version_secure(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT);")
    op.execute("DROP FUNCTION IF EXISTS promote_detector_version_secure(TEXT, TEXT, TEXT, TEXT, TEXT, TEXT);")

    # Restore Round 7 enforce_detector_version_active_audit()
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_detector_version_active_audit()
        RETURNS TRIGGER AS $$
        DECLARE
            has_audit BOOLEAN;
        BEGIN
            IF NEW.status = 'ACTIVE' THEN
                SELECT EXISTS (
                    SELECT 1
                    FROM audit_log a
                    WHERE a.target_type = 'DETECTOR_VERSION'
                      AND (
                          (a.action = 'MODEL_PROMOTION' AND a.target_id = NEW.detector_id || ':' || NEW.version)
                          OR (a.action = 'MODEL_ROLLBACK' AND a.target_id LIKE NEW.detector_id || ':%->' || NEW.version)
                      )
                      AND (
                          a.details->>'structure_id' IS NULL
                          OR a.details->>'structure_id' = NEW.structure_id
                      )
                ) INTO has_audit;

                IF NOT has_audit THEN
                    RAISE EXCEPTION
                        'DB guard violation: cannot set detector_versions (structure=%, detector=%, version=%) status=ACTIVE without a matching MODEL_PROMOTION or MODEL_ROLLBACK audit_log record',
                        NEW.structure_id, NEW.detector_id, NEW.version;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )

    op.execute("DROP TRIGGER IF EXISTS trg_security_audit_log_immutable ON security_audit_log;")
    op.execute("DROP TRIGGER IF EXISTS trg_audit_log_immutable ON audit_log;")
    op.execute("DROP FUNCTION IF EXISTS forbid_audit_log_mutation();")

    op.drop_index("idx_security_audit_org_created", table_name="security_audit_log")
    op.drop_table("security_audit_log")
    op.drop_index("idx_api_keys_org_struct", table_name="api_keys")
    op.drop_index("idx_api_keys_prefix", table_name="api_keys")
    op.drop_table("api_keys")
    op.drop_index("idx_ws_tickets_org_user", table_name="ws_tickets")
    op.drop_table("ws_tickets")
    op.drop_index("idx_user_recovery_codes_user", table_name="user_recovery_codes")
    op.drop_table("user_recovery_codes")
    op.drop_index("idx_auth_action_tokens_org_email", table_name="auth_action_tokens")
    op.drop_table("auth_action_tokens")
    op.drop_index("idx_refresh_tokens_org_user", table_name="refresh_tokens")
    op.drop_index("idx_refresh_tokens_family", table_name="refresh_tokens")
    op.drop_table("refresh_tokens")
    op.drop_index("idx_org_memberships_user", table_name="org_memberships")
    op.drop_table("org_memberships")

    op.drop_column("alert_history", "auth_origin")
    op.drop_column("audit_log", "auth_origin")
    op.execute("UPDATE audit_log SET user_id = regexp_replace(user_id, '^pre_auth:', '') WHERE user_id LIKE 'pre_auth:%';")

    for col in (
        "updated_at",
        "last_login_at",
        "password_changed_at",
        "locked_until",
        "failed_login_attempts",
        "mfa_secret_enc",
        "mfa_enabled",
        "is_verified",
        "is_active",
        "password_hash",
    ):
        op.drop_column("users", col)

    op.drop_column("structures", "is_demo")
    op.drop_column("orgs", "updated_by")
    op.drop_column("orgs", "retention_raw_days")
    op.drop_column("orgs", "require_admin_mfa")
