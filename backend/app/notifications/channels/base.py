"""Abstract Notification Channel Contract.

Note: SMS (e.g. Twilio) is explicitly OUT OF SCOPE for Stage 7. Additional channels can
implement NotificationChannel and register into NotificationWorker without modifying AlertService.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass(frozen=True)
class DeliveryResult:
    """Normalized outcome from one channel delivery attempt."""
    ok: bool
    status_code: Optional[int] = None
    response_summary: str = ""
    latency_ms: float = 0.0
    error_message: Optional[str] = None
    retryable: bool = True


class NotificationChannel(ABC):
    """Abstract interface implemented by all outbound notification transports."""

    channel_type: str

    @abstractmethod
    async def send(
        self,
        *,
        job_id: int,
        recipient_address: Optional[str],
        payload: Dict[str, Any],
        endpoint_or_host: Optional[str] = None,
        secret_value: Optional[str] = None,
        is_test_sink: bool = False,
    ) -> DeliveryResult:
        """Deliver one notification payload and return a redacted DeliveryResult."""
