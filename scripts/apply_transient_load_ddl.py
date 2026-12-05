import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text

async def apply_ddl():
    for db in ["shm_digital_twin", "shm_digital_twin_test"]:
        url = f"postgresql+asyncpg://shm_admin:shm_secret_pass@127.0.0.1:5433/{db}"
        eng = create_async_engine(url)
        async with eng.begin() as conn:
            for tbl, col, cname in [
                ("detector_outputs", "state", "ck_detector_outputs_state"),
                ("structure_states", "combined_state", "ck_structure_states_state"),
            ]:
                # Decompress any compressed chunks temporarily if present
                chunks = (await conn.execute(text(f"SELECT show_chunks('{tbl}')"))).scalars().all()
                for ch in chunks:
                    try:
                        await conn.execute(text(f"SELECT decompress_chunk('{ch}', if_compressed => true)"))
                    except Exception:
                        pass
                await conn.execute(text(f"ALTER TABLE {tbl} SET (timescaledb.compress = false)"))
                await conn.execute(text(f"ALTER TABLE {tbl} DROP CONSTRAINT IF EXISTS {cname}"))
                await conn.execute(text(
                    f"ALTER TABLE {tbl} ADD CONSTRAINT {cname} CHECK ({col} IN ('NORMAL', 'TRANSIENT_LOAD', 'WARNING', 'CRITICAL', 'SENSOR_FAULT', 'LOW_CONFIDENCE'))"
                ))
                await conn.execute(text(f"ALTER TABLE {tbl} SET (timescaledb.compress = true, timescaledb.compress_segmentby = 'structure_id')"))
        await eng.dispose()
        print(f"Updated constraints cleanly on {db}")

asyncio.run(apply_ddl())
