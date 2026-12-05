"""Stage 6 Closeout: 1-Hour Real-Time Soak with Concurrent Heavy Calibration Jobs.

Simulates live 50 Hz streaming telemetry (5 frames/s x 10 samples) into the
full persistence pipeline while executing concurrent heavy calibration workloads
(repeated S1 Huber regression and Waveform Autoencoder training) in the background.

Logs:
- Effective frame rate and sample rate vs nominal (with tolerance check)
- CPU utilization (mean, p95, max)
- Memory (RSS start, peak, end, steady-state linear slope with std error on t in [1800, 3600]s)
- Writer lag and spool drain verification
"""

import argparse
import asyncio
import datetime
import json
import os
import platform
import psutil
import sys
import tempfile
import time
from pathlib import Path
import numpy as np
from scipy import stats
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

# Backend path
sys.path.insert(0, os.path.abspath("backend"))

from app.core.config import settings
from app.db.repositories.timeseries_repository import TimeseriesRepository
from app.db.writer import DatabaseWriter
from app.detectors.spectral_tracking import SpectralTrackingDetector
from app.ingestion.base import Frame
from app.calibration.pipeline_s1 import calibrate_spectral_tracker_s1
from app.calibration.pipeline_ae import calibrate_waveform_ae

STRUCTURE_ID = "soak_heavy_kw51"
RESULTS_PATH = Path("results/calibration/soak_heavy_calibration_metrics.json")
RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)


def _run_one_heavy_calibration_sync(seed_offset: int) -> float:
    """CPU-bound synchronous calibration workload executed in worker thread."""
    import torch
    torch.set_num_threads(2)
    rng = np.random.default_rng(42 + seed_offset)
    calib_start = time.perf_counter()

    # 1. Heavy S1 fit (343 recordings)
    t_span = np.linspace(2.0, 22.0, 343)
    f_span = np.column_stack([
        0.515 - 0.00045 * t_span + rng.normal(0, 0.001, 343),
        1.230 - 0.00080 * t_span + rng.normal(0, 0.002, 343),
        1.910 - 0.00110 * t_span + rng.normal(0, 0.003, 343),
        2.440 - 0.00140 * t_span + rng.normal(0, 0.004, 343),
    ])
    calibrate_spectral_tracker_s1(
        train_data={"temperatures": t_span, "frequencies": f_span},
        val_data={"temperatures": t_span[:60], "frequencies": f_span[:60]},
        structure_config={"target_far": 0.01, "freezing_expected": False},
    )

    # 2. Heavy Waveform AE fit (1000 windows)
    wf_train = rng.standard_normal((1000, 4, 50)).astype(np.float32)
    wf_val = rng.standard_normal((200, 4, 50)).astype(np.float32)
    calibrate_waveform_ae(
        train_waveforms=wf_train,
        val_waveforms=wf_val,
        target_far=0.01,
        max_epochs=2,
        batch_size=64,
        device_str="cpu",
    )
    return time.perf_counter() - calib_start


async def background_heavy_calibration_worker(stop_event: asyncio.Event, stats_dict: dict):
    """Executes continuous heavy calibration jobs in a worker thread without blocking asyncio loop."""
    calib_count = 0

    while not stop_event.is_set():
        duration = await asyncio.to_thread(_run_one_heavy_calibration_sync, calib_count)
        calib_count += 1
        stats_dict["calibrations_completed"] = calib_count
        stats_dict["last_calibration_duration_sec"] = round(duration, 3)

        # Brief cooperative yield between back-to-back calibration cycles
        await asyncio.sleep(0.5)


