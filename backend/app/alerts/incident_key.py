"""Deterministic Incident Key Builder (Target: 100% Line + Branch Coverage)."""

from __future__ import annotations

import hashlib
from typing import Iterable, Optional


def _norm(value: Optional[str], fallback: str) -> str:
    cleaned = (value or "").strip().lower()
    return cleaned if cleaned else fallback


def build_incident_key(
    org_id: str,
    structure_id: str,
    alert_class: str,
    detector_id: Optional[str],
    affected_items: Optional[Iterable[str]] = None,
    *,
    alert_subtype: Optional[str] = None,
) -> str:
    """Construct canonical deduplication key:
    (org_id, structure_id, alert_class[:subtype], detector_id, sorted affected sensors/modes).
    """
    org_part = _norm(org_id, "default_org")
    struct_part = _norm(structure_id, "unknown_structure")
    class_part = _norm(alert_class, "structural")
    if alert_subtype and alert_subtype.strip():
        class_part = f"{class_part}:{_norm(alert_subtype, 'none')}"
    det_part = _norm(detector_id, "system")

    items = sorted({str(x).strip().lower() for x in (affected_items or []) if str(x).strip()})
    items_str = ",".join(items) if items else "all"

    raw_key = f"{org_part}|{struct_part}|{class_part}|{det_part}|{items_str}"
    if len(raw_key) <= 220:
        return raw_key

    digest = hashlib.sha256(items_str.encode("utf-8")).hexdigest()[:16]
    prefix = f"{org_part}|{struct_part}|{class_part}|{det_part}"
    return f"{prefix[:190]}|h:{digest}"
