"""Pure-unit runtime tests for spectral_tracking.py & registry.py scoring/persistence/EWMA mutation killing."""

from __future__ import annotations

import datetime
from types import SimpleNamespace
import numpy as np
import pytest

from app.detectors.base import DetectorOutput, DetectorState
from app.detectors.registry import StructureRuntime
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.ingestion.base import EventType, Frame, LifecycleEvent
from app.schemas.structure_config import ModeConfig, StructureConfig


def _win(n: int = 15000, fs: float = 50.0, temp_c: float = 10.0, freqs=(0.51, 1.23, 1.89), amp=0.05) -> np.ndarray:
    rng = np.random.default_rng(7)
    t = np.arange(n, dtype=np.float64) / fs
    f1, f2, f3 = freqs
    sz = amp * np.sin(2.0 * np.pi * f1 * t) + amp * np.sin(2.0 * np.pi * f3 * t)
    sy = amp * np.sin(2.0 * np.pi * f2 * t)
    noise = rng.normal(0.0, 0.001, size=(n, 4))
    arr = np.zeros((n, 5), dtype=np.float32)
    arr[:, 0] = (sz + noise[:, 0]).astype(np.float32)
    arr[:, 1] = (sy + noise[:, 1]).astype(np.float32)
    arr[:, 2] = (sz + noise[:, 2]).astype(np.float32)
    arr[:, 3] = (sz + noise[:, 3]).astype(np.float32)
    arr[:, 4] = np.float32(temp_c)
    return arr


def _det3(tau: float = 10.0, ewma_tau: float = 5.0) -> SpectralTrackingDetector:
    det = SpectralTrackingDetector(
        detector_id="spectral_tracking",
        update_cadence_seconds=300.0,
        modes=[
            ModeConfig(name="Mode 1 (Vertical)", band_hz=(0.48, 0.55), channel_type="az"),
            ModeConfig(name="Mode 2 (Lateral)", band_hz=(1.18, 1.28), channel_type="ay"),
            ModeConfig(name="Mode 3 (Vertical)", band_hz=(1.80, 2.00), channel_type="az"),
        ],
        channel_axes=["az", "ay", "az", "az", "temp"],
        sensor_ids=["aBD11Az", "aBD17Ay", "aBD17Az", "aBD23Az", "tVL"],
        params={
            "operating_threshold_tau": tau,
            "ewma_tau": ewma_tau,
            "ewma_min_observations": 10,
            "persistence_k": 2,
            "slow_drift_ewma_span": 20,
            "window_sec": 300.0,
            "fs": 50.0,
        },
    )
    det.apply_artifact_bundle(
        {
            "temperature_models": [
                {"coef": [0.0], "intercept": 0.51},
                {"coef": [0.0], "intercept": 1.23},
                {"coef": [0.0], "intercept": 1.89},
            ],
            "covariance_inv": (np.eye(3) * 1.0e5).tolist(),
            "operating_threshold": tau,
            "ewma_tau": ewma_tau,
            "coverage": {"t_min_c": 1.5, "t_max_c": 23.5, "healthy_hours": 50.0},
        },
        manifest={"version": "v_rt_unit", "model_hash": "hash_rt_unit"},
    )
    return det


class _CaptureBridge:
    def __init__(self) -> None:
        self.events = []

    def submit_background(self, ev) -> None:
        self.events.append(ev)


