"""Secrets Management: Env References, MultiFernet Encryption, Hashing & Redaction."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets as std_secrets
from typing import Iterable, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import settings

_SENSITIVE_URL_RE = re.compile(r"https?://[^\s\"']+")


def _load_multi_fernet() -> MultiFernet:
    raw = (os.environ.get("SHM_SECRETS_KEYS") or settings.SHM_SECRETS_KEYS or "").strip()
    if not raw:
        raise RuntimeError("SHM_SECRETS_KEYS is not configured; cannot encrypt or decrypt DB secrets.")
    keys = [k.strip().encode("utf-8") for k in raw.split(",") if k.strip()]
    fernets = [Fernet(k) for k in keys]
    return MultiFernet(fernets)


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a secret string using MultiFernet."""
    if not plaintext:
        raise ValueError("Cannot encrypt an empty secret")
    mf = _load_multi_fernet()
    token = mf.encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"enc:{token}"


def decrypt_secret_ref(secret_ref: Optional[str]) -> str:
    """Resolve secret from 'env:<VAR_NAME>' or decrypt 'enc:<MultiFernet>' token. Fails loudly if missing."""
    if not secret_ref or not str(secret_ref).strip():
        raise RuntimeError("Channel secret_ref is missing")
    ref = str(secret_ref).strip()
    if ref.startswith("env:"):
        var_name = ref[4:].strip()
        val = os.environ.get(var_name)
        if val is None or val == "":
            raise RuntimeError(f"Required environment secret '{var_name}' is not set")
        return val
    if ref.startswith("enc:"):
        token = ref[4:].strip().encode("utf-8")
        mf = _load_multi_fernet()
        try:
            return mf.decrypt(token).decode("utf-8")
        except InvalidToken as exc:
            raise RuntimeError("Failed to decrypt stored channel secret with active SHM_SECRETS_KEYS") from exc
    raise ValueError("secret_ref must start with 'env:' or 'enc:' (plaintext secrets in DB are forbidden)")


def mask_secret_ref(secret_ref: Optional[str]) -> Optional[str]:
    """Safe display form for API responses (never reveals decrypted secret or raw URL)."""
    if not secret_ref:
        return None
    ref = str(secret_ref).strip()
    if ref.startswith("env:"):
        return ref
    if ref.startswith("enc:"):
        return "enc:***encrypted***"
    return "***masked***"


def redact_secrets(text: str, extra_secrets: Optional[Iterable[str]] = None) -> str:
    """Scrub secret strings and URLs from logs and delivery error summaries."""
    out = str(text or "")
    for sec in extra_secrets or ():
        if sec and len(sec) >= 4:
            out = out.replace(sec, "***REDACTED***")
    out = _SENSITIVE_URL_RE.sub("***URL_REDACTED***", out)
    return out[:500]


def generate_unsubscribe_token() -> Tuple[str, str]:
    """Return (raw_url_token, sha256_hex_hash) for hashed DB storage."""
    raw = base64.urlsafe_b64encode(std_secrets.token_bytes(32)).decode("ascii").rstrip("=")
    return raw, hash_unsubscribe_token(raw)


def hash_unsubscribe_token(raw_token: str) -> str:
    """Compute canonical SHA-256 hex digest of an unsubscribe token."""
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()
