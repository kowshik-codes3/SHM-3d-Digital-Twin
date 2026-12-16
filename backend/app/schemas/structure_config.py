"""Pydantic schemas for multi-structure SHM configuration.

Provides strictly-validated, domain-agnostic YAML configurations for any civil structure.
No hardcoded channel counts, sensor indices, or bridge names.
"""

from __future__ import annotations

from enum import Enum
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from pydantic import BaseModel, Field, field_validator
import yaml


def derive_axis_from_channel_name(channel_name: str, strict: bool = True) -> Optional[str]:
    """Derive physical axis ('az', 'ay', 'ax', 'temp') from canonical sensor ID / HDF5 channel name."""
    name = str(channel_name).strip()
    lower = name.lower()
    if lower in ("temp", "temperature", "tvl", "t_amb", "ambient_temp") or re.match(r"^t[A-Z_0-9-]*$", name):
        return "temp"
    if "temp" in lower and not lower.endswith(("ax", "ay", "az")):
        return "temp"
    if re.search(r"(?:^|[_0-9a-zA-Z])ay$", lower):
        return "ay"
    if re.search(r"(?:^|[_0-9a-zA-Z])az$", lower):
        return "az"
    if re.search(r"(?:^|[_0-9a-zA-Z])ax$", lower):
        return "ax"
    if strict:
        raise ValueError(f"Cannot infer physical axis from channel name {channel_name!r}")
    return None


def derive_axes_from_channel_names(channels: Sequence[str], strict: bool = True) -> List[Optional[str]]:
    """Derive axis labels for every channel name in sequence."""
    return [derive_axis_from_channel_name(ch, strict=strict) for ch in channels]


def validate_channel_axis_alignment(channels: Sequence[str], axes: Sequence[Optional[str]]) -> None:
    """Fail loudly if explicit channel names encode an axis that conflicts with configured axes."""
    if len(channels) != len(axes):
        raise ValueError(
            f"Channel count mismatch: got {len(channels)} channels ({list(channels)}) vs {len(axes)} axes ({list(axes)})"
        )
    for idx, (ch, ax) in enumerate(zip(channels, axes)):
        inferred = derive_axis_from_channel_name(str(ch), strict=False)
        if inferred is not None and ax is not None and str(ax).lower().strip() != inferred:
            raise ValueError(
                f"Channel/axis mismatch at index {idx}: channel '{ch}' implies axis '{inferred}', "
                f"but configured axis is '{ax}'"
            )


class SensorType(str, Enum):
    """Supported physical sensor transduction types."""
    ACCEL = "accel"
    TEMP = "temp"
    STRAIN = "strain"
    TILT = "tilt"
    DISPLACEMENT = "displacement"
    OTHER = "other"

    @classmethod
    def _missing_(cls, value: object):
        if isinstance(value, str):
            val_lower = value.lower()
            if val_lower in ("accelerometer", "acceleration", "acc"):
                return cls.ACCEL
            if val_lower in ("temperature", "thermal", "degc"):
                return cls.TEMP
            if val_lower in ("strain_gauge", "sg"):
                return cls.STRAIN
        return cls.OTHER


class SensorConfig(BaseModel):
    """Configuration for an individual physical sensor node."""
    id: str
    name: str
    type: SensorType = SensorType.ACCEL
    unit: str = "g"
    axis: Optional[str] = None  # e.g., 'ax', 'ay', 'az', 'temp'
    range_min: Optional[float] = None
    range_max: Optional[float] = None
    position_xyz: Optional[Tuple[float, float, float]] = None
    mesh_name: Optional[str] = None
    channel_index: Optional[int] = None
    description: str = ""

    model_config = {"use_enum_values": True}


class ModeConfig(BaseModel):
    """Natural frequency search band configuration for spectral tracking."""
    name: str
    band_hz: Tuple[float, float]
    channel_type: Optional[str] = "az"  # e.g., 'az', 'ay', or specific sensor_id

    @field_validator("band_hz")
    def validate_band(cls, v: Tuple[float, float]) -> Tuple[float, float]:
        if v[0] >= v[1]:
            raise ValueError(f"band_hz min ({v[0]}) must be strictly less than max ({v[1]})")
        if v[0] < 0:
            raise ValueError(f"band_hz frequencies must be non-negative, got {v}")
        return v


