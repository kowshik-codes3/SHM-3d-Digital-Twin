# Stage 7 Webhook, Slack & Email Notification Integration Spec

This document specifies outbound webhook payload schemas, HMAC-SHA256 request signing, replay protection, SSRF controls, Slack incoming webhook constraints, and SMTP authentication best practices (`SPF`/`DKIM`/`DMARC`).

---

## 1. Generic Signed Webhook Contract

### HTTP Headers
Every outbound signed webhook `POST` includes:

| Header | Format | Description |
| :--- | :--- | :--- |
| `Content-Type` | `application/json; charset=utf-8` | Canonical UTF-8 JSON body |
| `X-SHM-Event-Id` | `<alert_id>` or `digest:<digest_run_id>` | Logical alert / digest event identifier |
| `X-SHM-Delivery-Id` | `<job_id>` (UUID/int idempotency ID) | Stable outbox delivery ID across retries |
| `X-SHM-Timestamp` | Unix integer seconds (UTC) | Signing timestamp for replay enforcement |
| `X-SHM-Signature` | `v1=<lowercase_hex_hmac_sha256>` | HMAC-SHA256 over canonical signing string |

### Signing Algorithm & Replay Window
```text
canonical_string = f"{timestamp_str}.{raw_body_utf8}"
signature = "v1=" + hmac.new(secret_bytes, canonical_string.encode("utf-8"), hashlib.sha256).hexdigest()
```
- **Replay Tolerance**: Receivers must reject requests where `abs(now_utc - int(X-SHM-Timestamp)) > 300` seconds (`±5 min`), and verify `hmac.compare_digest(expected_sig, header_sig)` before parsing JSON actions.
- **Test Endpoints**: Channel test dispatches (`POST /api/v1/contacts/test-send`) set `"is_test": true` and `event_type: "TEST_NOTIFICATION"`; test dispatches are never written to `alerts`.

### Canonical JSON Schema (`application/json`)
```json
{
  "schema_version": "1.0",
  "event_type": "ALERT_NOTIFICATION",
  "is_test": false,
  "delivery_id": "1042",
  "source_mode": "live",
  "run_namespace": "live",
  "alert": {
    "id": 1024,
    "org_id": "default_org",
    "structure_id": "kw51_bridge",
    "structure_name": "KW51 Railway Bridge",
    "alert_class": "STRUCTURAL",
    "alert_subtype": null,
    "severity": "CRITICAL",
    "lifecycle_status": "OPEN",
    "occurrence_count": 3,
    "detector_id": "spectral_tracking",
    "detector_version": "v_kw51_s1_1",
    "confirmation_summary": "confirmed after about 10 minutes (2 recordings at 300s cadence)",
    "calibrated_temp_range_c": [1.5, 23.5],
    "in_calibrated_range": true,
    "evidence_from": "2026-12-07T00:10:00Z",
    "evidence_to": "2026-12-07T00:20:00Z",
    "availability_24h_pct": 66.0,
    "coverage_banner": "This detector was informative for 66.0% of the last 24 h.",
    "summary": "Modal shift residual exceeded operating threshold across 2 consecutive recordings.",
    "deep_link": "https://shm.example.com/alerts/1024",
    "history_link": "https://shm.example.com/history?structure=kw51_bridge"
  },
  "links": {
    "alert_url": "https://shm.example.com/alerts/1024",
    "history_url": "https://shm.example.com/history?structure=kw51_bridge",
    "unsubscribe_url": null
  }
}
```
*(In OpenAPI under `WebhookNotificationPayload`.)*

---

## 2. SSRF Protection, IP Pinning & Slack Allow-List

1. **Scheme**: Strictly `https://` when `ENVIRONMENT == 'production'`. `http://` is permitted only in explicit test harnesses when `ENVIRONMENT in ('test', 'testing')` (and mock targets explicitly opted-in).
2. **Slack Incoming Webhook Allow-List**: Channels with `channel_type == 'SLACK'` only allow exact hostnames `hooks.slack.com` and `hooks.slack-gov.com` (in `production` / `development`).
3. **DNS Resolution & IP Pinning**:
   - Before any TCP connection, resolve target hostname via `socket.getaddrinfo`.
   - Reject any target resolving to non-global IPs (`is_private`, `is_loopback`, `is_link_local` including AWS/GCP/Azure metadata `169.254.169.254`, `is_multicast`, `is_reserved`, `is_unspecified`, IPv6 `fc00::/7`, `fe80::/10`, `::ffff:127.0.0.0/104`).
   - Pin the validated IP address directly into the socket/HTTP transport while passing the original hostname in `Host` and TLS `server_hostname` (SNI) to defeat DNS-rebinding TOCTOU attacks.
4. **Redirect Re-Validation**: Outgoing HTTP clients disable automatic redirects (`follow_redirects=False`). Any `301/302/303/307/308` `Location` header is re-validated through scheme, allow-list, and DNS IP pinning checks up to `max_redirects = 2`.
5. **Timeouts & Response Caps**: Request connect + read timeout capped at `5.0 s`; response bodies truncated at `65,536 bytes` (`64 KiB`) and never stored with secrets or auth headers.

---

## 3. SMTP Email Delivery & Production Deliverability (`SPF` / `DKIM` / `DMARC`)

- **Local Test Sink**: Development and Stage 7 automated tests use **Mailpit** (`docker-compose.yml` profile `test`, SMTP port `1025`, Web/HTTP inspection API `8025`).
- **CRLF & Injection Guard**: `To`, `From`, `Subject`, and custom SMTP headers strip/reject `\r` and `\n` characters before message construction.
- **HTML Escaping**: Every user-supplied or telemetry-derived field (`structure_name`, `summary`, `note`, `localized_defect_node`, `reason`) is passed through `html.escape(..., quote=True)` prior to rendering HTML email bodies.
- **Production Mail Relay Recommendations**:
  1. **SPF**: Authorize the outbound SMTP relay IP / provider in the sender domain TXT record (`v=spf1 include:<relay_spf> -all`).
  2. **DKIM**: Configure 2048-bit RSA or Ed25519 DKIM signing at the relay (`SMTP_FROM_DOMAIN`) matching the `From:` header domain.
  3. **DMARC**: Publish aligned DMARC policy (`v=DMARC1; p=quarantine; rua=mailto:dmarc@<domain>` escalating to `p=reject` after verification).
  4. **TLS**: Enforce `SMTP_USE_TLS=true` / STARTTLS certificate verification in production (`ENVIRONMENT == 'production'`).
