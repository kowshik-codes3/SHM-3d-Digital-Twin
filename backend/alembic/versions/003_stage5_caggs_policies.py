"""003_stage5_caggs_policies: TimescaleDB continuous aggregates, compression, and retention policies.

Revision ID: 003_stage5_caggs_policies
Revises: 002_stage5_timescale_schema
Create Date: 2026-11-27
"""

import os
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "003_stage5_caggs_policies"
down_revision: Union[str, None] = "002_stage5_timescale_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

RAW_RETENTION_DAYS = int(os.environ.get("RAW_RETENTION_DAYS", "30"))
RAW_COMP_DAYS = int(os.environ.get("RAW_COMPRESSION_AFTER_DAYS", "3"))
DERIVED_COMP_DAYS = int(os.environ.get("DERIVED_COMPRESSION_AFTER_DAYS", "7"))


def upgrade() -> None:
    # 1. Enable compression on hypertables
    op.execute("""
        ALTER TABLE raw_chunks SET (
            timescaledb.compress,
            timescaledb.compress_segmentby = 'structure_id, source_id',
            timescaledb.compress_orderby = 'time ASC'
        );
    """)
    op.execute("""
        ALTER TABLE quality_blocks SET (
            timescaledb.compress,
            timescaledb.compress_segmentby = 'structure_id, sensor_id',
            timescaledb.compress_orderby = 'time ASC'
        );
    """)
    op.execute("""
        ALTER TABLE spectral_estimates SET (
            timescaledb.compress,
            timescaledb.compress_segmentby = 'structure_id, detector_id, mode_name',
            timescaledb.compress_orderby = 'time ASC'
        );
    """)
    op.execute("""
        ALTER TABLE detector_outputs SET (
            timescaledb.compress,
            timescaledb.compress_segmentby = 'structure_id, detector_id',
            timescaledb.compress_orderby = 'time ASC'
        );
    """)
    op.execute("""
        ALTER TABLE structure_states SET (
            timescaledb.compress,
            timescaledb.compress_segmentby = 'structure_id',
            timescaledb.compress_orderby = 'time ASC'
        );
    """)
    op.execute("""
        ALTER TABLE drift_advisory SET (
            timescaledb.compress,
            timescaledb.compress_segmentby = 'structure_id, detector_id',
            timescaledb.compress_orderby = 'time ASC'
        );
    """)

    # 2. Compression & Retention policies (must run cleanly; continuous aggregates require autocommit)
    with op.get_context().autocommit_block():
        op.execute(f"SELECT add_compression_policy('raw_chunks', INTERVAL '{RAW_COMP_DAYS} days', if_not_exists => TRUE);")
        op.execute(f"SELECT add_compression_policy('quality_blocks', INTERVAL '{DERIVED_COMP_DAYS} days', if_not_exists => TRUE);")
        op.execute(f"SELECT add_compression_policy('spectral_estimates', INTERVAL '{DERIVED_COMP_DAYS} days', if_not_exists => TRUE);")
        op.execute(f"SELECT add_compression_policy('detector_outputs', INTERVAL '{DERIVED_COMP_DAYS} days', if_not_exists => TRUE);")
        op.execute(f"SELECT add_compression_policy('structure_states', INTERVAL '{DERIVED_COMP_DAYS} days', if_not_exists => TRUE);")
        op.execute(f"SELECT add_compression_policy('drift_advisory', INTERVAL '{DERIVED_COMP_DAYS} days', if_not_exists => TRUE);")

        # Retention policy for raw_chunks only (aggregates & events remain indefinitely)
        op.execute(f"SELECT add_retention_policy('raw_chunks', INTERVAL '{RAW_RETENTION_DAYS} days', if_not_exists => TRUE);")

        # 3. Continuous Aggregates: Spectral (5m, 1h, 1d)
        for suffix, bucket in [("5m", "5 minutes"), ("1h", "1 hour"), ("1d", "1 day")]:
            op.execute(f"""
                CREATE MATERIALIZED VIEW IF NOT EXISTS spectral_{suffix}_agg
                WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
                SELECT
                    time_bucket(INTERVAL '{bucket}', time) AS bucket,
                    structure_id,
                    org_id,
                    detector_id,
                    mode_name,
                    AVG(frequency_hz) AS freq_mean,
                    MIN(frequency_hz) AS freq_min,
                    MAX(frequency_hz) AS freq_max,
                    STDDEV(frequency_hz) AS freq_std,
                    COUNT(*) AS freq_count,
                    AVG(temperature_c) AS temp_mean,
                    MIN(temperature_c) AS temp_min,
                    MAX(temperature_c) AS temp_max
                FROM spectral_estimates
                WHERE run_namespace = 'live' AND available = TRUE
                GROUP BY bucket, structure_id, org_id, detector_id, mode_name
                WITH NO DATA;
            """)
            start_off = "1 hour" if suffix == "5m" else ("1 day" if suffix == "1h" else "7 days")
            end_off = "5 minutes" if suffix == "5m" else ("1 hour" if suffix == "1h" else "1 day")
            sched = "5 minutes" if suffix == "5m" else ("30 minutes" if suffix == "1h" else "6 hours")
            op.execute(f"""
                SELECT add_continuous_aggregate_policy('spectral_{suffix}_agg',
                    start_offset => INTERVAL '{start_off}',
                    end_offset => INTERVAL '{end_off}',
                    schedule_interval => INTERVAL '{sched}',
                    if_not_exists => TRUE
                );
            """)

        # 4. Continuous Aggregates: Detector Residuals / Scores (5m, 1h, 1d)
        for suffix, bucket in [("5m", "5 minutes"), ("1h", "1 hour"), ("1d", "1 day")]:
            op.execute(f"""
                CREATE MATERIALIZED VIEW IF NOT EXISTS residual_{suffix}_agg
                WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
                SELECT
                    time_bucket(INTERVAL '{bucket}', time) AS bucket,
                    structure_id,
                    org_id,
                    detector_id,
                    AVG(score) AS score_mean,
                    MIN(score) AS score_min,
                    MAX(score) AS score_max,
                    STDDEV(score) AS score_std,
                    COUNT(*) AS sample_count,
                    COUNT(*) FILTER (WHERE state = 'WARNING') AS warning_count,
                    COUNT(*) FILTER (WHERE state = 'CRITICAL') AS critical_count,
                    COUNT(*) FILTER (WHERE state = 'LOW_CONFIDENCE') AS low_conf_count,
                    COUNT(*) FILTER (WHERE state = 'SENSOR_FAULT') AS sensor_fault_count
                FROM detector_outputs
                WHERE run_namespace = 'live'
                GROUP BY bucket, structure_id, org_id, detector_id
                WITH NO DATA;
            """)
            start_off = "1 hour" if suffix == "5m" else ("1 day" if suffix == "1h" else "7 days")
            end_off = "5 minutes" if suffix == "5m" else ("1 hour" if suffix == "1h" else "1 day")
            sched = "5 minutes" if suffix == "5m" else ("30 minutes" if suffix == "1h" else "6 hours")
            op.execute(f"""
                SELECT add_continuous_aggregate_policy('residual_{suffix}_agg',
                    start_offset => INTERVAL '{start_off}',
                    end_offset => INTERVAL '{end_off}',
                    schedule_interval => INTERVAL '{sched}',
                    if_not_exists => TRUE
                );
            """)

        # 5. Continuous Aggregates: Quality (1h, 1d)
        for suffix, bucket in [("1h", "1 hour"), ("1d", "1 day")]:
            op.execute(f"""
                CREATE MATERIALIZED VIEW IF NOT EXISTS quality_{suffix}_agg
                WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
                SELECT
                    time_bucket(INTERVAL '{bucket}', time) AS bucket,
                    structure_id,
                    org_id,
                    sensor_id,
                    AVG(score) AS score_mean,
                    MIN(score) AS score_min,
                    COUNT(*) FILTER (WHERE status = 'FAULT') AS fault_count,
                    COUNT(*) FILTER (WHERE status = 'DEGRADED') AS degraded_count,
                    COUNT(*) AS total_blocks
                FROM quality_blocks
                WHERE run_namespace = 'live'
                GROUP BY bucket, structure_id, org_id, sensor_id
                WITH NO DATA;
            """)
            start_off = "1 day" if suffix == "1h" else "7 days"
            end_off = "1 hour" if suffix == "1h" else "1 day"
            sched = "30 minutes" if suffix == "1h" else "6 hours"
            op.execute(f"""
                SELECT add_continuous_aggregate_policy('quality_{suffix}_agg',
                    start_offset => INTERVAL '{start_off}',
                    end_offset => INTERVAL '{end_off}',
                    schedule_interval => INTERVAL '{sched}',
                    if_not_exists => TRUE
                );
            """)

        # 6. Continuous Aggregate: Daily Structure State & Alarm Counts (1d)
        op.execute("""
            CREATE MATERIALIZED VIEW IF NOT EXISTS state_1d_agg
            WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
            SELECT
                time_bucket(INTERVAL '1 day', time) AS bucket,
                structure_id,
                org_id,
                COUNT(*) FILTER (WHERE combined_state = 'NORMAL') AS normal_count,
                COUNT(*) FILTER (WHERE combined_state = 'WARNING') AS warning_count,
                COUNT(*) FILTER (WHERE combined_state = 'CRITICAL') AS critical_count,
                COUNT(*) FILTER (WHERE combined_state = 'SENSOR_FAULT') AS sensor_fault_count,
                COUNT(*) FILTER (WHERE combined_state = 'LOW_CONFIDENCE') AS low_conf_count,
                COUNT(*) AS total_count
            FROM structure_states
            WHERE run_namespace = 'live'
            GROUP BY bucket, structure_id, org_id
            WITH NO DATA;
        """)
        op.execute("""
            SELECT add_continuous_aggregate_policy('state_1d_agg',
                start_offset => INTERVAL '7 days',
                end_offset => INTERVAL '1 day',
                schedule_interval => INTERVAL '6 hours',
                if_not_exists => TRUE
            );
        """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for view in [
            "state_1d_agg",
            "quality_1d_agg",
            "quality_1h_agg",
            "residual_1d_agg",
            "residual_1h_agg",
            "residual_5m_agg",
            "spectral_1d_agg",
            "spectral_1h_agg",
            "spectral_5m_agg",
        ]:
            op.execute(f"DROP MATERIALIZED VIEW IF EXISTS {view} CASCADE;")

        op.execute("SELECT remove_retention_policy('raw_chunks', if_exists => TRUE);")
        for tbl in [
            "drift_advisory",
            "structure_states",
            "detector_outputs",
            "spectral_estimates",
            "quality_blocks",
            "raw_chunks",
        ]:
            op.execute(f"SELECT remove_compression_policy('{tbl}', if_exists => TRUE);")