class DetectorConfig(BaseModel):
    """Configuration for a pluggable anomaly detector instance."""
    detector_id: str
    type: str  # e.g., 'waveform_ae', 'spectral_tracking'
    params: Dict[str, Any] = Field(default_factory=dict)
    update_cadence_seconds: Optional[float] = None
    min_channels: Optional[int] = None
    required_channels: Optional[List[str]] = None


class PersistenceConfig(BaseModel):
    """Temporal persistence and debouncing settings."""
    persistence_k: int = 2
    t_persist: float = 0.04
    warning_debounce_seconds: float = 30.0


class AcquisitionMode(str, Enum):
    """Telemetry acquisition cadence model."""
    CONTINUOUS = "continuous"
    SCHEDULED_RECORDINGS = "scheduled_recordings"


class ResamplingConfig(BaseModel):
    """Edge resampling and anti-alias filtering configuration."""
    enabled: bool = True
    filter_type: str = "butter"  # 'butter' | 'cheby1' | 'none'
    order: int = 8
    cutoff_hz: float = 20.0
    ripple_db: float = 0.5
    mode: str = "streaming_causal"  # 'streaming_causal' | 'block_zero_phase'
    max_gap_interpolate_sec: float = 0.25


class QualityThresholdsConfig(BaseModel):
    """Configurable, baseline-calibratable thresholds for the data-quality layer."""
    flatline_min_std: float = 1e-6
    stuck_min_unique_ratio: float = 0.05
    saturation_max_fraction: float = 0.02
    default_accel_range: Tuple[float, float] = (-20.0, 20.0)
    spike_robust_z_threshold: float = 12.0
    spike_kurtosis_threshold: float = 25.0
    drift_sigma_multiplier: float = 6.0
    gain_high_ratio: float = 2.5
    gain_low_ratio: float = 0.35
    noise_floor_ratio: float = 4.0
    dropout_zero_fraction: float = 0.05
    max_gap_interpolate_sec: float = 0.25
    reorder_window_frames: int = 16
    late_arrival_tolerance_sec: float = 5.0
    clock_offset_max_sec: float = 2.0
    clock_jump_max_sec: float = 1.0
    clock_drift_max_ppm: float = 500.0
    clock_sync_skew_max_sec: float = 0.1
    offline_timeout_sec: float = 10.0
    temp_range_c: Tuple[float, float] = (-40.0, 70.0)
    temp_max_roc_c_per_min: float = 5.0
    fault_persist_frames: int = 3
    weight_completeness: float = 0.4
    weight_timing: float = 0.2
    weight_signal_health: float = 0.4


class IngestionSourceConfig(BaseModel):
    """Per-structure ingestion source configuration."""
    type: str = "simulator"  # simulator | replay | mqtt | http | kafka
    params: Dict[str, Any] = Field(default_factory=dict)
    reset_on_recording_boundary: bool = True  # Sample & resampler buffers reset at recording boundaries
    clear_persistence_on_recording_boundary: Optional[bool] = None  # Explicit legacy wipe override (True=wipe all, False=carry, None=use split policy)
    carry_spectral_state_across_recordings: bool = True  # spectral_tracking carries persistence & EWMA across recordings
    detector_state_max_gap_hours: float = 24.0  # Max inter-recording gap before carried spectral state expires
    max_queue_size: int = 512


