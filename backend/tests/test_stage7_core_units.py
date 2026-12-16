"""Stage 7 Core Pure-Logic Tests: 100% Line + Branch Coverage for Critical Security & State Modules,
plus Templates, MultiFernet Secrets, Policy Labels, and Negative Controls.
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

from cryptography.fernet import Fernet
import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.alerts.incident_key import build_incident_key
from app.alerts.policy import (
    ALERT_POLICY_DEFAULTS,
    SILENT_LOG_ONLY_STATES,
    can_emit_external_notifications,
    derive_legacy_system_status,
)
from app.alerts.state_machine import ALLOWED_ALERT_TRANSITIONS, VALID_FALSE_ALARM_REASONS, transition_alert_status
from app.alerts.templates import (
    BANNED_PHRASES,
    TEMPLATE_VERSION,
    assert_honest_text,
    render_alert_notification,
    reject_crlf,
)
from app.core.config import AppSettings
from app.notifications.channels import base as ch_base
from app.notifications.secrets import (
    decrypt_secret_ref,
    encrypt_secret,
    generate_unsubscribe_token,
    hash_unsubscribe_token,
    mask_secret_ref,
    redact_secrets,
)
from app.notifications.signing import sign_webhook_payload, verify_webhook_signature
from app.notifications.ssrf import SLACK_ALLOWED_HOSTS, PinnedTarget, SSRFError, validate_and_pin_url


# ── J1 / State Machine (100% Line + Branch Coverage) ───────────────────────────

def test_state_machine_full_branch_coverage():
    # Valid transitions across all branches
    assert transition_alert_status("open", "acknowledged", actor="operator") == ("ACKNOWLEDGED", True)
    assert transition_alert_status("OPEN", "SUPPRESSED") == ("SUPPRESSED", False)
    assert transition_alert_status("SUPPRESSED", "OPEN") == ("OPEN", False)
    assert transition_alert_status("SUPPRESSED", "RESOLVED", current_acknowledged=False, actor="system:auto") == ("RESOLVED", False)
    assert transition_alert_status("ACKNOWLEDGED", "RESOLVED", current_acknowledged=True, actor="operator") == ("RESOLVED", True)
    assert transition_alert_status("OPEN", "RESOLVED", current_acknowledged=False, actor="operator") == ("RESOLVED", True)
    assert transition_alert_status("RESOLVED", "REOPENED", current_acknowledged=True, inside_reopen_window=True) == ("REOPENED", False)
    assert transition_alert_status("REOPENED", "ACKNOWLEDGED", actor="operator") == ("ACKNOWLEDGED", True)

    for code in sorted(VALID_FALSE_ALARM_REASONS):
        assert transition_alert_status("OPEN", "FALSE_ALARM", false_alarm_reason=code) == ("FALSE_ALARM", True)

    # Error branches
    with pytest.raises(ValueError, match="Unknown current"):
        transition_alert_status("BOGUS", "OPEN")
    with pytest.raises(ValueError, match="Unknown target"):
        transition_alert_status("OPEN", "BOGUS")
    with pytest.raises(ValueError, match="Illegal alert status transition"):
        transition_alert_status("FALSE_ALARM", "OPEN")
    with pytest.raises(ValueError, match="Illegal alert status transition"):
        transition_alert_status("RESOLVED", "ACKNOWLEDGED", actor="operator")
    with pytest.raises(ValueError, match="reason code"):
        transition_alert_status("OPEN", "FALSE_ALARM", false_alarm_reason="")
    with pytest.raises(ValueError, match="reopen window"):
        transition_alert_status("RESOLVED", "REOPENED", inside_reopen_window=False)
    with pytest.raises(ValueError, match="reopen window"):
        transition_alert_status("RESOLVED", "REOPENED")  # default kwarg inside_reopen_window=False
    with pytest.raises(ValueError, match="non-empty actor"):
        transition_alert_status("OPEN", "ACKNOWLEDGED", actor="   ")

    # Transition table completeness sanity
    assert set(ALLOWED_ALERT_TRANSITIONS.keys()) == {
        "OPEN",
        "ACKNOWLEDGED",
        "RESOLVED",
        "FALSE_ALARM",
        "SUPPRESSED",
        "REOPENED",
    }


# ── Incident Key (100% Line + Branch Coverage) ─────────────────────────────────

def test_incident_key_full_branch_coverage():
    k1 = build_incident_key("OrgA", "Bridge_1", "STRUCTURAL", "spectral_tracking", ["S2", "S1", "S1", ""])
    k2 = build_incident_key("orga ", " bridge_1", "structural", "Spectral_Tracking", ["s1", "s2"])
    assert k1 == k2
    assert k1 == "orga|bridge_1|structural|spectral_tracking|s1,s2"

    # Fallback branches + subtype branch
    k_fallback = build_incident_key("", "", "", None, None, alert_subtype="REVIEW_CALIBRATION")
    assert k_fallback == "default_org|unknown_structure|structural:review_calibration|system|all"

    # Empty whitespace subtype branch
    k_blank_sub = build_incident_key("org", "st", "MAINTENANCE", "q", ["ch1"], alert_subtype="   ")
    assert k_blank_sub == "org|st|maintenance|q|ch1"

    # Long affected items (>220 chars) hashing branch
    many_items = [f"sensor_channel_{i:03d}" for i in range(40)]
    k_long_a = build_incident_key("org", "st", "MAINTENANCE", "q", many_items)
    k_long_b = build_incident_key("org", "st", "MAINTENANCE", "q", list(reversed(many_items)))
    assert k_long_a == k_long_b
    assert "|h:" in k_long_a and len(k_long_a) <= 220


# ── SSRF Validator & IP Pinning (100% Line + Branch Coverage) ──────────────────

def _fake_resolver_factory(ips):
    def _resolve(host, port, type=socket.SOCK_STREAM):
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in ips]
    return _resolve


def test_ssrf_full_branch_coverage():
    assert "hooks.slack.com" in SLACK_ALLOWED_HOSTS

    # Valid HTTPS public IPv4
    pinned = validate_and_pin_url(
        "https://alerts.example.org/hook?foo=1",
        channel_type="WEBHOOK",
        environment="production",
        resolver=_fake_resolver_factory(["93.184.216.34"]),
    )
    assert isinstance(pinned, PinnedTarget)
    with pytest.raises(Exception):
        pinned.pinned_ip = "0.0.0.0"  # frozen=True dataclass immutability
    assert pinned.pinned_ip == "93.184.216.34"
    assert pinned.pinned_url == "https://93.184.216.34:443/hook?foo=1"

    # Valid public IPv6 pinning (no query string)
    pinned_v6 = validate_and_pin_url(
        "https://hooks.slack.com/services/T/B/X",
        channel_type="SLACK",
        environment="production",
        resolver=_fake_resolver_factory(["2606:2800:220:1:248:1893:25c8:1946"]),
    )
    assert pinned_v6.pinned_url == "https://[2606:2800:220:1:248:1893:25c8:1946]:443/services/T/B/X"

    # Non-prod explicit test http + test host bypass
    pinned_test = validate_and_pin_url(
        "http://localhost:9099/sink",
        channel_type="SLACK",
        environment="test",
        allow_test_http=True,
        allowed_test_hosts={"localhost"},
        resolver=_fake_resolver_factory(["127.0.0.1"]),
    )
    assert pinned_test.port == 80 or pinned_test.port == 9099
    assert pinned_test.pinned_ip == "127.0.0.1"

    # Empty path branch
    pinned_root = validate_and_pin_url(
        "http://example.com",
        environment="test",
        allow_test_http=True,
        resolver=_fake_resolver_factory(["93.184.216.34"]),
    )
    assert pinned_root.path_and_query == "/"

    # Credentials rejected (user-only and pass-only)
    with pytest.raises(SSRFError, match="Credentials"):
        validate_and_pin_url("https://user:pass@example.com/hook", resolver=_fake_resolver_factory(["93.184.216.34"]))
    with pytest.raises(SSRFError, match="Credentials"):
        validate_and_pin_url("https://user@example.com/hook", resolver=_fake_resolver_factory(["93.184.216.34"]))
    with pytest.raises(SSRFError, match="Credentials"):
        validate_and_pin_url("https://:pass@example.com/hook", resolver=_fake_resolver_factory(["93.184.216.34"]))

    # Missing hostname rejected
    with pytest.raises(SSRFError, match="hostname"):
        validate_and_pin_url("https:///only-path")

    # HTTP rejected in production
    with pytest.raises(SSRFError, match="Disallowed URL scheme"):
        validate_and_pin_url("http://example.com/hook", environment="production", allow_test_http=True)

    # HTTP rejected by default (allow_test_http=False) even in test
    with pytest.raises(SSRFError, match="Disallowed URL scheme"):
        validate_and_pin_url("http://example.com/hook", environment="test")

    # Production MUST reject Slack test host & loopback IP bypass even if allowed_test_hosts supplied
    with pytest.raises(SSRFError, match="SLACK_ALLOWED_HOSTS"):
        validate_and_pin_url("https://localhost/hook", channel_type="SLACK", environment="production", allowed_test_hosts={"localhost"}, resolver=_fake_resolver_factory(["127.0.0.1"]))
    with pytest.raises(SSRFError, match="blocked by SSRF policy"):
        validate_and_pin_url("https://localhost/hook", channel_type="WEBHOOK", environment="production", allowed_test_hosts={"localhost"}, resolver=_fake_resolver_factory(["127.0.0.1"]))

    # Disallowed Slack host rejected
    with pytest.raises(SSRFError, match="SLACK_ALLOWED_HOSTS"):
        validate_and_pin_url("https://evil.example.com/hook", channel_type="SLACK", environment="production")

    # DNS OSError rejected
    def _fail_dns(host, port, type=socket.SOCK_STREAM):
        raise socket.gaierror("NXDOMAIN")

    with pytest.raises(SSRFError, match="DNS resolution failed"):
        validate_and_pin_url("https://nonexistent.invalid/hook", resolver=_fail_dns)

    # Empty DNS answer rejected
    with pytest.raises(SSRFError, match="No IP addresses resolved"):
        validate_and_pin_url("https://empty.invalid/hook", resolver=lambda h, p, type=socket.SOCK_STREAM: [])

    # Blocked IP ranges (loopback, link-local metadata, private RFC1918, multicast, IPv4-mapped IPv6)
    for bad_ip in ("127.0.0.1", "169.254.169.254", "10.0.0.5", "192.168.1.10", "224.0.0.1", "0.0.0.0", "::ffff:127.0.0.1"):
        with pytest.raises(SSRFError, match="blocked by SSRF policy"):
            validate_and_pin_url("https://ssrf.example.com/hook", resolver=_fake_resolver_factory([bad_ip]))


# ── Webhook HMAC Signing & Replay Protection (100% Line + Branch Coverage) ─────

def test_webhook_signing_full_branch_coverage():
    body = b'{"event_type":"alert.created","alert":{"id":42}}'
    secret = "whsec_stage7_test_key"
    ts = 1796600000
    sig = sign_webhook_payload(body, secret, ts)
    assert sig.startswith("v1=") and len(sig) == 67

    seen = set()
    # Missing headers exact reason
    assert verify_webhook_signature(body, secret, None, sig, now_ts=ts) == (False, "missing_headers")
    assert verify_webhook_signature(body, secret, str(ts), "", now_ts=ts) == (False, "missing_headers")
    # Non-integer timestamp
    assert verify_webhook_signature(body, secret, "abc", sig, now_ts=ts) == (False, "invalid_timestamp")
    # Expired timestamp (>300s)
    assert verify_webhook_signature(body, secret, str(ts - 301), sig, now_ts=ts) == (False, "expired_timestamp")
    # Tampered payload or wrong signature
    assert verify_webhook_signature(body + b" ", secret, str(ts), sig, now_ts=ts) == (False, "invalid_signature")
    # First valid verification without replay cache
    assert verify_webhook_signature(body, secret, str(ts), sig, now_ts=ts + 10, seen_signatures=None) == (True, "ok")
    # First valid verification with replay cache
    assert verify_webhook_signature(body, secret, str(ts), sig, now_ts=ts + 10, seen_signatures=seen) == (True, "ok")
    # Second identical delivery rejected as replay
    assert verify_webhook_signature(body, secret, str(ts), sig, now_ts=ts + 10, seen_signatures=seen) == (False, "replayed_signature")


# ── J9 / J10 / Secrets / Templates / Unvalidated Policy Checks ─────────────────

def test_templates_honest_language_and_security_escaping():
    assert TEMPLATE_VERSION == "1.0"
    for phrase in BANNED_PHRASES:
        with pytest.raises(ValueError, match="forbidden phrase"):
            assert_honest_text(f"Alert triggered with {phrase} on span")

    # XSS/HTML escape + low availability + out-of-range + [TEST] prefix
    unsub_raw, unsub_hash = generate_unsubscribe_token()
    assert len(unsub_hash) == 64 and hash_unsubscribe_token(unsub_raw) == unsub_hash

    rendered_struct = render_alert_notification(
        {
            "id": 101,
            "structure_id": "kw51_lifecycle",
            "structure_name": "<script>alert(1)</script>KW51 Bridge",
            "alert_class": "STRUCTURAL",
            "severity": "CRITICAL",
            "detector_id": "spectral_tracking",
            "detector_version": "v2",
            "cadence_seconds": 600.0,
            "confirmation_count": 2,
            "confirmation_units": "recordings",
            "affected_items": ["Mode_1", "Mode_2"],
            "coverage_flags": {
                "temperature_min_c": 1.5,
                "temperature_max_c": 23.5,
                "current_temperature_c": -2.4,
                "in_calibrated_range": False,
                "availability_24h_pct": 64.0,
            },
            "summary": "Matched persistence criteria",
        },
        public_base_url="https://shm.example.org/",
        unsubscribe_token=unsub_raw,
        is_test=True,
    )
    assert rendered_struct["subject"].startswith("[TEST] ")
    assert "<script>" not in rendered_struct["html_body"]
    assert "&lt;script&gt;" in rendered_struct["html_body"]
    assert "64.0% of the last 24 h" in rendered_struct["plain_text"]
    assert "1.5" in rendered_struct["plain_text"] and "23.5" in rendered_struct["plain_text"]
    assert "outside calibrated range" in rendered_struct["plain_text"]
    assert "https://shm.example.org/alerts/101" in rendered_struct["plain_text"]
    assert "https://shm.example.org/history?structure=kw51_lifecycle" in rendered_struct["plain_text"]
    # Structural notifications never include one-click class unsubscribe
    assert "/unsubscribe" not in rendered_struct["plain_text"]
    assert_honest_text(rendered_struct["plain_text"])

    # Advisory notifications carry provisional Stage 6 Round 4 label and one-click non-critical unsubscribe
    rendered_adv = render_alert_notification(
        {
            "id": 102,
            "structure_id": "kw51_lifecycle",
            "structure_name": "KW51 Bridge",
            "alert_class": "ADVISORY",
            "alert_subtype": "REVIEW_CALIBRATION",
            "severity": "INFO",
            "detector_id": "drift_monitor",
            "cadence_seconds": 86400.0,
            "confirmation_count": 1,
            "confirmation_units": "evaluations",
            "affected_items": ["calibration"],
            "coverage_flags": {"availability_24h_pct": 95.0},
            "summary": "Environmental drift detected",
        },
        public_base_url="https://shm.example.org",
        unsubscribe_token=unsub_raw,
    )
    assert "provisional pending Stage 6 Round 4" in rendered_adv["plain_text"]
    assert f"token={unsub_raw}" in rendered_adv["plain_text"]

    # Maintenance notification + <60s cadence branch
    rendered_maint = render_alert_notification(
        {
            "id": 103,
            "structure_id": "kw51_lifecycle",
            "structure_name": "KW51 Bridge",
            "alert_class": "MAINTENANCE",
            "severity": "WARNING",
            "detector_id": "quality_layer",
            "cadence_seconds": 10.0,
            "confirmation_count": 3,
            "affected_items": ["ch_1"],
            "summary": "Sensor flatline detected",
        },
        public_base_url="https://shm.example.org",
    )
    assert "Maintenance Notice #103" in rendered_maint["plain_text"]
    assert "ch_1" in rendered_maint["plain_text"]

    # SMTP CRLF rejection
    with pytest.raises(ValueError, match="Unsafe CR/LF"):
        reject_crlf("user@example.com\r\nBcc: evil@attacker.com", "recipient")


def test_secrets_multifernet_rotation_and_config_fail_loudly(monkeypatch):
    k1 = Fernet.generate_key().decode("ascii")
    k2 = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("SHM_SECRETS_KEYS", k1)
    enc = encrypt_secret("https://hooks.slack.com/services/T1/B2/SECRET99")
    assert enc.startswith("enc:")
    assert mask_secret_ref(enc) == "enc:***encrypted***"
    assert mask_secret_ref("env:SLACK_WEBHOOK_OPS") == "env:SLACK_WEBHOOK_OPS"
    assert decrypt_secret_ref(enc) == "https://hooks.slack.com/services/T1/B2/SECRET99"

    # Key rotation: prepend new key k2 while keeping k1 in MultiFernet list
    monkeypatch.setenv("SHM_SECRETS_KEYS", f"{k2},{k1}")
    assert decrypt_secret_ref(enc) == "https://hooks.slack.com/services/T1/B2/SECRET99"

    # Missing env secret fails loudly
    with pytest.raises(RuntimeError, match="MISSING_STAGE7_VAR"):
        decrypt_secret_ref("env:MISSING_STAGE7_VAR")

    # Plaintext secret_ref rejected
    with pytest.raises(ValueError, match="env:' or 'enc:'"):
        decrypt_secret_ref("https://plaintext.url/bad")

    # Log redaction scrubs both URLs and literal secret substrings
    scrubbed = redact_secrets("POST failed to https://hooks.slack.com/services/A/B with token tok_abc123", ["tok_abc123"])
    assert "hooks.slack.com" not in scrubbed and "tok_abc123" not in scrubbed

    # Production requires PUBLIC_BASE_URL
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    prod_bad = AppSettings(_env_file=None, ENVIRONMENT="production", PUBLIC_BASE_URL="")
    with pytest.raises(RuntimeError, match="PUBLIC_BASE_URL is required"):
        prod_bad.get_public_base_url()
    prod_ok = AppSettings(ENVIRONMENT="production", PUBLIC_BASE_URL="https://twin.example.org/")
    assert prod_ok.get_public_base_url() == "https://twin.example.org"


def test_policy_labels_isolation_and_no_sms_stub():
    # Q3 labels
    assert ALERT_POLICY_DEFAULTS["policy_note"] == "unvalidated defaults, no field data"
    assert ALERT_POLICY_DEFAULTS["cooldown_seconds"] == 1800
    assert ALERT_POLICY_DEFAULTS["reminder_interval_seconds"] == 1800
    assert ALERT_POLICY_DEFAULTS["escalation_delay_seconds"] == 3600

    # Q2 source_mode isolation
    assert can_emit_external_notifications("live") is True
    for sim_mode in ("demo", "replay", "shadow", "evaluation"):
        assert can_emit_external_notifications(sim_mode) is False

    # Q1 non-structural system_status rule
    assert derive_legacy_system_status("CRITICAL") == "CRITICAL"
    assert derive_legacy_system_status("WARNING") == "WARNING"
    assert derive_legacy_system_status("INFO") == "WARNING"

    # Silent states
    assert SILENT_LOG_ONLY_STATES == frozenset({"NORMAL", "LOW_CONFIDENCE", "TRANSIENT_LOAD"})

    # Addition 4: No Twilio/SMS stub class
    assert not hasattr(ch_base, "TwilioSMSChannel")
    assert hasattr(ch_base, "NotificationChannel")


def test_scheduled_mode_wording_transient_warning_and_delivery_headers():
    # Unconfirmed WARNING transient in scheduled_recordings mode MUST NEVER contain 'confirmed'
    unconfirmed = render_alert_notification(
        {
            "id": 201,
            "structure_id": "kw51",
            "structure_name": "KW51 Railway Bridge",
            "alert_class": "STRUCTURAL",
            "severity": "WARNING",
            "detector_id": "spectral_tracking",
            "detector_version": "v22",
            "cadence_seconds": 300.0,
            "confirmation_count": 2,
            "confirmation_units": "recordings",
            "evidence_from": "2019-09-01T00:00:00+00:00",
            "evidence_to": "2019-09-01T00:05:00+00:00",
            "affected_items": ["Mode 1"],
            "coverage_flags": {
                "temperature_min_c": 1.5,
                "temperature_max_c": 23.5,
                "current_temperature_c": 16.5,
                "in_calibrated_range": True,
                "availability_24h_pct": 98.5,
                "acquisition_mode": "scheduled_recordings",
                "typical_recording_interval_hours": 4.0,
                "confirmed": False,
                "consecutive_alerts": 1,
                "persistence_k": 2,
            },
            "summary": "Transient exceedance (1/2; awaiting persistence): score=37.64 >= tau=16.61 at T=16.56C",
        },
        public_base_url="https://shm.example.org",
    )
    low_txt = unconfirmed["plain_text"].lower()
    assert "transient exceedance" in low_txt
    assert "confirmed" not in low_txt
    assert "awaiting persistence" in low_txt
    assert "4 h between recordings" in unconfirmed["plain_text"]
    assert "1 of 2 recordings" in unconfirmed["plain_text"]
    assert "2019-09-01T00:00:00+00:00 to 2019-09-01T00:05:00+00:00" in unconfirmed["plain_text"]
    assert "N/A" not in unconfirmed["plain_text"]

    # Confirmed CRITICAL in scheduled_recordings reports elapsed hours across recordings
    confirmed = render_alert_notification(
        {
            "id": 202,
            "structure_id": "kw51",
            "structure_name": "KW51 Railway Bridge",
            "alert_class": "STRUCTURAL",
            "severity": "CRITICAL",
            "detector_id": "spectral_tracking",
            "detector_version": "v22",
            "cadence_seconds": 300.0,
            "confirmation_count": 2,
            "confirmation_units": "recordings",
            "evidence_from": "2019-10-05T04:00:00+00:00",
            "evidence_to": "2019-10-05T08:05:00+00:00",
            "coverage_flags": {
                "temperature_min_c": 1.5,
                "temperature_max_c": 23.5,
                "current_temperature_c": 12.1,
                "in_calibrated_range": True,
                "availability_24h_pct": 100.0,
                "acquisition_mode": "scheduled_recordings",
                "typical_recording_interval_hours": 4.0,
                "confirmed": True,
                "consecutive_alerts": 2,
                "persistence_k": 2,
            },
            "summary": "Confirmed persistent exceedance (2/2): score=22.40 >= tau=16.61 at T=12.10C",
        },
        public_base_url="https://shm.example.org",
    )
    assert "confirmed across 2 recordings" in confirmed["plain_text"]
    assert "~4 h elapsed" in confirmed["plain_text"]
    assert "2019-10-05T04:00:00+00:00 to 2019-10-05T08:05:00+00:00" in confirmed["plain_text"]


@pytest.mark.asyncio
async def test_email_and_webhook_redelivery_headers_and_possible_duplicate(monkeypatch):
    import json
    import httpx
    from app.notifications.channels.email_smtp import SMTPEmailChannel
    from app.notifications.channels.webhook import SignedWebhookChannel

    captured_msgs = []

    async def _fake_smtp(msg, **kwargs):
        captured_msgs.append(msg)
        return ({}, "250 OK")

    monkeypatch.setattr("app.notifications.channels.email_smtp.aiosmtplib.send", _fake_smtp)
    ch_mail = SMTPEmailChannel(smtp_host="127.0.0.1", smtp_port=1025, use_tls=False)
    await ch_mail.send(job_id=91, recipient_address="a@b.org", payload={"rendered": {"subject": "Alert", "plain_text": "Body"}}, is_test_sink=True, attempt_no=1)
    await ch_mail.send(job_id=91, recipient_address="a@b.org", payload={"rendered": {"subject": "Alert", "plain_text": "Body"}}, is_test_sink=True, attempt_no=2)
    assert captured_msgs[0]["X-SHM-Delivery-Id"] == "91"
    assert captured_msgs[0]["X-SHM-Possible-Duplicate"] is None
    assert "[POSSIBLE DUPLICATE]" not in captured_msgs[0]["Subject"]
    assert captured_msgs[1]["X-SHM-Delivery-Id"] == "91"
    assert captured_msgs[1]["X-SHM-Possible-Duplicate"] == "true"
    assert captured_msgs[1]["Subject"].startswith("[POSSIBLE DUPLICATE]")

    captured_reqs = []

    def _mock_transport(request: httpx.Request) -> httpx.Response:
        captured_reqs.append({"headers": dict(request.headers), "body": json.loads(request.content.decode("utf-8"))})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr("app.notifications.channels.webhook.validate_and_pin_url", lambda url, **kw: type("P", (), {"pinned_url": url, "hostname": "hooks.example.org", "port": 443, "scheme": "https"})())
    ch_wh = SignedWebhookChannel(environment="test", allow_test_http=True, transport=httpx.MockTransport(_mock_transport))
    await ch_wh.send(job_id=92, recipient_address=None, payload={"alert": {"id": 5}}, endpoint_or_host="https://hooks.example.org/h", attempt_no=1)
    await ch_wh.send(job_id=92, recipient_address=None, payload={"alert": {"id": 5}}, endpoint_or_host="https://hooks.example.org/h", attempt_no=2)
    assert captured_reqs[0]["headers"]["x-shm-delivery-id"] == "92"
    assert "x-shm-possible-duplicate" not in captured_reqs[0]["headers"]
    assert captured_reqs[0]["body"].get("possible_duplicate") is None
    assert captured_reqs[1]["headers"]["x-shm-delivery-id"] == "92"
    assert captured_reqs[1]["headers"]["x-shm-possible-duplicate"] == "true"
    assert captured_reqs[1]["body"].get("possible_duplicate") is True
