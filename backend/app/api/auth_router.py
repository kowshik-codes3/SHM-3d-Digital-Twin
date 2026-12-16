"""Stage 8 Auth, Sessions, MFA, Organization IAM, API Keys, Security Audit & WS Ticket Endpoints."""

from __future__ import annotations

import datetime
import ipaddress
import secrets
from typing import Any, Dict, List, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import (
    COOKIE_ACCESS,
    COOKIE_CSRF,
    COOKIE_REFRESH,
    AuthPrincipal,
    extract_client_ip,
    extract_user_agent,
    get_scoped_session,
    record_security_event,
    require_policy,
)
from app.auth.jwt_tokens import (
    constant_time_equal,
    generate_api_key,
    generate_opaque_token,
    mint_access_token,
    sha256_hex,
)
from app.auth.mfa import (
    build_provisioning_uri,
    generate_recovery_codes,
    generate_totp_secret,
    verify_totp_code,
)
from app.auth.passwords import (
    hash_password,
    validate_password_strength,
    verify_dummy_password,
    verify_password,
)
from app.auth.policy import ALL_ROLES
from app.auth.rate_limit import rate_limiter
from app.core.config import is_production_env, settings
from app.db.models import (
    ApiKey,
    AuthActionToken,
    NotificationJob,
    Org,
    OrgMembership,
    RefreshToken,
    SecurityAuditLog,
    Structure,
    User,
    UserRecoveryCode,
    WsTicket,
)
from app.db.session import bind_tenant_context, get_app_session_maker

router = APIRouter(tags=["Stage 8 Auth, IAM & Security"])


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=1, max_length=256)
    org_id: Optional[str] = Field(None, max_length=64)
    totp_code: Optional[str] = Field(None, max_length=32)
    recovery_code: Optional[str] = Field(None, max_length=32)
    return_tokens_in_body: bool = False


class RefreshRequest(BaseModel):
    refresh_token: Optional[str] = None
    return_tokens_in_body: bool = False


class SwitchOrgRequest(BaseModel):
    org_id: str = Field(..., min_length=1, max_length=64)


class PasswordResetRequestBody(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)


class PasswordResetConfirmBody(BaseModel):
    token: str = Field(..., min_length=16, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)


