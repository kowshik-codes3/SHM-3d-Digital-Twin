"""005_add_transient_load_state: Add TRANSIENT_LOAD state constraint on detector_outputs and structure_states.

Revision ID: 005_add_transient_load_state
Revises: 004_stage6_lifecycle_calibration
Create Date: 2026-12-05
"""

from typing import Sequence, Union
from alembic import op
from sqlalchemy import text

revision: str = "005_add_transient_load_state"
down_revision: Union[str, None] = "004_stage6_lifecycle_calibration"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _update_constraint(tbl: str, col: str, cname: str, states_sql: str) -> None:
    conn = op.get_bind()
    op.execute(text(f"DO $$ DECLARE c regclass; BEGIN FOR c IN SELECT show_chunks('{tbl}') LOOP PERFORM decompress_chunk(c, if_compressed => true); END LOOP; END $$;"))
    op.execute(text(f"ALTER TABLE {tbl} SET (timescaledb.compress = false)"))
    op.drop_constraint(cname, tbl, type_="check")
    op.create_check_constraint(cname, tbl, f"{col} IN ({states_sql})")
    op.execute(text(f"ALTER TABLE {tbl} SET (timescaledb.compress = true, timescaledb.compress_segmentby = 'structure_id')"))


def upgrade() -> None:
    states = "'NORMAL', 'TRANSIENT_LOAD', 'WARNING', 'CRITICAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE'"
    _update_constraint("detector_outputs", "state", "ck_detector_outputs_state", states)
    _update_constraint("structure_states", "combined_state", "ck_structure_states_state", states)


def downgrade() -> None:
    states = "'NORMAL', 'WARNING', 'CRITICAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE'"
    _update_constraint("detector_outputs", "state", "ck_detector_outputs_state", states)
    _update_constraint("structure_states", "combined_state", "ck_structure_states_state", states)
