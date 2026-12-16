"""FastAPI Auth & RBAC Dependencies Enforcing Q6 Check Order, CSRF, API Keys, Session Revocation & RLS."""

from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import ipaddress
import json
import logging
import time
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt_tokens import (
    JwtValidationError,
    constant_time_equal,
    decode_access_token,
    sha256_hex,
)
from app.auth.policy import POLICIES, PolicyRule
from app.auth.rate_limit import rate_limiter
from app.core.config import settings
from app.db.models import OrgMembership, RefreshToken, User
from app.db.session import bind_tenant_context, get_app_session_maker, get_async_session_maker

logger = logging.getLogger("SHM.Auth.Deps")
_API_KEY_TOUCH_CACHE: Dict[str, Tuple[float, Optional[str]]] = {}
_API_KEY_TOUCH_TTL_SEC = 60.0

COOKIE_ACCESS = "shm_access_token"
COOKIE_REFRESH = "shm_refresh_token"
COOKIE_CSRF = "shm_csrf_token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass
class AuthPrincipal:
    """Verified caller identity, active organization tenant, role/scopes, and request telemetry."""
    principal_type: str  # "user" | "api_key"
    org_id: str
    role: Optional[str] = None
    user_id: Optional[str] = None
    email: Optional[str] = None
    full_name: Optional[str] = None
    session_id: Optional[str] = None
    api_key_id: Optional[str] = None
    api_key_name: Optional[str] = None
    scopes: List[str] = field(default_factory=list)
    bound_structure_id: Optional[str] = None
    auth_via: str = "bearer"  # "bearer" | "cookie" | "api_key"
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None


def extract_client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host)
    return "127.0.0.1"


def extract_user_agent(request: Request) -> str:
    return str(request.headers.get("user-agent", ""))[:500]


