"""SMTP / Mailpit Email Channel with CRLF Injection Protection & Redacted Errors."""

from __future__ import annotations

from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import os
import time
from typing import Any, Dict, Optional

import aiosmtplib

from app.alerts.templates import assert_honest_text, reject_crlf
from app.core.config import settings
from app.notifications.secrets import redact_secrets

from .base import DeliveryResult, NotificationChannel


class SMTPEmailChannel(NotificationChannel):
    """Async SMTP transport supporting TLS/STARTTLS in prod and Mailpit in dev/test."""

    channel_type = "EMAIL"

    def __init__(
        self,
        *,
        smtp_host: Optional[str] = None,
        smtp_port: Optional[int] = None,
        smtp_user: Optional[str] = None,
        smtp_password: Optional[str] = None,
        use_tls: Optional[bool] = None,
        timeout_sec: Optional[float] = None,
        sender_address: Optional[str] = None,
    ) -> None:
        self.smtp_host = smtp_host
        self.smtp_port = smtp_port
        self.smtp_user = smtp_user
        self.smtp_password = smtp_password
        self.use_tls = use_tls
        self.timeout_sec = timeout_sec
        self.sender_address = sender_address

    async def send(
        self,
        *,
        job_id: int,
        recipient_address: Optional[str],
        payload: Dict[str, Any],
        endpoint_or_host: Optional[str] = None,
        secret_value: Optional[str] = None,
        is_test_sink: bool = False,
        attempt_no: int = 1,
    ) -> DeliveryResult:
        t0 = time.perf_counter()
        if not recipient_address or "@" not in recipient_address:
            return DeliveryResult(ok=False, error_message="Missing or invalid recipient email address", retryable=False)

        host = (self.smtp_host or endpoint_or_host or settings.SMTP_HOST).strip()
        port = int(self.smtp_port if self.smtp_port is not None else settings.SMTP_PORT)
        user = self.smtp_user if self.smtp_user is not None else settings.SMTP_USER
        password = self.smtp_password if self.smtp_password is not None else (secret_value or settings.SMTP_PASSWORD)
        use_tls = bool(self.use_tls if self.use_tls is not None else settings.SMTP_USE_TLS)
        timeout = float(self.timeout_sec if self.timeout_sec is not None else settings.SMTP_TIMEOUT_SEC)
        sender = reject_crlf(self.sender_address or settings.SMTP_FROM, "from")

        if settings.ENVIRONMENT.lower() == "production" and not is_test_sink and not use_tls:
            return DeliveryResult(ok=False, error_message="SMTP_USE_TLS=true required in production", retryable=False)

        try:
            to_addr = reject_crlf(recipient_address.strip(), "to")
            rendered = dict(payload.get("rendered") or {})
            subject = reject_crlf(str(rendered.get("subject") or f"StructureIQ Notification #{job_id}"), "subject")
            if attempt_no > 1 and not subject.startswith("[POSSIBLE DUPLICATE]"):
                subject = f"[POSSIBLE DUPLICATE] {subject}"
            plain_text = str(rendered.get("plain_text") or "")
            html_body = str(rendered.get("html_body") or f"<pre>{plain_text}</pre>")
            assert_honest_text(subject + "\n" + plain_text)
        except ValueError as val_err:
            return DeliveryResult(ok=False, error_message=str(val_err), retryable=False)

        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = to_addr
        msg["X-SHM-Delivery-Id"] = str(job_id)
        if attempt_no > 1:
            msg["X-SHM-Possible-Duplicate"] = "true"
            plain_text = f"[POSSIBLE DUPLICATE REDELIVERY attempt={attempt_no} delivery_id={job_id}]\n{plain_text}"
        msg.attach(MIMEText(plain_text, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        try:
            send_kwargs: Dict[str, Any] = {
                "hostname": host,
                "port": port,
                "timeout": timeout,
                "start_tls": use_tls,
            }
            if user and password:
                send_kwargs["username"] = user
                send_kwargs["password"] = password
            errors, resp_text = await aiosmtplib.send(msg, **send_kwargs)
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            if errors:
                return DeliveryResult(
                    ok=False,
                    status_code=550,
                    response_summary=redact_secrets(str(resp_text), [password]),
                    latency_ms=lat_ms,
                    error_message=redact_secrets(str(errors), [password]),
                    retryable=True,
                )
            return DeliveryResult(
                ok=True,
                status_code=250,
                response_summary=redact_secrets(str(resp_text or "250 OK"), [password]),
                latency_ms=lat_ms,
            )
        except Exception as exc:
            lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return DeliveryResult(
                ok=False,
                latency_ms=lat_ms,
                error_message=redact_secrets(f"{exc.__class__.__name__}: {exc}", [password] if password else None),
                retryable=True,
            )
