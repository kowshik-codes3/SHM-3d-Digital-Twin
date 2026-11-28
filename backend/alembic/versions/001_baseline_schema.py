"""001_baseline_schema: Initial PostgreSQL + TimescaleDB schema with orgs, alerts, and structure_configs.

Revision ID: 001_baseline_schema
Revises: 
Create Date: 2026-11-27
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "001_baseline_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Enable TimescaleDB extension
    op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;")

    # 2. Orgs table
    op.create_table(
        "orgs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    # Seed default tenant organization
    op.execute(
        "INSERT INTO orgs (id, name) VALUES ('default_org', 'Default Organization') "
        "ON CONFLICT (id) DO NOTHING;"
    )

    # 3. Alerts table
    op.create_table(
        "alerts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("structure_name", sa.String(255), nullable=False),
        sa.Column("timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("system_status", sa.String(16), nullable=False),
        sa.Column("localized_defect_node", sa.String(128), nullable=True),
        sa.Column("nodes_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("acknowledged", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("event_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("system_status IN ('WARNING', 'CRITICAL')", name="ck_alerts_system_status"),
    )
    op.create_index("idx_alerts_structure_timestamp", "alerts", ["structure_id", sa.text("timestamp DESC")])
    op.create_index("idx_alerts_status_ack", "alerts", ["system_status", "acknowledged"])
    op.create_index("idx_alerts_org_id", "alerts", ["org_id"])

    # 4. Structure Configs snapshot table
    op.create_table(
        "structure_configs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False, start=1), primary_key=True),
        sa.Column("org_id", sa.String(64), sa.ForeignKey("orgs.id", ondelete="RESTRICT"), nullable=False, server_default="default_org"),
        sa.Column("structure_id", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("config_yaml", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_structure_configs_lookup", "structure_configs", ["structure_id", sa.text("version DESC")])


def downgrade() -> None:
    op.drop_table("structure_configs")
    op.drop_table("alerts")
    op.drop_table("orgs")
