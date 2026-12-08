"""Stage 7 Round 2 J13: Complete KW51 Replay Funnel, Advisory/Digest Path, Healthy-Month Baseline & Sustained Unplug.

Executes exclusively against DATABASE_URL_TEST (*_test) with source_mode='replay':
1. Exact 799-recording audit (201909..202001): per-month counts, transition vs post-retrofit attribution of the
   1 STRUCTURAL alert, and full funnel table redefining dedup_ratio strictly on alert-eligible events.
2. Active detector replay (spectral_tracking + waveform_ae calibrated strictly on healthy-train/healthy-val):
   - Healthy months (healthy-test-cold, healthy-test-warming, healthy-test-warm) -> advisories per recorded hour
   - changed-val & changed-test -> EWMA DRIFTING (POSSIBLE_SLOW_SHIFT) & DriftMonitor (REVIEW_CALIBRATION) ADVISORY alerts,
     Daily Digest (DigestRun) execution, and real Mailpit Daily Digest email capture.
3. Sustained sensor-unplug scenario (> fault_persist_frames=3): MAINTENANCE alert created, 0 STRUCTURAL alerts,
   and all active structural detectors transition to LOW_CONFIDENCE.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
from pathlib import Path
import platform
import sys
import time
from typing import Any, Dict, List

from cryptography.fernet import Fernet
import h5py
import httpx
import numpy as np
import psutil
from sklearn.linear_model import HuberRegressor
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.policy import AlertCandidateEvent, SILENT_LOG_ONLY_STATES
from app.alerts.service import AlertService
from app.alerts.templates import render_alert_notification
from app.core.config import settings
from app.db.models import Alert, ChannelConfig, Contact, DigestRun, Event, NotificationJob, NotificationRule, Structure
from app.detectors.base import DetectorState
from app.detectors.registry import StructureRuntime
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.detectors.waveform_ae import WaveformAEDetector
from app.evaluation.loader_protocol_b import ProtocolBSplitsLoader
from app.ingestion.base import EventType, Frame, LifecycleEvent
from app.learning.drift_monitor import DriftMonitor
from app.notifications.channels.base import DeliveryResult
from app.notifications.channels.email_smtp import SMTPEmailChannel
from app.notifications.digest import run_daily_digests
from app.notifications.signing import sign_webhook_payload
from app.notifications.worker import NotificationWorker
from app.schemas.structure_config import (
    AcquisitionMode,
    DetectorConfig,
    IngestionSourceConfig,
    ModeConfig,
    SensorConfig as SchemaSensor,
    SensorType,
    StructureConfig,
)

TEST_DB_URL = os.environ.get("DATABASE_URL_TEST") or settings.DATABASE_URL_TEST
if not TEST_DB_URL.split("/")[-1].split("?")[0].endswith("_test"):
    raise RuntimeError(f"Refusing to run replay script on non-test DB: {TEST_DB_URL}")

os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ["ENVIRONMENT"] = "test"
os.environ.setdefault("SHM_SECRETS_KEYS", Fernet.generate_key().decode("ascii"))
settings.DATABASE_URL = TEST_DB_URL
settings.ENVIRONMENT = "test"

ARTIFACT_WEIGHTS = REPO_ROOT / "artifacts" / "kw51_lifecycle" / "spectral_tracking" / "v_kw51_s1_20261128_172304" / "model_weights.json"
SHIPPED_KW51_YAML = REPO_ROOT / "configs" / "kw51.yaml"
CHANGED_H5_FILES = [
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201909_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201910_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201911_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_201912_50hz.h5",
    REPO_ROOT / "data" / "kw51" / "cache_50hz" / "ambient_202001_50hz.h5",
]
OUT_DIR = REPO_ROOT / "results" / "alerts"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _apply_frozen_weights(
    det: SpectralTrackingDetector,
    weights_path: Path,
    ewma_tau: float | None = None,
    preserve_tau: bool = True,
) -> None:
    raw = json.loads(weights_path.read_text(encoding="utf-8"))
    regs: List[HuberRegressor] = []
    for m in raw["temperature_models"]:
        hr = HuberRegressor()
        hr.coef_ = np.asarray(m["coef"], dtype=np.float64)
        hr.intercept_ = float(m["intercept"])
        hr.scale_ = 1.0
        regs.append(hr)
    det.regressors = regs
    det.inv_cov = np.asarray(raw["covariance_inv"], dtype=np.float64)
    det.cov = np.linalg.pinv(det.inv_cov)
    if not preserve_tau or not getattr(det, "tau", None):
        det.tau = float(raw["operating_threshold"])
    det.temp_model_type = "linear"
    cov_meta = raw.get("coverage") or {}
    det.training_temp_range = (float(cov_meta.get("t_min_c", 1.5)), float(cov_meta.get("t_max_c", 23.5)))
    if ewma_tau is not None:
        det.ewma_tau = float(ewma_tau)
    det.is_fitted = True


def _build_kw51_config(structure_id: str, include_waveform_ae: bool = False) -> StructureConfig:
    """Load shipped configs/kw51.yaml verbatim, overriding only structure_id and replay source type."""
    cfg = StructureConfig.from_yaml(SHIPPED_KW51_YAML)
    cfg.structure_id = structure_id
    cfg.ingestion.type = "replay"
    if not include_waveform_ae:
        cfg.detectors = [d for d in cfg.detectors if d.type != "waveform_ae"]
    return cfg


def _build_legacy_j13_config(structure_id: str, include_waveform_ae: bool = False) -> StructureConfig:
    """Round 1-3 synthetic J13 config ([ay,az,ay,az], tau=16.61, fault_persist_frames=1)."""
    sensors = [
        SchemaSensor(id="k1_y", name="k1_y", type=SensorType.ACCEL, channel_index=0, axis="ay", unit="m/s^2"),
        SchemaSensor(id="k2_z", name="k2_z", type=SensorType.ACCEL, channel_index=1, axis="az", unit="m/s^2"),
        SchemaSensor(id="k3_y", name="k3_y", type=SensorType.ACCEL, channel_index=2, axis="ay", unit="m/s^2"),
        SchemaSensor(id="k4_z", name="k4_z", type=SensorType.ACCEL, channel_index=3, axis="az", unit="m/s^2"),
        SchemaSensor(id="temp_c", name="temp_c", type=SensorType.TEMP, channel_index=4, axis="temp", unit="degC"),
    ]
    modes = [
        ModeConfig(name="Mode 1", band_hz=(0.48, 0.55), channel_type="az"),
        ModeConfig(name="Mode 2", band_hz=(1.18, 1.28), channel_type="ay"),
        ModeConfig(name="Mode 3", band_hz=(1.80, 2.00), channel_type="az"),
        ModeConfig(name="Mode 4", band_hz=(2.35, 2.52), channel_type="az"),
    ]
    detectors = [
        DetectorConfig(
            detector_id="spectral_tracking",
            type="spectral_tracking",
            update_cadence_seconds=300.0,
            min_channels=2,
            params={"window_sec": 300.0, "temp_model_type": "linear", "ewma_min_observations": 10},
        )
    ]
    if include_waveform_ae:
        detectors.append(
            DetectorConfig(
                detector_id="waveform_ae",
                type="waveform_ae",
                update_cadence_seconds=60.0,
                min_channels=2,
                params={"seq_len": 50},
            )
        )
    cfg = StructureConfig(
        structure_id=structure_id,
        name="KW51 Stage 7 Legacy J13 Bridge",
        structure_type="steel_arch_railway_bridge",
        fs=50.0,
        acquisition_mode=AcquisitionMode.SCHEDULED_RECORDINGS,
        sensors=sensors,
        modes=modes,
        detectors=detectors,
        ingestion=IngestionSourceConfig(
            type="replay",
            reset_on_recording_boundary=True,
            clear_persistence_on_recording_boundary=False,
        ),
    )
    cfg.quality.fault_persist_frames = 3
    return cfg


def _reconcile_ewma_thresholds(loader: ProtocolBSplitsLoader, weights_path: Path) -> Dict[str, Any]:
    """Reconcile exact ewma_tau (span=20, 99th pct on healthy-val) across Round 3 vs runtime J13."""
    from app.evaluation.detectors.spectral_tracker_s1 import SpectralTracker_S1

    val_meta = loader.get_recording_ids_for_split("healthy-val")
    val_recs = loader.load_recordings(val_meta)
    chg_meta = loader.get_recording_ids_for_split("changed-val")
    chg_recs = loader.load_recordings(chg_meta)

    def _ewma_99(scores: List[float], use_pandas: bool = False) -> float:
        alpha = 2.0 / 21.0
        vals = []
        cur = None
        for s in scores:
            cur = s if cur is None else alpha * s + (1.0 - alpha) * cur
            vals.append(cur)
        return float(np.percentile(vals, 99.0)) if vals else 0.0

    # A) Stage 6 Protocol B S1 (fitted on healthy-train 343, SpectralTracker_S1 extractor)
    train_meta = loader.get_recording_ids_for_split("healthy-train")
    train_recs = loader.load_recordings(train_meta)
    proto_det = SpectralTracker_S1()
    proto_det.fit(train_recs, train_meta)
    proto_val_scores = []
    for r in val_recs:
        fv, tc, st = proto_det.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None:
            feats = np.array([[tc, max(0.0, -tc)]], dtype=np.float64)
            preds = np.array([reg.predict(feats[:, : len(reg.coef_)])[0] for reg in proto_det.regressors], dtype=np.float64)
            res = fv - preds
            proto_val_scores.append(float(res @ proto_det.inv_cov @ res))
    proto_tau_ewma = _ewma_99(proto_val_scores)

    # B) Stage 6 DB kw51_lifecycle candidate (ARTIFACT_WEIGHTS + SpectralTracker_S1 extractor, all temps)
    raw = json.loads(weights_path.read_text(encoding="utf-8"))
    db_s1 = SpectralTracker_S1()
    regs_s1: List[HuberRegressor] = []
    for m in raw["temperature_models"]:
        hr = HuberRegressor()
        hr.coef_ = np.asarray(m["coef"], dtype=np.float64)
        hr.intercept_ = float(m["intercept"])
        hr.scale_ = 1.0
        regs_s1.append(hr)
    db_s1.regressors = regs_s1
    db_s1.inv_cov = np.asarray(raw["covariance_inv"], dtype=np.float64)
    db_val_scores_all = []
    db_chg_scores = []
    for r in val_recs:
        fv, tc, st = db_s1.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None:
            feats = np.array([[tc, max(0.0, -tc)]], dtype=np.float64)
            preds = np.array([reg.predict(feats[:, : len(reg.coef_)])[0] for reg in db_s1.regressors], dtype=np.float64)
            res = fv - preds
            db_val_scores_all.append(float(res @ db_s1.inv_cov @ res))
    for r in chg_recs:
        fv, tc, st = db_s1.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None:
            feats = np.array([[tc, max(0.0, -tc)]], dtype=np.float64)
            preds = np.array([reg.predict(feats[:, : len(reg.coef_)])[0] for reg in db_s1.regressors], dtype=np.float64)
            res = fv - preds
            db_chg_scores.append(float(res @ db_s1.inv_cov @ res))
    db_s1_tau_ewma = _ewma_99(db_val_scores_all)

    # C) Runtime J13 SpectralTrackingDetector (with in-envelope filter [1.5, 23.5] C on healthy-val)
    prod_det = SpectralTrackingDetector(detector_id="s1_cal", update_cadence_seconds=300.0, params={"window_sec": 300.0})
    _apply_frozen_weights(prod_det, weights_path, preserve_tau=False)
    prod_val_all = []
    prod_val_env = []
    prod_chg_scores = []
    for r in val_recs:
        fv, tc, st, _ = prod_det.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None:
            d2, _ = prod_det._compute_mahalanobis(fv, tc)
            prod_val_all.append(d2)
            t_min, t_max = prod_det.training_temp_range
            if t_min <= tc <= t_max:
                prod_val_env.append(d2)
    for r in chg_recs:
        fv, tc, st, _ = prod_det.extract_frequencies(r)
        if st == "OK" and fv is not None and tc is not None:
            d2, _ = prod_det._compute_mahalanobis(fv, tc)
            prod_chg_scores.append(d2)

    prod_tau_all = _ewma_99(prod_val_all)
    prod_tau_env = _ewma_99(prod_val_env)

    # D) Shipped configs/kw51.yaml + DataQualityLayer usable_mask (Round 4 Step 5: [az, ay, az, az], tau=28.91)
    ship_cfg = _build_kw51_config("kw51_ship_cal")
    ship_rt = StructureRuntime(config=ship_cfg)
    ship_det = ship_rt.detectors["spectral_tracking"]
    _apply_frozen_weights(ship_det, weights_path, preserve_tau=True)
    ql = ship_rt.quality_layer
    ship_val_env = []
    ship_chg_scores = []

    def _usable_mask_from_qr(qr_obj) -> List[bool]:
        mask: List[bool] = []
        for s_cfg in ship_cfg.sensors:
            st_obj = qr_obj.sensors.get(s_cfg.id) or qr_obj.sensors.get(s_cfg.name)
            st_str = str(getattr(st_obj.status, "value", st_obj.status)) if st_obj is not None else ""
            mask.append(st_str not in ("FAULT", "OFFLINE"))
        return mask

    for idx_r, r in enumerate(val_recs):
        fr = Frame(structure_id="kw51_ship_cal", sensor_ids=ship_cfg.channel_names, t0=(idx_r + 1) * 600_000_000_000, fs=50.0, samples=r, seq=idx_r, source_id="cal")
        pairs, _ = ql.evaluate_frame(fr)
        for _ord_f, qr in pairs:
            fv, tc, st, _ = ship_det.extract_frequencies(r, usable_mask=_usable_mask_from_qr(qr))
            if st == "OK" and fv is not None and tc is not None:
                t_min, t_max = ship_det.training_temp_range
                if t_min <= tc <= t_max:
                    d2, _ = ship_det._compute_mahalanobis(fv, tc)
                    ship_val_env.append(d2)
    ql2 = StructureRuntime(config=_build_kw51_config("kw51_ship_cal_chg")).quality_layer
    for idx_r, r in enumerate(chg_recs):
        fr = Frame(structure_id="kw51_ship_cal_chg", sensor_ids=ship_cfg.channel_names, t0=(idx_r + 1) * 600_000_000_000, fs=50.0, samples=r, seq=idx_r, source_id="cal")
        pairs, _ = ql2.evaluate_frame(fr)
        for _ord_f, qr in pairs:
            fv, tc, st, _ = ship_det.extract_frequencies(r, usable_mask=_usable_mask_from_qr(qr))
            if st == "OK" and fv is not None and tc is not None:
                d2, _ = ship_det._compute_mahalanobis(fv, tc)
                ship_chg_scores.append(d2)
    ship_tau_env = _ewma_99(ship_val_env)

    # Check changed-val EWMA recall under each threshold on its valid recordings
    def _chg_recall(scores: List[float], tau_e: float) -> tuple[int, int]:
        alpha = 2.0 / 21.0
        cur = None
        hits = 0
        for s in scores:
            cur = s if cur is None else alpha * s + (1.0 - alpha) * cur
            if cur >= tau_e:
                hits += 1
        return hits, len(scores)

    return {
        "protocol_b_s1": {
            "tau_ewma": round(proto_tau_ewma, 4),
            "n_healthy_val_valid": len(proto_val_scores),
            "temp_filter": "none",
            "extractor": "SpectralTracker_S1 (channels=[0..3], 12*std crest gate)",
        },
        "db_artifact_s1_extractor": {
            "tau_ewma": round(db_s1_tau_ewma, 4),
            "n_healthy_val_valid": len(db_val_scores_all),
            "temp_filter": "none",
            "extractor": "SpectralTracker_S1 + ARTIFACT_WEIGHTS",
            "changed_val_hits": _chg_recall(db_chg_scores, db_s1_tau_ewma)[0],
            "changed_val_valid": _chg_recall(db_chg_scores, db_s1_tau_ewma)[1],
        },
        "db_artifact_runtime_unfiltered": {
            "tau_ewma": round(prod_tau_all, 4),
            "n_healthy_val_valid": len(prod_val_all),
            "temp_filter": "none",
            "extractor": "SpectralTrackingDetector (legacy J13 axis map)",
        },
        "db_artifact_j13_in_envelope": {
            "tau_ewma": round(prod_tau_env, 4),
            "n_healthy_val_valid": len(prod_val_env),
            "temp_filter": "[1.5, 23.5] C",
            "extractor": "SpectralTrackingDetector (legacy J13 axis map + in-envelope)",
            "changed_val_hits": _chg_recall(prod_chg_scores, prod_tau_env)[0],
            "changed_val_valid": _chg_recall(prod_chg_scores, prod_tau_env)[1],
        },
        "shipped_yaml_gated_in_envelope": {
            "tau_ewma": round(ship_tau_env, 4),
            "n_healthy_val_valid": len(ship_val_env),
            "temp_filter": "[1.5, 23.5] C + DataQualityLayer usable_mask",
            "extractor": "configs/kw51.yaml [az, ay, az, az] + usable_mask",
            "changed_val_hits": _chg_recall(ship_chg_scores, ship_tau_env)[0],
            "changed_val_valid": _chg_recall(ship_chg_scores, ship_tau_env)[1],
        },
    }


def _replay_h5_records(
    rt: StructureRuntime,
    records_meta: List[dict],
    cache_dir: Path,
    cfg: StructureConfig,
    raw_trace: List[Dict[str, Any]],
    per_rec_log: List[Dict[str, Any]] | None = None,
) -> tuple[int, float]:
    by_month: Dict[str, List[dict]] = {}
    for r in records_meta:
        by_month.setdefault(r["month"], []).append(r)

    seq = 0
    hours = 0.0
    for month in sorted(by_month.keys()):
        h5_path = cache_dir / f"{month}_50hz.h5"
        if not h5_path.is_file():
            continue
        with h5py.File(h5_path, "r") as f:
            grp = f["recordings"]
            for rec_meta in by_month[month]:
                rk = rec_meta["recording_id"]
                if rk not in grp:
                    continue
                arr = np.asarray(grp[rk][:], dtype=np.float32)
                if len(arr) < 1000:
                    continue
                hours += len(arr) / (50.0 * 3600.0)
                dt_start = datetime.datetime.fromisoformat(str(rec_meta["timestamp"])).replace(tzinfo=datetime.timezone.utc)
                t0_ns = int(dt_start.timestamp() * 1e9)
                rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id=cfg.structure_id, source_id="kw51_h5_replay", timestamp_ns=t0_ns, recording_id=rk, details={"recording_id": rk}))
                before_n = len(raw_trace)
                rt.push_ingestion_item(
                    Frame(
                        structure_id=cfg.structure_id,
                        sensor_ids=cfg.channel_names,
                        t0=t0_ns,
                        fs=50.0,
                        samples=arr,
                        seq=seq,
                        source_id="kw51_h5_replay",
                        flags={"historical_replay": True, "source_mode": "replay", "recording_id": rk},
                    )
                )
                if per_rec_log is not None:
                    s1_out = rt.latest_outputs.get("spectral_tracking")
                    qr = rt.last_quality_report
                    t_c = float(np.nanmean(arr[:, 4])) if arr.shape[1] >= 5 and np.isfinite(arr[:, 4]).any() else None
                    st_val = str(s1_out.state.value if hasattr(s1_out.state, "value") else s1_out.state) if s1_out else "UNKNOWN"
                    det_info = dict(s1_out.details or {}) if s1_out else {}
                    per_rec_log.append({
                        "month": month,
                        "recording_id": rk,
                        "rec_ts": str(rec_meta["timestamp"]),
                        "temp_c": round(t_c, 3) if t_c is not None else None,
                        "s1_state": st_val,
                        "s1_reason": s1_out.reason if s1_out else None,
                        "drift_advisory": bool(det_info.get("drift_advisory", False)),
                        "faulted_channels": {str(k): str(v) for k, v in (qr.faulted_channels.items() if qr and qr.faulted_channels else [])},
                        "offline_channels": list(qr.offline_channels) if (qr and qr.offline_channels) else [],
                    })
                rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id=cfg.structure_id, source_id="kw51_h5_replay", details={"recording_id": rk}))
                for item in raw_trace[before_n:]:
                    item["month"] = month
                    item["recording_id"] = rk
                    item["rec_ts"] = str(rec_meta["timestamp"])
                seq += 1
    return seq, round(hours, 2)


def _temp_bin_label(t: float | None) -> str:
    if t is None:
        return "unknown"
    if t < 1.5:
        return "<1.5C (out-of-env)"
    if t < 5.0:
        return "[1.5, 5.0)C"
    if t < 10.0:
        return "[5.0, 10.0)C"
    if t < 15.0:
        return "[10.0, 15.0)C"
    if t < 20.0:
        return "[15.0, 20.0)C"
    if t <= 23.5:
        return "[20.0, 23.5]C"
    return ">23.5C (out-of-env)"


def _parse_ts_utc(ts_str: str | None) -> datetime.datetime | None:
    if not ts_str:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(ts_str))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def _summarize_per_recording_advisories(
    rec_logs: List[Dict[str, Any]],
    transition_events: List[AlertCandidateEvent],
    rolling_window: int = 20,
    rolling_threshold: float = 0.65,
) -> Dict[str, Any]:
    """Summarize transition events, recording-level state/DRIFTING rates, rolling-share rule, and time-to-first-flag (days)."""
    from collections import deque

    by_month: Dict[str, Dict[str, Any]] = {}
    by_tbin: Dict[str, Dict[str, Any]] = {}
    valid_win: deque[int] = deque(maxlen=rolling_window)
    rolling_flags: List[bool] = []
    min_required = int(np.ceil(rolling_window * rolling_threshold - 1e-12))

    split_start_dt = _parse_ts_utc(rec_logs[0].get("rec_ts")) if rec_logs else None
    first_flag_dt: Dict[str, datetime.datetime | None] = {
        "WARNING": None,
        "CRITICAL": None,
        "EWMA_DRIFT": None,
        "ROLLING_SHARE": None,
    }

    for row in rec_logs:
        st_u = str(row.get("s1_state", "")).upper()
        is_valid = st_u in ("NORMAL", "WARNING", "CRITICAL")
        is_warn = st_u == "WARNING"
        is_crit = st_u == "CRITICAL"
        is_drift = bool(row.get("drift_advisory", False))
        if is_valid:
            valid_win.append(1 if is_drift else 0)
        is_rolling = is_valid and len(valid_win) == rolling_window and sum(valid_win) >= min_required
        rolling_flags.append(is_rolling)

        dt_cur = _parse_ts_utc(row.get("rec_ts"))
        if dt_cur is not None:
            if is_warn and first_flag_dt["WARNING"] is None:
                first_flag_dt["WARNING"] = dt_cur
            if is_crit and first_flag_dt["CRITICAL"] is None:
                first_flag_dt["CRITICAL"] = dt_cur
            if is_drift and first_flag_dt["EWMA_DRIFT"] is None:
                first_flag_dt["EWMA_DRIFT"] = dt_cur
            if is_rolling and first_flag_dt["ROLLING_SHARE"] is None:
                first_flag_dt["ROLLING_SHARE"] = dt_cur

        m = row["month"]
        tb = _temp_bin_label(row["temp_c"])
        for grp_map, key in ((by_month, m), (by_tbin, tb)):
            b = grp_map.setdefault(
                key,
                {
                    "total_recordings": 0,
                    "valid_recordings": 0,
                    "warning_recordings": 0,
                    "critical_recordings": 0,
                    "drifting_recordings": 0,
                    "rolling_share_flagged_recordings": 0,
                },
            )
            b["total_recordings"] += 1
            if is_valid:
                b["valid_recordings"] += 1
            if is_warn:
                b["warning_recordings"] += 1
            if is_crit:
                b["critical_recordings"] += 1
            if is_drift:
                b["drifting_recordings"] += 1
            if is_rolling:
                b["rolling_share_flagged_recordings"] += 1

    for grp_map in (by_month, by_tbin):
        for b in grp_map.values():
            denom_v = max(1, b["valid_recordings"])
            denom_t = max(1, b["total_recordings"])
            b["warning_rate_valid"] = round(b["warning_recordings"] / denom_v, 4)
            b["critical_rate_valid"] = round(b["critical_recordings"] / denom_v, 4)
            b["drifting_recording_share"] = round(b["drifting_recordings"] / denom_v, 4)
            b["drifting_share_of_total"] = round(b["drifting_recordings"] / denom_t, 4)
            b["rolling_share_rate_valid"] = round(b["rolling_share_flagged_recordings"] / denom_v, 4)

    valid_total = sum(1 for r in rec_logs if r["s1_state"] in ("NORMAL", "WARNING", "CRITICAL"))
    warn_total = sum(1 for r in rec_logs if r["s1_state"] == "WARNING")
    crit_total = sum(1 for r in rec_logs if r["s1_state"] == "CRITICAL")
    drift_total = sum(1 for r in rec_logs if r["drift_advisory"])
    rolling_total = sum(1 for fl in rolling_flags if fl)

    ttf_days: Dict[str, float | None] = {}
    for key, dt_f in first_flag_dt.items():
        if split_start_dt is not None and dt_f is not None:
            ttf_days[key] = round((dt_f - split_start_dt).total_seconds() / 86400.0, 3)
        else:
            ttf_days[key] = None

    return {
        "transition_events": sum(1 for e in transition_events if e.detector_state == "DRIFTING"),
        "drifting_recordings": drift_total,
        "rolling_share_flagged_recordings": rolling_total,
        "rolling_share_rule": f"W={rolling_window} valid, threshold>={rolling_threshold:.2f} (>={min_required}/{rolling_window})",
        "warning_recordings": warn_total,
        "critical_recordings": crit_total,
        "valid_recordings": valid_total,
        "total_recordings": len(rec_logs),
        "warning_rate_valid": round(warn_total / max(1, valid_total), 4),
        "critical_rate_valid": round(crit_total / max(1, valid_total), 4),
        "per_recording_share_valid": round(drift_total / max(1, valid_total), 4),
        "rolling_share_rate_valid": round(rolling_total / max(1, valid_total), 4),
        "split_start_utc": split_start_dt.isoformat() if split_start_dt else None,
        "first_flag_timestamps_utc": {k: (v.isoformat() if v else None) for k, v in first_flag_dt.items()},
        "time_to_first_flag_days": ttf_days,
        "by_month": dict(sorted(by_month.items())),
        "by_temperature_bin": by_tbin,
    }


async def run_j13_round2() -> Dict[str, Any]:
    loader = ProtocolBSplitsLoader()
    tau_reconciliation = _reconcile_ewma_thresholds(loader, ARTIFACT_WEIGHTS)
    ewma_tau = float(tau_reconciliation["shipped_yaml_gated_in_envelope"]["tau_ewma"])
    legacy_ewma_tau = float(tau_reconciliation["db_artifact_j13_in_envelope"]["tau_ewma"])

    # Fit WaveformAE strictly on healthy-train & healthy-val so both active detectors run
    ship_tmpl = _build_kw51_config("kw51_ae_tmpl")
    leg_tmpl = _build_legacy_j13_config("kw51_leg_tmpl")
    train_recs = loader.load_recordings(loader.get_recording_ids_for_split("healthy-train"), max_count=20)
    val_recs = loader.load_recordings(loader.get_recording_ids_for_split("healthy-val"), max_count=10)
    ae_ref = WaveformAEDetector(
        detector_id="waveform_ae",
        update_cadence_seconds=60.0,
        params={"fs": 50.0, "input_size": 5, "target_size": 4, "min_channels": 2, "seq_len": 50},
        channel_names=ship_tmpl.channel_names,
    )
    ae_ref.fit(train_recs, val_recordings=val_recs, epochs=3)
    ae_leg = WaveformAEDetector(
        detector_id="waveform_ae",
        update_cadence_seconds=60.0,
        params={"fs": 50.0, "input_size": 5, "target_size": 4, "min_channels": 2, "seq_len": 50},
        channel_names=leg_tmpl.channel_names,
    )
    ae_leg.fit(train_recs, val_recordings=val_recs, epochs=3)

    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE notification_attempts, notification_jobs, alert_history, "
                "false_alarm_feedback, maintenance_windows, notification_rules, digest_runs, "
                "channel_configs, contacts, events, alerts, detector_versions, structure_configs, structures "
                "RESTART IDENTITY CASCADE;"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO orgs (id, name, timezone, digest_hour_local, digest_minute_local) "
                "VALUES ('default_org', 'Default Organization', 'Europe/Brussels', 7, 0) "
                "ON CONFLICT (id) DO UPDATE SET timezone='Europe/Brussels', digest_hour_local=7, digest_minute_local=0;"
            )
        )

    try:
        async with httpx.AsyncClient(timeout=3.0) as c:
            await c.delete("http://127.0.0.1:8025/api/v1/messages")
    except Exception:
        pass

    struct_id = "kw51_stage7_replay"
    struct_legacy_111 = "kw51_legacy_111_audit"
    async with sm() as session:
        session.add_all([
            Structure(
                structure_id=struct_id,
                org_id="default_org",
                name="KW51 Stage 7 Replay Bridge (Shipped YAML)",
                structure_type="steel_arch_railway_bridge",
                lifecycle_state="LIVE",
                active_detector_versions={"spectral_tracking": "v_kw51_s1_20261128_172304", "waveform_ae": "v1"},
            ),
            Structure(
                structure_id=struct_legacy_111,
                org_id="default_org",
                name="KW51 Stage 7 Legacy 111-CRITICAL Audit",
                structure_type="steel_arch_railway_bridge",
                lifecycle_state="LIVE",
                active_detector_versions={"spectral_tracking": "v_kw51_s1_20261128_172304", "waveform_ae": "v1"},
            ),
        ])
        c_eng = Contact(org_id="default_org", name="KW51 Duty Engineer", role="STRUCTURAL_ENGINEER", email="kw51-ops@example.org", is_active=True)
        ch_prod = ChannelConfig(org_id="default_org", name="Prod SMTP (Blocked in Replay)", channel_type="EMAIL", endpoint_or_host="smtp.prod.example.org", secret_ref="env:DUMMY_PROD_SMTP", is_test_sink=False, enabled=True)
        ch_mp = ChannelConfig(org_id="default_org", name="Mailpit Replay Sink", channel_type="MAILPIT", endpoint_or_host="127.0.0.1", is_test_sink=True, enabled=True)
        ch_mock = ChannelConfig(org_id="default_org", name="Mock Test Webhook", channel_type="MOCK", endpoint_or_host="mock://webhook", is_test_sink=True, enabled=True)
        session.add_all([c_eng, ch_prod, ch_mp, ch_mock])
        await session.flush()
        for target_sid in (struct_id, struct_legacy_111):
            for cls in ("STRUCTURAL", "MAINTENANCE", "ADVISORY"):
                session.add(
                    NotificationRule(
                        org_id="default_org",
                        structure_id=target_sid,
                        alert_class=cls,
                        min_severity="INFO",
                        recipient_contact_ids=[c_eng.id],
                        channel_config_ids=[ch_prod.id, ch_mp.id, ch_mock.id],
                        cooldown_seconds=1800,
                        reminder_interval_seconds=1800,
                        escalation_delay_seconds=3600,
                        digest_only=(cls == "ADVISORY"),
                        enabled=True,
                    )
                )
        await session.commit()

    # ── Part 1: Full 799-Recording Audit (201909..202001) with Shipped configs/kw51.yaml ──
    months_summary: Dict[str, Any] = {}
    records_799: List[dict] = []
    for p in CHANGED_H5_FILES:
        month_name = p.stem.replace("_50hz", "")
        with h5py.File(p, "r") as f:
            keys = sorted(list(f["recordings"].keys()))
            cnt = 0
            ts_vals: List[str] = []
            for rk in keys:
                arr = f["recordings"][rk]
                if len(arr) < 1000:
                    continue
                t = dict(arr.attrs).get("timestamp", "2019-10-01T00:00:00")
                if isinstance(t, bytes):
                    t = t.decode()
                records_799.append({"month": month_name, "recording_id": rk, "timestamp": t})
                ts_vals.append(t)
                cnt += 1
            months_summary[month_name] = {"count": cnt, "min": min(ts_vals), "max": max(ts_vals)}

    cfg_799 = _build_kw51_config(struct_id, include_waveform_ae=True)
    rt_799 = StructureRuntime(config=cfg_799)
    rt_799.set_lifecycle_state("LIVE")
    rt_799.source_mode = "replay"
    rt_799.run_namespace = "stage7_r4_799_shipped"
    _apply_frozen_weights(rt_799.detectors["spectral_tracking"], ARTIFACT_WEIGHTS, ewma_tau=ewma_tau, preserve_tau=True)
    rt_799.detectors["spectral_tracking"].persistence_k = 2
    rt_799.detectors["waveform_ae"] = ae_ref

    raw_trace_799: List[Dict[str, Any]] = []
    events_799: List[AlertCandidateEvent] = []
    rec_logs_799: List[Dict[str, Any]] = []

    class _TraceBridge:
        def __init__(self, lst_ev: List[AlertCandidateEvent], lst_tr: List[Dict[str, Any]]) -> None:
            self.lst_ev = lst_ev
            self.lst_tr = lst_tr

        def submit_background(self, ev: AlertCandidateEvent) -> None:
            self.lst_ev.append(ev)
            self.lst_tr.append({"detector_id": ev.detector_id, "detector_state": ev.detector_state, "score": ev.score, "summary": ev.summary})

    rt_799.alert_bridge = _TraceBridge(events_799, raw_trace_799)
    rec_799_cnt, rec_799_hours = _replay_h5_records(rt_799, records_799, REPO_ROOT / "data" / "kw51" / "cache_50hz", cfg_799, raw_trace_799, per_rec_log=rec_logs_799)

    first_struct_799 = next((x for x in raw_trace_799 if x["detector_state"] in ("WARNING", "CRITICAL")), None)
    if first_struct_799 is not None:
        rec_dt = _parse_ts_utc(first_struct_799.get("rec_ts"))
        is_retro = rec_dt is not None and rec_dt < datetime.datetime(2019, 9, 27, tzinfo=datetime.timezone.utc)
        first_struct_799 = {
            **first_struct_799,
            "split_period": "transition-period" if is_retro else "changed-post-retrofit",
            "note": "KW51 retrofit ran 2019-05-15 to 2019-09-26; changed-val starts 2019-09-27.",
        }
    raw_by_state_799: Dict[str, int] = {}
    for x in raw_trace_799:
        raw_by_state_799[x["detector_state"]] = raw_by_state_799.get(x["detector_state"], 0) + 1
    eligible_799 = [e for e in events_799 if str(e.detector_state).upper() != "NORMAL" and str(e.detector_state).upper() not in SILENT_LOG_ONLY_STATES]

    qual_spike_frames_799 = [r for r in rec_logs_799 if r["faulted_channels"]]
    qual_by_cause: Dict[str, int] = {}
    qual_by_channel_and_cause: Dict[str, int] = {}
    for r in qual_spike_frames_799:
        for ch_name, reason in r["faulted_channels"].items():
            qual_by_cause[reason] = qual_by_cause.get(reason, 0) + 1
            key = f"{ch_name}::{reason}"
            qual_by_channel_and_cause[key] = qual_by_channel_and_cause.get(key, 0) + 1
    sf_events_799 = [e for e in events_799 if e.detector_state == "SENSOR_FAULT"]
    tload_events_799 = [e for e in events_799 if e.detector_state == "TRANSIENT_LOAD"]
    transient_load_recs_799 = sum(1 for r in rec_logs_799 if r["s1_state"] == "TRANSIENT_LOAD")
    missing_peak_recs_799 = sum(1 for r in rec_logs_799 if r["s1_state"] == "MISSING_PEAK")

    # Persist shipped 799-recording replay through AlertService & track exact funnel
    svc = AlertService()
    lat_ms: List[float] = []
    async with sm() as session:
        for ev in events_799:
            t0_ns = time.perf_counter_ns()
            await svc.ingest_event(session, ev)
            lat_ms.append((time.perf_counter_ns() - t0_ns) / 1e6)
        await session.commit()
        await session.execute(text("UPDATE notification_jobs SET next_attempt_at = now() - interval '1 second' WHERE status = 'QUEUED'"))
        await session.commit()

    captured_webhooks: List[Dict[str, Any]] = []

    def _mock_wh(job, ch_cfg):
        body = {k: v for k, v in (job.payload or {}).items() if k != "rendered"}
        body["delivery_id"] = str(job.id)
        raw = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ts_int = int(time.time())
        sig = sign_webhook_payload(raw, "kw51-replay-webhook-secret", ts_int)
        captured_webhooks.append({"job_id": job.id, "headers": {"X-SHM-Delivery-Id": str(job.id), "X-SHM-Timestamp": str(ts_int), "X-SHM-Signature": sig}, "payload": body})
        return DeliveryResult(ok=True, status_code=200, response_summary="Mock webhook captured")

    worker = NotificationWorker(sm, email_channel=SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=1025, use_tls=False), mock_sender=_mock_wh)
    drain_799 = await worker.process_once(run_timers=False, batch_limit=400)

    async with sm() as vs:
        alerts_799 = (await vs.execute(select(Alert).where(Alert.structure_id == struct_id).order_by(Alert.id.asc()))).scalars().all()
        by_class_799: Dict[str, int] = {}
        maint_incidents_799: List[Dict[str, Any]] = []
        structural_incidents_799: List[Dict[str, Any]] = []
        for a in alerts_799:
            by_class_799[a.alert_class] = by_class_799.get(a.alert_class, 0) + 1
            if a.alert_class == "MAINTENANCE":
                maint_incidents_799.append({
                    "id": a.id,
                    "alert_subtype": a.alert_subtype,
                    "detector_id": a.detector_id,
                    "severity": a.severity,
                    "affected_items": list(a.affected_items or []),
                    "occurrence_count": a.occurrence_count,
                    "summary": (a.nodes_json or {}).get("summary"),
                })
            elif a.alert_class == "STRUCTURAL":
                structural_incidents_799.append({
                    "id": a.id,
                    "detector_id": a.detector_id,
                    "severity": a.severity,
                    "occurrence_count": a.occurrence_count,
                    "condition_cleared": bool(a.condition_cleared),
                    "evidence_from": a.evidence_from.isoformat() if a.evidence_from else None,
                    "evidence_to": a.evidence_to.isoformat() if a.evidence_to else None,
                    "first_seen": a.first_seen.isoformat() if a.first_seen else None,
                    "last_seen": a.last_seen.isoformat() if a.last_seen else None,
                    "summary": (a.nodes_json or {}).get("summary"),
                })
        tload_db_count = (await vs.execute(select(func.count()).select_from(Event).where(Event.structure_id == struct_id, Event.type == "TRANSIENT_LOAD"))).scalar_one()
        jobs_rows = (
            await vs.execute(
                select(NotificationJob).join(Alert, NotificationJob.alert_id == Alert.id).where(Alert.structure_id == struct_id)
            )
        ).scalars().all()
        jobs_by_chan: Dict[str, int] = {}
        jobs_by_status: Dict[str, int] = {}
        jobs_by_reason: Dict[str, int] = {}
        storm_grouped_total = 0
        for j in jobs_rows:
            jobs_by_chan[j.channel_type] = jobs_by_chan.get(j.channel_type, 0) + 1
            jobs_by_status[j.status] = jobs_by_status.get(j.status, 0) + 1
            jobs_by_reason[j.reason_tag] = jobs_by_reason.get(j.reason_tag, 0) + 1
            if j.reason_tag == "storm_summary":
                storm_grouped_total += int((j.payload or {}).get("storm_grouped_count", 1))
        incidents_opened_before = len(alerts_799)

    # Also evaluate exact legacy 111 CRITICAL stream through AlertService for Item 4 RECURRENCE_AFTER_CLEARED accounting
    cfg_leg = _build_legacy_j13_config(struct_legacy_111, include_waveform_ae=True)
    rt_leg = StructureRuntime(config=cfg_leg)
    rt_leg.set_lifecycle_state("LIVE")
    rt_leg.source_mode = "replay"
    rt_leg.run_namespace = "legacy_111_recurrence_audit"
    _apply_frozen_weights(rt_leg.detectors["spectral_tracking"], ARTIFACT_WEIGHTS, ewma_tau=legacy_ewma_tau, preserve_tau=False)
    rt_leg.detectors["spectral_tracking"].persistence_k = 2
    rt_leg.detectors["waveform_ae"] = ae_leg
    rt_leg.quality_layer.thresholds.fault_persist_frames = 1
    ev_leg: List[AlertCandidateEvent] = []
    tr_leg: List[Dict[str, Any]] = []
    rt_leg.alert_bridge = _TraceBridge(ev_leg, tr_leg)
    _replay_h5_records(rt_leg, records_799, REPO_ROOT / "data" / "kw51" / "cache_50hz", cfg_leg, tr_leg)
    async with sm() as ls:
        for ev in ev_leg:
            await svc.ingest_event(ls, ev)
        await ls.commit()
        leg_alerts = (await ls.execute(select(Alert).where(Alert.structure_id == struct_legacy_111).order_by(Alert.id.asc()))).scalars().all()
        leg_jobs = (
            await ls.execute(
                select(NotificationJob).join(Alert, NotificationJob.alert_id == Alert.id).where(Alert.structure_id == struct_legacy_111)
            )
        ).scalars().all()
    leg_jobs_by_reason: Dict[str, int] = {}
    leg_jobs_by_chan: Dict[str, int] = {}
    for j in leg_jobs:
        leg_jobs_by_reason[j.reason_tag] = leg_jobs_by_reason.get(j.reason_tag, 0) + 1
        leg_jobs_by_chan[j.channel_type] = leg_jobs_by_chan.get(j.channel_type, 0) + 1
    legacy_111_recurrence_audit = {
        "critical_events_emitted": sum(1 for e in ev_leg if e.detector_state == "CRITICAL"),
        "warning_events_emitted": sum(1 for e in ev_leg if e.detector_state == "WARNING"),
        "normal_clear_events_emitted": sum(1 for e in ev_leg if e.detector_state == "NORMAL"),
        "structural_incidents_created": sum(1 for a in leg_alerts if a.alert_class == "STRUCTURAL"),
        "notification_jobs_total": len(leg_jobs),
        "external_notification_jobs_total": sum(1 for j in leg_jobs if j.channel_type != "IN_APP"),
        "in_app_jobs_total": sum(1 for j in leg_jobs if j.channel_type == "IN_APP"),
        "recurrence_jobs_total": sum(1 for j in leg_jobs if str(j.reason_tag).startswith("recurred_after_clear")),
        "recurrence_episodes": sum(1 for j in leg_jobs if str(j.reason_tag).startswith("recurred_after_clear") and j.channel_type == "IN_APP"),
        "spectral_tracking_critical_alert_jobs_total": sum(
            1 for j in leg_jobs if any(a.id == j.alert_id and a.detector_id == "spectral_tracking" for a in leg_alerts)
        ),
        "spectral_tracking_critical_alert_in_app_episodes": sum(
            1 for j in leg_jobs if j.channel_type == "IN_APP" and any(a.id == j.alert_id and a.detector_id == "spectral_tracking" for a in leg_alerts)
        ),
        "jobs_by_reason": leg_jobs_by_reason,
        "jobs_by_channel": leg_jobs_by_chan,
        "structural_incidents_detail": [
            {
                "id": a.id,
                "detector_id": a.detector_id,
                "severity": a.severity,
                "evidence_from": a.evidence_from.isoformat() if a.evidence_from else None,
                "evidence_to": a.evidence_to.isoformat() if a.evidence_to else None,
                "occurrence_count": a.occurrence_count,
            }
            for a in leg_alerts
            if a.alert_class == "STRUCTURAL"
        ],
    }
    # Clear synthetic legacy-audit queued jobs so they don't consume org quota before digest delivery
    leg_alert_ids = [a.id for a in leg_alerts]
    if leg_alert_ids:
        async with sm() as ls2:
            await ls2.execute(
                text("UPDATE notification_jobs SET status='SUPPRESSED' WHERE status='QUEUED' AND alert_id = ANY(:ids)"),
                {"ids": leg_alert_ids},
            )
            await ls2.commit()

    # ── Part 2: Shipped YAML Healthy Months & Changed-Val/Changed-Test + Rolling Share + TTF ──
    healthy_splits = ["healthy-test-cold", "healthy-test-warming", "healthy-test-warm"]
    healthy_advisory_rates: Dict[str, Any] = {}
    total_healthy_adv = 0
    total_healthy_hours = 0.0
    for sp in healthy_splits:
        recs_sp = loader.get_recording_ids_for_split(sp)
        rt_h = StructureRuntime(config=_build_kw51_config(f"kw51_{sp}"))
        rt_h.set_lifecycle_state("LIVE")
        rt_h.source_mode = "replay"
        _apply_frozen_weights(rt_h.detectors["spectral_tracking"], ARTIFACT_WEIGHTS, ewma_tau=ewma_tau, preserve_tau=True)
        tr_h: List[Dict[str, Any]] = []
        ev_h: List[AlertCandidateEvent] = []
        rec_log_h: List[Dict[str, Any]] = []
        rt_h.alert_bridge = _TraceBridge(ev_h, tr_h)
        cnt_sp, hrs_sp = _replay_h5_records(rt_h, recs_sp, REPO_ROOT / "data" / "kw51" / "cache_50hz", rt_h.config, tr_h, per_rec_log=rec_log_h)
        adv_summary_h = _summarize_per_recording_advisories(rec_log_h, ev_h, rolling_window=20, rolling_threshold=0.65)
        adv_cnt = adv_summary_h["transition_events"]
        total_healthy_adv += adv_cnt
        total_healthy_hours += hrs_sp
        healthy_advisory_rates[sp] = {
            "recordings": cnt_sp,
            "recorded_hours": hrs_sp,
            "advisory_transition_events": adv_cnt,
            "advisories_per_recorded_hour": round(adv_cnt / max(hrs_sp, 1e-6), 4),
            "per_recording_drifting": adv_summary_h,
        }

    # Changed-val + changed-test -> advisory alerts + DriftMonitor -> Daily Digest Email
    changed_splits = {}
    changed_events: List[AlertCandidateEvent] = []
    for sp in ("changed-val", "changed-test"):
        recs_sp = loader.get_recording_ids_for_split(sp)
        rt_c = StructureRuntime(config=_build_kw51_config(struct_id, include_waveform_ae=True))
        rt_c.set_lifecycle_state("LIVE")
        rt_c.source_mode = "replay"
        rt_c.run_namespace = sp
        _apply_frozen_weights(rt_c.detectors["spectral_tracking"], ARTIFACT_WEIGHTS, ewma_tau=ewma_tau, preserve_tau=True)
        rt_c.detectors["waveform_ae"] = ae_ref
        tr_c: List[Dict[str, Any]] = []
        ev_c: List[AlertCandidateEvent] = []
        rec_log_c: List[Dict[str, Any]] = []
        rt_c.alert_bridge = _TraceBridge(ev_c, tr_c)
        cnt_sp, hrs_sp = _replay_h5_records(rt_c, recs_sp, REPO_ROOT / "data" / "kw51" / "cache_50hz", rt_c.config, tr_c, per_rec_log=rec_log_c)
        changed_events.extend(ev_c)
        changed_splits[sp] = {
            "recordings": cnt_sp,
            "recorded_hours": hrs_sp,
            "advisory_drifting_events": sum(1 for e in ev_c if e.detector_state == "DRIFTING"),
            "structural_events": sum(1 for e in ev_c if e.detector_state in ("WARNING", "CRITICAL")),
            "by_detector": {
                "spectral_tracking_structural": sum(1 for e in ev_c if e.detector_id == "spectral_tracking" and e.detector_state in ("WARNING", "CRITICAL")),
                "spectral_tracking_ewma_advisory": sum(1 for e in ev_c if e.detector_id == "spectral_tracking_ewma" and e.detector_state == "DRIFTING"),
                "waveform_ae_structural": sum(1 for e in ev_c if e.detector_id == "waveform_ae" and e.detector_state in ("WARNING", "CRITICAL")),
            },
            "per_recording_drifting": _summarize_per_recording_advisories(rec_log_c, ev_c, rolling_window=20, rolling_threshold=0.65),
        }

    # Boundary persistence comparison (clear_persistence_on_recording_boundary=True vs False) on cold hold-out & changed-val under shipped YAML
    persistence_comparison: Dict[str, Any] = {}
    for split_key, recs_comp in (("healthy-test-cold", loader.get_recording_ids_for_split("healthy-test-cold")), ("changed-val", loader.get_recording_ids_for_split("changed-val"))):
        persistence_comparison[split_key] = {}
        for clear_flag in (True, False):
            cfg_p = _build_kw51_config(f"kw51_cmp_{split_key}_{clear_flag}")
            cfg_p.ingestion.clear_persistence_on_recording_boundary = clear_flag
            if clear_flag:
                cfg_p.ingestion.carry_spectral_state_across_recordings = False
            rt_p = StructureRuntime(config=cfg_p)
            rt_p.set_lifecycle_state("LIVE")
            _apply_frozen_weights(rt_p.detectors["spectral_tracking"], ARTIFACT_WEIGHTS, ewma_tau=ewma_tau, preserve_tau=True)
            tr_p: List[Dict[str, Any]] = []
            ev_p: List[AlertCandidateEvent] = []
            rl_p: List[Dict[str, Any]] = []
            rt_p.alert_bridge = _TraceBridge(ev_p, tr_p)
            _replay_h5_records(rt_p, recs_comp, REPO_ROOT / "data" / "kw51" / "cache_50hz", cfg_p, tr_p, per_rec_log=rl_p)
            valid_all = [r for r in rl_p if r["s1_state"] in ("NORMAL", "WARNING", "CRITICAL")]
            in_env_recs = [r for r in valid_all if r["temp_c"] is not None and 1.5 <= r["temp_c"] <= 23.5]
            in_env_crit = sum(1 for r in in_env_recs if r["s1_state"] == "CRITICAL")
            in_env_warn = sum(1 for r in in_env_recs if r["s1_state"] == "WARNING")
            persistence_comparison[split_key][f"clear_persistence={clear_flag}"] = {
                "total_recordings": len(rl_p),
                "valid_recordings": len(valid_all),
                "in_envelope_recordings": len(in_env_recs),
                "in_envelope_critical_recordings": in_env_crit,
                "in_envelope_warning_recordings": in_env_warn,
                "warning_events_emitted": sum(1 for e in ev_p if e.detector_state == "WARNING"),
                "critical_events_emitted": sum(1 for e in ev_p if e.detector_state == "CRITICAL"),
                "drifting_recordings": sum(1 for r in rl_p if r["drift_advisory"]),
                "drifting_transition_events": sum(1 for e in ev_p if e.detector_state == "DRIFTING"),
            }

    # Ingest changed EWMA advisories + DriftMonitor REVIEW_RECOMMENDED on changed-val telemetry, then trigger Daily Digest Email
    bundle_dict = json.loads(ARTIFACT_WEIGHTS.read_text(encoding="utf-8"))
    cv_recs = loader.load_recordings(loader.get_recording_ids_for_split("changed-val"), max_count=40)
    dm_temps, dm_freqs, dm_scores = [], [], []
    spec_tmp_rt = StructureRuntime(config=_build_kw51_config("kw51_dm_tmp"))
    spec_tmp = spec_tmp_rt.detectors["spectral_tracking"]
    _apply_frozen_weights(spec_tmp, ARTIFACT_WEIGHTS, ewma_tau=ewma_tau, preserve_tau=True)
    for r in cv_recs:
        fv, tc, st_s, _ = spec_tmp.extract_frequencies(r)
        if st_s == "OK" and fv is not None and tc is not None:
            d2, _ = spec_tmp._compute_mahalanobis(fv, tc)
            dm_temps.append(float(tc))
            dm_freqs.append(float(fv[0]))
            dm_scores.append(float(d2))

    digest_summary_info: Dict[str, Any] = {}
    async with sm() as s:
        for ev in changed_events:
            if ev.detector_state == "DRIFTING":
                await svc.ingest_event(s, ev)
        dm_out = await DriftMonitor(s).evaluate_drift(
            struct_id,
            recent_readings={"temperatures": dm_temps, "frequencies": dm_freqs, "scores": dm_scores, "drop_rate": 0.0},
            active_bundle=bundle_dict,
            source_mode="replay",
            run_namespace="changed-val",
        )
        await s.commit()

        digest_ts = datetime.datetime(2026, 12, 8, 6, 5, tzinfo=datetime.timezone.utc)
        runs = await run_daily_digests(s, now_utc=digest_ts, source_mode_filter="replay")
        await s.commit()
        if runs:
            digest_summary_info = {
                "digest_run_id": runs[0].id,
                "timezone": runs[0].timezone_name,
                "local_date": runs[0].scheduled_for_local_date,
                "advisory_count": runs[0].advisory_count,
                "open_reminder_count": runs[0].open_reminder_count,
                "drift_monitor_state": dm_out["drift_state"],
            }

    digest_worker = NotificationWorker(
        sm,
        email_channel=SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=1025, use_tls=False),
        mock_sender=_mock_wh,
        clock=lambda: datetime.datetime(2026, 12, 8, 6, 6, tzinfo=datetime.timezone.utc),
    )
    digest_drain = await digest_worker.process_once(run_timers=False, batch_limit=200)

    # ── Part 3: Sustained Sensor-Unplug (> fault_persist_frames=3) ──
    cfg_u = _build_kw51_config("kw51_unplug_r2", include_waveform_ae=True)
    cfg_u.quality.fault_persist_frames = 3
    rt_u = StructureRuntime(config=cfg_u)
    rt_u.set_lifecycle_state("LIVE")
    rt_u.source_mode = "replay"
    _apply_frozen_weights(rt_u.detectors["spectral_tracking"], ARTIFACT_WEIGHTS, ewma_tau=ewma_tau, preserve_tau=True)
    ae_u = WaveformAEDetector(
        detector_id="waveform_ae",
        update_cadence_seconds=60.0,
        params={"fs": 50.0, "input_size": 5, "target_size": 4, "min_channels": 4, "seq_len": 50},
        channel_names=cfg_u.channel_names,
    )
    ae_u.fit(train_recs, val_recordings=val_recs, epochs=3)
    rt_u.detectors["waveform_ae"] = ae_u
    rt_u.detectors["spectral_tracking"].min_channels = 4
    rt_u.detectors["waveform_ae"].min_channels = 4
    unplug_evs: List[AlertCandidateEvent] = []
    unplug_tr: List[Dict[str, Any]] = []
    rt_u.alert_bridge = _TraceBridge(unplug_evs, unplug_tr)

    base_clean = train_recs[0][:3000].copy()
    pre_persist_maint = 0
    for f_idx in range(6):
        bad_f = base_clean.copy()
        bad_f[:, 1] = np.nan
        bad_f[:, 3] = np.nan
        rt_u.push_ingestion_item(
            Frame(
                structure_id="kw51_unplug_r2",
                sensor_ids=cfg_u.channel_names,
                t0=1700000000_000_000_000 + f_idx * 60_000_000_000,
                fs=50.0,
                samples=bad_f,
                seq=f_idx,
                source_id="unplug_sim",
                flags={"historical_replay": True},
            )
        )
        if f_idx == 1:
            pre_persist_maint = sum(1 for e in unplug_evs if e.detector_state == "SENSOR_FAULT")

    sustained_unplug_res = {
        "fault_persist_frames": cfg_u.quality.fault_persist_frames,
        "frames_sent": 6,
        "maintenance_events_before_threshold": pre_persist_maint,
        "maintenance_events_after_sustained": sum(1 for e in unplug_evs if e.detector_state == "SENSOR_FAULT"),
        "structural_events": sum(1 for e in unplug_evs if e.detector_state in ("WARNING", "CRITICAL")),
        "spectral_tracking_state": str(rt_u.latest_outputs["spectral_tracking"].state),
        "waveform_ae_state": str(rt_u.latest_outputs["waveform_ae"].state),
    }

    mailpit_msgs: List[Dict[str, Any]] = []
    regular_email_sample: Dict[str, Any] = {}
    digest_email_sample: Dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=5.0) as c:
        r = await c.get("http://127.0.0.1:8025/api/v1/messages")
        if r.status_code == 200:
            mailpit_msgs = r.json().get("messages", [])
            for m in mailpit_msgs:
                subj = m.get("Subject", "")
                mr = await c.get(f"http://127.0.0.1:8025/api/v1/message/{m['ID']}")
                if mr.status_code != 200:
                    continue
                detail = mr.json()
                entry = {"subject": detail.get("Subject"), "from": detail.get("From"), "to": detail.get("To"), "text": detail.get("Text"), "html": detail.get("HTML")}
                if "[SHM Daily Digest]" in subj and not digest_email_sample:
                    digest_email_sample = entry
                elif "[SHM Daily Digest]" not in subj and not regular_email_sample:
                    regular_email_sample = entry

    slack_alert = alerts_799[0] if alerts_799 else None
    rendered_slack = render_alert_notification(
        {
            "id": slack_alert.id if slack_alert else 1,
            "structure_id": struct_id,
            "structure_name": "KW51 Stage 7 Replay Bridge",
            "alert_class": slack_alert.alert_class if slack_alert else "STRUCTURAL",
            "severity": slack_alert.severity if slack_alert else "WARNING",
            "detector_id": slack_alert.detector_id if slack_alert else "spectral_tracking",
            "detector_version": "v_kw51_s1_20261128_172304",
            "cadence_seconds": 300.0,
            "confirmation_count": 2,
            "confirmation_units": "recordings",
            "evidence_from": slack_alert.evidence_from.isoformat() if (slack_alert and slack_alert.evidence_from) else None,
            "evidence_to": slack_alert.evidence_to.isoformat() if (slack_alert and slack_alert.evidence_to) else None,
            "first_seen": slack_alert.first_seen.isoformat() if (slack_alert and slack_alert.first_seen) else None,
            "last_seen": slack_alert.last_seen.isoformat() if (slack_alert and slack_alert.last_seen) else None,
            "affected_items": ["Mode 1", "Mode 2", "Mode 3", "Mode 4"],
            "coverage_flags": slack_alert.coverage_flags if slack_alert else {"temperature_min_c": 1.5, "temperature_max_c": 23.5},
            "summary": (slack_alert.nodes_json or {}).get("summary") if (slack_alert and slack_alert.nodes_json and slack_alert.nodes_json.get("summary")) else (first_struct_799 or {}).get("summary", "KW51 spectral exceedance"),
        },
        public_base_url="http://127.0.0.1:5173",
    )

    samples_out = {
        "captured_at_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mailpit_delivered_sample": regular_email_sample,
        "mailpit_daily_digest_sample": digest_email_sample,
        "slack_sample": {"text": f"*{rendered_slack['subject']}*\n{rendered_slack['plain_text']}"},
        "signed_webhook_sample": captured_webhooks[0] if captured_webhooks else {},
    }
    (OUT_DIR / "stage7_sample_messages.json").write_text(json.dumps(samples_out, indent=2, default=str), encoding="utf-8")

    funnel = {
        "recordings_replayed": rec_799_cnt,
        "recorded_hours": rec_799_hours,
        "raw_transitions_total": len(events_799),
        "raw_transitions_by_state": raw_by_state_799,
        "alert_eligible_events": len(eligible_799),
        "non_eligible_clear_transitions": raw_by_state_799.get("NORMAL", 0),
        "incidents_created": incidents_opened_before,
        "alerts_by_class": by_class_799,
        "dedup_ratio_alert_eligible": round(len(eligible_799) / max(1, incidents_opened_before), 2),
        "dedup_ratio_legacy_all_events": round(len(events_799) / max(1, incidents_opened_before), 2),
        "jobs_by_channel": jobs_by_chan,
        "jobs_by_status": jobs_by_status,
        "jobs_by_reason": jobs_by_reason,
        "storm_grouped_excess_notifications": storm_grouped_total,
    }

    table_provenance = {
        "round_1": {
            "config_source": "custom _build_kw51_config + clear_persistence_on_recording_boundary=False",
            "axis_map": "[ay, az, ay, az]",
            "operating_threshold_tau": 16.61,
            "ewma_tau": "n/a (not wired)",
            "reset_on_recording_boundary": True,
            "clear_persistence_on_recording_boundary": False,
            "fault_persist_frames": 3,
        },
        "round_2": {
            "config_source": "custom _build_kw51_config (healthy months / changed-val) + fault_persist_frames=1 (799 run only)",
            "axis_map": "[ay, az, ay, az]",
            "operating_threshold_tau": 16.61,
            "ewma_tau": 5.6938,
            "reset_on_recording_boundary": True,
            "clear_persistence_on_recording_boundary": False,
            "fault_persist_frames": "1 in 799 run; 3 in healthy/changed splits",
        },
        "round_3": {
            "config_source": "custom _build_kw51_config + cross_channel spike suppression",
            "axis_map": "[ay, az, ay, az]",
            "operating_threshold_tau": 16.61,
            "ewma_tau": 5.6938,
            "reset_on_recording_boundary": True,
            "clear_persistence_on_recording_boundary": False,
            "fault_persist_frames": 1,
        },
        "round_4_shipped": {
            "config_source": "configs/kw51.yaml (verbatim)",
            "axis_map": "[az, ay, az, az] (matches HDF5 channel order ['aBD11Az','aBD17Ay','aBD17Az','aBD23Az','tVL'])",
            "operating_threshold_tau": float(rt_799.detectors["spectral_tracking"].tau),
            "ewma_tau": round(ewma_tau, 4),
            "reset_on_recording_boundary": cfg_799.ingestion.reset_on_recording_boundary,
            "clear_persistence_on_recording_boundary": cfg_799.ingestion.clear_persistence_on_recording_boundary,
            "carry_spectral_state_across_recordings": cfg_799.ingestion.carry_spectral_state_across_recordings,
            "detector_state_max_gap_hours": cfg_799.ingestion.detector_state_max_gap_hours,
            "fault_persist_frames": cfg_799.quality.fault_persist_frames,
        },
    }

    summary = {
        "hardware": {
            "platform": platform.platform(),
            "cpu_count_logical": psutil.cpu_count(logical=True),
            "ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
        },
        "table_provenance": table_provenance,
        "ewma_tau_calibrated_healthy_val": round(ewma_tau, 4),
        "ewma_tau_reconciliation": tau_reconciliation,
        "boundary_persistence_comparison": persistence_comparison,
        "structural_incidents_799_shipped": structural_incidents_799,
        "legacy_111_critical_recurrence_audit": legacy_111_recurrence_audit,
        "sensor_fault_and_maintenance_breakdown_799": {
            "quality_faulted_recordings_799": len(qual_spike_frames_799),
            "quality_by_cause": qual_by_cause,
            "quality_by_channel_and_cause": qual_by_channel_and_cause,
            "post_fix_sensor_fault_alert_events_799": len(sf_events_799),
            "transient_load_bridge_events_799": len(tload_events_799),
            "transient_load_runtime_counter_799": int(rt_799.transient_load_events_total),
            "transient_load_db_event_rows_799": int(tload_db_count),
            "maintenance_incidents_created": len(maint_incidents_799),
            "maintenance_incidents_detail": maint_incidents_799,
            "transient_load_recordings_799": transient_load_recs_799,
            "missing_peak_recordings_799": missing_peak_recs_799,
            "maintenance_alerts_from_transient_spikes": len(maint_incidents_799),
        },
        "replay_799_months": months_summary,
        "first_structural_alert_799": first_struct_799,
        "funnel_799": funnel,
        "changed_splits_active_detectors": changed_splits,
        "healthy_months_advisories": healthy_advisory_rates,
        "healthy_total_advisories": total_healthy_adv,
        "healthy_total_hours": round(total_healthy_hours, 2),
        "healthy_advisories_per_recorded_hour": round(total_healthy_adv / max(total_healthy_hours, 1e-6), 4),
        "daily_digest": {**digest_summary_info, "digest_worker_drain": digest_drain, "mailpit_digest_received": bool(digest_email_sample)},
        "sustained_sensor_unplug": sustained_unplug_res,
        "confirm_to_enqueue_latency_ms": {
            "p50": round(float(np.percentile(lat_ms, 50)), 2) if lat_ms else 0.0,
            "p95": round(float(np.percentile(lat_ms, 95)), 2) if lat_ms else 0.0,
            "max": round(float(np.max(lat_ms)), 2) if lat_ms else 0.0,
        },
        "mailpit_total_messages": len(mailpit_msgs),
    }
    (OUT_DIR / "stage7_kw51_replay_j13.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    await engine.dispose()
    print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    asyncio.run(run_j13_round2())
