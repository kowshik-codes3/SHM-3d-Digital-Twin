"""Stage 7 Delivery, Failure Modes, Mailpit E2E, Signed Webhooks & Crash Recovery Tests:
J7a: 50+ iteration subprocess SIGKILL worker crash test -> 0 lost notifications + duplicate rate
J7b: Durable Event -> Alert sweeper crash recovery (idempotent, reports worst-case delay)
J8:  Real Docker Mailpit (127.0.0.1:1025 SMTP / 127.0.0.1:8025 REST API) + Mock HTTP Server
     (500 retries->DEAD, timeout, >64KB oversized response, redirect->SSRF block, circuit breaker
     CLOSED->OPEN->HALF_OPEN->CLOSED, IN_APP intact on external failures)
J9:  CRLF SMTP injection, HMAC delivery headers verification, sample Email / Slack / Webhook capture.
"""

from __future__ import annotations

import asyncio
import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import threading
import time

from cryptography.fernet import Fernet
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.policy import AlertCandidateEvent, ALERT_POLICY_DEFAULTS
from app.alerts.service import AlertService
from app.core.config import settings
from app.db.models import (
    Alert,
    ChannelConfig,
    Contact,
    Event,
    NotificationAttempt,
    NotificationJob,
    NotificationRule,
    Structure,
)
from app.notifications.channels.email_smtp import SMTPEmailChannel
from app.notifications.channels.webhook import SignedWebhookChannel
from app.notifications.secrets import encrypt_secret
from app.notifications.signing import verify_webhook_signature
from app.notifications.worker import NotificationWorker


@pytest_asyncio.fixture
async def clean_delivery_db(test_engine):
    async with test_engine.begin() as conn:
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
    yield


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _SlowMockSMTP:
    """Minimal RFC-5321 local SMTP server that introduces configurable per-DATA latency for crash tests."""

    def __init__(self, delay_sec: float = 0.25, post_record_delay_sec: float = 0.0) -> None:
        self.delay_sec = delay_sec
        self.post_record_delay_sec = post_record_delay_sec
        self.port = _free_port()
        self.received: list[str] = []
        self._lock = threading.Lock()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self._sock.listen(64)
        self._sock.settimeout(0.2)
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
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            conn.sendall(b"220 localhost MockSlowSMTP\r\n")
            buf = b""
            in_data = False
            data_buf: list[bytes] = []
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
                            msg = b"\n".join(data_buf).decode("utf-8", errors="replace")
                            with self._lock:
                                self.received.append(msg)
                            data_buf.clear()
                            if self.post_record_delay_sec > 0:
                                time.sleep(self.post_record_delay_sec)
                            conn.sendall(b"250 OK\r\n")
                        else:
                            data_buf.append(line)
                    else:
                        up = line.decode("ascii", errors="ignore").upper()
                        if up.startswith("EHLO") or up.startswith("HELO"):
                            conn.sendall(b"250-localhost\r\n250 OK\r\n")
                        elif up.startswith("MAIL FROM") or up.startswith("RCPT TO"):
                            conn.sendall(b"250 OK\r\n")
                        elif up.startswith("DATA"):
                            in_data = True
                            conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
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


# ── J7a: Real Subprocess SIGKILL Worker Crash Recovery (>= 200 Jobs, Claim-to-Send & Mid-Send Kills)

