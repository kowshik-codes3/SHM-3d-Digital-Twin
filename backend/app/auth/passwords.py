"""Argon2id Password Hashing, NIST SP 800-63B Strength & Context Checks, and Offline Blocklist."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re
from typing import Iterable, Optional, Set
import unicodedata

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerifyMismatchError

# OWASP / NIST tuned Argon2id parameters
_ARGON2_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)

# Precomputed valid Argon2id dummy hash so missing-user login checks run comparable CPU work
_DUMMY_ARGON2_HASH: str = _ARGON2_HASHER.hash("StructureIQ-Dummy-Timing-Guard-99!")

_BLOCKLIST_PATH = Path(__file__).resolve().parent / "common_passwords.txt"
_SEQ_ALPHA = "abcdefghijklmnopqrstuvwxyz"
_SEQ_DIGITS = "01234567890"


@lru_cache(maxsize=1)
def load_common_password_blocklist() -> frozenset[str]:
    """Load offline breached/common password corpus (MIT License, zero external network calls)."""
    words: Set[str] = set()
    if _BLOCKLIST_PATH.is_file():
        for raw_line in _BLOCKLIST_PATH.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            words.add(line.lower())
    return frozenset(words)


def normalize_password(password: str) -> str:
    """Apply NIST SP 800-63B Unicode NFC normalization cleanly."""
    return unicodedata.normalize("NFC", password or "")


def _has_long_sequential_run(lower_pw: str, min_run: int = 5) -> bool:
    for seq in (_SEQ_ALPHA, _SEQ_ALPHA[::-1], _SEQ_DIGITS, _SEQ_DIGITS[::-1]):
        for i in range(len(seq) - min_run + 1):
            if seq[i : i + min_run] in lower_pw:
                return True
    return False


def validate_password_strength(
    password: str,
    *,
    role: Optional[str] = None,
    email: Optional[str] = None,
    full_name: Optional[str] = None,
    org_id: Optional[str] = None,
    org_name: Optional[str] = None,
    extra_context: Iterable[str] = (),
) -> str:
    """Enforce NIST 800-63B length, offline blocklist, repetition, and user-context checks."""
    pw = normalize_password(password)
    if not pw:
        raise ValueError("Password cannot be empty.")

    min_len = 14 if str(role or "").strip().lower() == "org_admin" else 12
    max_len = 128
    if len(pw) < min_len:
        raise ValueError(f"Password must be at least {min_len} characters long (NIST 800-63B policy).")
    if len(pw) > max_len:
        raise ValueError(f"Password must not exceed {max_len} characters.")

    lower = pw.lower()
    if lower in load_common_password_blocklist():
        raise ValueError("Password appears on the common breached-password blocklist.")

    # Strip trailing digits/punctuation to catch trivial mutations like 'password123!'
    alpha_core = re.sub(r"[^a-z0-9]", "", lower)
    stripped_digits = re.sub(r"[0-9]+$", "", alpha_core)
    if len(stripped_digits) >= 5 and stripped_digits in load_common_password_blocklist():
        raise ValueError("Password is too similar to a known breached password.")

    if len(set(pw)) < 4 or re.search(r"(.)\1{5,}", pw):
        raise ValueError("Password contains excessive repeated characters or insufficient character variety.")

    if _has_long_sequential_run(lower, min_run=6) and len(set(lower)) <= 8:
        raise ValueError("Password relies primarily on a simple keyboard or sequential run.")

    # Context check: reject passwords embedding user/org/product identifiers
    ctx_tokens: Set[str] = {"structureiq", "digitaltwin", "kw51bridge"}
    if email:
        local = email.split("@", 1)[0].strip().lower()
        if len(local) >= 4:
            ctx_tokens.add(local)
        for tok in re.split(r"[._\-+]+", local):
            if len(tok) >= 4:
                ctx_tokens.add(tok)
    if full_name:
        for tok in re.split(r"\s+", full_name.strip().lower()):
            if len(tok) >= 4:
                ctx_tokens.add(tok)
    for raw_ctx in (org_id, org_name, *extra_context):
        if raw_ctx:
            for tok in re.split(r"[\s_\-]+", str(raw_ctx).strip().lower()):
                if len(tok) >= 4:
                    ctx_tokens.add(tok)

    for tok in ctx_tokens:
        if tok in lower:
            raise ValueError(f"Password must not contain user, organization, or application context ('{tok}').")

    return pw


def hash_password(password: str) -> str:
    """Hash normalized password with Argon2id."""
    return _ARGON2_HASHER.hash(normalize_password(password))


def verify_password(password: str, stored_hash: Optional[str]) -> bool:
    """Verify password against Argon2id hash (runs dummy verify on missing hash to equalize timing)."""
    if not stored_hash:
        verify_dummy_password(password)
        return False
    try:
        return bool(_ARGON2_HASHER.verify(stored_hash, normalize_password(password)))
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False


def verify_dummy_password(password: str = "dummy-check") -> None:
    """Execute one Argon2id verify cycle against a dummy hash for timing uniformity."""
    try:
        _ARGON2_HASHER.verify(_DUMMY_ARGON2_HASH, normalize_password(password))
    except VerifyMismatchError:
        pass
