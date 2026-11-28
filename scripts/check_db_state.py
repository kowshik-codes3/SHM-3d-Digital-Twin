import asyncio
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import text

async def check():
    engine = create_async_engine('postgresql+asyncpg://shm_admin:shm_secret_pass@127.0.0.1:5433/shm_digital_twin')
    async with engine.connect() as conn:
        r_recs = await conn.execute(text("SELECT count(*) FROM recordings WHERE structure_id = 'kw51_lifecycle'"))
        print('Recordings count:', r_recs.scalar())
        r_specs = await conn.execute(text("SELECT count(*) FROM spectral_estimates WHERE structure_id = 'kw51_lifecycle'"))
        print('Spectral estimates count:', r_specs.scalar())
        r_struct = await conn.execute(text("SELECT lifecycle_state, active_detector_versions FROM structures WHERE structure_id = 'kw51_lifecycle'"))
        print('Structure state:', r_struct.first())
    await engine.dispose()

asyncio.run(check())