class StructureConfig(BaseModel):
    """Top-level configuration for an arbitrary civil structure."""
    structure_id: str
    name: str
    structure_type: str = "bridge"  # bridge, building, dam, tower, etc.
    is_demo: bool = False
    fs: float = 50.0
    native_fs: Optional[float] = None
    detector_fs: Optional[float] = None
    acquisition_mode: AcquisitionMode = AcquisitionMode.CONTINUOUS
    resampling: ResamplingConfig = Field(default_factory=ResamplingConfig)
    quality: QualityThresholdsConfig = Field(default_factory=QualityThresholdsConfig)
    ingestion: IngestionSourceConfig = Field(default_factory=IngestionSourceConfig)
    sensors: List[SensorConfig]
    temperature_sensor_id: Optional[str] = None
    detectors: List[DetectorConfig] = Field(default_factory=list)
    modes: Optional[List[ModeConfig]] = None
    persistence: PersistenceConfig = Field(default_factory=PersistenceConfig)
    description: str = ""

    model_config = {"use_enum_values": True}

    @property
    def effective_native_fs(self) -> float:
        return float(self.native_fs if self.native_fs is not None else self.fs)

    @property
    def effective_detector_fs(self) -> float:
        return float(self.detector_fs if self.detector_fs is not None else self.fs)

    @property
    def num_channels(self) -> int:
        return len(self.sensors)

    @property
    def channel_names(self) -> List[str]:
        return [s.name for s in self._sorted_sensors()]

    @property
    def sensor_ids(self) -> List[str]:
        return [s.id for s in self._sorted_sensors()]

    def _sorted_sensors(self) -> List[SensorConfig]:
        """Returns sensors sorted by explicit channel_index if present, else original order."""
        if all(s.channel_index is not None for s in self.sensors):
            return sorted(self.sensors, key=lambda s: s.channel_index or 0)
        return self.sensors

    def validate_sensor_axis_names(self) -> None:
        """Validate that sensor IDs with explicit axis suffixes match their declared axes."""
        sorted_sensors = self._sorted_sensors()
        ids = [s.id for s in sorted_sensors]
        axes = [
            (s.axis or ("temp" if str(s.type).lower() == "temp" else None))
            for s in sorted_sensors
        ]
        validate_channel_axis_alignment(ids, axes)

    def validate_hdf5_channels(self, h5_channels: Sequence[str]) -> List[str]:
        """Validate HDF5 archive channel metadata against this structure config and return derived axes."""
        h5_list = [str(c) for c in h5_channels]
        sorted_sensors = self._sorted_sensors()
        cfg_ids = [s.id for s in sorted_sensors]
        if cfg_ids and h5_list != cfg_ids:
            raise ValueError(
                f"HDF5 channel metadata mismatch for '{self.structure_id}': "
                f"HDF5 channels={h5_list} vs config sensor_ids={cfg_ids}"
            )
        derived = [str(ax) for ax in derive_axes_from_channel_names(h5_list, strict=True)]
        cfg_axes = [
            (s.axis or ("temp" if str(s.type).lower() == "temp" else None))
            for s in sorted_sensors
        ]
        validate_channel_axis_alignment(h5_list, cfg_axes)
        return derived

    def get_temperature_sensor(self) -> Optional[SensorConfig]:
        if self.temperature_sensor_id:
            for s in self.sensors:
                if s.id == self.temperature_sensor_id:
                    return s
        for s in self.sensors:
            if s.type == SensorType.TEMP.value or s.type == SensorType.TEMP:
                return s
        return None

    def compute_sensor_hash(self) -> str:
        """SHA-256 fingerprint of sorted sensor definitions and sampling rate."""
        payload = [
            {
                "id": s.id,
                "name": s.name,
                "type": str(s.type),
                "unit": s.unit,
                "index": s.channel_index,
            }
            for s in self._sorted_sensors()
        ]
        key = json.dumps({"fs": self.fs, "sensors": payload}, sort_keys=True)
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def compute_band_hash(self) -> str:
        """SHA-256 fingerprint of frequency search bands."""
        if not self.modes:
            return ""
        payload = [
            {"name": m.name, "band": list(m.band_hz), "channel_type": m.channel_type}
            for m in self.modes
        ]
        key = json.dumps(payload, sort_keys=True)
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    @classmethod
    def from_yaml(cls, path: Union[str, Path]) -> "StructureConfig":
        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"Config file not found: {p}")
        with open(p, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        return cls(**data)

    def to_yaml(self, path: Union[str, Path]) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            yaml.dump(self.model_dump(exclude_none=True), f, sort_keys=False)
