"""Stage 6 Round 7 audit:
1. Inventory all configured & DB structures' ACTIVE detector versions, axis maps, and calibration provenance.
2. Invalidate kw51_lifecycle's Round-4-SUPERSEDED v_kw51_s1_20261128_172304 cleanly and transition uncalibrated structures into NO_VALID_CALIBRATION.
3. Verify live PostgreSQL DB constraint + trigger reject direct ACTIVE activation without promotion/audit.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select, text
from app.db.models import AuditLog, DetectorVersion, Structure
from app.db.session import get_async_session_maker
from app.detectors.registry import StructureRegistry
from app.lifecycle.state_machine import StructureLifecycleState, transition_structure_lifecycle

OUT_DIR = REPO_ROOT / "results" / "eval_v6"
SUPERSEDED_MANIFEST = REPO_ROOT / "results" / "eval_v3" / "superseded_manifest.json"


def _load_superseded_versions() -> dict:
    if not SUPERSEDED_MANIFEST.is_file():
        return {}
    data = json.loads(SUPERSEDED_MANIFEST.read_text(encoding="utf-8"))
    return {
        item["version"]: item
        for item in (data.get("superseded_artifacts") or [])
        if isinstance(item, dict) and item.get("version")
    }


def _read_artifact_provenance(art_path_str: str, superseded_map: dict, version: str, holdout_metrics: dict, metrics_summary: dict) -> dict:
    p = Path(art_path_str)
    if not p.is_absolute():
        p = REPO_ROOT / p
    manifest = json.loads((p / "manifest.json").read_text(encoding="utf-8")) if (p / "manifest.json").is_file() else {}
    weights = json.loads((p / "model_weights.json").read_text(encoding="utf-8")) if (p / "model_weights.json").is_file() else {}
    bundle = (metrics_summary or {}).get("calibration_bundle") if isinstance(metrics_summary, dict) else {}
    explicit_axes = (
        weights.get("channel_axes")
        or weights.get("axis_map")
        or manifest.get("channel_axes")
        or (bundle.get("channel_axes") if isinstance(bundle, dict) else None)
    )
    sup_entry = superseded_map.get(version)
    return {
        "artifact_dir_exists": p.is_dir(),
        "manifest_model_hash": manifest.get("model_hash"),
        "dataset_snapshot_hash": manifest.get("dataset_snapshot_hash"),
        "temperature_bounds_c": [
            (manifest.get("coverage") or {}).get("t_min_c"),
            (manifest.get("coverage") or {}).get("t_max_c"),
        ],
        "training_samples": (manifest.get("coverage") or {}).get("training_samples"),
        "validation_samples": (manifest.get("coverage") or {}).get("validation_samples"),
        "operating_threshold": manifest.get("operating_threshold"),
        "explicit_artifact_axis_map": explicit_axes,
        "mode_channel_types": [m.get("channel_type") for m in (weights.get("refined_modes") or [])],
        "round4_superseded": bool(sup_entry is not None or (holdout_metrics or {}).get("status") == "SUPERSEDED"),
        "superseded_reason": sup_entry.get("reason") if sup_entry else (holdout_metrics or {}).get("superseded_reason"),
        "claimed_legacy_axes_when_built": "[ay, az, ay, az] (assumed before Round 4 HDF5 verification)" if sup_entry else None,
    }


async def run_audit() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sup_map = _load_superseded_versions()
    sm = get_async_session_maker()

    pluggable = StructureRegistry()
    pluggable.load_from_configs_dir(REPO_ROOT / "configs")

    before_inventory = []
    async with sm() as session:
        structs = {s.structure_id: s for s in (await session.execute(select(Structure).order_by(Structure.structure_id))).scalars().all()}
        dvs = list((await session.execute(select(DetectorVersion).order_by(DetectorVersion.structure_id, DetectorVersion.id))).scalars().all())
        dv_by_sid = {}
        for dv in dvs:
            dv_by_sid.setdefault(dv.structure_id, []).append(dv)

        all_sids = sorted(set(structs.keys()) | set(pluggable.runtimes.keys()) | {"bridge_demo_01"})
        for sid in all_sids:
            rt = pluggable.get(sid)
            db_s = structs.get(sid)
            act_dvs = [d for d in dv_by_sid.get(sid, []) if d.status == "ACTIVE"]
            before_inventory.append({
                "structure_id": sid,
                "source": "YAML+DB" if (rt and db_s) else ("DB_ONLY" if db_s else ("YAML_ONLY" if rt else "CODE_DEFAULT")),
                "lifecycle_state_before": db_s.lifecycle_state if db_s else (rt.lifecycle_state if rt else "LIVE"),
                "config_expected_axis_map": rt.expected_channel_axes() if rt else [],
                "configured_detectors": list(rt.detectors.keys()) if rt else (["waveform_ae_legacy"] if sid == "bridge_demo_01" else ["spectral_tracking"]),
                "active_detector_versions_json_before": (db_s.active_detector_versions if db_s else {}) or {},
                "active_rows": [
                    {
                        "id": d.id,
                        "detector_id": d.detector_id,
                        "version": d.version,
                        "status": d.status,
                        "params_hash": d.params_hash,
                        "promoted_by": d.promoted_by,
                        "promoted_at": d.promoted_at.isoformat() if d.promoted_at else None,
                        "artifact_path": d.artifact_path,
                        "provenance": _read_artifact_provenance(
                            d.artifact_path, sup_map, d.version, d.holdout_metrics, d.metrics_summary
                        ),
                    }
                    for d in act_dvs
                ],
                "all_versions_count": len(dv_by_sid.get(sid, [])),
            })

        # 2. Retire Round-4-SUPERSEDED v_kw51_s1_20261128_172304 on kw51_lifecycle & transition invalid/uncalibrated structures to NO_VALID_CALIBRATION
        now = datetime.datetime.now(datetime.timezone.utc)
        for dv in dvs:
            if dv.structure_id == "kw51_lifecycle" and dv.version == "v_kw51_s1_20261128_172304" and dv.status == "ACTIVE":
                reason_sup = (
                    "Round 7 closeout invalidation: v_kw51_s1_20261128_172304 was marked SUPERSEDED in Round 4 "
                    "(built with wrong legacy [ay, az, ay, az] axes before HDF5 [az, ay, az, az] verification)."
                )
                dv.status = "ROLLED_BACK"
                dv.rollback_reason = reason_sup
                hm = dict(dv.holdout_metrics or {})
                hm["status"] = "SUPERSEDED"
                hm["superseded_reason"] = reason_sup
                dv.holdout_metrics = hm
                session.add(
                    AuditLog(
                        org_id=dv.org_id,
                        user_id="round7_governance_audit",
                        action="MODEL_ROLLBACK",
                        target_type="DETECTOR_VERSION",
                        target_id=f"{dv.detector_id}:{dv.version}->NONE",
                        details={
                            "structure_id": dv.structure_id,
                            "detector_id": dv.detector_id,
                            "rolled_back_from": dv.version,
                            "restored_version": None,
                            "reason": reason_sup,
                            "timestamp": now.isoformat(),
                        },
                        created_at=now,
                    )
                )
                if "kw51_lifecycle" in structs:
                    structs["kw51_lifecycle"].active_detector_versions = {}

        await session.flush()

        for sid in ("kw51", "kw51_lifecycle"):
            if sid in structs and structs[sid].lifecycle_state != StructureLifecycleState.NO_VALID_CALIBRATION.value:
                await transition_structure_lifecycle(
                    session=session,
                    structure_id=sid,
                    target_state=StructureLifecycleState.NO_VALID_CALIBRATION,
                    user_id="round7_governance_audit",
                    reason=(
                        f"Structure '{sid}' has zero valid calibrated ACTIVE detector versions "
                        "(legacy v_kw51_s1_20261128_172304 is Round 4 SUPERSEDED; Round 5/6 candidates failed gates)."
                    ),
                )
            elif sid in structs:
                await session.commit()

        # Re-read DB state after transition
        structs_after = {s.structure_id: s for s in (await session.execute(select(Structure).order_by(Structure.structure_id))).scalars().all()}
        active_after = list((await session.execute(select(DetectorVersion).where(DetectorVersion.status == "ACTIVE"))).scalars().all())

        # Test runtime loading into fresh PluggableStructureRegistry against updated DB
        rt_reg = StructureRegistry()
        rt_reg.load_from_configs_dir(REPO_ROOT / "configs")
        applied_after = await rt_reg.load_active_versions_from_db(session)
        runtime_after = {
            sid: {
                "lifecycle_state": rt.lifecycle_state,
                "has_valid_active_calibration": rt.has_valid_active_calibration,
                "calibration_invalid_reason": rt.calibration_invalid_reason,
                "threshold_sources": rt.detector_threshold_sources,
            }
            for sid, rt in rt_reg.runtimes.items()
        }

    # 3. Verify PostgreSQL DB constraint & trigger reject unauthorized direct ACTIVE activation
    db_guard_tests = {}
    async with sm() as s_chk:
        # 3a. Direct UPDATE setting status='ACTIVE' without promoted_by/promoted_at -> CHECK constraint must fail
        try:
            await s_chk.execute(text("UPDATE detector_versions SET status='ACTIVE', promoted_by=NULL, promoted_at=NULL WHERE version='v_kw51_r6_3mode_htrain' AND structure_id='kw51'"))
            await s_chk.commit()
            db_guard_tests["check_constraint_missing_promoted_meta"] = {"rejected": False}
        except Exception as exc:
            await s_chk.rollback()
            db_guard_tests["check_constraint_missing_promoted_meta"] = {"rejected": True, "error": str(exc).splitlines()[0]}

    async with sm() as s_trg:
        # 3b. Direct UPDATE setting status='ACTIVE' WITH fake promoted_by/promoted_at but NO AuditLog -> Trigger must fail on commit!
        try:
            await s_trg.execute(
                text(
                    "UPDATE detector_versions SET status='ACTIVE', promoted_by='rogue_bypass', promoted_at=now() "
                    "WHERE version='v_kw51_r6_3mode_htrain' AND structure_id='kw51'"
                )
            )
            await s_trg.commit()
            db_guard_tests["trigger_missing_audit_log"] = {"rejected": False}
        except Exception as exc:
            await s_trg.rollback()
            db_guard_tests["trigger_missing_audit_log"] = {"rejected": True, "error": str(exc).splitlines()[0]}

    out_payload = {
        "generated_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "structures_before_round7": before_inventory,
        "kw51_lifecycle_after": {
            sid: {
                "lifecycle_state": s.lifecycle_state,
                "active_detector_versions": s.active_detector_versions,
            }
            for sid, s in structs_after.items()
        },
        "active_detector_versions_remaining_in_db": [
            {"id": d.id, "structure_id": d.structure_id, "detector_id": d.detector_id, "version": d.version}
            for d in active_after
        ],
        "runtime_applied_count_after": applied_after,
        "runtime_states_after": runtime_after,
    }
    (OUT_DIR / "active_versions_inventory.json").write_text(json.dumps(out_payload, indent=2), encoding="utf-8")
    (OUT_DIR / "db_trigger_verification.json").write_text(json.dumps(db_guard_tests, indent=2), encoding="utf-8")
    print(json.dumps({"after_db": out_payload["kw51_lifecycle_after"], "db_guard_tests": db_guard_tests}, indent=2))


if __name__ == "__main__":
    asyncio.run(run_audit())