def test_spectral_tracking_exact_boundaries_and_guard_reasons() -> None:
    """Kill Compare & BoolOp mutants inside SpectralTrackingDetector.update() & reset_state()."""
    det = _det3()
    # Unfitted checks: each component independently triggers NOT_FITTED
    det_nf = _det3()
    det_nf.is_fitted = False
    assert det_nf.update(_win()).details["status_code"] == "NOT_FITTED"
    det_nc = _det3()
    det_nc.inv_cov = None
    assert det_nc.update(_win()).details["status_code"] == "NOT_FITTED"
    det_nr = _det3()
    det_nr.regressors = []
    assert det_nr.update(_win()).details["status_code"] == "NOT_FITTED"

    # Transient & Sensor fault reason paths + Missing peak reason path
    w_burst = _win()
    w_burst[500, :4] = 8.0
    out_tr = det.update(w_burst)
    assert out_tr.state == DetectorState.TRANSIENT_LOAD
    assert "High-crest" in out_tr.reason or "TRANSIENT" in out_tr.reason
    det.reset_state()

    w_flat = np.zeros((15000, 5), dtype=np.float32)
    w_flat[:, 4] = 10.0
    out_flt = det.update(w_flat)
    assert out_flt.state == DetectorState.SENSOR_FAULT
    assert "HARDWARE_FAULT:" in out_flt.reason
    det.reset_state()

    # Temperature exact equality (1.5 and 23.5 valid, 1.49 and 23.51 LOW_CONFIDENCE)
    assert det.update(_win(temp_c=1.5)).state != DetectorState.LOW_CONFIDENCE
    det.reset_state()
    assert det.update(_win(temp_c=23.5)).state != DetectorState.LOW_CONFIDENCE
    det.reset_state()
    assert det.update(_win(temp_c=1.49)).state == DetectorState.LOW_CONFIDENCE
    det.reset_state()
    assert det.update(_win(temp_c=23.51)).state == DetectorState.LOW_CONFIDENCE

    # MISSING_PEAK & LOW_CONFIDENCE (with reason_detail=None fallback) paths -> LOW_CONFIDENCE
    det.reset_state()
    orig_ext = det.extract_frequencies
    det.extract_frequencies = lambda *a, **kw: (None, 10.0, "MISSING_PEAK", None)
    out_mp = det.update(_win())
    assert out_mp.state == DetectorState.LOW_CONFIDENCE
    assert "MODAL_PEAK_UNRESOLVED" in out_mp.reason
    det.extract_frequencies = lambda *a, **kw: (None, 10.0, "LOW_CONFIDENCE", None)
    out_lc = det.update(_win())
    assert out_lc.state == DetectorState.LOW_CONFIDENCE
    assert out_lc.reason == "LOW_CONFIDENCE"
    det.extract_frequencies = orig_ext

    # Exact score == tau (>= vs >) using unrounded raw f_vec (not rounded details)
    det.reset_state()
    w_probe = _win(freqs=(0.502, 1.220, 1.880))
    fv_raw, t_raw, _, _ = det.extract_frequencies(w_probe)
    exact_sc, _ = det._compute_mahalanobis(fv_raw, t_raw)
    det.tau = exact_sc  # exact equality!
    o_eq1 = det.update(w_probe)
    assert o_eq1.details["consecutive_alerts"] == 1
    assert o_eq1.state == DetectorState.WARNING
    o_eq2 = det.update(w_probe)
    assert o_eq2.details["consecutive_alerts"] == 2
    assert o_eq2.state == DetectorState.CRITICAL

    # Exact ewma_obs_count == 10 AND exact unrounded ewma_score == ewma_tau triggers drift_advisory
    det.reset_state()
    det.tau = 1e9  # isolate EWMA from WARNING/CRITICAL
    for step in range(1, 10):
        o = det.update(w_probe)
        assert o.details["drift_advisory"] is False
    alpha = 2.0 / 21.0
    det.ewma_score = 5.0
    det.ewma_tau = alpha * exact_sc + (1.0 - alpha) * 5.0
    o10_exact = det.update(w_probe)
    assert o10_exact.details["ewma_obs_count"] == 10
    assert o10_exact.details["drift_advisory"] is True


