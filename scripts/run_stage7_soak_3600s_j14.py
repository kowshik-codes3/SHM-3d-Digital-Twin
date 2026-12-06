"""Stage 7 J14: 1-Hour (3,600s) Real-Time Flapping Storm + Slow SMTP Outbox Soak Test.

Simulates 10 structures flapping concurrently at nominal 10 events/s while a decoupled
NotificationWorker delivers outbound emails to a slow local SMTP server (0.20s/message).
Measures:
- Notification latency (p50, p95, max) from enqueue to SENT
- Outbox queue depth over time
- Effective ingestion rate vs nominal (proving slow SMTP does NOT block ingestion)
- Process CPU % and RSS MB every 15s + steady-state RSS slope (t >= 600s)
Generates results/alerts/stage7_soak_3600s_j14.json and stage7_soak_3600s_j14.png.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
from pathlib import Path
import platform
import socket
import sys
import threading
import time
from typing import Any, Dict, List

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import psutil
from scipy import stats
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.policy import AlertCandidateEvent
from app.alerts.service import AlertService
from app.core.config import settings
from app.db.models import Alert, ChannelConfig, Contact, NotificationJob, NotificationRule, Structure
from app.notifications.channels.email_smtp import SMTPEmailChannel
from app.notifications.worker import NotificationWorker

TEST_DB_URL = os.environ.get("DATABASE_URL_TEST") or settings.DATABASE_URL_TEST
if not TEST_DB_URL.split("/")[-1].split("?")[0].endswith("_test"):
    raise RuntimeError(f"Refusing to run soak on non-test DB: {TEST_DB_URL}")

OUT_DIR = REPO_ROOT / "results" / "alerts"
OUT_DIR.mkdir(parents=True, exist_ok=True)


class _SlowMockSMTP:
    def __init__(self, delay_sec: float = 0.20) -> None:
        self.delay_sec = delay_sec
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            self.port = int(s.getsockname()[1])
        self.delivered = 0
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self._sock.listen(64)
        self._sock.settimeout(0.25)
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(3.0)
            conn.sendall(b"220 localhost SlowSMTP\r\n")
            buf = b""
            in_data = False
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    if in_data:
                        if line == b".":
                            in_data = False
                            if self.delay_sec > 0:
                                time.sleep(self.delay_sec)
                            with self._lock:
                                self.delivered += 1
                            conn.sendall(b"250 OK\r\n")
                    else:
                        up = line.decode("ascii", errors="ignore").upper()
                        if up.startswith("EHLO") or up.startswith("HELO"):
                            conn.sendall(b"250-localhost\r\n250 OK\r\n")
                        elif up.startswith("DATA"):
                            in_data = True
                            conn.sendall(b"354 End data\r\n")
                        elif up.startswith("QUIT"):
                            conn.sendall(b"221 Bye\r\n")
                            return
                        else:
                            conn.sendall(b"250 OK\r\n")
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


async def run_soak(duration_sec: int = 3600, smtp_delay_sec: float = 0.20) -> Dict[str, Any]:
    os.environ["DATABASE_URL"] = TEST_DB_URL
    os.environ["ENVIRONMENT"] = "test"
    settings.DATABASE_URL = TEST_DB_URL
    settings.ENVIRONMENT = "test"

    engine = create_async_engine(TEST_DB_URL, pool_size=15, max_overflow=10)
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
                "VALUES ('default_org', 'Default Organization', 'UTC', 7, 0) "
                "ON CONFLICT (id) DO NOTHING;"
            )
        )

    num_structures = 10
    struct_ids = [f"soak_flap_{i:02d}" for i in range(num_structures)]
    async with sm() as session:
        c = Contact(org_id="default_org", name="Soak OnCall", role="OPERATOR", email="soak-ops@example.org", is_active=True)
        ch = ChannelConfig(
            org_id="default_org",
            name="Slow Soak SMTP",
            channel_type="MAILPIT",
            endpoint_or_host="127.0.0.1",
            is_test_sink=True,
            enabled=True,
        )
        session.add_all([c, ch])
        await session.flush()
        for sid in struct_ids:
            session.add(Structure(structure_id=sid, org_id="default_org", name=f"Flap Bridge {sid}", structure_type="bridge", lifecycle_state="LIVE"))
            await session.flush()
            session.add(
                NotificationRule(
                    org_id="default_org",
                    structure_id=sid,
                    alert_class="STRUCTURAL",
                    min_severity="INFO",
                    recipient_contact_ids=[c.id],
                    channel_config_ids=[ch.id],
                    cooldown_seconds=1800,
                    reminder_interval_seconds=1800,
                    escalation_delay_seconds=3600,
                    enabled=True,
                )
            )
        await session.commit()

    smtp = _SlowMockSMTP(delay_sec=smtp_delay_sec)
    smtp.start()

    svc = AlertService()
    worker = NotificationWorker(
        sm,
        email_channel=SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=smtp.port, use_tls=False),
        max_concurrency=4,
    )

    proc = psutil.Process()
    proc.cpu_percent(interval=None)
    samples: List[Dict[str, Any]] = []
    ingested_total = 0
    stop_flag = False
    nominal_eps = 10.0  # 10 structures x 1 event/s

    async def _worker_task() -> None:
        while not stop_flag:
            try:
                await worker.process_once(run_timers=True, batch_limit=50)
            except Exception:
                pass
            await asyncio.sleep(0.25)

    async def _ingest_task() -> None:
        nonlocal ingested_total
        tick = 0
        start_t = time.perf_counter()
        while (time.perf_counter() - start_t) < duration_sec:
            cycle_start = time.perf_counter()
            now_dt = datetime.datetime.now(datetime.timezone.utc)
            for idx, sid in enumerate(struct_ids):
                phase = (tick + idx) % 6
                state = "WARNING" if phase in (0, 1) else ("CRITICAL" if phase == 2 else "NORMAL")
                async with sm() as s:
                    await svc.ingest_event(
                        s,
                        AlertCandidateEvent(
                            structure_id=sid,
                            structure_name=f"Flap Bridge {sid}",
                            lifecycle_state="LIVE",
                            detector_state=state,
                            detector_id=f"det_flap_{(tick // 20) % 4}",
                            timestamp=now_dt,
                            affected_items=[f"Mode_{(idx % 4) + 1}"],
                            summary=f"Soak flapping tick {tick} state {state}",
                            source_mode="live",
                        ),
                    )
                    await s.commit()
                ingested_total += 1
            tick += 1
            elapsed_cycle = time.perf_counter() - cycle_start
            await asyncio.sleep(max(0.0, 1.0 - elapsed_cycle))

    async def _monitor_task() -> None:
        start_t = time.perf_counter()
        prev_ing = 0
        prev_t = start_t
        while not stop_flag:
            await asyncio.sleep(15.0 if duration_sec >= 60 else 2.0)
            now_t = time.perf_counter()
            el = now_t - start_t
            dt = max(1e-3, now_t - prev_t)
            cur_ing = ingested_total
            eps = (cur_ing - prev_ing) / dt
            prev_ing = cur_ing
            prev_t = now_t
            async with sm() as ms:
                q_depth = int((await ms.execute(select(func.count(NotificationJob.id)).where(NotificationJob.status.in_(("QUEUED", "SENDING", "FAILED"))))).scalar() or 0)
                sent_cnt = int((await ms.execute(select(func.count(NotificationJob.id)).where(NotificationJob.status == "SENT", NotificationJob.channel_type != "IN_APP"))).scalar() or 0)
            rss_mb = proc.memory_info().rss / (1024**2)
            cpu_pct = proc.cpu_percent(interval=None)
            row = {
                "elapsed_sec": round(el, 1),
                "ingested_total": cur_ing,
                "effective_eps": round(eps, 2),
                "outbox_queue_depth": q_depth,
                "ext_sent_total": sent_cnt,
                "rss_mb": round(rss_mb, 2),
                "cpu_pct": round(cpu_pct, 1),
            }
            samples.append(row)
            print(f"[J14_SOAK t={el:6.1f}s] eps={eps:.2f}/{nominal_eps:.1f} q_depth={q_depth} ext_sent={sent_cnt} rss={rss_mb:.1f}MB cpu={cpu_pct:.1f}%", flush=True)

    start_wall = time.perf_counter()
    wt = asyncio.create_task(_worker_task())
    mt = asyncio.create_task(_monitor_task())
    try:
        await _ingest_task()
        stop_flag = True
        await asyncio.gather(wt, mt, return_exceptions=True)
        # Final drain of remaining queued jobs
        for _ in range(30):
            res = await worker.process_once(run_timers=False, batch_limit=50)
            if res["claimed"] == 0:
                break
            await asyncio.sleep(0.2)
    finally:
        smtp.stop()

    total_wall = time.perf_counter() - start_wall

    # Compute final measured notification latency (sent_at - created_at) & RSS slope
    async with sm() as vs:
        sent_jobs = (
            await vs.execute(
                select(NotificationJob.created_at, NotificationJob.sent_at).where(
                    NotificationJob.channel_type != "IN_APP",
                    NotificationJob.status == "SENT",
                    NotificationJob.sent_at.is_not(None),
                )
            )
        ).all()
        latencies = [max(0.0, (r.sent_at - r.created_at).total_seconds()) for r in sent_jobs]
        total_alerts = int((await vs.execute(select(func.count(Alert.id)))).scalar() or 0)
        ext_jobs_total = int((await vs.execute(select(func.count(NotificationJob.id)).where(NotificationJob.channel_type != "IN_APP"))).scalar() or 0)
        dead_total = int((await vs.execute(select(func.count(NotificationJob.id)).where(NotificationJob.status == "DEAD"))).scalar() or 0)
        end_q = int((await vs.execute(select(func.count(NotificationJob.id)).where(NotificationJob.status.in_(("QUEUED", "SENDING", "FAILED"))))).scalar() or 0)

    steady = [s for s in samples if s["elapsed_sec"] >= 600.0]
    if len(steady) >= 2:
        slope_res = stats.linregress([s["elapsed_sec"] for s in steady], [s["rss_mb"] for s in steady])
        rss_slope_mb_per_hr = float(slope_res.slope * 3600.0)
    elif len(samples) >= 2:
        slope_res = stats.linregress([s["elapsed_sec"] for s in samples], [s["rss_mb"] for s in samples])
        rss_slope_mb_per_hr = float(slope_res.slope * 3600.0)
    else:
        rss_slope_mb_per_hr = 0.0

    # Generate diagnostic plot (RSS, Queue Depth, Throughput)
    if samples:
        ts_arr = [s["elapsed_sec"] / 60.0 for s in samples]
        fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10, 6), sharex=True)
        ax1.plot(ts_arr, [s["rss_mb"] for s in samples], color="#0066cc", label="Process RSS (MB)")
        ax1.set_ylabel("RSS (MB)")
        ax1.set_title(f"Stage 7 1-Hour Flapping Storm Soak (duration={duration_sec}s, slow_smtp={smtp_delay_sec}s)")
        ax1.grid(True, alpha=0.3)
        ax1.legend(loc="upper left")

        ax2.plot(ts_arr, [s["outbox_queue_depth"] for s in samples], color="#cc4400", label="Outbox Queue Depth")
        ax2.set_xlabel("Elapsed Time (minutes)")
        ax2.set_ylabel("Queued Jobs")
        ax2.grid(True, alpha=0.3)
        ax2.legend(loc="upper left")
        plt.tight_layout()
        fig.savefig(OUT_DIR / "stage7_soak_3600s_j14.png", dpi=150)
        plt.close(fig)

    summary = {
        "hardware": {
            "platform": platform.platform(),
            "cpu_count_logical": psutil.cpu_count(logical=True),
            "ram_gb": round(psutil.virtual_memory().total / (1024**3), 2),
        },
        "duration_sec_target": duration_sec,
        "duration_sec_measured": round(total_wall, 2),
        "structures_flapping": num_structures,
        "smtp_delay_sec": smtp_delay_sec,
        "events_ingested_total": ingested_total,
        "nominal_events_per_sec": nominal_eps,
        "effective_events_per_sec": round(ingested_total / max(1e-3, total_wall), 2),
        "alerts_total": total_alerts,
        "external_jobs_total": ext_jobs_total,
        "smtp_delivered_count": smtp.delivered,
        "dead_jobs_total": dead_total,
        "end_queue_depth": end_q,
        "max_queue_depth": max((s["outbox_queue_depth"] for s in samples), default=0),
        "notification_latency_sec": {
            "count": len(latencies),
            "p50": round(float(np.percentile(latencies, 50)), 3) if latencies else 0.0,
            "p95": round(float(np.percentile(latencies, 95)), 3) if latencies else 0.0,
            "max": round(float(np.max(latencies)), 3) if latencies else 0.0,
        },
        "rss_mb_start": samples[0]["rss_mb"] if samples else 0.0,
        "rss_mb_end": samples[-1]["rss_mb"] if samples else 0.0,
        "rss_slope_mb_per_hr": round(rss_slope_mb_per_hr, 2),
        "cpu_pct_mean": round(float(np.mean([s["cpu_pct"] for s in samples])), 2) if samples else 0.0,
        "samples": samples,
    }
    (OUT_DIR / "stage7_soak_3600s_j14.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    await engine.dispose()
    print(json.dumps({k: v for k, v in summary.items() if k != "samples"}, indent=2))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=int, default=3600)
    parser.add_argument("--smtp-delay", type=float, default=0.20)
    args = parser.parse_args()
    asyncio.run(run_soak(duration_sec=args.duration, smtp_delay_sec=args.smtp_delay))
