"""Short-Lived JWT Access Tokens (joserfc with Key Rotation) & Opaque Token / API Key Helpers."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import secrets
from typing import Any, Dict, List, Optional, Tuple
import uuid

from joserfc import jwt
from joserfc.jwk import OctKey

from app.core.config import is_production_env, settings

# Dev/test ephemeral runtime signing secret generated once per process if SHM_JWT_KEYS omitted outside prod
_DEV_EPHEMERAL_SECRET = secrets.token_urlsafe(48)


class JwtValidationError(ValueError):
    """Raised on any invalid, expired, alg=none, wrong-iss/aud, or unknown-kid JWT."""


def _load_jwt_keyset() -> Tuple[str, Dict[str, OctKey]]:
    """Resolve primary kid and key registry from SHM_JWT_KEYS env; fails loudly in prod if missing."""
    raw = (settings.SHM_JWT_KEYS or os.environ.get("SHM_JWT_KEYS", "")).strip()
    if not raw:
        if is_production_env(settings.ENVIRONMENT):
            raise RuntimeError("SHM_JWT_KEYS is required in production (expected JSON object {kid: secret}).")
        key = OctKey.import_key(_DEV_EPHEMERAL_SECRET.encode("utf-8"))
        return "dev-ephemeral-1", {"dev-ephemeral-1": key}

    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("SHM_JWT_KEYS must be a non-empty JSON object mapping kid -> secret.")

    keyring: Dict[str, OctKey] = {}
    primary_kid: Optional[str] = None
    for kid, sec in parsed.items():
        s = str(sec).strip()
        if len(s) < 32:
            raise ValueError(f"JWT signing secret for kid '{kid}' must be at least 32 characters.")
        if primary_kid is None:
            primary_kid = str(kid)
        keyring[str(kid)] = OctKey.import_key(s.encode("utf-8"))
    assert primary_kid is not None
    return primary_kid, keyring


def mint_access_token(
    *,
    user_id: str,
    email: str,
    org_id: str,
    role: str,
    session_id: str,
    ttl_seconds: Optional[int] = None,
    signing_kid: Optional[str] = None,
) -> Tuple[str, datetime.datetime]:
    """Mint a short-lived signed HS256 JWT access token with strict iss/aud/kid claims."""
    primary_kid, keyring = _load_jwt_keyset()
    kid = signing_kid or primary_kid
    if kid not in keyring:
        raise JwtValidationError(f"Unknown signing kid '{kid}'")

    now = datetime.datetime.now(datetime.timezone.utc)
    ttl = int(ttl_seconds if ttl_seconds is not None else settings.JWT_ACCESS_TTL_SECONDS)
    exp = now + datetime.timedelta(seconds=ttl)

    header = {"alg": "HS256", "typ": "JWT", "kid": kid}
    claims: Dict[str, Any] = {
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "sub": user_id,
        "email": email,
        "org": org_id,
        "role": role,
        "sid": session_id,
        "jti": uuid.uuid4().hex,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    token_str = jwt.encode(header, claims, keyring[kid], algorithms=["HS256"])
    return token_str, exp


def decode_access_token(token: str) -> Dict[str, Any]:
    """Verify JWT signature, alg != none, kid, exp, iss, and aud strictly."""
    if not token or token.count(".") != 2:
        raise JwtValidationError("Malformed JWT")

    # Pre-check header before crypto so alg=none or invalid header is explicitly rejected
    try:
        import base64
        hdr_b64 = token.split(".")[0]
        pad = "=" * (-len(hdr_b64) % 4)
        hdr = json.loads(base64.urlsafe_b64decode(hdr_b64 + pad).decode("utf-8"))
    except Exception as exc:
        raise JwtValidationError(f"Malformed JWT header: {exc}") from exc

    alg = str(hdr.get("alg", "")).strip()
    if alg.lower() == "none" or alg != "HS256":
        raise JwtValidationError(f"Forbidden or unsupported JWT algorithm: {alg!r}")

    kid = hdr.get("kid")
    _, keyring = _load_jwt_keyset()
    if kid is None or str(kid) not in keyring:
        raise JwtValidationError(f"Unknown or missing JWT key identifier (kid={kid!r})")

    try:
        decoded = jwt.decode(token, keyring[str(kid)], algorithms=["HS256"])
        claims_obj = decoded.claims
        req = jwt.JWTClaimsRegistry(
            iss={"essential": True, "value": settings.JWT_ISSUER},
            aud={"essential": True, "value": settings.JWT_AUDIENCE},
            sub={"essential": True},
            org={"essential": True},
            role={"essential": True},
            sid={"essential": True},
            exp={"essential": True},
        )
        req.validate(claims_obj)
    except Exception as exc:
        raise JwtValidationError(f"JWT verification failed: {exc}") from exc

    return dict(claims_obj)


def generate_opaque_token(n_bytes: int = 48) -> Tuple[str, str]:
    """Generate (raw_secret, sha256_hex) pair."""
    raw = secrets.token_urlsafe(n_bytes)
    return raw, sha256_hex(raw)


def generate_api_key() -> Tuple[str, str, str]:
    """Generate (full_secret, key_prefix, sha256_hex) in shmk_<prefix>_<secret> format."""
    prefix = f"shmk_{secrets.token_hex(6)}"
    secret_part = secrets.token_urlsafe(32)
    full_key = f"{prefix}_{secret_part}"
    return full_key, prefix, sha256_hex(full_key)


def sha256_hex(value: str) -> str:
    """Compute SHA-256 hex digest of a secret token or key."""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def constant_time_equal(a: Optional[str], b: Optional[str]) -> bool:
    if a is None or b is None:
        return False
    return hmac.compare_digest(str(a), str(b))
