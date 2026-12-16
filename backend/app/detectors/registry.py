"""Structure Runtime and Multi-Structure Registry for Pluggable SHM Detectors.

Key Responsibilities:
1. StructureRegistry: Manages multiple civil structures keyed by structure_id.
2. StructureRuntime: Encapsulates shared buffer, shared data-quality sensor-fault gate,
   multi-cadence detector dispatch, and worst-state aggregation.
3. Artifact Validation: Verifies sensor list hash, band hash, and sampling rate.
   Strictly refuses to load mismatched artifacts.
4. Telemetry Formatting: Publishes dual-cadence, non-hardcoded payloads with
   per-detector cadence, last update, confidence, and calibration coverage.
"""

from __future__ import annotations

import asyncio
from collections import deque
import datetime
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple, Union

import numpy as np

from app.detectors.base import BaseDetector, DetectorOutput, DetectorState
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.detectors.waveform_ae import WaveformAEDetector
from app.ingestion.base import EventType, Frame, IngestionSource, IngestionStreamItem, LifecycleEvent
from app.ingestion.resampler import EdgeResampler
from app.ingestion.spool import StructureSpool
from app.lifecycle.state_machine import compute_payload_status, is_structural_alarm_suppressed
from app.quality.models import QualityReport, QualityStatus
from app.quality.quality_layer import DataQualityLayer
from app.schemas.structure_config import DetectorConfig, SensorType, StructureConfig

logger = logging.getLogger("SHM.Registry")

# Precedence order: SENSOR_FAULT > CRITICAL > WARNING > LOW_CONFIDENCE > TRANSIENT_LOAD > NORMAL
STATE_PREFERENCE_ORDER = [
    DetectorState.SENSOR_FAULT,
    DetectorState.CRITICAL,
    DetectorState.WARNING,
    DetectorState.LOW_CONFIDENCE,
    DetectorState.TRANSIENT_LOAD,
    DetectorState.NORMAL,
]


def combine_states(
    detector_outputs: Dict[str, DetectorOutput],
    hardware_fault_reason: Optional[str] = None,
) -> Tuple[DetectorState, Optional[str], Optional[str]]:
    """Worst-detector aggregation rule with contributing detector and reason.
    
    Returns:
        (combined_state, contributing_detector_id, reason)
    """
    if hardware_fault_reason:
        return DetectorState.SENSOR_FAULT, "hardware_gate", hardware_fault_reason

    if not detector_outputs:
        return DetectorState.NORMAL, None, "No active detectors"

    for candidate_state in STATE_PREFERENCE_ORDER:
        candidate_val = candidate_state.value if hasattr(candidate_state, "value") else str(candidate_state)
        for det_id, out in detector_outputs.items():
            out_val = out.state.value if hasattr(out.state, "value") else str(out.state)
            if out_val == candidate_val:
                return candidate_state, det_id, out.reason

    return DetectorState.NORMAL, None, "All detectors normal"


