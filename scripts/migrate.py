"""Production Migration Runner with Mandatory Pre-Migration pg_dump.

Usage:
    python scripts/migrate.py [upgrade|downgrade] [target_revision]
    e.g.:
    python scripts/migrate.py upgrade head
"""

from __future__ import annotations

import datetime
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKUP_DIR = REPO_ROOT / "data" / "backups"
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.core.config import settings  # noqa: E402


def run_pre_migration_pg_dump(database_url: str) -> Path:
    """Create a custom-format PostgreSQL backup before applying migrations."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    parsed = urlparse(database_url.replace("postgresql+asyncpg://", "postgresql://"))
    db_name = parsed.path.lstrip("/") or "shm_digital_twin"
    user = parsed.username or "shm_admin"
    password = parsed.password or ""
    host = parsed.hostname or "127.0.0.1"
    port = str(parsed.port or 5433)

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    dump_path = BACKEND_DUMP = BACKUP_DIR / f"pre_migrate_{db_name}_{ts}.dump"

    pg_dump_bin = shutil.which("pg_dump")
    env = dict(os.environ)
    env["PGPASSWORD"] = password

    if pg_dump_bin:
        cmd = [pg_dump_bin, "-h", host, "-p", port, "-U", user, "-Fc", "-f", str(dump_path), db_name]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"pg_dump failed: {res.stderr}")
    else:
        container_name = os.environ.get("PG_CONTAINER_NAME", "shm-timescaledb")
        docker_cmd = [
            "docker", "exec", "-e", f"PGPASSWORD={password}", container_name,
            "pg_dump", "-U", user, "-d", db_name, "-Fc",
        ]
        res = subprocess.run(docker_cmd, capture_output=True)
        if res.returncode != 0:
            raise RuntimeError(f"docker pg_dump failed: {res.stderr.decode('utf-8', errors='replace')}")
        dump_path.write_bytes(res.stdout)

    if not dump_path.exists() or dump_path.stat().st_size == 0:
        raise RuntimeError(f"Pre-migration pg_dump produced empty file at {dump_path}")
    print(f"Pre-migration pg_dump saved ({dump_path.stat().st_size} bytes): {dump_path}")
    return dump_path


def main() -> None:
    action = sys.argv[1] if len(sys.argv) > 1 else "upgrade"
    target = sys.argv[2] if len(sys.argv) > 2 else "head"

    db_url = os.environ.get("DATABASE_URL") or settings.DATABASE_URL
    if action in ("upgrade", "downgrade"):
        run_pre_migration_pg_dump(db_url)

    print(f"Executing database migration: {action} {target}...")
    cmd = [sys.executable, "-m", "alembic", "-c", str(REPO_ROOT / "alembic.ini"), action, target]
    result = subprocess.run(cmd, cwd=str(REPO_ROOT))
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
