"""Data Integrity Verification Jobs for Stage 5 Raw Chunks & Backups."""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, List, Optional

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import RawChunk
from app.db.session import get_async_session_maker

logger = logging.getLogger("SHM.Integrity")


async def verify_raw_chunk_checksums(
    session_maker: Optional[async_sessionmaker[AsyncSession]] = None,
    sample_limit: int = 100,
    structure_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Sample stored raw_chunks and verify SHA-256 checksums and payload byte lengths."""
    sm = session_maker or get_async_session_maker()
    async with sm() as session:
        stmt = select(RawChunk).order_by(func.random()).limit(sample_limit)
        if structure_id:
            stmt = stmt.where(RawChunk.structure_id == structure_id)
        rows = (await session.execute(stmt)).scalars().all()

    checked = 0
    corrupted: List[Dict[str, Any]] = []
    bytes_per_sample = {"float32": 4, "int16": 2, "int32": 4}

    for r in rows:
        checked += 1
        actual_hash = hashlib.sha256(r.payload).hexdigest()
        expected_bytes = r.n_samples * len(r.sensor_ids) * bytes_per_sample.get(r.sample_format, 4)

        if actual_hash != r.checksum_sha256:
            corrupted.append({
                "structure_id": r.structure_id,
                "time": r.time.isoformat(),
                "seq": r.seq,
                "error": "checksum_mismatch",
            })
        elif len(r.payload) != expected_bytes:
            corrupted.append({
                "structure_id": r.structure_id,
                "time": r.time.isoformat(),
                "seq": r.seq,
                "error": f"length_mismatch: expected {expected_bytes}, got {len(r.payload)}",
            })
        else:
            # Verify payload decodes cleanly
            np.frombuffer(r.payload, dtype=np.float32 if r.sample_format == "float32" else np.int16)

    return {
        "sampled_chunks": checked,
        "corrupted_count": len(corrupted),
        "corrupted": corrupted,
        "status": "OK" if len(corrupted) == 0 else "CORRUPTED",
    }
