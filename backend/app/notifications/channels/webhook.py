"""Signed Webhook & Slack Incoming Webhook Channel with SSRF IP Pinning & Redirect Re-Validation."""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional, Set
from urllib.parse import urljoin

import httpx

from app.core.config import settings
from app.notifications.secrets import redact_secrets
from app.notifications.signing import sign_webhook_payload
from app.notifications.ssrf import PinnedTarget, SSRFError, validate_and_pin_url

from .base import DeliveryResult, NotificationChannel


class SignedWebhookChannel(NotificationChannel):
    """Outbound HTTP webhook / Slack channel with IP pinning, HMAC signing, & bounded response size."""

    channel_type = "WEBHOOK"

    def __init__(
        self,
        *,
        environment: Optional[str] = None,
        timeout_sec: Optional[float] = None,
        max_redirects: Optional[int] = None,
        max_response_bytes: Optional[int] = None,
        allow_test_http: Optional[bool] = None,
        allowed_test_hosts: Optional[Set[str]] = None,
        clock: Callable[[], int] = lambda: int(time.time()),
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.environment = environment
        self.timeout_sec = timeout_sec
        self.max_redirects = max_redirects
        self.max_response_bytes = max_response_bytes
        self.allow_test_http = allow_test_http
        self.allowed_test_hosts = allowed_test_hosts
        self.clock = clock
        self.transport = transport

    async def send(
        self,
        *,
        job_id: int,
        recipient_address: Optional[str],
        payload: Dict[str, Any],
        endpoint_or_host: Optional[str] = None,
        secret_value: Optional[str] = None,
        is_test_sink: bool = False,
        channel_mode: str = "WEBHOOK",
        signing_secret: Optional[str] = None,
        attempt_no: int = 1,
    ) -> DeliveryResult:
        t0 = time.perf_counter()
        env_name = (self.environment or settings.ENVIRONMENT).lower().strip()
        timeout = float(self.timeout_sec if self.timeout_sec is not None else settings.WEBHOOK_TIMEOUT_SEC)
        max_redirs = int(self.max_redirects if self.max_redirects is not None else settings.WEBHOOK_MAX_REDIRECTS)
        max_bytes = int(self.max_response_bytes if self.max_response_bytes is not None else settings.WEBHOOK_MAX_RESPONSE_BYTES)
        allow_http = bool(self.allow_test_http if self.allow_test_http is not None else (settings.WEBHOOK_ALLOW_HTTP_TEST or is_test_sink))

        target_url = (secret_value or endpoint_or_host or "").strip()
        if not target_url:
            return DeliveryResult(ok=False, error_message="Missing webhook URL", retryable=False)

        # Build canonical body (remove internal rendered HTML duplication if generic JSON webhook; keep concise Slack format)
        is_redelivery = int(attempt_no) > 1
        if channel_mode.upper() == "SLACK":
            rendered = payload.get("rendered") or {}
            dup_banner = "[POSSIBLE DUPLICATE] " if is_redelivery else ""
            body_dict = {
                "text": f"{dup_banner}*{rendered.get('subject', 'StructureIQ Notification')}*\n{rendered.get('plain_text', '')}",
            }
        else:
            body_dict = {k: v for k, v in payload.items() if k != "rendered"}
            body_dict["delivery_id"] = str(job_id)
            if is_redelivery:
                body_dict["possible_duplicate"] = True
            rendered = payload.get("rendered") or {}
            if "alert" in body_dict and isinstance(body_dict["alert"], dict):
                body_dict["alert"] = dict(body_dict["alert"])
                if rendered.get("coverage_banner"):
                    body_dict["alert"]["coverage_banner"] = rendered["coverage_banner"]

        raw_bytes = json.dumps(body_dict, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ts_now = self.clock()
        event_id = str((payload.get("alert") or {}).get("id") or payload.get("digest_run_id") or job_id)

        headers: Dict[str, str] = {
            "Content-Type": "application/json; charset=utf-8",
            "X-SHM-Event-Id": event_id,
            "X-SHM-Delivery-Id": str(job_id),
            "X-SHM-Timestamp": str(ts_now),
        }
        if is_redelivery:
            headers["X-SHM-Possible-Duplicate"] = "true"
        if signing_secret:
            headers["X-SHM-Signature"] = sign_webhook_payload(raw_bytes, signing_secret, ts_now)

        scrub_tokens = [target_url]
        if signing_secret:
            scrub_tokens.append(signing_secret)

        current_url = target_url
        try:
            client_kwargs: Dict[str, Any] = {
                "follow_redirects": False,
                "timeout": httpx.Timeout(timeout, connect=timeout, read=timeout),
                "verify": True,
            }
            if self.transport is not None:
                client_kwargs["transport"] = self.transport

            async with httpx.AsyncClient(**client_kwargs) as client:
                for hop in range(max_redirs + 1):
                    pinned: PinnedTarget = validate_and_pin_url(
                        current_url,
                        channel_type=channel_mode,
                        environment=env_name,
                        allow_test_http=allow_http,
                        allowed_test_hosts=self.allowed_test_hosts,
                    )
                    req_headers = dict(headers)
                    req_headers["Host"] = f"{pinned.hostname}:{pinned.port}" if pinned.port not in (80, 443) else pinned.hostname
                    extensions = {"sni_hostname": pinned.hostname} if pinned.scheme == "https" else {}

                    async with client.stream("POST", pinned.pinned_url, content=raw_bytes, headers=req_headers, extensions=extensions) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location")
                            if not loc:
                                return DeliveryResult(ok=False, status_code=resp.status_code, error_message="Redirect without Location header", retryable=False)
                            if hop >= max_redirs:
                                return DeliveryResult(ok=False, status_code=resp.status_code, error_message="Exceeded max_redirects limit", retryable=False)
                            current_url = urljoin(current_url, loc)
                            continue

                        chunks: List[bytes] = []
                        total_read = 0
                        truncated = False
                        async for chunk in resp.aiter_bytes():
                            total_read += len(chunk)
                            if total_read > max_bytes:
                                keep = max(0, max_bytes - (total_read - len(chunk)))
                                if keep > 0:
                                    chunks.append(chunk[:keep])
                                truncated = True
                                break
                            chunks.append(chunk)

                        body_preview = b"".join(chunks).decode("utf-8", errors="replace")
                        lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        summary = redact_secrets(body_preview[:240], scrub_tokens)
                        if truncated:
                            return DeliveryResult(
                                ok=False,
                                status_code=resp.status_code,
                                response_summary=summary,
                                latency_ms=lat_ms,
                                error_message=f"Response exceeded {max_bytes} byte limit",
                                retryable=False,
                            )
                        if 200 <= resp.status_code < 300:
                            return DeliveryResult(
                                ok=True,
                                status_code=resp.status_code,
                                response_summary=summary or f"HTTP {resp.status_code}",
                                latency_ms=lat_ms,
                            )
                        return DeliveryResult(
                            ok=False,
                            status_code=resp.status_code,
                            response_summary=summary,
                            latency_ms=lat_ms,
                            error_message=f"Webhook returned HTTP {resp.status_code}",
                            retryable=resp.status_code >= 500 or resp.status_code == 429,
                        )
        except SSRFError as ssrf_err:
            return DeliveryResult(
                ok=False,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                error_message=redact_secrets(f"SSRF blocked: {ssrf_err}", scrub_tokens),
                retryable=False,
            )
        except Exception as exc:
            return DeliveryResult(
                ok=False,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                error_message=redact_secrets(f"{exc.__class__.__name__}: {exc}", scrub_tokens),
                retryable=True,
            )