async def record_security_event(
    session: AsyncSession,
    *,
    org_id: Optional[str],
    event_type: str,
    outcome: str = "SUCCESS",
    actor_user_id: Optional[str] = None,
    actor_api_key_id: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    """Insert an immutable record into security_audit_log using SECURITY DEFINER helper."""
    try:
        await session.execute(
            text(
                "SELECT record_security_audit_event("
                ":org_id, :actor_user_id, :actor_api_key_id, :event_type, "
                ":target_type, :target_id, :ip_address, :user_agent, :outcome, CAST(:details AS jsonb)"
                ")"
            ),
            {
                "org_id": org_id,
                "actor_user_id": actor_user_id,
                "actor_api_key_id": actor_api_key_id,
                "event_type": event_type,
                "target_type": target_type,
                "target_id": target_id,
                "ip_address": ip_address,
                "user_agent": user_agent,
                "outcome": outcome,
                "details": json.dumps(details or {}, default=str),
            },
        )
    except Exception as exc:
        logger.error("Failed writing security_audit_log (%s): %s", event_type, exc)


def _ip_in_allowlist(client_ip: str, allowlist: List[str]) -> bool:
    if not allowlist:
        return True
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for cidr in allowlist:
        try:
            net = ipaddress.ip_network(str(cidr).strip(), strict=False)
            if addr in net:
                return True
        except ValueError:
            continue
    return False


async def authenticate_request(
    request: Request,
    rule: PolicyRule,
) -> AuthPrincipal:
    """Step 1 & 2 of Q6: Authenticate principal cleanly, enforce CSRF on cookies, verify active membership."""
    client_ip = extract_client_ip(request)
    user_agent = extract_user_agent(request)
    sm = get_app_session_maker()

    # Check API Key header first if present
    raw_api_key = request.headers.get("x-api-key") or request.headers.get("X-API-Key")
    if raw_api_key:
        if not rule.allow_api_scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"API keys cannot access policy '{rule.policy_id}'.",
            )
        rate_limiter.enforce(f"key:{raw_api_key[:18]}", max_requests=600, window_seconds=60.0)
        key_hash = sha256_hex(raw_api_key.strip())
        async with sm() as session:
            async with session.begin():
                row = (
                    await session.execute(
                        text("SELECT * FROM resolve_api_key_by_hash(:kh)"),
                        {"kh": key_hash},
                    )
                ).mappings().first()
                if row is None or row["revoked_at"] is not None:
                    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked API key")
                exp = row["expires_at"]
                now = datetime.datetime.now(datetime.timezone.utc)
                if exp is not None:
                    if exp.tzinfo is None:
                        exp = exp.replace(tzinfo=datetime.timezone.utc)
                    if exp <= now:
                        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key expired")
                if not _ip_in_allowlist(client_ip, list(row["ip_allowlist"] or [])):
                    await record_security_event(
                        session,
                        org_id=row["org_id"],
                        actor_api_key_id=row["id"],
                        event_type="API_KEY_IP_DENIED",
                        outcome="DENIED",
                        ip_address=client_ip,
                        user_agent=user_agent,
                        details={"policy_id": rule.policy_id},
                    )
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Client IP not in API key allow-list")

                scopes = list(row["scopes"] or [])
                if not set(scopes).intersection(rule.allow_api_scopes):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=f"API key scopes {scopes} lack access to '{rule.policy_id}'",
                    )
                req_sid = request.path_params.get("structure_id")
                bound_sid = row["structure_id"]
                if bound_sid and req_sid and bound_sid != req_sid:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="API key is restricted to a different structure",
                    )

                # Throttle DB last_used_at writes (write immediately on first use, IP change, or >=60s)
                # to prevent synchronous WAL fsync on every high-rate ingestion frame.
                mono_now = time.monotonic()
                prev_touch = _API_KEY_TOUCH_CACHE.get(str(row["id"]))
                if prev_touch is None or (mono_now - prev_touch[0]) >= _API_KEY_TOUCH_TTL_SEC or prev_touch[1] != client_ip:
                    await bind_tenant_context(session, row["org_id"])
                    await session.execute(
                        text("UPDATE api_keys SET last_used_at = :now, last_used_ip = :ip WHERE id = :kid"),
                        {"now": now, "ip": client_ip, "kid": row["id"]},
                    )
                    _API_KEY_TOUCH_CACHE[str(row["id"])] = (mono_now, client_ip)

        api_principal = AuthPrincipal(
            principal_type="api_key",
            org_id=str(row["org_id"]),
            api_key_id=str(row["id"]),
            api_key_name=str(row["name"]),
            scopes=scopes,
            bound_structure_id=bound_sid,
            auth_via="api_key",
            ip_address=client_ip,
            user_agent=user_agent,
        )
        request.state.auth_principal = api_principal
        return api_principal

    # Otherwise extract JWT from Authorization Bearer or HttpOnly cookie
    auth_header = request.headers.get("authorization") or ""
    bearer_token = ""
    auth_via = "bearer"
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header[7:].strip()
    elif COOKIE_ACCESS in request.cookies:
        bearer_token = str(request.cookies.get(COOKIE_ACCESS) or "").strip()
        auth_via = "cookie"

    if not bearer_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if auth_via == "cookie" and rule.requires_csrf_on_cookie_write and request.method.upper() not in SAFE_METHODS:
        csrf_cookie = request.cookies.get(COOKIE_CSRF)
        csrf_header = request.headers.get("x-csrf-token") or request.headers.get("X-CSRF-Token")
        if not csrf_cookie or not csrf_header or not constant_time_equal(csrf_cookie, csrf_header):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF token validation failed")

    try:
        claims = decode_access_token(bearer_token)
    except JwtValidationError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    user_id = str(claims["sub"])
    session_id = str(claims["sid"])
    token_org_id = str(claims["org"])
    requested_org_id = (request.headers.get("x-org-id") or request.headers.get("X-Org-Id") or token_org_id).strip()

    rate_limiter.enforce(f"user:{user_id}", max_requests=600, window_seconds=60.0)

    async with sm() as session:
        async with session.begin():
            user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
            if user is None or not user.is_active:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account inactive or invalid")

            sess_row = (await session.execute(select(RefreshToken).where(RefreshToken.id == session_id))).scalar_one_or_none()
            now = datetime.datetime.now(datetime.timezone.utc)
            if sess_row is None or sess_row.revoked_at is not None:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session revoked")
            exp_dt = sess_row.expires_at
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=datetime.timezone.utc)
            if exp_dt <= now:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired")

            # Q6 Step 2: Verify membership in requested organization
            membership = (
                await session.execute(
                    select(OrgMembership).where(
                        OrgMembership.user_id == user_id,
                        OrgMembership.org_id == requested_org_id,
                    )
                )
            ).scalar_one_or_none()
            if membership is None:
                await record_security_event(
                    session,
                    org_id=token_org_id,
                    actor_user_id=user_id,
                    event_type="ORG_MEMBERSHIP_DENIED",
                    outcome="DENIED",
                    target_type="ORG",
                    target_id=requested_org_id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    details={"policy_id": rule.policy_id},
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="User does not belong to requested organization",
                )

            effective_role = str(membership.role)
            # Q6 Step 3: Route role policy check
            if effective_role not in rule.roles:
                await record_security_event(
                    session,
                    org_id=requested_org_id,
                    actor_user_id=user_id,
                    event_type="RBAC_DENIED",
                    outcome="DENIED",
                    target_type="POLICY",
                    target_id=rule.policy_id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    details={"role": effective_role, "path": request.url.path},
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Role '{effective_role}' is not authorized for policy '{rule.policy_id}'",
                )

            principal = AuthPrincipal(
                principal_type="user",
                org_id=requested_org_id,
                role=effective_role,
                user_id=user.id,
                email=user.email,
                full_name=user.full_name,
                session_id=session_id,
                auth_via=auth_via,
                ip_address=client_ip,
                user_agent=user_agent,
            )
            request.state.auth_principal = principal
            return principal


def require_policy(policy_id: str) -> Any:
    """Build a declarative FastAPI Depends() enforcing AUTHZ_MATRIX policy and tagging the route."""
    if policy_id not in POLICIES:
        raise ValueError(f"Unknown AuthZ policy ID '{policy_id}' — add it to docs/AUTHZ_MATRIX.md and app.auth.policy")
    rule = POLICIES[policy_id]

    async def _policy_dependency(request: Request) -> Optional[AuthPrincipal]:
        if rule.public:
            client_ip = extract_client_ip(request)
            rate_limiter.enforce(f"pub:{client_ip}:{policy_id}", max_requests=240, window_seconds=60.0)
            return None
        return await authenticate_request(request, rule)

    _policy_dependency.__shm_policy_id__ = policy_id  # Inspected by route-registry parity test
    return Depends(_policy_dependency)


async def get_scoped_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield an shm_app DB session bound via SET LOCAL app.current_org_id to authenticated principal's org."""
    from sqlalchemy import event

    principal: Optional[AuthPrincipal] = getattr(request.state, "auth_principal", None)
    org_id = principal.org_id if principal is not None else ""
    sm = get_app_session_maker()
    async with sm() as session:
        session.info["tenant_org_id"] = org_id

        @event.listens_for(session.sync_session, "after_begin")
        def _rebind_tenant_on_begin(sync_sess: Any, _tx: Any, connection: Any) -> None:
            tid = sync_sess.info.get("tenant_org_id", "")
            connection.execute(text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(tid)})

        await bind_tenant_context(session, org_id)
        try:
            yield session
            if session.in_transaction():
                await session.commit()
        except Exception:
            if session.in_transaction():
                await session.rollback()
            raise
