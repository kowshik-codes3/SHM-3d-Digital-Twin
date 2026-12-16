"""007_round7_db_guards: Stage 6 Round 7 DB-level ACTIVE promotion-audit trigger and NO_VALID_CALIBRATION state.

Revision ID: 007_round7_db_guards
Revises: 006_stage7_alerts
Create Date: 2026-12-15
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "007_round7_db_guards"
down_revision: Union[str, None] = "006_stage7_alerts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Extend structures.lifecycle_state constraint with NO_VALID_CALIBRATION
    op.drop_constraint("ck_structures_lifecycle_state", "structures", type_="check")
    op.create_check_constraint(
        "ck_structures_lifecycle_state",
        "structures",
        "lifecycle_state IN ('SETUP', 'LEARNING', 'LEARNING_STALLED', 'READY_TO_CALIBRATE', "
        "'CALIBRATING', 'REVIEW', 'LIVE', 'RECALIBRATING', 'PAUSED', 'RETIRED', 'NO_VALID_CALIBRATION')",
    )

    # 2. Enforce that any ACTIVE DetectorVersion carries non-empty promoted_by and promoted_at
    op.create_check_constraint(
        "ck_detector_versions_active_has_promotion",
        "detector_versions",
        "status <> 'ACTIVE' OR (promoted_by IS NOT NULL AND length(btrim(promoted_by)) > 0 AND promoted_at IS NOT NULL)",
    )

    # 3. Deferrable constraint trigger: cannot set DetectorVersion.status = 'ACTIVE' without matching audit_log row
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
    op.execute("DROP TRIGGER IF EXISTS trg_detector_versions_require_promotion_audit ON detector_versions;")
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_detector_versions_require_promotion_audit
        AFTER INSERT OR UPDATE OF status, detector_id, version, structure_id ON detector_versions
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        WHEN (NEW.status = 'ACTIVE')
        EXECUTE FUNCTION enforce_detector_version_active_audit();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_detector_versions_require_promotion_audit ON detector_versions;")
    op.execute("DROP FUNCTION IF EXISTS enforce_detector_version_active_audit();")
    op.drop_constraint("ck_detector_versions_active_has_promotion", "detector_versions", type_="check")
    op.execute("UPDATE structures SET lifecycle_state = 'PAUSED' WHERE lifecycle_state = 'NO_VALID_CALIBRATION';")
    op.drop_constraint("ck_structures_lifecycle_state", "structures", type_="check")
    op.create_check_constraint(
        "ck_structures_lifecycle_state",
        "structures",
        "lifecycle_state IN ('SETUP', 'LEARNING', 'LEARNING_STALLED', 'READY_TO_CALIBRATE', "
        "'CALIBRATING', 'REVIEW', 'LIVE', 'RECALIBRATING', 'PAUSED', 'RETIRED')",
    )