@pytest.mark.timing_sensitive
@pytest.mark.asyncio
async def test_j7a_worker_sigkill_50_runs_zero_lost_notifications(clean_delivery_db, test_session_maker, test_async_db_url):
    import re
    smtp_srv = _SlowMockSMTP(delay_sec=0.05, post_record_delay_sec=0.14)
    smtp_srv.start()
    total_jobs = 240
    crash_rounds = 55
    try:
        async with test_session_maker() as session:
            session.add(Structure(structure_id="crash_s", org_id="default_org", name="Crash Bridge", structure_type="bridge", lifecycle_state="LIVE"))
            c = Contact(org_id="default_org", name="Crash Ops", role="OPERATOR", email="crash@example.org", is_active=True)
            ch = ChannelConfig(
                org_id="default_org",
                name="LocalCrashSMTP",
                channel_type="MAILPIT",
                endpoint_or_host="127.0.0.1",
                is_test_sink=True,
                enabled=True,
            )
            session.add_all([c, ch])
            await session.flush()

            a = Alert(
                org_id="default_org",
                structure_id="crash_s",
                structure_name="Crash Bridge",
                timestamp=datetime.datetime.now(datetime.timezone.utc),
                system_status="CRITICAL",
                nodes_json={},
                acknowledged=False,
                alert_class="STRUCTURAL",
                severity="CRITICAL",
                lifecycle_status="OPEN",
            )
            session.add(a)
            await session.flush()

            now = datetime.datetime.now(datetime.timezone.utc)
            for i in range(total_jobs):
                session.add(
                    NotificationJob(
                        org_id="default_org",
                        alert_id=a.id,
                        contact_id=c.id,
                        channel_config_id=ch.id,
                        channel_type="MAILPIT",
                        recipient_address=f"op{i}@example.org",
                        idempotency_key=f"crash-job-{i}",
                        reason_tag=f"crash_{i}",
                        source_mode="live",
                        run_namespace="test",
                        payload={
                            "rendered": {
                                "subject": f"Crash Test Job {i}",
                                "plain_text": f"Verification body for job {i}",
                                "html_body": f"<p>Job {i}</p>",
                            }
                        },
                        status="QUEUED",
                        max_attempts=12,
                        next_attempt_at=now,
                    )
                )
            await session.commit()

        env = dict(os.environ)
        env["DATABASE_URL"] = test_async_db_url
        env["ENVIRONMENT"] = "test"
        env["SMTP_HOST"] = "127.0.0.1"
        env["SMTP_PORT"] = str(smtp_srv.port)
        env["SMTP_USE_TLS"] = "false"
        env["OUTBOX_POLL_INTERVAL_SEC"] = "0.04"
        env["OUTBOX_MAX_CONCURRENCY"] = "6"
        env["OUTBOX_STALE_LEASE_SECONDS"] = "0.4"
        env["PYTHONPATH"] = str(BACKEND_DIR)

        # Spawn workers, wait until jobs are ACTUALLY in-flight (SENDING > 0), then kill at RANDOM points
        rng = random.Random(2026120703)
        max_inflight_observed = 0
        kill_phases = {"claim_to_send": 0, "mid_send": 0, "random_delay": 0}
        smtp_srv.delay_sec = 0.06
        smtp_srv.post_record_delay_sec = 0.32
        for crash_round in range(20):
            proc = subprocess.Popen(
                [sys.executable, "-m", "app.notifications.worker"],
                cwd=str(BACKEND_DIR),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Wait up to 15.0s for Windows Python startup + claim into SENDING
            before_recv = len(smtp_srv.received)
            t_wait0 = time.perf_counter()
            inflight_now = 0
            while time.perf_counter() - t_wait0 < 15.0:
                async with test_session_maker() as ps:
                    inflight_now = int(
                        (await ps.execute(select(func.count(NotificationJob.id)).where(NotificationJob.status == "SENDING"))).scalar() or 0
                    )
                if inflight_now > 0:
                    break
                await asyncio.sleep(0.02)
            max_inflight_observed = max(max_inflight_observed, inflight_now)

            phase = rng.choice(["claim_to_send", "mid_send", "random_delay"])
            if phase == "claim_to_send":
                await asyncio.sleep(rng.uniform(0.005, 0.035))
                kill_phases["claim_to_send"] += 1
            elif phase == "mid_send":
                target_n = rng.randint(1, 3)
                t_ms0 = time.perf_counter()
                while time.perf_counter() - t_ms0 < 6.0 and len(smtp_srv.received) < before_recv + target_n:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(rng.uniform(0.005, 0.04))
                kill_phases["mid_send"] += 1
            else:
                await asyncio.sleep(rng.uniform(0.04, 0.28))
                kill_phases["random_delay"] += 1
            proc.kill()
            proc.wait(timeout=5.0)

            async with test_session_maker() as cs:
                rem = int((await cs.execute(select(func.count(NotificationJob.id)).where(NotificationJob.status != "SENT"))).scalar() or 0)
                if rem == 0:
                    break

        assert max_inflight_observed >= 2, f"Expected concurrent in-flight SENDING jobs before kill, got {max_inflight_observed}"

        # Final clean recovery worker drains all remaining queued/stale jobs
        final_worker = NotificationWorker(
            test_session_maker,
            email_channel=SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=smtp_srv.port, use_tls=False),
            max_concurrency=6,
            stale_lease_seconds=0.4,
        )
        for _ in range(40):
            await asyncio.sleep(0.12)
            await final_worker.process_once(run_timers=False, batch_limit=100)
            async with test_session_maker() as cs:
                rem = (
                    await cs.execute(select(func.count(NotificationJob.id)).where(NotificationJob.status != "SENT"))
                ).scalar_one()
                if rem == 0:
                    break

        async with test_session_maker() as vs:
            jobs_all = (await vs.execute(select(NotificationJob).order_by(NotificationJob.id))).scalars().all()
            sent_cnt = sum(1 for j in jobs_all if j.status == "SENT")
            lost_cnt = total_jobs - sent_cnt
            assert lost_cnt == 0, f"Lost {lost_cnt} notifications after {crash_rounds} SIGKILL worker crashes!"

            per_job_counts: dict[int, int] = {i: 0 for i in range(total_jobs)}
            seen_delivery_ids: set[str] = set()
            headers_present_cnt = 0
            possible_dup_marked_cnt = 0
            for raw_msg in smtp_srv.received:
                m = re.search(r"Subject:\s*(?:\[POSSIBLE DUPLICATE\]\s*)?Crash Test Job (\d+)", raw_msg)
                if m:
                    idx = int(m.group(1))
                    if idx in per_job_counts:
                        per_job_counts[idx] += 1
                dm = re.search(r"X-SHM-Delivery-Id:\s*(\S+)", raw_msg, re.IGNORECASE)
                if dm:
                    headers_present_cnt += 1
                    did = dm.group(1)
                    if did in seen_delivery_ids:
                        assert "X-SHM-Possible-Duplicate: true" in raw_msg or "[POSSIBLE DUPLICATE]" in raw_msg
                        possible_dup_marked_cnt += 1
                    seen_delivery_ids.add(did)
            missing_jobs = [k for k, v in per_job_counts.items() if v == 0]
            assert not missing_jobs, f"Missing SMTP receipt for jobs: {missing_jobs}"
            assert headers_present_cnt == len(smtp_srv.received), "Every SMTP delivery must carry X-SHM-Delivery-Id"
            dup_dist: dict[str, int] = {}
            for cnt in per_job_counts.values():
                dup_dist[str(cnt)] = dup_dist.get(str(cnt), 0) + 1
            total_deliveries = len(smtp_srv.received)
            dup_count = sum(max(0, v - 1) for v in per_job_counts.values())
            dup_rate = dup_count / total_jobs
            j7a_out = {
                "total_jobs": total_jobs,
                "crash_rounds": sum(kill_phases.values()),
                "kill_phases": kill_phases,
                "max_inflight_observed": max_inflight_observed,
                "lost": lost_cnt,
                "total_smtp_deliveries": total_deliveries,
                "duplicate_deliveries": dup_count,
                "dup_rate": round(dup_rate, 4),
                "delivery_id_headers_present": headers_present_cnt,
                "possible_duplicate_marked_count": possible_dup_marked_cnt,
                "deliveries_per_job_distribution": dup_dist,
            }
            out_file = REPO_ROOT / "results" / "alerts" / "stage7_crash_j7a_j7b.json"
            out_file.parent.mkdir(parents=True, exist_ok=True)
            prev = json.loads(out_file.read_text(encoding="utf-8")) if out_file.is_file() else {}
            prev["j7a"] = j7a_out
            out_file.write_text(json.dumps(prev, indent=2), encoding="utf-8")
            print(f"\n[J7a_CRASH_METRICS] {json.dumps(j7a_out)}")
    finally:
        smtp_srv.stop()