class StructureRuntime:
    """Manages runtime ingestion, multi-cadence detector execution, and telemetry for one structure."""

    def __init__(
        self,
        config: StructureConfig,
        artifacts_base_dir: Optional[Path] = None,
        broadcast_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.config = config
        self.artifacts_base_dir = artifacts_base_dir or (Path(__file__).resolve().parent.parent.parent / "artifacts")
        self.broadcast_fn = broadcast_fn

        self.detectors: Dict[str, BaseDetector] = {}
        self.latest_outputs: Dict[str, DetectorOutput] = {}
        self.detector_last_run: Dict[str, float] = {}

        # Stage 6 Lifecycle & Shadow Mode
        self.org_id: str = str(getattr(config, "org_id", "default_org") or "default_org")
        self.is_demo: bool = bool(getattr(config, "is_demo", False))
        self.demo_calibration_active: bool = False
        self.lifecycle_state: str = getattr(config, "lifecycle_state", "LIVE")
        self.has_valid_active_calibration: bool = True
        self.calibration_invalid_reason: Optional[str] = None
        self.detector_axis_maps: Dict[str, List[str]] = {}
        self.shadow_detectors: Dict[str, BaseDetector] = {}
        self.shadow_outputs: Dict[str, DetectorOutput] = {}

        # Shared circular buffer
        # Buffer capacity = at least 5 minutes at configured detector fs
        eff_fs = config.effective_detector_fs
        self.buffer_capacity = max(int(eff_fs * 300.0), 1000)
        self.shared_buffer = np.zeros((0, config.num_channels), dtype=np.float32)

        # Stage 4 edge resampling, data-quality layer, and rotating crash-recovery spool
        temp_indices = [
            s.channel_index
            for s in config.sensors
            if s.type == SensorType.TEMP and s.channel_index is not None
        ]
        self.resampler = EdgeResampler(
            native_fs=config.effective_native_fs,
            target_fs=eff_fs,
            filter_type=config.resampling.filter_type,
            order=config.resampling.order,
            cutoff_hz=config.resampling.cutoff_hz,
            ripple_db=config.resampling.ripple_db,
            mode=config.resampling.mode,
            max_gap_interpolate_sec=config.resampling.max_gap_interpolate_sec,
            temp_channel_indices=temp_indices,
        )
        self.quality_layer = DataQualityLayer(config)
        self.last_quality_report: Optional[QualityReport] = None
        spool_root = Path(__file__).resolve().parent.parent.parent / "data" / "spool"
        self.spool = StructureSpool(structure_id=config.structure_id, spool_dir=spool_root)

        # Bounded backpressure queue & live ingestion telemetry
        self._queue: Optional[asyncio.Queue[IngestionStreamItem]] = None
        self._max_queue_size: int = max(8, int(config.ingestion.max_queue_size))
        self._worker_task: Optional[asyncio.Task[Any]] = None
        self._source_task: Optional[asyncio.Task[Any]] = None
        self._active_source: Optional[IngestionSource] = None
        self.source_status: str = "IDLE"  # IDLE | UP | DEGRADED | DOWN
        self.last_data_timestamp: Optional[float] = None
        self.dropped_frames_total: int = 0
        self.frames_processed: int = 0
        self.samples_processed: int = 0
        self._rate_window: Deque[Tuple[float, int, float]] = deque(maxlen=600)
        self._last_metric_log_wall: float = 0.0
        self.effective_frames_per_sec: float = 0.0
        self.effective_samples_per_sec: float = 0.0
        self.processing_lag_sec: float = 0.0

        # Scheduled-recording boundaries & confirmation delay tracking
        self.recordings_completed: int = 0
        self.hours_observed: float = 0.0
        self._current_recording_id: Optional[str] = None
        self._current_recording_samples: int = 0
        self._current_recording_start_ns: Optional[int] = None
        self._last_recording_start_ns: Optional[int] = None
        self._inter_recording_intervals_hours: Deque[float] = deque(maxlen=250)
        self._last_spectral_sample_end_ns: Optional[int] = None
        self._alert_onset_time: Optional[float] = None
        self._alert_onset_recording_idx: Optional[int] = None
        self._samples_since_det_run: Dict[str, int] = {}

        # Hardware triage gate status
        self.hardware_fault_reason: Optional[str] = None
        self.frame_counter: int = 0
        self.start_time: float = time.time()

        # Stage 7 unified alert observer (does not mutate detector thresholds/state)
        self.alert_bridge: Optional[Any] = None
        self.source_mode: str = getattr(config.ingestion, "type", "live") or "live"
        if self.source_mode == "simulator":
            self.source_mode = "demo"
        elif self.source_mode not in ("live", "demo", "replay", "shadow", "evaluation"):
            self.source_mode = "live"
        self.run_namespace: str = "demo" if self.source_mode == "demo" else ("replay" if self.source_mode == "replay" else "live")
        self._last_alert_states: Dict[str, str] = {}
        self._last_advisory_states: Dict[str, bool] = {}
        self._confirm_streak_start_ns: Dict[str, Optional[int]] = {}
        self._confirm_streak_end_ns: Dict[str, Optional[int]] = {}
        self._quality_fault_streaks: Dict[str, int] = {}
        self._last_quality_fault_keys: set[str] = set()
        self.transient_load_events_total: int = 0
        self._last_transient_log_key: Optional[str] = None
        self.detector_artifact_hashes: Dict[str, str] = {}
        self.detector_threshold_sources: Dict[str, str] = {}
        self.detector_version_ids: Dict[str, int] = {}

        # Fail loudly if sensor names conflict with configured axis metadata
        self.config.validate_sensor_axis_names()

        # Initialize detector instances from config
        self._initialize_detectors()

    def _initialize_detectors(self) -> None:
        """Instantiate configured detectors."""
        channel_names = self.config.channel_names
        channel_axes = [
            (s.axis or ("temp" if s.type == SensorType.TEMP else "az")).lower()
            for s in self.config.sensors
        ]
        temp_sensor = self.config.get_temperature_sensor()
        temp_idx = (
            temp_sensor.channel_index
            if temp_sensor and temp_sensor.channel_index is not None
            else self.config.num_channels - 1
        )
        eff_fs = self.config.effective_detector_fs

        for d_cfg in self.config.detectors:
            cadence = d_cfg.update_cadence_seconds or 1.0
            min_ch = d_cfg.min_channels if d_cfg.min_channels is not None else 2
            req_ch = d_cfg.required_channels or []
            if d_cfg.type == "waveform_ae":
                det = WaveformAEDetector(
                    detector_id=d_cfg.detector_id,
                    version="v1",
                    update_cadence_seconds=cadence,
                    params={
                        "fs": eff_fs,
                        "input_size": self.config.num_channels,
                        "target_size": max(1, self.config.num_channels - (1 if temp_sensor else 0)),
                        "min_channels": min_ch,
                        "required_channels": req_ch,
                        **d_cfg.params,
                    },
                    channel_names=channel_names,
                )
            elif d_cfg.type == "spectral_tracking":
                det = SpectralTrackingDetector(
                    detector_id=d_cfg.detector_id,
                    version="v1",
                    update_cadence_seconds=cadence,
                    params={
                        "fs": eff_fs,
                        "operating_threshold_tau": 28.91,
                        "min_channels": min_ch,
                        "required_channels": req_ch,
                        **d_cfg.params,
                    },
                    modes=self.config.modes,
                    fs=eff_fs,
                    temp_channel_index=temp_idx,
                    channel_axes=channel_axes,
                    sensor_ids=channel_names,
                    min_channels=min_ch,
                    required_channels=req_ch,
                )
            else:
                logger.warning(f"Unknown detector type '{d_cfg.type}' in config for {self.config.structure_id}")
                continue

            self.detectors[d_cfg.detector_id] = det
            self.detector_last_run[d_cfg.detector_id] = 0.0
            self._samples_since_det_run[d_cfg.detector_id] = 0
            if hasattr(det, "_compute_runtime_params_hash"):
                h = det._compute_runtime_params_hash()
                self.detector_artifact_hashes[d_cfg.detector_id] = h
            self.detector_threshold_sources[d_cfg.detector_id] = "YAML_DEFAULT"

    def load_detector_artifacts(self, version: str = "v1") -> None:
        """Loads and strictly validates artifacts for all detectors.
        
        Refuses to load artifacts if sensor definitions, bands, or fs mismatch.
        """
        sensor_hash = self.config.compute_sensor_hash()
        band_hash = self.config.compute_band_hash()

        for det_id, det in self.detectors.items():
            artifact_dir = self.artifacts_base_dir / self.config.structure_id / det_id / version
            if not artifact_dir.exists():
                logger.info(f"No existing artifact directory at {artifact_dir} (starting fresh)")
                continue

            meta_file = artifact_dir / "metadata.json"
            if meta_file.is_file():
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)

                # Strict Guardrail 1: Sampling rate match
                art_fs = meta.get("fs")
                if art_fs is not None and abs(art_fs - self.config.fs) > 1e-3:
                    raise ValueError(
                        f"Sampling rate mismatch for {self.config.structure_id}/{det_id}: "
                        f"Config fs={self.config.fs} Hz vs Artifact fs={art_fs} Hz"
                    )

                # Strict Guardrail 2: Sensor list hash match
                art_sensor_hash = meta.get("sensor_hash")
                if art_sensor_hash is not None and art_sensor_hash != sensor_hash:
                    raise ValueError(
                        f"Sensor list definition mismatch for {self.config.structure_id}/{det_id}: "
                        f"Current sensor hash does not match artifact metadata"
                    )

                # Strict Guardrail 3: Band hash match for spectral tracking
                art_band_hash = meta.get("band_hash")
                if art_band_hash is not None and band_hash and art_band_hash != band_hash:
                    raise ValueError(
                        f"Modal band definition mismatch for {self.config.structure_id}/{det_id}: "
                        f"Current band hash does not match artifact metadata"
                    )

                # Strict Guardrail 4 (Round 7 + Stage 8 Part 0c): Fail-closed Artifact axis map match
                art_axes = meta.get("channel_axes") or meta.get("axis_map")
                exp_axes = self.expected_channel_axes()
                if exp_axes:
                    if art_axes is None or not list(art_axes):
                        if det_id == "spectral_tracking":
                            raise ValueError(
                                f"Runtime refusal: artifact metadata for '{self.config.structure_id}/{det_id}' "
                                f"has no axis map metadata (expected {exp_axes})"
                            )
                    else:
                        norm_art = [str(a).strip().lower() for a in art_axes]
                        if norm_art != exp_axes:
                            raise ValueError(
                                f"Runtime refusal: artifact axis map {norm_art} does not match "
                                f"structure config axis map {exp_axes} for {self.config.structure_id}/{det_id}"
                            )

            try:
                det.load(artifact_dir, threshold_source="ARTIFACT_DIR")
            except TypeError:
                det.load(artifact_dir)
            if getattr(det, "artifact_hash", None):
                self.detector_artifact_hashes[det_id] = str(det.artifact_hash)
            self.detector_threshold_sources[det_id] = str(getattr(det, "threshold_source", "ARTIFACT_DIR"))
            logger.info(f"Successfully loaded and verified artifacts for {self.config.structure_id}/{det_id}")

    def expected_channel_axes(self) -> List[str]:
        """Return ordered accelerometer directional channel axes configured for this structure."""
        return [
            str(s.axis).strip().lower()
            for s in self.config.sensors
            if s.axis is not None and (s.type == SensorType.ACCEL or str(s.axis).strip().lower() != "temp")
        ]

    def enter_no_valid_calibration(self, reason: str) -> None:
        """Transition runtime into NO_VALID_CALIBRATION: structural alarms OFF, quality/source ON."""
        self.demo_calibration_active = False
        self.lifecycle_state = "NO_VALID_CALIBRATION"
        self.has_valid_active_calibration = False
        self.calibration_invalid_reason = reason
        for det_id, det in self.detectors.items():
            if getattr(det, "detector_id", det_id) == "spectral_tracking" or hasattr(det, "regressors"):
                det.is_fitted = False
                if hasattr(det, "threshold_source"):
                    det.threshold_source = "NO_VALID_CALIBRATION"
                self.detector_threshold_sources[det_id] = "NO_VALID_CALIBRATION"
        logger.warning(
            "Runtime %s entered NO_VALID_CALIBRATION (%s) — structural alarms disabled; data-quality/source alerts active.",
            self.config.structure_id,
            reason,
        )

    def activate_demo_calibration(self) -> None:
        """Enable explicit demo calibration ONLY when is_demo=True, DEMO_MODE=true, and non-production env."""
        from app.core.config import settings

        if not self.is_demo:
            raise ValueError(
                f"Demo calibration refused: structure '{self.config.structure_id}' is not flagged as is_demo=True."
            )
        if not settings.is_demo_mode_active():
            raise ValueError(
                "Demo calibration refused: requires DEMO_MODE=true and a non-production ENVIRONMENT."
            )
        self.demo_calibration_active = True
        self.demo_calibration_active = False
        self.has_valid_active_calibration = True
        self.calibration_invalid_reason = None
        self.lifecycle_state = "LIVE"
        self.source_mode = "demo"
        self.run_namespace = "demo"
        for det_id, det in self.detectors.items():
            if hasattr(det, "threshold_source"):
                det.threshold_source = "DEMO_MODE"
            self.detector_threshold_sources[det_id] = "DEMO_MODE"
        logger.info(
            "Runtime %s activated explicit DEMO calibration mode (in-app only, source_mode='demo').",
            self.config.structure_id,
        )

    def _validate_artifact_axes_and_status(
        self,
        det_id: str,
        ver_str: str,
        weights: Optional[Dict[str, Any]] = None,
        manifest: Optional[Dict[str, Any]] = None,
        metrics_sum: Optional[Dict[str, Any]] = None,
        holdout_metrics: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Verify ACTIVE version is not SUPERSEDED and matches structure config axis map (fail closed if missing)."""
        for label, obj in (("holdout_metrics", holdout_metrics), ("manifest", manifest)):
            if isinstance(obj, dict) and str(obj.get("status", "")).upper() == "SUPERSEDED":
                raise ValueError(
                    f"Runtime refusal: cannot apply SUPERSEDED DetectorVersion "
                    f"'{self.config.structure_id}/{det_id}:{ver_str}' (marked SUPERSEDED in {label})"
                )

        expected_axes = self.expected_channel_axes()
        raw_axes = None
        for src in (weights, manifest, metrics_sum, holdout_metrics):
            if isinstance(src, dict):
                raw_axes = src.get("channel_axes") or src.get("axis_map")
                if raw_axes is not None:
                    break
                if isinstance(src.get("calibration_bundle"), dict):
                    raw_axes = src["calibration_bundle"].get("channel_axes") or src["calibration_bundle"].get("axis_map")
                    if raw_axes is not None:
                        break

        if expected_axes:
            if raw_axes is None or not list(raw_axes):
                if det_id == "spectral_tracking":
                    raise ValueError(
                        f"Runtime refusal: artifact for '{self.config.structure_id}/{det_id}:{ver_str}' "
                        f"has no axis map metadata (expected {expected_axes})"
                    )
            else:
                norm_art = [str(a).strip().lower() for a in raw_axes]
                if norm_art != expected_axes:
                    raise ValueError(
                        f"Runtime refusal: artifact axis map {norm_art} does not match "
                        f"structure config axis map {expected_axes} for '{self.config.structure_id}/{det_id}:{ver_str}'"
                    )
                return norm_art

        # Validate refined_modes channel types against configured sensor axes when available
        if expected_axes and isinstance(weights, dict):
            ref_modes = weights.get("refined_modes") or []
            if isinstance(ref_modes, list):
                valid_axis_set = set(expected_axes)
                for m in ref_modes:
                    if isinstance(m, dict) and m.get("channel_type"):
                        ch_t = str(m["channel_type"]).strip().lower()
                        if ch_t not in valid_axis_set:
                            raise ValueError(
                                f"Runtime refusal: mode channel_type '{ch_t}' incompatible with "
                                f"structure config axes {expected_axes} for '{self.config.structure_id}/{det_id}:{ver_str}'"
                            )
        return expected_axes

    def apply_active_detector_version(self, active_version: Any) -> bool:
        """Apply an ACTIVE DetectorVersion record, refusing non-ACTIVE, SUPERSEDED, or axis-mismatched versions."""
        if isinstance(active_version, dict):
            det_id = str(active_version["detector_id"])
            ver_str = str(active_version["version"])
            ver_status = active_version.get("status", "ACTIVE")
            ver_db_id = active_version.get("id")
            art_path = active_version.get("artifact_path")
            params_hash = active_version.get("params_hash")
            metrics_sum = active_version.get("metrics_summary") or {}
            holdout_metrics = active_version.get("holdout_metrics") or {}
            t_min = active_version.get("temperature_min_c")
            t_max = active_version.get("temperature_max_c")
        else:
            det_id = str(active_version.detector_id)
            ver_str = str(active_version.version)
            ver_status = getattr(active_version, "status", None)
            ver_db_id = getattr(active_version, "id", None)
            art_path = getattr(active_version, "artifact_path", None)
            params_hash = getattr(active_version, "params_hash", None)
            metrics_sum = getattr(active_version, "metrics_summary", None) or {}
            holdout_metrics = getattr(active_version, "holdout_metrics", None) or {}
            t_min = getattr(active_version, "temperature_min_c", None)
            t_max = getattr(active_version, "temperature_max_c", None)

        if str(ver_status or "").upper() != "ACTIVE":
            raise ValueError(
                f"Runtime refusal: cannot apply non-ACTIVE DetectorVersion "
                f"'{self.config.structure_id}/{det_id}:{ver_str}' (status={ver_status})"
            )

        det = self.detectors.get(det_id)
        if det is None:
            return False

        loaded = False
        loaded_axes: List[str] = self.expected_channel_axes()
        if art_path:
            p = Path(str(art_path))
            if not p.is_absolute() and not ((p / "model_weights.json").is_file() or (p / "regressors.joblib").is_file()):
                repo_root = Path(__file__).resolve().parent.parent.parent.parent
                candidate_p = repo_root / p
                if (candidate_p / "model_weights.json").is_file() or (candidate_p / "regressors.joblib").is_file():
                    p = candidate_p
            if (p / "model_weights.json").is_file() or (p / "regressors.joblib").is_file():
                art_weights = None
                art_manifest = None
                if (p / "model_weights.json").is_file():
                    art_weights = json.loads((p / "model_weights.json").read_text(encoding="utf-8"))
                elif (p / "metadata.json").is_file():
                    art_weights = json.loads((p / "metadata.json").read_text(encoding="utf-8"))
                if (p / "manifest.json").is_file():
                    art_manifest = json.loads((p / "manifest.json").read_text(encoding="utf-8"))
                loaded_axes = self._validate_artifact_axes_and_status(
                    det_id, ver_str, weights=art_weights, manifest=art_manifest,
                    metrics_sum=metrics_sum, holdout_metrics=holdout_metrics,
                )
                try:
                    det.load(p, threshold_source="ACTIVE_ARTIFACT")
                except TypeError:
                    det.load(p)
                det.version = ver_str
                loaded = True

        if not loaded and isinstance(metrics_sum, dict) and isinstance(metrics_sum.get("calibration_bundle"), dict):
            bundle = metrics_sum["calibration_bundle"]
            loaded_axes = self._validate_artifact_axes_and_status(
                det_id, ver_str, weights=bundle, manifest=None,
                metrics_sum=metrics_sum, holdout_metrics=holdout_metrics,
            )
            if hasattr(det, "apply_artifact_bundle"):
                det.apply_artifact_bundle(
                    weights=bundle,
                    manifest={"version": ver_str, "model_hash": params_hash},
                    version=ver_str,
                    params_hash=params_hash,
                    threshold_source="ACTIVE_ARTIFACT",
                )
                loaded = True
            else:
                if bundle.get("operating_threshold") is not None:
                    det.tau = float(bundle["operating_threshold"])
                det.version = ver_str
                loaded = True

        if not loaded:
            return False

        self.demo_calibration_active = False
        self.has_valid_active_calibration = True
        self.calibration_invalid_reason = None
        if loaded_axes:
            self.detector_axis_maps[det_id] = list(loaded_axes)

        if t_min is not None and t_max is not None:
            det.training_temp_range = (float(t_min), float(t_max))
        if hasattr(det, "threshold_source"):
            det.threshold_source = "ACTIVE_ARTIFACT"
        if params_hash and not getattr(det, "artifact_hash", None):
            det.artifact_hash = str(params_hash)
        if params_hash and hasattr(det, "params_hash") and not getattr(det, "params_hash", None):
            det.params_hash = str(params_hash)

        art_hash = str(getattr(det, "artifact_hash", None) or params_hash or "")
        if art_hash:
            self.detector_artifact_hashes[det_id] = art_hash
        self.detector_threshold_sources[det_id] = "ACTIVE_ARTIFACT"
        if ver_db_id is not None:
            self.detector_version_ids[det_id] = int(ver_db_id)
        logger.info(
            "Applied ACTIVE DetectorVersion %s/%s:%s (tau=%.4f, threshold_source=ACTIVE_ARTIFACT, artifact_hash=%s)",
            self.config.structure_id,
            det_id,
            ver_str,
            float(det.tau),
            art_hash[:12],
        )
        return True

    def save_detector_artifacts(self, version: str = "v1") -> None:
        """Saves models, scalers, and metadata with provenance hashes."""
        sensor_hash = self.config.compute_sensor_hash()
        band_hash = self.config.compute_band_hash()

        for det_id, det in self.detectors.items():
            artifact_dir = self.artifacts_base_dir / self.config.structure_id / det_id / version
            artifact_dir.mkdir(parents=True, exist_ok=True)
            det.save(artifact_dir)

            # Augment metadata with sensor & band hashes
            meta_file = artifact_dir / "metadata.json"
            if meta_file.is_file():
                with open(meta_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                meta["sensor_hash"] = sensor_hash
                meta["band_hash"] = band_hash
                meta["fs"] = self.config.fs
                meta["structure_id"] = self.config.structure_id
                with open(meta_file, "w", encoding="utf-8") as f:
                    json.dump(meta, f, indent=2)

    def check_hardware_fault(self, frame: np.ndarray) -> Optional[str]:
        """Hardware triage check across all incoming channels."""
        if np.isnan(frame).any() or np.isinf(frame).any():
            return "NaN or Inf values detected in input frame"

        # Check flatline across recent buffer (last 50 frames)
        if len(self.shared_buffer) >= 50:
            recent = self.shared_buffer[-50:]
            std_ch = np.std(recent, axis=0)
            for i, s in enumerate(std_ch):
                if s < 1e-6:
                    ch_name = self.config.channel_names[i]
                    return f"Channel flatline detected on {ch_name} (std={s:.2e} < 1e-6)"

        return None

    def push_frame(self, frame: np.ndarray) -> Dict[str, Any]:
        """Ingest live frame, step detectors according to cadence, and return telemetry payload."""
        self.frame_counter += 1
        now = time.time()

        if frame.ndim == 1:
            frame_2d = frame.reshape(1, -1)
        else:
            frame_2d = frame

        # Append to shared circular buffer
        if len(self.shared_buffer) == 0:
            self.shared_buffer = frame_2d.copy()
        else:
            self.shared_buffer = np.vstack([self.shared_buffer, frame_2d])

        if len(self.shared_buffer) > self.buffer_capacity:
            self.shared_buffer = self.shared_buffer[-self.buffer_capacity :]

        # Hardware triage check
        self.hardware_fault_reason = self.check_hardware_fault(frame)

        # Run detectors according to their configured cadence
        for det_id, det in self.detectors.items():
            cadence = det.update_cadence_seconds
            elapsed = now - self.detector_last_run.get(det_id, 0.0)

            if elapsed >= cadence or self.frame_counter == 1:
                # Isolate detector crash inside try/except
                try:
                    out = det.update(frame_2d)
                    self.latest_outputs[det_id] = out
                    self.detector_last_run[det_id] = now
                except Exception as exc:
                    logger.error(f"Detector {det_id} crashed: {exc}", exc_info=True)
                    self.latest_outputs[det_id] = DetectorOutput(
                        detector_id=det_id,
                        version=det.version,
                        timestamp=now,
                        state=DetectorState.SENSOR_FAULT,
                        score=-1.0,
                        tau=det.tau,
                        update_cadence_seconds=cadence,
                        reason=f"DETECTOR_EXCEPTION ({exc.__class__.__name__}): {str(exc)}",
                        provenance={"error": str(exc)},
                    )
                    self.detector_last_run[det_id] = now

                self._emit_detector_alert_event(
                    det_id,
                    arr=frame_2d,
                    q_report=self.last_quality_report,
                )

        # Run shadow detectors if attached (outputs logged to shadow_outputs, never driving alarms)
        for s_id, s_det in self.shadow_detectors.items():
            try:
                s_out = s_det.update(frame_2d)
                self.shadow_outputs[s_id] = s_out
            except Exception as s_exc:
                logger.debug("Shadow detector %s error: %s", s_id, s_exc)

        # Format combined telemetry payload
        payload = self.format_telemetry(frame)

        # Broadcast if callback provided
        if self.broadcast_fn is not None:
            if asyncio.iscoroutinefunction(self.broadcast_fn):
                asyncio.create_task(self.broadcast_fn(payload))
            else:
                self.broadcast_fn(payload)

        return payload

    # ------------------------------------------------------------------
    # Stage 4 Unified Ingestion & Quality-Aware Pipeline
    # ------------------------------------------------------------------

    def _align_frame_channels(self, frame: Frame) -> Frame:
        """Reorder or pad incoming frame columns to match config sensor order (accepting id or name)."""
        target_ids = [s.id for s in self.config.sensors]
        target_names = self.config.channel_names
        if (frame.sensor_ids == target_ids or frame.sensor_ids == target_names) and frame.samples.shape[1] == len(target_ids):
            return Frame(
                structure_id=frame.structure_id,
                sensor_ids=target_ids,
                t0=frame.t0,
                fs=frame.fs,
                samples=frame.samples,
                seq=frame.seq,
                source_id=frame.source_id,
                flags=dict(frame.flags),
            )

        n_rows = frame.samples.shape[0]
        aligned = np.full((n_rows, len(target_ids)), np.nan, dtype=np.float32)
        src_map = {sid: idx for idx, sid in enumerate(frame.sensor_ids[: frame.samples.shape[1]])}
        for dst_idx, s_cfg in enumerate(self.config.sensors):
            if s_cfg.id in src_map:
                aligned[:, dst_idx] = frame.samples[:, src_map[s_cfg.id]]
            elif s_cfg.name in src_map:
                aligned[:, dst_idx] = frame.samples[:, src_map[s_cfg.name]]
        return Frame(
            structure_id=frame.structure_id,
            sensor_ids=target_ids,
            t0=frame.t0,
            fs=frame.fs,
            samples=aligned,
            seq=frame.seq,
            source_id=frame.source_id,
            flags=dict(frame.flags),
        )

    def _should_clear_detector_persistence(self, det_id: str, gap_hours: Optional[float] = None) -> bool:
        """Resolve split boundary policy: sample buffers always reset; spectral_tracking carries state up to max_gap."""
        explicit_clear = getattr(self.config.ingestion, "clear_persistence_on_recording_boundary", None)
        max_gap_h = float(getattr(self.config.ingestion, "detector_state_max_gap_hours", 24.0))
        gap_expired = gap_hours is not None and gap_hours > max_gap_h
        if explicit_clear is True:
            return True
        if det_id == "spectral_tracking":
            carry = bool(getattr(self.config.ingestion, "carry_spectral_state_across_recordings", True))
            return (not carry) or gap_expired
        if explicit_clear is False:
            return gap_expired
        return True

    def _reset_for_recording_boundary(
        self,
        reason: str = "recording_boundary",
        *,
        incoming_ts_ns: Optional[int] = None,
    ) -> None:
        """Always clear streaming buffers at scheduled boundaries; apply split persistence & max_gap policy per detector."""
        if not self.config.ingestion.reset_on_recording_boundary:
            return
        self.resampler.reset()
        self.shared_buffer = np.zeros((0, self.config.num_channels), dtype=np.float32)
        gap_hours: Optional[float] = None
        if incoming_ts_ns and self._last_spectral_sample_end_ns and incoming_ts_ns > self._last_spectral_sample_end_ns:
            gap_hours = (incoming_ts_ns - self._last_spectral_sample_end_ns) / 3_600_000_000_000.0
        for det_id, det in self.detectors.items():
            clear_det = self._should_clear_detector_persistence(det_id, gap_hours=gap_hours)
            det.reset_state(clear_persistence=clear_det)
            if clear_det:
                self._confirm_streak_start_ns.pop(det_id, None)
                self._confirm_streak_end_ns.pop(det_id, None)
        for det_id in self._samples_since_det_run:
            self._samples_since_det_run[det_id] = 0
        logger.debug("Structure %s reset boundary buffers (%s, gap_h=%s)", self.config.structure_id, reason, gap_hours)

    def _emit_detector_alert_event(
        self,
        det_id: str,
        *,
        arr: Optional[np.ndarray] = None,
        q_report: Optional[QualityReport] = None,
        ord_frame: Optional[Frame] = None,
    ) -> None:
        """Emit unified Stage 7 AlertCandidateEvent on alert-relevant states or clear transitions."""
        if self.alert_bridge is None:
            return
        cur_out = self.latest_outputs.get(det_id)
        if cur_out is None:
            return
        cur_st = cur_out.state.value if isinstance(cur_out.state, DetectorState) else str(cur_out.state)
        prev_st = self._last_alert_states.get(det_id, "NORMAL")
        cad_s = float(cur_out.update_cadence_seconds or 300.0)
        if ord_frame is not None and (ord_frame.flags.get("historical_replay") or "recording_id" in (ord_frame.flags or {})):
            n_s = int(ord_frame.samples.shape[0]) if ord_frame.samples is not None else 0
            rec_end_ns = int(ord_frame.t0) + int(round((n_s / max(float(ord_frame.fs), 1e-6)) * 1_000_000_000))
            rec_start_ns = self._current_recording_start_ns or int(ord_frame.t0)
            rec_end_ns = max(rec_start_ns, rec_end_ns)
        else:
            rec_end_ns = int(cur_out.timestamp * 1_000_000_000)
            rec_start_ns = rec_end_ns - int(cad_s * 1_000_000_000)

        if cur_st in ("WARNING", "CRITICAL"):
            if prev_st not in ("WARNING", "CRITICAL") or self._confirm_streak_start_ns.get(det_id) is None:
                self._confirm_streak_start_ns[det_id] = rec_start_ns
            self._confirm_streak_end_ns[det_id] = rec_end_ns
        elif cur_st == "NORMAL":
            self._confirm_streak_start_ns[det_id] = None
            self._confirm_streak_end_ns[det_id] = None

        if cur_st in ("WARNING", "CRITICAL", "SENSOR_FAULT") or (cur_st == "NORMAL" and prev_st != "NORMAL"):
            from app.alerts.policy import AlertCandidateEvent

            if cur_st == "CRITICAL" and self._confirm_streak_start_ns.get(det_id) is not None:
                ev_from_ns = int(self._confirm_streak_start_ns[det_id] or rec_start_ns)
                ev_to_ns = int(self._confirm_streak_end_ns.get(det_id) or rec_end_ns)
            else:
                ev_from_ns = rec_start_ns
                ev_to_ns = rec_end_ns
            ev_from_dt = datetime.datetime.fromtimestamp(ev_from_ns / 1e9, tz=datetime.timezone.utc)
            ev_to_dt = datetime.datetime.fromtimestamp(max(ev_from_ns, ev_to_ns) / 1e9, tz=datetime.timezone.utc)
            ts_dt = datetime.datetime.fromtimestamp(rec_end_ns / 1e9, tz=datetime.timezone.utc)

            det = self.detectors.get(det_id)
            t_min, t_max = getattr(det, "training_temp_range", (-999.0, 999.0)) if det else (-999.0, 999.0)
            temp_s = self.config.get_temperature_sensor()
            cur_t = None
            if (
                arr is not None
                and arr.size > 0
                and temp_s is not None
                and temp_s.channel_index is not None
                and temp_s.channel_index < arr.shape[1]
            ):
                val = float(arr[-1, temp_s.channel_index])
                if np.isfinite(val):
                    cur_t = val
            faulted = list(q_report.faulted_channels.keys()) if (q_report and q_report.faulted_channels) else []
            usable = list(q_report.usable_channels) if q_report else []
            affected = (
                faulted
                if cur_st == "SENSOR_FAULT"
                else ([cur_out.details.get("defect_node")] if cur_out.details.get("defect_node") else [])
            )
            sev_ovr = "CRITICAL" if (cur_st == "SENSOR_FAULT" and q_report is not None and not usable) else None
            avail_pct = round(float(q_report.overall_quality) * 100.0, 1) if q_report is not None else 100.0
            acq_mode = str(self.config.acquisition_mode.value if hasattr(self.config.acquisition_mode, "value") else self.config.acquisition_mode)
            typical_h = (
                round(float(np.median(list(self._inter_recording_intervals_hours))), 2)
                if self._inter_recording_intervals_hours
                else None
            )
            prov = dict(getattr(cur_out, "provenance", None) or {})
            art_hash = str(prov.get("artifact_hash") or self.detector_artifact_hashes.get(det_id) or getattr(det, "artifact_hash", "") or "")
            p_hash = str(prov.get("params_hash") or getattr(det, "params_hash", "") or art_hash)
            thr_src = str(prov.get("threshold_source") or self.detector_threshold_sources.get(det_id) or getattr(det, "threshold_source", "YAML_DEFAULT"))
            det_ver_id = self.detector_version_ids.get(det_id)
            cov_flags = {
                "temperature_min_c": round(float(t_min), 2) if t_min > -900 else None,
                "temperature_max_c": round(float(t_max), 2) if t_max < 900 else None,
                "current_temperature_c": round(cur_t, 2) if cur_t is not None else None,
                "in_calibrated_range": bool(t_min <= cur_t <= t_max) if (cur_t is not None and t_min > -900) else None,
                "score": float(cur_out.score),
                "tau": float(cur_out.tau),
                "availability_24h_pct": avail_pct,
                "since": ev_from_dt.isoformat(),
                "acquisition_mode": acq_mode,
                "typical_recording_interval_hours": typical_h,
                "confirmed": (cur_st == "CRITICAL"),
                "consecutive_alerts": cur_out.details.get("consecutive_alerts"),
                "persistence_k": cur_out.details.get("persistence_k", int(getattr(det, "persistence_k", 2)) if det else 2),
                "artifact_hash": art_hash or None,
                "params_hash": p_hash or None,
                "threshold_source": thr_src,
            }
            summary_txt = cur_out.reason
            if not summary_txt:
                temp_str = f" at T={cur_t:.2f}C" if cur_t is not None else ""
                summary_txt = f"{det_id} {cur_st}: score={float(cur_out.score):.2f} vs tau={float(cur_out.tau):.2f}{temp_str}"
            nodes_meta: Dict[str, Any] = {}
            if cur_out.details.get("modal_residuals_hz"):
                for m_name, res_val in cur_out.details["modal_residuals_hz"].items():
                    nodes_meta[m_name] = {"residual_hz": res_val, "hz": (cur_out.details.get("modal_frequencies_hz") or {}).get(m_name)}
            effective_source_mode = "demo" if (self.is_demo and self.demo_calibration_active) else self.source_mode
            self.alert_bridge.submit_background(
                AlertCandidateEvent(
                    org_id=self.org_id,
                    structure_id=self.config.structure_id,
                    structure_name=self.config.name,
                    lifecycle_state=self.lifecycle_state,
                    detector_state=cur_st,
                    severity_override=sev_ovr,
                    detector_id=det_id,
                    detector_version=getattr(det, "version", None) if det else None,
                    detector_version_id=det_ver_id,
                    cadence_seconds=cad_s,
                    confirmation_count=int(getattr(det, "persistence_k", 2)) if det else 2,
                    confirmation_units="recordings" if acq_mode == "scheduled_recordings" else "intervals",
                    timestamp=ts_dt,
                    evidence_from=ev_from_dt,
                    evidence_to=ev_to_dt,
                    localized_defect_node=cur_out.details.get("defect_node"),
                    affected_items=[str(x) for x in affected if x],
                    nodes_json=nodes_meta or {"detector_score": {"score": round(float(cur_out.score), 4), "tau": round(float(cur_out.tau), 4)}},
                    coverage_flags=cov_flags,
                    summary=summary_txt,
                    score=float(cur_out.score),
                    temperature_c=cur_t,
                    source_mode=effective_source_mode,
                    run_namespace="demo" if effective_source_mode == "demo" else self.run_namespace,
                )
            )
        self._last_alert_states[det_id] = cur_st

        # Observe EWMA slow-drift advisory transitions without changing detector states/thresholds
        cur_drift = bool(cur_out.details.get("drift_advisory", False))
        prev_drift = self._last_advisory_states.get(det_id, False)
        if cur_drift != prev_drift:
            from app.alerts.policy import AlertCandidateEvent

            cad_s = float(cur_out.update_cadence_seconds or 300.0)
            if ord_frame is not None and (ord_frame.flags.get("historical_replay") or "recording_id" in (ord_frame.flags or {})):
                n_s = int(ord_frame.samples.shape[0]) if ord_frame.samples is not None else 0
                end_ns = int(ord_frame.t0) + int(round((n_s / max(float(ord_frame.fs), 1e-6)) * 1_000_000_000))
                start_ns = self._current_recording_start_ns or int(ord_frame.t0)
                adv_from_dt = datetime.datetime.fromtimestamp(start_ns / 1e9, tz=datetime.timezone.utc)
                adv_to_dt = datetime.datetime.fromtimestamp(max(start_ns, end_ns) / 1e9, tz=datetime.timezone.utc)
                ts_dt = adv_to_dt
            else:
                ts_dt = datetime.datetime.fromtimestamp(cur_out.timestamp, tz=datetime.timezone.utc)
                adv_to_dt = ts_dt
                adv_from_dt = ts_dt - datetime.timedelta(seconds=cad_s)
            det = self.detectors.get(det_id)
            t_min, t_max = getattr(det, "training_temp_range", (-999.0, 999.0)) if det else (-999.0, 999.0)
            avail_pct = round(float(q_report.overall_quality) * 100.0, 1) if q_report is not None else 100.0
            prov = dict(getattr(cur_out, "provenance", None) or {})
            art_hash = str(prov.get("artifact_hash") or self.detector_artifact_hashes.get(det_id) or getattr(det, "artifact_hash", "") or "")
            p_hash = str(prov.get("params_hash") or getattr(det, "params_hash", "") or art_hash)
            thr_src = str(prov.get("threshold_source") or self.detector_threshold_sources.get(det_id) or getattr(det, "threshold_source", "YAML_DEFAULT"))
            det_ver_id = self.detector_version_ids.get(det_id)
            if cur_drift:
                self.alert_bridge.submit_background(
                    AlertCandidateEvent(
                        structure_id=self.config.structure_id,
                        structure_name=self.config.name,
                        lifecycle_state=self.lifecycle_state,
                        detector_state="DRIFTING",
                        alert_subtype="POSSIBLE_SLOW_SHIFT",
                        detector_id=f"{det_id}_ewma",
                        detector_version=getattr(det, "version", None) if det else None,
                        detector_version_id=det_ver_id,
                        cadence_seconds=cad_s,
                        confirmation_count=int(cur_out.details.get("ewma_obs_count") or 10),
                        confirmation_units="evaluations",
                        timestamp=ts_dt,
                        evidence_from=adv_from_dt,
                        evidence_to=adv_to_dt,
                        affected_items=["slow_drift_ewma"],
                        nodes_json={"ewma_status": {"ewma": cur_out.details.get("ewma_score"), "ewma_tau": cur_out.details.get("ewma_tau"), "artifact_hash": art_hash or None}},
                        coverage_flags={
                            "temperature_min_c": round(float(t_min), 2) if t_min > -900 else None,
                            "temperature_max_c": round(float(t_max), 2) if t_max < 900 else None,
                            "ewma_score": cur_out.details.get("ewma_score"),
                            "ewma_tau": cur_out.details.get("ewma_tau"),
                            "availability_24h_pct": avail_pct,
                            "since": adv_from_dt.isoformat(),
                            "artifact_hash": art_hash or None,
                            "params_hash": p_hash or None,
                            "threshold_source": thr_src,
                        },
                        summary=(
                            f"Slow-drift EWMA advisory on {self.config.name} "
                            f"({det_id}: ewma={cur_out.details.get('ewma_score')} >= ewma_tau={cur_out.details.get('ewma_tau')})"
                        ),
                        score=float(cur_out.details.get("ewma_score") or cur_out.score),
                        source_mode=self.source_mode,
                        run_namespace=self.run_namespace,
                    )
                )
            else:
                self.alert_bridge.submit_background(
                    AlertCandidateEvent(
                        structure_id=self.config.structure_id,
                        structure_name=self.config.name,
                        lifecycle_state=self.lifecycle_state,
                        detector_state="NORMAL",
                        detector_id=f"{det_id}_ewma",
                        cadence_seconds=cad_s,
                        confirmation_count=1,
                        confirmation_units="evaluations",
                        timestamp=ts_dt,
                        evidence_from=adv_from_dt,
                        evidence_to=adv_to_dt,
                        affected_items=["slow_drift_ewma"],
                        summary=f"Slow-drift EWMA returned to normal on {self.config.name}",
                        source_mode=self.source_mode,
                        run_namespace=self.run_namespace,
                    )
                )
            self._last_advisory_states[det_id] = cur_drift

    def handle_lifecycle_event(self, event: LifecycleEvent) -> None:
        """Process stream lifecycle event (recording boundaries, source status, gaps)."""
        if event.event_type == EventType.RECORDING_END:
            # Flush any frame remaining in the reorder heap before boundary clears it
            pending_pairs = self.quality_layer.evaluate_pending_reorder(wall_now=time.time())
            if pending_pairs:
                now = time.time()
                for ord_frame, q_report in pending_pairs:
                    self._process_evaluated_pair(ord_frame, q_report, now)
        self.quality_layer.handle_lifecycle_event(event)
        if event.event_type == EventType.SOURCE_UP:
            was_down = self.source_status == "DOWN"
            self.source_status = "UP"
            if was_down and self.alert_bridge is not None:
                from app.alerts.policy import AlertCandidateEvent
                now_dt = datetime.datetime.now(datetime.timezone.utc)
                self.alert_bridge.submit_background(
                    AlertCandidateEvent(
                        structure_id=self.config.structure_id,
                        structure_name=self.config.name,
                        lifecycle_state=self.lifecycle_state,
                        detector_state="NORMAL",
                        detector_id=event.source_id or "ingestion",
                        cadence_seconds=60.0,
                        confirmation_count=1,
                        confirmation_units="events",
                        timestamp=now_dt,
                        evidence_from=now_dt,
                        evidence_to=now_dt,
                        affected_items=[event.source_id or "ingestion"],
                        summary=f"Telemetry source '{event.source_id}' restored",
                        source_mode=self.source_mode,
                        run_namespace=self.run_namespace,
                    )
                )
        elif event.event_type == EventType.SOURCE_DOWN:
            self.source_status = "DOWN"
            self.last_quality_report = self.quality_layer.evaluate_offline()
            if self.alert_bridge is not None:
                from app.alerts.policy import AlertCandidateEvent
                now_dt = datetime.datetime.now(datetime.timezone.utc)
                self.alert_bridge.submit_background(
                    AlertCandidateEvent(
                        structure_id=self.config.structure_id,
                        structure_name=self.config.name,
                        lifecycle_state=self.lifecycle_state,
                        detector_state="SOURCE_DOWN",
                        severity_override="CRITICAL",
                        detector_id=event.source_id or "ingestion",
                        cadence_seconds=60.0,
                        confirmation_count=1,
                        confirmation_units="events",
                        timestamp=now_dt,
                        evidence_from=now_dt,
                        evidence_to=now_dt,
                        affected_items=[event.source_id or "ingestion"],
                        coverage_flags={"since": now_dt.isoformat(), "reason": event.reason},
                        summary=f"Telemetry source '{event.source_id}' unavailable: {event.reason}",
                        source_mode=self.source_mode,
                        run_namespace=self.run_namespace,
                    )
                )
        elif event.event_type == EventType.RECORDING_START:
            rec_id = str(event.details.get("recording_id", ""))
            in_ts = int(event.timestamp_ns) if event.timestamp_ns else None
            if in_ts:
                if self._last_recording_start_ns is not None and in_ts > self._last_recording_start_ns:
                    gap_h = (in_ts - self._last_recording_start_ns) / 3_600_000_000_000.0
                    if 0.01 <= gap_h <= 168.0:
                        self._inter_recording_intervals_hours.append(gap_h)
                self._last_recording_start_ns = in_ts
                self._current_recording_start_ns = in_ts
            if self._current_recording_id is not None and rec_id != self._current_recording_id:
                self._reset_for_recording_boundary(f"start:{rec_id}", incoming_ts_ns=in_ts)
            else:
                # Also enforce max_gap expiration on sequential start after prior RECORDING_END
                if in_ts and self._last_spectral_sample_end_ns and in_ts > self._last_spectral_sample_end_ns:
                    gap_h_state = (in_ts - self._last_spectral_sample_end_ns) / 3_600_000_000_000.0
                    for det_id, det in self.detectors.items():
                        if self._should_clear_detector_persistence(det_id, gap_hours=gap_h_state):
                            det.reset_state(clear_persistence=True)
                            self._confirm_streak_start_ns.pop(det_id, None)
                            self._confirm_streak_end_ns.pop(det_id, None)
            self._current_recording_id = rec_id or None
            self._current_recording_samples = 0
        elif event.event_type == EventType.RECORDING_END:
            if self._current_recording_samples > 0:
                self.recordings_completed += 1
                self.hours_observed += (
                    self._current_recording_samples / max(self.config.effective_detector_fs, 1e-6)
                ) / 3600.0
            self._reset_for_recording_boundary(f"end:{event.details.get('recording_id', '')}")
            self._current_recording_id = None
            self._current_recording_samples = 0
        elif event.event_type == EventType.GAP:
            self.dropped_frames_total += int(event.details.get("dropped_frames", 1))
            if self.source_status == "UP":
                self.source_status = "DEGRADED"

    def push_ingestion_item(
        self,
        item: IngestionStreamItem,
        spool_write: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Process one Frame or LifecycleEvent through Resampler -> QualityLayer -> Detectors."""
        if isinstance(item, LifecycleEvent):
            self.handle_lifecycle_event(item)
            return None

        aligned = self._align_frame_channels(item)
        if spool_write:
            try:
                self.spool.append(aligned)
            except Exception as exc:
                logger.warning("Spool append failed for %s: %s", self.config.structure_id, exc)

        # Edge resampling (native fs -> detector fs)
        target_fs = self.config.effective_detector_fs
        if abs(float(aligned.fs) - target_fs) > 1e-3 and self.config.resampling.enabled:
            res_items = self.resampler.process_frame(aligned)
            resampled_frames: List[Frame] = []
            for ri in res_items:
                if isinstance(ri, LifecycleEvent):
                    self.handle_lifecycle_event(ri)
                elif isinstance(ri, Frame) and ri.samples.shape[0] > 0:
                    resampled_frames.append(ri)
            if not resampled_frames:
                return None
        else:
            resampled_frames = [aligned]

        # Data-quality evaluation (10 checks + ordering/dedup/late handling)
        evaluated_pairs: List[Tuple[Frame, QualityReport]] = []
        for rf in resampled_frames:
            pairs, _ = self.quality_layer.evaluate_frame(rf)
            evaluated_pairs.extend(pairs)
        if not evaluated_pairs:
            return None

        latest_payload: Optional[Dict[str, Any]] = None
        now = time.time()
        self.source_status = "UP" if self.source_status in ("IDLE", "DOWN", "UP") else self.source_status
        self.last_data_timestamp = now

        for ord_frame, q_report in evaluated_pairs:
            latest_payload = self._process_evaluated_pair(ord_frame, q_report, now)

        return latest_payload

    def _process_evaluated_pair(self, ord_frame: Frame, q_report: QualityReport, now: float) -> Dict[str, Any]:
        """Process one ordered quality-evaluated Frame through detectors & unified alerts."""
        flags = ord_frame.flags or {}
        if flags.get("source_mode") == "replay" or bool(flags.get("historical_replay", False)):
            self.source_mode = "replay"
            if self.run_namespace == "live":
                self.run_namespace = str(flags.get("run_namespace") or "replay")
        target_fs = self.config.effective_detector_fs
        if True:
            self.last_quality_report = q_report
            arr = ord_frame.samples
            if arr.ndim == 1:
                arr = arr.reshape(1, -1)
            n_new = int(arr.shape[0])
            self.frame_counter += 1
            self.frames_processed += 1
            self.samples_processed += n_new
            self._current_recording_samples += n_new

            # Append to shared circular buffer
            if len(self.shared_buffer) == 0:
                self.shared_buffer = arr.astype(np.float32, copy=True)
            else:
                self.shared_buffer = np.vstack([self.shared_buffer, arr.astype(np.float32, copy=False)])
            if len(self.shared_buffer) > self.buffer_capacity:
                self.shared_buffer = self.shared_buffer[-self.buffer_capacity :]

            # Compute per-channel usable_mask from QualityReport (never pass FAULT/OFFLINE into detectors)
            usable_mask: List[bool] = []
            for s_cfg in self.config.sensors:
                st = q_report.sensors.get(s_cfg.id) or q_report.sensors.get(s_cfg.name)
                st_val = str(getattr(st.status, "value", st.status)) if st is not None else ""
                is_bad = st is not None and st_val in ("FAULT", "OFFLINE")
                usable_mask.append(not is_bad)

            # Hardware fault reason only blocks all detectors when zero accel channels remain usable
            if not q_report.usable_channels:
                self.hardware_fault_reason = (
                    f"All accelerometer channels faulted/offline: "
                    f"faulted={list(q_report.faulted_channels.keys())}, offline={q_report.offline_channels}"
                )
            else:
                self.hardware_fault_reason = None

            # Cross-channel transient vs single-channel spike rule:
            # - Simultaneous spikes across >= 2 accelerometer channels -> TRANSIENT_LOAD (log only, never page MAINTENANCE)
            # - Isolated single-channel spikes persisting >= fault_persist_frames -> SENSOR_FAULT (pages MAINTENANCE)
            accel_ids = {
                str(s.id)
                for s in self.config.sensors
                if str(getattr(s.type, "value", s.type)).lower() == "accel"
            } | {
                str(s.name)
                for s in self.config.sensors
                if str(getattr(s.type, "value", s.type)).lower() == "accel"
            }
            spiking_accel = sorted(
                {
                    str(sid)
                    for sid, ftype in (q_report.faulted_channels or {}).items()
                    if str(ftype).lower() == "spikes" and str(sid) in accel_ids
                }
            )
            cur_bad_sensors = {
                str(sid)
                for sid, ftype in (q_report.faulted_channels or {}).items()
                if str(ftype).lower() != "spikes"
            } | set(q_report.offline_channels or [])
            if len(spiking_accel) == 1:
                cur_bad_sensors.add(spiking_accel[0])
            elif len(spiking_accel) >= 2:
                rec_tag = str(ord_frame.flags.get("recording_id") or ord_frame.seq)
                if rec_tag != self._last_transient_log_key:
                    self._last_transient_log_key = rec_tag
                    self.transient_load_events_total += 1
                    if self.alert_bridge is not None:
                        from app.alerts.policy import AlertCandidateEvent

                        t_end_ns = int(ord_frame.t0) + int(round((n_new / max(float(ord_frame.fs), 1e-6)) * 1_000_000_000))
                        t_start_ns = self._current_recording_start_ns or int(ord_frame.t0)
                        t_from_dt = datetime.datetime.fromtimestamp(t_start_ns / 1e9, tz=datetime.timezone.utc)
                        t_to_dt = datetime.datetime.fromtimestamp(max(t_start_ns, t_end_ns) / 1e9, tz=datetime.timezone.utc)
                        self.alert_bridge.submit_background(
                            AlertCandidateEvent(
                                structure_id=self.config.structure_id,
                                structure_name=self.config.name,
                                lifecycle_state=self.lifecycle_state,
                                detector_state="TRANSIENT_LOAD",
                                detector_id="quality_layer",
                                timestamp=t_to_dt,
                                evidence_from=t_from_dt,
                                evidence_to=t_to_dt,
                                affected_items=spiking_accel,
                                summary=f"Cross-channel transient load spikes across {len(spiking_accel)} channels ({', '.join(spiking_accel)})",
                                source_mode=self.source_mode,
                                run_namespace=self.run_namespace,
                            )
                        )
            persist_need = max(1, int(getattr(self.config.quality, "fault_persist_frames", 3)))
            for sid in list(self._quality_fault_streaks.keys()):
                if sid not in cur_bad_sensors:
                    self._quality_fault_streaks[sid] = 0
            for sid in cur_bad_sensors:
                self._quality_fault_streaks[sid] = self._quality_fault_streaks.get(sid, 0) + 1
            persisted_bad = {sid for sid in cur_bad_sensors if self._quality_fault_streaks.get(sid, 0) >= persist_need}

            # Emit MAINTENANCE on sustained fault persistence, OR recover only after all bad sensors clear
            next_fault_keys = persisted_bad if cur_bad_sensors else set()
            if self.alert_bridge is not None and next_fault_keys != self._last_quality_fault_keys:
                from app.alerts.policy import AlertCandidateEvent

                if ord_frame.flags.get("historical_replay") or "recording_id" in (ord_frame.flags or {}):
                    q_start_ns = self._current_recording_start_ns or int(ord_frame.t0)
                    q_end_ns = int(ord_frame.t0) + int(round((n_new / max(float(ord_frame.fs), 1e-6)) * 1_000_000_000))
                    q_from_dt = datetime.datetime.fromtimestamp(q_start_ns / 1e9, tz=datetime.timezone.utc)
                    q_to_dt = datetime.datetime.fromtimestamp(max(q_start_ns, q_end_ns) / 1e9, tz=datetime.timezone.utc)
                    q_dt = q_to_dt
                else:
                    q_dt = datetime.datetime.now(datetime.timezone.utc)
                    q_from_dt = q_dt - datetime.timedelta(seconds=max(float(n_new) / max(float(ord_frame.fs), 1e-6), 1.0))
                    q_to_dt = q_dt
                if next_fault_keys:
                    sev_ovr = "CRITICAL" if not q_report.usable_channels else "WARNING"
                    fault_reasons = {str(k): str(v) for k, v in (q_report.faulted_channels or {}).items()}
                    for off_ch in (q_report.offline_channels or []):
                        fault_reasons.setdefault(str(off_ch), "OFFLINE")
                    detail_str = ", ".join(f"{sid} ({fault_reasons.get(sid, 'FAULT')})" for sid in sorted(next_fault_keys))
                    self.alert_bridge.submit_background(
                        AlertCandidateEvent(
                            structure_id=self.config.structure_id,
                            structure_name=self.config.name,
                            lifecycle_state=self.lifecycle_state,
                            detector_state="SENSOR_FAULT",
                            severity_override=sev_ovr,
                            detector_id="quality_layer",
                            cadence_seconds=max(float(ord_frame.samples.shape[0]) / max(ord_frame.fs, 1e-6), 1.0),
                            confirmation_count=persist_need,
                            confirmation_units="frames",
                            timestamp=q_dt,
                            evidence_from=q_from_dt,
                            evidence_to=q_to_dt,
                            affected_items=sorted(next_fault_keys),
                            coverage_flags={
                                "since": q_from_dt.isoformat(),
                                "availability_24h_pct": round(float(q_report.overall_quality) * 100.0, 1),
                                "faulted_channels": list(q_report.faulted_channels.keys()),
                                "fault_reasons": fault_reasons,
                                "offline_channels": list(q_report.offline_channels or []),
                                "fault_persist_frames": persist_need,
                            },
                            summary=f"Sensor fault/offline on {self.config.name}: {detail_str}",
                            source_mode=self.source_mode,
                            run_namespace=self.run_namespace,
                        )
                    )
                else:
                    self.alert_bridge.submit_background(
                        AlertCandidateEvent(
                            structure_id=self.config.structure_id,
                            structure_name=self.config.name,
                            lifecycle_state=self.lifecycle_state,
                            detector_state="NORMAL",
                            detector_id="quality_layer",
                            cadence_seconds=60.0,
                            confirmation_count=1,
                            confirmation_units="frames",
                            timestamp=q_dt,
                            evidence_from=q_from_dt,
                            evidence_to=q_to_dt,
                            affected_items=sorted(self._last_quality_fault_keys),
                            summary=f"All sensor channels recovered on {self.config.name}",
                            source_mode=self.source_mode,
                            run_namespace=self.run_namespace,
                        )
                    )
                self._last_quality_fault_keys = set(next_fault_keys)

            # Update lag & 1-minute throughput telemetry
            end_data_sec = (ord_frame.t0 / 1e9) + (n_new / max(ord_frame.fs, 1e-6))
            is_hist = bool(ord_frame.flags.get("historical_replay", False)) or ("recording_id" in ord_frame.flags)
            lag_sec = 0.0 if is_hist else max(0.0, now - end_data_sec)
            self._rate_window.append((now, n_new, lag_sec))
            cutoff_60 = now - 60.0
            while self._rate_window and self._rate_window[0][0] < cutoff_60:
                self._rate_window.popleft()
            if len(self._rate_window) >= 2:
                span = max(now - self._rate_window[0][0], 1e-3)
                self.effective_frames_per_sec = len(self._rate_window) / span
                self.effective_samples_per_sec = sum(x[1] for x in self._rate_window) / span
                self.processing_lag_sec = float(np.mean([x[2] for x in self._rate_window]))
            else:
                self.processing_lag_sec = lag_sec

            if now - self._last_metric_log_wall >= 60.0:
                self._last_metric_log_wall = now
                if self.dropped_frames_total > 0 or self.processing_lag_sec > 5.0:
                    self.source_status = "DEGRADED"
                logger.info(
                    "Ingestion metrics [%s]: fps=%.2f sps=%.1f lag=%.3fs dropped=%d quality=%.2f",
                    self.config.structure_id,
                    self.effective_frames_per_sec,
                    self.effective_samples_per_sec,
                    self.processing_lag_sec,
                    self.dropped_frames_total,
                    q_report.overall_quality,
                )

            max_gap_h = float(getattr(self.config.ingestion, "detector_state_max_gap_hours", 24.0))
            if (
                self._last_spectral_sample_end_ns
                and int(ord_frame.t0) > self._last_spectral_sample_end_ns
                and ((int(ord_frame.t0) - self._last_spectral_sample_end_ns) / 3_600_000_000_000.0) > max_gap_h
            ):
                for det_id, det in self.detectors.items():
                    det.reset_state(clear_persistence=True)
                    self._confirm_streak_start_ns.pop(det_id, None)
                    self._confirm_streak_end_ns.pop(det_id, None)

            # Run detectors cleanly at data-time cadence (so both 1x live and fast replay trigger accurately)
            for det_id, det in self.detectors.items():
                self._samples_since_det_run[det_id] = self._samples_since_det_run.get(det_id, 0) + n_new
                cadence_samples = max(1, int(round(det.update_cadence_seconds * target_fs)))
                buf_attr = "ring_buffer" if hasattr(det, "ring_buffer") else ("buffer" if hasattr(det, "buffer") else None)
                req_len = getattr(det, "buffer_size", getattr(det, "seq_len", 0))
                cur_buf_len = len(getattr(det, buf_attr)) if buf_attr else 0
                warming_up = bool(buf_attr and cur_buf_len < req_len)
                should_run = (
                    self.frames_processed == 1
                    or self._samples_since_det_run[det_id] >= cadence_samples
                    or (warming_up and cur_buf_len + n_new >= req_len)
                )
                try:
                    if not should_run and not warming_up and buf_attr and q_report.temperature_ok:
                        # Append to detector ring buffer between evaluation cadences without re-stepping persistence
                        existing_buf = getattr(det, buf_attr)
                        combined_buf = np.vstack([existing_buf, arr]) if len(existing_buf) else arr.copy()
                        setattr(det, buf_attr, combined_buf[-req_len:])
                    else:
                        out = det.update(arr, usable_mask=usable_mask, temperature_ok=q_report.temperature_ok)
                        self.latest_outputs[det_id] = out
                        if should_run:
                            self._samples_since_det_run[det_id] = 0
                            self.detector_last_run[det_id] = now
                except Exception as exc:
                    logger.error("Detector %s crashed: %s", det_id, exc, exc_info=True)
                    self.latest_outputs[det_id] = DetectorOutput(
                        detector_id=det_id,
                        version=det.version,
                        timestamp=now,
                        state=DetectorState.SENSOR_FAULT,
                        score=-1.0,
                        tau=det.tau,
                        update_cadence_seconds=det.update_cadence_seconds,
                        reason=f"DETECTOR_EXCEPTION ({exc.__class__.__name__}): {exc}",
                        provenance={"error": str(exc)},
                    )
                    self.detector_last_run[det_id] = now

                self._emit_detector_alert_event(
                    det_id,
                    arr=arr,
                    q_report=q_report,
                    ord_frame=ord_frame,
                )

            cur_end_ns = int(ord_frame.t0) + int(round((n_new / max(float(ord_frame.fs), 1e-6)) * 1_000_000_000))
            self._last_spectral_sample_end_ns = max(self._last_spectral_sample_end_ns or 0, cur_end_ns)

            latest_payload = self.format_telemetry(arr[-1])
            if self.broadcast_fn is not None:
                if asyncio.iscoroutinefunction(self.broadcast_fn):
                    try:
                        asyncio.create_task(self.broadcast_fn(latest_payload))
                    except RuntimeError:
                        pass
                else:
                    self.broadcast_fn(latest_payload)
            return latest_payload

    def enqueue_item(self, item: IngestionStreamItem) -> bool:
        """Push an item onto the bounded ingestion queue with drop-oldest backpressure."""
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        dropped = False
        if self._queue.full():
            try:
                _ = self._queue.get_nowait()
                self._queue.task_done()
                dropped = True
                self.dropped_frames_total += 1
                self.source_status = "DEGRADED"
                self.quality_layer.handle_lifecycle_event(
                    LifecycleEvent(
                        event_type=EventType.GAP,
                        structure_id=self.config.structure_id,
                        source_id="backpressure_queue",
                        reason="Bounded ingestion queue full; dropped oldest frame",
                        details={"dropped_frames": 1},
                    )
                )
            except asyncio.QueueEmpty:
                pass
        self._queue.put_nowait(item)
        return not dropped

    async def start_worker(self) -> None:
        """Start background queue consumer task for this structure."""
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self._max_queue_size)
        if self._worker_task and not self._worker_task.done():
            return

        async def _consume() -> None:
            assert self._queue is not None
            while True:
                item = await self._queue.get()
                try:
                    self.push_ingestion_item(item)
                except Exception as exc:
                    logger.error("Queue worker error for %s: %s", self.config.structure_id, exc, exc_info=True)
                finally:
                    self._queue.task_done()

        self._worker_task = asyncio.create_task(_consume(), name=f"worker-{self.config.structure_id}")

    async def run_ingestion_source(self, source: IngestionSource, use_queue: bool = True) -> None:
        """Consume an async IngestionSource forever with exception isolation."""
        self._active_source = source
        src_cls = type(source).__name__.lower()
        src_nm = str(getattr(source, "name", "")).lower()
        if "replay" in src_cls or "replay" in src_nm:
            self.source_mode = "replay"
            if self.run_namespace == "live":
                self.run_namespace = str(getattr(source, "replay_namespace", None) or "replay")
        if use_queue:
            await self.start_worker()
        try:
            async for item in source:
                if use_queue:
                    self.enqueue_item(item)
                else:
                    self.push_ingestion_item(item)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.source_status = "DOWN"
            logger.error("Ingestion source %s crashed for %s: %s", source.source_id, self.config.structure_id, exc, exc_info=True)
            self.handle_lifecycle_event(
                LifecycleEvent(
                    event_type=EventType.SOURCE_DOWN,
                    structure_id=self.config.structure_id,
                    source_id=source.source_id,
                    reason=f"Source error: {exc}",
                )
            )

    async def stop_pipeline(self) -> None:
        """Stop source and queue consumer tasks gracefully."""
        if self._active_source is not None:
            await self._active_source.stop()
        if self._source_task and not self._source_task.done():
            self._source_task.cancel()
            try:
                await self._source_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except (asyncio.CancelledError, Exception):
                pass

    def get_ingestion_health(self) -> Dict[str, Any]:
        """Return ingestion throughput, lag, queue depth, quality summary, and confirmation metrics."""
        q_depth = self._queue.qsize() if self._queue is not None else 0
        q_report = self.last_quality_report
        confirmation_delay_recordings = (
            max(d.persistence_k for d in self.detectors.values()) if self.detectors else 1
        )
        rec_hours = (self.hours_observed / max(self.recordings_completed, 1)) if self.recordings_completed > 0 else (300.0 / 3600.0)
        return {
            "org_id": self.org_id,
            "structure_id": self.config.structure_id,
            "source_type": self.config.ingestion.type,
            "source_status": self.source_status,
            "acquisition_mode": str(self.config.acquisition_mode.value if hasattr(self.config.acquisition_mode, "value") else self.config.acquisition_mode),
            "native_fs": self.config.effective_native_fs,
            "detector_fs": self.config.effective_detector_fs,
            "last_data_timestamp": self.last_data_timestamp,
            "effective_frames_per_sec": round(self.effective_frames_per_sec, 3),
            "effective_samples_per_sec": round(self.effective_samples_per_sec, 2),
            "processing_lag_sec": round(self.processing_lag_sec, 4),
            "queue_depth": q_depth,
            "max_queue_size": self._max_queue_size,
            "dropped_frames_total": self.dropped_frames_total,
            "frames_processed": self.frames_processed,
            "samples_processed": self.samples_processed,
            "recordings_completed": self.recordings_completed,
            "hours_observed": round(self.hours_observed, 3),
            "confirmation_delay": {
                "recordings": confirmation_delay_recordings,
                "hours": round(confirmation_delay_recordings * rec_hours, 3),
            },
            "quality": q_report.model_dump() if q_report else None,
            "quality_events": [e.model_dump() for e in self.quality_layer.get_events(limit=25)],
        }

    def format_telemetry(self, current_frame: np.ndarray) -> Dict[str, Any]:
        """Formats rich domain-agnostic telemetry payload."""
        now = time.time()
        combined_state, contrib_det, reason = combine_states(
            self.latest_outputs,
            self.hardware_fault_reason,
        )

        # Per-sensor metadata, quality disposition, and values
        sensors_list = []
        nodes_dict = {}
        q_rep = self.last_quality_report
        for i, s_cfg in enumerate(self.config.sensors):
            val = float(current_frame[i]) if i < len(current_frame) and np.isfinite(current_frame[i]) else 0.0
            q_state = q_rep.sensors.get(s_cfg.id) if q_rep else None
            if q_state is not None:
                q_st_val = str(q_state.status)
                if q_st_val == QualityStatus.OFFLINE.value:
                    s_status = "OFFLINE"
                elif q_st_val == QualityStatus.FAULT.value:
                    s_status = "SENSOR_FAULT"
                else:
                    s_status = "DEGRADED" if q_st_val == QualityStatus.DEGRADED.value else "NORMAL"
                s_quality = round(q_state.quality_score, 3)
                s_reasons = list(q_state.reasons)
                s_fault = q_state.fault_type
                s_last_seen = q_state.last_seen_ns
            else:
                s_status = "NORMAL" if not self.hardware_fault_reason else "SENSOR_FAULT"
                s_quality = 1.0
                s_reasons = []
                s_fault = None
                s_last_seen = None
            sensors_list.append({
                "id": s_cfg.id,
                "name": s_cfg.name,
                "type": str(s_cfg.type),
                "unit": s_cfg.unit,
                "axis": s_cfg.axis,
                "current_value": round(val, 4),
                "position_xyz": list(s_cfg.position_xyz) if s_cfg.position_xyz else None,
                "mesh_name": s_cfg.mesh_name,
                "status": s_status,
                "quality_score": s_quality,
                "fault_type": s_fault,
                "reasons": s_reasons,
                "last_seen_ns": s_last_seen,
            })
            # Also populate nodes_dict for backward compatibility
            nodes_dict[s_cfg.name] = {
                "mse": round(val, 6),
                "threshold": 0.04,
                "ratio": 1.0,
                "status": s_status,
            }

        # Per-detector summary
        detectors_dict = {}
        localized_node = None
        for det_id, out in self.latest_outputs.items():
            detectors_dict[det_id] = {
                "state": out.state.value if isinstance(out.state, DetectorState) else str(out.state),
                "score": round(out.score, 4),
                "tau": round(out.tau, 4),
                "version": out.version,
                "update_cadence_seconds": out.update_cadence_seconds,
                "last_update_timestamp": round(out.timestamp, 3),
                "reason": out.reason,
                "details": out.details,
                "provenance": out.provenance,
            }
            if out.details.get("defect_node"):
                localized_node = out.details.get("defect_node")

        # Spectral summary & calibration coverage
        spectral_summary = {}
        temp_val = None
        calib_coverage = True
        temp_sensor = self.config.get_temperature_sensor()
        if temp_sensor and temp_sensor.channel_index is not None:
            if temp_sensor.channel_index < len(current_frame):
                temp_val = float(current_frame[temp_sensor.channel_index])

        spec_det = self.detectors.get("spectral_tracking")
        if isinstance(spec_det, SpectralTrackingDetector):
            t_min, t_max = spec_det.training_temp_range
            if temp_val is not None:
                calib_coverage = bool(t_min <= temp_val <= t_max)
            spectral_summary = {
                "temperature": round(temp_val, 2) if temp_val is not None else None,
                "calibrated_range": [round(t_min, 1), round(t_max, 1)],
                "modal_frequencies_hz": spec_det.last_modal_frequencies,
                "modal_residuals_hz": spec_det.last_residuals,
                "ewma_score": round(spec_det.ewma_score, 4) if spec_det.ewma_score is not None else None,
                "artifact_hash": spec_det.artifact_hash or self.detector_artifact_hashes.get("spectral_tracking"),
                "threshold_source": spec_det.threshold_source,
            }

        # Stage 6/7: Structural alarm suppression in non-LIVE / NO_VALID_CALIBRATION states
        alarms_suppressed = is_structural_alarm_suppressed(self.lifecycle_state)
        low_confidence_reason: Optional[str] = None
        if self.demo_calibration_active:
            cal_status = "DEMO_CALIBRATION"
        elif self.lifecycle_state == "NO_VALID_CALIBRATION":
            cal_status = "NO_VALID_CALIBRATION"
        else:
            cal_status = "VALID"
        if self.lifecycle_state == "NO_VALID_CALIBRATION":
            if combined_state in (DetectorState.WARNING, DetectorState.CRITICAL, DetectorState.NORMAL):
                combined_state = DetectorState.LOW_CONFIDENCE
            low_confidence_reason = (
                f"LOW_CONFIDENCE: NO_VALID_CALIBRATION — "
                f"{self.calibration_invalid_reason or 'no valid ACTIVE calibrated detector version'}; "
                f"structural alarms OFF, data-quality and source alerts ON"
            )
            if not self.hardware_fault_reason and not reason:
                reason = low_confidence_reason
            elif not self.hardware_fault_reason and reason and "NO_VALID_CALIBRATION" not in reason:
                reason = low_confidence_reason
        elif alarms_suppressed and combined_state in (DetectorState.WARNING, DetectorState.CRITICAL):
            combined_state = DetectorState.NORMAL

        state_str = combined_state.value if isinstance(combined_state, DetectorState) else str(combined_state)
        effective_status = compute_payload_status(
            self.lifecycle_state,
            state_str,
            sensor_fault_active=bool(self.hardware_fault_reason),
        )
        if state_str == "LOW_CONFIDENCE" and low_confidence_reason is None and reason:
            low_confidence_reason = reason

        # Shadow detectors summary
        shadow_dict = {}
        for s_id, s_out in self.shadow_outputs.items():
            shadow_dict[s_id] = {
                "state": s_out.state.value if isinstance(s_out.state, DetectorState) else str(s_out.state),
                "score": round(s_out.score, 4),
                "tau": round(s_out.tau, 4),
                "version": s_out.version,
                "reason": s_out.reason,
            }

        demo_badge = "DEMO" if (self.is_demo and self.demo_calibration_active) else None

        return {
            "org_id": self.org_id,
            "structure_id": self.config.structure_id,
            "structure_name": self.config.name,
            "structure_type": self.config.structure_type,
            "is_demo": bool(self.is_demo),
            "demo_mode": bool(self.demo_calibration_active),
            "label": demo_badge,
            "source_mode": self.source_mode,
            "timestamp": now,
            "lifecycle_state": self.lifecycle_state,
            "calibration_status": cal_status,
            "combined_state": effective_status,
            "system_status": effective_status,  # backward compatibility
            "structural_alarms_suppressed": alarms_suppressed,
            "data_quality_alerts_active": True,
            "source_alerts_active": True,
            "low_confidence_reason": low_confidence_reason,
            "axis_map": self.expected_channel_axes(),
            "localized_defect_node": localized_node,
            "contributing_detector": contrib_det,
            "primary_reason": reason,
            "active_detector_versions": {k: getattr(d, "version", "v1") for k, d in self.detectors.items()},
            "detectors": detectors_dict,
            "shadow_detectors": shadow_dict,
            "sensors": sensors_list,
            "nodes": nodes_dict,  # backward compatibility
            "spectral_summary": spectral_summary,
            "calibration_coverage": {
                "in_calibrated_bounds": calib_coverage,
                "confidence_in_bounds": 1.0 if calib_coverage else 0.5,
                "current_temperature": round(temp_val, 2) if temp_val is not None else None,
            },
            "healthy_hours_trained": sum(d.healthy_hours_trained for d in self.detectors.values()),
            "ingestion": {
                "source_status": self.source_status,
                "last_data_timestamp": self.last_data_timestamp,
                "effective_frames_per_sec": round(self.effective_frames_per_sec, 3),
                "effective_samples_per_sec": round(self.effective_samples_per_sec, 2),
                "processing_lag_sec": round(self.processing_lag_sec, 4),
                "dropped_frames_total": self.dropped_frames_total,
                "recordings_completed": self.recordings_completed,
                "hours_observed": round(self.hours_observed, 3),
            },
            "quality": q_rep.model_dump() if q_rep else None,
        }

    def set_lifecycle_state(self, state: str) -> None:
        """Update runtime structure lifecycle state."""
        self.lifecycle_state = state
        logger.info("Runtime %s lifecycle state set to %s", self.config.structure_id, state)

    def add_active_detector(self, detector_id: str, detector: BaseDetector) -> None:
        """Attach or hot-swap an active detector version without dropping telemetry frames."""
        self.detectors[detector_id] = detector
        logger.info("Hot-swapped active detector %s (version=%s) on runtime %s", detector_id, getattr(detector, "version", "unknown"), self.config.structure_id)

    def add_shadow_detector(self, shadow_id: str, detector: BaseDetector) -> None:
        """Attach a candidate model running in shadow mode."""
        self.shadow_detectors[shadow_id] = detector
        logger.info("Attached shadow detector %s to runtime %s", shadow_id, self.config.structure_id)

    def remove_shadow_detector(self, shadow_id: str) -> bool:
        """Detach a shadow detector."""
        return self.shadow_detectors.pop(shadow_id, None) is not None


