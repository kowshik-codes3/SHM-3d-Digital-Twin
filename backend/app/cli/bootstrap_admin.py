"""One-time non-default Org Admin Bootstrap CLI (Part H).

Usage:
  python -m app.cli.bootstrap_admin --email admin@example.org --full-name "Lead Admin" --org-id default_org --password-stdin
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import getpass
import json
import os
import sys
import uuid

from sqlalchemy import select, text

from app.auth.passwords import hash_password, validate_password_strength
from app.db.models import Org, OrgMembership, User
from app.db.session import get_async_session_maker


async def bootstrap_org_admin(
    *,
    email: str,
    full_name: str,
    password: str,
    org_id: str = "default_org",
    org_name: str = "Default Organization",
) -> dict:
    clean_email = email.strip().lower()
    clean_name = full_name.strip()
    if not clean_email or "@" not in clean_email:
        raise ValueError("Valid email address is required")
    if not clean_name:
        raise ValueError("Full name is required")

    validate_password_strength(
        password,
        role="org_admin",
        email=clean_email,
        full_name=clean_name,
        org_id=org_id,
        org_name=org_name,
    )
    pw_hash = hash_password(password)
    now = datetime.datetime.now(datetime.timezone.utc)

    sm = get_async_session_maker()
    async with sm() as session:
        org = (await session.execute(select(Org).where(Org.id == org_id))).scalar_one_or_none()
        if org is None:
            org = Org(id=org_id, name=org_name, timezone="UTC", digest_hour_local=7, digest_minute_local=0)
            session.add(org)
            await session.flush()

        user = (await session.execute(select(User).where(User.email == clean_email))).scalar_one_or_none()
        created_user = False
        if user is None:
            user = User(
                id=f"usr_{uuid.uuid4().hex[:16]}",
                org_id=org_id,
                email=clean_email,
                full_name=clean_name,
                role="org_admin",
                password_hash=pw_hash,
                is_active=True,
                is_verified=True,
                password_changed_at=now,
            )
            session.add(user)
            created_user = True
        else:
            user.password_hash = pw_hash
            user.full_name = clean_name
            user.role = "org_admin"
            user.is_active = True
            user.is_verified = True
            user.failed_login_attempts = 0
            user.locked_until = None
            user.password_changed_at = now
        await session.flush()

        mem = (
            await session.execute(
                select(OrgMembership).where(OrgMembership.org_id == org_id, OrgMembership.user_id == user.id)
            )
        ).scalar_one_or_none()
        if mem is None:
            mem = OrgMembership(org_id=org_id, user_id=user.id, role="org_admin", created_by="cli:bootstrap_admin")
            session.add(mem)
        else:
            mem.role = "org_admin"

        await session.execute(
            text(
                "SELECT record_security_audit_event(:oid, :uid, NULL, 'BOOTSTRAP_ADMIN_CREATED', 'USER', :uid, '127.0.0.1', 'cli/bootstrap_admin', 'SUCCESS', CAST(:det AS jsonb))"
            ),
            {
                "oid": org_id,
                "uid": user.id,
                "det": json.dumps({"email": clean_email, "created_user": created_user}),
            },
        )
        await session.commit()
        return {"user_id": user.id, "email": clean_email, "org_id": org_id, "role": "org_admin", "created_user": created_user}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create initial Stage 8 org_admin user (no default password).")
    parser.add_argument("--email", required=True)
    parser.add_argument("--full-name", required=True)
    parser.add_argument("--org-id", default="default_org")
    parser.add_argument("--org-name", default="Default Organization")
    parser.add_argument("--password-stdin", action="store_true", help="Read password from stdin")
    args = parser.parse_args(argv)

    if args.password_stdin:
        password = sys.stdin.read().rstrip("\r\n")
    elif os.environ.get("SHM_BOOTSTRAP_PASSWORD"):
        password = os.environ["SHM_BOOTSTRAP_PASSWORD"]
    else:
        password = getpass.getpass("Org Admin Password (min 14 chars): ")

    res = asyncio.run(
        bootstrap_org_admin(
            email=args.email,
            full_name=args.full_name,
            password=password,
            org_id=args.org_id,
            org_name=args.org_name,
        )
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