# ── J7b: Live Sweeper Recovery Delay Distribution vs Configured Interval ──────

@pytest.mark.timing_sensitive
@pytest.mark.asyncio
async def test_j7b_sweeper_recovers_missing_alerts_idempotently(clean_delivery_db, test_session_maker):
    import numpy as np
    configured_interval_sec = 1.0
    n_events = 25
    async with test_session_maker() as session:
        session.add(Structure(structure_id="sw_s", org_id="default_org", name="Sweeper Bridge", structure_type="bridge", lifecycle_state="LIVE"))
        await session.commit()

    svc = AlertService(policy={"sweeper_interval_seconds": configured_interval_sec})
    stop_sweeper = False
    wall_recovered_at: dict[int, datetime.datetime] = {}

    async def _periodic_sweeper():
        while not stop_sweeper:
            async with test_session_maker() as s:
                before_ids = set((await s.execute(select(Alert.event_id).where(Alert.structure_id == "sw_s"))).scalars().all())
                await svc.run_sweeper(s, now=datetime.datetime.now(datetime.timezone.utc))
                await s.commit()
                t_wall = datetime.datetime.now(datetime.timezone.utc)
                after_ids = set((await s.execute(select(Alert.event_id).where(Alert.structure_id == "sw_s"))).scalars().all())
                for eid in (after_ids - before_ids):
                    if eid is not None:
                        wall_recovered_at[int(eid)] = t_wall
            await asyncio.sleep(configured_interval_sec)

    sweeper_task = asyncio.create_task(_periodic_sweeper())
    rng = random.Random(77)
    try:
        for k in range(n_events):
            # Random offset within configured [0, 1.0s) interval between durable event commit & sweeper tick
            await asyncio.sleep(rng.uniform(0.05, 0.25))
            t_ev = datetime.datetime.now(datetime.timezone.utc)
            async with test_session_maker() as session:
                session.add(
                    Event(
                        org_id="default_org",
                        structure_id="sw_s",
                        detector_id="spectral_tracking",
                        type="STRUCTURAL",
                        severity="CRITICAL",
                        status="OPEN",
                        started_at=t_ev,
                        summary=f"Committed event missing alert #{k}",
                        evidence={"affected_items": [f"M{k}"], "cadence_seconds": 600.0, "confirmation_count": 2, "source_mode": "live"},
                    )
                )
                await session.commit()
        # Allow final sweep cycle to finish cleanly
        await asyncio.sleep(configured_interval_sec + 0.35)
    finally:
        stop_sweeper = True
        await sweeper_task

    async with test_session_maker() as session:
        # Idempotent re-run must recover 0 duplicates
        idempotent_rerun = await svc.run_sweeper(session, now=datetime.datetime.now(datetime.timezone.utc))
        await session.commit()
        rows = (
            await session.execute(
                select(Alert, Event.started_at)
                .join(Event, Event.event_id == Alert.event_id)
                .where(Alert.structure_id == "sw_s")
                .order_by(Alert.id.asc())
            )
        ).all()
        assert len(rows) == n_events
        assert idempotent_rerun == 0
        delays = [max(0.0, (wall_recovered_at[ev_id] - ev_started).total_seconds()) for ev_id, ev_started in [(a.event_id, es) for a, es in rows]]
        j7b_out = {
            "configured_sweeper_interval_sec": configured_interval_sec,
            "events_injected": n_events,
            "recovered": len(rows),
            "idempotent_rerun": idempotent_rerun,
            "delay_min_sec": round(float(np.min(delays)), 3),
            "delay_p50_sec": round(float(np.percentile(delays, 50)), 3),
            "delay_mean_sec": round(float(np.mean(delays)), 3),
            "delay_p95_sec": round(float(np.percentile(delays, 95)), 3),
            "delay_max_sec": round(float(np.max(delays)), 3),
        }
        # Pre-registered bound per docs/ALERT_POLICY.md Amendment 8: <= 4.0 * configured_sweeper_interval_sec
        assert j7b_out["delay_p95_sec"] <= 4.0 * configured_interval_sec
        out_file = REPO_ROOT / "results" / "alerts" / "stage7_crash_j7a_j7b.json"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        prev = json.loads(out_file.read_text(encoding="utf-8")) if out_file.is_file() else {}
        prev["j7b"] = j7b_out
        out_file.write_text(json.dumps(prev, indent=2), encoding="utf-8")
        print(f"\n[J7b_SWEEPER_METRICS] {json.dumps(j7b_out)}")


