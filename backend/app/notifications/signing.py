"""HMAC-SHA256 Webhook Signing & Replay Verification (Target: 100% Line + Branch Coverage)."""

from __future__ import annotations

import hashlib
import hmac
from typing import Optional, Set, Tuple


def sign_webhook_payload(raw_body: bytes, secret: str, timestamp: int) -> str:
    """Compute canonical v1=<hex_hmac_sha256> over '{timestamp}.{raw_body}'."""
    canonical = f"{int(timestamp)}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def verify_webhook_signature(
    raw_body: bytes,
    secret: str,
    timestamp_header: Optional[str],
    signature_header: Optional[str],
    *,
    now_ts: int,
    replay_window_sec: int = 300,
    seen_signatures: Optional[Set[str]] = None,
) -> Tuple[bool, str]:
    """Verify HMAC-SHA256 webhook signature, replay window, and duplicate delivery rejection."""
    if not timestamp_header or not signature_header:
        return False, "missing_headers"
    try:
        ts = int(str(timestamp_header).strip())
    except ValueError:
        return False, "invalid_timestamp"

    if abs(int(now_ts) - ts) > int(replay_window_sec):
        return False, "expired_timestamp"

    expected = sign_webhook_payload(raw_body, secret, ts)
    sig = str(signature_header).strip()
    if not hmac.compare_digest(expected, sig):
        return False, "invalid_signature"

    replay_key = f"{ts}:{sig}"
    if seen_signatures is not None:
        if replay_key in seen_signatures:
            return False, "replayed_signature"
        seen_signatures.add(replay_key)

    return True, "ok"