class InvitationCreateBody(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    role: str = Field(..., description="org_admin | engineer | maintenance | viewer")
    full_name: Optional[str] = Field(None, max_length=255)


class InvitationAcceptBody(BaseModel):
    token: str = Field(..., min_length=16, max_length=256)
    full_name: str = Field(..., min_length=2, max_length=255)
    password: str = Field(..., min_length=1, max_length=256)


class MemberRoleUpdateBody(BaseModel):
    role: str = Field(..., description="org_admin | engineer | maintenance | viewer")


class OrgSettingsUpdateBody(BaseModel):
    require_admin_mfa: Optional[bool] = None
    retention_raw_days: Optional[int] = Field(None, ge=1, le=3650)


class MfaVerifyBody(BaseModel):
    code: str = Field(..., min_length=6, max_length=12)


class MfaDisableBody(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)
    code: str = Field(..., min_length=6, max_length=12)


class ApiKeyCreateBody(BaseModel):
    name: str = Field(..., min_length=2, max_length=128)
    structure_id: Optional[str] = Field(None, max_length=64)
    scopes: List[str] = Field(default_factory=lambda: ["ingest"])
    ip_allowlist: List[str] = Field(default_factory=list)
    expires_days: Optional[int] = Field(default=365, ge=1, le=3650)


class ApiKeyRotateBody(BaseModel):
    revoke_old_immediately: bool = False


class WsTicketCreateBody(BaseModel):
    structure_id: str = Field(..., min_length=1, max_length=64)


def _set_auth_cookies(response: Response, access_jwt: str, refresh_raw: str, csrf_raw: str) -> None:
    secure = is_production_env(settings.ENVIRONMENT)
    response.set_cookie(
        key=COOKIE_ACCESS,
        value=access_jwt,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=settings.JWT_ACCESS_TTL_SECONDS,
        path="/",
    )
    response.set_cookie(
        key=COOKIE_REFRESH,
        value=refresh_raw,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=settings.JWT_REFRESH_TTL_SECONDS,
        path="/",
    )
    response.set_cookie(
        key=COOKIE_CSRF,
        value=csrf_raw,
        httponly=False,
        secure=secure,
        samesite="lax",
        max_age=settings.JWT_REFRESH_TTL_SECONDS,
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    for cname in (COOKIE_ACCESS, COOKIE_REFRESH, COOKIE_CSRF):
        response.delete_cookie(key=cname, path="/")


async def _issue_session_tokens(
    session: AsyncSession,
    *,
    user: User,
    org_id: str,
    role: str,
    family_id: Optional[str] = None,
    ip_address: str,
    user_agent: str,
) -> tuple[str, str, str, str, datetime.datetime]:
    now = datetime.datetime.now(datetime.timezone.utc)
    sess_id = f"ses_{uuid.uuid4().hex[:20]}"
    fam_id = family_id or f"fam_{uuid.uuid4().hex[:16]}"
    refresh_raw, refresh_hash = generate_opaque_token(48)
    csrf_raw, csrf_hash = generate_opaque_token(24)
    refresh_exp = now + datetime.timedelta(seconds=settings.JWT_REFRESH_TTL_SECONDS)

    session.add(
        RefreshToken(
            id=sess_id,
            family_id=fam_id,
            user_id=user.id,
            active_org_id=org_id,
            token_hash=refresh_hash,
            csrf_token_hash=csrf_hash,
            issued_at=now,
            expires_at=refresh_exp,
            ip_address=ip_address,
            user_agent=user_agent,
        )
    )
    access_jwt, _ = mint_access_token(
        user_id=user.id,
        email=user.email,
        org_id=org_id,
        role=role,
        session_id=sess_id,
    )
    return access_jwt, refresh_raw, csrf_raw, sess_id, refresh_exp


async def _consume_recovery_code(session: AsyncSession, user_id: str, code: str) -> bool:
    ch = sha256_hex(code.strip().upper())
    row = (
        await session.execute(
            select(UserRecoveryCode).where(
                UserRecoveryCode.user_id == user_id,
                UserRecoveryCode.code_hash == ch,
                UserRecoveryCode.used_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    row.used_at = datetime.datetime.now(datetime.timezone.utc)
    return True


@router.post("/auth/login")
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    _pub: Any = require_policy("auth.session_public"),
) -> Dict[str, Any]:
    client_ip = extract_client_ip(request)
    user_agent = extract_user_agent(request)
    rate_limiter.enforce(f"login_ip:{client_ip}", max_requests=30, window_seconds=300.0)

    clean_email = body.email.strip().lower()
    rate_limiter.enforce(f"login_email:{clean_email}", max_requests=20, window_seconds=300.0)

    sm = get_app_session_maker()
    now = datetime.datetime.now(datetime.timezone.utc)

    abort_exc: Optional[HTTPException] = None
    async with sm() as session:
        async with session.begin():
            user = (await session.execute(select(User).where(User.email == clean_email))).scalar_one_or_none()
            if user is None:
                verify_dummy_password(body.password)
                await record_security_event(
                    session,
                    org_id=None,
                    event_type="LOGIN_FAILED",
                    outcome="FAILURE",
                    target_type="USER_EMAIL",
                    target_id=clean_email,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    details={"reason": "invalid_credentials"},
                )
                abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email, password, or verification code.")
            else:
                # Lockout check returns uniform error so enumeration is prevented
                locked_until = user.locked_until
                if locked_until is not None and locked_until.tzinfo is None:
                    locked_until = locked_until.replace(tzinfo=datetime.timezone.utc)
                if locked_until is not None and locked_until > now:
                    verify_dummy_password(body.password)
                    await record_security_event(
                        session,
                        org_id=user.org_id,
                        actor_user_id=user.id,
                        event_type="LOGIN_BLOCKED_LOCKOUT",
                        outcome="DENIED",
                        target_type="USER",
                        target_id=user.id,
                        ip_address=client_ip,
                        user_agent=user_agent,
                    )
                    abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email, password, or verification code.")
                elif not user.is_active or not verify_password(body.password, user.password_hash):
                    user.failed_login_attempts = int(user.failed_login_attempts or 0) + 1
                    if user.failed_login_attempts >= settings.LOGIN_LOCKOUT_THRESHOLD:
                        user.locked_until = now + datetime.timedelta(seconds=settings.LOGIN_LOCKOUT_SECONDS)
                        ev_t = "ACCOUNT_LOCKED"
                    else:
                        ev_t = "LOGIN_FAILED"
                    await record_security_event(
                        session,
                        org_id=user.org_id,
                        actor_user_id=user.id,
                        event_type=ev_t,
                        outcome="FAILURE",
                        target_type="USER",
                        target_id=user.id,
                        ip_address=client_ip,
                        user_agent=user_agent,
                        details={"failed_attempts": user.failed_login_attempts},
                    )
                    abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email, password, or verification code.")
                else:
                    # Select organization membership
                    mems = list((await session.execute(select(OrgMembership).where(OrgMembership.user_id == user.id))).scalars().all())
                    target_mem = None
                    if mems:
                        if body.org_id:
                            for m in mems:
                                if m.org_id == body.org_id:
                                    target_mem = m
                                    break
                        else:
                            target_mem = next((m for m in mems if m.org_id == user.org_id), mems[0])

                    if target_mem is None:
                        abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email, password, or verification code.")
                    else:
                        org_row = (await session.execute(select(Org).where(Org.id == target_mem.org_id))).scalar_one()

                        # Check TOTP MFA if enabled on user (or required for org_admin if secret is enrolled)
                        if user.mfa_enabled:
                            mfa_ok = False
                            if body.totp_code and user.mfa_secret_enc:
                                mfa_ok = verify_totp_code(user.mfa_secret_enc, body.totp_code)
                            elif body.recovery_code:
                                mfa_ok = await _consume_recovery_code(session, user.id, body.recovery_code)
                            if not mfa_ok:
                                await record_security_event(
                                    session,
                                    org_id=target_mem.org_id,
                                    actor_user_id=user.id,
                                    event_type="LOGIN_MFA_FAILED",
                                    outcome="FAILURE",
                                    target_type="USER",
                                    target_id=user.id,
                                    ip_address=client_ip,
                                    user_agent=user_agent,
                                )
                                abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email, password, or verification code.")

                        if abort_exc is None:
                            user.failed_login_attempts = 0
                            user.locked_until = None
                            user.last_login_at = now

                            access_jwt, refresh_raw, csrf_raw, sess_id, refresh_exp = await _issue_session_tokens(
                                session,
                                user=user,
                                org_id=target_mem.org_id,
                                role=target_mem.role,
                                ip_address=client_ip,
                                user_agent=user_agent,
                            )
                            await record_security_event(
                                session,
                                org_id=target_mem.org_id,
                                actor_user_id=user.id,
                                event_type="LOGIN_SUCCESS",
                                outcome="SUCCESS",
                                target_type="SESSION",
                                target_id=sess_id,
                                ip_address=client_ip,
                                user_agent=user_agent,
                            )

    if abort_exc is not None:
        raise abort_exc

    _set_auth_cookies(response, access_jwt, refresh_raw, csrf_raw)
    out: Dict[str, Any] = {
        "authenticated": True,
        "user": {
            "id": user.id,
            "email": user.email,
            "full_name": user.full_name,
            "mfa_enabled": bool(user.mfa_enabled),
            "mfa_setup_required": bool(org_row.require_admin_mfa and target_mem.role == "org_admin" and not user.mfa_enabled),
        },
        "active_org_id": target_mem.org_id,
        "role": target_mem.role,
        "session_id": sess_id,
        "csrf_token": csrf_raw,
        "expires_at": refresh_exp.isoformat(),
    }
    if body.return_tokens_in_body:
        out["access_token"] = access_jwt
        out["refresh_token"] = refresh_raw
    return out


@router.post("/auth/refresh")
async def refresh_session(
    request: Request,
    response: Response,
    body: Optional[RefreshRequest] = None,
    _pub: Any = require_policy("auth.session_public"),
) -> Dict[str, Any]:
    client_ip = extract_client_ip(request)
    user_agent = extract_user_agent(request)
    has_body_refresh = bool(body and body.refresh_token and body.refresh_token.strip())
    from_cookie = COOKIE_REFRESH in request.cookies and not has_body_refresh
    raw_refresh = str(
        (body.refresh_token if has_body_refresh else None) or request.cookies.get(COOKIE_REFRESH) or ""
    ).strip()
    if not raw_refresh:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing refresh token")

    if from_cookie:
        csrf_cookie = request.cookies.get(COOKIE_CSRF)
        csrf_header = request.headers.get("x-csrf-token") or request.headers.get("X-CSRF-Token")
        if not csrf_cookie or not csrf_header or not constant_time_equal(csrf_cookie, csrf_header):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="CSRF token validation failed")

    r_hash = sha256_hex(raw_refresh)
    now = datetime.datetime.now(datetime.timezone.utc)
    sm = get_app_session_maker()

    abort_exc: Optional[HTTPException] = None
    async with sm() as session:
        async with session.begin():
            tok_row = (await session.execute(select(RefreshToken).where(RefreshToken.token_hash == r_hash))).scalar_one_or_none()
            if tok_row is None:
                abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")
            elif tok_row.revoked_at is not None:
                # Reuse detection: revoke ALL active tokens in the family
                fam_rows = list(
                    (
                        await session.execute(
                            select(RefreshToken).where(
                                RefreshToken.family_id == tok_row.family_id,
                                RefreshToken.revoked_at.is_(None),
                            )
                        )
                    ).scalars().all()
                )
                for fr in fam_rows:
                    fr.revoked_at = now
                    fr.revoked_reason = "refresh_token_reuse_detected"
                await record_security_event(
                    session,
                    org_id=tok_row.active_org_id,
                    actor_user_id=tok_row.user_id,
                    event_type="REFRESH_TOKEN_REUSE_DETECTED",
                    outcome="DENIED",
                    target_type="SESSION_FAMILY",
                    target_id=tok_row.family_id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
                abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token reuse detected; session family revoked")
            else:
                exp = tok_row.expires_at
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=datetime.timezone.utc)
                if exp <= now:
                    tok_row.revoked_at = now
                    tok_row.revoked_reason = "expired"
                    abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token expired")
                else:
                    user = (await session.execute(select(User).where(User.id == tok_row.user_id))).scalar_one_or_none()
                    if user is None or not user.is_active:
                        tok_row.revoked_at = now
                        tok_row.revoked_reason = "account_inactive"
                        abort_exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account inactive")
                    else:
                        mem = (
                            await session.execute(
                                select(OrgMembership).where(
                                    OrgMembership.user_id == user.id,
                                    OrgMembership.org_id == tok_row.active_org_id,
                                )
                            )
                        ).scalar_one_or_none()
                        if mem is None:
                            tok_row.revoked_at = now
                            tok_row.revoked_reason = "membership_removed"
                            abort_exc = HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Organization membership no longer valid")
                        else:
                            access_jwt, new_refresh, new_csrf, new_sess_id, refresh_exp = await _issue_session_tokens(
                                session,
                                user=user,
                                org_id=mem.org_id,
                                role=mem.role,
                                family_id=tok_row.family_id,
                                ip_address=client_ip,
                                user_agent=user_agent,
                            )
                            tok_row.revoked_at = now
                            tok_row.revoked_reason = "rotated"
                            tok_row.replaced_by_id = new_sess_id

    if abort_exc is not None:
        raise abort_exc

    _set_auth_cookies(response, access_jwt, new_refresh, new_csrf)
    out: Dict[str, Any] = {
        "refreshed": True,
        "session_id": new_sess_id,
        "active_org_id": mem.org_id,
        "role": mem.role,
        "csrf_token": new_csrf,
        "expires_at": refresh_exp.isoformat(),
    }
    if body and body.return_tokens_in_body:
        out["access_token"] = access_jwt
        out["refresh_token"] = new_refresh
    return out


@router.post("/auth/logout")
async def logout(
    response: Response,
    principal: AuthPrincipal = require_policy("auth.logout"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc)
    if principal.session_id:
        row = (await session.execute(select(RefreshToken).where(RefreshToken.id == principal.session_id))).scalar_one_or_none()
        if row is not None and row.revoked_at is None:
            row.revoked_at = now
            row.revoked_reason = "user_logout"
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="LOGOUT",
        target_type="SESSION",
        target_id=principal.session_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    _clear_auth_cookies(response)
    return {"logged_out": True}


@router.post("/auth/logout-all")
async def logout_all(
    response: Response,
    principal: AuthPrincipal = require_policy("auth.logout"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = list(
        (
            await session.execute(
                select(RefreshToken).where(
                    RefreshToken.user_id == principal.user_id,
                    RefreshToken.revoked_at.is_(None),
                )
            )
        ).scalars().all()
    )
    for r in rows:
        r.revoked_at = now
        r.revoked_reason = "logout_all"
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="LOGOUT_ALL",
        target_type="USER",
        target_id=principal.user_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"revoked_sessions": len(rows)},
    )
    _clear_auth_cookies(response)
    return {"logged_out_all": True, "revoked_count": len(rows)}


@router.get("/auth/me")
async def get_me(
    principal: AuthPrincipal = require_policy("auth.self_session"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    user = (await session.execute(select(User).where(User.id == principal.user_id))).scalar_one()
    mem_rows = (
        await session.execute(
            select(OrgMembership, Org)
            .join(Org, Org.id == OrgMembership.org_id)
            .where(OrgMembership.user_id == user.id)
        )
    ).all()
    return {
        "user": {
            "id": user.id,
            "email": user.email,
            "full_name": user.full_name,
            "mfa_enabled": bool(user.mfa_enabled),
        },
        "active_org_id": principal.org_id,
        "role": principal.role,
        "session_id": principal.session_id,
        "memberships": [
            {
                "org_id": o.id,
                "org_name": o.name,
                "role": m.role,
                "require_admin_mfa": bool(o.require_admin_mfa),
            }
            for m, o in mem_rows
        ],
    }


@router.get("/auth/sessions")
async def list_sessions(
    principal: AuthPrincipal = require_policy("auth.self_session"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    now = datetime.datetime.now(datetime.timezone.utc)
    rows = list(
        (
            await session.execute(
                select(RefreshToken)
                .where(
                    RefreshToken.user_id == principal.user_id,
                    RefreshToken.revoked_at.is_(None),
                    RefreshToken.expires_at > now,
                )
                .order_by(desc(RefreshToken.issued_at))
            )
        ).scalars().all()
    )
    return {
        "sessions": [
            {
                "id": r.id,
                "active_org_id": r.active_org_id,
                "issued_at": r.issued_at.isoformat(),
                "expires_at": r.expires_at.isoformat(),
                "ip_address": r.ip_address,
                "user_agent": r.user_agent,
                "current": r.id == principal.session_id,
            }
            for r in rows
        ]
    }


@router.delete("/auth/sessions/{session_id}")
async def revoke_session(
    session_id: str,
    principal: AuthPrincipal = require_policy("auth.self_mfa"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    row = (
        await session.execute(
            select(RefreshToken).where(RefreshToken.id == session_id, RefreshToken.user_id == principal.user_id)
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    row.revoked_at = datetime.datetime.now(datetime.timezone.utc)
    row.revoked_reason = "revoked_by_user"
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="SESSION_REVOKED",
        target_type="SESSION",
        target_id=session_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    return {"revoked": True, "session_id": session_id}


@router.post("/auth/switch-org")
async def switch_org(
    body: SwitchOrgRequest,
    response: Response,
    principal: AuthPrincipal = require_policy("auth.self_mfa"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    mem = (
        await session.execute(
            select(OrgMembership).where(
                OrgMembership.user_id == principal.user_id,
                OrgMembership.org_id == body.org_id,
            )
        )
    ).scalar_one_or_none()
    if mem is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not a member of target organization")

    user = (await session.execute(select(User).where(User.id == principal.user_id))).scalar_one()
    old_sess = (
        await session.execute(select(RefreshToken).where(RefreshToken.id == principal.session_id))
    ).scalar_one_or_none()
    fam_id = old_sess.family_id if old_sess else None
    if old_sess is not None:
        old_sess.revoked_at = datetime.datetime.now(datetime.timezone.utc)
        old_sess.revoked_reason = "switched_org"

    access_jwt, new_refresh, new_csrf, new_sess_id, refresh_exp = await _issue_session_tokens(
        session,
        user=user,
        org_id=mem.org_id,
        role=mem.role,
        family_id=fam_id,
        ip_address=principal.ip_address or "127.0.0.1",
        user_agent=principal.user_agent or "",
    )
    if old_sess is not None:
        old_sess.replaced_by_id = new_sess_id

    await record_security_event(
        session,
        org_id=mem.org_id,
        actor_user_id=user.id,
        event_type="ORG_SWITCHED",
        target_type="ORG",
        target_id=mem.org_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    _set_auth_cookies(response, access_jwt, new_refresh, new_csrf)
    return {
        "active_org_id": mem.org_id,
        "role": mem.role,
        "session_id": new_sess_id,
        "csrf_token": new_csrf,
        "expires_at": refresh_exp.isoformat(),
    }


@router.post("/auth/password-reset/request", status_code=status.HTTP_202_ACCEPTED)
async def request_password_reset(
    body: PasswordResetRequestBody,
    request: Request,
    _pub: Any = require_policy("auth.recovery_invite"),
) -> Dict[str, Any]:
    client_ip = extract_client_ip(request)
    user_agent = extract_user_agent(request)
    rate_limiter.enforce(f"pwreset_ip:{client_ip}", max_requests=10, window_seconds=300.0)
    clean_email = body.email.strip().lower()
    now = datetime.datetime.now(datetime.timezone.utc)
    sm = get_app_session_maker()

    async with sm() as session:
        async with session.begin():
            user = (await session.execute(select(User).where(User.email == clean_email))).scalar_one_or_none()
            if user is not None and user.is_active:
                await bind_tenant_context(session, user.org_id)
                raw_tok, tok_hash = generate_opaque_token(32)
                exp = now + datetime.timedelta(minutes=settings.PASSWORD_RESET_TTL_MINUTES)
                session.add(
                    AuthActionToken(
                        token_type="PASSWORD_RESET",
                        org_id=user.org_id,
                        user_id=user.id,
                        email=clean_email,
                        token_hash=tok_hash,
                        expires_at=exp,
                        created_by=user.id,
                    )
                )
                base_url = settings.get_public_base_url()
                reset_link = f"{base_url}/reset-password?token={raw_tok}"
                session.add(
                    NotificationJob(
                        org_id=user.org_id,
                        channel_type="MAILPIT" if not is_production_env(settings.ENVIRONMENT) else "EMAIL",
                        recipient_address=clean_email,
                        idempotency_key=f"pwreset:{tok_hash[:24]}",
                        reason_tag="password_reset",
                        source_mode="live",
                        run_namespace="auth",
                        payload={
                            "subject": "StructureIQ Password Reset",
                            "text_body": f"Use this single-use link within {settings.PASSWORD_RESET_TTL_MINUTES} minutes: {reset_link}",
                            "html_body": f"<p>Reset your StructureIQ password (expires in {settings.PASSWORD_RESET_TTL_MINUTES} min): <a href=\"{reset_link}\">Reset Password</a></p>",
                            "action_token_preview": raw_tok if str(settings.ENVIRONMENT).lower() in ("test", "testing") else None,
                        },
                        status="QUEUED",
                        next_attempt_at=now,
                    )
                )
                await record_security_event(
                    session,
                    org_id=user.org_id,
                    actor_user_id=user.id,
                    event_type="PASSWORD_RESET_REQUESTED",
                    target_type="USER",
                    target_id=user.id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                )
    return {"accepted": True, "message": "If an active account exists for that email, a reset link has been queued."}


@router.post("/auth/password-reset/confirm")
async def confirm_password_reset(
    body: PasswordResetConfirmBody,
    request: Request,
    _pub: Any = require_policy("auth.recovery_invite"),
) -> Dict[str, Any]:
    client_ip = extract_client_ip(request)
    user_agent = extract_user_agent(request)
    t_hash = sha256_hex(body.token.strip())
    now = datetime.datetime.now(datetime.timezone.utc)
    sm = get_app_session_maker()

    async with sm() as session:
        async with session.begin():
            tok_meta = (
                await session.execute(text("SELECT * FROM resolve_auth_action_token_by_hash(:th)"), {"th": t_hash})
            ).mappings().first()
            if tok_meta is None or tok_meta["token_type"] != "PASSWORD_RESET" or tok_meta["used_at"] is not None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or already-used reset token")
            exp = tok_meta["expires_at"]
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=datetime.timezone.utc)
            if exp <= now:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Reset token expired")

            await bind_tenant_context(session, tok_meta["org_id"])
            tok_row = (await session.execute(select(AuthActionToken).where(AuthActionToken.id == tok_meta["id"]))).scalar_one()
            user = (await session.execute(select(User).where(User.id == tok_row.user_id))).scalar_one()
            mems = list((await session.execute(select(OrgMembership).where(OrgMembership.user_id == user.id))).scalars().all())
            highest_role = "org_admin" if any(m.role == "org_admin" for m in mems) else None

            try:
                validate_password_strength(
                    body.new_password,
                    role=highest_role,
                    email=user.email,
                    full_name=user.full_name,
                    org_id=tok_row.org_id,
                )
            except ValueError as err:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err)) from err

            tok_row.used_at = now
            user.password_hash = hash_password(body.new_password)
            user.password_changed_at = now
            user.failed_login_attempts = 0
            user.locked_until = None

            # Revoke all active sessions on password reset
            sess_rows = list(
                (await session.execute(select(RefreshToken).where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)))).scalars().all()
            )
            for s_row in sess_rows:
                s_row.revoked_at = now
                s_row.revoked_reason = "password_reset"

            await record_security_event(
                session,
                org_id=tok_row.org_id,
                actor_user_id=user.id,
                event_type="PASSWORD_RESET_COMPLETED",
                target_type="USER",
                target_id=user.id,
                ip_address=client_ip,
                user_agent=user_agent,
            )
    return {"reset": True}


@router.post("/auth/invitations/accept")
async def accept_invitation(
    body: InvitationAcceptBody,
    request: Request,
    _pub: Any = require_policy("auth.recovery_invite"),
) -> Dict[str, Any]:
    client_ip = extract_client_ip(request)
    user_agent = extract_user_agent(request)
    t_hash = sha256_hex(body.token.strip())
    now = datetime.datetime.now(datetime.timezone.utc)
    sm = get_app_session_maker()

    async with sm() as session:
        async with session.begin():
            tok_meta = (
                await session.execute(text("SELECT * FROM resolve_auth_action_token_by_hash(:th)"), {"th": t_hash})
            ).mappings().first()
            if tok_meta is None or tok_meta["token_type"] != "INVITE" or tok_meta["used_at"] is not None:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or already-used invitation token")
            exp = tok_meta["expires_at"]
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=datetime.timezone.utc)
            if exp <= now:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invitation token expired")

            await bind_tenant_context(session, tok_meta["org_id"])
            tok_row = (await session.execute(select(AuthActionToken).where(AuthActionToken.id == tok_meta["id"]))).scalar_one()
            invited_role = tok_row.invited_role or "viewer"
            try:
                validate_password_strength(
                    body.password,
                    role=invited_role,
                    email=tok_row.email,
                    full_name=body.full_name,
                    org_id=tok_row.org_id,
                )
            except ValueError as err:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err)) from err

            user = (await session.execute(select(User).where(User.email == tok_row.email))).scalar_one_or_none()
            if user is None:
                user = User(
                    id=f"usr_{uuid.uuid4().hex[:16]}",
                    org_id=tok_row.org_id,
                    email=tok_row.email,
                    full_name=body.full_name.strip(),
                    role=invited_role,
                    password_hash=hash_password(body.password),
                    is_active=True,
                    is_verified=True,
                    password_changed_at=now,
                )
                session.add(user)
                await session.flush()
            else:
                user.full_name = body.full_name.strip()
                user.password_hash = hash_password(body.password)
                user.is_active = True
                user.is_verified = True
                user.password_changed_at = now

            mem = (
                await session.execute(
                    select(OrgMembership).where(OrgMembership.org_id == tok_row.org_id, OrgMembership.user_id == user.id)
                )
            ).scalar_one_or_none()
            if mem is None:
                session.add(
                    OrgMembership(
                        org_id=tok_row.org_id,
                        user_id=user.id,
                        role=invited_role,
                        created_by=tok_row.created_by,
                    )
                )
            else:
                mem.role = invited_role
            tok_row.used_at = now

            await record_security_event(
                session,
                org_id=tok_row.org_id,
                actor_user_id=user.id,
                event_type="INVITATION_ACCEPTED",
                target_type="USER",
                target_id=user.id,
                ip_address=client_ip,
                user_agent=user_agent,
                details={"role": invited_role},
            )
    return {"accepted": True, "user_id": user.id, "org_id": tok_row.org_id, "role": invited_role}


@router.post("/auth/mfa/setup")
async def setup_mfa(
    principal: AuthPrincipal = require_policy("auth.self_mfa"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    user = (await session.execute(select(User).where(User.id == principal.user_id))).scalar_one()
    secret_b32, enc_ref = generate_totp_secret()
    user.mfa_secret_enc = enc_ref
    uri = build_provisioning_uri(secret_b32, user.email)
    return {"provisioning_uri": uri, "secret": secret_b32}


@router.post("/auth/mfa/enable")
async def enable_mfa(
    body: MfaVerifyBody,
    principal: AuthPrincipal = require_policy("auth.self_mfa"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    user = (await session.execute(select(User).where(User.id == principal.user_id))).scalar_one()
    if not user.mfa_secret_enc or not verify_totp_code(user.mfa_secret_enc, body.code):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid TOTP verification code")

    # Clear unused old recovery codes & mint 8 new ones
    old_codes = list((await session.execute(select(UserRecoveryCode).where(UserRecoveryCode.user_id == user.id))).scalars().all())
    for oc in old_codes:
        await session.delete(oc)

    plain_codes, hashed_codes = generate_recovery_codes(8)
    for ch in hashed_codes:
        session.add(UserRecoveryCode(user_id=user.id, code_hash=ch))
    user.mfa_enabled = True

    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=user.id,
        event_type="MFA_ENABLED",
        target_type="USER",
        target_id=user.id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    return {"mfa_enabled": True, "recovery_codes": plain_codes}


@router.post("/auth/mfa/disable")
async def disable_mfa(
    body: MfaDisableBody,
    principal: AuthPrincipal = require_policy("auth.self_mfa"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    org_row = (await session.execute(select(Org).where(Org.id == principal.org_id))).scalar_one()
    if org_row.require_admin_mfa and principal.role == "org_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Organization policy mandates MFA for org_admin")
    user = (await session.execute(select(User).where(User.id == principal.user_id))).scalar_one()
    if not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid password")
    if not user.mfa_secret_enc or not verify_totp_code(user.mfa_secret_enc, body.code):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid TOTP code")
    user.mfa_enabled = False
    user.mfa_secret_enc = None
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=user.id,
        event_type="MFA_DISABLED",
        target_type="USER",
        target_id=user.id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    return {"mfa_enabled": False}


# ── Organization Members, Invitations & Settings (org_admin only) ───────────────


@router.get("/api/v1/orgs/members")
async def list_org_members(
    principal: AuthPrincipal = require_policy("org.admin_iam"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    rows = (
        await session.execute(
            select(OrgMembership, User)
            .join(User, User.id == OrgMembership.user_id)
            .where(OrgMembership.org_id == principal.org_id)
            .order_by(User.email.asc())
        )
    ).all()
    return {
        "org_id": principal.org_id,
        "members": [
            {
                "user_id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "role": m.role,
                "is_active": u.is_active,
                "mfa_enabled": u.mfa_enabled,
                "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
            }
            for m, u in rows
        ],
    }


@router.patch("/api/v1/orgs/members/{user_id}")
async def update_org_member_role(
    user_id: str,
    body: MemberRoleUpdateBody,
    principal: AuthPrincipal = require_policy("org.admin_iam"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    if body.role not in ALL_ROLES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid role '{body.role}'")
    mem = (
        await session.execute(
            select(OrgMembership).where(OrgMembership.org_id == principal.org_id, OrgMembership.user_id == user_id)
        )
    ).scalar_one_or_none()
    if mem is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")

    if mem.role == "org_admin" and body.role != "org_admin":
        admin_cnt = (
            await session.execute(
                select(func.count(OrgMembership.id)).where(
                    OrgMembership.org_id == principal.org_id,
                    OrgMembership.role == "org_admin",
                )
            )
        ).scalar_one()
        if int(admin_cnt) <= 1:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cannot demote the last org_admin in organization")

    old_role = mem.role
    mem.role = body.role
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="MEMBER_ROLE_CHANGED",
        target_type="USER",
        target_id=user_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"old_role": old_role, "new_role": body.role},
    )
    return {"user_id": user_id, "org_id": principal.org_id, "role": body.role}


@router.delete("/api/v1/orgs/members/{user_id}")
async def remove_org_member(
    user_id: str,
    principal: AuthPrincipal = require_policy("org.admin_iam"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    mem = (
        await session.execute(
            select(OrgMembership).where(OrgMembership.org_id == principal.org_id, OrgMembership.user_id == user_id)
        )
    ).scalar_one_or_none()
    if mem is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Member not found")
    if mem.role == "org_admin":
        admin_cnt = (
            await session.execute(
                select(func.count(OrgMembership.id)).where(
                    OrgMembership.org_id == principal.org_id,
                    OrgMembership.role == "org_admin",
                )
            )
        ).scalar_one()
        if int(admin_cnt) <= 1:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cannot remove the last org_admin")

    await session.delete(mem)
    now = datetime.datetime.now(datetime.timezone.utc)
    active_sessions = list(
        (
            await session.execute(
                select(RefreshToken).where(
                    RefreshToken.user_id == user_id,
                    RefreshToken.active_org_id == principal.org_id,
                    RefreshToken.revoked_at.is_(None),
                )
            )
        ).scalars().all()
    )
    for rs in active_sessions:
        rs.revoked_at = now
        rs.revoked_reason = "membership_removed"
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="MEMBER_REMOVED",
        target_type="USER",
        target_id=user_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    return {"removed": True, "user_id": user_id}


@router.get("/api/v1/orgs/invitations")
async def list_invitations(
    principal: AuthPrincipal = require_policy("org.admin_iam"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    rows = list(
        (
            await session.execute(
                select(AuthActionToken)
                .where(AuthActionToken.org_id == principal.org_id, AuthActionToken.token_type == "INVITE")
                .order_by(desc(AuthActionToken.created_at))
                .limit(100)
            )
        ).scalars().all()
    )
    return {
        "invitations": [
            {
                "id": r.id,
                "email": r.email,
                "invited_role": r.invited_role,
                "expires_at": r.expires_at.isoformat(),
                "used_at": r.used_at.isoformat() if r.used_at else None,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
    }


@router.post("/api/v1/orgs/invitations", status_code=status.HTTP_201_CREATED)
async def create_invitation(
    body: InvitationCreateBody,
    principal: AuthPrincipal = require_policy("org.admin_iam"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    if body.role not in ALL_ROLES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid role '{body.role}'")
    clean_email = body.email.strip().lower()
    raw_tok, tok_hash = generate_opaque_token(32)
    now = datetime.datetime.now(datetime.timezone.utc)
    exp = now + datetime.timedelta(hours=settings.INVITE_TTL_HOURS)

    tok_row = AuthActionToken(
        token_type="INVITE",
        org_id=principal.org_id,
        email=clean_email,
        invited_role=body.role,
        token_hash=tok_hash,
        expires_at=exp,
        created_by=principal.user_id,
    )
    session.add(tok_row)
    await session.flush()

    base_url = settings.get_public_base_url()
    invite_link = f"{base_url}/accept-invite?token={raw_tok}"
    session.add(
        NotificationJob(
            org_id=principal.org_id,
            channel_type="MAILPIT" if not is_production_env(settings.ENVIRONMENT) else "EMAIL",
            recipient_address=clean_email,
            idempotency_key=f"invite:{tok_hash[:24]}",
            reason_tag="org_invitation",
            source_mode="live",
            run_namespace="auth",
            payload={
                "subject": "Invitation to StructureIQ",
                "text_body": f"You were invited to {principal.org_id} as {body.role}. Accept within {settings.INVITE_TTL_HOURS}h: {invite_link}",
                "html_body": f"<p>Invited to <b>{principal.org_id}</b> ({body.role}): <a href=\"{invite_link}\">Accept Invitation</a></p>",
                "action_token_preview": raw_tok if str(settings.ENVIRONMENT).lower() in ("test", "testing") else None,
            },
            status="QUEUED",
            next_attempt_at=now,
        )
    )
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="INVITATION_CREATED",
        target_type="INVITATION",
        target_id=str(tok_row.id),
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"email": clean_email, "role": body.role},
    )
    resp: Dict[str, Any] = {
        "id": tok_row.id,
        "email": clean_email,
        "role": body.role,
        "expires_at": exp.isoformat(),
    }
    if str(settings.ENVIRONMENT).lower() in ("test", "testing"):
        resp["invite_token_test_only"] = raw_tok
    return resp


@router.patch("/api/v1/orgs/settings")
async def update_org_settings(
    body: OrgSettingsUpdateBody,
    principal: AuthPrincipal = require_policy("org.admin_iam"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    org = (await session.execute(select(Org).where(Org.id == principal.org_id))).scalar_one()
    if body.require_admin_mfa is not None:
        org.require_admin_mfa = bool(body.require_admin_mfa)
    if body.retention_raw_days is not None:
        org.retention_raw_days = int(body.retention_raw_days)
    org.updated_by = principal.user_id
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="ORG_SETTINGS_UPDATED",
        target_type="ORG",
        target_id=principal.org_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"require_admin_mfa": org.require_admin_mfa, "retention_raw_days": org.retention_raw_days},
    )
    return {
        "org_id": org.id,
        "require_admin_mfa": org.require_admin_mfa,
        "retention_raw_days": org.retention_raw_days,
    }


# ── API Keys, WebSocket Tickets & Security Audit Viewer ───────────────────────


@router.get("/api/v1/api-keys")
async def list_api_keys(
    principal: AuthPrincipal = require_policy("org.api_keys"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    rows = list(
        (
            await session.execute(
                select(ApiKey).where(ApiKey.org_id == principal.org_id).order_by(desc(ApiKey.created_at))
            )
        ).scalars().all()
    )
    return {
        "api_keys": [
            {
                "id": k.id,
                "name": k.name,
                "key_prefix": k.key_prefix,
                "structure_id": k.structure_id,
                "scopes": list(k.scopes or []),
                "ip_allowlist": list(k.ip_allowlist or []),
                "expires_at": k.expires_at.isoformat() if k.expires_at else None,
                "revoked_at": k.revoked_at.isoformat() if k.revoked_at else None,
                "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
                "last_used_ip": k.last_used_ip,
                "created_at": k.created_at.isoformat(),
            }
            for k in rows
        ]
    }


@router.post("/api/v1/api-keys", status_code=status.HTTP_201_CREATED)
async def create_api_key(
    body: ApiKeyCreateBody,
    principal: AuthPrincipal = require_policy("org.api_keys"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    valid_scopes = {"ingest", "read"}
    if not body.scopes or any(s not in valid_scopes for s in body.scopes):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Allowed API key scopes: 'ingest', 'read'")
    for cidr in body.ip_allowlist:
        try:
            ipaddress.ip_network(str(cidr).strip(), strict=False)
        except ValueError as err:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid CIDR '{cidr}': {err}") from err
    if body.structure_id:
        s_row = (
            await session.execute(
                select(Structure).where(Structure.structure_id == body.structure_id, Structure.org_id == principal.org_id)
            )
        ).scalar_one_or_none()
        if s_row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Structure not found")

    full_secret, key_prefix, key_hash = generate_api_key()
    now = datetime.datetime.now(datetime.timezone.utc)
    exp = now + datetime.timedelta(days=body.expires_days) if body.expires_days else None
    key_id = f"key_{uuid.uuid4().hex[:16]}"
    row = ApiKey(
        id=key_id,
        org_id=principal.org_id,
        structure_id=body.structure_id,
        name=body.name.strip(),
        key_prefix=key_prefix,
        key_hash=key_hash,
        scopes=list(dict.fromkeys(body.scopes)),
        ip_allowlist=[str(c).strip() for c in body.ip_allowlist],
        created_by_user_id=principal.user_id,
        expires_at=exp,
    )
    session.add(row)
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="API_KEY_CREATED",
        target_type="API_KEY",
        target_id=key_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"prefix": key_prefix, "scopes": row.scopes, "structure_id": body.structure_id},
    )
    return {
        "id": key_id,
        "name": row.name,
        "key_prefix": key_prefix,
        "secret": full_secret,
        "scopes": row.scopes,
        "structure_id": row.structure_id,
        "ip_allowlist": row.ip_allowlist,
        "expires_at": exp.isoformat() if exp else None,
    }


@router.post("/api/v1/api-keys/{key_id}/rotate")
async def rotate_api_key(
    key_id: str,
    body: Optional[ApiKeyRotateBody] = None,
    principal: AuthPrincipal = require_policy("org.api_keys"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    old_row = (
        await session.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.org_id == principal.org_id))
    ).scalar_one_or_none()
    if old_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")

    full_secret, key_prefix, key_hash = generate_api_key()
    now = datetime.datetime.now(datetime.timezone.utc)
    new_id = f"key_{uuid.uuid4().hex[:16]}"
    new_row = ApiKey(
        id=new_id,
        org_id=principal.org_id,
        structure_id=old_row.structure_id,
        name=old_row.name,
        key_prefix=key_prefix,
        key_hash=key_hash,
        scopes=list(old_row.scopes),
        ip_allowlist=list(old_row.ip_allowlist),
        created_by_user_id=principal.user_id,
        expires_at=old_row.expires_at,
        rotated_from_id=old_row.id,
    )
    session.add(new_row)
    if body and body.revoke_old_immediately:
        old_row.revoked_at = now
        old_row.revoked_reason = "rotated"
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="API_KEY_ROTATED",
        target_type="API_KEY",
        target_id=new_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
        details={"rotated_from": old_row.id, "revoke_old_immediately": bool(body and body.revoke_old_immediately)},
    )
    return {
        "id": new_id,
        "rotated_from_id": old_row.id,
        "key_prefix": key_prefix,
        "secret": full_secret,
    }


@router.delete("/api/v1/api-keys/{key_id}")
async def revoke_api_key(
    key_id: str,
    principal: AuthPrincipal = require_policy("org.api_keys"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    row = (
        await session.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.org_id == principal.org_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="API key not found")
    row.revoked_at = datetime.datetime.now(datetime.timezone.utc)
    row.revoked_reason = "revoked_by_admin"
    await record_security_event(
        session,
        org_id=principal.org_id,
        actor_user_id=principal.user_id,
        event_type="API_KEY_REVOKED",
        target_type="API_KEY",
        target_id=key_id,
        ip_address=principal.ip_address,
        user_agent=principal.user_agent,
    )
    return {"revoked": True, "id": key_id}


@router.get("/api/v1/security-audit")
async def list_security_audit(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    event_type: Optional[str] = None,
    principal: AuthPrincipal = require_policy("org.security_audit"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.org_id == principal.org_id)
    if event_type:
        stmt = stmt.where(SecurityAuditLog.event_type == event_type)
    stmt = stmt.order_by(desc(SecurityAuditLog.created_at), desc(SecurityAuditLog.id)).offset(offset).limit(limit)
    rows = list((await session.execute(stmt)).scalars().all())
    return {
        "org_id": principal.org_id,
        "items": [
            {
                "id": r.id,
                "actor_user_id": r.actor_user_id,
                "actor_api_key_id": r.actor_api_key_id,
                "event_type": r.event_type,
                "target_type": r.target_type,
                "target_id": r.target_id,
                "ip_address": r.ip_address,
                "outcome": r.outcome,
                "details": r.details,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ],
    }


@router.post("/api/v1/ws-ticket")
async def create_ws_ticket(
    body: WsTicketCreateBody,
    principal: AuthPrincipal = require_policy("ws.ticket"),
    session: AsyncSession = Depends(get_scoped_session),
) -> Dict[str, Any]:
    st_row = (
        await session.execute(
            select(Structure).where(Structure.structure_id == body.structure_id, Structure.org_id == principal.org_id)
        )
    ).scalar_one_or_none()
    if st_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Structure not found")

    raw_ticket, ticket_hash = generate_opaque_token(32)
    now = datetime.datetime.now(datetime.timezone.utc)
    exp = now + datetime.timedelta(seconds=settings.WS_TICKET_TTL_SECONDS)
    session.add(
        WsTicket(
            ticket_hash=ticket_hash,
            user_id=principal.user_id,
            org_id=principal.org_id,
            structure_id=body.structure_id,
            role=principal.role or "viewer",
            session_id=principal.session_id,
            expires_at=exp,
        )
    )
    return {
        "ticket": raw_ticket,
        "structure_id": body.structure_id,
        "expires_in_seconds": settings.WS_TICKET_TTL_SECONDS,
        "expires_at": exp.isoformat(),
    }