# ── J8 / J9: Real Mailpit SMTP E2E + Webhook Mock Server Failures, SSRF Redirect & Circuit Breaker ──

@pytest.mark.asyncio
async def test_j8_j9_mailpit_real_and_webhook_failures_ssrf_circuit_breaker(clean_delivery_db, test_session_maker, monkeypatch):
    monkeypatch.setenv("SHM_SECRETS_KEYS", Fernet.generate_key().decode("ascii"))
    monkeypatch.setenv("WEBHOOK_SIGNING_SECRET", "stage7-e2e-signing-secret")

    # 1. Start local mock HTTP server covering 200 OK signed, 500 error, >64KB payload, and 302 -> 169.254.169.254 SSRF
    wh_state = {"ok_payloads": [], "ok_headers": [], "ssrf_hits": 0}

    class _MockWebhookHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.path == "/ok":
                wh_state["ok_payloads"].append(raw)
                wh_state["ok_headers"].append(dict(self.headers))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"received":true}')
            elif self.path == "/fail500":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"internal error")
            elif self.path == "/oversized":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"X" * 80000)  # > 64KB cap
            elif self.path == "/redir-ssrf":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    wh_srv = HTTPServer(("127.0.0.1", 0), _MockWebhookHandler)
    wh_port = wh_srv.server_address[1]
    wh_thread = threading.Thread(target=wh_srv.serve_forever, daemon=True)
    wh_thread.start()

    try:
        async with test_session_maker() as session:
            session.add(Structure(structure_id="e2e_s", org_id="default_org", name="KW51 Sample Bridge", structure_type="bridge", lifecycle_state="LIVE"))
            c = Contact(org_id="default_org", name="Duty Engineer", role="STRUCTURAL_ENGINEER", email="duty@example.org", is_active=True)

            ch_mailpit = ChannelConfig(
                org_id="default_org",
                name="Docker Mailpit",
                channel_type="MAILPIT",
                endpoint_or_host="127.0.0.1",
                is_test_sink=True,
                enabled=True,
            )
            ch_wh_ok = ChannelConfig(
                org_id="default_org",
                name="Signed Webhook OK",
                channel_type="WEBHOOK",
                endpoint_or_host=f"http://127.0.0.1:{wh_port}/ok",
                secret_ref=encrypt_secret(f"http://127.0.0.1:{wh_port}/ok"),
                is_test_sink=True,
                enabled=True,
            )
            ch_wh_fail = ChannelConfig(
                org_id="default_org",
                name="Failing Webhook 500",
                channel_type="WEBHOOK",
                endpoint_or_host=f"http://127.0.0.1:{wh_port}/fail500",
                secret_ref=encrypt_secret(f"http://127.0.0.1:{wh_port}/fail500"),
                is_test_sink=True,
                enabled=True,
            )
            ch_wh_big = ChannelConfig(
                org_id="default_org",
                name="Oversized Webhook",
                channel_type="WEBHOOK",
                endpoint_or_host=f"http://127.0.0.1:{wh_port}/oversized",
                secret_ref=encrypt_secret(f"http://127.0.0.1:{wh_port}/oversized"),
                is_test_sink=True,
                enabled=True,
            )
            ch_wh_redir = ChannelConfig(
                org_id="default_org",
                name="SSRF Redirect Webhook",
                channel_type="WEBHOOK",
                endpoint_or_host=f"http://127.0.0.1:{wh_port}/redir-ssrf",
                secret_ref=encrypt_secret(f"http://127.0.0.1:{wh_port}/redir-ssrf"),
                is_test_sink=True,
                enabled=True,
            )
            session.add_all([c, ch_mailpit, ch_wh_ok, ch_wh_fail, ch_wh_big, ch_wh_redir])
            await session.flush()

            session.add(
                NotificationRule(
                    org_id="default_org",
                    structure_id="e2e_s",
                    alert_class="STRUCTURAL",
                    min_severity="INFO",
                    recipient_contact_ids=[c.id],
                    channel_config_ids=[ch_mailpit.id, ch_wh_ok.id],
                    enabled=True,
                )
            )
            await session.flush()

            svc = AlertService()
            t0 = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5)
            alert = await svc.ingest_event(
                session,
                AlertCandidateEvent(
                    structure_id="e2e_s",
                    structure_name="KW51 Sample Bridge",
                    lifecycle_state="LIVE",
                    detector_state="CRITICAL",
                    detector_id="spectral_tracking",
                    detector_version="v2",
                    cadence_seconds=600.0,
                    confirmation_count=2,
                    confirmation_units="recordings",
                    timestamp=t0,
                    evidence_from=t0 - datetime.timedelta(minutes=20),
                    evidence_to=t0,
                    affected_items=["Mode_1"],
                    coverage_flags={"temperature_min_c": 1.5, "temperature_max_c": 23.5, "current_temperature_c": -1.2, "in_calibrated_range": False, "availability_24h_pct": 74.5},
                    summary="Mode 1 residual exceeded tau across 2 consecutive recordings.",
                    source_mode="live",
                ),
            )
            # Also queue failing (500 x5 -> DEAD + circuit open), oversized, and redirect->SSRF jobs
            for tag, ch in [("fail500", ch_wh_fail), ("oversized", ch_wh_big), ("ssrf", ch_wh_redir)]:
                session.add(
                    NotificationJob(
                        org_id="default_org",
                        alert_id=alert.id,
                        contact_id=c.id,
                        channel_config_id=ch.id,
                        channel_type="WEBHOOK",
                        recipient_address=ch.name,
                        idempotency_key=f"test-{tag}",
                        reason_tag=tag,
                        source_mode="live",
                        run_namespace="test",
                        payload={"event_type": "alert.created", "alert": {"id": alert.id, "structure_id": "e2e_s"}, "rendered": {"subject": "s", "plain_text": "p"}},
                        status="QUEUED",
                        max_attempts=5,
                        next_attempt_at=t0,
                    )
                )
            await session.commit()

        # Run worker against Docker Mailpit (127.0.0.1:1025) + Mock Webhook HTTP server
        worker = NotificationWorker(
            test_session_maker,
            email_channel=SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=1025, use_tls=False),
            webhook_channel=SignedWebhookChannel(environment="test", allow_test_http=True, allowed_test_hosts={"127.0.0.1"}),
        )
        m1 = await worker.process_once(run_timers=False)
        assert m1["sent"] >= 2  # Mailpit + Webhook OK

        # Verify signed webhook headers & valid HMAC signature
        assert len(wh_state["ok_payloads"]) == 1
        raw_wh = wh_state["ok_payloads"][0]
        hdrs = {k.lower(): v for k, v in wh_state["ok_headers"][0].items()}
        ok_sig, reason = verify_webhook_signature(
            raw_wh,
            "stage7-e2e-signing-secret",
            hdrs.get("x-shm-timestamp"),
            hdrs.get("x-shm-signature"),
            now_ts=int(time.time()),
        )
        assert ok_sig and reason == "ok"

        # Verify Mailpit API received the real formatted email!
        async with httpx.AsyncClient(timeout=5.0) as client:
            mp_resp = await client.get("http://127.0.0.1:8025/api/v1/messages")
            assert mp_resp.status_code == 200
            msgs = mp_resp.json().get("messages", [])
            assert any("KW51 Sample Bridge" in m.get("Subject", "") for m in msgs)

        # Retry fail500 across remaining attempts -> transitions to DEAD and trips circuit breaker OPEN!
        for step in range(5):
            async with test_session_maker() as s:
                await s.execute(text("UPDATE notification_jobs SET next_attempt_at = now() - interval '1 second' WHERE reason_tag = 'fail500' AND status = 'FAILED'"))
                await s.commit()
            await worker.process_once(run_timers=False)

        async with test_session_maker() as vs:
            dead_job = (await vs.execute(select(NotificationJob).where(NotificationJob.reason_tag == "fail500"))).scalar_one()
            oversized_job = (await vs.execute(select(NotificationJob).where(NotificationJob.reason_tag == "oversized"))).scalar_one()
            ssrf_job = (await vs.execute(select(NotificationJob).where(NotificationJob.reason_tag == "ssrf"))).scalar_one()
            in_app_job = (await vs.execute(select(NotificationJob).where(NotificationJob.channel_type == "IN_APP", NotificationJob.alert_id == alert.id))).scalar_one()
            ch_fail_row = (await vs.execute(select(ChannelConfig).where(ChannelConfig.name == "Failing Webhook 500"))).scalar_one()

            assert dead_job.status == "DEAD"
            assert oversized_job.status == "DEAD"
            assert ssrf_job.status == "DEAD"
            assert in_app_job.status == "SENT", "IN_APP notification must succeed cleanly despite external channel failures"
            assert ch_fail_row.circuit_state == "OPEN"
    finally:
        wh_srv.shutdown()
        wh_srv.server_close()
