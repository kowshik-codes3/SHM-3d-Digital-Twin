"""RFC 6238 TOTP MFA & Single-Use Recovery Codes (MultiFernet encrypted secret at rest)."""

from __future__ import annotations

import secrets
from typing import List, Tuple

import pyotp

from app.auth.jwt_tokens import sha256_hex
from app.notifications.secrets import decrypt_secret_ref, encrypt_secret


def generate_totp_secret() -> Tuple[str, str]:
    """Generate (plaintext_base32_secret, encrypted_secret_ref)."""
    secret_b32 = pyotp.random_base32()
    enc_ref = encrypt_secret(secret_b32)
    return secret_b32, enc_ref


def build_provisioning_uri(secret_b32: str, email: str, issuer: str = "StructureIQ") -> str:
    """Return standard otpauth:// URI for authenticator apps."""
    return pyotp.TOTP(secret_b32, digits=6, interval=30).provisioning_uri(name=email, issuer_name=issuer)


def verify_totp_code(encrypted_secret_ref: str, code: str, valid_window: int = 1) -> bool:
    """Decrypt MultiFernet TOTP secret and verify 6-digit RFC 6238 code."""
    clean = str(code or "").strip().replace(" ", "")
    if not clean.isdigit() or len(clean) != 6:
        return False
    secret_b32 = decrypt_secret_ref(encrypted_secret_ref)
    if not secret_b32:
        return False
    totp = pyotp.TOTP(secret_b32, digits=6, interval=30)
    return bool(totp.verify(clean, valid_window=valid_window))


def generate_recovery_codes(count: int = 8) -> Tuple[List[str], List[str]]:
    """Generate (plaintext_codes_shown_once, sha256_hashes_for_db)."""
    plain: List[str] = []
    hashes: List[str] = []
    for _ in range(count):
        c1 = secrets.token_hex(2).upper()
        c2 = secrets.token_hex(2).upper()
        c3 = secrets.token_hex(2).upper()
        code = f"{c1}-{c2}-{c3}"
        plain.append(code)
        hashes.append(sha256_hex(code))
    return plain, hashes