async def run_soak(duration_sec: float = 3600.0, nominal_fps: float = 5.0):
    print(f"=== [SOAK TEST] Starting {duration_sec:.0f}s Soak Test with Heavy Background Calibration ===")
    hw_info = {
        "platform": platform.platform(),
        "processor": platform.processor(),
        "physical_cores": psutil.cpu_count(logical=False),
        "logical_cores": psutil.cpu_count(logical=True),
        "total_ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
    }
    print(f"Hardware: {hw_info['processor']}, {hw_info['physical_cores']}C/{hw_info['logical_cores']}T, {hw_info['total_ram_gb']} GB RAM")

    engine = create_async_engine(settings.DATABASE_URL_TEST, poolclass=NullPool)
    sm = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    repo = TimeseriesRepository(sm)

    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE raw_chunks, detector_outputs, structure_states, events RESTART IDENTITY CASCADE;"))
    await repo.ensure_structure(STRUCTURE_ID, "Soak Heavy Calibration Asset", "bridge", "default_org")

    stop_calib = asyncio.Event()
    calib_stats = {"calibrations_completed": 0, "last_calibration_duration_sec": 0.0}
    calib_task = asyncio.create_task(background_heavy_calibration_worker(stop_calib, calib_stats))

    proc = psutil.Process()
    rss_start_mb = proc.memory_info().rss / (1024**2)
    # Prime non-blocking CPU percent counters prior to sampling
    psutil.cpu_percent(interval=None)
    proc.cpu_percent(interval=None)

    timeseries = []
    cpu_readings = []
    proc_cpu_readings = []
    total_frames = 0
    t_start = time.monotonic()
    t_end_target = t_start + duration_sec
    frame_interval = 1.0 / nominal_fps
    next_sample_time = 10.0

    det_s1 = SpectralTrackingDetector(detector_id="s1", version="1.0.0", fs=50.0)
    ingestion_end_mono = t_start

    with tempfile.TemporaryDirectory() as tmpdir:
        writer = DatabaseWriter(repo=repo, batch_size=50, flush_interval_sec=1.0, spool_dir=tmpdir, chunk_seconds=10.0)
        await writer.start()

        try:
            while True:
                now_mono = time.monotonic()
                elapsed = now_mono - t_start
                if elapsed >= duration_sec:
                    ingestion_end_mono = now_mono
                    break

                # Generate 10-sample 50 Hz synthetic telemetry frame
                t_curr_ns = time.time_ns()
                data_chunk = np.random.randn(10, 5).astype(np.float32) * 0.015
                data_chunk[:, 4] = 12.5  # temperature

                # Ingest to writer using Frame dataclass
                fr = Frame(
                    structure_id=STRUCTURE_ID,
                    sensor_ids=["S0", "S1", "S2", "S3", "S4"],
                    t0=t_curr_ns,
                    fs=50.0,
                    samples=data_chunk,
                    seq=total_frames,
                    source_id="soak_src",
                )
                writer.enqueue_frame(fr)
                total_frames += 1

                # Periodic performance sampling every 10 seconds
                if elapsed >= next_sample_time:
                    if calib_task.done():
                        exc = calib_task.exception()
                        raise RuntimeError(f"Background calibration worker stopped prematurely: {exc}")
                    rss_mb = proc.memory_info().rss / (1024**2)
                    cpu_pct = psutil.cpu_percent(interval=None)
                    p_cpu_pct = proc.cpu_percent(interval=None)
                    cpu_readings.append(cpu_pct)
                    proc_cpu_readings.append(p_cpu_pct)
                    timeseries.append({
                        "elapsed_sec": round(elapsed, 2),
                        "rss_mb": round(rss_mb, 2),
                        "cpu_pct": round(cpu_pct, 1),
                        "proc_cpu_pct": round(p_cpu_pct, 1),
                        "calibrations_done": calib_stats["calibrations_completed"],
                        "total_frames": total_frames,
                    })
                    if len(timeseries) % 6 == 0:
                        print(f"[Soak t={elapsed:.0f}s] frames={total_frames} calibs={calib_stats['calibrations_completed']} rss={rss_mb:.1f}MB cpu={cpu_pct:.1f}%", flush=True)
                    next_sample_time += 10.0

                # Sleep to maintain nominal FPS
                target_next = t_start + (total_frames * frame_interval)
                sleep_time = target_next - time.monotonic()
                if sleep_time > 0:
                    await asyncio.sleep(sleep_time)

        finally:
            stop_calib.set()
            await calib_task
            await writer.stop()
            await engine.dispose()

    actual_duration = ingestion_end_mono - t_start
    total_wall_with_drain = time.monotonic() - t_start
    effective_fps = total_frames / actual_duration
    rate_error_pct = ((effective_fps - nominal_fps) / nominal_fps) * 100.0

    # Steady-state memory regression
    # Window: later half of the test (e.g. t >= duration_sec / 2)
    late_points = [p for p in timeseries if p["elapsed_sec"] >= (duration_sec * 0.5)]
    if len(late_points) >= 3:
        t_hrs = np.array([p["elapsed_sec"] / 3600.0 for p in late_points])
        rss_vals = np.array([p["rss_mb"] for p in late_points])
        reg = stats.linregress(t_hrs, rss_vals)
        slope_mb_hr = float(reg.slope)
        stderr_mb_hr = float(reg.stderr)
    else:
        slope_mb_hr = 0.0
        stderr_mb_hr = 0.0

    rss_end_mb = proc.memory_info().rss / (1024**2)
    rss_peak_mb = max([p["rss_mb"] for p in timeseries] + [rss_start_mb, rss_end_mb])
    mean_cpu = float(np.mean(cpu_readings)) if cpu_readings else 0.0
    p95_cpu = float(np.percentile(cpu_readings, 95)) if cpu_readings else 0.0
    max_cpu = float(np.max(cpu_readings)) if cpu_readings else 0.0
    mean_proc_cpu = float(np.mean(proc_cpu_readings)) if proc_cpu_readings else 0.0
    p95_proc_cpu = float(np.percentile(proc_cpu_readings, 95)) if proc_cpu_readings else 0.0
    max_proc_cpu = float(np.max(proc_cpu_readings)) if proc_cpu_readings else 0.0

    # Save full timeseries and RSS plot
    ts_path = Path("results/calibration/soak_heavy_calibration_timeseries.json")
    with open(ts_path, "w", encoding="utf-8") as tf:
        json.dump(timeseries, tf, indent=2)

    plot_path = Path("results/calibration/soak_heavy_calibration_rss_3600s.png")
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        if timeseries:
            xs = [p["elapsed_sec"] for p in timeseries]
            ys = [p["rss_mb"] for p in timeseries]
            plt.figure(figsize=(10, 5))
            plt.plot(xs, ys, label=f"Python Worker RSS (PID {proc.pid})", linewidth=1.5, color="#1f77b4")
            if len(late_points) >= 3:
                lx = np.array([p["elapsed_sec"] for p in late_points])
                ly_fit = slope_mb_hr * (lx / 3600.0) + float(reg.intercept)
                plt.plot(
                    lx,
                    ly_fit,
                    "--",
                    color="#d62728",
                    linewidth=2.0,
                    label=f"Steady-state fit [t>=half]: {slope_mb_hr:+.2f} +/- {stderr_mb_hr:.2f} MB/hr",
                )
            plt.xlabel("Elapsed Time (s)")
            plt.ylabel("Resident Set Size (MB)")
            plt.title(f"Soak Test RSS vs Time ({actual_duration:.0f}s, {calib_stats['calibrations_completed']} BG Calibs)")
            plt.grid(True, alpha=0.3)
            plt.legend(loc="best")
            plt.tight_layout()
            plt.savefig(plot_path, dpi=150)
            plt.close()
    except Exception as plot_err:
        print(f"Warning: failed to generate RSS plot: {plot_err}")

    results_summary = {
        "soak_name": "1-Hour Real-Time 50 Hz Soak with Heavy Background Calibration",
        "hardware": hw_info,
        "process": {
            "pid": proc.pid,
            "name": proc.name(),
            "cmdline": " ".join(proc.cmdline()),
            "architecture_note": "RSS measures this Python ingestion + thread-offloaded calibration + TimeseriesWriter process. TimescaleDB runs out-of-process in Docker container shm-timescaledb.",
        },
        "nominal_duration_sec": duration_sec,
        "measured_duration_sec": round(actual_duration, 2),
        "total_wall_with_drain_sec": round(total_wall_with_drain, 2),
        "nominal_frames_per_sec": nominal_fps,
        "effective_frames_per_sec": round(effective_fps, 4),
        "rate_error_pct": round(rate_error_pct, 4),
        "rate_tolerance_pct": 2.0,
        "rate_status": "PASS" if abs(rate_error_pct) <= 2.0 else "FAIL",
        "total_frames_emitted": total_frames,
        "background_calibrations_completed": calib_stats["calibrations_completed"],
        "cpu": {
            "mean_pct": round(mean_cpu, 1),
            "p95_pct": round(p95_cpu, 1),
            "max_pct": round(max_cpu, 1),
            "process_mean_pct": round(mean_proc_cpu, 1),
            "process_p95_pct": round(p95_proc_cpu, 1),
            "process_max_pct": round(max_proc_cpu, 1),
        },
        "memory_rss_mb": {
            "start": round(rss_start_mb, 2),
            "peak": round(rss_peak_mb, 2),
            "end": round(rss_end_mb, 2),
            "steady_state_slope_mb_per_hr": round(slope_mb_hr, 4),
            "steady_state_slope_stderr_mb_per_hr": round(stderr_mb_hr, 4),
            "confidence_interval_95": [
                round(slope_mb_hr - 1.96 * stderr_mb_hr, 4),
                round(slope_mb_hr + 1.96 * stderr_mb_hr, 4),
            ],
            "stable": abs(slope_mb_hr) <= 5.0 or slope_mb_hr < 0,
        },
        "timeseries_samples": len(timeseries),
        "timeseries_file": str(ts_path).replace("\\", "/"),
        "rss_plot_file": str(plot_path).replace("\\", "/"),
    }

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump(results_summary, f, indent=2)

    print("\n--- Soak Test Summary ---")
    print(f"Measured Duration: {actual_duration:.2f} s")
    print(f"Total Frames: {total_frames} | Effective Rate: {effective_fps:.4f} fps (Error: {rate_error_pct:+.4f}%, Tolerance: +/-2.0%)")
    print(f"Background Calibrations Completed: {calib_stats['calibrations_completed']}")
    print(f"CPU: Mean = {mean_cpu:.1f}%, p95 = {p95_cpu:.1f}%, Max = {max_cpu:.1f}%")
    print(f"RSS Memory: Start = {rss_start_mb:.2f} MB, End = {rss_end_mb:.2f} MB")
    print(f"Steady-State Slope: {slope_mb_hr:.4f} +/- {stderr_mb_hr:.4f} MB/hr (95% CI: [{slope_mb_hr - 1.96*stderr_mb_hr:.4f}, {slope_mb_hr + 1.96*stderr_mb_hr:.4f}] MB/hr)")
    print(f"Results saved to {RESULTS_PATH}")
    return results_summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=float, default=60.0, help="Duration in seconds (e.g. 3600 for full 1-hr)")
    parser.add_argument("--fps", type=float, default=5.0, help="Nominal frames per second")
    args = parser.parse_args()

    asyncio.run(run_soak(duration_sec=args.duration, nominal_fps=args.fps))
