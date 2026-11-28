"""Waveform Autoencoder Calibration and Benchmarking Pipeline.

Trains a lightweight 1D Conv / MLP autoencoder for transient anomaly detection,
calibrates reconstruction error threshold on validation block, and benchmarks latency.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset

logger = logging = __import__("logging").getLogger("SHM.CalibrationAE")


class LightweightWaveformAE(nn.Module):
    """Compact 1D Convolutional Autoencoder for 1.0-second vibration windows."""

    def __init__(self, in_channels: int = 4, seq_len: int = 50) -> None:
        super().__init__()
        self.encoder = nn.Sequential(
            nn.Conv1d(in_channels, 16, kernel_size=5, stride=2, padding=2),
            nn.GELU(),
            nn.Conv1d(16, 8, kernel_size=3, stride=2, padding=1),
            nn.GELU(),
        )
        # Latent size roughly seq_len // 4
        self.decoder = nn.Sequential(
            nn.ConvTranspose1d(8, 16, kernel_size=4, stride=2, padding=1),
            nn.GELU(),
            nn.ConvTranspose1d(16, in_channels, kernel_size=4, stride=2, padding=1),
        )
        self.seq_len = seq_len

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x shape: (B, C, L)
        z = self.encoder(x)
        out = self.decoder(z)
        # Match target length
        if out.shape[-1] != self.seq_len:
            out = torch.nn.functional.interpolate(out, size=self.seq_len, mode="linear")
        return out


def calibrate_waveform_ae(
    train_waveforms: np.ndarray,  # shape (N_train, channels, seq_len)
    val_waveforms: np.ndarray,    # shape (N_val, channels, seq_len)
    target_far: float = 0.01,
    max_epochs: int = 5,
    batch_size: int = 32,
    device_str: str = "cpu",
) -> Dict[str, Any]:
    """Train waveform AE and benchmark execution on validation windows."""
    start_time = time.perf_counter()
    device = torch.device(device_str if torch.cuda.is_available() and device_str == "cuda" else "cpu")

    # 1. Standardization freeze
    mean = float(np.mean(train_waveforms))
    std = float(np.std(train_waveforms)) or 1.0

    X_train = torch.tensor((train_waveforms - mean) / std, dtype=torch.float32)
    X_val = torch.tensor((val_waveforms - mean) / std, dtype=torch.float32)

    in_channels = X_train.shape[1]
    seq_len = X_train.shape[2]

    model = LightweightWaveformAE(in_channels=in_channels, seq_len=seq_len).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-4)
    criterion = nn.MSELoss()

    dataset = TensorDataset(X_train)
    loader = DataLoader(dataset, batch_size=batch_size, shuffle=True)

    # 2. Training loop with strict resource cap
    t_train_start = time.perf_counter()
    model.train()
    for epoch in range(max_epochs):
        for (batch_x,) in loader:
            batch_x = batch_x.to(device)
            optimizer.zero_grad()
            recon = model(batch_x)
            loss = criterion(recon, batch_x)
            loss.backward()
            optimizer.step()
    train_duration = time.perf_counter() - t_train_start

    # 3. Validation reconstruction threshold
    model.eval()
    with torch.no_grad():
        val_x = X_val.to(device)
        val_recon = model(val_x)
        # Per-sample MSE
        val_errors = torch.mean((val_recon - val_x) ** 2, dim=(1, 2)).cpu().numpy()

    pct = (1.0 - target_far) * 100.0
    tau_ae = float(np.percentile(val_errors, pct))
    val_far = float(np.mean(val_errors > tau_ae))

    # 4. Latency benchmark on hardware
    benchmark_iters = min(100, len(val_waveforms))
    benchmark_tensor = X_val[:1].to(device)
    latencies = []
    with torch.no_grad():
        for _ in range(benchmark_iters):
            t0 = time.perf_counter()
            _ = model(benchmark_tensor)
            latencies.append((time.perf_counter() - t0) * 1000.0)  # ms

    p50_latency = float(np.median(latencies))
    p95_latency = float(np.percentile(latencies, 95))

    total_duration = time.perf_counter() - start_time

    return {
        "detector_id": "waveform_ae",
        "standardization": {"mean": mean, "std": std},
        "operating_threshold": round(tau_ae, 5),
        "target_far": target_far,
        "val_far": round(val_far, 4),
        "benchmark": {
            "device": str(device),
            "iterations": benchmark_iters,
            "latency_p50_ms": round(p50_latency, 3),
            "latency_p95_ms": round(p95_latency, 3),
            "training_time_sec": round(train_duration, 3),
        },
        "model_state_dict": model.state_dict(),
        "total_calibration_time_sec": round(total_duration, 4),
    }
