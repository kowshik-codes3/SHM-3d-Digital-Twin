"""Immutable Frozen Data Snapshot for Calibration, Validation, and Hold-Out Blocks.

Enforces strictly chronological, non-shuffled partitions (70% train / 15% val / 15% holdout)
and produces a cryptographic SHA-256 snapshot hash.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import RawChunk, Recording, UserExclusion

logger = logging.getLogger("SHM.CalibrationSnapshot")


async def create_data_snapshot(
    session: AsyncSession,
    structure_id: str,
    train_pct: float = 0.70,
    val_pct: float = 0.15,
    holdout_pct: float = 0.15,
) -> Dict[str, Any]:
    """Create a frozen, time-ordered data partition omitting user exclusions."""
    # 1. Fetch user exclusions
    stmt_ex = select(UserExclusion.start_time, UserExclusion.end_time).where(
        UserExclusion.structure_id == structure_id
    )
    res_ex = await session.execute(stmt_ex)
    exclusions = res_ex.all()

    def is_excluded(start_t: datetime.datetime, end_t: datetime.datetime) -> bool:
        for ex_s, ex_e in exclusions:
            # Overlap check
            if max(start_t, ex_s) < min(end_t, ex_e):
                return True
        return False

    # 2. Query recordings
    stmt = (
        select(Recording.recording_id, Recording.start_time, Recording.end_time, Recording.duration_sec)
        .where(Recording.structure_id == structure_id)
        .order_by(Recording.start_time.asc())
    )
    res = await session.execute(stmt)
    records = res.all()

    filtered_items: List[Dict[str, Any]] = []
    for r_id, s_time, e_time, dur in records:
        if not is_excluded(s_time, e_time):
            filtered_items.append({
                "item_id": r_id,
                "start_time": s_time.isoformat(),
                "end_time": e_time.isoformat(),
                "duration_sec": float(dur),
            })

    # If no recordings exist, fallback to distinct 10-minute raw chunk intervals
    if not filtered_items:
        stmt_raw = (
            select(RawChunk.time, RawChunk.source_id, RawChunk.seq)
            .where(RawChunk.structure_id == structure_id)
            .order_by(RawChunk.time.asc())
        )
        res_raw = await session.execute(stmt_raw)
        raw_rows = res_raw.all()
        for t_time, src_id, seq in raw_rows:
            end_t = t_time + datetime.timedelta(seconds=10)
            if not is_excluded(t_time, end_t):
                filtered_items.append({
                    "item_id": f"{src_id}_{seq}",
                    "start_time": t_time.isoformat(),
                    "end_time": end_t.isoformat(),
                    "duration_sec": 10.0,
                })

    n_total = len(filtered_items)
    if n_total < 5:
        raise ValueError(
            f"Insufficient data for structure '{structure_id}' to form snapshot "
            f"(found {n_total} items, minimum required is 5)."
        )

    # 3. Compute chronological split indices (NO SHUFFLING)
    n_train = max(1, int(round(n_total * train_pct)))
    n_val = max(1, int(round(n_total * val_pct)))
    if n_train + n_val >= n_total:
        n_train = max(1, n_total - 2)
        n_val = 1
    n_holdout = n_total - (n_train + n_val)
    if n_holdout <= 0:
        n_holdout = 1
        n_train = max(1, n_train - 1)

    train_items = filtered_items[:n_train]
    val_items = filtered_items[n_train : n_train + n_val]
    holdout_items = filtered_items[n_train + n_val :]

    # 4. Compute cryptographic SHA-256 fingerprint
    hasher = hashlib.sha256()
    for item in filtered_items:
        hasher.update(f"{item['item_id']}|{item['start_time']}|{item['end_time']}\n".encode("utf-8"))
    snapshot_hash = hasher.hexdigest()

    now = datetime.datetime.now(datetime.timezone.utc).isoformat()

    snapshot = {
        "structure_id": structure_id,
        "snapshot_hash": snapshot_hash,
        "created_at": now,
        "total_items": n_total,
        "split_ratios": {
            "train": train_pct,
            "val": val_pct,
            "holdout": holdout_pct,
        },
        "counts": {
            "train": len(train_items),
            "val": len(val_items),
            "holdout": len(holdout_items),
        },
        "timeranges": {
            "train": [train_items[0]["start_time"], train_items[-1]["end_time"]],
            "val": [val_items[0]["start_time"], val_items[-1]["end_time"]],
            "holdout": [holdout_items[0]["start_time"], holdout_items[-1]["end_time"]],
        },
        "train_items": [item["item_id"] for item in train_items],
        "val_items": [item["item_id"] for item in val_items],
        "holdout_items": [item["item_id"] for item in holdout_items],
    }

    logger.info(
        "Created frozen data snapshot for %s: %d total items (train=%d, val=%d, holdout=%d), hash=%s",
        structure_id,
        n_total,
        len(train_items),
        len(val_items),
        len(holdout_items),
        snapshot_hash[:12],
    )
    return snapshot
