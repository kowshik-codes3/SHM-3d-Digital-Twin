"""Data schemas for Learning Phase Sufficiency Reports and Configuration."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class CriterionResult(BaseModel):
    """Evaluation result for one sufficiency criterion."""
    criterion_id: str
    name: str
    value: Any
    required: Any
    status: str  # "PASS", "FAIL", "WARNING", "NOT_CONFIGURED"
    explanation: str
    how_to_fix: Optional[str] = None
    details: Optional[Dict[str, Any]] = None


class SufficiencyConfig(BaseModel):
    """Configurable thresholds for a structure type (cites docs/SUFFICIENCY_DEFAULTS.md)."""
    is_continuous: bool = False  # False = scheduled (file-based), True = continuous
    min_recordings: int = 200     # Scheduled mode default (KW51: 343 files)
    min_hours: float = 16.0       # Minimum recorded hours (KW51: 28.6h)
    min_calendar_days: float = 30.0  # Synoptic cycle
    min_sensor_usable_pct: float = 90.0  # Usability per sensor
    min_temperature_span_c: float = 15.0 # Required thermal range
    min_hours_per_temp_bin: float = 4.0  # Hours per 2 deg C bin
    temp_bin_width_c: float = 2.0
    freezing_expected: bool = True       # If True, requires sub-zero hinge data
    min_subzero_hours: float = 24.0      # Required hours at T <= 0 C
    min_mode_valid_fraction: float = 0.70 # Mode peak detection rate (KW51: 78%)
    min_mode_stability: float = 0.85     # Peak stability
    max_mode_residual_scatter: float = 0.025 # Maximum residual std in Hz
    require_day_night_balance: bool = False # Diurnal split check
    min_day_fraction: float = 0.30
    min_night_fraction: float = 0.30


class RemainingEstimate(BaseModel):
    """Justified remaining time estimate."""
    has_estimate: bool
    method: str
    missing_axes: List[str]
    estimated_hours_remaining: Optional[float] = None
    message: str


class SufficiencyReport(BaseModel):
    """Full 7-axis pre-calibration sufficiency audit."""
    structure_id: str
    computed_at: str
    is_sufficient: bool
    ready_to_calibrate: bool
    remaining_estimate: RemainingEstimate
    criteria: Dict[str, CriterionResult]
    summary: str