class StructureRegistry:
    """Central registry keyed by structure_id."""

    def __init__(self, artifacts_base_dir: Optional[Path] = None) -> None:
        self.artifacts_base_dir = artifacts_base_dir or (Path(__file__).resolve().parent.parent.parent / "artifacts")
        self._runtimes: Dict[str, StructureRuntime] = {}
        self._configs: Dict[str, StructureConfig] = {}

    @property
    def runtimes(self) -> Dict[str, StructureRuntime]:
        """Dictionary of registered structure runtimes."""
        return self._runtimes

    def add(
        self,
        config: StructureConfig,
        broadcast_fn: Optional[Callable[[Dict[str, Any]], Any]] = None,
        load_artifacts: bool = True,
        version: str = "v1",
    ) -> StructureRuntime:
        """Register a structure and instantiate its runtime."""
        runtime = StructureRuntime(
            config=config,
            artifacts_base_dir=self.artifacts_base_dir,
            broadcast_fn=broadcast_fn,
        )
        if load_artifacts:
            runtime.load_detector_artifacts(version=version)

        self._runtimes[config.structure_id] = runtime
        self._configs[config.structure_id] = config
        logger.info(f"Registered structure '{config.structure_id}' ({config.name}) with {len(runtime.detectors)} detectors.")
        return runtime

    def get(self, structure_id: str) -> Optional[StructureRuntime]:
        return self._runtimes.get(structure_id)

    def get_config(self, structure_id: str) -> Optional[StructureConfig]:
        return self._configs.get(structure_id)

    def remove(self, structure_id: str) -> bool:
        """Remove a structure runtime."""
        if structure_id in self._runtimes:
            del self._runtimes[structure_id]
            self._configs.pop(structure_id, None)
            logger.info(f"Removed structure '{structure_id}' from registry.")
            return True
        return False

    def list(self) -> List[Dict[str, Any]]:
        """List all registered structures."""
        out = []
        for sid, cfg in self._configs.items():
            rt = self._runtimes.get(sid)
            detectors_info = [
                {
                    "detector_id": d_id,
                    "type": d.__class__.__name__,
                    "cadence_seconds": d.update_cadence_seconds,
                    "is_fitted": d.is_fitted,
                    "tau": d.tau,
                }
                for d_id, d in (rt.detectors.items() if rt else [])
            ]
            out.append({
                "structure_id": cfg.structure_id,
                "name": cfg.name,
                "structure_type": cfg.structure_type,
                "is_demo": bool(rt.is_demo if rt else getattr(cfg, "is_demo", False)),
                "demo_mode": bool(getattr(rt, "demo_calibration_active", False)),
                "label": ("DEMO" if (rt and rt.is_demo and rt.demo_calibration_active) else None),
                "lifecycle_state": rt.lifecycle_state if rt else "NO_VALID_CALIBRATION",
                "fs": cfg.fs,
                "num_channels": cfg.num_channels,
                "sensors": [s.model_dump() for s in cfg.sensors],
                "detectors": detectors_info,
            })
        return out

    def load_from_configs_dir(self, configs_dir: Union[str, Path]) -> int:
        """Loads and registers all .yaml configurations in the directory."""
        p = Path(configs_dir)
        if not p.is_dir():
            return 0
        count = 0
        for yaml_file in sorted(p.glob("*.yaml")):
            try:
                cfg = StructureConfig.from_yaml(yaml_file)
                self.add(cfg, load_artifacts=False)
                count += 1
            except Exception as exc:
                logger.error(f"Failed to load config from {yaml_file}: {exc}")
        return count

    async def load_active_versions_from_db(self, session: Any) -> int:
        """Load valid ACTIVE DetectorVersion records; put uncalibrated structures in NO_VALID_CALIBRATION (or DEMO only when authorized)."""
        from sqlalchemy import select
        from app.core.config import settings
        from app.db.models import DetectorVersion, Structure

        stmt = select(DetectorVersion).where(DetectorVersion.status == "ACTIVE")
        res = await session.execute(stmt)
        rows = list(res.scalars().all())
        applied = 0
        applied_by_sid: Dict[str, int] = {}
        refusal_by_sid: Dict[str, str] = {}
        for row in rows:
            rt = self._runtimes.get(row.structure_id)
            if rt is not None:
                try:
                    if rt.apply_active_detector_version(row):
                        applied += 1
                        applied_by_sid[row.structure_id] = applied_by_sid.get(row.structure_id, 0) + 1
                except ValueError as err:
                    logger.error("Refused ACTIVE DetectorVersion for '%s': %s", row.structure_id, err)
                    refusal_by_sid[row.structure_id] = str(err)

        stmt_s = select(Structure)
        s_rows = {s.structure_id: s for s in (await session.execute(stmt_s)).scalars().all()}
        for sid, rt in self._runtimes.items():
            st_row = s_rows.get(sid)
            if st_row is not None:
                # Explicit DB is_demo flag sync (DB overrides YAML if row exists; immutable real-data rule enforced in API)
                rt.org_id = str(getattr(st_row, "org_id", rt.org_id) or rt.org_id)
                rt.is_demo = bool(getattr(st_row, "is_demo", rt.is_demo))
                if st_row.lifecycle_state:
                    rt.set_lifecycle_state(st_row.lifecycle_state)
            if applied_by_sid.get(sid, 0) == 0:
                if rt.is_demo and settings.is_demo_mode_active():
                    rt.activate_demo_calibration()
                else:
                    reason = refusal_by_sid.get(sid) or f"No valid ACTIVE calibrated detector version in DB for '{sid}'"
                    rt.enter_no_valid_calibration(reason)
                    if st_row is not None and st_row.lifecycle_state != "NO_VALID_CALIBRATION":
                        st_row.lifecycle_state = "NO_VALID_CALIBRATION"
                        st_row.active_detector_versions = {}
                        await session.commit()
        return applied
