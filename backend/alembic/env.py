import os
from pathlib import Path
import sys
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool
from alembic import context

# Add backend directory to sys.path so app imports resolve
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.db.base import Base
import app.db.models  # ensure models are registered with Base.metadata

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_sync_url() -> str:
    """Resolve a sync-compatible PostgreSQL URL for Alembic."""
    ini_url = config.get_main_option("sqlalchemy.url")
    if ini_url and ini_url.startswith("driver://"):
        ini_url = None
    raw = (
        ini_url
        or os.environ.get("DATABASE_URL_SYNC")
        or os.environ.get("DATABASE_URL")
        or settings.DATABASE_URL
    )
    if raw.startswith("postgresql+asyncpg://"):
        return raw.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
    if raw.startswith("postgres://"):
        return raw.replace("postgres://", "postgresql+psycopg2://", 1)
    if raw.startswith("postgresql://") and not raw.startswith("postgresql+psycopg2://"):
        return raw.replace("postgresql://", "postgresql+psycopg2://", 1)
    return raw


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = get_sync_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    sync_url = get_sync_url()
    
    # Enforce mandatory pre-migration pg_dump on non-test production databases
    perform_pre_migration_backup(sync_url)

    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = sync_url

    connectable = engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )

        with context.begin_transaction():
            context.run_migrations()


def perform_pre_migration_backup(sync_url: str):
    """Takes a mandatory pg_dump prior to running migrations on production databases."""
    import datetime
    import subprocess
    from sqlalchemy.engine.url import make_url

    url = make_url(sync_url)
    db_name = url.database
    if not db_name or db_name.endswith("_test") or os.environ.get("SKIP_PRE_MIGRATION_BACKUP") == "1":
        return None

    backup_dir = BACKEND_DIR / "data" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_file = backup_dir / f"pre_migration_{db_name}_{ts}.dump"

    print(f"\n[PRE-MIGRATION] Target database '{db_name}' is a production database.")
    print(f"[PRE-MIGRATION] Creating mandatory pre-migration backup -> {backup_file}...")

    container_name = os.environ.get("PG_CONTAINER_NAME", "shm-timescaledb")
    user = url.username or "shm_admin"

    docker_check = subprocess.run(
        ["docker", "ps", "-q", "-f", f"name={container_name}"],
        capture_output=True,
        text=True,
    )
    if docker_check.returncode == 0 and docker_check.stdout.strip():
        in_container_path = f"/tmp/pre_migration_{db_name}_{ts}.dump"
        cmd = ["docker", "exec", container_name, "pg_dump", "-U", user, "-Fc", "-d", db_name, "-f", in_container_path]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Mandatory pre-migration pg_dump failed in container: {res.stderr}")
        cp_res = subprocess.run(
            ["docker", "cp", f"{container_name}:{in_container_path}", str(backup_file)],
            capture_output=True,
            text=True,
        )
        if cp_res.returncode != 0:
            raise RuntimeError(f"Failed to extract pre-migration backup from container: {cp_res.stderr}")
    else:
        host = url.host or "127.0.0.1"
        port = str(url.port or 5432)
        env = os.environ.copy()
        if url.password:
            env["PGPASSWORD"] = url.password
        cmd = ["pg_dump", "-h", host, "-p", port, "-U", user, "-Fc", "-d", db_name, "-f", str(backup_file)]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Mandatory pre-migration pg_dump failed: {res.stderr}")

    if not backup_file.exists() or backup_file.stat().st_size == 0:
        raise RuntimeError(f"Mandatory pre-migration backup failed: file {backup_file} missing or 0 bytes.")

    size_mb = backup_file.stat().st_size / (1024**2)
    print(f"[PRE-MIGRATION] Backup verified successfully ({size_mb:.2f} MB). Proceeding with migration.\n")
    return backup_file


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