def test_registry_persistence_ewma_alert_emit_and_cadence_boundaries() -> None:
    """Kill Compare & BoolOp mutants in StructureRuntime persistence, EWMA bridge, cadence & active version check."""
    cfg = StructureConfig.from_yaml("configs/kw51.yaml")
    bridge = _CaptureBridge()
    rt = StructureRuntime(config=cfg)
    rt.alert_bridge = bridge
    rt.set_lifecycle_state("LIVE")
    det = _det3(tau=5.0, ewma_tau=2.0)
    rt.detectors = {"spectral_tracking": det}

    # _should_clear_detector_persistence exact gap boundary (gap == 24.0 -> False; gap == 24.001 -> True; gap == None -> False)
    assert rt._should_clear_detector_persistence("spectral_tracking", gap_hours=None) is False
    assert rt._should_clear_detector_persistence("spectral_tracking", gap_hours=24.0) is False
    assert rt._should_clear_detector_persistence("spectral_tracking", gap_hours=24.001) is True
    # When explicit_clear is False (from kw51.yaml): other_det clears only on gap > 24h; None -> always clears other_det; True -> clears all
    assert rt._should_clear_detector_persistence("other_det", gap_hours=10.0) is False
    assert rt._should_clear_detector_persistence("other_det", gap_hours=24.1) is True
    rt.config.ingestion.clear_persistence_on_recording_boundary = None
    assert rt._should_clear_detector_persistence("other_det", gap_hours=10.0) is True
    rt.config.ingestion.clear_persistence_on_recording_boundary = True
    assert rt._should_clear_detector_persistence("spectral_tracking", gap_hours=1.0) is True
    rt.config.ingestion.clear_persistence_on_recording_boundary = False
    # carry=False triggers clear even when gap is 1.0h
    rt.config.ingestion.carry_spectral_state_across_recordings = False
    assert rt._should_clear_detector_persistence("spectral_tracking", gap_hours=1.0) is True
    rt.config.ingestion.carry_spectral_state_across_recordings = True

    # Gap == 24.0 between frames preserves state; 24.1 resets state
    t0 = datetime.datetime(2019, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)
    w_hit = _win(n=15000, temp_c=10.0, freqs=(0.495, 1.200, 1.850))
    w_ok = _win(n=15000, temp_c=10.0, freqs=(0.510, 1.230, 1.890))

    t1_ns = int(t0.timestamp() * 1e9)
    rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="s1", timestamp_ns=t1_ns, details={"recording_id": "r1"}))
    rt.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t1_ns, fs=50.0, samples=w_hit, seq=1, source_id="s1", flags={"historical_replay": True, "recording_id": "r1"}))
    rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id="kw51", source_id="s1", timestamp_ns=t1_ns + int(300e9), details={"recording_id": "r1"}))
    assert any(e.detector_state == "WARNING" for e in bridge.events)

    # Exactly 24.0h after r1 end: must carry state -> second hit reaches CRITICAL!
    t2_ns = t1_ns + int(300e9) + int(24.0 * 3600 * 1e9)
    rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="s1", timestamp_ns=t2_ns, details={"recording_id": "r2"}))
    rt.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t2_ns, fs=50.0, samples=w_hit, seq=2, source_id="s1", flags={"historical_replay": True, "recording_id": "r2"}))
    rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id="kw51", source_id="s1", timestamp_ns=t2_ns + int(300e9), details={"recording_id": "r2"}))
    crit_evs = [e for e in bridge.events if e.detector_state == "CRITICAL"]
    assert len(crit_evs) == 1
    assert crit_evs[0].evidence_from == datetime.datetime.fromtimestamp(t1_ns / 1e9, tz=datetime.timezone.utc)

    # Emit DRIFTING transitions (ewma >= 10 obs) cleanly and verify clear + continuous NORMAL -> NORMAL silent behavior
    bridge.events.clear()
    t_cur = t2_ns + int(3600e9)
    for k in range(10):
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="s1", timestamp_ns=t_cur, details={"recording_id": f"r_ew_{k}"}))
        rt.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_cur, fs=50.0, samples=w_hit, seq=10 + k, source_id="s1", flags={"historical_replay": True, "recording_id": f"r_ew_{k}"}))
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id="kw51", source_id="s1", timestamp_ns=t_cur + int(300e9), details={"recording_id": f"r_ew_{k}"}))
        t_cur += int(3600e9)
    drifting_evs = [e for e in bridge.events if e.detector_state == "DRIFTING"]
    assert len(drifting_evs) == 1

    # Continuous NORMAL -> NORMAL frames emit 0 events after first clear; WARNING -> WARNING preserves streak start
    bridge.events.clear()
    det.consecutive_alerts = 1
    rt._last_alert_states["spectral_tracking"] = "WARNING"
    for k in range(3):
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_START, structure_id="kw51", source_id="s1", timestamp_ns=t_cur, details={"recording_id": f"r_ok_{k}"}))
        rt.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_cur, fs=50.0, samples=w_ok, seq=30 + k, source_id="s1", flags={"historical_replay": True, "recording_id": f"r_ok_{k}"}))
        rt.push_ingestion_item(LifecycleEvent(event_type=EventType.RECORDING_END, structure_id="kw51", source_id="s1", timestamp_ns=t_cur + int(300e9), details={"recording_id": f"r_ok_{k}"}))
        t_cur += int(3600e9)
    norm_evs = [e for e in bridge.events if e.detector_state == "NORMAL"]
    assert len(norm_evs) == 1  # emitted ONLY once on transition, NOT on subsequent NORMAL -> NORMAL frames

    # Streak start reset on NORMAL & preserved across WARNING -> CRITICAL
    assert rt._confirm_streak_start_ns.get("spectral_tracking") is None
    # WARNING followed by SENSOR_FAULT must NOT reuse WARNING streak start
    bridge.events.clear()
    det.reset_state()
    rt._last_advisory_states.clear()
    rt._confirm_streak_start_ns["spectral_tracking"] = t_cur - 10_000_000_000
    rt.latest_outputs["spectral_tracking"] = DetectorOutput(
        detector_id="spectral_tracking", version="v_rt_unit", timestamp=100.0,
        state=DetectorState.SENSOR_FAULT, score=-1.0, tau=5.0, update_cadence_seconds=300.0, details={},
    )
    rt._emit_detector_alert_event("spectral_tracking")
    sf_evs = [e for e in bridge.events if e.detector_state == "SENSOR_FAULT"]
    assert len(sf_evs) == 1
    assert sf_evs[0].evidence_from == datetime.datetime.fromtimestamp((100.0 - 300.0), tz=datetime.timezone.utc)

    # Multi-chunk cadence gating (5000-sample frames vs 15000-sample window/cadence)
    rt2 = StructureRuntime(config=cfg)
    det2 = _det3(tau=5.0, ewma_tau=2.0)
    rt2.detectors = {"spectral_tracking": det2}
    chunk_hit = _win(n=15000, temp_c=10.0, freqs=(0.510, 1.230, 1.890))
    t_s = int(t0.timestamp() * 1e9)
    # Chunk 1 (5000): frames_processed == 1 runs -> LOW_CONFIDENCE (5000/15000)
    rt2.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_s, fs=50.0, samples=chunk_hit[:5000], seq=1, source_id="s1"))
    assert rt2.latest_outputs["spectral_tracking"].state == DetectorState.LOW_CONFIDENCE
    # Chunk 2 (5000): warming_up 10000 < 15000 -> LOW_CONFIDENCE
    rt2.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_s + int(100e9), fs=50.0, samples=chunk_hit[5000:10000], seq=2, source_id="s1"))
    assert rt2.latest_outputs["spectral_tracking"].details["buffered_samples"] == 10000
    # Chunk 3 (5000): cur_buf_len + n_new == 15000 -> runs immediately!
    rt2.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_s + int(200e9), fs=50.0, samples=chunk_hit[10000:15000], seq=3, source_id="s1"))
    assert rt2.latest_outputs["spectral_tracking"].state == DetectorState.NORMAL
    t_run3 = rt2.detector_last_run["spectral_tracking"]
    # Chunks 4 & 5 (5000 each): sub-cadence (_samples < 15000) must NOT run det.update()
    rt2.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_s + int(300e9), fs=50.0, samples=chunk_hit[:5000], seq=4, source_id="s1"))
    rt2.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_s + int(400e9), fs=50.0, samples=chunk_hit[5000:10000], seq=5, source_id="s1"))
    assert rt2.detector_last_run["spectral_tracking"] == t_run3
    # Chunk 6 (5000): _samples == 15000 -> runs det.update() cleanly!
    rt2.push_ingestion_item(Frame(structure_id="kw51", sensor_ids=cfg.channel_names, t0=t_s + int(500e9), fs=50.0, samples=chunk_hit[10000:15000], seq=6, source_id="s1"))
    assert rt2._samples_since_det_run["spectral_tracking"] == 0

    # Active dict check
    assert rt.apply_active_detector_version({
        "detector_id": "spectral_tracking",
        "version": "v_dict_ok",
        "status": "ACTIVE",
        "params_hash": "abc",
        "metrics_summary": {
            "calibration_bundle": {
                "channel_axes": ["az", "ay", "az", "az"],
                "temperature_models": [{"coef": [0.0], "intercept": 0.51}, {"coef": [0.0], "intercept": 1.23}, {"coef": [0.0], "intercept": 1.89}],
                "covariance_inv": (np.eye(3) * 1.0e5).tolist(),
                "operating_threshold": 21.5,
            }
        },
        "temperature_min_c": 1.5,
        "temperature_max_c": 23.5,
    }) is True
    assert det.tau == pytest.approx(21.5)
